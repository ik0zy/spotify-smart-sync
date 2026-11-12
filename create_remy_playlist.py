"""
create_remy_playlist.py
Creates a new public Spotify playlist titled "Remy Top 100",
resolves all 100 songs from remy_top_100_songs.csv (Rank 1 to 100),
and adds them to the playlist in rank order.
"""

import csv
import json
import os
import re
import sys
import time

from common import get_spotify_client, spotify_retry


def clean_query(text: str) -> str:
    """Normalize special punctuation for search queries."""
    t = text.replace("+", " ").replace("/", " ")
    t = re.sub(r"\s+", " ", t).strip()
    return t


def search_spotify_track(sp, rank: int, title: str, artist: str) -> dict | None:
    """Robust multi-fallback search for a track on Spotify."""
    clean_title = re.sub(r"\s*[\(\[][^)\]]*[\)\]]", "", title).strip()
    cq_title = clean_query(title)
    cq_artist = clean_query(artist)
    cq_clean_title = clean_query(clean_title)

    queries = []

    # Known track adjustments
    upper_title = title.upper()
    upper_artist = artist.upper()

    if "HALCYON+ON+ON" in upper_title:
        queries.extend(["Orbital Halcyon On and On", "Orbital Halcyon"])
    if "SHINE ON YOU CRAZY DIAMOND" in upper_title:
        queries.extend([
            "Pink Floyd Shine On You Crazy Diamond (Pts. 1-5)",
            "Pink Floyd Shine On You Crazy Diamond",
        ])
    if "CALEDONIA" in upper_title and "PAOLO NUTINI" in upper_artist:
        queries.extend([
            "Paolo Nutini Caledonia (Live at Garage Glasgow)",
            "Paolo Nutini Caledonia",
        ])
    if "LUV(SIC.) PT3" in upper_title:
        queries.extend(["Nujabes Luv(sic) pt3", "Nujabes Luv sic pt3", "Nujabes Luv(sic)"])
    if "TURBINES/PIGS" in upper_title:
        queries.extend(["Black Country, New Road Turbines / Pigs", "Black Country New Road Turbines Pigs"])
    if "WEIRD FISHES" in upper_title:
        queries.extend(["Radiohead Weird Fishes / Arpeggi", "Radiohead Weird Fishes"])
    if "DEAD CALM" in upper_artist and "BLEED" in upper_title:
        queries.extend(["Dead Calm Bleed"])
    if "RACING MOUNT PLEASANT" in upper_artist:
        queries.extend([f"Racing Mount Pleasant {clean_title}"])

    # Standard query candidates
    queries.append(f'artist:"{artist}" track:"{title}"')
    if clean_title != title:
        queries.append(f'artist:"{artist}" track:"{clean_title}"')
    if cq_title != title or cq_artist != artist:
        queries.append(f'artist:"{cq_artist}" track:"{cq_title}"')

    # Loose queries
    queries.append(f"{artist} {title}")
    if clean_title != title:
        queries.append(f"{artist} {clean_title}")
    if cq_clean_title != title or cq_artist != artist:
        queries.append(f"{cq_artist} {cq_clean_title}")

    seen = set()
    for q in queries:
        q = q.strip()
        if not q or q in seen:
            continue
        seen.add(q)

        try:
            res = spotify_retry(sp.search, q=q, type="track", limit=5)
            items = res.get("tracks", {}).get("items", [])
            if not items:
                time.sleep(0.1)
                continue

            # Prioritize item that matches the artist
            target_artist_words = set(re.sub(r"[^\w\s]", "", artist.lower()).split())
            for item in items:
                track_artists = [a.get("name", "") for a in item.get("artists", [])]
                item_artist_words = set(
                    re.sub(r"[^\w\s]", "", " ".join(track_artists).lower()).split()
                )
                # Overlap check
                if target_artist_words & item_artist_words:
                    return {
                        "rank": rank,
                        "uri": item["uri"],
                        "id": item["id"],
                        "name": item["name"],
                        "artists": track_artists,
                        "artist": ", ".join(track_artists),
                        "album": item.get("album", {}).get("name"),
                        "url": item.get("external_urls", {}).get("spotify"),
                        "query": q,
                    }

            # If field search succeeded, first item is reliable
            if q.startswith("artist:"):
                best = items[0]
                track_artists = [a.get("name", "") for a in best.get("artists", [])]
                return {
                    "rank": rank,
                    "uri": best["uri"],
                    "id": best["id"],
                    "name": best["name"],
                    "artists": track_artists,
                    "artist": ", ".join(track_artists),
                    "album": best.get("album", {}).get("name"),
                    "url": best.get("external_urls", {}).get("spotify"),
                    "query": q,
                }
        except Exception as exc:
            print(f"  [Search Warning] query '{q}' failed: {exc}")
        time.sleep(0.15)

    # Fallback to top result of loose search
    try:
        res = spotify_retry(sp.search, q=f"{artist} {clean_title}", type="track", limit=1)
        items = res.get("tracks", {}).get("items", [])
        if items:
            best = items[0]
            track_artists = [a.get("name", "") for a in best.get("artists", [])]
            return {
                "rank": rank,
                "uri": best["uri"],
                "id": best["id"],
                "name": best["name"],
                "artists": track_artists,
                "artist": ", ".join(track_artists),
                "album": best.get("album", {}).get("name"),
                "url": best.get("external_urls", {}).get("spotify"),
                "query": "fallback",
            }
    except Exception:
        pass

    return None


