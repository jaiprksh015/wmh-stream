#!/usr/bin/env python3
"""
World Mysteries Hindi (@worldmysterieshindi)
Automated Per-Video YouTube Live Broadcast Rotator (Quota-Safe + Thumbnails + GitHub Actions Ready)

Key reliability features:
- Uses `python -m yt_dlp` fallback if `yt-dlp` binary isn't on PATH.
- Queries YouTube Data API `liveBroadcasts().list(mine=True)` (1 unit) to count broadcasts
  already created today (UTC), so ephemeral GitHub Actions runners ALWAYS respect the
  daily free quota cap (default 45/day with thumbnails = ~9,000 / 10,000 units/day).
- Respects `--max-runtime-minutes` (or `MAX_RUNTIME_MINUTES` env var) so GitHub Actions
  stops gracefully, transitions the active broadcast to `complete`, and never gets killed
  mid-stream leaving an orphaned live broadcast.
- Graceful SIGTERM/SIGINT handler to cleanly complete the active broadcast.
- Handles YouTube `quotaExceeded` gracefully instead of looping/spamming API errors.
- Downloads original thumbnails + titles + descriptions via yt-dlp (`extra_urls.txt` included).
- Handles Unlisted videos (`https://youtu.be/3MuvIp6Kvwk`) cleanly.
"""

from __future__ import annotations

import json
import os
import random
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

# ---- Config ----
CHANNEL_URL = "https://www.youtube.com/@worldmysterieshindi/videos"
EXTRA_URLS_FILE = Path("extra_urls.txt")
VIDEOS_DIR = Path("videos")
CLIENT_SECRET_FILE = Path("client_secret.json")
TOKEN_FILE = Path("token.json")
STREAM_CACHE_FILE = Path("yt_stream_cache.json")

SCOPES = ["https://www.googleapis.com/auth/youtube"]

PRIVACY_STATUS = "public"       # Keep "public" so watch hours count toward monetization
COOLDOWN_SECONDS = 15           # Gap between ending one live stream & starting the next
TITLE_SUFFIX = " | LIVE | World Mysteries Hindi"

# ---- Daily Quota-Safe Plan (10,000 units/day free YouTube API quota) ----
# Each new broadcast cycle costs ~200 units WITH thumbnail (insert 50 + bind 50 + transition 50 + thumbnail 50).
# Hard cap: 45 broadcasts/day * 200 = 9,000 units/day (leaves ~1,000 units/day safety buffer).
UPLOAD_THUMBNAILS = os.getenv("UPLOAD_THUMBNAILS", "true").lower() not in ("0", "false", "no")
MAX_BROADCASTS_PER_DAY = int(os.getenv("MAX_BROADCASTS_PER_DAY", "45" if UPLOAD_THUMBNAILS else "60"))

# Max runtime per slot (0 = unlimited, useful for a dedicated VPS; set ~310 on GitHub Actions)
MAX_RUNTIME_MINUTES = int(os.getenv("MAX_RUNTIME_MINUTES", "0"))
START_TIME = time.monotonic()

# Download only public channel videos + extra_urls.txt (never commits videos back to repo)
DOWNLOAD_ARCHIVE_ONLY_TO_TEMP = True
MAX_VIDEO_HEIGHT = int(os.getenv("MAX_VIDEO_HEIGHT", "720"))

# FFmpeg encoding settings (720p30 stable for GitHub Actions & YouTube)
WIDTH = 1280
HEIGHT = 720
FPS = 30
VIDEO_BITRATE = "2500k"
MAXRATE = "2500k"
BUFSIZE = "5000k"
AUDIO_BITRATE = "128k"
PRESET = "veryfast"

_stop_requested = False


def _handle_stop_signal(signum, _frame) -> None:
    global _stop_requested
    print(f"\n[Signal] Received signal {signum}; will end active broadcast cleanly.")
    _stop_requested = True


def _yt_dlp_cmd() -> List[str]:
    if shutil.which("yt-dlp"):
        return ["yt-dlp"]
    return [sys.executable, "-m", "yt_dlp"]


