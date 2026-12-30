#!/usr/bin/env python3
"""Burn captions in the style of the TikTok reference clips (N3on clips).

Style (reference 2, @streamergalaxy0 TikTok clip):
- bold heavy condensed sans, upright, uppercase, centered phrases of 1-2 words
- white text with a thick black outline and soft shadow
- key word colored red, yellow or bright green (like the reference)
- captions sit in the middle of the full-frame vertical video (no blur band)
- no bottom context line

Input:  ASR_DIR/<clip>.json (word timings), src/plain/<clip>.mp4
Output: OUT_DIR/<clip>.mp4 (1080x1920) and OUT_DIR/subtitles.txt
"""
import json
import os
import re
import subprocess
import sys

from PIL import Image, ImageDraw, ImageFilter, ImageFont

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from render_captions import fix, phrase_fix, skip_caption, DROP  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLAIN = os.path.join(ROOT, "src", "plain")
CLIPS = os.environ.get("OUT_DIR") or os.path.join(ROOT, "clips")
ASR = os.environ.get("ASR_DIR") or "/tmp/asr_v3"
PNGS = os.environ.get("PNG_DIR") or "/tmp/capref"
def _find_font():
    cands = []
    if os.environ.get("CAP_FONT"):
        cands.append(os.environ["CAP_FONT"])
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cands += [os.path.join(here, "fonts", "Anton-Regular.ttf"),
              os.path.join(here, "Anton-Regular.ttf"),
              os.path.join(here, "fonts", "ArchivoBlack-Regular.ttf"),
              os.path.join(here, "ArchivoBlack-Regular.ttf"),
              os.path.expanduser("~/.local/share/fonts/ArchivoBlack-Regular.ttf"),
              "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
              "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"]
    for c in cands:
        if c and os.path.exists(c):
            return c
    return cands[0]

FONT = _find_font()
FF = os.environ.get("FF") or os.path.join(os.path.expanduser("~"), "bin", "ffmpeg")
if not os.path.exists(FF):
    import shutil as _sh
    FF = _sh.which("ffmpeg") or "ffmpeg"

W, H = 1080, 1920
TEXT_CY = 980         # center of the caption block (middle of the frame)
CTX_CY = 1550         # center of the quoted context line (blurred bottom area)
MAX_W = 900           # max line width in px
SIZE = 140            # base font size, shrinks for long lines
MIN_SIZE = 72
CTX_SIZE = 52
ITALIC = 0.0          # upright, like the TikTok reference captions

WHITE = (255, 255, 255)
YELLOW = (245, 245, 0)   # bright yellow like the reference
RED = (255, 0, 0)        # reference red emphasis
GREEN = (57, 255, 20)    # reference green emphasis
ACCENT_COLORS = [YELLOW, RED, GREEN]
ACCENTS = [
    (255, 45, 145),    # pink
    (255, 225, 26),    # yellow
    (43, 231, 255),    # cyan
    (170, 255, 50),    # lime
    (255, 80, 30),     # orange-red
]
CTX_COLORS = [(201, 255, 30), (43, 231, 255), (201, 255, 30), (255, 232, 40)]

# quoted context line per clip (text, start, end), like the reference short
CONTEXT = {
    "clip01": ('"SPEED VS THE FOOTBALL ROBOT"', 0.4, 4.6),
    "clip02": ('"SPEED RACES USAIN BOLT"', 0.4, 4.6),
    "clip03": ('"LONG JUMP VS THE ROBOT"', 0.6, 4.4),
    "clip04": ('"SPEED\'S 100M RACE"', 0.4, 4.4),
    "clip05": ('"USAIN BOLT JUDGES SPEED"', 0.4, 4.6),
    "clip06": ('"CAN SPEED RUN A 10.09?"', 0.5, 4.2),
    "clip07": ('"SPEED BEATS THE ROBOTS"', 0.5, 4.5),
    "clip08": ('"SKYDIVING TRAINING"', 0.5, 4.0),
    "clip09": ('"PENALTY KICK VS THE ROBOT"', 2.8, 6.2),
    "clip10": ('"SPEED VS ROBOTS IN CHINA"', 0.3, 4.3),
}

# caption phrasing: 1-3 words per screen, like the most viral clips
MAX_CHARS = 16
MAX_WORDS = 2
MAX_HOLD = 1.4

STOP = {"the", "a", "an", "to", "of", "in", "and", "is", "it", "i", "i'm", "at", "you",
        "that's", "it's", "for", "on", "my", "your", "he", "we", "was", "are", "do",
        "got", "just", "like", "so", "but", "or", "me", "his", "her", "this", "that"}


