#!/usr/bin/env bash
set -euo pipefail

# World Mysteries Hindi (@worldmysterieshindi)
# Zero-OAuth, Zero-Bot-Check 24/7 Live Broadcaster (Reads MP4s straight from GitHub Releases!)
#
# Env vars:
#   YOUTUBE_STREAM_KEY   (required) — Stream Key from YouTube Studio -> Go Live
#   GITHUB_REPOSITORY    (required) — e.g. jaiprksh015/wmh-stream
#   RELEASE_TAG          (optional) — default: videos-v1
#   MAX_RUNTIME_MINUTES  (optional) — stop cleanly after N minutes (default 0 = unlimited)

RAW_DIR="videos_raw"
NORM_DIR="videos_norm"
PLAYLIST_FILE="playlist.txt"

RELEASE_TAG="${RELEASE_TAG:-videos-v1}"
MAX_RUNTIME_MINUTES="${MAX_RUNTIME_MINUTES:-0}"
WIDTH=1920
HEIGHT=1080
FPS=30
VIDEO_BITRATE="3200k"
MAXRATE="3200k"
BUFSIZE="6400k"
AUDIO_BITRATE="128k"

if [[ -z "${YOUTUBE_STREAM_KEY:-}" ]]; then
  echo "ERROR: YOUTUBE_STREAM_KEY set nahi hai." >&2
  exit 1
fi

if [[ -z "${GITHUB_REPOSITORY:-}" ]]; then
  echo "ERROR: GITHUB_REPOSITORY set nahi hai." >&2
  exit 1
fi

RTMP_URL="rtmp://a.rtmp.youtube.com/live2/${YOUTUBE_STREAM_KEY}"

mkdir -p "$RAW_DIR" "$NORM_DIR"

echo "[1/3] Fetching video list from GitHub Release '${RELEASE_TAG}' in ${GITHUB_REPOSITORY} ..."
API_URL="https://api.github.com/repos/${GITHUB_REPOSITORY}/releases/tags/${RELEASE_TAG}"

# Fetch all .mp4 / .mov / .mkv asset download URLs from the release
mapfile -t ASSETS < <(
  curl -sfSL \
    -H "Accept: application/vnd.github+json" \
    ${GITHUB_TOKEN:+-H "Authorization: Bearer ${GITHUB_TOKEN}"} \
    "$API_URL" |
  python3 -c '
import json, sys
data = json.load(sys.stdin)
for a in data.get("assets", []):
    name = a.get("name", "")
    url = a.get("browser_download_url", "")
    if name.lower().endswith((".mp4", ".mov", ".mkv")) and url:
        print(f"{name}\t{url}")
'
)

if [[ ${#ASSETS[@]} -eq 0 ]]; then
  echo "ERROR: Release '${RELEASE_TAG}' mein koi .mp4 video file nahi mili." >&2
  echo "Go to: https://github.com/${GITHUB_REPOSITORY}/releases/new (tag: ${RELEASE_TAG}) aur apni MP4 videos upload karein." >&2
  exit 1
fi

echo "Found ${#ASSETS[@]} video(s) in release '${RELEASE_TAG}'."
for entry in "${ASSETS[@]}"; do
  name="${entry%%$'\t'*}"
  url="${entry#*$'\t'}"
  out="${RAW_DIR}/${name}"
  if [[ -s "$out" ]]; then
    continue
  fi
  echo "  Downloading: ${name} ..."
  curl -sfSL -L "$url" -o "$out"
done

echo "[2/3] Normalizing videos to uniform 1080p30 Full HD H.264/AAC for gapless streaming ..."
shopt -s nullglob
for src in "$RAW_DIR"/*; do
  [[ -f "$src" ]] || continue
  base="$(basename "$src")"
  stem="${base%.*}"
  dst="${NORM_DIR}/${stem}.mp4"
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
    "$dst" && rm -f "$src" || rm -f "$dst"
done

mapfile -t norm_files < <(find "$NORM_DIR" -maxdepth 1 -type f -name "*.mp4" | shuf)
if [[ ${#norm_files[@]} -eq 0 ]]; then
  echo "ERROR: ${NORM_DIR}/ mein koi video ready nahi hui." >&2
  exit 1
fi

: > "$PLAYLIST_FILE"
for round in 1 2 3 4 5; do
  while IFS= read -r f; do
    esc="${f//\'/\'\\\'\'}"
    printf "file '%s'\n" "$esc" >> "$PLAYLIST_FILE"
  done < <(printf '%s\n' "${norm_files[@]}" | shuf)
done

echo "[3/3] Starting gapless 24/7 YouTube Live stream (${#norm_files[@]} unique videos, max runtime: ${MAX_RUNTIME_MINUTES}m) ..."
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