def check_dependencies() -> None:
    if not shutil.which("ffmpeg"):
        print("ERROR: ffmpeg install nahi hai ya PATH mein nahi hai.", file=sys.stderr)
        sys.exit(1)
    try:
        subprocess.run(_yt_dlp_cmd() + ["--version"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        print("ERROR: yt-dlp install nahi hai.", file=sys.stderr)
        sys.exit(1)


def get_youtube_client():
    creds: Optional[Credentials] = None
    if TOKEN_FILE.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
            TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")
        else:
            if not CLIENT_SECRET_FILE.exists():
                print(
                    f"ERROR: {CLIENT_SECRET_FILE} nahi mili.",
                    file=sys.stderr,
                )
                sys.exit(1)
            flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRET_FILE), SCOPES)
            creds = flow.run_local_server(
                port=0,
                access_type="offline",
                prompt="consent",
                open_browser=True,
            )
            TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")

    return build("youtube", "v3", credentials=creds)


def count_todays_broadcasts(youtube) -> int:
    """Count broadcasts created today (UTC) via YouTube API (costs only 1 quota unit)."""
    today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    total = 0
    page_token: Optional[str] = None
    try:
        while True:
            resp = youtube.liveBroadcasts().list(
                part="id,snippet",
                broadcastType="all",
                mine=True,
                maxResults=50,
                pageToken=page_token,
            ).execute()
            items = resp.get("items", [])
            for item in items:
                published = item.get("snippet", {}).get("publishedAt", "")
                if published.startswith(today_prefix):
                    total += 1
            page_token = resp.get("nextPageToken")
            if not page_token or total >= MAX_BROADCASTS_PER_DAY:
                break
    except HttpError as e:
        print(f"[Quota] Note: could not list today's broadcasts ({e}).")
    return total


def _remaining_runtime_seconds() -> Optional[float]:
    if MAX_RUNTIME_MINUTES <= 0:
        return None
    elapsed = time.monotonic() - START_TIME
    return (MAX_RUNTIME_MINUTES * 60) - elapsed


def _should_stop_before_next_video(estimated_seconds: int) -> bool:
    if _stop_requested:
        return True
    remaining = _remaining_runtime_seconds()
    if remaining is None:
        return False
    # Leave at least 3 minutes margin so GitHub Actions exits cleanly before hard timeout
    needed = max(180, estimated_seconds + COOLDOWN_SECONDS + 90)
    if remaining < needed:
        print(f"[Slot] Remaining slot time {int(remaining)}s < needed {int(needed)}s; exiting cleanly.")
        return True
    return False


def download_videos() -> None:
    VIDEOS_DIR.mkdir(parents=True, exist_ok=True)
    fmt = (
        f"bestvideo[height<={MAX_VIDEO_HEIGHT}][ext=mp4]+bestaudio[ext=m4a]"
        f"/best[height<={MAX_VIDEO_HEIGHT}][ext=mp4]/best[height<={MAX_VIDEO_HEIGHT}]"
    )
    common_cmd = _yt_dlp_cmd() + [
        "-f", fmt,
        "--merge-output-format", "mp4",
        "--no-overwrites",
        "--write-info-json",
        "--write-thumbnail",
        "--convert-thumbnails", "jpg",
        "--ignore-errors",
        "--no-playlist-reverse",
    ]

    # Public channel videos
    print(f"[Sync] Downloading public videos + thumbnails from {CHANNEL_URL} ...")
    subprocess.run(
        common_cmd + ["-o", str(VIDEOS_DIR / "%(id)s.%(ext)s"), CHANNEL_URL],
        check=False,
    )

    # Extra / unlisted URLs from extra_urls.txt
    if EXTRA_URLS_FILE.exists():
        for raw in EXTRA_URLS_FILE.read_text(encoding="utf-8").splitlines():
            url = raw.strip()
            if not url or url.startswith("#"):
                continue
            print(f"[Sync] Downloading extra/unlisted URL + thumbnail: {url}")
            subprocess.run(
                common_cmd + ["-o", str(VIDEOS_DIR / "extra_%(id)s.%(ext)s"), url],
                check=False,
            )


def load_video_catalog() -> List[Dict[str, object]]:
    catalog: List[Dict[str, object]] = []
    for mp4 in sorted(VIDEOS_DIR.glob("*.mp4")):
        info_path = mp4.with_suffix(".info.json")
        thumb_path = mp4.with_suffix(".jpg")
        title = mp4.stem
        description = "World Mysteries Hindi — Automated Live Stream"
        duration = 0
        if info_path.exists():
            try:
                info = json.loads(info_path.read_text(encoding="utf-8"))
                title = (info.get("title") or title).strip()
                desc = (info.get("description") or "").strip()
                if desc:
                    description = desc[:4500]
                duration = int(info.get("duration") or 0)
            except Exception:
                pass
        catalog.append(
            {
                "path": str(mp4),
                "title": title,
                "description": description,
                "thumbnail": str(thumb_path) if thumb_path.exists() else "",
                "duration": duration,
            }
        )
    return catalog


