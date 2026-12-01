"""Group scene releases of the same show season or movie into one message."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from services.predb_feed import Release, escape_markdown, format_release_message, release_url

MAX_MESSAGE_LENGTH = 2000

# Show.Name.S03E01.Tags-GRP, Show.Name.S03E01E02..., Show.Name.S03.Tags-GRP (season pack)
_TV_PATTERN = re.compile(
    r"^(?P<title>.+?)[._ ]S(?P<season>\d{1,3})"
    r"(?P<episode>(?:[-._]?E\d{1,4})+)?"
    r"[._ ](?P<rest>.+)$",
    re.IGNORECASE,
)
# Show.Name.E0129.Tags-GRP -- absolute episode numbering, no season (anime etc.)
_ABSOLUTE_EPISODE_PATTERN = re.compile(
    r"^(?P<title>.+?)[._ ](?P<episode>E\d{1,4}(?:[-._]?E\d{1,4})*)[._ ](?P<rest>.+)$",
    re.IGNORECASE,
)
# Movie.Name.2026.Tags-GRP (but not daily shows like Show.2026.11.30.Tags-GRP)
_MOVIE_PATTERN = re.compile(
    r"^(?P<title>.+?)[._ ](?P<year>(?:19|20)\d{2})[._ ](?P<rest>(?!\d{2}[._ ]\d{2}[._ ]).+)$"
)
_EPISODE_NUMBER = re.compile(r"E(\d{1,4})", re.IGNORECASE)
# First token of the "tags" part of a name; anything before it is an episode title.
_TAG_TOKEN = re.compile(
    r"^(?:\d{3,4}[pi]|[248]K|UHD|HDR\d*|DV|DoVi|WEB(?:-?DL|-?Rip)?|WEBRip|AMZN|NF|DSNP|HMAX|ATVP|"
    r"BluRay|BDRip|BRRip|BD|HDTV|PDTV|DVDRip|DVDR|DVD|XviD|[xh]\.?26[45]|HEVC|AVC|"
    r"EXTENDED|UNCUT|UNRATED|REMASTERED|DC|IMAX|PROPER|REPACK|RERIP|REAL|INTERNAL|LIMITED|"
    r"DUAL|MULTi|SUBBED|DUBBED|NORDiC|CZECH|SLOVAK|POLISH|GERMAN|FRENCH|TRUEFRENCH|iTALiAN|"
    r"SPANiSH|DUTCH|FLEMISH|SWEDiSH|DANiSH|NORWEGiAN|FiNNiSH|HUNGARiAN|RUSSiAN|JAPANESE|KOREAN|"
    r"CHiNESE|PORTUGUESE|TURKiSH|HEBREW|GREEK|ROMANiAN|BULGARiAN|CROATiAN|SERBiAN|UKRAiNiAN)(?:-|$)",
    re.IGNORECASE,
)


def _strip_episode_title(rest: str) -> str:
    tokens = re.split(r"[._ ]", rest)
    for index, token in enumerate(tokens):
        if _TAG_TOKEN.match(token):
            return ".".join(tokens[index:])
    return rest


@dataclass(frozen=True)
class ParsedName:
    key: tuple[str, ...]
    title: str
    subtitle: str  # "S03" or "2026"
    variant: str  # e.g. "EXTENDED.1080p.BluRay.x264-BRAVERY"
    item_label: str  # per-link label inside a variant: "E01", "S03", ...
    sort_key: tuple[int, ...]


@dataclass
class ReleaseGroup:
    title: str
    subtitle: str
    key: str | None = None  # None for releases whose names could not be parsed
    releases: list[Release] = field(default_factory=list)
    parsed: list[ParsedName | None] = field(default_factory=list)

    @property
    def release_ids(self) -> list[int]:
        return [release.release_id for release in self.releases]


def parse_release_name(name: str) -> ParsedName | None:
    """Split a scene release name into a grouping key and display pieces."""
    match = _TV_PATTERN.match(name)
    if match:
        title = _clean_title(match.group("title"))
        season = int(match.group("season"))
        episode_text = match.group("episode") or ""
        episodes = [int(number) for number in _EPISODE_NUMBER.findall(episode_text)]
        if episodes:
            item_label = "-".join(f"E{number:02d}" for number in episodes)
        else:
            item_label = f"S{season:02d}"
        return ParsedName(
            key=("tv", title.casefold(), str(season)),
            title=title,
            subtitle=f"S{season:02d}",
            variant=_strip_episode_title(match.group("rest")),
            item_label=item_label,
            sort_key=tuple(episodes) if episodes else (0,),
        )
    match = _ABSOLUTE_EPISODE_PATTERN.match(name)
    if match:
        title = _clean_title(match.group("title"))
        episodes = [int(number) for number in _EPISODE_NUMBER.findall(match.group("episode"))]
        return ParsedName(
            key=("tv", title.casefold(), "absolute"),
            title=title,
            subtitle="",
            variant=_strip_episode_title(match.group("rest")),
            item_label="-".join(f"E{number:02d}" for number in episodes),
            sort_key=tuple(episodes),
        )
    match = _MOVIE_PATTERN.match(name)
    if match:
        title = _clean_title(match.group("title"))
        year = match.group("year")
        return ParsedName(
            key=("movie", title.casefold(), year),
            title=title,
            subtitle=year,
            variant=match.group("rest"),
            item_label=match.group("rest"),
            sort_key=(0,),
        )
    return None


def _clean_title(raw: str) -> str:
    return re.sub(r"[._]+", " ", raw).strip()


def group_releases(releases: list[Release]) -> list[ReleaseGroup]:
    """Group releases by show season / movie, ordered by each group's first release."""
    groups: dict[tuple[str, ...], ReleaseGroup] = {}
    ordered: list[ReleaseGroup] = []
    for release in sorted(releases, key=lambda item: item.release_id):
        parsed = parse_release_name(release.name)
        if parsed is None:
            group = ReleaseGroup(title=release.name, subtitle="")
            ordered.append(group)
        else:
            group = groups.get(parsed.key)
            if group is None:
                group = ReleaseGroup(
                    title=parsed.title,
                    subtitle=parsed.subtitle,
                    key="|".join(parsed.key),
                )
                groups[parsed.key] = group
                ordered.append(group)
        group.releases.append(release)
        group.parsed.append(parsed)
    return ordered


