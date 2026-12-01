from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import httpx

from services.predb_feed import (
    DEFAULT_USER_AGENT,
    FeedState,
    PredbFeedClient,
    PredbFeedError,
    PredbRateLimitError,
    Release,
    escape_markdown,
    format_release_message,
    is_dated_tv_broadcast,
    is_non_english,
    load_state,
    parse_releases,
    parse_retry_after,
    release_url,
    save_state,
    section_matches,
)

DEFAULT_SECTIONS = ("TV-", "X264", "X265", "BLURAY", "UHD", "DVDR", "XVID")


def api_item(
    release_id: int,
    name: str | None = None,
    section: str = "TV-WEB-HD-X264",
    status: int = 0,
    url: str | None = None,
) -> dict:
    name = name or f"Release.{release_id}.1080p.WEB.h264-GRP"
    return {
        "id": release_id,
        "pretime": 1796051241,
        "release": name,
        "section": section,
        "files": 0,
        "size": 0,
        "status": status,
        "reason": "",
        "group": "GRP",
        "genre": "",
        "url": url if url is not None else f"/rls/{name}",
    }


def api_payload(*items: dict, status: str = "success") -> dict:
    return {"status": status, "results": len(items), "page": 1, "data": list(items)}


def paged_client(pages: dict[int, dict], requests: list[httpx.Request]) -> PredbFeedClient:
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        page = int(request.url.params.get("page", "1"))
        if page not in pages:
            return httpx.Response(200, json=api_payload())
        return httpx.Response(200, json=pages[page])

    return PredbFeedClient(transport=httpx.MockTransport(handler), page_delay=0)


class ParsingTests(unittest.TestCase):
    def test_parses_release_fields(self) -> None:
        releases = parse_releases(api_payload(api_item(14631519)))

        self.assertEqual(len(releases), 1)
        release = releases[0]
        self.assertEqual(release.release_id, 14631519)
        self.assertEqual(release.name, "Release.14631519.1080p.WEB.h264-GRP")
        self.assertEqual(release.section, "TV-WEB-HD-X264")
        self.assertEqual(release.status, 0)
        self.assertEqual(release.url, "/rls/Release.14631519.1080p.WEB.h264-GRP")

    def test_skips_malformed_items(self) -> None:
        payload = api_payload(
            api_item(1),
            {"id": "not-an-int", "release": "Bad.Id", "section": "X264"},
            {"id": 2, "release": "", "section": "X264"},
            {"id": 3, "release": "No.Section", "section": ""},
            {"id": True, "release": "Bool.Id", "section": "X264"},
            "not-a-dict",
        )

        releases = parse_releases(payload)

        self.assertEqual([release.release_id for release in releases], [1])

    def test_rejects_api_error_status(self) -> None:
        with self.assertRaises(PredbFeedError):
            parse_releases(api_payload(status="error"))

    def test_rejects_non_object_and_missing_data(self) -> None:
        with self.assertRaises(PredbFeedError):
            parse_releases(["not", "a", "dict"])
        with self.assertRaises(PredbFeedError):
            parse_releases({"status": "success", "data": "nope"})


class SectionFilterTests(unittest.TestCase):
    def test_matches_case_insensitive_prefix(self) -> None:
        self.assertTrue(section_matches("TV-WEB-HD-X264", DEFAULT_SECTIONS))
        self.assertTrue(section_matches("tv-hd-x264", DEFAULT_SECTIONS))
        self.assertTrue(section_matches("x265", DEFAULT_SECTIONS))
        self.assertTrue(section_matches("BLURAY-1080P", DEFAULT_SECTIONS))

    def test_rejects_unlisted_sections(self) -> None:
        self.assertFalse(section_matches("DOCU-HD", DEFAULT_SECTIONS))
        self.assertFalse(section_matches("ANiME-HD", DEFAULT_SECTIONS))
        self.assertFalse(section_matches("MP3", DEFAULT_SECTIONS))

    def test_empty_prefixes_match_nothing(self) -> None:
        self.assertFalse(section_matches("TV-WEB-HD-X264", ()))


class DatedTvBroadcastTests(unittest.TestCase):
    @staticmethod
    def tv(name: str, section: str = "TV-WEB-HD-X264") -> Release:
        return Release(release_id=1, name=name, section=section, status=0, url="")

    def test_skips_dated_sports_in_tv_sections(self) -> None:
        for name in (
            "SIHF.National.League.2026.11.29.Davos.vs.Lugano.720p.WEB.h264-ViCEROYS",
            "Hockeyklubben.2026.11.30.SWEDiSH.720p.WEB.h264-ViCEROYS",
            "Liiga.2026.11.28.SaiPa.vs.Jokerit.FiNNiSH.720p.WEB.h264-ViCEROYS",
        ):
            self.assertTrue(is_dated_tv_broadcast(self.tv(name)), name)

    def test_keeps_episodic_shows(self) -> None:
        for name in (
            "60.Minutes.S59E11.1080p.WEB.h264-DiRT",
            "The.Lowdown.2025.S02E07.GERMAN.DL.720p.WEB.h264-SAUERKRAUT",
            "Psyren.E05.MULTi.1080p.WEB.H264-AMB3R",
            "Show.2026.S01.1080p.WEB.h264-GRP",
        ):
            self.assertFalse(is_dated_tv_broadcast(self.tv(name)), name)

    def test_ignores_non_tv_sections(self) -> None:
        release = self.tv("Some.Movie.2026.11.30.1080p.WEB.H264-GRP", section="X264-HD")
        self.assertFalse(is_dated_tv_broadcast(release))


