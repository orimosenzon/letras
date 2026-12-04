# Copyright (C) 2026 Ori Mosenzon and Claude (Anthropic AI)
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
# See the LICENSE file for details.

"""Tin whistle tabs from a song's audio.

The pipeline: audio -> pitch of the lead voice every 10 ms (RMVPE, a network trained to
follow a singer inside a full mix) -> notes (tuning, smoothing, splitting at syllables)
-> the transposition that sits best on a D whistle. Fingerings themselves are drawn in the
browser from the notes, so the listener can still shift the key there.

Needs numpy, onnxruntime and ffmpeg. The model (360 MB) is downloaded once into
LETRAS_MODELS (default ~/.cache/letras).
"""

import os
import subprocess
import sys
import tempfile
import urllib.request

import numpy as np

SR, NFFT, HOP, NMEL = 16000, 1024, 160, 128
FRAME = HOP / SR  # 10 ms
MODEL_URL = "https://huggingface.co/lj1995/VoiceConversionWebUI/resolve/main/rmvpe.onnx"
MODEL_BYTES = 361688443
MODELS_DIR = os.environ.get("LETRAS_MODELS") or os.path.expanduser("~/.cache/letras")
TABS_VERSION = 1


# ---------- audio -> pitch track ----------

def model_path():
    path = os.path.join(MODELS_DIR, "rmvpe.onnx")
    if os.path.exists(path) and os.path.getsize(path) == MODEL_BYTES:
        return path
    os.makedirs(MODELS_DIR, exist_ok=True)
    tmp = path + ".part"
    urllib.request.urlretrieve(MODEL_URL, tmp)
    if os.path.getsize(tmp) != MODEL_BYTES:
        os.remove(tmp)
        raise RuntimeError("pitch model download was cut short")
    os.replace(tmp, path)
    return path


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


