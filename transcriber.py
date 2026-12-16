# Copyright (C) 2026 Ori Mosenzon and Claude (Anthropic AI)
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
# See the LICENSE file for details.

import os
import re
import html
import html.parser
import difflib
import json
import hashlib
import logging
import logging.handlers
import time
import threading
from collections import OrderedDict
from functools import wraps
import tempfile
import urllib.request
import urllib.parse
import urllib.error
import concurrent.futures
import yt_dlp
import ytmeta

STATIC_DIR = os.environ.get("CACHE_DIR", os.path.join(os.path.dirname(__file__), "static"))
os.makedirs(STATIC_DIR, exist_ok=True)

LOG_PATH = os.environ.get("LOG_PATH", os.path.join(os.path.dirname(__file__), "letras.log"))
log = logging.getLogger("letras")
if not log.handlers:
    log.setLevel(logging.DEBUG)
    _fmt = logging.Formatter("%(asctime)s.%(msecs)03d %(levelname).1s %(message)s", "%H:%M:%S")
    _fh = logging.handlers.RotatingFileHandler(LOG_PATH, maxBytes=2_000_000, backupCount=2, encoding="utf-8")
    _fh.setFormatter(_fmt)
    log.addHandler(_fh)
    _sh = logging.StreamHandler()
    _sh.setFormatter(_fmt)
    _sh.setLevel(logging.INFO)
    log.addHandler(_sh)


def url_id(url: str) -> str:
    return hashlib.md5(url.encode()).hexdigest()[:12]


def read_song(path):
    """A partial file left by an older server is a cache miss."""
    try:
        with open(path) as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("segments"), list):
            return data
    except (OSError, ValueError):
        pass
    return None


def write_song(path, data):
    """Readers see either the previous complete song or the new complete song."""
    tmp = tempfile.NamedTemporaryFile(mode="w", dir=os.path.dirname(path), delete=False)
    try:
        with tmp:
            json.dump(data, tmp, ensure_ascii=False)
        os.replace(tmp.name, path)
    finally:
        if os.path.exists(tmp.name):
            os.unlink(tmp.name)


def _short_cache(limit, seconds, keep):
    """Small, time-bounded caches. Network calls never hold the lock."""
    def decorate(fn):
        entries = OrderedDict()
        lock = threading.Lock()

        @wraps(fn)
        def cached(*args, **kwargs):
            key = args, tuple(sorted(kwargs.items()))
            with lock:
                if key in entries:
                    expires, result = entries[key]
                    if expires > time.monotonic():
                        entries.move_to_end(key)
                        return result
                    del entries[key]
            result = fn(*args, **kwargs)
            if keep(result):
                with lock:
                    entries[key] = (time.monotonic() + seconds, result)
                    if len(entries) > limit:
                        entries.popitem(last=False)
            return result
        return cached
    return decorate


