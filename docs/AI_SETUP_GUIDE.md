# RipWeaver AI Setup & Orientation Guide

> This document is written for **local AI assistants** (Antigravity, Codex,
> Cursor, Claude Desktop, etc.) connected to RipWeaver via MCP, and for new
> users installing RipWeaver for the first time. Read this guide before guiding
> setup or taking actions.

## What RipWeaver Is

RipWeaver is a local-first web application (`http://127.0.0.1:8001`) for safe
optical-disc ripping, audio/subtitle-based episode and movie identification,
optional Family Planning review & vocal-stem audio muting, hardware-accelerated
HandBrake transcoding, and collision-refusing media-library organization for
Plex, Jellyfin, Emby, and similar media servers.

### Core Pipeline Flow

```
Optical Disc
  → Disc Dashboard (read-only MakeMKV scan + per-disc hints)
  → Rip Staging (unique ordinal MKV basenames; short clips < 60s auto-cleaned)
  → Identify (audio Whisper + subtitles / TMDb / RipWeaver Catalogue / optional Gemini)
  → Family Planning (optional — CrisperWhisper + Nyra + Qwen3-VL vision scan)
      → Family Review (manual trim/override editor, cached vocal-stem preview, Approve & Render)
  → Transcode (HandBrakeCLI using resolution-based or custom hardware/CPU profile)
  → Organize (collision-refusing move into TV / Movie library; optional retained source)
```

Separate side-workflows:
- **Media Triage (`media_triage_folder`):** Identifies loose pre-ripped files
  in place. Never delete, overwrite, or move `triage-` files out of their
  original staging folder.
- **Retained Originals (`deletion_staging_root`):** Keeps verified source rips
  temporarily after library placement so users can re-encode or create Family
  edits later.

## Hard Safety Rules for AI Assistants

1. **Loopback only:** RipWeaver control routes and MCP stay on `127.0.0.1` /
   `localhost` / `::1`. Never suggest exposing RipWeaver directly to the
   internet.
2. **Never read, print, or ask for secrets:** Never ask users to paste API keys,
   passwords, or `.env` contents into chat. Always direct them to **Settings**
   in the Web UI or hidden CLI prompts (`mkv-match credentials <name>`).
3. **Never overwrite or delete user media:** Destructive media operations are
   not exposed over MCP. Leave library conflicts for human review.
4. **Never touch `triage-` files:** Triage items must stay visible in their
   original triage location.
5. **Confirm physical & render actions:** Always ask the user explicitly before
   calling `ripweaver_eject_drive` (`confirm_eject: true`) or
   `ripweaver_start_family_render` (`confirm_render: true` with exact
   `revision_sha256`).

## First-Time Setup Checklist (Follow in Order)

### Step 1: Run `ripweaver_onboarding_check`
Call `ripweaver_onboarding_check` first (and `ripweaver_status` if needed). It
returns a redacted snapshot of:
- Configured vs missing external executables (`makemkv`, `handbrake`, `ffmpeg`,
  `ffprobe`, `tesseract`)
- Configured vs missing staging and library folders
- Boolean configured status for credentials (never secret values)
- Family analyzer & vocal-stem separator detection and install commands
- External GPU / AI server configuration flags
- `missing_required`: exact items to help the user set up next

If `server_online` is `false`, ask the user to launch RipWeaver first:
- Portable build: run `RipWeaver\RipWeaver.exe`
- Source / dev install: run `uv run mkv-match serve`

### Step 2: Install & Detect Required External Tools
In **Settings → External Tools and Defaults**, click **Detect installed tools**,
or use the guarded **Install with winget** buttons on Windows (or run
`mkv-match doctor` in a terminal to print exact OS-specific commands):
- **MakeMKV (`makemkvcon.exe` / `makemkvcon64.exe`):** Required for optical
  disc scanning and ripping.
- **FFmpeg & FFprobe (`ffmpeg`, `ffprobe`):** Required for audio extraction,
  timeline checks, Family Review previews, and vocal-stem remixing.
