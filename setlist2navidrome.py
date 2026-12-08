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
BANDS = ["Heilung"]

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
ADD_DESCRIPTION = True    # put the venue(s) and date(s) in the playlist description

# Which release a song is taken from. Uses the MusicBrainz release-type tags
# Navidrome reads from your files, plus the album name when tags are missing.
#   RELEASE_PREFERENCE - best first; the song comes from the best type you own it on
#   ALBUMS_ONLY        - True = studio albums only (plus live, if LIVE_FALLBACK)
#   LIVE_FALLBACK      - True = if a song isn't on any studio release you allow,
#                        take it from an official live release instead of skipping it
#   EXCLUDE_TYPES      - never used, even as a fallback
RELEASE_PREFERENCE = ["album", "compilation", "ep", "single"]
ALBUMS_ONLY = False
LIVE_FALLBACK = True
EXCLUDE_TYPES = {"bootleg", "demo", "remix", "dj-mix"}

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


def fmt_date(d):
    """setlist.fm 'dd-MM-yyyy' -> '14 Mar 2024'."""
    try:
        return time.strftime("%-d %b %Y", time.strptime(d, "%d-%m-%Y"))
    except (TypeError, ValueError):
        return d or "unknown date"


def show_label(sl):
    v = sl.get("venue", {})
    place = ", ".join(x for x in [v.get("name"), v.get("city", {}).get("name")] if x)
    return f"{place} ({fmt_date(sl.get('eventDate'))})"


def playlist_description(band, setlists):
    """Venue(s) and date(s) the playlist was built from."""
    if MODE == "latest":
        sl = setlists[0]
        text = f"{band} live at {show_label(sl)}"
        return text + (f" - {sl['url']}" if sl.get("url") else "")
    shows = setlists if MODE == "top" else list(reversed(setlists))
    what = "Most-played songs" if MODE == "top" else "Setlists"
    return f"{band}: {what} from {len(shows)} show(s): " + "; ".join(map(show_label, shows))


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


LIVE_RE = re.compile(r"\blive (at|in|from|on)\b|[(\[]live\b|\blive\s*[)\]]|\blive\s*$|"
                     r"\bunplugged\b|\bin concert\b|\bon stage\b", re.I)
BOOTLEG_RE = re.compile(r"\bbootleg|\bsoundboard\b|\baudience (recording|tape)\b|"
                        r"\b(fm|radio) broadcast\b|\bpeel sessions?\b", re.I)
DEMO_RE = re.compile(r"\bdemos?\b|\brough mix\b", re.I)
EP_RE = re.compile(r"\bE\.?P\.?\b")                     # case-sensitive: "EP"
SINGLE_RE = re.compile(r"\bsingle\b|\bcd ?single\b|\b(7|12)[\"”]", re.I)
_album_types = {}


def name_types(name):
    t = set()
    if LIVE_RE.search(name):
        t.add("live")
    if BOOTLEG_RE.search(name):
        t.add("bootleg")
    if DEMO_RE.search(name):
        t.add("demo")
    return t


def album_types(album_id, album_name):
    """Release types for an album, e.g. {'album'}, {'album', 'live'}, {'ep'}."""
    if album_id in _album_types:
        return _album_types[album_id]
    types = set()
    try:
        a = nd("getAlbum", [("id", album_id)])["album"]
        types = {t.lower() for t in (a.get("releaseTypes") or []) if t}
        if a.get("isCompilation"):
            types.add("compilation")
    except Exception:
        pass
    # Tags never mark bootlegs, and are often missing: fall back to the album name
    types |= name_types(album_name)
    if not types & {"ep", "single", "broadcast", "other"} and types <= {"album", "compilation"}:
        if EP_RE.search(album_name):
            types = (types - {"album"}) | {"ep"}
        elif SINGLE_RE.search(album_name):
            types = (types - {"album"}) | {"single"}
        elif not types & {"album"}:
            types.add("album")              # untagged and nothing says otherwise
    _album_types[album_id] = types
    return types


