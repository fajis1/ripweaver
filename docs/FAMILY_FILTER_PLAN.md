# RipWeaver Family filter

Proposed movie workflow, 2026-12-25. This updates the Rescript family edit
experiment. The first release should work with an ordinary Jellyfin library.
Use an existing plugin for optional playback filtering. Keep the decisions in
RipWeaver so that changing players or restoring a scene never requires a new rip.

## Implemented status

`mkv-match family-filter` and the integrated **Family Review** Web UI
(`/family/*` loopback-only routes) plan from saved detector findings, auto-discover
and sync local scans with path-free summaries, display **`VIDEO`** vs. **`AUDIO`**
badges/filters, automatically swallow completely encompassed flags when expanding
a cut/mute, provide Before/After FFmpeg clip previews with a draggable 3-lane
timeline and on-demand ±1m Nyra tightening, and store immutable revisions with
an explicit undo history stack. No manual timestamps are required when the
detector has supplied findings. Settings and the drive card can schedule the
built-in local analyzer after a completed movie rip; its optional timing and
vision models are installed separately.

Start with [the CLI workflow](FAMILY_FILTER_CLI.md). Rendering supports:
- **RipWeaver HandBrake profiles** (auto-selected by source resolution tier):
  **1-Pass Direct FFmpeg** for progressive Blu-ray/4K using the profile's
  encoder (`hevc_amf`/`h264_amf`, `nvenc`, `qsv`, `x265`/`x264`/`svt_av1`) and
  AAC audio layout with no large temp file, and **2-Pass lossless FFV1 →
  HandBrakeCLI** auto-selected for DVDs, interlaced sources, or NLMeans grain
  cleanup (with per-render Decomb/NLMeans overrides).
- **Standalone FFmpeg fallbacks:** `Compatible H.264 + FLAC` and
  `Lossless FFV1 + FLAC` (mutes only still stream-copy video untouched).
- **Default staging-first Move to Jellyfin placement:** always renders and
  verifies inside a unique temporary staging folder outside both the source and
  library roots, then moves atomically into Jellyfin (Movie or TV Show layout),
  refusing overwrites and leaving the original MKV untouched. A `Custom Staging
  Path` toggle remains available.
- **Live render progress tracking:** `FamilyEditorView.tsx` displays `0–100%`
  progress, stage descriptions, and an elapsed timer across both 1-Pass Direct
  FFmpeg and 2-Pass HandBrakeCLI pipelines.
- **Optional External GPU / AI Server offloading:** Settings supports pointing
  episode matching (`whisper-small` / `whisper-large-v3-turbo`), Family Review
  verbatim transcription (`crisperwhisper-2-small`), and Nyra alignment
  (`nyra-align-en`) at a trusted loopback/SSH-tunnel or private LAN server with
  non-waking health checks and automatic local CPU fallback.
- **Fingerprint-keyed Family Plans:** approved edit decisions are recorded
  locally in a path-free, transcript-free SQLite ledger and can be shared
  opt-in with the RipWeaver server
  ([server contract](RIPWEAVER_FAMILY_PLAN_SERVER_CONTRACT.md)) and applied
  reversibly to open sessions or directly to a matching ripped MKV without
  rerunning AI analysis (guarded by a ±2000 ms duration check).

Unattended post-rip 2-pass visual/Bonsai orchestration and optional AngelFin or
EDL playback trials remain future steps.

## What the owner sees

1. Choose **Family filter** once for a movie or as a preset for future movie
   jobs. Enable sexual dialogue and sexual scenes. Keep the separate profanity
   list configurable. Leave violence out of scope. **Filter uncertain matches**
   is on by default. Output defaults to a separate Family MKV.
2. After an authorized acquisition, RipWeaver identifies the main feature,
   checks the selected language and dialogue track, then analyzes the movie
   under the enabled policy. There is no tagging pass or approval per finding.
3. Show analysis progress, coverage by category, number of mutes and skips,
   total time removed, and the revision currently available to watch. Distinguish
   **Analyzing**, **Incomplete**, **Ready to build**, **Building**, **Verified**
   and **Published**. A successful scan means the selected passes finished.
   Detectors can miss content.
4. Open **What was filtered?** at any time. Show uncertain decisions first,
   then other edits in original timeline order. Each row has a short reason,
   original timestamp, duration, action, and an optional private preview of
   original versus edited playback with surrounding context. No manual
   timestamps required. Offer **Restore**, **Mute instead**, **Skip**, **Adjust**
   and **Undo**. A missed event can be added from playback.
