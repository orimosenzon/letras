# Copyright (C) 2026 Ori Mosenzon and Claude (Anthropic AI)
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
# See the LICENSE file for details.
"""Take a recording apart: the singing on one side, the band on the other.

    separate.py <audio file> <folder>   →   <folder>/vocals.flac, <folder>/band.flac

A speech model hears the words far better without the band over them, and chords are
plainer to read without the singer. Runs Demucs (htdemucs), which needs PyTorch, so it
lives in an environment of its own (see tools/helper.py) and is called as a program.

Without a graphics card this takes longer than the song itself, so it is refused (exit
status 3) and the caller listens to the whole recording instead; --cpu does it anyway.
"""

import os
import subprocess
import sys

import numpy as np
import soundfile
import torch
from demucs.apply import apply_model
from demucs.pretrained import get_model

RATE = 44100


def separate(src, folder, device=None):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", src, "-f", "f32le", "-ac", "2", "-ar", str(RATE), "-"],
                         capture_output=True, check=True).stdout
    wav = torch.from_numpy(np.frombuffer(raw, np.float32).reshape(-1, 2).T.copy())
    model = get_model("htdemucs")
    model.eval()
    ref = wav.mean(0)
    mean, std = ref.mean(), ref.std() + 1e-8
    device = device or ("cuda" if torch.cuda.is_available() else "cpu")
    with torch.no_grad():
        out = apply_model(model, ((wav - mean) / std)[None], device=device, split=True, overlap=0.25,
                          shifts=0, progress=False)[0]
    out = (out * std + mean).cpu()
    part = lambda *names: sum(out[model.sources.index(n)] for n in names).mean(0).numpy()
    os.makedirs(folder, exist_ok=True)
    for name, sound in (("vocals", part("vocals")), ("band", part("bass", "other"))):
        tmp = os.path.join(folder, f".{name}.flac")
        soundfile.write(tmp, sound, RATE, format="FLAC", subtype="PCM_16")
        os.replace(tmp, os.path.join(folder, f"{name}.flac"))


NO_CARD = 3

if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if a != "--cpu"]
    if not torch.cuda.is_available() and "--cpu" not in sys.argv:
        print("no graphics card to work on", file=sys.stderr)
        sys.exit(NO_CARD)
    try:
        separate(args[0], args[1])
    except torch.OutOfMemoryError:
        sys.exit("the graphics card is busy")
