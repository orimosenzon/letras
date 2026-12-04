# Copyright (C) 2026 Ori Mosenzon and Claude (Anthropic AI)
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
# See the LICENSE file for details.

"""Guitar chords from a song's audio.

The pipeline: audio -> how loud each semitone is, 20 times a second (a long-window spectrum
folded onto the piano keys, after measuring how far the recording sits from A=440) -> the
beat (onsets, tempo, dynamic programming) -> one pitch-class profile per half beat, for the
band and for the bass -> the likeliest chord sequence (major, minor, 7, m7; Viterbi, with a
second pass that knows the song's key) -> the capo position that leaves the easiest shapes.

Chord shapes are drawn in the browser, so moving the capo there is instant.

Needs numpy and ffmpeg only: no model, a few seconds per song.
"""

import os
import subprocess
import sys
import tempfile

import numpy as np

SR = 22050
NFFT, HOP = 8192, 1024          # 370 ms window: semitones stay apart down to the bass
LOW, HIGH = 33, 96              # A1 .. C7
CHORDS_VERSION = 2

NAMES = ["C", "C#", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B"]
QUALITIES = ["", "m", "7", "m7"]
TONES = {"": (0, 4, 7), "m": (0, 3, 7), "7": (0, 4, 7, 10), "m7": (0, 3, 7, 10)}


def load_audio(path):
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", path, "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"],
        capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.float32)


def download_audio(url, folder):
    """Fetch a video's audio track with yt-dlp; returns the file path.

    Songs only: a live stream or an hours-long mix is refused before anything is downloaded.
    """
    import yt_dlp
    opts = {"format": "bestaudio[abr<=140]/bestaudio/best", "quiet": True, "no_warnings": True, "noprogress": True,
            "outtmpl": os.path.join(folder, "audio.%(ext)s"), "noplaylist": True,
            "match_filter": yt_dlp.utils.match_filter_func("duration < 1200 & !is_live")}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        path = ydl.prepare_filename(info) if info else None
    if not path or not os.path.exists(path):
        raise RuntimeError("too long to be a song (over 20 minutes), or a live stream")
    return path


# ---------- audio -> semitone loudness ----------