5. **Restore** includes the event in the next revision. Show what remains
   filtered if another finding overlaps it. Offer **Restore entire range** to
   lift every restriction just in that interval. Batch changes into one rebuild.
   Show **Changes pending** until publication succeeds. The existing edition
   stays available during a rebuild. Switching back uses the saved revision.

## Automatic decisions

| Evidence within an enabled category | Default decision |
| --- | --- |
| Recognized sexual language or selected profanity with reliable word boundaries | Mute the word or phrase and keep the picture. |
| Plausible but ambiguous sexual reference, conflicting classifications, or unreliable word edges | Skip the bounded exchange, flag as uncertain and offer Restore. |
| Sexual visual content, including a plausible ambiguous scene with no dialogue | Skip from the last clear preceding boundary through the first clear return to ordinary content. |
| No matching evidence after all enabled passes finish | Keep. Record coverage even when there are zero edits. |
| Missing audio, failed scan, missing time span, incompatible edition, or no trustworthy bounds | Mark incomplete, retry only the affected work and hold publication. |

Retain low-confidence candidates when there is a positive signal. Model
disagreement never silently cancels a flag. Use distinct, versioned detection
and confidence thresholds per category, calibrated on labeled examples. Do not
treat every quiet passage or low-confidence ASR token as a sexual reference.
If a detector proposes excessive cumulative cuts or an implausibly long skip,
hold that job for a policy check and display the affected span.

## Detection and timing

- Analyze the exact edition being delivered. Bind the verified original,
  duration, timeline origin, audio stream ID and language. Record both the
  container stream index and the audio-only ordinal used by the renderer.
  Exclude commentary and descriptive alternatives from automatic selection.
  Verify timing again after any remux or transcode. Reject reuse on a different
  cut or an unverified time shift.
- Feed CrisperWhisper 2 Small local 16 kHz mono audio in overlapping chunks
  below the worker's sample limit. The current implementation uses two-minute
  chunks with overlap, retains original presentation offsets and reconciles
  words at chunk boundaries. The first pass runs CrisperWhisper only. Nyra
  later tightens word bounds only in short padded clips around flagged dialogue,
  and falls back to the recognized time when a refinement conflicts with
  neighboring words. The
  standalone full-track command saves validated chunks for resume.
