"""
VideoForge Studio V5.0 Enterprise
Professional Video Optimization Platform

Created using Anthropic Claude. Keep on internal versions until a human has reviewed and
verified the content.

V5.0 — review & optimisation pass (tags [V5-n] in the code):
- [V5-1] Encode timeout is a real watchdog (was only checked when ffmpeg printed a line);
         ffmpeg stdin detached; UI progress updates throttled.
- [V5-2] BUG FIX: VMAF for sampled clips compared the mid-clip encode against the START of the
         source. quality_metrics(ref_start=...) aligns them; the CRF search & ladder now work.
- [V5-3] libvmaf uses all CPU cores and optional frame sub-sampling; harmonic VMAF is free.
- [V5-4] CRF search returns the highest CRF that still meets the target; ladder reuses probe
         sizes instead of re-encoding every rung.
- [V5-5] NEW: Auto-CRF mode — pick a VMAF target, the app finds the CRF for you.
- [V5-6] Target-size mode is closed-loop (verifies size, corrects, retries) and AV1 target mode
         no longer crashes on x264 preset names.
- [V5-7] HLS/DASH: aligned keyframes, 8-bit High profile with pinned level, honest CODECS tag, and DASH no longer aborts on sources whose aspect ratio isn't an
         exact multiple of the ladder sizes (rung DAR pinned to 16:9).
- [V5-8] Security: upload container allow-list, preset-import schema validation (was writing
         arbitrary keys into session_state), HTML escaping.
- [V5-9] Performance: ffmpeg capability lists cached once (was re-spawning ffmpeg on reruns),
         uploads saved once per file (was re-saved on every rerun), player base64 cached.
- [V5-10] NEW: "Max device compatibility" 8-bit switch for HEVC/AV1.
- [V5-11] BUG FIX: switching codec kept the previous codec's CRF (AV1's 34 carried into H.264).

⚠️ DEPLOYMENT REMINDER: this app shells out to `ffmpeg` / `ffprobe`.
Make sure your repo root has a `packages.txt` containing exactly:
    ffmpeg
(Streamlit Cloud / apt-based hosts only — installs the system binary.)

V4.0 additions over V3.1:
- 10-bit encode pipeline for HEVC/AV1 (yuv420p10le)
- Ateme-style psycho-visual rate control (aq-mode, psy-rd, extended B-frames/lookahead)
- Visionular-style grain management (NLMeans pre-filter / SVT-AV1 native FGS)
- Perceptual debanding filter toggle
- Strict VBV/HRD "CDN-safe" streaming toggle
- Batch encoding tab
- Settings export/import (JSON presets)
- VMAF "knee" (diminishing-returns) detection in the CRF Sweep tab

V4.1 additions:
- quality_metrics(): optional harmonic-mean temporal pooling for VMAF,
  and an improved SSIM-based VMAF estimate when libvmaf is unavailable.
- make_hls()/make_dash(): configurable audio bitrate, CODECS/FRAME-RATE
  attributes in the HLS master playlist, and a real DASH packaging path.

V4.3 additions:
- [V4.3-1] codec_args(): AV1 container changed from .webm to .mp4 (ISO-BMFF av01
  tag). Plays in Chrome, Firefox, Edge, and Safari 17+. .webm blocked all Apple
  devices — this was the primary browser-playback failure mode for AV1 outputs.
- [V4.3-2] encode_two_pass(): SVT-AV1 promoted as the two-pass AV1 encoder
  (libsvtav1 → libaom-av1 fallback). libaom-av1 at cpu-used=6 is still 10-20×
  slower than SVT-AV1 at equivalent quality; two-pass target-size encodes were
  the worst-affected path (no CRF mode to escape to). Output container also
  updated to .mp4 for consistency.
- [V4.3-3] AV2 readiness stubs (has_av2_encoder / has_av2_decoder): detection
  helpers that auto-activate once FFmpeg ships libaom-av2 / libsvtav2. AV2 is
  pre-standardisation as of mid-2026 — no stable encoder exists yet. Surfaced
  as a 🔬 badge in the hero and a status row in the Diagnostics tab.

V4.2 additions:
- File-based QC module (qc_* functions below): container integrity,
  video/audio spec compliance, black/freeze frame detection, silence/
  clipping/phase/loudness (EBU R128 / ATSC A/85) checks, surfaced in a
  new QC tab and as an optional pre-encode gate in the Workflow tab.
- components.html() sizing fix in player() so video isn't cropped.

V4.2 Production Fixes:
- [FIX-1] Throttled filesystem cleanup to once/hour (was running on every Streamlit rerun, causing UI freeze).
- [FIX-2] WORK dir uses env var for cloud runtime safety.
- [FIX-3] VMAF JSON parsing uses safe fallback chain (prevents TypeError on newer libvmaf).
- [FIX-4] EBU R128 loudness regex made forgiving for FFmpeg output variations.
- [FIX-5] Target-size UI shows explicit ERROR when size is too small for audio overhead.
- [FIX-6] Player inline base64 limit lowered to 10MB to protect server RAM.
- [FIX-7] Long-running subprocess calls (HLS/DASH/QC) use st.status for live feedback.

Core architecture preserved from V3.1: the VMAF-targeted binary search
(`find_crf_for_target_vmaf` / `per_title_ladder_measured`) and the two-pass
guaranteed-target-size encoder (`encode_two_pass` / `bitrate_from_target_size`)
are untouched in their math — only the encoder flag strings they emit were
extended with the same enterprise rate-control options used elsewhere.
"""

import os
import re
import json
import time
import uuid
import shutil
import subprocess
import zipfile
import base64
import csv
import html
import math
import threading
from collections import deque
from pathlib import Path
from datetime import datetime
from typing import Dict, List, Optional, Tuple, Any

import numpy as np
import pandas as pd
import streamlit as st
import streamlit.components.v1 as components

# [V5-12] The `use_container_width` argument is deprecated in current Streamlit ("will be removed in a future
# release") in favour of width="stretch". STRETCH picks whichever form the installed version supports.
_ST_VER = tuple(int(x) for x in re.findall(r"\d+", st.__version__)[:2])
STRETCH: Dict[str, Any] = {"width": "stretch"} if _ST_VER >= (1, 55) else {"use_container_width": True}

try:
    from streamlit_webrtc import webrtc_streamer, RTCConfiguration
    WEBRTC_AVAILABLE = True
except Exception:
    WEBRTC_AVAILABLE = False

# ============================================================
# Paths + cleanup
# ============================================================
# [FIX-2] Use environment variable for work directory to support cloud runtimes safely
WORK = Path(os.getenv("VIDEOFORGE_WORK_DIR", "work"))
IN_DIR = WORK / "inputs"
OUT_DIR = WORK / "outputs"
LOG_DIR = WORK / "logs"

for d in (IN_DIR, OUT_DIR, LOG_DIR):
    d.mkdir(parents=True, exist_ok=True)


def cleanup_old_files(folder: Path, max_age_hours: int = 12):
    cutoff = time.time() - max_age_hours * 3600
    for p in folder.glob("*"):
        try:
            if p.is_file() and p.stat().st_mtime < cutoff:
                p.unlink()
            elif p.is_dir() and p.stat().st_mtime < cutoff:
                shutil.rmtree(p, ignore_errors=True)
        except Exception:
            pass


# [FIX-1] Throttle cleanup to run only once per hour to prevent UI freezing on every interaction.
# Streamlit reruns the entire script on every button click / slider move / file upload.
# Running filesystem scans on every rerun caused massive UI lag.
if "last_cleanup_time" not in st.session_state:
    st.session_state.last_cleanup_time = 0

if time.time() - st.session_state.last_cleanup_time > 3600:
    cleanup_old_files(IN_DIR, max_age_hours=12)
    cleanup_old_files(OUT_DIR, max_age_hours=12)
    cleanup_old_files(LOG_DIR, max_age_hours=48)
    st.session_state.last_cleanup_time = time.time()

TARGET_PROFILE = "🎯 Target Size (2-pass)"

# ============================================================
# Page config + light UI
# ============================================================
st.set_page_config(
    page_title="VideoForge Studio V5.0",
    page_icon="🎬",
    layout="wide",
    initial_sidebar_state="collapsed",
)

st.markdown(
    """
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800;900&display=swap" rel="stylesheet">
<style>
/* ---- base reset & containment ---- */
html, body, [data-testid="stAppViewContainer"], .stApp {
    font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif !important;
    background: linear-gradient(180deg, #f7faff 0%, #eef4fb 100%) !important;
    color: #0f172a !important;
    overflow-x: hidden !important;
}
* {
    box-sizing: border-box !important;
}
[data-testid="stHeader"] {
    background: rgba(247,250,255,.9) !important;
    backdrop-filter: blur(10px);
}
[data-testid="stSidebar"] {
    display: none !important;
}
.block-container {
    padding-top: 1.4rem !important;
    padding-bottom: 3rem !important;
    padding-left: 1.5rem !important;
    padding-right: 1.5rem !important;
    max-width: 100% !important;
}
/* ---- headings ---- */
h1, h2, h3, h4 {
    letter-spacing: -0.02em;
    color: #0f172a;
    font-weight: 800;
}
/* ---- hide Streamlit cruft ---- */
#MainMenu, footer, [data-testid="stToolbar"], [data-testid="stDecoration"] {
    visibility: hidden !important;
    height: 0 !important;
}
/* ---- hero ---- */
.hero {
    background: linear-gradient(135deg, #ffffff 0%, #f0f6ff 100%);
    border: 1px solid #dbeafe;
    border-radius: 24px;
    padding: 26px 30px;
    box-shadow: 0 12px 36px rgba(59,130,246,.10);
    margin-bottom: 22px;
    overflow: hidden;
}
.hero h1 {
    font-size: 2.2rem;
    margin: 0;
    font-weight: 900;
}
.hero p {
    color: #475569;
    margin: 8px 0 0;
    font-size: 1rem;
    line-height: 1.55;
}
/* ---- badges ---- */
.badge {
    display: inline-flex;
    align-items: center;
    padding: 6px 12px;
    margin: 6px 6px 0 0;
    border-radius: 999px;
    background: #eff6ff;
    border: 1px solid #bfdbfe;
    color: #1d4ed8;
    font-weight: 600;
    font-size: .8rem;
}
.badge-enterprise {
    background: #ecfdf5;
    border-color: #a7f3d0;
    color: #065f46;
}
/* ---- section titles ---- */
.section-title {
    font-size: .72rem;
    letter-spacing: .22em;
    text-transform: uppercase;
    color: #64748b;
    font-weight: 800;
    margin: 28px 0 16px;
}
/* ---- metric cards ---- */
.metric-card {
    background: #fff;
    border: 1px solid #e5edf5;
    border-radius: 16px;
    padding: 16px;
    box-shadow: 0 4px 14px rgba(15,23,42,.04);
    overflow: hidden;
}
.metric-label {
    font-size: .72rem;
    text-transform: uppercase;
    letter-spacing: .12em;
    color: #64748b;
    font-weight: 700;
}
.metric-value {
    font-size: 1.5rem;
    font-weight: 800;
    color: #0f172a;
    margin-top: 4px;
}
.metric-sub {
    font-size: .8rem;
    color: #64748b;
    margin-top: 2px;
}
/* ---- info strips ---- */
.info-strip {
    background: #dbeafe;
    color: #1e3a8a;
    border: 1px solid #bfdbfe;
    border-radius: 12px;
    padding: 12px 16px;
    font-weight: 600;
    margin: 10px 0;
    font-size: .9rem;
}
.warn-strip {
    background: #fef3c7;
    color: #92400e;
    border: 1px solid #fde68a;
    border-radius: 12px;
    padding: 12px 16px;
    font-weight: 600;
    margin: 10px 0;
    font-size: .9rem;
}
.ok-strip {
    background: #d1fae5;
    color: #065f46;
    border: 1px solid #a7f3d0;
    border-radius: 12px;
    padding: 12px 16px;
    font-weight: 600;
    margin: 10px 0;
    font-size: .9rem;
}
/* ---- comparison panels ---- */
.compare-input,
.compare-output {
    border-radius: 16px;
    padding: 18px;
    overflow: hidden;
    width: 100%;
}
.compare-input {
    background: linear-gradient(135deg,#f1f5f9,#e2e8f0);
    border: 1px solid #cbd5e1;
}
.compare-output {
    background: linear-gradient(135deg,#dbeafe,#bfdbfe);
    border: 1px solid #93c5fd;
}
.compare-row {
    display: flex;
    justify-content: space-between;
    padding: 6px 0;
    border-bottom: 1px solid rgba(0,0,0,.06);
    font-size: .9rem;
}
.compare-row:last-child {
    border-bottom: 0;
}
.compare-label {
    color: #64748b;
    font-weight: 600;
}
.compare-val {
    color: #0f172a;
    font-weight: 700;
}
/* ---- savings card ---- */
.savings-card {
    background: linear-gradient(135deg, #059669, #10b981);
    color: white;
    border-radius: 18px;
    padding: 20px;
    text-align: center;
    box-shadow: 0 10px 26px rgba(5,150,105,.25);
    overflow: hidden;
}
.savings-value {
    font-size: 2.4rem;
    font-weight: 900;
    line-height: 1;
}
.savings-label {
    font-size: .8rem;
    opacity: .9;
    text-transform: uppercase;
    letter-spacing: .14em;
    margin-top: 6px;
}
/* ---- buttons ---- */
.stButton>button {
    border-radius: 12px !important;
    border: 0 !important;
    background: linear-gradient(135deg,#2563eb,#3b82f6) !important;
    color: #fff !important;
    font-weight: 700 !important;
    box-shadow: 0 8px 18px rgba(37,99,235,.22);
    padding: 10px 18px !important;
}
.stDownloadButton>button {
    border-radius: 12px !important;
    font-weight: 700 !important;
}
/* ---- metrics (Streamlit's own) ---- */
[data-testid="stMetric"] {
    background: #fff;
    border: 1px solid #e5edf5;
    border-radius: 14px;
    padding: 14px;
    overflow: hidden;
}
[data-testid="stMetricValue"],
[data-testid="stMetricLabel"],
[data-testid="stMetricDelta"] {
    color: #0f172a !important;
}
/* ---- tabs ---- */
.stTabs [data-baseweb="tab-list"] {
    gap: 8px;
    flex-wrap: wrap;
}
.stTabs [data-baseweb="tab"] {
    background: #fff;
    border: 1px solid #e5edf5;
    border-radius: 12px;
    padding: 10px 16px;
    font-weight: 600;
    color: #0f172a;
}
.stTabs [aria-selected="true"] {
    background: #eff6ff !important;
    color: #1d4ed8 !important;
    border-color: #93c5fd !important;
}
/* ---- video ---- */
video {
    border-radius: 14px;
    background: #000;
    max-width: 100%;
}
/* ---- containers with border ---- */
[data-testid="stVerticalBlockBorderWrapper"] {
    background: #ffffff !important;
    border: 1px solid #e5edf5 !important;
    border-radius: 18px !important;
    box-shadow: 0 8px 22px rgba(15,23,42,.04);
    /* No overflow:hidden here on purpose — it clips select dropdowns,
       dataframes, and wide code blocks rendered inside containers.
       Rounded corners come from border-radius alone. */
}
/* ---- labels ---- */
label,
[data-testid="stWidgetLabel"] p,
.stCheckbox p,
.stRadio p {
    color: #1e293b !important;
    font-weight: 600 !important;
}
/* ---- inputs ---- */
.stTextInput input,
.stNumberInput input,
.stTextArea textarea {
    background: #ffffff !important;
    color: #0f172a !important;
    border: 1px solid #cbd5e1 !important;
    border-radius: 10px !important;
}
.stSelectbox div[data-baseweb="select"] > div {
    background: #ffffff !important;
    color: #0f172a !important;
    border-radius: 10px !important;
}
div[data-baseweb="popover"] div[data-baseweb="menu"],
ul[role="listbox"],
li[role="option"] {
    background: #ffffff !important;
    color: #0f172a !important;
}
li[role="option"]:hover,
li[aria-selected="true"] {
    background: #eff6ff !important;
}
/* ---- tooltips ---- */
[data-baseweb="tooltip"] {
    background: #0f172a !important;
    color: #ffffff !important;
}
/* ---- EXPANDERS ----
   Deliberately no overflow:hidden on the expander shell — that used to
   clip select dropdowns, dataframes, and st.code blocks living inside an
   expander. Rounded corners are achieved with border-radius alone. */
[data-testid="stExpander"] {
    background: #ffffff !important;
    border: 1px solid #e5edf5 !important;
    border-radius: 16px !important;
    margin-bottom: 12px !important;
}
[data-testid="stExpander"] summary {
    color: #0f172a !important;
    font-weight: 700 !important;
    border-radius: 16px !important;
}
[data-testid="stExpander"] > div:last-child {
    padding: 0 16px 16px 16px !important;
}
[data-testid="stExpander"] .stMarkdown {
    max-width: 100% !important;
}
/* ---- popovers / select menus must always render above everything,
   including inside containers/expanders that establish their own
   stacking context ---- */
div[data-baseweb="popover"] {
    z-index: 999999 !important;
}
/* ---- file uploader ---- */
[data-testid="stFileUploaderDropzone"] {
    background: #f8fafc !important;
    border: 1.5px dashed #cbd5e1 !important;
    border-radius: 14px !important;
}
[data-testid="stFileUploaderDropzone"] * {
    color: #475569 !important;
}
/* ---- dataframes ---- */
[data-testid="stDataFrame"],
[data-testid="stTable"] {
    background: #ffffff !important;
    border-radius: 12px;
    overflow: auto;
}
/* ---- alerts ---- */
[data-testid="stAlert"] {
    border-radius: 12px !important;
}
/* ---- custom player container (components.html) ---- */
.video-player-container {
    max-width: 100%;
    overflow: hidden;
}
.video-player-container video {
    max-width: 100%;
    height: auto;
    max-height: 520px;
}
/* ---- slider label keep on one line ---- */
[data-testid="stSlider"] label p {
    white-space: nowrap !important;
}
</style>
""",
    unsafe_allow_html=True,
)

# ============================================================
# FFmpeg detection
# ============================================================
@st.cache_resource(show_spinner=False)
def ffinfo() -> Dict[str, str]:
    ff = shutil.which("ffmpeg")
    fp = shutil.which("ffprobe")
    d = {
        "ffmpeg": ff or "",
        "ffprobe": fp or "",
        "version": "",
        "encoders": "",
        "filters": "",
        "muxers": "",
        "decoders": "",
    }
    if ff:
        try:
            d["version"] = subprocess.check_output(
                [ff, "-version"],
                text=True,
                stderr=subprocess.STDOUT,
                timeout=5,
            ).splitlines()[0]
            d["encoders"] = subprocess.check_output(
                [ff, "-hide_banner", "-encoders"],
                text=True,
                stderr=subprocess.STDOUT,
                timeout=8,
            )
            d["filters"] = subprocess.check_output(
                [ff, "-hide_banner", "-filters"],
                text=True,
                stderr=subprocess.STDOUT,
                timeout=8,
            )
            # [V5-9] muxers/decoders are cached here too — has_muxer()/has_av2_decoder() used to
            # spawn a fresh ffmpeg process every time they were called (several times per rerun).
            d["muxers"] = subprocess.check_output(
                [ff, "-hide_banner", "-muxers"], text=True, stderr=subprocess.STDOUT, timeout=8,
            )
            d["decoders"] = subprocess.check_output(
                [ff, "-hide_banner", "-decoders"], text=True, stderr=subprocess.STDOUT, timeout=8,
            )
        except Exception as e:
            d["version"] = f"detection error: {e}"
    return d


def has_encoder(name: str) -> bool:
    encoders = ffinfo().get("encoders", "") or ""
    return bool(name) and bool(re.search(rf"\b{re.escape(name)}\b", encoders))


def has_filter(name: str) -> bool:
    filters = ffinfo().get("filters", "") or ""
    return bool(name) and bool(re.search(rf"\b{re.escape(name)}\b", filters))


def has_muxer(name: str) -> bool:
    """Used to verify the ffmpeg build has e.g. the `dash` muxer before attempting packaging."""
    muxers = ffinfo().get("muxers", "") or ""
    return bool(name) and bool(re.search(rf"\b{re.escape(name)}\b", muxers))

# ============================================================
# AV2 readiness detection (V4.3)
# ============================================================
# AV2 (AOMedia Video 2) is in pre-standardisation research as of mid-2026.
# No stable FFmpeg release ships libaom-av2 or libsvtav2 yet.
# These helpers are stubs: they will return True automatically once the
# encoders/decoders land in a system FFmpeg build, enabling the AV2 UI
# path below without any further code changes.

