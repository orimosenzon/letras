# Copyright (C) 2026 Ori Mosenzon and Claude (Anthropic AI)
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
# See the LICENSE file for details.

import os
import re
import json
import time
import threading
import urllib.request
import urllib.parse
from flask import Flask, render_template, jsonify, request, send_file, send_from_directory, redirect

# Local-dev convenience: a gitignored .env next to app.py (KEY=VALUE lines) feeds the
# environment before transcriber reads it. Real env vars win; Railway sets them directly.
_env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
if os.path.exists(_env_path):
    with open(_env_path) as _f:
        for _line in _f:
            _line = _line.strip()
            if _line and not _line.startswith("#") and "=" in _line:
                _k, _v = _line.split("=", 1)
                os.environ.setdefault(_k.strip(), _v.strip())

import helperq
from transcriber import process_url, url_id, youtube_id, STATIC_DIR, search_songs, translate_segments, fetch_wikipedia_summary, _google_translate, _check_lrclib
from transcriber import read_song, write_song, video_url, VIDEO_ID as _ID
from docx_export import build_docx, safe_filename
from catalog import search_catalog

app = Flask(__name__, static_folder=None)  # static/ is the private song cache

_jobs = {}
_jobs_lock = threading.Lock()
_song_locks = [threading.RLock() for _ in range(256)]


def _song_lock(song_id):
    # Single process with concurrent request threads (see Dockerfile).
    return _song_locks[int(song_id[:2], 16)]


def _payload():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _string(value):
    return value.strip() if isinstance(value, str) else ""


def _valid_language(value):
    return bool(re.fullmatch(r"[a-z]{2,3}(?:-[A-Za-z]{2,4})?", value))


@app.route("/")
def index():
    return render_template("index.html", og=None)


def _find_song_by_yt_id(yt_id):
    return _load_song(url_id(video_url(yt_id)))[0]


ASSETS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")


@app.route("/assets/<path:filename>")
def assets(filename):
    """Icons and images. Kept apart from static/, which is the (uncommitted) lyrics cache."""
    return send_from_directory(ASSETS_DIR, filename, max_age=0 if filename.endswith((".css", ".js")) else 86400)


@app.route("/favicon.ico")
def favicon():
    return send_from_directory(ASSETS_DIR, "favicon-32.png", max_age=86400, mimetype="image/png")


@app.route("/song/<video_id>")
def song_page(video_id):
    if not _ID.fullmatch(video_id):
        return redirect("/")
    og = {"video_id": video_id, "url": request.url}
    data = _find_song_by_yt_id(video_id)
    og["title"] = (data or {}).get("title") or "Letras"
    og["description"] = "Letras by Ori Mosenzon"
    # hqdefault exists for every video; maxresdefault is missing for many and breaks link previews
    og["image"] = f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
    return render_template("index.html", og=og)


@app.route("/api/process", methods=["POST"])
def process():
    payload = _payload()
    ident = youtube_id(_string(payload.get("url")))
    if not ident:
        return jsonify({"error": "Use a YouTube video link."}), 400
    url = video_url(ident)
    title = _string(payload.get("title"))[:500]
    duration = payload.get("duration")
    if type(duration) not in (int, float) or not 0 < duration <= 86400:
        duration = None
    job_id = url_id(url)
    with _song_lock(job_id):
        job = {"stage": "starting", "started_at": time.time()}
        with _jobs_lock:
            for key in [k for k, v in _jobs.items() if job["started_at"] - v["started_at"] > 900]:
                del _jobs[key]
            _jobs[job_id] = job
        try:
            data = process_url(url, title, lambda s: job.update(stage=s), duration)
            job["stage"] = "done"
            return jsonify(_with_helper(data, url, duration))
        except Exception:
            job["stage"] = "error"
            app.logger.exception("Could not process video %s", ident)
            return jsonify({"error": "We couldn’t load this song. Please try again."}), 500


