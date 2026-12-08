#!/usr/bin/env python3
"""
setlist2navidrome - build Navidrome playlists from setlist.fm live setlists.

Pulls setlists from setlist.fm, matches the songs against your Navidrome
library via the Subsonic API, and creates/updates a playlist.

Secrets come from env vars (or edit the defaults below):
  SETLISTFM_API_KEY   https://www.setlist.fm/settings/api
  NAVIDROME_URL       e.g. http://navidrome.lan:4533
  NAVIDROME_API_KEY   player API key (Navidrome >= 0.65), or instead:
  NAVIDROME_USER + NAVIDROME_PASS
"""

import hashlib
import json
import os
import re
import secrets
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
from collections import Counter
from difflib import SequenceMatcher

# ============================ CONFIG ============================
BANDS = ["Sisters of Mercy"]

CITY = "Melbourne"        # "" = any city
COUNTRY_CODE = "AU"       # ISO code; stops "Melbourne" matching Melbourne, Florida. "" = any
VENUE = ""                # e.g. "Forum Melbourne"; "" = any
TOUR = ""                 # tour name filter; "" = any
YEAR = None               # e.g. 2024; None = any year

MAX_SETLISTS = 10         # setlists to fetch per band (newest first)

# MODE:
#   "latest" - the most recent matching show's setlist, in order
#   "top"    - most-played songs across the fetched shows, ranked by play count
#   "all"    - every fetched show, one after another (oldest to newest)
MODE = "latest"
TOP_N = 25                # used by "top" mode
DEDUPE = True             # drop repeated songs
SKIP_COVERS = False       # skip songs the band covered
SKIP_TAPE = True          # skip intro tapes / walk-on music

# One playlist per band, or all bands combined into one playlist
PER_BAND_PLAYLIST = True
PLAYLIST_NAME = "Live: {band} ({where})"   # {band}, {where}, {mode}
COMBINED_NAME = "Live setlists ({where})"

MATCH_THRESHOLD = 0.85    # fuzzy title match ratio (0-1)
DRY_RUN = False           # True = print what would happen, change nothing
# ================================================================

SETLISTFM_API_KEY = os.environ.get("SETLISTFM_API_KEY", "")
NAVIDROME_URL = os.environ.get("NAVIDROME_URL", "http://localhost:4533").rstrip("/")
NAVIDROME_USER = os.environ.get("NAVIDROME_USER", "")
NAVIDROME_PASS = os.environ.get("NAVIDROME_PASS", "")
NAVIDROME_API_KEY = os.environ.get("NAVIDROME_API_KEY", "")   # Navidrome >= 0.65; overrides user/pass

SFM_BASE = "https://api.setlist.fm/rest/1.0"
_last_sfm_call = 0.0


# ---------------------------- helpers ----------------------------
def http_get_json(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def norm(s):
    """Normalise a title for comparison."""
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"\(.*?\)|\[.*?\]", "", s)              # (live), [remaster] ...
    s = re.sub(r"\s+-\s+.*(remaster|live|version|edit|mix).*$", "", s)
    s = s.replace("&", "and")
    s = re.sub(r"[^a-z0-9 ]", "", s)
    s = re.sub(r"^the ", "", s)
    return re.sub(r"\s+", " ", s).strip()


# --------------------------- setlist.fm ---------------------------
def sfm(path, **params):
    global _last_sfm_call
    wait = 0.6 - (time.time() - _last_sfm_call)        # stay under ~2 req/s
    if wait > 0:
        time.sleep(wait)
    params = {k: v for k, v in params.items() if v not in (None, "")}
    url = f"{SFM_BASE}{path}?{urllib.parse.urlencode(params)}"
    headers = {"x-api-key": SETLISTFM_API_KEY, "Accept": "application/json"}
    for attempt in range(4):
        _last_sfm_call = time.time()
        try:
            return http_get_json(url, headers)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return {}
            if e.code == 429 and attempt < 3:
                time.sleep(2 * (attempt + 1))
                continue
            raise


def find_artist_mbid(name):
    data = sfm("/search/artists", artistName=name, sort="relevance")
    artists = data.get("artist", [])
    for a in artists:
        if norm(a["name"]) == norm(name):
            return a["mbid"], a["name"]
    if artists:
        return artists[0]["mbid"], artists[0]["name"]
    return None, None


def fetch_setlists(mbid):
    """Return up to MAX_SETLISTS non-empty setlists, newest first."""
    out, page = [], 1
    while len(out) < MAX_SETLISTS:
        data = sfm("/search/setlists", artistMbid=mbid, cityName=CITY,
                   countryCode=COUNTRY_CODE, venueName=VENUE, tourName=TOUR,
                   year=YEAR, p=page)
        batch = data.get("setlist", [])
        if not batch:
            break
        for sl in batch:
            if songs_from_setlist(sl):
                out.append(sl)
        if page * data.get("itemsPerPage", 20) >= data.get("total", 0):
            break
        page += 1
    return out[:MAX_SETLISTS]


def songs_from_setlist(sl):
    songs = []
    for s in sl.get("sets", {}).get("set", []):
        for song in s.get("song", []):
            name = (song.get("name") or "").strip()
            if not name:
                continue
            if SKIP_TAPE and song.get("tape"):
                continue
            if SKIP_COVERS and song.get("cover"):
                continue
            # A cover should be looked up under the original artist
            artist = song["cover"]["name"] if song.get("cover") else None
            songs.append((name, artist))
    return songs


