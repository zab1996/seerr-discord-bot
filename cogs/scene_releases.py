"""Post new predb.net scene releases to a configured Discord channel."""

from __future__ import annotations

import logging
import math
import time
from pathlib import Path
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands, tasks

from services.predb_feed import (
    FeedState,
    PredbFeedClient,
    PredbFeedError,
    PostedGroup,
    PredbRateLimitError,
    Release,
    load_state,
    save_state,
)
from services.release_grouping import (
    ReleaseGroup,
    format_group_messages,
    group_releases,
)

if TYPE_CHECKING:
    from config import Config

log = logging.getLogger(__name__)

POLL_SECONDS = 5 * 60
MAX_BACKOFF_SECONDS = 6 * 60 * 60
FIRST_RUN_POST_COUNT = 5
STATE_PATH = Path("data/scene_releases_state.json")
# New releases that match a group posted within this window edit that post.
GROUP_EDIT_WINDOW_SECONDS = 12 * 60 * 60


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
        if self.state.paused:
            log.info("SceneReleases feed is turned off (use /scene on to resume)")
            return
        self.poll_feed.start()
        log.info("SceneReleases feed enabled for channel %s", self.channel_id)

    @app_commands.command(name="scene", description="Turn SceneReleases posting on or off")
    @app_commands.describe(state="on or off (leave empty to see the current status)")
    @app_commands.choices(
        state=[
            app_commands.Choice(name="on", value="on"),
            app_commands.Choice(name="off", value="off"),
        ]
    )
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.guild_only()
    async def scene(
        self,
        interaction: discord.Interaction,
        state: app_commands.Choice[str] | None = None,
    ) -> None:
        if self.channel_id is None:
            await interaction.response.send_message(
                "SceneReleases is not configured (SCENE_RELEASES_CHANNEL_ID is not set).",
                ephemeral=True,
            )
            return
        if state is None:
            status = "off" if self.state.paused else "on"
            await interaction.response.send_message(
                f"SceneReleases posting is **{status}**.", ephemeral=True
            )
            return
        user = f"{interaction.user} ({interaction.user.id})"
        if state.value == "off":
            message = self.turn_off()
            log.info("SceneReleases turned off by %s", user)
        else:
            message = self.turn_on()
            log.info("SceneReleases turned on by %s", user)
        await interaction.response.send_message(message, ephemeral=True)

    def turn_off(self) -> str:
        if self.state.paused:
            return "SceneReleases posting is already **off**."
        self.state.paused = True
        if self.poll_feed.is_running():
            self.poll_feed.cancel()
        self._save_state()
        return "SceneReleases posting turned **off**."

    def turn_on(self) -> str:
        if not self.state.paused and self.poll_feed.is_running():
            return "SceneReleases posting is already **on**."
        if self.state.paused:
            # Resume from now instead of posting everything missed while off:
            # last_id 0 makes the next poll post only the newest few releases.
            self.state.paused = False
            self.state.last_id = 0
            self.state.posted_ids = set()
            self._save_state()
        self.rate_limit_attempts = 0
        self.poll_feed.change_interval(seconds=POLL_SECONDS)
        if not self.poll_feed.is_running():
            self.poll_feed.start()
        return "SceneReleases posting turned **on**."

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
        """Post releases grouped by show season / movie.

        If a group was posted recently, its existing message is edited to
        include the new releases instead of posting a new message.
        """
        now = time.time()
        self.state.prune_groups(now=now, max_age=GROUP_EDIT_WINDOW_SECONDS)
        batch_ids = [release.release_id for release in releases]
        for group in group_releases(releases):
            previous = self.state.groups.get(group.key) if group.key else None
            if previous is not None:
                group = merge_group(previous, group)
            messages = format_group_messages(group)
            try:
                if previous is not None:
                    message_ids = await self._edit_messages(
                        channel, previous.message_ids, messages
                    )
                else:
                    message_ids = await self._send_messages(channel, messages)
            except (discord.Forbidden, discord.HTTPException) as exc:
                log.warning(
                    "Could not post SceneReleases releases %s: %s",
                    group.release_ids,
                    exc,
                )
                return False
            log.info(
                "%s SceneReleases releases %s",
                "Updated" if previous is not None else "Posted",
                group.release_ids,
            )
            if group.key and message_ids:
                self.state.groups[group.key] = PostedGroup(
                    message_ids=message_ids,
                    releases=list(group.releases),
                    updated_at=now,
                )
            self.state.mark_posted(group.release_ids, batch_ids)
            if not self._save_state():
                return False
        return True

    async def _send_messages(
        self, channel: discord.abc.Messageable, messages: list[str]
    ) -> list[int]:
        message_ids: list[int] = []
        for content in messages:
            sent = await channel.send(
                content,
                suppress_embeds=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            message_id = getattr(sent, "id", None)
            if isinstance(message_id, int):
                message_ids.append(message_id)
        return message_ids

    async def _edit_messages(
        self,
        channel: discord.abc.Messageable,
        message_ids: list[int],
        messages: list[str],
    ) -> list[int]:
        """Edit an earlier grouped post; repost it if the original is gone."""
        get_partial = getattr(channel, "get_partial_message", None)
        if get_partial is None:
            return await self._send_messages(channel, messages)
        kept: list[int] = []
        try:
            for message_id, content in zip(message_ids, messages):
                await get_partial(message_id).edit(
                    content=content,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                kept.append(message_id)
        except discord.NotFound:
            log.info("Grouped SceneReleases post was deleted; reposting it")
            return await self._send_messages(channel, messages)
        for message_id in message_ids[len(messages):]:
            try:
                await get_partial(message_id).delete()
            except discord.HTTPException:
                pass
        extra = messages[len(message_ids):]
        return kept + await self._send_messages(channel, extra)

    def _save_state(self) -> bool:
        try:
            save_state(STATE_PATH, self.state)
            return True
        except OSError:
            log.exception("Could not save SceneReleases state to %s", STATE_PATH)
            return False


def merge_group(previous: PostedGroup, group: ReleaseGroup) -> ReleaseGroup:
    """Combine an earlier posted group with newly found releases of the same group."""
    known = {release.release_id for release in previous.releases}
    combined = previous.releases + [
        release for release in group.releases if release.release_id not in known
    ]
    for merged in group_releases(combined):
        if merged.key == group.key:
            return merged
    return group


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