class NonEnglishTests(unittest.TestCase):
    @staticmethod
    def rel(name: str) -> Release:
        return Release(release_id=1, name=name, section="TV-WEB-HD-X264", status=0, url="")

    def test_skips_language_tagged_releases(self) -> None:
        for name in (
            "Detective.Conan.E0129.MULTi.1080p.WEB.x264-D4KiD",
            "Street.Fighter.2026.iTALiAN.MULTi.1080p.WEB.H264-NTROPiC",
            "Show.S01E02.GERMAN.DL.1080p.WEB.h264-GRP",
            "Some.Movie.2025.FRENCH.720p.BluRay.x264-GRP",
            "Show.S02.NORDiC.1080p.WEB.h264-GRP",
        ):
            self.assertTrue(is_non_english(self.rel(name)), name)

    def test_keeps_english_and_language_words_in_titles(self) -> None:
        for name in (
            "Show.S01E02.1080p.WEB.h264-GRP",
            "The.French.Dispatch.2021.1080p.BluRay.x264-GRP",
            "Danish.Girl.2015.720p.BluRay.x264-GRP",
            "Some.Movie.2026.1080p.WEB.H264-GERMAN",
            "Some_Random-Thing",
        ):
            self.assertFalse(is_non_english(self.rel(name)), name)


class FormattingTests(unittest.TestCase):
    def test_formats_section_link_message(self) -> None:
        release = Release(
            release_id=1,
            name="Release.Name.2026.1080p.WEB.h264-GRP",
            section="TV-WEB-HD-X264",
            status=0,
            url="/rls/Release.Name.2026.1080p.WEB.h264-GRP",
        )

        self.assertEqual(
            format_release_message(release),
            "`TV-WEB-HD-X264` [Release.Name.2026.1080p.WEB.h264-GRP]"
            "(https://predb.net/rls/Release.Name.2026.1080p.WEB.h264-GRP)",
        )

    def test_escapes_label_and_quotes_url(self) -> None:
        release = Release(
            release_id=1,
            name="A [title] with (parens)",
            section="X264",
            status=0,
            url="",
        )

        self.assertEqual(escape_markdown("A [title]"), "A \\[title\\]")
        self.assertEqual(
            release_url(release),
            "https://predb.net/rls/A%20%5Btitle%5D%20with%20%28parens%29",
        )
        message = format_release_message(release)
        self.assertIn("[A \\[title\\] with (parens)]", message)

    def test_truncates_oversized_name(self) -> None:
        release = Release(
            release_id=1,
            name="x" * 2500,
            section="X264",
            status=0,
            url="/rls/x",
        )
        self.assertEqual(len(format_release_message(release)), 2000)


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