def release_rank(song):
    """(rank, label) - lower rank is better; rank None = not allowed."""
    types = album_types(song.get("albumId"), song.get("album", ""))
    types |= name_types(song.get("title", ""))           # e.g. "Song (Live)" bonus track
    label = "/".join(sorted(types)) or "unknown"
    if types & EXCLUDE_TYPES:
        return None, label
    if "live" in types:
        # Last resort: ranked after every studio release, whatever ALBUMS_ONLY says
        return (len(RELEASE_PREFERENCE) + 1 if LIVE_FALLBACK else None), label
    if "compilation" in types and "compilation" in RELEASE_PREFERENCE:
        rank = RELEASE_PREFERENCE.index("compilation")
    else:
        rank = min((RELEASE_PREFERENCE.index(t) for t in types if t in RELEASE_PREFERENCE),
                   default=len(RELEASE_PREFERENCE))       # unknown types go last
    if ALBUMS_ONLY and rank != 0:
        return None, label
    return rank, label


def find_track(title, artist):
    """Best matching track as (song, release_label), or (None, reason)."""
    resp = nd("search3", [("query", title), ("songCount", 50),
                          ("artistCount", 0), ("albumCount", 0)])
    songs = resp.get("searchResult3", {}).get("song", [])
    nt, na = norm(title), norm(artist)
    candidates = []
    for s in songs:
        sa = norm(s.get("artist", "")) + " " + norm(s.get("albumArtist", "") or "")
        if na not in sa and SequenceMatcher(None, na, norm(s.get("artist", ""))).ratio() < 0.8:
            continue
        score = SequenceMatcher(None, nt, norm(s.get("title", ""))).ratio()
        if score >= MATCH_THRESHOLD:
            candidates.append((score, s))
    if not candidates:
        return None, "not in library"
    best, rejected = None, set()
    for score, s in candidates:
        rank, label = release_rank(s)
        if rank is None:
            rejected.add(label)
        elif best is None or (rank, -score) < best[0]:
            best = ((rank, -score), s, label)
    if best is None:
        why = ("not on a studio album" if ALBUMS_ONLY else "only on excluded releases") + \
              (" (LIVE_FALLBACK is off)" if not LIVE_FALLBACK and
               any("live" in r.split("/") for r in rejected) else "")
        return None, f"{why}; found on: {', '.join(sorted(rejected))}"
    return best[1], best[2]


def upsert_playlist(name, song_ids, description=""):
    existing = nd("getPlaylists").get("playlists", {}).get("playlist", [])
    match = next((p for p in existing if p["name"] == name), None)
    if DRY_RUN:
        print(f"  [dry-run] would {'replace' if match else 'create'} '{name}' "
              f"with {len(song_ids)} tracks")
        if description:
            print(f"  [dry-run] description: {description}")
        return
    if match:
        # createPlaylist with playlistId replaces the playlist's contents
        nd("createPlaylist", [("playlistId", match["id"])] + [("songId", i) for i in song_ids])
        playlist_id = match["id"]
        print(f"  Updated playlist '{name}' ({len(song_ids)} tracks)")
    else:
        resp = nd("createPlaylist", [("name", name)] + [("songId", i) for i in song_ids])
        playlist_id = resp.get("playlist", {}).get("id")
        if not playlist_id:                             # older servers don't return it
            playlists = nd("getPlaylists").get("playlists", {}).get("playlist", [])
            playlist_id = next((p["id"] for p in playlists if p["name"] == name), None)
        print(f"  Created playlist '{name}' ({len(song_ids)} tracks)")
    if description and playlist_id:
        # The Subsonic API calls the playlist description its "comment"
        nd("updatePlaylist", [("playlistId", playlist_id), ("comment", description)])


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
    combined_ids, combined_desc = [], []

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
            track, info = find_track(title, cover_artist or canonical)
            if not track and cover_artist:              # maybe the band recorded the cover
                track, info2 = find_track(title, canonical)
                if track or info == "not in library":
                    info = info2
            if track:
                ids.append(track["id"])
                print(f"    + {title}  ->  {track['artist']} / {track.get('album')}  [{info}]")
            else:
                missed.append(title)
                print(f"    - {title}  ({info})")

        print(f"  Matched {len(ids)}/{len(ids) + len(missed)}")
        desc = playlist_description(canonical, setlists) if ADD_DESCRIPTION else ""
        if PER_BAND_PLAYLIST:
            if ids:
                upsert_playlist(PLAYLIST_NAME.format(band=canonical, where=where, mode=MODE),
                                ids, desc)
        elif ids:
            combined_ids.extend(ids)
            combined_desc.append(desc)

    if not PER_BAND_PLAYLIST and combined_ids:
        print()
        upsert_playlist(COMBINED_NAME.format(where=where, mode=MODE), combined_ids,
                        " | ".join(d for d in combined_desc if d))


if __name__ == "__main__":
    main()
