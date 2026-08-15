# VideoForge Studio V4.3 Enterprise

Professional video optimisation platform built on FFmpeg and Python.  
Encodes, QC-checks, VMAF-measures, and packages video for web, broadcast, and OTT delivery.

---

## Table of contents

1. [What it does](#what-it-does)
2. [Requirements](#requirements)
3. [Quick start — Streamlit Cloud](#quick-start--streamlit-cloud)
4. [Self-hosted options](#self-hosted-options)
   - [A. Docker (recommended)](#a-docker-recommended)
   - [B. Bare metal / VM](#b-bare-metal--vm)
   - [C. Systemd service (Linux)](#c-systemd-service-linux)
   - [D. Reverse proxy with nginx](#d-reverse-proxy-with-nginx)
   - [E. Railway / Render / Fly.io](#e-railway--render--flyio)
5. [Environment variables](#environment-variables)
6. [FFmpeg build requirements](#ffmpeg-build-requirements)
7. [Tabs and features](#tabs-and-features)
8. [Encoding profiles](#encoding-profiles)
9. [QC delivery specs](#qc-delivery-specs)
10. [AV1 notes (V4.3)](#av1-notes-v43)
11. [AV2 status](#av2-status)
12. [Changelog](#changelog)
13. [Troubleshooting](#troubleshooting)

---

## What it does

| Feature | Detail |
|---|---|
| **Encode** | H.264, HEVC (H.265), AV1 (SVT or libaom) with enterprise rate-control flags |
| **Two-pass target size** | Guaranteed output file size using real CBR two-pass (not just CRF guessing) |
| **VMAF-targeted ABR** | Binary-search CRF probing to hit a VMAF target; per-title ladder generation |
| **File-based QC** | Container integrity, video/audio spec compliance, black/freeze/silence/loudness checks |
| **HLS & DASH packaging** | Multi-rung ABR ladder output, downloadable as zip |
| **CRF sweep** | Sweep a CRF range and chart VMAF vs. bitrate with knee-point detection |
| **Quality metrics** | VMAF (libvmaf or fallback estimator), SSIM, PSNR comparison |
| **Batch encoding** | Upload multiple files, encode all with one settings pass |
| **10-bit pipeline** | yuv420p10le output for HEVC and AV1 |
| **Psychovisual tuning** | aq-mode=3, psy-rd, B-frame/lookahead depth, grain management (NLMeans + SVT FGS) |
| **Perceptual debanding** | FFmpeg `deband` filter toggle |
| **VBV/HRD compliance** | CDN-safe strict VBV mode for broadcast delivery |
| **Presets export/import** | Save and reload encoding settings as JSON |
| **Live camera preview** | WebRTC preview via streamlit-webrtc (optional) |

---

## Requirements

### Python packages

```
streamlit>=1.36
pandas>=2.0
numpy>=1.26
streamlit-webrtc>=0.47   # optional — only needed for live camera tab
av>=12.0                 # optional — required by streamlit-webrtc
```

Save as `requirements.txt` in the repo root.

### System dependency

FFmpeg must be available as a binary on `PATH`. See [FFmpeg build requirements](#ffmpeg-build-requirements) for which encoders/filters matter.

---

## Quick start — Streamlit Cloud

The fastest path. Zero infrastructure.

1. Fork or push your repo to GitHub.
2. Create a file named `packages.txt` in the repo root containing exactly:
   ```
   ffmpeg
   ```
   This triggers Streamlit Cloud's apt installer.
3. Go to [share.streamlit.io](https://share.streamlit.io), connect your repo, and set the main file to `app_v4_3.py`.
4. Deploy. The app will be live at `https://<your-app>.streamlit.app`.

**Limitations of Streamlit Cloud:** the free tier has memory limits (~1 GB), no persistent disk (work files are lost on restart), and the system FFmpeg build may not include `libsvtav1` or `libvmaf`. Use the Docker path below for full encoder support.

---

## Self-hosted options

### A. Docker (recommended)

The cleanest path for full FFmpeg encoder support including SVT-AV1, libvmaf, and libx265.

**1. Create a `Dockerfile` in your project root:**

```dockerfile
FROM python:3.12-slim

# System FFmpeg with full codec support
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app_v4_3.py .

# Work directory — mount a volume here for persistent outputs
ENV VIDEOFORGE_WORK_DIR=/data/videoforge
RUN mkdir -p /data/videoforge

EXPOSE 8501

HEALTHCHECK CMD curl -f http://localhost:8501/_stcore/health || exit 1

ENTRYPOINT ["streamlit", "run", "app_v4_3.py", \
    "--server.port=8501", \
    "--server.address=0.0.0.0", \
    "--server.headless=true", \
    "--browser.gatherUsageStats=false"]
```

**2. Build and run:**

```bash
docker build -t videoforge:4.3 .

docker run -d \
  --name videoforge \
  -p 8501:8501 \
  -v /your/local/data:/data/videoforge \
  videoforge:4.3
```

Open `http://localhost:8501`.

**3. Optional — SVT-AV1 in Docker (if the base FFmpeg lacks libsvtav1):**

The Debian/Ubuntu `ffmpeg` package may not include SVT-AV1. To build FFmpeg with it:

```dockerfile
FROM python:3.12-slim AS ffmpeg-builder

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential git cmake nasm yasm pkg-config

# Build SVT-AV1
RUN git clone --depth 1 https://gitlab.com/AOMediaCodec/SVT-AV1.git /svtav1 && \
    cd /svtav1/Build && cmake .. -G"Unix Makefiles" -DCMAKE_BUILD_TYPE=Release && \
    make -j$(nproc) && make install

# Build FFmpeg with SVT-AV1
RUN git clone --depth 1 https://git.ffmpeg.org/ffmpeg.git /ffmpeg && \
    cd /ffmpeg && \
    ./configure --enable-libsvtav1 --enable-gpl --enable-nonfree \
        --enable-libx264 --enable-libx265 --enable-libopus \
        --enable-libvmaf --enable-version3 && \
    make -j$(nproc) && make install

FROM python:3.12-slim
COPY --from=ffmpeg-builder /usr/local/bin/ffmpeg /usr/local/bin/ffmpeg
COPY --from=ffmpeg-builder /usr/local/bin/ffprobe /usr/local/bin/ffprobe
# ... rest of your Dockerfile
```

---

### B. Bare metal / VM

Suitable for a dedicated Ubuntu/Debian server or a cloud VM (EC2, GCE, Azure VM).

**1. Install system FFmpeg:**

```bash
# Ubuntu 22.04 / 24.04 — includes libsvtav1 from Ubuntu 23.04+
sudo apt update && sudo apt install -y ffmpeg

# Verify encoders present
ffmpeg -hide_banner -encoders 2>/dev/null | grep -E "libsvtav1|libx264|libx265|libaom"

# Verify filters present
ffmpeg -hide_banner -filters 2>/dev/null | grep -E "libvmaf|signalstats|ebur128|nlmeans"
```

If `libsvtav1` is missing on older Ubuntu, add the [jellyfin/ffmpeg PPA](https://launchpad.net/~savoury1/+archive/ubuntu/ffmpeg5) or build from source (see Docker multi-stage above).

**2. Set up a Python virtual environment:**

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

**3. Run:**

```bash
export VIDEOFORGE_WORK_DIR=/var/videoforge
mkdir -p $VIDEOFORGE_WORK_DIR

streamlit run app_v4_3.py \
  --server.port 8501 \
  --server.address 0.0.0.0 \
  --server.headless true \
  --browser.gatherUsageStats false
```

---

### C. Systemd service (Linux)

Keep the app running after logout and auto-restart on crash.

**1. Create `/etc/systemd/system/videoforge.service`:**

```ini
[Unit]
Description=VideoForge Studio V4.3
After=network.target

[Service]
Type=simple
User=www-data
WorkingDirectory=/opt/videoforge
Environment="VIDEOFORGE_WORK_DIR=/var/videoforge"
Environment="PATH=/opt/videoforge/.venv/bin:/usr/local/bin:/usr/bin:/bin"
ExecStart=/opt/videoforge/.venv/bin/streamlit run app_v4_3.py \
    --server.port=8501 \
    --server.address=127.0.0.1 \
    --server.headless=true \
    --browser.gatherUsageStats=false
Restart=on-failure
RestartSec=5s
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
```

**2. Enable and start:**

```bash
sudo systemctl daemon-reload
sudo systemctl enable videoforge
sudo systemctl start videoforge
sudo systemctl status videoforge

# Watch logs
sudo journalctl -u videoforge -f
```

---

### D. Reverse proxy with nginx

Expose the app on port 80/443 with HTTPS. Required if you're serving to external users.

**1. Install nginx:**

```bash
sudo apt install -y nginx certbot python3-certbot-nginx
```

**2. Create `/etc/nginx/sites-available/videoforge`:**

```nginx
server {
    listen 80;
    server_name videoforge.yourdomain.com;

    # Redirect HTTP → HTTPS
    return 301 https://$host$request_uri;
}

server {
    listen 443 ssl http2;
    server_name videoforge.yourdomain.com;

    ssl_certificate     /etc/letsencrypt/live/videoforge.yourdomain.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/videoforge.yourdomain.com/privkey.pem;

    # Streamlit requires WebSocket upgrade for live UI updates
    location / {
        proxy_pass         http://127.0.0.1:8501;
        proxy_http_version 1.1;
        proxy_set_header   Upgrade $http_upgrade;
        proxy_set_header   Connection "upgrade";
        proxy_set_header   Host $host;
        proxy_set_header   X-Real-IP $remote_addr;
        proxy_set_header   X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header   X-Forwarded-Proto $scheme;
        proxy_read_timeout 3600s;    # long encodes need a generous timeout
        proxy_send_timeout 3600s;
        client_max_body_size 4G;     # allow large source video uploads
    }

    # Streamlit's static assets
    location /_stcore/static {
        proxy_pass http://127.0.0.1:8501/_stcore/static;
    }
}
```

**3. Enable site and get SSL certificate:**

```bash
sudo ln -s /etc/nginx/sites-available/videoforge /etc/nginx/sites-enabled/
sudo nginx -t
sudo certbot --nginx -d videoforge.yourdomain.com
sudo systemctl reload nginx
```

---

### E. Railway / Render / Fly.io

One-click PaaS options — good middle ground between Streamlit Cloud and a full VM.

#### Railway

```bash
# Install Railway CLI
npm i -g @railway/cli
railway login

# From your project directory
railway init
railway up
```

Set environment variable in the Railway dashboard: `VIDEOFORGE_WORK_DIR=/tmp/videoforge`

Add a `railway.json` to your repo:
```json
{
  "$schema": "https://railway.app/railway.schema.json",
  "build": {
    "builder": "nixpacks"
  },
  "deploy": {
    "startCommand": "streamlit run app_v4_3.py --server.port $PORT --server.address 0.0.0.0 --server.headless true",
    "restartPolicyType": "ON_FAILURE"
  }
}
```

#### Render

Create a `render.yaml`:
```yaml
services:
  - type: web
    name: videoforge
    env: python
    buildCommand: pip install -r requirements.txt
    startCommand: streamlit run app_v4_3.py --server.port $PORT --server.address 0.0.0.0 --server.headless true
    envVars:
      - key: VIDEOFORGE_WORK_DIR
        value: /tmp/videoforge
```

> **Note:** Render and Railway use ephemeral disks — output files are lost on restart. For persistent outputs, mount an S3-backed volume or add an S3 upload step after encoding.

#### Fly.io

```bash
# Install flyctl, then:
fly launch          # generates fly.toml automatically
fly deploy
fly open
```

Set the work dir: `fly secrets set VIDEOFORGE_WORK_DIR=/tmp/videoforge`

---

## Environment variables

| Variable | Default | Description |
|---|---|---|
| `VIDEOFORGE_WORK_DIR` | `work` | Root directory for input uploads, encoded outputs, and logs. Set to an absolute path with sufficient disk space (50 GB+ recommended for encoding workloads). |

---

## FFmpeg build requirements

VideoForge degrades gracefully when encoders are missing — it falls back to H.264 and shows a warning. But for full feature support:

| Feature | Required FFmpeg component | Status if missing |
|---|---|---|
| H.264 encode | `libx264` | Falls back to built-in `h264` encoder (no rate-control params) |
| HEVC encode | `libx265` | HEVC tab unavailable |
| AV1 encode (fast) | `libsvtav1` | Falls back to `libaom-av1` — 10–20× slower |
| AV1 encode (fallback) | `libaom-av1` | AV1 falls back to H.264 |
| VMAF scoring | `libvmaf` filter | Falls back to SSIM-based estimate |
| Noise/grain detection | `signalstats` filter | Grain detection disabled |
| NLMeans denoising | `nlmeans` filter | Denoise option disabled |
| Perceptual debanding | `deband` filter | Deband option disabled |
| Loudness measurement | `ebur128` filter | EBU R128 QC checks skipped |
| DASH packaging | `dash` muxer | DASH tab shows error |

Check your build's available encoders and filters at runtime in the **Logs → Diagnostics** section of the app.

---

## Tabs and features

| Tab | What it does |
|---|---|
| **Workflow** | Main encode tab. Upload source, pick profile and codec, run encode or target-size two-pass. Optional pre-encode QC gate. |
| **Batch** | Upload multiple files, encode all with shared settings, download as zip. |
| **Compare** | Side-by-side comparison of source vs. output with metadata diff. |
| **Player** | Preview any video file. Supports live WebRTC camera input if streamlit-webrtc is installed. |
| **Quality** | VMAF / SSIM / PSNR comparison between reference and encoded file. |
| **CRF Sweep** | Sweep a CRF range, encode short clips, chart VMAF vs. bitrate, detect knee point. |
| **ABR / Ladder** | Generate HLS or DASH multi-rung ABR packages. Supports per-title ladder via VMAF measurement. |
| **QC** | File-based quality control. Checks container, video spec, audio spec, black/freeze frames, silence, loudness, true peak. |
| **Logs** | Session history CSV, per-encode FFmpeg logs, diagnostics. |

---

## Encoding profiles

| Profile | Codec default | Intent |
|---|---|---|
| 📦 Smallest File | AV1 | Maximum compression for storage/upload. Higher CRF. |
| ⚖️ Balanced | AV1 | Recommended default. Good compression, strong quality. |
| 🎥 High Quality | HEVC | Lower CRF, larger file. For archival-quality delivery masters. |
| 🏆 Archive Master | HEVC | Near-lossless. Very large files. |
| ⚡ Fast Encode | H.264 | Speed-optimised. Quick delivery at the cost of efficiency. |
| 📱 Social Media | H.264 | Optimised for mobile/social platform ingestion. |
| 🎯 Target Size (2-pass) | H.264 | Guaranteed file size via real two-pass bitrate encoding. |

---

## QC delivery specs

| Spec | Standard | Loudness target |
|---|---|---|
| 🌐 Web / VOD Generic | H.264, HEVC, VP9, AV1 | −16 LUFS ± 2 LU |
| 📡 Broadcast HD (EBU R128) | H.264, HEVC, MPEG-2 | −23 LUFS ± 1 LU |
| 📺 Broadcast (ATSC A/85) | H.264, MPEG-2 | −24 LUFS ± 2 LU |
| 🎬 Archive / Mezzanine (loose) | All codecs | No loudness target |

Checks run per file: container format, video codec, resolution, frame rate, audio codec, sample rate, channel count, EBU R128 integrated loudness, true peak, black frame detection, freeze frame detection, silence detection.

---

## AV1 notes (V4.3)

**Container:** AV1 outputs are now `.mp4` (ISO Base Media File Format, `av01` codec tag) in all encode paths — both `codec_args()` and `encode_two_pass()`. Previously `.webm`, which blocked playback on all Apple devices and browsers. MP4 AV1 is supported by Chrome 70+, Firefox 67+, Edge 18+, and Safari 17+.

**Two-pass encoder priority:** `libsvtav1` is now the first-choice two-pass AV1 encoder. `libaom-av1` is kept as a fallback. At equivalent quality, SVT-AV1 is 10–20× faster, which matters most in the two-pass target-size path where CRF escape is not available.

**SVT-AV1 two-pass:** Requires SVT-AV1 ≥ 1.4. The standard FFmpeg `-pass 1 / -pass 2` flags are used — no custom passlog format.

---

## AV2 status

AV2 (AOMedia Video 2) is in pre-standardisation research as of mid-2026. No stable FFmpeg encoder (`libaom-av2` or `libsvtav2`) exists in any released build.

VideoForge V4.3 ships `has_av2_encoder()` and `has_av2_decoder()` detection stubs. When a future FFmpeg build includes AV2 encoder support, the hero badge will flip from 🔬 to ✅ automatically. No code changes will be needed to enable detection — only a new codec path in `codec_args()` to wire up encoding.

---

## Changelog

### V4.3
- **[V4.3-1]** `codec_args()`: AV1 container changed `.webm` → `.mp4`. Fixes Safari playback.
- **[V4.3-2]** `encode_two_pass()`: SVT-AV1 promoted over `libaom-av1`. Both AV1 paths now output `.mp4`.
- **[V4.3-3]** AV2 detection stubs (`has_av2_encoder` / `has_av2_decoder`). Pre-standardisation — auto-activates when FFmpeg ships the encoder.

### V4.2
- File-based QC module: container, video/audio spec, black/freeze/silence/loudness checks.
- `components.html()` sizing fix in `player()`.
- Production fixes: throttled cleanup, work dir env var, VMAF JSON parser, EBU R128 regex, target-size error messaging, player RAM guard, `st.status` for long operations.

### V4.1
- VMAF temporal pooling (harmonic mean) and SSIM-based fallback estimator.
- HLS/DASH: configurable audio bitrate, CODECS/FRAME-RATE attributes, real DASH packaging.

### V4.0
- 10-bit encode pipeline (yuv420p10le) for HEVC and AV1.
- Ateme-style psychovisual rate control (aq-mode, psy-rd, B-frames, lookahead).
- SVT-AV1 film grain synthesis (FGS) and NLMeans pre-filter.
- Perceptual debanding filter.
- Strict VBV/HRD CDN-safe mode.
- Batch encoding tab.
- Settings export/import (JSON presets).
- VMAF knee detection in CRF Sweep tab.

---

## Troubleshooting

**FFmpeg not found after deployment**

Add `packages.txt` to the repo root containing `ffmpeg` (Streamlit Cloud / apt hosts only). For Docker, install via `apt-get install -y ffmpeg` in the Dockerfile.

**SVT-AV1 not available — AV1 encodes are very slow**

The system `ffmpeg` package may not include `libsvtav1`. Verify with `ffmpeg -hide_banner -encoders | grep svt`. If missing, either use the Docker multi-stage build above to compile FFmpeg with SVT-AV1, or install the `ffmpeg-full` snap: `sudo snap install ffmpeg`.

**VMAF scores show as estimated / fallback**

`libvmaf` is not in your FFmpeg build. The app falls back to an SSIM-based estimator. To get real VMAF, build FFmpeg with `--enable-libvmaf` and a vmaf model file present at `/usr/share/model/vmaf_v0.6.1.json` (or the path your build expects).

**WebSocket errors / UI stops updating during long encodes**

Set `proxy_read_timeout 3600s` and `proxy_send_timeout 3600s` in your nginx config. Default nginx timeout of 60s will cut the connection mid-encode.

**"Target size is too small" error**

The audio bitrate overhead alone exceeds the target file size for the given duration. Either raise the target size, lower the audio bitrate, or trim the source.

**Outputs lost after restart (Railway / Render)**

These platforms use ephemeral disks. Set `VIDEOFORGE_WORK_DIR` to a mounted persistent volume or configure an S3 upload step post-encode.

**`streamlit-webrtc` ImportError**

The live camera tab requires `streamlit-webrtc` and `av`. If you don't need it, the app imports it inside a try/except and degrades gracefully — the tab shows a warning instead of crashing.
