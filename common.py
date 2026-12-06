"""
common.py
Shared helpers for the Smart Spotify Sync scripts.

Holds everything that used to be copy-pasted across playlist_sync.py,
listenbrainz_sync.py and backup_library.py: string normalisation, HTTP
retry policy, Spotify auth, state persistence, and track matching.
"""

import hashlib
import json
import os
import random
import re
import time
import unicodedata
from datetime import datetime, timedelta, timezone

import requests
import spotipy


# ── string normalisation ─────────────────────────────────────────────────────

def normalise(text: str) -> str:
    """Lower-case, strip accents, collapse whitespace, remove punctuation."""
    if not text:
        return ""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = text.lower()
    text = re.sub(r"[^\w\s]", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def standardise_track_key(artist: str, title: str) -> str:
    """Return a canonical 'artist - title' key for matching.

    This is the single-canonical-key form.  Prefer
    :func:`track_key_variants` for matching, which also tolerates
    differences in how a track is described by each provider.
    """
    return f"{normalise(artist)} - {normalise(title)}"


# ── track matching ───────────────────────────────────────────────────────────

# Words that mark a parenthetical/bracketed section or a title suffix as
# metadata rather than part of the song's identity.
_NOISE_WORD = (
    r"(?:remaster(?:ed)?|re-?master|deluxe|bonus|expanded|anniversary|"
    r"edition|version|live|single|radio\s*edit|mono|stereo|acoustic|"
    r"instrumental|demo|mix(?:ed)?|re-?mix|edit|feat\.?|featuring|ft\.?|with)"
)
_NOISE_GROUP_RE = re.compile(
    rf"(?i)\s*[\(\[][^)\]]*\b{_NOISE_WORD}\b[^)\]]*[\)\]]"
)
_NOISE_SUFFIX_RE = re.compile(rf"(?i)\s+[-–—]\s+[^-–—]*{_NOISE_WORD}[^-–—]*$")
# Any bracketed section, but only one preceded by whitespace — a leading
# bracket is part of the title ("(I Can't Get No) Satisfaction").
_ANY_GROUP_RE = re.compile(r"(?i)\s+[\(\[][^)\]]*[\)\]]")
_FEATURE_RE = re.compile(r"(?i)^(.*?)\s*[\(\[]?\s*(?:feat\.?|featuring|ft\.?)\s")


def title_variants(title: str) -> list[str]:
    """Return the raw title plus de-noised forms of it.

    Spotify frequently carries '(feat. X)', '(Remastered 2011)' or
    '- Single Version' while Last.fm reports the plain name.  Emitting
    both sides of that comparison is what makes cross-provider matching
    reliable.  Non-noise subtitles such as '(Imagine That)' are dropped
    by the third variant.
    """
    out = [title]

    stripped = _NOISE_GROUP_RE.sub("", title or "")
    stripped = _NOISE_SUFFIX_RE.sub("", stripped).strip()
    if stripped and stripped != title:
        out.append(stripped)

    bare = _ANY_GROUP_RE.sub("", title or "").strip()
    if bare and bare not in out:
        out.append(bare)

    return out


def artist_variants(artists: list[str] | str) -> list[str]:
    """Return candidate artist strings for matching.

    Accepts either a Spotify artist list or a single Last.fm artist
    string.  For a list, the full comma-join and the lead artist are
    both offered, because Last.fm writes collaborations either way
    ('A, B' on some responses, 'A feat. B' on others).  For a string,
    the portion before a 'feat.' marker and the portion before the
    first comma are added.
    """
    if isinstance(artists, str):
        parts = [artists]
    else:
        parts = [a for a in (artists or []) if a]

    if not parts:
        return []

    out = [", ".join(parts)]

    # Last.fm: 'Main Artist feat. Someone' -> 'Main Artist'
    single = parts[0]
    feature_match = _FEATURE_RE.match(single)
    if feature_match:
        main = feature_match.group(1).strip(" ,;-")
        if main and main != single:
            out.append(main)

    # A list longer than one entry, or a comma-joined string: offer the
    # lead artist on its own so 'A feat. B' style scrobbles still match.
    if len(parts) > 1:
        out.append(parts[0])
    elif "," in single and "&" not in single:
        out.append(single.split(",")[0].strip())

    return list(dict.fromkeys(out))


def track_key_variants(artists: list[str] | str, title: str) -> set[str]:
    """Return every 'artist - title' key this track may be known by.

    Applied to *both* the Spotify side and the Last.fm side, so a track
    counts as played when any of its keys appears in the scrobbled set.
    Matching is deliberately permissive: a false positive drops a track
    from the neglected playlist slightly early, whereas a false negative
    is the bug this replaces -- the track never leaves at all.
    """
    return {
        f"{normalise(artist)} - {normalise(title_variant)}"
        for artist in artist_variants(artists)
        for title_variant in title_variants(title or "")
    }


def track_played(
    artists: list[str] | str,
    title: str,
    scrobbled: set[str],
    uri: str | None = None,
    scrobbled_uris: set[str] | None = None,
) -> bool:
    """True when this track matches either a played Spotify URI or any
    variant key in the scrobbled set."""
    if uri and scrobbled_uris and uri in scrobbled_uris:
        return True
    return bool(track_key_variants(artists, title) & scrobbled)


# ── HTTP retry policy ────────────────────────────────────────────────────────

# Statuses worth retrying: rate limits, timeouts, and transient server errors.
# 408 Request Timeout, 429 Too Many Requests, 500/502/503/504 server errors.
RETRYABLE_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})