def has_av2_encoder() -> bool:
    """True if any known AV2 encoder is available in the current FFmpeg build."""
    return has_encoder("libaom-av2") or has_encoder("libsvtav2")

def has_av2_decoder() -> bool:
    """True if the FFmpeg build can decode AV2 streams (libaom-av2 decoder)."""
    return bool(re.search(r"\blibaom-av2\b", ffinfo().get("decoders", "") or ""))

# ============================================================
# File utilities
# ============================================================
def clean(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", Path(name).stem)[:70] or "video"


# Containers we accept. ffmpeg decides how to read a file from its CONTENT, not its
# extension, so without this check a file named clip.mp4 that is really an HLS playlist
# or concat script could make ffmpeg open other local files or URLs (LFI/SSRF).
SAFE_CONTAINERS = {
    "mov", "mp4", "m4a", "3gp", "3g2", "mj2", "matroska", "webm",
    "avi", "mpegts", "mpeg", "flv", "ogg", "asf",
}


def validate_upload(p: Path, kind: str = "video") -> Optional[str]:
    """Return an error message if the file isn't what its extension claims, else None."""
    if kind == "image":
        try:
            from PIL import Image
            with Image.open(p) as im:
                im.verify()
            return None
        except Exception:
            return "not a valid image file"
    if not ffinfo()["ffprobe"]:
        return "ffprobe is not installed"
    data = probe(p)
    fmt = (data or {}).get("format") or {}
    if not fmt:
        return "unreadable or corrupt media file"
    tokens = {t.strip() for t in str(fmt.get("format_name", "")).split(",")}
    if not tokens & SAFE_CONTAINERS:
        return f"container '{fmt.get('format_name', '?')}' is not an accepted media container"
    return None


def save_upload(uploaded, folder: Path, kind: str = "video") -> Optional[Path]:
    """Persist an upload to disk and validate it. Returns None (and shows an error) if rejected."""
    if not uploaded:
        return None
    ext = Path(uploaded.name).suffix.lower()
    p = folder / f"{int(time.time())}_{uuid.uuid4().hex[:6]}_{clean(uploaded.name)}{ext}"
    p.write_bytes(uploaded.getbuffer())
    err = validate_upload(p, kind)
    if err:
        p.unlink(missing_ok=True)
        st.error(f"Rejected '{uploaded.name}': {err}.")
        return None
    return p


def upload_identity(uploaded) -> Optional[str]:
    if not uploaded:
        return None
    return f"{getattr(uploaded, 'file_id', None) or uploaded.name}:{uploaded.size}"


def save_upload_once(uploaded, folder: Path, kind: str = "video") -> Optional[Path]:
    """
    Like save_upload(), but remembers the saved path for this upload.
    Streamlit re-runs the whole script on every interaction, and a file_uploader keeps
    returning the same file — so a bare save_upload() would write a fresh copy to disk
    (and re-probe it) on every rerun.
    """
    if not uploaded:
        return None
    key = f"_saved::{upload_identity(uploaded)}"
    cached = st.session_state.get(key)
    if cached and Path(cached).exists():
        return Path(cached)
    p = save_upload(uploaded, folder, kind)
    st.session_state[key] = str(p) if p else None
    return p


@st.cache_data(show_spinner=False)
def probe_cached(path_str: str, mtime: float, size: int) -> Dict[str, Any]:
    if not ffinfo()["ffprobe"]:
        return {}
    try:
        out = subprocess.check_output(
            [
                ffinfo()["ffprobe"],
                "-v", "error",
                "-show_streams",
                "-show_format",
                "-print_format", "json",
                path_str,
            ],
            text=True,
            stderr=subprocess.DEVNULL,   # [V5-8] warnings on stderr used to corrupt the JSON
            timeout=25,
        )
        return json.loads(out)
    except Exception:
        return {}


def probe(p: Path) -> Dict[str, Any]:
    try:
        st_info = p.stat()
        return probe_cached(str(p), st_info.st_mtime, st_info.st_size)
    except Exception:
        return {}


def frac(v: str) -> float:
    try:
        a, b = v.split("/")
        return round(float(a) / float(b), 3) if float(b) else 0.0
    except Exception:
        return 0.0


def infer_bit_depth(stream: Dict[str, Any]) -> int:
    raw = stream.get("bits_per_raw_sample")
    if raw:
        try:
            return int(raw)
        except Exception:
            pass
    pix = (stream.get("pix_fmt") or "").lower()
    if "16" in pix or pix.startswith("p016"):
        return 16
    if "12" in pix:
        return 12
    if "10" in pix or pix.startswith("p010"):
        return 10
    return 8


def media(p: Path) -> Dict[str, Any]:
    d = probe(p)
    fmt = d.get("format", {}) if d else {}
    v, a = {}, {}
    for s in d.get("streams", []):
        if s.get("codec_type") == "video" and not v:
            v = s
        if s.get("codec_type") == "audio" and not a:
            a = s
    size = p.stat().st_size if p.exists() else int(fmt.get("size", 0) or 0)
    return {
        "duration": float(fmt.get("duration", 0) or 0),
        "size_mb": size / 1048576,
        "size_bytes": size,
        "bitrate_kbps": int(fmt.get("bit_rate", 0) or 0) / 1000,
        "width": int(v.get("width", 0) or 0),
        "height": int(v.get("height", 0) or 0),
        "fps": frac(v.get("avg_frame_rate", "0/1")),
        "vcodec": v.get("codec_name", "unknown"),
        "pix_fmt": v.get("pix_fmt", ""),
        "color_space": v.get("color_space", "") or "",
        "color_transfer": v.get("color_transfer", "") or "",
        "color_primaries": v.get("color_primaries", "") or "",
        "bit_depth": infer_bit_depth(v),
        "has_audio": bool(a),
        "acodec": a.get("codec_name", ""),
        "channels": int(a.get("channels", 0) or 0),
        "sample_rate": int(a.get("sample_rate", 0) or 0),
    }

# ============================================================
# Source analysis
# ============================================================
def detect_hdr(meta: Dict[str, Any]) -> bool:
    transfer = (meta.get("color_transfer") or "").lower()
    primaries = (meta.get("color_primaries") or "").lower()
    color_space = (meta.get("color_space") or "").lower()
    if any(k in transfer for k in ["smpte2084", "arib-std-b67", "pq", "hlg"]):
        return True
    if "bt2020" in primaries and any(k in transfer for k in ["smpte2084", "arib-std-b67"]):
        return True
    if "bt2020" in color_space and any(k in transfer for k in ["smpte2084", "arib-std-b67"]):
        return True
    return False


def recommend_interpolation(meta: Dict[str, Any]) -> Tuple[bool, str]:
    fps = meta.get("fps", 0)
    if fps >= 50:
        return False, f"Source is already {fps:.2f} fps. Interpolation is not recommended."
    if fps < 24:
        return True, f"Source is {fps:.2f} fps. Interpolation can improve smoothness."
    return True, f"Source is {fps:.2f} fps. Interpolation is optional."

# ============================================================
# Profiles
# ============================================================
PROFILES = {
    "📦 Smallest File": {
        "desc": "Maximum compression for storage/upload. Higher CRF, smaller file, lower visual fidelity.",
        "av1": {"crf": 38, "preset": "6", "mbr_720p": 1500, "mbr_1080p": 2500},
        "hevc": {"crf": 30, "preset": "medium"},
        "h264": {"crf": 30, "preset": "medium"},
        "audio_aac": "96k",
        "audio_opus": "64k",
        "default_codec": "AV1",
    },
    "⚖️ Balanced": {
        "desc": "Recommended default. Good compression with strong visual quality.",
        "av1": {"crf": 34, "preset": "6", "mbr_720p": 2200, "mbr_1080p": 3500},
        "hevc": {"crf": 27, "preset": "medium"},
        "h264": {"crf": 26, "preset": "medium"},
        "audio_aac": "128k",
        "audio_opus": "96k",
        "default_codec": "AV1",
    },
    "🎥 High Quality": {
        "desc": "Visually high-quality output. Lower CRF, larger file.",
        "av1": {"crf": 28, "preset": "5", "mbr_720p": 3500, "mbr_1080p": 6000},
        "hevc": {"crf": 22, "preset": "slow"},
        "h264": {"crf": 20, "preset": "slow"},
        "audio_aac": "192k",
        "audio_opus": "128k",
        "default_codec": "HEVC (H.265)",
    },
    "🏆 Archive Master": {
        "desc": "Near-lossless archive. Very large files.",
        "av1": {"crf": 22, "preset": "4", "mbr_720p": 0, "mbr_1080p": 0},
        "hevc": {"crf": 18, "preset": "slow"},
        "h264": {"crf": 16, "preset": "slow"},
        "audio_aac": "256k",
        "audio_opus": "160k",
        "default_codec": "HEVC (H.265)",
    },
    "⚡ Fast Encode": {
        "desc": "Speed-optimized H.264 for quick delivery.",
        "av1": {"crf": 35, "preset": "8", "mbr_720p": 2500, "mbr_1080p": 4000},
        "hevc": {"crf": 28, "preset": "veryfast"},
        "h264": {"crf": 26, "preset": "veryfast"},
        "audio_aac": "128k",
        "audio_opus": "96k",
        "default_codec": "AVC (H.264)",
    },
    "📱 Social Media": {
        "desc": "Optimized for social and mobile platforms.",
        "av1": {"crf": 32, "preset": "6", "mbr_720p": 2500, "mbr_1080p": 4500},
        "hevc": {"crf": 26, "preset": "fast"},
        "h264": {"crf": 24, "preset": "fast"},
        "audio_aac": "128k",
        "audio_opus": "96k",
        "default_codec": "AVC (H.264)",
    },
    TARGET_PROFILE: {
        "desc": "Hit an exact output file size using real two-pass bitrate encoding. Best for fixed upload caps.",
        "audio_aac": "128k",
        "audio_opus": "96k",
        "default_codec": "AVC (H.264)",
    },
}


def map_slider_to_profile(goal: int) -> str:
    if goal <= 20:
        return "🏆 Archive Master"
    if goal <= 40:
        return "🎥 High Quality"
    if goal <= 65:
        return "⚖️ Balanced"
    if goal <= 85:
        return "📱 Social Media"
    return "📦 Smallest File"

# ============================================================
# Filter chain
# ============================================================
def build_filter_chain(opts: Dict[str, Any], src_meta: Dict[str, Any]) -> str:
    """
    Enterprise note on ordering: grain removal / denoise run first (clean the
    signal before anything else touches it), then debanding (needs a clean,
    not-yet-recompressed image to find gradients), then deblock/HDR-SDR/color,
    then geometry (scale), then sharpen (should be the last thing before
    encode so it isn't softened by a later resize), then interpolation last.
    """
    f: List[str] = []
    grain_removal = opts.get("grain_removal")
    codec = opts.get("codec", "")
    if grain_removal:
        uses_svt_fgs = (codec == "AV1" and has_encoder("libsvtav1"))
        if not uses_svt_fgs:
            if has_filter("nlmeans"):
                f.append("nlmeans=s=3:p=7:r=5")
            else:
                f.append("hqdn3d=4:3:5:4")
    if opts.get("denoise"):
        f.append("hqdn3d=2:2:4:4")
    if opts.get("deband"):
        if has_filter("deband"):
            f.append("deband=range=16:1thr=0.02:2thr=0.02:3thr=0.02:4thr=0.02:blur=1")
        elif has_filter("f3kdb"):
            f.append("f3kdb=range=15")
    if opts.get("deblock") and has_filter("deblock"):
        f.append("deblock")
    if opts.get("hdr_sdr") and detect_hdr(src_meta):
        if has_filter("zscale") and has_filter("tonemap"):
            f.append(
                "zscale=transfer=linear:npl=100,"
                "tonemap=tonemap=hable:desat=0,"
                "zscale=primaries=bt709:transfer=bt709:matrix=bt709:range=tv,"
                "format=yuv420p"
            )
        else:
            f.append("format=yuv420p")
    if opts.get("color"):
        f.append("eq=contrast=1.06:saturation=1.10")
    scale_to = opts.get("scale_to", "Source")
    if scale_to and scale_to != "Source":
        h = int(scale_to.replace("p", ""))
        f.append(f"scale=-2:{h}:flags=lanczos")
    if opts.get("sharpen"):
        f.append("unsharp=5:5:0.4:3:3:0.2")
    if opts.get("interp") and src_meta.get("fps", 0) < 50:
        f.append("minterpolate=fps=60:mi_mode=mci:mc_mode=aobmc:me_mode=bidir:vsbmc=1")
    return ",".join(f)

# ============================================================
# Codec args
# ============================================================
def _gop_size(src_meta: Dict[str, Any]) -> int:
    """
    ~2s closed GOP aligned to source fps. A fixed, moderate GOP (rather than
    each encoder's own default, which can be 250 frames / ~10s at 25fps)
    keeps files seekable, keeps HLS/ABR segment boundaries clean, and caps
    how much damage a single bad scene-cut decision can do to a segment.
    """
    fps = src_meta.get("fps", 0) or 30
    return max(24, int(round(fps * 2)))


def codec_args(
    codec: str,
    crf: int,
    preset: str,
    profile: Dict[str, Any],
    src_meta: Dict[str, Any],
    content_tune: str = "Auto",
    maxrate_kbps: Optional[int] = None,
    grain_removal: bool = False,
    strict_vbv: bool = False,
    ten_bit: bool = True,
) -> Tuple[List[str], str, str, str, str]:
    """
    content_tune: "Auto" (default psy/AQ tuning), "Film / live-action",
    "Animation", "Screen / UGC-graphics", or "Grain-heavy". Mirrors the
    scene-based tuning presets that dedicated CAE encoders (Aurora4/5/1)
    expose, approximated here with the equivalent open x264/x265/SVT-AV1
    flags.
    Enterprise rate-control ("secret sauce") applied unconditionally for
    x264/x265/SVT-AV1 below: aq-mode=3, higher psy-rd, deeper B-frame/
    lookahead window (ref=6, bframes=8, b-adapt=2, rc-lookahead=40,
    scenecut=40).
    """
    width = src_meta.get("width", 1280)
    mbr_key = "mbr_1080p" if width >= 1500 else "mbr_720p"
    gop = _gop_size(src_meta)

    if codec == "AVC (H.264)":
        enc = "libx264" if has_encoder("libx264") else "h264"
        args = [
            "-c:v", enc,
            "-preset", preset,
            "-crf", str(crf),
            "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            "-b:a", profile["audio_aac"],
            "-movflags", "+faststart",
        ]
        if enc == "libx264":
            args += ["-g", str(gop), "-keyint_min", str(gop), "-sc_threshold", "40"]
            x264_params = [
                "aq-mode=3", "aq-strength=1.1",
                "ref=6", "bframes=8", "b-adapt=2",
                "rc-lookahead=40", "scenecut=40",
            ]
            if content_tune == "Animation":
                args += ["-tune", "animation"]
            elif content_tune == "Screen / UGC-graphics":
                x264_params += ["psy-rd=0.4,0.0"]
            elif content_tune == "Grain-heavy":
                args += ["-tune", "grain"]
                x264_params += ["psy-rd=1.0,0.2"]
            else:
                x264_params += ["psy-rd=1.0,0.2"]
            if strict_vbv and maxrate_kbps:
                minrate = max(100, int(maxrate_kbps * 0.5))
                x264_params += ["nal-hrd=cbr"]
                args += [
                    "-maxrate", f"{maxrate_kbps}k",
                    "-minrate", f"{minrate}k",
                    "-bufsize", f"{maxrate_kbps}k",
                ]
            elif maxrate_kbps:
                args += ["-maxrate", f"{maxrate_kbps}k", "-bufsize", f"{maxrate_kbps * 2}k"]
            args += ["-x264-params", ":".join(x264_params)]
        return args, ".mp4", "video/mp4", enc, ""

    if codec == "HEVC (H.265)":
        enc = "libx265" if has_encoder("libx265") else "hevc"
        pix_fmt = "yuv420p10le" if (enc == "libx265" and ten_bit) else "yuv420p"
        args = [
            "-c:v", enc,
            "-preset", preset,
            "-crf", str(crf),
            "-pix_fmt", pix_fmt,
            "-c:a", "aac",
            "-b:a", profile["audio_aac"],
            "-movflags", "+faststart",
        ]
        if enc == "libx265":
            x265_params = [
                "log-level=error",
                "repeat-headers=1",
                f"keyint={gop}",
                f"min-keyint={gop}",
                "aq-mode=3",
                "aq-strength=1.1",
                "psy-rd=1.0",
                "psy-rdoq=1.0",
                "ref=6",
                "bframes=8",
                "b-adapt=2",
                "b-pyramid=1",
                "rc-lookahead=40",
                "scenecut=40",
            ]
            if content_tune == "Grain-heavy":
                x265_params.append("rd=4")
            if strict_vbv and maxrate_kbps:
                x265_params += [
                    "hrd=1",
                    f"vbv-maxrate={maxrate_kbps}",
                    f"vbv-bufsize={maxrate_kbps}",
                ]
            elif maxrate_kbps:
                x265_params += [f"vbv-maxrate={maxrate_kbps}", f"vbv-bufsize={maxrate_kbps * 2}"]
            args += ["-tag:v", "hvc1", "-x265-params", ":".join(x265_params)]
        return args, ".mp4", "video/mp4", enc, ""

    av1_cfg = profile["av1"]
    av1_pix = "yuv420p10le" if ten_bit else "yuv420p"
    mbr = av1_cfg.get(mbr_key, 0)
    if has_encoder("libsvtav1"):
        svt_params = [f"tune={0 if content_tune == 'Grain-heavy' else 1}"]
        if grain_removal:
            svt_params += ["film-grain=8", "film-grain-denoise=1"]
        elif content_tune == "Grain-heavy":
            svt_params.append("film-grain=8")
        args = [
            "-c:v", "libsvtav1",
            "-crf", str(crf),
            "-preset", str(av1_cfg["preset"]),
            "-g", str(gop),
            "-pix_fmt", av1_pix,
            "-svtav1-params", ":".join(svt_params),
            "-c:a", "libopus",
            "-b:a", profile["audio_opus"],
        ]
        if strict_vbv and mbr and mbr > 0:
            minrate = max(100, int(mbr * 0.5))
            args += ["-maxrate", f"{mbr}k", "-minrate", f"{minrate}k", "-bufsize", f"{mbr}k"]
        elif mbr and mbr > 0:
            args += ["-maxrate", f"{mbr}k", "-bufsize", f"{mbr * 2}k"]
        # [V4.3] AV1 in MP4/ISOBMFF (av01 tag) plays in Chrome, Firefox, Edge,
        # and Safari 17+.  .webm blocks all Apple devices/browsers entirely.
        return args, ".mp4", "video/mp4", "libsvtav1", ""

    if has_encoder("libaom-av1"):
        args = [
            "-c:v", "libaom-av1",
            "-crf", str(crf),
            "-b:v", "0",
            "-cpu-used", "6",
            "-row-mt", "1",
            "-g", str(gop),
            "-pix_fmt", av1_pix,
            "-c:a", "libopus",
            "-b:a", profile["audio_opus"],
            # [V4.3] MP4 container for universal browser support (incl. Safari 17+).
            "-movflags", "+faststart",
        ]
        if strict_vbv and mbr and mbr > 0:
            minrate = max(100, int(mbr * 0.5))
            args += ["-maxrate", f"{mbr}k", "-minrate", f"{minrate}k", "-bufsize", f"{mbr}k"]
        elif mbr and mbr > 0:
            args += ["-maxrate", f"{mbr}k", "-bufsize", f"{mbr * 2}k"]
        # [V4.3] .mp4 instead of .webm — AV1 in ISO-BMFF is universally supported.
        return args, ".mp4", "video/mp4", "libaom-av1", ""

    fallback_profile = profile
    args, ext, mime, actual, _ = codec_args(
        "AVC (H.264)",
        crf,
        "medium" if preset not in ["veryfast", "fast", "medium", "slow"] else preset,
        fallback_profile,
        src_meta,
        content_tune,
        maxrate_kbps,
        grain_removal=grain_removal,
        strict_vbv=strict_vbv,
        ten_bit=ten_bit,
    )
    return args, ext, mime, actual, "AV1 encoder unavailable. Fell back to H.264."

# ============================================================
# Estimator
# ============================================================
def estimate_output(src_meta: Dict[str, Any], codec: str, crf: int, enhancements: Dict[str, Any]) -> Dict[str, Any]:
    duration = src_meta.get("duration", 0)
    height = src_meta.get("height", 720)
    src_bitrate = src_meta.get("bitrate_kbps", 0) or 2000
    eff = {
        "AV1": 0.45,
        "HEVC (H.265)": 0.60,
        "AVC (H.264)": 0.85,
    }.get(codec, 0.85)
    crf_factor = 2 ** ((28 - crf) / 6.0) if crf > 0 else 1.0
    enh_factor = 1.0
    if enhancements.get("sharpen"):
        enh_factor *= 1.10
    if enhancements.get("color"):
        enh_factor *= 1.05
    if enhancements.get("grain_removal"):
        enh_factor *= 0.92
    if enhancements.get("deband"):
        enh_factor *= 1.02
    if enhancements.get("interp") and src_meta.get("fps", 0) < 50:
        enh_factor *= 1.7
    if enhancements.get("scale_to", "Source") != "Source":
        target_h = int(enhancements["scale_to"].replace("p", ""))
        enh_factor *= max(0.4, target_h / max(height, 1))
    est_bitrate = max(150, src_bitrate * eff * crf_factor * enh_factor)
    est_size_mb = (est_bitrate * 1000 * duration) / 8 / 1048576 if duration else 0
    speed_mult = {
        "AV1": 4.5,
        "HEVC (H.265)": 2.2,
        "AVC (H.264)": 1.0,
    }.get(codec, 1.0)
    if enhancements.get("interp") and src_meta.get("fps", 0) < 50:
        speed_mult *= 2.5
    if enhancements.get("scale_to", "Source") in ["1080p", "2160p"]:
        speed_mult *= 1.6
    if enhancements.get("grain_removal"):
        speed_mult *= 1.3
    est_time_sec = duration * speed_mult * 0.5
    return {
        "est_bitrate_kbps": int(est_bitrate),
        "est_size_mb": round(est_size_mb, 2),
        "est_time_sec": int(est_time_sec),
        "expected_savings_pct": round(
            max(0, (1 - est_size_mb / max(src_meta.get("size_mb", 0.001), 0.001)) * 100),
            1,
        ),
    }

# ============================================================
# Target size bitrate
# ============================================================
def bitrate_from_target_size(
    duration_sec: float,
    target_mb: float,
    audio_kbps: int = 128,
    overhead_pct: float = 6.0,
) -> int:
    """
    overhead_pct default raised from 2% to 6%: two-pass x264/x265 typically
    lands within ~1-3% of the requested video bitrate, but container
    muxing (moov atom, index) plus that per-pass variance can still push a
    "just barely under the cap" encode over a hard limit.
    """
    if duration_sec <= 0 or target_mb <= 0:
        return 0
    total_kbits = target_mb * 8192.0
    total_kbits *= 1 - overhead_pct / 100.0
    audio_kbits = audio_kbps * duration_sec
    video_kbits = total_kbits - audio_kbits
    if video_kbits <= 0:
        return 0
    return max(100, int(video_kbits / duration_sec))

# ============================================================
# FFmpeg runners
# ============================================================
_FFMPEG_TIME_RE = re.compile(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)")


def _run_encode_pass(
    cmd: List[str],
    duration: float,
    log: Path,
    cb=None,
    phase: Tuple[float, float] = (0.0, 1.0),
    label: str = "Encoding",
    timeout: int = 3600,
) -> Tuple[int, List[str]]:
    """
    Runs one ffmpeg pass, streaming progress to `cb(fraction, text)`.

    [V5-1] The timeout is enforced by a watchdog timer. The old implementation only
    checked the clock when a stderr line arrived, so a hung ffmpeg that printed nothing
    would block the Streamlit worker forever. stdin is also detached so ffmpeg can never
    wait for keyboard input.
    """
    lo, hi = phase
    log.parent.mkdir(parents=True, exist_ok=True)
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            bufsize=1,
        )
    except Exception as e:
        with log.open("a", encoding="utf-8") as f:
            f.write(f"\n[launch error] {e}\n")
        return -1, [f"Failed to launch ffmpeg: {e}"]

    timed_out = threading.Event()

    def _kill() -> None:
        timed_out.set()
        try:
            proc.kill()
        except Exception:
            pass

    watchdog = threading.Timer(timeout, _kill)
    watchdog.daemon = True
    watchdog.start()

    tail: "deque[str]" = deque(maxlen=300)   # only the last lines are ever shown on failure
    last_pct, last_cb = lo, 0.0
    rc = -1
    try:
        assert proc.stderr is not None
        with log.open("a", encoding="utf-8") as f:   # opened once per pass, not per line
            f.write("\n\n$ " + " ".join(map(str, cmd)) + "\n")
            try:
                for line in proc.stderr:
                    f.write(line)
                    tail.append(line.rstrip())
                    m = _FFMPEG_TIME_RE.search(line)
                    if m and cb and duration > 0:
                        sec = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
                        pct = max(last_pct, lo + (hi - lo) * min(max(sec / duration, 0.0), 1.0))
                        last_pct = pct
                        now = time.time()
                        if now - last_cb >= 0.25:        # throttle UI updates to ~4/s
                            last_cb = now
                            try:
                                cb(pct, f"{label}… {pct * 100:.0f}%")
                            except Exception:
                                pass
            except Exception as e:
                f.write(f"\n[stream read error] {e}\n")
            rc = proc.wait()
            if timed_out.is_set():
                rc = -9
                f.write(f"\n[timeout after {timeout}s] killed\n")
            f.write(f"\n[exit] {rc}\n")
    finally:
        watchdog.cancel()
        try:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
        except Exception:
            pass
    return rc, list(tail)


