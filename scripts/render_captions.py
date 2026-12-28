#!/usr/bin/env python3
"""Draw viral shorts style captions from real spoken words and burn them in.

Style: one big uppercase word at a time, heavy cartoon font, thick black
outline and drop shadow, bright cyan/yellow/white colors, slight tilt,
set in the lower third of the 1080x1920 frame.

Input:  /tmp/asr_final/<clip>.json  (word timings from scripts/transcribe.py)
        src/plain/<clip>.mp4
Output: clips/<clip>.mp4  (1080x1920, captions burned in)
"""
import json
import os
import re
import subprocess

from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLAIN = os.path.join(ROOT, "src", "plain")
CLIPS = os.environ.get("OUT_DIR") or os.path.join(ROOT, "clips")
ASR = os.environ.get("ASR_DIR") or "/tmp/asr_final"
PNGS = "/tmp/cap3"
FONT = os.environ.get("CAP_FONT") or os.path.expanduser("~/.local/share/fonts/LuckiestGuy.ttf")
FF = os.environ.get("FF") or os.path.join(os.path.expanduser("~"), "bin", "ffmpeg")

W, H = 1080, 1920
CY = 1320             # vertical center of the word (lower third)
MAX_W = 900           # max text width in px
MAX_LINE = 25
MAX_LINES = 2
MAX_CHARS = 42        # chars per caption (about two short lines)
MAX_WORDS = 7         # words per caption
MAX_HOLD = 2.8        # seconds a caption stays

# bright fill colors like the reference short
COLORS = [
    (0, 229, 245),     # cyan
    (255, 230, 0),     # yellow
    (255, 255, 255),   # white
    (0, 229, 245),
    (255, 230, 0),
]

# words the speech model often gets wrong, fixed here
FIXES = {
    "speed": "Speed", "usain": "Usain", "bolt": "Bolt", "woden": "Bolden",
    "gonna": "gonna", "gotcha": "got you",
}
DROP = {"uh", "um", "hmm", "mm", "mhm"}


def fix(text):
    out = []
    for w in text.split():
        if w.startswith("-") and out:  # whisper split "t-shirt"
            out[-1] += w
            continue
        m = re.match(r"^([A-Za-z0-9']+?)(?:'s)?([.,!?;:]*)$", w)
        if not m:
            out.append(w)
            continue
        stem, tail = m.group(1).lower(), m.group(2)
        poss = "'s" if "'s" in w.lower() else ""
        if stem in DROP:
            continue
        out.append(FIXES.get(stem, m.group(1)) + poss + tail)
    return " ".join(out)


PHRASE_FIX = [
    (r"\b10-09\b", "10.09"),
    (r"\b10 \.09\b", "10.09"),
    (r"\b10 \.5\b", "10.5"),
    (r"Get safe\.", "Be safe."),
]

# captions that are only noise or a model slip are skipped
SKIP_TEXT = set()


def skip_caption(text):
    low = text.lower().strip()
    if low in SKIP_TEXT:
        return True
    # only repeats of "yeah" (room noise, not speech)
    words = re.findall(r"[a-z']+", low)
    return len(words) > 1 and all(w == "yeah" for w in words)


def phrase_fix(text):
    for pat, repl in PHRASE_FIX:
        text = re.sub(pat, repl, text, flags=re.I)
    return text


def groups(words, dur=30.0):
    """Join word timings into short readable captions. No overlap."""
    chunks, buf = [], []
    for w in words:
        text = w["t"].strip()
        if not text:
            continue
        if buf:
            gap = w["s"] - buf[-1]["e"]
            chars = len(" ".join(b["t"] for b in buf))
            ended = buf[-1]["t"][-1] in ".!?"
            if (gap > 0.5 or ended or chars + 1 + len(text) > MAX_CHARS
                    or len(buf) >= MAX_WORDS or w["e"] - buf[0]["s"] > MAX_HOLD):
                chunks.append(buf)
                buf = []
        buf.append(dict(w, t=text))
    if buf:
        chunks.append(buf)

    # merge very short pieces into a close neighbour
    merged = []
    for c in chunks:
        if merged:
            prev = merged[-1]
            joined = " ".join(b["t"] for b in prev + c)
            if ((len(prev) < 3 or len(c) < 3) and c[0]["s"] - prev[-1]["e"] < 0.5
                    and len(joined) <= MAX_CHARS):
                merged[-1] = prev + c
                continue
        merged.append(c)
    chunks = merged

    out, last_end, seen = [], -1.0, set()
    for i, chunk in enumerate(chunks):
        start, end = chunk[0]["s"], chunk[-1]["e"]
        text = phrase_fix(fix(" ".join(b["t"] for b in chunk))).strip()
        if not text or skip_caption(text):
            continue
        key = text.lower().strip(".,!?")
        if key in seen and start - last_end < 1.5:
            continue
        if not text or text in (".", "!"):
            continue
        if start < last_end - 0.2:
            start = last_end + 0.02
        if start >= dur - 0.45:
            continue
        end = min(end + 0.25, dur)
        if i + 1 < len(chunks):
            end = min(end, chunks[i + 1][0]["s"] - 0.05)
        if end - start < 0.7:
            end = min(start + 0.7, dur)
        if end > dur:
            end = dur
        if end <= start:
            continue
        seen.add(key)
        out.append((start, end, text))
        last_end = end
    return out


def clean_word(w):
    w = w.upper()
    w = re.sub(r"^[.,!?;:~\"()\[\]]+|[.,!?;:~\"()\[\]]+$", "", w)
    return w


