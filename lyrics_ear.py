# Copyright (C) 2026 Ori Mosenzon and Claude (Anthropic AI)
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
# See the LICENSE file for details.
"""Lyrics by ear: what the helper machine does for a song the site could not finish.

The site finds most lyrics in databases, already timed. What is left is of two kinds: lyrics
that came as plain text with no timing, and songs nobody wrote down at all. Both need the
recording, and a speech model (Whisper) that says which word is sung when:

  * plain lyrics + the model's timing → the right words, lit up in time (`timing: "ear"`)
  * no lyrics anywhere → the model's own transcript, clearly marked as such (`source: "ear"`)

Before any of that the full pipeline runs once more from this machine, where YouTube hands
over the captions it refuses the server; that alone settles many songs.

The model hears best when it is given the singing alone (tools/separate.py takes the band
out) and only the stretches where somebody sings; with the full recording it still works,
slower and a little worse.

Needs faster-whisper (and a GPU to be quick); only the helper machine imports this module.
"""

import logging
import os
import re
import tempfile
import time

log = logging.getLogger("letras")

# Hebrew has its own fine-tuned models: a quick one, good enough to say *when* each word of
# known lyrics is sung, and a slow careful one (about half the song's length on a GTX 1060)
# for writing the words down when nobody has
MODEL_HE = os.environ.get("LETRAS_WHISPER_HE", "ivrit-ai/whisper-large-v3-turbo-ct2")
MODEL_HE_CAREFUL = os.environ.get("LETRAS_WHISPER_HE_CAREFUL", "ivrit-ai/whisper-large-v3-ct2")
MODEL_ANY = os.environ.get("LETRAS_WHISPER", "large-v3-turbo")

_END = re.compile(r"[.!?…:;,،؛。！？]$")


def _transcribe(name, audio_path, quick_name, **options):
    """Run a model over the recording → (segments, info, the model's name).

    The graphics card first. When it is busy with something else (out of memory) or missing,
    the processor does the job with the quick model, which it can finish in reasonable time.
    """
    from faster_whisper import WhisperModel
    try:
        model = WhisperModel(name, device="cuda", compute_type="int8_float32")
        found, info = model.transcribe(audio_path, **options)
        return list(found), info, name
    except Exception as e:
        log.warning(f"whisper on the GPU failed ({str(e)[:120]}); using the CPU with {quick_name}")
    model = WhisperModel(quick_name, device="cpu", compute_type="int8", cpu_threads=os.cpu_count() or 4)
    found, info = model.transcribe(audio_path, **options)
    return list(found), info, quick_name + " (cpu)"


def _script_language(text):
    """The language, when the writing system gives it away (Latin letters do not)."""
    counts = {"he": 0, "ar": 0, "ru": 0, "ko": 0, "ja": 0}
    for c in text:
        if "\u0590" <= c <= "\u05FF": counts["he"] += 1
        elif "\u0600" <= c <= "\u06FF": counts["ar"] += 1
        elif "\u0400" <= c <= "\u04FF": counts["ru"] += 1
        elif "\uAC00" <= c <= "\uD7AF": counts["ko"] += 1
        elif "\u3040" <= c <= "\u30FF": counts["ja"] += 1
    best = max(counts, key=counts.get)
    letters = sum(1 for c in text if c.isalpha())
    return best if counts[best] >= 6 and counts[best] / max(letters, 1) > 0.3 else None


def sung_spans(vocals_path):
    """Where in the song somebody sings → [(start, end)], from the separated vocal track.

    A speech model left alone with a long instrumental stretch makes words up, or loses its
    place and skips the verse after it. Told where the singing is, it listens only there.
    """
    import numpy as np
    import chords
    y = chords.load_audio(vocals_path)
    hop = chords.SR // 20                                    # 50 ms
    n = len(y) // hop
    if n < 40:
        return []
    level = np.sqrt((y[:n * hop].reshape(n, hop) ** 2).mean(axis=1))
    loud = np.percentile(level, 95)
    if loud < 1e-3:
        return []                                            # an instrumental
    on = level > 0.07 * loud
    spans, start = [], None
    for i, a in enumerate(np.append(on, False)):
        if a and start is None:
            start = i
        elif not a and start is not None:
            spans.append([start / 20, i / 20])
            start = None
    merged = []
    for a, b in spans:                                       # a breath is not a break
        if merged and a - merged[-1][1] < 2.0:
            merged[-1][1] = b
        else:
            merged.append([a, b])
    total = n / 20
    return [(max(0.0, a - 0.5), min(total, b + 0.5)) for a, b in merged if b - a >= 0.8]


