# Family filter CLI

RipWeaver can build a separate Family MKV from a saved analysis of one original
movie MKV. This first implementation starts at the saved findings. It works
independently of disc acquisition and produces a staging file.

## Scan after a rip

In Settings, choose **Set up Family analyzer**. You can use the existing ReScript
timing tools if detected or install a separate runtime. Then enable **Scan ripped
movies for Family edits by default**. Automatic processing must be active.
The drive card's **Scan this disc for Family edits** setting applies
to the current rip job and exact disc. It can change while ripping. The Family
worker waits for a completed rip and a confirmed main feature. TV and bonus
titles continue through the usual pipeline.

### Install the optional local tools

1. Use a detected ReScript timing environment, or install [uv](https://docs.astral.sh/uv/getting-started/installation/)
   and run the timing installation command shown in Settings. On a source
   checkout the command is `uv run --no-sync mkv-match family-filter install-timing --confirm-install`.
   It creates a separate Python 3.12 environment, installs CrisperWhisper 2.1.0
   and Nyra Forced Aligner 0.2.5, and caches the models. Run once. An existing
   environment is never overwritten. The [CrisperWhisper weights](https://huggingface.co/nyralabs/CrisperWhisper2.0_small)
   and [Nyra weights](https://huggingface.co/nyralabs/nyra_forced_aligner_en)
   are optional downloads with their own noncommercial research terms.
2. [Install and start Ollama](https://ollama.com/download), then run
   `ollama pull qwen3-vl:4b-instruct`. The scan uses the installed vision model
   over the local loopback interface. Gemini settings are independent.
3. Reopen the setup panel, select the detected runtime, choose **Check Family
   setup**, then save Settings.

The built-in analyzer uses CrisperWhisper for English verbatim transcription,
Nyra to refine the timings of flagged dialogue only, and local Qwen vision for sampled scene detection
and contextual dialogue classification. It scans overlapping audio in
two-minute chunks and visual windows throughout the movie, including silent
stretches. Vision sampling is once per second and can miss brief content.
Check the resulting edit list on a short pilot before relying on it. Failed,
missing or malformed windows prevent the scan from declaring completion.

### Custom analyzers

The advanced custom executable field overrides the built-in analyzer.
RipWeaver starts the executable with these arguments.

```text
--source <verified-original.mkv> --evidence-out <new-private-json>
--source-sha256 <sha256> --duration-ms <milliseconds> --audio-stream-index <index>
```

The executable reads the specified movie, keeps it intact, and writes the
saved analysis contract below. Both analyzer routes check the edition,
duration, track, coverage and edit limits before saving a
private `family-revision.json` in the application data directory under
`orchestration/family-scans/<job-id>/<media-id>/<attempt-id>/`. The original
remains available for later restores. Use the CLI to review and separately
authorize rendering for that revision.

**Update AI models** in Settings lists compatible models from Google's
catalog using the saved Gemini credential. Choose the preferred model and
save Settings. The refresh sends only a catalog request with credentials, and
the Family analyzer uses its own local configuration.

## Prepare and review an edit list

### Collect the complete dialogue track separately

After approving one exact MKV for local audio analysis, make its sanitized
FFprobe report with `probe-mkv`. Run `collect-transcripts --sampling-mode
family-full` with that report, one media ID, the configured
`--family-timing-python`, and `--confirm-read`. Supply a new private
`--report-out` and a separate `--metrics-out`. Use
`--family-crisper-snapshot` if you reuse a ReScript model folder, or
`--preferred-audio-stream` if you have reviewed an English dialogue track.

This mode runs CrisperWhisper alone over overlapping chunks of the
complete track. The report uses original movie offsets and records which
words have aligned boundaries. Timing is offline. Keep the word timeline
and its sibling `.chunks` directory out of Git. A retry with the same source,
probe, track, timing runtime and report path reuses validated chunks if both
final output paths are still unused. Check for an active collector before
starting a retry. The final source hash binds the completed reports.

Run `mkv-match family-filter find-dialogue words.json terms.json --out
dialogue-candidates.json` to locate matches from the saved word and policy
formats below. It writes timed candidates without quoting the transcript.
These are vocabulary matches, with broader context and visual review still
pending. The report does not authorize or qualify a complete Family render.
For the active Transformers pilot and its authorization scope, see the
[project status](PROJECT_STATUS.md#2026-12-25---transformers-2007-family-pilot-handoff).

### Tighten flagged dialogue with Nyra

After the transcript has been analyzed, run Nyra only on the flagged spans.
Chunks saved by an earlier run may already contain Nyra timings and stay valid.

```powershell
uv run mkv-match family-filter refine-timing words.json dialogue-candidates.json original.mkv --words-out words-refined.json --evidence-out dialogue-refined.json --family-timing-python <python.exe> --confirm-read
```

The command verifies the exact MKV hash, extracts padded clips (default
`--padding-seconds 60`, one minute before and after) around each dialogue or
profanity finding, and merges overlaps before splitting evenly. Nyra then tightens the
words inside those clips. Unaligned vocabulary matches stay uncertain with a
wide skip. Aligned ones become tight mutes. Contextual findings keep their
uncertainty and only get tighter bounds. Scene findings are unchanged. Output
paths must be new, and only counts are printed.

The analysis contract uses the SHA-256 and millisecond duration of the exact
original and the FFprobe container index of the dialogue track. An illustrative
report for the saved findings looks like this.

```json
{
  "mode": "family-filter-evidence",
  "schema_version": 1,
  "source_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "duration_ms": 7200000,
  "audio_stream_index": 1,
  "completed_categories": ["sexual_dialogue", "sexual_scene"],
  "findings": [
    {
      "finding_id": "dialogue-1",
      "start_ms": 60000,
      "end_ms": 60400,
      "category": "sexual_dialogue",
      "uncertain": false
    },
    {
      "finding_id": "scene-1",
      "start_ms": 102000,
      "end_ms": 105000,
      "category": "sexual_scene",
      "uncertain": true
    }
  ]
}
```

List a category as completed only when its intended analysis finished. The
renderer requires dialogue and scene coverage even if a scan found zero edits.
If `--include-profanity` is set, it also requires profanity coverage. Mutes
are used for reliable dialogue findings, and skips for scenes and uncertain
findings. Excessive cuts hold rendering for review.

```powershell
uv run mkv-match family-filter plan analysis.json --out family-v1.json
uv run mkv-match family-filter review family-v1.json
uv run mkv-match family-filter revise family-v1.json --decision restore --finding-id scene-1 --out family-v2.json
uv run mkv-match family-filter review family-v2.json
```

The review shows uncertain findings first, followed by their effective edit
intervals. Use `--start-ms` and `--end-ms` with `--decision restore` and no
finding ID to restore every edit within a range. You can also apply new bounds
to a finding with `--decision mute` or `--decision skip`. To undo an edit, use
the earlier revision. Each new output requires a fresh destination name.

For optional phrase matching pass both `--words words.json` and
`--word-policy terms.json` to `plan`. The word JSON uses mode
`family-filter-words`, schema version 1 and the same three binding fields.
Its `words` list takes the ReScript `text`, `start`, `end` and optional
`nyraTiming` fields. Keep the times in seconds and on the original movie
timeline. Drop other ReScript fields from the normalized words. Example rules
use this format.

```json
{
  "mode": "family-filter-word-policy",
  "schema_version": 1,
  "rules": [{"phrase": "example phrase", "category": "sexual_dialogue"}]
}
```

Matches with usable Nyra timings are padded slightly and muted. Matches with
unrefined word boundaries get a wider skip and show up as uncertain. Phrase
matching augments saved analysis. It does not establish contextual or visual
coverage. Keep the word JSON private because it contains dialogue.

## Render a staged copy

Use the digest shown by `review`, the exact source MKV, explicit FFmpeg and
FFprobe executable paths and a new file in a separate, existing staging
directory. Running this command explicitly authorizes the read and staged write.

```powershell
uv run mkv-match family-filter render family-v2.json original.mkv "staging/Movie - Family.mkv" --revision-sha256 <review-digest> --ffmpeg <ffmpeg-exe> --ffprobe <ffprobe-exe> --confirm-render
```

The renderer copies video for mute-only editions. It defaults to lossless FFV1
video when removing scenes. FFV1 preserves the retained decoded pixels and may
need much more space or need transcoding during playback. For a smaller, more
compatible file with video compression loss, explicitly choose
`--cut-profile compatible`. Scene cuts currently require supported progressive
SDR video, and filtered output requires a zero-start timeline. Check the
intended source against these limits before a feature-length trial.

An output includes the selected audio track and one video stream. Edited
audio uses FLAC. Original alternate tracks, subtitles and chapters are omitted.
The command checks the output streams and duration and runs a full decode before
promotion. Check the targeted speech and scene boundaries on the intended player
before library placement. Use a separate Family library to control who has
access to the original edition.

## Family Review Web UI

Open **Family Review** in the RipWeaver sidebar to inspect and refine saved
scans without typing file paths. All `/family/*` routes require loopback
same-origin access, and discovery/render-option responses omit absolute paths.

- **Automatic scan discovery:** Click **Open Scans…** (or pick a card on the
  empty screen). RipWeaver discovers saved word timelines, dialogue/visual
  evidence files, tier metadata, and linked MKVs automatically while skipping
  test/scratch folders. Use **Sync Latest Scans** when new analysis arrives to
  merge new categories and upgraded Nyra timings while keeping existing
  `Keep` / `Mute` / `Skip` decisions; **Open Fresh Copy** starts a clean v1
  session; **Advanced: Manual paths…** preserves manual entry for custom fixes.
- **Timeline review & editing:** Zoom/pan the 3-lane timeline (time ruler,
  clickable word chips, audio waveform), drag cyan trim/move handles, and
  compare **Original (Before)** vs. **Edited (After)** playback. Filter and
  spot edits quickly with **`VIDEO`** / **`AUDIO`** badges, filter pills, and
  top-edge timeline markers. Inline **`Keep` / `Mute` / `Skip`** buttons update
  individual rows; **Tighten ±1m (Nyra)** refines a selected window on demand.
- **Automatic swallowing & Undo:** Expanding a selection and applying **Skip**
  absorbs completely encompassed `skip`, `mute`, and kept flags into one edit;
  **Mute** absorbs encompassed `mute` and kept flags while preserving `skip`
  flags. Disabled categories and partial overlaps are untouched. Every edit
  writes an immutable revision with an explicit undo history stack.
- **Approve & Render:** Auto-selects your RipWeaver HandBrake profile by source
  resolution tier (supporting AMD `hevc_amf`/`h264_amf`, NVIDIA `nvenc`, Intel
  `qsv`, and CPU `x265`/`x264`/`svt_av1`). Choose **1-Pass Direct** for
  progressive Blu-ray/4K (no large temp file) or **2-Pass via HandBrakeCLI**
  (auto-selected for DVDs, interlaced sources, or when NLMeans denoising is
  enabled, with optional Decomb and NLMeans overrides). Standalone H.264 and
  FFV1 options remain available. **Move to Jellyfin** is the default
  destination (Movie and TV Show layouts): RipWeaver renders and verifies in a
  temporary staging folder first, moves atomically into Jellyfin, refuses
  overwrites, leaves the original MKV untouched, and keeps **Custom Staging
  Path** available.