def chunks_of(words, dur):
    # join whisper split tokens like "10" + "-09" before grouping
    toks = []
    for w in words:
        text = w["t"].strip()
        if not text:
            continue
        if text.startswith("-") and toks:
            toks[-1]["t"] += text
            toks[-1]["e"] = w["e"]
            continue
        if re.sub(r"[^a-z']", "", text.lower()) in DROP:
            continue
        toks.append({"s": w["s"], "e": w["e"], "t": text})

    chunks, buf = [], []
    for w in toks:
        text = w["t"].strip()
        if buf:
            gap = w["s"] - buf[-1]["e"]
            chars = len(" ".join(b["t"] for b in buf))
            ended = buf[-1]["t"][-1] in ".!?"
            if (gap > 0.45 or ended or chars + 1 + len(text) > MAX_CHARS
                    or len(buf) >= MAX_WORDS or w["e"] - buf[0]["s"] > MAX_HOLD):
                chunks.append(buf)
                buf = []
        buf.append(dict(w, t=text))
    if buf:
        chunks.append(buf)

    # join tiny pieces (1-2 words) with a close neighbour
    merged = []
    for c in chunks:
        if merged:
            prev = merged[-1]
            joined = " ".join(b["t"] for b in prev + c)
            if ((len(prev) < 2 or len(c) < 2) and c[0]["s"] - prev[-1]["e"] < 0.45
                    and len(joined) <= MAX_CHARS and len(prev + c) <= MAX_WORDS):
                merged[-1] = prev + c
                continue
        merged.append(c)

    out, last_end, seen = [], -1.0, set()
    for i, chunk in enumerate(merged):
        start, end = chunk[0]["s"], chunk[-1]["e"]
        text = phrase_fix(fix(" ".join(b["t"] for b in chunk))).strip()
        if not text or skip_caption(text):
            continue
        if not re.search(r"[A-Za-z0-9]", text):
            continue
        key = text.lower().strip(".,!?")
        if key in seen and start - last_end < 1.2:
            continue
        if start < last_end - 0.2:
            start = last_end + 0.02
        if start >= dur - 0.45:
            continue
        end = min(end + 0.22, dur)
        if i + 1 < len(merged):
            end = min(end, merged[i + 1][0]["s"] - 0.05)
        if end - start < 0.6:
            end = min(start + 0.6, dur)
        if end <= start:
            continue
        seen.add(key)
        out.append([start, end, text, chunk])
        last_end = end
    # no caption may overlap the next one
    for i in range(len(out) - 1):
        a, b, _, _ = out[i]
        na = out[i + 1][0]
        if b > na - 0.05:
            out[i][1] = min(b, max(a + 0.3, na - 0.05))
    res = []
    for a, b, t, chunk in out:
        if b - a <= 0.2:
            continue
        ntok = max(1, len(t.split()))
        # one time slot per spoken word: (start, end, token index)
        slots = []
        for k, w in enumerate(chunk):
            ws = max(a, min(b, w["s"]))
            nxt = chunk[k + 1]["s"] if k + 1 < len(chunk) else b
            we = max(ws, min(b, max(nxt, w["e"])))
            if we - ws < 0.04:
                continue
            slots.append([round(ws, 2), round(we, 2), min(k, ntok - 1)])
        if not slots:
            slots = [[round(a, 2), round(b, 2), ntok - 1]]
        if slots[0][0] > a:
            slots[0][0] = round(a, 2)
        if slots[-1][1] < b:
            slots[-1][1] = round(b, 2)
        res.append((round(a, 2), round(b, 2), t, slots))
    return res


def clean(text):
    """Uppercase caption text, strip trailing glue punctuation, keep ? ! ."""
    t = text.upper()
    t = re.sub(r"[,;:]+$", "", t).strip()
    t = re.sub(r"[.]+$", "", t).strip()
    t = t.replace("  ", " ")
    return t


POSSESS = {"your", "my", "his", "her", "our", "their"}


def accent_indices(tokens):
    """Pick the key phrase: the last content words (up to 2), like the reference."""
    n = len(tokens)
    picked = []
    i = n - 1
    while i >= 0 and len(picked) < 2:
        core = re.sub(r"[^a-z0-9']", "", tokens[i].lower())
        if core in STOP and core not in POSSESS:
            break
        picked.append(i)
        i -= 1
    if not picked:
        picked = [n - 1]
    return set(picked)


