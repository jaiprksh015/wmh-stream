#!/usr/bin/env bash
set -euo pipefail

# World Mysteries Hindi (@worldmysterieshindi) - 24/7 Looping Playlist Streamer
# Usage:
#   export YOUTUBE_STREAM_KEY="xxxx-xxxx-xxxx-xxxx-xxxx"
#   chmod +x stream_wmh.sh
#   ./stream_wmh.sh

CHANNEL_URL="https://www.youtube.com/@worldmysterieshindi/videos"
EXTRA_URLS_FILE="extra_urls.txt"
VIDEOS_DIR="videos"
PLAYLIST_FILE="playlist.txt"

# Video settings (safe for Oracle Cloud Always Free & YouTube stability)
WIDTH=1280
HEIGHT=720
FPS=30
VIDEO_BITRATE="2500k"
MAXRATE="2500k"
BUFSIZE="5000k"
AUDIO_BITRATE="128k"
PRESET="veryfast"

if [[ -z "${YOUTUBE_STREAM_KEY:-}" ]]; then
  echo "ERROR: YOUTUBE_STREAM_KEY set nahi hai."
  echo "Run: export YOUTUBE_STREAM_KEY=\"apni-stream-key\""
  exit 1
fi

RTMP_URL="rtmp://a.rtmp.youtube.com/live2/${YOUTUBE_STREAM_KEY}"

mkdir -p "$VIDEOS_DIR"

echo "[1/3] Downloading public videos from ${CHANNEL_URL}..."
yt-dlp \
  -f "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/best[height<=720][ext=mp4]/best[height<=720]" \
  --merge-output-format mp4 \
  --no-overwrites \
  --ignore-errors \
  -o "${VIDEOS_DIR}/%(upload_date)s_%(id)s.%(ext)s" \
  "$CHANNEL_URL"

if [[ -f "$EXTRA_URLS_FILE" ]]; then
  echo "[1b/3] Downloading extra/unlisted URLs from ${EXTRA_URLS_FILE}..."
  while IFS= read -r url || [[ -n "$url" ]]; do
    url="$(echo "$url" | xargs)"
    [[ -z "$url" || "$url" == \#* ]] && continue
    yt-dlp \
      -f "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/best[height<=720][ext=mp4]/best[height<=720]" \
      --merge-output-format mp4 \
      --no-overwrites \
      --ignore-errors \
      -o "${VIDEOS_DIR}/extra_%(id)s.%(ext)s" \
      "$url"
  done < "$EXTRA_URLS_FILE"
fi

echo "[2/3] Building playlist (${PLAYLIST_FILE})..."
find "$VIDEOS_DIR" -maxdepth 1 -type f -name "*.mp4" | sort -R > /tmp/wmh_files.txt

if [[ ! -s /tmp/wmh_files.txt ]]; then
  echo "ERROR: ${VIDEOS_DIR}/ folder mein koi .mp4 video nahi mili."
  exit 1
fi

: > "$PLAYLIST_FILE"
while IFS= read -r f; do
  # Escape single quotes for ffmpeg concat demuxer
  esc="${f//\'/\'\\\'\'}"
  printf "file '%s'\n" "$esc" >> "$PLAYLIST_FILE"
done < /tmp/wmh_files.txt

COUNT=$(wc -l < "$PLAYLIST_FILE")
echo "Playlist ready with ${COUNT} videos."

echo "[3/3] Starting 24/7 loop stream to YouTube (Ctrl+C to stop)..."
while true; do
  # Stream videos one by one, then re-shuffle and repeat forever
  while IFS= read -r line; do
    file_path="$(echo "$line" | sed -E "s/^file '(.*)'$/\1/; s/'\\\\''/'/g")"
    echo ">>> Now Playing: ${file_path}"
    ffmpeg -re -i "$file_path" \
      -vf "scale=${WIDTH}:${HEIGHT}:force_original_aspect_ratio=decrease,pad=${WIDTH}:${HEIGHT}:(ow-iw)/2:(oh-ih)/2,format=yuv420p" \
      -c:v libx264 -preset "$PRESET" -profile:v high \
      -b:v "$VIDEO_BITRATE" -maxrate "$MAXRATE" -bufsize "$BUFSIZE" \
      -g $((FPS * 2)) -keyint_min $((FPS * 2)) -r "$FPS" \
      -c:a aac -b:a "$AUDIO_BITRATE" -ar 44100 -ac 2 \
      -f flv "$RTMP_URL" || true
    sleep 2
  done < "$PLAYLIST_FILE"

  echo ">>> Playlist finished. Re-shuffling and restarting loop..."
  find "$VIDEOS_DIR" -maxdepth 1 -type f -name "*.mp4" | sort -R > /tmp/wmh_files.txt
  : > "$PLAYLIST_FILE"
  while IFS= read -r f; do
    esc="${f//\'/\'\\\'\'}"
    printf "file '%s'\n" "$esc" >> "$PLAYLIST_FILE"
  done < /tmp/wmh_files.txt
done
