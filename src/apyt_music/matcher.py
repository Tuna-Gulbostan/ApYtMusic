"""Smart track normalization and candidate scoring for YouTube Music & Apple Music."""

from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher
from typing import Sequence

from apyt_music.models import AppleTrack, TrackInfo, YTMTrack

# Variant keywords that indicate non-original/alternate recordings.
VARIANT_PATTERNS: dict[str, re.Pattern[str]] = {
    "remix": re.compile(r"\b(remix|re-?mix|rmx|club mix|dub mix|bootleg|vip mix|rework)\b", re.I),
    "karaoke": re.compile(r"\b(karaoke|sing-?along|in the style of)\b", re.I),
    "acoustic": re.compile(r"\b(acoustic|unplugged)\b", re.I),
    "live": re.compile(r"\b(live(\s+at|\s+in|\s+from|\s+version|\s+session)?|concert|mtv unplugged)\b", re.I),
    "instrumental": re.compile(r"\b(instrumental|backing track)\b", re.I),
    "sped_up": re.compile(r"\b(sped\s*up|speed\s*up|nightcore)\b", re.I),
    "slowed": re.compile(r"\b(slowed(\s*\+?\s*reverb)?|chopped\s*(and|&)\s*screwed)\b", re.I),
    "cover": re.compile(r"\b(cover|tribute|piano version|lullaby|8-?bit|8d\s+audio)\b", re.I),
    "demo": re.compile(r"\b(demo|rehearsal|rough mix)\b", re.I),
    "mashup": re.compile(r"\b(mashup|mash-?up|medley)\b", re.I),
    "acapella": re.compile(r"\b(a\s*cappella|acapella)\b", re.I),
}

# Patterns stripped from titles before matching (editions, features, mastering notes).
_FEAT_PAREN_RE = re.compile(
    r"[\(\[\{]\s*(feat\.?|ft\.?|featuring|with)\b[^\)\]\}]*[\)\]\}]",
    re.I,
)
_FEAT_TRAILING_RE = re.compile(
    r"\s+(feat\.?|ft\.?|featuring)\s+.*$",
    re.I,
)
_METADATA_PAREN_RE = re.compile(
    r"[\(\[\{]\s*(?:"
    r"(?:\d{4}\s+)?remaster(?:ed)?(?:\s+\d{4})?(?:\s+version)?"
    r"|deluxe(?:\s+edition)?"
    r"|super\s+deluxe"
    r"|bonus\s+track"
    r"|explicit|clean"
    r"|official\s+(?:audio|video|music\s+video|lyric\s+video|visualizer)"
    r"|lyrics?"
    r"|audio"
    r"|single\s+version|album\s+version|original\s+mix|radio\s+edit|edit"
    r"|mono|stereo|hi-?res|lossless|dolby\s+atmos"
    r"|anniversary(?:\s+edition)?"
    r"|from\s+[\"']?[^)\]}]+"
    r")\s*[\)\]\}]",
    re.I,
)
_TRAILING_HYPHEN_TAG_RE = re.compile(
    r"\s*[-–—]\s*(?:"
    r"(?:\d{4}\s+)?remaster(?:ed)?(?:\s+\d{4})?"
    r"|single\s+version|album\s+version|radio\s+edit|mono|stereo"
    r"|from\s+.*$"
    r")\s*$",
    re.I,
)
_NON_ALNUM_RE = re.compile(r"[^\w\s]", re.UNICODE)
_MULTI_SPACE_RE = re.compile(r"\s+")
_ARTIST_SPLIT_RE = re.compile(r"\s*(?:,|&|\band\b|\bfeat\.?\b|\bft\.?\b|\bfeaturing\b|\bx\b|/)\s*", re.I)

# Trailing YouTube auto-generated artist channel suffixes (word-boundary safe).
_ARTIST_YT_SUFFIX_RE = re.compile(
    r"(?:"
    r"\s*[-–—]\s*\btopic\b"
    r"|\s*(?:[-–—]\s*)?\bofficial\s+artist\s+channel\b"
    r"|\s*(?:[-–—]\s*)?\bofficial\s+channel\b"
    r"|\s*(?:[-–—]\s*)?\bofficial\b"
    r"|\s*(?:[-–—]\s*)?\bvevo\b"
    r")\s*$",
    re.I,
)

DURATION_TOLERANCE_MS = 6_000
DEFAULT_MIN_SCORE = 0.62


