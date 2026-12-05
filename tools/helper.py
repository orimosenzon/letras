#!/usr/bin/env python3
# Copyright (C) 2026 Ori Mosenzon and Claude (Anthropic AI)
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
# See the LICENSE file for details.
"""The helper machine: the part of Letras that needs to hear the recording.

The site runs in a data centre, and YouTube gives data centres neither audio nor captions.
This script runs on a home computer, where both are available. It stays connected to the
site (a long poll, so a request reaches it within a second), and for each song the site
sends it works out what was asked:

    chords   guitar chords from the audio            (chords.py, a few seconds)
    tabs     tin-whistle tabs from the melody        (whistle.py, about half a minute)
    lyrics   timing for lyrics that had none, or the lyrics themselves by ear (lyrics_ear.py)

Each result is signed and uploaded, so the site serves it right away, with no redeploy.
Chords and tabs are also committed to this clone and pushed once a day, so that a fresh
deployment starts with them even while this machine is off.

    tools/helper.py                 run until stopped (cron keeps one alive: tools/helper_cron.sh)
    tools/helper.py --once          handle whatever is waiting, then stop
    tools/helper.py --job KIND ID   work out one song here and print the outcome (no upload)

Files, all outside the repository:
    ~/.config/letras/helper_key     the private signing key (the site holds helper_key.pub)
    ~/.config/letras/env            optional KEY=VALUE lines (YOUTUBE_API_KEY)
    ~/.local/share/letras-helper/   lyrics/ results, audio/ (kept two hours), static/ cache, helper.log

Optional, and worth having: an environment that can take a song apart into singing and band
(tools/separate.py). Lyrics are heard better and quicker from the singing alone, and chords
are read cleaner off the band. Without it everything still works, from the full recording.

    python3 -m venv ~/.local/share/letras-helper/sep-venv
    ~/.local/share/letras-helper/sep-venv/bin/pip install torch torchaudio \
        --index-url https://download.pytorch.org/whl/cu126     # the build an older card still runs
    ~/.local/share/letras-helper/sep-venv/bin/pip install demucs soundfile
"""

import base64
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
SITE = os.environ.get("LETRAS_SITE", "https://fun-production-d221.up.railway.app").rstrip("/")
HOME = os.path.expanduser(os.environ.get("LETRAS_HELPER_HOME", "~/.local/share/letras-helper"))
CONFIG = os.path.expanduser("~/.config/letras")
TAG = "אקורדים וטאבים מהעוזר:"         # every commit this script makes starts with it
USE_GIT = "--no-git" not in sys.argv and os.environ.get("LETRAS_HELPER_GIT", "1") != "0"
JOB_TIMEOUT = 900
RETRY_FAILED_AFTER = 7 * 24 * 3600

for _d in ("lyrics", "audio", "static"):
    os.makedirs(os.path.join(HOME, _d), exist_ok=True)

# The pipeline modules read these when they are imported
os.environ.setdefault("CACHE_DIR", os.path.join(HOME, "static"))
os.environ.setdefault("LOG_PATH", os.path.join(HOME, "pipeline.log"))
_env = os.path.join(CONFIG, "env")
if os.path.exists(_env):
    with open(_env) as _f:
        for _line in _f:
            if "=" in _line and not _line.lstrip().startswith("#"):
                _k, _v = _line.strip().split("=", 1)
                os.environ.setdefault(_k.strip(), _v.strip())
sys.path.insert(0, REPO)


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


# ── talking to the site ──────────────────────────────────────────────────────

_key = None


def _sign(message):
    global _key
    if _key is None:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        with open(os.path.join(CONFIG, "helper_key")) as f:
            _key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(f.read().strip()))
    return base64.b64encode(_key.sign(message.encode())).decode()


