# WMH Stream — GitHub Actions Automated YouTube Live Streamer

Automated Python & GitHub Actions scheduler that rotates public videos (and optional unlisted URLs from `extra_urls.txt`) from a YouTube channel into live broadcasts with quota protection and automatic clean shutdown.

## Features

- Scheduled 5.5-hour slots running 4x daily (`00:00`, `06:00`, `12:00`, `18:00 UTC`) within GitHub Actions' 6-hour limit
- Automatically creates a new YouTube Live Broadcast per video with original title, description, and thumbnail
- Cleanly ends broadcasts after playback so public VOD replays are preserved
- Built-in daily YouTube API quota guard (max 45 broadcasts/day, ~9,000 / 10,000 free units/day)

## Quick Setup

1. Install dependencies & generate `token.json` locally:
   ```bash
   pip install -r requirements.txt
   python auto_live_streamer.py
   ```
   Complete the Google OAuth flow in your browser to generate `token.json`, then press `Ctrl+C`.

2. Add GitHub Actions Secrets (`Settings -> Secrets and variables -> Actions -> New repository secret`):
   - `YT_CLIENT_SECRET_JSON`: Contents of your `client_secret.json`
   - `YT_TOKEN_JSON`: Contents of your `token.json`

3. Run the workflow from the **Actions** tab (`WMH Auto Live Stream -> Run workflow`) to verify. Subsequent runs happen automatically on schedule.

## Repository Structure

- `.github/workflows/auto_stream.yml` — GitHub Actions scheduler (5.5-hour slots, 4x/day)
- `auto_live_streamer.py` — YouTube Data API v3 + `yt-dlp` + `ffmpeg` rotator
- `stream_wmh.sh` — Stream execution helper script
- `extra_urls.txt` — Optional unlisted video URLs
- `requirements.txt` — Python dependencies

## License

Licensed under the [MIT License](LICENSE).