def wrap(tokens, font, max_w, max_lines=2):
    """Break tokens into balanced lines that fit max_w. Return lines or None."""
    probe = ImageDraw.Draw(Image.new("RGBA", (8, 8)))

    def width(s):
        return probe.textlength(s, font=font)

    def best_split(n):
        # split tokens into n consecutive lines, minimising the widest line
        m = len(tokens)
        if n == 1:
            return [" ".join(tokens)] if width(" ".join(tokens)) <= max_w else None
        if m < n:
            return None
        best, best_cost = None, None
        from itertools import combinations
        for cuts in combinations(range(1, m), n - 1):
            idx = (0,) + cuts + (m,)
            lines = [" ".join(tokens[idx[i]:idx[i + 1]]) for i in range(n)]
            ws = [width(s) for s in lines]
            if max(ws) > max_w:
                continue
            cost = max(ws) + 0.35 * min(ws)
            if best_cost is None or cost < best_cost:
                best, best_cost = lines, cost
        return best

    for n in range(1, max_lines + 1):
        lines = best_split(n)
        if lines:
            return lines
    return None


def layout(text, size, max_w, max_lines=2):
    """Fit text into lines; shrink the font if needed. Return (font, stroke, lines, size)."""
    while size >= MIN_SIZE:
        font = ImageFont.truetype(FONT, size)
        lines = wrap(text.split(), font, max_w, max_lines)
        if lines:
            return font, max(3, int(size * 0.08)), lines, size
        size -= 4
    font = ImageFont.truetype(FONT, MIN_SIZE)
    return font, max(3, int(MIN_SIZE * 0.08)), [text], MIN_SIZE


def _italicize(img, shear=ITALIC):
    """Slant the layer to the right at the top, like italic caption fonts."""
    if abs(shear) < 1e-6:
        return img
    mid_y = H * 0.5
    return img.transform(img.size, Image.AFFINE,
                         (1, shear, -shear * mid_y, 0, 1, 0), resample=Image.BICUBIC)


