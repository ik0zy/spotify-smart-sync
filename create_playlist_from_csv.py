"""
create_playlist_from_csv.py
Create a Spotify playlist from a ranked CSV file (Rank, Track, Artist[, Genre]).

Supports DRY_RUN=true to preview Spotify track matches without creating
the playlist. Configured via environment variables:
  CSV_PATH              Path to the input CSV file (required)
  PLAYLIST_NAME         Name for the created Spotify playlist (required)
  PLAYLIST_DESCRIPTION  Playlist description (optional)
  PLAYLIST_PUBLIC       "true" (default) or "false"
  SORT_ORDER            "asc" (Rank 1..100, default) or "desc" (Rank 100..1)
  DRY_RUN               "true" or "false" (default)
  RESULT_PATH           Optional JSON output report path
"""

import csv
import json
import os
import re
import sys
import time

from common import get_spotify_client, normalise, spotify_retry, title_variants

_HARD_UNWANTED_WORDS = (
    "drumless",
    "karaoke",
    "8-bit",
    "8 bit",
    "lullaby",
    "tribute",
    "cover",
    "sped up",
    "slowed",
    "nightcore",
    "commentary",
    "instrumental",
    "a cappella",
    "acapella",
)
_SOFT_PENALTY_WORDS = ("remix", "acoustic", "demo", "live", "unplugged", "session")
_PAREN_CONTENT_RE = re.compile(r"[\(\[]([^)\]]+)[\)\]]")


def _strip_the(text: str) -> str:
    return re.sub(r"^the\s+", "", text).strip()


def _artist_forms(name: str) -> set[str]:
    """Normalised artist forms for matching, keeping leading 'the' optional."""
    forms: set[str] = set()
    for variant in (name, name.replace("-", " ")):
        n = normalise(variant)
        if n:
            forms.add(n)
            forms.add(_strip_the(n))
    return forms


def artist_matches(target_artist: str, track_artists: list[str]) -> bool:
    """True when *target_artist* matches at least one artist on the track.

    Splits '/' artist strings (e.g. 'Yusuf / Cat Stevens') so dual-credited
    monikers match without allowing prefix collisions like 'Death' vs 'Death Grips'.
    """
    target_forms = _artist_forms(target_artist)
    if not target_forms:
        return False

    for ca in track_artists:
        for part in re.split(r"\s*/\s*", ca):
            if target_forms & _artist_forms(part):
                return True
    return False


def _extract_paren_alternatives(title: str) -> list[str]:
    """Return meaningful parenthetical strings (e.g. translated titles)."""
    alts = []
    for match in _PAREN_CONTENT_RE.findall(title or ""):
        cleaned = match.strip()
        if cleaned and not re.search(
            r"(?i)\b(remaster|deluxe|bonus|edition|feat\.?|ft\.?|live|single|mono|stereo)\b",
            cleaned,
        ):
            alts.append(cleaned)
    return alts


def _title_norm_forms(title: str) -> set[str]:
    """All normalised title variants for exact comparison."""
    forms: set[str] = set()
    candidates = list(title_variants(title)) + _extract_paren_alternatives(title)
    for cand in candidates:
        for form in (
            cand,
            cand.replace("-", " "),
            cand.replace("/", " "),
            cand.replace(".", " "),
            re.sub(r"[-/.]", " ", cand),
        ):
            n = normalise(form)
            if n:
                forms.add(n)
    return forms


def _has_word(haystack: str, phrase: str) -> bool:
    return bool(re.search(rf"(?i)\b{re.escape(phrase)}\b", haystack or ""))


def score_candidate(target_title: str, target_artist: str, item: dict) -> tuple[float, str] | None:
    """Score a Spotify track object against (target_title, target_artist).

    Returns (score, match_kind) or None if the candidate is rejected.
    """
    track_artists = [a.get("name", "") for a in item.get("artists", [])]
    if not artist_matches(target_artist, track_artists):
        return None

    cand_name = item.get("name", "")
    target_forms = _title_norm_forms(target_title)
    cand_forms = _title_norm_forms(cand_name)

    if target_forms & cand_forms:
        score = 100.0
        kind = "exact"
    else:
        # Whole-word containment across normalised bare titles (handles "Pt. 1" or subtitles)
        bare_target = _title_norm_forms(re.sub(r"\s*[\(\[][^)\]]*[\)\]]", "", target_title).strip())
        bare_cand = _title_norm_forms(re.sub(r"\s*[\(\[][^)\]]*[\)\]]", "", cand_name).strip())
        contained = any(
            len(tf) >= 4
            and (
                re.search(rf"\b{re.escape(tf)}\b", cf)
                or (len(cf) >= 4 and re.search(rf"\b{re.escape(cf)}\b", tf))
            )
            for tf in (target_forms | bare_target)
            for cf in (cand_forms | bare_cand)
        )
        if not contained:
            return None
        score = 60.0
        kind = "partial"

    # Reject unwanted derivative versions unless requested in the target title
    for word in _HARD_UNWANTED_WORDS:
        if _has_word(cand_name, word) and not _has_word(target_title, word):
            return None

    for word in _SOFT_PENALTY_WORDS:
        if _has_word(cand_name, word) and not _has_word(target_title, word):
            score -= 25.0

    if score < 35.0:
        return None

    popularity = (item.get("popularity") or 0) / 100.0
    return score + popularity, kind


