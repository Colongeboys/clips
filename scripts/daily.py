#!/usr/bin/env python3
"""Make today's clips and put them on the site.

1. Find new long videos from the channels in channels.txt (RSS feed + video list).
2. Download them (yt-dlp), scan loud moments and transcribe them with whisper.
3. Score every 9-28 s window by YouTube's replay popularity, loudness, speech, hype words.
4. Keep the best N (default 100) from all videos, cut them vertical with a
   blurred background, burn the reference-style captions in, put a ducked
   royalty-free music bed under the speech (music/*.mp3), write metadata.
5. Upload the clips to the site storage and publish the ranked list.
   The worker deletes every clip of earlier days.

Use:  python3 scripts/daily.py --count 100 --upload
Env:  UPLOAD_TOKEN  site upload token (needed for --upload)
      YT_PROXY      optional HTTP proxy for YouTube downloads
      YT_COOKIES    optional cookies.txt content for YouTube
"""
import argparse
import datetime
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import wave
import xml.etree.ElementTree as ET
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import tiktok

FF = os.environ.get("FF") or os.path.join(os.path.expanduser("~"), "bin", "ffmpeg")
if not os.path.exists(FF):
    FF = shutil.which("ffmpeg") or "ffmpeg"
FP = FF[:-6] + "ffprobe" if FF.endswith("ffmpeg") else (shutil.which("ffprobe") or "ffprobe")
YTDLP = os.environ.get("YTDLP") or os.path.join(os.path.expanduser("~"), "bin", "yt-dlp")
if not os.path.exists(YTDLP):
    YTDLP = shutil.which("yt-dlp") or "yt-dlp"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
NS = {"a": "http://www.w3.org/2005/Atom",
      "yt": "http://www.youtube.com/xml/schemas/2015",
      "media": "http://search.yahoo.com/mrss/"}

HYPE = re.compile(
    r"\b(no way|what the|oh my|oh my god|bro|stop|wait|let'?s go|impossible|insane|crazy|"
    r"literally|never|actually|record|world|win|won|beats?|beat|beaten|lost|fastest|strongest|"
    r"biggest|scared|afraid|dying|dead|chicken|money|million|thousand|hundred|please|help|"
    r"why|how|what|whoa|holy|damn|dude|guys|chat|look|watch this|check this|can'?t|cannot|"
    r"don'?t|didn'?t|are you|is that|no|yes|let'?s|oh)\b", re.I)


