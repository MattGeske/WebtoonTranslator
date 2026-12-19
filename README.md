# Self-Hosted Naver Webtoon Translator

A private LAN web application for reading Korean Naver Webtoons in English. Built to run smoothly inside Docker with a lightweight footprint suitable for lightweight home servers.

## Key Features

- **Zero-Idle Interactive Naver Login (`noVNC + Chromium`):** Connect your Naver account directly inside the web UI (QR code login works natively). `Xvfb + openbox + Chromium + x11vnc` launches only when you click **Connect Naver Account**, captures your encrypted `NID_AUT` / `NID_SES` cookies over CDP, and immediately shuts down so idle browser RAM is **0 MB**.
- **Heavy-Reader Cost Architecture:**
  - **Default OCR (`rapidocr`):** Local Korean PP-OCRv5/v4 ONNX models running on CPU (**$0/month**, unlimited chapters) with `Global.use_cls=False` for clean Hangul accuracy.
  - **Optional Cloud Vision (`google_vision` / `hybrid`):** Uses Google Cloud Vision `DOCUMENT_TEXT_DETECTION` up to `VISION_MONTHLY_CAP` (default `950`, inside the 1,000/month free tier), then automatically falls back to RapidOCR—plus a **1-click Re-OCR with Vision** button inside any chapter for tough stylized fonts.
  - **Default Translator (`gemini`):** Batch-translates an episode's dialogue bubbles in one JSON call (`gemini-3.5-flash-lite`, ~$0.004–$0.005 per chapter) using your per-series character glossary. Also supports **Google Cloud Translate v2** (500,000 chars/month free).
- **Smart Strip Stitching & Overlay Reader:** Joins Naver's split JPEGs along solid horizontal gutters (using a bounded rolling buffer so peak RAM stays low), matches bubble background colors, and renders crisp English overlays. Click any bubble (or press `T`) to peek at the original Korean.
- **Background Pre-fetching & LRU Disk Budget:** Automatically pre-translates the next episode on a single-worker queue and caps cache storage via `MAX_CACHE_MB`.

## Quick Start

1. Copy or clone this directory to your host (for example, `/path/to/webtoon-translator`), keeping your existing `data/` folder intact when upgrading.
2. Create the persistent data and certificate directories:
   ```bash
   mkdir -p data/certs
   ```
3. *(Optional)* Copy `.env.example` to `.env` and add your `GEMINI_API_KEY`, or configure all keys later in the **Settings** tab in your browser.
4. Build and start with Docker Compose:
   ```bash
   docker compose up -d --build
   ```
5. Open `https://<your-host>` from any device on your LAN. By default the proxy binds ports `80` (HTTP → HTTPS `307` redirect) and `443` (HTTPS). To use custom ports without modifying `docker-compose.yml`, set `HTTP_PORT` and `HTTPS_PORT` in `.env` (for example, `HTTPS_PORT=8443` and optionally `HTTP_PORT=127.0.0.1:8080` to keep the HTTP redirect port loopback-only).

> **Security note:** Keep the exposed port restricted to your home LAN or a private VPN. Do not expose this app or its embedded VNC session to the public internet.

## HTTPS Certificates

On startup, if no custom certificate is present, the `proxy` container generates a temporary self-signed fallback certificate so the app starts cleanly. To use your own TLS certificate, place `cert.pem` and `key.pem` in `./data/certs/` and run:

```bash
docker compose restart proxy
```

## Memory Tuning

Defaults set `mem_limit: "1024m"` on `webtoon-translator` and `mem_limit: "64m"` on `proxy` in `docker-compose.yml` (with `PREFETCH_COUNT=1`). The app automatically unloads the local RapidOCR engine before launching Chromium for login to keep peak memory usage down. Adjust `mem_limit` to fit the resources available on your host.