def _http(method, path, body=None, sig=None, timeout=40):
    req = urllib.request.Request(SITE + path, data=body, method=method,
                                 headers={"User-Agent": "LetrasHelper/2", "Content-Type": "application/json"})
    if sig:
        req.add_header("X-Letras-Sig", sig)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def ask_for_work(wait):
    ts = int(time.time())
    return _http("GET", f"/api/helper/jobs?ts={ts}&wait={wait}", sig=_sign(f"jobs/{ts}"), timeout=wait + 20)


def hand_in(kind, ident, data):
    body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
    message = f"result/{kind}/{ident}/{hashlib.sha256(body).hexdigest()}"
    for attempt in range(4):
        try:
            return _http("PUT", f"/api/helper/result/{kind}/{ident}", body, _sign(message), timeout=60)
        except urllib.error.HTTPError as e:
            if e.code in (400, 403):
                raise
            time.sleep(3 * (attempt + 1))
        except Exception:
            time.sleep(3 * (attempt + 1))
    raise RuntimeError("the site did not take the result")


# ── where results are kept on this machine ───────────────────────────────────

def stored_path(kind, ident):
    if kind == "lyrics":
        return os.path.join(HOME, "lyrics", f"{ident}.json")
    return os.path.join(REPO, kind, f"{ident}.json")


def current_version(kind):
    if kind == "lyrics":
        import helperq
        return helperq.LYRICS_VERSION
    if kind == "chords":
        import chords
        return chords.CHORDS_VERSION
    import whistle
    return whistle.TABS_VERSION


def stored(kind, ident):
    """A result this machine already has: the data, {"error": ...} for a recent failure, or None."""
    path = stored_path(kind, ident)
    fail = path[:-5] + ".failed"
    if os.path.exists(path):
        with open(path) as f:
            have = json.load(f)
        mark = "helper_version" if kind == "lyrics" else "version"
        if have.get(mark, 1 if kind == "lyrics" else 0) >= current_version(kind):
            return have
        return None     # made by an older recogniser: worth doing again
    if os.path.exists(fail) and time.time() - os.path.getmtime(fail) < RETRY_FAILED_AFTER:
        with open(fail) as f:
            return {"error": f.read().strip() or "could not work this song out"}
    return None


def audio_file(ident):
    """The song's audio, downloaded once and shared by chords, tabs and lyrics."""
    import chords
    folder = os.path.join(HOME, "audio", ident)
    os.makedirs(folder, exist_ok=True)
    have = [f for f in os.listdir(folder) if f.startswith("audio.") and not f.endswith(".part")]
    if have:
        return os.path.join(folder, have[0])
    return chords.download_audio(f"https://www.youtube.com/watch?v={ident}", folder)


SEPARATOR = os.path.join(HOME, "sep-venv", "bin", "python")     # see the notes at the top


def stems(ident):
    """The song taken apart → {"vocals": path, "band": path}, or None when this machine cannot
    (no separator installed, no graphics card, or the card is busy). Kept next to the audio.

    A song that could not be taken apart is not tried again by the next job on it, and a
    machine without its graphics card is asked again only every ten minutes: a driver
    update leaves the card gone until the computer restarts, and every job would wait."""
    folder = os.path.join(HOME, "audio", ident)
    out = {name: os.path.join(folder, f"{name}.flac") for name in ("vocals", "band")}
    if all(os.path.exists(p) for p in out.values()):
        return out
    gave_up, no_card = os.path.join(folder, "no-stems"), os.path.join(HOME, "no-graphics-card")
    if not os.path.exists(SEPARATOR) or os.path.exists(gave_up):
        return None
    if os.path.exists(no_card) and time.time() - os.path.getmtime(no_card) < 600:
        return None
    source = audio_file(ident)

    def give_up(*why, marker=gave_up):
        log(*why)
        open(marker, "w").close()

    try:
        r = subprocess.run([SEPARATOR, os.path.join(HERE, "separate.py"), source, folder],
                           capture_output=True, text=True, timeout=240)
    except subprocess.TimeoutExpired:
        return give_up(f"{ident}: taking the song apart took too long; listening to it whole")
    if r.returncode == 3:
        return give_up("no graphics card (after a driver update it returns when the computer restarts);"
                       " listening to whole recordings meanwhile, slower and less exact", marker=no_card)
    if r.returncode:
        return give_up(f"{ident}: could not take the song apart:", (r.stderr.strip().split("\n") or [""])[-1][:160])
    if os.path.exists(no_card):
        os.remove(no_card)
        log("the graphics card is back")
    return out


