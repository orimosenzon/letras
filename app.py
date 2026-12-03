# Copyright (C) 2026 Ori Mosenzon and Claude (Anthropic AI)
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
# See the LICENSE file for details.

import os
import json
import time
import urllib.request
import urllib.parse
from flask import Flask, render_template, jsonify, request, send_file, send_from_directory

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

from transcriber import process_url, url_id, STATIC_DIR, search_songs, translate_segments, fetch_wikipedia_summary, _google_translate, _check_lrclib
from docx_export import build_docx, safe_filename

app = Flask(__name__)

_jobs = {}


@app.route("/")
def index():
    return render_template("index.html", og=None)


def _find_song_by_yt_id(yt_id):
    """Search cached JSON files for one whose YouTube URL contains yt_id."""
    import re
    pattern = re.compile(r'[?&]v=' + re.escape(yt_id) + r'(&|$)')
    for fname in os.listdir(STATIC_DIR):
        if not fname.endswith(".json"):
            continue
        try:
            with open(os.path.join(STATIC_DIR, fname)) as f:
                data = json.load(f)
            if pattern.search(data.get("url", "")):
                return data
        except Exception:
            continue
    return None


ASSETS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")


@app.route("/assets/<path:filename>")
def assets(filename):
    """Icons and images. Kept apart from static/, which is the (uncommitted) lyrics cache."""
    return send_from_directory(ASSETS_DIR, filename, max_age=86400)


@app.route("/favicon.ico")
def favicon():
    return send_from_directory(ASSETS_DIR, "favicon-32.png", max_age=86400, mimetype="image/png")


@app.route("/song/<video_id>")
def song_page(video_id):
    og = {"video_id": video_id, "url": request.url}
    data = _find_song_by_yt_id(video_id)
    og["title"] = (data or {}).get("title") or "Letras"
    og["description"] = "Letras by Ori Mosenzon"
    # hqdefault exists for every video; maxresdefault is missing for many and breaks link previews
    og["image"] = f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
    return render_template("index.html", og=og)


@app.route("/api/process", methods=["POST"])
def process():
    url = request.json.get("url", "").strip()
    title = request.json.get("title", "").strip()
    duration = request.json.get("duration")
    if not url:
        return jsonify({"error": "No URL provided"}), 400
    job_id = url_id(url)
    _jobs[job_id] = {"stage": "starting", "started_at": time.time()}

    def on_stage(stage):
        _jobs[job_id]["stage"] = stage
        _jobs[job_id]["elapsed"] = round(time.time() - _jobs[job_id]["started_at"], 1)

    try:
        data = process_url(url, title, on_stage, duration)
        _jobs[job_id]["stage"] = "done"
        return jsonify(data)
    except Exception as e:
        _jobs[job_id]["stage"] = "error"
        return jsonify({"error": str(e)}), 500


@app.route("/api/job_id", methods=["POST"])
def get_job_id():
    url = request.json.get("url", "").strip()
    return jsonify({"id": url_id(url)})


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
    q = request.args.get("q", "").strip()
    if not q:
        return jsonify({"results": [], "next": None})
    offset = request.args.get("offset", type=int)
    if offset is not None and not 0 <= offset <= 500:
        return jsonify({"results": [], "next": None})
    return jsonify(search_songs(q, offset))



@app.route("/api/lrc_check")
def api_lrc_check():
    title = request.args.get("title", "").strip()
    duration = request.args.get("duration", type=float)
    if not title:
        return jsonify({"status": "none"})
    try:
        return jsonify({"status": _check_lrclib(title, duration, request.args.get("v", "").strip() or None)})
    except Exception:
        return jsonify({"status": "none"})


def _load_song(song_id):
    """Return (data, cache_path) for a cached song, or (None, path) when it isn't cached."""
    cache_path = os.path.join(STATIC_DIR, f"{song_id}.json")
    if not os.path.exists(cache_path):
        return None, cache_path
    with open(cache_path) as f:
        return json.load(f), cache_path


def _translations_for(data, cache_path, target_lang):
    """Translated lines for a song, from cache or freshly translated (and then cached)."""
    cached = data.get("translations", {})
    if target_lang in cached:
        return cached[target_lang]
    translated = translate_segments(data["segments"], target_lang, data.get("lang"))
    data.setdefault("translations", {})[target_lang] = translated
    with open(cache_path, "w") as f:
        json.dump(data, f, ensure_ascii=False)
    return translated