def run_ffmpeg(cmd: List[str], log: Path, timeout: int = 900) -> str:
    try:
        p = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            timeout=timeout,
        )
        with log.open("a", encoding="utf-8") as f:
            f.write("\n$ " + " ".join(map(str, cmd)) + "\n" + (p.stdout or ""))
        return p.stdout or ""
    except subprocess.TimeoutExpired:
        with log.open("a", encoding="utf-8") as f:
            f.write(f"\n[timeout after {timeout}s]\n")
        return "[timeout]"
    except Exception as e:
        with log.open("a", encoding="utf-8") as f:
            f.write(f"\n[error] {e}\n")
        return str(e)

# ============================================================
# Encoding
# ============================================================
def encode_video(
    src: Path,
    logo: Optional[Path],
    opts: Dict[str, Any],
    src_meta: Dict[str, Any],
    sid: str,
    cb=None,
    trim_seconds: Optional[float] = None,
) -> Tuple[Optional[Path], Path, Dict[str, Any]]:
    """
    Standard single-pass CRF encode.
    trim_seconds: if set, output is capped to this many seconds (used by the
    CRF Sweep tab so users can preview settings on a short clip instead of
    paying full encode cost per CRF step).
    """
    log = LOG_DIR / f"{sid}.log"
    info = ffinfo()
    if not info["ffmpeg"]:
        return None, log, {"error": "FFmpeg missing. Ensure packages.txt contains `ffmpeg` and redeploy."}
    profile = PROFILES[opts["profile"]]
    codec = opts["codec"]
    crf = int(opts["crf"])
    preset = str(opts["preset"])
    maxrate_kbps = None
    if opts.get("cap_peak_bitrate") or opts.get("strict_vbv"):
        est = estimate_output(src_meta, codec, crf, opts)
        mult = 1.5 if opts.get("strict_vbv") else 2.2
        maxrate_kbps = max(300, int(est["est_bitrate_kbps"] * mult))
    args, ext, mime, actual_encoder, warning = codec_args(
        codec, crf, preset, profile, src_meta,
        opts.get("content_tune", "Auto"), maxrate_kbps,
        grain_removal=opts.get("grain_removal", False),
        strict_vbv=opts.get("strict_vbv", False),
        ten_bit=not opts.get("eight_bit", False),
    )
    codec_label = actual_encoder.replace("lib", "").replace("-", "")
    out = OUT_DIR / f"{clean(src.name)}_{codec_label}_crf{crf}_{sid[:8]}{ext}"
    vf = build_filter_chain(opts, src_meta)
    cmd = [info["ffmpeg"], "-hide_banner", "-y", "-i", str(src)]
    if logo and logo.exists() and opts.get("image_mode") == "Watermark / logo overlay":
        cmd += ["-i", str(logo)]
        pos = {
            "Top right": "main_w-overlay_w-24:24",
            "Top left": "24:24",
            "Bottom right": "main_w-overlay_w-24:main_h-overlay_h-24",
            "Bottom left": "24:main_h-overlay_h-24",
        }[opts.get("logo_pos", "Top right")]
        base = vf + "," if vf else ""
        # [V5-10] keep the overlay stage at the encode bit depth instead of always dropping to 8-bit
        wm_fmt = "yuv420p10le" if (codec in ("HEVC (H.265)", "AV1") and not opts.get("eight_bit")) else "yuv420p"
        fc = (
            f"[1:v]scale=iw*{opts.get('logo_scale', 14)}/100:-1[logo];"
            f"[0:v]{base}format={wm_fmt}[base];"
            f"[base][logo]overlay={pos}:format=auto[v]"
        )
        cmd += ["-filter_complex", fc, "-map", "[v]", "-map", "0:a?", "-shortest"]
    elif vf:
        cmd += ["-vf", vf]
    cmd += args
    if trim_seconds and trim_seconds > 0:
        cmd += ["-t", str(trim_seconds)]
    cmd += [str(out)]
    full_duration = max(src_meta.get("duration", 0.001), 0.001)
    duration = min(trim_seconds, full_duration) if trim_seconds else full_duration
    duration = max(duration, 0.001)
    rc, lines = _run_encode_pass(cmd, duration, log, cb, phase=(0.0, 1.0), label="Encoding")
    if cb:
        cb(1.0, "Encoding complete")
    if rc != 0 or not out.exists():
        return None, log, {"error": "Encoding failed", "tail": "\n".join(lines[-120:])}
    return out, log, {
        "mime": mime,
        "actual_encoder": actual_encoder,
        "warning": warning,
    }


# x264-style preset names -> SVT-AV1 numeric presets (0 = slowest/best ... 13 = fastest)
SVT_PRESET_FROM_NAME = {"veryfast": "10", "fast": "8", "medium": "6", "slow": "4"}
TWO_PASS_MAX_ATTEMPTS = 3


def encode_two_pass(
    src: Path,
    opts: Dict[str, Any],
    src_meta: Dict[str, Any],
    sid: str,
    cb=None,
) -> Tuple[Optional[Path], Path, Dict[str, Any]]:
    """
    Target-size encoder with CLOSED-LOOP verification.

    The bitrate maths (`bitrate_from_target_size`) is unchanged, but the result is now
    measured: if the finished file is over the target, the video bitrate is scaled down by the
    overshoot ratio and pass 2 is re-run (reusing pass-1 statistics), up to
    TWO_PASS_MAX_ATTEMPTS times. Previously a miss only produced a warning after the fact.

    [V5-6] AV1: SVT-AV1 was handed x264 preset names ("medium") which it rejects, so AV1
    target-size mode could never start. Names are now mapped to SVT-AV1's numeric presets.
    If a build has no SVT-AV1 two-pass support, it falls back to single-pass VBR + verification.
    """
    log = LOG_DIR / f"{sid}.log"
    info = ffinfo()
    if not info["ffmpeg"]:
        return None, log, {"error": "FFmpeg missing. Ensure packages.txt contains `ffmpeg` and redeploy."}
    duration = src_meta.get("duration", 0)
    if duration <= 0:
        return None, log, {"error": "Could not determine source duration. Target-size mode needs known duration."}
    codec = opts.get("codec", "AVC (H.264)")
    preset = str(opts.get("preset", "medium"))
    target_mb = float(opts.get("target_mb", 25))
    audio_kbps = int(opts.get("audio_kbps", 128))
    grain_removal = bool(opts.get("grain_removal", False))
    strict_vbv = bool(opts.get("strict_vbv", False))
    safety_margin_pct = float(opts.get("safety_margin_pct", 3.0))
    pix10 = "yuv420p" if opts.get("eight_bit") else "yuv420p10le"
    target_bytes = int(target_mb * 1048576)
    v_kbps = bitrate_from_target_size(duration, target_mb, audio_kbps, safety_margin_pct)
    if v_kbps <= 0:
        return None, log, {
            "error": "Target size is too small for this duration plus audio bitrate. Raise target size or lower audio bitrate."
        }
    warning = ""
    if codec == "HEVC (H.265)" and has_encoder("libx265"):
        venc, ext, acodec = "libx265", ".mp4", "aac"
    elif codec == "AV1":
        # SVT-AV1 preferred (10-20x faster than libaom at similar quality); libaom as fallback.
        if has_encoder("libsvtav1"):
            venc, ext, acodec = "libsvtav1", ".mp4", "libopus"
        elif has_encoder("libaom-av1"):
            venc, ext, acodec = "libaom-av1", ".mp4", "libopus"
        else:
            warning = "AV1 encoder unavailable (neither libsvtav1 nor libaom-av1 found). Fell back to H.264."
            venc, ext, acodec = ("libx264" if has_encoder("libx264") else "h264"), ".mp4", "aac"
    else:
        if codec != "AVC (H.264)":
            warning = f"{codec} target-size encoder unavailable. Fell back to H.264."
        venc, ext, acodec = ("libx264" if has_encoder("libx264") else "h264"), ".mp4", "aac"
    mime = "video/mp4"
    out = OUT_DIR / f"{clean(src.name)}_target{int(target_mb)}mb_{venc}_{sid[:8]}{ext}"
    passlog = str(LOG_DIR / f"{sid}_2pass")
    vf = build_filter_chain(opts, src_meta)
    base = [info["ffmpeg"], "-hide_banner", "-y", "-i", str(src)]
    if vf:
        base += ["-vf", vf]
    svt_preset = preset if preset.isdigit() else SVT_PRESET_FROM_NAME.get(preset, "6")

    def build_v_args(vk: int) -> List[str]:
        minrate = max(100, int(vk * 0.5))
        va = ["-c:v", venc, "-b:v", f"{vk}k", "-passlogfile", passlog]

        def rate_caps() -> List[str]:
            if strict_vbv:
                return ["-maxrate", f"{vk}k", "-minrate", f"{minrate}k", "-bufsize", f"{vk}k"]
            return ["-maxrate", f"{int(vk * 1.3)}k", "-bufsize", f"{vk * 2}k"]

        if venc in ("libx264", "libx265"):
            va += ["-preset", preset]
            if venc == "libx265":
                va += ["-pix_fmt", pix10]
                xp = [
                    "aq-mode=3", "aq-strength=1.1", "psy-rd=1.0", "psy-rdoq=1.0",
                    "ref=6", "bframes=8", "b-adapt=2", "b-pyramid=1",
                    "rc-lookahead=40", "scenecut=40",
                ]
                if strict_vbv:
                    xp += ["hrd=1", f"vbv-maxrate={vk}", f"vbv-bufsize={vk}"]
                else:
                    xp += [f"vbv-maxrate={int(vk * 1.3)}", f"vbv-bufsize={vk * 2}"]
                va += ["-x265-params", ":".join(xp)]
            else:
                va += ["-pix_fmt", "yuv420p"]
                xp = [
                    "aq-mode=3", "aq-strength=1.1", "psy-rd=1.0,0.2",
                    "ref=6", "bframes=8", "b-adapt=2",
                    "rc-lookahead=40", "scenecut=40",
                ]
                if strict_vbv:
                    xp.append("nal-hrd=cbr")
                va += rate_caps() + ["-x264-params", ":".join(xp)]
        elif venc == "libsvtav1":
            sp = ["tune=1"]
            if grain_removal:
                sp += ["film-grain=8", "film-grain-denoise=1"]
            va += ["-preset", svt_preset, "-pix_fmt", pix10, "-svtav1-params", ":".join(sp)] + rate_caps()
        elif venc == "libaom-av1":
            va += ["-cpu-used", "6", "-row-mt", "1", "-pix_fmt", pix10] + rate_caps()
        return va

    def cleanup_passlogs() -> None:
        for pf in LOG_DIR.glob(f"{sid}_2pass*"):
            try:
                pf.unlink()
            except Exception:
                pass

    use_pass = True
    rc1, lines1 = _run_encode_pass(
        base + build_v_args(v_kbps) + ["-an", "-pass", "1", "-f", "null", os.devnull],
        duration, log, cb, phase=(0.0, 0.45), label="Pass 1/2",
    )
    if rc1 != 0:
        if venc == "libsvtav1":
            use_pass = False
            warning = (warning + " " if warning else "") + (
                "This SVT-AV1 build has no two-pass support; used single-pass VBR with size verification instead."
            )
        else:
            cleanup_passlogs()
            return None, log, {"error": "Two-pass encode failed on pass 1.", "tail": "\n".join(lines1[-120:])}

    attempts, actual_bytes, met = 0, 0, False
    try:
        while attempts < TWO_PASS_MAX_ATTEMPTS:
            attempts += 1
            cmd2 = base + build_v_args(v_kbps)
            if use_pass:
                cmd2 += ["-pass", "2"]
            cmd2 += ["-c:a", acodec, "-b:a", f"{audio_kbps}k"]
            if venc == "libx265":
                cmd2 += ["-tag:v", "hvc1"]
            cmd2 += ["-movflags", "+faststart", str(out)]
            label = "Pass 2/2" if use_pass else "Encoding (VBR)"
            if attempts > 1:
                label += f" · correction {attempts - 1}"
            rc2, lines2 = _run_encode_pass(
                cmd2, duration, log, cb,
                phase=(0.45, 1.0) if use_pass else (0.0, 1.0), label=label,
            )
            if rc2 != 0 or not out.exists():
                return None, log, {"error": "Two-pass encode failed on pass 2.", "tail": "\n".join(lines2[-120:])}
            actual_bytes = out.stat().st_size
            if actual_bytes <= target_bytes:
                met = True
                break
            # Over target: scale the video bitrate by the overshoot (small extra nudge), try again.
            v_kbps = max(100, int(v_kbps * (target_bytes / actual_bytes) * 0.985))
    finally:
        cleanup_passlogs()
    if cb:
        cb(1.0, "Two-pass encode complete")
    return out, log, {
        "mime": mime,
        "target_video_kbps": v_kbps,
        "actual_encoder": venc,
        "warning": warning,
        "attempts": attempts,
        "actual_mb": actual_bytes / 1048576,
        "met_target": met,
    }


# ============================================================
# Quality metrics
# ============================================================
def _first_number(d: Optional[Dict[str, Any]], *keys: str) -> Optional[float]:
    """First numeric value among `keys`. Explicit None checks: 0.0 is a legitimate score,
    so `a or b or c` chains would silently skip it."""
    for k in keys:
        v = (d or {}).get(k)
        if v is not None:
            try:
                return float(v)
            except (TypeError, ValueError):
                continue
    return None


