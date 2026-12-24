#!/usr/bin/env bash
set -euo pipefail

# World Mysteries Hindi (@worldmysterieshindi)
# Zero-OAuth, Zero-Bot-Check, Fast-Cached, Auto-Reconnect 24/7 Live Broadcaster
#
# Modes (set MODE env var):
#   prepare  — Download ONLY missing assets from Release & normalize to uniform 1080p30 H.264/AAC (cached!).
#   stream   — Optional 5-min pre-stream cooldown buffer (so YouTube cleanly closes the previous live),
#              then push shuffled gapless RTMP with automatic 5-second reconnect/recovery.
#   all      — Run prepare then stream (default).
#
# Env vars:
#   YOUTUBE_STREAM_KEY        (required for stream/all)
#   GITHUB_REPOSITORY         (required for prepare/all)
#   RELEASE_TAG               (optional, default: videos-v1)
#   MAX_RUNTIME_MINUTES       (optional, default: 0 = unlimited)
#   PRE_STREAM_DELAY_SECONDS  (optional, default: 0; set 300 for 5-min gap between streams)

MODE="${MODE:-all}"
RAW_DIR="videos_raw"
NORM_DIR="videos_norm"
PLAYLIST_FILE="playlist.txt"

RELEASE_TAG="${RELEASE_TAG:-videos-v1}"
MAX_RUNTIME_MINUTES="${MAX_RUNTIME_MINUTES:-0}"
PRE_STREAM_DELAY_SECONDS="${PRE_STREAM_DELAY_SECONDS:-0}"
WIDTH=1920
HEIGHT=1080
FPS=30
VIDEO_BITRATE="3200k"
MAXRATE="3200k"
BUFSIZE="6400k"
AUDIO_BITRATE="128k"
RECONNECT_DELAY_SECONDS=5

STOP_REQUESTED=0
on_stop() {
  echo "[SIGNAL] Stop requested; exiting cleanly."
  STOP_REQUESTED=1
}
trap on_stop SIGTERM SIGINT

interruptible_sleep() {
  local secs="$1"
  local i=0
  while [[ "$i" -lt "$secs" && "$STOP_REQUESTED" -eq 0 ]]; do
    sleep 1
    i=$(( i + 1 ))
  done
}

mkdir -p "$RAW_DIR" "$NORM_DIR"

