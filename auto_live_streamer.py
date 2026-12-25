#!/usr/bin/env python3
"""
World Mysteries Hindi (@worldmysterieshindi)
Automated YouTube Data API v3 Live Streamer (GitHub Release + Cache Ready)

Features:
- NO yt-dlp needed on GitHub Actions IPs (reads all 34 MP4s from GitHub Release `videos-v1`).
- Verifies authorized YouTube channel ID is `UC5yGm_NofKUiFTPdsr7-jJQ` (World Mysteries Hindi)
  before saving `token.json` or going live.
- Continuous mode (default): creates ONE fresh YouTube liveBroadcast per ~5h40m slot with:
  * Exact permanent title & SEO description & 18 tags
  * Category ID 24 (Entertainment) & Privacy Public (watch hours count)
  * Permanent thumbnail `wmh_24x7_thumbnail.jpg` uploaded via `thumbnails.set`
  * Shuffled loop of all pre-normalized 1080p30 videos via FFmpeg (`-c copy` when ready)
  * 5-second FFmpeg auto-reconnect loop (`-fflags +genpts`, `-rw_timeout 15000000`)
  * Clean `liveBroadcasts.transition(broadcastStatus="complete")` on exit / SIGTERM
- Supports `--auth-only` to generate `token.json` safely on your local PC once.
- Supports `PRE_STREAM_DELAY_SECONDS` (default 30s in API mode since each run creates a fresh room).
"""

from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional, Tuple

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

# ---- Channel & Repo Config ----
EXPECTED_CHANNEL_ID = os.getenv("EXPECTED_CHANNEL_ID", "UC5yGm_NofKUiFTPdsr7-jJQ")
GITHUB_REPO = os.getenv("GITHUB_REPO", "jaiprksh015/wmh-stream")
RELEASE_TAG = os.getenv("RELEASE_TAG", "videos-v1")

CLIENT_SECRET_FILE = Path("client_secret.json")
TOKEN_FILE = Path("token.json")
STREAM_CACHE_FILE = Path("yt_stream_cache.json")
THUMBNAIL_FILE = Path(os.getenv("THUMBNAIL_FILE", "wmh_24x7_thumbnail.jpg"))

NORM_DIR = Path(os.getenv("NORM_DIR", "work/norm"))
RAW_DIR = Path(os.getenv("RAW_DIR", "work/raw"))

SCOPES = ["https://www.googleapis.com/auth/youtube"]

# ---- Permanent 24/7 SEO Metadata ----
PERMANENT_TITLE = os.getenv(
    "LIVE_TITLE",
    "24/7 LIVE: रहस्यों की दुनिया | दुनिया के अनसुलझे रहस्य | World Mysteries Hindi",
)
PERMANENT_CATEGORY_ID = os.getenv("LIVE_CATEGORY_ID", "24")  # 24 = Entertainment
PRIVACY_STATUS = os.getenv("LIVE_PRIVACY", "public")

PERMANENT_DESCRIPTION = (
    "🔴 24/7 LIVE: रहस्यों की दुनिया — World Mysteries Hindi (@worldmysterieshindi)\n\n"
    "दुनिया और भारत के सबसे बड़े अनसुलझे रहस्यों, ऐतिहासिक घटनाओं, साइंस मिस्ट्रीज़, पौराणिक कथाओं "
    "और चर्चित केस स्टडीज़ पर आधारित नॉन-स्टॉप डॉक्यूमेंट्री लाइव स्ट्रीम।\n\n"
    "इस 24/7 लाइव में क्या देखें:\n"
    "• भारत और दुनिया के अनसुलझे रहस्य (Unsolved Mysteries in Hindi)\n"
    "• नेताजी सुभाष चंद्र बोस और ऐतिहासिक गुप्त खज़ाने\n"
    "• बरमूडा ट्रायंगल, रूपकुंड झील, Cicada 3301 और पद्मनाभस्वामी मंदिर\n"
    "• विज्ञान, DNA, पुनर्जन्म और पौराणिक कहानियाँ\n"
    "• चर्चित केस स्टडीज़ और जांच आधारित डॉक्यूमेंट्री\n\n"
    "🔔 नए रहस्यमयी वीडियो और लगातार लाइव के लिए सब्सक्राइब करें:\n"
    "https://www.youtube.com/@worldmysterieshindi\n\n"
    "⚠️ Disclaimer: यह लाइव स्ट्रीम सार्वजनिक स्रोतों, रिपोर्ट्स और ऐतिहासिक दस्तावेज़ों पर आधारित "
    "शैक्षिक व मनोरंजन (Documentary/Analysis) प्रस्तुति है।\n\n"
    "#WorldMysteriesHindi #UnsolvedMysteries #RahasyoKiDuniya #HindiDocumentary "
    "#24x7Live #IndianMysteries #LiveNow #MysteryInHindi #UnsolvedCases #HistoricalMysteries"
)

