"""Read and persist entries from Reddit's public Atom feeds."""

from __future__ import annotations

import json
import math
import os
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlparse

import httpx

ATOM_NAMESPACE = "http://www.w3.org/2005/Atom"
DEFAULT_FEED_URL = "https://www.reddit.com/r/SceneReleases/new/.rss?limit=100"
DEFAULT_USER_AGENT = "SerrDiscordBot/1.0 (SceneReleases RSS reader)"
MAX_SEEN_IDS = 500


class RedditFeedError(RuntimeError):
    """Raised when the Reddit feed cannot be downloaded or parsed."""


class RedditRateLimitError(RedditFeedError):
    """Raised when Reddit blocks or rate-limits a feed request."""

    def __init__(
        self, status_code: int, retry_after_seconds: int | None = None
    ) -> None:
        super().__init__(f"Reddit feed returned HTTP {status_code}")
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds


@dataclass(frozen=True)
class FeedEntry:
    entry_id: str
    title: str
    url: str
    published: datetime


@dataclass
class FeedState:
    initialized: bool = False
    seen_ids: list[str] = field(default_factory=list)
    etag: str | None = None
    last_modified: str | None = None

    def has_seen(self, entry_id: str) -> bool:
        return entry_id in self.seen_ids

    def mark_seen(self, entry_ids: list[str]) -> None:
        if not entry_ids:
            return
        incoming = set(entry_ids)
        self.seen_ids = [item for item in self.seen_ids if item not in incoming]
        self.seen_ids.extend(entry_ids)
        self.seen_ids = self.seen_ids[-MAX_SEEN_IDS:]


@dataclass(frozen=True)
class FeedResponse:
    not_modified: bool
    entries: list[FeedEntry]
    etag: str | None = None
    last_modified: str | None = None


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


def parse_atom_feed(payload: str) -> list[FeedEntry]:
    """Parse valid Reddit post entries, ordered from oldest to newest."""
    try:
        root = ET.fromstring(payload)
    except ET.ParseError as exc:
        raise RedditFeedError(f"Invalid Atom XML: {exc}") from exc

    ns = {"atom": ATOM_NAMESPACE}
    entries: list[FeedEntry] = []
    for node in root.findall("atom:entry", ns):
        entry_id = (node.findtext("atom:id", default="", namespaces=ns) or "").strip()
        title = (node.findtext("atom:title", default="", namespaces=ns) or "").strip()
        published_raw = (
            node.findtext("atom:published", default="", namespaces=ns) or ""
        ).strip()
        link_node = node.find("atom:link", ns)
        url = (link_node.get("href", "") if link_node is not None else "").strip()

        if not entry_id or not title or not published_raw or not _is_reddit_url(url):
            continue
        try:
            published = datetime.fromisoformat(published_raw.replace("Z", "+00:00"))
        except ValueError:
            continue
        if published.tzinfo is None:
            continue
        entries.append(FeedEntry(entry_id, title, url, published))

    entries.sort(key=lambda item: (item.published, item.entry_id))
    return entries


def _is_reddit_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme == "https" and parsed.hostname in {"reddit.com", "www.reddit.com"}


def escape_markdown_title(title: str) -> str:
    """Escape characters that can break a Discord Markdown link label."""
    return title.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")


def format_entry_message(entry: FeedEntry, *, max_length: int = 2000) -> str:
    escaped = escape_markdown_title(entry.title)
    overhead = len(entry.url) + 4
    available = max(1, max_length - overhead)
    if len(escaped) > available:
        escaped = escaped[: max(1, available - 1)] + "…"
    return f"[{escaped}]({entry.url})"


def load_state(path: Path) -> FeedState:
    if not path.exists():
        return FeedState()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("state root must be an object")
        seen_ids = raw.get("seen_ids", [])
        if not isinstance(seen_ids, list) or not all(isinstance(x, str) for x in seen_ids):
            raise ValueError("seen_ids must be a list of strings")
        return FeedState(
            initialized=bool(raw.get("initialized", False)),
            seen_ids=seen_ids[-MAX_SEEN_IDS:],
            etag=raw.get("etag") if isinstance(raw.get("etag"), str) else None,
            last_modified=(
                raw.get("last_modified")
                if isinstance(raw.get("last_modified"), str)
                else None
            ),
        )
    except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
        raise RedditFeedError(f"Could not load state from {path}: {exc}") from exc


def save_state(path: Path, state: FeedState) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "initialized": state.initialized,
        "seen_ids": state.seen_ids[-MAX_SEEN_IDS:],
        "etag": state.etag,
        "last_modified": state.last_modified,
    }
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
            json.dump(payload, temporary, indent=2)
            temporary.write("\n")
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_path, path)
    finally:
        if temporary_path and os.path.exists(temporary_path):
            os.unlink(temporary_path)


class RedditFeedClient:
    def __init__(
        self,
        *,
        feed_url: str = DEFAULT_FEED_URL,
        user_agent: str = DEFAULT_USER_AGENT,
    ) -> None:
        self.feed_url = feed_url
        self._client = httpx.AsyncClient(
            timeout=20.0,
            follow_redirects=True,
            headers={"User-Agent": user_agent, "Accept": "application/atom+xml"},
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def fetch(self, state: FeedState) -> FeedResponse:
        headers: dict[str, str] = {}
        if state.etag:
            headers["If-None-Match"] = state.etag
        if state.last_modified:
            headers["If-Modified-Since"] = state.last_modified

        try:
            response = await self._client.get(self.feed_url, headers=headers)
            if response.status_code == 304:
                return FeedResponse(not_modified=True, entries=[])
            if response.status_code in {403, 429}:
                raise RedditRateLimitError(
                    response.status_code,
                    parse_retry_after(response.headers.get("retry-after")),
                )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise RedditFeedError(f"Reddit feed request failed: {exc}") from exc

        return FeedResponse(
            not_modified=False,
            entries=parse_atom_feed(response.text),
            etag=response.headers.get("etag"),
            last_modified=response.headers.get("last-modified"),
        )