@app.route("/api/translate", methods=["POST"])
def translate():
    song_id = request.json.get("song_id", "").strip()
    target_lang = request.json.get("target_lang", "").strip()
    if not song_id or not target_lang:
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
    song_id = request.json.get("song_id", "").strip()
    target_lang = request.json.get("target_lang", "").strip()
    lines = request.json.get("translations")
    if not song_id or not target_lang or not isinstance(lines, list):
        return jsonify({"error": "missing params"}), 400
    data, cache_path = _load_song(song_id)
    if data is None:
        return jsonify({"error": "song not found"}), 404
    if (len(lines) != len(data["segments"]) or len(target_lang) > 10
            or not all(isinstance(t, str) and len(t) < 1000 for t in lines)):
        return jsonify({"error": "bad translations"}), 400
    data.setdefault("translations", {})[target_lang] = lines
    with open(cache_path, "w") as f:
        json.dump(data, f, ensure_ascii=False)
    return jsonify({"ok": True})


@app.route("/api/anchors", methods=["POST"])
def anchors_save():
    """Remember the lines a listener tapped to time lyrics that came without timing."""
    song_id = request.json.get("song_id", "").strip()
    anchors = request.json.get("anchors")
    data, cache_path = _load_song(song_id) if song_id.isalnum() else (None, None)
    if data is None:
        return jsonify({"error": "song not found"}), 404
    n = len(data.get("segments") or [])
    ok = (isinstance(anchors, list) and len(anchors) <= n and not data.get("synced")
          and all(isinstance(a, list) and len(a) == 2 and isinstance(a[0], int)
                  and not isinstance(a[1], bool) and isinstance(a[1], (int, float))
                  and 0 <= a[0] < n and 0 <= a[1] < 36000 for a in anchors)
          and all(x[0] < y[0] and x[1] < y[1] for x, y in zip(anchors, anchors[1:])))
    if not ok:
        return jsonify({"error": "bad anchors"}), 400
    data["anchors"] = anchors
    with open(cache_path, "w") as f:
        json.dump(data, f, ensure_ascii=False)
    return jsonify({"ok": True})


# ── Whistle tabs and guitar chords, both worked out from the audio ────────────
# Results live in tabs/<video id>.json and chords/<video id>.json and are committed with the
# code, so a deployment that cannot listen to the audio itself (no model, or YouTube refusing
# the server) still serves every song that was worked out somewhere else.
_HERE = os.path.dirname(os.path.abspath(__file__))
_listen_lock = __import__("threading").Lock()   # one song at a time


def _has(*modules):
    import importlib.util
    import shutil
    return bool(shutil.which("ffmpeg") and all(importlib.util.find_spec(m) for m in modules))


def _whistle_tabs(video_id):
    import whistle
    tabs = whistle.tabs_from_url(f"https://www.youtube.com/watch?v={video_id}")
    if len(tabs["notes"]) < 8:
        raise RuntimeError("no melody found in this recording")
    return tabs


def _guitar_chords(video_id):
    import chords
    res = chords.chords_from_url(f"https://www.youtube.com/watch?v={video_id}")
    if len(res["chords"]) < 4:
        raise RuntimeError("no chords found in this recording")
    return res


LISTENERS = {
    "tabs": {"dir": os.path.join(_HERE, "tabs"), "work": _whistle_tabs, "jobs": {},
             "can": lambda: os.environ.get("LETRAS_TABS", "1") != "0" and _has("onnxruntime", "numpy")},
    "chords": {"dir": os.path.join(_HERE, "chords"), "work": _guitar_chords, "jobs": {},
               "can": lambda: os.environ.get("LETRAS_CHORDS", "1") != "0" and _has("numpy")},
}


def listen_and_save(kind, video_id):
    """Work a song out from its audio and save it under chords/ or tabs/; returns the path."""
    spec = LISTENERS[kind]
    result = spec["work"](video_id)
    os.makedirs(spec["dir"], exist_ok=True)
    path = os.path.join(spec["dir"], f"{video_id}.json")
    tmp = os.path.join(spec["dir"], f".{video_id}.tmp")
    with open(tmp, "w") as f:
        json.dump(result, f, separators=(",", ":"))
    os.replace(tmp, path)
    return path