def quality_metrics(
    ref: Path,
    dist: Path,
    sid: str,
    quick: bool = True,
    limit_sec: Optional[float] = None,
    temporal_pooling: bool = False,   # kept for backward compatibility; harmonic mean is now always reported
    ref_start: float = 0.0,
    subsample: int = 1,
) -> Dict[str, Any]:
    """
    PSNR / SSIM / VMAF of `dist` against `ref` in a single decode pass when libvmaf exists.

    quick=True caps analysis to 60 s (limit_sec overrides the window length).

    [V5-2] ref_start: seek into the REFERENCE before comparing. Sample-based callers
    (VMAF-targeted CRF search, per-title ladder) encode a clip taken from the middle of the
    source; without this the clip was compared against the first seconds of the source — i.e.
    different footage — and every VMAF score was wrong.
    [V5-3] libvmaf now runs on all CPU cores (n_threads; the default is 1) and can score every
    n-th frame (subsample) for quick probes. The separate `pool=` option is gone: libvmaf's JSON
    already contains mean AND harmonic_mean, so VMAF_harmonic comes for free.
    """
    res: Dict[str, Any] = {}
    info = ffinfo()
    if not info["ffmpeg"]:
        return res
    log = LOG_DIR / f"{sid}.log"
    mm = media(ref)
    w, h = mm.get("width", 0), mm.get("height", 0)
    if not w or not h:
        return res
    if limit_sec is not None:
        eff_limit: Optional[float] = limit_sec
    elif quick:
        eff_limit = 60.0
    else:
        eff_limit = None
    limit = ["-t", str(eff_limit)] if eff_limit else []
    ref_ss = ["-ss", f"{ref_start:.3f}"] if ref_start and ref_start > 0 else []
    head = [info["ffmpeg"], "-hide_banner", "-nostats"] + ref_ss + ["-i", str(ref), "-i", str(dist)] + limit

    if has_filter("libvmaf"):
        js = LOG_DIR / f"{sid}_vmaf.json"
        threads = max(1, os.cpu_count() or 1)
        sub = f":n_subsample={int(subsample)}" if subsample and int(subsample) > 1 else ""
        graph_v = (
            f"[0:v]setpts=PTS-STARTPTS,scale={w}:{h}:flags=bicubic,format=yuv420p[ref];"
            f"[1:v]setpts=PTS-STARTPTS,scale={w}:{h}:flags=bicubic,format=yuv420p[dist];"
            f"[dist][ref]libvmaf=log_fmt=json:log_path={js}:n_threads={threads}{sub}:"
            f"feature=name=psnr|name=float_ssim"
        )
        run_ffmpeg(head + ["-lavfi", graph_v, "-an", "-f", "null", "-"], log, 900)
        try:
            pooled = json.loads(js.read_text()).get("pooled_metrics", {})
            vm = pooled.get("vmaf", {})
            v = _first_number(vm, "mean", "harmonic_mean", "average")
            if v is not None:
                res["VMAF"] = v
            hv = _first_number(vm, "harmonic_mean")
            if hv is not None:
                res["VMAF_harmonic"] = hv
            p = _first_number(pooled.get("psnr_y") or pooled.get("psnr"), "mean", "harmonic_mean")
            if p is not None:
                res["PSNR"] = p
            s = _first_number(pooled.get("float_ssim") or pooled.get("ssim"), "mean", "harmonic_mean")
            if s is not None:
                res["SSIM"] = s
        except Exception:
            pass
        finally:
            try:
                js.unlink()
            except Exception:
                pass

    # Fallback: libvmaf missing (or it didn't expose psnr/ssim) -> lightweight lavfi pass.
    if "PSNR" not in res or "SSIM" not in res:
        graph = (
            f"[0:v]setpts=PTS-STARTPTS,scale={w}:{h}:flags=bicubic,format=yuv420p,split=2[refp][refs];"
            f"[1:v]setpts=PTS-STARTPTS,scale={w}:{h}:flags=bicubic,format=yuv420p,split=2[distp][dists];"
            f"[refp][distp]psnr;"
            f"[refs][dists]ssim"
        )
        out = run_ffmpeg(head + ["-lavfi", graph, "-an", "-f", "null", "-"], log, 600)
        if "PSNR" not in res:
            m = re.search(r"average:([0-9.]+|inf)", out)
            if m:
                res["PSNR"] = 100.0 if m.group(1) == "inf" else float(m.group(1))
        if "SSIM" not in res:
            m = re.search(r"All:([0-9.]+)", out)
            if m:
                res["SSIM"] = float(m.group(1))

    if "VMAF" not in res and res.get("SSIM"):
        ssim = res["SSIM"]
        dm = media(dist)
        bpp = 0.0
        if dm.get("width") and dm.get("height") and dm.get("bitrate_kbps"):
            px = dm["width"] * dm["height"]
            bpp = (dm["bitrate_kbps"] * 1000) / max(px, 1)
        base = max(0.0, min(100.0, 163.6 * ssim - 64.0))
        bpp_adj = max(-4.0, min(4.0, (bpp - 0.05) * 20.0)) if bpp else 0.0
        res["VMAF_proxy"] = round(max(0.0, min(100.0, base + bpp_adj)), 2)
    return res

# ============================================================
# Per-title ABR analysis
# ============================================================
def analyze_complexity(src: Path, duration: float, sid: str) -> float:
    info = ffinfo()
    log = LOG_DIR / f"{sid}.log"
    if not info["ffmpeg"] or not has_filter("signalstats"):
        return 0.5
    sample_t = min(20.0, max(3.0, duration * 0.1)) if duration else 8.0
    start = max(0.0, duration / 2 - sample_t / 2) if duration else 0.0
    cmd = [
        info["ffmpeg"],
        "-hide_banner",
        "-nostats",
        "-ss", str(round(start, 2)),
        "-i", str(src),
        "-t", str(round(sample_t, 2)),
        "-vf", "signalstats,metadata=print:key=lavfi.signalstats.YDIF",
        "-f", "null",
        os.devnull,
    ]
    out = run_ffmpeg(cmd, log, 120)
    vals = [float(m) for m in re.findall(r"lavfi\.signalstats\.YDIF=([0-9.]+)", out)]
    if not vals:
        return 0.5
    avg_diff = sum(vals) / len(vals)
    return round(max(0.0, min(1.0, avg_diff / 20.0)), 3)


