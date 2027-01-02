#!/usr/bin/env python3
"""
World Mysteries Hindi (@worldmysterieshindi)
Automated YouTube Data API v3 Live Streamer (1 Slot = 1 Video Loop Mode)

Features:
- NO yt-dlp needed on GitHub Actions IPs (reads MP4s from GitHub Release `videos-v1` + `videos_norm` cache).
- Verifies authorized YouTube channel ID is `UC5yGm_NofKUiFTPdsr7-jJQ` (World Mysteries Hindi).
- Default mode (`SLOT_MODE=single_video`):
  * Picks ONE video per ~5h40m slot in strict sequential order from `catalog.json` (`1 -> 2 -> ... -> N -> 1`).
  * Remembers the last played index via `[WMH_IDX:NN]` marker in the previous YouTube broadcast description
    so ephemeral GitHub runners NEVER lose their place.
  * Creates a fresh YouTube `liveBroadcast` with:
    - THAT video's exact original title (<=100 chars)
    - THAT video's exact original thumbnail (`meta_to_upload/<id>.jpg`)
    - THAT video's exact original description (+ SEO hashtags & `[WMH_IDX:NN]` marker)
    - Category ID `24` (Entertainment) & Privacy `public` (watch hours count)
  * Streams that ONE video on loop (`-stream_loop -1 -c copy`) with 5s auto-reconnect.
  * Transitions the broadcast cleanly to `complete` on exit / SIGTERM.
- Also supports `SLOT_MODE=all_shuffle` if ever desired.
- Supports `--auth-only` (local OAuth) and `--prepare-only` (release download + 1080p30 normalize).
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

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
VERTICAL_STREAM_CACHE_FILE = Path("yt_stream_vertical_cache.json")
ENABLE_VERTICAL_LIVE = os.getenv("ENABLE_VERTICAL_LIVE", "false").lower() not in ("0", "false", "no")
CATALOG_FILE = Path(os.getenv("CATALOG_FILE", "catalog.json"))
SHORTS_CATALOG_FILE = Path(os.getenv("SHORTS_CATALOG_FILE", "shorts_catalog.json"))
SHORTS_DIR = Path(os.getenv("SHORTS_DIR", "shorts"))
SHORTS_NORM_DIR = Path(os.getenv("SHORTS_NORM_DIR", "shorts_norm"))
META_DIR = Path(os.getenv("META_DIR", "meta_to_upload"))
FALLBACK_THUMBNAIL = Path(os.getenv("THUMBNAIL_FILE", "wmh_24x7_thumbnail.jpg"))

NORM_DIR = Path(os.getenv("NORM_DIR", "videos_norm"))
RAW_DIR = Path(os.getenv("RAW_DIR", "work/raw"))

SCOPES = ["https://www.googleapis.com/auth/youtube"]

# ---- Slot Mode Config ----
# "single_video" = 1 slot (~5h40m) loops ONE video with its own original title & original thumbnail
# "all_shuffle"  = 1 slot loops all videos shuffled with permanent 24/7 title & thumbnail
SLOT_MODE = os.getenv("SLOT_MODE", "single_video").strip().lower()

PERMANENT_TITLE = os.getenv(
    "LIVE_TITLE",
    "24/7 LIVE: रहस्यों की दुनिया | दुनिया के अनसुलझे रहस्य | World Mysteries Hindi",
)
PERMANENT_CATEGORY_ID = os.getenv("LIVE_CATEGORY_ID", "22")  # 22 = People & Blogs (lifetime permanent)
PERMANENT_LANGUAGE = os.getenv("LIVE_LANGUAGE", "hi")  # Hindi
PERMANENT_LOCATION = os.getenv("LIVE_LOCATION", "India")
PRIVACY_STATUS = os.getenv("LIVE_PRIVACY", "public")

PERMANENT_TAGS = [
    "World Mysteries Hindi",
    "रहस्यों की दुनिया",
    "अनसुलझे रहस्य",
    "हिंदी डॉक्यूमेंट्री",
    "भारत के रहस्य",
    "24/7 लाइव",
    "mystery live stream",
    "unsolved mysteries in hindi",
    "hindi documentary",
    "indian mysteries",
    "rahasya videos",
    "live documentary hindi",
    "world mysteries live",
]


def build_seo_tags(title: str, is_short: bool = False) -> List[str]:
    """Combine topic-specific tags extracted from the video title with high-search Hindi tags (<=500 chars)."""
    tags: List[str] = []
    seen = set()

    def _add(t: str) -> None:
        cleaned = re.sub(r"[#\[\]|]+", " ", t).strip()
        cleaned = re.sub(r"\s+", " ", cleaned)[:30].strip()
        if not cleaned or len(cleaned) < 3:
            return
        key = cleaned.lower()
        if key in seen:
            return
        if sum(len(x) + 1 for x in tags) + len(cleaned) > 460:
            return
        seen.add(key)
        tags.append(cleaned)

    for part in re.split(r"[|:\-—]+", title):
        part = part.strip()
        if 3 <= len(part) <= 30:
            _add(part)
        else:
            words = [w for w in part.split() if len(w) >= 4]
            if len(words) >= 2:
                _add(" ".join(words[:3]))

    if is_short:
        for t in ("shorts live", "hindi shorts", "mystery shorts", "shorts"):
            _add(t)

    for t in PERMANENT_TAGS:
        _add(t)
    return tags


def build_seo_description(raw_desc: str, title: str, marker: str, is_short: bool = False) -> str:
    """Ensure every live has a rich, searchable Hindi + topic SEO description while preserving marker."""
    body = (raw_desc or "").strip()
    if len(body) < 120:
        header = (
            f"🔴 LIVE: {title}\n\n"
            f"World Mysteries Hindi (@worldmysterieshindi) की {'Shorts वर्टिकल' if is_short else '24/7'} लाइव स्ट्रीम में आपका स्वागत है।\n"
            "दुनिया और भारत के सबसे बड़े अनसुलझे रहस्यों, ऐतिहासिक घटनाओं, साइंस मिस्ट्रीज़ और चर्चित केस स्टडीज़ पर आधारित प्रस्तुति।\n\n"
            "🔔 रोज़ नई रहस्यमयी वीडियो और लाइव के लिए सब्सक्राइब करें:\n"
            "https://www.youtube.com/@worldmysterieshindi"
        )
        body = f"{header}\n\n{body}".strip() if body else header

    footer = (
        "\n\n#WorldMysteriesHindi #रहस्योंकीदुनिया #UnsolvedMysteries #HindiDocumentary "
        "#IndianMysteries #LiveNow" + (" #Shorts #HindiShorts" if is_short else " #24x7Live")
    )
    if "#WorldMysteriesHindi" not in body:
        body = f"{body}{footer}"
    trimmed = body[: (4850 - len(marker))].rstrip()
    return f"{trimmed}{marker}"

MAX_RUNTIME_MINUTES = int(os.getenv("MAX_RUNTIME_MINUTES", "340"))
PRE_STREAM_DELAY_SECONDS = int(os.getenv("PRE_STREAM_DELAY_SECONDS", "30"))
RECONNECT_DELAY_SECONDS = int(os.getenv("RECONNECT_DELAY_SECONDS", "5"))
UPLOAD_THUMBNAILS = os.getenv("UPLOAD_THUMBNAILS", "true").lower() not in ("0", "false", "no")

IDX_MARKER_RE = re.compile(r"\[WMH_REV_IDX:(\d+)\]")
SHORT_IDX_MARKER_RE = re.compile(r"\[WMH_SHORT_IDX:(\d+)\]")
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


def get_or_create_stream(
    youtube,
    stream_title: str = "WMH Auto Stream Ingestion",
    cache_file: Path = STREAM_CACHE_FILE,
    resolution: str = "1080p",
) -> Tuple[str, str]:
    """Reuse a single persistent RTMP liveStream resource for API mode."""
    if cache_file.exists():
        try:
            data = json.loads(cache_file.read_text(encoding="utf-8"))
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
            if s.get("snippet", {}).get("title") == stream_title:
                ing = s["cdn"]["ingestionInfo"]
                rtmp_url = f"{ing['ingestionAddress'].rstrip('/')}/{ing['streamName']}"
                stream_id = s["id"]
                cache_file.write_text(
                    json.dumps({"stream_id": stream_id, "rtmp_url": rtmp_url}, indent=2),
                    encoding="utf-8",
                )
                print(f"[API] Reusing existing stream ({stream_title}): {stream_id}", flush=True)
                return stream_id, rtmp_url
    except HttpError as exc:
        print(f"[API] Could not list existing streams ({exc}); creating new one.", flush=True)

    resp = youtube.liveStreams().insert(
        part="snippet,cdn,contentDetails",
        body={
            "snippet": {
                "title": stream_title,
                "description": f"Reusable {resolution} RTMP ingestion stream for World Mysteries Hindi",
            },
            "cdn": {
                "frameRate": "30fps",
                "ingestionType": "rtmp",
                "resolution": resolution,
            },
            "contentDetails": {"isReusable": True},
        },
    ).execute()
    stream_id = resp["id"]
    ing = resp["cdn"]["ingestionInfo"]
    rtmp_url = f"{ing['ingestionAddress'].rstrip('/')}/{ing['streamName']}"
    cache_file.write_text(
        json.dumps({"stream_id": stream_id, "rtmp_url": rtmp_url}, indent=2),
        encoding="utf-8",
    )
    print(f"[API] Created reusable stream ({stream_title}): {stream_id}", flush=True)
    return stream_id, rtmp_url


def load_catalog() -> List[Dict[str, object]]:
    if not CATALOG_FILE.exists():
        print(f"[Catalog] {CATALOG_FILE} not found.", flush=True)
        return []
    try:
        data = json.loads(CATALOG_FILE.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return data
    except Exception as exc:
        print(f"[Catalog] Failed to parse {CATALOG_FILE}: {exc}", flush=True)
    return []


def find_next_video_index(youtube, catalog: List[Dict[str, object]]) -> int:
    """Bulletproof next-video picker:
    1) Reads [WMH_IDX:NN] marker from the newest YouTube broadcast description.
    2) Falls back to matching the newest broadcast's title against catalog titles.
    3) Hard guard: never picks the exact same title as the immediately preceding broadcast.
    """
    available_count = len(catalog)
    if available_count <= 0:
        return 0

    latest_title = ""
    chosen_idx: Optional[int] = None
    try:
        resp = youtube.liveBroadcasts().list(
            part="id,snippet",
            broadcastType="all",
            mine=True,
            maxResults=15,
        ).execute()
        items = resp.get("items", [])
        items.sort(key=lambda it: it.get("snippet", {}).get("publishedAt", ""), reverse=True)
        if items:
            latest_title = (items[0].get("snippet", {}).get("title") or "").strip()

        # Pass 1: exact [WMH_IDX:NN] marker on newest broadcast(s)
        for item in items:
            desc = item.get("snippet", {}).get("description", "") or ""
            m = IDX_MARKER_RE.search(desc)
            if m:
                last_idx = int(m.group(1))
                chosen_idx = (last_idx + 1) % available_count
                print(
                    f"[Rotation] Marker [WMH_REV_IDX:{last_idx}] found on {item['id']} -> next index {chosen_idx}",
                    flush=True,
                )
                break

        # Pass 2: title match fallback ONLY if latest broadcast is not from legacy [WMH_IDX:] rotation
        if chosen_idx is None and latest_title and items:
            latest_desc = (items[0].get("snippet", {}).get("description") or "")
            if "[WMH_IDX:" in latest_desc:
                print("[Rotation] Latest broadcast uses legacy [WMH_IDX:] marker; starting new order at index 0.", flush=True)
                chosen_idx = 0
            else:
                norm_latest = latest_title.lower().strip()
                for i, entry in enumerate(catalog):
                    cand_title = str(entry.get("title") or "").strip()[:100].lower()
                    if cand_title and cand_title == norm_latest:
                        chosen_idx = (i + 1) % available_count
                        print(
                            f"[Rotation] Matched latest title '{latest_title}' to index {i} -> next index {chosen_idx}",
                            flush=True,
                        )
                        break
    except HttpError as exc:
        print(f"[Rotation] Could not read previous broadcasts ({exc}); starting at 0.", flush=True)

    if chosen_idx is None:
        chosen_idx = 0
        print("[Rotation] No marker or title match found; starting at index 0.", flush=True)

    # Pass 3: hard never-repeat-previous-video guard
    if latest_title and available_count > 1:
        cand = str(catalog[chosen_idx].get("title") or "").strip()[:100].lower()
        if cand == latest_title.lower().strip():
            bumped = (chosen_idx + 1) % available_count
            print(
                f"[Rotation] Guard prevented repeating '{latest_title}'; bumped {chosen_idx} -> {bumped}",
                flush=True,
            )
            chosen_idx = bumped

    return chosen_idx


def create_and_bind_broadcast(
    youtube,
    stream_id: str,
    title: str,
    description: str,
    thumbnail_path: Optional[Path],
    allow_fallback_thumb: bool = True,
    tags: Optional[List[str]] = None,
) -> str:
    """Create a fresh YouTube liveBroadcast, apply SEO metadata + category + thumbnail, and bind."""
    safe_title = title.strip()[:100]
    safe_desc = description.strip()[:4900]
    seo_tags = tags if tags else build_seo_tags(safe_title)
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    broadcast = youtube.liveBroadcasts().insert(
        part="snippet,status,contentDetails",
        body={
            "snippet": {
                "title": safe_title,
                "description": safe_desc,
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

    # Apply ALL permanent metadata settings & verify them before going live:
    # - Category: People & Blogs (22)
    # - Language: Hindi (hi)
    # - Paid promotion: No (hasPaidProductPlacement=False)
    # - Altered / AI content: No (containsSyntheticMedia=False)
    # - Location: India
    # - Recording date: current UTC broadcast date
    try:
        youtube.videos().update(
            part="snippet,status,recordingDetails,paidProductPlacementDetails",
            body={
                "id": broadcast_id,
                "snippet": {
                    "title": safe_title,
                    "description": safe_desc,
                    "tags": seo_tags,
                    "categoryId": PERMANENT_CATEGORY_ID,
                    "defaultLanguage": PERMANENT_LANGUAGE,
                    "defaultAudioLanguage": PERMANENT_LANGUAGE,
                },
                "status": {
                    "privacyStatus": PRIVACY_STATUS,
                    "selfDeclaredMadeForKids": False,
                    "containsSyntheticMedia": False,
                },
                "recordingDetails": {
                    "locationDescription": PERMANENT_LOCATION,
                    "recordingDate": now_iso,
                },
                "paidProductPlacementDetails": {
                    "hasPaidProductPlacement": False,
                },
            },
        ).execute()
        # Verify applied metadata immediately
        check = youtube.videos().list(
            part="snippet,status,recordingDetails,paidProductPlacementDetails",
            id=broadcast_id,
        ).execute().get("items", [{}])[0]
        csn = check.get("snippet", {})
        cst = check.get("status", {})
        crd = check.get("recordingDetails", {})
        cpp = check.get("paidProductPlacementDetails", {})
        print(
            f"[API Check] id={broadcast_id} | cat={csn.get('categoryId')} (People&Blogs=22) | "
            f"lang={csn.get('defaultLanguage')}/{csn.get('defaultAudioLanguage')} | "
            f"paidPromo={cpp.get('hasPaidProductPlacement')} | "
            f"aiUse={cst.get('containsSyntheticMedia')} | "
            f"loc={crd.get('locationDescription')} | "
            f"recDate={crd.get('recordingDate')} | tags={len(csn.get('tags', []))}",
            flush=True,
        )
    except HttpError as exc:
        print(f"[API] Full metadata update fallback ({exc}); retrying core snippet...", flush=True)
        try:
            youtube.videos().update(
                part="snippet",
                body={
                    "id": broadcast_id,
                    "snippet": {
                        "title": safe_title,
                        "description": safe_desc,
                        "tags": seo_tags,
                        "categoryId": PERMANENT_CATEGORY_ID,
                        "defaultLanguage": PERMANENT_LANGUAGE,
                        "defaultAudioLanguage": PERMANENT_LANGUAGE,
                    },
                },
            ).execute()
        except HttpError as exc2:
            print(f"[API] Video metadata update skipped ({exc2})", flush=True)

    # Bind to reusable RTMP stream
    youtube.liveBroadcasts().bind(
        part="id,contentDetails",
        id=broadcast_id,
        streamId=stream_id,
    ).execute()

    # Upload matching original thumbnail (only fall back to permanent banner when allowed)
    chosen_thumb = (
        thumbnail_path
        if (thumbnail_path and thumbnail_path.exists())
        else (FALLBACK_THUMBNAIL if (allow_fallback_thumb and FALLBACK_THUMBNAIL.exists()) else None)
    )
    if UPLOAD_THUMBNAILS and chosen_thumb:
        try:
            youtube.thumbnails().set(
                videoId=broadcast_id,
                media_body=MediaFileUpload(str(chosen_thumb), mimetype="image/jpeg"),
            ).execute()
            print(f"[API] Thumbnail uploaded: {chosen_thumb}", flush=True)
        except HttpError as exc:
            print(f"[API] Thumbnail upload skipped ({exc})", flush=True)

    print(f"[API] Fresh broadcast ready: https://www.youtube.com/watch?v={broadcast_id} | {safe_title}", flush=True)
    return broadcast_id


def complete_broadcast(youtube, broadcast_id: str) -> None:
    try:
        youtube.liveBroadcasts().transition(
            broadcastStatus="complete",
            id=broadcast_id,
            part="id,status",
        ).execute()
        print(f"[API] Broadcast completed cleanly: {broadcast_id}", flush=True)
    except Exception as exc:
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
    for _ in range(4):
        for v in shuffled:
            escaped = str(v.resolve()).replace("'", "'\\''")
            lines.append(f"file '{escaped}'")
        random.shuffle(shuffled)
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _run_ffmpeg_until_done(cmd: List[str], label: str) -> None:
    while not _stop_requested:
        rem = _remaining_seconds()
        if rem is not None and rem < 60:
            print(f"[Slot] Remaining runtime {int(rem)}s < 60s; ending slot cleanly.", flush=True)
            return

        print(f"[FFmpeg] Starting {label}...", flush=True)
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


def load_shorts_catalog() -> List[Dict[str, object]]:
    if not SHORTS_CATALOG_FILE.exists():
        return []
    try:
        data = json.loads(SHORTS_CATALOG_FILE.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return data
    except Exception as exc:
        print(f"[Shorts] Failed to parse {SHORTS_CATALOG_FILE}: {exc}", flush=True)
    return []


def find_next_short_index(youtube, available_count: int) -> int:
    if available_count <= 0:
        return 0
    try:
        resp = youtube.liveBroadcasts().list(
            part="id,snippet",
            broadcastType="all",
            mine=True,
            maxResults=25,
        ).execute()
        items = resp.get("items", [])
        items.sort(key=lambda it: it.get("snippet", {}).get("publishedAt", ""), reverse=True)
        for item in items:
            desc = item.get("snippet", {}).get("description", "") or ""
            m = SHORT_IDX_MARKER_RE.search(desc)
            if m:
                last_idx = int(m.group(1))
                nxt = (last_idx + 1) % available_count
                print(f"[ShortsRotation] Marker [WMH_SHORT_IDX:{last_idx}] -> next index {nxt}", flush=True)
                return nxt
    except HttpError as exc:
        print(f"[ShortsRotation] Could not read previous short index ({exc}); starting at 0.", flush=True)
    print("[ShortsRotation] No previous [WMH_SHORT_IDX] marker found; starting at index 0.", flush=True)
    return 0


def ensure_normalized_short(mp4_name: str) -> Optional[Path]:
    """Normalize ONE vertical Short (720x1280 30fps H.264/AAC) into shorts_norm/ for -c copy streaming."""
    src = SHORTS_DIR / mp4_name
    if not src.exists():
        print(f"[Shorts] Source missing: {src}", flush=True)
        return None
    SHORTS_NORM_DIR.mkdir(parents=True, exist_ok=True)
    out = SHORTS_NORM_DIR / mp4_name
    if out.exists() and out.stat().st_size > 100_000:
        return out
    tmp = SHORTS_NORM_DIR / f".tmp_{mp4_name}"
    print(f"[Shorts] Normalizing {mp4_name} -> 720x1280 30fps H.264/AAC...", flush=True)
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning",
            "-i", str(src),
            "-vf", "scale=720:1280:force_original_aspect_ratio=decrease,"
                   "pad=720:1280:(ow-iw)/2:(oh-ih)/2,fps=30,format=yuv420p",
            "-c:v", "libx264", "-preset", "fast", "-profile:v", "main",
            "-b:v", "2500k", "-maxrate", "2500k", "-bufsize", "5000k",
            "-g", "60", "-keyint_min", "60", "-sc_threshold", "0",
            "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2",
            "-movflags", "+faststart",
            str(tmp),
        ],
        check=True,
    )
    tmp.replace(out)
    return out


def stream_dual_loops(
    h_video_path: Path,
    h_rtmp_url: str,
    v_short_path: Optional[Path] = None,
    v_rtmp_url: Optional[str] = None,
) -> None:
    """Loop horizontal 16:9 long video AND vertical 9:16 Short simultaneously with -c copy."""
    h_cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "warning",
        "-re", "-fflags", "+genpts", "-stream_loop", "-1",
        "-i", str(h_video_path.resolve()),
        "-c", "copy", "-rw_timeout", "15000000", "-f", "flv", h_rtmp_url,
    ]
    if not (v_short_path and v_rtmp_url):
        _run_ffmpeg_until_done(h_cmd, f"horizontal 16:9 loop ({h_video_path.name}, -c copy)")
        return

    v_cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "warning",
        "-re", "-fflags", "+genpts", "-stream_loop", "-1",
        "-i", str(v_short_path.resolve()),
        "-c", "copy", "-rw_timeout", "15000000", "-f", "flv", v_rtmp_url,
    ]
    t_h = threading.Thread(
        target=_run_ffmpeg_until_done,
        args=(h_cmd, f"horizontal 16:9 loop ({h_video_path.name}, -c copy)"),
        daemon=False,
    )
    t_v = threading.Thread(
        target=_run_ffmpeg_until_done,
        args=(v_cmd, f"vertical 9:16 Short loop ({v_short_path.name}, -c copy)"),
        daemon=False,
    )
    t_h.start()
    t_v.start()
    t_h.join()
    t_v.join()


def stream_single_video_loop(video_path: Path, rtmp_url: str, vertical_rtmp_url: Optional[str] = None) -> None:
    """Loop ONE normalized MP4 seamlessly for the entire slot (optionally dual 16:9 + 9:16)."""
    src = str(video_path.resolve())
    h_cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "warning",
        "-re",
        "-fflags", "+genpts",
        "-stream_loop", "-1",
        "-i", src,
        "-c", "copy",
        "-rw_timeout", "15000000",
        "-f", "flv",
        rtmp_url,
    ]
    if not vertical_rtmp_url:
        _run_ffmpeg_until_done(h_cmd, f"single-video 16:9 loop ({video_path.name}, -c copy)")
        return

    # 9:16 vertical HD (720x1280) with blurred background & centered 16:9 video (fast on free runners)
    v_filter = (
        "[0:v]split=2[bg][fg];"
        "[bg]scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280,boxblur=10:2[bg2];"
        "[fg]scale=720:-2[fg2];"
        "[bg2][fg2]overlay=(W-w)/2:(H-h)/2,format=yuv420p[outv]"
    )
    v_cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "warning",
        "-re",
        "-fflags", "+genpts",
        "-stream_loop", "-1",
        "-i", src,
        "-filter_complex", v_filter,
        "-map", "[outv]",
        "-map", "0:a?",
        "-c:v", "libx264", "-preset", "ultrafast", "-profile:v", "main",
        "-b:v", "2500k", "-maxrate", "2500k", "-bufsize", "5000k",
        "-g", "60", "-keyint_min", "60", "-r", "30",
        "-c:a", "copy",
        "-rw_timeout", "15000000",
        "-f", "flv",
        vertical_rtmp_url,
    ]
    t_h = threading.Thread(
        target=_run_ffmpeg_until_done,
        args=(h_cmd, f"horizontal 16:9 loop ({video_path.name}, -c copy)"),
        daemon=False,
    )
    t_v = threading.Thread(
        target=_run_ffmpeg_until_done,
        args=(v_cmd, f"vertical 9:16 loop ({video_path.name}, 720x1280 ultrafast)"),
        daemon=False,
    )
    t_h.start()
    t_v.start()
    t_h.join()
    t_v.join()


def stream_all_shuffle_loop(videos: List[Path], rtmp_url: str) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        playlist_path = Path(tmp) / "playlist.txt"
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
        _run_ffmpeg_until_done(cmd, f"all-shuffle loop ({len(videos)} videos, -c copy)")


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

    if SLOT_MODE == "single_video":
        available_by_name = {p.name: p for p in videos}
        catalog = [
            item for item in load_catalog()
            if str(item.get("mp4", "")) in available_by_name
        ]
        if not catalog:
            print("[Catalog] No matching catalog entries found; falling back to raw filename order.", flush=True)
            catalog = [
                {"id": p.stem, "mp4": p.name, "thumb": "", "title": p.stem, "description": ""}
                for p in videos
            ]

        idx = find_next_video_index(youtube, catalog)
        item = catalog[idx]
        mp4_path = available_by_name[str(item["mp4"])]
        thumb_name = str(item.get("thumb") or "").strip()
        thumb_path = (META_DIR / thumb_name) if thumb_name else None
        raw_title = str(item.get("title") or mp4_path.stem).strip()
        raw_desc = str(item.get("description") or "").strip()
        if not raw_desc:
            raw_desc = f"World Mysteries Hindi (@worldmysterieshindi) — {raw_title}"
        marker = f"\n\n[WMH_REV_IDX:{idx}]"
        final_desc = build_seo_description(raw_desc, raw_title, marker, is_short=False)
        seo_tags = build_seo_tags(raw_title, is_short=False)

        print(
            f"[Slot] Mode=single_video | Index {idx + 1}/{len(catalog)} | "
            f"Video={mp4_path.name} | Thumb={thumb_path} | Tags={len(seo_tags)} | DualVertical={ENABLE_VERTICAL_LIVE}",
            flush=True,
        )
        broadcast_id = create_and_bind_broadcast(
            youtube, stream_id, raw_title, final_desc, thumb_path, tags=seo_tags
        )
        v_broadcast_id: Optional[str] = None
        v_rtmp_url: Optional[str] = None
        v_short_path: Optional[Path] = None
        if ENABLE_VERTICAL_LIVE:
            try:
                shorts_cat = load_shorts_catalog()
                if shorts_cat:
                    s_idx = find_next_short_index(youtube, len(shorts_cat))
                    s_item = shorts_cat[s_idx]
                    s_mp4 = str(s_item.get("mp4") or "")
                    v_short_path = ensure_normalized_short(s_mp4)
                    if v_short_path:
                        v_stream_id, v_rtmp_url = get_or_create_stream(
                            youtube,
                            stream_title="WMH Auto Stream Ingestion Vertical",
                            cache_file=VERTICAL_STREAM_CACHE_FILE,
                            resolution="720p",
                        )
                        s_title = str(s_item.get("title") or v_short_path.stem).strip()
                        if "#shorts" not in s_title.lower() and len(s_title) <= 92:
                            s_title = f"{s_title} #Shorts"
                        s_marker = f"\n\n[WMH_SHORT_IDX:{s_idx}]"
                        s_raw_desc = str(s_item.get("description") or "").strip()
                        s_desc = build_seo_description(s_raw_desc, s_title, s_marker, is_short=True)
                        s_tags = build_seo_tags(s_title, is_short=True)
                        print(
                            f"[Vertical] Short {s_idx + 1}/{len(shorts_cat)} | File={s_mp4} | "
                            f"Title={s_title} | Tags={len(s_tags)}",
                            flush=True,
                        )
                        v_broadcast_id = create_and_bind_broadcast(
                            youtube,
                            v_stream_id,
                            s_title,
                            s_desc,
                            None,
                            allow_fallback_thumb=False,
                            tags=s_tags,
                        )
                else:
                    print("[Vertical] shorts_catalog.json missing/empty; skipping vertical Short live.", flush=True)
            except Exception as exc:
                print(f"[Vertical] Setup failed ({exc}); continuing with horizontal live only.", flush=True)
                v_broadcast_id = None
                v_rtmp_url = None
                v_short_path = None
        try:
            stream_dual_loops(mp4_path, rtmp_url, v_short_path, v_rtmp_url)
        finally:
            complete_broadcast(youtube, broadcast_id)
            if v_broadcast_id:
                complete_broadcast(youtube, v_broadcast_id)
    else:
        desc = (
            "🔴 24/7 LIVE: रहस्यों की दुनिया — World Mysteries Hindi (@worldmysterieshindi)\n\n"
            "#WorldMysteriesHindi #UnsolvedMysteries #HindiDocumentary #24x7Live"
        )
        broadcast_id = create_and_bind_broadcast(youtube, stream_id, PERMANENT_TITLE, desc, FALLBACK_THUMBNAIL)
        try:
            stream_all_shuffle_loop(videos, rtmp_url)
        finally:
            complete_broadcast(youtube, broadcast_id)


if __name__ == "__main__":
    main()