def draw_block(text, size, max_w, cy, accent_word=None, accent_color=None,
               color=WHITE, max_lines=2, accent_words=None, italic=False, active=None):
    """Draw centered lines with soft shadow. Return a full-frame RGBA image.

    active: token index drawn bigger and in accent_color (kinetic highlight).
    """
    if accent_words is None:
        accent_words = {accent_word} if accent_word is not None else set()
    font, stroke, lines, size = layout(text, size, max_w, max_lines)
    probe = ImageDraw.Draw(Image.new("RGBA", (8, 8)))
    asc, desc = font.getmetrics()
    line_h = asc + desc
    lead = int(line_h * 1.02)
    block_h = lead * len(lines)
    top = cy - block_h // 2

    big_size = int(round(size * 1.16))
    big_font = ImageFont.truetype(FONT, big_size)
    big_stroke = max(stroke + 1, int(big_size * 0.08))
    space_w = probe.textlength(" ", font=font)

    def word_w(wd, gi):
        if active is not None and gi == active and accent_color:
            return probe.textlength(wd, font=big_font)
        return probe.textlength(wd, font=font)

    # lay out each line with room for the bigger active word, so words never touch
    plan, gi = [], 0
    for li, line in enumerate(lines):
        words = line.split(" ")
        widths = [word_w(wd, gi + k) for k, wd in enumerate(words)]
        total = sum(widths) + space_w * max(0, len(words) - 1)
        plan.append((li, (W - total) / 2.0, words, widths))
        gi += len(words)

    shadow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    main = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ds, dm = ImageDraw.Draw(shadow), ImageDraw.Draw(main)
    drawn = 0
    for li, x0, words, widths in plan:
        y = top + li * lead
        x = x0
        for wd, ww in zip(words, widths):
            fill = color
            if drawn in accent_words and accent_color:
                fill = accent_color
            if active is not None and drawn == active and accent_color:
                # active word pops bigger and turns bright, like viral captions
                cx = x + ww / 2.0
                base_y = y + asc
                ds.text((cx, base_y + int(size * 0.09)), wd, font=big_font, anchor="ms",
                        fill=(0, 0, 0, 230), stroke_width=big_stroke,
                        stroke_fill=(0, 0, 0, 230))
                dm.text((cx, base_y), wd, font=big_font, anchor="ms",
                        fill=(accent_color + (255,)), stroke_width=big_stroke,
                        stroke_fill=(0, 0, 0, 235))
            else:
                dm.text((x, y), wd, font=font, fill=(fill + (255,)),
                        stroke_width=stroke, stroke_fill=(0, 0, 0, 235))
                ds.text((x, y + int(size * 0.09)), wd, font=font, fill=(0, 0, 0, 230),
                        stroke_width=stroke, stroke_fill=(0, 0, 0, 230))
            drawn += 1
            x += ww + space_w

    shadow = shadow.filter(ImageFilter.GaussianBlur(max(6, size // 14)))
    if italic:
        shadow = _italicize(shadow)
        main = _italicize(main)
    out = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    out.alpha_composite(shadow)
    out.alpha_composite(main)
    return out


def render_caption(text, idx, cy, max_w, base_size, max_lines=2, active=None):
    """One caption image: white upright text, last key word colored like the reference."""
    tokens = text.split()
    pick = len(tokens) - 1
    for i in range(len(tokens) - 1, -1, -1):
        core = re.sub(r"[^a-z0-9']", "", tokens[i].lower())
        if core and core not in STOP:
            pick = i
            break
    color = ACCENT_COLORS[idx % len(ACCENT_COLORS)]
    return draw_block(text, base_size, max_w, cy, max_lines=max_lines,
                      accent_words={pick}, accent_color=color, italic=False)


def build(clip, pngs, dur, src=None, out=None, pngs_root=None, crf=20, preset="medium"):
    folder = os.path.join(pngs_root or PNGS, clip)
    os.makedirs(folder, exist_ok=True)
    for name in os.listdir(folder):
        os.remove(os.path.join(folder, name))
    files = []
    for i, (img, a, b, label) in enumerate(pngs):
        p = os.path.join(folder, "%03d.png" % i)
        img.save(p)
        files.append((p, a, b, label))

    src = src or os.path.join(PLAIN, clip + ".mp4")
    dst = out or os.path.join(CLIPS, clip + ".mp4")
    tmp = os.path.join(os.path.dirname(dst), ".tmp_" + os.path.basename(dst))
    cmd = [FF, "-nostdin", "-loglevel", "error", "-y", "-i", src]
    for p, _, _, _ in files:
        cmd += ["-i", p]
    parts, last = [], "[0:v]"
    for i, (_, a, b, _) in enumerate(files, start=1):
        out = "[v%d]" % i if i < len(files) else "[vout]"
        parts.append("%s[%d:v]overlay=0:0:enable='between(t,%.3f,%.3f)'%s" % (last, i, a, b - 0.01, out))
        last = out
    if not parts:
        parts = ["[0:v]copy[vout]"]
    cmd += ["-filter_complex_threads", "1", "-filter_complex", ";".join(parts), "-map", "[vout]", "-map", "0:a?",
            "-c:v", "libx264", "-preset", preset, "-crf", str(crf),
            "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart", tmp]
    subprocess.run(cmd, check=True)
    os.replace(tmp, dst)
    print("captions:", clip, len(files), "blocks", flush=True)
    return files


def main():
    only = os.environ.get("ONLY")
    index = []
    names = sorted(n for n in os.listdir(ASR) if n.endswith(".json"))
    for name in names:
        clip = name[:-5]
        if only and clip not in only.split(","):
            continue
        words = json.load(open(os.path.join(ASR, name)))
        src = os.path.join(PLAIN, clip + ".mp4")
        dur = float(subprocess.check_output([FF.replace("ffmpeg", "ffprobe"), "-v", "error",
              "-show_entries", "format=duration", "-of", "csv=p=0", src]).decode().strip() or 30.0)
        caps = chunks_of(words, dur)
        pngs, events = [], []
        for i, (a, b, text, slots) in enumerate(caps):
            shown = clean(text)
            if not shown:
                continue
            ntok = len(shown.split())
            for ws, we, wi in slots:
                img = render_caption(shown, i, TEXT_CY, MAX_W, SIZE,
                                     active=min(wi, ntok - 1))
                pngs.append((img, ws, we, shown))
            events.append((a, b, "CAP", shown, "%02d" % (i % len(ACCENTS))))
        ctx = CONTEXT.get(clip)
        if ctx:
            ctext, ca, cb = ctx
            ca = max(0.0, ca)
            cb = min(cb, dur)
            if cb - ca > 0.5:
                cimg = draw_block(ctext, CTX_SIZE, MAX_W, CTX_CY,
                                  accent_word=None, color=CTX_COLORS[len(index) % len(CTX_COLORS)])
                pngs.append((cimg, ca, cb, ctext))
                events.append((ca, cb, "CTX", ctext, "ctx"))
        pngs.sort(key=lambda x: x[1])
        build(clip, pngs, dur)
        index.append((clip, events))

    if not only:
        with open(os.path.join(CLIPS, "subtitles.txt"), "w") as f:
            for clip, events in index:
                f.write("== %s.mp4\n" % clip)
                for a, b, kind, text, _ in sorted(events):
                    f.write("%6.2f %6.2f  %-3s %s\n" % (a, b, kind, text))
                f.write("\n")


if __name__ == "__main__":
    main()