def _with_helper(data, url, duration=None):
    """Send what this server could not do for a song to the helper machine.

    Lyrics that came without timing (or did not come at all) go to the front of the line,
    since someone is looking at them right now; the answer replaces the cached song and the
    page picks it up. Chords and tabs are worked out ahead of time, behind anyone waiting.
    """
    yt_id = youtube_id(url)
    if not yt_id or not _ID.fullmatch(yt_id):
        return data
    data = dict(data)
    # What the helper worked out by ear before it learned to do better is worth another go
    outdated = data.get("by") == "helper" and "ear" in (data.get("source"), data.get("timing")) and \
        data.get("helper_version", 1) < helperq.LYRICS_VERSION
    if (not data.get("synced") and data.get("by") != "helper") or outdated:
        info = {"url": url, "title": data.get("title") or "", "source": data.get("source"),
                "duration": duration}
        data["improving"] = helperq.ask("lyrics", yt_id, urgent=True, info=info)
    if data.get("segments"):
        for kind in ("chords", "tabs"):      # chords first: quicker, and wanted more often
            if not _up_to_date(kind, yt_id):
                helperq.ask(kind, yt_id, urgent=False)
    return data


@app.route("/api/job_id", methods=["POST"])
def get_job_id():
    ident = youtube_id(_string(_payload().get("url")))
    if not ident:
        return jsonify({"error": "Use a YouTube video link."}), 400
    return jsonify({"id": url_id(video_url(ident))})


@app.route("/api/status/<job_id>")
def job_status(job_id):
    job = _jobs.get(job_id)
    if not job:
        return jsonify({"stage": "unknown"})
    elapsed = round(time.time() - job["started_at"], 1)
    return jsonify({"stage": job["stage"], "elapsed": elapsed})


@app.route("/api/suggest")
def api_suggest():
    q = request.args.get("q", "").strip()
    if not q:
        return jsonify({"suggestions": []})
    try:
        url = (
            "https://suggestqueries.google.com/complete/search"
            f"?client=firefox&ds=yt&q={urllib.parse.quote(q)}"
        )
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=3) as resp:
            data = json.loads(resp.read().decode())
        suggestions = data[1] if len(data) > 1 else []
        return jsonify({"suggestions": suggestions[:8]})
    except Exception:
        return jsonify({"suggestions": []})


@app.route("/api/search")
def api_search():
    q = " ".join(request.args.get("q", "").split())
    source = request.args.get("source", "youtube")
    if source not in ("youtube", "spotify", "apple"):
        return jsonify({"error": "Unknown search source."}), 400
    if not q:
        return jsonify({"results": [], "next": None})
    offset = request.args.get("offset", type=int)
    if offset is not None and not 0 <= offset <= 500:
        return jsonify({"results": [], "next": None})
    if len(q) > 300:
        return jsonify({"error": "Try a shorter search."}), 400
    if source == "youtube":
        result = search_songs(q, offset)
    elif offset:
        return jsonify({"results": [], "next": None})
    else:
        result = search_catalog(q, source)
    return jsonify(result), 503 if result.get("error") else 200



@app.route("/api/lrc_check")
def api_lrc_check():
    title = request.args.get("title", "").strip()
    duration = request.args.get("duration", type=float)
    if not title:
        return jsonify({"status": "none"})
    ident = request.args.get("v", "").strip()
    if not _ID.fullmatch(ident):
        ident = None
    cached = _find_song_by_yt_id(ident) if ident else None
    if cached and cached.get("segments"):
        return jsonify({"status": "synced" if cached.get("synced") else "plain"})
    try:
        return jsonify({"status": _check_lrclib(title, duration, ident)})
    except Exception:
        return jsonify({"status": "none"})


def _load_song(song_id):
    """Return (data, cache_path) for a cached song, or (None, path) when it isn't cached."""
    if not re.fullmatch(r"[0-9a-f]{12}", song_id):
        return None, None
    cache_path = os.path.join(STATIC_DIR, f"{song_id}.json")
    return read_song(cache_path), cache_path


