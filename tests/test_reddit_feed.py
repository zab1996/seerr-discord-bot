from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import httpx

from services.reddit_feed import (
    FeedEntry,
    FeedState,
    RedditFeedClient,
    RedditFeedError,
    RedditRateLimitError,
    escape_markdown_title,
    format_entry_message,
    load_state,
    parse_atom_feed,
    parse_retry_after,
    save_state,
)


def atom_entry(
    entry_id: str,
    title: str,
    published: str,
    url: str | None = None,
) -> str:
    href = url or f"https://www.reddit.com/r/SceneReleases/comments/{entry_id}/post/"
    return (
        "<entry>"
        f"<id>{entry_id}</id><title>{title}</title>"
        f'<link href="{href}" />'
        f"<published>{published}</published>"
        "</entry>"
    )


def atom_feed(*entries: str) -> str:
    return '<feed xmlns="http://www.w3.org/2005/Atom">' + "".join(entries) + "</feed>"


class AtomParsingTests(unittest.TestCase):
    def test_parses_decodes_and_orders_entries(self) -> None:
        payload = atom_feed(
            atom_entry("t3_new", "New &amp; shiny", "2026-08-10T12:00:00+00:00"),
            atom_entry("t3_old", "Old title", "2026-08-10T10:00:00+00:00"),
        )

        entries = parse_atom_feed(payload)

        self.assertEqual([entry.entry_id for entry in entries], ["t3_old", "t3_new"])
        self.assertEqual(entries[1].title, "New & shiny")

    def test_skips_malformed_and_non_reddit_entries(self) -> None:
        payload = atom_feed(
            atom_entry("t3_good", "Good", "2026-08-10T10:00:00Z"),
            atom_entry("t3_bad_date", "Bad", "not-a-date"),
            atom_entry("t3_no_timezone", "No timezone", "2026-08-10T11:00:00"),
            atom_entry(
                "t3_bad_url",
                "Bad URL",
                "2026-08-10T11:00:00Z",
                "https://example.com/post",
            ),
            "<entry><id>missing-fields</id></entry>",
        )

        entries = parse_atom_feed(payload)

        self.assertEqual([entry.entry_id for entry in entries], ["t3_good"])

    def test_rejects_invalid_xml(self) -> None:
        with self.assertRaises(RedditFeedError):
            parse_atom_feed("<feed>")


class FormattingTests(unittest.TestCase):
    def test_escapes_link_label_and_formats_message(self) -> None:
        entry = FeedEntry(
            "t3_id",
            "A [title] with \\ slash",
            "https://www.reddit.com/r/SceneReleases/comments/id/post/",
            datetime.now(timezone.utc),
        )

        self.assertEqual(
            escape_markdown_title(entry.title),
            "A \\[title\\] with \\\\ slash",
        )
        message = format_entry_message(entry)
        self.assertTrue(message.startswith("[A \\[title\\] with \\\\ slash]"))
        self.assertLessEqual(len(message), 2000)

    def test_truncates_oversized_title(self) -> None:
        entry = FeedEntry(
            "t3_id",
            "x" * 2500,
            "https://www.reddit.com/r/SceneReleases/comments/id/post/",
            datetime.now(timezone.utc),
        )
        self.assertEqual(len(format_entry_message(entry)), 2000)


class RetryAfterTests(unittest.TestCase):
    def test_parses_seconds_and_rounds_up(self) -> None:
        self.assertEqual(parse_retry_after("90.2"), 91)

    def test_parses_http_date(self) -> None:
        now = datetime(2026, 8, 10, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(
            parse_retry_after("Mon, 10 Aug 2026 12:05:00 GMT", now=now),
            300,
        )

    def test_invalid_value_has_no_delay(self) -> None:
        self.assertIsNone(parse_retry_after("not-a-delay"))
        self.assertIsNone(parse_retry_after("inf"))


class FeedClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_sends_conditional_headers_and_handles_not_modified(self) -> None:
        client = RedditFeedClient()
        await client.close()
        transport = AsyncMock()
        transport.get.return_value = httpx.Response(
            304,
            request=httpx.Request("GET", client.feed_url),
        )
        client._client = transport

        response = await client.fetch(
            FeedState(etag='"tag"', last_modified="Mon, 10 Aug 2026 12:00:00 GMT")
        )

        self.assertTrue(response.not_modified)
        headers = transport.get.await_args.kwargs["headers"]
        self.assertEqual(headers["If-None-Match"], '"tag"')
        self.assertEqual(
            headers["If-Modified-Since"],
            "Mon, 10 Aug 2026 12:00:00 GMT",
        )

    async def test_wraps_http_failures(self) -> None:
        client = RedditFeedClient()
        await client.close()
        transport = AsyncMock()
        transport.get.return_value = httpx.Response(
            500,
            request=httpx.Request("GET", client.feed_url),
        )
        client._client = transport

        with self.assertRaises(RedditFeedError):
            await client.fetch(FeedState())

    async def test_raises_rate_limit_error_with_retry_after(self) -> None:
        client = RedditFeedClient()
        await client.close()
        transport = AsyncMock()
        transport.get.return_value = httpx.Response(
            429,
            headers={"Retry-After": "120"},
            request=httpx.Request("GET", client.feed_url),
        )
        client._client = transport

        with self.assertRaises(RedditRateLimitError) as raised:
            await client.fetch(FeedState())

        self.assertEqual(raised.exception.status_code, 429)
        self.assertEqual(raised.exception.retry_after_seconds, 120)

    async def test_treats_blocked_403_as_rate_limit(self) -> None:
        client = RedditFeedClient()
        await client.close()
        transport = AsyncMock()
        transport.get.return_value = httpx.Response(
            403,
            request=httpx.Request("GET", client.feed_url),
        )
        client._client = transport

        with self.assertRaises(RedditRateLimitError) as raised:
            await client.fetch(FeedState())

        self.assertEqual(raised.exception.status_code, 403)
        self.assertIsNone(raised.exception.retry_after_seconds)


class StateTests(unittest.TestCase):
    def test_round_trip_and_bounded_seen_ids(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            state = FeedState(initialized=True, etag='"tag"', last_modified="today")
            state.mark_seen([f"t3_{number}" for number in range(600)])

            save_state(path, state)
            loaded = load_state(path)

        self.assertTrue(loaded.initialized)
        self.assertEqual(len(loaded.seen_ids), 500)
        self.assertEqual(loaded.seen_ids[0], "t3_100")
        self.assertEqual(loaded.etag, '"tag"')

    def test_missing_state_is_uninitialized(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state = load_state(Path(directory) / "missing.json")
        self.assertFalse(state.initialized)
        self.assertEqual(state.seen_ids, [])

    def test_invalid_state_raises_feed_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            path.write_text("not-json", encoding="utf-8")
            with self.assertRaises(RedditFeedError):
                load_state(path)

    def test_non_object_state_raises_feed_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            path.write_text("[]", encoding="utf-8")
            with self.assertRaises(RedditFeedError):
                load_state(path)
