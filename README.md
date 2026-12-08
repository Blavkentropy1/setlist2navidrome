## Requirements

- Python 3.9 or newer
- A free setlist.fm API key: sign in and request one at <https://www.setlist.fm/settings/api>. It's free for non-commercial use.
- A Navidrome server, plus **one** of these:
  - a **player API key** (Navidrome **v0.65.0** or newer, recommended), or
  - your Navidrome username and password

## Setup

Credentials are read from environment variables, so they never go in the script.

```bash
export SETLISTFM_API_KEY=your-setlistfm-key
export NAVIDROME_URL=http://navidrome.lan:4533

# Option A: API key (Navidrome >= 0.65)
export NAVIDROME_API_KEY=your-navidrome-player-key

# Option B: username and password
export NAVIDROME_USER=you
export NAVIDROME_PASS=yourpassword
```

If `NAVIDROME_API_KEY` is set, the script uses it and ignores the username and password.

Make a separate API key for this script in Navidrome's web UI. That way you can revoke it without affecting your other players.

## Configuration

Edit the `CONFIG` block at the top of `setlist2navidrome.py`.

| Setting | Default | What it does |
|---|---|---|
| `BANDS` | `["Sisters of Mercy"]` | Bands to look up. Each one is matched to the correct artist on setlist.fm. |
| `CITY` | `"Melbourne"` | City filter. `""` means any city. |
| `COUNTRY_CODE` | `"AU"` | ISO country code. It stops "Melbourne" from also matching Melbourne, Florida. `""` means any country. |
| `VENUE` | `""` | Venue filter, e.g. `"Forum Melbourne"`. |
| `TOUR` | `""` | Tour name filter. |
| `YEAR` | `None` | Only shows from this year, e.g. `2024`. |
| `MAX_SETLISTS` | `10` | How many matching shows to fetch per band, newest first. Shows with an empty setlist are skipped. |
| `MODE` | `"latest"` | How the playlist is built (see below). |
| `TOP_N` | `25` | How many songs to keep in `top` mode. |
| `DEDUPE` | `True` | Removes repeated songs. |
| `SKIP_COVERS` | `False` | Leaves out songs the band covered. |
| `SKIP_TAPE` | `True` | Leaves out intro tapes and walk-on music. |
| `PER_BAND_PLAYLIST` | `True` | `True` makes one playlist per band. `False` makes one combined playlist. |
| `PLAYLIST_NAME` | `"Live: {band} ({where})"` | Name for per-band playlists. Placeholders: `{band}`, `{where}`, `{mode}`. |
| `COMBINED_NAME` | `"Live setlists ({where})"` | Name for the combined playlist. |
| `MATCH_THRESHOLD` | `0.85` | How closely a library title must match the setlist title (0–1). Lower it if too many songs are missed. Raise it if wrong songs get matched. |
| `DRY_RUN` | `False` | Shows what would happen without changing Navidrome. |

`{where}` is built from your venue, city and year filters, e.g. `Melbourne, 2024`. If none are set, it's `anywhere`.

### Modes

| Mode | Result |
|---|---|
| `latest` | The setlist from the most recent matching show, in the order it was played. |
| `top` | The songs played at the most of the fetched shows, ranked by how many shows they appeared in. |
| `all` | Every fetched show back to back, oldest first. Set `DEDUPE = False` to keep repeated songs. |

## Usage

```bash
chmod +x setlist2navidrome.py
./setlist2navidrome.py
```

For the first run, set `DRY_RUN = True` to check the matches before anything is created.

Example output:

```
== The Sisters of Mercy ==
  10 setlist(s); newest: 14-03-2024  Palais Theatre, Melbourne
    + Dominion/Mother Russia  ->  The Sisters of Mercy / Floodland
    + Alice  ->  The Sisters of Mercy / Some Girls Wander by Mistake
    - Eyes of Caligula  (not in library)
    ...
  Matched 14/18
  Created playlist 'Live: The Sisters of Mercy (Melbourne)' (14 tracks)
```

`+` means the song was found in your library and `-` means it wasn't. The `-` lines double as a list of songs you don't have.

### Run on a schedule

Each run replaces a playlist's contents if one with the same name already exists. You can run it from cron to keep playlists current:

```cron
# Every Monday at 4am
0 4 * * 1  . $HOME/.config/setlist2navidrome.env && /path/to/setlist2navidrome.py >> $HOME/.local/state/setlist2navidrome.log 2>&1
```

In that env file, put `export` in front of each variable.

## How matching works

1. **Artist:** Each band name is looked up on setlist.fm, and shows are fetched by that artist's ID. That avoids mixing up bands with similar names.
2. **Song lookup:** Each setlist song is searched in Navidrome. Before comparing, the script ignores case, accents, and extras like `(Live)`, `[Remastered]` or `- 2019 Remaster`. It also treats `&` and `and` as the same and ignores a leading "The".
3. **Artist check:** A match only counts if it's by the same artist. If several versions match, studio versions are preferred over live ones.
4. **Covers:** A cover is searched under the original artist first, then under the band, in case you have the band's recorded version.
5. **Playlist:** If a playlist with that name already exists, its songs are replaced. Otherwise a new one is created.

## Limits and notes

- **setlist.fm rate limits:** about 2 requests per second and around 1,440 per day. The script waits between requests and retries if it gets rate-limited. Each band costs about 1 request for the lookup, plus 1 for every 20 shows fetched.
- **Setlist quality:** setlist.fm is edited by its users. Recent or small shows may be missing or incomplete.
- **Only songs you own:** the playlist can only contain songs that are in your Navidrome library.
- **Song medleys:** some setlist entries combine songs, e.g. `Dominion/Mother Russia`. These only match if your library has a track with the same name.

## Troubleshooting

| Problem | Fix |
|---|---|
| `Missing env vars: ...` | Export the variables listed in the message. |
| Navidrome error 42 | Your server is older than v0.65 and doesn't support API keys. Upgrade it, or use your username and password. |
| Navidrome error 44 | The API key is wrong or has been revoked. |
| Navidrome error 40 | Wrong username or password. |
| `HTTP Error 403` from setlist.fm | The setlist.fm API key is invalid or hasn't been approved yet. |
| `No setlists found` | Loosen the filters: clear `VENUE` or `TOUR`, set `YEAR = None`, or check the city's spelling on setlist.fm. |
| Many songs show `not in library` | Check that the artist tag in your library matches the band name, or lower `MATCH_THRESHOLD`. |