def _save_translation(data, cache_path, lang, lines):
    # Re-read after the network call. Another language or better lyrics may have arrived.
    with _song_lock(data["id"]):
        latest = read_song(cache_path)
        if latest and latest["segments"] == data["segments"]:
            latest.setdefault("translations", {})[lang] = lines
            write_song(cache_path, latest)


def _translations_for(data, cache_path, target_lang):
    """Translated lines for a song, from cache or freshly translated (and then cached)."""
    cached = data.get("translations", {})
    if target_lang in cached:
        return cached[target_lang]
    translated = translate_segments(data["segments"], target_lang, data.get("lang"))
    _save_translation(data, cache_path, target_lang, translated)
    return translated


@app.route("/api/translate", methods=["POST"])
def translate():
    song_id = _string(_payload().get("song_id"))
    target_lang = _string(_payload().get("target_lang"))
    if not song_id or not _valid_language(target_lang):
        return jsonify({"error": "missing params"}), 400

    data, cache_path = _load_song(song_id)
    if data is None:
        return jsonify({"error": "song not found"}), 404

    try:
        return jsonify({"translations": _translations_for(data, cache_path, target_lang)})
    except Exception as e:
        # Google often rate-limits the server's IP; the browser can still translate from its own
        return jsonify({"error": str(e), "lines": [s["text"] for s in data["segments"]],
                        "source_lang": data.get("lang") or "auto"}), 502


@app.route("/api/translate/save", methods=["POST"])
def translate_save():
    """Cache a translation the browser made itself after /api/translate failed."""
    song_id = _string(_payload().get("song_id"))
    target_lang = _string(_payload().get("target_lang"))
    lines = _payload().get("translations")
    if not song_id or not _valid_language(target_lang) or not isinstance(lines, list):
        return jsonify({"error": "missing params"}), 400
    data, cache_path = _load_song(song_id)
    if data is None:
        return jsonify({"error": "song not found"}), 404
    if (len(lines) != len(data["segments"]) or len(target_lang) > 10
            or not all(isinstance(t, str) and len(t) < 1000 for t in lines)):
        return jsonify({"error": "bad translations"}), 400
    if "originals" in _payload() and _payload()["originals"] != [s["text"] for s in data["segments"]]:
        return jsonify({"error": "lyrics changed"}), 409
    _save_translation(data, cache_path, target_lang, lines)
    return jsonify({"ok": True})


@app.route("/api/anchors", methods=["POST"])
def anchors_save():
    """Remember the lines a listener tapped to time lyrics that came without timing."""
    song_id = _string(_payload().get("song_id"))
    anchors = _payload().get("anchors")
    data, cache_path = _load_song(song_id)
    if data is None:
        return jsonify({"error": "song not found"}), 404
    n = len(data.get("segments") or [])
    ok = (isinstance(anchors, list) and len(anchors) <= n and not data.get("synced")
          and all(isinstance(a, list) and len(a) == 2 and type(a[0]) is int
                  and not isinstance(a[1], bool) and isinstance(a[1], (int, float))
                  and 0 <= a[0] < n and 0 <= a[1] < 36000 for a in anchors)
          and all(x[0] < y[0] and x[1] < y[1] for x, y in zip(anchors, anchors[1:])))
    if not ok:
        return jsonify({"error": "bad anchors"}), 400
    with _song_lock(song_id):
        latest = read_song(cache_path)
        if not latest or latest.get("synced") or latest["segments"] != data["segments"]:
            return jsonify({"error": "lyrics changed"}), 409
        latest["anchors"] = anchors
        write_song(cache_path, latest)
    return jsonify({"ok": True})


# ── Whistle tabs and guitar chords, both worked out from the audio ────────────
# Results live in tabs/<video id>.json and chords/<video id>.json. They are committed with
# the code, so a fresh deployment starts with every song worked out so far.
#
# This server can rarely listen for itself: it has no melody model, and YouTube refuses
# data-centre addresses the audio. What it cannot do goes to the helper machine through
# helperq, and comes back as a signed upload a few seconds later (see tools/helper.py).
_HERE = os.path.dirname(os.path.abspath(__file__))
_listen_lock = threading.Lock()     # one song at a time
_blocked_until = 0.0                # YouTube turned this server away; no point asking again soon


