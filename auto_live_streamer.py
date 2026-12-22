#!/usr/bin/env python3
"""
World Mysteries Hindi (@worldmysterieshindi)
Automated 24/7 Per-Video YouTube Live Broadcast Rotator (Quota-Safe + Thumbnails)

Flow (runs continuously 24/7):
1. Downloads all public videos from @worldmysterieshindi (+ unlisted URLs in extra_urls.txt)
   using yt-dlp, including titles/descriptions (.info.json) and thumbnails (.jpg).
2. Shuffles the full catalog so every video plays once per cycle without repeating back-to-back.
3. For each video:
   a. Checks daily quota guard (`quota_state.json`, max 60 new broadcasts/UTC day = 9,000 units/day).
   b. Creates a NEW public YouTube Live Broadcast with that video's title & description.
   c. Uploads that video's thumbnail (`thumbnails.set`) to the live broadcast (if available).
   d. Binds the broadcast to a single reusable RTMP liveStream.
   e. Streams the video from start to end with FFmpeg.
   f. Transitions the broadcast to 'complete' so it cleanly ends & stays as a Public VOD replay.
   g. Short cooldown (15s), then immediately starts the next video as a BRAND-NEW broadcast!

Setup:
- Put Google Cloud OAuth2 Desktop credentials as `client_secret.json` in this folder.
- First run opens login to create `token.json` (only needed once).
- Requires `ffmpeg` and `yt-dlp` on PATH.
"""

from __future__ import annotations

import json
import random
import shutil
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
QUOTA_STATE_FILE = Path("quota_state.json")

SCOPES = ["https://www.googleapis.com/auth/youtube"]

PRIVACY_STATUS = "public"       # Keep "public" so watch hours count toward monetization
COOLDOWN_SECONDS = 15           # Gap between ending one live stream & starting the next
TITLE_SUFFIX = " | LIVE | World Mysteries Hindi"

# ---- Daily Quota-Safe Plan (10,000 units/day free YouTube API quota) ----
# Each new broadcast cycle costs ~200 units WITH thumbnail (insert 50 + bind 50 + transition 50 + thumbnail 50).
# Hard cap: 45 broadcasts/day * 200 = 9,000 units/day (or 60/day if thumbnails disabled).
# Leaves ~1,000 units/day safety buffer so the API quota is never exhausted.
UPLOAD_THUMBNAILS = True
MAX_BROADCASTS_PER_DAY = 45 if UPLOAD_THUMBNAILS else 60

# FFmpeg encoding settings (720p30 stable for Oracle Cloud Free Tier & YouTube)
WIDTH = 1280
HEIGHT = 720
FPS = 30
VIDEO_BITRATE = "2500k"
MAXRATE = "2500k"
BUFSIZE = "5000k"
AUDIO_BITRATE = "128k"
PRESET = "veryfast"


def check_dependencies() -> None:
    if not shutil.which("ffmpeg"):
        print("ERROR: ffmpeg install nahi hai ya PATH mein nahi hai.", file=sys.stderr)
        sys.exit(1)
    if not shutil.which("yt-dlp"):
        print("ERROR: yt-dlp install nahi hai ya PATH mein nahi hai.", file=sys.stderr)
        sys.exit(1)


def get_youtube_client():
    creds: Optional[Credentials] = None
    if TOKEN_FILE.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not CLIENT_SECRET_FILE.exists():
                print(
                    f"ERROR: {CLIENT_SECRET_FILE} nahi mili.\n"
                    "Google Cloud Console -> YouTube Data API v3 -> Desktop OAuth client JSON "
                    "yahan client_secret.json naam se rakhein.",
                    file=sys.stderr,
                )
                sys.exit(1)
            flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRET_FILE), SCOPES)
            try:
                creds = flow.run_local_server(port=0, open_browser=True)
            except Exception:
                creds = flow.run_local_server(port=0, open_browser=False)

        TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")

    return build("youtube", "v3", credentials=creds)


def _today_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def load_quota_state() -> Dict[str, object]:
    today = _today_utc()
    if QUOTA_STATE_FILE.exists():
        try:
            state = json.loads(QUOTA_STATE_FILE.read_text(encoding="utf-8"))
            if state.get("date") == today:
                return state
        except Exception:
            pass
    return {"date": today, "count": 0}


def save_quota_state(state: Dict[str, object]) -> None:
    QUOTA_STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")


