# 🎬 VideoForge Studio

**Professional video optimization that runs on your own machine** — encode with H.264, HEVC or AV1, hit an exact file size, target a quality level (VMAF), build HLS/DASH ladders, and run broadcast-style QC.

> **Version 5.0.** Two ways to run it:
> - **Standalone (`videoforge.py`)** — one file, no Streamlit, no pip dependencies. Needs only **Python 3.9+** and **FFmpeg**. *(Recommended for local use.)*
> - **Streamlit edition (`app.py`)** — the original interface, with all the engine fixes. Use it if you deploy on Streamlit Cloud or prefer Streamlit.

```
videoforge.py        ← standalone app: engine + web server + web UI + command line (no dependencies)
app.py               ← Streamlit edition (same engine fixes) — needs streamlit, pandas, numpy
test_videoforge.py   ← optional end-to-end tests (for videoforge.py)
README.md
.gitignore
```

`packages.txt` (contains `ffmpeg`) and `requirements.txt` are only used by the Streamlit edition / Streamlit Cloud — **keep the ones already in your repo**.

---

## Option A — Standalone (no Streamlit): quick start

**1 · Install FFmpeg** (must include `ffprobe` — standard builds do)

```bash
brew install ffmpeg                  # macOS
sudo apt-get install ffmpeg          # Ubuntu / Debian
winget install Gyan.FFmpeg           # Windows — then open a NEW terminal
```

**2 · Check Python** — `python3 --version` (Windows: `py --version`) must show 3.9 or newer.

**3 · Run it** — there is nothing to `pip install`:

```bash
python3 videoforge.py serve --open        # Windows: py videoforge.py serve --open
```

```
  VideoForge Studio 5.0  —  no Streamlit, no pip dependencies
  Open   : http://127.0.0.1:8765/
  Stop   : Ctrl+C
```

Your browser opens at **http://127.0.0.1:8765**. Drop a video onto the page and go. Press **Ctrl+C** to stop.

Everything stays on your machine: the server only accepts connections from `localhost`, and files live in a `work/` folder next to the script (auto-deleted after 12 hours).

---

## Option B — Streamlit edition (`app.py`)

**Run locally**

```bash
pip install "streamlit>=1.40" pandas numpy      # or: pip install -r requirements.txt
streamlit run app.py                            # opens http://localhost:8501
```