PERMANENT_TAGS = [
    "World Mysteries Hindi",
    "रहस्यों की दुनिया",
    "24/7 live",
    "unsolved mysteries in hindi",
    "hindi documentary",
    "indian mysteries",
    "mystery live stream",
    "unsolved cases india",
    "netaji subhas chandra bose mystery",
    "cicada 3301 hindi",
    "roopkund lake mystery",
    "bermuda triangle hindi",
    "padmanabhaswamy temple mystery",
    "rahasya videos",
    "hindi mystery channel",
    "live documentary hindi",
    "unexplained mysteries",
    "history mysteries in hindi",
]

# ---- Timing & Encoding Config ----
MAX_RUNTIME_MINUTES = int(os.getenv("MAX_RUNTIME_MINUTES", "340"))
PRE_STREAM_DELAY_SECONDS = int(os.getenv("PRE_STREAM_DELAY_SECONDS", "30"))
RECONNECT_DELAY_SECONDS = int(os.getenv("RECONNECT_DELAY_SECONDS", "5"))
UPLOAD_THUMBNAILS = os.getenv("UPLOAD_THUMBNAILS", "true").lower() not in ("0", "false", "no")

START_TIME = time.monotonic()
_stop_requested = False


def _handle_stop_signal(signum, _frame) -> None:
    global _stop_requested
    print(f"\n[Signal] Received signal {signum}; shutting down cleanly.", flush=True)
    _stop_requested = True


def _remaining_seconds() -> Optional[float]:
    if MAX_RUNTIME_MINUTES <= 0:
        return None
    return (MAX_RUNTIME_MINUTES * 60) - (time.monotonic() - START_TIME)


def _sleep_interruptible(seconds: int, label: str = "") -> None:
    if seconds <= 0:
        return
    if label:
        print(f"[Wait] {label} ({seconds}s)...", flush=True)
    end = time.monotonic() + seconds
    while not _stop_requested and time.monotonic() < end:
        time.sleep(min(1.0, end - time.monotonic()))


def verify_channel(youtube) -> Tuple[str, str]:
    resp = youtube.channels().list(part="id,snippet", mine=True).execute()
    items = resp.get("items", [])
    if not items:
        print("ERROR: Is Google login ke sath koi YouTube channel nahi mila.", file=sys.stderr)
        sys.exit(1)
    ch_id = items[0]["id"]
    ch_title = items[0].get("snippet", {}).get("title", "Unknown")
    return ch_id, ch_title