def wait_if_quota_cap_reached() -> Dict[str, object]:
    state = load_quota_state()
    count = int(state.get("count", 0))
    if count >= MAX_BROADCASTS_PER_DAY:
        now = datetime.now(timezone.utc)
        next_midnight = (now + timedelta(days=1)).replace(hour=0, minute=2, second=0, microsecond=0)
        wait_secs = max(60, int((next_midnight - now).total_seconds()))
        print(
            f"[Quota] Daily cap reached ({count}/{MAX_BROADCASTS_PER_DAY}). "
            f"Waiting {wait_secs}s until UTC reset..."
        )
        time.sleep(wait_secs)
        state = {"date": _today_utc(), "count": 0}
        save_quota_state(state)
    return state


def download_videos() -> None:
    VIDEOS_DIR.mkdir(parents=True, exist_ok=True)
    common_cmd = [
        "yt-dlp",
        "-f", "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/best[height<=720][ext=mp4]/best[height<=720]",
        "--merge-output-format", "mp4",
        "--no-overwrites",
        "--write-info-json",
        "--write-thumbnail",
        "--convert-thumbnails", "jpg",
        "--ignore-errors",
    ]

    print(f"[Sync] Downloading public videos + thumbnails from {CHANNEL_URL} ...")
    subprocess.run(
        common_cmd + ["-o", str(VIDEOS_DIR / "%(id)s.%(ext)s"), CHANNEL_URL],
        check=False,
    )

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


def load_video_catalog() -> List[Dict[str, str]]:
    catalog: List[Dict[str, str]] = []
    for mp4 in sorted(VIDEOS_DIR.glob("*.mp4")):
        info_path = mp4.with_suffix(".info.json")
        thumb_path = mp4.with_suffix(".jpg")
        title = mp4.stem
        description = "World Mysteries Hindi — Automated Live Stream"
        if info_path.exists():
            try:
                info = json.loads(info_path.read_text(encoding="utf-8"))
                title = (info.get("title") or title).strip()
                desc = (info.get("description") or "").strip()
                if desc:
                    description = desc[:4500]
            except Exception:
                pass
        catalog.append(
            {
                "path": str(mp4),
                "title": title,
                "description": description,
                "thumbnail": str(thumb_path) if thumb_path.exists() else "",
            }
        )
    return catalog


def get_or_create_stream(youtube) -> Tuple[str, str]:
    """Reuse a single persistent YouTube RTMP liveStream resource."""
    if STREAM_CACHE_FILE.exists():
        data = json.loads(STREAM_CACHE_FILE.read_text(encoding="utf-8"))
        stream_id = data.get("stream_id")
        rtmp_url = data.get("rtmp_url")
        if stream_id and rtmp_url:
            return stream_id, rtmp_url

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
        print(f"[API] Note: transition complete failed ({e}); enableAutoStop will close it.")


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
    subprocess.run(cmd, check=False)


def main() -> None:
    check_dependencies()
    youtube = get_youtube_client()
    download_videos()
    catalog = load_video_catalog()

    if not catalog:
        print(f"ERROR: {VIDEOS_DIR}/ mein koi .mp4 video nahi mili.", file=sys.stderr)
        sys.exit(1)

    print(
        f"[Ready] Loaded {len(catalog)} videos | "
        f"Quota cap: {MAX_BROADCASTS_PER_DAY}/day | Thumbnails: {UPLOAD_THUMBNAILS}"
    )
    stream_id, rtmp_url = get_or_create_stream(youtube)

    last_path: Optional[str] = None
    while True:
        random.shuffle(catalog)
        if last_path and len(catalog) > 1 and catalog[0]["path"] == last_path:
            catalog[0], catalog[1] = catalog[1], catalog[0]

        for item in catalog:
            state = wait_if_quota_cap_reached()
            video_path = item["path"]
            title = item["title"]
            description = item["description"]
            thumbnail_path = item["thumbnail"]
            last_path = video_path

            broadcast_id = None
            try:
                broadcast_id = create_and_bind_broadcast(
                    youtube, stream_id, title, description, thumbnail_path
                )
                state["count"] = int(state.get("count", 0)) + 1
                save_quota_state(state)
                stream_video_ffmpeg(video_path, rtmp_url)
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

            print(f"[Wait] Cooling down {COOLDOWN_SECONDS}s before next live broadcast...")
            time.sleep(COOLDOWN_SECONDS)


if __name__ == "__main__":
    main()