def word_events(caps, dur):
    """Split each caption into single words with timed slices."""
    events = []
    for start, end, text in caps:
        tokens = text.split()
        weights = [len(re.sub(r"[^A-Za-z0-9$%']", "", t)) + 1 for t in tokens]
        total = float(sum(weights)) or 1.0
        t = start
        for tok, wt in zip(tokens, weights):
            word = clean_word(tok)
            dt = (end - start) * wt / total
            if word and re.search(r"[A-Z0-9]", word):
                events.append([t, t + dt, word])
            t += dt
    # no overlap, keep each word long enough to read
    out = []
    for i, (a, b, word) in enumerate(events):
        if i + 1 < len(events):
            b = min(b, events[i + 1][0])
        nxt = events[i + 1][0] if i + 1 < len(events) else dur
        if b - a < 0.22:
            b = min(a + 0.22, nxt, dur)
        b = min(b, dur)
        if b > a + 0.03 and a < dur - 0.2:
            out.append((a, b, word))
    return out


def font_at(size):
    return ImageFont.truetype(FONT, size)


def make_png(word, color, angle, dy, path):
    """Draw one big tilted word with thick outline and shadow."""
    probe = ImageDraw.Draw(Image.new("RGBA", (8, 8)))
    size = 230
    while size > 60:
        font = font_at(size)
        box = probe.textbbox((0, 0), word, font=font, stroke_width=max(4, size // 9))
        if box[2] - box[0] <= MAX_W and box[3] - box[1] <= 430:
            break
        size -= 6
    font = font_at(size)
    stroke = max(5, int(size * 0.105))
    box = probe.textbbox((0, 0), word, font=font, stroke_width=stroke + 2)
    tw, th = box[2] - box[0], box[3] - box[1]
    pad = 90
    layer = Image.new("RGBA", (tw + pad * 2, th + pad * 2), (0, 0, 0, 0))
    ox, oy = pad - box[0], pad - box[1]

    # soft drop shadow
    shadow = Image.new("RGBA", layer.size, (0, 0, 0, 0))
    sd = ImageDraw.Draw(shadow)
    sd.text((ox, oy + int(size * 0.10)), word, font=font,
            fill=(0, 0, 0, 190), stroke_width=stroke, stroke_fill=(0, 0, 0, 190))
    shadow = shadow.filter(ImageFilter.GaussianBlur(10))
    layer.alpha_composite(shadow)

    # main text with heavy black outline
    d = ImageDraw.Draw(layer)
    d.text((ox, oy), word, font=font, fill=color + (255,),
           stroke_width=stroke, stroke_fill=(8, 8, 8, 255))
    layer = layer.rotate(angle, resample=Image.BICUBIC, expand=True)

    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    cx, cy = W // 2, CY + dy
    img.alpha_composite(layer, (cx - layer.width // 2, cy - layer.height // 2))
    img.save(path)


def build(clip, events, dur):
    folder = os.path.join(PNGS, clip)
    os.makedirs(folder, exist_ok=True)
    for name in os.listdir(folder):
        os.remove(os.path.join(folder, name))
    pngs = []
    for i, (a, b, word) in enumerate(events):
        # long words get cyan/yellow, short glue words mostly white
        if re.search(r"[0-9$%]", word) or len(word) >= 5:
            color = COLORS[(i + len(word)) % 3]
        else:
            color = COLORS[(i * 2 + 2) % len(COLORS)] if len(word) > 2 else COLORS[2]
        angle = 4.0 if i % 2 == 0 else -4.0
        dy = -10 if i % 2 == 0 else 12
        p = os.path.join(folder, "%03d.png" % i)
        make_png(word, color, angle, dy, p)
        pngs.append((p, a, b))

    src = os.path.join(PLAIN, clip + ".mp4")
    tmp = os.path.join(CLIPS, ".tmp_" + clip + ".mp4")
    cmd = [FF, "-nostdin", "-loglevel", "error", "-y", "-i", src]
    for p, _, _ in pngs:
        cmd += ["-i", p]
    parts, last = [], "[0:v]"
    for i, (_, a, b) in enumerate(pngs, start=1):
        out = "[v%d]" % i if i < len(pngs) else "[vout]"
        parts.append("%s[%d:v]overlay=0:0:enable='between(t,%.3f,%.3f)'%s" % (last, i, a, b - 0.01, out))
        last = out
    if not parts:
        parts = ["[0:v]copy[vout]"]
    cmd += ["-filter_complex_threads", "1", "-filter_complex", ";".join(parts), "-map", "[vout]", "-map", "0:a?",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
            "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart", tmp]
    subprocess.run(cmd, check=True)
    os.replace(tmp, os.path.join(CLIPS, clip + ".mp4"))
    print("captions:", clip, len(pngs), "words", flush=True)
    return events


def main():
    index = []
    for name in sorted(os.listdir(ASR)):
        if not name.endswith(".json"):
            continue
        clip = name[:-5]
        words = json.load(open(os.path.join(ASR, name)))
        src = os.path.join(PLAIN, clip + ".mp4")
        dur = float(subprocess.check_output([FF.replace("ffmpeg", "ffprobe"), "-v", "error",
              "-show_entries", "format=duration", "-of", "csv=p=0", src]).decode().strip() or 30.0)
        caps = groups(words, dur)
        events = word_events(caps, dur)
        build(clip, events, dur)
        index.append((clip, events))

    with open(os.path.join(CLIPS, "subtitles.txt"), "w") as f:
        for clip, events in index:
            f.write("== %s.mp4\n" % clip)
            for a, b, word in events:
                f.write("%6.2f %6.2f  %s\n" % (a, b, word))
            f.write("\n")


if __name__ == "__main__":
    main()
