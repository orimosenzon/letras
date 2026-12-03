#!/usr/bin/env python3
# Copyright (C) 2026 Ori Mosenzon and Claude (Anthropic AI)
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
# See the LICENSE file for details.
"""The helper machine for chords and whistle tabs.

YouTube will not let the Railway server download songs ("Sign in to confirm you're not a
bot"), and the server has no melody model anyway. So the site keeps a list of the songs people
asked for (/api/listen/wanted), and this script, run from cron on a computer YouTube does let
in, works them out, commits them to chords/ and tabs/ and pushes. Railway redeploys on the
push and serves them, and the page that was waiting picks them up by itself.

    python3 tools/listen_worker.py            # one round
    python3 tools/listen_worker.py --dry-run  # only show what is waiting
    python3 tools/listen_worker.py --no-push  # work out and commit, do not push

It pushes only when every local commit not yet on origin is one of its own, so it never
publishes work in progress. A song that fails is skipped for a day (tools/.worker_failed.json).
"""

import fcntl
import json
import os
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
SITE = os.environ.get("LETRAS_SITE", "https://fun-production-d221.up.railway.app")
FAILED = os.path.join(HERE, ".worker_failed.json")
TAG = "אקורדים וטאבים מהעוזר:"     # every commit this script makes starts with it
RETRY_AFTER = 24 * 3600


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


def git(*args, check=True):
    return subprocess.run(["git", *args], cwd=REPO, check=check, capture_output=True, text=True)


def wanted():
    with urllib.request.urlopen(SITE + "/api/listen/wanted", timeout=30) as r:
        return json.load(r)


def only_my_commits_ahead():
    out = git("log", "--format=%s", "origin/master..HEAD").stdout.splitlines()
    return all(line.startswith(TAG) for line in out)


def main():
    dry = "--dry-run" in sys.argv
    push = "--no-push" not in sys.argv
    lock = open(os.path.join(HERE, ".worker.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return      # the previous round is still listening

    todo = wanted()
    if not any(todo.values()):
        return
    log("waiting:", todo)
    if dry:
        return

    sys.path.insert(0, REPO)
    os.chdir(REPO)
    from app import LISTENERS, listen_and_save

    failed = json.load(open(FAILED)) if os.path.exists(FAILED) else {}
    now = time.time()
    made, names = [], []
    for kind, ids in todo.items():
        if kind not in LISTENERS:
            continue
        for vid in ids:
            key = f"{kind}/{vid}"
            path = os.path.join(LISTENERS[kind]["dir"], f"{vid}.json")
            if os.path.exists(path):
                made.append(path)   # done before but not deployed yet
                continue
            if now - failed.get(key, 0) < RETRY_AFTER:
                continue
            t0 = time.time()
            try:
                made.append(listen_and_save(kind, vid))
                names.append(key)
                log(f"{key}: done in {time.time() - t0:.0f}s")
            except Exception as e:
                failed[key] = now
                log(f"{key}: failed: {str(e)[:200]}")
    with open(FAILED, "w") as f:
        json.dump({k: t for k, t in failed.items() if now - t < RETRY_AFTER}, f)

    new = [p for p in made if git("status", "--porcelain", "--", p).stdout.strip()]
    if new:
        git("add", "--", *new)
        msg = f"{TAG} {', '.join(names) or str(len(new)) + ' songs'}"
        git("commit", "-m", msg, "--", *new)
        log("committed", len(new), "files")
    if not push:
        return
    git("fetch", "-q", "origin")
    if not git("log", "--oneline", "origin/master..HEAD").stdout.strip():
        return
    if not only_my_commits_ahead():
        log("not pushing: there are local commits that are not mine")
        return
    if git("rev-list", "--count", "HEAD..origin/master").stdout.strip() != "0":
        r = git("rebase", "origin/master", check=False)
        if r.returncode:
            git("rebase", "--abort", check=False)
            log("not pushing: rebase failed (uncommitted changes?)", r.stderr[:200])
            return
    r = git("push", "-q", "origin", "HEAD:master", check=False)
    log("pushed" if r.returncode == 0 else "push failed: " + r.stderr[:200])


if __name__ == "__main__":
    main()
