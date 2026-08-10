"""Post new r/SceneReleases submissions to a configured Discord channel."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

import discord
from discord.ext import commands, tasks

from services.reddit_feed import (
    FeedEntry,
    FeedState,
    RedditFeedClient,
    RedditFeedError,
    format_entry_message,
    load_state,
    save_state,
)

if TYPE_CHECKING:
    from config import Config

log = logging.getLogger(__name__)

POLL_SECONDS = 120
FIRST_RUN_POST_COUNT = 5
STATE_PATH = Path("data/scene_releases_state.json")


class SceneReleasesCog(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        config: Config = bot.config  # type: ignore[attr-defined]
        self.channel_id = config.scene_releases_channel_id
        self.client = RedditFeedClient()
        self.state = FeedState()

        if self.channel_id is None:
            log.info("SceneReleases feed disabled (SCENE_RELEASES_CHANNEL_ID is not set)")
            return

        try:
            self.state = load_state(STATE_PATH)
        except RedditFeedError:
            log.exception("SceneReleases state could not be loaded; feed will not start")
            return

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
            response = await self.client.fetch(self.state)
            if response.not_modified:
                return
            channel = await self._get_channel()
            if channel is None:
                return
            completed = await self._process_entries(channel, response.entries)
            if not completed:
                return

            self.state.etag = response.etag
            self.state.last_modified = response.last_modified
            self._save_state()
        except RedditFeedError as exc:
            log.warning("SceneReleases poll failed: %s", exc)
        except Exception:
            log.exception("Unexpected SceneReleases polling error")

    @poll_feed.before_loop
    async def before_poll_feed(self) -> None:
        await self.bot.wait_until_ready()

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

    async def _process_entries(
        self,
        channel: discord.abc.Messageable,
        entries: list[FeedEntry],
    ) -> bool:
        if not self.state.initialized:
            selected = entries[-FIRST_RUN_POST_COUNT:]
            selected_ids = {entry.entry_id for entry in selected}
            baseline_ids = [
                entry.entry_id for entry in entries if entry.entry_id not in selected_ids
            ]
            self.state.initialized = True
            self.state.mark_seen(baseline_ids)
            if not self._save_state():
                return False
            pending = selected
        else:
            pending = [entry for entry in entries if not self.state.has_seen(entry.entry_id)]

        for entry in pending:
            try:
                await channel.send(
                    format_entry_message(entry),
                    suppress_embeds=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except (discord.Forbidden, discord.HTTPException) as exc:
                log.warning("Could not post SceneReleases entry %s: %s", entry.entry_id, exc)
                return False

            self.state.mark_seen([entry.entry_id])
            if not self._save_state():
                return False
            log.info("Posted SceneReleases entry %s", entry.entry_id)
        return True

    def _save_state(self) -> bool:
        try:
            save_state(STATE_PATH, self.state)
            return True
        except OSError:
            log.exception("Could not save SceneReleases state to %s", STATE_PATH)
            return False


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(SceneReleasesCog(bot))