def find_crf_for_target_vmaf(
    src: Path,
    width: int,
    height: int,
    target_vmaf: float,
    sample_sec: float,
    sample_start: float,
    codec: str = "AVC (H.264)",
    preset: str = "veryfast",
    crf_lo: int = 18,
    crf_hi: int = 40,
    max_probes: int = 5,
) -> Dict[str, Any]:
    """
    Measured, VMAF-targeted rate point for one resolution rung (binary search on CRF).

    [V5-2] Fixed: the sample window of the reference is now aligned with the encoded sample.
    [V5-4] Now returns the HIGHEST CRF that still meets the target (smallest qualifying file)
    instead of "whichever probe landed closest", which could pick a CRF below the target.
    It also returns the probe's size so callers don't need to re-encode just to measure bitrate.
    """
    info = ffinfo()
    lo, hi = crf_lo, crf_hi
    best_pass: Optional[Dict[str, Any]] = None
    closest: Optional[Dict[str, Any]] = None
    enc = "libx265" if (codec == "HEVC (H.265)" and has_encoder("libx265")) else (
        "libx264" if has_encoder("libx264") else "h264"
    )
    for _ in range(max_probes):
        if lo > hi:
            break
        crf = (lo + hi) // 2
        sid = uuid.uuid4().hex
        log = LOG_DIR / f"{sid}.log"
        probe_out = LOG_DIR / f"{sid}_probe.mp4"
        cmd = [
            info["ffmpeg"], "-hide_banner", "-y",
            "-ss", str(round(sample_start, 2)),
            "-i", str(src),
            "-t", str(sample_sec),
            "-vf", f"scale={width}:{height}:flags=lanczos",
            "-c:v", enc, "-preset", preset, "-crf", str(crf),
            "-pix_fmt", "yuv420p", "-an",
            str(probe_out),
        ]
        run_ffmpeg(cmd, log, 300)
        if not probe_out.exists():
            break
        size = probe_out.stat().st_size
        qm = quality_metrics(src, probe_out, sid, quick=True, limit_sec=sample_sec,
                             ref_start=sample_start, subsample=2)
        vmaf = qm.get("VMAF", qm.get("VMAF_proxy"))
        try:
            probe_out.unlink()
        except Exception:
            pass
        if vmaf is None:
            break
        cand = {"crf": crf, "vmaf": vmaf, "size_bytes": size}
        if closest is None or abs(vmaf - target_vmaf) < abs(closest["vmaf"] - target_vmaf):
            closest = cand
        if vmaf >= target_vmaf:
            if best_pass is None or crf > best_pass["crf"]:
                best_pass = cand
            lo = crf + 1
        else:
            hi = crf - 1
    return best_pass or closest or {"crf": (crf_lo + crf_hi) // 2, "vmaf": None, "size_bytes": 0}


def auto_crf_for_vmaf(
    src: Path,
    src_meta: Dict[str, Any],
    codec: str,
    preset: str,
    target_vmaf: float,
    opts: Dict[str, Any],
    profile: Dict[str, Any],
    sample_sec: float = 10.0,
    max_probes: int = 5,
    log_fn=None,
) -> Dict[str, Any]:
    """
    [V5-5] NEW — quality-targeted encoding. Binary-searches the highest CRF whose short
    mid-clip sample still reaches `target_vmaf`, using the REAL encoder, preset, tuning and
    filter chain that the final encode will use (frame interpolation excluded: it changes the
    frame count and would break frame-to-frame comparison).
    """
    info = ffinfo()
    duration = float(src_meta.get("duration", 0) or 0)
    sample = min(sample_sec, duration) if duration > 0 else sample_sec
    start = max(0.0, duration / 2 - sample / 2) if duration > sample else 0.0
    lo, hi = (20, 55) if codec == "AV1" else (16, 40)
    probe_opts = dict(opts)
    probe_opts["interp"] = False
    vf = build_filter_chain(probe_opts, src_meta)
    ten_bit = not opts.get("eight_bit", False)
    history: List[Dict[str, Any]] = []
    best: Optional[Dict[str, Any]] = None
    for _ in range(max_probes):
        if lo > hi:
            break
        crf = (lo + hi) // 2
        sid = uuid.uuid4().hex
        args, ext, _mime, _enc, _warn = codec_args(
            codec, crf, preset, profile, src_meta,
            opts.get("content_tune", "Auto"), None,
            grain_removal=bool(opts.get("grain_removal", False)),
            strict_vbv=False, ten_bit=ten_bit,
        )
        out = LOG_DIR / f"{sid}_auto{ext}"
        cmd = [info["ffmpeg"], "-hide_banner", "-y", "-ss", f"{start:.2f}", "-i", str(src), "-t", f"{sample:.2f}"]
        if vf:
            cmd += ["-vf", vf]
        cmd += args + ["-an", str(out)]
        run_ffmpeg(cmd, LOG_DIR / f"{sid}.log", 600)
        if not out.exists():
            break
        size_mb = out.stat().st_size / 1048576
        qm = quality_metrics(src, out, sid, quick=True, limit_sec=sample, ref_start=start, subsample=2)
        try:
            out.unlink()
        except Exception:
            pass
        vmaf = qm.get("VMAF", qm.get("VMAF_proxy"))
        if vmaf is None:
            break
        rec = {"crf": crf, "vmaf": round(float(vmaf), 2), "sample_mb": round(size_mb, 3)}
        history.append(rec)
        if log_fn:
            log_fn(f"Probe CRF {crf}: VMAF {rec['vmaf']:.2f} · sample {rec['sample_mb']:.2f} MB")
        if vmaf >= target_vmaf:
            if best is None or crf > best["crf"]:
                best = rec
            lo = crf + 1
        else:
            hi = crf - 1
    if best:
        return {"crf": best["crf"], "vmaf": best["vmaf"], "met_target": True, "history": history}
    if history:   # target not reachable in range -> use the best-quality CRF we tried
        lowest = min(history, key=lambda r: r["crf"])
        return {"crf": lowest["crf"], "vmaf": lowest["vmaf"], "met_target": False, "history": history}
    return {"crf": int(opts.get("crf", 26)), "vmaf": None, "met_target": False, "history": history}


def per_title_ladder_measured(
    src: Path,
    src_meta: Dict[str, Any],
    target_vmaf: float = 93.0,
    sample_sec: float = 8.0,
) -> List[Dict[str, Any]]:
    """
    Convex-hull-style ladder.
    [V5-4] The bitrate of each rung now comes from the winning probe's size instead of a
    redundant extra re-encode per rung (saves one encode per rung); sample length is clamped
    to the clip duration so very short sources don't skew the bitrate maths.
    """
    duration = src_meta.get("duration", 0) or 0
    if duration:
        sample_sec = min(sample_sec, duration)
    start = max(0.0, duration / 2 - sample_sec / 2) if duration else 0.0
    rungs = [
        {"w": 426, "h": 240},
        {"w": 854, "h": 480},
        {"w": 1280, "h": 720},
    ]
    if src_meta.get("height", 0) >= 1000 and src_meta.get("width", 0) >= 1700:
        rungs.append({"w": 1920, "h": 1080})
    ladder = []
    for r in rungs:
        found = find_crf_for_target_vmaf(src, r["w"], r["h"], target_vmaf, sample_sec, start)
        crf = found["crf"]
        size_bytes = found.get("size_bytes", 0) or 0
        if size_bytes > 0:
            bitrate_kbps = max(150, int(size_bytes * 8 / max(sample_sec, 0.1) / 1000))
        else:   # no usable probe -> measure with one explicit encode (legacy path)
            bitrate_kbps = 800
            sid = uuid.uuid4().hex
            probe_out = LOG_DIR / f"{sid}_final.mp4"
            cmd = [
                ffinfo()["ffmpeg"], "-hide_banner", "-y",
                "-ss", str(round(start, 2)), "-i", str(src), "-t", str(sample_sec),
                "-vf", f"scale={r['w']}:{r['h']}:flags=lanczos",
                "-c:v", "libx264" if has_encoder("libx264") else "h264",
                "-preset", "veryfast", "-crf", str(crf),
                "-pix_fmt", "yuv420p", "-an", str(probe_out),
            ]
            run_ffmpeg(cmd, LOG_DIR / f"{sid}.log", 300)
            if probe_out.exists():
                bitrate_kbps = max(150, int(probe_out.stat().st_size * 8 / max(sample_sec, 0.1) / 1000))
                try:
                    probe_out.unlink()
                except Exception:
                    pass
        ladder.append({
            "Resolution": f"{r['w']}x{r['h']}",
            "w": r["w"],
            "h": r["h"],
            "bitrate_kbps": bitrate_kbps,
            "crf_used": crf,
            "measured_vmaf": found.get("vmaf"),
        })
    return ladder


def per_title_ladder(src_meta: Dict[str, Any], complexity: float) -> List[Dict[str, Any]]:
    base_rungs = [
        {"h": 240, "w": 426, "base_kbps": 350},
        {"h": 480, "w": 854, "base_kbps": 800},
        {"h": 720, "w": 1280, "base_kbps": 2000},
    ]
    if src_meta.get("height", 0) >= 1000 and src_meta.get("width", 0) >= 1700:
        base_rungs.append({"h": 1080, "w": 1920, "base_kbps": 3800})
    mult = 0.7 + complexity * 0.8
    ladder = []
    for r in base_rungs:
        ladder.append({
            "Resolution": f"{r['w']}x{r['h']}",
            "w": r["w"],
            "h": r["h"],
            "bitrate_kbps": int(round(r["base_kbps"] * mult, -1)),
        })
    return ladder

# ============================================================
# HLS / DASH packaging
# ============================================================
DEFAULT_LADDER = [
    {"w": 426, "h": 240, "bitrate_kbps": 400},
    {"w": 854, "h": 480, "bitrate_kbps": 900},
    {"w": 1280, "h": 720, "bitrate_kbps": 2200},
]


# (level, max frame size in macroblocks, max macroblocks/s, level_idc) — H.264 Annex A
_AVC_LEVELS = [
    ("3.0", 1620, 40500, 0x1E),
    ("3.1", 3600, 108000, 0x1F),
    ("3.2", 5120, 216000, 0x20),
    ("4.0", 8192, 245760, 0x28),
    ("4.2", 8704, 522240, 0x2A),
    ("5.1", 36864, 983040, 0x33),
    ("5.2", 36864, 2073600, 0x34),
]


def _avc_level(w: int, h: int, fps: float) -> Tuple[str, int]:
    """Smallest H.264 level that can carry w x h @ fps."""
    mbs = -(-w // 16) * -(-h // 16)
    for name, max_fs, max_mbps, idc in _AVC_LEVELS:
        if mbs <= max_fs and mbs * max(fps, 1.0) <= max_mbps:
            return name, idc
    return _AVC_LEVELS[-1][0], _AVC_LEVELS[-1][3]


def _avc_codec_tag(w: int, h: int, fps: float) -> str:
    """
    [V5-7] CODECS attribute computed from the real resolution/frame rate (High profile).
    The old version guessed from height only, and the encoder level was never pinned, so the
    advertised tag could differ from what was actually in the stream.
    """
    return f"avc1.6400{_avc_level(w, h, fps)[1]:02X}"


HLS_SEGMENT_SEC = 4


def make_hls(
    src: Path,
    sid: str,
    ladder: Optional[List[Dict[str, Any]]] = None,
    audio_bitrate: int = 128,
    source_fps: Optional[float] = None,
    format: str = "hls",
) -> Tuple[Path, Path, List[str]]:
    """
    HLS packaging.
    [V5-7] Fixes: (1) keyframes are forced on exact 4 s boundaries with scene-cut keyframes off,
    so every rung has identical segment boundaries (ABR switching needs this; before, segments
    were cut wherever the encoder happened to place keyframes); (2) output is forced to 8-bit
    yuv420p High profile with a pinned level, so 10-bit sources no longer produce High-10
    streams that most players reject; (3) EXT-X-INDEPENDENT-SEGMENTS + AVERAGE-BANDWIDTH.
    """
    if format == "dash":
        return make_dash(src, sid, ladder=ladder, audio_bitrate=audio_bitrate, source_fps=source_fps)
    log = LOG_DIR / f"{sid}.log"
    od = OUT_DIR / f"abr_{sid[:8]}"
    od.mkdir(exist_ok=True)
    rungs = ladder if ladder else DEFAULT_LADDER
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-INDEPENDENT-SEGMENTS"]
    errors: List[str] = []
    fps_val = source_fps if source_fps and source_fps > 0 else 30.0
    audio_br_k = int(audio_bitrate)
    enc = "libx264" if has_encoder("libx264") else "h264"
    for rung in rungs:
        w, h, br_k = rung["w"], rung["h"], rung["bitrate_kbps"]
        br = f"{br_k}k"
        name = f"{h}p.m3u8"
        level, _ = _avc_level(w, h, fps_val)
        v_opts = ["-c:v", enc, "-preset", "veryfast", "-pix_fmt", "yuv420p"]
        if enc == "libx264":
            v_opts += ["-profile:v", "high", "-level:v", level]
        cmd = [
            ffinfo()["ffmpeg"], "-hide_banner", "-y", "-i", str(src),
            "-vf", f"scale=w={w}:h={h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setdar=16/9",
        ] + v_opts + [
            "-b:v", br, "-maxrate", br, "-bufsize", f"{br_k * 2}k",
            "-g", str(int(round(fps_val * HLS_SEGMENT_SEC))), "-sc_threshold", "0",
            "-force_key_frames", f"expr:gte(t,n_forced*{HLS_SEGMENT_SEC})",
            "-c:a", "aac", "-b:a", f"{audio_br_k}k",
            "-f", "hls", "-hls_time", str(HLS_SEGMENT_SEC), "-hls_playlist_type", "vod",
            "-hls_flags", "independent_segments",
            "-hls_segment_filename", str(od / f"{h}p_%03d.ts"),
            str(od / name),
        ]
        try:
            p = subprocess.run(
                cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, errors="replace", timeout=1800,
            )
            with log.open("a", encoding="utf-8") as f:
                f.write("\n$ " + " ".join(map(str, cmd)) + "\n" + (p.stdout or ""))
            if p.returncode == 0 and (od / name).exists():
                avg_bps = int((br_k + audio_br_k) * 1000)
                lines += [
                    f"#EXT-X-STREAM-INF:BANDWIDTH={int(avg_bps * 1.1)},AVERAGE-BANDWIDTH={avg_bps},"
                    f'RESOLUTION={w}x{h},CODECS="{_avc_codec_tag(w, h, fps_val)},mp4a.40.2",'
                    f"FRAME-RATE={fps_val:.3f}",
                    name,
                ]
            else:
                errors.append(f"{h}p failed")
        except subprocess.TimeoutExpired:
            errors.append(f"{h}p failed: timeout")
        except Exception as e:
            errors.append(f"{h}p failed: {e}")
    master = od / "master.m3u8"
    master.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return master, log, errors


def make_dash(
    src: Path,
    sid: str,
    ladder: Optional[List[Dict[str, Any]]] = None,
    audio_bitrate: int = 128,
    source_fps: Optional[float] = None,
) -> Tuple[Path, Path, List[str]]:
    """
    Real MPEG-DASH packaging using ffmpeg's native `dash` muxer.
    [V5-7] 8-bit High-profile output with pinned level and aligned keyframes; the audio
    adaptation set is only declared when the source actually has audio. `setdar=16/9` on every rung: ffmpeg's dash muxer compares each rung's exact display aspect
    ratio (width x SAR : height) and aborts with "Conflicting stream aspect ratios values in
    Adaptation Set" if rounding makes them differ (426x240 is 1.775, 1280x720 is 1.7778). Every
    rung of this app's ladders is 16:9 by design, so pinning the DAR makes them identical.
    """
    log = LOG_DIR / f"{sid}.log"
    od = OUT_DIR / f"dash_{sid[:8]}"
    od.mkdir(exist_ok=True)
    errors: List[str] = []
    manifest = od / "manifest.mpd"
    info = ffinfo()
    if not info["ffmpeg"]:
        return manifest, log, ["FFmpeg missing."]
    if not has_muxer("dash"):
        errors.append("This ffmpeg build has no `dash` muxer — DASH packaging unavailable. Use HLS instead.")
        return manifest, log, errors
    rungs = ladder if ladder else DEFAULT_LADDER
    n = len(rungs)
    if n == 0:
        errors.append("No ladder rungs to package.")
        return manifest, log, errors
    fps_val = source_fps if source_fps and source_fps > 0 else 30.0
    audio_br_k = int(audio_bitrate)
    has_audio = bool(media(src).get("has_audio"))
    enc = "libx264" if has_encoder("libx264") else "h264"
    split_labels = "".join(f"[vin{i}]" for i in range(n))
    filter_parts = [f"[0:v]split={n}{split_labels}"]
    for i, r in enumerate(rungs):
        w, h = r["w"], r["h"]
        filter_parts.append(
            f"[vin{i}]scale=w={w}:h={h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setdar=16/9[v{i}]"
        )
    cmd = [info["ffmpeg"], "-hide_banner", "-y", "-i", str(src), "-filter_complex", ";".join(filter_parts)]
    for i in range(n):
        cmd += ["-map", f"[v{i}]"]
    if has_audio:
        cmd += ["-map", "0:a:0"]
    gop = int(round(fps_val * HLS_SEGMENT_SEC))
    for i, r in enumerate(rungs):
        br_k = r["bitrate_kbps"]
        cmd += [
            f"-c:v:{i}", enc,
            f"-b:v:{i}", f"{br_k}k",
            f"-maxrate:v:{i}", f"{br_k}k",
            f"-bufsize:v:{i}", f"{br_k * 2}k",
            f"-preset:v:{i}", "veryfast",
            f"-g:v:{i}", str(gop),
            f"-sc_threshold:v:{i}", "0",
        ]
        if enc == "libx264":
            cmd += [f"-profile:v:{i}", "high", f"-level:v:{i}", _avc_level(r["w"], r["h"], fps_val)[0]]
    cmd += ["-pix_fmt", "yuv420p", "-force_key_frames", f"expr:gte(t,n_forced*{HLS_SEGMENT_SEC})"]
    if has_audio:
        cmd += ["-c:a", "aac", "-b:a", f"{audio_br_k}k", "-ar", "48000"]
    cmd += [
        "-f", "dash",
        "-seg_duration", str(HLS_SEGMENT_SEC),
        "-use_template", "1",
        "-use_timeline", "1",
        "-adaptation_sets", "id=0,streams=v id=1,streams=a" if has_audio else "id=0,streams=v",
        "-init_seg_name", "init-stream$RepresentationID$.m4s",
        "-media_seg_name", "chunk-stream$RepresentationID$-$Number%05d$.m4s",
        str(manifest),
    ]
    try:
        p = subprocess.run(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors="replace", timeout=3600,
        )
        with log.open("a", encoding="utf-8") as f:
            f.write("\n$ " + " ".join(map(str, cmd)) + "\n" + (p.stdout or ""))
        if p.returncode != 0 or not manifest.exists():
            errors.append("DASH packaging failed.")
            tail = "\n".join((p.stdout or "").splitlines()[-40:])
            if tail:
                errors.append(tail)
    except subprocess.TimeoutExpired:
        errors.append("DASH packaging failed: timeout")
    except Exception as e:
        errors.append(f"DASH packaging failed: {e}")
    return manifest, log, errors


# ============================================================
# CSV logging
# ============================================================
CSV_FIELDS = [
    "timestamp", "source", "output", "mode", "profile", "codec",
    "actual_encoder", "crf", "preset", "target_mb", "source_mb",
    "output_mb", "saved_pct", "grain_removal", "deband", "strict_vbv",
    "PSNR", "SSIM", "VMAF", "VMAF_proxy", "log",
]


def csvrow(row: Dict[str, Any]):
    p = LOG_DIR / "sessions.csv"
    new = not p.exists()
    full = {k: row.get(k, "") for k in CSV_FIELDS}
    with p.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        if new:
            w.writeheader()
        w.writerow(full)

# ============================================================
# File-based QC (V4.2)
# ============================================================
QC_SPECS: Dict[str, Dict[str, Any]] = {
    "🌐 Web / VOD Generic": {
        "video_codecs": ["h264", "hevc", "vp9", "av1"],
        "min_width": 640, "min_height": 360,
        "fps_range": (15.0, 60.0),
        "audio_codecs": ["aac", "opus", "ac3", "eac3", "mp3"],
        "sample_rates": [44100, 48000],
        "channels": [1, 2, 6, 8],
        "loudness_target_lufs": -16.0,
        "loudness_tolerance_lu": 2.0,
        "true_peak_max_dbfs": -1.0,
        "required_tags": [],
    },
    "📡 Broadcast HD (EBU R128)": {
        "video_codecs": ["h264", "hevc", "mpeg2video"],
        "min_width": 1280, "min_height": 720,
        "fps_range": (23.0, 60.0),
        "audio_codecs": ["aac", "ac3", "eac3", "pcm_s16le", "pcm_s24le"],
        "sample_rates": [48000],
        "channels": [2, 6],
        "loudness_target_lufs": -23.0,
        "loudness_tolerance_lu": 1.0,
        "true_peak_max_dbfs": -1.0,
        "required_tags": ["title"],
    },
    "📺 Broadcast (ATSC A/85)": {
        "video_codecs": ["h264", "mpeg2video"],
        "min_width": 1280, "min_height": 720,
        "fps_range": (23.0, 60.0),
        "audio_codecs": ["ac3", "eac3", "aac"],
        "sample_rates": [48000],
        "channels": [2, 6],
        "loudness_target_lufs": -24.0,
        "loudness_tolerance_lu": 2.0,
        "true_peak_max_dbfs": -2.0,
        "required_tags": [],
    },
    "🎬 Archive / Mezzanine (loose)": {
        "video_codecs": ["h264", "hevc", "av1", "vp9", "prores", "mpeg2video", "dnxhd"],
        "min_width": 320, "min_height": 240,
        "fps_range": (1.0, 120.0),
        "audio_codecs": ["aac", "ac3", "eac3", "opus", "pcm_s16le", "pcm_s24le", "mp3", "flac"],
        "sample_rates": [44100, 48000, 96000],
        "channels": [1, 2, 6, 8],
        "loudness_target_lufs": None,
        "loudness_tolerance_lu": 99.0,
        "true_peak_max_dbfs": 0.0,
        "required_tags": [],
    },
}


def _qc_check(category: str, check: str, status: str, detail: str) -> Dict[str, str]:
    return {"category": category, "check": check, "status": status, "detail": detail}


def qc_container_checks(meta: Dict[str, Any], probe_data: Dict[str, Any]) -> List[Dict[str, str]]:
    checks: List[Dict[str, str]] = []
    fmt = probe_data.get("format", {}) if probe_data else {}
    if not probe_data or not fmt:
        checks.append(_qc_check("Container", "Parseability", "fail", "ffprobe could not parse this file."))
        return checks
    checks.append(_qc_check("Container", "Parseability", "pass", "File parsed cleanly by ffprobe."))
    streams = probe_data.get("streams", [])
    n_video = sum(1 for s in streams if s.get("codec_type") == "video")
    n_audio = sum(1 for s in streams if s.get("codec_type") == "audio")
    n_subs = sum(1 for s in streams if s.get("codec_type") == "subtitle")
    if n_video == 0:
        checks.append(_qc_check("Container", "Video track presence", "fail", "No video stream detected."))
    else:
        checks.append(_qc_check("Container", "Video track presence", "pass", f"{n_video} video stream(s) present."))
    if n_audio == 0:
        checks.append(_qc_check("Container", "Audio track presence", "warn", "No audio stream detected."))
    else:
        checks.append(_qc_check("Container", "Audio track presence", "pass", f"{n_audio} audio stream(s) present."))
    checks.append(_qc_check("Container", "Subtitle track count", "pass", f"{n_subs} subtitle stream(s) embedded."))
    fmt_dur = float(fmt.get("duration", 0) or 0)
    vstream = next((s for s in streams if s.get("codec_type") == "video"), {})
    try:
        vstream_dur = float(vstream.get("duration")) if vstream.get("duration") else fmt_dur
    except (TypeError, ValueError):
        vstream_dur = fmt_dur
    if fmt_dur > 0 and vstream_dur > 0:
        drift = abs(fmt_dur - vstream_dur)
        if drift > 0.5:
            checks.append(_qc_check("Container", "Duration consistency", "warn", f"Drift {drift:.2f}s."))
        else:
            checks.append(_qc_check("Container", "Duration consistency", "pass", f"Consistent ({fmt_dur:.2f}s)."))
    else:
        checks.append(_qc_check("Container", "Duration consistency", "warn", "Could not determine reliable duration."))
    return checks


def qc_video_spec_checks(meta: Dict[str, Any], spec: Dict[str, Any]) -> List[Dict[str, str]]:
    checks: List[Dict[str, str]] = []
    vcodec = (meta.get("vcodec") or "").lower()
    if spec["video_codecs"] and vcodec not in spec["video_codecs"]:
        checks.append(_qc_check("Video", "Codec compliance", "fail", f"Codec '{vcodec}' not allowed."))
    else:
        checks.append(_qc_check("Video", "Codec compliance", "pass", f"Codec '{vcodec}' allowed."))
    w, h = meta.get("width", 0), meta.get("height", 0)
    if w < spec["min_width"] or h < spec["min_height"]:
        checks.append(_qc_check("Video", "Resolution", "fail", f"{w}x{h} below minimum."))
    else:
        checks.append(_qc_check("Video", "Resolution", "pass", f"{w}x{h} meets minimum."))
    fps = meta.get("fps", 0)
    lo, hi = spec["fps_range"]
    if not (lo <= fps <= hi):
        checks.append(_qc_check("Video", "Frame rate", "warn", f"{fps:.2f} fps outside range."))
    else:
        checks.append(_qc_check("Video", "Frame rate", "pass", f"{fps:.2f} fps within range."))
    if w and h:
        ar = w / h
        common = [16 / 9, 4 / 3, 9 / 16, 1.0, 21 / 9]
        if not any(abs(ar - c) < 0.03 for c in common):
            checks.append(_qc_check("Video", "Aspect ratio", "warn", f"AR {ar:.3f} non-standard."))
        else:
            checks.append(_qc_check("Video", "Aspect ratio", "pass", f"AR {ar:.3f} standard."))
    return checks


def qc_audio_spec_checks(meta: Dict[str, Any], spec: Dict[str, Any]) -> List[Dict[str, str]]:
    checks: List[Dict[str, str]] = []
    if not meta.get("has_audio"):
        return checks
    acodec = (meta.get("acodec") or "").lower()
    if spec["audio_codecs"] and acodec not in spec["audio_codecs"]:
        checks.append(_qc_check("Audio", "Codec compliance", "fail", f"Codec '{acodec}' not allowed."))
    else:
        checks.append(_qc_check("Audio", "Codec compliance", "pass", f"Codec '{acodec}' allowed."))
    sr = meta.get("sample_rate", 0)
    if spec["sample_rates"] and sr not in spec["sample_rates"]:
        checks.append(_qc_check("Audio", "Sample rate", "warn", f"{sr} Hz not expected."))
    else:
        checks.append(_qc_check("Audio", "Sample rate", "pass", f"{sr} Hz OK."))
    ch = meta.get("channels", 0)
    if spec["channels"] and ch not in spec["channels"]:
        checks.append(_qc_check("Audio", "Channel configuration", "warn", f"{ch} ch not expected."))
    else:
        checks.append(_qc_check("Audio", "Channel configuration", "pass", f"{ch} ch OK."))
    return checks


def qc_metadata_checks(probe_data: Dict[str, Any], spec: Dict[str, Any]) -> List[Dict[str, str]]:
    checks: List[Dict[str, str]] = []
    fmt = probe_data.get("format", {}) if probe_data else {}
    tags = {str(k).lower(): v for k, v in (fmt.get("tags") or {}).items()}
    for req in spec.get("required_tags", []):
        val = tags.get(req.lower())
        if not val or not str(val).strip():
            checks.append(_qc_check("Metadata", f"Tag '{req}'", "warn", f"Required tag '{req}' missing."))
        else:
            checks.append(_qc_check("Metadata", f"Tag '{req}'", "pass", f"'{req}' = {val}"))
    return checks


def qc_run_filters(
    path: Path,
    meta: Dict[str, Any],
    spec: Dict[str, Any],
    sid: str,
    sample_seconds: Optional[float] = None,
) -> List[Dict[str, str]]:
    """
    Single decode pass running blackdetect + freezedetect + silencedetect +
    astats + ebur128 + aphasemeter.
    """
    checks: List[Dict[str, str]] = []
    info = ffinfo()
    if not info["ffmpeg"]:
        checks.append(_qc_check("System", "FFmpeg availability", "fail", "FFmpeg not available."))
        return checks
    log = LOG_DIR / f"{sid}_qc.log"
    duration = meta.get("duration", 0) or 0
    has_audio = bool(meta.get("has_audio"))
    cmd = [info["ffmpeg"], "-hide_banner", "-nostats", "-y", "-i", str(path)]
    if sample_seconds and sample_seconds > 0:
        cmd += ["-t", str(sample_seconds)]
    cmd += ["-vf", "blackdetect=d=0.5:pic_th=0.98,freezedetect=n=-60dB:d=2"]
    if has_audio:
        af = (
            "silencedetect=noise=-30dB:d=0.5,"
            "astats=metadata=0:reset=0,"
            "ebur128=peak=true,"
            "aphasemeter=video=0,"
            "ametadata=print:key=lavfi.aphasemeter.phase"
        )
        cmd += ["-af", af]
    else:
        cmd += ["-an"]
    cmd += ["-f", "null", os.devnull]
    out = run_ffmpeg(cmd, log, timeout=1800)

    black_hits = re.findall(
        r"black_start:\s*([\d.]+)\s+black_end:\s*([\d.]+)\s+black_duration:\s*([\d.]+)", out,
    )
    if black_hits:
        total_black = sum(float(d) for _, _, d in black_hits)
        worst = max(black_hits, key=lambda x: float(x[2]))
        status = "fail" if total_black > max(2.0, duration * 0.02) else "warn"
        checks.append(_qc_check("Video", "Black frames", status,
            f"{len(black_hits)} segment(s), {total_black:.2f}s total. Longest: {worst[2]}s."))
    else:
        checks.append(_qc_check("Video", "Black frames", "pass", "No unexpected black segments."))

    freeze_starts = re.findall(r"freeze_start:\s*([\d.]+)", out)
    freeze_durs = [float(d) for d in re.findall(r"freeze_duration:\s*([\d.]+)", out)]
    if freeze_starts:
        total_freeze = sum(freeze_durs)
        status = "fail" if total_freeze > max(2.0, duration * 0.02) else "warn"
        checks.append(_qc_check("Video", "Frozen frames", status,
            f"{len(freeze_starts)} segment(s), {total_freeze:.2f}s total."))
    else:
        checks.append(_qc_check("Video", "Frozen frames", "pass", "No frozen/stuck frames."))

    checks.append(_qc_check("Video", "Macroblocking / artifacts", "warn", "Unverified (requires dedicated model)."))
    checks.append(_qc_check("Video", "Color banding", "warn", "Unverified (consider Perceptual Debanding toggle)."))

    if has_audio:
        sil_starts = re.findall(r"silence_start:\s*([\d.]+)", out)
        sil_durs = [float(d) for d in re.findall(r"silence_duration:\s*([\d.]+)", out)]
        if sil_starts:
            total_sil = sum(sil_durs)
            status = "fail" if total_sil > max(3.0, duration * 0.05) else "warn"
            checks.append(_qc_check("Audio", "Silence", status, f"{len(sil_starts)} segment(s), {total_sil:.2f}s total."))
        else:
            checks.append(_qc_check("Audio", "Silence", "pass", "No unexpected silence."))

        overall_block = out.split("Overall")[-1] if "Overall" in out else out
        clip_matches = re.findall(r"Number of clipped samples:\s*(\d+)", overall_block)
        peak_matches = re.findall(r"Peak level dB:\s*(-?inf|-?[\d.]+)", overall_block)
        clipped = int(clip_matches[0]) if clip_matches else 0
        peak_db = peak_matches[0] if peak_matches else None
        if clipped > 0:
            status = "fail" if clipped > 100 else "warn"
            detail = f"{clipped} clipped sample(s)." + (f" Peak: {peak_db} dB." if peak_db else "")
            checks.append(_qc_check("Audio", "Clipping/distortion", status, detail))
        else:
            detail = "No clipped samples." + (f" Peak: {peak_db} dB." if peak_db else "")
            checks.append(_qc_check("Audio", "Clipping/distortion", "pass", detail))

        phase_vals = [float(v) for v in re.findall(r"lavfi\.aphasemeter\.phase=([\-0-9.]+)", out)]
        if phase_vals:
            avg_phase = sum(phase_vals) / len(phase_vals)
            min_phase = min(phase_vals)
            if avg_phase < -0.5 or min_phase < -0.9:
                checks.append(_qc_check("Audio", "Phase correlation", "fail",
                    f"Avg {avg_phase:.2f}, min {min_phase:.2f} — out-of-phase risk."))
            elif avg_phase < 0.2:
                checks.append(_qc_check("Audio", "Phase correlation", "warn",
                    f"Avg {avg_phase:.2f} — borderline mono compatibility."))
            else:
                checks.append(_qc_check("Audio", "Phase correlation", "pass",
                    f"Avg {avg_phase:.2f} — good mono compatibility."))
        else:
            checks.append(_qc_check("Audio", "Phase correlation", "warn", "Could not compute phase correlation."))

        # [FIX-4] More forgiving regex for EBU R128 loudness (handles FFmpeg output variations)
        i_match = re.search(r"Integrated loudness:\s*I:\s*(-?[\d.]+)\s*LUFS", out)
        lra_match = re.search(r"Loudness range:\s*LRA:\s*([\d.]+)\s*LU", out)
        peak_match = re.search(r"True peak:\s*Peak:\s*(-?[\d.]+)\s*dBFS", out)
        integrated = float(i_match.group(1)) if i_match else None
        lra = float(lra_match.group(1)) if lra_match else None
        true_peak = float(peak_match.group(1)) if peak_match else None
        target = spec.get("loudness_target_lufs")
        tol = spec.get("loudness_tolerance_lu", 2.0)
        tp_max = spec.get("true_peak_max_dbfs", -1.0)

        if integrated is None:
            checks.append(_qc_check("Audio", "Loudness (Integrated)", "warn", "Could not measure integrated loudness."))
        elif target is None:
            checks.append(_qc_check("Audio", "Loudness (Integrated)", "pass", f"Measured {integrated:.1f} LUFS (no target)."))
        else:
            drift = abs(integrated - target)
            status = "pass" if drift <= tol else ("warn" if drift <= tol * 2 else "fail")
            checks.append(_qc_check("Audio", "Loudness (Integrated)", status,
                f"Measured {integrated:.1f} LUFS vs target {target:.1f} LUFS (drift {drift:.1f} LU)."))
        if true_peak is not None:
            status = "pass" if true_peak <= tp_max else "fail"
            checks.append(_qc_check("Audio", "True peak", status, f"Measured {true_peak:.1f} dBFS vs max {tp_max:.1f} dBFS."))
        if lra is not None:
            checks.append(_qc_check("Audio", "Loudness range", "pass", f"LRA {lra:.1f} LU."))
    return checks


def run_qc(
    path: Path,
    meta: Dict[str, Any],
    spec_name: str,
    sid: str,
    run_filters: bool = True,
    sample_seconds: Optional[float] = None,
) -> Dict[str, Any]:
    spec = QC_SPECS[spec_name]
    probe_data = probe(path)
    checks: List[Dict[str, str]] = []
    checks += qc_container_checks(meta, probe_data)
    checks += qc_video_spec_checks(meta, spec)
    checks += qc_audio_spec_checks(meta, spec)
    checks += qc_metadata_checks(probe_data, spec)
    if run_filters:
        checks += qc_run_filters(path, meta, spec, sid, sample_seconds)
    n_fail = sum(1 for c in checks if c["status"] == "fail")
    n_warn = sum(1 for c in checks if c["status"] == "warn")
    n_pass = sum(1 for c in checks if c["status"] == "pass")
    verdict = "FAIL" if n_fail else ("WARNING" if n_warn else "PASS")
    return {
        "file": path.name,
        "spec": spec_name,
        "checks": checks,
        "verdict": verdict,
        "n_fail": n_fail,
        "n_warn": n_warn,
        "n_pass": n_pass,
        "timestamp": datetime.now().isoformat(timespec="seconds"),
    }

# ============================================================
# Render helpers
# ============================================================
def render_metric(label: str, value: str, sub: str = ""):
    e = lambda v: html.escape(str(v))   # [V5-8] values can derive from file metadata / names
    sub_html = f"<div class='metric-sub'>{e(sub)}</div>" if sub else ""
    st.markdown(
        f"<div class='metric-card'>"
        f"<div class='metric-label'>{e(label)}</div>"
        f"<div class='metric-value'>{e(value)}</div>"
        f"{sub_html}"
        f"</div>",
        unsafe_allow_html=True,
    )


@st.cache_data(show_spinner=False, max_entries=4)
def _b64_file(path_str: str, mtime: float, size: int) -> str:
    """[V5-9] Base64 of a file, cached — the player used to re-encode up to 10 MB on every rerun."""
    return base64.b64encode(Path(path_str).read_bytes()).decode()


def _tail_text(p: Path, max_bytes: int = 20000) -> str:
    """[V5-9] Read only the end of a (possibly huge) log instead of loading the whole file."""
    try:
        with p.open("rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - max_bytes))
            return f.read().decode("utf-8", errors="ignore")
    except Exception:
        return ""


def toast(msg: str, icon: str = "✅"):
    try:
        st.toast(msg, icon=icon)
    except Exception:
        pass


def player(path: Path, poster: Optional[Path], mime: str):
    """
    Universal inline player.
    CHANGED (V4.2): components.html() sizing fix so video isn't cropped.
    [FIX-6] Inline base64 limit lowered from 25MB to 10MB to protect server RAM.
    A 25MB video becomes ~33MB in server RAM via base64 encoding. On free
    Streamlit Cloud (1GB RAM), two concurrent users would OOM the server.
    Files over 10MB fall back to st.video() which streams efficiently.
    """
    if not path or not path.exists():
        return
    # [FIX-6] Lowered from 25MB to 10MB for server RAM safety
    inline_limit_mb = 10
    if path.stat().st_size > inline_limit_mb * 1024 * 1024:
        st.video(str(path))
        return
    _st = path.stat()
    vb64 = _b64_file(str(path), _st.st_mtime, _st.st_size)
    pa = ""
    if poster and poster.exists() and poster.stat().st_size < 5 * 1024 * 1024:
        pm = "image/png" if poster.suffix.lower() == ".png" else "image/jpeg"
        pa = f"poster='data:{pm};base64,{base64.b64encode(poster.read_bytes()).decode()}'"
    vmeta = media(path)
    vw, vh = vmeta.get("width") or 16, vmeta.get("height") or 9
    aspect = vh / vw if vw else 9 / 16
    max_display_h = 520
    chrome_px = 24
    display_h = min(max_display_h, int(720 * aspect))
    display_h = max(display_h, 200)
    iframe_h = display_h + chrome_px
    components.html(
        f"""
        <div class='video-player-container' style='background:#fff;border:1px solid #e5edf5;border-radius:14px;
            padding:10px;box-sizing:border-box;height:{display_h + chrome_px}px;
            display:flex;align-items:center;justify-content:center;overflow:hidden;'>
            <video controls preload='metadata' style='max-width:100%;max-height:100%;width:auto;height:auto;
                background:#000;border-radius:10px;object-fit:contain;' {pa}>
                <source src='data:{mime};base64,{vb64}' type='{mime}'>
                Your browser does not support inline video playback.
            </video>
        </div>
        """,
        height=iframe_h,
    )

# ============================================================
# Preset import validation  [V5-8]
# ============================================================
# The old importer copied EVERY key from an uploaded JSON straight into st.session_state, so a
# crafted preset could overwrite internal keys such as `src` / `out` (arbitrary file paths that
# are later read, probed and served back as a download). Only whitelisted, type- and range-checked
# widget keys are accepted now.
MODE_CRF, MODE_AUTO, MODE_TARGET = "Best quality at CRF", "Auto-CRF for target VMAF", "Guaranteed target size"
CODEC_CHOICES = ["AVC (H.264)", "HEVC (H.265)", "AV1"]
X26X_PRESETS = ["veryfast", "fast", "medium", "slow"]
AV1_PRESETS = ["4", "5", "6", "7", "8"]
_BOOL = ("bool",)
PRESET_SCHEMA: Dict[str, Tuple] = {
    "wf_mode": ("choice", [MODE_CRF, MODE_AUTO, MODE_TARGET]),
    "wf_goal": ("int", 0, 100),
    "wf_profile_override": ("choice", [k for k in PROFILES if k != TARGET_PROFILE]),
    "wf_codec_target": ("choice", CODEC_CHOICES),
    "wf_codec_crf": ("choice", CODEC_CHOICES),
    "wf_crf": ("int", 14, 45),
    "wf_preset_crf": ("choice", X26X_PRESETS + AV1_PRESETS),
    "wf_preset_target": ("choice", X26X_PRESETS),
    "wf_target_mb": ("float", 1.0, 20000.0),
    "wf_target_audio_kbps": ("choice", [64, 96, 128, 160, 192]),
    "wf_safety_margin": ("int", 1, 15),
    "wf_auto_vmaf": ("int", 80, 98),
    "wf_denoise": _BOOL, "wf_deblock": _BOOL, "wf_sharpen": _BOOL, "wf_color": _BOOL,
    "wf_hdr_sdr": _BOOL, "wf_interp": _BOOL, "wf_cap_peak": _BOOL, "wf_grain": _BOOL,
    "wf_deband": _BOOL, "wf_strict_vbv": _BOOL, "wf_eight_bit": _BOOL,
    "wf_scale_to": ("choice", ["Source", "480p", "720p", "1080p", "2160p"]),
    "wf_content_tune": ("choice", ["Auto", "Film / live-action", "Animation", "Screen / UGC-graphics", "Grain-heavy"]),
    "wf_image_mode": ("choice", ["Ignore image", "Watermark / logo overlay", "Poster only in player"]),
    "wf_logo_pos": ("choice", ["Top right", "Top left", "Bottom right", "Bottom left"]),
    "wf_logo_scale": ("int", 5, 35),
    "wf_qc_gate": _BOOL, "wf_qc_override": _BOOL,
    "wf_qc_gate_spec": ("choice", list(QC_SPECS.keys())),
}


def sanitize_preset(raw: Any) -> Dict[str, Any]:
    """Keep only known keys whose value has the right type and is inside the allowed range/choices."""
    out: Dict[str, Any] = {}
    if not isinstance(raw, dict):
        return out
    for k, v in raw.items():
        spec = PRESET_SCHEMA.get(k)
        if not spec:
            continue
        kind = spec[0]
        is_num = isinstance(v, (int, float)) and not isinstance(v, bool)
        if kind == "bool" and isinstance(v, bool):
            out[k] = v
        elif kind == "choice" and isinstance(v, (str, int)) and not isinstance(v, bool) and v in spec[1]:
            out[k] = v
        elif kind == "int" and isinstance(v, int) and not isinstance(v, bool) and spec[1] <= v <= spec[2]:
            out[k] = v
        elif kind == "float" and is_num and spec[1] <= v <= spec[2]:
            out[k] = float(v)
    # The CRF preset list depends on the codec; drop a preset that doesn't fit the effective codec.
    if "wf_preset_crf" in out:
        codec = out.get("wf_codec_crf") or st.session_state.get("wf_codec_crf")
        allowed = AV1_PRESETS if codec == "AV1" else X26X_PRESETS
        if out["wf_preset_crf"] not in allowed:
            del out["wf_preset_crf"]
    return out


# ============================================================
# Session state
# ============================================================
for k in [
    "src", "out", "img", "src_meta", "last_metrics", "last_md", "last_log",
    "upload_src_id", "upload_img_id", "_last_preset_import",
    "qc_last_report", "qc_last_file",
]:
    if k not in st.session_state:
        st.session_state[k] = None

# ============================================================
# Header
# ============================================================
info = ffinfo()
av1_ready = has_encoder("libsvtav1") or has_encoder("libaom-av1")
av2_ready = has_av2_encoder()  # [V4.3] AV2 readiness — pre-standardisation stub
st.markdown(
    f"""
    <div class='hero'>
        <h1>🎬 VideoForge Studio <span style='font-size:1.1rem;font-weight:700;color:#059669'>V5.0 Enterprise</span></h1>
        <p>Professional video optimization platform — intent-based encoding, target-size control, smart enhancement, side-by-side analysis, CRF sweep with VMAF knee detection, ABR packaging, batch processing, and file-based QC.</p>
        <div style='margin-top:12px'>
            <span class='badge'>{'✅' if info['ffmpeg'] else '❌'} FFmpeg</span>
            <span class='badge'>{'✅' if has_encoder('libx264') else '⚠️'} H.264</span>
            <span class='badge'>{'✅' if has_encoder('libx265') else '⚠️'} HEVC</span>
            <span class='badge'>{'✅' if av1_ready else '⚠️'} AV1 (MP4)</span>
            <span class='badge'>{'✅' if av2_ready else '🔬'} AV2</span>
            <span class='badge'>{'✅' if has_filter('libvmaf') else '⚠️'} VMAF</span>
            <span class='badge'>{'✅' if has_filter('signalstats') else '⚠️'} Per-title analysis</span>
            <span class='badge'>{'✅' if has_muxer('dash') else '⚠️'} DASH</span>
            <span class='badge'>{'✅' if has_filter('ebur128') else '⚠️'} EBU R128 loudness</span>
            <span class='badge badge-enterprise'>🧠 10-bit + psycho-visual RC</span>
        </div>
    </div>
    """,
    unsafe_allow_html=True,
)

if not (info["ffmpeg"] and info["ffprobe"]):
    st.error("FFmpeg/ffprobe is missing. Repo must contain `packages.txt` with `ffmpeg` inside, then redeploy.")
    st.stop()

# ============================================================
# Tabs
# ============================================================
tab_work, tab_batch, tab_compare, tab_player, tab_quality, tab_sweep, tab_abr, tab_qc, tab_logs = st.tabs(
    ["🛠️ Workflow", "📦 Batch", "🆚 Compare", "▶️ Player", "📊 Quality", "📈 CRF Sweep", "📡 ABR", "✅ QC", "🪵 Logs"]
)

# ============================================================
# Workflow tab
# ============================================================
with tab_work:
    with st.expander("💾 Presets", expanded=False):
        st.caption("Save your current encoder settings to a JSON file, or load a previously saved preset.")
        pcol1, pcol2 = st.columns(2)
        with pcol1:
            preset_file = st.file_uploader("Import settings JSON", type=["json"], key="preset_import")
            if preset_file and st.session_state.get("_last_preset_import") != upload_identity(preset_file):
                try:
                    if preset_file.size > 65536:
                        raise ValueError("preset file is larger than 64 KB")
                    loaded = json.loads(preset_file.getvalue().decode("utf-8"))
                    accepted = sanitize_preset(loaded)
                    if not accepted:
                        raise ValueError("no recognised settings found in this file")
                    for k, v in accepted.items():
                        st.session_state[k] = v
                    st.session_state["_last_preset_import"] = upload_identity(preset_file)
                    _prof = st.session_state.get("wf_profile_override")
                    if _prof is not None:   # keep the imported CRF/preset instead of re-defaulting them
                        st.session_state["_crf_sig"] = (st.session_state.get("wf_codec_crf"), _prof)
                    skipped = (len(loaded) - len(accepted)) if isinstance(loaded, dict) else 0
                    toast(f"Preset loaded — {len(accepted)} setting(s) applied" + (f", {skipped} ignored" if skipped else ""))
                    st.rerun()
                except Exception as e:
                    st.error(f"Could not read preset file: {e}")
        with pcol2:
            export_dict = {k: st.session_state[k] for k in PRESET_SCHEMA if k in st.session_state}
            st.download_button(
                "⬇ Export current settings",
                json.dumps(export_dict, indent=2).encode(),
                "videoforge_preset.json",
                "application/json",
                disabled=not export_dict,
            )

    st.markdown("<div class='section-title'>Step 1 · Upload</div>", unsafe_allow_html=True)
    with st.container(border=True):
        cu1, cu2 = st.columns([1.2, 0.8], gap="large")
        with cu1:
            up = st.file_uploader("Source video", type=["mp4", "mov", "mkv", "webm", "avi", "m4v", "ts"], key="upload_src")
            if up:
                uid = upload_identity(up)
                if st.session_state.get("upload_src_id") != uid:
                    p = save_upload(up, IN_DIR)
                    st.session_state.upload_src_id = uid
                    if p:
                        st.session_state.src = str(p)
                        st.session_state.src_meta = media(p)
                        st.success(f"Loaded: {p.name}")
        with cu2:
            im = st.file_uploader("Image / logo / poster", type=["png", "jpg", "jpeg", "webp"], key="upload_img")
            if im:
                iid = upload_identity(im)
                if st.session_state.get("upload_img_id") != iid:
                    ip = save_upload(im, IN_DIR, kind="image")
                    st.session_state.upload_img_id = iid
                    st.session_state.img = str(ip) if ip else None
                if st.session_state.img and Path(st.session_state.img).exists():
                    st.image(st.session_state.img, caption="Attached image", **STRETCH)
        src_meta = st.session_state.src_meta or {}
        if src_meta:
            is_hdr = detect_hdr(src_meta)
            interp_ok, interp_msg = recommend_interpolation(src_meta)
            c1, c2, c3, c4, c5 = st.columns(5)
            with c1: render_metric("Resolution", f"{src_meta['width']}×{src_meta['height']}")
            with c2: render_metric("Codec", src_meta["vcodec"].upper())
            with c3: render_metric("FPS", f"{src_meta['fps']:.2f}")
            with c4: render_metric("Bitrate", f"{src_meta['bitrate_kbps']:.0f} kbps")
            with c5: render_metric("Size", f"{src_meta['size_mb']:.2f} MB")
            st.markdown(f"<div class='{'warn-strip' if is_hdr else 'ok-strip'}'>{'⚠️ HDR source detected' if is_hdr else '✅ SDR source detected'}</div>", unsafe_allow_html=True)
            st.markdown(f"<div class='{'warn-strip' if not interp_ok else 'info-strip'}'>🎞️ {interp_msg}</div>", unsafe_allow_html=True)

    st.markdown("<br>", unsafe_allow_html=True)
    st.markdown("<div class='section-title'>Step 2 · Optimization Goal</div>", unsafe_allow_html=True)
    with st.container(border=True):
        mode = st.radio("Output control", [MODE_CRF, MODE_AUTO, MODE_TARGET], horizontal=True, key="wf_mode",
                        help="CRF = you pick the quality level · Auto-CRF = you pick a VMAF target and the app finds the CRF · Target size = hit an exact file size.")
        is_target_mode = mode == MODE_TARGET
        is_auto_mode = mode == MODE_AUTO
        if is_target_mode:
            profile_name = TARGET_PROFILE
            profile = PROFILES[profile_name]
        else:
            goal = st.slider("Quality ◄────────► Size", 0, 100, 55, key="wf_goal")
            profile_name = map_slider_to_profile(goal)
            crf_profiles = [k for k in PROFILES.keys() if k != TARGET_PROFILE]
            profile_name = st.selectbox("Profile override", crf_profiles, index=crf_profiles.index(profile_name), key="wf_profile_override")
            profile = PROFILES[profile_name]
        st.markdown(f"<div class='info-strip'>{profile['desc']}</div>", unsafe_allow_html=True)
        if is_target_mode:
            tc1, tc2, tc3, tc4 = st.columns(4)
            with tc1: codec = st.selectbox("Codec", ["AVC (H.264)", "HEVC (H.265)", "AV1"], index=0, key="wf_codec_target")
            with tc2: target_mb = st.number_input("Target size (MB)", min_value=1.0, max_value=20000.0, value=25.0, step=1.0, key="wf_target_mb")
            with tc3: target_audio_kbps = st.selectbox("Audio bitrate", [64, 96, 128, 160, 192], index=2, key="wf_target_audio_kbps")
            with tc4: preset = st.selectbox("Preset", ["veryfast", "fast", "medium", "slow"], index=2, key="wf_preset_target")
            safety_margin_pct = st.slider("Safety margin (%)", 1, 15, 3, key="wf_safety_margin",
                                          help="Headroom for container overhead. The result is verified after encoding and automatically corrected if it lands over target, so a small margin is safe.")
            crf = None
            auto_target_vmaf = 93
            content_tune, cap_peak_bitrate = "Auto", False
        else:
            pc1, pc2, pc3 = st.columns(3)
            with pc1:
                codec = st.selectbox("Codec", ["AVC (H.264)", "HEVC (H.265)", "AV1"],
                    index=["AVC (H.264)", "HEVC (H.265)", "AV1"].index(profile["default_codec"]), key="wf_codec_crf")
            if codec == "AV1":
                default_crf, default_preset, preset_opts = profile["av1"]["crf"], profile["av1"]["preset"], ["4", "5", "6", "7", "8"]
            elif codec == "HEVC (H.265)":
                default_crf, default_preset, preset_opts = profile["hevc"]["crf"], profile["hevc"]["preset"], ["veryfast", "fast", "medium", "slow"]
            else:
                default_crf, default_preset, preset_opts = profile["h264"]["crf"], profile["h264"]["preset"], ["veryfast", "fast", "medium", "slow"]
            # [V5-11] A keyed widget ignores its `value=` after the first render, so switching codec/profile
            # left the CRF at the previous codec's default (e.g. CRF 34 carried from AV1 into H.264 = very
            # low quality). Re-apply the defaults whenever the codec or profile actually changes.
            _crf_sig = (codec, profile_name)
            if st.session_state.get("_crf_sig") != _crf_sig:
                st.session_state["wf_crf"] = int(default_crf)
                if str(default_preset) in preset_opts:
                    st.session_state["wf_preset_crf"] = str(default_preset)
                st.session_state["_crf_sig"] = _crf_sig
            with pc2: crf = st.slider("CRF override" if not is_auto_mode else "CRF (auto)", 14, 45, int(default_crf), key="wf_crf", disabled=is_auto_mode)
            with pc3:
                try: preset_idx = preset_opts.index(str(default_preset))
                except ValueError: preset_idx = 0
                preset = st.selectbox("Preset override", preset_opts, index=preset_idx, key="wf_preset_crf")
            auto_target_vmaf = 93
            if is_auto_mode:
                auto_target_vmaf = st.slider("Target VMAF", 80, 98, 93, key="wf_auto_vmaf",
                                             help="93 ≈ visually transparent for most viewers · 95+ ≈ near-lossless · 88–90 ≈ aggressive savings.")
                if not has_filter("libvmaf"):
                    st.warning("This FFmpeg build has no libvmaf — Auto-CRF will use the less accurate SSIM-based VMAF proxy.")
                st.caption("Before the full encode, the app test-encodes a short clip from the middle of the video at several CRFs and picks the highest CRF that still reaches the target.")
            tc_col1, tc_col2 = st.columns(2)
            with tc_col1: content_tune = st.selectbox("Content tuning", ["Auto", "Film / live-action", "Animation", "Screen / UGC-graphics", "Grain-heavy"], index=0, key="wf_content_tune")
            with tc_col2: cap_peak_bitrate = st.checkbox("Cap peak bitrate (streaming-safe)", value=False, key="wf_cap_peak")
            target_mb, target_audio_kbps = None, None

    st.markdown("<br>", unsafe_allow_html=True)
    st.markdown("<div class='section-title'>Step 3 · Enhancements</div>", unsafe_allow_html=True)
    with st.container(border=True):
        with st.expander("🛡️ Quality enhancement", expanded=True):
            e1, e2, e3 = st.columns(3)
            denoise = e1.checkbox("Denoise", value=False, key="wf_denoise")
            deblock = e2.checkbox("Deblock", value=False, key="wf_deblock")
            sharpen = e3.checkbox("Sharpen", value=False, key="wf_sharpen")
        with st.expander("🧠 Advanced Engine Tuning", expanded=False):
            at1, at2, at3 = st.columns(3)
            grain_removal = at1.checkbox("🎞️ Grain management", value=False, key="wf_grain")
            deband = at2.checkbox("🌈 Perceptual debanding", value=False, key="wf_deband")
            strict_vbv = at3.checkbox("📡 Strict Streaming (CDN-safe VBV)", value=False, key="wf_strict_vbv")
            eight_bit = st.checkbox("🔌 Max device compatibility (force 8-bit)", value=False, key="wf_eight_bit",
                                    help="HEVC and AV1 are encoded in 10-bit by default (better compression, less banding). Many browsers, TVs and phones cannot hardware-decode 10-bit HEVC/AV1 — tick this for universal playback.")
            if codec in ("HEVC (H.265)", "AV1") and not eight_bit:
                st.caption("ℹ️ 10-bit output: best compression, but some browsers/TVs/phones can't play it smoothly (the built-in player may show a blank video). Tick the box above for universal playback.")
        with st.expander("🎨 Color processing", expanded=False):
            c1, c2 = st.columns(2)
            color = c1.checkbox("Color boost", value=False, key="wf_color")
            is_hdr_src = detect_hdr(src_meta) if src_meta else False
            hdr_sdr = c2.checkbox("HDR → SDR", value=is_hdr_src, disabled=not is_hdr_src, key="wf_hdr_sdr")
        with st.expander("🎞️ Motion processing", expanded=False):
            interp_recommended, _ = recommend_interpolation(src_meta) if src_meta else (True, "")
            interp = st.checkbox("Frame interpolation → 60fps", value=False, disabled=not interp_recommended, key="wf_interp")
        with st.expander("📐 Resolution", expanded=False):
            scale_to = st.selectbox("Target resolution", ["Source", "480p", "720p", "1080p", "2160p"], index=0, key="wf_scale_to")
        with st.expander("🖼️ Image / logo overlay", expanded=False):
            if is_target_mode:
                st.info("Watermark overlay is disabled in Target Size mode.")
                image_mode, logo_pos, logo_scale = "Ignore image", "Top right", 14
            else:
                image_mode = st.selectbox("Attached image behavior", ["Ignore image", "Watermark / logo overlay", "Poster only in player"], index=1 if st.session_state.img else 0, key="wf_image_mode")
                lc1, lc2 = st.columns(2)
                logo_pos = lc1.selectbox("Logo position", ["Top right", "Top left", "Bottom right", "Bottom left"], key="wf_logo_pos")
                logo_scale = lc2.slider("Logo scale %", 5, 35, 14, key="wf_logo_scale")
        with st.expander("✅ Pre-encode QC gate", expanded=False):
            qgc1, qgc2 = st.columns(2)
            qc_gate_enabled = qgc1.checkbox("🛡️ Require QC pass before encoding", value=False, key="wf_qc_gate")
            qc_gate_spec = qgc2.selectbox("Gate spec", list(QC_SPECS.keys()), index=0, key="wf_qc_gate_spec", disabled=not qc_gate_enabled)
            qc_gate_override = st.checkbox("Override and encode anyway if QC fails", value=False, key="wf_qc_override", disabled=not qc_gate_enabled)

    enhancements = dict(denoise=denoise, sharpen=sharpen, deblock=deblock, color=color, hdr_sdr=hdr_sdr, interp=interp, scale_to=scale_to, grain_removal=grain_removal, deband=deband)
    if src_meta and not is_target_mode:
        risky = []
        if interp: risky.append("frame interpolation")
        if scale_to in ["1080p", "2160p"]: risky.append("upscaling")
        if sharpen: risky.append("sharpening")
        if color: risky.append("color boost")
        if risky:
            st.warning(f"Selected enhancements may increase file size. Active: {', '.join(risky)}.")

    st.markdown("<br>", unsafe_allow_html=True)
    st.markdown("<div class='section-title'>Step 4 · Preview Impact</div>", unsafe_allow_html=True)
    if src_meta:
        with st.container(border=True):
            if is_target_mode:
                v_kbps = bitrate_from_target_size(src_meta.get("duration", 0), float(target_mb), int(target_audio_kbps))
                pc1, pc2, pc3, pc4 = st.columns(4)
                with pc1: render_metric("Target Output Size", f"{target_mb:.1f} MB")
                with pc2:
                    # [FIX-5] Explicit error messaging when target size is too small
                    render_metric(
                        "Computed Video Bitrate",
                        f"{v_kbps} kbps" if v_kbps > 0 else "ERROR",
                        "Target size too small to cover audio + overhead" if v_kbps <= 0 else "",
                    )
                with pc3: render_metric("Audio Bitrate", f"{target_audio_kbps} kbps")
                with pc4: render_metric("Passes", "2")
            else:
                est = estimate_output(src_meta, codec, int(crf), enhancements)
                pc1, pc2, pc3, pc4 = st.columns(4)
                with pc1: render_metric("Est. Output Size", f"{est['est_size_mb']:.2f} MB")
                with pc2: render_metric("Est. Bitrate", f"{est['est_bitrate_kbps']} kbps")
                with pc3: render_metric("Expected Savings", f"{est['expected_savings_pct']:.1f}%")
                with pc4:
                    m = est["est_time_sec"]
                    render_metric("Est. Encode Time", f"{m // 60}m {m % 60}s")
    else:
        st.info("Upload a source video to see estimates.")

    st.markdown("<br>", unsafe_allow_html=True)
    st.markdown("<div class='section-title'>Step 5 · Encode</div>", unsafe_allow_html=True)
    with st.container(border=True):
        go = st.button("✨ Encode Now", type="primary", **STRETCH)
        if go:
            if not st.session_state.src:
                st.error("Upload a source video first.")
            else:
                src_for_encode = Path(st.session_state.src)
                proceed_with_encode = True
                if qc_gate_enabled:
                    gate_sid = uuid.uuid4().hex
                    # [FIX-7] Use st.status for live feedback during QC gate
                    with st.status("Running pre-encode QC gate…", expanded=True) as status:
                        st.write("Analyzing source file...")
                        gate_report = run_qc(src_for_encode, src_meta, qc_gate_spec, gate_sid, run_filters=True, sample_seconds=60.0)
                        status.update(label="QC gate complete!", state="complete" if gate_report["verdict"] != "FAIL" else "error", expanded=False)
                    if gate_report["verdict"] == "FAIL":
                        st.error(f"❌ Pre-encode QC gate FAILED — {gate_report['n_fail']} failing check(s).")
                        fail_df = pd.DataFrame([c for c in gate_report["checks"] if c["status"] == "fail"])
                        if not fail_df.empty:
                            st.dataframe(fail_df[["category", "check", "detail"]], **STRETCH, hide_index=True)
                        if not qc_gate_override:
                            proceed_with_encode = False
                    elif gate_report["verdict"] == "WARNING":
                        st.warning(f"⚠️ Pre-encode QC gate passed with {gate_report['n_warn']} warning(s).")
                    else:
                        st.success("✅ Pre-encode QC gate passed.")
                if proceed_with_encode:
                    sid = uuid.uuid4().hex
                    src = src_for_encode
                    logo = Path(st.session_state.img) if st.session_state.img else None
                    bar = st.progress(0.0, text="Starting FFmpeg encode…")
                    if is_target_mode:
                        opts = dict(codec=codec, preset=preset, target_mb=target_mb, audio_kbps=target_audio_kbps, safety_margin_pct=safety_margin_pct, eight_bit=eight_bit, denoise=denoise, sharpen=sharpen, deblock=deblock, color=color, hdr_sdr=hdr_sdr, interp=interp, scale_to=scale_to, grain_removal=grain_removal, deband=deband, strict_vbv=strict_vbv)
                        out_path, log, md = encode_two_pass(src, opts, src_meta, sid, cb=lambda p, t: bar.progress(float(p), text=t))
                    else:
                        opts = dict(codec=codec, crf=crf, preset=preset, profile=profile_name, eight_bit=eight_bit, denoise=denoise, sharpen=sharpen, deblock=deblock, color=color, hdr_sdr=hdr_sdr, interp=interp, scale_to=scale_to, image_mode=image_mode, logo_pos=logo_pos, logo_scale=logo_scale, content_tune=content_tune, cap_peak_bitrate=cap_peak_bitrate, grain_removal=grain_removal, deband=deband, strict_vbv=strict_vbv)
                        if is_auto_mode:
                            with st.status("Searching for the highest CRF that reaches the VMAF target…", expanded=True) as status:
                                found = auto_crf_for_vmaf(src, src_meta, codec, preset, float(auto_target_vmaf), opts, profile, log_fn=st.write)
                                crf = opts["crf"] = int(found["crf"])
                                if found.get("met_target"):
                                    status.update(label=f"Auto-CRF chose CRF {crf} (sample VMAF {found['vmaf']:.1f} ≥ {auto_target_vmaf})", state="complete", expanded=False)
                                else:
                                    status.update(label=f"Target VMAF {auto_target_vmaf} not reachable in range — using best-quality CRF {crf}", state="error", expanded=True)
                        out_path, log, md = encode_video(src, logo, opts, src_meta, sid, cb=lambda p, t: bar.progress(float(p), text=t))
                    if not out_path:
                        st.error(md.get("error", "Encoding failed"))
                        if md.get("tail"): st.code(md["tail"])
                    else:
                        st.session_state.out = str(out_path)
                        st.session_state.last_md = md
                        st.session_state.last_log = str(log)
                        if md.get("warning"): st.warning(md["warning"])
                        if is_target_mode:
                            actual_mb = md.get("actual_mb", out_path.stat().st_size / 1048576)
                            if md.get("met_target", actual_mb <= target_mb):
                                n_try = md.get("attempts", 1)
                                st.info(f"🎯 {actual_mb:.2f} MB ≤ {target_mb:.1f} MB target" + (f" — corrected automatically in {n_try} attempts." if n_try > 1 else "."))
                            else:
                                st.warning(f"⚠️ Output landed at {actual_mb:.2f} MB, still over the {target_mb:.1f} MB target after {md.get('attempts', 1)} attempts. Lower the audio bitrate or raise the target.")
                        with st.spinner("Computing quality metrics…"):
                            q = quality_metrics(src, out_path, sid, quick=True)
                        st.session_state.last_metrics = q
                        sm = src_meta
                        dm = media(out_path)
                        saved = (1 - dm["size_mb"] / sm["size_mb"]) * 100 if sm["size_mb"] else 0
                        row = {"timestamp": datetime.now().isoformat(timespec="seconds"), "source": src.name, "output": out_path.name, "mode": "Two-pass Target Size" if is_target_mode else "Standard CRF", "profile": profile_name, "codec": codec, "actual_encoder": md.get("actual_encoder", ""), "crf": crf if crf is not None else "", "preset": preset, "target_mb": target_mb if is_target_mode else "", "source_mb": round(sm["size_mb"], 3), "output_mb": round(dm["size_mb"], 3), "saved_pct": round(saved, 2), "grain_removal": grain_removal, "deband": deband, "strict_vbv": strict_vbv, "PSNR": q.get("PSNR"), "SSIM": q.get("SSIM"), "VMAF": q.get("VMAF"), "VMAF_proxy": q.get("VMAF_proxy"), "log": str(log)}
                        csvrow(row)
                        toast(f"Encode complete · {dm['size_mb']:.2f} MB")
                        st.success(f"Done · {dm['size_mb']:.2f} MB · saved {saved:.1f}% · encoder {md.get('actual_encoder', 'unknown')}")
                        st.download_button("⬇ Download Output", out_path.read_bytes(), out_path.name, md.get("mime", "application/octet-stream"))
    st.markdown("<br>", unsafe_allow_html=True)

# ============================================================
# Batch tab
# ============================================================
with tab_batch:
    st.markdown("<div class='section-title'>Batch Encoding</div>", unsafe_allow_html=True)
    with st.container(border=True):
        batch_files = st.file_uploader("Upload multiple source videos", type=["mp4", "mov", "mkv", "webm", "avi", "m4v", "ts"], accept_multiple_files=True, key="batch_upload")
        bc1, bc2, bc3 = st.columns(3)
        batch_profile = bc1.selectbox("Profile", [k for k in PROFILES if k != TARGET_PROFILE], index=1, key="batch_profile")
        batch_codec = bc2.selectbox("Codec", ["AVC (H.264)", "HEVC (H.265)", "AV1"], key="batch_codec")
        batch_preset = bc3.selectbox("Preset", ["veryfast", "fast", "medium", "slow"], index=1, key="batch_preset")
        bprof = PROFILES[batch_profile]
        _crf_lookup = {"AVC (H.264)": bprof["h264"]["crf"], "HEVC (H.265)": bprof["hevc"]["crf"], "AV1": bprof["av1"]["crf"]}
        batch_crf = st.slider("CRF", 14, 45, int(_crf_lookup[batch_codec]), key="batch_crf")
        bt1, bt2, bt3 = st.columns(3)
        batch_grain = bt1.checkbox("Grain management", value=False, key="batch_grain")
        batch_deband = bt2.checkbox("Debanding", value=False, key="batch_deband")
        batch_strict = bt3.checkbox("Strict VBV", value=False, key="batch_strict")
        batch_eight = st.checkbox("Max device compatibility (force 8-bit)", value=False, key="batch_eight")
        if st.button("🚀 Run Batch Encode", type="primary", **STRETCH):
            if not batch_files: st.error("Upload at least one file.")
            else:
                results, out_paths = [], []
                n = len(batch_files)
                master_bar = st.progress(0.0, text="Starting batch…")
                for i, bf in enumerate(batch_files):
                    sid = uuid.uuid4().hex
                    try:
                        sp = save_upload(bf, IN_DIR)
                        if not sp:
                            raise ValueError("file rejected (unsupported or corrupt container)")
                        sm = media(sp)
                        opts = dict(codec=batch_codec, crf=batch_crf, preset=batch_preset, profile=batch_profile, denoise=False, sharpen=False, deblock=False, color=False, hdr_sdr=False, interp=False, scale_to="Source", image_mode="Ignore image", logo_pos="Top right", logo_scale=14, content_tune="Auto", cap_peak_bitrate=False, grain_removal=batch_grain, deband=batch_deband, strict_vbv=batch_strict, eight_bit=batch_eight)
                        def _cb(p, t, i=i, n=n, name=bf.name):
                            master_bar.progress(min(0.999, (i + p) / n), text=f"[{i+1}/{n}] {name} · {t}")
                        out_p, log, md = encode_video(sp, None, opts, sm, sid, cb=_cb)
                        if out_p:
                            dm = media(out_p)
                            saved = (1 - dm["size_mb"] / sm["size_mb"]) * 100 if sm["size_mb"] else 0
                            results.append({"File": bf.name, "Output": out_p.name, "Size MB": round(dm["size_mb"], 2), "Saved %": round(saved, 1), "Encoder": md.get("actual_encoder", ""), "Status": "✅ Done"})
                            out_paths.append(out_p)
                        else:
                            results.append({"File": bf.name, "Output": "—", "Size MB": None, "Saved %": None, "Encoder": "", "Status": f"❌ {md.get('error', 'Failed')}"})
                    except Exception as e:
                        results.append({"File": bf.name, "Output": "—", "Size MB": None, "Saved %": None, "Encoder": "", "Status": f"❌ {e}"})
                master_bar.progress(1.0, text="Batch complete")
                if results: st.dataframe(pd.DataFrame(results), **STRETCH, hide_index=True)
                if out_paths:
                    zp = OUT_DIR / f"batch_{int(time.time())}.zip"
                    with zipfile.ZipFile(zp, "w", zipfile.ZIP_DEFLATED) as z:
                        for op in out_paths: z.write(op, op.name)
                    st.download_button("⬇ Download All Outputs (ZIP)", zp.read_bytes(), zp.name, "application/zip")

# ============================================================
# Compare tab
# ============================================================
with tab_compare:
    if not (st.session_state.src and st.session_state.out and Path(st.session_state.out).exists()):
        st.info("Run an encode first to see the comparison dashboard.")
    else:
        src = Path(st.session_state.src)
        out = Path(st.session_state.out)
        sm, dm = media(src), media(out)
        q = st.session_state.last_metrics or {}
        saved_pct = (1 - dm["size_mb"] / sm["size_mb"]) * 100 if sm["size_mb"] else 0
        br_save = (1 - dm["bitrate_kbps"] / sm["bitrate_kbps"]) * 100 if sm["bitrate_kbps"] else 0
        st.markdown("<div class='section-title'>Input vs Output</div>", unsafe_allow_html=True)
        cc1, cc2, cc3 = st.columns([1, 1, 1])
        with cc1:
            st.markdown(f"<div class='compare-input'><div style='font-weight:800;font-size:1rem;margin-bottom:10px;color:#475569'>📥 INPUT</div><div class='compare-row'><span class='compare-label'>Size</span><span class='compare-val'>{sm['size_mb']:.2f} MB</span></div><div class='compare-row'><span class='compare-label'>Codec</span><span class='compare-val'>{sm['vcodec'].upper()}</span></div><div class='compare-row'><span class='compare-label'>Bitrate</span><span class='compare-val'>{sm['bitrate_kbps']:.0f} kbps</span></div><div class='compare-row'><span class='compare-label'>Resolution</span><span class='compare-val'>{sm['width']}×{sm['height']}</span></div><div class='compare-row'><span class='compare-label'>FPS</span><span class='compare-val'>{sm['fps']:.2f}</span></div><div class='compare-row'><span class='compare-label'>Duration</span><span class='compare-val'>{sm['duration']:.1f}s</span></div></div>", unsafe_allow_html=True)
        with cc2:
            st.markdown(f"<div class='savings-card'><div class='savings-value'>{saved_pct:+.1f}%</div><div class='savings-label'>Size Reduction</div><div style='margin-top:12px;font-size:.85rem;opacity:.95'>Bitrate {br_save:+.1f}%</div><div style='margin-top:6px;font-size:.85rem;opacity:.95'>Saved {(sm['size_mb'] - dm['size_mb']):.2f} MB</div></div>", unsafe_allow_html=True)
        with cc3:
            st.markdown(f"<div class='compare-output'><div style='font-weight:800;font-size:1rem;margin-bottom:10px;color:#1e3a8a'>📤 OUTPUT</div><div class='compare-row'><span class='compare-label'>Size</span><span class='compare-val'>{dm['size_mb']:.2f} MB</span></div><div class='compare-row'><span class='compare-label'>Codec</span><span class='compare-val'>{dm['vcodec'].upper()}</span></div><div class='compare-row'><span class='compare-label'>Bitrate</span><span class='compare-val'>{dm['bitrate_kbps']:.0f} kbps</span></div><div class='compare-row'><span class='compare-label'>Resolution</span><span class='compare-val'>{dm['width']}×{dm['height']}</span></div><div class='compare-row'><span class='compare-label'>FPS</span><span class='compare-val'>{dm['fps']:.2f}</span></div><div class='compare-row'><span class='compare-label'>Duration</span><span class='compare-val'>{dm['duration']:.1f}s</span></div></div>", unsafe_allow_html=True)
        st.markdown("<div class='section-title'>Quality Dashboard</div>", unsafe_allow_html=True)
        with st.container(border=True):
            q1, q2, q3, q4 = st.columns(4)
            with q1:
                vmaf_val = q.get("VMAF", q.get("VMAF_proxy"))
                render_metric("VMAF", f"{vmaf_val:.2f}" if vmaf_val else "—", "True VMAF" if q.get("VMAF") else "Proxy from SSIM")
            with q2: render_metric("SSIM", f"{q.get('SSIM', 0):.4f}" if q.get("SSIM") else "—", "0.95+ Good · 0.98+ Excellent")
            with q3: render_metric("PSNR", f"{q.get('PSNR', 0):.2f} dB" if q.get("PSNR") else "—", "40+ dB Good")
            with q4:
                ratio = sm["size_mb"] / dm["size_mb"] if dm["size_mb"] else 0
                render_metric("Compression Ratio", f"{ratio:.2f}×", "Size reduction factor")
        st.markdown("<div class='section-title'>Side-by-Side Playback</div>", unsafe_allow_html=True)
        sbs1, sbs2 = st.columns(2)
        poster = Path(st.session_state.img) if st.session_state.img and Path(st.session_state.img).exists() else None
        with sbs1:
            st.markdown("**Original**")
            player(src, poster, "video/mp4")
        with sbs2:
            st.markdown("**Encoded**")
            player(out, poster, "video/webm" if out.suffix.lower() == ".webm" else "video/mp4")
        if st.session_state.last_md:
            st.download_button("⬇ Download Encoded Video", out.read_bytes(), out.name, st.session_state.last_md.get("mime", "application/octet-stream"))

# ============================================================
# Player tab
# ============================================================
with tab_player:
    st.markdown("<div class='section-title'>Universal Player</div>", unsafe_allow_html=True)
    p = None
    has_out = bool(st.session_state.out and Path(st.session_state.out).exists())
    use_latest = has_out and st.radio("Source", ["Latest output", "Upload a file"], horizontal=True, key="play_src_choice") == "Latest output"
    if use_latest:
        p = Path(st.session_state.out)
        st.caption(f"Loaded latest output: {p.name}")
    else:
        up_p = st.file_uploader("Upload media", type=["mp4", "webm", "mov", "mkv"], key="play_up")
        if up_p: p = save_upload_once(up_p, IN_DIR)
    if p:
        poster = Path(st.session_state.img) if st.session_state.img and Path(st.session_state.img).exists() else None
        mime = "video/webm" if p.suffix.lower() == ".webm" else "video/mp4"
        player(p, poster, mime)
    with st.expander("🎥 Experimental: WebRTC Camera Preview", expanded=False):
        if WEBRTC_AVAILABLE:
            enable = st.checkbox("Enable camera preview", value=False)
            if enable:
                try:
                    webrtc_streamer(key="webrtc-v4", rtc_configuration=RTCConfiguration({"iceServers": [{"urls": ["stun:stun.l.google.com:19302"]}]}), media_stream_constraints={"video": True, "audio": False}, async_processing=True)
                except Exception as e: st.warning(f"WebRTC failed: {e}")
        else: st.warning("streamlit-webrtc is not installed.")

# ============================================================
# Quality tab
# ============================================================
with tab_quality:
    st.markdown("<div class='section-title'>Quality Analytics</div>", unsafe_allow_html=True)
    with st.container(border=True):
        qa, qb = st.columns(2)
        rf = qa.file_uploader("Reference / source", type=["mp4", "mov", "mkv", "webm"], key="ref_up")
        df_file = qb.file_uploader("Distorted / encoded", type=["mp4", "mov", "mkv", "webm"], key="dist_up")
        full = st.checkbox("Full duration", value=False)
        st.caption("Harmonic-mean VMAF (penalises quality dips) is reported automatically when libvmaf is available.")
        if st.button("Calculate PSNR / SSIM / VMAF", **STRETCH):
            if not rf or not df_file: st.error("Upload both files.")
            else:
                sid = uuid.uuid4().hex
                rp, dp = save_upload(rf, IN_DIR), save_upload(df_file, IN_DIR)
                qm: Dict[str, Any] = {}
                if rp and dp:
                    with st.status("Computing metrics…", expanded=True) as status:
                        st.write("Running FFmpeg analysis...")
                        qm = quality_metrics(rp, dp, sid, quick=not full)
                        status.update(label="Metrics complete!", state="complete", expanded=False)
                q1, q2, q3, q4 = st.columns(4)
                with q1: render_metric("PSNR", f"{qm.get('PSNR', 0):.2f} dB" if qm.get("PSNR") else "—")
                with q2: render_metric("SSIM", f"{qm.get('SSIM', 0):.4f}" if qm.get("SSIM") else "—")
                with q3:
                    v = qm.get("VMAF", qm.get("VMAF_proxy"))
                    render_metric("VMAF", f"{v:.2f}" if v else "—", "True VMAF" if qm.get("VMAF") else "Proxy")
                with q4:
                    vh = qm.get("VMAF_harmonic")
                    render_metric("VMAF (harmonic)", f"{vh:.2f}" if vh is not None else "—", "Penalizes quality dips" if vh is not None else "")

# ============================================================
# CRF Sweep tab
# ============================================================
with tab_sweep:
    st.markdown("<div class='section-title'>Rate-Distortion Sweep</div>", unsafe_allow_html=True)
    src_path = st.session_state.src
    with st.container(border=True):
        if not src_path:
            su = st.file_uploader("Upload source for sweep", type=["mp4", "mov", "mkv", "webm"], key="sweep_up")
            if su:
                sp = save_upload_once(su, IN_DIR)
                if sp:
                    st.session_state.src = str(sp)
                    st.session_state.src_meta = media(sp)
                    src_path = str(sp)
        sw1, sw2, sw3, sw4 = st.columns(4)
        sw_codec = sw1.selectbox("Codec", ["AVC (H.264)", "HEVC (H.265)", "AV1"], key="sweep_codec_v4")
        sw_profile = sw2.selectbox("Profile", [k for k in PROFILES if k != TARGET_PROFILE], index=1, key="sweep_profile_v4")
        sw_start = sw3.number_input("CRF start", 14, 45, 22, key="sweep_start_v4")
        sw_end = sw4.number_input("CRF end", int(sw_start) + 1, 51, 38, key="sweep_end_v4")
        sw_step = st.slider("Step", 1, 10, 4, key="sweep_step_v4")
        sweep_sample = st.selectbox("Sweep sample duration", ["30", "60", "120", "Full"], index=1)
        trim_val: Optional[float] = None if sweep_sample == "Full" else float(sweep_sample)
        if st.button("🚀 Run CRF Sweep", type="primary"):
            if not src_path: st.error("Upload a source first.")
            else:
                src = Path(src_path)
                sm = media(src)
                crfs = list(range(int(sw_start), int(sw_end) + 1, int(sw_step)))
                rows = []
                prog = st.progress(0, text="Starting sweep…")
                for i, cval in enumerate(crfs):
                    sid = uuid.uuid4().hex
                    opts = dict(codec=sw_codec, crf=cval, preset="fast" if sw_codec != "AV1" else "6", profile=sw_profile, denoise=False, sharpen=False, deblock=False, color=False, hdr_sdr=False, interp=False, scale_to="Source", image_mode="Ignore image", logo_pos="Top right", logo_scale=14)
                    out_p, log, md = encode_video(src, None, opts, sm, sid, cb=lambda p, t, i=i: prog.progress(min(0.99, (i + p) / len(crfs)), text=f"CRF {cval} · {t}"), trim_seconds=trim_val)
                    if out_p:
                        qm = quality_metrics(src, out_p, sid, quick=(trim_val is not None), limit_sec=trim_val)
                        dm = media(out_p)
                        rows.append({"CRF": cval, "Size MB": round(dm["size_mb"], 2), "Bitrate kbps": round(dm["bitrate_kbps"]), "PSNR": qm.get("PSNR"), "SSIM": qm.get("SSIM"), "VMAF": qm.get("VMAF", qm.get("VMAF_proxy")), "Encoder": md.get("actual_encoder", ""), "File": out_p.name})
                prog.progress(1.0, text="Sweep complete")
                if rows:
                    df = pd.DataFrame(rows)
                    st.dataframe(df, **STRETCH)
                    chart_cols = [c for c in ["Size MB", "VMAF", "SSIM"] if c in df.columns and df[c].notna().any()]
                    if chart_cols: st.line_chart(df.set_index("CRF")[chart_cols])
                    knee_row = None
                    dknee = df.dropna(subset=["VMAF", "Size MB"]).sort_values("CRF").reset_index(drop=True)
                    if len(dknee) >= 3:
                        x = dknee["Size MB"].to_numpy(dtype=float)
                        y = dknee["VMAF"].to_numpy(dtype=float)
                        with np.errstate(divide="ignore", invalid="ignore"):
                            marginal_vmaf_per_mb = np.diff(y) / np.diff(x)
                        x_range, y_range = x.max() - x.min(), y.max() - y.min()
                        if x_range > 1e-9 and y_range > 1e-9:
                            xn, yn = (x - x.min()) / x_range, (y - y.min()) / y_range
                            x1, y1, x2, y2 = xn[0], yn[0], xn[-1], yn[-1]
                            num = np.abs((y2 - y1) * xn - (x2 - x1) * yn + x2 * y1 - y2 * x1)
                            den = np.sqrt((y2 - y1) ** 2 + (x2 - x1) ** 2) + 1e-9
                            knee_idx = int(np.argmax(num / den))
                            knee_row = dknee.iloc[knee_idx]
                    if knee_row is not None:
                        st.markdown(f"<div class='ok-strip'>🦵 <b>Mathematically optimal CRF ≈ {int(knee_row['CRF'])}</b> — {knee_row['Size MB']:.2f} MB at VMAF {knee_row['VMAF']:.1f}.</div>", unsafe_allow_html=True)
                    st.download_button("⬇ Download CSV", df.to_csv(index=False).encode(), "crf_sweep.csv", "text/csv")

# ============================================================
# ABR tab
# ============================================================
with tab_abr:
    st.markdown("<div class='section-title'>Adaptive Bitrate Ladder / HLS / DASH</div>", unsafe_allow_html=True)
    src_abr = None
    with st.container(border=True):
        has_out_abr = bool(st.session_state.out and Path(st.session_state.out).exists())
        use_latest_abr = has_out_abr and st.radio("Source", ["Latest output", "Upload a file"], horizontal=True, key="abr_src_choice") == "Latest output"
        if use_latest_abr:
            src_abr = Path(st.session_state.out)
            st.caption(f"Using latest output: {src_abr.name}")
        else:
            au = st.file_uploader("Upload for ABR", type=["mp4", "mov", "mkv", "webm"], key="abr_up")
            if au: src_abr = save_upload_once(au, IN_DIR)
        fmt1, fmt2 = st.columns(2)
        abr_format = fmt1.radio("Format", ["📡 HLS", "🎬 DASH", "🎁 Both"], horizontal=True, key="abr_format")
        abr_audio_kbps = fmt2.selectbox("Audio bitrate", [64, 96, 128, 160, 192], index=2, key="abr_audio_kbps")
        if abr_format in ("🎬 DASH", "🎁 Both") and not has_muxer("dash"):
            st.warning("This ffmpeg build has no `dash` muxer.")
        per_title = st.checkbox("🎯 Content-adaptive bitrates", value=False)
        ladder_preview = None
        if per_title and src_abr:
            method = st.radio("Method", ["⚡ Fast heuristic", "🎯 Measured (VMAF-targeted)"], horizontal=True)
            if method == "⚡ Fast heuristic":
                comp_key = f"complexity_{src_abr.name}_{src_abr.stat().st_mtime}"
                if st.button("Analyze complexity", use_container_width=False):
                    sid_a = uuid.uuid4().hex
                    sm_a = media(src_abr)
                    with st.spinner("Sampling motion and spatial complexity…"):
                        score = analyze_complexity(src_abr, sm_a.get("duration", 0), sid_a)
                    st.session_state[comp_key] = score
                score = st.session_state.get(comp_key)
                if score is not None:
                    tier = "high motion" if score > 0.66 else ("moderate motion" if score > 0.33 else "low motion")
                    st.markdown(f"<div class='info-strip'>Complexity score: {score:.2f} / 1.00 — {tier} content detected</div>", unsafe_allow_html=True)
                    ladder_preview = per_title_ladder(media(src_abr), score)
                    st.dataframe(pd.DataFrame([{"Resolution": r["Resolution"], "Bitrate kbps": r["bitrate_kbps"]} for r in ladder_preview]), **STRETCH, hide_index=True)
            else:
                mv1, mv2 = st.columns(2)
                target_vmaf = mv1.slider("Target VMAF", 80, 98, 93)
                sample_sec = mv2.slider("Sample length per probe (s)", 4, 20, 8)
                measured_key = f"measured_ladder_{src_abr.name}_{src_abr.stat().st_mtime}_{target_vmaf}_{sample_sec}"
                if st.button("Run measured per-title analysis", use_container_width=False):
                    with st.status("Probing each resolution rung…", expanded=True) as status:
                        st.write("Running short encodes per rung...")
                        st.session_state[measured_key] = per_title_ladder_measured(src_abr, media(src_abr), float(target_vmaf), float(sample_sec))
                        status.update(label="Analysis complete!", state="complete", expanded=False)
                ladder_preview = st.session_state.get(measured_key)
                if ladder_preview:
                    st.dataframe(pd.DataFrame([{"Resolution": r["Resolution"], "Bitrate kbps": r["bitrate_kbps"], "CRF used": r.get("crf_used"), "Measured VMAF": round(r["measured_vmaf"], 1) if r.get("measured_vmaf") else "—"} for r in ladder_preview]), **STRETCH, hide_index=True)
        if st.button("Generate ABR Package", type="primary"):
            if not src_abr: st.error("Upload or encode first.")
            else:
                sid = uuid.uuid4().hex
                ladder = ladder_preview if (per_title and ladder_preview) else None
                src_fps = media(src_abr).get("fps")
                zp = OUT_DIR / f"abr_package_{int(time.time())}.zip"
                any_success = False
                all_errors: List[str] = []
                zipped_files: List[str] = []
                with zipfile.ZipFile(zp, "w", zipfile.ZIP_DEFLATED) as z:
                    if abr_format in ("📡 HLS", "🎁 Both"):
                        # [FIX-7] Use st.status for live feedback during HLS packaging
                        with st.status("Building HLS ladder (this may take a few minutes)...", expanded=True) as status:
                            st.write("Running FFmpeg HLS muxer...")
                            master, log, errors = make_hls(src_abr, sid, ladder=ladder, audio_bitrate=int(abr_audio_kbps), source_fps=src_fps, format="hls")
                            if errors: all_errors += [f"[HLS] {e}" for e in errors]
                            if master.exists():
                                for pf in master.parent.glob("*"):
                                    arcname = f"hls/{pf.name}"
                                    z.write(pf, arcname)
                                    zipped_files.append(arcname)
                                any_success = True
                                status.update(label="HLS package complete!", state="complete")
                    if abr_format in ("🎬 DASH", "🎁 Both"):
                        # [FIX-7] Use st.status for live feedback during DASH packaging
                        with st.status("Building DASH package (this may take a few minutes)...", expanded=True) as status:
                            st.write("Running FFmpeg DASH muxer...")
                            mpd, log2, errors2 = make_dash(src_abr, sid + "_dash", ladder=ladder, audio_bitrate=int(abr_audio_kbps), source_fps=src_fps)
                            if errors2: all_errors += [f"[DASH] {e}" for e in errors2]
                            if mpd.exists():
                                for pf in mpd.parent.glob("*"):
                                    arcname = f"dash/{pf.name}"
                                    z.write(pf, arcname)
                                    zipped_files.append(arcname)
                                any_success = True
                                status.update(label="DASH package complete!", state="complete")
                if all_errors: st.warning("Some packaging steps had issues:\n\n" + "\n".join(f"- {e}" for e in all_errors))
                if any_success:
                    st.success("ABR package ready" + (" with per-title bitrates." if ladder else "."))
                    if abr_format in ("📡 HLS", "🎁 Both") and master.exists():
                        with st.expander("📡 HLS — master.m3u8", expanded=True): st.code(master.read_text(), language="text")
                    if abr_format in ("🎬 DASH", "🎁 Both") and mpd.exists():
                        with st.expander("🎬 DASH — manifest.mpd", expanded=True): st.code(mpd.read_text(), language="xml")
                    with st.expander("📁 Full zip contents"): st.code("\n".join(sorted(zipped_files)), language="text")
                    st.download_button("⬇ Download ABR Package", zp.read_bytes(), zp.name, "application/zip")
                else: st.error("No packaging output was produced.")

# ============================================================
# QC tab (V4.2)
# ============================================================
with tab_qc:
    st.markdown("<div class='section-title'>File-Based QC</div>", unsafe_allow_html=True)
    qc_src: Optional[Path] = None
    with st.container(border=True):
        qsrc_choice = st.radio("Source", ["Use current source", "Use latest output", "Upload new"], horizontal=True, key="qc_src_choice")
        if qsrc_choice == "Use current source" and st.session_state.src: qc_src = Path(st.session_state.src)
        elif qsrc_choice == "Use latest output" and st.session_state.out: qc_src = Path(st.session_state.out)
        elif qsrc_choice == "Upload new":
            qu = st.file_uploader("Upload file for QC", type=["mp4", "mov", "mkv", "webm", "avi", "m4v", "ts"], key="qc_upload")
            if qu: qc_src = save_upload_once(qu, IN_DIR)
        if qc_src and qc_src.exists(): st.caption(f"Target file: {qc_src.name}")
        elif qsrc_choice != "Upload new": st.info("No file available for that choice yet.")
        qc1, qc2 = st.columns(2)
        qc_spec_name = qc1.selectbox("Delivery spec", list(QC_SPECS.keys()), index=0, key="qc_spec")
        qc_scan_depth = qc2.selectbox("Scan depth", ["Quick (first 60s)", "Full file"], index=0, key="qc_scan_depth")
        qc_sample_seconds = None if qc_scan_depth == "Full file" else 60.0
        if st.button("🔎 Run QC", type="primary", **STRETCH):
            if not qc_src or not qc_src.exists(): st.error("Select or upload a file first.")
            else:
                sid = uuid.uuid4().hex
                qm = media(qc_src)
                # [FIX-7] Use st.status for live feedback during QC
                with st.status("Running container / video / audio QC probes…", expanded=True) as status:
                    st.write("Analyzing file...")
                    report = run_qc(qc_src, qm, qc_spec_name, sid, run_filters=True, sample_seconds=qc_sample_seconds)
                    status.update(label="QC complete!", state="complete", expanded=False)
                st.session_state["qc_last_report"] = report
                st.session_state["qc_last_file"] = qc_src.name
    report = st.session_state.get("qc_last_report")
    if report:
        st.markdown(f"<div class='section-title'>Result — {html.escape(str(st.session_state.get('qc_last_file', '')))}</div>", unsafe_allow_html=True)
        verdict = report["verdict"]
        if verdict == "FAIL": st.error(f"❌ FAIL — {report['n_fail']} failing check(s).")
        elif verdict == "WARNING": st.warning(f"⚠️ WARNING — {report['n_warn']} warning(s).")
        else: st.success(f"✅ PASS — all {report['n_pass']} checks passed.")
        icon_map = {"pass": "✅", "warn": "⚠️", "fail": "❌"}
        qc_df = pd.DataFrame(report["checks"])
        qc_df["Status"] = qc_df["status"].map(icon_map)
        st.dataframe(qc_df[["category", "check", "Status", "detail"]].rename(columns={"category": "Category", "check": "Check", "detail": "Detail"}), **STRETCH, hide_index=True)
        st.download_button("⬇ Download QC report (JSON)", json.dumps(report, indent=2).encode(), f"qc_report_{clean(st.session_state.get('qc_last_file', 'file'))}.json", "application/json")

# ============================================================
# Logs tab
# ============================================================
with tab_logs:
    st.markdown("<div class='section-title'>Session Logs</div>", unsafe_allow_html=True)
    csv_p = LOG_DIR / "sessions.csv"
    with st.container(border=True):
        if csv_p.exists():
            df = pd.read_csv(csv_p)
            st.dataframe(df.tail(200), **STRETCH)
            st.download_button("⬇ Download sessions CSV", csv_p.read_bytes(), "sessions.csv", "text/csv")
        else: st.info("No sessions yet.")
        logs = sorted(LOG_DIR.glob("*.log"), key=lambda x: x.stat().st_mtime, reverse=True)
        if logs:
            sel = st.selectbox("Log file", logs, format_func=lambda x: x.name)
            st.text_area("Preview (last 20 KB)", _tail_text(sel), height=320)
            st.download_button("⬇ Download selected log", sel.read_bytes(), sel.name, "text/plain")
    with st.container(border=True):
        with st.expander("🔧 Diagnostics"):
            st.write("FFmpeg:", "✅ Ready" if info["ffmpeg"] else "❌ Missing")
            st.caption(info.get("version", ""))
            st.write("FFprobe:", "✅ Ready" if info["ffprobe"] else "❌ Missing")
            st.write(f"x264 {'✅' if has_encoder('libx264') else '⚠️'} · x265 {'✅' if has_encoder('libx265') else '⚠️'} · SVT-AV1 (preferred) {'✅' if has_encoder('libsvtav1') else '⚠️'} · AOM-AV1 (fallback) {'✅' if has_encoder('libaom-av1') else '⚠️'} · libvmaf {'✅' if has_filter('libvmaf') else '⚠️'} · signalstats {'✅' if has_filter('signalstats') else '⚠️'} · nlmeans {'✅' if has_filter('nlmeans') else '⚠️'} · deband {'✅' if has_filter('deband') else '⚠️'} · ebur128 {'✅' if has_filter('ebur128') else '⚠️'} · dash muxer {'✅' if has_muxer('dash') else '⚠️'}")
            # [V4.3] AV2 readiness indicator
            if av2_ready:
                st.success("🔬 AV2 encoder detected — AV2 encoding support is active.")
            else:
                st.info("🔬 AV2 (AOMedia Video 2) — pre-standardisation as of mid-2026. No stable FFmpeg encoder available yet. This app will auto-enable AV2 encoding once `libaom-av2` or `libsvtav2` appears in your FFmpeg build.")
            st.info("For Streamlit Cloud, add a repo-root file named `packages.txt` containing exactly: `ffmpeg`.")
            st.code("Recommended requirements.txt:\nstreamlit>=1.40\npandas>=2.0\nnumpy>=1.26\n# optional (camera preview only): streamlit-webrtc>=0.47\n", language="text")