def _fold_unicode(text: str) -> str:
    """Fold unicode diacritics and Turkish dotless-i for consistent comparison."""
    text = text.replace("ı", "i").replace("İ", "i").replace("ß", "ss")
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return stripped.lower()


def extract_variant_flags(text: str) -> set[str]:
    """Return variant tags (remix, live, acoustic, karaoke, etc.) present in text."""
    if not text:
        return set()
    flags: set[str] = set()
    for name, pattern in VARIANT_PATTERNS.items():
        if pattern.search(text):
            flags.add(name)
    return flags


def normalize_title(title: str) -> str:
    """Normalize a song title by removing feat., remastered/edition tags, and punctuation."""
    cleaned = title.strip()
    cleaned = _FEAT_PAREN_RE.sub(" ", cleaned)
    cleaned = _METADATA_PAREN_RE.sub(" ", cleaned)
    cleaned = _TRAILING_HYPHEN_TAG_RE.sub("", cleaned)
    cleaned = _FEAT_TRAILING_RE.sub("", cleaned)
    # Remove any remaining empty brackets
    cleaned = re.sub(r"[\(\[\{]\s*[\)\]\}]", " ", cleaned)
    folded = _fold_unicode(cleaned)
    folded = _NON_ALNUM_RE.sub(" ", folded)
    return _MULTI_SPACE_RE.sub(" ", folded).strip()


def _strip_artist_yt_suffixes(artist: str) -> str:
    """Strip trailing YouTube channel suffixes (- Topic, VEVO, Official...) safely."""
    cleaned = artist.strip()
    while cleaned:
        updated = _ARTIST_YT_SUFFIX_RE.sub("", cleaned).strip()
        if not updated or updated == cleaned:
            break
        cleaned = updated
    return cleaned


def normalize_artist(artist: str) -> str:
    """Normalize an artist name string, stripping YouTube channel suffixes safely."""
    cleaned = _strip_artist_yt_suffixes(artist)
    folded = _fold_unicode(cleaned)
    folded = _NON_ALNUM_RE.sub(" ", folded)
    return _MULTI_SPACE_RE.sub(" ", folded).strip()


def split_artists(artist: str) -> list[str]:
    """Split a multi-artist string into normalized individual artist names."""
    parts = _ARTIST_SPLIT_RE.split(artist.strip())
    result = [normalize_artist(p) for p in parts if p and normalize_artist(p)]
    return result or ([normalize_artist(artist)] if normalize_artist(artist) else [])


def make_normalized_key(title: str, artist: str) -> str:
    """Build a canonical cache & deduplication key from title and artist."""
    primary_artist = split_artists(artist)[0] if split_artists(artist) else normalize_artist(artist)
    return f"{primary_artist}::{normalize_title(title)}"


def parse_duration_to_ms(value: str | int | float | None) -> int:
    """Parse duration string ('3:45', '1:02:10') or seconds/ms int into milliseconds."""
    if value is None:
        return 0
    if isinstance(value, (int, float)):
        val = float(value)
        if val <= 0:
            return 0
        # Values > 36000 are likely already milliseconds (10 hours in seconds = 36000)
        return int(val) if val > 36_000 else int(val * 1000)

    text = str(value).strip()
    if not text:
        return 0
    if text.isdigit():
        num = int(text)
        return num if num > 36_000 else num * 1000
    parts = text.split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return 0
    if len(nums) == 2:
        return (nums[0] * 60 + nums[1]) * 1000
    if len(nums) == 3:
        return (nums[0] * 3600 + nums[1] * 60 + nums[2]) * 1000
    return 0


def _token_similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    seq = SequenceMatcher(None, a, b).ratio()
    tokens_a = set(a.split())
    tokens_b = set(b.split())
    if not tokens_a or not tokens_b:
        return seq
    union = len(tokens_a | tokens_b)
    jaccard = len(tokens_a & tokens_b) / union if union else 0.0
    return 0.65 * seq + 0.35 * jaccard


def _artist_similarity(source_artist: str, cand_artist: str) -> float:
    src_norm = normalize_artist(source_artist)
    cand_norm = normalize_artist(cand_artist)
    if not src_norm or not cand_norm:
        return 0.5  # Unknown artist: neutral

    if src_norm == cand_norm:
        return 1.0

    src_list = split_artists(source_artist)
    cand_list = split_artists(cand_artist)

    # Exact primary artist match is very strong even if featured artists differ
    if src_list and cand_list and src_list[0] == cand_list[0]:
        return 0.96

    # Check best pairwise artist match (handles collaborations listed in different order)
    best_pair = 0.0
    for sa in src_list:
        for ca in cand_list:
            sim = _token_similarity(sa, ca)
            if sim > best_pair:
                best_pair = sim

    full_sim = _token_similarity(src_norm, cand_norm)
    return max(full_sim, best_pair * 0.92)


