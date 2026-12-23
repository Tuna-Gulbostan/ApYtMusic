"""Tests for smart track normalization, variant penalties, and duration scoring."""

from apyt_music.matcher import (
    make_normalized_key,
    normalize_artist,
    normalize_title,
    parse_duration_to_ms,
    score_candidate,
    select_best_apple_match,
    select_best_ytm_match,
)
from apyt_music.models import AppleTrack, TrackInfo, YTMTrack


def test_normalize_title_strips_feat_and_remaster_tags() -> None:
    assert normalize_title("Get Lucky (feat. Pharrell Williams) [Radio Edit]") == "get lucky"
    assert normalize_title("Bohemian Rhapsody - Remastered 2011") == "bohemian rhapsody"
    assert normalize_title("Instant Crush feat. Julian Casablancas") == "instant crush"
    assert normalize_title("Hotel California (2013 Remaster)") == "hotel california"


def test_normalize_handles_turkish_and_diacritics() -> None:
    assert normalize_title("İSTANBUL'da Sonbahar") == "istanbul da sonbahar"
    assert make_normalized_key("Şımarık", "Tarkan") == "tarkan::simarik"
    assert make_normalized_key("Simarik", "Tarkan") == "tarkan::simarik"


def test_studio_original_beats_remix_karaoke_acoustic_and_live() -> None:
    source = YTMTrack(
        video_id="vid_orig",
        title="Blinding Lights",
        artist="The Weeknd",
        duration_ms=200_000,
    )
    candidates = [
        AppleTrack("101", "Blinding Lights (Remix)", "The Weeknd", duration_ms=201_000),
        AppleTrack("102", "Blinding Lights (Karaoke Version)", "Pro Karaoke Band", duration_ms=200_000),
        AppleTrack("103", "Blinding Lights (Acoustic)", "The Weeknd", duration_ms=199_000),
        AppleTrack("104", "Blinding Lights (Live at SoFi)", "The Weeknd", duration_ms=203_000),
        AppleTrack("105", "Blinding Lights", "The Weeknd", duration_ms=202_000),
    ]
    best = select_best_apple_match(source, candidates)
    assert best is not None
    assert best.catalog_id == "105"
    assert best.score > 0.90


def test_explicit_variant_in_source_prefers_matching_variant() -> None:
    source = YTMTrack(
        video_id="vid_live",
        title="Hotel California (Live on MTV, 1994)",
        artist="Eagles",
        duration_ms=432_000,
    )
    candidates = [
        AppleTrack("201", "Hotel California", "Eagles", duration_ms=391_000),
        AppleTrack("202", "Hotel California (Live on MTV, 1994)", "Eagles", duration_ms=430_000),
    ]
    best = select_best_apple_match(source, candidates)
    assert best is not None
    assert best.catalog_id == "202"


def test_duration_tolerance_six_seconds() -> None:
    within = score_candidate(
        source_title="Time",
        source_artist="Pink Floyd",
        source_duration_ms=413_000,
        cand_title="Time (2011 Remastered Version)",
        cand_artist="Pink Floyd",
        cand_duration_ms=418_000,  # +5s, within ±6s tolerance
    )
    way_off = score_candidate(
        source_title="Time",
        source_artist="Pink Floyd",
        source_duration_ms=413_000,
        cand_title="Time",
        cand_artist="Pink Floyd",
        cand_duration_ms=180_000,  # >3 min off
    )
    assert within > 0.92
    assert within - way_off > 0.35


def test_rejects_wrong_artist_even_with_identical_title() -> None:
    source = YTMTrack(
        video_id="vid_x",
        title="Dreams",
        artist="Fleetwood Mac",
        duration_ms=257_000,
    )
    candidates = [
        AppleTrack("301", "Dreams", "The Cranberries", duration_ms=256_000),
    ]
    assert select_best_apple_match(source, candidates) is None


def test_select_best_ytm_match_avoids_cover() -> None:
    playing = TrackInfo(
        name="Nude",
        artist="Radiohead",
        duration_ms=255_000,
        player_state="Playing",
    )
    candidates = [
        YTMTrack("cov1", "Nude (Acoustic Cover)", "Random Artist", duration_ms=254_000),
        YTMTrack("orig1", "Nude", "Radiohead", duration_ms=255_000),
    ]
    best = select_best_ytm_match(playing, candidates)
    assert best is not None
    assert best.video_id == "orig1"


def test_parse_duration_to_ms() -> None:
    assert parse_duration_to_ms("3:45") == 225_000
    assert parse_duration_to_ms("1:02:10") == 3_730_000
    assert parse_duration_to_ms(210) == 210_000
    assert parse_duration_to_ms(210_000) == 210_000
    assert parse_duration_to_ms(None) == 0


def test_normalize_artist_strips_youtube_channel_suffixes_safely() -> None:
    assert normalize_artist("Pink Floyd - Topic") == "pink floyd"
    assert normalize_artist("Yalın – Topic") == "yalin"
    assert normalize_artist("Adele VEVO") == "adele"
    assert normalize_artist("Daft Punk - VEVO") == "daft punk"
    assert normalize_artist("Tarkan Official Artist Channel") == "tarkan"
    assert normalize_artist("Coldplay Official Channel") == "coldplay"
    assert normalize_artist("Radiohead Official") == "radiohead"
    assert normalize_artist("Queen - Official - Topic") == "queen"

    # Word-boundary & legitimate artist name safety
    assert normalize_artist("Hot Topic") == "hot topic"
    assert normalize_artist("Revocation") == "revocation"
    assert normalize_artist("The Official Charts") == "the official charts"
    assert normalize_artist("Official") == "official"

    # Matching works seamlessly across "- Topic" / "VEVO" vs clean Apple Music artist
    source = YTMTrack(
        video_id="vid_topic",
        title="Time",
        artist="Pink Floyd - Topic",
        duration_ms=413_000,
    )
    candidates = [
        AppleTrack("901", "Time", "Pink Floyd", duration_ms=414_000),
    ]
    best = select_best_apple_match(source, candidates)
    assert best is not None
    assert best.catalog_id == "901"
    assert best.score > 0.95