def describe(sl):
    v = sl.get("venue", {})
    return f'{sl.get("eventDate")}  {v.get("name")}, {v.get("city", {}).get("name")}'


def build_song_list(setlists):
    if not setlists:
        return []
    if MODE == "latest":
        songs = songs_from_setlist(setlists[0])
    elif MODE == "top":
        c = Counter()
        for sl in setlists:
            c.update(set(songs_from_setlist(sl)))       # count once per show
        songs = [s for s, _ in c.most_common(TOP_N)]
    elif MODE == "all":
        songs = [s for sl in reversed(setlists) for s in songs_from_setlist(sl)]
    else:
        sys.exit(f"Unknown MODE {MODE!r}")
    if DEDUPE:
        seen, uniq = set(), []
        for s in songs:
            key = norm(s[0])
            if key not in seen:
                seen.add(key)
                uniq.append(s)
        songs = uniq
    return songs


# ---------------------------- Navidrome ----------------------------
def nd(endpoint, params=None):
    base = [("v", "1.16.1"), ("c", "setlist2navidrome"), ("f", "json")]
    if NAVIDROME_API_KEY:
        # OpenSubsonic apiKeyAuthentication: key only, no u/t/s/p
        base.append(("apiKey", NAVIDROME_API_KEY))
    else:
        salt = secrets.token_hex(6)
        token = hashlib.md5((NAVIDROME_PASS + salt).encode()).hexdigest()
        base += [("u", NAVIDROME_USER), ("t", token), ("s", salt)]
    url = f"{NAVIDROME_URL}/rest/{endpoint}?{urllib.parse.urlencode(base + list(params or []))}"
    resp = http_get_json(url)["subsonic-response"]
    if resp.get("status") != "ok":
        raise RuntimeError(f"Navidrome {endpoint}: {resp.get('error')}")
    return resp


def find_track(title, artist):
    resp = nd("search3", [("query", title), ("songCount", 50),
                          ("artistCount", 0), ("albumCount", 0)])
    songs = resp.get("searchResult3", {}).get("song", [])
    nt, na = norm(title), norm(artist)
    best, best_score = None, 0.0
    for s in songs:
        sa = norm(s.get("artist", "")) + " " + norm(s.get("albumArtist", "") or "")
        if na not in sa and SequenceMatcher(None, na, norm(s.get("artist", ""))).ratio() < 0.8:
            continue
        score = SequenceMatcher(None, nt, norm(s.get("title", ""))).ratio()
        # prefer studio versions over "live" tracks when scores tie
        if "live" in s.get("title", "").lower() or "live" in s.get("album", "").lower():
            score -= 0.01
        if score > best_score:
            best, best_score = s, score
    return best if best_score >= MATCH_THRESHOLD else None


def upsert_playlist(name, song_ids):
    existing = nd("getPlaylists").get("playlists", {}).get("playlist", [])
    match = next((p for p in existing if p["name"] == name), None)
    if DRY_RUN:
        print(f"  [dry-run] would {'replace' if match else 'create'} '{name}' "
              f"with {len(song_ids)} tracks")
        return
    if match:
        # createPlaylist with playlistId replaces the playlist's contents
        nd("createPlaylist", [("playlistId", match["id"])] + [("songId", i) for i in song_ids])
        print(f"  Updated playlist '{name}' ({len(song_ids)} tracks)")
    else:
        nd("createPlaylist", [("name", name)] + [("songId", i) for i in song_ids])
        print(f"  Created playlist '{name}' ({len(song_ids)} tracks)")


# ------------------------------ main ------------------------------
def main():
    required = {"SETLISTFM_API_KEY": SETLISTFM_API_KEY}
    if not NAVIDROME_API_KEY:
        required |= {"NAVIDROME_USER": NAVIDROME_USER, "NAVIDROME_PASS": NAVIDROME_PASS}
    missing = [k for k, v in required.items() if not v]
    if missing:
        sys.exit(f"Missing env vars: {', '.join(missing)} "
                 "(or set NAVIDROME_API_KEY instead of user/pass)")

    where = ", ".join(x for x in [VENUE, CITY, str(YEAR) if YEAR else ""] if x) or "anywhere"
    combined_ids = []

    for band in BANDS:
        print(f"\n== {band} ==")
        mbid, canonical = find_artist_mbid(band)
        if not mbid:
            print("  Artist not found on setlist.fm")
            continue
        setlists = fetch_setlists(mbid)
        if not setlists:
            print(f"  No setlists found ({where})")
            continue
        print(f"  {len(setlists)} setlist(s); newest: {describe(setlists[0])}")

        ids, missed = [], []
        for title, cover_artist in build_song_list(setlists):
            track = find_track(title, cover_artist or canonical)
            if not track and cover_artist:              # maybe the band recorded the cover
                track = find_track(title, canonical)
            if track:
                ids.append(track["id"])
                print(f"    + {title}  ->  {track['artist']} / {track.get('album')}")
            else:
                missed.append(title)
                print(f"    - {title}  (not in library)")

        print(f"  Matched {len(ids)}/{len(ids) + len(missed)}")
        if PER_BAND_PLAYLIST:
            if ids:
                upsert_playlist(PLAYLIST_NAME.format(band=canonical, where=where, mode=MODE), ids)
        else:
            combined_ids.extend(ids)

    if not PER_BAND_PLAYLIST and combined_ids:
        print()
        upsert_playlist(COMBINED_NAME.format(where=where, mode=MODE), combined_ids)


if __name__ == "__main__":
    main()