- **HandBrakeCLI (`HandBrakeCLI.exe`):** Required for transcoding.
- **Tesseract OCR (`tesseract`):** Optional (improves bonus-feature title OCR).

Do **not** ask users to move `RipWeaver.exe` out of its extracted folder; keep
it beside its `_internal` directory.

### Step 3: Pick Separate Staging & Library Folders
Guide the user to configure **separate** folders under **Settings → Media
Pipeline Locations**:
- `rip_output_root`: MakeMKV raw rip staging folder
- `transcode_output_root`: Encoded output staging folder
- `deletion_staging_root`: Optional retained originals / cleanup staging folder
- `jellyfin_tv_root`: Final TV Shows library root (Plex/Jellyfin/Emby)
- `jellyfin_movie_root`: Final Movies library root (Plex/Jellyfin/Emby)
- `media_triage_folder`: Optional watch folder for loose files

Never point rip staging directly at a final Plex/Jellyfin library folder.

### Step 4: Configure Provider Credentials (Safely)
Direct the user to enter keys in **Settings** (or via hidden CLI prompts):
```powershell
uv run mkv-match credentials tmdb
uv run mkv-match credentials opensubtitles-api
uv run mkv-match credentials opensubtitles-username
uv run mkv-match credentials opensubtitles-password
uv run mkv-match credentials gemini-primary
uv run mkv-match credentials gemini-paid
```
- **TMDb:** Recommended for canonical movie/TV names and metadata.
- **OpenSubtitles:** Required unless `sub_provider` is set to `local`.
- **Gemini:** Optional fallback for unresolved bonus features/ambiguities.
  Users can pick an ordered fallback chain in Settings (default Flash chain:
  `gemini-3.6-flash` → `gemini-3.5-flash` → `gemini-2.5-flash`).

### Step 5: Pick HandBrake Encoding Defaults
Help the user pick the right encoder for their hardware:
- **AMD GPU:** `vce_h265` / `vce_h264`
- **NVIDIA GPU:** `nvenc_h265` / `nvenc_h264`
- **Intel GPU:** `qsv_h265` / `qsv_h264`
- **CPU (universal fallback):** `x265` / `x264`

RipWeaver selects quality automatically by source resolution (480p / 720p /
1080p / 2160p) unless overridden on the disc card.

### Step 6: Optional — Family Planning & Vocal-Stem Audio Muting
If the user wants automated profanity/scene review:
1. **Timing runtime (CrisperWhisper 2 Small + Nyra forced alignment):**
   ```powershell
   mkv-match family-filter install-timing --confirm-install
   ```
2. **Vision model (Ollama):**
   - Local desktop default: `ollama pull qwen3-vl:4b-instruct`
   - Dedicated GPU server (recommended when VRAM allows): `qwen3-vl:8b-instruct`
3. **Scan speed mode (Global Default → Per-Disc → Per-Video / Entire-Disc):**
   - `guided_vision` *(Fastest visual)*: Uses opt-in title/year advisory hints
     (Gemini Google Search Parents Guide, DoesTheDogDie, AngelFin JSON, or
     offline pasted bullets) + optional fast Vision Scout (NudeNet / SigLIP) to
     run **1 fps** vision only on flagged/anchored windows (with a configurable
     coarse-to-fine safety net fallback).
   - `coarse_to_fine` *(100% local, no internet)*: Sweeps with a fast Vision
     Scout (if installed/configured) or a coarse Ollama pass (default 1 frame /
     12s) and zooms in at **1 fps** on flagged scenes.
   - `split_dialogue_vision` *(Recommended on dedicated GPU servers without
     Vision Scout)*: Runs Pass 1 audio warm → Pass 2 text-only dialogue → Pass 3
     single-pass changing-frame vision (~4–6× faster, zero model swapping).
   - `balanced`: 1 frame / 2s + static/dark frame dedup (~2–3× faster).
   - `fast_vision`: 1 frame / 3s + static/dark frame dedup (~3–4× faster).
   - `audio_only`: Dialogue review only, no video frames (~40 min/movie).
   - `thorough`: 1 frame / 1s, every frame (slowest).