def get_or_create_stream(youtube) -> Tuple[str, str]:
    """Reuse a single persistent YouTube RTMP liveStream resource (find existing via API first)."""
    if STREAM_CACHE_FILE.exists():
        try:
            data = json.loads(STREAM_CACHE_FILE.read_text(encoding="utf-8"))
            if data.get("stream_id") and data.get("rtmp_url"):
                return str(data["stream_id"]), str(data["rtmp_url"])
        except Exception:
            pass

    # Look up existing reusable stream on YouTube so GitHub runners don't create duplicates
    try:
        existing = youtube.liveStreams().list(
            part="id,snippet,cdn,contentDetails",
            mine=True,
            maxResults=50,
        ).execute()
        for s in existing.get("items", []):
            if s.get("snippet", {}).get("title") == "WMH Auto Stream Ingestion":
                ing = s["cdn"]["ingestionInfo"]
                rtmp_url = f"{ing['ingestionAddress'].rstrip('/')}/{ing['streamName']}"
                stream_id = s["id"]
                STREAM_CACHE_FILE.write_text(
                    json.dumps({"stream_id": stream_id, "rtmp_url": rtmp_url}, indent=2),
                    encoding="utf-8",
                )
                print(f"[API] Reusing existing stream: {stream_id}")
                return stream_id, rtmp_url
    except HttpError as e:
        print(f"[API] Could not list existing streams ({e}); will create one.")

    resp = youtube.liveStreams().insert(
        part="snippet,cdn,contentDetails",
        body={
            "snippet": {
                "title": "WMH Auto Stream Ingestion",
                "description": "Reusable RTMP ingestion stream for World Mysteries Hindi",
            },
            "cdn": {
                "frameRate": "30fps",
                "ingestionType": "rtmp",
                "resolution": "720p",
            },
            "contentDetails": {"isReusable": True},
        },
    ).execute()

    stream_id = resp["id"]
    ingestion = resp["cdn"]["ingestionInfo"]
    rtmp_url = f"{ingestion['ingestionAddress'].rstrip('/')}/{ingestion['streamName']}"
    STREAM_CACHE_FILE.write_text(
        json.dumps({"stream_id": stream_id, "rtmp_url": rtmp_url}, indent=2),
        encoding="utf-8",
    )
    print(f"[API] Created reusable stream: {stream_id}")
    return stream_id, rtmp_url


def create_and_bind_broadcast(
    youtube, stream_id: str, title: str, description: str, thumbnail_path: str
) -> str:
    safe_title = f"{title}{TITLE_SUFFIX}"
    if len(safe_title) > 100:
        safe_title = title[: (100 - len(TITLE_SUFFIX))].rstrip() + TITLE_SUFFIX

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    broadcast = youtube.liveBroadcasts().insert(
        part="snippet,status,contentDetails",
        body={
            "snippet": {
                "title": safe_title,
                "description": description,
                "scheduledStartTime": now_iso,
            },
            "status": {
                "privacyStatus": PRIVACY_STATUS,
                "selfDeclaredMadeForKids": False,
            },
            "contentDetails": {
                "enableAutoStart": True,
                "enableAutoStop": True,
                "enableDvr": True,
                "recordFromStart": True,
            },
        },
    ).execute()

    broadcast_id = broadcast["id"]
    youtube.liveBroadcasts().bind(
        part="id,contentDetails",
        id=broadcast_id,
        streamId=stream_id,
    ).execute()

    if UPLOAD_THUMBNAILS and thumbnail_path and Path(thumbnail_path).exists():
        try:
            youtube.thumbnails().set(
                videoId=broadcast_id,
                media_body=MediaFileUpload(thumbnail_path, mimetype="image/jpeg"),
            ).execute()
            print(f"[API] Thumbnail uploaded: {thumbnail_path}")
        except HttpError as e:
            print(f"[API] Thumbnail skipped ({e})")

    print(f"[API] New broadcast ready: https://youtube.com/watch?v={broadcast_id} ({safe_title})")
    return broadcast_id


def complete_broadcast(youtube, broadcast_id: str) -> None:
    try:
        youtube.liveBroadcasts().transition(
            broadcastStatus="complete",
            id=broadcast_id,
            part="id,status",
        ).execute()
        print(f"[API] Broadcast ended cleanly: {broadcast_id}")
    except HttpError as e:
        print(f"[API] Note: transition complete skipped ({e}); enableAutoStop will close it.")