def get_youtube_client(interactive: bool = False):
    creds: Optional[Credentials] = None
    if TOKEN_FILE.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
            TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")
        elif interactive:
            if not CLIENT_SECRET_FILE.exists():
                print(f"ERROR: {CLIENT_SECRET_FILE} nahi mili.", file=sys.stderr)
                sys.exit(1)
            flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRET_FILE), SCOPES)
            creds = flow.run_local_server(
                port=0,
                access_type="offline",
                prompt="select_account consent",
                open_browser=True,
            )
            temp_yt = build("youtube", "v3", credentials=creds)
            ch_id, ch_title = verify_channel(temp_yt)
            if ch_id != EXPECTED_CHANNEL_ID:
                print(
                    f"\nERROR: Galat channel select hua!\n"
                    f"  Mila:     {ch_title} ({ch_id})\n"
                    f"  Chahiye:  World Mysteries Hindi ({EXPECTED_CHANNEL_ID})\n"
                    f"Safety ke liye token.json save NAHI kiya gaya.",
                    file=sys.stderr,
                )
                sys.exit(2)
            TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")
            print(f"[OK] Sahi channel verified & token.json saved: {ch_title} ({ch_id})", flush=True)
            return temp_yt
        else:
            print(
                "ERROR: token.json missing ya invalid hai. "
                "Local PC par `python auto_live_streamer.py --auth-only` chalayein.",
                file=sys.stderr,
            )
            sys.exit(1)

    yt = build("youtube", "v3", credentials=creds)
    ch_id, ch_title = verify_channel(yt)
    if ch_id != EXPECTED_CHANNEL_ID:
        print(
            f"ERROR: token.json galat channel ({ch_title} / {ch_id}) ka hai! "
            f"Expected: {EXPECTED_CHANNEL_ID}",
            file=sys.stderr,
        )
        sys.exit(2)
    print(f"[Auth] Verified channel: {ch_title} ({ch_id})", flush=True)
    return yt


def get_or_create_stream(youtube) -> Tuple[str, str]:
    """Reuse a single persistent RTMP liveStream resource for API mode."""
    if STREAM_CACHE_FILE.exists():
        try:
            data = json.loads(STREAM_CACHE_FILE.read_text(encoding="utf-8"))
            if data.get("stream_id") and data.get("rtmp_url"):
                return str(data["stream_id"]), str(data["rtmp_url"])
        except Exception:
            pass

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
                print(f"[API] Reusing existing stream: {stream_id}", flush=True)
                return stream_id, rtmp_url
    except HttpError as exc:
        print(f"[API] Could not list existing streams ({exc}); creating new one.", flush=True)

    resp = youtube.liveStreams().insert(
        part="snippet,cdn,contentDetails",
        body={
            "snippet": {
                "title": "WMH Auto Stream Ingestion",
                "description": "Reusable 1080p RTMP ingestion stream for World Mysteries Hindi",
            },
            "cdn": {
                "frameRate": "30fps",
                "ingestionType": "rtmp",
                "resolution": "1080p",
            },
            "contentDetails": {"isReusable": True},
        },
    ).execute()
    stream_id = resp["id"]
    ing = resp["cdn"]["ingestionInfo"]
    rtmp_url = f"{ing['ingestionAddress'].rstrip('/')}/{ing['streamName']}"
    STREAM_CACHE_FILE.write_text(
        json.dumps({"stream_id": stream_id, "rtmp_url": rtmp_url}, indent=2),
        encoding="utf-8",
    )
    print(f"[API] Created reusable stream: {stream_id}", flush=True)
    return stream_id, rtmp_url