**Deploy on Streamlit Community Cloud** — your repo root needs `app.py`, `requirements.txt` (streamlit, pandas, numpy) and `packages.txt` containing the single line `ffmpeg`. Check the capability badges in the app header after deploying (the host's FFmpeg build decides which encoders exist). Free tiers have limited RAM/CPU: keep uploads small and prefer H.264/HEVC for long videos.

**Standalone vs Streamlit**

| | `videoforge.py` (standalone) | `app.py` (Streamlit) |
|---|---|---|
| Dependencies | none | streamlit, pandas, numpy |
| Runs on Streamlit Cloud | no | yes |
| Command line | yes | no |
| Cancel a running job | yes | no |
| Job queue | yes | no (one job per session, runs in the page) |
| Engine fixes (DASH, VMAF alignment, AV1 target-size, HLS profile, timeouts) | yes | yes |
| Auto-CRF, exact-size verification, 8-bit switch, upload validation | yes | yes |
| Side-by-side Compare, Player, presets import/export, QC gate before encode | — (compare shown in the result) | yes |

The Streamlit edition shares the same encoding code and fixes. It was tested through Streamlit's own test harness (all three encode modes, QC, sweep, ABR) but **not** on Streamlit Cloud itself, and `test_videoforge.py` covers only the standalone file.

---

## Using the standalone app

### Web app

| Tab | What it does |
|---|---|
| 🛠️ **Encode** | Pick a mode, profile, codec, enhancements, optional watermark → progress, stats, input-vs-output comparison, PSNR/SSIM/VMAF, inline player, download. |
| 📦 **Batch** | Applies the Encode settings to every checked file → ZIP. |
| 📊 **Quality** | PSNR / SSIM / VMAF between any two files. |
| 📈 **CRF sweep** | Encodes a sample at a range of CRFs, charts size vs quality, marks the "knee" of diminishing returns. |
| 📡 **ABR** | HLS and/or DASH ladders (default, heuristic, or measured VMAF-targeted bitrates). |
| ✅ **QC** | Container, codec/resolution/fps, black & frozen frames, silence, clipping, phase, loudness (EBU R128 / ATSC A/85), true peak. JSON report download. |
| 🪵 **Jobs** / ⚙️ **System** | Job list (open / cancel), encode history, what your FFmpeg supports. |

Click a file in the left sidebar to make it the **active source**. Finished outputs appear there too, so you can chain steps (encode → QC → ABR). Every job has a **Cancel** button that really stops FFmpeg.

Inputs: `mp4 mov mkv webm avi m4v ts` · logo images: `png jpg webp`.

### Command line

```bash
python3 videoforge.py doctor                                   # what does my FFmpeg support?
python3 videoforge.py encode holiday.mov --mode target --size 25     # exact size (MiB), verified
python3 videoforge.py encode talk.mp4 --mode auto --vmaf 93 --codec hevc   # find the CRF for a quality goal
python3 videoforge.py encode a.mp4 b.mp4 --codec av1 --eight-bit -o out/   # several files, max compatibility
python3 videoforge.py metrics original.mp4 encoded.mp4
python3 videoforge.py qc master.mov --spec broadcast --full --json qc.json  # exit code 1 on FAIL (CI-friendly)
python3 videoforge.py abr movie.mp4 --format both --per-title fast -o packages/
python3 videoforge.py sweep clip.mp4 --codec h264 --start 22 --end 38 --step 4
python3 videoforge.py encode --help                            # all options
```

Results are copied to `./videoforge_output/` (or `-o DIR`). Exit codes: `0` ok · `1` failure / QC FAIL · `3` target size not met.

---

## Output modes

| Mode | You choose | The app does | Best for |
|---|---|---|---|
| **CRF** (`--mode crf`) | profile, or CRF + preset | Single-pass constant-quality encode | Everyday use |
| **Auto-CRF** (`--mode auto`) | a VMAF target (e.g. 93) | Test-encodes a ~10 s clip from the middle of the video at several CRFs, scores each, picks the **highest CRF that still meets the target**, then encodes the whole file | "Smallest file without visible loss" |
| **Exact size** (`--mode target`) | size in MiB + audio bitrate | Two-pass encode, then **measures the result** and re-runs pass 2 with a corrected bitrate if over (≤ 3 attempts) | Upload limits |

- VMAF ≈ 93 ≈ visually transparent for most viewers; 95+ near-lossless; 88–90 aggressive.
- Without `libvmaf` in your FFmpeg, scores fall back to a clearly labelled SSIM-based *proxy*.
- Sizes are in **MiB** (1,048,576 bytes); if a platform uses decimal MB, aim ~5 % lower.

| Codec | Size vs H.264 (typical) | Speed | Plays everywhere? |
|---|---|---|---|
| H.264 | baseline | fastest | ✅ |
| HEVC | ~30–40 % smaller | medium | ⚠️ mostly |
| AV1 | ~40–50 % smaller | slowest | ⚠️ modern devices |

HEVC/AV1 are **10-bit by default** (better compression, less banding) but many browsers/TVs/phones can't play 10-bit — tick **🔌 Max device compatibility (8-bit)** / `--eight-bit` when the file must play everywhere.

---

## Options & configuration

| Setting | Default | Meaning |
|---|---|---|
| `serve --port N` | `8765` | Port (next free one is used if busy) |
| `serve --host H` | `127.0.0.1` | Bind address (see below) |
| `serve --workers N` | `1` | Jobs at once (FFmpeg already uses all cores) |
| `serve --max-upload-mb N` | `4096` | Largest upload |
| `serve --token T` | none | Require an access token |
| `serve --open` | off | Open the browser |
| env `VIDEOFORGE_WORK_DIR` | `./work` | Where inputs/outputs/logs live |
| env `VIDEOFORGE_RETENTION_HOURS` | `12` | Auto-delete age (logs ≥ 48 h) |

**Share on your network (optional):** `python3 videoforge.py serve --host 0.0.0.0`. There are no user accounts, so binding to the network **automatically requires an access token** — open the URL the terminal prints (it contains `?token=…`) once. For anything beyond a trusted LAN, put it behind your normal SSO/reverse proxy; all users share one work folder.

---

## FFmpeg features (all optional except `ffmpeg` + `ffprobe`)

The app detects what your FFmpeg has (badges in the page header, *System* tab, or `doctor`) and adapts:

`libx264` (H.264) · `libx265` (HEVC) · `libsvtav1` or `libaom-av1` (AV1, else falls back to H.264) · `libvmaf` (true VMAF, else SSIM proxy) · `dash` muxer · `signalstats` · `nlmeans` / `deband` / `zscale`+`tonemap` · `ebur128`.

---

## Security

- Binds to `127.0.0.1`; rejects requests whose `Host` isn't a loopback name (anti DNS-rebinding); every state-changing request needs a custom header (anti CSRF); network binding requires a token.
- **Every upload is checked to be a genuine media container** (MP4/MOV, Matroska/WebM, AVI, MPEG-TS …). FFmpeg chooses how to read a file from its *content*, so a file merely *named* `clip.mp4` that is really a playlist/script could otherwise make it read other local files or URLs.
- Files are referenced by random IDs, never by path.
- Outputs should only be shared with people authorised to see the source material.

---

## Tests

```bash
python3 -m unittest -v test_videoforge
```

~1 minute; needs FFmpeg. Covers: no third-party imports, the security gate, upload validation, HTTP range streaming, keep-alive handling, all three encode modes, QC, ABR (HLS + DASH), sweep, batch, **cancel really killing FFmpeg**, and the CLI. (The cancel test uses `pgrep`, so it targets macOS/Linux.)

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| "ffmpeg/ffprobe not found" | Install FFmpeg and open a **new** terminal; `ffmpeg -version` must work. |
| `python3: command not found` (Windows) | Use `py videoforge.py …`, or install Python from python.org (tick *Add to PATH*). |
| "Forbidden host" | Open the exact URL printed in the terminal (use `localhost` / `127.0.0.1`). |
| "Missing or invalid access token" | Open the full URL including `?token=…` once. |
| AV1/HEVC badge is ⚠️ | Your FFmpeg lacks that encoder — use a fuller build or pick H.264. |
| Blank video preview | 10-bit HEVC/AV1 your browser can't decode → tick 8-bit, or play the download in VLC/mpv. |
| "Rejected … container …" | Not a real media container, or corrupt. Re-export it. |
| "larger than the limit" | `--max-upload-mb 20000`. |
| Exact-size result slightly under target | Expected (small safety margin; min 1 %). |
| Exact-size still over after 3 attempts | Audio + container overhead exceed the budget → lower audio bitrate or raise the target. |

---

## Limitations

- Jobs live in memory (restart clears the list; files stay until they expire).
- Estimates are heuristics; PSNR/SSIM/VMAF need frame-aligned inputs (not meaningful after frame-rate interpolation).
- HLS/DASH rungs are H.264 8-bit SDR, 16:9 letterboxed.
- libvmaf uses its default (1080p-trained) model at every resolution.
- **Not tested by the author:** Streamlit Community Cloud; real browsers (layout, dark mode, actual video playback — only the page logic was tested with a headless DOM), Windows, macOS, Python 3.9–3.11, real libvmaf scoring, HDR→SDR. Developed on Linux, Python 3.12, FFmpeg 6.1. Please report anything that misbehaves.

---

## What changed vs. the Streamlit version (V4.3 → V5.0)

**Fixed**
- **DASH packaging failed with the app's own default ladder** (3 of 9 source/ladder combinations worked; now 9 of 9) — FFmpeg's DASH writer rejects rungs whose aspect ratio differs by rounding.
- **VMAF for sampled clips compared the wrong part of the source**, so the VMAF-targeted CRF search and per-title ladders returned unreliable results.
- AV1 exact-size mode could never start (x264 preset names passed to SVT-AV1).
- HLS/DASH produced High-10 streams for 10-bit sources, with unaligned segments and a wrong `CODECS` tag.
- Switching codec kept the previous codec's CRF (AV1's 34 carried into H.264).
- The encode timeout never fired if FFmpeg went silent; uploads were re-saved on every UI rerun; preset import accepted arbitrary keys.

**New** — no Streamlit/pip dependencies; cancellable jobs; Auto-CRF mode; closed-loop exact-size mode; 8-bit compatibility switch; container allow-list; multi-core VMAF; CLI.

**Kept** — the Streamlit UI (`app.py`), now with the same engine fixes. **Removed** — `.streamlit/config.toml` (optional; add it back only if you need a custom upload limit).

---

## Updating your GitHub repo

**Files to add / replace at the repo root:** `videoforge.py` (new), `app.py` (replace — it contains the fixes), `README.md` (replace; your existing file is `Readme.md` — paste the content into it, or delete it, so you don't end up with two), `test_videoforge.py` and `.gitignore` (new, optional).

**Leave unchanged:** `packages.txt` and `requirements.txt`, so your Streamlit deployment keeps working. If you don't need Streamlit at all, you may delete `app.py`, `packages.txt` and `requirements.txt`.

Do it on a branch, try one real video, then merge:

```bash
git checkout -b v5
python3 videoforge.py doctor            # FFmpeg + feature check
python3 videoforge.py serve --open      # try the standalone app
streamlit run app.py                    # (optional) try the Streamlit edition
```

---

*Created using Anthropic Claude. This document and the accompanying code should stay on internal versions until a human has reviewed and verified the content.*
