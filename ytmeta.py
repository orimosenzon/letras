# Copyright (C) 2026 Ori Mosenzon and Claude (Anthropic AI)
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
# See the LICENSE file for details.

"""What YouTube itself knows about a video: title, channel, description, captions.

Uploaders very often paste the full lyrics into the video description, and for
self-published songs (which no lyrics database carries) that is the only place
they exist. This module fetches the description, pulls the lyrics out of it, and
lines them up with the caption track's timing when the video has one.
"""

import os
import re
import html
import json
import time
import difflib
import logging
import threading
import unicodedata
import urllib.request
import urllib.parse
import urllib.error

log = logging.getLogger("letras")

_BROWSER_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
               "Chrome/130.0 Safari/537.36")

_META_CACHE = {}
_META_LOCK = threading.Lock()
_META_TTL = 3600


def _iso_seconds(s):
    m = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", s or "")
    if not m:
        return None
    h, mi, se = (int(x) if x else 0 for x in m.groups())
    return h * 3600 + mi * 60 + se


def remember_meta(video_id, meta):
    """Store metadata someone else already paid for (the search call returns it for free)."""
    with _META_LOCK:
        if len(_META_CACHE) > 3000:
            _META_CACHE.clear()
        _META_CACHE[video_id] = (time.time(), meta)


def _cached_meta(video_id):
    with _META_LOCK:
        hit = _META_CACHE.get(video_id)
    if hit and time.time() - hit[0] < _META_TTL:
        return hit[1]
    return None


def _meta_from_api(video_id):
    key = os.environ.get("YOUTUBE_API_KEY")
    if not key:
        return None
    params = urllib.parse.urlencode({"part": "snippet,contentDetails", "id": video_id, "key": key})
    req = urllib.request.Request(f"https://www.googleapis.com/youtube/v3/videos?{params}",
                                 headers={"User-Agent": "LetrasApp/1.0"})
    with urllib.request.urlopen(req, timeout=8) as resp:
        items = json.loads(resp.read()).get("items", [])
    if not items:
        return None
    sn = items[0].get("snippet", {})
    return {
        "title": sn.get("title") or "",
        "channel": sn.get("channelTitle") or "",
        "description": sn.get("description") or "",
        "duration": _iso_seconds(items[0].get("contentDetails", {}).get("duration")),
    }