def create_and_bind_broadcast(youtube, stream_id: str) -> str:
    """Create a fresh YouTube liveBroadcast, set SEO metadata + category + thumbnail, and bind."""
    safe_title = PERMANENT_TITLE[:100]
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    broadcast = youtube.liveBroadcasts().insert(
        part="snippet,status,contentDetails",
        body={
            "snippet": {
                "title": safe_title,
                "description": PERMANENT_DESCRIPTION,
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
                "monitorStream": {"enableMonitorStream": False},
            },
        },
    ).execute()
    broadcast_id = broadcast["id"]

    # Set Entertainment category + tags on the underlying video resource (costs ~50 units)
    try:
        youtube.videos().update(
            part="snippet",
            body={
                "id": broadcast_id,
                "snippet": {
                    "title": safe_title,
                    "description": PERMANENT_DESCRIPTION,
                    "tags": PERMANENT_TAGS,
                    "categoryId": PERMANENT_CATEGORY_ID,
                },
            },
        ).execute()
        print(f"[API] SEO applied (Category {PERMANENT_CATEGORY_ID}, {len(PERMANENT_TAGS)} tags).", flush=True)
    except HttpError as exc:
        print(f"[API] SEO update skipped ({exc})", flush=True)

    # Bind to reusable RTMP stream
    youtube.liveBroadcasts().bind(
        part="id,contentDetails",
        id=broadcast_id,
        streamId=stream_id,
    ).execute()

    # Upload permanent thumbnail
    if UPLOAD_THUMBNAILS and THUMBNAIL_FILE.exists():
        try:
            youtube.thumbnails().set(
                videoId=broadcast_id,
                media_body=MediaFileUpload(str(THUMBNAIL_FILE), mimetype="image/jpeg"),
            ).execute()
            print(f"[API] Thumbnail uploaded: {THUMBNAIL_FILE}", flush=True)
        except HttpError as exc:
            print(f"[API] Thumbnail upload skipped ({exc})", flush=True)

    print(f"[API] Fresh broadcast ready: https://www.youtube.com/watch?v={broadcast_id}", flush=True)
    return broadcast_id


def complete_broadcast(youtube, broadcast_id: str) -> None:
    try:
        youtube.liveBroadcasts().transition(
            broadcastStatus="complete",
            id=broadcast_id,
            part="id,status",
        ).execute()
        print(f"[API] Broadcast completed cleanly: {broadcast_id}", flush=True)
    except HttpError as exc:
        print(f"[API] Complete transition note ({exc}); enableAutoStop will close it.", flush=True)


def list_release_mp4_assets() -> List[Tuple[str, str]]:
    url = f"https://api.github.com/repos/{GITHUB_REPO}/releases/tags/{RELEASE_TAG}"
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": "wmh-streamer"})
    gh_token = os.getenv("GITHUB_TOKEN", "").strip()
    if gh_token:
        req.add_header("Authorization", f"Bearer {gh_token}")
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    assets = [
        (a["name"], a["browser_download_url"])
        for a in data.get("assets", [])
        if str(a.get("name", "")).lower().endswith(".mp4")
    ]
    return sorted(assets, key=lambda x: x[0])


def ensure_normalized_videos() -> List[Path]:
    """Ensure all MP4s from GitHub Release exist as normalized 1080p30 H.264/AAC files."""
    if not shutil.which("ffmpeg"):
        print("ERROR: ffmpeg missing from PATH.", file=sys.stderr)
        sys.exit(1)

    NORM_DIR.mkdir(parents=True, exist_ok=True)
    RAW_DIR.mkdir(parents=True, exist_ok=True)

    existing = sorted(p for p in NORM_DIR.glob("*.mp4") if p.stat().st_size > 1_000_000)
    try:
        assets = list_release_mp4_assets()
    except Exception as exc:
        if existing:
            print(f"[Cache] GitHub release check failed ({exc}); using {len(existing)} cached MP4s.", flush=True)
            return existing
        raise

    print(f"[Release] Found {len(assets)} MP4 assets in {GITHUB_REPO}@{RELEASE_TAG}.", flush=True)
    for name, dl_url in assets:
        out_path = NORM_DIR / name
        if out_path.exists() and out_path.stat().st_size > 1_000_000:
            continue
        raw_path = RAW_DIR / name
        print(f"[Download] {name} ...", flush=True)
        urllib.request.urlretrieve(dl_url, str(raw_path))
        print(f"[Normalize] {name} -> 1080p30 H.264/AAC ...", flush=True)
        tmp_path = NORM_DIR / f".tmp_{name}"
        subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning",
                "-i", str(raw_path),
                "-vf", "scale=1920:1080:force_original_aspect_ratio=decrease,"
                       "pad=1920:1080:(ow-iw)/2:(oh-ih)/2,fps=30,format=yuv420p",
                "-c:v", "libx264", "-preset", "veryfast", "-profile:v", "high",
                "-b:v", "3200k", "-maxrate", "3200k", "-bufsize", "6400k",
                "-g", "60", "-keyint_min", "60", "-sc_threshold", "0",
                "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2",
                "-movflags", "+faststart",
                str(tmp_path),
            ],
            check=True,
        )
        tmp_path.replace(out_path)
        raw_path.unlink(missing_ok=True)

    ready = sorted(p for p in NORM_DIR.glob("*.mp4") if p.stat().st_size > 1_000_000)
    print(f"[Ready] {len(ready)} normalized videos ready in {NORM_DIR}.", flush=True)
    return ready


