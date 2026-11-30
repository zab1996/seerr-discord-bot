"""Post new predb.net scene releases to a configured Discord channel."""

from __future__ import annotations

import logging
import math
from pathlib import Path
from typing import TYPE_CHECKING

import discord
from discord.ext import commands, tasks

from services.predb_feed import (
    FeedState,
    PredbFeedClient,
    PredbFeedError,
    PredbRateLimitError,
    Release,
    load_state,
    save_state,
)
from services.release_grouping import format_group_messages, group_releases

if TYPE_CHECKING:
    from config import Config

log = logging.getLogger(__name__)

POLL_SECONDS = 5 * 60
MAX_BACKOFF_SECONDS = 6 * 60 * 60
FIRST_RUN_POST_COUNT = 5
STATE_PATH = Path("data/scene_releases_state.json")


class SceneReleasesCog(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        config: Config = bot.config  # type: ignore[attr-defined]
        self.channel_id = config.scene_releases_channel_id
        self.sections = config.scene_releases_sections
        self.client = PredbFeedClient()
        self.state = FeedState()
        self.rate_limit_attempts = 0

        if self.channel_id is None:
            log.info("SceneReleases feed disabled (SCENE_RELEASES_CHANNEL_ID is not set)")
            return

        self.state = load_state(STATE_PATH)
        self.poll_feed.start()
        log.info("SceneReleases feed enabled for channel %s", self.channel_id)

    async def cog_unload(self) -> None:
        if self.poll_feed.is_running():
            self.poll_feed.cancel()
        await self.client.close()

    @tasks.loop(seconds=POLL_SECONDS)
    async def poll_feed(self) -> None:
        if self.channel_id is None:
            return
        try:
            result = await self.client.fetch_new_releases(
                last_id=self.state.last_id,
                sections=self.sections,
            )
            self._reset_rate_limit_backoff()
            pending = select_pending(self.state, result.pending)
            if pending:
                channel = await self._get_channel()
                if channel is None:
                    return
                if not await self._post_releases(channel, pending):
                    return
            if result.highest_id > self.state.last_id:
                self.state.last_id = result.highest_id
                self.state.posted_ids = {
                    release_id
                    for release_id in self.state.posted_ids
                    if release_id > self.state.last_id
                }
                self._save_state()
        except PredbRateLimitError as exc:
            self.rate_limit_attempts += 1
            delay = calculate_backoff_seconds(
                self.rate_limit_attempts,
                exc.retry_after_seconds,
            )
            self.poll_feed.change_interval(seconds=delay)
            log.warning(
                "predb.net returned HTTP %s; next SceneReleases attempt in %s minutes",
                exc.status_code,
                math.ceil(delay / 60),
            )
        except PredbFeedError as exc:
            log.warning("SceneReleases poll failed: %s", exc)
        except Exception:
            log.exception("Unexpected SceneReleases polling error")

    @poll_feed.before_loop
    async def before_poll_feed(self) -> None:
        await self.bot.wait_until_ready()

    def _reset_rate_limit_backoff(self) -> None:
        if self.rate_limit_attempts:
            log.info("predb.net feed access restored; resuming 5-minute polling")
        self.rate_limit_attempts = 0
        self.poll_feed.change_interval(seconds=POLL_SECONDS)

    async def _get_channel(self) -> discord.abc.Messageable | None:
        assert self.channel_id is not None
        channel = self.bot.get_channel(self.channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(self.channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
                log.warning(
                    "Cannot access SceneReleases channel %s: %s",
                    self.channel_id,
                    exc,
                )
                return None
        if not isinstance(channel, discord.abc.Messageable):
            log.warning("SceneReleases channel %s cannot receive messages", self.channel_id)
            return None
        return channel

    async def _post_releases(
        self,
        channel: discord.abc.Messageable,
        releases: list[Release],
    ) -> bool:
        """Post releases grouped by show season / movie, one message per group."""
        batch_ids = [release.release_id for release in releases]
        for group in group_releases(releases):
            for message in format_group_messages(group):
                try:
                    await channel.send(
                        message,
                        suppress_embeds=True,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                except (discord.Forbidden, discord.HTTPException) as exc:
                    log.warning(
                        "Could not post SceneReleases releases %s: %s",
                        group.release_ids,
                        exc,
                    )
                    return False
            log.info("Posted SceneReleases releases %s", group.release_ids)
            self.state.mark_posted(group.release_ids, batch_ids)
            if not self._save_state():
                return False
        return True

    def _save_state(self) -> bool:
        try:
            save_state(STATE_PATH, self.state)
            return True
        except OSError:
            log.exception("Could not save SceneReleases state to %s", STATE_PATH)
            return False


def select_pending(state: FeedState, pending: list[Release]) -> list[Release]:
    """Drop already-posted releases; limit the first run to the newest few."""
    if state.last_id == 0:
        return pending[-FIRST_RUN_POST_COUNT:]
    return [release for release in pending if release.release_id not in state.posted_ids]


def calculate_backoff_seconds(attempt: int, retry_after: int | None = None) -> int:
    """Exponential rate-limit delay that never undercuts Retry-After."""
    exponent = min(max(1, attempt), 7)
    exponential = min(POLL_SECONDS * (2**exponent), MAX_BACKOFF_SECONDS)
    if retry_after is None:
        return exponential
    return max(exponential, retry_after)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(SceneReleasesCog(bot))
