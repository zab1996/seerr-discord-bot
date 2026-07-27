"""Search and request media via Seerr with OMDb ratings."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from services.omdb import OmdbClient, OmdbTitle
from services.seerr import SeerrClient, SeerrError

if TYPE_CHECKING:
    from config import Config

log = logging.getLogger(__name__)

TMDB_IMAGE = "https://image.tmdb.org/t/p/w500"
VIEW_TIMEOUT = 600
MAX_RESULTS = 25


def _user_label(user: discord.abc.User | None) -> str:
    if user is None:
        return "unknown"
    return f"{user} ({user.id})"


def _year_from(value: str | None) -> str:
    if not value:
        return "????"
    return value[:4]


def _availability_label(media_info: dict[str, Any] | None) -> str:
    if not media_info:
        return "Not in library"
    status = media_info.get("status")
    # Seerr MediaStatus: 1 UNKNOWN, 2 PENDING, 3 PROCESSING,
    # 4 PARTIALLY_AVAILABLE, 5 AVAILABLE, 6 BLACKLISTED, 7 DELETED
    labels = {
        1: "Unknown",
        2: "Pending / requested",
        3: "Processing / downloading",
        4: "Partially available",
        5: "Available",
        6: "Blacklisted",
        7: "Deleted / not in library",
    }
    if isinstance(status, int) and status in labels:
        return labels[status]
    if status is not None:
        return str(status).replace("_", " ").title()
    return "Not in library"


def _availability_color(media_info: dict[str, Any] | None) -> discord.Color:
    if not media_info:
        return discord.Color.dark_grey()
    status = media_info.get("status")
    colors = {
        2: discord.Color.gold(),
        3: discord.Color.orange(),
        4: discord.Color.blue(),
        5: discord.Color.green(),
        6: discord.Color.dark_grey(),
        7: discord.Color.dark_red(),
    }
    if isinstance(status, int) and status in colors:
        return colors[status]
    return discord.Color.blurple()


def _is_available(media_info: dict[str, Any] | None) -> bool:
    """True when Seerr reports the title as fully available in the library."""
    return bool(media_info) and media_info.get("status") == 5


def _title_from_result(item: dict[str, Any]) -> str:
    if item.get("mediaType") == "tv":
        return item.get("name") or item.get("originalName") or "Unknown"
    return item.get("title") or item.get("originalTitle") or "Unknown"


def _year_from_result(item: dict[str, Any]) -> str:
    if item.get("mediaType") == "tv":
        return _year_from(item.get("firstAirDate"))
    return _year_from(item.get("releaseDate"))


def _poster_url(path: str | None, omdb: OmdbTitle | None = None) -> str | None:
    if omdb and omdb.poster:
        return omdb.poster
    if path:
        return f"{TMDB_IMAGE}{path}"
    return None


def _external_ids(details: dict[str, Any]) -> dict[str, Any]:
    ids = details.get("externalIds")
    return ids if isinstance(ids, dict) else {}


def _imdb_id(details: dict[str, Any], omdb: OmdbTitle | None = None) -> str | None:
    if omdb and omdb.imdb_id:
        return omdb.imdb_id
    top = details.get("imdbId")
    if top:
        return str(top)
    nested = _external_ids(details).get("imdbId")
    return str(nested) if nested else None


def _tvdb_id(details: dict[str, Any]) -> int | None:
    value = _external_ids(details).get("tvdbId")
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _creators_or_directors(
    details: dict[str, Any], media_type: str
) -> tuple[str, str] | None:
    """Return (field_name, value) for Creator (TV) or Director (movie)."""
    if media_type == "tv":
        creators = details.get("createdBy") or []
        names = [c.get("name") for c in creators if isinstance(c, dict) and c.get("name")]
        names = names[:3]
        if not names:
            return None
        label = "Creator" if len(names) == 1 else "Creators"
        return label, ", ".join(names)

    credits = details.get("credits") or {}
    crew = credits.get("crew") if isinstance(credits, dict) else None
    if not isinstance(crew, list):
        return None
    directors = [
        member.get("name")
        for member in crew
        if isinstance(member, dict)
        and member.get("job") == "Director"
        and member.get("name")
    ]
    # Preserve order, drop duplicates
    seen: set[str] = set()
    unique: list[str] = []
    for name in directors:
        if name not in seen:
            seen.add(name)
            unique.append(name)
    unique = unique[:3]
    if not unique:
        return None
    label = "Director" if len(unique) == 1 else "Directors"
    return label, ", ".join(unique)


def _seerr_emoji(config: Config) -> discord.PartialEmoji | None:
    if config.seerr_emoji_id and config.seerr_emoji_name:
        return discord.PartialEmoji(
            name=config.seerr_emoji_name,
            id=config.seerr_emoji_id,
        )
    return None


def build_detail_embed(
    details: dict[str, Any],
    *,
    media_type: str,
    omdb: OmdbTitle | None,
    library_name: str = "Library",
    result_index: int | None = None,
    result_total: int | None = None,
) -> discord.Embed:
    if media_type == "tv":
        title = details.get("name") or "Unknown"
        year = _year_from(details.get("firstAirDate"))
        overview = details.get("overview") or ""
    else:
        title = details.get("title") or "Unknown"
        year = _year_from(details.get("releaseDate"))
        overview = details.get("overview") or ""

    if omdb and omdb.plot:
        overview = omdb.plot

    media_info = details.get("mediaInfo")
    status_label = _availability_label(media_info)

    embed = discord.Embed(
        title=f"{title} ({year})",
        description=(overview[:4000] if overview else "No plot available."),
        color=_availability_color(media_info),
    )
    embed.add_field(name="Type", value="TV Show" if media_type == "tv" else "Movie", inline=True)
    embed.add_field(name=library_name, value=status_label, inline=True)

    credit = _creators_or_directors(details, media_type)
    if credit:
        embed.add_field(name=credit[0], value=credit[1], inline=True)

    imdb_id = _imdb_id(details, omdb)
    imdb_rating = omdb.imdb_rating if omdb else None
    if imdb_id:
        rating_text = f"{imdb_rating}/10" if imdb_rating else "N/A"
        embed.add_field(
            name="IMDb",
            value=f"[{rating_text}](https://www.imdb.com/title/{imdb_id}/)",
            inline=True,
        )
    elif imdb_rating:
        embed.add_field(name="IMDb", value=f"{imdb_rating}/10", inline=True)

    rt_rating = omdb.rt_rating if omdb else None
    tomato_url = omdb.tomato_url if omdb else None
    if rt_rating:
        if tomato_url:
            embed.add_field(
                name="RT Critics",
                value=f"[{rt_rating}]({tomato_url})",
                inline=True,
            )
        else:
            embed.add_field(name="RT Critics", value=rt_rating, inline=True)

    vote_average = details.get("voteAverage")
    if isinstance(vote_average, (int, float)) and vote_average > 0:
        embed.add_field(name="TMDB", value=f"{vote_average:.1f}/10", inline=True)

    footer_parts: list[str] = []
    if result_index is not None and result_total is not None:
        footer_parts.append(f"Result {result_index + 1}/{result_total}")
    footer_parts.append(f"{library_name}: {status_label}")
    embed.set_footer(text=" · ".join(footer_parts))

    poster = _poster_url(details.get("posterPath"), omdb)
    if poster:
        embed.set_thumbnail(url=poster)

    return embed


async def _load_details(
    seerr: SeerrClient,
    omdb_client: OmdbClient,
    item: dict[str, Any],
) -> tuple[str, int, dict[str, Any], OmdbTitle | None]:
    media_type = item["mediaType"]
    media_id = int(item["id"])
    if media_type == "tv":
        details = await seerr.get_tv(media_id)
    else:
        details = await seerr.get_movie(media_id)

    omdb_data: OmdbTitle | None = None
    imdb_id = _imdb_id(details)
    if imdb_id:
        try:
            omdb_data = await omdb_client.by_imdb_id(imdb_id)
        except Exception:
            log.exception("OMDb lookup failed for %s", imdb_id)
    return media_type, media_id, details, omdb_data


class SeasonSelect(discord.ui.Select):
    def __init__(
        self,
        *,
        media_id: int,
        seasons: list[dict[str, Any]],
        seerr: SeerrClient,
        library_name: str,
    ) -> None:
        self.media_id = media_id
        self.seerr = seerr
        self.library_name = library_name

        options = [
            discord.SelectOption(
                label="All seasons",
                value="all",
                description="Request every season",
            )
        ]
        for season in seasons:
            number = season.get("seasonNumber")
            if number is None or number == 0:
                continue
            name = season.get("name") or f"Season {number}"
            episode_count = season.get("episodeCount")
            desc = f"{episode_count} episodes" if episode_count else None
            options.append(
                discord.SelectOption(
                    label=name[:100],
                    value=str(number),
                    description=desc[:100] if desc else None,
                )
            )
            if len(options) >= 25:
                break

        super().__init__(
            placeholder="Choose seasons to request…",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        choice = self.values[0]
        seasons: list[int] | str = "all" if choice == "all" else [int(choice)]
        label = "all seasons" if choice == "all" else f"season {choice}"
        user = _user_label(interaction.user)
        log.info(
            "TV request by %s: tmdb_id=%s seasons=%s",
            user,
            self.media_id,
            label,
        )
        await interaction.response.defer(ephemeral=False)
        try:
            await self.seerr.create_request(
                media_type="tv",
                media_id=self.media_id,
                seasons=seasons,
                requested_by=user,
            )
        except SeerrError as exc:
            log.warning(
                "TV request failed for %s tmdb_id=%s: %s",
                user,
                self.media_id,
                exc,
            )
            await interaction.followup.send(
                f"Could not create request: {exc}",
            )
            return

        log.info("TV request succeeded for %s tmdb_id=%s (%s)", user, self.media_id, label)
        await interaction.followup.send(
            f"{interaction.user.mention} requested this show for "
            f"**{self.library_name}** ({label}).",
        )
        if self.view:
            for item in self.view.children:
                item.disabled = True  # type: ignore[attr-defined]
            try:
                await interaction.message.edit(view=self.view)  # type: ignore[union-attr]
            except (discord.HTTPException, AttributeError):
                pass


class SeasonSelectView(discord.ui.View):
    def __init__(
        self,
        *,
        media_id: int,
        seasons: list[dict[str, Any]],
        seerr: SeerrClient,
        library_name: str,
    ) -> None:
        super().__init__(timeout=VIEW_TIMEOUT)
        self.add_item(
            SeasonSelect(
                media_id=media_id,
                seasons=seasons,
                seerr=seerr,
                library_name=library_name,
            )
        )


class RequestButton(discord.ui.Button["DetailBrowseView"]):
    def __init__(
        self,
        *,
        media_type: str,
        media_id: int,
        seerr: SeerrClient,
        config: Config,
        seasons: list[dict[str, Any]] | None = None,
    ) -> None:
        emoji = _seerr_emoji(config)
        label = config.request_button_label[:80]
        super().__init__(
            style=discord.ButtonStyle.primary,
            label=label,
            emoji=emoji,
            row=1,
        )
        self.media_type = media_type
        self.media_id = media_id
        self.seerr = seerr
        self.config = config
        self.seasons = seasons or []

    async def callback(self, interaction: discord.Interaction) -> None:
        user = _user_label(interaction.user)
        if self.media_type == "tv":
            log.info(
                "Request button (TV) by %s: tmdb_id=%s — opening season picker",
                user,
                self.media_id,
            )
            view = SeasonSelectView(
                media_id=self.media_id,
                seasons=self.seasons,
                seerr=self.seerr,
                library_name=self.config.library_name,
            )
            await interaction.response.send_message(
                "Select which seasons to request:",
                view=view,
                ephemeral=True,
            )
            return

        log.info("Movie request by %s: tmdb_id=%s", user, self.media_id)
        await interaction.response.defer(ephemeral=False)
        try:
            await self.seerr.create_request(
                media_type="movie",
                media_id=self.media_id,
                requested_by=user,
            )
        except SeerrError as exc:
            log.warning(
                "Movie request failed for %s tmdb_id=%s: %s",
                user,
                self.media_id,
                exc,
            )
            await interaction.followup.send(
                f"Could not create request: {exc}",
            )
            return

        log.info("Movie request succeeded for %s tmdb_id=%s", user, self.media_id)
        await interaction.followup.send(
            f"{interaction.user.mention} requested this movie for "
            f"**{self.config.library_name}**.",
        )


class PrevButton(discord.ui.Button["DetailBrowseView"]):
    def __init__(self) -> None:
        super().__init__(
            style=discord.ButtonStyle.secondary,
            emoji="◀️",
            row=0,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.page(interaction, -1)


class NextButton(discord.ui.Button["DetailBrowseView"]):
    def __init__(self) -> None:
        super().__init__(
            style=discord.ButtonStyle.secondary,
            emoji="▶️",
            row=0,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.page(interaction, 1)


class DetailBrowseView(discord.ui.View):
    """Detail embed with prev/next browsing over the search result list."""

    def __init__(
        self,
        *,
        results: list[dict[str, Any]],
        index: int,
        owner_id: int,
        seerr: SeerrClient,
        omdb_client: OmdbClient,
        config: Config,
        details: dict[str, Any],
        omdb: OmdbTitle | None,
        media_type: str,
        media_id: int,
    ) -> None:
        super().__init__(timeout=VIEW_TIMEOUT)
        self.results = results
        self.index = index
        self.owner_id = owner_id
        self.seerr = seerr
        self.omdb_client = omdb_client
        self.config = config
        self._rebuild(media_type=media_type, media_id=media_id, details=details, omdb=omdb)

    def _rebuild(
        self,
        *,
        media_type: str,
        media_id: int,
        details: dict[str, Any],
        omdb: OmdbTitle | None,
    ) -> None:
        self.clear_items()

        prev_btn = PrevButton()
        next_btn = NextButton()
        prev_btn.disabled = self.index <= 0
        next_btn.disabled = self.index >= len(self.results) - 1
        self.add_item(prev_btn)
        self.add_item(next_btn)

        imdb_id = _imdb_id(details, omdb)
        if imdb_id:
            self.add_item(
                discord.ui.Button(
                    style=discord.ButtonStyle.link,
                    label="IMDb",
                    url=f"https://www.imdb.com/title/{imdb_id}/",
                    row=0,
                )
            )

        tomato_url = omdb.tomato_url if omdb else None
        if tomato_url:
            self.add_item(
                discord.ui.Button(
                    style=discord.ButtonStyle.link,
                    label="Rotten Tomatoes",
                    url=tomato_url,
                    row=1,
                )
            )

        tvdb_id = _tvdb_id(details)
        if tvdb_id is not None:
            self.add_item(
                discord.ui.Button(
                    style=discord.ButtonStyle.link,
                    label="TVDB",
                    url=f"https://www.thetvdb.com/?tab=series&id={tvdb_id}",
                    row=1,
                )
            )

        seasons = details.get("seasons") if media_type == "tv" else None
        if not _is_available(details.get("mediaInfo")):
            self.add_item(
                RequestButton(
                    media_type=media_type,
                    media_id=media_id,
                    seerr=self.seerr,
                    config=self.config,
                    seasons=seasons if isinstance(seasons, list) else None,
                )
            )

    def build_embed(
        self,
        *,
        media_type: str,
        details: dict[str, Any],
        omdb: OmdbTitle | None,
    ) -> discord.Embed:
        return build_detail_embed(
            details,
            media_type=media_type,
            omdb=omdb,
            library_name=self.config.library_name,
            result_index=self.index,
            result_total=len(self.results),
        )

    async def page(self, interaction: discord.Interaction, delta: int) -> None:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "Only the person who ran the search can browse these results.",
                ephemeral=True,
            )
            return

        new_index = self.index + delta
        if new_index < 0 or new_index >= len(self.results):
            await interaction.response.send_message(
                "No more results in that direction.",
                ephemeral=True,
            )
            return

        await interaction.response.defer()
        self.index = new_index
        item = self.results[self.index]
        user = _user_label(interaction.user)
        log.info(
            "Browse %s by %s to index %s: %s %s",
            "next" if delta > 0 else "prev",
            user,
            self.index,
            item.get("mediaType"),
            _title_from_result(item),
        )

        try:
            media_type, media_id, details, omdb = await _load_details(
                self.seerr, self.omdb_client, item
            )
        except SeerrError as exc:
            log.warning("Failed to load browsed details for %s: %s", user, exc)
            await interaction.followup.send(f"Failed to load details: {exc}", ephemeral=True)
            return

        self._rebuild(
            media_type=media_type,
            media_id=media_id,
            details=details,
            omdb=omdb,
        )
        embed = self.build_embed(media_type=media_type, details=details, omdb=omdb)
        await interaction.edit_original_response(embed=embed, view=self)


class ResultSelect(discord.ui.Select):
    def __init__(
        self,
        results: list[dict[str, Any]],
        *,
        seerr: SeerrClient,
        omdb: OmdbClient,
        config: Config,
        owner_id: int,
    ) -> None:
        self.results_list = results[:MAX_RESULTS]
        self.result_index = {
            f"{r['mediaType']}:{r['id']}": i for i, r in enumerate(self.results_list)
        }
        self.seerr = seerr
        self.omdb_client = omdb
        self.config = config
        self.owner_id = owner_id

        options: list[discord.SelectOption] = []
        for item in self.results_list:
            media_type = item["mediaType"]
            label = f"{_title_from_result(item)} ({_year_from_result(item)})"
            kind = "TV" if media_type == "tv" else "Movie"
            overview = (item.get("overview") or "").strip()
            desc = f"{kind} — {overview}" if overview else kind
            options.append(
                discord.SelectOption(
                    label=label[:100],
                    value=f"{media_type}:{item['id']}",
                    description=desc[:100],
                )
            )

        super().__init__(
            placeholder="Pick a title…",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "Only the person who ran the search can pick from this list.",
                ephemeral=True,
            )
            return

        key = self.values[0]
        index = self.result_index[key]
        item = self.results_list[index]
        media_type = item["mediaType"]
        media_id = int(item["id"])
        user = _user_label(interaction.user)
        title = _title_from_result(item)
        log.info(
            "Result selected by %s: %s %s (tmdb_id=%s) index=%s",
            user,
            media_type,
            title,
            media_id,
            index,
        )

        await interaction.response.defer()

        try:
            media_type, media_id, details, omdb_data = await _load_details(
                self.seerr, self.omdb_client, item
            )
        except SeerrError as exc:
            log.warning("Failed to load details for %s tmdb_id=%s: %s", user, media_id, exc)
            await interaction.followup.send(f"Failed to load details: {exc}", ephemeral=True)
            return

        view = DetailBrowseView(
            results=self.results_list,
            index=index,
            owner_id=self.owner_id,
            seerr=self.seerr,
            omdb_client=self.omdb_client,
            config=self.config,
            details=details,
            omdb=omdb_data,
            media_type=media_type,
            media_id=media_id,
        )
        embed = view.build_embed(
            media_type=media_type,
            details=details,
            omdb=omdb_data,
        )
        await interaction.followup.send(embed=embed, view=view)


class ResultSelectView(discord.ui.View):
    def __init__(
        self,
        results: list[dict[str, Any]],
        *,
        seerr: SeerrClient,
        omdb: OmdbClient,
        config: Config,
        owner_id: int,
    ) -> None:
        super().__init__(timeout=VIEW_TIMEOUT)
        self.add_item(
            ResultSelect(
                results,
                seerr=seerr,
                omdb=omdb,
                config=config,
                owner_id=owner_id,
            )
        )


class SearchCog(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        config: Config = bot.config  # type: ignore[attr-defined]
        self.config = config
        self.seerr = SeerrClient(config.seerr_url, config.seerr_api_key)
        self.omdb = OmdbClient(config.omdb_api_key)

    @commands.hybrid_command(name="search", description="Search movies and TV shows")
    @app_commands.describe(query="Movie or TV show name to search for")
    async def search(self, ctx: commands.Context, *, query: str) -> None:
        query = query.strip()
        user = _user_label(ctx.author)
        via = "slash" if ctx.interaction else "prefix"
        log.info("search by %s via %s: %r", user, via, query)

        if not query:
            await ctx.reply("Please provide a movie or show name.", mention_author=False)
            return

        await ctx.defer()

        try:
            results = await self.seerr.search(query)
        except SeerrError as exc:
            log.warning("Seerr search failed for %s query=%r: %s", user, query, exc)
            await ctx.reply(f"Seerr search failed: {exc}", mention_author=False)
            return
        except Exception:
            log.exception("Unexpected search error for %s query=%r", user, query)
            await ctx.reply("Unexpected error talking to Seerr.", mention_author=False)
            return

        if not results:
            log.info("No results for %s query=%r", user, query)
            await ctx.reply(f"No movies or shows found for **{query}**.", mention_author=False)
            return

        log.info("Search returned %s result(s) for %s query=%r", len(results), user, query)
        view = ResultSelectView(
            results,
            seerr=self.seerr,
            omdb=self.omdb,
            config=self.config,
            owner_id=ctx.author.id,
        )
        await ctx.reply(
            f"Found **{min(len(results), MAX_RESULTS)}** result(s) for **{query}**. "
            f"Pick one (or browse with arrows after selecting):",
            view=view,
            mention_author=False,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(SearchCog(bot))