def build_playlist_file(videos: List[Path], target: Path) -> None:
    shuffled = list(videos)
    random.shuffle(shuffled)
    lines = []
    # Repeat list multiple times so a single concat run comfortably spans the whole slot
    for _ in range(4):
        for v in shuffled:
            escaped = str(v.resolve()).replace("'", "'\\''")
            lines.append(f"file '{escaped}'")
        random.shuffle(shuffled)
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")


def stream_loop(videos: List[Path], rtmp_url: str) -> None:
    """Push continuous RTMP stream with 5s auto-reconnect loop until runtime expires."""
    with tempfile.TemporaryDirectory() as tmp:
        playlist_path = Path(tmp) / "playlist.txt"
        while not _stop_requested:
            rem = _remaining_seconds()
            if rem is not None and rem < 60:
                print(f"[Slot] Remaining runtime {int(rem)}s < 60s; ending slot cleanly.", flush=True)
                return

            build_playlist_file(videos, playlist_path)
            cmd = [
                "ffmpeg", "-hide_banner", "-loglevel", "warning",
                "-re",
                "-fflags", "+genpts",
                "-f", "concat", "-safe", "0",
                "-i", str(playlist_path),
                "-c", "copy",
                "-rw_timeout", "15000000",
                "-f", "flv",
                rtmp_url,
            ]
            print(f"[FFmpeg] Starting stream ({len(videos)} videos shuffled, -c copy)...", flush=True)
            proc = subprocess.Popen(cmd)
            try:
                while proc.poll() is None:
                    rem = _remaining_seconds()
                    if _stop_requested or (rem is not None and rem <= 0):
                        print("[FFmpeg] Stopping stream cleanly...", flush=True)
                        proc.terminate()
                        try:
                            proc.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                        return
                    time.sleep(2)
                print(f"[FFmpeg] Exited with code {proc.returncode}.", flush=True)
            except KeyboardInterrupt:
                proc.terminate()
                raise

            if _stop_requested:
                return
            _sleep_interruptible(RECONNECT_DELAY_SECONDS, "Auto-reconnecting FFmpeg")


def main() -> None:
    parser = argparse.ArgumentParser(description="WMH YouTube Data API v3 Live Streamer")
    parser.add_argument("--auth-only", action="store_true", help="Authorize WMH channel & save token.json")
    parser.add_argument("--prepare-only", action="store_true", help="Download & normalize release videos only")
    args = parser.parse_args()

    signal.signal(signal.SIGTERM, _handle_stop_signal)
    signal.signal(signal.SIGINT, _handle_stop_signal)

    if args.auth_only:
        get_youtube_client(interactive=True)
        return

    if args.prepare_only:
        videos = ensure_normalized_videos()
        if not videos:
            print("ERROR: No videos available after prepare step.", file=sys.stderr)
            sys.exit(1)
        return

    youtube = get_youtube_client(interactive=False)
    videos = ensure_normalized_videos()
    if not videos:
        print("ERROR: No videos available to stream.", file=sys.stderr)
        sys.exit(1)

    _sleep_interruptible(PRE_STREAM_DELAY_SECONDS, "Pre-stream buffer before creating broadcast")
    if _stop_requested:
        return

    stream_id, rtmp_url = get_or_create_stream(youtube)
    broadcast_id = create_and_bind_broadcast(youtube, stream_id)
    try:
        stream_loop(videos, rtmp_url)
    finally:
        complete_broadcast(youtube, broadcast_id)


if __name__ == "__main__":
    main()
