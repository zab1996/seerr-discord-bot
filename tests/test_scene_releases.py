from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, MagicMock

import discord

from cogs.scene_releases import (
    FIRST_RUN_POST_COUNT,
    GROUP_EDIT_WINDOW_SECONDS,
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



def episode(release_id: int, number: int, resolution: str = "1080p") -> Release:
    name = f"Show.S01E{number:02d}.{resolution}.WEB.h264-GRP"
    return Release(release_id, name, "TV-WEB-HD-X264", 0, f"/rls/{name}")


class GroupEditTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.cog = object.__new__(SceneReleasesCog)
        self.cog.state = FeedState(last_id=0)
        self.cog._save_state = MagicMock(return_value=True)
        self.channel = MagicMock()
        self.next_id = 1000

        async def send(content, **kwargs):
            self.next_id += 1
            return MagicMock(id=self.next_id)

        self.channel.send = AsyncMock(side_effect=send)
        self.partial = MagicMock()
        self.partial.edit = AsyncMock()
        self.partial.delete = AsyncMock()
        self.channel.get_partial_message = MagicMock(return_value=self.partial)

    async def test_later_poll_edits_earlier_group_message(self) -> None:
        await self.cog._post_releases(self.channel, [episode(1, 1)])
        self.assertEqual(self.channel.send.await_count, 1)
        self.assertEqual(self.cog.state.groups["tv|show|1"].message_ids, [1001])

        await self.cog._post_releases(self.channel, [episode(2, 2), episode(3, 1, "720p")])

        self.assertEqual(self.channel.send.await_count, 1)
        self.channel.get_partial_message.assert_called_once_with(1001)
        content = self.partial.edit.await_args.kwargs["content"]
        self.assertIn("**Show** S01", content)
        self.assertIn("1080p.WEB.h264-GRP: [E01](", content)
        self.assertIn("[E02](", content)
        self.assertIn("720p.WEB.h264-GRP: [E01](", content)
        self.assertEqual(
            [release.release_id for release in self.cog.state.groups["tv|show|1"].releases],
            [1, 2, 3],
        )
        self.assertEqual(self.cog.state.last_id, 3)

    async def test_deleted_group_message_is_reposted(self) -> None:
        await self.cog._post_releases(self.channel, [episode(1, 1)])
        response = MagicMock(status=404, reason="Not Found")
        self.partial.edit.side_effect = discord.NotFound(response, "gone")

        completed = await self.cog._post_releases(self.channel, [episode(2, 2)])

        self.assertTrue(completed)
        self.assertEqual(self.channel.send.await_count, 2)
        self.assertIn("[E02](", self.channel.send.await_args.args[0])
        self.assertEqual(self.cog.state.groups["tv|show|1"].message_ids, [1002])

    async def test_expired_group_posts_new_message(self) -> None:
        await self.cog._post_releases(self.channel, [episode(1, 1)])
        self.cog.state.groups["tv|show|1"].updated_at -= GROUP_EDIT_WINDOW_SECONDS + 1

        await self.cog._post_releases(self.channel, [episode(2, 2)])

        self.partial.edit.assert_not_awaited()
        self.assertEqual(self.channel.send.await_count, 2)
        self.assertNotIn("[E01](", self.channel.send.await_args.args[0])


if __name__ == "__main__":
    unittest.main()


class SceneToggleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cog = object.__new__(SceneReleasesCog)
        self.cog.state = FeedState(last_id=50, posted_ids={52})
        self.cog.rate_limit_attempts = 0
        self.cog._save_state = MagicMock(return_value=True)
        self.cog.poll_feed = MagicMock()
        self.cog.poll_feed.is_running.return_value = True

    def test_turn_off_stops_polling_and_persists(self) -> None:
        self.cog.turn_off()

        self.assertTrue(self.cog.state.paused)
        self.cog.poll_feed.cancel.assert_called_once()
        self.cog._save_state.assert_called_once()

    def test_turn_on_resumes_from_now(self) -> None:
        self.cog.state.paused = True
        self.cog.poll_feed.is_running.return_value = False

        self.cog.turn_on()

        self.assertFalse(self.cog.state.paused)
        # last_id 0 = only the newest few releases post, not the whole backlog.
        self.assertEqual(self.cog.state.last_id, 0)
        self.assertEqual(self.cog.state.posted_ids, set())
        self.cog.poll_feed.start.assert_called_once()
        self.cog._save_state.assert_called_once()

    def test_turn_on_when_already_on_is_noop(self) -> None:
        message = self.cog.turn_on()

        self.assertIn("already", message)
        self.assertEqual(self.cog.state.last_id, 50)
        self.cog.poll_feed.start.assert_not_called()