MAX_HTTP_RETRIES = 5
MAX_HTTP_RETRY_WAIT = 30  # seconds per backoff step — keeps CI jobs bounded

DEFAULT_USER_AGENT = "SpotifySmartSync/1.0 (+https://github.com/ik0zy/spotify-smart-sync)"


def _backoff_wait(attempt: int, headers=None, default: int | None = None) -> int:
    """Exponential backoff with jitter, honouring Retry-After when present.

    Base is 2**attempt (2, 4, 8, 16 …) plus up to 1s of jitter, capped at
    MAX_HTTP_RETRY_WAIT.  When the server sends Retry-After, the wait is
    raised to that value (also capped) so 429/503 backpressure is obeyed.
    """
    base = min(2**attempt + random.uniform(0, 1), MAX_HTTP_RETRY_WAIT)
    if headers:
        try:
            raw = (
                (headers.get("Retry-After") or headers.get("X-RateLimit-Reset-In"))
                if hasattr(headers, "get")
                else None
            )
        except Exception:
            raw = None
        if raw is not None:
            retry_after = _retry_after_seconds(headers, MAX_HTTP_RETRY_WAIT)
            base = max(base, min(retry_after, MAX_HTTP_RETRY_WAIT))
            return int(base)
    if default is not None:
        return int(max(base, min(default, MAX_HTTP_RETRY_WAIT)))
    return int(base)


