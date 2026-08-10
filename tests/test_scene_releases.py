from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import discord

from cogs.scene_releases import (
    MAX_BACKOFF_SECONDS,
    POLL_SECONDS,
    SceneReleasesCog,
    calculate_backoff_seconds,
)
from services.reddit_feed import FeedEntry, FeedState


def make_entries(count: int) -> list[FeedEntry]:
    start = datetime(2026, 8, 1, tzinfo=timezone.utc)
    return [
        FeedEntry(
            f"t3_{index}",
            f"Title {index}",
            f"https://www.reddit.com/r/SceneReleases/comments/{index}/post/",
            start + timedelta(minutes=index),
        )
        for index in range(count)
    ]


class BackoffTests(unittest.TestCase):
    def test_exponential_backoff_starts_at_twice_poll_interval(self) -> None:
        self.assertEqual(calculate_backoff_seconds(1), POLL_SECONDS * 2)
        self.assertEqual(calculate_backoff_seconds(2), POLL_SECONDS * 4)

    def test_backoff_is_capped_but_retry_after_is_honored(self) -> None:
        self.assertEqual(calculate_backoff_seconds(99), MAX_BACKOFF_SECONDS)
        self.assertEqual(
            calculate_backoff_seconds(1, MAX_BACKOFF_SECONDS + 60),
            MAX_BACKOFF_SECONDS + 60,
        )


class EntryProcessingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp_directory = tempfile.TemporaryDirectory()
        self.state_path = Path(self.temp_directory.name) / "state.json"
        self.cog = object.__new__(SceneReleasesCog)
        self.cog.state = FeedState()
        self.channel = AsyncMock()

    def tearDown(self) -> None:
        self.temp_directory.cleanup()

    async def test_first_run_posts_only_newest_five_oldest_first(self) -> None:
        entries = make_entries(8)
        with patch("cogs.scene_releases.STATE_PATH", self.state_path):
            completed = await self.cog._process_entries(self.channel, entries)

        self.assertTrue(completed)
        self.assertEqual(self.channel.send.await_count, 5)
        messages = [call.args[0] for call in self.channel.send.await_args_list]
        self.assertIn("Title 3", messages[0])
        self.assertIn("Title 7", messages[-1])
        self.assertTrue(all(self.cog.state.has_seen(entry.entry_id) for entry in entries))
        for call in self.channel.send.await_args_list:
            self.assertTrue(call.kwargs["suppress_embeds"])
            mentions = call.kwargs["allowed_mentions"]
            self.assertFalse(mentions.everyone)
            self.assertFalse(mentions.users)
            self.assertFalse(mentions.roles)
            self.assertFalse(mentions.replied_user)

    async def test_restart_posts_only_unseen_entries(self) -> None:
        entries = make_entries(4)
        self.cog.state = FeedState(initialized=True, seen_ids=["t3_0", "t3_1"])
        with patch("cogs.scene_releases.STATE_PATH", self.state_path):
            completed = await self.cog._process_entries(self.channel, entries)

        self.assertTrue(completed)
        messages = [call.args[0] for call in self.channel.send.await_args_list]
        self.assertEqual(len(messages), 2)
        self.assertIn("Title 2", messages[0])
        self.assertIn("Title 3", messages[1])

    async def test_send_failure_stops_without_marking_later_entries(self) -> None:
        entries = make_entries(3)
        self.cog.state = FeedState(initialized=True)
        response = AsyncMock()
        response.status = 500
        response.reason = "failed"
        self.channel.send.side_effect = [None, discord.HTTPException(response, "failed")]
        with patch("cogs.scene_releases.STATE_PATH", self.state_path):
            completed = await self.cog._process_entries(self.channel, entries)

        self.assertFalse(completed)
        self.assertTrue(self.cog.state.has_seen("t3_0"))
        self.assertFalse(self.cog.state.has_seen("t3_1"))
        self.assertFalse(self.cog.state.has_seen("t3_2"))

    async def test_state_failure_stops_before_first_run_posts(self) -> None:
        entries = make_entries(5)
        with patch.object(self.cog, "_save_state", return_value=False):
            completed = await self.cog._process_entries(self.channel, entries)

        self.assertFalse(completed)
        self.channel.send.assert_not_awaited()