def _mel_basis():
    def hz2mel(f):
        return 2595 * np.log10(1 + f / 700)

    def mel2hz(m):
        return 700 * (10 ** (m / 2595) - 1)

    pts = mel2hz(np.linspace(hz2mel(30), hz2mel(8000), NMEL + 2))
    freqs = np.linspace(0, SR / 2, NFFT // 2 + 1)
    fb = np.zeros((NMEL, len(freqs)), np.float32)
    for i in range(NMEL):
        lo, c, hi = pts[i:i + 3]
        fb[i] = np.maximum(0, np.minimum((freqs - lo) / (c - lo), (hi - freqs) / (hi - c))) * 2 / (hi - lo)
    return fb


def _logmel(y):
    """Log-mel frames for the pitch model, and the mix's pitch-class profile (12 numbers)."""
    y = np.pad(y, NFFT // 2, mode="reflect")
    n = 1 + (len(y) - NFFT) // HOP
    win = np.hanning(NFFT + 1)[:-1].astype(np.float32)
    fb = _mel_basis()
    out = np.empty((NMEL, n), np.float32)
    freqs = np.arange(NFFT // 2 + 1) * SR / NFFT
    band = (freqs >= 190) & (freqs <= 2100)
    pcs = np.round(69 + 12 * np.log2(freqs[band] / 440)).astype(int) % 12
    chroma = np.zeros(12)
    step = 2000
    for s in range(0, n, step):
        idx = np.arange(NFFT)[None, :] + HOP * np.arange(s, min(n, s + step))[:, None]
        mag = np.abs(np.fft.rfft(y[idx] * win, axis=1)).astype(np.float32)
        out[:, s:s + step] = np.log(np.maximum(fb @ mag.T, 1e-5))
        part = mag[::4, band]
        # only spectral peaks count, so a note does not leak into its neighbours
        peak = (part[:, 1:-1] > part[:, :-2]) & (part[:, 1:-1] >= part[:, 2:])
        chroma += np.bincount(np.broadcast_to(pcs[1:-1], peak.shape)[peak],
                              weights=part[:, 1:-1][peak], minlength=12)
    return out, chroma / max(chroma.sum(), 1e-9)


def _salience(mel):
    import onnxruntime as ort
    so = ort.SessionOptions()
    so.intra_op_num_threads = int(os.environ.get("LETRAS_THREADS", "4"))
    sess = ort.InferenceSession(model_path(), so, providers=["CPUExecutionProvider"])
    total = mel.shape[1]
    chunk, overlap = 3200, 320
    sal = np.zeros((total, 360), np.float32)
    s = 0
    while s < total:
        e = min(total, s + chunk)
        seg = mel[:, s:e]
        seg = np.pad(seg, ((0, 0), (0, (-seg.shape[1]) % 32)))
        out = sess.run(None, {"input": seg[None]})[0][0][:e - s]
        a = 0 if s == 0 else overlap // 2
        sal[s + a:e] = out[a:]
        if e == total:
            break
        s = e - overlap
    return sal


def pitch_track(y, threshold=0.03):
    """(midi, confidence, chroma): midi per 10 ms frame, NaN where nobody is singing."""
    mel, chroma = _logmel(y)
    sal = _salience(mel)
    cents_map = 20 * np.arange(360) + 1997.3794084376191
    peak = sal.argmax(1)
    conf = sal.max(1)
    # weighted mean of the 9 bins around the peak
    offs = np.arange(-4, 5)
    idx = np.clip(peak[:, None] + offs[None, :], 0, 359)
    w = np.take_along_axis(sal, idx, 1)
    cents = (w * cents_map[idx]).sum(1) / np.maximum(w.sum(1), 1e-9)
    midi = 69 + (cents - 1200 * np.log2(440 / 10)) / 100
    midi[conf < threshold] = np.nan
    return midi, conf, chroma


# ---------- pitch track -> notes ----------

MAJOR = np.array([1, 0, 1, 0, 1, 1, 0, 1, 0, 1, 0, 1], bool)


def _steady(midi):
    """Frames where the voice is holding a pitch, not sliding between two."""
    ok = ~np.isnan(midi)
    d = np.full(len(midi), np.inf)
    d[2:-2] = np.abs(midi[4:] - midi[:-4])
    return ok & (d < 0.25)


def _tuning(midi):
    """How far the recording sits from A=440, in semitones (-0.5..0.5)."""
    v = midi[_steady(midi)]
    if len(v) < 50:
        return 0.0
    ang = 2 * np.pi * (v - np.round(v))
    return float(np.arctan2(np.sin(ang).mean(), np.cos(ang).mean()) / (2 * np.pi))


def _scale(m, chroma=None):
    """The seven pitch classes the song lives in, as a 12-long mask.

    The band is in tune even when the singer is not, so the mix's profile votes together
    with where the melody dwells.
    """
    v = m[_steady(m)]
    if len(v) < 50:
        return np.ones(12, bool)
    hist = np.bincount(np.round(v).astype(int) % 12, minlength=12).astype(float)
    hist /= hist.sum()
    scores = np.array([hist[np.roll(MAJOR, k)].sum() for k in range(12)])
    if chroma is not None:
        scores = scores + np.array([chroma[np.roll(MAJOR, k)].sum() for k in range(12)])
    return np.roll(MAJOR, int(np.argmax(scores)))


def _viterbi(x, switch, scale, off_scale):
    """Best staircase of whole semitones through a run of pitch values."""
    lo, hi = int(np.floor(x.min())) - 1, int(np.ceil(x.max())) + 1
    states = np.arange(lo, hi + 1)
    emit = np.minimum((x[:, None] - states[None, :]) ** 2, 4.0)
    emit += np.where(scale[states % 12], 0.0, off_scale)[None, :]
    n, k = emit.shape
    cost = emit[0].copy()
    back = np.zeros((n, k), np.int32)
    for i in range(1, n):
        best = int(cost.argmin())
        jump = cost[best] + switch
        stay = cost <= jump
        back[i] = np.where(stay, np.arange(k), best)
        cost = np.where(stay, cost, jump) + emit[i]
    path = np.empty(n, np.int32)
    path[-1] = int(cost.argmin())
    for i in range(n - 1, 0, -1):
        path[i - 1] = back[i, path[i]]
    return states[path]


def _syllable_cuts(conf, i, j):
    """Frames inside a voiced run where the voice's confidence dips: a new syllable."""
    d = j - i
    if d < 16:
        return []
    cs = np.convolve(conf[i:j], np.ones(3) / 3, mode="same")
    cuts = []
    for t in range(5, d - 5):
        if cs[t] > cs[max(0, t - 5):t + 6].min():
            continue
        before, after = cs[max(0, t - 15):t].max(), cs[t + 1:t + 16].max()
        if cs[t] < 0.5 * min(before, after) and (not cuts or t - cuts[-1] >= 8):
            cuts.append(t)
    return cuts


def track_to_notes(midi, conf, chroma=None, min_note=0.09, fill_gap=0.05, switch=6.0, off_scale=0.5):
    """Notes as [start_sec, duration_sec, midi] plus the tuning offset that was removed."""
    tune = _tuning(midi)
    m = midi - tune
    voiced = ~np.isnan(m)
    n = len(m)
    scale = _scale(m, chroma)

    # bridge very short silences inside a note (a consonant, a dropout)
    gap = int(round(fill_gap / FRAME))
    i = 0
    while i < n:
        if not voiced[i]:
            j = i
            while j < n and not voiced[j]:
                j += 1
            if 0 < i and j < n and j - i <= gap and abs(m[i - 1] - m[j]) < 0.7:
                m[i:j] = np.linspace(m[i - 1], m[j], j - i + 2)[1:-1]
                voiced[i:j] = True
            i = j
        else:
            i += 1

    min_frames = int(round(min_note / FRAME))
    notes = []
    i = 0
    while i < n:
        if not voiced[i]:
            i += 1
            continue
        j = i
        while j < n and voiced[j]:
            j += 1
        edges = [i] + [i + t for t in _syllable_cuts(conf, i, j)] + [j]
        run = []
        for a, b in zip(edges, edges[1:]):
            if b - a < 3:
                continue
            path = _viterbi(m[a:b], switch, scale, off_scale)
            piece = []
            s = 0
            for t in range(1, len(path) + 1):
                if t == len(path) or path[t] != path[s]:
                    piece.append([a + s, t - s, int(path[s])])
                    s = t
            run.append(_absorb_short(piece, min_frames))
        for piece in run:
            notes.extend(x for x in piece if x[1] >= min_frames * 0.7)
        i = j

    # what the model only half believed (a piano under no singer), and stray blips, go
    notes = [x for x in notes if conf[x[0]:x[0] + x[1]].mean() >= 0.3]
    near = int(round(0.4 / FRAME))
    kept = []
    for k, (s, d, p) in enumerate(notes):
        lonely = ((k == 0 or s - (notes[k - 1][0] + notes[k - 1][1]) > near)
                  and (k + 1 == len(notes) or notes[k + 1][0] - (s + d) > near))
        if not (lonely and d < 2 * min_frames):
            kept.append([s, d, p])
    notes = kept
    return [[round(s * FRAME, 2), round(d * FRAME, 2), p] for s, d, p in notes], tune, scale


def _absorb_short(notes, min_frames):
    """Scoops, slides and blips shorter than a playable note melt into a neighbour."""
    notes = [list(x) for x in notes]
    while len(notes) > 1:
        i = min(range(len(notes)), key=lambda k: notes[k][1])
        s, d, p = notes[i]
        if d >= min_frames:
            break
        prev = notes[i - 1] if i > 0 else None
        nxt = notes[i + 1] if i + 1 < len(notes) else None
        # a scoop into a note belongs to that note; otherwise the nearer pitch wins
        if nxt is not None and (prev is None or abs(nxt[2] - p) <= abs(prev[2] - p)):
            nxt[0], nxt[1] = s, nxt[1] + d
        else:
            prev[1] += d
        notes.pop(i)
    merged = []
    for x in notes:
        if merged and merged[-1][2] == x[2]:
            merged[-1][1] += x[1]
        else:
            merged.append(x)
    return merged


# ---------- notes -> whistle ----------

WHISTLE_LOW = 74          # D5, all six holes covered
WHISTLE_HIGH = 74 + 21    # B6; above that the tone gets shrill
EASY = {0, 2, 4, 5, 7, 9, 11}   # the whistle's own scale, relative to its bottom note
CROSS = {10}                    # C natural on a D whistle: one cross-fingering


def fit_whistle(notes, low=WHISTLE_LOW):
    """Semitones to shift the melody so it sits best on a whistle whose bottom note is `low`.

    Returns {shift, in_scale, in_range}; shift 0 mod 12 means you can play along with the
    recording on that whistle.
    """
    if not notes:
        return {"shift": 0, "in_scale": 1.0, "in_range": 1.0}
    pitches = np.array([p for _, _, p in notes])
    weights = np.array([min(d, 1.0) for _, d, _ in notes])
    total = weights.sum()
    best = None
    center = (low + low + 21) / 2
    base = int(round((center - np.average(pitches, weights=weights))))
    for shift in range(base - 9, base + 10):
        q = pitches + shift
        rel = (q - low) % 12
        out = (q < low) | (q > low + 21)
        hard = ~np.isin(rel, list(EASY | CROSS)) & ~out
        cross = np.isin(rel, list(CROSS)) & ~out
        top = (q > low + 19) & ~out
        cost = (weights * (out * 6.0 + hard * 2.0 + cross * 0.15 + top * 0.3)).sum() / total
        cost += 0.02 * abs(shift - base) / 12          # stay near the middle of the range
        if shift % 12:
            cost += 0.06                                # mild pull towards the original key
        fit = {"shift": int(shift), "cost": float(cost),
               "in_scale": float((weights * ~(hard | out)).sum() / total),
               "in_range": float((weights * ~out).sum() / total)}
        if best is None or cost < best["cost"]:
            best = fit
    best.pop("cost")
    best["in_scale"] = round(best["in_scale"], 3)
    best["in_range"] = round(best["in_range"], 3)
    return best


def tabs_from_audio(path):
    y = load_audio(path)
    midi, conf, chroma = pitch_track(y)
    notes, tune, scale = track_to_notes(midi, conf, chroma)
    return {"version": TABS_VERSION, "engine": "rmvpe", "tuning": round(tune, 3),
            "scale": [int(k) for k in np.flatnonzero(scale)],
            "duration": round(len(y) / SR, 1), "notes": notes, "fit": fit_whistle(notes)}


def tabs_from_url(url):
    with tempfile.TemporaryDirectory() as folder:
        return tabs_from_audio(download_audio(url, folder))


NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]


def note_name(p):
    return f"{NAMES[p % 12]}{p // 12 - 1}"


if __name__ == "__main__":
    src = sys.argv[1]
    tabs = tabs_from_url(src) if src.startswith("http") else tabs_from_audio(src)
    print(f"{len(tabs['notes'])} notes, tuning {tabs['tuning']:+.2f}, fit {tabs['fit']}, "
          f"scale {' '.join(NAMES[k] for k in tabs['scale'])}")
    t0 = float(sys.argv[2]) if len(sys.argv) > 2 else 0
    for s, d, p in tabs["notes"]:
        if t0 <= s < t0 + 30:
            print(f"{s:7.2f} {d:5.2f} {note_name(p)}")