def requests_retry(
    url: str,
    params: dict | None = None,
    data: dict | None = None,
    method: str = "GET",
    timeout: int = 30,
    max_retries: int = MAX_HTTP_RETRIES,
    expect_json: bool = False,
    headers: dict | None = None,
) -> requests.Response:
    """Execute an HTTP request with automatic retries on timeouts,
    connection errors, rate limits (429), and 5xx server errors.

    Retries up to *max_retries* times with exponential backoff + jitter,
    honouring the server's Retry-After header.  When *expect_json* is true,
    empty/invalid JSON bodies are also treated as transient failures and
    retried instead of crashing the caller on ``resp.json()``.
    """
    resp = None
    req_headers = {"User-Agent": DEFAULT_USER_AGENT}
    if headers:
        req_headers.update(headers)
    for attempt in range(1, max_retries + 1):
        try:
            if method.upper() == "POST":
                resp = requests.post(url, data=data, timeout=timeout, headers=req_headers)
            else:
                resp = requests.get(url, params=params, timeout=timeout, headers=req_headers)

            if resp.status_code in RETRYABLE_STATUS_CODES:
                if attempt >= max_retries:
                    resp.raise_for_status()
                wait = _backoff_wait(attempt, resp.headers)
                print(
                    f"[Network] HTTP {resp.status_code} from {url}, "
                    f"retrying in {wait}s ({attempt}/{max_retries}) …"
                )
                time.sleep(wait)
                continue

            if 400 <= resp.status_code < 500 and resp.status_code not in RETRYABLE_STATUS_CODES:
                body = (resp.text or "").strip()
                if len(body) > 500:
                    body = body[:500] + "…"
                print(f"[Network] HTTP {resp.status_code} from {url}: {body or '(empty body)'}")

            resp.raise_for_status()

            if expect_json:
                try:
                    _ = resp.json()
                except (ValueError, json.JSONDecodeError) as exc:
                    if attempt >= max_retries:
                        raise
                    wait = _backoff_wait(attempt)
                    print(
                        f"[Network] Invalid JSON ({exc.__class__.__name__}), "
                        f"retrying in {wait}s ({attempt}/{max_retries}) …"
                    )
                    time.sleep(wait)
                    continue

            return resp
        except (requests.exceptions.RequestException, json.JSONDecodeError, ValueError) as exc:
            # Permanent client errors (404, 401, 403, …) will never succeed
            # on retry — fail fast instead of burning backoff time. 408 and
            # 429 are in RETRYABLE_STATUS_CODES and stay retryable.
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if (
                isinstance(exc, requests.exceptions.HTTPError)
                and status is not None
                and 400 <= status < 500
                and status not in RETRYABLE_STATUS_CODES
            ):
                raise
            if attempt >= max_retries:
                raise
            headers = getattr(getattr(exc, "response", None), "headers", None)
            wait = _backoff_wait(attempt, headers)
            print(
                f"[Network] Request timeout/error ({exc.__class__.__name__}), "
                f"retrying in {wait}s ({attempt}/{max_retries}) …"
            )
            time.sleep(wait)
    raise RuntimeError(f"HTTP request failed after {max_retries} attempts.")


# ── ListenBrainz listens ─────────────────────────────────────────────────────

LISTENBRAINZ_LISTENS_PER_PAGE = 1000
LISTENBRAINZ_MAX_PAGES = 50


def extract_spotify_uri(listen: dict) -> str | None:
    """Return a ``spotify:track:<id>`` URI from a ListenBrainz listen, if any."""
    add_info = ((listen.get("track_metadata") or {}).get("additional_info")) or {}
    for cand in (add_info.get("spotify_id"), add_info.get("origin_url")):
        if not isinstance(cand, str):
            continue
        if "spotify:track:" in cand:
            track_id = cand.split("spotify:track:")[-1].split("?")[0].strip()
            if track_id:
                return f"spotify:track:{track_id}"
        if "open.spotify.com/track/" in cand:
            track_id = cand.split("/track/")[-1].split("?")[0].split("/")[0].strip()
            if track_id:
                return f"spotify:track:{track_id}"
    return None