def sweep_audio():
    root = os.path.join(HOME, "audio")
    for name in os.listdir(root):
        folder = os.path.join(root, name)
        if time.time() - os.path.getmtime(folder) > 2 * 3600:
            for f in os.listdir(folder):
                os.remove(os.path.join(folder, f))
            os.rmdir(folder)


# ── one song (runs in its own process, so its memory goes back when it ends) ──

def run_job(kind, ident, info):
    path = stored_path(kind, ident)
    try:
        if kind == "lyrics":
            import lyrics_ear
            url = info.get("url") or f"https://www.youtube.com/watch?v={ident}"
            data = lyrics_ear.improve(url, info.get("title") or "", info.get("duration"),
                                      audio=lambda: audio_file(ident),
                                      vocals=lambda: (stems(ident) or {}).get("vocals"))
            with open(path + ".tmp", "w") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(path + ".tmp", path)
        elif kind == "chords":
            from app import listen_and_save
            listen_and_save(kind, ident, audio_file(ident), band=(stems(ident) or {}).get("band"))
        else:
            from app import listen_and_save
            listen_and_save(kind, ident, audio_file(ident))
        return {"ok": True}
    except Exception as e:
        text = str(e).strip().split("\n")[-1][:200]
        if "Sign in to confirm" in text or "not a bot" in text:
            text = "YouTube refused this computer too; it will be tried again later"
        else:
            with open(path[:-5] + ".failed", "w") as f:     # do not grind on the same song daily
                f.write(text)
        return {"error": text}


def handle(job):
    kind, ident, info = job["kind"], job["id"], job.get("info") or {}
    t0 = time.time()
    have = stored(kind, ident)
    fresh = have is None
    if fresh:
        cmd = [sys.executable, os.path.abspath(__file__), "--job", kind, ident, json.dumps(info)]
        try:
            # Songs prepared ahead of anyone asking give way to whatever else this computer does
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=JOB_TIMEOUT, cwd=REPO,
                                 preexec_fn=None if job.get("urgent") else (lambda: os.nice(10)))
            said = out.stdout.strip().split("\n") or [""]
            last = said[-1]
            # What the song's own process had to say (no graphics card, a song that would not
            # come apart) belongs in the log, or the reason for a slow day stays unseen
            for line in said[:-1] if last.startswith("{") else said:
                if re.match(r"\d{4}-\d\d-\d\d \d\d:", line):       # its log() lines, not a library's chatter
                    print(line, flush=True)
            result = json.loads(last) if last.startswith("{") else \
                {"error": (out.stderr.strip().split("\n") or ["failed"])[-1][:200]}
        except subprocess.TimeoutExpired:
            result = {"error": "took too long"}
        have = stored(kind, ident) if result.get("ok") else {"error": result.get("error") or "failed"}
        if have is None:
            have = {"error": "no result"}
    try:
        hand_in(kind, ident, have)
    except Exception as e:
        log(f"{kind}/{ident}: could not upload: {e}")
        return
    what = "failed: " + have["error"] if have.get("error") else "done"
    log(f"{kind}/{ident}: {what} in {time.time() - t0:.0f}s{'' if fresh else ' (had it)'}"
        f"{'' if job.get('urgent') else ' [ahead]'}")
    if fresh and kind != "lyrics" and not have.get("error"):
        commit(stored_path(kind, ident), f"{kind}/{ident}")


# ── git: results outlive this machine being off ──────────────────────────────

def git(*args, check=False):
    return subprocess.run(["git", *args], cwd=REPO, check=check, capture_output=True, text=True)