def _listen_job(kind, video_id):
    job = LISTENERS[kind]["jobs"][video_id]
    try:
        with _listen_lock:
            job["stage"] = "listening"
            listen_and_save(kind, video_id)
        job["stage"] = "done"
    except Exception as e:
        job["stage"] = "error"
        text = str(e)
        # YouTube turns away servers in data centres; trying again from here will not help
        job["blocked"] = "not a bot" in text or "Sign in to confirm" in text
        job["error"] = "YouTube would not let this server hear the song" if job["blocked"] else text[:300]
        if job["blocked"]:
            _ask_helper(kind, video_id)


# When YouTube turns the server away, the song waits here for a helper machine that YouTube
# does let in (tools/listen_worker.py on Ori's computer). It works the song out, commits the
# result to chords/ or tabs/ and pushes, and the redeploy serves it. The list lives in memory,
# so a redeploy empties it; a page still waiting asks again on its next poll.
_wanted = {kind: {} for kind in ("tabs", "chords")}     # kind -> {video id: asked at}
_WANTED_MAX = 60


def _ask_helper(kind, video_id):
    """Put a song on the helper's list; False when the list is full."""
    wanted = _wanted[kind]
    if video_id not in wanted:
        if len(wanted) >= _WANTED_MAX:
            return False
        wanted[video_id] = time.time()
    return True


@app.route("/api/listen/wanted")
def api_listen_wanted():
    """The songs waiting for a helper machine to work them out, oldest first."""
    return jsonify({kind: sorted(w, key=w.get) for kind, w in _wanted.items()})


def _listen_api(kind, video_id):
    import re
    import threading
    spec = LISTENERS[kind]
    jobs, can = spec["jobs"], bool(spec["can"]())
    if not re.fullmatch(r"[\w-]{11}", video_id):
        return jsonify({"status": "error", "error": "bad video id"}), 400
    path = os.path.join(spec["dir"], f"{video_id}.json")
    if os.path.exists(path):
        _wanted[kind].pop(video_id, None)
        with open(path) as f:
            return jsonify({"status": "ready", kind: json.load(f)})
    if video_id in _wanted[kind]:
        return jsonify({"status": "queued",
                        "waiting": round(time.time() - _wanted[kind][video_id])})
    job = jobs.get(video_id)
    if job and job["stage"] not in ("done", "error"):
        return jsonify({"status": "working", "elapsed": round(time.time() - job["started_at"])})
    if request.method == "POST":
        if not can:     # this deployment cannot listen at all; the helper machine can
            if _ask_helper(kind, video_id):
                return jsonify({"status": "queued", "waiting": 0})
            return jsonify({"status": "error", "error": "too many songs are waiting, try again later",
                            "can_extract": False})
        if sum(j["stage"] not in ("done", "error") for j in jobs.values()) >= 4:
            return jsonify({"status": "error", "error": "busy with other songs, try again in a minute"})
        jobs[video_id] = {"stage": "queued", "started_at": time.time()}
        threading.Thread(target=_listen_job, args=(kind, video_id), daemon=True).start()
        return jsonify({"status": "working", "elapsed": 0})
    if job and job["stage"] == "error":
        return jsonify({"status": "error", "error": job["error"], "can_extract": can})
    return jsonify({"status": "missing", "can_extract": True})


@app.route("/api/tabs/<video_id>", methods=["GET", "POST"])
def api_tabs(video_id):
    """GET: the whistle tabs, or where they stand. POST: start working them out from the audio."""
    return _listen_api("tabs", video_id)


@app.route("/api/chords/<video_id>", methods=["GET", "POST"])
def api_chords(video_id):
    """GET: the guitar chords, or where they stand. POST: start working them out from the audio."""
    return _listen_api("chords", video_id)


@app.route("/api/export/docx/<song_id>")
def export_docx(song_id):
    """Download the lyrics as a Word document, with the translation when a language is given."""
    target_lang = request.args.get("lang", "").strip()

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
    song_title = request.json.get("song_title", "").strip()
    artist = request.json.get("artist", "").strip()
    lang = request.json.get("lang", "en").strip()
    if not song_title:
        return jsonify({"error": "missing song_title"}), 400
    try:
        result = fetch_wikipedia_summary(song_title, artist, lang)
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/translate_text", methods=["POST"])
def translate_text():
    text = request.json.get("text", "").strip()
    source_lang = request.json.get("source_lang", "en").strip()
    target_lang = request.json.get("target_lang", "").strip()
    if not text or not target_lang:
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
    app.run(debug=True, port=5001, threaded=True)
