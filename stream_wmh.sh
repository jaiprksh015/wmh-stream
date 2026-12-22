#!/usr/bin/env bash
set -euo pipefail

# World Mysteries Hindi (@worldmysterieshindi)
# Zero-OAuth Stream Key 24/7 Rotator (No 2D Chess, No API quota limits!)
#
# Uses:
#   YOUTUBE_STREAM_KEY   (required) — Stream Key from YouTube Studio -> Go Live
#   MAX_RUNTIME_MINUTES  (optional) — Stop cleanly after N minutes (default 0 = unlimited)
#
# How it works smoothly with ZERO drops between videos:
# 1. Downloads all public videos from @worldmysterieshindi + unlisted URLs in extra_urls.txt.
# 2. Normalizes each video once to uniform 720p30 H.264/AAC (so concat never desyncs/drops).
# 3. Shuffles into playlist.txt and pushes ONE continuous gapless RTMP stream to YouTube.

CHANNEL_URL="https://www.youtube.com/@worldmysterieshindi/videos"
EXTRA_URLS_FILE="extra_urls.txt"
RAW_DIR="videos_raw"
NORM_DIR="videos_norm"
PLAYLIST_FILE="playlist.txt"

MAX_RUNTIME_MINUTES="${MAX_RUNTIME_MINUTES:-0}"
WIDTH=1280
HEIGHT=720
FPS=30
VIDEO_BITRATE="2500k"
MAXRATE="2500k"
BUFSIZE="5000k"
AUDIO_BITRATE="128k"

if [[ -z "${YOUTUBE_STREAM_KEY:-}" ]]; then
  echo "ERROR: YOUTUBE_STREAM_KEY set nahi hai." >&2
  exit 1
fi

RTMP_URL="rtmp://a.rtmp.youtube.com/live2/${YOUTUBE_STREAM_KEY}"

if command -v yt-dlp >/dev/null 2>&1; then
  YTDLP=(yt-dlp)
else
  YTDLP=(python3 -m yt_dlp)
fi

mkdir -p "$RAW_DIR" "$NORM_DIR"

echo "[1/3] Downloading public channel videos from ${CHANNEL_URL} ..."
"${YTDLP[@]}" \
  -f "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/best[height<=720][ext=mp4]/best[height<=720]" \
  --merge-output-format mp4 \
  --no-overwrites \
  --ignore-errors \
  -o "${RAW_DIR}/%(id)s.%(ext)s" \
  "$CHANNEL_URL" || true

if [[ -f "$EXTRA_URLS_FILE" ]]; then
  echo "[1b/3] Downloading extra/unlisted URLs from ${EXTRA_URLS_FILE} ..."
  while IFS= read -r raw || [[ -n "$raw" ]]; do
    url="$(echo "$raw" | tr -d '\r' | xargs)"
    [[ -z "$url" || "$url" == \#* ]] && continue
    "${YTDLP[@]}" \
      -f "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/best[height<=720][ext=mp4]/best[height<=720]" \
      --merge-output-format mp4 \
      --no-overwrites \
      --ignore-errors \
      -o "${RAW_DIR}/extra_%(id)s.%(ext)s" \
      "$url" || true
  done < "$EXTRA_URLS_FILE"
fi

echo "[2/3] Normalizing videos to uniform 720p30 H.264/AAC for gapless streaming ..."
shopt -s nullglob
for src in "$RAW_DIR"/*.mp4; do
  base="$(basename "$src")"
  dst="${NORM_DIR}/${base}"
  if [[ -s "$dst" ]]; then
    continue
  fi
  echo "  Normalizing: ${base}"
  ffmpeg -nostdin -y -i "$src" \
    -vf "scale=${WIDTH}:${HEIGHT}:force_original_aspect_ratio=decrease,pad=${WIDTH}:${HEIGHT}:(ow-iw)/2:(oh-ih)/2,format=yuv420p" \
    -r "$FPS" -g $((FPS * 2)) -keyint_min $((FPS * 2)) \
    -c:v libx264 -preset veryfast -profile:v high \
    -b:v "$VIDEO_BITRATE" -maxrate "$MAXRATE" -bufsize "$BUFSIZE" \
    -c:a aac -b:a "$AUDIO_BITRATE" -ar 44100 -ac 2 \
    -movflags +faststart \
    "$dst" || rm -f "$dst"
done

# Build shuffled playlist (repeats infinitely for gapless 24/7 playback)
mapfile -t norm_files < <(find "$NORM_DIR" -maxdepth 1 -type f -name "*.mp4" | shuf)
if [[ ${#norm_files[@]} -eq 0 ]]; then
  echo "ERROR: ${NORM_DIR}/ mein koi video ready nahi hui." >&2
  exit 1
fi

: > "$PLAYLIST_FILE"
# Repeat shuffled order multiple times for clean variety inside a single run
for round in 1 2 3 4 5; do
  while IFS= read -r f; do
    esc="${f//\'/\'\\\'\'}"
    printf "file '%s'\n" "$esc" >> "$PLAYLIST_FILE"
  done < <(printf '%s\n' "${norm_files[@]}" | shuf)
done

echo "[3/3] Starting gapless YouTube Live stream (${#norm_files[@]} unique videos, max runtime: ${MAX_RUNTIME_MINUTES}m) ..."
FFMPEG_CMD=(
  ffmpeg -nostdin -re -stream_loop -1 -f concat -safe 0 -i "$PLAYLIST_FILE"
  -c copy -flvflags no_duration_filesize
  -f flv "$RTMP_URL"
)

if [[ "$MAX_RUNTIME_MINUTES" -gt 0 ]]; then
  timeout --signal=SIGTERM "$((MAX_RUNTIME_MINUTES * 60))" "${FFMPEG_CMD[@]}" || true
else
  "${FFMPEG_CMD[@]}"
fi