def _meta_from_watch_page(video_id):
    """Keyless: the watch page embeds the player response, description included."""
    req = urllib.request.Request(
        f"https://www.youtube.com/watch?v={video_id}&hl=en",
        headers={"User-Agent": _BROWSER_UA, "Accept-Language": "en",
                 "Cookie": "CONSENT=YES+1; SOCS=CAI"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        page = resp.read(4_000_000).decode("utf-8", "replace")

    def field(name):
        m = re.search(r'"%s":"((?:[^"\\]|\\.)*)"' % name, page)
        if not m:
            return None
        try:
            return json.loads('"' + m.group(1) + '"')
        except ValueError:
            return None

    # Everything is read from inside videoDetails so a recommended video's title can't leak in
    start = page.find('"videoDetails":{')
    if start < 0:
        return None
    page = page[start:start + 60000]
    title = field("title")
    if title is None:
        return None
    secs = field("lengthSeconds")
    if not (secs and secs.isdigit()) or ('"videoId":"%s"' % video_id) not in page:
        return None  # a held-back page: the block is there but describes nothing
    return {
        "title": title,
        "channel": field("author") or "",
        "description": field("shortDescription") or "",
        "duration": int(secs) if secs and secs.isdigit() else None,
    }


def _find_key(obj, key):
    """First value stored under `key` anywhere inside nested dicts and lists."""
    stack = [obj]
    while stack:
        o = stack.pop()
        if isinstance(o, dict):
            if key in o:
                return o[key]
            stack.extend(o.values())
        elif isinstance(o, list):
            stack.extend(o)
    return None


def _runs_text(node):
    if not isinstance(node, dict):
        return ""
    return node.get("simpleText") or "".join(r.get("text", "") for r in node.get("runs", []))


def _meta_from_next(video_id):
    """Keyless: the endpoint behind the box under the player. It carries the description
    and, unlike the player response, is not held back from server IPs."""
    body = {"context": {"client": {"clientName": "WEB", "clientVersion": "2.20250101.00.00",
                                   "hl": "en", "gl": "US"}},
            "videoId": video_id}
    req = urllib.request.Request(
        "https://www.youtube.com/youtubei/v1/next?prettyPrint=false",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "User-Agent": _BROWSER_UA},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read(8_000_000))
    primary = _find_key(data, "videoPrimaryInfoRenderer")
    title = _runs_text((primary or {}).get("title"))
    if not title:
        return None
    desc = _find_key(data, "attributedDescription") or {}
    owner = _find_key(data, "videoOwnerRenderer") or {}
    return {
        "title": title,
        "channel": _runs_text(owner.get("title")),
        "description": desc.get("content") or "",
        "duration": None,
    }


_META_SOURCES = (("api", _meta_from_api), ("watch page", _meta_from_watch_page),
                 ("next", _meta_from_next))


def diagnose(video_id):
    """What each metadata source returns for a video, for checking a deployment."""
    out = {"api_key_set": bool(os.environ.get("YOUTUBE_API_KEY"))}
    for name, fn in _META_SOURCES:
        t0 = time.time()
        try:
            meta = fn(video_id)
            out[name] = ({"title": meta["title"], "channel": meta["channel"],
                          "description_chars": len(meta["description"]),
                          "duration": meta["duration"]} if meta else None)
        except Exception as e:
            out[name] = {"error": str(e)[:300]}
        out[name + "_secs"] = round(time.time() - t0, 2)
    t0 = time.time()
    info = fetch_youtube_info(f"https://www.youtube.com/watch?v={video_id}")
    out["yt_dlp"] = ({"description_chars": len(info["description"]),
                      "captions": len(info["captions"] or []),
                      "captions_auto": info["captions_auto"]} if info else None)
    out["yt_dlp_secs"] = round(time.time() - t0, 2)
    return out


def video_meta(video_id):
    """{title, channel, description, duration} for a video, or None. Cached for an hour."""
    if not video_id:
        return None
    hit = _cached_meta(video_id)
    if hit is not None:
        return hit
    best = None
    for name, fn in _META_SOURCES:
        t0 = time.time()
        try:
            meta = fn(video_id)
        except Exception as e:
            log.warning(f"video meta via {name} FAILED {time.time()-t0:.1f}s [{video_id}]: {e}")
            continue
        if not meta:
            continue
        log.info(f"video meta via {name} {time.time()-t0:.1f}s [{video_id}] "
                 f"{len(meta['description'])} chars of description")
        if best is None:
            best = meta
        else:  # an earlier source knew the video but not its description
            best = {**best, "description": meta["description"],
                    "channel": best["channel"] or meta["channel"]}
        if best["description"]:
            break
    if best:
        remember_meta(video_id, best)
    return best


# ── Lyrics inside a description ───────────────────────────────────────────────

# A line that says nothing but "Lyrics" (in whatever language, however decorated)
_MARKER_WORDS = (
    r"lyrics?|the lyrics|full lyrics|song lyrics|official lyrics|original lyrics|english lyrics|"
    r"letras?|la letra|paroles|les paroles|testo|il testo|songtext|liedtext|text|"
    r"текст|текст песни|слова|слова песни|"
    r"מילים|מילות השיר|המילים|מילים לשיר|"
    r"كلمات|كلمات الأغنية|كلمات الاغنية|"
    r"歌詞|歌词|가사"
)
_MARKER = re.compile(r"^(?:%s)$" % _MARKER_WORDS, re.IGNORECASE)

# "[Verse 1]", "(Chorus)", "Bridge:", "פזמון:" — structure labels, not sung
_SECTION_WORDS = (
    r"verse|chorus|pre[- ]?chorus|post[- ]?chorus|bridge|intro|outro|hook|refrain|interlude|"
    r"instrumental|solo|break|coda|rap|spoken|"
    r"estribillo|coro|verso|puente|refrão|couplet|strophe|"
    r"בית|פזמון|גשר|פתיחה|סיום|מעבר|"
    r"куплет|припев|бридж"
)
_SECTION = re.compile(
    r"^(?:[\[\{<].{0,60}[\]\}>]|\(?\s*(?:%s)\s*[0-9א-ת]{0,3}\s*[:：]?(?:\s*[x×]\s*\d+)?\s*\)?)$" % _SECTION_WORDS,
    re.IGNORECASE,
)

_URL = re.compile(r"https?://|www\.|\b[\w-]+\.(?:com|net|org|co|io|fm|tv|ly|me)\b/?", re.IGNORECASE)
_TIMESTAMP = re.compile(r"\b\d{1,2}:\d{2}\b")
_RULE = re.compile(r"^[\s\-–—_=*~•·.#⸻─━]{3,}$")
# Lines that open the non-lyrics part of a description
_ENDER = re.compile(
    r"^\W*(?:credits?|follow|subscribe|connect|stream|listen|download|buy|available|"
    r"produced|production|music by|lyrics by|written by|composed|directed|mixed|mastered|"
    r"recorded|filmed|video by|artwork|special thanks|thanks|contact|booking|copyright|"
    r"all rights|socials?|links?|more|about|tags?|"
    r"הפקה|עיבוד|לחן|מילים ולחן|צילום|בימוי|תודה|תודות|עקבו|להזמנת|קרדיטים)\b",
    re.IGNORECASE,
)
_CREDITISH = re.compile(r"^[^:：]{1,28}[:：]\s*\S|\s[-–—]\s")


def _bare(line):
    """A line with decoration (emoji, punctuation, arrows) stripped, for marker tests."""
    kept = "".join(c if (c.isalnum() or c.isspace() or unicodedata.category(c).startswith("M")) else " "
                   for c in line)
    return re.sub(r"\s+", " ", kept).strip()


def _is_marker(line):
    # "Lyrics:", "🎵 LYRICS 🎵", "— מילים —", "Lyrics (English)"
    core = re.sub(r"[\(\[][^\)\]]*[\)\]]", " ", line)
    return bool(_MARKER.match(_bare(core)))


def _is_noise(line):
    """True for a line that can't be a sung line: links, hashtags, handles, rules, copyright."""
    if _URL.search(line) or _RULE.match(line):
        return True
    if line.startswith(("#", "@", "©", "℗", "►", "▶", "➤", "👉", "→")):
        return True
    if re.fullmatch(r"(?:#\S+\s*)+", line) or "@" in line and re.search(r"\S+@\S+\.\S+", line):
        return True
    return False


_PHONE = re.compile(r"\d{2,4}[-\s]?\d{6,8}|\d{3}[-\s]\d{3}[-\s]\d{4}")
_COLON_CREDIT = re.compile(r"^[^:：]{1,28}[:：]\s*\S")


def _is_meta(line):
    """A line about the video rather than of the song: credits, chapters, contacts, promo."""
    if _is_noise(line) or _TIMESTAMP.search(line) or _PHONE.search(line):
        return True
    if _COLON_CREDIT.match(line) or _ENDER.match(line):
        return True
    return unicodedata.category(line[0]) in ("So", "Sk")      # opens with an emoji / symbol


def _trim_tail(block):
    """Cut trailing stanzas that are mostly credits/chapters/contacts, then stray meta lines."""
    block = list(block)
    while True:
        parts = _split_stanzas(block)
        if len(parts) < 2:
            break
        last = parts[-1]
        if last and sum(1 for x in last if _is_meta(x)) * 2 < len(last):
            break
        block = block[:len(block) - len(last)]
        while block and block[-1] is None:
            block.pop()
    while len(block) > 4 and block[-1] is not None and _is_meta(block[-1]):
        block.pop()
        while block and block[-1] is None:
            block.pop()
    return block


def _clean_block(lines):
    """Raw description lines → lyric lines, with None marking a stanza break.

    Section labels become stanza breaks; leading/trailing/double breaks are dropped.
    """
    out = []
    for raw in lines:
        line = raw.strip().strip("​‎‏﻿").strip()
        if not line or _SECTION.match(line):
            if out and out[-1] is not None:
                out.append(None)
            continue
        # A label glued to the first sung line: "[Chorus] It's working as intended"
        line = re.sub(r"^\[[^\]]{1,40}\]\s*", "", line).strip() or line
        out.append(line)
    while out and out[-1] is None:
        out.pop()
    return out


def _after_marker(lines, start):
    """Lyric lines following a marker at index `start`, cut where the description moves on."""
    picked, blanks = [], 0
    for raw in lines[start:]:
        line = raw.strip()
        if not line:
            blanks += 1
            # A big vertical gap after real content is the uploader changing subject
            if blanks >= 4 and sum(1 for x in picked if x.strip()) >= 6:
                break
            picked.append("")
            continue
        blanks = 0
        if _is_noise(line) or (_ENDER.match(line) and _CREDITISH.search(line)) or _is_marker(line):
            if sum(1 for x in picked if x.strip()) >= 4:
                break
            # Noise right under the marker ("Lyrics: https://…") — not a lyrics block
            if _URL.search(line):
                return []
            continue
        if len(line) > 220:      # a paragraph of prose, not a sung line
            if sum(1 for x in picked if x.strip()) >= 4:
                break
            continue
        picked.append(line)
    return _trim_tail(_drop_heading(_clean_block(picked)))


def _split_stanzas(block):
    parts, cur = [], []
    for x in block:
        if x is None:
            parts.append(cur)
            cur = []
        else:
            cur.append(x)
    parts.append(cur)
    return parts


def _drop_heading(block):
    """Drop a title line sitting on top of the lyrics ("Queen - Bohemian Rhapsody")."""
    block = list(block)
    while (block and block[0] is not None and len(block) > 6 and
           (_CREDITISH.search(block[0]) or re.search(r"lyrics|letra|מילים", block[0], re.IGNORECASE))):
        block.pop(0)
        while block and block[0] is None:
            block.pop(0)
    return block


def _lyricish(line):
    return (2 <= len(line) <= 90 and not _is_noise(line) and not _TIMESTAMP.search(line))


def _best_unmarked_run(lines):
    """Longest stretch of short verse-like lines in a description with no "Lyrics:" marker.

    Deliberately strict — a tracklist, a credits roll or a paragraph of prose must not
    be mistaken for a song.
    """
    best, cur, blanks = [], [], 0

    def close():
        nonlocal best, cur
        if sum(1 for x in cur if x) > sum(1 for x in best if x):
            best = cur
        cur = []

    for raw in lines:
        line = raw.strip()
        if not line:
            blanks += 1
            if blanks >= 3:
                close()
            elif cur:
                cur.append("")
            continue
        blanks = 0
        if _SECTION.match(line) or _lyricish(line):
            cur.append(line)
        else:
            close()
    close()

    block = _trim_tail(_drop_heading(_clean_block(best)))
    sung = [x for x in block if x]
    if len(sung) < 12 or block.count(None) < 2:
        return []
    # Numbered steps, bullet points, "What you'll learn:" — a list, not a song
    listy = sum(1 for x in sung if x[0].isdigit() or x.endswith((":", "：")) or
                unicodedata.category(x[0]) in ("So", "Sk", "Pd", "Po") or re.search(r"\d+\s?(?:g|kg|ml|%)\b", x))
    if listy > 0.1 * len(sung):
        return []
    if sum(len(x) for x in sung) / len(sung) > 60:
        return []
    # Verse comes in stanzas; one unbroken column of 13+ lines is a list of something else
    longest = max(len(part) for part in _split_stanzas(block))
    if longest > 12:
        return []
    if sum(1 for x in sung if _CREDITISH.search(x)) > 0.15 * len(sung):
        return []
    # Prose sentences end in a period; verse mostly doesn't
    if sum(1 for x in sung if len(x) > 60 and x.endswith(".")) > 0.3 * len(sung):
        return []
    return block


def lyrics_from_description(description):
    """Extract lyrics from a video description.

    Returns (segments, marked): `segments` in the app's plain-lyrics shape (first line of
    each stanza carries "stanza": True), `marked` telling whether an explicit "Lyrics:"
    heading introduced them — an unmarked block is a guess and is trusted less.
    """
    if not description or len(description) < 80:
        return [], False
    lines = html.unescape(description).replace("\r", "").split("\n")

    block, marked = [], False
    for i, raw in enumerate(lines):
        line = raw.strip()
        if not line:
            continue
        if _is_marker(line):
            cand = _after_marker(lines, i + 1)
        else:
            # "Lyrics: first line of the song" on one line
            m = re.match(r"^\W*(?:%s)\s*[:：]\s*(\S.*)$" % _MARKER_WORDS, line, re.IGNORECASE)
            if not m or _URL.search(line) or len(m.group(1).split()) < 3:
                continue
            # …unless it's a credit ("Lyrics: Naomi Shemer"): then the next lines are credits too
            nxt = next((x.strip() for x in lines[i + 1:] if x.strip()), "")
            if not nxt or _CREDITISH.search(nxt) or _is_noise(nxt):
                continue
            cand = _after_marker([m.group(1)] + lines[i + 1:], 0)
        if sum(1 for x in cand if x) > sum(1 for x in block if x):
            block, marked = cand, True
    if sum(1 for x in block if x) < 4:
        block, marked = _best_unmarked_run(lines), False
    if not block:
        return [], False

    segments, new_stanza = [], False
    for line in block:
        if line is None:
            new_stanza = True
            continue
        seg = {"text": line, "start": None, "end": None, "words": []}
        if new_stanza and segments:
            seg["stanza"] = True
        new_stanza = False
        segments.append(seg)
    return segments, marked


# ── Captions ──────────────────────────────────────────────────────────────────

_CUE = re.compile(
    r"(\d{2}:\d{2}:\d{2}[.,]\d{3})\s*-->\s*(\d{2}:\d{2}:\d{2}[.,]\d{3})[^\n]*\n(.*?)(?=\n\s*\n|\Z)",
    re.DOTALL,
)
_WORD_TAG = re.compile(r"<(\d{2}:\d{2}:\d{2}[.,]\d{3})><c>(.*?)</c>", re.DOTALL)
_SOUND = re.compile(r"^[\[\(（♪♫].*[\]\)）♪♫]$|^[♪♫\s]+$")


def _ts(s):
    h, m, sec = s.replace(",", ".").split(":")
    return int(h) * 3600 + int(m) * 60 + float(sec)


def parse_vtt(content):
    """VTT → segments [{text, start, end, words}].

    YouTube's auto captions are a rolling two-line display: every cue repeats the previous
    line above the new one, and only the new line carries per-word <c> timing tags. Reading
    just the tagged line of each cue gives every sung line exactly once. Hand-made subtitles
    have no tags and are taken cue by cue.
    """
    content = content.replace("\r", "")
    cues = [(_ts(m.group(1)), _ts(m.group(2)), m.group(3)) for m in _CUE.finditer(content)]
    segments = []
    if "<c>" in content:
        for start, end, raw in cues:
            tagged = next((l for l in reversed(raw.split("\n")) if "<c>" in l), None)
            if not tagged:
                continue
            first = re.sub(r"<[^>]+>", "", tagged.split("<", 1)[0])
            tokens = [(start, first)] + [(_ts(t), w) for t, w in _WORD_TAG.findall(tagged)]
            words = []
            for t, w in tokens:
                w = html.unescape(re.sub(r"<[^>]+>", "", w)).strip()
                if w and not _SOUND.match(w):
                    words.append({"word": w, "start": round(t, 3), "end": None})
            for i, w in enumerate(words):
                w["end"] = words[i + 1]["start"] if i + 1 < len(words) else round(end, 3)
            if words:
                segments.append({"text": " ".join(w["word"] for w in words),
                                 "start": words[0]["start"], "end": round(end, 3), "words": words})
        segments = _resentence(segments)
    else:
        for start, end, raw in cues:
            text = html.unescape(re.sub(r"<[^>]+>", "", raw))
            text = re.sub(r"\s+", " ", text).strip().strip("♪♫ ").strip()
            if not text or _SOUND.match(text):
                continue
            if segments and segments[-1]["text"] == text and start - segments[-1]["end"] < 0.5:
                segments[-1]["end"] = round(end, 3)      # the same cue, continued
                continue
            segments.append({"text": text, "start": round(start, 3), "end": round(end, 3), "words": []})
    return segments


def _resentence(segments):
    """Re-cut auto-caption lines at sentence ends instead of at YouTube's screen width.

    The rolling display breaks wherever ~40 characters run out ("…needs a / soul. Don't
    call it…"), which reads badly and translates worse. When the recogniser punctuated
    the text, lines are rebuilt to end on that punctuation; otherwise they are left alone.
    """
    words = [w for seg in segments for w in seg["words"]]
    enders = sum(1 for w in words if w["word"][-1:] in ".?!,;:")
    if len(words) < 20 or enders < len(words) / 25:
        return segments
    out, cur = [], []

    def close():
        if cur:
            out.append({"text": " ".join(w["word"] for w in cur), "start": cur[0]["start"],
                        "end": cur[-1]["end"], "words": list(cur)})
            cur.clear()

    for i, w in enumerate(words):
        cur.append(w)
        nxt = words[i + 1] if i + 1 < len(words) else None
        last = w["word"][-1:]
        pause = nxt is not None and nxt["start"] - w["start"] > 2.5
        if (nxt is None or last in ".?!" or pause or
                (last in ",;:" and len(cur) >= 5) or len(cur) >= 14):
            close()
    for i, seg in enumerate(out[:-1]):
        seg["end"] = out[i + 1]["start"]
    return out


def probe_clients(video_id, clients):
    """Try yt-dlp with each YouTube player client and say what came back (deployment check)."""
    import yt_dlp
    url = f"https://www.youtube.com/watch?v={video_id}"
    out = {"yt_dlp_version": yt_dlp.version.__version__}
    for client in clients:
        opts = {"quiet": True, "no_warnings": True, "skip_download": True,
                "js_runtimes": {"node": {}}, "socket_timeout": 15,
                "ignore_no_formats_error": True}
        if client != "default":
            opts["extractor_args"] = {"youtube": {"player_client": [client]}}
        t0 = time.time()
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
                track, is_auto = _pick_caption_track(info)
                res = {"description_chars": len(info.get("description") or ""),
                       "subtitles": list((info.get("subtitles") or {}).keys())[:5],
                       "auto_langs": len(info.get("automatic_captions") or {}),
                       "track": bool(track), "auto": is_auto}
                if track:
                    try:
                        with ydl.urlopen(track) as resp:
                            res["cues"] = len(parse_vtt(resp.read().decode("utf-8", "replace")))
                    except Exception as e:
                        res["track_error"] = str(e)[:200]
                # Can the audio itself be had from here? (what chords and tabs would need)
                audio = [f for f in info.get("formats") or []
                         if f.get("acodec") not in (None, "none") and f.get("url")]
                res["formats"], res["audio_formats"] = len(info.get("formats") or []), len(audio)
                if audio:
                    try:
                        from yt_dlp.networking import Request
                        with ydl.urlopen(Request(audio[0]["url"], headers={"Range": "bytes=0-4095"})) as resp:
                            res["audio_bytes"] = len(resp.read())
                    except Exception as e:
                        res["audio_error"] = str(e)[:200]
        except Exception as e:
            res = {"error": str(e)[:300]}
        res["secs"] = round(time.time() - t0, 2)
        out[client] = res
    return out


def fetch_youtube_info(url):
    """One yt-dlp call → {title, channel, description, duration, captions, captions_auto}.

    Scrapes YouTube, so it is the slowest and least reliable source (bot detection on
    server IPs); every field is optional and the whole thing returns None on failure.
    """
    import yt_dlp
    opts = {
        "quiet": True, "no_warnings": True, "skip_download": True,
        "js_runtimes": {"node": {}},
        "socket_timeout": 15,
        # only the captions are wanted; a server IP is often refused the media formats alone
        "ignore_no_formats_error": True,
    }
    t0 = time.time()
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
            out = {
                "title": info.get("title") or "",
                "channel": info.get("channel") or info.get("uploader") or "",
                "description": info.get("description") or "",
                "duration": info.get("duration"),
                "captions": None, "captions_auto": False,
            }
            track, is_auto = _pick_caption_track(info)
            if track:
                with ydl.urlopen(track) as resp:
                    out["captions"] = parse_vtt(resp.read().decode("utf-8", "replace")) or None
                out["captions_auto"] = is_auto
    except Exception as e:
        log.warning(f"yt-dlp info FAILED {time.time()-t0:.1f}s [{url}]: {str(e)[:200]}")
        return None
    log.info(f"yt-dlp info {time.time()-t0:.1f}s [{url}] captions="
             f"{len(out['captions']) if out['captions'] else 0}{' (auto)' if out['captions_auto'] else ''}")
    return out


def _pick_caption_track(info):
    """(vtt_url, is_auto) for the track in the language actually sung, or (None, False)."""
    def vtt(formats):
        return next((f.get("url") for f in formats or [] if f.get("ext") == "vtt"), None)

    lang = (info.get("language") or "").split("-")[0]
    manual = {k: v for k, v in (info.get("subtitles") or {}).items() if k != "live_chat"}
    if manual:
        key = next((k for k in manual if lang and k.split("-")[0] == lang), None) or next(iter(manual))
        url = vtt(manual[key])
        if url:
            return url, False
    auto = info.get("automatic_captions") or {}
    # "<lang>-orig" is the speech recognition itself; every other key is a machine translation
    key = next((k for k in auto if k.endswith("-orig")), None) or (lang if lang in auto else None)
    if key:
        url = vtt(auto[key])
        if url:
            return url, True
    return None, False


# ── Lining description lyrics up with caption timing ──────────────────────────

def _norm_word(w):
    w = unicodedata.normalize("NFKD", w.lower())
    return "".join(c for c in w if c.isalnum())


def same_song(segments_a, segments_b):
    """Do two sets of lyrics share most of their words? (Is this the same song at all.)"""
    a = {_norm_word(w) for s in segments_a for w in s["text"].split()} - {""}
    b = {_norm_word(w) for s in segments_b for w in s["text"].split()} - {""}
    if not a or not b:
        return True
    return len(a & b) / min(len(a), len(b)) >= 0.5


def _close(a, b):
    """One letter apart (a slip of the ear, a missing prefix): 'ואמי'/'ואימי', 'מילים'/'נילים'."""
    if len(a) < 4 or len(b) < 4 or abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) == 1
    if len(a) > len(b):
        a, b = b, a
    i = 0
    while i < len(a) and a[i] == b[i]:
        i += 1
    return a[i:] == b[i + 1:]


