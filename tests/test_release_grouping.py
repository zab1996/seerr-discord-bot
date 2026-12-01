from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from services.predb_feed import FeedState, PostedGroup, Release, load_state, save_state
from services.release_grouping import (
    format_group_messages,
    group_releases,
    parse_release_name,
)


def rel(release_id: int, name: str, section: str = "TV-HD-X264") -> Release:
    return Release(release_id, name, section, 0, f"/rls/{name}")


class ParseNameTests(unittest.TestCase):
    def test_tv_episode(self) -> None:
        parsed = parse_release_name(
            "The.House.That.Dragons.Built.S03E02.EXTENDED.1080p.BluRay.x264-BRAVERY"
        )
        assert parsed is not None
        self.assertEqual(parsed.title, "The House That Dragons Built")
        self.assertEqual(parsed.subtitle, "S03")
        self.assertEqual(parsed.item_label, "E02")
        self.assertEqual(parsed.variant, "EXTENDED.1080p.BluRay.x264-BRAVERY")

    def test_episode_title_is_stripped_from_variant(self) -> None:
        a = parse_release_name("FBI.S08E21.Long.Shot.CZECH.DUAL.1080p.WEB.H264-SDTV")
        b = parse_release_name("FBI.S08E20.Roleplay.CZECH.DUAL.1080p.WEB.H264-SDTV")
        assert a is not None and b is not None
        self.assertEqual(a.variant, "CZECH.DUAL.1080p.WEB.H264-SDTV")
        self.assertEqual(a.variant, b.variant)
        self.assertEqual(a.key, b.key)

    def test_multi_episode_and_season_pack(self) -> None:
        multi = parse_release_name("Show.S01E01E02.720p.HDTV.x264-GRP")
        pack = parse_release_name("Show.S01.1080p.WEB.h264-GRP")
        assert multi is not None and pack is not None
        self.assertEqual(multi.item_label, "E01-E02")
        self.assertEqual(pack.item_label, "S01")
        self.assertEqual(multi.key, pack.key)

    def test_absolute_episode_numbering(self) -> None:
        a = parse_release_name("Detective.Conan.E0129.MULTi.1080p.WEB.x264-D4KiD")
        b = parse_release_name("Detective.Conan.E0130.MULTi.1080p.WEB.x264-D4KiD")
        assert a is not None and b is not None
        self.assertEqual(a.title, "Detective Conan")
        self.assertEqual(a.item_label, "E129")
        self.assertEqual(a.key, b.key)
        self.assertEqual(a.variant, b.variant)

    def test_movie(self) -> None:
        parsed = parse_release_name("Street.Fighter.2026.iTALiAN.MULTi.1080p.WEB.H264-NTROPiC")
        assert parsed is not None
        self.assertEqual(parsed.title, "Street Fighter")
        self.assertEqual(parsed.subtitle, "2026")

    def test_daily_show_and_unknown_are_ungrouped(self) -> None:
        self.assertIsNone(parse_release_name("Talk.Show.2026.11.30.Guest.720p.WEB.h264-GRP"))
        self.assertIsNone(parse_release_name("Some_Random-Thing"))