def build_search_queries(title: str, artist: str) -> list[str]:
    """Generate ordered Spotify search queries from strict to permissive."""
    bare_title = re.sub(r"\s*[\(\[][^)\]]*[\)\]]", "", title).strip()
    paren_alts = _extract_paren_alternatives(title)
    clean_punct_title = re.sub(r"\s+", " ", title.replace("+", " ").replace("/", " ").replace("-", " ").replace(".", " ")).strip()
    clean_punct_bare = re.sub(r"\s+", " ", bare_title.replace("+", " ").replace("/", " ").replace("-", " ").replace(".", " ")).strip()
    clean_artist = re.sub(r"\s+", " ", artist.replace("-", " ")).strip()

    raw_queries = [
        f'artist:"{artist}" track:"{title}"',
        f'artist:"{artist}" track:"{bare_title}"' if bare_title and bare_title != title else "",
        *[f'artist:"{artist}" track:"{alt}"' for alt in paren_alts],
        f'artist:"{clean_artist}" track:"{clean_punct_title}"' if clean_punct_title != title else "",
        f"{artist} {title}",
        f"{artist} {bare_title}" if bare_title and bare_title != title else "",
        *[f"{artist} {alt}" for alt in paren_alts],
        f'"{clean_punct_bare}" {clean_artist}' if clean_punct_bare else "",
        f"{clean_artist} {clean_punct_bare}" if clean_punct_bare else "",
    ]

    seen: set[str] = set()
    queries: list[str] = []
    for q in raw_queries:
        q = q.strip()
        if q and q not in seen:
            seen.add(q)
            queries.append(q)
    return queries


def search_spotify_track(sp, rank: int, title: str, artist: str) -> tuple[dict | None, list[str]]:
    """Search Spotify for (title, artist) and return (best_match_or_None, top_debug_candidates)."""
    best_match: dict | None = None
    best_score = -1.0
    debug_candidates: list[str] = []
    seen_uris: set[str] = set()

    for q in build_search_queries(title, artist):
        try:
            res = spotify_retry(sp.search, q=q, type="track", limit=10)
            items = res.get("tracks", {}).get("items", [])
        except Exception as exc:
            print(f"  [Search Warning] query '{q}' failed: {exc}")
            continue

        for item in items:
            uri = item.get("uri")
            if not uri:
                continue
            track_artists = [a.get("name", "") for a in item.get("artists", [])]
            if len(debug_candidates) < 3:
                cand_label = f"'{item.get('name')}' by {', '.join(track_artists)} ({uri})"
                if cand_label not in debug_candidates:
                    debug_candidates.append(cand_label)

            if uri in seen_uris:
                continue
            seen_uris.add(uri)

            scored = score_candidate(title, artist, item)
            if scored is None:
                continue
            score, kind = scored
            if score > best_score:
                best_score = score
                best_match = {
                    "rank": rank,
                    "uri": uri,
                    "id": item["id"],
                    "name": item["name"],
                    "artists": track_artists,
                    "artist": ", ".join(track_artists),
                    "album": item.get("album", {}).get("name"),
                    "url": item.get("external_urls", {}).get("spotify"),
                    "query": q,
                    "score": round(score, 2),
                    "match_kind": kind,
                }

        # Short-circuit once we have a clean exact match without penalties
        if best_score >= 95.0:
            break
        time.sleep(0.15)

    return best_match, debug_candidates