def _frames(y, nfft, hop, step=400):
    """Magnitude spectra, a block of frames at a time."""
    y = np.pad(y, nfft // 2, mode="reflect")
    n = 1 + (len(y) - nfft) // hop
    win = np.hanning(nfft + 1)[:-1].astype(np.float32)
    for s in range(0, n, step):
        idx = np.arange(nfft)[None, :] + hop * np.arange(s, min(n, s + step))[:, None]
        yield np.abs(np.fft.rfft(y[idx] * win, axis=1)).astype(np.float32)


def _tuning(y):
    """How far the recording sits from A=440, in semitones (-0.5..0.5)."""
    freqs = np.arange(NFFT // 2 + 1) * SR / NFFT
    band = (freqs >= 150) & (freqs <= 2000)
    f = freqs[band]
    re = im = 0.0
    for mag in _frames(y, NFFT, HOP * 8, step=200):
        m = mag[:, band]
        peak = np.zeros(m.shape, bool)
        peak[:, 1:-1] = (m[:, 1:-1] > m[:, :-2]) & (m[:, 1:-1] >= m[:, 2:])
        peak &= m > 0.1 * m.max(axis=1, keepdims=True)
        r, c = np.nonzero(peak)
        c = np.clip(c, 1, m.shape[1] - 2)
        # parabola through the peak and its two neighbours: the true frequency between bins
        a, b, d = np.log(m[r, c - 1] + 1e-9), np.log(m[r, c] + 1e-9), np.log(m[r, c + 1] + 1e-9)
        off = 0.5 * (a - d) / (a - 2 * b + d - 1e-12)
        midi = 69 + 12 * np.log2((f[c] + off * SR / NFFT) / 440)
        ang = 2 * np.pi * (midi - np.round(midi))
        re += (m[r, c] * np.cos(ang)).sum()
        im += (m[r, c] * np.sin(ang)).sum()
    return float(np.arctan2(im, re) / (2 * np.pi))


def semitones(y, tune):
    """Loudness of each semitone LOW..HIGH per frame (frames x notes)."""
    freqs = np.arange(1, NFFT // 2 + 1) * SR / NFFT
    midi = 69 + 12 * np.log2(freqs / 440) - tune
    notes = np.arange(LOW, HIGH + 1)
    w = np.exp(-0.5 * ((midi[None, :] - notes[:, None]) / 0.3) ** 2).astype(np.float32)
    w[w < 0.01] = 0
    return np.concatenate([mag[:, 1:] @ w.T for mag in _frames(y, NFFT, HOP)])


# ---------- the beat ----------

BEAT_HOP = 512
BEAT_FPS = SR / BEAT_HOP


def _onsets(y):
    """How much new sound starts in each 23 ms frame."""
    env = []
    prev = None
    for mag in _frames(y, 1024, BEAT_HOP, step=2000):
        lg = np.log1p(20 * mag)
        full = lg if prev is None else np.vstack([prev, lg])
        d = np.maximum(full[1:] - full[:-1], 0).sum(axis=1)
        env.append(d if prev is not None else np.concatenate([[0], d]))
        prev = lg[-1:]
    env = np.concatenate(env)
    k = int(BEAT_FPS)                       # take away the slow swell, keep the hits
    local = np.convolve(env, np.ones(k) / k, mode="same")
    env = np.maximum(env - local, 0)
    return env / (env.std() + 1e-9)


def beats(y):
    """Beat times in seconds, and the tempo in beats per minute."""
    env = _onsets(y)
    n = len(env)
    lags = np.arange(int(BEAT_FPS * 60 / 200), int(BEAT_FPS * 60 / 50))
    ac = np.array([np.dot(env[:-lag], env[lag:]) for lag in lags])
    bpm = 60 * BEAT_FPS / lags
    prior = np.exp(-0.5 * (np.log2(bpm / 105) / 0.9) ** 2)   # people tap near 105
    period = int(lags[np.argmax(ac * prior)])

    # each frame's best score as a beat, given the best beat about one period before it
    score = env.copy()
    back = np.full(n, -1)
    lo, hi = int(round(period / 2)), int(round(period * 2))
    gaps = np.arange(lo, hi + 1)
    penalty = -100 * np.log(gaps / period) ** 2
    for t in range(lo, n):
        cand = t - gaps
        ok = cand >= 0
        s = score[cand[ok]] + penalty[ok]
        j = int(np.argmax(s))
        if s[j] > 0:
            score[t] += s[j]
            back[t] = cand[ok][j]
    t = int(np.argmax(score[-2 * period:])) + n - 2 * period
    out = []
    while t >= 0:
        out.append(t)
        t = back[t]
    times = np.array(out[::-1]) / BEAT_FPS
    return times, 60 * BEAT_FPS / period


# ---------- semitones -> chords ----------

def _chord_table():
    """Every chord we can name, with what it should look like in the band and in the bass."""
    labels, treble, bass = [], [], []
    partials = [(0, 1.0), (0, 0.6), (7, 0.36), (0, 0.22), (4, 0.13)]   # a note rings its overtones
    for q in QUALITIES:
        for root in range(12):
            t = np.zeros(12)
            for k, tone in enumerate(TONES[q]):
                weight = 0.7 if k == 3 else 1.0          # the seventh is the quiet one
                for step, amp in partials:
                    t[(root + tone + step) % 12] += weight * amp
            b = np.zeros(12)
            b[root] = 1.0
            b[(root + 7) % 12] = 0.35
            b[(root + TONES[q][1]) % 12] = 0.25
            labels.append((root, q))
            treble.append(t)
            bass.append(b)
    return labels, np.array(treble), np.array(bass)


def _unit(x):
    x = x - x.mean(axis=-1, keepdims=True)
    return x / (np.linalg.norm(x, axis=-1, keepdims=True) + 1e-9)


def _profiles(sem, edges):
    """One band profile and one bass profile (12 pitch classes each) per time slice."""
    notes = np.arange(LOW, HIGH + 1)
    w_treble = np.exp(-0.5 * ((notes - 62) / 11.0) ** 2)
    w_bass = np.exp(-0.5 * ((notes - 43) / 6.0) ** 2) * (notes <= 57)
    fold = np.zeros((12, len(notes)))
    fold[notes % 12, np.arange(len(notes))] = 1
    frames = np.round(edges * SR / HOP).astype(int)
    treble, bass, level = [], [], []
    for a, b in zip(frames[:-1], frames[1:]):
        b = max(b, a + 1)
        seg = sem[a:b]
        # the median over the slice keeps what rings and drops drum hits and passing notes
        v = np.log1p(5 * np.median(seg, axis=0)) if len(seg) else np.zeros(len(notes))
        treble.append(fold @ (v * w_treble))
        bass.append(fold @ (v * w_bass))
        level.append(v.mean())
    return np.array(treble), np.array(bass), np.array(level)


def _viterbi(logp, switch):
    """Best path through slices x states; `switch` is the price matrix of moving between states."""
    n, k = logp.shape
    cost = logp[0].copy()
    back = np.zeros((n, k), np.int32)
    for i in range(1, n):
        m = cost[:, None] - switch            # from (rows) -> to (columns)
        back[i] = m.argmax(axis=0)
        cost = m.max(axis=0) + logp[i]
    path = np.empty(n, np.int32)
    path[-1] = int(cost.argmax())
    for i in range(n - 1, 0, -1):
        path[i - 1] = back[i, path[i]]
    return path


# How much a chord belongs in a major key, by the semitones from the key's tonic to its root.
# (I, ii, iii, IV, V, vi, plus the visitors every songbook is full of.)
DIATONIC = {(0, ""): 1.0, (2, "m"): 0.9, (4, "m"): 0.8, (5, ""): 1.0, (7, ""): 1.0, (9, "m"): 1.0,
            (7, "7"): 0.9, (4, ""): 0.6, (4, "7"): 0.7, (2, ""): 0.4, (2, "7"): 0.5,
            (9, ""): 0.3, (9, "7"): 0.5, (10, ""): 0.5, (5, "m"): 0.4, (11, "7"): 0.4,
            (2, "m7"): 0.8, (4, "m7"): 0.7, (9, "m7"): 0.8, (0, "7"): 0.4}


def _key(labels, path, weights):
    """(tonic, 'major'|'minor') from how long each chord is held."""
    held = np.zeros(len(labels))
    np.add.at(held, path, weights)
    best, best_score = 0, -1.0
    for tonic in range(12):
        s = sum(held[i] * DIATONIC.get(((root - tonic) % 12, q), 0.0)
                for i, (root, q) in enumerate(labels))
        if s > best_score:
            best, best_score = tonic, s
    major = sum(held[i] for i, (root, q) in enumerate(labels) if root == best and q in ("", "7"))
    minor = sum(held[i] for i, (root, q) in enumerate(labels)
                if root == (best + 9) % 12 and q in ("m", "m7"))
    return (best, "major") if major >= minor else ((best + 9) % 12, "minor")


def recognise(sem, beat_times, duration, sharp=9.0, change=2.2, bass_weight=0.5,
              seventh=0.35, key_pull=0.6, fast=0.52, blip=0.75):
    """Chords as [start, duration, root, quality index], and the key."""
    b = beat_times
    if len(b) < 8:
        b = np.arange(0, duration, 0.5)
    period = float(np.median(np.diff(b)))
    if period >= fast:
        # half beats: a chord may change between two taps, and the tracker may be tapping offbeat
        half = np.sort(np.concatenate([b, (b[:-1] + b[1:]) / 2]))
    else:
        # a quick tap is often the tracker counting a slow song twice over: its taps are
        # already as fine as chords ever change
        half = b
        period *= 2
    edges = np.concatenate([[0.0], half[half > 0.05], [duration]])
    edges = edges[np.concatenate([[True], np.diff(edges) > 0.05])]
    treble, bass, level = _profiles(sem, edges)
    labels, t_tab, b_tab = _chord_table()

    fit = _unit(treble) @ _unit(t_tab).T + bass_weight * (_unit(bass) @ _unit(b_tab).T)
    # a four-note chord fits almost anything a little: it has to earn its seventh
    plain = np.array([q in ("", "m") for _, q in labels])
    logp = sharp * fit - np.where(plain, 0.0, seventh)[None, :]
    # silence and bare drums: no chord
    quiet = level < 0.12 * np.percentile(level, 90)
    logp = np.hstack([logp, np.where(quiet, 50.0, sharp * 0.25)[:, None]])

    k = len(labels) + 1
    switch = np.full((k, k), change)
    np.fill_diagonal(switch, 0.0)
    for i, (r1, q1) in enumerate(labels):       # C -> C7 is the same hand, nearly free
        for j, (r2, q2) in enumerate(labels):
            if i != j and r1 == r2 and q1.rstrip("7") == q2.rstrip("7"):
                switch[i, j] = change * 0.5
    path = _viterbi(logp, switch)

    weights = np.diff(edges)
    named = path < len(labels)
    tonic, mode = _key(labels, path[named], weights[named]) if named.any() else (0, "major")
    major_tonic = tonic if mode == "major" else (tonic + 3) % 12
    pull = np.array([DIATONIC.get(((root - major_tonic) % 12, q), 0.0) for root, q in labels])
    logp[:, :-1] += key_pull * pull[None, :]
    path = _viterbi(logp, switch)

    chords = []
    for i, state in enumerate(path):
        start, end = float(edges[i]), float(edges[i + 1])
        if chords and chords[-1][3] == state:
            chords[-1][1] = end
        else:
            chords.append([start, end, None, int(state)])
    # a chord held for a blink is a passing note, not something to grab: the one before it rings on
    kept = []
    for c in chords:
        if kept and c[1] - c[0] < max(0.3, blip * period) - 0.02 and kept[-1][3] != len(labels):
            kept[-1][1] = c[1]
        elif kept and kept[-1][3] == c[3]:
            kept[-1][1] = c[1]
        else:
            kept.append(c)
    out = []
    for start, end, _, state in kept:
        if state == len(labels):
            continue
        root, q = labels[state]
        out.append([round(start, 2), round(end - start, 2), int(root), QUALITIES.index(q)])
    return out, tonic, mode


# ---------- chords -> the guitar ----------

# How awkward each shape is with no capo: open chords are free, barre chords cost.
EASE = {"": {0: 0, 2: 0, 4: 0, 7: 0, 9: 0, 5: 1.0, 11: 1.6, 10: 1.6},
        "m": {9: 0, 4: 0, 2: 0, 11: 1.0, 6: 1.2},
        "7": {0: 0.2, 2: 0, 4: 0, 7: 0, 9: 0, 11: 0.2},
        "m7": {9: 0, 4: 0, 2: 0.2, 11: 1.0}}
BARRE = 2.0


def fit_capo(chords):
    """The fret to put a capo on so the song falls on the easiest shapes (0 = no capo)."""
    if not chords:
        return {"capo": 0, "easy": 1.0}
    total = sum(d for _, d, _, _ in chords)
    best = None
    for capo in range(0, 8):
        cost = easy = 0.0
        for _, d, root, qi in chords:
            c = EASE[QUALITIES[qi]].get((root - capo) % 12, BARRE)
            cost += d * c
            easy += d * (c < 1.5)
        cost = cost / total + 0.12 * capo + (0.1 if capo else 0)   # no capo wins a near tie
        if best is None or cost < best[0]:
            best = (cost, capo, easy / total)
    return {"capo": best[1], "easy": round(best[2], 3)}


def chord_name(root, qi):
    return NAMES[root % 12] + QUALITIES[qi]


def chords_from_audio(path, band=None):
    """`band` is the same recording without the singer and the drums, when somebody has
    taken it apart (tools/separate.py): the harmony is read off it, undisturbed by the
    melody. The beat is still taken from the full recording, drums and all."""
    y = load_audio(path)
    duration = len(y) / SR
    beat_times, bpm = beats(y)
    if band:
        y = load_audio(band)
    tune = _tuning(y)
    sem = semitones(y, tune)
    chords, tonic, mode = recognise(sem, beat_times, duration)
    return {"version": CHORDS_VERSION, "engine": "chroma+stems" if band else "chroma", "tuning": round(tune, 3),
            "duration": round(duration, 1), "bpm": round(float(bpm), 1),
            "key": [int(tonic), mode], "chords": chords, "fit": fit_capo(chords)}


def chords_from_url(url):
    with tempfile.TemporaryDirectory() as folder:
        return chords_from_audio(download_audio(url, folder))


if __name__ == "__main__":
    src = sys.argv[1]
    res = chords_from_url(src) if src.startswith("http") else chords_from_audio(src)
    print(f"{len(res['chords'])} chords, key {NAMES[res['key'][0]]} {res['key'][1]}, "
          f"{res['bpm']} bpm, tuning {res['tuning']:+.2f}, fit {res['fit']}")
    t0 = float(sys.argv[2]) if len(sys.argv) > 2 else 0
    span = float(sys.argv[3]) if len(sys.argv) > 3 else 60
    for s, d, root, qi in res["chords"]:
        if t0 <= s < t0 + span:
            print(f"{s:7.2f} {d:5.2f} {chord_name(root, qi)}")
