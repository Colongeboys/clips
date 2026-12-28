#!/usr/bin/env python3
"""Transcribe the plain clips with word timings. Writes /tmp/asr2/<clip>.json."""
import json
import os
import subprocess
import wave

import numpy as np
from faster_whisper import WhisperModel

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLAIN = os.path.join(ROOT, "src", "plain")
OUT = os.environ.get("OUT_DIR") or "/tmp/asr2"
FF = os.environ.get("FF") or os.path.join(os.path.expanduser("~"), "bin", "ffmpeg")
MODEL = os.environ.get("MODEL", "small.en")

os.makedirs(OUT, exist_ok=True)
model = WhisperModel(MODEL, device="cpu", compute_type="int8")


def audio(path):
    wav = os.path.join(OUT, "_cur.wav")
    subprocess.run([FF, "-nostdin", "-loglevel", "error", "-y", "-i", path,
                    "-vn", "-ac", "1", "-ar", "16000", "-f", "wav", wav], check=True)
    with wave.open(wav, "rb") as w:
        frames = w.readframes(w.getnframes())
    return np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0


names = sorted(n for n in os.listdir(PLAIN) if n.endswith(".mp4"))
ONLY = [x.strip() for x in (os.environ.get("ONLY") or "").split(",") if x.strip()]
if ONLY:
    names = [n for n in names if n.replace(".mp4", "") in ONLY]
for name in names:
    path = os.path.join(PLAIN, name)
    segs, info = model.transcribe(
        audio(path),
        language="en",
        beam_size=5,
        vad_filter=os.environ.get("VAD","0")=="1",
        vad_parameters={"min_silence_duration_ms": 350},
        condition_on_previous_text=False,
        word_timestamps=True,
        initial_prompt=os.environ.get("PROMPT") or None,
    )
    words = []
    for s in segs:
        for w in (s.words or []):
            words.append({"t": w.word.strip(), "s": round(w.start, 2), "e": round(w.end, 2)})
    with open(os.path.join(OUT, name.replace(".mp4", ".json")), "w") as f:
        json.dump(words, f, indent=0)
    print(name, len(words), "words", flush=True)