def _has(*modules):
    import importlib.util
    import shutil
    return bool(shutil.which("ffmpeg") and all(importlib.util.find_spec(m) for m in modules))


def _whistle_tabs(video_id, audio=None):
    import whistle
    tabs = whistle.tabs_from_audio(audio) if audio else \
        whistle.tabs_from_url(f"https://www.youtube.com/watch?v={video_id}")
    if len(tabs["notes"]) < 8:
        raise RuntimeError("no melody found in this recording")
    return tabs


def _guitar_chords(video_id, audio=None, band=None):
    import chords
    res = chords.chords_from_audio(audio, band) if audio else \
        chords.chords_from_url(f"https://www.youtube.com/watch?v={video_id}")
    if len(res["chords"]) < 4:
        raise RuntimeError("no chords found in this recording")
    return res


def _version(module, name):
    """The current version of a recogniser's results (0 where it cannot even be imported)."""
    try:
        return getattr(__import__(module), name)
    except Exception:
        return 0


LISTENERS = {
    "tabs": {"dir": os.path.join(_HERE, "tabs"), "work": _whistle_tabs, "jobs": {},
             "version": lambda: _version("whistle", "TABS_VERSION"),
             "can": lambda: os.environ.get("LETRAS_TABS", "1") != "0" and _has("onnxruntime", "numpy")},
    "chords": {"dir": os.path.join(_HERE, "chords"), "work": _guitar_chords, "jobs": {},
               "version": lambda: _version("chords", "CHORDS_VERSION"),
               "can": lambda: os.environ.get("LETRAS_CHORDS", "1") != "0" and _has("numpy")},
}


def _up_to_date(kind, video_id):
    """Is there a result for this song, made by the recogniser as it is today?"""
    try:
        with open(os.path.join(LISTENERS[kind]["dir"], f"{video_id}.json")) as f:
            return json.load(f).get("version", 0) >= LISTENERS[kind]["version"]()
    except (OSError, ValueError):
        return False


def _save_json(folder, name, data):
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"{name}.json")
    tmp = os.path.join(folder, f".{name}.{threading.get_ident()}.tmp")
    with open(tmp, "w") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)
    return path


def listen_and_save(kind, video_id, audio=None, **more):
    """Work a song out from its audio and save it under chords/ or tabs/; returns the path.

    `audio` is the recording when the caller already has it on disk (the helper machine
    downloads a song once and uses it for chords, tabs and lyrics). `more` is whatever else
    the caller prepared (for chords: `band`, the recording without the singer)."""
    spec = LISTENERS[kind]
    return _save_json(spec["dir"], video_id, spec["work"](video_id, audio, **more))


def _listen_job(kind, video_id):
    global _blocked_until
    job = LISTENERS[kind]["jobs"][video_id]
    try:
        with _listen_lock:
            job["stage"] = "listening"
            listen_and_save(kind, video_id)
        job["stage"] = "done"
    except Exception as e:
        text = str(e)
        if "not a bot" in text or "Sign in to confirm" in text:
            _blocked_until = time.time() + 6 * 3600
            if helperq.ask(kind, video_id):
                job["stage"] = "done"       # the helper has it now
                return
            text = "YouTube would not let this server hear the song"
        job["error"] = text[:300]
        job["stage"] = "error"


