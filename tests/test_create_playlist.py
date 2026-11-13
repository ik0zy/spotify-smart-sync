"""Tests for track matching and query building in create_playlist_from_csv.py."""

from create_playlist_from_csv import (
    artist_matches,
    build_search_queries,
    score_candidate,
)


def _item(name: str, artists: list[str], popularity: int = 50, uri: str = "spotify:track:1"):
    return {
        "id": uri.split(":")[-1],
        "uri": uri,
        "name": name,
        "artists": [{"name": a} for a in artists],
        "popularity": popularity,
        "album": {"name": "Album"},
        "external_urls": {"spotify": f"https://open.spotify.com/track/{uri.split(':')[-1]}"},
    }


def test_artist_matches_avoids_prefix_collisions():
    assert artist_matches("Death", ["Death"]) is True
    assert artist_matches("Death", ["Death Grips"]) is False
    assert artist_matches("Boris", ["Boris"]) is True
    assert artist_matches("Boris", ["Boris Brejcha"]) is False
    assert artist_matches("The Cure", ["The Killers"]) is False


def test_artist_matches_tolerates_punctuation_the_and_slash():
    assert artist_matches("Smashing Pumpkins", ["The Smashing Pumpkins"]) is True
    assert artist_matches("Godspeed You Black Emperor!", ["Godspeed You! Black Emperor"]) is True
    assert artist_matches("R.E.M", ["R.E.M."]) is True
    assert artist_matches("Cat Stevens", ["Yusuf / Cat Stevens"]) is True
    assert artist_matches("At the Drive-In", ["At The Drive In"]) is True


def test_score_prefers_original_over_drumless_and_live():
    orig = _item("Instant Crush (feat. Julian Casablancas)", ["Daft Punk", "Julian Casablancas"], 80)
    drumless = _item("Instant Crush (Drumless Edition) (feat. Julian Casablancas)", ["Daft Punk", "Julian Casablancas"], 40)
    live = _item("Instant Crush - Live", ["Daft Punk"], 30)

    s_orig = score_candidate("Instant Crush", "Daft Punk", orig)
    s_drum = score_candidate("Instant Crush", "Daft Punk", drumless)
    s_live = score_candidate("Instant Crush", "Daft Punk", live)

    assert s_orig is not None and s_orig[0] > 100
    assert s_drum is None  # Drumless rejected outright when not requested
    assert s_live is not None and s_live[0] < s_orig[0]


def test_score_accepts_live_when_explicitly_requested():
    live_track = _item("Caledonia [live at garage Glasgow]", ["Paolo Nutini"], 60)
    scored = score_candidate("Caledonia (Live at Garage Glasgow)", "Paolo Nutini", live_track)
    assert scored is not None
    assert scored[0] > 100  # Not penalized because target contains 'live'


def test_japanese_plus_english_parenthetical_match():
    cand = _item("Just Abandoned My-Self", ["Boris"], 45)
    scored = score_candidate("俺を捨てたところ (Just Abandoned Myself)", "Boris", cand)
    assert scored is not None
    assert scored[1] == "exact"

    queries = build_search_queries("俺を捨てたところ (Just Abandoned Myself)", "Boris")
    assert any("Just Abandoned Myself" in q for q in queries)


def test_radiohead_parenthetical_subtitle_match():
    cand = _item("There, There. (The Boney King of Nowhere.)", ["Radiohead"], 65)
    scored = score_candidate("There, There", "Radiohead", cand)
    assert scored is not None
    assert scored[1] == "exact"


def test_unrelated_track_by_same_artist_is_rejected():
    unrelated = _item("Pink", ["Boris"], 60)
    assert score_candidate("Flood", "Boris", unrelated) is None


def test_period_spacing_variants_match():
    shook_ones = _item("Shook Ones, Pt. II", ["Mobb Deep"], 78)
    result = score_candidate("Shook Ones Pt.II", "Mobb Deep", shook_ones)
    assert result is not None
    score, match_type = result
    assert match_type == "exact"
    assert score > 100

    invalid_litter = _item("Invalid Litter Dept.", ["At the Drive-In"], 55)
    result2 = score_candidate("Invalid Litter Dept.", "At the Drive-In", invalid_litter)
    assert result2 is not None
    assert result2[1] == "exact"