def hear(audio_path, hint_text="", careful=False, language=None, hotwords=None, spans=None):
    """The sung words with their times → (segments [{text,start,end,words}], language).

    `hint_text` is whatever is known about the song (its lyrics, or at least its title): when
    its script names the language, the model is spared guessing it from the opening bars,
    which are often instrumental and send it astray. Hebrew has its own models.
    `careful` is for writing lyrics down rather than only timing them. `hotwords` are words
    the model should expect (the song's name: the hook is usually in it). `spans` are the
    stretches to listen to (see sung_spans); the rest of the recording is skipped.
    """
    language = language or _script_language(hint_text)
    hebrew = language == "he"
    name = (MODEL_HE_CAREFUL if careful else MODEL_HE) if hebrew else MODEL_ANY
    t0 = time.time()
    # No voice-activity filter: it is trained on speech and throws singing away
    found, info, name = _transcribe(name, audio_path, MODEL_HE if hebrew else MODEL_ANY,
                                    language=language, word_timestamps=True, vad_filter=False,
                                    beam_size=5, condition_on_previous_text=False,
                                    language_detection_segments=4, hotwords=hotwords or None,
                                    clip_timestamps=[t for span in spans for t in span] if spans else "0")
    if not hebrew and info.language == "he" and info.language_probability > 0.8:
        return hear(audio_path, hint_text, careful, language="he", hotwords=hotwords, spans=spans)   # the Hebrew model hears it better
    segments = []
    for s in found:
        words = [{"word": w.word.strip(), "start": round(w.start, 3), "end": round(w.end, 3),
                  "p": round(w.probability, 3)} for w in (s.words or []) if w.word.strip()]
        if not words:
            continue
        segments.append({"text": s.text.strip(), "start": round(s.start, 3), "end": round(s.end, 3),
                         "words": words, "logprob": s.avg_logprob, "no_speech": s.no_speech_prob,
                         "compression": s.compression_ratio})
    log.info(f"hear[{name}]: {len(segments)} segments, {sum(len(s['words']) for s in segments)} words, "
             f"lang {info.language} ({info.language_probability:.2f}), {time.time()-t0:.1f}s "
             f"for {info.duration:.0f}s of audio")
    return segments, info.language


# What speech models say over music when nobody is singing: stock phrases from the subtitles
# they were trained on
_STOCK = re.compile(
    r"מחיאות כפיים|תודה רבה|תודה שצפיתם|תודה על הצפייה|כתוביות|תרגום[: ]|מוזיקה|"
    r"thanks? (you )?for watching|subtitles by|subscribe|\bapplause\b|\bmusic\b|amara\.org", re.IGNORECASE)


def _cut_loop(words):
    """A model stuck on a note repeats the same word or phrase until its window ends. Keep
    what came before the loop (and one turn of it), drop the rest."""
    keys = [re.sub(r"\W+", "", w["word"].lower()) for w in words]
    for i in range(len(keys)):
        for period in (1, 2, 3, 4):
            run = max(8, 4 * period)
            if i + run + period <= len(keys) and all(keys[i + k] == keys[i + k + period] for k in range(run)):
                return words[:i + period]
    return words


def _trustworthy(segments):
    """Drop what the model made up: loops over a held note, stock phrases over the applause,
    and text it had no confidence in."""
    out = []
    for s in segments:
        words = _cut_loop(s["words"])
        looped = len(words) < len(s["words"])
        if len(words) < 2 and looped:
            continue
        if not looped and (s["compression"] > 2.8 or s["logprob"] < -1.1):
            continue
        if s["no_speech"] > 0.8 and s["logprob"] < -0.6:
            continue
        if len(words) <= 5 and _STOCK.search(" ".join(w["word"] for w in words)):
            continue
        out.append(dict(s, words=words))
    return out


def _wordless(text):
    """'אההההה', 'ליי ליי ליי', 'oh oh oh': a voice used as an instrument, not words."""
    letters = {c for c in text.lower() if c.isalpha()}
    return len(letters) <= 2


def lines_from_hearing(segments):
    """Break the model's long segments into lines the way they are sung: at pauses and commas."""
    lines = []
    for s in _trustworthy(segments):
        cur = []
        for i, w in enumerate(s["words"]):
            cur.append(w)
            nxt = s["words"][i + 1] if i + 1 < len(s["words"]) else None
            pause = nxt["start"] - w["end"] if nxt else 9
            if not nxt or pause > 0.9 or (len(cur) >= 3 and _END.search(w["word"]) and pause > 0.15) \
                    or len(cur) >= 11 or (len(cur) >= 6 and pause > 0.45):
                lines.append(cur)
                cur = []
    out = []
    for i, ws in enumerate(lines):
        text = " ".join(w["word"] for w in ws)
        text = re.sub(r"[.,،;:]+$", "", text).strip()
        if not text or _wordless(text):
            continue
        words = [{"word": w["word"], "start": w["start"], "end": w["end"]} for w in ws]
        words[-1]["word"] = re.sub(r"[.,،;:]+$", "", words[-1]["word"]) or words[-1]["word"]
        seg = {"text": text, "start": ws[0]["start"], "end": ws[-1]["end"], "words": words}
        # A long silence before a line is a new verse
        if out and seg["start"] - out[-1]["end"] > 6:
            seg["stanza"] = True
        out.append(seg)
    for a, b in zip(out, out[1:]):
        a["end"] = round(min(b["start"], a["end"] + 4), 3)
    return out