build_playlist() {
  local -a files
  mapfile -t files < <(find "$NORM_DIR" -maxdepth 1 -type f -name "*.mp4" | shuf)
  if [[ ${#files[@]} -eq 0 ]]; then
    echo "ERROR: ${NORM_DIR}/ mein koi video ready nahi hui." >&2
    return 1
  fi
  : > "$PLAYLIST_FILE"
  for round in 1 2 3 4 5; do
    while IFS= read -r f; do
      esc="${f//\'/\'\\\'\'}"
      printf "file '%s'\n" "$esc" >> "$PLAYLIST_FILE"
    done < <(printf '%s\n' "${files[@]}" | shuf)
  done
  echo "[PLAYLIST] Ready with ${#files[@]} unique normalized videos (5 shuffled rounds)."
}

if [[ "$MODE" == "prepare" || "$MODE" == "all" ]]; then
  if [[ -z "${GITHUB_REPOSITORY:-}" ]]; then
    echo "ERROR: GITHUB_REPOSITORY set nahi hai." >&2
    exit 1
  fi

  echo "[1/2] Checking video list in GitHub Release '${RELEASE_TAG}' (${GITHUB_REPOSITORY}) ..."
  API_URL="https://api.github.com/repos/${GITHUB_REPOSITORY}/releases/tags/${RELEASE_TAG}"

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
    exit 1
  fi

  echo "Found ${#ASSETS[@]} video(s) in release '${RELEASE_TAG}'."
  NEED_ENCODE=0
  for entry in "${ASSETS[@]}"; do
    name="${entry%%$'\t'*}"
    url="${entry#*$'\t'}"
    stem="${name%.*}"
    dst="${NORM_DIR}/${stem}.mp4"
    if [[ -s "$dst" ]]; then
      echo "  [CACHE HIT] Skipping already-normalized: ${stem}.mp4"
      continue
    fi
    NEED_ENCODE=1
    out="${RAW_DIR}/${name}"
    if [[ ! -s "$out" ]]; then
      echo "  Downloading: ${name} ..."
      curl -sfSL -L "$url" -o "$out"
    fi
    echo "  Normalizing (1080p30 ${VIDEO_BITRATE}): ${name}"
    ffmpeg -nostdin -y -i "$out" \
      -vf "scale=${WIDTH}:${HEIGHT}:force_original_aspect_ratio=decrease,pad=${WIDTH}:${HEIGHT}:(ow-iw)/2:(oh-ih)/2,format=yuv420p" \
      -r "$FPS" -g $((FPS * 2)) -keyint_min $((FPS * 2)) \
      -c:v libx264 -preset veryfast -profile:v high \
      -b:v "$VIDEO_BITRATE" -maxrate "$MAXRATE" -bufsize "$BUFSIZE" \
      -c:a aac -b:a "$AUDIO_BITRATE" -ar 44100 -ac 2 \
      -movflags +faststart \
      "$dst" && rm -f "$out" || rm -f "$dst"
  done

  COUNT_READY=$(find "$NORM_DIR" -maxdepth 1 -type f -name "*.mp4" | wc -l)
  echo "Prepared ${COUNT_READY} normalized video(s) in ${NORM_DIR}/ (new encoded: ${NEED_ENCODE})."
fi

if [[ "$MODE" == "prepare" ]]; then
  exit 0
fi

if [[ -z "${YOUTUBE_STREAM_KEY:-}" ]]; then
  echo "ERROR: YOUTUBE_STREAM_KEY set nahi hai." >&2
  exit 1
fi

if [[ "$PRE_STREAM_DELAY_SECONDS" -gt 0 ]]; then
  echo "[BUFFER] Waiting ${PRE_STREAM_DELAY_SECONDS}s before connecting so YouTube cleanly resets the live room..."
  interruptible_sleep "$PRE_STREAM_DELAY_SECONDS"
  if [[ "$STOP_REQUESTED" -eq 1 ]]; then
    exit 0
  fi
fi

RTMP_URL="rtmp://a.rtmp.youtube.com/live2/${YOUTUBE_STREAM_KEY}"
DEADLINE=0
if [[ "$MAX_RUNTIME_MINUTES" -gt 0 ]]; then
  DEADLINE=$(( $(date +%s) + MAX_RUNTIME_MINUTES * 60 ))
fi

ATTEMPT=0
while [[ "$STOP_REQUESTED" -eq 0 ]]; do
  REM=0
  if [[ "$DEADLINE" -gt 0 ]]; then
    NOW=$(date +%s)
    REM=$(( DEADLINE - NOW ))
    if [[ "$REM" -le 30 ]]; then
      echo "[DONE] Reached MAX_RUNTIME_MINUTES (${MAX_RUNTIME_MINUTES}m). Exiting cleanly."
      break
    fi
  fi

  ATTEMPT=$(( ATTEMPT + 1 ))
  build_playlist || exit 1

  echo "[STREAM] Attempt #${ATTEMPT} — pushing gapless 1080p30 RTMP to YouTube (remaining: ${REM}s, 0=unlimited) ..."
  FFMPEG_CMD=(
    ffmpeg -nostdin -fflags +genpts -re -stream_loop -1 -f concat -safe 0 -i "$PLAYLIST_FILE"
    -c copy -flvflags no_duration_filesize
    -rw_timeout 15000000
    -f flv "$RTMP_URL"
  )

  RC=0
  if [[ "$REM" -gt 0 ]]; then
    timeout --signal=SIGTERM "$REM" "${FFMPEG_CMD[@]}" || RC=$?
  else
    "${FFMPEG_CMD[@]}" || RC=$?
  fi

  if [[ "$STOP_REQUESTED" -eq 1 ]]; then
    break
  fi
  if [[ "$RC" -eq 124 ]]; then
    echo "[DONE] Slot runtime finished cleanly (timeout reached)."
    break
  fi

  echo "[WARN] ffmpeg exited (code=${RC}). Auto-reconnecting in ${RECONNECT_DELAY_SECONDS}s ..."
  interruptible_sleep "$RECONNECT_DELAY_SECONDS"
done