def format_group_messages(
    group: ReleaseGroup, *, max_length: int = MAX_MESSAGE_LENGTH
) -> list[str]:
    """Render a group as one or more Discord messages (each <= max_length)."""
    if len(group.releases) == 1 or any(parsed is None for parsed in group.parsed):
        return [
            format_release_message(release, max_length=max_length)
            for release in group.releases
        ]

    sections = sorted({release.section for release in group.releases})
    header = " ".join(f"`{section}`" for section in sections)
    header += f" **{escape_markdown(group.title)}** {group.subtitle}".rstrip()
    header = header[:max_length]

    variants: dict[str, list[tuple[ParsedName, Release]]] = {}
    for parsed, release in zip(group.parsed, group.releases):
        assert parsed is not None
        variants.setdefault(parsed.variant, []).append((parsed, release))

    lines: list[str] = []
    for variant, items in variants.items():
        items.sort(key=lambda pair: (pair[0].sort_key, pair[1].release_id))
        links = [
            f"[{escape_markdown(parsed.item_label)}]({release_url(release)})"
            for parsed, release in items
        ]
        if len(items) == 1 and items[0][0].item_label == variant:
            # Movies: the variant itself is the link label.
            lines.append(f"• {links[0]}")
        else:
            lines.extend(_wrap_links(f"• {escape_markdown(variant)}:", links, max_length))

    return _pack_lines(header, lines, max_length)


def _wrap_links(prefix: str, links: list[str], max_length: int) -> list[str]:
    lines: list[str] = []
    current = prefix
    for link in links:
        candidate = f"{current} {link}"
        if len(candidate) > max_length and current != prefix:
            lines.append(current)
            current = f"{prefix} {link}"
        else:
            current = candidate
        current = current[:max_length]
    lines.append(current)
    return lines


def _pack_lines(header: str, lines: list[str], max_length: int) -> list[str]:
    messages: list[str] = []
    current = header
    for line in lines:
        candidate = f"{current}\n{line}"
        if len(candidate) > max_length:
            messages.append(current)
            current = f"{header}\n{line}"[:max_length]
        else:
            current = candidate
    messages.append(current)
    return messages