YOUTUBE_API_KEY = os.environ.get("YOUTUBE_API_KEY")
# After a quota error, skip the Data API for an hour rather than paying a failed
# round-trip on every search (the daily quota resets at midnight Pacific anyway).
_YT_API_PAUSED_UNTIL = 0.0
_ISO_DURATION = re.compile(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?")


def _iso_duration_seconds(s: str):
    """'PT1H26M59S' → 5219. None when the string is missing or malformed."""
    m = _ISO_DURATION.fullmatch(s or "")
    if not m:
        return None
    h, mi, se = (int(x) if x else 0 for x in m.groups())
    return h * 3600 + mi * 60 + se


def _search_youtube_api(query: str):
    """YouTube Data API v3 search → [{id, title, duration}], or None on any failure.

    Two calls: search.list (100 quota units) for the ids and titles, then
    videos.list (1 unit) for durations, which search.list doesn't return.
    None (not []) tells the caller to fall back to yt-dlp.
    """
    global _YT_API_PAUSED_UNTIL
    if time.time() < _YT_API_PAUSED_UNTIL:
        return None
    t0 = time.time()
    try:
        params = urllib.parse.urlencode({
            "part": "snippet", "type": "video", "maxResults": 10, "q": query, "key": YOUTUBE_API_KEY,
        })
        req = urllib.request.Request(f"https://www.googleapis.com/youtube/v3/search?{params}",
                                     headers={"User-Agent": "LetrasApp/1.0"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            found = json.loads(resp.read())
        entries = [{"id": it["id"]["videoId"], "title": html.unescape(it["snippet"]["title"]), "duration": None}
                   for it in found.get("items", []) if it.get("id", {}).get("videoId")]
        if not entries:
            # search.list occasionally returns an empty page for a query that has plenty of
            # hits a second later — let yt-dlp answer rather than show "no songs found"
            log.warning(f"youtube api returned 0 entries {time.time()-t0:.1f}s [{query!r}] — falling back to yt-dlp")
            return None
        params = urllib.parse.urlencode({
            "part": "contentDetails,snippet", "id": ",".join(e["id"] for e in entries), "key": YOUTUBE_API_KEY,
        })
        req = urllib.request.Request(f"https://www.googleapis.com/youtube/v3/videos?{params}",
                                     headers={"User-Agent": "LetrasApp/1.0"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            details = json.loads(resp.read())
        durations = {it["id"]: _iso_duration_seconds(it.get("contentDetails", {}).get("duration"))
                     for it in details.get("items", [])}
        for e in entries:
            e["duration"] = durations.get(e["id"])
        # The same call returns each video's description — keep it, lyrics often live there
        for it in details.get("items", []):
            sn = it.get("snippet", {})
            ytmeta.remember_meta(it["id"], {
                "title": sn.get("title") or "", "channel": sn.get("channelTitle") or "",
                "description": sn.get("description") or "", "duration": durations.get(it["id"]),
            })
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:300]
        if e.code == 403 and "quota" in body.lower():
            _YT_API_PAUSED_UNTIL = time.time() + 3600
            log.warning(f"youtube api quota exhausted — falling back to yt-dlp for an hour [{query!r}]")
        else:
            log.warning(f"youtube api FAILED {time.time()-t0:.1f}s HTTP {e.code} [{query!r}]: {body}")
        return None
    except Exception as e:
        log.warning(f"youtube api FAILED {time.time()-t0:.1f}s [{query!r}]: {e}")
        return None
    log.info(f"youtube api search {time.time()-t0:.1f}s [{query!r}] {len(entries)} entries")
    return entries


def _search_youtube_ytdlp(query: str, offset: int = 0, count: int = 12):
    """yt-dlp's ytsearch → [{id, title, duration}] for results offset+1..offset+count,
    or None on failure. Fewer than `count` entries means YouTube has no more.

    Keyless, but scrapes YouTube and is the part of the stack most likely to
    break in production (bot detection, 429s, extractor churn). A deeper page
    walks every page before it, so it gets slower with depth (~5s at 120).
    """
    ydl_opts = {
        "quiet": True,
        "extract_flat": True,
        "socket_timeout": 8,
        "retries": 1,
        "extractor_retries": 1,
        "no_warnings": True,
        "js_runtimes": {"node": {}},
        "playlist_items": f"{offset + 1}-{offset + count}",
    }
    t0 = time.time()
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(f"ytsearch{offset + count}:{query}", download=False)
    except Exception as e:
        log.error(f"youtube search FAILED {time.time()-t0:.1f}s [{query!r}]: {e}")
        return None
    if not info:
        return None
    log.info(f"youtube search {time.time()-t0:.1f}s [{query!r}] +{offset} "
             f"{len(info.get('entries') or [])} entries")
    return [{"id": e["id"], "title": e.get("title", "Unknown"), "duration": e.get("duration")}
            for e in (info.get("entries") or []) if e and e.get("id")]


SEARCH_PAGE = 12        # results per page
SEARCH_LIMIT = 120      # deeper pages take too long to be worth offering


@_short_cache(128, 300, lambda page: page.get("results"))
def search_songs(query: str, offset=None) -> dict:
    """Search YouTube → {"results": [...], "next": offset for the following page or None,
    "capped": True when the list stops at SEARCH_LIMIT rather than at YouTube's last result,
    "query": what was really searched, when the words as typed found nothing}.

    The first page (offset None) comes from the Data API when YOUTUBE_API_KEY is set, with
    yt-dlp as the fallback for any failure (quota, network). Further pages always come from
    yt-dlp: each API page would cost 100 quota units, and scrolling would burn the day's
    10,000 in minutes. The two rank slightly differently, so after an API first page the
    yt-dlp pages start from the top and the browser drops the songs it already shows.

    Lyrics availability is NOT checked here (LRClib takes ~3s per query) —
    the frontend fetches /api/lrc_check per result and fills badges in as
    they resolve, so the results screen appears right after the YouTube search.
    """
    first_page = offset in (None, 0)

    def page(q, offset):
        entries, next_offset = None, 0
        if offset is None:
            entries = _search_youtube_api(q) if YOUTUBE_API_KEY else None
            offset = 0
        if entries is None:
            entries = _search_youtube_ytdlp(q, offset, SEARCH_PAGE)
            if entries is None:
                return None, None
            next_offset = offset + SEARCH_PAGE if len(entries) >= SEARCH_PAGE else None
        return entries, next_offset

    entries, next_offset = page(query, offset)
    widened = None
    if entries == [] and first_page:
        # YouTube answers some plain song names with nothing at all ("עכשיו מעונן" reads to it
        # like a weather question). Saying that a song is wanted brings the results back.
        widened = query + (" שיר" if re.search(r"[\u0590-\u05FF]", query) else " song")
        # Don't spend more Data API quota on retries. Keep an artist and a keyword
        # when an entire phrase has no matches. The UI labels these as related.
        entries, next_offset = page(widened, 0)
        words = query.split()
        if entries == [] and len(words) >= 5:
            widened = " ".join([*words[:2], words[-1]])
            entries, next_offset = page(widened, 0)
    if entries is None:
        return {"results": [], "next": None, "error": "YouTube search is unavailable. Please try again."}
    capped = next_offset is not None and next_offset >= SEARCH_LIMIT
    if capped:
        next_offset = None

    candidates = []
    for entry in entries:
        vid_id = entry["id"]
        duration = entry.get("duration")
        candidates.append({
            "title": entry.get("title", "Unknown"),
            "url": f"https://www.youtube.com/watch?v={vid_id}",
            "thumbnail": f"https://i.ytimg.com/vi/{vid_id}/mqdefault.jpg",
            "duration": duration,
            # Videos longer than 15 min are concerts/compilations, not songs
            "lrc_status": "none" if duration and duration > 900 else "pending",
        })

    # Songs (checkable) first, long videos last
    candidates.sort(key=lambda c: c["lrc_status"] == "none")
    out = {"results": candidates, "next": next_offset, "capped": capped}
    if widened and candidates:
        out["query"] = widened      # further pages must ask for the same thing
    return out


@_short_cache(512, 600, lambda status: status in ("synced", "plain"))
def _check_lrclib(title: str, duration=None, video_id=None) -> str:
    """Check if lyrics are available for this result. Returns 'synced', 'plain', or 'none'.

    Badge check only — capped at 2 query waves to keep LRClib load sane when
    8 cards check at once. The full sweep runs when the user picks the song.
    When LRClib has nothing, lyrics in the video's own description still count.
    """
    results = _lrclib_search(title, duration, max_waves=2)
    if _pick_lrclib_result(results, title, duration, want_synced=True):
        return "synced"
    if _pick_lrclib_result(results, title, duration, want_synced=False):
        return "plain"
    if video_id:
        meta = ytmeta.video_meta(video_id)
        if meta and ytmeta.lyrics_from_description(meta["description"])[0]:
            return "plain"
    return "none"


VIDEO_ID = re.compile(r"[a-zA-Z0-9_-]{11}")


def youtube_id(url: str):
    """Accept links to individual videos, including mobile and shared links."""
    if not isinstance(url, str):
        return None
    try:
        parsed = urllib.parse.urlsplit(url if "://" in url else "https://" + url)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or parsed.username is not None:
        return None
    host = (parsed.hostname or "").removeprefix("www.")
    path = parsed.path.strip("/").split("/")
    if host == "youtu.be" and len(path) == 1:
        video = path[0]
    elif host in {"youtube.com", "music.youtube.com", "m.youtube.com", "youtube-nocookie.com"}:
        if path == ["watch"]:
            video = urllib.parse.parse_qs(parsed.query).get("v", [""])[0]
        elif len(path) == 2 and path[0] in {"embed", "shorts", "live", "v"}:
            video = path[1]
        else:
            return None
    else:
        return None
    return video if VIDEO_ID.fullmatch(video) else None


def video_url(video_id):
    return f"https://www.youtube.com/watch?v={video_id}"


def _norm_ws(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


_LRCLIB_CACHE = {}
_LRCLIB_CACHE_LOCK = threading.Lock()
_LRCLIB_CACHE_TTL = 600  # seconds
# LRClib is a free community service and throttles bursts — cap our concurrency
_LRCLIB_SEM = threading.Semaphore(6)


def _lrclib_request(params: dict):
    """One LRClib search request with retries on transient failure. Memoized (10 min TTL)."""
    key = urllib.parse.urlencode(sorted(params.items()))
    now = time.time()
    with _LRCLIB_CACHE_LOCK:
        hit = _LRCLIB_CACHE.get(key)
        if hit and now - hit[0] < _LRCLIB_CACHE_TTL:
            log.debug(f"lrclib cache-hit [{key}] {len(hit[1])} results")
            return hit[1]

    url = f"https://lrclib.net/api/search?{key}"
    results, last_err = None, None
    t0 = time.time()
    for attempt in range(2):
        try:
            with _LRCLIB_SEM:
                req = urllib.request.Request(url, headers={"User-Agent": "LetrasApp/1.0"})
                with urllib.request.urlopen(req, timeout=12) as resp:
                    results = json.loads(resp.read())
            break
        except Exception as e:
            last_err = e
            log.debug(f"lrclib attempt {attempt+1} failed [{key}]: {e}")
            time.sleep(0.7)
    if results is None:
        log.warning(f"lrclib FAILED after retries {time.time()-t0:.1f}s [{key}]: {last_err}")
        return []
    synced_n = sum(1 for r in results if r.get("syncedLyrics"))
    log.debug(f"lrclib {time.time()-t0:.1f}s [{key}] {len(results)} results ({synced_n} synced)")
    with _LRCLIB_CACHE_LOCK:
        _LRCLIB_CACHE[key] = (now, results)
        if len(_LRCLIB_CACHE) > 2000:
            _LRCLIB_CACHE.clear()
    return results


_JUNK_WORDS = re.compile(
    r'\b(official|video|audio|lyrics?|lyric|hd|hq|4k|remaster(?:ed)?|version|'
    r'original|live|full|album|clip|visualizer|mv|19\d\d|20\d\d)\b',
    re.IGNORECASE,
)
# Hebrew uploaders' equivalents: "(קליפ רשמי)", "- כתוביות", "לייב", "אודיו". \b doesn't
# work for Hebrew letters, so these are matched between whitespace/edges instead.
_JUNK_WORDS_HE = re.compile(
    r'(?<!\S)(ה?קליפ|ה?רשמי|כתוביות|לייב|אודיו|ה?גרסה|ברצף|הופעה)(?!\S)'
)


def _strip_junk(s: str) -> str:
    """Remove YouTube-title junk words; returns original if stripping empties it."""
    if not s:
        return s
    stripped = _norm_ws(_JUNK_WORDS_HE.sub(' ', _JUNK_WORDS.sub(' ', s)))
    return stripped or s


def _script_runs(text: str) -> list:
    """Split mixed-script text into contiguous same-script runs.

    'אייל גולן מלכת היופי שלי Eyal Golan' → ['אייל גולן מלכת היופי שלי', 'Eyal Golan'].
    Only returns runs when the text actually mixes Hebrew/Arabic with Latin.
    """
    is_rtl = lambda c: '֐' <= c <= 'ۿ'
    is_lat = lambda c: c.isascii() and c.isalpha()
    runs, cur, cur_kind = [], [], None
    for ch in text:
        kind = 'rtl' if is_rtl(ch) else ('lat' if is_lat(ch) else None)
        if kind is None:
            cur.append(ch)
            continue
        if cur_kind is None or kind == cur_kind:
            cur_kind = cur_kind or kind
            cur.append(ch)
        else:
            runs.append((_norm_ws(''.join(cur)), cur_kind))
            cur, cur_kind = [ch], kind
    if cur and cur_kind:
        runs.append((_norm_ws(''.join(cur)), cur_kind))
    kinds = {k for _, k in runs}
    if len(kinds) < 2:
        return []
    return [r for r, _ in runs if len(r.split()) >= 2]


def _lrclib_search(title: str, duration=None, max_waves=None) -> list:
    """Search LRClib with several query variants built from the YouTube title.

    Raw YouTube titles ("Artist - Song (Official Video) | Channel") return zero
    results from LRClib's fuzzy search, so we try progressively looser queries
    and merge results. Stops early once an acceptable synced match is found.
    """
    song, artist = _parse_title_artist(title)
    cleaned = _norm_ws(re.sub(r'[\(\)\[\]|]', ' ', re.sub(r'\s*[\(\[][^\)\]]*[\)\]]', '', title)))
    song_c, artist_c = _strip_junk(song), _strip_junk(artist) if artist else None

    variants = []
    if artist_c:
        variants.append({"track_name": song_c, "artist_name": artist_c})
        variants.append({"q": _norm_ws(f"{song_c} {artist_c}")})
    variants.append({"q": song_c})
    # Bilingual/multi-part titles ("Lifney She'Yigamer - עידן רייכל - לפני שייגמר"):
    # each dash-separated segment is a candidate song name
    for seg in song.split(' - '):
        seg = _strip_junk(seg.strip())
        if seg and seg.lower() != song_c.lower():
            variants.append({"q": seg})
    # Dash-less mixed-script titles ("אייל גולן מלכת היופי שלי Eyal Golan"):
    # each same-script run is a candidate query
    if not artist:
        for run in _script_runs(cleaned):
            variants.append({"q": _strip_junk(run)})
    if artist_c:
        # YouTube titles can be "Song - Artist" as well as "Artist - Song"
        variants.append({"track_name": artist_c, "artist_name": song_c})
        # ...and when the "artist" part is really the song, the artist part alone is the
        # query that finds it ("הבוקר את הולכת - רמי קליינשטיין והראל סקעת")
        variants.append({"q": artist_c})
    variants.append({"q": _strip_junk(cleaned.replace(' - ', ' '))})
    variants.append({"q": cleaned})

    # Deduplicate variants, preserving order
    seen_v, uniq = set(), []
    for v in variants:
        key = tuple(sorted((k, val.lower()) for k, val in v.items() if val))
        if key and key not in seen_v:
            seen_v.add(key)
            uniq.append(v)

    # LRClib search takes ~3s per query, so run variants in parallel waves of 3
    # with an early stop between waves once an acceptable synced match is held
    t0 = time.time()
    merged, seen = [], set()
    waves_run = 0
    for i in range(0, len(uniq), 3):
        if max_waves and waves_run >= max_waves:
            break
        wave = uniq[i:i + 3]
        waves_run += 1
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(wave)) as ex:
            wave_results = list(ex.map(_lrclib_request, wave))
        for results in wave_results:
            for r in results:
                rid = r.get("id")
                if rid in seen:
                    continue
                seen.add(rid)
                merged.append(r)
        if _pick_lrclib_result(merged, title, duration, want_synced=True):
            break
    log.info(f"lrclib_search {time.time()-t0:.1f}s [{title[:50]!r}] "
             f"{waves_run} waves, {len(merged)} results "
             f"({sum(1 for r in merged if r.get('syncedLyrics'))} synced)")
    return merged


def _pick_lrclib_result(results: list, title: str, duration=None, want_synced=True):
    """Pick the LRClib result best matching the YouTube title (and duration, if known)."""
    field = "syncedLyrics" if want_synced else "plainLyrics"
    pool = [r for r in results if r.get(field)]
    # A wildly different duration means a different recording — sync would be useless.
    # Plain text doesn't care about timing, so no duration gate there.
    if duration and want_synced:
        pool = [r for r in pool
                if not r.get("duration") or abs(float(r["duration"]) - float(duration)) <= 120]
    if not pool:
        return None

    song, artist = _parse_title_artist(title)

    def _sim(a: str, b: str) -> float:
        a, b = _norm_ws(a).lower(), _norm_ws(b).lower()
        if not a or not b:
            return 0.0
        if a == b:
            return 1.0
        if a in b or b in a:
            return 0.8
        aw, bw = set(a.split()), set(b.split())
        return len(aw & bw) / max(len(aw), len(bw)) if aw and bw else 0.0

    def score(r):
        """Returns (total_score, track_name_similarity)."""
        track, art = r.get("trackName", ""), r.get("artistName", "")
        # Try both assignments — _parse_title_artist may have song/artist swapped.
        # Track-name match weighs double: matching the artist alone must never win.
        # The swapped assignment counts only with real evidence of reversal
        # (result's artistName resembles our parsed "song") — otherwise a result
        # whose track name merely CONTAINS the artist (e.g. 'נעמי שמר / אנשים
        # טובים') would hijack the pick. A track name IDENTICAL to our "artist" plus
        # any word in common on the other side is evidence too: 'הבוקר את הולכת -
        # רמי קליינשטיין והראל סקעת' vs LRClib's 'רמי קלינשטיין — הבוקר את הולכת'.
        a1 = 2 * _sim(song, track) + _sim(artist or "", art)
        swapped = bool(artist) and (_sim(song, art) >= 0.5 or
                                    (_sim(artist, track) == 1.0 and _sim(song, art) > 0))
        a2 = 2 * _sim(artist or "", track) + _sim(song, art) if swapped else -1.0
        s, track_sim = (a1, _sim(song, track)) if a1 >= a2 else (a2, _sim(artist or "", track))
        art_sim = _sim(artist or "", art) if a1 >= a2 else _sim(song, art)
        if duration and r.get("duration"):
            diff = abs(float(r["duration"]) - float(duration))
            if diff <= 10:
                s += 1.0 - diff / 15  # closer duration = better sync timing
            elif diff > 30:
                s -= 0.5
        # Prefer studio recordings unless the video itself is a live one
        if "live" in track.lower() and "live" not in title.lower():
            s -= 0.15
        return s, track_sim, art_sim

    best = max(pool, key=lambda r: score(r)[0])
    # The result's track name must actually resemble the song —
    # otherwise a fuzzy search can attach a random song by the same artist
    best_score, best_track_sim, best_art_sim = score(best)
    accepted = best_track_sim >= 0.3
    # Nothing ties the result to this artist AND it runs a different length: that is
    # another song that shares a word with the title ('… - MALE VERSION' → 'Male' by
    # someone else), not a recording of this one
    if accepted and best_art_sim == 0 and duration and best.get("duration") \
            and abs(float(best["duration"]) - float(duration)) > 10:
        accepted = False
    log.debug(f"pick[{'synced' if want_synced else 'plain'}] "
              f"{'OK' if accepted else 'REJECT'} score={best_score:.2f} track_sim={best_track_sim:.2f} "
              f"[{best.get('artistName','')!r} — {best.get('trackName','')!r} d={best.get('duration')}] "
              f"for [{title[:50]!r} d={duration}]")
    return best if accepted else None


SYNCED_SOURCES = {"youtube_captions", "lrclib", "description_synced"}
# Bumped when a source's output changes shape, so stale cache entries are rebuilt
CACHE_VERSION = 2


def process_url(url: str, title: str = "", on_stage=None, duration=None, hold_auto=False):
    """Find a song's lyrics → the song data that is cached and sent to the page.

    `hold_auto` is for a caller that can listen to the recording itself (the helper machine):
    YouTube's automatic captions are then never taken as the lyrics, since their text is
    poor. They only lend their timing to lyrics a person wrote, and come back under
    "auto_captions" for the caller to fall back on.
    """
    t_start = time.time()

    def stage(s):
        log.info(f"process stage={s} +{time.time()-t_start:.1f}s [{title[:50]!r}]")
        if on_stage:
            on_stage(s)

    vid_id = url_id(url)
    transcript_path = os.path.join(STATIC_DIR, f"{vid_id}.json")
    yt_id = youtube_id(url)

    cached = read_song(transcript_path)
    if cached:
        # If lyrics were never found, try again (new sources may be available now).
        # Old caption transcripts repeated every line and are rebuilt too.
        stale_captions = cached.get("source") == "youtube_captions" and cached.get("v", 1) < CACHE_VERSION
        if cached.get("source") == "none" or stale_captions or not cached.get("title"):
            title = title or cached.get("title") or ""
            log.info(f"process: retrying cached 'none' song [{title[:50]!r}]")
        else:
            # Cached with plain lyrics only — try upgrading to synced (LRClib
            # grows over time, and the original fetch may have hit a transient failure)
            # Lyrics already timed by the helper machine stay as they are, except its own
            # transcript by ear, which any written lyrics should replace
            if cached.get("source") not in SYNCED_SOURCES and \
                    (cached.get("source") == "ear" or not cached.get("timing")):
                lrc = _try_lrclib(cached.get("title") or title, duration)
                if lrc:
                    log.info(f"process: upgraded cached plain→synced [{title[:50]!r}]")
                    cached["segments"] = lrc
                    cached["source"] = "lrclib"
                    cached["synced"] = True
                    cached.pop("timing", None)
                    # Old translations are aligned to the old segment list
                    cached.pop("translations", None)
                    cached.pop("anchors", None)
                    write_song(transcript_path, cached)
            stage("cached")
            # Backfill credits if missing or from old search logic (credits_version < 6)
            # v3: added score-based confidence threshold to avoid wrong performers
            # v4: fixed bilingual title parsing (strip Latin transliteration suffixes)
            # v5: try both Artist-Song and Song-Artist orderings, pick best title match
            # v6: prefer YouTube artist if MusicBrainz performer doesn't match it
            if cached.get("credits_version", 1) < 6 and time.time() >= cached.get("credits_retry_at", 0):
                credits = _fetch_credits(cached.get("title", title))
                _apply_credits(cached, credits)
                cached["lang"] = _detect_language(_lyrics_text(cached.get("segments", [])))
                write_song(transcript_path, cached)
            return cached

    # A shared /song/<id> link arrives with no title — ask YouTube what the video is
    if not title and yt_id:
        stage("lookup")
        meta = ytmeta.video_meta(yt_id)
        if meta:
            title = meta["title"]
            duration = duration or meta.get("duration")

    # LRClib synced first (reliable, purpose-built for lyrics). Then YouTube itself:
    # the uploader's description for the words, the caption track for the timing.
    # Plain-text databases come last.
    stage("lrclib")
    lrc = _try_lrclib(title, duration) if title else None
    meta = info = None
    timing = auto_captions = None
    if lrc and yt_id:
        # LRClib matched on the title alone. When the uploader printed the lyrics under
        # the video and they are a different text, LRClib found some other song that
        # happens to share the name — the uploader's own words win.
        meta = ytmeta.video_meta(yt_id)
        desc, marked = ytmeta.lyrics_from_description((meta or {}).get("description"))
        if desc and marked and not ytmeta.same_song(desc, lrc):
            log.info(f"pipeline lrclib match rejected: description lyrics differ [{title[:50]!r}]")
            lrc = None
    if lrc:
        segments, source = lrc, "lrclib"
    else:
        stage("captions")
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
            f_info = ex.submit(ytmeta.fetch_youtube_info, url)
            f_meta = ex.submit(ytmeta.video_meta, yt_id)
            info, meta = f_info.result(), f_meta.result()
        if not title:
            title = (meta or info or {}).get("title") or ""
        description = (meta or {}).get("description") or (info or {}).get("description") or ""
        desc, marked = ytmeta.lyrics_from_description(description)
        captions = (info or {}).get("captions")
        captions_auto = (info or {}).get("captions_auto", False)
        aligned = ytmeta.align_to_captions(desc, captions) if desc and captions else None
        log.info(f"pipeline description={len(desc)} lines{' (marked)' if marked else ''} "
                 f"captions={len(captions) if captions else 0}{' (auto)' if captions_auto else ''} "
                 f"aligned={'yes' if aligned else 'no'} [{title[:50]!r}]")
        segments, source = [], "none"
        if aligned:
            segments, source = aligned, "description_synced"
        elif captions and not captions_auto:
            segments, source = captions, "youtube_captions"      # hand-made subtitles
        elif desc and (marked or not captions):
            segments, source = desc, "description"
        elif captions and not hold_auto:
            segments, source = captions, "youtube_captions"
        if source == "none" and title:
            stage("plain")
            for name, fn in (("lrclib_plain", lambda: _try_lrclib_plain(title, duration)),
                             ("genius", lambda: _try_genius(title, (meta or info or {}).get("channel") or "")),
                             ("lyrics_ovh", lambda: _try_lyrics_ovh(title))):
                plain = fn()
                log.info(f"pipeline {name}={'found' if plain else 'miss'} [{title[:50]!r}]")
                if plain:
                    segments, source = plain, name
                    break
        if hold_auto and captions and captions_auto:
            auto_captions = captions
            if source not in SYNCED_SOURCES and segments:
                timed = ytmeta.align_to_captions(segments, captions)
                if timed:
                    segments, timing = timed, "captions"

    credits = _fetch_credits(title) if title else {}
    if source in ("description", "description_synced") and not _parse_title_artist(title)[1]:
        # A self-published song with a bare title: MusicBrainz would answer with some
        # unrelated song of the same name, while the channel IS the artist
        channel = (meta or info or {}).get("channel")
        credits = {"performer": channel} if channel else {}
    lang = _detect_language(_lyrics_text(segments))
    data = {
        "id": vid_id, "title": title, "url": url,
        "segments": segments, "source": source,
        "synced": source in SYNCED_SOURCES or bool(timing),
        "lang": lang,
        "v": CACHE_VERSION,
    }
    _apply_credits(data, credits)
    if timing:
        data["timing"] = timing
    write_song(transcript_path, data)
    if auto_captions:
        data = dict(data, auto_captions=auto_captions)
    return data


def _song_artist_attempts(title: str):
    """Candidate (song, artist) pairs for plain-lyrics APIs, best guesses first."""
    song, artist = _parse_title_artist(title)
    attempts = [(song, artist)]
    if artist:
        attempts.append((artist, song))  # YouTube titles can be "Song - Artist" too
    stripped = _norm_ws(_JUNK_WORDS.sub(' ', song))
    if stripped and stripped.lower() != song.lower():
        attempts.append((stripped, artist))
    # Multi-part bilingual songs: each dash segment is a candidate song name
    for seg in song.split(' - '):
        seg = seg.strip()
        if seg and seg.lower() != song.lower():
            attempts.append((seg, artist))
    seen, uniq = set(), []
    for s, a in attempts:
        key = (s.lower(), (a or "").lower())
        if s and key not in seen:
            seen.add(key)
            uniq.append((s, a))
    return uniq


class _GeniusPage(html.parser.HTMLParser):
    """The lyrics out of a Genius song page: the text of its lyrics containers, a line per
    <br>, without the header Genius puts inside the first one."""

    _VOID = {"br", "img", "input", "hr", "meta", "link", "source", "wbr", "path"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.depth = 0          # how deep inside a lyrics container
        self.skip = 0           # how deep inside a part of it that is not lyrics
        self.text = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if not self.depth:
            if attrs.get("data-lyrics-container") == "true":
                self.depth = 1
                self.text.append("\n")
            return
        if tag == "br":
            if not self.skip:
                self.text.append("\n")
            return
        if tag in self._VOID:
            return
        self.depth += 1
        if self.skip or attrs.get("data-exclude-from-selection") == "true":
            self.skip += 1

    def handle_startendtag(self, tag, attrs):
        if self.depth and tag == "br" and not self.skip:
            self.text.append("\n")

    def handle_endtag(self, tag):
        if not self.depth or tag in self._VOID:
            return
        self.depth -= 1
        if self.skip:
            self.skip -= 1

    def handle_data(self, data):
        if self.depth and not self.skip:
            self.text.append(data)


_GENIUS_UA = {"User-Agent": "LetrasApp/1.0"}
_genius_off_until = 0.0     # Genius turns some networks away; no point asking again for a while
_GENIUS_SECTION = re.compile(r"^\s*[\[［].{0,60}[\]］]\s*$")
_GENIUS_NOT_A_SONG = re.compile(r"\b(translations?|traducci[oó]n|übersetzung|annotated|tracklist|"
                                r"romanized|instrumental|remix)\b|תרגום", re.IGNORECASE)


def _match_key(s: str) -> list:
    """Words of a name, ready to compare: no punctuation, no niqqud, lower case."""
    s = re.sub(r"[֑-ׇ]", "", s or "").lower()
    return re.sub(r"[^\w\s]|_", " ", s).split()


def _names_in(part: str, haystack: list) -> bool:
    """Is this name (a song's or an artist's) spelled out, in order, inside the words of a
    video's title? A letter of difference per word is let through (קליינשטיין / קלינשטיין)."""
    words = _match_key(part)
    if not words or len(words) > len(haystack):
        return False
    same = lambda a, b: a == b or (min(len(a), len(b)) >= 4 and
                                   difflib.SequenceMatcher(None, a, b).ratio() >= 0.85)
    return any(all(same(w, haystack[i + k]) for k, w in enumerate(words))
               for i in range(len(haystack) - len(words) + 1))


def _genius_pick(hits: list, title: str, about: str = ""):
    """The search hit that is this video's song, or None. Genius names Hebrew songs twice,
    'Achshav Meunan - עכשיו מעונן' by 'Aviv Geffen - אביב גפן'; either spelling counts. The
    song's name must be in the video's title, and the artist's in the title or the channel:
    a name alone is shared by too many songs."""
    in_title = _match_key(title)
    anywhere = in_title + _match_key(about)
    best = None
    for h in hits:
        r = h.get("result") or {}
        name, artist = r.get("title") or "", (r.get("primary_artist") or {}).get("name") or ""
        if r.get("instrumental") or r.get("lyrics_state") != "complete" or not r.get("url"):
            continue
        if _GENIUS_NOT_A_SONG.search(name) and not _GENIUS_NOT_A_SONG.search(title):
            continue
        if artist.lower().startswith("genius "):        # Genius's own translation pages
            continue
        split = lambda s: [p for p in re.split(r"\s+[-–—/]\s+", re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", "", s)) if p.strip()]
        names = [p for p in split(name) if _names_in(p, in_title)]
        if not names or not any(_names_in(p, anywhere) for p in split(artist)):
            continue
        score = max(len(_match_key(p)) for p in names)      # the longest name that fits
        if best is None or score > best[0]:
            best = (score, r)
    return best[1] if best else None


def _genius_lyrics(page_url: str):
    req = urllib.request.Request(page_url, headers=_GENIUS_UA)
    with urllib.request.urlopen(req, timeout=8) as resp:
        page = resp.read().decode("utf-8", "replace")
    parser = _GeniusPage()
    parser.feed(page)
    lines, gap = [], False
    for line in "".join(parser.text).split("\n"):
        line = _norm_ws(line)
        if not line or _GENIUS_SECTION.match(line):     # "[Chorus]", "[בית ראשון]"
            gap = True
            continue
        lines.append(("\n" if gap and lines else "") + line)
        gap = False
    return _plain_segments("\n".join(lines))


def _try_genius(title: str, about: str = "") -> list:
    """Plain lyrics from Genius, through the search its own site uses (no key needed).

    `about` is whatever else is known of the video (its channel): the artist's name is
    often there and not in the title.
    """
    song, artist = _parse_title_artist(title)
    cleaned = _strip_junk(_norm_ws(re.sub(r'[\(\)\[\]|]', ' ', re.sub(r'\s*[\(\[][^\)\]]*[\)\]]', '', title))))
    queries = [_norm_ws(f"{_strip_junk(song)} {_strip_junk(artist)}") if artist else None,
               cleaned.replace(" - ", " "), _strip_junk(song)]
    # A title in two scripts ('Ha Kol Ober Jabibi - Layla  הכל עובר חביבי  הלילה') finds
    # nothing whole; each script on its own does
    queries[1:1] = [_strip_junk(run) for run in _script_runs(cleaned.replace(" - ", " "))]
    global _genius_off_until
    if time.time() < _genius_off_until:
        return None
    seen, started = set(), time.time()
    try:
        for q in queries:
            # A song is waiting on this: twelve seconds in all, however slow Genius is today
            if not q or q.lower() in seen or len(seen) >= 4 or time.time() - started > 12:
                continue
            seen.add(q.lower())
            t0 = time.time()
            url = "https://genius.com/api/search/song?" + urllib.parse.urlencode({"q": q[:120], "per_page": 8})
            with urllib.request.urlopen(urllib.request.Request(url, headers=_GENIUS_UA), timeout=6) as resp:
                found = json.loads(resp.read())
            hits = [h for s in (found.get("response") or {}).get("sections") or [] for h in s.get("hits") or []]
            pick = _genius_pick(hits, title, about)
            log.debug(f"genius {time.time()-t0:.1f}s [{q!r}] {len(hits)} hits, "
                      f"{'picked ' + pick['url'] if pick else 'none fits'}")
            if not pick:
                continue
            segs = _genius_lyrics(pick["url"])
            if len(segs) >= 4:
                log.info(f"using genius lyrics ({len(segs)} lines, {pick['url']}) [{title[:50]!r}]")
                return segs
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 429):
            _genius_off_until = time.time() + 3600
        log.warning(f"genius refused ({e.code}) [{title[:50]!r}]")
    except Exception as e:
        log.warning(f"genius failed [{title[:50]!r}]: {str(e)[:120]}")
    return None


def _try_lyrics_ovh(title: str) -> list:
    """Fetch plain lyrics from lyrics.ovh (free, no auth)."""
    for song_title, artist in _song_artist_attempts(title)[:3]:
        if not artist:
            continue
        url = f"https://api.lyrics.ovh/v1/{urllib.parse.quote(artist)}/{urllib.parse.quote(song_title)}"
        t0 = time.time()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "LetrasApp/1.0"})
            with urllib.request.urlopen(req, timeout=6) as resp:
                data = json.loads(resp.read())
            lyrics = data.get("lyrics", "").strip()
            log.debug(f"lyrics.ovh {time.time()-t0:.1f}s [{song_title!r}/{artist!r}] "
                      f"{'hit' if lyrics else 'miss'}")
            if lyrics:
                segs = _plain_segments(lyrics)
                if segs:
                    log.info(f"using lyrics.ovh ({len(segs)} lines) [{title[:50]!r}]")
                    return segs
        except Exception as e:
            log.debug(f"lyrics.ovh miss [{song_title!r}/{artist!r}]: {e}")
    return None


def _plain_segments(text: str) -> list:
    """Plain lyrics text → unsynced segments; a blank line marks the next line as a new stanza."""
    segs, gap = [], False
    for line in text.replace("\r", "").split("\n"):
        line = line.strip()
        if not line:
            gap = True
            continue
        seg = {"text": line, "start": None, "end": None, "words": []}
        if gap and segs:
            seg["stanza"] = True
        gap = False
        segs.append(seg)
    return segs


def _try_lrclib_plain(title: str, duration=None):
    """Fetch unsynced plain text lyrics from LRClib as static segments."""
    results = _lrclib_search(title, duration)
    best = _pick_lrclib_result(results, title, duration, want_synced=False)
    if best:
        segs = _plain_segments(best["plainLyrics"])
        if segs:
            log.info(f"using lrclib plain lyrics ({len(segs)} lines) [{title[:50]!r}]")
            return segs
    return None


def _try_lrclib(title: str, duration=None):
    """Search LRClib.net for synced lyrics best matching the title (and duration)."""
    results = _lrclib_search(title, duration)
    best = _pick_lrclib_result(results, title, duration, want_synced=True)
    if best:
        segments = _parse_lrc(best["syncedLyrics"])
        if segments:
            log.info(f"using lrclib synced ({len(segments)} lines) "
                     f"[{best.get('artistName')} — {best.get('trackName')}] for [{title[:50]!r}]")
            return segments
    return None


def _parse_lrc(lrc: str):
    """Read whole or fractional timestamps, repeated verses and inline word times."""
    stamp = r"(\d{1,3}):([0-5]\d(?:[.,]\d{1,3})?)"
    line_time = re.compile(r"\[" + stamp + r"\]")
    word_time = re.compile(r"<" + stamp + r">")

    def seconds(match):
        return int(match[1]) * 60 + float(match[2].replace(",", "."))

    rows = []
    for raw in lrc.splitlines():
        raw = raw.lstrip("\ufeff \t")
        starts = []
        while (match := line_time.match(raw)):
            starts.append(seconds(match))
            raw = raw[match.end():].lstrip()
        if not starts or not raw:
            continue

        markers = list(word_time.finditer(raw))
        text = word_time.sub("", raw).strip()
        if not text:
            continue
        words = []
        if markers and markers[0].start() == 0:
            for i, marker in enumerate(markers):
                following = markers[i + 1] if i + 1 < len(markers) else None
                part = raw[marker.end():following.start() if following else None].strip()
                if part:
                    words.append((part, seconds(marker), seconds(following) if following else None))
        for start in starts:
            rows.append((start, text, words, start - starts[0]))

    rows.sort(key=lambda row: row[0])
    segments = []
    for i, (start, text, parts, shift) in enumerate(rows):
        end = rows[i + 1][0] if i + 1 < len(rows) else start + 5.0
        words = []
        for part, at, until in parts:
            at += shift
            if at < start - .01 or at >= end or (words and words[-1]["start"] > at):
                words = []  # Invalid inline times should not lose the line.
                break
            stop = min(end, until + shift) if until is not None else end
            words.append({"word": part, "start": round(at, 3), "end": round(max(at, stop), 3)})
        segments.append({"text": text, "start": round(start, 3), "end": round(end, 3), "words": words})
    return segments


def _lyrics_text(segments: list) -> str:
    """Concatenate all segment texts for language detection."""
    return " ".join(s.get("text", "") for s in segments[:20])


def _detect_language(text: str) -> str:
    """Detect language from lyrics text using Unicode script ranges and Latin heuristics."""
    if not text:
        return "en"
    counts = {
        "he": sum(1 for c in text if "\u0590" <= c <= "\u05FF"),
        "ar": sum(1 for c in text if "\u0600" <= c <= "\u06FF"),
        "ru": sum(1 for c in text if "\u0400" <= c <= "\u04FF"),
        "ja": sum(1 for c in text if "\u3040" <= c <= "\u30FF"),
        "ko": sum(1 for c in text if "\uAC00" <= c <= "\uD7AF"),
        "zh": sum(1 for c in text if "\u4E00" <= c <= "\u9FFF"),
    }
    threshold = len(text) * 0.08
    # Japanese can mix kanji with kana. Han characters alone previously
    # counted twice, so Chinese could never win a tie.
    if counts["ja"] > threshold:
        counts["ja"] += counts["zh"]
    best = max(counts, key=counts.get)
    if counts[best] > threshold:
        return best

    # Latin-script language detection via unique characters and common words
    lower = text.lower()
    words = set(re.findall(r"[a-záéíóúüñàâçèêëîïôùûœæ']+", lower))
    scores = {
        "es": (
            sum(1 for c in text if c in "áéíóúüñ¿¡") * 3 +
            len(words & {"el", "la", "los", "las", "de", "que", "y", "en", "un", "una",
                         "es", "se", "no", "con", "por", "su", "me", "mi", "te", "lo"})
        ),
        "pt": (
            sum(1 for c in text if c in "ãõáéíóúâêôçà") * 3 +
            len(words & {"o", "a", "os", "as", "de", "que", "e", "em", "um", "uma",
                         "não", "com", "por", "seu", "sua", "me", "te", "se", "ao"})
        ),
        "fr": (
            sum(1 for c in text if c in "àâçèéêëîïôùûœæ") * 3 +
            len(words & {"le", "la", "les", "de", "que", "et", "en", "un", "une",
                         "je", "tu", "il", "elle", "nous", "vous", "ils", "pas", "est"})
        ),
        "it": (
            sum(1 for c in text if c in "àèéìíîòóùú") * 3 +
            len(words & {"il", "lo", "la", "i", "gli", "le", "di", "che", "e", "in",
                         "un", "una", "non", "mi", "ti", "si", "ho", "sei", "sono"})
        ),
        "de": (
            sum(1 for c in text if c in "äöüß") * 4 +
            len(words & {"ich", "du", "er", "sie", "es", "wir", "die", "der", "das",
                         "und", "in", "ist", "nicht", "ein", "eine", "mit", "auf"})
        ),
    }
    best_latin = max(scores, key=scores.get)
    if scores[best_latin] >= 4:
        return best_latin
    return "en"


def _parse_title_artist(title: str):
    """Split a YouTube title into (song_title, artist_or_None), stripping suffixes like (Official Video).

    Handles bilingual YouTube titles like 'ריטה - מחכה - Rita - Mehake' by stripping
    the Latin transliteration suffix from Hebrew song titles (and vice versa).
    """
    cleaned = re.sub(r'\s*[\(\[][^\)\]]*[\)\]]', '', title).strip()
    # Titles like "חלק מהזמן | Idan Amedi" or "Idan Amedi | עידן עמדי - אלייך":
    # keep the pipe-separated part that carries "Artist - Song", else the longest part
    if '|' in cleaned:
        parts = [p.strip() for p in cleaned.split('|') if p.strip()]
        with_dash = [p for p in parts if ' - ' in p]
        cleaned = with_dash[0] if with_dash else max(parts, key=len, default=cleaned)
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    # Split on a dash with space on at least one side ("ארצי- אף" / "ארצי -אף" / "א - ב").
    # A dash with no surrounding space is a hyphenated word (Jay-Z) — don't split.
    dash_split = re.split(r'\s+[-–—]\s*|\s*[-–—]\s+', cleaned, maxsplit=1)
    if len(dash_split) == 2 and dash_split[0].strip() and dash_split[1].strip():
        song = dash_split[1].strip()
        artist = dash_split[0].strip()
        # Strip transliteration suffixes: if song still contains " - ", drop any
        # segments that are purely Latin when the primary segment is non-Latin (Hebrew),
        # e.g. "מחכה - Rita - Mehake" → "מחכה"
        if ' - ' in song:
            is_non_latin = lambda s: any(ord(c) > 127 for c in s)
            segments = [s.strip() for s in song.split(' - ')]
            if is_non_latin(segments[0]):
                kept = [s for s in segments if is_non_latin(s)]
                song = ' - '.join(kept) if kept else segments[0]
        # 'נעמי שמר- "ירושלים של זהב"- כתוביות': the quoted phrase is the song, the rest is noise
        quoted = re.search(r'["“״]([^"”״]+)["”״]', song)
        if quoted and quoted.group(1).strip():
            song = quoted.group(1).strip()
        return song, artist
    # Handle format: Artist "Song Title" extra info  (e.g. live on Ed Sullivan)
    quote_match = re.search(r'["\u201c]([^"\u201d]+)["\u201d]', cleaned)
    if quote_match:
        song = quote_match.group(1).strip()
        before = cleaned[:quote_match.start()].strip().rstrip('-,').strip()
        artist = before if before else None
        return song, artist
    return cleaned or title, None


def _mb_search_recording(song_title: str, artist: str, headers: dict):
    """Search MusicBrainz for a recording. Returns (score, recordings list)."""
    mb_query = f'recording:"{song_title}"'
    if artist:
        mb_query += f' artist:"{artist}"'
    query = urllib.parse.urlencode({"query": mb_query, "fmt": "json", "limit": "5"})
    req = urllib.request.Request(
        f"https://musicbrainz.org/ws/2/recording?{query}", headers=headers
    )
    with urllib.request.urlopen(req, timeout=6) as resp:
        recordings = json.loads(resp.read()).get("recordings", [])
    top_score = int(recordings[0].get("score", 0)) if recordings else 0
    return top_score, recordings


_credits_paused_until = 0


def _apply_credits(data, credits):
    """A transient error should neither erase credits nor mark the lookup complete."""
    retry = credits.get("retry")
    for field in ("lyricist", "composer", "arranger", "performer"):
        if not retry or not data.get(field):
            data[field] = credits.get(field)
    if retry:
        data["credits_retry_at"] = time.time() + 900
    else:
        data["credits_version"] = 6
        data.pop("credits_retry_at", None)


def _fetch_credits(title: str) -> dict:
    """Fetch lyricist and composer from MusicBrainz. Returns dict with 'lyricist' and/or 'composer'."""
    global _credits_paused_until
    if time.time() < _credits_paused_until:
        return {"retry": True}
    headers = {"User-Agent": "LetrasApp/1.0 (https://github.com/orimosenzon/letras)"}
    song_title, artist = _parse_title_artist(title)
    performer = None
    try:
        # Step 1: search recording — try both "Artist - Song" and "Song - Artist"
        # orderings and pick whichever returns a top result whose title more closely
        # matches the queried song name. MusicBrainz scores are often equal (100) for
        # both, so title similarity is a better tiebreaker.
        def _title_sim(queried: str, returned: str) -> float:
            q, r = queried.lower().strip(), returned.lower().strip()
            if q == r:
                return 1.0
            if q in r or r in q:
                return 0.8
            q_words, r_words = set(q.split()), set(r.split())
            if q_words and r_words:
                return len(q_words & r_words) / max(len(q_words), len(r_words))
            return 0.0

        orig_artist = artist  # save before possible swap
        score, recordings = _mb_search_recording(song_title, artist, headers)
        sim = _title_sim(song_title, recordings[0]["title"]) if recordings else 0.0
        if artist and (sim < 1 or score < 100):
            rev_score, rev_recordings = _mb_search_recording(artist, song_title, headers)
            rev_sim = _title_sim(artist, rev_recordings[0]["title"]) if rev_recordings else 0.0
            if rev_sim > sim or (rev_sim == sim and rev_score > score):
                score, recordings = rev_score, rev_recordings
                song_title, artist = artist, song_title  # keep consistent for min_score logic

        if not recordings:
            return {}
        rec = recordings[0]
        mbid = rec["id"]

        # Extract performer from artist-credit in search result,
        # but only if MusicBrainz is confident this is the right recording.
        # Without an artist in the query the top result may be a random cover.
        min_score = 90 if not artist else 70
        artist_credits = rec.get("artist-credit", [])
        performer_names = [a["artist"]["name"] for a in artist_credits if isinstance(a, dict) and "artist" in a]
        performer = ", ".join(performer_names) if performer_names and score >= min_score else None

        # If orig_artist from the YouTube title doesn't match MusicBrainz performer at all,
        # prefer the YouTube artist — it's authoritative for the specific recording being played.
        if orig_artist and performer:
            orig_low = orig_artist.lower()
            mb_low = performer.lower()
            if orig_low not in mb_low and mb_low not in orig_low:
                performer = orig_artist

        # Step 2: recording → work-rels + artist-rels (for arranger at recording level)
        req = urllib.request.Request(
            f"https://musicbrainz.org/ws/2/recording/{mbid}?inc=work-rels+artist-rels&fmt=json", headers=headers
        )
        with urllib.request.urlopen(req, timeout=6) as resp:
            rec_data = json.loads(resp.read())

        arrangers = []
        for rel in rec_data.get("relations", []):
            if rel.get("target-type") == "artist":
                role = rel.get("type", "").lower()
                name = rel.get("artist", {}).get("name", "")
                if role == "arranger" and name:
                    arrangers.append(name)

        work_mbid = next(
            (r["work"]["id"] for r in rec_data.get("relations", []) if r.get("target-type") == "work"),
            None,
        )
        if not work_mbid:
            return {"lyricist": None, "composer": None, "arranger": ", ".join(arrangers) or None, "performer": performer}

        # Step 3: work → artist relations (composer / lyricist / writer / arranger)
        req = urllib.request.Request(
            f"https://musicbrainz.org/ws/2/work/{work_mbid}?inc=artist-rels&fmt=json", headers=headers
        )
        with urllib.request.urlopen(req, timeout=6) as resp:
            work_data = json.loads(resp.read())

        lyricists, composers = [], []
        for rel in work_data.get("relations", []):
            role = rel.get("type", "").lower()
            name = rel.get("artist", {}).get("name", "")
            if not name:
                continue
            if role == "lyricist":
                lyricists.append(name)
            elif role == "composer":
                composers.append(name)
            elif role == "writer":
                lyricists.append(name)
                composers.append(name)
            elif role == "arranger":
                arrangers.append(name)

        return {
            "lyricist":  ", ".join(lyricists) or None,
            "composer":  ", ".join(composers) or None,
            "arranger":  ", ".join(arrangers) or None,
            "performer": performer,
        }
    except Exception as e:
        log.warning(f"credits fetch failed [{title[:50]!r}]: {e}")
        if getattr(e, "code", None) in (429, 503):
            _credits_paused_until = time.time() + 60
        return {"retry": True, "performer": performer}


LANG_NAMES = {
    "en": "English", "he": "Hebrew", "es": "Spanish", "fr": "French",
    "de": "German", "ru": "Russian", "ar": "Arabic", "pt": "Portuguese",
    "ja": "Japanese", "ko": "Korean", "zh": "Chinese", "it": "Italian",
}


def _google_translate(text: str, source: str, target: str) -> str:
    """Translate using Google Translate unofficial endpoint (free, no key required).

    The text goes in a POST body so a whole song fits in one request; newlines are preserved.
    Retries with backoff on 429, which the endpoint returns when an IP sends too many requests.
    """
    params = urllib.parse.urlencode({"client": "gtx", "sl": source, "tl": target, "dt": "t"})
    body = urllib.parse.urlencode({"q": text}).encode()
    # Few retries: when the server IP is blocked outright the browser translates instead
    for attempt in range(2):
        req = urllib.request.Request(
            f"https://translate.googleapis.com/translate_a/single?{params}",
            data=body,
            headers={"User-Agent": "Mozilla/5.0",
                     "Content-Type": "application/x-www-form-urlencoded;charset=utf-8"},
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read())
            break
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt == 1:
                raise
            time.sleep(1.5 * 2 ** attempt)
    # Response format: [[[translated, original, ...], ...], ...]
    translated = "".join(chunk[0] for chunk in data[0] if chunk[0])
    if not translated:
        raise ValueError("Empty response from Google Translate")
    return translated


def fetch_wikipedia_summary(song_title: str, artist: str = "", lang: str = "en") -> dict:
    """Search Wikipedia for a song article and return its summary."""
    wiki_lang = lang if lang else "en"

    def _search(query: str):
        encoded_query = urllib.parse.quote(query)
        url = (
            f"https://{wiki_lang}.wikipedia.org/w/api.php"
            f"?action=query&list=search&srsearch={encoded_query}"
            f"&srnamespace=0&srlimit=5&format=json"
        )
        req = urllib.request.Request(url, headers={"User-Agent": "Letras/1.0"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            return json.loads(resp.read()).get("query", {}).get("search", [])

    def _fetch_summary(title: str):
        encoded = urllib.parse.quote(title.replace(" ", "_"))
        url = f"https://{wiki_lang}.wikipedia.org/api/rest_v1/page/summary/{encoded}"
        req = urllib.request.Request(url, headers={"User-Agent": "Letras/1.0"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            return json.loads(resp.read())

    def _pick_best(results):
        title_lower = song_title.lower()
        best = results[0]
        for r in results:
            if r["title"].lower() == title_lower:
                return r
            if title_lower in r["title"].lower() and title_lower not in best["title"].lower():
                best = r
        return best

    def _try_query(query: str):
        """Search, pick best result, fetch summary. Returns (best, summary_data) or None if disambiguation."""
        results = _search(query)
        if not results:
            return None
        best = _pick_best(results)
        summary = _fetch_summary(best["title"])
        if summary.get("type") == "disambiguation":
            return None
        return best, summary

    # Build fallback queries. When artist is empty we're searching for a person (credit name).
    base = f"{song_title} {artist}".strip()
    if artist:
        # Searching for a song — try with explicit disambiguation suffix
        queries = [base, f"{song_title} song", f"{song_title} canción"]
    else:
        # Searching for a person (credit name)
        queries = [base, f"{song_title} singer", f"{song_title} musician", f"{song_title} cantante"]

    result = None
    for query in queries:
        result = _try_query(query)
        if result:
            break

    if not result:
        return {"found": False}

    best, summary_data = result
    page_url = summary_data.get("content_urls", {}).get("desktop", {}).get("page", "")
    short_summary = summary_data.get("extract", "")

    # Fetch full article text via MediaWiki API
    full_content = short_summary
    try:
        params = urllib.parse.urlencode({
            "action": "query",
            "prop": "extracts",
            "explaintext": "true",
            "exsectionformat": "plain",
            "titles": best["title"],
            "format": "json",
        })
        req2 = urllib.request.Request(
            f"https://{wiki_lang}.wikipedia.org/w/api.php?{params}",
            headers={"User-Agent": "Letras/1.0"}
        )
        with urllib.request.urlopen(req2, timeout=8) as resp2:
            pages = json.loads(resp2.read()).get("query", {}).get("pages", {})
            if pages:
                page = next(iter(pages.values()))
                text = page.get("extract", "")
                if text:
                    full_content = text[:8000]  # cap to avoid huge payloads
    except Exception:
        pass  # fall back to short summary

    return {
        "found": True,
        "title": summary_data.get("title", ""),
        "summary": short_summary,
        "content": full_content,
        "url": page_url,
        "image": summary_data.get("thumbnail", {}).get("source") or None,
    }


def translate_segments(segments: list, target_lang: str, source_lang: str = None) -> list:
    """Translate lyrics segments using Google Translate (free, no key required)."""
    src = source_lang or "en"
    # One line per segment; a newline inside a segment would shift the alignment
    texts = [" ".join(seg["text"].split()) for seg in segments]

    # Batch lines into a few requests instead of one request per line (which triggers 429)
    chunks, cur, size = [], [], 0
    for i, t in enumerate(texts):
        if cur and size + len(t) > 4000:
            chunks.append(cur)
            cur, size = [], 0
        cur.append(i)
        size += len(t) + 1
    if cur:
        chunks.append(cur)

    results = list(texts)
    for idxs in chunks:
        lines = [texts[i] for i in idxs]
        try:
            out = _google_translate("\n".join(lines), src, target_lang).split("\n")
        except Exception as e:
            log.warning(f"translate FAILED chunk of {len(lines)} lines: {e}")
            raise RuntimeError(f"Translation failed: {e}")
        if len(out) != len(lines):
            # Google merged or split lines: fall back to one line at a time for this chunk
            log.warning(f"translate line count mismatch ({len(out)} vs {len(lines)}), per-line fallback")
            out = [_google_translate(t, src, target_lang) if t else "" for t in lines]
        for i, t in zip(idxs, out):
            results[i] = t.strip() if texts[i] else ""
    log.debug(f"translate ok {len(texts)} lines in {len(chunks)} request(s)")
    return results


