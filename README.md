# 🎤 Letras — YouTube Lyrics Player

Play a YouTube song with lyrics, translations, guitar chords and tin whistle tabs.

[Live demo](https://fun-production-d221.up.railway.app/)

## Listening and practice

- Search by artist or song, paste a single YouTube video link, or play one of the 12 featured songs. Links from YouTube Music, Shorts, mobile and youtu.be work, including timestamps such as `?t=1m10s`.
- Switch between **YouTube**, **Spotify** and **Apple Music** below the search box. Selecting another source repeats the current search. Open a track in its service or use **Find lyrics** to choose a YouTube version for playback in Letras.
- Apple Music results use the [Apple Search API](https://performance-partners.apple.com/search-api) for Israel. Spotify links come from [ListenBrainz](https://labs.api.listenbrainz.org/spotify-id-from-metadata), which matches titles, artists and albums from Apple or MusicBrainz to Spotify track IDs. Coverage varies by recording. **Search all of Spotify** opens the full search on Spotify, even if matching is unavailable.
- Choose **With lyrics** or **Synced** to filter the results already loaded. Use **Check more versions** for another page. An unconfirmed result may still have lyrics in the video description or captions. Related results show the alternate query.
- Select a heart to save a favorite. Favorites, the last 30 opened songs with a known title, lyric size, instrument preferences and per-song offsets stay in this browser. Clear recent songs from History.
- Click a timed line to seek. When timing is estimated, tap the line being sung to correct the estimate. These corrections are also sent to the server. Use the timing controls to adjust the whole song.
- Use the repeat button to practice the current line and the speed button to cycle through available playback speeds. Scrolling pauses automatic following. **Follow lyrics** resumes it immediately.
- Select a language to translate the lyrics. The Share menu can copy a timed link, copy lyrics or download a Word file with the visible translation.

| Key | Action |
| --- | --- |
| `/` | Focus search outside the player |
| `?` | Show shortcuts |
| Space | Play or pause |
| Arrow keys | Previous or next line |
| R | Repeat current line |
| C / T | Guitar chords / whistle tabs |
| F / Z / M | Fullscreen / Zen / mute |

## Lyrics and instruments

The server checks LRClib, the video description and captions, then plain text sources
including Genius and lyrics.ovh. Timing can come from LRC line or word tags, captions,
or an optional helper that listens to the recording. The helper also estimates chords
and whistle notes. Already processed instrument files are bundled with the repository.
See `tools/helper.py` for the optional helper setup.

Successful searches are cached for five minutes and positive lyric checks for ten
minutes. The player requests the YouTube iframe API when a song opens. Embedded
playback, the available speeds and seeking depend on YouTube and the recording.

## Tech stack

| Layer | Tool |
|---|---|
| Backend | Python + Flask |
| YouTube search | YouTube Data API v3 (with `YOUTUBE_API_KEY`), yt-dlp as fallback |
| Music catalogs | Apple Search API and ListenBrainz Labs, no additional credentials |
| Video description + captions | YouTube Data API v3 / watch page, yt-dlp |
| Synced lyrics fallback | LRClib API |
| Song credits | MusicBrainz API |
| Translation | Google Translate with a browser fallback when the server is rate-limited |
| Frontend player | YouTube IFrame API + vanilla JS |
| Deployment | Docker + Gunicorn |

---

## Run locally

```bash
# Clone and install
git clone https://github.com/orimosenzon/letras.git
cd letras
pip install -r requirements.txt

# Start
python app.py
# → http://localhost:5001  (use localhost, not 127.0.0.1 — YouTube refuses to embed from the latter)
```

Optional environment variables:

| Variable | Effect |
|---|---|
| `YOUTUBE_API_KEY` | Search through the YouTube Data API v3 instead of scraping with yt-dlp. Free key, restricted to that API; ~99 searches/day on the default quota, after which the app falls back to yt-dlp by itself. |
| `GENIUS_TOKEN` | Adds Genius as a plain-lyrics fallback. |

`tools/measure_gap.py` runs a fixed sample of 40 Hebrew songs through a server's full pipeline and reports how many end up synced / plain / without lyrics — run it after touching any lyrics source or the title parsing.

---

## Tests

From the project root, run the server tests with `python3 -m unittest discover -s tests`.
The browser suite uses the local Flask template, simulated player and network responses.
It checks the main flows at 1280, 390 and 320 pixels. It needs Playwright and Chrome or Chromium.

```bash
python3 -m pip install playwright
python3 -m playwright install chromium
python3 tests/browser_smoke.py
```

## Project structure

```
app.py          — Flask routes, job tracking
transcriber.py  — search, lyrics pipeline, cache and translation
ytmeta.py       — video metadata and lyric alignment
helperq.py      — optional helper queue
templates/
  index.html    — player UI, search, real-time sync, translation
  icons.html    — inline SVG icons
assets/         — library.js, practice.js, letras.css, artwork and fonts
static/         — local song cache, excluded from public static routes
Dockerfile
```

---

## License

GPL-3.0 © 2026 Ori Mosenzon

Rubik is distributed under the SIL Open Font License. See [rubik-OFL.txt](assets/rubik-OFL.txt). The vinyl illustration and featured song artwork are original AI-generated illustrations.
