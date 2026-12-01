"""Read and persist entries from the public predb.net JSON API."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Iterable
from urllib.parse import quote

import httpx

log = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.predb.net"
SITE_URL = "https://predb.net"
DEFAULT_USER_AGENT = "seerr-discord-bot/1.1 (+https://github.com/zab1996/seerr-discord-bot)"
PAGE_LIMIT = 100
MAX_PAGES = 5
PAGE_DELAY_SECONDS = 2.0


class PredbFeedError(RuntimeError):
    """Raised when the predb.net feed cannot be downloaded or parsed."""


class PredbRateLimitError(PredbFeedError):
    """Raised when predb.net blocks or rate-limits a request."""

    def __init__(
        self, status_code: int, retry_after_seconds: int | None = None
    ) -> None:
        super().__init__(f"predb.net feed returned HTTP {status_code}")
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds


@dataclass(frozen=True)
class Release:
    release_id: int
    name: str
    section: str
    status: int
    url: str


@dataclass
class PostedGroup:
    """A grouped Discord post that later releases of the same group can extend."""

    message_ids: list[int]
    releases: list[Release]
    updated_at: float


@dataclass
class FeedState:
    last_id: int = 0
    # Releases above last_id that were already posted (only set mid-batch).
    posted_ids: set[int] = field(default_factory=set)
    # Recent grouped posts keyed by group key, so new episodes edit them.
    groups: dict[str, PostedGroup] = field(default_factory=dict)
    # Posting turned off with /scene; survives restarts.
    paused: bool = False

    def prune_groups(self, *, now: float, max_age: float) -> None:
        self.groups = {
            key: group
            for key, group in self.groups.items()
            if now - group.updated_at <= max_age
        }

    def mark_posted(self, posted: Iterable[int], batch: Iterable[int]) -> None:
        """Record posted IDs and advance last_id past the contiguous posted prefix."""
        self.posted_ids.update(posted)
        remaining = [
            release_id
            for release_id in batch
            if release_id > self.last_id and release_id not in self.posted_ids
        ]
        if remaining:
            self.last_id = max(self.last_id, min(remaining) - 1)
        elif self.posted_ids:
            self.last_id = max(self.last_id, max(self.posted_ids))
        self.posted_ids = {
            release_id for release_id in self.posted_ids if release_id > self.last_id
        }


@dataclass(frozen=True)
class FetchResult:
    pending: list[Release]
    highest_id: int


def parse_retry_after(
    value: str | None,
    *,
    now: datetime | None = None,
) -> int | None:
    """Return a Retry-After header as a non-negative number of seconds."""
    if not value:
        return None
    try:
        return max(0, math.ceil(float(value)))
    except (ValueError, OverflowError):
        pass

    try:
        retry_at = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=timezone.utc)
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return max(0, math.ceil((retry_at - current).total_seconds()))


def parse_releases(payload: object) -> list[Release]:
    """Parse a decoded predb.net API payload into releases, newest first."""
    if not isinstance(payload, dict):
        raise PredbFeedError("Invalid predb.net payload: root must be an object")
    if payload.get("status") != "success":
        raise PredbFeedError(f"predb.net API error: {payload.get('status')!r}")
    data = payload.get("data")
    if not isinstance(data, list):
        raise PredbFeedError("Invalid predb.net payload: data must be a list")

    releases: list[Release] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        release_id = item.get("id")
        name = item.get("release")
        section = item.get("section")
        if not isinstance(release_id, int) or isinstance(release_id, bool):
            continue
        if not isinstance(name, str) or not name.strip():
            continue
        if not isinstance(section, str) or not section.strip():
            continue
        status = item.get("status", 0)
        if not isinstance(status, int) or isinstance(status, bool):
            status = 0
        url = item.get("url")
        releases.append(
            Release(
                release_id=release_id,
                name=name.strip(),
                section=section.strip(),
                status=status,
                url=url.strip() if isinstance(url, str) else "",
            )
        )
    return releases


def section_matches(section: str, prefixes: Iterable[str]) -> bool:
    """Case-insensitive section prefix filter."""
    upper = section.upper()
    return any(upper.startswith(prefix.upper()) for prefix in prefixes if prefix)


# Name.2026.11.30... -- a dated broadcast (mostly sports filed under TV-*).
_DATED_NAME = re.compile(r"[._ ](?:19|20)\d{2}[._ ]\d{2}[._ ]\d{2}(?:[._ -]|$)")
# Name.S01E02 / Name.S01 / Name.E05 -- a real episodic show.
_EPISODIC_NAME = re.compile(r"[._ ](?:S\d{1,3}(?:[-._]?E\d{1,4})*|E\d{1,4})[._ -]", re.IGNORECASE)


def is_dated_tv_broadcast(release: Release) -> bool:
    """True for TV-section releases named by air date instead of season/episode.

    predb.net files sports broadcasts (e.g. ``Liiga.2026.11.28.A.vs.B``) under
    TV-* sections; they have no SxxEyy marker, only a date.
    """
    if not release.section.upper().startswith("TV"):
        return False
    return bool(_DATED_NAME.search(release.name)) and not _EPISODIC_NAME.search(
        release.name
    )


# Where a name's tags start: after SxxEyy / Sxx / Exx or a year.
_TAGS_START = re.compile(
    r"[._ ](?:S\d{1,3}(?:[-._]?E\d{1,4})*|E\d{1,4}|(?:19|20)\d{2})(?=[._ ])",
    re.IGNORECASE,
)
# Audio-language tags; scene releases without one are English.
_NON_ENGLISH_TAGS = frozenset(
    tag.casefold()
    for tag in (
        "MULTi", "DUAL", "NORDiC", "CZECH", "SLOVAK", "POLISH", "GERMAN", "FRENCH",
        "TRUEFRENCH", "iTALiAN", "SPANiSH", "LATiNO", "CASTELLANO", "DUTCH", "FLEMISH",
        "SWEDiSH", "DANiSH", "NORWEGiAN", "FiNNiSH", "iCELANDiC", "ESTONiAN", "LATViAN",
        "LiTHUANiAN", "HUNGARiAN", "RUSSiAN", "UKRAiNiAN", "JAPANESE", "KOREAN",
        "CHiNESE", "MANDARiN", "CANTONESE", "PORTUGUESE", "BRAZiLiAN", "TURKiSH",
        "HEBREW", "ARABiC", "PERSiAN", "GREEK", "ROMANiAN", "BULGARiAN", "CROATiAN",
        "SERBiAN", "SLOVENiAN", "THAi", "HiNDi", "TAMiL", "TELUGU", "ViETNAMESE",
        "iNDONESiAN", "CATALAN",
    )
)


def is_non_english(release: Release) -> bool:
    """True when the release name carries a non-English audio tag (MULTi, FRENCH...).

    Only the tags after the season/episode marker or year are checked, so titles
    such as ``The.French.Dispatch.2021...`` are kept.
    """
    match = _TAGS_START.search(release.name)
    if match is None:
        return False
    tags = re.split(r"[._ ]", release.name[match.end():])
    if tags:
        tags[-1] = tags[-1].rsplit("-", 1)[0]  # drop "-GROUP"
    return any(tag.casefold() in _NON_ENGLISH_TAGS for tag in tags)


def escape_markdown(text: str) -> str:
    """Escape characters that can break a Discord Markdown link label."""
    return text.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")


def release_url(release: Release) -> str:
    path = release.url or f"/rls/{release.name}"
    if not path.startswith("/"):
        path = "/" + path
    return SITE_URL + quote(path, safe="/%")


def format_release_message(release: Release, *, max_length: int = 2000) -> str:
    url = release_url(release)
    label = escape_markdown(release.name)
    prefix = f"`{release.section}`"
    overhead = len(prefix) + len(url) + 5  # space, "[", "](", ")"
    available = max(1, max_length - overhead)
    if len(label) > available:
        label = label[: max(1, available - 1)] + "…"
    return f"{prefix} [{label}]({url})"


def load_state(path: Path) -> FeedState:
    """Load polling state; anything unreadable or legacy counts as uninitialized."""
    if not path.exists():
        return FeedState()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return FeedState()
    if not isinstance(raw, dict):
        return FeedState()
    last_id = raw.get("last_id")
    if not (isinstance(last_id, int) and not isinstance(last_id, bool) and last_id >= 0):
        return FeedState()
    posted_raw = raw.get("posted_ids", [])
    posted_ids = {
        item
        for item in (posted_raw if isinstance(posted_raw, list) else [])
        if isinstance(item, int) and not isinstance(item, bool) and item > last_id
    }
    groups_raw = raw.get("groups", {})
    groups: dict[str, PostedGroup] = {}
    if isinstance(groups_raw, dict):
        for key, item in groups_raw.items():
            group = _parse_posted_group(item)
            if isinstance(key, str) and group is not None:
                groups[key] = group
    return FeedState(
        last_id=last_id,
        posted_ids=posted_ids,
        groups=groups,
        paused=raw.get("paused") is True,
    )


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _parse_posted_group(item: object) -> PostedGroup | None:
    if not isinstance(item, dict):
        return None
    message_ids = item.get("message_ids")
    releases_raw = item.get("releases")
    updated_at = item.get("updated_at")
    if not isinstance(message_ids, list) or not message_ids:
        return None
    if not all(_is_int(message_id) for message_id in message_ids):
        return None
    if not isinstance(updated_at, (int, float)) or isinstance(updated_at, bool):
        return None
    if not isinstance(releases_raw, list):
        return None
    releases: list[Release] = []
    for raw_release in releases_raw:
        if not isinstance(raw_release, dict):
            return None
        release_id = raw_release.get("id")
        name = raw_release.get("name")
        section = raw_release.get("section")
        url = raw_release.get("url", "")
        if not _is_int(release_id) or not isinstance(name, str) or not isinstance(section, str):
            return None
        releases.append(
            Release(
                release_id=release_id,
                name=name,
                section=section,
                status=0,
                url=url if isinstance(url, str) else "",
            )
        )
    if not releases:
        return None
    return PostedGroup(message_ids=message_ids, releases=releases, updated_at=float(updated_at))


def save_state(path: Path, state: FeedState) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as temporary:
            temporary_path = temporary.name
            payload: dict[str, object] = {"last_id": state.last_id}
            if state.paused:
                payload["paused"] = True
            if state.posted_ids:
                payload["posted_ids"] = sorted(state.posted_ids)
            if state.groups:
                payload["groups"] = {
                    key: {
                        "message_ids": group.message_ids,
                        "releases": [
                            {
                                "id": release.release_id,
                                "name": release.name,
                                "section": release.section,
                                "url": release.url,
                            }
                            for release in group.releases
                        ],
                        "updated_at": group.updated_at,
                    }
                    for key, group in state.groups.items()
                }
            json.dump(payload, temporary, indent=2)
            temporary.write("\n")
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_path, path)
    finally:
        if temporary_path and os.path.exists(temporary_path):
            os.unlink(temporary_path)


class PredbFeedClient:
    def __init__(
        self,
        *,
        base_url: str = DEFAULT_BASE_URL,
        user_agent: str = DEFAULT_USER_AGENT,
        page_delay: float = PAGE_DELAY_SECONDS,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.page_delay = page_delay
        self._client = httpx.AsyncClient(
            timeout=20.0,
            follow_redirects=True,
            transport=transport,
            headers={"User-Agent": user_agent, "Accept": "application/json"},
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def fetch_page(self, page: int) -> list[Release]:
        try:
            response = await self._client.get(
                f"{self.base_url}/",
                params={"limit": PAGE_LIMIT, "page": page},
            )
        except httpx.HTTPError as exc:
            raise PredbFeedError(f"predb.net request failed: {exc}") from exc
        if response.status_code in {403, 429}:
            raise PredbRateLimitError(
                response.status_code,
                parse_retry_after(response.headers.get("retry-after")),
            )
        try:
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise PredbFeedError(
                f"predb.net returned HTTP {response.status_code}"
            ) from exc
        try:
            payload = response.json()
        except json.JSONDecodeError as exc:
            raise PredbFeedError("predb.net returned invalid JSON") from exc
        return parse_releases(payload)

    async def fetch_new_releases(
        self,
        *,
        last_id: int,
        sections: Iterable[str],
        max_pages: int = MAX_PAGES,
    ) -> FetchResult:
        """Fetch unseen releases, paging back while a page is entirely new."""
        collected: list[Release] = []
        seen_ids: set[int] = set()
        highest_id = last_id

        for page in range(1, max_pages + 1):
            if page > 1:
                await asyncio.sleep(self.page_delay)
            batch = await self.fetch_page(page)
            if not batch:
                break
            for release in batch:
                if release.release_id not in seen_ids:
                    seen_ids.add(release.release_id)
                    collected.append(release)
                if release.release_id > highest_id:
                    highest_id = release.release_id
            if last_id == 0:
                break  # first run only needs page 1 for the newest few
            if any(release.release_id <= last_id for release in batch):
                break

        pending = [
            release
            for release in collected
            if release.release_id > last_id and release.status == 0
        ]
        for release in collected:
            if release.release_id > last_id and release.status != 0:
                log.debug(
                    "Skipping release %s with status %s: %s",
                    release.release_id,
                    release.status,
                    release.name,
                )
        pending = [
            release
            for release in pending
            if section_matches(release.section, sections)
            and not is_dated_tv_broadcast(release)
            and not is_non_english(release)
        ]
        pending.sort(key=lambda release: release.release_id)
        return FetchResult(pending=pending, highest_id=highest_id)