class GroupTests(unittest.TestCase):
    def test_interleaved_releases_group_by_show_and_movie(self) -> None:
        releases = [
            rel(1, "Dragons.S03E01.EXTENDED.BDRip.x264-BRAVERY", "TV-X264"),
            rel(2, "Street.Fighter.2026.2160p.WEB.H265-NTROPiC", "X265-HD"),
            rel(3, "Dragons.S03E02.EXTENDED.BDRip.x264-BRAVERY", "TV-X264"),
            rel(4, "Dragons.S03E01.EXTENDED.720p.BluRay.x264-BRAVERY"),
            rel(5, "Street.Fighter.2026.1080p.WEB.H264-NTROPiC", "X264-HD"),
            rel(6, "Other.Thing-GRP"),
        ]
        groups = group_releases(releases)
        self.assertEqual([g.release_ids for g in groups], [[1, 3, 4], [2, 5], [6]])

        tv = format_group_messages(groups[0])
        self.assertEqual(len(tv), 1)
        lines = tv[0].splitlines()
        self.assertEqual(lines[0], "`TV-HD-X264` `TV-X264` **Dragons** S03")
        self.assertTrue(lines[1].startswith("• EXTENDED.BDRip.x264-BRAVERY: [E01]("))
        self.assertIn(" [E02](", lines[1])
        self.assertTrue(lines[2].startswith("• EXTENDED.720p.BluRay.x264-BRAVERY: [E01]("))

        movie = format_group_messages(groups[1])[0].splitlines()
        self.assertEqual(movie[0], "`X264-HD` `X265-HD` **Street Fighter** 2026")
        self.assertTrue(movie[1].startswith("• [2160p.WEB.H265-NTROPiC]("))

        self.assertEqual(
            format_group_messages(groups[2]),
            ["`TV-HD-X264` [Other.Thing-GRP](https://predb.net/rls/Other.Thing-GRP)"],
        )

    def test_large_group_splits_under_limit(self) -> None:
        releases = [
            rel(i, f"Show.S01E{i:02d}.{res}.WEB.h264-GRP")
            for i in range(1, 60)
            for res in ("720p", "1080p", "2160p")
        ]
        releases = [Release(n, r.name, r.section, 0, r.url) for n, r in enumerate(releases, 1)]
        messages = format_group_messages(group_releases(releases)[0], max_length=2000)
        self.assertGreater(len(messages), 1)
        for message in messages:
            self.assertLessEqual(len(message), 2000)
            self.assertTrue(message.startswith("`TV-HD-X264` **Show** S01"))
        self.assertEqual(sum(m.count("](") for m in messages), len(releases))


class MarkPostedTests(unittest.TestCase):
    def test_out_of_order_group_keeps_unposted_ids_pending(self) -> None:
        state = FeedState(last_id=10)
        state.mark_posted([11, 13], batch=[11, 12, 13])
        self.assertEqual(state.last_id, 11)
        self.assertEqual(state.posted_ids, {13})
        state.mark_posted([12], batch=[11, 12, 13])
        self.assertEqual(state.last_id, 13)
        self.assertEqual(state.posted_ids, set())

    def test_posted_ids_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            save_state(path, FeedState(last_id=5, posted_ids={7, 9}))
            raw = json.loads(path.read_text(encoding="utf-8"))
            loaded = load_state(path)
        self.assertEqual(raw, {"last_id": 5, "posted_ids": [7, 9]})
        self.assertEqual(loaded.posted_ids, {7, 9})

    def test_paused_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            save_state(path, FeedState(last_id=5, paused=True))
            self.assertTrue(load_state(path).paused)
            save_state(path, FeedState(last_id=5))
            self.assertFalse(load_state(path).paused)

    def test_groups_round_trip(self) -> None:
        release = rel(3, "Show.S01E01.1080p.WEB.h264-GRP")
        state = FeedState(
            last_id=3,
            groups={"tv|show|1": PostedGroup([42, 43], [release], 1700000000.0)},
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            save_state(path, state)
            loaded = load_state(path)
        group = loaded.groups["tv|show|1"]
        self.assertEqual(group.message_ids, [42, 43])
        self.assertEqual(group.releases, [release])
        self.assertEqual(group.updated_at, 1700000000.0)

    def test_prune_groups(self) -> None:
        release = rel(1, "Show.S01E01.1080p.WEB.h264-GRP")
        state = FeedState(
            groups={
                "old": PostedGroup([1], [release], 0.0),
                "new": PostedGroup([2], [release], 90.0),
            }
        )
        state.prune_groups(now=100.0, max_age=50.0)
        self.assertEqual(list(state.groups), ["new"])


if __name__ == "__main__":
    unittest.main()