def _duration_score(source_ms: int, cand_ms: int) -> tuple[float | None, float]:
    """Return (duration_score in [0,1] or None if unavailable, extra_penalty)."""
    if source_ms <= 0 or cand_ms <= 0:
        return None, 0.0

    diff = abs(source_ms - cand_ms)
    if diff <= DURATION_TOLERANCE_MS:
        # Smooth high score within ±6s
        return 1.0 - 0.15 * (diff / DURATION_TOLERANCE_MS), 0.0
    if diff <= 15_000:
        # Moderate drop between 6s and 15s
        ratio = (diff - DURATION_TOLERANCE_MS) / 9_000.0
        return 0.65 - 0.50 * ratio, 0.0
    if diff <= 30_000:
        return 0.10, 0.10
    return 0.0, 0.22


def score_candidate(
    *,
    source_title: str,
    source_artist: str,
    source_duration_ms: int,
    cand_title: str,
    cand_artist: str,
    cand_duration_ms: int,
) -> float:
    """Compute a match confidence score in [0.0, 1.0] for a candidate song."""
    src_t = normalize_title(source_title)
    cand_t = normalize_title(cand_title)
    if not src_t or not cand_t:
        return 0.0

    title_sim = _token_similarity(src_t, cand_t)
    artist_sim = _artist_similarity(source_artist, cand_artist)
    dur_score, dur_penalty = _duration_score(source_duration_ms, cand_duration_ms)

    if dur_score is not None:
        base = 0.45 * title_sim + 0.30 * artist_sim + 0.25 * dur_score
    else:
        base = 0.60 * title_sim + 0.40 * artist_sim

    # Variant penalties: prefer original studio recordings unless requested
    src_variants = extract_variant_flags(source_title)
    cand_variants = extract_variant_flags(cand_title) | extract_variant_flags(cand_artist)

    unwanted = cand_variants - src_variants
    missing_requested = src_variants - cand_variants

    penalty = dur_penalty
    if unwanted:
        penalty += 0.45
    if missing_requested:
        penalty += 0.20

    # Extra guard: reject completely mismatched artist even if title is identical
    if artist_sim < 0.30 and source_artist.strip():
        penalty += 0.35

    return max(0.0, min(1.0, base - penalty))


def select_best_apple_match(
    source: YTMTrack | TrackInfo,
    candidates: Sequence[AppleTrack],
    min_score: float = DEFAULT_MIN_SCORE,
) -> AppleTrack | None:
    """Score Apple Music catalog candidates and return the highest-scoring valid match."""
    src_title = source.title if isinstance(source, YTMTrack) else source.name
    src_artist = source.artist
    src_duration = source.duration_ms
    ytm_vid = source.video_id if isinstance(source, YTMTrack) else ""
    norm_key = make_normalized_key(src_title, src_artist)

    best: AppleTrack | None = None
    best_score = -1.0

    for cand in candidates:
        s = score_candidate(
            source_title=src_title,
            source_artist=src_artist,
            source_duration_ms=src_duration,
            cand_title=cand.title,
            cand_artist=cand.artist,
            cand_duration_ms=cand.duration_ms,
        )
        if s > best_score:
            best_score = s
            best = AppleTrack(
                catalog_id=cand.catalog_id,
                title=cand.title,
                artist=cand.artist,
                album=cand.album,
                duration_ms=cand.duration_ms,
                ytm_video_id=ytm_vid,
                normalized_key=norm_key,
                score=s,
            )

    if best is not None and best_score >= min_score:
        return best
    return None


def select_best_ytm_match(
    source: TrackInfo,
    candidates: Sequence[YTMTrack],
    min_score: float = 0.55,
) -> YTMTrack | None:
    """Score YouTube Music search results and return the best matching song."""
    best: YTMTrack | None = None
    best_score = -1.0

    for cand in candidates:
        s = score_candidate(
            source_title=source.name,
            source_artist=source.artist,
            source_duration_ms=source.duration_ms,
            cand_title=cand.title,
            cand_artist=cand.artist,
            cand_duration_ms=cand.duration_ms,
        )
        if s > best_score:
            best_score = s
            best = cand

    if best is not None and best_score >= min_score:
        return best
    return None