def _match_words(written, heard):
    """Pair the words of the written lyrics with the words a machine heard → [(i, j)], in order.

    The best pairing overall, not the longest stretch first: a song repeats itself, and a
    line misheard where it is sung must not be pinned to its twin two verses later at the
    price of everything in between. Words in a row count for more than the same words
    scattered, and a word one letter off still counts for something.
    """
    n, m = len(written), len(heard)
    try:
        import numpy as np
    except ImportError:
        np = None
    if np is None or n * m > 1_500_000:
        sm = difflib.SequenceMatcher(None, written, heard, autojunk=False)
        return [(a + k, b + k) for a, b, size in sm.get_matching_blocks() for k in range(size)]
    EXACT, CLOSE, RUN = 1.0, 0.6, 0.3
    names = sorted(set(heard))
    place = {w: k for k, w in enumerate(names)}
    where = np.array([place[w] for w in heard], dtype=int)
    rows = {}       # a written word → how well it fits each heard word
    for w in set(written):
        fit = np.array([EXACT if w == h else CLOSE if _close(w, h) else 0.0 for h in names])
        rows[w] = fit[where]
    none = -1e9
    S = np.zeros((n + 1, m + 1))                # the best score using written[:i], heard[:j]
    M = np.full((n + 1, m + 1), none)           # ...when written[i-1] is paired with heard[j-1]
    for i in range(1, n + 1):
        fit = rows[written[i - 1]]
        M[i, 1:] = np.where(fit > 0, fit + np.maximum(S[i - 1, :-1], M[i - 1, :-1] + RUN), none)
        S[i, 1:] = np.maximum.accumulate(np.maximum(S[i - 1, 1:], M[i, 1:]))
    pairs, i, j, paired = [], n, m, False
    while i > 0 and j > 0:
        if paired:
            pairs.append((i - 1, j - 1))
            fit = rows[written[i - 1]][j - 1]
            paired = M[i - 1, j - 1] > none / 2 and abs(M[i, j] - (fit + M[i - 1, j - 1] + RUN)) < 1e-9 \
                and M[i - 1, j - 1] + RUN >= S[i - 1, j - 1]
            i, j = i - 1, j - 1
        elif S[i, j] == S[i, j - 1]:
            j -= 1              # the earliest place a line is sung is where it is read
        elif S[i, j] == S[i - 1, j]:
            i -= 1
        else:
            paired = True
    return pairs[::-1]