def _listen_api(kind, video_id):
    spec = LISTENERS[kind]
    jobs = spec["jobs"]
    if not _ID.fullmatch(video_id):
        return jsonify({"status": "error", "error": "bad video id"}), 400
    path = os.path.join(spec["dir"], f"{video_id}.json")
    if os.path.exists(path):
        with open(path) as f:
            have = json.load(f)
        if have.get("version", 0) >= spec["version"]():
            helperq.forget(kind, video_id)
        else:       # worked out by an older, rougher ear: good for now, and redone behind the scenes
            helperq.ask(kind, video_id, urgent=False)
        return jsonify({"status": "ready", kind: have})
    job = jobs.get(video_id)
    if job and job["stage"] not in ("done", "error"):
        return jsonify({"status": "working", "elapsed": round(time.time() - job["started_at"])})
    line = helperq.status(kind, video_id)
    if request.method == "POST" and not (line and line["status"] == "failed"):
        # The helper hears better (it takes the song apart first) and YouTube lets it in;
        # this server works a song out itself only while the helper is away
        # _with_helper may already have queued this as background work. That
        # shouldn't prevent an explicit local request while the helper is offline.
        here = not helperq.helper_online() and bool(spec["can"]()) and \
            time.time() > _blocked_until and \
            sum(j["stage"] not in ("done", "error") for j in jobs.values()) < 4
        if here:
            helperq.forget(kind, video_id)
            jobs[video_id] = {"stage": "queued", "started_at": time.time()}
            threading.Thread(target=_listen_job, args=(kind, video_id), daemon=True).start()
            return jsonify({"status": "working", "elapsed": 0})
        # Someone is waiting now, so a song that was only being prepared ahead moves up
        if not helperq.ask(kind, video_id):
            return jsonify({"status": "error", "error": "too many songs are waiting, try again later"})
        line = helperq.status(kind, video_id)
    if line and line["status"] == "queued":
        return jsonify(line)
    if line:    # the helper tried and could not
        return jsonify({"status": "error", "error": line["error"], "final": True})
    if job and job["stage"] == "error":
        return jsonify({"status": "error", "error": job["error"]})
    return jsonify({"status": "missing"})


@app.route("/api/tabs/<video_id>", methods=["GET", "POST"])
def api_tabs(video_id):
    """GET: the whistle tabs, or where they stand. POST: start working them out from the audio."""
    return _listen_api("tabs", video_id)


@app.route("/api/chords/<video_id>", methods=["GET", "POST"])
def api_chords(video_id):
    """GET: the guitar chords, or where they stand. POST: start working them out from the audio."""
    return _listen_api("chords", video_id)


# ── The helper machine's side of the line ────────────────────────────────────

@app.route("/api/helper/jobs")
def api_helper_jobs():
    """The helper asks for work and waits here until there is some (long poll)."""
    ts = request.args.get("ts", "")
    if not ts.isdigit() or abs(time.time() - int(ts)) > 300 or \
            not helperq.verify(helperq.poll_message(ts), request.headers.get("X-Letras-Sig", "")):
        return jsonify({"error": "bad signature"}), 403
    wait = min(max(request.args.get("wait", 0, type=float), 0), 25)
    job = helperq.take(wait, urgent_only=request.args.get("urgent") == "1")
    return jsonify({"job": job, "boot": helperq.BOOT})


@app.route("/api/helper/result/<kind>/<ident>", methods=["PUT"])
def api_helper_result(kind, ident):
    """The helper hands in a result, or says why there is none. Signed, so only it can."""
    body = request.get_data()
    if kind not in helperq.KINDS or not _ID.fullmatch(ident) or len(body) > 2_000_000:
        return jsonify({"error": "bad request"}), 400
    if not helperq.verify(helperq.body_message(kind, ident, body), request.headers.get("X-Letras-Sig", "")):
        return jsonify({"error": "bad signature"}), 403
    data = json.loads(body)
    if data.get("error"):
        helperq.finish(kind, ident, error=data["error"])
        return jsonify({"ok": True})
    if kind == "lyrics":
        url = data.get("url") or ""
        if youtube_id(url) != ident or not isinstance(data.get("segments"), list):
            return jsonify({"error": "bad lyrics"}), 400
        data["url"] = video_url(ident)
        data["id"] = url_id(data["url"])
        with _song_lock(data["id"]):
            _save_json(STATIC_DIR, data["id"], data)
    else:
        _save_json(LISTENERS[kind]["dir"], ident, data)
    helperq.finish(kind, ident)
    return jsonify({"ok": True})


