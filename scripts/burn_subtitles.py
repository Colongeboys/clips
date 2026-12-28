#!/usr/bin/env python3
"""Burn real spoken words as subtitles at the top of each clip.

Reads the whisper output in /tmp/asr/small.json, writes ASS files in
/tmp/asr/, and renders them into clips/ from the plain clips in src/plain/.
"""
import json
import os
import subprocess

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLAIN = os.path.join(ROOT, "src", "plain")
CLIPS = os.environ.get("OUT_DIR") or os.path.join(ROOT, "clips")
ASR = os.environ.get("ASR_JSON") or "/tmp/asr/small.json"
ASS_DIR = os.environ.get("ASS_DIR") or "/tmp/asr"

MAX_CHARS = 36      # chars per subtitle line
MAX_HOLD = 8.0      # seconds a line may stay on screen
FONT = "Inter"

HEADER = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Cap,{font},56,&H00FFFFFF,&H00FFFFFF,&H00000000,&H68000000,-1,0,0,0,100,100,0.5,0,3,20,0,8,70,70,140,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def ts(t):
    h = int(t // 3600)
    m = int(t % 3600 // 60)
    s = t % 60
    return "%d:%02d:%05.2f" % (h, m, s)


def wrap(text, limit=MAX_CHARS):
    words, lines, cur = text.split(), [], ""
    for w in words:
        if not cur:
            cur = w
        elif len(cur) + 1 + len(w) <= limit:
            cur += " " + w
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    # keep at most two lines per event
    return "\\N".join(lines)


def events(segs):
    """One caption per whisper segment. Tiny pieces join the next one."""
    out, buf, start, end = [], "", None, None
    for s in segs:
        t = s["t"].strip()
        if not t:
            continue
        if buf:
            gap = s["s"] - end
            if gap <= 0.6 and len(buf) + 1 + len(t) <= MAX_CHARS * 2:
                buf = buf + " " + t
                end = s["e"]
                continue
            out.append((start, end, buf))
        buf, start, end = t, s["s"], s["e"]
    if buf:
        out.append((start, end, buf))

    # split long events into at most two lines each
    split = []
    for a, b, txt in out:
        if len(txt) <= MAX_CHARS * 2:
            split.append((a, b, txt))
            continue
        words = txt.split()
        chunks, cur = [], ""
        for w in words:
            if cur and len(cur) + 1 + len(w) > MAX_CHARS * 2:
                chunks.append(cur)
                cur = w
            else:
                cur = (cur + " " + w).strip()
        if cur:
            chunks.append(cur)
        total = sum(len(c) for c in chunks) or 1
        t = a
        for c in chunks:
            dur = (b - a) * len(c) / total
            split.append((t, t + dur, c))
            t += dur
    out = split

    # limit hold time and keep events inside the clip
    fixed = []
    for a, b, txt in out:
        a = max(0.0, a)
        b = min(30.0, max(b, a + 1.0))
        if b - a > MAX_HOLD:
            b = a + MAX_HOLD
        fixed.append((a, b, txt))
    return fixed


def clean(text):
    return text.replace("{", "(").replace("}", ")").replace("\n", " ").strip()


def build(clip, segs):
    lines = [HEADER.format(font=FONT)]
    for a, b, txt in events(segs):
        lines.append("Dialogue: 0,%s,%s,Cap,,0,0,0,,%s\n"
                     % (ts(a), ts(b), wrap(clean(txt))))
    path = os.path.join(ASS_DIR, "%s.ass" % clip)
    with open(path, "w") as f:
        f.writelines(lines)
    return path


def main():
    data = json.load(open(ASR))
    ff = os.environ.get("FF") or os.path.join(os.path.expanduser("~"), "bin", "ffmpeg")
    for clip in sorted(data):
        name = clip.replace(".wav", ".mp4")
        src = os.path.join(PLAIN, name)
        ass = build(name.replace(".mp4", ""), data[clip])
        tmp = os.path.join(CLIPS, ".tmp_" + name)
        cmd = [ff, "-nostdin", "-loglevel", "error", "-y", "-i", src,
               "-vf", "ass=%s" % ass.replace(":", "\\:"),
               "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
               "-pix_fmt", "yuv420p", "-c:a", "copy",
               "-movflags", "+faststart", tmp]
        subprocess.run(cmd, check=True)
        os.replace(tmp, os.path.join(CLIPS, name))
        print("subtitled:", name, len(data[clip]), "segments", flush=True)


if __name__ == "__main__":
    main()
