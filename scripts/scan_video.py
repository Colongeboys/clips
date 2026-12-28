#!/usr/bin/env python3
"""Quick transcript of a full video to find highlight moments.
Use: python3 scripts/scan_video.py VIDEO OUT.txt [MODEL]"""
import os
import subprocess
import sys
import wave

import numpy as np
from faster_whisper import WhisperModel

FF = os.environ.get("FF") or os.path.join(os.path.expanduser("~"), "bin", "ffmpeg")
vid, out = sys.argv[1], sys.argv[2]
model_name = sys.argv[3] if len(sys.argv) > 3 else "small.en"

wav = "/tmp/scan_audio.wav"
subprocess.run([FF, "-nostdin", "-loglevel", "error", "-y", "-i", vid,
                "-vn", "-ac", "1", "-ar", "16000", "-f", "wav", wav], check=True)
with wave.open(wav, "rb") as w:
    data = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0

model = WhisperModel(model_name, device="cpu", compute_type="int8")
segs, _ = model.transcribe(data, language="en", beam_size=5, vad_filter=True,
                           vad_parameters={"min_silence_duration_ms": 400},
                           condition_on_previous_text=False)
with open(out, "w") as f:
    for s in segs:
        f.write("%7.2f %7.2f  %s\n" % (s.start, s.end, s.text.strip()))
        f.flush()
print("done", out, flush=True)