def main():
    csv_path = os.environ.get("CSV_PATH", "remy_top_100_songs.csv")
    if not os.path.exists(csv_path):
        print(f"Error: CSV file '{csv_path}' not found.")
        sys.exit(1)

    with open(csv_path, mode="r", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    # Sort Rank 1 to 100 (#1 Paolo Nutini - Caledonia at the top)
    rows.sort(key=lambda r: int(r["Rank"]))
    total_tracks = len(rows)
    print(f"[Init] Loaded {total_tracks} tracks from {csv_path}. Sorted Rank 1 to {total_tracks}.")

    sp = get_spotify_client()
    user_info = spotify_retry(sp.current_user)
    user_id = user_info["id"]
    display_name = user_info.get("display_name") or user_id
    print(f"[Spotify] Authenticated as '{display_name}' (ID: {user_id}).")

    # 1. Create Playlist
    playlist_name = "Remy Top 100"
    description = "Remy's Top 100 Songs ranked from #1 to #100."
    print(f"[Spotify] Creating new playlist: '{playlist_name}' …")
    try:
        new_playlist = spotify_retry(
            sp.current_user_playlist_create,
            name=playlist_name,
            public=True,
            description=description,
        )
    except Exception as exc:
        print(f"[Spotify] Could not create public playlist ({exc}), attempting private …")
        new_playlist = spotify_retry(
            sp.current_user_playlist_create,
            name=playlist_name,
            public=False,
            description=description,
        )
    playlist_id = new_playlist["id"]
    playlist_url = new_playlist.get("external_urls", {}).get("spotify")
    print(f"[Spotify] Created playlist '{playlist_name}' successfully!")
    print(f"[Spotify] Playlist ID: {playlist_id}")
    print(f"[Spotify] Playlist URL: {playlist_url}")

    # 2. Search and resolve tracks
    print("\n[Spotify] Resolving 100 tracks on Spotify …")
    resolved_tracks = []
    missing_tracks = []

    for idx, row in enumerate(rows, 1):
        rank = int(row["Rank"])
        track = row["Track"]
        artist = row["Artist"]
        genre = row.get("Genre", "")

        match = search_spotify_track(sp, rank, track, artist)
        if match:
            resolved_tracks.append((rank, track, artist, match))
            print(
                f"[{idx:03d}/100] ✓ Rank {rank:3d}: '{track}' by {artist} "
                f"==> '{match['name']}' by {match['artist']}"
            )
        else:
            missing_tracks.append((rank, track, artist, genre))
            print(f"[{idx:03d}/100] ✗ Rank {rank:3d}: '{track}' by {artist} -- NOT FOUND")

        # Gentle throttle to prevent any Spotify 429
        time.sleep(0.2)

    # 3. Add tracks in chunks of 100
    uris_to_add = [m["uri"] for _, _, _, m in resolved_tracks]
    print(f"\n[Spotify] Adding {len(uris_to_add)} tracks to playlist '{playlist_name}' …")

    for i in range(0, len(uris_to_add), 100):
        chunk = uris_to_add[i : i + 100]
        spotify_retry(sp.playlist_add_items, playlist_id, chunk)
        print(f"[Spotify] Added {len(chunk)} tracks ({i + 1} to {i + len(chunk)}).")
        time.sleep(0.5)

    print("\n" + "=" * 65)
    print("PLAYLIST CREATION COMPLETE!")
    print("=" * 65)
    print(f"Playlist Name:  {playlist_name}")
    print(f"Playlist URL:   {playlist_url}")
    print(f"Total Ranked:   {total_tracks}")
    print(f"Added Tracks:   {len(resolved_tracks)}")
    print(f"Missing Tracks: {len(missing_tracks)}")
    if missing_tracks:
        print("\nMissing Tracks Details:")
        for r, t, a, g in missing_tracks:
            print(f"  - Rank {r}: {t} by {a} ({g})")
    print("=" * 65)

    # Save output report
    report = {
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
            }
            for r, t, a, m in resolved_tracks
        ],
        "missing_tracks": [
            {"rank": r, "track": t, "artist": a, "genre": g}
            for r, t, a, g in missing_tracks
        ],
    }
    with open("remy_playlist_result.json", "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2)


if __name__ == "__main__":
    main()