def commit(path, name):
    if not USE_GIT:
        return
    git("add", "--", path)
    r = git("commit", "-q", "-m", f"{TAG} {name}", "--", path)
    if r.returncode:
        log("commit failed:", r.stderr.strip()[:200])


def unpushed():
    return git("log", "--format=%ct %s", "origin/master..HEAD").stdout.strip().splitlines()


_last_fetch = _last_push_try = 0.0


def keep_house():
    """Between songs: fetch new code (and restart on it), push the day's results at night."""
    global _last_fetch, _last_push_try
    now = time.time()
    sweep_audio()
    if not USE_GIT:
        return
    if now - _last_fetch > 900:
        _last_fetch = now
        if git("fetch", "-q", "origin").returncode == 0 and \
                git("rev-list", "--count", "HEAD..origin/master").stdout.strip() not in ("", "0"):
            r = git("rebase", "-q", "origin/master")
            if r.returncode:
                git("rebase", "--abort")
                log("could not take the new code:", r.stderr.strip()[:200])
            else:
                log("took new code from origin; restarting on it")
                os.execv(sys.executable, [sys.executable] + sys.argv)
    ahead = unpushed()
    if not ahead or now - _last_push_try < 3600:
        return
    oldest = min(int(line.split()[0]) for line in ahead)
    night = 3 <= time.localtime().tm_hour < 5
    # A push redeploys the site (a minute of hiccups), so it happens at night, or when results
    # have waited more than a day because this machine sleeps at night
    if not (night or now - oldest > 26 * 3600):
        return
    _last_push_try = now
    if not all(line.split(" ", 1)[1].startswith(TAG) for line in ahead):
        log("not pushing: this clone has commits that are not the helper's")
        return
    r = git("push", "-q", "origin", "HEAD:master")
    log(f"pushed {len(ahead)} results" if r.returncode == 0 else "push failed: " + r.stderr.strip()[:200])


def missing_on_site():
    """After the site restarts: the songs this machine holds and the new deployment does not."""
    try:
        have = _http("GET", "/api/helper/have")
    except Exception:
        return []
    out = []
    for kind in ("chords", "tabs"):
        folder = os.path.join(REPO, kind)
        there = set(have.get(kind) or [])
        for f in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
            if f.endswith(".json") and not f.startswith(".") and f[:-5] not in there:
                out.append((kind, f[:-5]))
    return out


def main():
    if "--job" in sys.argv:
        i = sys.argv.index("--job")
        info = json.loads(sys.argv[i + 3]) if len(sys.argv) > i + 3 else {}
        print(json.dumps(run_job(sys.argv[i + 1], sys.argv[i + 2], info)))
        return
    once = "--once" in sys.argv
    lock = open(os.path.join(HOME, "helper.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return      # one is already running
    log(f"helper up, site {SITE}")
    boot, to_sync, trouble = None, [], 0
    while True:
        try:
            r = ask_for_work(0 if (to_sync or once) else 25)
            trouble = 0
        except Exception as e:
            trouble += 1
            if trouble in (1, 20) or trouble % 200 == 0:
                log("site unreachable:", str(e)[:120])
            if once:
                return
            time.sleep(min(5 * trouble, 60))
            continue
        if r.get("boot") != boot:
            boot = r.get("boot")
            to_sync = missing_on_site()
            if to_sync:
                log(f"the site restarted; bringing it {len(to_sync)} results it lacks")
        if r.get("job"):
            handle(r["job"])
            continue
        if to_sync:
            for kind, ident in to_sync[:20]:
                try:
                    have = stored(kind, ident)
                    if have and not have.get("error"):      # not one that is itself waiting to be redone
                        hand_in(kind, ident, have)
                except Exception as e:
                    log(f"sync {kind}/{ident} failed: {e}")
            to_sync = to_sync[20:]
            continue
        if once:
            return
        keep_house()


if __name__ == "__main__":
    main()