def fetch_listenbrainz_listens(
    username: str,
    since_ts: int,
    max_pages: int = LISTENBRAINZ_MAX_PAGES,
    per_page: int = LISTENBRAINZ_LISTENS_PER_PAGE,
) -> tuple[set[str], set[str], int]:
    """Fetch listens since *since_ts* (unix seconds) from ListenBrainz.

    Returns ``(track_key_variants, spotify_uris, listen_count)``.  Walks
    forward with ``min_ts`` (never combined with ``max_ts``).
    """
    url = f"https://api.listenbrainz.org/1/user/{username}/listens"
    headers = None
    token = os.environ.get("LISTENBRAINZ_TOKEN")
    if token:
        headers = {"Authorization": f"Token {token}"}

    scrobbled_keys: set[str] = set()
    scrobbled_uris: set[str] = set()
    listen_count = 0
    cursor_min_ts = max(0, int(since_ts) - 1)

    for page in range(1, max_pages + 1):
        try:
            resp = requests_retry(
                url,
                params={"count": per_page, "min_ts": cursor_min_ts},
                headers=headers,
                timeout=45,
                expect_json=True,
            )
        except requests.exceptions.HTTPError as exc:
            if getattr(getattr(exc, "response", None), "status_code", None) == 404:
                raise RuntimeError(
                    f"[ListenBrainz] User '{username}' was not found (404). "
                    "Check LISTENBRAINZ_USERNAME, including capitalization."
                ) from exc
            raise

        listens = (resp.json().get("payload") or {}).get("listens") or []
        if not listens:
            break

        max_batch_ts = cursor_min_ts
        for listen in listens:
            ts = listen.get("listened_at")
            if isinstance(ts, (int, float)):
                if int(ts) > max_batch_ts:
                    max_batch_ts = int(ts)
                if int(ts) < since_ts:
                    continue
            listen_count += 1
            meta = listen.get("track_metadata") or {}
            track_name = (meta.get("track_name") or "").strip()
            artist_name = (meta.get("artist_name") or "").strip()
            add_info = meta.get("additional_info") or {}
            artist_names = [
                a.strip()
                for a in (add_info.get("artist_names") or [])
                if isinstance(a, str) and a.strip()
            ]
            if track_name:
                if artist_names:
                    scrobbled_keys.update(track_key_variants(artist_names, track_name))
                if artist_name:
                    scrobbled_keys.update(track_key_variants(artist_name, track_name))
            sp_uri = extract_spotify_uri(listen)
            if sp_uri:
                scrobbled_uris.add(sp_uri)

        print(
            f"[ListenBrainz] Page {page} — {listen_count} listen(s), "
            f"{len(scrobbled_keys)} track keys, {len(scrobbled_uris)} Spotify URIs so far."
        )

        if len(listens) < per_page or max_batch_ts <= cursor_min_ts:
            break
        cursor_min_ts = max_batch_ts

        if resp.headers.get("X-RateLimit-Remaining") == "0":
            reset_in = _retry_after_seconds(resp.headers, 1)
            time.sleep(min(max(1, reset_in), 15))
        else:
            time.sleep(0.25)

    print(
        f"[ListenBrainz] Fetched {listen_count} listen(s) "
        f"({len(scrobbled_keys)} track keys, {len(scrobbled_uris)} Spotify URIs)."
    )
    return scrobbled_keys, scrobbled_uris, listen_count


# ── Spotify auth & rate limits ───────────────────────────────────────────────

def get_spotify_client() -> spotipy.Spotify:
    """Exchange the refresh token for an access token and return a
    Spotify client with 30s timeout. No browser interaction required."""
    client_id = os.environ["SPOTIFY_CLIENT_ID"]
    client_secret = os.environ["SPOTIFY_CLIENT_SECRET"]
    refresh_token = os.environ["SPOTIFY_REFRESH_TOKEN"]

    resp = requests_retry(
        "https://accounts.spotify.com/api/token",
        method="POST",
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
            "client_secret": client_secret,
        },
        timeout=30,
        expect_json=True,
    )
    resp.raise_for_status()
    access_token = resp.json()["access_token"]

    # Retries are handled by spotify_retry() with bounded backoff,
    # and requests_timeout is raised from default 5s to 30s to prevent transient ReadTimeouts.
    return spotipy.Spotify(auth=access_token, requests_timeout=30, retries=0, status_retries=0)


MAX_SPOTIFY_RETRIES = 5
MAX_SPOTIFY_RETRY_WAIT = 60  # seconds — fail fast rather than wait hours

# Spotify 5xx errors are transient (like the ListenBrainz 502s seen in CI);
# 429 is a rate limit. Both are worth retrying with bounded backoff.
RETRYABLE_SPOTIFY_STATUS = frozenset({429, 500, 502, 503, 504})


def _retry_after_seconds(headers: dict | None, default: int) -> int:
    """Parse a Retry-After header, tolerating both delay and HTTP-date
    forms and falling back to *default* when unparseable."""
    if not headers:
        return default
    raw = None
    if hasattr(headers, "get"):
        raw = headers.get("Retry-After")
        if raw is None:
            raw = headers.get("X-RateLimit-Reset-In")
    if raw is None:
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        pass
    try:
        from email.utils import parsedate_to_datetime

        when = parsedate_to_datetime(str(raw))
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(0, int((when - datetime.now(timezone.utc)).total_seconds()))
    except (TypeError, ValueError):
        return default