def main() -> None:
    csv_path = os.environ["CSV_PATH"]
    playlist_name = os.environ["PLAYLIST_NAME"]
    description = os.environ.get("PLAYLIST_DESCRIPTION", "")
    public = os.environ.get("PLAYLIST_PUBLIC", "true").lower() == "true"
    sort_order = os.environ.get("SORT_ORDER", "asc").lower()
    dry_run = os.environ.get("DRY_RUN", "false").lower() == "true"
    result_path = os.environ.get("RESULT_PATH", "")

    if not os.path.exists(csv_path):
        print(f"Error: CSV file '{csv_path}' not found.")
        sys.exit(1)

    with open(csv_path, mode="r", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    rows.sort(key=lambda r: int(r["Rank"]), reverse=(sort_order == "desc"))
    total_tracks = len(rows)
    print(f"[Init] Loaded {total_tracks} tracks from {csv_path} (order={sort_order}, dry_run={dry_run}).")

    sp = get_spotify_client()
    user_info = spotify_retry(sp.current_user)
    user_id = user_info["id"]
    display_name = user_info.get("display_name") or user_id
    print(f"[Spotify] Authenticated as '{display_name}' (ID: {user_id}).")

    print(f"\n[Spotify] Resolving {total_tracks} tracks on Spotify …")
    resolved_tracks = []
    missing_tracks = []

    for idx, row in enumerate(rows, 1):
        rank = int(row["Rank"])
        track = row["Track"]
        artist = row["Artist"]
        genre = row.get("Genre", "")

        match, debug_cands = search_spotify_track(sp, rank, track, artist)
        if match:
            resolved_tracks.append((rank, track, artist, match))
            flag = "!" if (match["match_kind"] != "exact" or match["score"] < 95) else "✓"
            print(
                f"[{idx:03d}/{total_tracks}] {flag} Rank {rank:3d}: '{track}' by {artist} "
                f"==> '{match['name']}' by {match['artist']} [{match['match_kind']}, score={match['score']}]"
            )
        else:
            missing_tracks.append((rank, track, artist, genre, debug_cands))
            print(f"[{idx:03d}/{total_tracks}] ✗ Rank {rank:3d}: '{track}' by {artist} -- NOT FOUND")
            for cand in debug_cands:
                print(f"      [candidate] {cand}")

        time.sleep(0.2)

    playlist_id = None
    playlist_url = None
    if not dry_run:
        if not description:
            description = f"{playlist_name} (Rank 1 to {total_tracks})."
        print(f"\n[Spotify] Creating playlist '{playlist_name}' (public={public}) …")
        new_playlist = spotify_retry(
            sp.current_user_playlist_create,
            name=playlist_name,
            public=public,
            description=description,
        )
        playlist_id = new_playlist["id"]
        playlist_url = new_playlist.get("external_urls", {}).get("spotify")
        print(f"[Spotify] Created playlist '{playlist_name}' ({playlist_url})")

        uris_to_add = [m["uri"] for _, _, _, m in resolved_tracks]
        for i in range(0, len(uris_to_add), 100):
            chunk = uris_to_add[i : i + 100]
            spotify_retry(sp.playlist_add_items, playlist_id, chunk)
            print(f"[Spotify] Added {len(chunk)} tracks ({i + 1} to {i + len(chunk)}).")
            time.sleep(0.5)

    print("\n" + "=" * 65)
    print("DRY RUN COMPLETE!" if dry_run else "PLAYLIST CREATION COMPLETE!")
    print("=" * 65)
    print(f"Playlist Name:  {playlist_name}")
    if playlist_url:
        print(f"Playlist URL:   {playlist_url}")
    print(f"Total Ranked:   {total_tracks}")
    print(f"Matched Tracks: {len(resolved_tracks)}")
    print(f"Missing Tracks: {len(missing_tracks)}")
    if missing_tracks:
        print("\nMissing Tracks Details:")
        for r, t, a, g, _ in missing_tracks:
            suffix = f" ({g})" if g else ""
            print(f"  - Rank {r}: {t} by {a}{suffix}")
    print("=" * 65)

    if result_path:
        report = {
            "dry_run": dry_run,
            "playlist_name": playlist_name,
            "playlist_id": playlist_id,
            "playlist_url": playlist_url,
            "total_tracks": total_tracks,
            "matched_count": len(resolved_tracks),
            "missing_count": len(missing_tracks),
            "matched_tracks": [
                {
                    "rank": r,
                    "input_track": t,
                    "input_artist": a,
                    "spotify_name": m["name"],
                    "spotify_artist": m["artist"],
                    "spotify_uri": m["uri"],
                    "spotify_url": m["url"],
                    "score": m["score"],
                    "match_kind": m["match_kind"],
                }
                for r, t, a, m in resolved_tracks
            ],
            "missing_tracks": [
                {"rank": r, "track": t, "artist": a, "genre": g, "candidates": cands}
                for r, t, a, g, cands in missing_tracks
            ],
        }
        with open(result_path, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2)


if __name__ == "__main__":
    main()
