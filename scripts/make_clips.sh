#!/usr/bin/env bash
# Cut vertical 9:16 clips from one video.
# Use:  bash scripts/make_clips.sh SOURCE CLIPLIST
#   SOURCE   = input video path
#   CLIPLIST = text file, one clip per line:  START END NAME
#              START/END in seconds or hh:mm:ss, NAME = output file name
# MAXLEN (env, default 30) caps every clip. A longer range is cut to MAXLEN
# seconds from START instead.
# Output: clips/NAME.mp4  (1080x1920, blurred background, H.264 + AAC)
set -euo pipefail

FF="${FF:-$HOME/bin/ffmpeg}"
SRC="${1:?source video}"
LIST="${2:?clip list}"
MAXLEN="${MAXLEN:-30}"
mkdir -p clips

# hh:mm:ss or seconds -> seconds
to_sec() {
  awk -v t="$1" 'BEGIN{
    n=split(t,a,":");
    if (n==3) s=a[1]*3600+a[2]*60+a[3];
    else if (n==2) s=a[1]*60+a[2];
    else s=a[1];
    printf "%.3f", s
  }'
}

while read -r start end name || [ -n "${start:-}" ]; do
  [ -z "${start:-}" ] && continue
  case "$start" in \#*) continue ;; esac
  [ -z "${name:-}" ] && continue
  s=$(to_sec "$start"); e=$(to_sec "$end")
  dur=$(awk -v s="$s" -v e="$e" -v m="$MAXLEN" 'BEGIN{
    d=e-s; if (d<=0 || d>m) d=m; printf "%.3f", d
  }')
  out="clips/${name%.mp4}.mp4"
  echo "== $name  start ${s}s  length ${dur}s"
  "$FF" -nostdin -hide_banner -loglevel error -y -ss "$s" -t "$dur" -i "$SRC" \
    -filter_complex "\
[0:v]split=2[bg][fg];\
[bg]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,gblur=sigma=25[bgb];\
[fg]scale=1080:1920:force_original_aspect_ratio=decrease[fgs];\
[bgb][fgs]overlay=(W-w)/2:(H-h)/2,format=yuv420p[v]" \
    -map "[v]" -map 0:a? \
    -c:v libx264 -preset veryfast -crf 20 -r 30 \
    -c:a aac -b:a 128k -ar 48000 \
    -movflags +faststart "$out"
  ls -lh "$out" | awk '{print "   " $9, $5}'
done < "$LIST"
