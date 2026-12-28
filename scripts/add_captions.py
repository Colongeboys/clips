#!/usr/bin/env python3
"""Add a short text caption at the top of each clip.

Captions are scene titles picked from the video frames. They are not
a transcript of the speech.
"""
import os
import subprocess
import sys

from PIL import Image, ImageDraw, ImageFont

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLIPS = os.path.join(ROOT, "clips")
FONT = "/tmp/cap/Inter.ttf"

CAPTIONS = {
    "clip01.mp4": "THE CREW HITS THE MALL",
    "clip02.mp4": "ARMAN CHECKS THE RACKS",
    "clip03.mp4": "N3ON AND NINA TALK FITS",
    "clip04.mp4": "DENIM JACKET CHECK",
    "clip05.mp4": "THE CREW WEIGHS IN",
    "clip06.mp4": "PHONE CHECK IN THE AISLE",
    "clip07.mp4": "WHITE TEE TALK",
    "clip08.mp4": "POSING FOR THE CAMERA",
    "clip09.mp4": "LAST LOOK AROUND",
}

W, H = 1080, 1920
TOP_Y = 150          # first line of text
MAX_TEXT_W = 920


def load_font(size):
    f = ImageFont.truetype(FONT, size)
    try:
        f.set_variation_by_name("Bold")
    except Exception:
        try:
            f.set_variation_by_axes([size, 700])
        except Exception:
            pass
    return f


def make_overlay(text, path):
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    size = 64
    font = load_font(size)
    while size > 36 and d.textlength(text, font=font) > MAX_TEXT_W:
        size -= 2
        font = load_font(size)

    tw = d.textlength(text, font=font)
    pad_x, pad_y = 30, 20
    left = (W - tw) / 2 - pad_x
    right = (W + tw) / 2 + pad_x
    top = TOP_Y - pad_y
    bottom = TOP_Y + size + pad_y + 6

    d.rounded_rectangle([left, top, right, bottom], radius=18,
                        fill=(0, 0, 0, 165))
    d.text(((W - tw) / 2, TOP_Y), text, font=font, fill=(255, 255, 255, 255),
           stroke_width=2, stroke_fill=(0, 0, 0, 160))
    img.save(path)


def main():
    ff = os.environ.get("FF") or os.path.join(os.path.expanduser("~"), "bin", "ffmpeg")
    os.makedirs("/tmp/cap/png", exist_ok=True)
    for name, text in CAPTIONS.items():
        src = os.path.join(CLIPS, name)
        png = "/tmp/cap/png/" + name + ".png"
        make_overlay(text, png)
        tmp = os.path.join(CLIPS, ".tmp_" + name)
        cmd = [
            ff, "-nostdin", "-loglevel", "error", "-y",
            "-i", src, "-i", png,
            "-filter_complex", "[0:v][1:v]overlay=0:0:format=auto",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
            "-pix_fmt", "yuv420p", "-c:a", "copy",
            "-movflags", "+faststart", tmp,
        ]
        subprocess.run(cmd, check=True)
        os.replace(tmp, src)
        print("caption:", name, "->", text)


if __name__ == "__main__":
    sys.exit(main())
