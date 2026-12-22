# World Mysteries Hindi — GitHub Actions Auto Live Streamer (No Card Required)

Ye repo aapke channel (`@worldmysterieshindi`) ki saari public videos + `extra_urls.txt` ki unlisted video ko **GitHub Actions** par **bina PC on rakhe, bina credit card ke** stream karne ke liye taiyar hai.

## Kaise kaam karta hai
1. Din mein 4 baar (`00:00, 06:00, 12:00, 18:00 UTC`) automatic **5.5 ghante ke slot** mein chalta hai (GitHub ki 6 hr limit ke andar).
2. Har video ke liye **NAYI YouTube Live Broadcast** (original title + description + thumbnail) banata hai.
3. Video poori chalne ke baad broadcast ko cleanly **END** karta hai (public VOD replay = watch hours safe!).
4. Daily quota guard (`45 broadcasts/day` max with thumbnails = ~`9,000 / 10,000` free units/day).

## Setup (sirf 1 baar)
1. **Local login se `token.json` banayein:**
   ```bash
   pip install -r requirements.txt
   python auto_live_streamer.py
   ```
   *(Browser mein Google login poora hote hi `token.json` ban jayegi — phir Ctrl+C se band kar sakte hain.)*
2. **GitHub Secrets add karein:**
   `Repo -> Settings -> Secrets and variables -> Actions -> New repository secret`:
   - `YT_CLIENT_SECRET_JSON` = `client_secret.json` ka poora content
   - `YT_TOKEN_JSON` = `token.json` ka poora content
3. **Actions tab -> WMH Auto Live Stream -> Run workflow** dabakar test karein!
   *(Iske baad ye schedule ke hisaab se apne aap chalta rahega.)*

## Files
- `.github/workflows/auto_stream.yml` — GitHub Actions scheduler (5.5-hr slots, 4x/day).
- `auto_live_streamer.py` — YouTube Data API v3 + `yt-dlp` + `ffmpeg` rotator.
- `extra_urls.txt` — Unlisted 45-min video ka URL yahan paste karein.
- `requirements.txt` — Python dependencies.
