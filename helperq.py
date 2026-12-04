# Copyright (C) 2026 Ori Mosenzon and Claude (Anthropic AI)
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
# See the LICENSE file for details.
"""The line between the site and its helper machine.

The site runs in a data centre, where YouTube refuses to hand over audio or captions. A
helper machine at home (tools/helper.py) is let in. So whatever needs the recording itself
(guitar chords, whistle tabs, timing for lyrics that came without it, lyrics nobody has
written down) waits here until the helper asks for work, and comes back as a signed upload.

Nothing here is secret: the helper proves who it is with an Ed25519 signature, and the site
only holds the public half of the key (helper_key.pub, in the repository).

The line lives in memory. A restart empties it, and a page that is still waiting simply asks
again on its next poll.
"""

import base64
import hashlib
import os
import threading
import time
import uuid

KINDS = ("chords", "tabs", "lyrics")
# How well the helper does lyrics, as a number in each result ("helper_version"). When the
# helper learns to do better this goes up, and results it made before are asked for again.
LYRICS_VERSION = 2
BOOT = uuid.uuid4().hex[:12]        # changes with every restart; the helper watches it
ONLINE_WITHIN = 75                  # the helper asks at least every half minute
WATCHED_WITHIN = 30                 # a page that waits asks every couple of seconds
RETAKE_AFTER = 900                  # the helper gives a song 15 minutes at most; after that it goes out again
FAILED_FOR = 6 * 3600               # a song the helper could not do is not asked again for a while
MAX_URGENT, MAX_BACKGROUND = 80, 400

_lock = threading.Condition()
_jobs = {}          # (kind, id) -> {"asked", "taken", "urgent", "info"}
_failed = {}        # (kind, id) -> (when, message)
_seen = 0.0         # the helper's last signed request
_done = {}          # (kind, id) -> how long the helper took, for the estimates shown to people
_typical = {"chords": 12.0, "tabs": 40.0, "lyrics": 45.0}

_KEY_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "helper_key.pub")
_pub = None


def _public_key():
    global _pub
    if _pub is None:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        with open(_KEY_PATH) as f:
            _pub = Ed25519PublicKey.from_public_bytes(bytes.fromhex(f.read().strip()))
    return _pub


def verify(message: str, signature_b64: str) -> bool:
    try:
        _public_key().verify(base64.b64decode(signature_b64), message.encode())
        return True
    except Exception:
        return False


def body_message(kind, ident, body: bytes) -> str:
    """What the helper signs when it uploads a result."""
    return f"result/{kind}/{ident}/{hashlib.sha256(body).hexdigest()}"


def poll_message(ts) -> str:
    return f"jobs/{ts}"


def _online(now) -> bool:
    """Has the helper asked for work lately, or is it busy with a song right now? (While it
    works on one it does not ask, and a careful listen can take minutes.)"""
    return now - _seen < ONLINE_WITHIN or \
        any(j["taken"] and now - j["taken"] < RETAKE_AFTER for j in _jobs.values())


def helper_online() -> bool:
    with _lock:
        return _online(time.time())


def ask(kind, ident, urgent=True, info=None) -> bool:
    """Put a song in line. False when the line is full or the helper already gave up on it."""
    key = (kind, ident)
    now = time.time()
    with _lock:
        fail = _failed.get(key)
        if fail and now - fail[0] < FAILED_FOR:
            return False
        job = _jobs.get(key)
        if job:
            if urgent:
                job["seen"] = now
                if not job["urgent"]:
                    job["urgent"] = True
                    job["asked"] = now
                    _lock.notify_all()
            return True
        n_urgent = sum(j["urgent"] for j in _jobs.values())
        if (urgent and n_urgent >= MAX_URGENT) or \
                (not urgent and len(_jobs) - n_urgent >= MAX_BACKGROUND):
            return False
        _jobs[key] = {"asked": now, "taken": None, "urgent": urgent, "info": info or {}, "seen": now}
        _lock.notify_all()
    return True


def _rank(job, now):
    """Who goes first: people looking at the page right now (their page keeps asking), in the
    order they came; then requests whose page has gone away; then songs prepared ahead."""
    if not job["urgent"]:
        return 2
    return 0 if now - job["seen"] < WATCHED_WITHIN else 1


def _next_job(now):
    best = None
    for key, job in _jobs.items():
        if job["taken"] and now - job["taken"] < RETAKE_AFTER:
            continue
        rank = (_rank(job, now), job["asked"])
        if best is None or rank < best[0]:
            best = (rank, key, job)
    return best


def take(wait=0.0, urgent_only=False):
    """The helper asks for work: the next job (or None), waiting up to `wait` seconds for one."""
    global _seen
    deadline = time.time() + wait
    with _lock:
        while True:
            now = time.time()
            _seen = now
            best = _next_job(now)
            if best and (best[2]["urgent"] or not urgent_only):
                _, (kind, ident), job = best
                job["taken"] = now
                return {"kind": kind, "id": ident, "urgent": job["urgent"], "info": job["info"]}
            if now >= deadline:
                return None
            _lock.wait(min(deadline - now, 20))


def finish(kind, ident, error=None):
    """The helper answered: the job leaves the line, with its time or its failure remembered."""
    key = (kind, ident)
    now = time.time()
    with _lock:
        job = _jobs.pop(key, None)
        if error:
            _failed[key] = (now, str(error)[:200])
        else:
            _failed.pop(key, None)
            if job and job["taken"]:
                took = now - job["taken"]
                _done[key] = took
                _typical[kind] = 0.7 * _typical[kind] + 0.3 * min(max(took, 2.0), 300.0)
        for k in [k for k, (t, _) in _failed.items() if now - t > FAILED_FOR]:
            del _failed[k]
        _lock.notify_all()


def forget(kind, ident):
    with _lock:
        _jobs.pop((kind, ident), None)


def status(kind, ident):
    """Where a song stands, for the page that is waiting on it. None when it is not in line."""
    key = (kind, ident)
    now = time.time()
    with _lock:
        fail = _failed.get(key)
        if fail and now - fail[0] < FAILED_FOR:
            return {"status": "failed", "error": fail[1]}
        job = _jobs.get(key)
        if not job:
            return None
        job["seen"] = now
        taken = job["taken"] if job["taken"] and now - job["taken"] < RETAKE_AFTER else None
        ahead = 0
        if not taken:
            mine = (_rank(job, now), job["asked"])
            ahead = sum(1 for k, j in _jobs.items() if k != key and
                        ((j["taken"] and now - j["taken"] < RETAKE_AFTER) or (_rank(j, now), j["asked"]) < mine))
        return {
            "status": "queued",
            "urgent": job["urgent"],
            "helper": "online" if _online(now) else "offline",
            "waiting": round(now - job["asked"]),
            "working": round(now - taken) if taken else None,
            "ahead": ahead,
            "typical": round(_typical[kind]),
        }


def overview():
    now = time.time()
    with _lock:
        return {
            "boot": BOOT,
            "helper": "online" if _online(now) else "offline",
            "helper_seen": round(now - _seen) if _seen else None,
            "waiting": [{"kind": k, "id": i, "urgent": j["urgent"], "for": round(now - j["asked"]),
                         "taken": bool(j["taken"])} for (k, i), j in _jobs.items()],
            "failed": [{"kind": k, "id": i, "error": e} for (k, i), (_, e) in _failed.items()],
            "typical": {k: round(v) for k, v in _typical.items()},
        }