- Match explicit vocabulary locally against the saved timed words. For
  euphemisms and ambiguous exchanges, Pass 1 sends adjacent utterances with
  stable IDs to Qwen 8B for broad candidate triage, and Pass 2 adjudicates
  candidate spans down to word-level edits via the guarded Ternary Bonsai 2.5
  27B endpoint on CT 101 (`:11437`, OpenAI-compatible JSON schema). Results map
  back to original movie times via saved word timings. Reliable explicit terms
  can be muted; plausible ambiguous exchanges default to a reversible skip.
  Treat missing or invalid batches as incomplete. See the
  [pilot status](PROJECT_STATUS.md#2026-12-26---family-review-ui-two-stage-analysis-and-handbrakejellyfin-export)
  and [Proxmox handoff](PVE_FAMILY_ANALYZER_HANDOFF.md#current-windows-pilot).
- Run a separate visual pass across the entire movie, including silent stretches.
  The pilot validated a 2-pass coarse-to-fine Qwen 8B scan: Pass 1 screens the
  movie sparsely (e.g., 1 frame / 5 s, 320 px), and Pass 2 re-scans flagged
  regions densely (1 fps, 480 px, ±15 s padding) for tighter bounds. Track
  sampling gaps and failures. Sparse samples alone can miss brief events. No
  cloud upload or community submission by default.

## Reversible edits and RipWeaver integration

Keep a private, versioned JSON edit list on the original presentation timeline.
Store the source SHA-256, runtime, track binding, policy and model versions,
coverage, immutable findings, override history and derived output revision.
Each finding has a stable ID, half-open integer millisecond bounds, category,
reason code, detector, confidence, uncertainty and proposed action. Keep
transcripts, previews and frames in private evidence storage only. Return counts
and opaque IDs in routine polling. Restrict previews and changes to the owner.

Apply owner overrides before combining ranges. A range restore splits affected
intervals at both ends. Skip takes precedence over mute, then keep. Merge only
in the derived output, retaining the original IDs. For example, restoring a
scene with a separate word mute brings the picture back with that word muted.
**Restore entire range** brings back both. Retain restores on reanalysis of
the same source and track using source-time exceptions even if detector IDs
change. Never carry exceptions to a different edition automatically.

Use a separate resumable movie job linked to the verified item after
identification. Keep the existing four-stage pipeline contract. Persist chunk
completion and retry state privately, respect pause and stop, bound CPU/GPU
work, and leave unrelated titles free to continue. Key each build by source,
track, policy, decisions and output profile. A late worker cannot publish a
superseded revision. Keep the verified original available for restores.

Separate analysis, rendering and library placement. A preset selects decisions.
Execution requires authority for the exact source, track, analysis tools,
output profile, destination and placement policy. An existing rip approval
covers acquisition only. Allow unattended work within an explicitly authorized
job. Revalidate the edit digest and source before each output operation. Use
new staging paths, verify space, refuse collisions and preserve partials. Require
separate publication authority for library changes. Never move triage sources.

## Jellyfin outputs

### Default — separate Family MKV

Reuse the behavior of the local `family_edit.py` prototype. Translate effective
mutes to `mute` and skips to `cut` on the original timeline. Its scanner writes
`review` rows that rendering ignores, so passing the raw scan straight through
would lose the automatic decisions. Handle an empty edit list explicitly.
Keep the source immutable. Copy video when only muting, encode video when
removing scenes, and include only the edited dialogue track. Omit original
subtitles, alternate tracks and stale chapters. Check external subtitle and
audio discovery in the target library. Later, permit filtered, retimed captions.

Verify decoded output, duration against the union of cuts, A/V sync at joins,
muted samples on all channels and stream inventory. Publish a verified revision
to a separate Family library with access restricted to the intended editions.
Keep old builds outside the visible library when possible. Stop for a placement
decision if an existing edition would need replacement. Restore requires a new
build from the original, but no new rip, transcription or visual scan.

### Optional — AngelFin playback filter

Try [AngelFin](https://github.com/chiappone/angelfin-plugin) on a compatible
server and player. Its README specifies Jellyfin 12.4 and describes primary
validation with Moonfin. Client position reports and remote mute/seek commands
can miss short intervals. Begin in report-only mode. Verify the actual installed
release, effective per-user category rules, padding and client behavior.

Generate a local movie JSON document following the
[AngelFin contract](https://github.com/chiappone/angelfin-plugin/blob/main/docs/ARCHITECTURE-v2.md).
Export work IDs, edition runtime, truthful coverage, stable filter ID and a new
revision. Map each effective interval to `startMs`, `endMs`, `recommendedAction`
(`mute` or `skip`), category, severity and provenance. Use `sexNudity` for
sexual dialogue and scenes, `language` for profanity. Preserve automatic edits
as unreviewed. Confirm both actions survive user preferences. Validate against
the installed loader and verify the expected edition and revision are active.
If using its documented local JCF import instead, confirmed JSON takes priority.
Restores regenerate the filter for the next session. Avoid double filtering a
rendered edition. If short mutes leak, use the rendered edition.

### Optional — EDL scene skips

The [EDL importer](https://github.com/VTRunner/EdlToMediaSegments) expects
`Movie.edl` next to `Movie.mkv`. Write one line per merged skip in decimal
seconds, for example `120.250 125.750 3`. Type 3 means Commercial. Type 1 means
Preview here and cannot mute a word. Pair skips with a pre-muted audio track
on the uncut timeline. Match the [plugin build](https://github.com/VTRunner/EdlToMediaSegments/blob/main/manifest.json)
to the server, run a media segment scan and configure Commercial auto-skip on
each player. This setting also affects real commercial segments. Confirm that
restoring the last skip clears stale segments after refresh. Jellyfin leaves
[segment behavior](https://jellyfin.org/docs/general/server/metadata/media-segments/)
to clients. Keep this option experimental.

## Implementation order and acceptance

1. Build the saved-data decision engine and review UI first. Use synthetic
   timelines for ambiguous dialogue, overlaps, empty results, restore, undo,
   duplicate jobs, stale builds and changed editions.
2. Integrate local transcription, alignment and visual analysis. Measure missed
   events, excess skipped time, word leakage and lost adjacent speech against
   known examples. Include chunk seams, background music and silent visuals.
3. Exercise a separately authorized feature in private staging. Compare original
   and Family playback at boundaries near the beginning, middle and end. Restore
   one ambiguous scene and one word. Confirm unrelated edits survive a rebuild
   and the original hash stays identical.
4. Validate on each actual player using direct play, transcoding, seeks into
   skips, resume, audio/subtitle changes and casting where used. Check library
   access. Try AngelFin on the same intervals and confirm revision refresh.
   Treat a leaked target, wrong edition or stale filter as a failed trial for
   that playback route. Record server and client versions before enabling it.