class StateTests(unittest.TestCase):
    def test_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            save_state(path, FeedState(last_id=14631519))
            loaded = load_state(path)
            raw = json.loads(path.read_text(encoding="utf-8"))

        self.assertEqual(loaded.last_id, 14631519)
        self.assertEqual(raw, {"last_id": 14631519})

    def test_missing_state_is_uninitialized(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state = load_state(Path(directory) / "missing.json")
        self.assertEqual(state.last_id, 0)

    def test_legacy_reddit_state_is_uninitialized(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            path.write_text(
                json.dumps(
                    {
                        "initialized": True,
                        "seen_ids": ["t3_abc", "t3_def"],
                        "etag": '"tag"',
                        "last_modified": "Mon, 10 Aug 2026 12:00:00 GMT",
                    }
                ),
                encoding="utf-8",
            )
            state = load_state(path)
        self.assertEqual(state.last_id, 0)

    def test_invalid_state_is_uninitialized(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            path.write_text("not-json", encoding="utf-8")
            self.assertEqual(load_state(path).last_id, 0)
            path.write_text('{"last_id": "high"}', encoding="utf-8")
            self.assertEqual(load_state(path).last_id, 0)
            path.write_text('{"last_id": -5}', encoding="utf-8")
            self.assertEqual(load_state(path).last_id, 0)


class FeedClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_fetch_page_sends_user_agent_and_params(self) -> None:
        requests: list[httpx.Request] = []
        client = paged_client({1: api_payload(api_item(5))}, requests)

        releases = await client.fetch_page(1)
        await client.close()

        self.assertEqual([release.release_id for release in releases], [5])
        request = requests[0]
        self.assertEqual(request.headers["user-agent"], DEFAULT_USER_AGENT)
        self.assertEqual(request.url.params["limit"], "100")
        self.assertEqual(request.url.params["page"], "1")

    async def test_rate_limit_error_carries_retry_after(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(429, headers={"Retry-After": "120"})

        client = PredbFeedClient(transport=httpx.MockTransport(handler), page_delay=0)
        with self.assertRaises(PredbRateLimitError) as raised:
            await client.fetch_page(1)
        await client.close()

        self.assertEqual(raised.exception.status_code, 429)
        self.assertEqual(raised.exception.retry_after_seconds, 120)

    async def test_blocked_403_is_rate_limit_without_retry_after(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(403)

        client = PredbFeedClient(transport=httpx.MockTransport(handler), page_delay=0)
        with self.assertRaises(PredbRateLimitError) as raised:
            await client.fetch_page(1)
        await client.close()

        self.assertEqual(raised.exception.status_code, 403)
        self.assertIsNone(raised.exception.retry_after_seconds)

    async def test_server_error_raises_feed_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500)

        client = PredbFeedClient(transport=httpx.MockTransport(handler), page_delay=0)
        with self.assertRaises(PredbFeedError):
            await client.fetch_page(1)
        await client.close()

    async def test_filters_sections_and_skips_nuked(self) -> None:
        requests: list[httpx.Request] = []
        client = paged_client(
            {
                1: api_payload(
                    api_item(10, section="TV-WEB-HD-X264"),
                    api_item(9, section="DOCU-HD"),
                    api_item(8, section="X264", status=2),
                    api_item(7, section="BLURAY-1080P"),
                )
            },
            requests,
        )

        result = await client.fetch_new_releases(last_id=5, sections=DEFAULT_SECTIONS)
        await client.close()

        self.assertEqual(
            [release.release_id for release in result.pending],
            [7, 10],
        )
        self.assertEqual(result.highest_id, 10)

    async def test_stops_pagination_at_last_id(self) -> None:
        requests: list[httpx.Request] = []
        client = paged_client(
            {1: api_payload(api_item(7), api_item(6), api_item(5))},
            requests,
        )

        result = await client.fetch_new_releases(last_id=6, sections=DEFAULT_SECTIONS)
        await client.close()

        self.assertEqual(len(requests), 1)
        self.assertEqual([release.release_id for release in result.pending], [7])

    async def test_pages_back_while_every_item_is_new(self) -> None:
        requests: list[httpx.Request] = []
        client = paged_client(
            {
                1: api_payload(api_item(9), api_item(8)),
                2: api_payload(api_item(7), api_item(6), api_item(5)),
            },
            requests,
        )

        result = await client.fetch_new_releases(last_id=6, sections=DEFAULT_SECTIONS)
        await client.close()

        self.assertEqual(len(requests), 2)
        self.assertEqual(
            [release.release_id for release in result.pending],
            [7, 8, 9],
        )
        self.assertEqual(result.highest_id, 9)

    async def test_pagination_capped_at_five_pages(self) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            page = int(request.url.params.get("page", "1"))
            base = 1000 - page * 10
            return httpx.Response(
                200,
                json=api_payload(api_item(base), api_item(base - 1), api_item(base - 2)),
            )

        client = PredbFeedClient(transport=httpx.MockTransport(handler), page_delay=0)
        result = await client.fetch_new_releases(last_id=1, sections=DEFAULT_SECTIONS)
        await client.close()

        self.assertEqual(len(requests), 5)
        self.assertEqual([request.url.params["page"] for request in requests],
                         ["1", "2", "3", "4", "5"])
        self.assertEqual(result.highest_id, 990)

    async def test_first_run_fetches_only_first_page(self) -> None:
        requests: list[httpx.Request] = []
        client = paged_client(
            {1: api_payload(api_item(9), api_item(8), api_item(7))},
            requests,
        )

        result = await client.fetch_new_releases(last_id=0, sections=DEFAULT_SECTIONS)
        await client.close()

        self.assertEqual(len(requests), 1)
        self.assertEqual([release.release_id for release in result.pending], [7, 8, 9])
        self.assertEqual(result.highest_id, 9)

    async def test_empty_page_stops_pagination(self) -> None:
        requests: list[httpx.Request] = []
        client = paged_client(
            {1: api_payload(api_item(9), api_item(8)), 2: api_payload()},
            requests,
        )

        result = await client.fetch_new_releases(last_id=1, sections=DEFAULT_SECTIONS)
        await client.close()

        self.assertEqual(len(requests), 2)
        self.assertEqual([release.release_id for release in result.pending], [8, 9])

    async def test_duplicate_ids_across_pages_are_posted_once(self) -> None:
        requests: list[httpx.Request] = []
        client = paged_client(
            {
                1: api_payload(api_item(9), api_item(8)),
                2: api_payload(api_item(8), api_item(7)),
            },
            requests,
        )

        result = await client.fetch_new_releases(last_id=1, sections=DEFAULT_SECTIONS)
        await client.close()

        self.assertEqual([release.release_id for release in result.pending], [7, 8, 9])


if __name__ == "__main__":
    unittest.main()
