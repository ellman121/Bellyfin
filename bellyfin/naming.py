"""File-name tidying: clean video names and canonical subtitle names.

No file system access, so these are easy to test.

    clean_video_stem("video file [2010]dvdrip")        -> "video file (2010)"
    clean_video_stem("Blade.Runner.2049.2017.1080p")   -> "Blade Runner 2049 (2017)"
    subtitle_name("video file (2010)", "ja", [], "srt") -> "video file (2010).ja.srt"
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import date

WORD_RE = re.compile(r"[a-z0-9]+")
TOKEN_RE = re.compile(r"[A-Za-z0-9']+")
EPISODE_RE = re.compile(r"^s\d{1,2}e\d{1,3}$")
YEAR_RE = re.compile(r"(?<![0-9])(?:19|20)[0-9]{2}(?![0-9])")
RESOLUTION_RE = re.compile(r"^\d{3,4}[pi]$")

# Release/rip noise: everything from the first of these onwards is dropped.
JUNK = frozenset(
    {
        "dvdrip",
        "dvd",
        "dvdscr",
        "bdrip",
        "brrip",
        "bluray",
        "blu",
        "webrip",
        "webdl",
        "web",
        "hdtv",
        "hdrip",
        "remux",
        "4k",
        "uhd",
        "hdr",
        "hdr10",
        "dv",
        "sdr",
        "10bit",
        "8bit",
        "x264",
        "x265",
        "h264",
        "h265",
        "hevc",
        "avc",
        "xvid",
        "divx",
        "mpeg2",
        "aac",
        "ac3",
        "eac3",
        "dts",
        "ddp",
        "dd5",
        "truehd",
        "atmos",
        "flac",
        "mp3",
        "proper",
        "repack",
        "internal",
        "limited",
        "multi",
        "dual",
        "subbed",
        "dubbed",
    }
)
EDITIONS = {
    "extended": "Extended",
    "unrated": "Unrated",
    "uncut": "Uncut",
    "remastered": "Remastered",
    "theatrical": "Theatrical",
}
DIRECTORS = frozenset({"directors", "director's"})  # followed by "cut"
SUBTITLE_FLAGS = {"forced": "forced", "sdh": "sdh", "cc": "sdh"}
# ISO 639-1 code -> spellings seen in file names. Two-letter codes that are also
# everyday English words (no, hi, it, he) are left out: a subtitle named
# "Movie - No Subs.srt" isn't Norwegian.
LANGUAGES = {
    "en": ("en", "eng", "english"),
    "ja": ("ja", "jp", "jpn", "japanese"),
    "de": ("de", "ger", "deu", "german", "deutsch"),
    "fr": ("fr", "fre", "fra", "french"),
    "es": ("es", "spa", "spanish", "espanol"),
    "it": ("ita", "italian"),
    "nl": ("nl", "dut", "nld", "dutch"),
    "pt": ("pt", "por", "portuguese"),
    "ru": ("ru", "rus", "russian"),
    "zh": ("zh", "chi", "zho", "chinese"),
    "ko": ("ko", "kor", "korean"),
    "sv": ("sv", "swe", "swedish"),
    "da": ("da", "dan", "danish"),
    "no": ("nor", "norwegian"),
    "fi": ("fi", "fin", "finnish"),
    "pl": ("pl", "pol", "polish"),
    "tr": ("tr", "tur", "turkish"),
    "ar": ("ar", "ara", "arabic"),
    "he": ("heb", "hebrew"),
    "hi": ("hin", "hindi"),
}
LANGUAGE_ALIASES = {
    alias: code for code, aliases in LANGUAGES.items() for alias in aliases
}


def words(name: str) -> set[str]:
    return set(WORD_RE.findall(name.lower()))


def is_episode(name: str) -> bool:
    return any(EPISODE_RE.match(w) for w in WORD_RE.findall(name.lower()))


# --------------------------------------------------------------------------- videos


def clean_video_stem(stem: str, max_year: int | None = None) -> str:
    """Return "Title (Year)" (plus " - Edition" if one is named), or stem unchanged.

    Years after max_year (default: next year) aren't years but part of the
    title. Episodes (S01E02) are never renamed: their naming carries more
    structure than this heuristic understands.
    """
    if is_episode(stem):
        return stem
    if max_year is None:
        max_year = date.today().year + 1
    years = [
        m
        for m in YEAR_RE.finditer(stem)
        if m.start() > 0 and int(m.group()) <= max_year
    ]
    # Prefer a bracketed year; otherwise the last one ("Blade Runner 2049 2017").
    bracketed = [m for m in years if stem[m.start() - 1] in "(["]
    year = next(
        (m for m in reversed(bracketed or years) if _tidy_title(stem[: m.start()])),
        None,
    )

    if year:
        title_raw, rest = stem[: year.start()], stem[year.end() :]
    else:
        cut = _first_noise(stem)
        title_raw, rest = stem[:cut], stem[cut:]
    title = _tidy_title(title_raw)
    if not title:
        return stem
    new = title + (f" ({year.group()})" if year else "")
    edition = _edition(rest)
    if edition:
        new += f" - {edition}"
    return new


def _tidy_title(raw: str) -> str:
    t = re.sub(r"^\s*(\[[^\]]*\]\s*)+", "", raw)  # leading [Release Group] tags
    if " " not in t.strip():
        t = re.sub(r"[._]+", " ", t)  # Dotted.Release.Names
    t = re.sub(r"[\s\-_.\[(]+$", "", t)  # trailing separators and open brackets
    return re.sub(r"\s{2,}", " ", t).strip()


def _first_noise(stem: str) -> int:
    """Index where release noise or an edition starts, or len(stem)."""
    for m in TOKEN_RE.finditer(stem):
        token = m.group().lower()
        if m.start() == 0:
            continue
        if (
            token in JUNK
            or token in EDITIONS
            or token in DIRECTORS
            or RESOLUTION_RE.match(token)
        ):
            return m.start()
    return len(stem)


def _edition(rest: str) -> str | None:
    tokens = [t.lower() for t in TOKEN_RE.findall(rest)]
    for i, token in enumerate(tokens):
        if token in EDITIONS:
            return EDITIONS[token]
        if token in DIRECTORS and "cut" in tokens[i + 1 : i + 2]:
            return "Director's Cut"
    return None


# --------------------------------------------------------------------------- subtitles


def subtitle_tags(sub_stem: str, video_stem: str) -> tuple[str | None, list[str]]:
    """Language code and flags (forced, sdh) from the words a subtitle name adds.

    Only words not already in the video's name count, so "The English
    Patient[English].srt" is English once, not because of the title.
    """
    extra = Counter(WORD_RE.findall(sub_stem.lower())) - Counter(
        WORD_RE.findall(video_stem.lower())
    )
    language: str | None = None
    flags: list[str] = []
    for token in WORD_RE.findall(sub_stem.lower()):
        if extra[token] <= 0:
            continue
        extra[token] -= 1
        if language is None and token in LANGUAGE_ALIASES:
            language = LANGUAGE_ALIASES[token]
        elif token in SUBTITLE_FLAGS and SUBTITLE_FLAGS[token] not in flags:
            flags.append(SUBTITLE_FLAGS[token])
    return language, flags


def subtitle_name(
    video_stem: str,
    language: str | None,
    flags: list[str],
    ext: str,
    untagged_language: str = "en",
) -> str:
    """Canonical subtitle file name, e.g. "Title (2010).ja.forced.srt".

    The untagged language gets no language tag: "Title (2010).srt".
    """
    parts = [video_stem]
    if language and language != untagged_language:
        parts.append(language)
    parts += flags
    return ".".join(parts) + "." + ext
