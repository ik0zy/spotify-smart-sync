"""Tests for the ListenBrainz listen-history helpers (replacing Last.fm)."""

import pytest
import requests

import common
import listenbrainz_sync
import playlist_sync
from common import (
    DEFAULT_USER_AGENT,
    _retry_after_seconds,
    extract_spotify_uri,
    fetch_listenbrainz_listens,
    track_key_variants,
    track_played,
)


# ── helpers ──────────────────────────────────────────────────────────────────

def _listen(ts, artist="Artist", title="Song", artist_names=None, spotify=None, origin=None):
    info = {}
    if artist_names is not None:
        info["artist_names"] = artist_names
    if spotify:
        info["spotify_id"] = spotify
    if origin:
        info["origin_url"] = origin
    return {
        "listened_at": ts,
        "track_metadata": {"artist_name": artist, "track_name": title, "additional_info": info},
    }


class FakeResp:
    def __init__(self, listens, headers=None):
        self._listens = listens
        self.headers = headers or {}

    def json(self):
        return {"payload": {"listens": self._listens}}


@pytest.fixture
def no_sleep(monkeypatch):
    sleeps = []
    monkeypatch.setattr(common.time, "sleep", lambda s: sleeps.append(s))
    return sleeps


# ── extract_spotify_uri ──────────────────────────────────────────────────────

def test_extract_uri_from_url_with_query():
    listen = _listen(1, spotify="https://open.spotify.com/track/ABC123?si=foo")
    assert extract_spotify_uri(listen) == "spotify:track:ABC123"


def test_extract_uri_from_uri():
    assert extract_spotify_uri(_listen(1, spotify="spotify:track:ABC123")) == "spotify:track:ABC123"


def test_extract_uri_falls_back_to_origin_url():
    listen = _listen(1, origin="https://open.spotify.com/track/XYZ789")
    assert extract_spotify_uri(listen) == "spotify:track:XYZ789"


def test_extract_uri_none_for_non_spotify_or_missing():
    assert extract_spotify_uri(_listen(1, origin="https://example.com/x")) is None
    assert extract_spotify_uri({}) is None
    assert extract_spotify_uri({"track_metadata": None}) is None


# ── fetch_listenbrainz_listens ───────────────────────────────────────────────

def test_single_page_fetch(monkeypatch, no_sleep):
    calls = []

    def fake_retry(url, **kwargs):
        calls.append((url, kwargs))
        return FakeResp([
            _listen(1000, "Major Lazer, DJ Snake", "Lean On", ["Major Lazer", "DJ Snake"],
                    spotify="https://open.spotify.com/track/AAA"),
            _listen(1001, "Solo", "Tune"),
        ])

    monkeypatch.setattr(common, "requests_retry", fake_retry)
    keys, uris, count = fetch_listenbrainz_listens("ikOzy", 1000)

    assert count == 2
    assert uris == {"spotify:track:AAA"}
    assert calls[0][1]["params"] == {"count": 1000, "min_ts": 999}
    assert "major lazer - lean on" in keys          # artist_names lead artist
    assert "major lazer dj snake - lean on" in keys  # joined artist_name string
    assert "solo - tune" in keys


def test_multi_page_advances_cursor(monkeypatch, no_sleep):
    pages = [
        [_listen(10, title="A"), _listen(11, title="B")],
        [_listen(12, title="C")],
    ]
    seen = []

    def fake_retry(url, **kwargs):
        seen.append(kwargs["params"]["min_ts"])
        return FakeResp(pages[len(seen) - 1])

    monkeypatch.setattr(common, "requests_retry", fake_retry)
    keys, _, count = fetch_listenbrainz_listens("u", 10, per_page=2)

    assert count == 3
    assert seen == [9, 11]
    assert "artist - c" in keys


def test_non_advancing_cursor_terminates(monkeypatch, no_sleep):
    calls = []

    def fake_retry(url, **kwargs):
        calls.append(1)
        return FakeResp([_listen(5, title="A"), _listen(5, title="B")])

    monkeypatch.setattr(common, "requests_retry", fake_retry)
    _, _, count = fetch_listenbrainz_listens("u", 5, per_page=2)
    assert len(calls) == 2  # second page does not advance -> stop
    assert count == 4


def test_ignores_listens_before_cutoff(monkeypatch, no_sleep):
    monkeypatch.setattr(
        common, "requests_retry",
        lambda url, **kw: FakeResp([_listen(50, title="Old"), _listen(100, title="New")]),
    )
    keys, _, count = fetch_listenbrainz_listens("u", 100)
    assert count == 1
    assert "artist - new" in keys
    assert "artist - old" not in keys


def test_404_raises_helpful_error(monkeypatch, no_sleep):
    def fake_retry(url, **kwargs):
        resp = requests.Response()
        resp.status_code = 404
        raise requests.exceptions.HTTPError("404", response=resp)

    monkeypatch.setattr(common, "requests_retry", fake_retry)
    with pytest.raises(RuntimeError, match="LISTENBRAINZ_USERNAME"):
        fetch_listenbrainz_listens("nobody", 0)