def improve(url, title="", duration=None, audio=None, vocals=None):
    """Everything this machine can do for a song's lyrics → the song data, as the site caches it.

    `audio` returns the path of the recording when the caller keeps one, and `vocals` the
    path of its singing alone (or None when it could not be separated); both are only called
    if the recording is needed. Raises RuntimeError when the result would be no better than
    what the site already has.
    """
    import transcriber
    import ytmeta
    import chords
    import helperq

    if not duration:
        # The length tells this recording from other songs of the same name; never go without it
        meta = ytmeta.video_meta(transcriber.youtube_id(url))
        duration = (meta or {}).get("duration")
        title = title or (meta or {}).get("title") or ""
    cache = os.path.join(transcriber.STATIC_DIR, f"{transcriber.url_id(url)}.json")
    if os.path.exists(cache):
        os.remove(cache)        # a fresh look, not what this machine thought last time
    data = transcriber.process_url(url, title, duration=duration, hold_auto=True)
    auto = data.pop("auto_captions", None)
    data["by"] = "helper"
    data["helper_version"] = helperq.LYRICS_VERSION
    if data.get("synced") and data.get("segments"):
        return data

    plain = data.get("segments") or []
    hint = " ".join(s["text"] for s in plain[:40]) or data.get("title") or title
    # Written lyrics say what language is sung, even in Latin letters
    language = data.get("lang") if plain and data.get("lang") != "en" else None
    song, artist = transcriber._parse_title_artist(data.get("title") or title)

    # The hook is usually in the song's name, so the model is told to expect it. Only a
    # clean, short name: an artist's name or a long untidy title gets "heard" in every
    # wordless stretch
    hot = transcriber._strip_junk(song) if not plain and artist and len(song.split()) <= 5 else None

    with tempfile.TemporaryDirectory() as folder:
        voice = vocals() if vocals else None
        spans = sung_spans(voice) if voice else None
        if voice and not spans:
            raise RuntimeError("nobody sings in this recording")
        full = lambda: audio() if audio else chords.download_audio(url, folder)
        # With the band out of the way the quick model hears as well as the careful one
        # (measured on Hebrew songs: 68% against 69% of the words), in a third of the time
        heard, lang = hear(voice or full(), hint, careful=not plain and not voice, language=language,
                           hotwords=hot, spans=spans)
        if plain:
            share = {}
            words = lambda h: sum(len(s["words"]) for s in h)
            timed = ytmeta.align_to_captions(plain, heard, report=share) if words(heard) >= 10 else None
            if not timed and voice:
                # Some singing comes apart badly (a choir, a vocal group) and is clearer left
                # in the full recording: one more listen before giving up on written lyrics
                again, _ = hear(full(), hint, language=language)
                first = share.get("words", 0)
                timed = ytmeta.align_to_captions(plain, again, report=share) if words(again) >= 10 else None
                share["words"] = max(first, share.get("words", 0))
            if timed:
                data.update(segments=timed, synced=True, timing="ear")
                return data
            mismatch = RuntimeError("the lyrics found for this song do not match what is sung, "
                                    "so they could not be timed")
            # Written lyrics give way to this machine's hearing only when they are plainly
            # another song's: hardly a word in common, in the same script (romanised or
            # translated lyrics are still the song's lyrics, and somebody wrote them)
            heard_text = " ".join(w["word"] for s in heard for w in s["words"])
            if share.get("words", 1) >= 0.12 or _script_language(hint) != _script_language(heard_text):
                raise mismatch
            log.info(f"lyrics from {data.get('source')} are not what is sung; writing down what is [{title[:50]!r}]")

    lines = lines_from_hearing(heard)
    if sum(len(s["words"]) for s in lines) < 25 or len(lines) < 6:
        if plain:
            raise mismatch
        if auto and len(auto) >= 6:     # YouTube's own captions heard more than this model did
            data.update(segments=auto, source="youtube_captions", synced=True)
            return data
        raise RuntimeError("no lyrics anywhere, and no singing clear enough to write down")
    known = ("he", "ar", "ru", "ja", "ko", "zh", "es", "pt", "fr", "it", "de", "en")
    data.update(segments=lines, source="ear", synced=True, timing="ear",
                lang=lang if lang in known else transcriber._detect_language(transcriber._lyrics_text(lines)))
    return data