@app.route("/api/helper/have")
def api_helper_have():
    """Which songs this deployment holds (in their current version), so the helper can bring
    what is missing or outdated after a restart."""
    out = {"boot": helperq.BOOT}
    for kind, spec in LISTENERS.items():
        try:
            out[kind] = sorted(f[:-5] for f in os.listdir(spec["dir"])
                               if f.endswith(".json") and not f.startswith(".") and _up_to_date(kind, f[:-5]))
        except OSError:
            out[kind] = []
    return jsonify(out)


@app.route("/api/helper/state")
def api_helper_state():
    """Who is in line and whether the helper is around (nothing private: video ids only)."""
    return jsonify(helperq.overview())


@app.route("/api/lyrics_line/<video_id>")
def api_lyrics_line(video_id):
    """Is the helper still working on better lyrics for this song?"""
    if not _ID.fullmatch(video_id):
        return jsonify({"status": "none"})
    return jsonify(helperq.status("lyrics", video_id) or {"status": "none"})


@app.route("/api/export/docx/<song_id>")
def export_docx(song_id):
    """Download the lyrics as a Word document, with the translation when a language is given."""
    target_lang = request.args.get("lang", "").strip()
    if target_lang and not _valid_language(target_lang):
        return jsonify({"error": "bad language"}), 400

    data, cache_path = _load_song(song_id)
    if data is None:
        return jsonify({"error": "song not found"}), 404
    if not data.get("segments"):
        return jsonify({"error": "no lyrics for this song"}), 404

    translations = None
    if target_lang and target_lang != data.get("lang"):
        try:
            translations = _translations_for(data, cache_path, target_lang)
        except Exception as e:
            return jsonify({"error": str(e)}), 500
    else:
        target_lang = ""

    buf = build_docx(data, translations, target_lang)
    return send_file(
        buf,
        mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        as_attachment=True,
        download_name=safe_filename(data.get("title", ""), target_lang),
    )


@app.route("/api/wikipedia", methods=["POST"])
def wikipedia():
    song_title = _string(_payload().get("song_title"))
    artist = _string(_payload().get("artist"))
    lang = _string(_payload().get("lang", "en"))
    if not song_title or not _valid_language(lang):
        return jsonify({"error": "invalid title or language"}), 400
    try:
        result = fetch_wikipedia_summary(song_title, artist, lang)
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/translate_text", methods=["POST"])
def translate_text():
    text = _string(_payload().get("text"))
    source_lang = _string(_payload().get("source_lang", "en"))
    target_lang = _string(_payload().get("target_lang"))
    if not text or not _valid_language(target_lang) or not (source_lang == "auto" or _valid_language(source_lang)):
        return jsonify({"error": "missing params"}), 400
    try:
        translated = _google_translate(text, source_lang, target_lang)
        return jsonify({"translated": translated})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/debug/credits")
def debug_credits():
    title = request.args.get("title", "").strip()
    if not title:
        return jsonify({"error": "no title"}), 400
    from transcriber import _fetch_credits, _parse_title_artist
    song_title, artist = _parse_title_artist(title)
    result = _fetch_credits(title)
    return jsonify({"input": title, "song_title": song_title, "artist": artist, "result": result})


@app.route("/api/debug/meta")
def debug_meta():
    """Which of the YouTube metadata sources work from this server."""
    import re
    video_id = request.args.get("v", "").strip()
    if not re.fullmatch(r"[\w-]{11}", video_id):
        return jsonify({"error": "bad video id"}), 400
    from ytmeta import diagnose, probe_clients
    clients = [c for c in request.args.get("clients", "").split(",") if re.fullmatch(r"[a-z_]{2,30}", c)][:8]
    if clients:
        return jsonify(probe_clients(video_id, clients))
    return jsonify(diagnose(video_id))


if __name__ == "__main__":
    app.run(port=5001, threaded=True)