# ---------------------------------------------------------------- http helpers
def http_get(url, timeout=30):
    req = urllib.request.Request(url, headers={"user-agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def api(url, token=None, data=None, method=None, headers=None, timeout=120):
    h = {"user-agent": "clips-daily/1.0"}
    if token:
        h["authorization"] = "Bearer " + token
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


# ------------------------------------------------------------------ discovery
def load_channels(path):
    out = []
    with open(path) as f:
        for line in f:
            line = line.split("#")[0].strip()
            if not line:
                continue
            parts = line.split()
            handle = parts[0]
            chan_id = parts[1] if len(parts) > 1 else ""
            out.append({"handle": handle, "id": chan_id})
    return out


def rss_videos(chan_id):
    """Newest uploads from the channel feed: id, title, published, views, shorts."""
    raw = http_get("https://www.youtube.com/feeds/videos.xml?channel_id=" + chan_id)
    root = ET.fromstring(raw)
    out = []
    for e in root.findall("a:entry", NS):
        vid = e.findtext("yt:videoId", "", NS)
        title = e.findtext("a:title", "", NS)
        pub = e.findtext("a:published", "", NS)
        link = e.find("a:link", NS)
        href = link.get("href", "") if link is not None else ""
        stats = e.find("media:group/media:community/media:statistics", NS)
        views = int(stats.get("views", "0")) if stats is not None else 0
        if not vid or not pub:
            continue
        out.append({"id": vid, "title": title, "published": pub[:10], "views": views,
                    "shorts": "/shorts/" in href})
    return out


def flat_videos(handle, limit=30):
    """Recent long videos of a channel with duration: id -> duration (s), newest first."""
    cmd = [YTDLP, "--flat-playlist", "--no-warnings", "--socket-timeout", "20",
           "--js-runtimes", "node",
           "--playlist-end", str(limit), "--print", "%(id)s|%(duration)s",
           "https://www.youtube.com/" + handle + "/videos"]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        return {}
    out = {}
    for line in p.stdout.splitlines():
        parts = line.strip().split("|")
        if len(parts) != 2 or not parts[0]:
            continue
        try:
            dur = float(parts[1])
        except ValueError:
            continue
        out[parts[0]] = dur
    return out


def flat_streams(handle, limit=30):
    """Recent past live streams of a channel with duration: id -> duration (s)."""
    cmd = [YTDLP, "--flat-playlist", "--no-warnings", "--socket-timeout", "20",
           "--js-runtimes", "node",
           "--playlist-end", str(limit), "--print", "%(id)s|%(duration)s",
           "https://www.youtube.com/" + handle + "/streams"]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        return {}
    out = {}
    for line in p.stdout.splitlines():
        parts = line.strip().split("|")
        if len(parts) != 2 or not parts[0]:
            continue
        try:
            dur = float(parts[1])
        except ValueError:
            continue
        out[parts[0]] = dur
    return out


def discover(args, seen):
    today = datetime.date.fromisoformat(args.day)
    oldest = today - datetime.timedelta(days=args.max_age_days)
    channels = load_channels(args.channels)
    cands = {}

    def one(ch):
        try:
            feed = rss_videos(ch["id"]) if ch["id"] else []
            durs = flat_videos(ch["handle"])
            stream_ids = set()
            # streamers also have a "streams" tab with past live streams
            try:
                for sid, sdur in flat_streams(ch["handle"]).items():
                    durs[sid] = sdur
                    stream_ids.add(sid)
            except Exception:  # noqa: BLE001
                pass
        except Exception as e:  # noqa: BLE001
            print("discover %s failed: %s" % (ch["handle"], e), flush=True)
            return ch["handle"], []
        # Only viral videos: 1M+ views, or 250k+ views and at least 2x the
        # channel's own usual (median) view count.
        seen_views = sorted(v["views"] for v in feed if v["views"] > 0)
        med = seen_views[len(seen_views) // 2] if seen_views else 0
        gate = max(args.min_views, args.min_perf * med)
        rows = []
        for v in feed:
            if v["shorts"] or v["id"] not in durs:
                continue
            dur = durs[v["id"]]
            is_stream = v["id"] in stream_ids
            max_dur = (args.max_stream_minutes if is_stream else args.max_video_minutes) * 60
            if dur < 240 or dur > max_dur:
                continue
            try:
                pub = datetime.date.fromisoformat(v["published"])
            except ValueError:
                continue
            if pub < oldest:
                continue
            if v["views"] < gate and v["views"] < args.viral_views:
                continue
            rows.append(dict(v, handle=ch["handle"], duration=dur, date=pub,
                             perf=round(v["views"] / float(med or 1), 2),
                             seen=v["id"] in seen, seen_day=seen.get(v["id"], ""),
                             stream=is_stream))
        return ch["handle"], rows

    with ThreadPoolExecutor(max_workers=6) as ex:
        for handle, rows in ex.map(one, channels):
            cands[handle] = rows

    # round robin: one video from each channel, then a second one, and so on
    picked, total_s, used_ids, used_ch = [], 0.0, set(), {}
    limit_s = args.max_source_minutes * 60
    while len(picked) < args.max_videos:
        added = False
        for ch in channels:
            h = ch["handle"]
            if used_ch.get(h, 0) >= args.max_per_channel:
                continue
            pool = [v for v in cands.get(h, []) if v["id"] not in used_ids]
            if not pool:
                continue
            # new videos first; reuse old ones only when a channel has no new ones.
            # Within a channel, take the videos that did best on YouTube first.
            pool.sort(key=lambda v: (v["seen"], -v.get("perf", 0), v.get("seen_day", "")))
            v = pool[0]
            if total_s + v["duration"] > limit_s and picked:
                continue
            picked.append(v)
            used_ids.add(v["id"])
            used_ch[h] = used_ch.get(h, 0) + 1
            total_s += v["duration"]
            added = True
            if len(picked) >= args.max_videos:
                break
        if not added:
            break
    for v in picked:
        kind = "STREAM" if v.get("stream") else "video"
        print("source: %s  %s  %s  %d:%02d  views %d  (%.1fx channel median)  [%s]  %s" % (
            v["handle"], v["id"], v["published"], int(v["duration"]) // 60,
            int(v["duration"]) % 60, v.get("views", 0), v.get("perf", 0), kind, v["title"]), flush=True)
    return picked, sum(v["duration"] for v in picked)


# ------------------------------------------------------------------- download
PROXY_URLS = [
    "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt",
    "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt",
    "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/protocols/http/data.txt",
]
_PROXIES = None


def load_proxies():
    """Public HTTP proxies: env YT_PROXY, proxies.txt, then fresh public lists."""
    global _PROXIES
    if _PROXIES is not None:
        return _PROXIES
    out = []
    for p in re.split(r"[,\s]+", os.environ.get("YT_PROXY", "")):
        if p:
            out.append(p)
    local = os.path.join(ROOT, "proxies.txt")
    if os.path.exists(local):
        with open(local) as f:
            out += [l.strip() for l in f if l.strip() and not l.startswith("#")]
    for url in PROXY_URLS:
        try:
            raw = http_get(url, timeout=15).decode("utf-8", "replace")
            out += [l.strip() for l in raw.splitlines() if l.strip() and not l.startswith("#")]
        except Exception:  # noqa: BLE001
            pass
    seen, res = set(), []
    for p in out:
        p = p.replace("https://", "").replace("http://", "").strip().strip("/")
        if p and ":" in p and p not in seen:
            seen.add(p)
            res.append(p)
    _PROXIES = res
    print("proxy pool: %d" % len(res), flush=True)
    return res


def _download_once(video, folder, dest, proxy, cookies, timeout):
    tmp = dest + ".part.mp4"
    if os.path.exists(tmp):
        os.remove(tmp)
    cmd = [YTDLP, "--no-playlist", "--no-warnings", "--newline",
           "--retries", "2", "--fragment-retries", "3", "--socket-timeout", "15",
           "--js-runtimes", "node", "--concurrent-fragments", "4",
           "-f", "bv*[height<=1080][ext=mp4]+ba[ext=m4a]/bv*[height<=1080]+ba/b[height<=1080]/b",
           "--write-info-json", "--merge-output-format", "mp4", "-o", tmp,
           "https://www.youtube.com/watch?v=" + video["id"]]
    if proxy:
        cmd[1:1] = ["--proxy", proxy if "://" in proxy else "http://" + proxy]
    if cookies:
        cmd[1:1] = ["--cookies", cookies]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        if os.path.exists(tmp):
            os.remove(tmp)
        return False, "timeout after %ds" % timeout
    if p.returncode == 0 and os.path.exists(tmp) and os.path.getsize(tmp) > 200000:
        os.replace(tmp, dest)
        # yt-dlp names the info json either <tmp>.info.json or, when it merges
        # streams, <tmp without .mp4>.info.json. Find it and move it to dest.
        cands = [tmp + ".info.json", dest + ".info.json"]
        if tmp.endswith(".mp4"):
            cands.append(tmp[:-4] + ".info.json")
        for info in cands:
            if os.path.exists(info):
                try:
                    os.replace(info, dest + ".info.json")
                except OSError:
                    pass
                break
        return True, ""
    err = (p.stderr or p.stdout or "").strip().splitlines()
    err = err[-1] if err else "yt-dlp failed"
    if os.path.exists(tmp):
        os.remove(tmp)
    return False, err


def _proxy_ok(proxy, video_id, timeout=8):
    """Quick check: can this proxy read YouTube metadata for the video?"""
    cmd = [YTDLP, "--proxy", proxy if "://" in proxy else "http://" + proxy,
           "--js-runtimes", "node", "--skip-download", "--no-warnings", "--print", "%(id)s",
           "https://www.youtube.com/watch?v=" + video_id]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode == 0 and video_id in (p.stdout or "")
    except subprocess.TimeoutExpired:
        return False


def working_proxies(video_id, want=3, limit=40):
    """Check proxies in parallel and return the first few that work."""
    pool = load_proxies()[:limit]
    good = []
    with ThreadPoolExecutor(max_workers=10) as ex:
        futs = {ex.submit(_proxy_ok, px, video_id, 35): px for px in pool}
        try:
            for fut in as_completed(futs, timeout=55):
                if not fut.cancelled() and fut.exception() is None and fut.result():
                    good.append(futs[fut])
                    if len(good) >= want:
                        break
        except Exception:  # noqa: BLE001
            pass
        for f in futs:
            f.cancel()
    return good


def download(video, work, proxy, cookies):
    folder = os.path.join(work, "src")
    os.makedirs(folder, exist_ok=True)
    dest = os.path.join(folder, video["id"] + ".mp4")
    if os.path.exists(dest) and os.path.getsize(dest) > 200000:
        return dest
    err = ""
    for attempt in range(2):
        ok, err = _download_once(video, folder, dest, proxy, cookies, 1800)
        if ok:
            return dest
        time.sleep(3)
    # Restricted Mode is on for the burner account and cannot be turned off.
    # YouTube applies that filter to the account cookies, not to anonymous
    # requests, so retry without cookies: first direct, then via public proxies.
    low = (err or "").lower()
    if cookies or "restrict" in low or "bot" in low or "unavailable" in low:
        print("retry %s without cookies: %s" % (video["id"], (err or "")[-120:]), flush=True)
        ok, e2 = _download_once(video, folder, dest, None, None, 900)
        if ok:
            return dest
        for px in working_proxies(video["id"]):
            ok, e2 = _download_once(video, folder, dest, px, None, 1800)
            if ok:
                print("  %s downloaded via proxy %s" % (video["id"], px), flush=True)
                return dest
        err = (err + " | proxy fallback: " + str(e2 or "no proxy worked"))[:400]
    raise RuntimeError("download failed for %s: %s" % (video["id"], err))


# ---------------------------------------------------------------- audio + ASR
def envelope(path, step=0.5, rate=8000):
    p = subprocess.run([FF, "-nostdin", "-v", "error", "-i", path, "-vn", "-ac", "1",
                        "-ar", str(rate), "-f", "s16le", "-"], stdout=subprocess.PIPE, check=True)
    a = np.frombuffer(p.stdout, dtype=np.int16).astype(np.float32) / 32768.0
    n = int(rate * step)
    m = len(a) // n
    if m == 0:
        return np.zeros(0, dtype=np.float32)
    return np.sqrt((a[:m * n].reshape(m, n) ** 2).mean(axis=1))


def replay_curve(heat, n, step=0.5):
    """YouTube 'most replayed' popularity per step (0..1), from the yt-dlp heatmap."""
    out = np.zeros(max(0, n), dtype=np.float32)
    if not heat or n <= 0:
        return out
    for b in heat:
        try:
            s, e, val = float(b["start_time"]), float(b["end_time"]), float(b["value"])
        except (KeyError, TypeError, ValueError):
            continue
        a = max(0, min(n, int(round(s / step))))
        z = max(0, min(n, int(round(e / step))))
        if z > a:
            np.maximum(out[a:z], val, out=out[a:z])
    return out


def pick_hotspots(env, count, step=0.5, win_s=30.0, skip_head=10.0, skip_tail=8.0, heat=None):
    win = int(round(win_s / step))
    total = len(env) * step
    if len(env) < win + 4 or total < win_s + skip_head + skip_tail + 4:
        return [skip_head] if total > skip_head + 10 else []
    c = np.concatenate([[0.0], np.cumsum(env, dtype=np.float64)])
    sums = c[win:] - c[:-win]
    starts = np.arange(len(sums)) * step
    ok = (starts >= skip_head) & (starts <= total - win_s - skip_tail)
    idx = np.where(ok)[0]
    if len(idx) == 0:
        return []
    weight = sums[idx]
    heatmap = replay_curve(heat, len(env), step)
    if len(heatmap) == len(env) and heatmap.max() > 0:
        hc = np.concatenate([[0.0], np.cumsum(heatmap, dtype=np.float64)])
        hsum = (hc[win:] - hc[:-win])[idx]
        sw = sums[idx]
        # mostly follow YouTube's replay graph, with loudness as a tie-breaker
        weight = (0.2 * (sw / sw.max() if sw.max() > 0 else sw)
                  + 0.8 * (hsum / hsum.max() if hsum.max() > 0 else hsum))
    order = idx[np.argsort(-weight)]
    chosen = []
    for i in order:
        s = float(i * step)
        if any(s < c0 + win_s and s + win_s > c0 for c0 in chosen):
            continue
        chosen.append(s)
        if len(chosen) >= count:
            break
    return sorted(chosen)


_MODELS = {}


def get_model(name, threads):
    key = (name, threads)
    if key not in _MODELS:
        from faster_whisper import WhisperModel
        _MODELS[key] = WhisperModel(name, device="cpu", compute_type="int8", cpu_threads=threads)
    return _MODELS[key]


def wav16(path, start, dur, out_wav):
    subprocess.run([FF, "-nostdin", "-loglevel", "error", "-y", "-ss", "%.3f" % start,
                    "-t", "%.3f" % dur, "-i", path, "-vn", "-ac", "1", "-ar", "16000",
                    "-f", "wav", out_wav], check=True)
    with wave.open(out_wav, "rb") as w:
        data = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    return data


def scan_video(job):
    """Find loud spots in one video and transcribe them. Runs in a worker process."""
    path = job["path"]
    env = envelope(path)
    starts = pick_hotspots(env, job["hotspots"], heat=job.get("heat"))
    model = get_model(job["model"], job["threads"])
    os.makedirs(job["asr_dir"], exist_ok=True)
    windows = []
    for st in starts:
        cache = os.path.join(job["asr_dir"], "%s_%04d.json" % (job["id"], int(st)))
        if os.path.exists(cache):
            try:
                words = json.load(open(cache))
            except Exception:  # noqa: BLE001
                words = None
        else:
            words = None
        if words is None:
            wav = cache[:-5] + ".wav"
            audio = wav16(path, st, 30.0, wav)
            segs, _ = model.transcribe(
                audio, language="en", beam_size=5, vad_filter=True,
                vad_parameters={"min_silence_duration_ms": 350},
                condition_on_previous_text=False, word_timestamps=True)
            words = []
            for s in segs:
                for w in (s.words or []):
                    t = w.word.strip()
                    if t and w.end > w.start:
                        words.append({"t": t, "s": round(st + float(w.start), 2),
                                      "e": round(st + float(w.end), 2)})
            with open(cache, "w") as f:
                json.dump(words, f)
            if os.path.exists(wav):
                os.remove(wav)
        windows.append({"start": st, "words": words})
        print("  asr %s @%ds: %d words" % (job["id"], int(st), len(words)), flush=True)
    med = float(np.median(env)) if len(env) else 0.0
    mx = float(env.max()) if len(env) else 0.0
    heat = job.get("heat") or []
    replay = replay_curve(heat, len(env))
    return {"id": job["id"], "windows": windows, "median": med, "max": mx,
            "env": [round(float(x), 5) for x in env],
            "replay": [round(float(x), 4) for x in replay]}


# ------------------------------------------------------------------- scoring
def sentences(words, max_gap=0.8):
    out, cur = [], []
    for i, w in enumerate(words):
        cur.append(w)
        nxt = words[i + 1] if i + 1 < len(words) else None
        ended = bool(w["t"]) and w["t"][-1] in ".!?"
        if nxt is None or nxt["s"] - w["e"] > max_gap or (ended and nxt["s"] - w["e"] > 0.25):
            out.append(cur)
            cur = []
    if cur:
        out.append(cur)
    return out


def hotspot_candidates(hs, min_len, max_len):
    words = hs["words"]
    if len(words) < 8:
        return []
    h0, h1 = hs["start"], hs["start"] + 30.0
    spans = []
    for s in sentences(words):
        spans.append((s[0]["s"], s[-1]["e"], " ".join(w["t"] for w in s)))
    out = []
    for i in range(len(spans)):
        start = max(h0, spans[i][0] - 0.2)
        j = i
        while (j + 1 < len(spans) and spans[j + 1][1] - start <= max_len
               and spans[j + 1][0] - spans[j][1] < 2.5):
            j += 1
        end = min(h1, spans[j][1] + 0.45)
        dur = end - start
        if dur < min_len or dur > max_len + 0.6:
            continue
        out.append({"start": round(start, 2), "end": round(end, 2),
                    "text": " ".join(spans[k][2] for k in range(i, j + 1))})
    return out


def score_candidate(c, env, med, env_max, step=0.5, rep=1.0, views=0):
    a = max(0, int(c["start"] / step))
    b = max(a + 1, int(c["end"] / step))
    seg = env[a:b]
    if len(seg) == 0 or med <= 1e-6:
        return 0.0
    loud = float(seg.mean() / med)
    peak = float(seg.max() / med)
    text = c["text"]
    words = re.findall(r"[A-Za-z0-9']+", text)
    dur = max(0.5, c["end"] - c["start"])
    wps = len(words) / dur
    if len(words) < 8 or wps < 0.7:
        return 0.0
    hype = len(HYPE.findall(text))
    excl = min(text.count("!") + text.count("?"), 4)
    hot = 1.0 if env_max > 1e-6 and float(seg.max()) >= 0.97 * env_max else 0.0
    # bigger viral videos rank higher: 100k views = 0, 1M = 1, 10M = 2
    viral = min(2.0, max(0.0, math.log10(max(views, 1) / 1e5)))
    score = (1.5 * math.log1p(min(loud, 12.0)) + 0.7 * math.log1p(min(peak, 20.0))
             + 0.8 * min(wps, 3.0) + 0.35 * excl + 0.5 * min(hype, 6) + 0.5 * hot
             + 3.0 * rep + 1.0 * viral
             - 0.02 * max(0.0, dur - 22.0))
    c.update({"score": round(score, 3), "loud": round(loud, 2), "peak": round(peak, 2),
              "hype": hype, "wps": round(wps, 2), "replay": round(rep, 2)})
    return score


def pick_moments(scans, videos, args):
    by_id = {v["id"]: v for v in videos}
    per_video = []
    n_heat = 0
    for sc in scans:
        v = by_id[sc["id"]]
        env = np.array(sc["env"], dtype=np.float32)
        rep_curve = np.array(sc.get("replay") or [], dtype=np.float32)
        rep_max = float(rep_curve.max()) if len(rep_curve) else 0.0
        if rep_max <= 0:
            # Without YouTube's replay graph we cannot prove the moment did well.
            print("skip source %s (%s): no replay graph" % (v["id"], v["handle"]), flush=True)
            continue
        n_heat += 1
        cands = []
        for hs in sc["windows"]:
            for c in hotspot_candidates(hs, args.min_len, args.max_len):
                # YouTube normalises the replay graph to 0..1 (1 = hottest part).
                # rep = average replay level over this moment.
                a = max(0, int(c["start"] / 0.5))
                b = max(a + 1, min(len(rep_curve), int(c["end"] / 0.5)))
                seg = rep_curve[a:b]
                rep = min(1.0, float(seg.mean())) if len(seg) else 0.0
                if score_candidate(c, env, sc["median"], sc["max"], rep=rep,
                                   views=v.get("views", 0)) > 0:
                    cands.append(c)
        cands.sort(key=lambda c: -c["score"])
        per_video.append((v, cands))
    print("replay graph available for %d/%d sources" % (n_heat, len(scans)), flush=True)

    face_cache = {}

    def face_ok(v, c):
        """A clip needs a visible face, like the reference clips."""
        key = (v["id"], c["start"], c["end"])
        if key not in face_cache:
            path = v.get("path")
            span = max(0.5, (c["end"] - c["start"]) / 4.0)
            face_cache[key] = bool(path and face_track(path, c["start"], c["end"], step=span))
        return face_cache[key]

    def build(floor):
        all_c = []
        for v, cands in per_video:
            chosen, seen_text = [], set()
            for c in cands:
                if c["replay"] < floor:
                    continue
                if not face_ok(v, c):
                    continue
                key = re.sub(r"[^a-z0-9]+", " ", c["text"].lower()).strip()
                if key in seen_text:
                    continue
                if any(c["start"] < o["end"] - 0.3 and c["end"] > o["start"] + 0.3 for o in chosen):
                    continue
                chosen.append(c)
                seen_text.add(key)
                if len(chosen) >= args.max_per_video:
                    break
            for c in chosen:
                c.update({"id": v["id"], "handle": v["handle"], "title": v["title"],
                          "views": v["views"], "published": v["published"],
                          "perf": v.get("perf", 0)})
                all_c.append(c)
        all_c.sort(key=lambda c: -c["score"])
        # keep the best, with a per-channel cap so many creators show up
        out, per_ch = [], {}
        for c in all_c:
            h = c["handle"]
            if per_ch.get(h, 0) >= args.max_per_channel_clips:
                continue
            out.append(c)
            per_ch[h] = per_ch.get(h, 0) + 1
            if len(out) >= args.count:
                break
        return all_c, out, per_ch

    # Only moments in parts that people replayed on YouTube. If that gives
    # too few clips, lower the bar once, but never to zero: keep fewer clips
    # instead of using moments that did not do well.
    floors = [args.min_replay, max(0.25, args.min_replay / 2.0)]
    floors = [f for i, f in enumerate(floors) if i == 0 or f != floors[i - 1]]
    for floor in floors:
        all_c, out, per_ch = build(floor)
        if len(out) >= args.count or floor == floors[-1]:
            break
    print("moments: %d candidates, kept %d from %d sources, replay floor %.2f, channels: %s" % (
        len(all_c), len(out), len({c["id"] for c in out}), floor,
        ", ".join("%s %d" % kv for kv in sorted(per_ch.items()))), flush=True)
    return out


# ------------------------------------------------------------- smart framing
FACE_MODEL = os.environ.get("FACE_MODEL") or os.path.join(
    ROOT, "models", "face_detection_yunet_2023mar.onnx")
_FACE_DET = None


def _face_detector():
    global _FACE_DET
    if _FACE_DET is None:
        try:
            import cv2
            if not os.path.exists(FACE_MODEL):
                _FACE_DET = False
            else:
                _FACE_DET = cv2.FaceDetectorYN.create(FACE_MODEL, "", (640, 360), 0.6, 0.3, 5000)
        except Exception:  # noqa: BLE001
            _FACE_DET = False
    return _FACE_DET or None


def detect_faces(frame):
    """Faces in a BGR frame: list of (x, y, w, h)."""
    import cv2
    det = _face_detector()
    if det is None:
        return []
    h, w = frame.shape[:2]
    scale = min(1.0, 960.0 / max(w, h))
    im = cv2.resize(frame, (int(w * scale), int(h * scale))) if scale < 1.0 else frame
    try:
        det.setInputSize((im.shape[1], im.shape[0]))
        _, faces = det.detect(im)
    except Exception:  # noqa: BLE001
        return []
    if faces is None:
        return []
    boxes = []
    for f in faces:
        x, y, fw, fh = [float(v) / scale for v in f[:4]]
        boxes.append((int(x), int(y), int(fw), int(fh)))
    return boxes


def face_track(path, start, end, step=0.5):
    """Follow the face(s) from start to end. None if a face is not visible most of the time."""
    import cv2
    cap = cv2.VideoCapture(path)
    if not cap.isOpened():
        return None
    try:
        W = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        H = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        if W <= 0 or H <= 0:
            return None
        dur = max(0.0, end - start)
        samples = []
        t = 0.0
        while t <= dur + 1e-6:
            cap.set(cv2.CAP_PROP_POS_MSEC, (start + t) * 1000.0)
            ok, frame = cap.read()
            if not ok:
                break
            boxes = detect_faces(frame)
            if boxes:
                boxes.sort(key=lambda b: -(b[2] * b[3]))
                big = boxes[0]
                keep = [b for b in boxes if b[2] * b[3] >= 0.25 * big[2] * big[3]]
                # if the faces are far apart (e.g. a podcast table), follow the biggest one
                cxs = [b[0] + b[2] / 2.0 for b in keep]
                if max(cxs) - min(cxs) > 0.45 * H:
                    keep = [big]
                wt = sum(b[2] * b[3] for b in keep)
                cx = sum((b[0] + b[2] / 2.0) * b[2] * b[3] for b in keep) / wt
                cy = sum((b[1] + b[3] / 2.0) * b[2] * b[3] for b in keep) / wt
                samples.append((round(t, 2), cx, cy, max(b[3] for b in keep)))
            else:
                samples.append((round(t, 2), None, None, None))
            t += step
    finally:
        cap.release()
    valid = [s for s in samples if s[1] is not None]
    if len(valid) < max(2, (len(samples) + 1) // 2):
        return None
    return {"W": W, "H": H, "samples": samples}


def framing(track, dur):
    """Crop box that follows the face(s), like the reference clips (face fills the frame)."""
    W, H, samples = track["W"], track["H"], [list(s) for s in track["samples"]]
    n = len(samples)
    known = [i for i in range(n) if samples[i][1] is not None]
    for i in range(n):
        if samples[i][1] is not None:
            continue
        prev = max([k for k in known if k < i], default=None)
        nxt = min([k for k in known if k > i], default=None)
        if prev is None:
            src = samples[nxt]
        elif nxt is None:
            src = samples[prev]
        else:
            a, b = samples[prev], samples[nxt]
            u = (i - prev) / float(nxt - prev)
            src = [samples[i][0]] + [a[k] + (b[k] - a[k]) * u for k in (1, 2, 3)]
        samples[i] = [samples[i][0], src[1], src[2], src[3]]
    # smooth the path a little so the crop glides instead of jumping
    pts = []
    for i in range(n):
        lo, hi = max(0, i - 1), min(n, i + 2)
        seg = samples[lo:hi]
        pts.append([samples[i][0],
                    sum(s[1] for s in seg) / len(seg),
                    sum(s[2] for s in seg) / len(seg),
                    sum(s[3] for s in seg) / len(seg)])
    fhs = sorted(p[3] for p in pts)
    fh = fhs[len(fhs) // 2]
    ch = max(480, min(H, int(fh * 4.5)))
    ch -= ch % 2
    cw = int(round(ch * 9.0 / 16.0))
    cw -= cw % 2
    cw = max(2, min(cw, W - W % 2))
    kx, ky = [], []
    for t, cx, cy, _ in pts:
        x0 = min(max(0.0, cx - cw / 2.0), max(0.0, W - cw))
        y0 = min(max(0.0, cy - ch * 0.42), max(0.0, H - ch))
        kx.append((t, x0))
        ky.append((t, y0))
    return cw, ch, kx, ky


def _piecewise(kp):
    """ffmpeg expression for a linear path through key points (t, value)."""
    expr = "%d" % int(round(kp[-1][1]))
    for i in range(len(kp) - 2, -1, -1):
        t0, v0 = kp[i]
        t1, v1 = kp[i + 1]
        dt = max(0.01, t1 - t0)
        seg = "%d+(%d)*(t-%.2f)/%.2f" % (int(round(v0)), int(round(v1 - v0)), t0, dt)
        expr = "if(lt(t,%.2f),%s,%s)" % (t1, seg, expr)
    return expr


def smart_crop_filter(src, start, end):
    """9:16 vertical filter that follows the face(s). None when the source is not landscape."""
    try:
        probe = subprocess.run([FP, "-v", "error", "-select_streams", "v:0", "-show_entries",
                                "stream=width,height", "-of", "csv=p=0", src],
                               capture_output=True, text=True)
        parts = (probe.stdout.strip().splitlines() or [""])[0].split(",")
        sw, sh = int(parts[0]), int(parts[1])
    except Exception:  # noqa: BLE001
        return None
    if sw <= sh:
        return None
    track = face_track(src, start, end)
    if not track:
        return None
    cw, ch, kx, ky = framing(track, end - start)
    return ("[0:v]crop=%d:%d:x='%s':y='%s',scale=1080:1920:flags=lanczos,format=yuv420p[v]"
            % (cw, ch, _piecewise(kx), _piecewise(ky)))


# ------------------------------------------------------------------ rendering
def handle_slug(handle):
    return re.sub(r"[^a-z0-9]+", "", handle.lstrip("@").lower()) or "creator"


def slug(text, n=4):
    words = re.findall(r"[A-Za-z0-9]+", text.lower())
    stop = {"the", "a", "an", "to", "of", "in", "and", "is", "it", "i", "im", "that", "this",
            "you", "my", "your", "we", "he", "she", "they", "on", "for", "at", "me", "so",
            "but", "or", "do", "did", "not", "no", "what", "why", "how", "is"}
    pick = [w for w in words if w not in stop][:n] or words[:n]
    s = "-".join(pick)[:28].strip("-")
    return s or "clip"


def ctx_line(title):
    """Short quoted context line from the source video title (one line, <= 28 chars with quotes)."""
    t = re.sub(r"[#@]\S+", " ", title)
    t = re.sub(r"[^\w\s'&$%!?.,:+-]", " ", t)
    t = re.sub(r"\s+", " ", t).strip(" -|,:")
    if not t:
        return ""
    t = t.upper()
    if len(t) > 26:
        cut = t[:26]
        if " " in cut:
            cut = cut[:cut.rfind(" ")]
        t = cut.rstrip(" ,-:|")
    return '"' + t + '"'


MUSIC_DIR = os.path.join(ROOT, "music")
MUSIC_TRACKS = {
    "hype": "hype-phonk.mp3",          # loud, fast, high-energy moments (phonk)
    "trap": "trap-upbeat.mp3",         # banter, jokes, light hype (upbeat trap)
    "suspense": "suspense.mp3",        # reveals, twists, tense stories
    "emotional": "lofi-emotional.mp3",  # personal stories, soft moments
}
MUSIC_GAIN = 0.14  # music level under the voice (about -17 dB), like viral clips
SUSPENSE_RE = re.compile(
    r"\b(wait|stop|secret|reveal|scared|afraid|dead|dying|never|whoa|holy|oh my|"
    r"actually|watch|look|then|but|why|how)\b", re.I)
EMOTION_RE = re.compile(
    r"\b(love|sad|sorry|miss|cried|cry|mom|dad|mother|father|family|brother|sister|"
    r"story|lost|thank|heart|feel|hurt|happy|proud|life|dream|child|kid|home)\b", re.I)


def pick_music(c):
    """Pick the music mood of a moment from its sound and its words."""
    text = c.get("text", "")
    loud = c.get("loud", 0.0) or 0.0
    peak = c.get("peak", 0.0) or 0.0
    hype = len(HYPE.findall(text))
    excl = text.count("!") + text.count("?")
    if loud >= 2.2 or peak >= 4.0 or (hype >= 3 and excl >= 1):
        return "hype"
    if EMOTION_RE.search(text) and hype < 2:
        return "emotional"
    if SUSPENSE_RE.search(text) and excl >= 1:
        return "suspense"
    if hype >= 2 and excl >= 1:
        return "suspense"
    return "trap"


def mix_music(plain, music, out, dur, gain=MUSIC_GAIN):
    """Loop the music under the speech and duck it while someone talks."""
    af = ("[1:a]atrim=0:%.3f,asetpts=N/SR/TB,volume=%.3f,afade=t=in:d=0.25,"
          "afade=t=out:st=%.3f:d=0.6[m];"
          "[m][0:a]sidechaincompress=threshold=0.03:ratio=10:attack=8:release=280[duck];"
          "[0:a][duck]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95[aout]"
          % (dur, gain, max(0.0, dur - 0.6)))
    subprocess.run(
        [FF, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
         "-i", plain, "-stream_loop", "-1", "-i", music,
         "-filter_complex", af, "-map", "0:v", "-map", "[aout]",
         "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
         "-t", "%.3f" % dur, "-movflags", "+faststart", out], check=True)


def short_hook(text, limit=110):
    """First one or two sentences of the clip text, for the page and the title."""
    text = re.sub(r"\s+", " ", text).strip()
    parts = re.split(r"(?<=[.!?])\s+", text)
    hook = ""
    for p in parts[:2]:
        cand = (hook + " " + p).strip()
        if hook and len(cand) > limit:
            break
        hook = cand
    hook = hook.strip()
    if hook:
        hook = hook[0].upper() + hook[1:]
    if len(hook) > limit:
        cut = hook[:limit]
        if " " in cut:
            cut = cut[:cut.rfind(" ")]
        hook = cut.rstrip(" ,;:") + "..."
    return hook


def start_label(sec):
    sec = int(round(sec))
    return "%d:%02d" % (sec // 60, sec % 60)


def make_clip(job):
    """Cut one vertical clip, burn the captions in, write the mp4. Worker process."""
    import render_ref_captions as rr
    src, start, end = job["src"], job["start"], job["end"]
    dur = round(end - start, 2)
    plain_dir = os.path.join(job["work"], "plain")
    os.makedirs(plain_dir, exist_ok=True)
    plain = os.path.join(plain_dir, job["key"] + ".mp4")
    if not os.path.exists(plain):
        vf = smart_crop_filter(src, start, end)
        if not vf:
            vf = ("[0:v]scale=1080:1920:force_original_aspect_ratio=increase,"
                  "crop=1080:1920,format=yuv420p[v]")
        subprocess.run(
            [FF, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
             "-ss", "%.3f" % start, "-t", "%.3f" % dur, "-i", src,
             "-filter_complex", vf,
             "-map", "[v]", "-map", "0:a?",
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-r", "30",
             "-c:a", "aac", "-b:a", "128k", "-ar", "48000",
             "-movflags", "+faststart", plain], check=True)

    # background music: loop a royalty-free bed under the speech, ducked while talking
    track = MUSIC_TRACKS.get(job.get("music") or "")
    if track:
        music = os.path.join(MUSIC_DIR, track)
        if os.path.exists(music):
            probe = subprocess.run([FP, "-v", "error", "-select_streams", "a", "-show_entries",
                                    "stream=codec_type", "-of", "csv=p=0", plain],
                                   capture_output=True, text=True)
            if "audio" in (probe.stdout or ""):
                mixed = os.path.join(plain_dir, job["key"] + ".music.mp4")
                mix_music(plain, music, mixed, dur, job.get("music_gain", MUSIC_GAIN))
                plain = mixed

    words = []
    for w in job["words"]:
        if w["e"] <= start + 0.05 or w["s"] >= start + dur:
            continue
        words.append({"t": w["t"], "s": round(max(0.0, w["s"] - start), 2),
                      "e": round(min(dur, w["e"] - start), 2)})
    caps = rr.chunks_of(words, dur)
    pngs, events = [], []
    for i, cap in enumerate(caps):
        a, b, text = cap[0], cap[1], cap[2]
        shown = rr.clean(text)
        if not shown:
            continue
        # one static caption image per spoken phrase, key word colored
        img = rr.render_caption(shown, i, rr.TEXT_CY, rr.MAX_W, rr.SIZE)
        pngs.append((img, a, b, shown))
        events.append((a, b, "CAP", shown))
    pngs.sort(key=lambda x: x[1])
    out = os.path.join(job["out_dir"], job["file"])
    rr.build(job["key"], pngs, dur, src=plain, out=out, pngs_root=job["png_root"],
             crf=job.get("crf", 20), preset=job.get("preset", "medium"))
    return {"key": job["key"], "file": job["file"], "events": events, "caps": len(caps)}


# -------------------------------------------------------------------- upload
def upload_clip(site, token, day, path, name):
    url = site.rstrip("/") + "/api/upload?" + urllib.parse.urlencode({"day": day, "name": name})
    with open(path, "rb") as f:
        data = f.read()
    last = None
    for attempt in range(3):
        try:
            api(url, token, data=data, method="POST", headers={"content-type": "video/mp4"}, timeout=300)
            return
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(3 * (attempt + 1))
    raise RuntimeError("upload failed for %s: %s" % (name, last))


def cleanup_old(site, token, day):
    """Delete clips of other days on the site, so the storage has room for the new clips."""
    body = json.dumps({"day": day}).encode()
    try:
        resp = json.loads(api(site.rstrip("/") + "/api/cleanup", token, data=body, method="POST",
                              headers={"content-type": "application/json"}, timeout=120))
        print("cleanup before upload:", resp, flush=True)
    except Exception as e:  # noqa: BLE001
        print("cleanup failed: %s" % e, flush=True)


def load_tiktok_refresh_token(site, token):
    """Read the (possibly rotated) TikTok refresh token from site storage, then env."""
    try:
        raw = api(site.rstrip("/") + "/api/tiktok-token", token, timeout=30)
        obj = json.loads(raw)
        if isinstance(obj, dict) and obj.get("refresh_token"):
            return obj["refresh_token"]
    except Exception:  # noqa: BLE001
        pass
    return os.environ.get("TIKTOK_REFRESH_TOKEN") or ""


def save_tiktok_refresh_token(site, token, refresh_token):
    """Persist a rotated TikTok refresh token to site storage."""
    try:
        api(site.rstrip("/") + "/api/tiktok-token", token,
            data=json.dumps({"refresh_token": refresh_token}).encode(), method="POST",
            headers={"content-type": "application/json"}, timeout=30)
        print("TikTok: rotated refresh token saved to site storage.", flush=True)
    except Exception as e:  # noqa: BLE001
        print("TikTok: could not save rotated refresh token: %s" % e, flush=True)


# ---------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--day", default=datetime.datetime.now(datetime.timezone.utc).date().isoformat())
    ap.add_argument("--count", type=int, default=100)
    ap.add_argument("--channels", default=os.path.join(ROOT, "channels.txt"))
    ap.add_argument("--max-videos", type=int, default=30)
    ap.add_argument("--max-per-channel", type=int, default=5)
    ap.add_argument("--max-source-minutes", type=float, default=480)
    ap.add_argument("--max-video-minutes", type=float, default=55)
    ap.add_argument("--max-stream-minutes", type=float, default=180,
                    help="past live streams may be this long (minutes); longer streams are skipped")
    ap.add_argument("--max-age-days", type=int, default=30)
    ap.add_argument("--min-views", type=int, default=250000,
                    help="source videos need at least this many YouTube views (with --min-perf)")
    ap.add_argument("--min-perf", type=float, default=2.0,
                    help="source videos need at least this x the channel median views")
    ap.add_argument("--viral-views", type=int, default=1000000,
                    help="source videos with at least this many views always count as viral")
    ap.add_argument("--min-replay", type=float, default=0.5,
                    help="moments need at least this part (0..1) of the video's top replay value")
    ap.add_argument("--max-per-video", type=int, default=14, help="moments kept per source video")
    ap.add_argument("--max-per-channel-clips", type=int, default=30)
    ap.add_argument("--hotspots", type=int, default=12)
    ap.add_argument("--min-len", type=float, default=10.0)
    ap.add_argument("--max-len", type=float, default=28.5)
    ap.add_argument("--model", default=os.environ.get("ASR_MODEL", "small.en"))
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--crf", type=int, default=20, help="x264 quality: higher = smaller file")
    ap.add_argument("--preset", default="medium", help="x264 speed preset (slower = smaller file at the same quality)")
    ap.add_argument("--music-gain", type=float, default=MUSIC_GAIN,
                    help="background music level under the voice (0.14 = about -17 dB)")
    ap.add_argument("--work", default=os.path.join(ROOT, ".work", "daily"))
    ap.add_argument("--out", default="")
    ap.add_argument("--site", default=os.environ.get("SITE_URL") or "https://clips-utt7cb.freebuff.site")
    ap.add_argument("--upload", dest="upload", action="store_true", default=None)
    ap.add_argument("--no-upload", dest="upload", action="store_false")
    ap.add_argument("--tiktok", dest="tiktok", action="store_true", default=None,
                    help="also post the top clips to TikTok")
    ap.add_argument("--no-tiktok", dest="tiktok", action="store_false")
    ap.add_argument("--tiktok-count", type=int, default=10, help="how many top clips to post to TikTok")
    ap.add_argument("--tiktok-mode", choices=["auto", "direct", "inbox"],
                    default=os.environ.get("TIKTOK_MODE") or "auto",
                    help="auto: direct post, or inbox draft if TikTok blocks public posting; "
                         "direct: post publicly; inbox: send drafts to the TikTok inbox")
    ap.add_argument("--tiktok-privacy", default=os.environ.get("TIKTOK_PRIVACY") or "PUBLIC_TO_EVERYONE",
                    help="TikTok privacy level: PUBLIC_TO_EVERYONE, MUTUAL_FOLLOW_FRIENDS, FOLLOWER_OF_CREATOR, SELF_ONLY")
    args = ap.parse_args()

    token = os.environ.get("UPLOAD_TOKEN") or ""
    if args.upload is None:
        args.upload = bool(token)
    if args.upload and not token:
        sys.exit("--upload needs UPLOAD_TOKEN in the environment")
    if args.tiktok is None:
        args.tiktok = bool(os.environ.get("TIKTOK_CLIENT_KEY") and os.environ.get("TIKTOK_CLIENT_SECRET"))
    out_dir = args.out or os.path.join(ROOT, "daily", args.day)
    work = args.work
    asr_dir = os.path.join(work, "asr")
    png_root = os.path.join(work, "png")
    for d in (out_dir, work, asr_dir, png_root):
        os.makedirs(d, exist_ok=True)
    t0 = time.time()

    # used videos from earlier days (the site stores the list)
    seen = {}
    if token:
        try:
            seen = json.loads(api(args.site.rstrip("/") + "/api/seen", timeout=30))
        except Exception as e:  # noqa: BLE001
            print("seen list not available: %s" % e, flush=True)
            seen = {}
    cutoff = (datetime.date.fromisoformat(args.day) - datetime.timedelta(days=30)).isoformat()
    seen = {k: v for k, v in seen.items() if isinstance(v, str) and v >= cutoff}

    # 1. sources
    videos, total_s = discover(args, seen)
    if not videos:
        sys.exit("no new videos found on the channels")

    # 2. download
    proxy = os.environ.get("YT_PROXY") or None
    cookies = ""
    if os.environ.get("YT_COOKIES"):
        cookies = os.path.join(work, "cookies.txt")
        raw = os.environ["YT_COOKIES"]
        # Some exporters (e.g. mobile) hand us one long line with no newlines.
        # Rebuild a proper Netscape cookies.txt so yt-dlp can parse it.
        if "\n" in raw.strip():
            text = raw
        else:
            lines = [t for t in raw.split(" ") if t.strip() and t.count("\t") == 6]
            text = "# Netscape HTTP Cookie File\n" + "\n".join(lines) + "\n"
        if not text.endswith("\n"):
            text += "\n"
        with open(cookies, "w") as f:
            f.write(text)
    got = []
    for v in videos:
        try:
            path = download(v, work, proxy, cookies)
            v["path"] = path
            info_path = path + ".info.json"
            if os.path.exists(info_path):
                try:
                    info = json.load(open(info_path))
                    if info.get("heatmap"):
                        v["heatmap"] = info["heatmap"]
                    if info.get("view_count"):
                        v["views"] = int(info["view_count"])
                except Exception:  # noqa: BLE001
                    pass
            got.append(v)
            print("downloaded %s (%s, %d MB, views %d, replay graph %s)" % (
                  v["id"], v["handle"], os.path.getsize(path) // (1024 * 1024),
                  v.get("views", 0), "yes" if v.get("heatmap") else "no"), flush=True)
        except Exception as e:  # noqa: BLE001
            print("skip %s: %s" % (v["id"], e), flush=True)
    if not got:
        sys.exit("no video could be downloaded")

    # 3. scan loud spots + transcribe
    threads = max(1, (os.cpu_count() or 4) // max(1, args.jobs))
    jobs = [{"id": v["id"], "path": v["path"], "hotspots": args.hotspots,
             "heat": v.get("heatmap") or [],
             "asr_dir": asr_dir, "model": args.model, "threads": threads} for v in got]
    scans = []
    if args.jobs > 1:
        with ProcessPoolExecutor(max_workers=args.jobs) as ex:
            for sc in ex.map(scan_video, jobs):
                scans.append(sc)
    else:
        scans = [scan_video(j) for j in jobs]
    print("scanned %d videos in %ds" % (len(scans), time.time() - t0), flush=True)

    # 4. pick the best moments
    moments = pick_moments(scans, got, args)
    if not moments:
        sys.exit("no good moments found")
    print("moments picked in %ds" % (time.time() - t0), flush=True)

    # 5. render clips
    words_of = {v["id"]: [] for v in got}

    def video_words(vid):
        # all transcribed words of this video, sorted by time (from the ASR cache)
        out = []
        prefix = vid + "_"
        for name in sorted(os.listdir(asr_dir)):
            if name.startswith(prefix) and name.endswith(".json"):
                try:
                    out.extend(json.load(open(os.path.join(asr_dir, name))))
                except Exception:  # noqa: BLE001
                    pass
        out.sort(key=lambda w: w["s"])
        return out

    for v in got:
        if any(m["id"] == v["id"] for m in moments):
            words_of[v["id"]] = video_words(v["id"])

    render_jobs = []
    for rank, m in enumerate(moments, 1):
        v = next(x for x in got if x["id"] == m["id"])
        fname = "%02d-%s-%s.mp4" % (rank, handle_slug(m["handle"]), slug(m["text"]))
        render_jobs.append({
            "rank": rank, "key": "%s_%04d" % (m["id"], int(m["start"])), "file": fname,
            "src": v["path"], "start": m["start"], "end": m["end"],
            "words": words_of[m["id"]], "title": m["title"], "handle": m["handle"],
            "out_dir": out_dir, "work": work, "png_root": png_root, "crf": args.crf,
            "preset": args.preset, "music": pick_music(m),
            "music_gain": args.music_gain,
        })
    results, done = [], 0
    if args.jobs > 1:
        with ProcessPoolExecutor(max_workers=args.jobs) as ex:
            for r in ex.map(make_clip, render_jobs):
                results.append(r)
                done += 1
                print("rendered %d/%d %s" % (done, len(render_jobs), r["file"]), flush=True)
    else:
        for j in render_jobs:
            results.append(make_clip(j))
            done += 1
            print("rendered %d/%d %s" % (done, len(render_jobs), j["file"]), flush=True)
    ev_by_key = {r["key"]: r for r in results}
    print("rendered %d clips in %ds" % (len(results), time.time() - t0), flush=True)
    for v in got:
        try:
            os.remove(v["path"])
        except OSError:
            pass

    # 6. metadata
    manifest = {"day": args.day, "updated": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "clips": []}
    md = ["# Clips for %s" % args.day, "",
          "%d clips, best first. Each clip: file name, source, title, caption and hashtags." % len(render_jobs), ""]
    cap_lines = []
    for j, m in zip(render_jobs, moments):
        start = m["start"]
        url = "https://youtu.be/%s?t=%d" % (m["id"], int(start))
        hook = short_hook(m["text"])
        manifest["clips"].append({
            "rank": j["rank"], "file": j["file"], "channel": m["handle"],
            "sourceTitle": m["title"], "videoId": m["id"],
            "start": round(m["start"], 2), "end": round(m["end"], 2),
            "startLabel": start_label(m["start"]), "sourceUrl": url, "hook": hook,
            "score": m["score"], "views": m.get("views", 0), "replay": m.get("replay", 0),
            "perf": m.get("perf", 0), "music": j.get("music", ""),
        })
        r = ev_by_key.get(j["key"], {})
        cap_lines.append("== %s  [%s  %s  score %.2f]" % (j["file"], m["handle"], start_label(start), m["score"]))
        for a, b, kind, text in sorted(r.get("events", [])):
            cap_lines.append("%6.2f %6.2f  %-3s %s" % (a, b, kind, text))
        cap_lines.append("")
        ch_tag = "#" + handle_slug(m["handle"])
        title_line = hook[:90] + ("..." if len(hook) > 90 else "")
        md.append("## %d. %s — %s" % (j["rank"], m["handle"], start_label(start)))
        md.append("- File: `%s`" % j["file"])
        md.append("- Source: %s (%s, %s, %d views, replay %.2f)" % (
            url, m["title"], start_label(start), m.get("views", 0), m.get("replay", 0)))
        md.append("- Title: %s %s" % (title_line, "#shorts"))
        md.append("- Music: %s" % j.get("music", ""))
        md.append("- Caption: %s #shorts #fyp #viral %s" % (hook, ch_tag))
        md.append("- Hashtags: #shorts #fyp #viral %s" % ch_tag)
        md.append("")

    with open(os.path.join(out_dir, "manifest.json"), "w") as f:
        json.dump(manifest, f, indent=1)
    with open(os.path.join(out_dir, "captions.txt"), "w") as f:
        f.write("\n".join(cap_lines) + "\n")
    with open(os.path.join(out_dir, "youtube_metadata.md"), "w") as f:
        f.write("\n".join(md) + "\n")
    print("wrote %s (manifest, captions, youtube_metadata)" % out_dir, flush=True)

    # 7. upload + publish (optional)
    pub_clips = []
    pub_moments = []
    if args.upload:
        site = args.site.rstrip("/")
        cleanup_old(site, token, args.day)
        todo = [(j["file"], os.path.join(out_dir, j["file"])) for j in render_jobs]
        uploaded, failed, ok_files = 0, [], set()
        with ThreadPoolExecutor(max_workers=4) as ex:
            futs = {ex.submit(upload_clip, site, token, args.day, p, n): n for n, p in todo}
            for fut in futs:
                name = futs[fut]
                try:
                    fut.result()
                    uploaded += 1
                    ok_files.add(name)
                    if uploaded % 10 == 0:
                        print("uploaded %d/%d" % (uploaded, len(todo)), flush=True)
                except Exception as e:  # noqa: BLE001
                    failed.append(name)
                    print("upload error %s: %s" % (name, e), flush=True)
        if failed:
            print("WARNING: %d clips did not upload (%s). Publishing the %d that did." % (
                len(failed), ", ".join(failed[:5]), uploaded), flush=True)
        if not ok_files:
            sys.exit("upload failed for all %d clips; list not changed" % len(todo))
        # publish only the clips that are on the site, best first, numbered 1..n
        pub_clips, pub_moments = [], []
        for j, m in zip(render_jobs, moments):
            if j["file"] not in ok_files:
                continue
            item = dict(manifest["clips"][j["rank"] - 1])
            item["rank"] = len(pub_clips) + 1
            pub_clips.append(item)
            pub_moments.append(m)
        body = json.dumps({"day": args.day, "clips": pub_clips}).encode()
        try:
            resp = json.loads(api(site + "/api/publish", token, data=body, method="POST",
                                  headers={"content-type": "application/json"}, timeout=120))
        except Exception as e:  # noqa: BLE001
            if not failed:
                raise
            print("could not publish the partial list: %s" % e, flush=True)
            resp = {}
        print("published:", resp, flush=True)
        for m in pub_moments:
            seen[m["id"]] = args.day
        try:
            api(site + "/api/seen", token, data=json.dumps(seen).encode(), method="POST",
                headers={"content-type": "application/json"}, timeout=60)
        except Exception as e:  # noqa: BLE001
            print("could not save seen list: %s" % e, flush=True)

        got_list = json.loads(api(site + "/api/clips", timeout=60))
        print("site now lists %s clips for %s" % (len(got_list.get("clips", [])), got_list.get("day")), flush=True)

    else:
        # no site upload: use all rendered clips
        for j, m in zip(render_jobs, moments):
            item = dict(manifest["clips"][j["rank"] - 1])
            item["rank"] = len(pub_clips) + 1
            pub_clips.append(item)
            pub_moments.append(m)
        print("skipping site upload; %d clips available locally" % len(pub_clips), flush=True)

    # TikTok: post the top clips (best first) to TikTok too.
    if args.tiktok:
        ck = os.environ.get("TIKTOK_CLIENT_KEY") or ""
        cs = os.environ.get("TIKTOK_CLIENT_SECRET") or ""
        if not (ck and cs):
            print("TikTok: TIKTOK_CLIENT_KEY/SECRET not set; skipping.", flush=True)
        else:
            if args.upload and token:
                refresh = load_tiktok_refresh_token(site, token)
            else:
                refresh = os.environ.get("TIKTOK_REFRESH_TOKEN") or ""
            if not refresh:
                print("TikTok: no refresh token available (set TIKTOK_REFRESH_TOKEN or seed via /api/tiktok-token); skipping.", flush=True)
            else:
                try:
                    tdata = tiktok.refresh_access_token(ck, cs, refresh)
                    access = tdata["access_token"]
                    new_refresh = tdata.get("refresh_token")
                    if new_refresh and new_refresh != refresh and args.upload and token:
                        save_tiktok_refresh_token(site, token, new_refresh)
                    # creator info (privacy options); best-effort
                    try:
                        ci = tiktok.creator_info(access)
                        opts = ci.get("privacy_level_options") or []
                        if args.tiktok_privacy not in opts and opts:
                            print("TikTok: privacy %s not allowed; using %s" % (
                                args.tiktok_privacy, opts[0]), flush=True)
                            args.tiktok_privacy = opts[0]
                    except Exception as e:  # noqa: BLE001
                        print("TikTok: creator_info failed: %s" % e, flush=True)
                    n = min(args.tiktok_count, len(pub_clips))
                    print("TikTok: posting %d clips (mode %s, privacy %s)" % (
                        n, args.tiktok_mode, args.tiktok_privacy), flush=True)
                    mode = args.tiktok_mode
                    ok_tt, fail_tt = 0, []
                    for i in range(n):
                        pc = pub_clips[i]
                        fname = pc["file"]
                        path = os.path.join(out_dir, fname)
                        if not os.path.exists(path):
                            print("TikTok: missing file %s" % fname, flush=True)
                            fail_tt.append(fname)
                            continue
                        channel = pc.get("channel", "")
                        handle = handle_slug(channel) if channel else ""
                        hook = pc.get("hook") or ""
                        title = hook
                        if handle:
                            title += " #%s" % handle
                        title += " #shorts #viral #fyp"
                        if len(title) > 2200:
                            title = title[:2197] + "..."
                        try:
                            if mode == "inbox":
                                res = tiktok.post_clip_inbox(access, path)
                            else:
                                try:
                                    res = tiktok.post_clip(access, path, title, args.tiktok_privacy)
                                except Exception as e:  # noqa: BLE001
                                    if mode == "auto" and "unaudited_client_can_only_post_to_private_accounts" in str(e):
                                        print("TikTok: app is not audited, so public direct post is blocked; "
                                              "sending clips to the TikTok inbox as drafts instead.", flush=True)
                                        mode = "inbox"
                                        res = tiktok.post_clip_inbox(access, path)
                                    else:
                                        raise
                            ok_tt += 1
                            kind = "inbox draft" if str(res.get("publish_id", "")).startswith("v_inbox") else "posted"
                            print("TikTok %s %s -> %s" % (kind, fname, res.get("publish_id")), flush=True)
                        except Exception as e:  # noqa: BLE001
                            fail_tt.append(fname)
                            print("TikTok error %s: %s" % (fname, e), flush=True)
                    print("TikTok: posted %d/%d (failed %d)" % (ok_tt, n, len(fail_tt)), flush=True)
                except Exception as e:  # noqa: BLE001
                    print("TikTok: authentication or setup failed: %s" % e, flush=True)

    print("done in %ds" % (time.time() - t0), flush=True)


if __name__ == "__main__":
    main()