def test_sleeps_per_rate_limit_header(monkeypatch, no_sleep):
    responses = [
        FakeResp([_listen(1), _listen(2)],
                 headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset-In": "7"}),
        FakeResp([]),
    ]
    monkeypatch.setattr(common, "requests_retry", lambda url, **kw: responses.pop(0))
    fetch_listenbrainz_listens("u", 0, per_page=2)
    assert no_sleep == [7]


# ── requests_retry / headers ─────────────────────────────────────────────────

def test_retry_after_falls_back_to_ratelimit_reset_in():
    assert _retry_after_seconds({"X-RateLimit-Reset-In": "9"}, 60) == 9
    assert _retry_after_seconds({"Retry-After": "3", "X-RateLimit-Reset-In": "9"}, 60) == 3


def test_requests_retry_sends_user_agent_and_custom_headers(monkeypatch):
    captured = {}

    class R:
        status_code = 200
        text = "{}"
        headers = {}

        def raise_for_status(self):
            pass

        def json(self):
            return {}

    def fake_get(url, params=None, timeout=None, headers=None):
        captured["headers"] = headers
        return R()

    monkeypatch.setattr(common.requests, "get", fake_get)
    common.requests_retry("https://x.test", headers={"Authorization": "Token t"})
    assert captured["headers"]["User-Agent"] == DEFAULT_USER_AGENT
    assert captured["headers"]["Authorization"] == "Token t"


def test_requests_retry_logs_body_and_fails_fast_on_403(monkeypatch, capsys):
    calls = []

    class R:
        status_code = 403
        text = '{"error": 33, "message": "Pro required"}' + " x" * 400
        headers = {}
        url = "https://x.test/?api_key=SECRET"

        def raise_for_status(self):
            raise requests.exceptions.HTTPError("403", response=self)

    def fake_get(url, params=None, timeout=None, headers=None):
        calls.append(1)
        return R()

    monkeypatch.setattr(common.requests, "get", fake_get)
    with pytest.raises(requests.exceptions.HTTPError):
        common.requests_retry("https://x.test", params={"api_key": "SECRET"})

    out = capsys.readouterr().out
    assert len(calls) == 1
    assert "HTTP 403 from https://x.test" in out
    assert "Pro required" in out
    assert "SECRET" not in out
    assert out.count("x") < 450  # body truncated


# ── track_played / _filter_unplayed ──────────────────────────────────────────

def test_track_played_by_uri_even_when_names_differ():
    assert track_played(["Zzz"], "Other", set(), uri="spotify:track:A", scrobbled_uris={"spotify:track:A"})


def test_track_played_by_names_when_uris_empty_or_different():
    keys = track_key_variants("Artist", "Song")
    assert track_played(["Artist"], "Song", keys)
    assert track_played(["Artist"], "Song", keys, uri="spotify:track:A", scrobbled_uris=set())
    assert track_played(["Artist"], "Song", keys, uri="spotify:track:A", scrobbled_uris={"spotify:track:B"})
    assert not track_played(["Artist"], "Song", set(), uri="spotify:track:A", scrobbled_uris={"spotify:track:B"})


def test_filter_unplayed_backward_compatible_and_uri_aware():
    cache = [
        {"uri": "spotify:track:A", "artists": ["X"], "title": "One"},
        {"uri": "spotify:track:B", "artists": ["Y"], "title": "Two"},
    ]
    assert playlist_sync._filter_unplayed(cache, set()) == ["spotify:track:A", "spotify:track:B"]
    assert playlist_sync._filter_unplayed(cache, set(), {"spotify:track:A"}) == ["spotify:track:B"]
    assert playlist_sync._filter_unplayed(cache, track_key_variants("Y", "Two")) == ["spotify:track:A"]


# ── listenbrainz_sync ────────────────────────────────────────────────────────

def test_fetch_scrobbles_since_handles_naive_and_aware(monkeypatch):
    got = []
    monkeypatch.setattr(
        listenbrainz_sync, "fetch_listenbrainz_listens",
        lambda user, ts: got.append((user, ts)) or (set(), set(), 0),
    )
    listenbrainz_sync.fetch_scrobbles_since("2026-01-01T00:00:00", username="u1")
    listenbrainz_sync.fetch_scrobbles_since("2026-01-01T00:00:00+00:00", username="u2")
    assert got == [("u1", 1767225600), ("u2", 1767225600)]


def test_sync_feed_removes_track_matched_by_uri(monkeypatch, tmp_path):
    state_file = str(tmp_path / "state.json")
    common.save_state(state_file, {
        "mbid": "m1",
        "title": "Weekly",
        "playlist_start": "2026-01-01T00:00:00+00:00",
        "track_cache": [
            {"uri": "spotify:track:A", "artists": ["Totally"], "title": "Different"},
            {"uri": "spotify:track:B", "artists": ["Keep"], "title": "Me"},
        ],
        "current_uris": ["spotify:track:A", "spotify:track:B"],
    })

    monkeypatch.setattr(listenbrainz_sync, "fetch_latest_playlist", lambda u, k: ("m1", "Weekly", []))
    monkeypatch.setattr(
        listenbrainz_sync, "fetch_scrobbles_since",
        lambda since_iso, username=None: (set(), {"spotify:track:A"}, 1),
    )

    removed = []

    class FakeSp:
        def playlist_remove_all_occurrences_of_items(self, pid, items):
            removed.extend(items)

        def playlist_change_details(self, pid, **kw):
            pass

    monkeypatch.setattr(listenbrainz_sync.time, "sleep", lambda *_: None)
    listenbrainz_sync.sync_feed(FakeSp(), "u", "weekly", "pl", state_file, "test")

    assert removed == ["spotify:track:A"]
    assert common.load_state(state_file, require_key="mbid")["current_uris"] == ["spotify:track:B"]
