#!/usr/bin/env python3
"""Pick the busiest moments of a video by audio energy.

Usage: python3 scripts/find_highlights.py VIDEO [--count N] [--length S] [--out FILE]

Writes a clip list ready for scripts/make_clips.sh:
    START END NAME
Output shows a score per clip so you can judge the picks.
"""
import argparse
import array
import math
import subprocess
import sys

RATE = 8000  # low rate is enough to see loud and quiet parts
STEP = 0.5  # seconds per energy window


def read_pcm(path):
    cmd = [
        "ffmpeg", "-nostdin", "-v", "error", "-i", path,
        "-ac", "1", "-ar", str(RATE), "-f", "s16le", "-",
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE)
    if proc.returncode != 0 or not proc.stdout:
        sys.exit("ffmpeg could not read audio from " + path)
    return array.array("h", proc.stdout)


def envelope(pcm):
    n = int(RATE * STEP)
    out = []
    for i in range(0, len(pcm) - n + 1, n):
        block = pcm[i:i + n]
        s = 0
        for v in block:
            s += v * v
        out.append(math.sqrt(s / n))
    return out


def pick(env, count, length):
    win = max(1, int(round(length / STEP)))
    if win >= len(env):
        return [(0.0, len(env) * STEP, float(sum(env)))]
    # moving sum of energy for every possible start
    score = []
    run = sum(env[:win])
    score.append(run)
    for i in range(win, len(env)):
        run += env[i] - env[i - win]
        score.append(run)
    order = sorted(range(len(score)), key=lambda i: score[i], reverse=True)
    chosen = []
    for i in order:
        start = i * STEP
        end = start + win * STEP
        if any(start < c[1] and end > c[0] for c in chosen):
            continue
        chosen.append((start, end))
        if len(chosen) >= count:
            break
    chosen.sort(key=lambda c: c[0])
    return chosen


def hhmmss(t):
    t = int(round(t))
    return "%d:%02d:%02d" % (t // 3600, (t % 3600) // 60, t % 60)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("video")
    ap.add_argument("--count", type=int, default=10)
    ap.add_argument("--length", type=float, default=30.0)
    ap.add_argument("--out", default="cliplist.txt")
    a = ap.parse_args()

    env = envelope(read_pcm(a.video))
    if not env:
        sys.exit("no audio found in " + a.video)
    picks = pick(env, a.count, a.length)

    lines = []
    for i, (start, end) in enumerate(picks, 1):
        lines.append("%s %s clip%02d" % (hhmmss(start), hhmmss(end), i))
    with open(a.out, "w") as f:
        f.write("\n".join(lines) + "\n")

    print("top energy: %.0f   quietest: %.0f" % (max(env), min(env)))
    for line in lines:
        print("  " + line)
    print("wrote " + a.out)


if __name__ == "__main__":
    main()