def stream_video_ffmpeg(video_path: str, rtmp_url: str) -> None:
    cmd = [
        "ffmpeg",
        "-re",
        "-i", video_path,
        "-vf",
        f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease,"
        f"pad={WIDTH}:{HEIGHT}:(ow-iw)/2:(oh-ih)/2,format=yuv420p",
        "-c:v", "libx264",
        "-preset", PRESET,
        "-profile:v", "high",
        "-b:v", VIDEO_BITRATE,
        "-maxrate", MAXRATE,
        "-bufsize", BUFSIZE,
        "-g", str(FPS * 2),
        "-keyint_min", str(FPS * 2),
        "-r", str(FPS),
        "-c:a", "aac",
        "-b:a", AUDIO_BITRATE,
        "-ar", "44100",
        "-ac", "2",
        "-f", "flv",
        rtmp_url,
    ]
    print(f"[FFmpeg] Streaming: {video_path}")
    proc = subprocess.Popen(cmd)
    try:
        while proc.poll() is None:
            if _stop_requested:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                break
            time.sleep(1)
    except KeyboardInterrupt:
        proc.terminate()
        raise


def main() -> None:
    signal.signal(signal.SIGTERM, _handle_stop_signal)
    signal.signal(signal.SIGINT, _handle_stop_signal)

    check_dependencies()
    youtube = get_youtube_client()
    download_videos()
    catalog = load_video_catalog()

    if not catalog:
        print(f"ERROR: {VIDEOS_DIR}/ mein koi .mp4 video nahi mili.", file=sys.stderr)
        sys.exit(1)

    todays_count = count_todays_broadcasts(youtube)
    print(
        f"[Ready] Loaded {len(catalog)} videos | Today's broadcasts: {todays_count}/{MAX_BROADCASTS_PER_DAY} | "
        f"Thumbnails: {UPLOAD_THUMBNAILS} | Max runtime: {MAX_RUNTIME_MINUTES or 'unlimited'}m"
    )
    stream_id, rtmp_url = get_or_create_stream(youtube)

    last_path: Optional[str] = None
    while not _stop_requested:
        random.shuffle(catalog)
        if last_path and len(catalog) > 1 and str(catalog[0]["path"]) == last_path:
            catalog[0], catalog[1] = catalog[1], catalog[0]

        for item in catalog:
            est_dur = int(item.get("duration") or 600)
            if _should_stop_before_next_video(est_dur):
                return

            if todays_count >= MAX_BROADCASTS_PER_DAY:
                if MAX_RUNTIME_MINUTES > 0:
                    print(
                        f"[Quota] Daily cap reached ({todays_count}/{MAX_BROADCASTS_PER_DAY}). "
                        "Exiting slot cleanly until next UTC day."
                    )
                    return
                now = datetime.now(timezone.utc)
                next_midnight = (now + timedelta(days=1)).replace(hour=0, minute=2, second=0, microsecond=0)
                wait_secs = max(60, int((next_midnight - now).total_seconds()))
                print(f"[Quota] Daily cap reached. Waiting {wait_secs}s until UTC reset...")
                time.sleep(wait_secs)
                todays_count = count_todays_broadcasts(youtube)

            video_path = str(item["path"])
            title = str(item["title"])
            description = str(item["description"])
            thumbnail_path = str(item["thumbnail"])
            last_path = video_path

            broadcast_id = None
            try:
                broadcast_id = create_and_bind_broadcast(
                    youtube, stream_id, title, description, thumbnail_path
                )
                todays_count += 1
                stream_video_ffmpeg(video_path, rtmp_url)
            except HttpError as exc:
                err_str = str(exc)
                print(f"[API Error] {err_str}")
                if "quotaExceeded" in err_str:
                    print("[Quota] YouTube API reported quotaExceeded. Stopping slot safely.")
                    return
            except KeyboardInterrupt:
                print("\n[Stop] Stopping by user request...")
                if broadcast_id:
                    complete_broadcast(youtube, broadcast_id)
                return
            except Exception as exc:
                print(f"[Error] {exc}")
            finally:
                if broadcast_id:
                    complete_broadcast(youtube, broadcast_id)

            if _stop_requested:
                return
            print(f"[Wait] Cooling down {COOLDOWN_SECONDS}s before next live broadcast...")
            time.sleep(COOLDOWN_SECONDS)


if __name__ == "__main__":
    main()