def align_to_captions(lyric_segments, caption_segments, min_words=0.25, min_lines=0.35, report=None):
    """Give written lyrics the timing of what a machine heard (a caption track, or a speech
    model's transcript). Returns segments or None.

    The lyrics have the right words and the machine has the right times (it mishears
    plenty). Both word sequences are matched; every lyric word that was recognised takes its
    time and the rest are interpolated. None when too little matches to trust: the text is
    then not what is being sung.

    How little is too little was measured on Hebrew songs: what a machine hears of a song
    matches at most 13% of the words of some OTHER song, and at least 35% of its own, even
    when the singing is hard to make out. `report`, a dict, is filled with the shares found
    ("words", "lines").
    """
    cap = []    # (normalised word, time)
    for seg in caption_segments:
        if seg.get("words"):
            cap.extend((_norm_word(w["word"]), w["start"]) for w in seg["words"])
        else:
            toks = seg["text"].split()
            span = max(seg["end"] - seg["start"], 0.1)
            cap.extend((_norm_word(t), seg["start"] + span * i / len(toks)) for i, t in enumerate(toks))
    cap = [(w, t) for w, t in cap if w]

    lyr = []    # (normalised word, line index, word index in line)
    line_words = []
    for li, seg in enumerate(lyric_segments):
        toks = seg["text"].split()
        line_words.append(toks)
        lyr.extend((_norm_word(t), li, wi) for wi, t in enumerate(toks) if _norm_word(t))
    if len(cap) < 10 or len(lyr) < 10:
        return None

    times = {}  # (line, word) → time
    for a, b in _match_words([w for w, _, _ in lyr], [w for w, _ in cap]):
        _, li, wi = lyr[a]
        times[(li, wi)] = cap[b][1]
    matched_lines = {li for li, _ in times}
    word_cov = len(times) / len(lyr)
    line_cov = len(matched_lines) / len(lyric_segments)
    log.info(f"align: {word_cov:.0%} of words, {line_cov:.0%} of lines matched")
    if report is not None:
        report.update(words=word_cov, lines=line_cov)
    if word_cov < min_words or line_cov < min_lines:
        return None

    # A flat, time-ordered list of every word; unmatched ones are filled in between neighbours
    flat = [(li, wi) for li, toks in enumerate(line_words) for wi in range(len(toks))]
    ts = [times.get(k) for k in flat]
    # A stray match can run backwards in time: drop anything that breaks monotonic order
    last = -1.0
    for i, t in enumerate(ts):
        if t is not None:
            if t < last:
                ts[i] = None
            else:
                last = t
    known = [i for i, t in enumerate(ts) if t is not None]
    if not known:
        return None
    for i in range(len(ts)):
        if ts[i] is not None:
            continue
        prev = max((k for k in known if k < i), default=None)
        nxt = min((k for k in known if k > i), default=None)
        if prev is None:
            ts[i] = max(0.0, ts[nxt] - 0.35 * (nxt - i))
        elif nxt is None:
            ts[i] = ts[prev] + 0.35 * (i - prev)
        else:
            # Unsung gaps (an instrumental break) sit between lines, not inside one:
            # pace the missing words at speaking speed from the nearer known neighbour
            gap = (ts[nxt] - ts[prev]) / (nxt - prev)
            if gap > 1.2:
                same_line_prev = flat[prev][0] == flat[i][0]
                ts[i] = ts[prev] + 0.4 * (i - prev) if same_line_prev else ts[nxt] - 0.4 * (nxt - i)
                ts[i] = min(max(ts[i], ts[prev]), ts[nxt])
            else:
                ts[i] = ts[prev] + gap * (i - prev)

    # Unmatched lines trailing the last recognised one are usually not lyrics at all
    # (a credits line the extractor let through) — three or more of them get cut
    keep = len(lyric_segments)
    if matched_lines and keep - 1 - max(matched_lines) >= 3:
        keep = max(matched_lines) + 1

    out, pos = [], 0
    for li, seg in enumerate(lyric_segments[:keep]):
        toks = line_words[li]
        wts = ts[pos:pos + len(toks)]
        pos += len(toks)
        if not toks:
            continue
        new = dict(seg)
        new["start"] = round(wts[0], 3)
        new["words"] = [{"word": w, "start": round(t, 3), "end": None} for w, t in zip(toks, wts)]
        out.append(new)
    song_end = caption_segments[-1]["end"]
    for i, seg in enumerate(out):
        nxt_start = out[i + 1]["start"] if i + 1 < len(out) else max(song_end, seg["start"] + 2)
        ws = seg["words"]
        for k, w in enumerate(ws):
            w["end"] = ws[k + 1]["start"] if k + 1 < len(ws) else round(min(nxt_start, w["start"] + 1.5), 3)
        seg["end"] = round(nxt_start, 3)
    return out