4. **Optional Guided Vision sources & Vision Scout pre-filter:**
   - **Gemini Parents Guide lookup (title & year only):** Get a free API key at
     <https://aistudio.google.com/app/apikey> and enable inside **Settings →
     Family Planning**. No video, transcript, or local path is sent.
   - **DoesTheDogDie community triggers (title & year only):** Accept the API
     terms and grab a free key at
     <https://www.doesthedogdie.com/account/api/terms?next=%2Fprofile> (docs:
     <https://www.doesthedogdie.com/api/3.0#quick-start>) and save it in
     **Settings → Family Planning** (stored only in local `.env`). Powered by
     [DoesTheDogDie.com](https://www.doesthedogdie.com).
   - **AngelFin community filters (no API key required, CC-BY-4.0):** Enable
     automatic lookup in **Settings → Family Planning**, paste a `flt_…` ID or
     <https://angelfin.media> URL and click **Fetch from AngelFin**, or import a
     downloaded JSON inside **Family Review → Queue → Scene hints** (plugin
     home: <https://angelfin.app>). RipWeaver compares `edition.runtimeMs`
     against your MKV duration before applying timestamps.
   - **Local Vision Scout (NudeNet ONNX CPU, ~25 MB):** Click **Install Local
     Vision Scout (NudeNet CPU)** inside **Settings → Family Planning**
     (`family_vision_scout_cpu`) for a lightweight isolated CPU pre-filter.
5. **Vocal-stem muting (mutes flagged words while keeping music & SFX):**
   Install an isolated local runtime matching the user's machine:
   - Universal CPU: `mkv-match family-filter install-separator --backend cpu --confirm-install`
   - Windows AMD / Intel GPU: `mkv-match family-filter install-separator --backend directml --confirm-install`
   - NVIDIA GPU (`fp32`, no `bf16`): `mkv-match family-filter install-separator --backend cuda --confirm-install`
   - Apple Silicon: `mkv-match family-filter install-separator --backend coreml --confirm-install`
   Toggle **Use vocal-stem muting inside Family Review previews** to audition
   edits with cached stems before rendering.
6. **Optional External GPU / AI Server (trusted LAN or SSH tunnel):**
   Users can point **Settings → External GPU / AI** at loopback/tunnel or
   private-LAN servers for ASR (`/v1/audio/transcriptions` + `/v1/audio/align`),
   Ollama vision, OpenAI-compatible LLM, audio separation
   (`/v1/audio/separate-batch`, e.g. `bs-roformer-v1`,
   `mel-band-roformer-vocals`, `mdx-voc-ft`), and Vision Scout
   (`/v1/vision/scout-batch`, NudeNet + SigLIP, e.g. `:11442`). Use
   `ripweaver_check_external_ai` for non-waking health checks. Automatic local
   fallback stays enabled by default.

### Step 7: Common Troubleshooting
- **"The selected executable file does not exist":** Re-run **Detect installed
  tools** in Settings and verify the file basename (`makemkvcon.exe`,
  `HandBrakeCLI.exe`, `ffmpeg.exe`, `ffprobe.exe`).
- **Family scan feels very slow:** Check `ripweaver_family_queue` and
  `ripweaver_get_settings`. Vision is ~90% of scan time at 1 fps; switch the
  video or disc to `split_dialogue_vision`, `balanced`, `fast_vision`, or
  `audio_only`. Finished chunks are checkpointed automatically.
- **Short menu clips (< 60s):** Automatically removed after verified rips by
  `auto_delete_short_rip_seconds` (default `60`). Set `0` in Settings to retain
  all clips manually.
- **Pipeline paused / waiting scans stuck:** Inspect `ripweaver_family_queue`
  (`worker.queue_paused` and `worker.blocker`) and use
  `ripweaver_pipeline_pause_resume` or `ripweaver_family_queue_action`.
- **Changes not showing in UI:** Ask the user to restart RipWeaver and
  hard-refresh the browser (`Ctrl+Shift+R`).
- **Bug reports:** Direct users to **Support & Bug Reports** in the sidebar to
  export a redacted diagnostic ZIP.
