from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, MagicMock

import discord

from cogs.scene_releases import (
    FIRST_RUN_POST_COUNT,
    MAX_BACKOFF_SECONDS,
    POLL_SECONDS,
    SceneReleasesCog,
    calculate_backoff_seconds,
    select_pending,
)
from services.predb_feed import FeedState, Release


def make_releases(count: int) -> list[Release]:
    return [
        Release(
            release_id=index + 1,
            name=f"Title.{index}",
            section="TV-WEB-HD-X264",
            status=0,
            url=f"/rls/Title.{index}",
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


class SelectPendingTests(unittest.TestCase):
    def test_first_run_posts_only_newest_five_oldest_first(self) -> None:
        pending = make_releases(8)

        selected = select_pending(FeedState(last_id=0), pending)

        self.assertEqual(
            [release.release_id for release in selected],
            [4, 5, 6, 7, 8],
        )

    def test_first_run_with_fewer_than_five_posts_all(self) -> None:
        pending = make_releases(FIRST_RUN_POST_COUNT - 2)

        selected = select_pending(FeedState(last_id=0), pending)

        self.assertEqual(len(selected), FIRST_RUN_POST_COUNT - 2)

    def test_skips_already_posted_ids(self) -> None:
        pending = make_releases(4)

        selected = select_pending(FeedState(last_id=1, posted_ids={3}), pending)

        self.assertEqual([release.release_id for release in selected], [1, 2, 4])

    def test_initialized_state_keeps_everything(self) -> None:
        pending = make_releases(8)

        selected = select_pending(FeedState(last_id=3), pending)

        self.assertEqual(len(selected), 8)


class PostReleasesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.cog = object.__new__(SceneReleasesCog)
        self.cog.state = FeedState(last_id=0)
        self.cog._save_state = MagicMock(return_value=True)
        self.channel = AsyncMock()

    async def test_posts_oldest_first_without_embeds_or_mentions(self) -> None:
        releases = make_releases(3)

        completed = await self.cog._post_releases(self.channel, releases)

        self.assertTrue(completed)
        self.assertEqual(self.channel.send.await_count, 3)
        messages = [call.args[0] for call in self.channel.send.await_args_list]
        self.assertIn("Title.0", messages[0])
        self.assertIn("Title.2", messages[-1])
        self.assertTrue(
            messages[0].startswith(
                "`TV-WEB-HD-X264` [Title.0](https://predb.net/rls/Title.0)"
            )
        )
        for call in self.channel.send.await_args_list:
            self.assertTrue(call.kwargs["suppress_embeds"])
            mentions = call.kwargs["allowed_mentions"]
            self.assertFalse(mentions.everyone)
            self.assertFalse(mentions.users)
            self.assertFalse(mentions.roles)
            self.assertFalse(mentions.replied_user)

    async def test_send_failure_stops_posting(self) -> None:
        releases = make_releases(3)
        response = AsyncMock()
        response.status = 500
        response.reason = "failed"
        self.channel.send.side_effect = [None, discord.HTTPException(response, "failed")]

        completed = await self.cog._post_releases(self.channel, releases)

        self.assertFalse(completed)
        self.assertEqual(self.channel.send.await_count, 2)
        # The first post succeeded, so it must not be reposted on the next poll.
        self.assertEqual(self.cog.state.last_id, 1)
        self.cog._save_state.assert_called_once()

    async def test_groups_episodes_into_one_message(self) -> None:
        releases = [
            Release(index, f"Show.S01E{index:02d}.1080p.WEB.h264-GRP", "TV-WEB-HD-X264", 0, "")
            for index in range(1, 4)
        ]

        completed = await self.cog._post_releases(self.channel, releases)

        self.assertTrue(completed)
        self.channel.send.assert_awaited_once()
        message = self.channel.send.await_args.args[0]
        self.assertIn("**Show** S01", message)
        self.assertIn("[E03](", message)
        self.assertEqual(self.cog.state.last_id, 3)


if __name__ == "__main__":
    unittest.main()