def spotify_retry(func, *args, **kwargs):
    """Call a spotipy method with bounded retry on rate limits (429),
    transient 5xx server errors, and network timeouts.

    Retries up to MAX_SPOTIFY_RETRIES times with exponential backoff +
    jitter.  Any other error, or exhausted retries, raises.
    """
    for attempt in range(1, MAX_SPOTIFY_RETRIES + 1):
        try:
            return func(*args, **kwargs)
        except requests.exceptions.RequestException as exc:
            if attempt >= MAX_SPOTIFY_RETRIES:
                raise
            headers = getattr(getattr(exc, "response", None), "headers", None)
            wait = _backoff_wait(attempt, headers)
            print(
                f"[Spotify] Network timeout/error ({exc.__class__.__name__}), "
                f"retrying in {wait}s ({attempt}/{MAX_SPOTIFY_RETRIES}) …"
            )
            time.sleep(wait)
        except spotipy.exceptions.SpotifyException as exc:
            if exc.http_status not in RETRYABLE_SPOTIFY_STATUS:
                raise  # not transient — propagate immediately

            if attempt >= MAX_SPOTIFY_RETRIES:
                raise

            if exc.http_status == 429:
                retry_after = _retry_after_seconds(exc.headers, MAX_SPOTIFY_RETRY_WAIT)
                if retry_after > MAX_SPOTIFY_RETRY_WAIT:
                    raise RuntimeError(
                        f"[Spotify] Rate-limited with Retry-After={retry_after}s "
                        f"(exceeds {MAX_SPOTIFY_RETRY_WAIT}s cap) — aborting."
                    ) from exc
                print(
                    f"[Spotify] Rate-limited, waiting {retry_after}s "
                    f"(attempt {attempt}/{MAX_SPOTIFY_RETRIES}) …"
                )
                time.sleep(retry_after)
            else:
                wait = _backoff_wait(attempt, exc.headers)
                print(
                    f"[Spotify] Transient HTTP {exc.http_status}, "
                    f"retrying in {wait}s (attempt {attempt}/{MAX_SPOTIFY_RETRIES}) …"
                )
                time.sleep(wait)

    raise RuntimeError(
        f"[Spotify] Still failing after {MAX_SPOTIFY_RETRIES} retries — aborting."
    )


# ── hashing ──────────────────────────────────────────────────────────────────

def compute_hash(uris: list[str]) -> str:
    """Return a SHA-256 hex digest of the sorted URI list."""
    payload = "\n".join(sorted(uris)).encode()
    return hashlib.sha256(payload).hexdigest()


# ── state persistence ────────────────────────────────────────────────────────

def load_state(state_file: str, require_key: str = "hash") -> dict:
    """Load sync state.

    Returns an empty dict on first run, corrupt file, or old format,
    which causes the caller to fall through to a full sync.  *require_key*
    is the field that marks the file as this script's state — the
    playlist state is keyed on 'hash', the ListenBrainz state on 'mbid'.
    """
    try:
        with open(state_file) as f:
            data = json.load(f)
            if isinstance(data, dict) and require_key in data:
                return data
    except (FileNotFoundError, json.JSONDecodeError, ValueError):
        pass
    return {}


def save_state(state_file: str, state: dict) -> None:
    """Persist sync state as JSON."""
    with open(state_file, "w") as f:
        json.dump(state, f)


# ── playlist description timestamps ──────────────────────────────────────────

def local_timestamp(tz_offset_hours: int) -> tuple[str, str]:
    """Return (formatted local time, 'UTC+6'-style label)."""
    tz = timezone(timedelta(hours=tz_offset_hours))
    now = datetime.now(tz)
    sign = "+" if tz_offset_hours >= 0 else "-"
    return now.strftime("%d %b %Y, %I:%M %p"), f"UTC{sign}{abs(tz_offset_hours)}"
