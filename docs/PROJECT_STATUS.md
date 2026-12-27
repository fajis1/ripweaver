# Project Status

## 2026-12-27 - Render progress tracking, external GPU AI offloading, and server Family Plans

- **Live Family MKV render percentage tracker:** Added streaming SHA-256
  progress, FFmpeg `-progress pipe:1`, and HandBrakeCLI JSON progress callbacks
  (`family_render.py`, `handbrake.py`, `family_review_store.py`), plus a
  persistent progress bar, live elapsed timer, and `Dismiss` control in
  `FamilyEditorView.tsx`. The Transformers (2007) Family 1080p render finished
  (`3.66 GB`), moved atomically into Jellyfin, and kept the original staged
  MKV untouched.
- **Optional External GPU / AI Server offloading with local fallback:** Added a
  pure-stdlib client (`external_ai.py`), `RemoteASRProvider` (`asr.py`,
  `engine.py`), remote CrisperWhisper and Nyra alignment hooks
  (`family_local_analysis.py`, `family_review_store.py`, `routers/family.py`),
  and a Settings UI panel with non-waking `Test Connection`
  (`/system/external-ai/check`). Live-verified over private VPN/LAN against
  CT 101 (`:11438` ASR & forced alignment, `:11435` guarded Ollama, `:11437`
  guarded Bonsai 2.5 27B) using synthetic speech audio plus closed-port
  automatic local fallback verification.
- **Fingerprint-keyed Family Plan tracking, opt-in server sharing & apply:**
  Added `family_plan_catalogue.py` (strict path-free, transcript-free Pydantic
  schemas, staging disc-binding extraction, ±2000 ms duration guard, durable
  `FamilyPlanStore` SQLite outbox), backwards-compatible
  `RipWeaverCatalogueClient` and `CatalogueContributionWorker` support,
  `/family/plans/*` routes (`local`, `record-plan`, `server`, `apply-plan`,
  `apply-to-source`), Settings opt-in toggle, Family Review `Server Plans…`
  panel, and server contract documentation
  (`docs/RIPWEAVER_FAMILY_PLAN_SERVER_CONTRACT.md`).
- **Matching server implementation (`ripweaver-catalogue`, branch
  `codex/family-plans`):** Added Alembic migration `0005`
  (`family_plan_quarantine` with `pending`/`rejected` check constraint and
  `family_plans`), strict bounded JSON ingest
  (`POST /v1/family-plans/submissions`), authenticated lookup
  (`GET /v1/family-plans/by-fingerprint/{disc_fingerprint}`),
  backwards-compatible `GET /v1/schema` capability flags, admin quarantine
  routes, and the server-side operator moderation CLI (`family_plan_cli.py`).
  Verified with 35 passing pytest tests, clean Ruff check/format, offline
  PostgreSQL SQL, and online SQLite migration round-trip (`0004` ↔ `0005`).

## 2026-12-26 - Family Review UI, two-stage analysis, and HandBrake/Jellyfin export

- **Timing reliability and two-stage alignment:** Fixed the chunk-68
  `crisperwhisper` `continuation` `max_target_positions` decoder overflow with
  an automatic `chunked_lcs` fallback in `family_timing_worker.py`. Added
  path-free and dialogue-free `.stage` / `.error.json` sidecar diagnostics,
  lazy CrisperWhisper/Nyra loading, absolute child worker paths, and targeted
  ±1-minute Nyra refinement (`mkv-match family-filter refine-timing --padding-seconds 60`).
- **Completed `transformers-2007-pilot` analysis milestones (counts only):**
  - Full-movie CrisperWhisper transcription: 72/72 chunks, 13,133 words.
  - Pass 1 Qwen 8B dialogue triage (`qwen3-vl:8b-instruct`): 72/72 chunks,
    21 candidate spans.
  - Pass 2 Ternary Bonsai 2.5 27B word-level adjudication (guarded CT 101
    OpenAI-compatible `:11437` endpoint): 21/21 spans, 22 surviving word-level
    edits.
  - Targeted ±1-minute Nyra refinement: 22/22 clips, 4,781 aligned words.
  - 2-pass coarse-to-fine Qwen 8B visual scene scan: 287/287 coarse windows,
    3 regions, 23/23 dense windows, 5 `sexual_scene` spans (`uncertain: true`).
- **Integrated Family Review UI and loopback-only `/family/*` API**
  (`family_review_store.py`, `routers/family.py`, `FamilyEditorView.tsx`,
  `FamilyTimeline.tsx`; `RipPipelineView.tsx` untouched; MIT attribution for
  ReScript in `THIRD_PARTY_NOTICES.md`):
  - ReScript-inspired 3-lane timeline (time ruler, word chips, audio waveform,
    draggable trim/move handles, live playhead synced with cached FFmpeg
    Original vs. Edited clip previews), inline `Keep` / `Mute` / `Skip`
    buttons, on-demand ±1m Nyra tightening, and immutable revision files with
    an explicit undo history stack (preventing undo from revisiting discarded
    branches).
  - Prominent **`VIDEO`** vs. **`AUDIO`** badges, dedicated `Video` / `Audio`
    filter pills, and compact top-edge timeline modality markers.
  - Automatic swallowing of completely encompassed flags (`skip` swallows
    encompassed `skip`, `mute`, and kept flags; `mute` swallows encompassed
    `mute` and kept flags while preserving `skip` flags; disabled categories
    and partial overlaps remain untouched; `Undo` restores all swallowed rows).
  - Automatic local scan discovery (`GET /family/discover`,
    `POST /family/sessions/open-discovered`) returning path-free summaries,
    one-click `Sync Latest Scans` banner preserving user edits, and
    collapsible `Advanced: Manual paths…`.
- **RipWeaver HandBrake profile rendering and default Jellyfin placement:**
  - `GET /family/sessions/{id}/render-options` and
    `render_family_with_profile` support RipWeaver's saved HandBrake profiles
    (AMD `hevc_amf`/`h264_amf`, NVIDIA `nvenc`, Intel `qsv`, CPU
    `x265`/`x264`/`svt_av1`) with automatic **1-Pass Direct FFmpeg** for
    progressive Blu-ray/4K and **2-Pass lossless FFV1 → HandBrakeCLI** for
    DVDs/interlaced/NLMeans, plus per-render Decomb and NLMeans overrides.
  - **Move to Jellyfin** is the default destination (Movie and TV Show
    layouts). Renders always write and verify inside a unique temporary staging
    folder first before moving atomically, refuse overwrites, preserve verified
    staged outputs if placement fails, leave original MKVs untouched, and retain
    a `Custom Staging Path` toggle.
- **Verification:** Ruff lint and format checks pass across changed Python
  modules; 16 focused Family review/filter tests pass; frontend ESLint and
  production build pass. Live Transformers (2007) Family 1080p render completed
  and moved into Jellyfin (see `2026-12-27` above). Latest WIP safety
  checkpoints are on `origin/wip/main`.

## 2026-12-25 - Transformers (2007) Family pilot handoff

The approved main feature is already ripped and verified in private staging.
The active test uses the source checkout and the existing ReScript timing
environment. The approved full-movie run reads the default English 5.1 track
(FFprobe stream index 1) and runs CrisperWhisper 2 Small and Nyra on Windows.

- At 16:42 Pacific, the collector was running with 5 of 72 chunks saved.
  The final transcript, metrics and phrase candidates were still pending.
- The local run ID is `transformers-2007-pilot`. In its ignored
  `.mkv-preflight` pilot output, `dialogue-v1` contains the saved probe and
  the `words.private.chunks/` checkpoints. Successful timing writes
  `words.private.json` and `words.metrics.json`. The same command session
  then runs `find-dialogue` with the pilot term list and saves
  `dialogue-candidates.json`.
- Check the running collector and those artifacts before resuming. If the
  collector stopped before it wrote final reports, reuse the exact approved
  source, probe, track, runtime and report path to resume the bound chunks.
  Preserve the original and any existing reports. If timing finished and only
  phrase matching failed, run `find-dialogue` against the saved word file and
  a fresh candidate output path. Follow the [CLI guide](FAMILY_FILTER_CLI.md).
- Verify the timed candidate for the owner-recalled dialogue before any
  edit decision. Share counts, original-timeline ranges and alignment status.
  Keep dialogue, frame samples, raw model replies and machine paths private.

The proposed contextual pass uses `qwen3-vl:8b-instruct` over the existing
private Windows-to-Proxmox tunnel. A synthetic text test succeeded with
explicit policy and stable utterance IDs. A less specific prompt missed the
positive fixture, so keep exact phrase matching as an independent pass. The
five-frame real vision pilot completed with 4B and 8B, with no verified
positive frame in that sample. The built-in combined scan still uses 4B.
No real dialogue was sent to either model. Text-only review is a proposed
separate pass awaiting owner approval. See the
[Proxmox handoff](PVE_FAMILY_ANALYZER_HANDOFF.md#current-windows-pilot).

The vocabulary report does not establish contextual dialogue or visual
coverage. A whole-movie visual pass, a rendered Family MKV and Jellyfin
placement are separate steps with their own authorization. The latest timing
and resume fixes passed 1,268 tests and are in checkpoint `4da61d2e547c`
on `origin/wip/main`.

## 2026-12-25 - Local full-movie dialogue timing

`collect-transcripts --sampling-mode family-full` reads one explicitly
approved English audio track, runs the offline CrisperWhisper and Nyra
runtime, and saves a private original-timeline word list. The separate
`family-filter find-dialogue` command converts saved word and phrase
matches into timed candidates without requesting visual inference or
claiming a completed Family edit plan. Focused validation passed 15 tests,
including the full-track command's explicit read confirmation. The full
suite passed 1,266 tests.

The first approved Windows run exposed a PyTorch startup failure in the
scrubbed subprocess environment. The worker now uses a fixed nonpersonal
cache label, and the final source hash runs after timing so an early model
failure does not first read the entire MKV. Ten focused tests passed after
this fix. Private timing reports and audio remain outside Git.

Full-track timing now keeps a private checkpoint for each validated audio
chunk. A retry can reuse completed chunks when the source, track, and timing
setup match. The timing worker exits on stdin closure and uses a working
directory outside the disposable audio directory so Windows can remove the
temporary files. Nyra refinements now use the retained neighboring word
times to prevent rejected alignments from leaving the result out of order.

## 2026-12-25 - Family vision window compatibility

The P100 accepted a six-frame synthetic request over the private Windows
tunnel. It rejected the prior 12-frame window because its roughly 13,050
prompt tokens exceeded the configured 8,192-token context. The analyzer now
uses six-second windows at the same one-frame-per-second sampling rate.
The 8B comparison model returned the expected red-square classification.
The 4B model returned valid JSON with the finding under dialogue. The default
model stayed in place for the real-frame comparison.
All 15 focused Family tests passed.

The approved five-frame visual pilot later completed over the private
tunnel. Both models returned valid keep decisions on all five frames,
with no refusals or schema errors. The pilot did not contain a verified
positive, so it establishes transport and response validity only.
Windows request times were 4.1–13.7 seconds for 8B and 37.6–51.5 seconds
for 4B. Ollama reported full GPU residency for 8B and partial residency
for 4B immediately after the pilot. The default model was kept. This pilot
ended after the five frames.

## 2026-12-25 - Family analyzer setup and local scan

The built-in Family analyzer uses CrisperWhisper 2 Small, the Nyra English
aligner, and a locally installed Qwen vision model in Ollama. Settings can
discover the existing ReScript timing runtime and check readiness. There is
also an optional installer command for a separate timing environment and an
Ollama download link in the Windows installer. No model weights are bundled.
See the [Family setup steps](FAMILY_FILTER_CLI.md#install-the-optional-local-tools).
The frontend build, NSIS compile with a synthetic payload, and all 1,263 tests
passed. The existing timing runtime recognized and aligned all seven words in
a generated speech fixture. Vision handoff was exercised with simulated model
responses. No feature-length movie or live vision model was used in validation.

## 2026-12-25 - Family scan controls and Gemini catalog refresh

The drive card supports a durable per-job, per-disc Family scan preference that
can change during ripping. A completed rip hands the verified original to the
configured local analyzer after a confirmed movie identification. The worker
saves a validated revision for the existing renderer. A compatible analyzer is
required. RipWeaver does not yet bundle the feature-length analysis models or
automatically publish render outputs. Settings can refresh the Gemini catalog
and keeps the selected model until the owner saves a new one.
The production frontend build, changed component lint, and 1,259 tests passed
with synthetic handoff and model-catalog data. No live analyzer or Gemini
request was used for validation.

## 2026-12-25 - Family filter CLI and renderer

`mkv-match family-filter` now plans and revises edits from saved analysis.
Optional saved ReScript timings support automatic phrase matches. The confirmed
one-file renderer copies video for mutes and supports lossless FFV1 scene cuts
for progressive SDR sources. Automatic feature-length analysis, rip handoff,
dashboard review, and Jellyfin playback validation remain pending.
See the [Family filter CLI](FAMILY_FILTER_CLI.md) for the supported workflow.
Validation passed all 1,254 tests with coverage disabled. Generated clips
verified stream copy, identical retained frames, stereo mute boundaries and
collision refusal.

## 2026-12-25 - Family filtering proposal

The [Family filter plan](FAMILY_FILTER_PLAN.md) describes automatic dialogue
mutes, conservative scene skips and reversible owner decisions. Start with
saved timelines and restore behavior, then validate a separate Family MKV.
AngelFin and EDL exports are optional playback trials. This is a design proposal.

## 2026-09-15 - Live routing validation blocked by launcher mismatch

- The active launcher's adjacent source is a different checkout without the
  persisted-routing preparation integration. Do not treat its live runs as
  validation of this workspace or assume restarting it loads these changes.
- Added path-free reason-code/code-location diagnostics for automatic failures;
  30 focused tests and changed-module lint passed. Preparation-only live retries
  still returned 409; the exact conflict remains unclassified. No rip executed.
- Next: explicitly switch to the intended checkout with execution held, verify
  loaded code, then retry preparation only. See `DISC_ROUTING_PLAN.md` for reset
  scope and the detailed handoff. No launcher/settings changes were made.

## 2026-09-15 - Optical preparation and recovery regression repair

- Restored normal preparation when staged outputs are absent, incomplete, or
  fail read-only verification. Auto-admission returns no result so the guarded
  preparation/recovery plan can continue; it no longer emits path-bearing
  diagnostic exceptions for those expected conditions.
- Short titles again require the existing inventory-size completion threshold.
  Runtime below two minutes is not evidence that a partial MKV is complete.
  Inventory-predicted tiny outputs retain their existing size-aware exception;
  failed-batch recovery keeps the ordinary content-size cohort checks.
- Narrowed whole-disc recovery retains original MakeMKV ordinals and never
  switches to compact ordinals because doing so finds more files. Existing
  selected-cutoff batch behavior remains intact. Synthetic regression tests
  cover an absent later ordinal and similarly sized wrong-title candidates.
- Checkpoints now exclude the ad-hoc `test_output.txt` log, preserving it locally
  without publishing test diagnostics.
- Validation: all 1,176 tests pass with coverage disabled, including the new
  partial-size and ordinal regressions, existing fresh-disc preparation, drive
  ownership/refresh tests, and TV/movie identification tests. Focused Ruff checks
  pass for the size/recovery modules and regression tests. Existing unrelated
  uncommitted formatting/lint findings remain outside this repair.

### Movie routing investigation (saved state only)

A saved movie-disc incident has two distinct identification stops. An earlier
extras-hinted attempt retained the main feature and two extras at
`gemini_evidence_required`. A later attempt admitted additional titles with no
content hint or season, then entered TV all-season analysis and stopped with
`all_season_analysis_failed`. The application log records only
`PipelineQueueError`, so the exact underlying provider/catalogue error is not
recoverable from that diagnostic alone.

The source explains the routing risk: `IdentifyStageAdapter` treats a missing
hint as TV-first, and automatic TV context accepts a release name without a
season. The descriptive movie/extras fallback occurs after TV catalogue
resolution, so an early catalogue failure cannot reach it. The extras worker
branch records the Gemini evidence choice without executing the analysis.
The existing uncommitted movie-classifier worker is also incomplete: its
movie/mixed source review codes are not accepted by `choose_review_path`.

The three optical/recovery repairs do not alter TV identification policy,
movie-routing policy, automatic provider authority, or the live queue. Follow-up
movie work should resolve unknown content before TV dispatch, retain per-title
movie/extra distinctions, and allow bounded evidence-based alternate routes
without weakening TV confidence, range, or whole-disc coherence checks. Test
the durable review transitions and worker handoff together before enabling
automatic classification. No disc/media reads or provider requests were used
for this diagnosis, and no held live item was retried or changed.

> [!CAUTION]
> **FRONTEND CODE LOSS ALERT (2026-08-23)**
> Approximately 1,200 lines of uncommitted frontend changes (implementing the "Existing rip recovery" UI) in `mkv_episode_matcher/frontend/src/components/RipPipelineView.tsx` were accidentally wiped out via a `git checkout` command.
>
> **Any agent attempting to work on the UI or RipPipelineView.tsx MUST first read `FRONTEND_RECOVERY_GUIDE.md`** at the root of the project to understand the state of the code, where the surviving logic is located (in the compiled Vite output), and where the exact recovered source lines are stored. Do not attempt to rebuild the file blindly without reading the guide.
>
> *Note: A full snapshot of all uncommitted files as of 2026-08-23 has been safely saved to the local branch `emergency-backup-20260823`. If you accidentally destroy the working tree, you can recover from that branch.*


## 2026-08-29 - Portable RipWeaver release foundation

The PyInstaller product and output directory are now branded `RipWeaver`.
Release CI produces `RipWeaver-Windows-x64.zip` and
`RipWeaver-Linux-x64.tar.gz`, places installation and license material at the
archive root, and smoke-tests the extracted application before artifact upload.
Windows validation extracts into a path containing spaces and non-ASCII
characters.

Until the `RipPipelineView.tsx` recovery is complete, release CI packages the
reviewed compiled frontend already tracked in the repository instead of
rebuilding from incomplete source. It refuses to package a bundle missing the
existing-rip recovery marker. The locally built Windows archive likewise uses
that reviewed bundle.

The frozen executable's hidden `--portable-smoke-test` boundary starts a
minimal loopback-only FastAPI application, verifies its path-free health result
and every compiled frontend asset referenced by `index.html`, then shuts down
cleanly. It does not register production routes or run the normal backend
startup lifecycle, so it cannot reconcile work, enumerate or terminate MakeMKV
processes, discover optical drives, access media, or start provider work.

Normal double-click, `serve`, and `gui` startup now bind to `127.0.0.1` by
default. Explicit host overrides remain available to developers, while the
documented portable application remains local-only. A manual build workflow
creates tested artifacts only; a `v*` tag is required to create a public GitHub
release.

This completes the portable-archive foundation of Phase 10. A per-user Windows
installer, Start Menu entry, optional desktop shortcut, code signing,
repeated-launch reuse, clean upgrade, and uninstall validation remain future
gates. No installer or release was published during implementation, and no
physical disc or media tool was accessed.


## 2026-08-25 - Inventory-aware whole-disc batch validation

Whole-disc validation now distinguishes an inventory-predicted tiny
menu/control title from a truncated episode. A nonzero MKV below 1 MB is valid
only when the bound saved inventory also predicted a positive size below 1 MB
and the output reached at least half that estimate. The normal 1 MB and
50-percent guards remain unchanged for episode-sized titles.

Failed-batch recovery applies the same rule without allowing a tiny file's
container-overhead ratio to distort the episode cohort. A valid or absent
inventory-predicted tiny ordinal can no longer hide later exact-ordinal episode
outputs. The tiny ordinal remains missing when absent and cannot satisfy episode
scope; classifier-derived relevant titles remain the acquisition-completion
authority.


## 2026-08-25 - Alternate-release subtitle failover

Disc-level episode identification now has a universal, bounded second subtitle
pass for confidently resolved TV series. The initial pass continues to use its
preferred edition and canonical/TMDb references. Only when usable Whisper
dialogue leaves titles unresolved after every normal season in scope has been
tested may the provider request previously untested release variants.

- Recognized edition context now includes Superfan, extended/uncut, unrated,
  supercut, and director's-cut labels. Peacock/PCOK/PlayWeb metadata remains a
  compatible altered-cut signal.
- Failover uses at most six edition-alias searches, downloads at most two new
  release variants per episode, and runs only once per season in one analysis.
- Cached references are excluded from the alternate result, so the retry is a
  genuinely different transcript set rather than a repeat of the first pass.
- Neighboring normal seasons are exhausted before any altered-cut fallback can
  run. Outside-season diagnostic review does not invoke the fallback.
- Initial and alternate scores are combined per episode before acceptance.
  The existing confidence floor, two qualifying independent windows, margin,
  runtime, one-to-one assignment, residual-elimination, and whole-disc
  coherence rules are unchanged.
- Identification audit records label the retry as
  `alternate-release-failover`; logs retain path-free query/result counts.

Synthetic tests cover edition inference, bounded alias generation, exclusion
of already tested cached releases, successful matching from a new release, and
the requirement that a normal neighboring-season match runs first. No live
provider, disc, media, Whisper, Gemini, transcode, organization, or ejection
operation was used for validation.


## 2026-08-24 - Substantial unresolved titles remain recovery obligations

TV recovery no longer treats every title outside the dominant episode-runtime
cluster as non-content. A title classified as `review` with at least a
15-minute runtime and a positive inventory size remains part of a separate,
exact-fingerprint `disc_recovery_scopes` record. Short extras, menus, and
navigation titles remain outside that recovery scope.

- `disc_matching_scopes` continues to contain only the titles selected for
  disc-aware episode matching.
- `disc_recovery_scopes` contains episode candidates plus substantial
  unresolved content that must be staged, organized, present in the library,
  or explicitly skipped before acquisition can be called complete.
- A completed orchestration preview is no longer accepted as proof that every
  title listed in that preview is safe. Completion reuse now requires concrete
  staged, organized, or library evidence.
- Existing installations without a saved recovery scope show the failed-disc
  plan as stale until the user performs the existing confirmed read-only
  recovery refresh. This prevents an older three-title matching scope from
  silently hiding substantial unresolved titles.

Synthetic coverage models a TV disc with three clustered episodes plus two
large review titles. Matching retains the three episodes while recovery
requires all five.


## 2026-08-23 - Automatic Staged MKV Admission, Safe Basename Extension, and UI Job Priority

### Safe MKV Basename Validation with Parentheses and Special Characters

MakeMKV names batch output files directly from the disc volume label, which
frequently includes parentheses, spaces, apostrophes, and commas (e.g.
`The Office- Superfan Episodes  Season Eight (Disc 1)_t01.mkv`).
- Updated `validate_job` in `disc/ripper.py` to allow standard filesystem
  characters: `[A-Za-z0-9._ ()',-]{1,240}` while strictly preserving directory
  traversal protections (`/`, `\`, `..`).
- Eliminates 409 rejection of valid staged files during batch recovery and
  auto-admission.

### Complete Metadata Binding During Auto-Admission

When `_auto_admit_staged_disc_if_complete` validates staged files on disk:
- `identity_overrides` directly assigns `(disc_fingerprint, job.title_index)`
  for every admitted job, ensuring `{media_id}.verified-rip.json` contracts and
  `pipeline_items` carry exact title indices and disc fingerprints.
- Downstream endpoints (`/rip/pipeline/items`) and the frontend correctly
  recognize all admitted titles as safely present (`safelyPresentTitleIndexes`),
  preventing false "0 of N titles safely present" recovery warnings.

### Frontend Drive-to-Job Matching and Stale Attempt Retirement

- Updated `latestJobForDrive` in `RipPipelineView.tsx` so that when a drive is
  bound to a `completed` job, it returns that completed job immediately.
- Added `awaiting_review` and `failed` to the `superseded` filter: when all
  titles from an older failed/review attempt are satisfied by a completed job,
  the older attempt is treated as superseded and hidden.
- Rebuilt the frontend production assets bundle (`npm run build`).

## 2026-08-22 - Graceful 0-byte batch handling and classifier-scoped rip completion

### Whole-disc 0-byte MakeMKV menu tracks treated as graceful skips

During single-open whole-disc ripping (`mkv disc:N all --minlength=0`), MakeMKV
frequently writes 0-byte files for menu or navigation tracks with no stream
content. Previously, `verify_single_open_batch_outputs` raised a `RipError` for
any file under 1,000,000 bytes, causing successful multi-episode whole-disc rips
to be marked as failed simply because 0-byte menu placeholders were present.

The batch pipeline initially handled these as follows:
- `verify_single_open_batch_outputs` treated exactly 0-byte outputs as graceful
  MakeMKV skips with `output_bytes=0`. Non-zero outputs between 1 and 999,999
  bytes remained strict errors at this stage; the inventory-aware 2026-08-25
  change above later narrowed that rule without weakening episode validation.
- `run_single_open_batch` skips file movement/distribution for 0-byte items and
  records a `RipResult` with `output_count=0` and `output_bytes=0`. Real content
  episodes are finalized into the flat season staging folder normally.

### Recovery scope and completion check use classifier-derived matching scope

- `_failed_rip_title_indexes` in `backend/routers/rip.py` now filters out titles
  with `estimated_bytes <= 0`. When a whole-disc batch fails or is inspected for
  recovery, 0-byte menu tracks are excluded from the recovery title candidate set
  rather than appearing in the Web UI as "relevant missing titles" needing rerip.
- `prepare_drive_pipeline`'s `completed_history_covers_prepared` check now
  queries `pipeline_store.disc_matching_scope(disc_fingerprint)` and treats
  non-episode/non-content titles outside the classifier scope as satisfied. This
  prevents inventory-only menu suffixes from creating false 409 conflict loops
  when a completed disc is re-observed or reconciled.

### Automatic discovery and auto-admission of complete staged MKVs

When a disc is inserted or observed by RipWeaver:
- `prepare_drive_pipeline` automatically checks the staging root for existing,
  valid MKVs matching all required content titles for the disc.
- If all required content titles are already present in staging, RipWeaver runs
  read-only FFprobe inspection on each candidate, admits and enqueues the
  verified items directly into the `pipeline_store` identification queue, marks
  the orchestration job `completed`, and triggers the automatic drive eject flow.
- No unnecessary MakeMKV physical disc re-ripping is performed, and no manual
  button clicks in the Web UI are required.

## 2026-08-20 - failed-disc recovery retains reviewed relevant scope

### Relevant completion and complete result visibility

Failed-disc recovery now keeps three sets deliberately separate:

- The refreshed recovery plan is the authoritative **relevant acquisition
  set**. When every title in that set is staged, organized, already present in
  the library, or explicitly skipped, the physical rip is complete. Old
  zero-minimum inventory-only suffixes do not make that rip incomplete.
- Downstream identification and organization state remains visible but does
  not turn a safely acquired title back into missing rip work. The dashboard
  may therefore report `rip complete · identification needs attention`; this
  means MakeMKV has no more relevant work, not that all processing is finished.
- The complete fingerprint result history supplies the **disc results view**.
  A narrowed recovery plan must never hide previously ripped titles. The drive
  card shows one latest result per title, including its current name and
  identify/transcode/organize state, and opens that list automatically for a
  completed or failed-recovery disc.
- A missing index is not itself a recommendation to rip. When the saved
  recovery plan predates the latest failure, the dashboard labels its remaining
  indexes as unverified candidates, explicitly recommends that they not be
  ripped yet, and offers only the read-only refresh. After refresh, each
  remaining selected title is shown individually as `RIP`, with its estimated
  size and the explicit reason that the current classifier still considers it
  relevant and no safe copy exists. Force-ignored titles are separately labeled
  `do not rip` unless the user intentionally restores one for another test.
- A downstream-skipped title must not be rendered as `Not identified ·
  completed`. That wording falsely implies matching still needs to run. Disc
  results now render the durable disposition directly, for example `Excluded
  from episode matching · not an episode · intentionally skipped`. A real
  `episode_match_review` instead states that matching did run and, when the
  safe audit provides it, shows the best candidate, score, automatic threshold,
  and qualifying-window count. The action is review/retry identification, not
  reripping.

This distinction is generic for every exact disc fingerprint. Recovery scope
controls what may be reripped; it does not redefine which safe files belong to
the disc or erase their visible matching outcomes.

### Whole-disc acquisition is not the episode-matching scope

The single-open whole-disc strategy intentionally acquires every MakeMKV title,
but that complete physical inventory must never become the participant or
readiness set for disc-aware episode identification. Verified-rip handoff now
subtracts `downstream_skip_title_indexes` before writing
`disc_expected_title_indexes` into identification contracts. Menus, extras,
combined/non-episode representations, and other automatically skipped titles
remain preserved on disk but cannot block the disc coordinator, establish a
same-disc anchor, consume an episode candidate, or influence residual/range
reasoning.

For contracts written before this split, the downstream worker also subtracts
the exact fingerprint's durable `skip` dispositions from the readiness set.
Actual episode-relevant titles still must settle before disc-wide analysis, so
this compatibility rule does not weaken the wait for a real unfinished episode
rip. Synthetic tests cover both new contract creation and legacy readiness.

Read-only drive preparation now also persists a path-free, exact-fingerprint
`disc_matching_scopes` record containing the classifier-derived relevant title
indexes *before* fresh acquisition expands to every MakeMKV title. This is the
authoritative scope for coordinator readiness and episode-range title counts.
It lets a newly refreshed legacy failed disc replace broad historical contract
expectations without force-ignoring every omitted inventory title. Forgetting a
disc removes this scope with its other matching history.
The effective scope also unions every concrete title already admitted for that
fingerprint, then subtracts explicit non-episode dispositions. This prevents a
later metadata-only heuristic from dropping an already matched episode or a
held episode candidate while still excluding preserved menus and extras.

The review UI must not infer that exhaustive matching is active merely because
automatic processing is enabled. Only the durable
`all_season_analysis_running` state may hide manual controls behind an
intermediate-progress notice. A settled `episode_match_review` always exposes
playback, reviewed naming, explicit all-season analysis, alternate content
classification, retry, and hold/removal controls; this is especially important
when the automatic coordinator is waiting for unresolved relevant rip scope.

- Fresh discs still authorize the complete zero-minimum inventory for one
  single-open MakeMKV `all` operation. When the exact disc already has an
  executed per-title failure, preparation now intersects the current
  classifier-selected relevant titles with the durable title scope of those
  failed jobs. A newer whole-disc review can no longer expand legacy recovery
  work to tiny or previously non-relevant inventory entries.
- A stale whole-disc awaiting-review job is not rebound over the newly narrowed
  failed-disc plan. The dashboard also prefers that current recovery plan over
  an older review merely containing more titles. Existing verified staging and
  Jellyfin outcomes continue to remove completed titles, leaving only the exact
  relevant unfinished title or titles for authorization.
- Synthetic regression coverage proves that a fresh three-title acquisition
  remains whole-disc while a later one-title per-title failure prepares only
  that exact title. No MakeMKV executable, optical drive, or media was accessed
  during validation.

### Why this boundary exists

The single-open physical default and failed-disc recovery solve different
problems and must not share one title-selection rule:

- A genuinely fresh disc deliberately selects every title reported by the
  zero-minimum inventory. That complete set is what permits one stable
  `mkv disc:N all --minlength=0` child instead of repeatedly opening and closing
  MakeMKV against the same drive.
- A known failed per-title disc already has a reviewed recovery scope. Replacing
  that scope with a new complete inventory can manufacture "missing" work from
  tiny menu/control entries that were never relevant files. It can also force a
  per-title fallback when saved exclusions make the new complete set impossible
  to express as one exact cutoff.
- Recovery therefore uses the exact fingerprint's durable failed per-title
  scopes, intersects them with the current title classifier's relevant set, and
  lets exact staged/Jellyfin evidence remove work already completed. One actual
  relevant failure should consequently produce a one-title recovery plan.

### Stale-plan incident and repair

Two Office Superfan legacy recovery discs exposed the migration bug. Older
per-title failures were followed by complete zero-minimum review plans. The
dashboard selected the review containing the most inventory titles, displayed
three tiny/unverified suffix indexes as missing, and allowed the stale set to be
submitted to the per-title executor. The first extremely small MakeMKV output
failed the one-MKV/minimum-size verifier, so the same-drive sequential worker
correctly stopped before later indexes. This was not evidence that all displayed
indexes were real episodes or that the physical disc had three relevant read
failures.

The repair has two halves:

1. Backend preparation detects an exact-fingerprint executed per-title failure,
   preserves the union of its durable reviewed title scopes, intersects that
   with current relevant classification, and refuses to rebind a stale
   whole-disc awaiting-review plan over the narrowed result. Fresh discs still
   retain the complete single-open behavior.
2. The dashboard prefers the current prepared failed-disc plan. It filters old
   failed-job unfinished indexes through that authoritative expected set and no
   longer reports excluded stale suffixes as either rerip work or unavailable
   current-inventory titles. If the available plan predates the latest failure,
   the action is `Refresh failed-disc recovery`, not `Rerip N missing titles`.

`Refresh failed-disc recovery` performs only a confirmed read-only MakeMKV
inventory. The button displays an active refreshing state, reports that the
drive is being read, disables duplicate clicks, surfaces preparation failure,
and replaces the saved review on success. It never authorizes or starts a rip.
The user must separately review and authorize the exact refreshed missing set.

### Safe diagnosis checklist

When a failed-disc card still appears to offer every inventory suffix:

1. Compare creation times of the latest exact-fingerprint `awaiting_review` and
   `failed` jobs. A review older than the latest failure is stale.
2. Inspect only path-redacted preview fields: state, title indexes, drive
   strategy, selection mode, and event categories. Do not inspect media content
   or expose private bindings merely to diagnose the selection scope.
3. Confirm whether a new review was created after the refresh. A successful
   refresh may take time because it runs a real read-only inventory; absence of
   a newer job means the request did not complete.
4. Treat the newly prepared relevant title set as authoritative. Do not union it
   with older complete-inventory or failed-job suffixes in the UI.
5. Keep the same-drive process claim and stop-on-failure behavior intact. The
   correction belongs in planning and stale-plan selection, not in weakening
   MakeMKV process isolation or automatically continuing after arbitrary output
   verification failures.

Focused validation for this repair includes drive-preparation regression tests,
rip API/runtime tests, Ruff, frontend ESLint, TypeScript compilation, and the
production frontend build. Validation used synthetic inventories and durable
path-redacted state only; it did not access an optical disc or modify media.

## 2026-08-19 - single-open physical default and hard per-drive process claims

- RipWeaver's production executor again uses direct physical MakeMKV ripping;
  whole-disc image acquisition remains a separately authorized recovery option,
  not a prerequisite for the normal workflow.
- Fresh Web UI preparation authorizes every title in the zero-minimum inventory
  except an explicit saved future-rip skip. A normal multi-title disc therefore
  binds to one `mkv disc:N all --minlength=0` process, matching MakeMKV's
  stable per-drive GUI behavior. Unwanted-title classification happens after
  verification, and RipWeaver does not automatically delete those files.
- Reviewed exclusions and inventories that cannot be represented by one exact
  cutoff retain the per-title recovery strategy. Titles remain sequential on
  that drive; a failed single-open operation is never silently retried per
  title in the same run, and every partial is preserved for review.
- The exclusive MakeMKV process boundary now derives a physical scope before
  creating a child. It atomically refuses a second child on the same drive,
  permits children on different ordinal drives, and treats `info disc:9999` as
  an all-drive barrier that cannot overlap any per-drive child. Unscoped
  physical `dev:` commands fail closed.
- Hardware claims survive orchestration exceptions and are released only after
  the child has a proven exit status. Windows Job Object kill-on-close remains
  the crash boundary. Explicit per-drive info and rip commands now add
  `--noscan`, preventing MakeMKV's normal preliminary media scan from touching
  the other loaded drives.
- Synthetic tests cover scope parsing, different-drive concurrency,
  same-drive rejection, all-drive exclusion, exit-proven claim release,
  targeted `--noscan` construction, single-open execution, and the guarded
  production adapter. The complete synthetic suite passes all 1,025 tests;
  focused Ruff lint/format and diff checks also pass. No MakeMKV executable,
  optical drive, or media file was accessed while implementing or validating
  these changes.

## 2026-08-18 - visible locked drives and slow Windows identity recovery

- The Disc Dashboard now renders every drive slot returned by discovery. A
  detected but untrusted, ignored, or identity-unavailable device remains
  visible as a locked card instead of collapsing the dashboard into a misleading
  "No trusted optical drives" empty state.
- Locked cards expose no rip or preparation controls. They explain whether the
  device needs approval, was ignored, or is waiting for Windows identity
  confirmation; backend trust checks remain authoritative.
- The bounded `Win32_CDROMDrive` identity query now allows 30 seconds instead of
  15. A five-drive Windows query on the affected system completed in about 20
  seconds without invoking MakeMKV or reading disc media, confirming that the
  old cutoff—not missing drives—caused all current identities to be unavailable.
- Focused drive-mapping tests, frontend lint, the TypeScript production build,
  and focused Ruff checks passed.
- Windows tray ejection now retains a bounded diagnostic from both attempted
  mechanisms: the storage-control access/stage and Win32 error number, plus the
  MCI open/door stage and MCI error number. The public error contains no drive
  letter, device path, hardware identity, process detail, or media label.
- A failed automatic eject keeps that exact safe diagnostic on the completed
  drive card instead of replacing it with a generic refusal. Synthetic adapter
  and API tests cover diagnostic propagation; no physical tray was operated.

## 2026-08-17 - exclusive MakeMKV startup cleanup and child containment

- RipWeaver now acquires a Windows named single-instance mutex before any
  startup drive discovery. A second backend instance fails closed instead of
  terminating MakeMKV work owned by the first instance.
- Startup enumerates every `makemkvcon.exe` and `makemkvcon64.exe` process,
  terminates each survivor, and requires two empty verification snapshots
  before reconciliation or optical-drive discovery begins. Failure to enumerate,
  terminate, wait for, or verify the process set aborts backend startup.
- The startup scope is intentionally exclusive and includes manually launched
  MakeMKV CLI processes. It does not target the MakeMKV GUI executable. Logs
  retain only cleared-process counts and redacted error types, never PIDs,
  command lines, executable paths, environments, or drive details.
- Read-only MakeMKV info calls, per-title rips, and single-open batch rips now
  share a process-wide Windows Job Object configured with kill-on-close. If a
  child cannot be assigned, RipWeaver settles it immediately and refuses the
  operation plus every later launch until restart. Standalone RipWeaver CLI
  operations acquire the same machine-wide mutex lazily, so they cannot start
  beside an active backend. Closing or crashing the RipWeaver process therefore
  asks Windows to terminate every contained MakeMKV child rather than leaving
  an orphan to continue seeking on a drive.
- Synthetic process snapshots, terminators, leases, and child handles cover the
  kill switch, two-pass verification, mutex ordering, idempotent startup,
  Job Object assignment, and fail-closed child settlement. No real process was
  terminated, and no MakeMKV executable, optical drive, or media file was
  accessed while implementing or testing this boundary.
- Automatic media-change discovery failures no longer retry after only the
  normal debounce. They back off for 5 seconds, 15 seconds, 60 seconds, and then
  300 seconds between later attempts while remaining armed for recovery. This
  prevents a fast persistent failure from becoming a tight CLI launch loop.
- Focused process-control, discovery, ripper, batch, and runtime coverage passed
  67 tests; the complete synthetic suite passed 955 tests. Focused Ruff,
  formatting, and diff checks passed.

## 2026-08-16 - independent parallel ripping and streaming queue handoff

- Physical ripping and downstream processing now have an explicit producer /
  consumer boundary. MakeMKV continues to run one independent worker per
  physical drive, with titles sequential only within that drive.
- A verified per-title MKV is offered immediately to a dedicated handoff worker;
  contract creation and pipeline SQLite admission never run on a MakeMKV drive
  thread. The single-open batch strategy publishes titles only after its exact
  isolated output set passes verification.
- A later title failure on one drive now retains every earlier verified title
  from that same drive, while other drive workers continue unaffected.
- Pipeline admission is retried once. A persistent queue/contract failure no
  longer relabels a successful physical rip as a MakeMKV failure: the rip job
  completes with a path-free `attention_required` handoff status, the staged
  MKV remains preserved, and the dashboard directs recovery through the
  existing missing-item workflow.
- A newly verified rerip whose normal media ID belongs to an older retained
  artifact receives a deterministic `-recovery-<digest>` queue lineage. Neither
  the older queue record nor either staged MKV is overwritten.
- The drive card reports how many completed MKVs have already entered the
  processing queue while other titles and drives continue ripping.
- Focused concurrency, adapter, dispatcher, store, and API composition coverage
  passed (`45 passed`); the full suite passed (`943 passed`). Focused Ruff and
  format checks, frontend ESLint, TypeScript, and the production build passed.
  Verification is synthetic only; no MakeMKV, HandBrake, disc, or media command
  was invoked for this change.

## 2026-08-05 - live pipeline settings during automatic ripping

- Disc content hints and HandBrake profile choices now persist per orchestration
  job through the path-free control database.
- The dashboard sends changes for an active job, and the verified-rip handoff
  applies the latest values before identification and transcode authorization.
  The already-authorized MakeMKV rip remains unchanged.
- Settings changes are refused after downstream work has started. Focused
  orchestration/API tests, Ruff, and the packaged frontend build pass.
- Failed rip responses now show verified and not-verified MakeMKV title indexes
  per drive, while preserving the existing path-redacted error behavior.

## 2026-08-05 - automatic title filtering before ripping

- Fresh web-prepared pipelines now bind the saved title plan before execution:
  automatic selection keeps the dominant episode runtime cluster and
  conservative bonus candidates above a relative size floor, while an explicit
  TV hint keeps episodes only.
- Short navigation clips, aggregate/play-all titles, and unresolved small
  items are no longer included merely because MakeMKV reports a nonempty file.
- Existing immutable rip jobs are unchanged; the filter applies when a disc is
  freshly prepared or safely retried after review.

## 2026-08-05 - unmatched directory matching

- The Library Scan review now retains the existing regular matcher and adds an
  unmatched TV action for a reviewed MKV selection.
- The unmatched action requires a canonical series name and explicit media-read
  and episode-catalogue confirmations, FFprobe-verifies every selected MKV,
  stores source paths only in private contracts, and admits the files to the
  durable pipeline as an all-season review batch.
- The existing all-season analyzer is reused after admission; files remain
  preserved and no rename, move, delete, transcode, or library organization is
  authorized by this action.

## 2026-08-01 — automatic sequence recovery and queue safety UX

- Automatic TV batches that ordinary identification cannot place now enter the
  serialized disc-sequence matcher without requiring a second UI click. The
  idle downstream worker also recovers already-held multi-title batches after
  restart.
- Active MakeMKV orchestration jobs are now shown above the downstream queue;
  the UI explains that a title appears downstream only after its rip verifies.
- Existing MakeMKV `PRGV` samples now flow into path-redacted orchestration
  events. The parser recognizes MakeMKV's progress reset between internal/title
  operations. Drive cards and the queue show the current percentage plus actual
  staged-MKV write throughput sampled every two seconds; this performs no extra
  disc read and exposes no staging path.
- Existing-rip discovery prefers one exact current ordinal/fingerprint/title
  basename over older ordinal copies, while multiple copies of the exact same
  basename remain an explicit ambiguity.
- Queued identified rips now offer both a non-destructive queue removal and a
  separately confirmed permanent staged-rip deletion. Deletion validates the
  immutable contract, exact size, MKV extension, and containment within the
  configured rip-staging root; it never changes Jellyfin.
- A non-running rip plan can be cancelled and its disc ejected from the review
  screen. Active MakeMKV execution is refused. Failed-attempt cleanup now blocks
  only the exact active rip job, not unrelated drives.
- Focused backend tests passed (39 tests), the API composition regression passed,
  focused Ruff checks passed, and frontend lint, TypeScript, and production build
  passed. No media operation was performed by these implementation tests.

## 2026-08-01: duplicate staged-rip recovery and disc-history isolation

- Existing-rip discovery now returns every collision-safe retained candidate when
  two or more attempts exist for the same fingerprint/title. The public response
  uses opaque candidate digests and does not expose staging paths.
- The web review requires an explicit one-per-title radio selection for ambiguous
  copies. Verification re-discovers the files, validates the unchanged plan, and
  binds FFprobe to the exact selected candidate; it still never overwrites or
  removes an earlier attempt.
- Removed the frontend's unsafe prior-name fallback through session-local
  `disc-01-title-NNN` queue IDs. Prior Jellyfin outcomes are now shown only from
  backend history keyed by the durable inventory fingerprint and title index, so
  one disc's titles cannot be displayed on an unrelated disc review.
- Synthetic recovery/API/queue tests passed. Ruff, frontend lint, TypeScript, and
  the packaged frontend build passed. No disc, MKV, credential, or external media
  executable was accessed.
- The Disc Dashboard now filters downstream records by the currently selected
  disc's verified inventory fingerprint. A separate Queue navigation page owns
  the complete cross-disc queue and its global start, pause, transcode, and
  organization controls.
- Reviewed cross-season episode assignments are now a production identification
  contract. The Faerie Tale Theatre Volume 4 aired-order catalogue maps its four
  title indexes across S03E05-S03E07 and S04E01, is attached automatically only
  when the normalized disc label and complete title set match, and bypasses the
  obsolete single-season requirement without running the matcher again.
- Existing held Volume 4 items can be repaired from the Disc Dashboard by an
  exact fingerprint/catalogue operation. It creates new immutable private input
  contracts and requeues identification; it does not read or modify media.
- Existing-rip recovery now derives a stable collision-safe queue ID from the
  exact selected candidate digest. Retained copies with the same MakeMKV
  basename no longer collide with an earlier queue contract, and neither the
  earlier contract nor either media copy is overwritten.
- Unknown discs without a season now stop as
  `unmatched_disc_analysis_required` instead of the misleading
  `missing_season_context`. The general live evidence-collection coordinator is
  still a separate remaining integration; the saved-data BM25/sequence planner
  itself is unchanged.

Last updated: 2026-08-10

## Current State

The repository remains an episode matcher with a Typer CLI, FastAPI backend,
React frontend, and Faster Whisper/subtitle matching engine. It now also has an
isolated read-only MakeMKV preflight capability and an environment-backed
credential boundary with safe CLI and Web replacement flows. Phase 1 now adds
a deterministic plan-only title selector with explicit ambiguity constraints.
Phase 2 now includes saved-FFprobe parsing, a constrained read-only live
metadata adapter, and data-only audio diagnostic plans. The live adapter has
only been exercised through mocks and synthetic files.

Phase 3 now has a controlled MakeMKV executor and redacted manifest format under
mocked test coverage. No physical ripping has occurred yet.

The first Phase 4 unmatched-identification slice is implemented. It can build
an aired-order TMDb episode catalogue, rank that catalogue locally from runtime
and transcript evidence, and prepare a path-free, schema-constrained Gemini
fallback request. The Gemini adapter produces review data only, validates all
returned episode IDs and one-to-one assignments locally, and has not been
called against the live service.

The second Phase 4 slice now adds a saved-data-only evidence collector. It
selects short non-duplicate excerpts from explicit multi-window transcript
JSON, creates the local catalogue shortlist, and writes both a private
transient Gemini bundle and a separate dialogue-free plan. No saved
multi-window transcript-text report was present in `.mkv-runs`, so this phase
defined and tested the input boundary but did not sample MKV files.

The third Phase 4 slice now adds the explicit-file CPU Whisper batch collector.
It consumes saved sanitized FFprobe metadata, loads one ASR provider, samples
three windows sequentially, uses a working default multichannel stream before
trying alternates, and separates private dialogue from durable metrics. It has
only been tested with fake extraction, synthetic WAVs, and fake ASR providers;
no real MKV was read by this command.

Live validation has now read one known-good Dragons control plus all twelve
staged Theatre files with explicit authorization. Every file collected from
the normal default 5.1 stream, so stereo fallback was not used. The Theatre
reports were merged under twelve redacted IDs, and a metadata-only TMDb request
for reviewed series ID 4603 saved 27 aired-order episodes. Offline local
ranking and the Gemini request preview completed; no Gemini request was made.

The standard three-window ranking led the reviewed answer for six of twelve
Theatre files. An authorized 60-second introduction pass collected three
usable supplements and raised the offline top-result agreement to eight of
twelve. The later authorized 120-second stream-2 pass collected usable local
transcripts for all four remaining targets and raised independent offline
top-result agreement to ten of twelve. Pied Piper and Snow White remain
lexically ambiguous; their expected aired-order entries are present in the
top-ten candidates. No Gemini request was made.

The saved-data-only disc-sequence planner now resolves the full reviewed
twelve-file set. Explicit chronological groups were supplied as disc 05, disc
04, then disc 03; title membership and order were not inferred. The selected
contiguous ranges are S03E01-S03E04, S03E05-S04E01, and S04E02-S04E05. The
global score is 0.818 with a 0.107 best-versus-next margin, and all three groups
are proposals. This is dialogue-free review output only; no media was changed
and no Gemini request was made.

The plan-only TV organizer subsequently generated twelve canonical Theatre
destinations directly beneath Season 03 and Season 04. Filename-only inspection
found zero exact or same-episode destination conflicts. The canonical series
folder does not yet exist, so both season directories are reported as missing;
neither was created. The saved report contains relative targets only. No media
content was read and no rename, move, overwrite, deletion, directory creation,
or transcode occurred.

The path-redacted Theatre HandBrake batch manifest covers all twelve staged
MKVs exactly once, retains only source basenames, and proposes unique
encoded-staging destinations. Live capability inspection confirmed AMD VCN
availability and sufficient space. Its original AMD `vce_h265` quality-26
profile is now superseded for execution because visual review found interlace
combing and the manifest predates the selective-decomb setting. It must be
regenerated after the replacement sample is visually approved. No full batch
transcode has occurred.

One explicitly authorized Theatre sample has now completed through the safe
adapter. It encoded a 120-second excerpt with AMD `vce_h265` at quality 26 into
a dedicated staging-sample directory. Adapter verification and an independent
FFprobe check found HEVC video, original AC-3 5.1 audio, AAC stereo compatibility
audio, no subtitle stream, a 120.021-second duration, and a 20,354,895-byte
output. The unique partial file was promoted only after verification and no
partial remains. No media-library destination was created or written.

HandBrake emitted two drive-qualified metadata fragments that were not the
source, destination, tool, or user-profile path. The generated process log was
sanitized and rechecked with zero drive-qualified or UNC paths remaining. The
adapter now removes any residual Windows or UNC path from process-log lines,
including paths originating in source metadata, and has regression coverage.

Visual review rejected the first Theatre sample because it retained obvious
interlace combing. The adapter profile now records `selective_decomb` and, when
enabled, passes both `--comb-detect` and `--decomb`; disabling it is separately
covered. A second explicitly authorized comparison encoded the same 120-second
window with AMD `vce_h265`, selective decomb, and CQ 24. Verification found
HEVC video at 718x480 and 30000/1001 fps, two audio streams, no subtitle stream,
a 120-second duration, and a 27,392,396-byte output. Its process log confirms
both filters ran, contains no drive-qualified or UNC paths, and no partial file
remains. Human visual and audio approval is still required.

The HandBrake profile now places the 256 kbps AAC Pro Logic II stereo track
first so it is the default playback track, with the original 5.1-capable source
track preserved second. The former surround-first order remains available only
as an explicit profile override and is covered separately.

NLMeans is now optional and plan-visible rather than a global default. The CLI
accepts validated `ultralight`, `light`, `medium`, or `strong` presets and the
installed HandBrake content tunes. Denoise is structurally limited to profiles
explicitly classified as `live_action`; `animation` and `unknown` profiles
reject NLMeans settings. This prevents cartoons from receiving denoise
accidentally.

The explicitly authorized low-quality Theatre comparison completed at CQ 26
with selective decomb and NLMeans `ultralight`/`film`. Independent FFprobe
verification found HEVC video at 718x480 and 30000/1001 fps, a 120.021-second
duration, and an 18,540,314-byte output. AAC stereo is the first/default audio
stream and the original AC-3 5.1 stream is second and non-default. The process
log confirms NLMeans, decomb, and comb detection ran; both logs contain zero
drive-qualified or UNC paths. No partial remains, both earlier samples are
preserved, and no batch or media-library operation occurred. The owner
subsequently visually approved this sample.

A new non-overwriting, path-redacted Theatre batch manifest now records the
approved profile. It exactly covers the same twelve reviewed sources and has
twelve unique relative encoded-staging destinations. The profile is AMD
`vce_h265` CQ 26, selective decomb, explicit `live_action`, NLMeans
`ultralight`/`film`, stereo-first audio, original surround second, and subtitle
retention. Capability, collision, and free-space checks passed. The manifest
contains no drive-qualified paths, UNC paths, or parent traversal. Its two
encoded-season staging directories remain absent and were not created; status
is `ready-after-directory-creation`. No full transcode was started.

The safe HandBrake batch executor is now implemented in
`mkv_episode_matcher/media/handbrake_batch_executor.py`, with the confirmed CLI
boundary `execute-handbrake-batch`. It strictly loads the current manifest
schema, hashes the raw manifest, revalidates source names and sizes, output
containment, capacity, and profile, and keeps its event directory outside both
media roots. The CLI defaults to a maximum of two concurrent jobs and two total
attempted jobs per invocation; a smaller canary or larger authorized slice can
be selected explicitly. Destination directories are created incrementally only
for jobs attempted in that invocation.

Each batch job delegates to the existing one-file partial/FFprobe/promote
adapter. Existing unknown finals or partials block only their own job, failures
are isolated by exception type without message/path retention, and unaffected
jobs continue. Path-free JSONL events support resume only when the manifest
digest matches and completed output sizes remain unchanged. `STOP` and `PAUSE`
prevent the next chunk from starting while allowing at most the active
two-job chunk to finish verification safely. All executor tests use synthetic
MKVs and mocked HandBrake/FFprobe behavior. No real batch execution, staging
directory creation, or full-episode transcode occurred during implementation.

CPU-only Faster Whisper with CTranslate2 INT8 is the supported transcription
baseline. AMD integrated-GPU experiments are deferred.

No ripping, renaming, moving, deletion, ejection, or transcoding was performed
during the initial integration work.

## Inspected

- CLI commands and configuration flow.
- FastAPI application, routers, dependencies, and WebSocket connection.
- React frontend API and WebSocket integration.
- current matching engine, audio extraction, ASR, subtitle providers, models,
  and file-renaming path;
- Python packaging, development dependencies, and pytest configuration;
- upstream Riplex documentation and source organization relevant to scanning,
  runtime matching, deduplication, organization, MakeMKV, and orchestration;
- three supplied PDF records covering prior deduplication, renaming/audio
  troubleshooting, and Riplex setup;
- fourteen relevant legacy Python scripts, parsed without importing or
  executing them.

Legacy credential values were not printed or inspected. Four recognized fields
were transferred opaquely from the old user JSON config into the local ignored
`.env`, and those fields were removed from the JSON.

## Files Changed

- `.gitignore`
  - ignores `.env`, other environment variants, `.mkv-preflight/`, and the
    local pytest `.test-tmp/` base directory;
  - retains `.env.example`.
- `.env.example`
  - documents credential and tool-path variable names with blank values.
- local ignored `.env`
  - stores the opaquely migrated credentials; values were never displayed.
- `mkv_episode_matcher/core/environment.py`
  - loads secrets and external-tool paths from environment variables or the
    local `.env`.
- `mkv_episode_matcher/core/config_manager.py`
  - overlays environment secrets;
  - excludes secret fields from future JSON saves.
- `mkv_episode_matcher/core/credentials.py`
  - defines safe credential metadata and provider links;
  - writes hidden user input to the ignored local `.env`;
  - classifies missing/rejected credentials separately from rate limits,
    outages, and other service failures;
  - allows an interactive client to replace a rejected credential and retry
    once;
  - provides a narrow, atomic legacy-JSON migration that never returns values.
- `mkv_episode_matcher/disc/__init__.py`
  - introduces the read-only disc package.
- `mkv_episode_matcher/disc/preflight.py`
  - validates MakeMKV `info` commands;
  - parses drive, disc, title, stream, message, channel, and default-track data;
  - writes ignored JSON and robot-output reports.
- `mkv_episode_matcher/disc/title_selector.py`
  - normalizes title duration, byte size, chapters, output name, and audio
    metadata from saved reports;
  - finds dominant episode-runtime clusters;
  - excludes aggregate titles when runtime matches a sum of selected
    individual titles;
  - classifies short titles as extras and ambiguous titles for review;
  - ranks English non-commentary stereo first for diagnostics and retains
    alternate streams;
  - supports optional expected episode-count, runtime, and tolerance hints
    without forcing titles that fail runtime evidence;
  - produces data-only plans with no execution command.
- `mkv_episode_matcher/disc/rip_manifest.py`
  - creates path-redacted manifests from fresh explicit inventories;
  - rejects duplicate-drive reports and excludes discs with review titles.
- `mkv_episode_matcher/disc/ripper.py`
  - permits one MakeMKV `mkv` title per subprocess;
  - supports parallel workers across physical drives while preserving
    sequential title order within each drive;
  - isolates drive-specific failures so unaffected drive workers finish;
  - creates unique staging directories and refuses overwrites;
  - assigns verified outputs a manifest-approved unique basename containing
    disc ID, inventory fingerprint, and title index for future runs;
  - streams redacted JSONL events with progress, warnings, cancellation,
    timeout, fatal-error detection, and output verification;
  - preserves partial output for diagnosis and pauses on the first failure.
- `mkv_episode_matcher/media/probe.py`
  - normalizes saved FFprobe duration, size, container, and audio streams;
  - recognizes language, default, channel layout, and commentary/descriptive
    metadata;
  - deliberately drops source filenames.
- `mkv_episode_matcher/media/ffprobe_runner.py`
  - accepts explicit existing `.mkv` files only;
  - constructs fixed FFprobe JSON-inspection arguments without a shell;
  - captures status and output with a timeout while redacting source paths;
  - saves only normalized, replayable metadata under ordinal media IDs.
- `mkv_episode_matcher/media/audio_diagnostics.py`
  - ranks primary and alternate streams;
  - plans three 30-second sample windows;
  - records dialogue-preserving downmix intent for multichannel streams;
  - requires loudness, peak, silence, transcript-word, and information-score
    measurements;
  - contains no external-process or media access.
- `mkv_episode_matcher/media/episode_catalog.py`
  - builds and validates an authoritative aired-order episode catalogue from
    supplied TMDb data;
  - ranks candidates locally using transcript/title/overview similarity and
    runtime without invoking an external AI service.
- `mkv_episode_matcher/media/evidence_bundle.py`
  - loads explicit saved multi-window transcript evidence and authoritative
    catalogue JSON;
  - rejects paths, invalid IDs, duplicate files, unsafe sizes, and malformed
    fields;
  - selects up to three informative non-duplicate excerpts per file;
  - joins local candidate rankings into a private transient bundle while
    retaining enough candidates for disc-wide assignment;
  - produces a separate dialogue-free score/count report and refuses output
    collisions before writing.
- `mkv_episode_matcher/media/transcript_batch.py`
  - validates explicit MKVs, redacted IDs, and saved FFprobe-derived media
    plans;
  - builds fixed no-shell FFmpeg sample commands using `-n`, mono 16-bit PCM,
    explicit stream maps, and bounded timeouts;
  - loads one CPU ASR provider and samples files sequentially;
  - prefers a normal default stream, keeps usable 5.1 audio, and falls back only
    for weak/silent/failed samples;
  - isolates per-file audio failures so later files continue;
  - removes temporary WAVs and separates private dialogue output from safe
    path-free metrics;
  - supports a caller-reviewed introduction start and preferred saved audio
    stream.
- `mkv_episode_matcher/media/evidence_bundle.py`
  - supports explicit, validated redacted-ID aliases during saved-report merge;
  - refuses absent mapping sources and retains duplicate-duration validation;
  - allowed the completed four-file evidence to be merged without rereading
    media after an ID-format mismatch was detected.
- `mkv_episode_matcher/media/sequence_matcher.py`
  - validates explicit chronological disc groups with exact evidence coverage;
  - scores every contiguous aired-order window for each group;
  - uses dynamic programming for the best and second-best ordered,
    non-overlapping global assignments;
  - retains independent lexical tops and local/global ambiguity margins in a
    dialogue- and path-free report;
  - never accesses media, providers, or mutation operations.
- `mkv_episode_matcher/media/organizer.py`
  - loads only fully proposed sequence assignments;
  - generates Windows-safe Plex/Jellyfin episode filenames directly under
    `Season XX`;
  - performs case-insensitive canonical and same-episode destination checks;
  - routes collisions to deduplication/review and refuses report overwrites;
  - records relative destinations only and performs no library mutation.
- `mkv_episode_matcher/media/handbrake_batch.py`
  - validates exact one-to-one source coverage using file metadata only;
  - requires one source root so the manifest can store basenames without
    absolute paths;
  - checks AMD VCN capabilities, profile validity, free space, output
    separation, and final/partial collisions;
  - produces relative encoded-staging jobs and reports missing directories
    without creating them.
- `mkv_episode_matcher/media/gemini_matcher.py`
  - constructs path-free, size-bounded Gemini structured-output requests from
    explicit evidence and an authoritative candidate catalogue;
  - accepts only supplied episode IDs, exact file coverage, and one-to-one
    assignments;
  - classifies authentication, quota, transient-service, and network failures,
    with bounded retries and the existing hidden credential replacement flow;
  - writes dialogue-free safe plan reports and never creates filenames or
    mutates media.
- `mkv_episode_matcher/cli.py`
  - adds `mkv-match preflight`;
  - adds `mkv-match credentials`;
  - prompts for missing or rejected TMDb/OpenSubtitles credentials without
    echoing values and supplies official management links;
  - adds `mkv-match plan-titles` with console and JSON-only plans;
  - adds `mkv-match plan-audio` for saved FFprobe JSON only.
  - adds `mkv-match probe-mkv` for sequential read-only inspection of explicit
    MKV files; it performs no discovery or media mutation.
  - adds `mkv-match plan-rip` and confirmation-gated `mkv-match execute-rip`;
  - adds `mkv-match plan-gemini-unmatched`, which validates an explicit
    transient evidence bundle and writes only a safe request plan; it performs
    no Gemini/TMDb request and no media access;
  - adds `mkv-match build-unmatched-bundle`, which reads explicit saved reports,
    performs local ranking, and writes collision-safe private/safe outputs
    without Whisper, provider, or media access;
  - adds confirmation-gated `mkv-match collect-transcripts` for explicit MKV
    lists, paired redacted IDs, and paired saved FFprobe reports;
  - adds private saved-report merging/enrichment and metadata-only
    `fetch-aired-catalog`.
  - defaults approved rip manifests to parallel-across-drives execution, with
    `--parallel-drives` as a concurrency cap and `--sequential` as an opt-out.
- `mkv_episode_matcher/tmdb_client.py`
  - no longer embeds API keys in URL strings;
  - handles missing, rejected, rate-limited, and unavailable service states
    separately;
  - exposes an aired-order catalogue fetch for the unmatched planner.
- `mkv_episode_matcher/core/providers/subtitles.py`
  - supports one-time interactive recovery for missing or rejected
    OpenSubtitles credentials;
  - avoids including raw provider exceptions in logs;
  - uses stable Windows-safe cache directories and filenames while retaining
    canonical punctuation in provider searches.
- `mkv_episode_matcher/core/engine.py`
  - accepts a canonical `--show-name` override for generic staging folders;
  - searches ancestor folders for `Season XX` context so collision-safe
    disc/title directories may live below the matcher-native TV hierarchy.
- `mkv_episode_matcher/backend/routers/system.py`
  - never returns credential values to the browser;
  - accepts replacements from Settings/onboarding and stores them in `.env`;
  - returns only configured status and official management links.
- `mkv_episode_matcher/backend/routers/match.py` and frontend source/build
  - return and display structured credential failures;
  - offer a Settings action and provider-management link.
- `tests/test_credentials.py` and `tests/test_system_credentials.py`
  - exercise hidden entry, safe storage/status, TMDb recovery, OpenSubtitles
    recovery, rate-limit classification, and browser-response redaction.
- `tests/test_title_selector.py`
  - covers the four-episode fixture, six-episode known-good control, combined
    titles, short extras, audio ranking, JSON path redaction, and absence of
    execution data.
- `tests/test_audio_diagnostic_plan.py`
  - covers saved FFprobe normalization, filename redaction, stereo/5.1/
    commentary ordering, multichannel downmix intent, invalid metadata, CLI
    JSON, and absence of execution data.
- `tests/test_ffprobe_runner.py`
  - covers fixed argument construction, `.mkv`-only validation, no-shell
    execution, timeout, nonzero exit, malformed JSON, path redaction,
    replayable sanitized reports, and CLI ordinal IDs.
- `tests/test_rip_manifest.py` and `tests/test_ripper.py`
  - cover manifest redaction, ambiguity and duplicate-drive handling, strict
    command construction, path containment, overwrite refusal, progress,
    hardware/path redaction, fatal errors, timeout, cancellation, and output
    verification using fake processes only.
- `tests/test_disc_preflight.py`
  - tests safe command construction and robot-output parsing.
- credential/configuration tests
  - now verify environment loading and non-persistence of secrets.
- `tests/test_episode_catalog.py`, `tests/test_gemini_matcher.py`, and
  `tests/test_gemini_cli.py`
  - cover catalogue construction and local ranking, request redaction and
    bounds, structured-response validation, credential recovery, paid-key
    fallback, bounded retries, plan-only CLI behavior, and all twelve reviewed
    *Faerie Tale Theatre* aired-order assignments.
- `tests/test_evidence_bundle.py` and `tests/test_evidence_bundle_cli.py`
  - cover saved-report loading, excerpt selection/deduplication, local ranking,
    disc-wide candidate retention, path rejection, output collision refusal,
    dialogue separation, and absence of live API requests.
- `tests/test_transcript_batch.py` and `tests/test_transcript_batch_cli.py`
  - cover fixed FFmpeg arguments, overwrite refusal, redacted failures, model
    reuse, temporary cleanup, usable 5.1 retention, alternate fallback,
    per-file failure isolation, dialogue separation, confirmation gating, and
    CLI output, including targeted introduction sampling.

The test run updated the tracked `.coverage` artifact. It was not discarded.
A pre-existing untracked nested frontend directory was preserved and not
inspected or modified as part of this work.

## Verification

Commands run:

```powershell
uv run pytest tests\test_disc_preflight.py tests\test_main.py
uv run pytest
uv run pytest tests\test_disc_preflight.py tests\test_main.py tests\test_config_special_characters.py
uv run ruff check mkv_episode_matcher\disc\preflight.py mkv_episode_matcher\core\environment.py mkv_episode_matcher\core\config_manager.py tests\test_disc_preflight.py tests\test_config_special_characters.py
uv run mkv-match preflight --help
uv run pytest tests\test_credentials.py tests\test_system_credentials.py tests\test_tmdb_id_feature.py tests\test_main.py tests\test_backend_singleton.py
uv run ruff check mkv_episode_matcher\core\credentials.py mkv_episode_matcher\core\environment.py mkv_episode_matcher\core\config_manager.py mkv_episode_matcher\tmdb_client.py tests\conftest.py tests\test_credentials.py tests\test_system_credentials.py mkv_episode_matcher\backend\routers\system.py --select E9,F,I,UP
uv run mkv-match credentials
uv run mkv-match credentials --migrate-legacy
npm ci
npm run build
uv run pytest tests\test_title_selector.py tests\test_disc_preflight.py
uv run ruff check mkv_episode_matcher\disc\title_selector.py tests\test_title_selector.py --select E9,F,I,UP
uv run ruff format --check mkv_episode_matcher\disc\title_selector.py tests\test_title_selector.py
uv run mkv-match plan-titles --help
uv run pytest tests\test_audio_diagnostic_plan.py tests\test_title_selector.py tests\test_disc_preflight.py
uv run ruff check mkv_episode_matcher\disc\title_selector.py mkv_episode_matcher\media tests\test_title_selector.py tests\test_audio_diagnostic_plan.py --select E9,F,I,UP
uv run ruff format --check mkv_episode_matcher\disc\title_selector.py mkv_episode_matcher\media tests\test_title_selector.py tests\test_audio_diagnostic_plan.py
uv run mkv-match plan-audio --help
uv run pytest tests\test_ffprobe_runner.py tests\test_audio_diagnostic_plan.py
uv run ruff check mkv_episode_matcher\media\ffprobe_runner.py mkv_episode_matcher\core\environment.py tests\test_ffprobe_runner.py --select E9,F,I,UP
uv run ruff check mkv_episode_matcher\cli.py --select E9
uv run mkv-match probe-mkv --help
.\.venv\Scripts\pytest.exe -p no:cacheprovider --basetemp .\.test-tmp\full-gemini-1 -q
.\.venv\Scripts\ruff.exe check mkv_episode_matcher\media\episode_catalog.py mkv_episode_matcher\media\gemini_matcher.py mkv_episode_matcher\tmdb_client.py tests\test_episode_catalog.py tests\test_gemini_matcher.py tests\test_gemini_cli.py --select E9,F,I,UP
.\.venv\Scripts\ruff.exe format --check mkv_episode_matcher\media\episode_catalog.py mkv_episode_matcher\media\gemini_matcher.py tests\test_episode_catalog.py tests\test_gemini_matcher.py tests\test_gemini_cli.py
uv run mkv-match plan-gemini-unmatched --help
.\.venv\Scripts\pytest.exe -p no:cacheprovider --basetemp .\.test-tmp\evidence-focused -q tests\test_evidence_bundle.py tests\test_evidence_bundle_cli.py tests\test_episode_catalog.py tests\test_gemini_matcher.py tests\test_gemini_cli.py
uv run mkv-match build-unmatched-bundle --help
.\.venv\Scripts\pytest.exe -p no:cacheprovider --basetemp .\.test-tmp\transcript-batch-focused-2 -q tests\test_transcript_batch.py tests\test_transcript_batch_cli.py tests\test_transcript_diagnostic.py tests\test_evidence_bundle.py tests\test_evidence_bundle_cli.py tests\test_audio_diagnostic_plan.py
uv run mkv-match collect-transcripts --help
uv run mkv-match merge-transcript-reports --help
uv run mkv-match fetch-aired-catalog --help
uv run pytest tests\test_transcript_batch.py tests\test_transcript_batch_cli.py tests\test_gemini_matcher.py
uv run ruff check mkv_episode_matcher\media\transcript_batch.py tests\test_transcript_batch.py tests\test_transcript_batch_cli.py tests\test_gemini_matcher.py
uv run ruff format --check mkv_episode_matcher\media\transcript_batch.py tests\test_transcript_batch.py tests\test_transcript_batch_cli.py tests\test_gemini_matcher.py
uv run pytest
uv run pytest tests\test_evidence_bundle.py tests\test_transcript_merge_cli.py tests\test_evidence_bundle_cli.py
uv run pytest
uv run pytest tests\test_sequence_matcher.py tests\test_sequence_matcher_cli.py
uv run ruff check mkv_episode_matcher\media\sequence_matcher.py tests\test_sequence_matcher.py tests\test_sequence_matcher_cli.py
uv run ruff format --check mkv_episode_matcher\media\sequence_matcher.py tests\test_sequence_matcher.py tests\test_sequence_matcher_cli.py
uv run pytest
uv run pytest tests\test_organizer.py tests\test_organizer_cli.py
uv run ruff check mkv_episode_matcher\media\organizer.py tests\test_organizer.py tests\test_organizer_cli.py
uv run ruff format --check mkv_episode_matcher\media\organizer.py tests\test_organizer.py tests\test_organizer_cli.py
uv run pytest
uv run pytest tests\test_handbrake_batch.py tests\test_handbrake_batch_cli.py tests\test_handbrake_adapter.py
uv run ruff check mkv_episode_matcher\media\handbrake.py mkv_episode_matcher\media\handbrake_batch.py tests\test_handbrake_batch.py tests\test_handbrake_batch_cli.py
uv run ruff format --check mkv_episode_matcher\media\handbrake.py mkv_episode_matcher\media\handbrake_batch.py tests\test_handbrake_batch.py tests\test_handbrake_batch_cli.py
uv run pytest tests\test_handbrake_adapter.py tests\test_handbrake_batch.py tests\test_handbrake_batch_cli.py
uv run pytest tests\test_handbrake_batch_executor.py tests\test_handbrake_adapter.py tests\test_handbrake_batch.py tests\test_handbrake_batch_cli.py
uv run ruff check mkv_episode_matcher\media\handbrake_batch_executor.py tests\test_handbrake_batch_executor.py
uv run ruff format --check mkv_episode_matcher\media\handbrake_batch_executor.py tests\test_handbrake_batch_executor.py
uv run pytest
```

Results:

- latest full suite: 340 passed with five existing third-party audio deprecation
  warnings;
- intro-start/preferred-stream focused suite: 25 passed;
- saved-report mapping focused suite: 15 passed;
- disc-sequence focused suite: 9 passed;
- TV-organization focused suite: 7 passed;
- HandBrake batch and adapter focused suite: 38 passed;
- transcript/audio/evidence focused suite: 28 passed;
- Gemini/catalogue focused suite: 35 passed;
- evidence/catalogue/Gemini focused suite: 26 passed;
- Gemini/catalogue focused Ruff and formatting checks: passed;
- `plan-gemini-unmatched --help`: passed;
- `build-unmatched-bundle --help`: passed;
- no live Gemini request was made and no transcript text was written to a
  durable plan report;
- final focused configuration suite: 51 passed;
- focused Ruff check and frontend TypeScript/Vite build: passed;
- legacy migration: moved the TMDb and OpenSubtitles fields without displaying
  values and sanitized the old JSON;
- credential status command: passed and confirms TMDb and all three
  OpenSubtitles fields are configured; Gemini fields are not configured;
- `npm ci` reported ten dependency audit findings (one low, one moderate, eight
  high); no automatic audit fix was run.
- title-selector/preflight focused suite: 15 passed;
- selector Ruff and formatting checks: passed;
- combined preflight/title/audio planning suite: 24 passed;
- media-planning Ruff and formatting checks: passed;
- FFprobe runner focused tests, Ruff checks, formatting check, and CLI help:
  passed;
- parallel rip-worker tests confirm concurrent drives, sequential titles within
  each drive, manifest-order results, and drive-failure isolation;
- saved-report regression, reported by ordinal only:
  - the known-good control selected six episode titles;
  - the four-title episodic report selected four;
  - three episodic reports selected four or three individual titles and
    excluded one aggregate title each;
  - one mixed-content report selected three candidates, excluded six short
    extras, and retained two items for review.

## Read-Only Disc Preflight

With explicit authorization, five loaded optical discs were inspected
sequentially using MakeMKV's `info` action. Parsed and raw reports are stored in
the ignored `.mkv-preflight/` directory.

The scan found:

- 31 titles and 85 total streams;
- a clean episodic-disc pattern with four episode-length titles;
- combined-title candidates on other episodic discs that would create
  duplicates if ripped alongside individual titles;
- default English Dolby Digital 5.1 plus secondary English Dolby Digital stereo
  on the relevant episode-length titles;
- MakeMKV structural warnings on the episodic discs that must be retained and
  evaluated during any future read or rip.

The metadata supports explicit audio-stream selection. It does not establish
that the 5.1 stream is silent.

A subsequent read-only scan inspected a known-good episode-matcher control disc.
It exposed six uniform episode-length titles, each with one default English
Dolby Digital 5.1 track, and MakeMKV reported no warnings. Because this disc is
known to match successfully, multichannel audio alone cannot explain the
earlier matching failures. Future audio diagnostics must distinguish stream
selection, channel layout, signal level, dialogue content, transcription
quality, and match-scoring failures.

## Current Limitations

- Title planning is heuristic and currently uses runtime relationships plus
  available stream metadata. Explicit expected-count/runtime constraints are
  supported, but segment maps and playlist identity are not yet used.
- Ambiguous runtime clusters can still contain feature-length extras or
  alternate cuts; `review` and the absence of any executor are deliberate.
- The first authorized MakeMKV run completed all 18 planned titles with no fatal
  event or queue pause. The output contains 18 non-empty MKVs totaling 16.27
  GiB.
- The constrained FFprobe runner has been exercised against completed staging
  outputs. Sanitized reports contain runtimes and stream metadata without
  source filenames.
- The known-good Dragons control completed a matcher dry run with explicit show
  and season context: six matches, zero failures, S01E08 through S01E13, with
  confidence from approximately 0.729 to 0.869. No media was renamed.
- The current rip-manifest builder still emits ordinal top-level staging
  folders. A reviewed media-context plan must be added before future manifests
  emit `TV Shows/<Show>/Season XX/...` paths.
- Future manifests now include unique staging basenames. This completed
  18-title batch retains its original MakeMKV filenames because no retroactive
  rename was authorized.
- Audio planning remains separate from execution. A bounded, explicit
  `diagnose-transcript` command now supports an absolute FFprobe audio-stream
  index, extracts a temporary 16 kHz mono WAV, measures mean/peak signal,
  transcribes at most 60 seconds, saves dialogue-free metrics, and removes the
  WAV.
- Episode identification and renaming are still coupled in parts of the current
  application.
- No durable job store, cancellation API, pause state, or restart recovery
  exists.
- No deterministic content fingerprint or safe dedup executor exists.
- No Plex/Jellyfin organization planner exists.
- A legacy HandBrake automation script was located and reviewed. It must not be
  executed: it recursively discovers files, deletes suspiciously small
  outputs, reuses a shared temporary filename, retries Gemini indefinitely, and
  performs weak post-encode verification.
- A safe HandBrake adapter now exists in
  `mkv_episode_matcher/media/handbrake.py`. It accepts one explicit MKV and one
  explicit staging destination, defaults to plan-only operation, requires a
  separate `--confirm-transcode` execution boundary, refuses existing output
  and partial files, and never discovers media recursively.
- The adapter uses an explicit AMD VCN encoder rather than trusting GUI preset
  names. Inspection showed that several existing presets containing “AMD” or
  “VCE” currently resolve to the CPU `x264` encoder. The default adapter profile
  is `vce_h265`, hardware quality preset, CQ 26, source-audio passthrough plus a
  256 kbps AAC Pro Logic II compatibility track, retained subtitles, chapters,
  and metadata.
- HandBrake output is written to a unique partial MKV, checked with FFprobe for
  positive size/duration, one expected video stream/codec, and audio, and only
  then promoted to the reviewed staging filename. Failed or unverified partial
  output is preserved for diagnosis. Redacted process and JSONL event logs are
  retained.
- `plan-handbrake` and `execute-handbrake` expose the planning and confirmed
  execution boundaries. One explicitly authorized 60-second Dragons sample
  completed through the adapter using AMD VCE H.265. FFprobe verified HEVC
  video, original AC-3 5.1 audio, AAC stereo compatibility audio, one VobSub
  subtitle stream, and a valid duration. The source remained present and
  unchanged in size. The output display aspect ratio is standard 16:9; a human
  visual/audio spot-check is still required before any full-episode encode.
- The legacy Gemini history documents a *Faerie Tale Theatre* workaround:
  normalize numbered disc labels to the base series title for Riplex/DVDCompare,
  then use an introduction-focused Whisper/LLM fallback when conflicting
  subtitle episode orders defeat ordinary matching. This remains a plan, not an
  authorized rename executor.
- Twelve *Faerie Tale Theatre* files are staged in the series `Unmatched`
  folder. Each has AC-3 5.1 and AC-3 stereo audio and no embedded subtitles, so
  OCR is not available for these files. A same-window 60-second pilot produced
  the same clear 26-word Whisper transcript from both tracks. Stereo measured
  about 7 dB louder (`-31.5 dBFS` mean versus `-38.4 dBFS`) and is therefore the
  preferred diagnostic track; 5.1 remains a usable fallback.
- Cross-season BM25/window retrieval was implemented and tested. Applying it to
  6,422 windows from 124 cached SRT files produced weak, conflicting results;
  fuzzy partial scores also clustered around 51%. The cache is therefore not
  trusted as identity evidence for this set. Introduction-focused stereo
  Whisper samples, distinctive dialogue/plot evidence, and two independent
  aired-order episode guides produced the following path-redacted review plan:

| File ID | Proposed aired-order identity | Evidence |
| --- | --- | --- |
| disc-03-title-000 | S04E02 — The Snow Queen | evil-goblin introduction and episode synopsis |
| disc-03-title-001 | S04E03 — The Pied Piper of Hamelin | exact Willie/holiday dialogue reference |
| disc-03-title-002 | S04E04 — Cinderella | story and protagonist named in transcript |
| disc-03-title-003 | S04E05 — Puss in Boots | exact wealth-and-station dialogue reference |
| disc-04-title-000 | S03E05 — Snow White and the Seven Dwarfs | queen and sewing introduction |
| disc-04-title-001 | S03E06 — Beauty and the Beast | Beauty and her sisters named in dialogue |
| disc-04-title-002 | S03E07 — The Boy Who Left Home to Find Out About the Shivers | Transylvania/fearless-son introduction |
| disc-04-title-003 | S04E01 — The Three Little Pigs | three brothers and oboe dialogue |
| disc-05-title-000 | S03E01 — Goldilocks and the Three Bears | story named in transcript |
| disc-05-title-001 | S03E02 — The Princess and the Pea | pea museum introduction |
| disc-05-title-002 | S03E03 — Pinocchio | marionette and carved-wood introduction |
| disc-05-title-003 | S03E04 — Thumbelina | magic seed, tulip, and tiny girl dialogue |

  These are proposals only; no media was renamed, moved, overwritten, or
  transcoded by the Theatre diagnostics. The authoritative metadata catalogue
  also contains S04E06 `The Emperor's New Clothes` and S04E07 `Grimm Party`;
  neither is assigned to this reviewed disc set.
- The owner selected aired order on 2026-07-30. The reviewed Theatre proposal
  therefore targets `Season 03` and `Season 04`; TVDB DVD order will not be used
  for this set.
- Legacy scripts still contain unsafe behavior and must not be executed.
- No literal active API-key assignments were found in the repository or the
  previously reviewed legacy-script set. The recognized values discovered in
  the old application JSON were migrated opaquely and are now configured
  through `.env`.
- The migrated credentials have not been tested against live provider APIs in
  this change. Runtime authentication errors will trigger the new replacement
  flow.
- Gemini keys have safe storage metadata and the bounded adapter supports
  automatic recovery. Evidence collection and offline request planning have
  been exercised, but no live Gemini request has been authorized or made.
- Zero Gemini API calls have been made. The only provider call in this phase
  sent reviewed show ID 4603 to TMDb and returned 27 aired episodes.
- The first sandbox-blocked TMDb catalogue attempt escaped the redacted error
  boundary and Rich rendered configuration locals in console diagnostics. No
  values are recorded here. `_tmdb_get_json` now converts request failures to a
  redacted `ApiServiceError`, with regression coverage. Because configured
  credentials appeared in that console traceback, they must be treated as
  exposed and rotated at their providers.
- The frontend dependency audit has ten findings that need a separate review;
  dependency versions were not force-upgraded in this change.
- One explicitly authorized full-episode Theatre canary completed through the
  safe batch executor on 2026-07-30. It used the reviewed AMD VCN H.265 CQ 26,
  selective-decomb, NLMeans ultralight/film, stereo-first plus original
  surround profile. FFprobe verified a 2,873.109-second HEVC MKV with two audio
  streams, zero subtitle streams, and a final size of 536,278,719 bytes before
  promotion into encoded staging. The source remained unchanged. The invocation
  was capped at one job/one worker; eleven manifest jobs remain pending and were
  not started.
- The existing FastAPI/React application was inspected for the proposed
  automatic disc control plane. It currently has folder scan/match/system
  routes, a single broadcast WebSocket, an in-memory matching-job dictionary,
  and a manual folder-oriented frontend. It does not yet have durable jobs,
  drive monitoring, disc orchestration routes, HandBrake profile management,
  restart recovery, or safe non-loopback authentication.
- The existing Settings page already edits cache/matcher/provider settings and
  accepts write-only replacements for TMDb and OpenSubtitles credentials. Its
  GET response exposes only blank secret fields plus configured status and
  official management links. The update endpoint still accepts a free-form
  dictionary and the application has no typed settings for rip staging,
  encoded staging, Jellyfin TV/movies, external tools, automation defaults,
  Gemini status, or path-role conflict validation.
- Web orchestration requirements now specify a valid saved default that
  progresses automatically when no UI choice is made. The UI is an optional
  per-disc override and monitoring surface. The planned profile builder covers
  AMD VCN/VCE, NVIDIA NVENC, Intel Quick Sync, and CPU encoders using detected
  HandBrakeCLI capabilities, immutable profile versions, selectable
  quality/filter/subtitle settings, and four guarded audio-layout policies.
- Windows packaging now requires an installer-time, opt-in desktop shortcut.
  The shortcut will start the installed local web server and open its dashboard,
  while a repeated launch will reuse an already healthy server. It will not arm
  disc automation merely by launching; when the owner has already enabled a
  persisted automatic policy, server startup will activate monitoring under
  that policy. It will contain no repository, virtual-environment, credential,
  or media paths. The current repository has a PyInstaller build path and
  executable entry point but no reviewed installer implementation yet.
- A plan-only special-feature classifier was added for bonus discs. It consumes
  an explicit saved MakeMKV inventory and a reviewed provider-neutral feature
  catalogue; it performs global one-to-one runtime assignment and proposes
  Jellyfin-recognized extras folders. Catalogue-matched individual features are
  recommended for a future reviewed rip manifest. Play-all/summed titles,
  metadata-duplicate candidates, menu-length clips, and unmatched titles are
  held for review. Equal-best runtime assignments are now held as explicit
  ambiguities rather than being assigned arbitrarily. Multi-audio titles carry
  a preserve-all-source-streams policy. It has no provider call, subprocess,
  disc access, media discovery, or execution command.
- `mkv-match plan-special-features` exposes that path-redacted planning boundary.
  Synthetic coverage includes a mixed bonus disc, play-all filtering, Jellyfin
  folder mapping, metadata duplicates, malformed catalogues, CLI redaction, and
  a global-assignment case where greedy nearest-runtime matching fails.
- The explicitly authorized read-only Parent Trap bonus-disc preflight completed
  successfully. It found 14 titles and 31 streams with no scan warnings and
  saved its sanitized inventory under the ignored preflight area. No title was
  ripped and no media or disc state was changed.
- The saved inventory demonstrated why the generic episode selector is unsafe
  for bonus discs: it labeled three similarly timed documentaries as episodes.
  It also contains two distinct 99-second titles that runtime evidence cannot
  distinguish and one 144-second title with four stereo audio streams.
- The catalogue contract is now release-aware and source-referenced. It
  distinguishes standalone, multi-audio, menu-bound, audio-only, still-gallery,
  and unknown feature representations, so interactive DVD material is not
  falsely reported as a missing MKV title.
- A reviewed 2005 Region 1 2-Movie Collection fixture was added using public
  review and library-record evidence. Against the saved scan it proposes eleven
  strong matches, retains both 99-second titles as a two-candidate ambiguity,
  identifies the 144-second four-stream Sound Studio title with preserve-all
  audio, holds the seven-second item as a menu candidate, and reports the other
  documented Sound Studio scene as missing.
- Unidentified plausible extras now carry a plan-only Jellyfin fallback policy:
  after a future authorized diagnostic rip and content fingerprint, they may be
  proposed under `extras` with a neutral fingerprint-derived name. This path
  does not depend on Riplex, a web catalogue, Gemini, OCR, or transcription.
- `mkv-match plan-special-feature-rip` now creates a digest-bound,
  path-redacted, non-executable diagnostic manifest from one saved inventory
  and reviewed catalogue. It includes plausible unresolved titles, preserves
  candidate IDs and multi-audio policy, excludes menu/play-all candidates by
  default, and schedules post-rip evidence collection. It has no drive binding,
  MakeMKV command, media-library destination, or execution authority.
- The Parent Trap saved-data diagnostic manifest contains 13 candidates,
  including two ambiguous titles and one preserve-all multi-audio title. The
  seven-second menu candidate is excluded. The manifest is retained only under
  the ignored preflight area; no disc or media operation occurred.
- `mkv-match bind-special-feature-rip` now verifies the reviewed diagnostic
  SHA-256, complete title-inventory signature, and every selected title's
  runtime, size, and audio-stream count. It emits a distinct bound-manifest mode
  that remains unauthorized and is rejected by the episode rip loader.
- A newly authorized sequential read-only Parent Trap preflight completed with
  14 titles, 31 streams, and no warnings. The first background launch failed
  argument parsing before disc access; the corrected launch completed and
  retained fresh diagnostics. The fresh inventory matched the saved diagnostic
  source exactly.
- The immutable bound plan contains 13 titles totaling 5,520,734,208 estimated
  bytes. It retains the two runtime ambiguities and the four-stream
  preserve-all job, and excludes the menu candidate. Its SHA-256 is
  `753fe298f2d5eaa1c8de7e3383fe469db21f181ac034850d909213969775a4e0`.
  No rip or other media mutation occurred.
- Focused special-feature/title tests pass 22 tests, and the six new diagnostic
  manifest tests also pass. Coverage includes equal-runtime ambiguity, release
  provenance, representation types, unmatched fallback, multi-audio
  preservation, menu/play-all exclusion, collision refusal, CLI behavior, and
  absence of execution fields. Four binder tests cover digest, substituted-disc
  rejection, drive/title binding, and episode-loader isolation. The full
  362-test suite
  passes after these safeguards. Five third-party audio
  deprecation/fallback warnings are pre-existing.

## Unresolved Decisions

- Directly reuse Riplex modules or reimplement selected behavior behind local
  interfaces after license/API review.
- Define runtime thresholds separately for movies, standard episodes, long-form
  episodes, combined titles, and extras.
- Decide whether combined titles are always excluded when their component
  titles are present.
- Define the unique staging root and free-space policy.
- Select Plex, Jellyfin, or dual-target organization rules.
- Decide the final per-resolution quality policy after short AMD VCN sample
  encodes; the source remains authoritative until a verified staged encode is
  separately approved for organization.
- Define quarantine duration and the future approval model for deletion.
- Define structured log retention and redaction rules.
- Choose SQLite schema and job-state transitions before orchestration work.
- Choose the initial conservative built-in HandBrake defaults for NVIDIA,
  Intel, and CPU after capability discovery and short samples on hardware that
  is actually available. Do not infer equivalent quality values across encoder
  families.
- Define how long an inserted disc waits for an optional per-disc override
  before the saved default is snapshotted and ripping begins. The default must
  remain fully automatic when no choice is made.
- Define authentication and TLS/network exposure before allowing phones or
  other non-loopback clients to control executors.
- Finalize safe directory-role rules for initial browsing, rip staging, encoded
  staging, and Jellyfin TV/movie roots. Merely configuring a library path must
  not authorize encoding or organization into it.
- Choose the exact Parent Trap edition/region in DVDCompare before treating its
  listed extras as authoritative. The current evidence supports the 2005
  Region 1 2-Movie Collection, but catalogue adapters still need a general
  scored release-selection workflow rather than title-specific rules.
- Select the Windows installer technology and stable installed-launcher
  behavior. Uninstall must preserve user configuration, logs, manifests, and
  media, and automatic launch at Windows sign-in is out of scope unless
  separately requested.

## Exact Recommended Next Step

The first Parent Trap special-feature run completed and verified titles 0-2,
then stopped at title 3 after a hardware-level medium read error. The disc was
relocated and a targeted read-only inventory completed with 14 titles, 31
streams, and no warnings. No media process remains active.

A generic saved-data-only resume planner is now implemented and focused safety
tests pass. It validates the original bound digest, original inventory, fresh
metadata-identical inventory, and prior append-only event log; excludes only
explicitly completed jobs; and routes every unfinished job to a new
collision-refusing staging directory. Future MakeMKV error messages also redact
embedded hardware identity. Existing evidence logs and all completed or partial
outputs remain untouched.

The exact 10-title resume was authorized and completed successfully. Titles
3-12 produced 3.53 GiB of verified staged output with no fatal or paused event.
Together with the first run, all reviewed titles 0-12 have now completed;
excluded title 13 remains unripped. The earlier title-3 partial and completed
outputs remain untouched, and nothing was renamed, moved to a library, deleted,
ejected, or transcoded.

Performance observation: the current safety executor launches one
`makemkvcon` process per title. Each invocation reopens and rescans the disc,
causing roughly two to five minutes of overhead per title even for short
features. This is materially slower than the MakeMKV GUI, which opens the disc
once and writes multiple selected titles. The next ripping-engine step is to
research and synthetic-test a single-open selected-title batch adapter (or a
strictly bounded all-eligible-titles strategy) while retaining the immutable
selection manifest, collision-refusing per-file finalization, verification,
append-only events, STOP behavior, and resumability. Do not experiment against
a physical disc until command construction and saved-output parsing are tested.

A single-open batch foundation now exists in
`disc/batch_ripper.py` but is deliberately not exposed through the CLI. The
installed MakeMKV help documents `mkv <source> <title-id> <destination>` and
does not document arbitrary multi-title selection. The experimental adapter
uses the conventional `all` selector only when a complete saved inventory
proves one `--minlength` cutoff selects exactly the authorized title set; all
other subsets fall back to refusal and the existing per-title executor. It
also refuses collisions, unsafe or duplicate source output names, multiple
drives, and library destinations; verifies the exact output-name set and
sizes; and preserves partial or unexpected files on failure. It supports
redacted events, STOP, timeout, fatal-error, and keyboard-interrupt handling.
Eight focused batch tests pass, focused batch/ripper checks pass 24 tests, and
the full suite passes 377 tests with five pre-existing audio warnings. No disc
or real media was accessed while initially developing this adapter.

The owner then authorized read-only FFprobe inspection of the exact 13 verified
Parent Trap MKVs. Manifest-derived paths were checked first; all were distinct,
present, and nonempty, and the successful resume copy of title 3 was selected
instead of the preserved failed partial. Sequential FFprobe inspection
completed for titles 0-12 with sanitized, path-free reports. Titles 0-11 each
contain one audio stream; title 12 contains four stereo audio streams.

Saved-runtime comparison retains strong catalogue matches for titles 0-3 and
5-10. Titles 4 and 11 are both approximately 102 seconds and remain ambiguous
between the short song and production-gallery entries. Title 12 is
approximately 145 seconds with four audio streams and remains a multi-audio
Sound Studio representation requiring content evidence before final naming.
The next special-feature evidence step should be narrowly limited to titles 4,
11, and 12: plan collision-refusing contact sheets/OCR for all three and
audio-stream-specific sampling for title 12. That requires new explicit
authorization to read those exact MKVs and create derived evidence; the
FFprobe authorization does not authorize extraction or transcription.

The owner subsequently authorized concurrent derived-evidence collection for
titles 4, 11, and 12. A generic explicit-file evidence adapter was implemented
and synthetic-tested. It preflights all collisions, runs at most three
independent items concurrently, creates 3x2 contact sheets, stores OCR text
privately, extracts only authorized audio streams to short WAV samples, and
returns path/dialogue-free metrics. The first run completed titles 4 and 11
but isolated a Windows text-decoding failure on title 12 after its contact
sheet. UTF-8 replacement decoding was added and regression-tested; title 12
then completed in a new evidence directory with four distinct audio samples.
The failed directory was preserved and nothing was overwritten.

Visual review resolves title 4 as `Production Gallery` and title 11 as
`Let's Get Together`. Title 12 is `Sound Studio: The Girlfriend`; all four
audio samples are distinct, consistent with the reviewed disc description's
dialogue-only, music-only, effects-only, and composite options. The catalogued
`Sound Studio: Twin's Revenge` remains absent from the MakeMKV title inventory
and must be recorded as missing/menu-or-PGC-addressed evidence rather than
forced onto another title. No Gemini call was needed.

A saved-data-only minimal single-open physical-validation plan was also
generated. It proposes `selector=all`, `--minlength=1056`, and exactly titles
0 and 6, estimated at 1,753,133,056 bytes (about 1.63 GiB), under isolated
`batch-validation/ac04b9bd198758b3` staging. The manifest remains
`execution_authorized: false`. A synthetic binder/executor now enforces the
exact digest and title count, fresh inventory identity, collisions, free
space, STOP/timeout, and redacted logs before calling the experimental batch
adapter.

The owner authorized a fresh read-only scan followed by that exact two-title
physical validation. The scan remained metadata-identical with 14 titles, 31
streams, and no warnings. One MakeMKV process opened the drive once and
reported `Copy complete. 2 titles saved.` with return code zero. The initial
post-run verifier deliberately refused promotion because MakeMKV renamed
original title 6 from the inventory suffix `_t06` to selected-output ordinal
`_t01`. Both outputs were preserved without rename, move, overwrite, deletion,
or transcode.

The generic adapter was then hardened to require a strict inventory `_tNN.mkv`
suffix matching each original title index, sort selected titles by original
index, and predict contiguous batch ordinals. A new public read-only verifier
confirmed the preserved output set and sizes exactly: title 0 mapped
`C6_t00.mkv` to `C6_t00.mkv`, while title 6 mapped `D2_t06.mkv` to
`D2_t01.mkv`. The append-only run log retains the original refusal followed by
a path-free post-validation success event. The physical single-open behavior
is therefore validated without a rerip. The preserved validation outputs must
not be moved or deleted without separate authorization.

The single-open adapter is now integrated into the regular `plan-rip` and
`execute-rip` boundary. New manifests contain only a path-redacted inventory
signature, selected title indexes, eligibility, and the exact cutoff; private
MakeMKV output names are not serialized. `execute-rip --fresh-inventory
<report.json>` binds an explicit metadata-identical fresh report and selects
single-open execution only for eligible drives. Changed reports stop before
execution. Ineligible drives, older manifests, and drives without an explicitly
supplied fresh report retain per-title execution.

The new per-drive orchestrator preserves parallel-across-drives operation and
isolates drive failures. It never retries a failed single-open operation by
title because that could duplicate partially written media. Exact verified
batch outputs may follow the already-authorized manifest finalization into a
flat `Season XX` folder only after all final collisions are checked before
MakeMKV starts. Synthetic tests cover CLI routing, redacted proof persistence,
fresh-report mismatch refusal, eligibility fallback, selected-output ordinal
renumbering, flat-season finalization, collision refusal, no retry after batch
failure, and unaffected-drive continuation. No disc or media operation ran
during this integration work. The full suite now passes 413 tests with five
pre-existing audio warnings.

The first server handoff is now implemented as a saved-report-only preview.
`POST /rip/preview` accepts explicit preflight JSON paths, reviewed media
contexts, and an optional existing output root. It builds the rip manifest in
memory, rebinds those same reports, chooses single-open or per-title strategy
per drive, checks staging and final-name collisions, and returns only redacted
strategy data and relative destinations. It does not write a manifest, discover
or access a disc, invoke MakeMKV, create directories, or expose any execution
route. Every response states `execution_authorized: false`.

The web frontend now contains a preview-only `Disc Pipeline` screen. It accepts
explicit saved report paths, a canonical series/season, and an optional output
root, then displays selected strategy, exact runtime cutoff, title count,
estimated size, relative destination, collision state, excluded discs, and the
non-authorizing preview digest. It intentionally has no start or confirmation
button. Frontend lint and the production TypeScript/Vite build pass.
The full Python suite now passes 418 tests with the same five pre-existing
audio warnings.

The durable orchestration state boundary is now implemented with SQLite.
It persists opaque job IDs, immutable path-redacted previews, exact plan and
authorization digests, idempotency keys, and append-only events. It does not
persist report paths, output roots, commands, environments, credentials, or
disc labels. The tested states are `awaiting_review`, `authorized`, `queued`,
`running`, `pause_requested`, `paused`, `failed`, and `completed`. Invalid
transitions stop transactionally; retries with the same idempotency key do not
create another job or event; concurrent creation retries produce one job; and
reopening the database recovers the job and event history.

The API now exposes durable create/status/events plus exact-digest authorize,
start, pause, and resume controls. `start` currently performs only
`authorized -> queued`, and responses explicitly report
`executor_attached: false`; it does not invoke MakeMKV. The Disc Pipeline UI can
save a preview as a restart-safe review job and display its state, but it does
not expose physical authorization or execution controls. Frontend lint and the
production build pass.
The full Python suite now passes 424 tests with the same five pre-existing
audio warnings.

The private execution-binding and fake-dispatch boundary is now implemented.
Absolute saved-report paths, the output root, and media contexts are stored in
a separate local SQLite database and never returned in routine API responses
or public events. Durable job creation requires an output root and binds those
private values to the stable preview digest. The preview identity excludes its
volatile creation timestamp, so an unchanged saved plan can be revalidated
immediately before dispatch.

The dispatcher has no default physical executor. It accepts only an explicitly
injected executor, revalidates the private binding, fresh reports, exact plan
digest, review state, and destination collisions before atomically claiming a
queued job. Dispatch retries are idempotent, incomplete executor results fail
closed, and a process restart reconciles `running` or `pause_requested` work to
`paused` for output review. Tests use fake executors only.

All `/rip` routes now reject non-loopback clients and cross-origin/cross-site
requests. This is an interim local-control boundary, not phone authentication;
remote control remains disabled until a secure pairing/token design exists.
The web UI can preview and save a durable review job but still cannot authorize
or start a physical rip. API status continues to report
`executor_attached: false`.

Frontend lint and the production TypeScript/Vite build pass. The full Python
suite now passes 439 tests with the same five pre-existing audio warnings.

The thin production adapter from `BoundRipDispatch` to the existing guarded
parallel auto-orchestrator is now implemented and tested with an injected fake
queue runner. It requires an explicit MakeMKV executable, a new dedicated run
directory outside the media output root, a timeout, and an optional drive
bound. It preserves the existing per-drive strategy and refuses a result set
that does not exactly match every authorized job ID. It is not connected to
FastAPI, the web UI, or a default dispatcher executor, and no external program
was launched during its tests.

The synthetic end-to-end composition test now creates a durable job through
the real FastAPI router, records exact authorization, queues it, and hands it
through the private dispatcher and production adapter with a fake queue
runner. It verifies that routine HTTP responses contain neither saved-report
paths nor the absolute output root. The API still exposes no physical execute
route.

The exact recommended next step is the first live composition canary decision.
Before adding or invoking any physical execution composition root, inspect a
fresh saved inventory and present the exact immutable manifest digest,
physical drive/title set, title count and cutoff, output root, new run
directory, timeout, and maximum parallel-drive/job scope. Obtain explicit
authorization for that exact canary. If live execution is not yet desired,
continue instead with synthetic drive-monitor and automatic-policy state
transitions. Do not infer live authorization from prior implementation or test
approval.
Separately replace the stale configured HandBrake path through a safe
non-secret tool-path setting; the explicit validated path currently works.

Separately, rotate every configured credential that appeared in the
sandbox-blocked TMDb traceback. Store replacements only through the hidden
credential command; never paste them into chat or documentation.

Then generate a collision-checked Theatre aired-order rename/move plan that
places the reviewed files directly under `Season 03` and `Season 04`. Do not
execute that plan until it has been reviewed separately.

Separately, visually and audibly inspect the completed Dragons HandBrake sample
before planning a full-episode encode. Do not move encoded output into a media
library or discard any source yet.

## 2026-07-31 Reboot Recovery

A Windows reboot interrupted the active Theatre HandBrake batch. The durable
event log shows four verified completions, two active jobs terminated with the
same Windows `DBG_TERMINATE_PROCESS` code, and two later jobs that were
dispatched only after that systemic failure. Six previously completed Dragons
encodes also remain staged. No completed output was overwritten. Two Theatre
diagnostic partials remain preserved, and no media file was deleted, renamed,
moved, or transcoded during the recovery audit.

The HandBrake adapter now raises a typed process error containing a path-free
interruption classification. The batch executor stops dispatching new chunks
after Windows `DBG_TERMINATE_PROCESS`/`STATUS_CONTROL_C_EXIT` or POSIX
HUP/INT/TERM, while ordinary one-file failures remain isolated. Resume derives
attempt numbers only from the exact append-only event log, preserves every old
partial, and chooses a new collision-refusing `.retry-NNN.partial.mkv` path.
Unknown unlogged partials still block execution. A later restart accepts a
verified recorded final even when an older diagnostic partial remains beside
it; no partial is automatically removed.

Synthetic regression tests cover systemic interruption, suppression of the
next chunk, collision-safe retry, preservation of the prior partial, and
verified-final resume. The focused HandBrake suite passes 40 tests. The full
Python suite passes 442 tests with the same five pre-existing audio warnings.
Focused Ruff lint and format checks pass.

The exact recommended next step is a separately confirmed resume of only the
four unfinished Theatre jobs from the unchanged reviewed manifest and existing
run log, with two workers and no library placement. The executor must first
revalidate the manifest digest, all four recorded completed output sizes, all
source sizes, free space, and destination collisions. It must retain both
existing interrupted partials and create new retry partials. After all four
outputs verify, create a distinct collision-inspection plan before any move to
the media library. Parent Trap recovery remains a separate fresh-inventory
operation and must not be combined with this HandBrake resume.

## 2026-07-31 Pipeline Composition

The HandBrake-to-organization contract is repaired. Newly planned manifests
carry schema version 2, retain the original input basename in `source_name`,
and identify the encoded output with `destination_relative`. Version-1 batch
manifests remain accepted by the executor. TV organization now requires the
append-only HandBrake event log and encoded-output root, verifies the exact
manifest digest and every recorded completed output size, and refuses an
incomplete, missing, or changed encode. It no longer maps organization IDs to
the raw HandBrake inputs.

The local FastAPI control plane now has an explicit physical execute boundary
at `/rip/jobs/{job_id}/execute`. Preview, save, authorize, and queue remain
non-executing. Execute repeats the exact plan digest and authorized job count,
constructs a fresh production adapter from the explicit executable/new run
directory/timeout/parallel bound, revalidates private reports and collisions in
the dispatcher, and exposes no private paths in its response. The frontend now
supports review, exact authorization, queue, execute, status polling, PAUSE,
and STOP controls. Tests inject a fake queue runner; no external media program
or physical disc was accessed during this work.

The restartable four-stage pipeline engine now links `rip -> identify ->
transcode -> organize` with an immutable hashed JSON contract at every
checkpoint. Resume validates all completed contracts and begins at the first
unfinished stage. Failures retain only the exception type in the private
checkpoint. Concrete stage runners remain explicit; the engine never discovers
or launches media work by itself.

Special-feature execution is now also exposed through a guarded local API
boundary. It accepts only an exact bound manifest plus fresh saved inventory,
revalidates the digest and title metadata, requires the exact job count and a
separate confirmation, and delegates to the existing sequential,
collision-refusing executor. Tests continue to inject fake queue runners.

Focused Python tests pass for the pipeline, rip API composition, special-feature
executor, HandBrake batch/recovery, and organization handoff. Frontend ESLint
and TypeScript compilation pass. Vite packaging could not be rerun in the
current restricted sandbox because esbuild was denied its parent-directory
scan; the failure occurred while loading `vite.config.ts`, before application
bundling.

The next step is regression hardening: add direct API tests for execute refusal,
active PAUSE/STOP marker behavior, and special-feature API composition; then
run the full Python suite and package the frontend in a normal workspace. Only
after those checks should an exact live canary be presented for separate media
authorization.

## 2026-07-31 Serialized Downstream Queue

The pipeline now has a private durable item-level SQLite queue. Ripping retains
the approved one-worker-per-drive parallel model. All non-rip work shares one
global downstream claim: identification, any transcription/OCR/provider
fallback performed by identification, HandBrake, and organization cannot run
at the same time. Verified titles can enter identification as soon as their rip
finishes; they do not wait for other drives. Failed or review-required items
release the worker and do not block unrelated items. Pause prevents new claims,
retry returns only the selected item to its retained stage, and reboot recovery
requeues an interrupted item at the beginning of that stage.

The production rip adapter now has an exact completion sink. After result-set
validation it verifies each deterministic finalized MKV and size, writes a
private immutable verified-rip contract outside the media root, and admits it
to identification. The FastAPI rip execute composition installs this sink.
Routine job responses and queue events remain path-redacted.

Explicit stage adapters now exist. Identification invokes the existing matcher
in dry-run mode and produces a canonical episode contract without renaming.
Transcode consumes that contract, creates one collision-safe HandBrake job, and
produces a verified encoded-output contract. Organization consumes only that
verified output, refuses existing destinations, and verifies the final size.
Synthetic tests cover the complete adapter handoff, collision-safe queue
claims, global one-worker enforcement, review isolation, retry, pause, reboot
recovery, and verified-rip admission.

The web UI now polls and displays downstream queue state and exposes pause,
resume, and per-item retry. It states the one-global-worker resource policy.
Frontend ESLint and TypeScript compilation pass.

The downstream adapters are deliberately not started by a background worker
yet. Existing exact authorization covers MakeMKV only; it does not authorize a
particular HandBrake profile or library move. The exact next step is a combined
pipeline-authorization plan that binds the reviewed title/media IDs, HandBrake
profile and tool paths, encoded staging root, collision-checked library
destinations, move/copy policy, and job count. Once that immutable plan is
authorized, the server can attach the serialized worker and resume it safely
after restart without asking for each ordinary stage transition.
## Jellyfin resolution-version naming

- Post-transcode FFprobe verification now retains encoded width, height, and
  field order in the verified HandBrake result.
- The downstream transcode contract carries those verified fields to the
  organizer.
- Final television placement appends Jellyfin's required version delimiter and
  resolution label, such as ` - 1080p` or ` - 576i`, immediately before `.mkv`.
- The label describes the encoded output rather than the source or requested
  HandBrake profile.
- Existing exact resolution destinations still stop for review and are never
  overwritten automatically.
- A different version of the same episode also stops by default. Organization
  may place both resolution-labelled files only when the reviewed decision is
  passed explicitly as `allow_version_coexistence`; the encoded staging file is
  preserved while the item is held.
- Jellyfin's stable documentation explicitly describes this convention for
  movie versions. Jellyfin 12 adds episode-version support, while older servers
  may show resolution-suffixed episodes separately; the future conflict-review
  UI must therefore present version coexistence as an explicit user decision.

Focused verification:

- `uv run pytest tests/test_organizer.py tests/test_pipeline_adapters.py
  tests/test_handbrake_adapter.py tests/test_handbrake_batch_executor.py`
- `uv run ruff check` on the modified organizer, HandBrake, pipeline adapter,
  and focused test modules.

## Web settings and monitoring dashboard

- The Web settings page now exposes separate rip staging, encoded staging,
  Jellyfin television, and Jellyfin movie roots.
- It also exposes MakeMKV, HandBrakeCLI, FFmpeg, and FFprobe paths plus the
  default HandBrake profile name.
- Gemini primary and fallback credentials are now accepted by the existing
  secret-storage boundary and returned to the browser only as configured/not
  configured status with the provider management link.
- Riplex requires TMDb; its dvdcompare.net integration does not require another
  user API key.
- The pipeline page now polls recent durable rip jobs and serialized downstream
  queue items, showing disc and rip/identify/transcode/organize stage icons.
- The API explicitly reports whether automatic processing is requested and
  whether a background watcher is actually attached. It currently reports the
  watcher as unattached, so the UI cannot imply that an inserted disc is being
  processed.

Current limitation and exact next step:

- Implement the separately tested background disc watcher and combined pipeline
  authorization. It must bind tool paths, staging/library roots, HandBrake
  profile, disc-context fallback, conflict policy, and parallel-drive limit.
  Only then may `watcher_attached` become true and the automatic preference
  initiate read-only inventory scans and authorized collision-safe rips.

## Disc dashboard landing view

- The web application now opens on the Disc Dashboard instead of the legacy
  library-folder scan.
- Navigation labels the legacy matcher as Library Scan and the primary workflow
  as Disc Dashboard.
- The dashboard provides per-disc draft choices for TV episodes, movie, extras,
  or mixed main-title/extras content, plus the configured default HandBrake
  profile or a future custom profile.
- A synthetic-tested read-only drive watcher is now attached. `GET /rip/drives`
  returns only its cached, redacted slot state and never accesses hardware.
  `POST /rip/drives/refresh` requires an explicit confirmation and runs one
  MakeMKV `info disc:9999` discovery call; it never inventories titles or rips.
  The dashboard shows every returned drive as empty or loaded and performs no
  automatic physical polling merely because a browser is open.
- MakeMKV's invisible disabled placeholder records are filtered from the
  dashboard; visible physical drives remain listed even when their tray is
  empty.
- Some MakeMKV versions report additional enabled placeholder records with no
  drive description or device identifier. Those records are also filtered;
  a real empty optical drive remains visible because its hardware and device
  fields are present even when its disc label is blank.
- These choices remain UI drafts and are not execution authority. The next step
  is to add durable HandBrake profiles and bind each per-disc content/profile
  choice into the combined immutable pipeline authorization.
- Both per-disc controls now default to an explicit blank Automatic choice.
  Content hints are intended to change identification priority rather than act
  as hard filters: TV prefers episodic matching before movies; movie does the
  inverse; extras prefers special-feature classification; mixed evaluates main
  titles and extras; every preference may fall back only after its preferred
  strategy fails. A blank profile uses the configured default.

## HandBrake profile library and content hints

- A durable non-secret HandBrake profile library now exposes built-in AMD VCN,
  NVIDIA NVENC, Intel Quick Sync, and CPU x265 HEVC profiles. Custom profiles
  are validated and atomically stored outside the repository under application
  data; built-ins cannot be overwritten.
- The custom profile editor exposes every field accepted by the current safe
  HandBrake adapter: encoder family and compatible preset, constant quality,
  selective comb detection/decomb, reviewed content type, NLMeans preset and
  tune, a source audio layout preference, compatibility bitrate, stereo-first
  audio ordering, and subtitle retention. Preferences include disc default,
  stereo, 2.1, 5.1, 7.1, and highest channel count. Immediately before an
  authorized encode, a fixed FFprobe metadata query resolves the preference to
  the best available one-based source track for that individual file. It does
  not accept arbitrary CLI arguments that would bypass adapter validation.
  Audio profiles also accept ISO-639-2 language preferences and can retain all
  matching-language tracks, only the first matching track, or all languages.
  Language selection is resolved against the source metadata before the
  explicit HandBrake command is built.
  Profiles may retain only that preferred source stream or append every other
  source audio stream after the preferred stereo/original pair. Additional
  streams use codec copy where supported with the existing safe AAC fallback;
  no source stream can displace the reviewed preferred stream as the default.
  The profile editor also makes subtitle handling explicit: by default it
  retains all English (`eng`) subtitle/closed-caption tracks, with options for
  the first matching track, all languages, or none. The first selected track
  may be marked as the playback default. Burned-in text remains part of the
  video and is unaffected.
  Profiles also expose maximum resolution (source, 480p, 720p, 1080p, or
  2160p) and independent frame-rate policy. Source timing is the default;
  explicit VFR and fixed-rate PFR choices are separate. Built-in profiles can be customized into a new profile, and existing
  custom profiles can be edited or duplicated without changing the built-ins.
  Quality values can be set independently for 480p, 720p, 1080p, and 2160p;
  when resolution is left at source, a fixed FFprobe video-height query maps
  the source into the matching CQ bucket automatically. The general quality
  value remains a compatibility fallback if that metadata is unavailable.
  Selecting a profile for a disc also persists that profile ID as the local
  user's default for future newly detected discs. Choosing the automatic option
  leaves the saved default unchanged; this setting contains no secrets.
- The local `/rip/handbrake/profiles` API lists profiles and creates/replaces
  validated custom profiles. The settings page includes a profile creator and
  the Disc Dashboard selector lists the resulting library.
- HandBrake capability parsing and validation now recognize the four encoder
  families. Actual availability remains an execution-time requirement; no
  encoder or physical media was invoked while implementing this change.
- Optional `content_hint` and `handbrake_profile_id` fields are accepted in
  reviewed media contexts and preserved through private rip, identification,
  and transcode contracts. A selected profile is frozen by ID in the identify
  contract and an unavailable profile routes the item to review.
- The deterministic content policy establishes preferred-first fallback order
  for automatic, TV, movie, extras, and mixed choices. The existing TV adapter
  honors TV-first operation. Movie/extras/mixed-first items stop with a typed
  review code because dedicated movie and mixed/special-feature runtime
  identifiers are not attached yet; they are never silently sent through the
  TV matcher first.

Current limitation and exact next step:

- The drive-card choices cannot yet be safely attached by drive number because
  a disc can be swapped between refresh and execution. Implement automatic
  read-only inventory/job creation, bind the choices to the resulting complete
  inventory signature, and include that preference/profile binding in the
  combined pipeline authorization digest. Then attach dedicated movie and
  mixed/extras identification adapters before enabling no-touch execution.

## Windows optical-drive events

- FastAPI startup now attaches a hidden-window `WM_DEVICECHANGE` listener on
  Windows. Volume arrival/removal events are debounced and request exactly one
  cached MakeMKV drive-slot refresh; browser polling continues to read only the
  in-memory cache.
- The refresh coordinator never launches MakeMKV while a rip executor is
  attached. An event remains pending and one refresh runs after all active rips
  detach, preventing discovery/rip contention.
- FastAPI shutdown stops both the native message loop and refresh worker.
- Loaded-drive cards may display a sanitized MakeMKV disc volume label after a
  refresh. Hardware names and drive letters remain excluded, and labels are not
  written to orchestration jobs, events, or logs.
- A server started with discs already inserted still uses the existing manual
  read-only refresh for its initial snapshot. Subsequent Windows insertion or
  removal events refresh automatically.

## Spark handoff: current edge-case audit baseline (2026-08-01)

The latest safe troubleshooting pass was synthetic-only. It did not start
MakeMKV, HandBrakeCLI, FFmpeg, FFprobe, Whisper, OCR, or access physical discs
or media files. The focused command was run with a writable temporary root
because the default Windows pytest temporary directory is access-restricted:

```text
uv run --no-cache pytest tests/test_handbrake_adapter.py tests/test_handbrake_profiles.py tests/test_batch_ripper.py tests/test_rip_manifest.py --basetemp "G:\\CodexProject_MKV\\.pytest-troubleshooter-current"
```

Result: **78 passed**. Pytest emitted only two cache-path permission warnings
for the repository `.pytest_cache`; these did not affect test results.

The tested behavior includes encoder-family validation, CQ/resolution mapping,
audio default-language versus retained-language policy, missing-language
handling, subtitle selection policies, collision-safe MakeMKV staging, and
path-redacted planning. The broader queue/pipeline and HandBrake recovery
tests should be included in Spark's next synthetic audit.

Known follow-up: subtitle retention language selection is explicit, but a
separate language-aware subtitle *default-track* field and execution mapping
are not yet complete. Do not claim that choosing a subtitle language makes it
the playback default until that contract is implemented and tested.

Spark may run synthetic tests and static checks using a writable `--basetemp`
under `G:\\CodexProject_MKV`. Any live edge-case audit must first enumerate
the current drives, state the exact drives and read-only operation, and obtain
approval for that specific MakeMKV information scan. No live scan is implied
by this documentation or by passing tests.

## 2026-08-01 Synthetic Verification Cycle (post-merge, non-destructive)

Ran a broad synthetic verification pass with no media I/O.

- Command:

```text
uv run --no-cache pytest tests/test_handbrake_profiles.py tests/test_handbrake_adapter.py tests/test_handbrake_batch.py tests/test_handbrake_batch_executor.py tests/test_batch_ripper.py tests/test_pipeline_adapters.py tests/test_pipeline_queue.py tests/test_rip_dispatcher.py tests/test_content_policy.py tests/test_rip_api_composition.py tests/test_system_credentials.py tests/test_handbrake_batch_cli.py tests/test_organizer.py tests/test_organizer_cli.py tests/test_rip_manifest.py tests/test_rip_orchestrator.py tests/test_rip_preview.py tests/test_rip_execution_adapter.py tests/test_batch_validation.py tests/test_batch_validation_executor.py --basetemp "G:\CodexProject_MKV\.pytest-spark-audit"
```

Result:

- `182 passed`, `0 failed`.
- `pytest` cache warnings persist for repository-local `.pytest_cache` path write restrictions.

- Static and frontend checks:
  - `uv run ruff check` (touched Python modules/tests): passed.
  - `uv run ruff format --check` (touched Python modules/tests): passed.
  - `Set-Location mkv_episode_matcher/frontend; npm.cmd run lint; npx.cmd tsc -b; npm.cmd run build`: passed.

No external process touched discs/media.

No synthetic defect findings were introduced by this cycle. Next recommended
step remains the combined live authorization and pipeline attachment work under an
explicit approved immutable batch.

## 2026-08-01 Drive-failure recovery and dashboard status

Implemented a synthetic-only, path-redacted recovery boundary for parallel rip
failures. The parallel orchestrator now retains verified results from unaffected
drives and the failed drive indexes without retaining media paths. Verified
results are admitted to the downstream queue even when another drive fails.

The durable failure event records an error category and opaque completed job
IDs. A confirmed retry revalidates the original private binding and authorized
plan, accepts only collisions belonging to those recorded completed outputs,
and dispatches only unfinished titles. A partially completed single-open drive
falls back to per-title execution. Unfinished titles restart from the beginning
in a new run directory; existing finals, partials, and unknown collisions are
never overwritten or removed.

The Disc Dashboard now shows the failed drive, categorized status, preserved-
partial warning, recommended actions, and a confirmed **Retry unfinished
titles** control. Recommendations cover timeout, I/O/connection, collision,
storage, interruption, and MakeMKV failures.

Verification was synthetic only. Focused Python tests passed (`22 passed`),
focused Ruff checks passed, and frontend ESLint, TypeScript, and production
build checks passed. No MakeMKV, HandBrake, FFmpeg, optical disc, or media file
was accessed. A future live retry still requires a new run directory and the
existing explicit execute confirmation.

## 2026-08-01 Manual startup-disc pipeline preparation

The Disc Dashboard now offers **Start pipeline for this disc** for a loaded
drive even when the disc was inserted before the HTTP server started. A
completed or failed historical job on the same physical drive does not hide
the option for a newly inserted disc.

The action requires a clear read-only confirmation, inventories only the
selected drive with MakeMKV `info`, saves private sanitized evidence, and
creates the normal durable `awaiting_review` job. Optional content and
HandBrake-profile hints are bound into that job. With no canonical identity
yet, the plan stages under `Unmatched`; identification remains responsible for
finding the final series or movie identity. The action does not itself rip,
transcode, rename, organize, delete, or eject media. The resulting exact title
plan must still pass the existing review, authorization, queue, and execute
controls.

Synthetic verification passed (`14 passed`) together with focused Ruff,
frontend ESLint, TypeScript, and production-build checks. No physical drive or
real media was accessed during implementation.

## 2026-08-01 Multi-drive preparation queue and stale-staging recovery

The dashboard preparation controls now accept multiple loaded drives into a
visible client queue. The user may queue every drive immediately; MakeMKV
information scans remain sequential so preparation does not contend for drive
resources. Each drive displays either `Queued for preparation` or the active
read status.

New web-prepared plans bind a random, validated staging-attempt ID into the
immutable media context. Re-preparing the same physical disc therefore uses a
new isolated staging directory and never overwrites or deletes an earlier
partial attempt. Stable final basenames retain the disc fingerprint and title
index, so a real finalized-output collision still requires deduplication
review.

The review UI now distinguishes staging-only collisions, explains that the
earlier attempt is preserved, hides authorization while review is unresolved,
and offers **Prepare fresh isolated attempt** on the corresponding drive. A
web-prepared job is labeled as automatically saved rather than presenting a
misleading save-only action.

Synthetic verification passed (`23 passed`) using the configured writable
pytest base directory. Focused Ruff, frontend ESLint, TypeScript, and
production-build checks passed. No real disc or media operation was performed.

Queue isolation was also hardened: both review-required and media-specific
failed downstream items now release the single global downstream worker and
the dispatcher continues with unrelated queued media. Queue-database failures
still propagate because scheduler integrity would then be unknown. Regression
coverage confirms a review item and a failed item can remain held while a
healthy item proceeds through identify, transcode, and organize to completion.

The dashboard review display is now explicitly drive-selected. Completing a
later disc preparation no longer replaces the plan currently being reviewed.
Every drive whose newest job is `awaiting_review` is rendered red with a
**Review this disc** action; failed drives are also red with their recovery
action. Selecting a drive loads that exact durable job and preview, labels the
review with the optical-drive number, and scrolls to its available decisions.
Other drive cards and queued work remain independent.

## 2026-08-01 Automatic bonus-disc fallback

The normal web-preparation path now makes the optional content hint effective
during title selection. Explicit **Extras / bonus disc** mode proposes a
conservative set of plausible bonus titles, and **Automatic** uses the same
fallback only when no episode cluster can be selected. **Mixed** combines the
episode and plausible-bonus sets.

The fallback is saved-inventory-only. It holds titles shorter than three
minutes as menu/navigation candidates and holds a longer title when its runtime
matches the sum of multiple plausible individual features. These rules create
only an `awaiting_review` proposal; they do not authorize execution and do not
replace the reviewed-catalogue special-feature workflow for final naming.
Preview drive cards identify when automatic bonus fallback was used so the user
does not mistake the proposal for an episode match.

Synthetic verification passed (`27 passed`) for manifest, preview, and drive-
preparation coverage. Focused Ruff checks and formatting checks passed, along
with frontend ESLint, TypeScript, and production build. No physical disc,
MakeMKV, FFmpeg, HandBrake, or real media file was accessed.

## 2026-08-01 Special-feature dashboard and downstream attachment

The Disc Dashboard preparation boundary now evaluates reviewed, provider-neutral
special-feature catalogues for Automatic, Extras, and Mixed discs. Catalogue
selection is saved-data-only and requires a uniquely best release with multiple
strong global runtime assignments; a weak or tied catalogue is never forced.
The proven Parent Trap release catalogue is packaged as the first built-in
catalogue. Additional reviewed catalogues can be installed as JSON files in the
local application-data `feature-catalogs` directory without changing planner
code.

When a catalogue is selected, the exact title indexes, catalog/release IDs,
library identity, feature assignments, audio policy, and evidence requirement
are stored in the immutable private media context. Rebinding and restart resume
therefore rebuild the same selection from the same fresh inventory. The public
preview labels this as `reviewed-special-features` but does not expose catalogue
paths or private media paths.

Verified strong feature matches now enter the serialized downstream queue with
Jellyfin-compatible movie extras destinations. The episode matcher is not
called for those items. Ambiguous, duplicate, or fingerprint-required items
stop at `special_feature_evidence_required`, release the global worker, and
allow unrelated items to continue; they are never assigned a guessed name.
Organization remains collision-refusing and appends the normal resolution
version label after a verified staged transcode.

Synthetic verification passed 80 focused catalogue, special-feature, rip API,
dispatcher, queue, and downstream-adapter tests. Focused Ruff checks and format
checks passed, as did frontend ESLint, TypeScript, and the production build. No
physical disc, real MKV, MakeMKV, FFmpeg, HandBrake, provider request, or
credential was accessed.

The awaiting-review dashboard language now describes outcomes rather than the
internal authorization transition. A collision-free review offers one primary
**Save these titles and add to rip queue** action and states explicitly that it
does not start MakeMKV, overwrite files, remove earlier attempts, or eject the
disc. Separate actions inspect the selected title list, keep the durable review
on hold, or perform a newly confirmed read-only inventory for a fresh review.
Authorization and queue admission are combined in the UI while the final
physical-rip confirmation remains separate.

The reviewed special-feature preview now keeps raw MakeMKV outputs in isolated
collision-safe staging instead of presenting a misleading
`TV Shows/Unmatched/Unmatched` final destination. Each planned title displays
its own reviewed feature name, Jellyfin extras category, and whether the match
is catalogue-backed or still needs evidence. The single-open cutoff is labelled
as MakeMKV's minimum title length and explained as a menu-title exclusion
boundary. Existing durable reviews remain immutable; these presentation and
staging corrections apply after creating a fresh review.

Regression coverage caught and repaired a stale per-title catalogue lookup
that initially repeated the last feature name for every title. Verification
passed 30 focused manifest, preview, and drive-preparation tests, focused Ruff
checks and format checks, frontend ESLint, TypeScript, and production build. No
physical disc, real media, or external media program was accessed.

## 2026-08-01 Collision choices and prior title outcomes

Collision review now offers two real plan operations. **Rip only missing
titles** derives a new immutable review containing only jobs whose planned
output and staging locations are absent. **Rip all titles again as replacement
copies** derives a new attempt for the full selection using a fresh isolated
staging namespace. Neither operation overwrites or deletes a completed file or
partial. Replacement of an older completed file remains a later, separately
confirmed organization decision after the new output verifies.

The downstream SQLite store now retains a path-redacted title outcome keyed by
the stable disc-inventory fingerprint and MakeMKV title index. A completed
identification records the episode/feature name, episode ID when applicable,
and relative Jellyfin name. Fresh disc reviews project those prior outcomes
back onto the matching title cards. Existing private pipeline contracts are
scanned lazily to backfill older outcomes when their verified-rip basename still
contains the inventory fingerprint. No media content is opened for this
backfill; missing or malformed contracts are ignored.

Verification passed 22 focused queue, API-composition, drive-preparation, and
preview tests, focused Ruff checks and formatting checks, frontend ESLint,
TypeScript, and a production build. No physical disc, media file, MakeMKV,
FFmpeg, HandBrake, provider, or credential was accessed.

Collision review now also distinguishes a deliberate replacement intent from a
non-destructive replacement copy. **Deliberately replace existing completed
files** records `replace-after-verification` in the private media context and
propagates that policy through identify and transcode contracts. It is not
deletion authority: the new output must verify before the UI presents the exact
old/new destination confirmation. Partials remain ineligible for overwrite.

**Use verified existing rips and restart matching** avoids unnecessary disc
work. It resets only items with an unchanged durable verified-rip contract to
the serialized identify queue. Titles without such proof are reported as
requiring verification and are not trusted merely because a staging path
exists. The action performs no optical-disc access and no media mutation.

Verification passed 37 focused queue, adapters, API composition, and manifest
tests, focused Ruff checks, frontend ESLint, TypeScript, and production build.
No physical disc, media file, or external media program was accessed.

The verified-existing-rip recovery action is now shown for every
`awaiting_review` job, including reviews whose newly isolated staging paths are
collision-free. Recovery validates that each durable verified-rip contract has
the same inventory fingerprint and MakeMKV title index as the current review;
a generic `disc-01-title-NNN` ID alone is never sufficient to reuse media.

Queued jobs now offer **Remove from rip queue and return to review**. This
changes only durable control state from `queued` to `awaiting_review`, preserves
the exact plan and authorization history, and performs no media or disc access.
Verification passed 19 focused orchestration, queue, and API tests plus Ruff,
frontend ESLint, TypeScript, and production build.

Title inspection is now actionable rather than a scroll-only control. It opens
checkboxes for every planned MakeMKV title, with select-all and clear controls.
The checked set can create a new immutable rip review or restart identification
for only matching durable verified-rip records. The selection endpoint rejects
duplicates, empty sets, negative indexes, and indexes outside the saved review;
it binds a fresh collision-safe staging attempt without changing the original
durable job. Verification passed 19 focused API, queue, and orchestration tests,
Ruff, frontend ESLint, TypeScript, and production build.

Existing staging files that predate durable verified-rip records now have a
safe recovery path. The UI first searches only the job's privately bound rip
staging root for each exact collision-safe planned basename and presents a
path-redacted candidate list. Missing, empty, or duplicate candidates remain
held. A separate explicit confirmation runs read-only FFprobe verification on
only the checked candidates, rechecks their sizes, and admits successful files
to the serialized identification queue without reripping, renaming, moving,
overwriting, deleting, transcoding, or reading the optical disc. The recovery
plan is digest-bound and is recomputed immediately before verification.

Verification passed 13 focused recovery, API composition, and pipeline queue
tests; focused Ruff; frontend ESLint; TypeScript; and the production frontend
build. No physical disc, real media file, MakeMKV, HandBrake, FFmpeg, or
FFprobe process was accessed during implementation testing. An already-renamed
file that no longer retains its unique staging basename is intentionally not
auto-discovered and still requires a future reviewed canonical-file recovery
flow.

Recovery also treats the ordinal `disc-XX` filename prefix as session-local.
An older staging basename may be reused when its 16-character inventory
fingerprint and three-digit title index exactly match the current reviewed
disc, even if its earlier disc ordinal differs. The recovered job is rebound to
that exact basename before verification. Different fingerprints or title
indexes remain ineligible, and two matching candidates remain an ambiguity
rather than being chosen automatically. Fifteen focused recovery, API, and
queue tests pass after this compatibility correction.

Legacy special-feature execution output is now recoverable without trusting a
filename alone. Recovery groups `special-<token>-title-NNN.mkv` files by their
reviewed-plan token and accepts a cohort only when exactly one token contains
the complete current title-index set and every file size equals the saved disc
inventory size. Incomplete earlier attempts are ignored; multiple complete
cohorts remain ambiguous. The zero-candidate UI now explicitly explains that
verification is disabled instead of silently returning from a button click.
Seventeen focused recovery, API, and queue tests, Ruff, frontend ESLint,
TypeScript, and the production build pass. Diagnosis inspected filenames and
sizes only; it did not open media content or invoke an external media tool.

The initial special-cohort recovery check was too strict because MakeMKV's
saved inventory size is an estimate: the observed completed filesystem sizes
were consistently about two to three percent smaller. Recovery now permits a
bounded five-percent estimate variance (with a one-MiB minimum allowance) only
inside the already strict unique-complete-cohort rule. It still requires the
exact complete title-index set and a single plan token; zero-byte files,
larger size discrepancies, incomplete cohorts, and competing complete cohorts
are rejected. The active 13-title saved review now resolves through metadata
to 13 candidates, zero missing, and zero ambiguous. Nineteen focused tests and
Ruff pass. No MKV content or external media process was accessed.

Automatic mode now starts a durable identification-only background consumer
after the matching engine finishes warming. It claims only `identify` items,
one globally at a time, and continues past media-specific review/failure states
so unrelated items are not blocked. Successful identification advances an item
to `transcode · queued`; the worker deliberately cannot claim transcode or
organize because no combined HandBrake/library authorization is yet bound to
these queue items. Shutdown signals and joins the worker. Twenty-two focused
queue and application tests plus Ruff pass. No real identification, external
media process, transcode, or organization operation ran during testing.

The downstream dashboard now always shows separate **Start / resume authorized
work** and **Pause downstream queue** controls. Start/resume clears the durable
pause flag and lets the background worker claim permitted work; it never
bypasses a per-item review state or grants a missing stage authorization. When
items are `transcode · queued`, the UI explicitly states that they are ready
but held until the HandBrake profile, encoded staging root, and downstream
authorization are reviewed. Frontend ESLint, TypeScript, and the production
build pass.

Queued transcodes now have a concrete two-step web authorization flow. **Review
and authorize transcoding** builds a path-redacted SHA-256 identity over the
exact currently queued media IDs, immutable identification-contract hashes,
saved default HandBrake profile settings, configured HandBrake/FFprobe tools,
and encoded staging root. The review displays the exact item count, IDs,
profile, and digest without exposing private paths. **Start this exact
transcode batch** recomputes that identity, refuses any changed item set or
configuration, and starts a daemon batch restricted to those exact IDs and the
`transcode` stage. Queue claiming remains globally serialized. The existing
one-file adapter preserves collision partials and verifies with FFprobe;
organization remains unauthorized and cannot run through this batch.

Fifteen focused authorization, queue, and API tests, Ruff, frontend ESLint,
TypeScript, and the production build pass. No HandBrake, FFprobe, real media,
or library operation ran during implementation testing.

The transcode review now presents the full saved HandBrake profile list and
binds the user's selected profile into both the preview digest and execution
request. Changing the selector invalidates the prior preview. Tool failures are
reported separately for HandBrakeCLI and FFprobe, and the warning provides a
direct **Open settings to fix tools** action. Current public configuration
diagnostics showed that FFprobe exists and the custom default profile exists,
but the saved HandBrakeCLI path no longer points to a file; no configuration
value was changed automatically. Backend profile tests, Ruff, frontend ESLint,
TypeScript, and the production build pass.

Windows tool discovery now searches for an exact `HandBrakeCLI.exe` in PATH,
the standard installed location, and bounded download-folder roots (maximum
three directory levels and 2,000 directories, without following symlinks).
This supports portable HandBrakeCLI bundles without indexing arbitrary media
or launching the executable. The currently available portable CLI was found
under the user's downloads area; the UI still requires **Save Configuration**
before replacing a stale saved path. Five focused discovery/configuration tests
and Ruff pass.

Web-saved non-secret executable paths now remain authoritative after reload.
Previously, a stale `.env` or process-level tool path was applied after JSON on
every load, making a successful Settings save appear to revert. Environment
values remain authoritative for credentials, but MakeMKV, HandBrakeCLI,
FFmpeg, and FFprobe environment paths now act only as defaults when the JSON
configuration has no saved value. Eleven focused configuration and
special-character tests plus Ruff pass. No `.env` file was opened or changed.

Settings now validates every nonempty executable path before saving. The path
must be an existing file with the expected MakeMKV, HandBrakeCLI, FFmpeg, or
FFprobe basename. A failed check returns field-specific errors, highlights the
affected input, and does not save configuration or submitted credential
updates. Validation never launches the executable. Ambiguous special-feature
queue items no longer offer a misleading retry button: the dashboard explains
that contact-sheet/OCR/audio evidence or a reviewed manual assignment is
required. New disc reviews now retain candidate feature IDs for that future
resolution action. Nine focused save/review tests, Ruff, frontend ESLint,
TypeScript, and the production build pass.

The queue action is now explicitly **Assign a HandBrake profile to this queued
batch**, separate from the tool-path repair action. A reviewed batch profile
has execution precedence over any older per-disc profile frozen in an
identification contract, and the verified transcode contract records the
actual override profile ID. This prevents a newly selected queue profile from
being silently ignored. Ten focused pipeline-adapter and authorization tests,
Ruff, frontend ESLint, TypeScript, and the production build pass.

Ambiguous bonus-feature items now expose three durable review choices in the
disc dashboard: use Gemini after local evidence, choose a name manually, or
leave the item on hold. The saved non-secret setting **Use Gemini as the final
fallback** automatically records the Gemini path when local identification
ends in `special_feature_evidence_required`; it does not contact Gemini. The
item remains at identify/review and therefore cannot reach HandBrake with an
unknown name, while unrelated queue items continue. The UI presents an
external-data warning and the queue event log records only the path-free review
code. The next implementation step is the separately guarded local-evidence
collector and schema-constrained provider execution boundary; no live Gemini
request was made by this change.

The downstream dashboard now displays the matched title from the private
identify/transcode contract while retaining the stable `disc-XX-title-NNN`
recovery ID as technical information. Queued organization items explain that
their encode is verified in staging and has not yet been moved. A new
path-redacted organization preview and exact authorization endpoint binds the
queued contract digests, configured TV/movie roots, resolution-version target,
and collision set. The UI exposes **Review placement into Jellyfin** and refuses
the batch when an exact destination already exists. A separate saved setting
may enable automatic organization of collision-free verified encodes on server
startup; collisions still stop for review and overwrite is never automatic.

The Gemini ambiguity action now queues real bounded work instead of only
changing a review label. One confirmed batch reads only the exact held MKVs,
runs FFprobe plus the existing sequential CPU Whisper/FFmpeg sampling fallback,
and sends Gemini only up to three short excerpts per item together with the
remaining runtime-plausible reviewed-catalogue candidates. A structured answer
must use an allowed candidate and reach the confidence threshold before a new
immutable verified-rip contract is written and identification is requeued.
Failures remain held and retryable. Completed organization cards now state the
local completion time as **Moved into Jellyfin**, and saved disc reviews show a
known prior matched name ahead of the technical collision-safe staging path.

The web navigation now includes **Recently Finished**. It groups durable queue
results by local calendar day and shows the matched name, completion/review
time, stage outcome, stop reason, and a safe Jellyfin- or staging-relative
location after the optical disc is removed. Absolute private roots remain out
of the public response. New production queue admissions use the existing
collision-safe basename (including the inventory fingerprint) as the durable
media ID, preventing a later disc's generic `disc-01-title-NNN` identifiers
from replacing an earlier disc's history.

Recently Finished now groups records as day → expandable disc. The disc summary
uses the best known library title and shows completed versus attention-required
counts. Expanding it exposes title-level destinations and reasons. A held or
failed Gemini ambiguity can launch the confirmed local-evidence/Gemini workflow
directly from history, including after the physical disc has been ejected.
Full Windows Jellyfin paths are assembled only in the loopback browser from the
configured root plus the validated relative contract; absolute roots are not
added to queue events or durable public history records.
# 2026-08-01 — Recoverable source retention and finished-size reporting

- Added a non-secret `deletion_staging_root` setting and folder-browser field.
- Added a non-secret `retained_source_ttl_days` setting with a 30-day default.
  Retained-original notices in the dashboard and cleanup views now show the
  live expiry window from Settings.
- New transcodes retain the verified original-source identity in the private
  transcode contract. After a Jellyfin destination has been collision-checked,
  moved, and size-verified, organization may move that original into a unique
  per-media directory beneath the configured deletion-staging root. Existing
  archive paths are never overwritten. If the root is unset, or an older
  transcode contract has no retained-source fields, the original remains in its
  existing staging location.
- Organized contracts record the verified Jellyfin output size and retained
  source identity privately. Public pipeline responses expose only the output
  byte count and whether a retained source is currently available; they do not
  expose the private retained-source path.
- The Disc Dashboard queue and Recently Finished view now show the completed
  Jellyfin file size. Recently Finished provides per-disc `Re-encode this disc`
  and `Delete retained originals` actions when retained originals are present.
  Re-encode reuses saved identification and enters at the serialized transcode
  stage. Delete requires a digest-bound preview, exact file count, and a second
  confirmation; it affects only recorded files beneath the configured
  deletion-staging root and never Jellyfin files.
- Focused synthetic validation: 32 pytest tests passed across pipeline adapters,
  queue, API composition, and configuration; focused Ruff check and format
  checks passed; frontend ESLint, TypeScript, and production build passed. No
  disc, real MKV, MakeMKV, HandBrake, FFmpeg, or FFprobe operation was run.
- Fixed the Settings folder chooser so it renders as a modal over the user's
  current scroll position. Previously it rendered inline at the top of the long
  Settings page, making a successful click appear to do nothing when the user
  was viewing Media Pipeline Locations farther down the page. Frontend lint,
  TypeScript, and production build checks passed after the repair.
- Added left-navigation `Logs` and `System Cleanup` views. Logs reads the
  durable path-redacted pipeline event stream rather than exposing the raw
  application log. New Gemini failures retain a safe specific review code for
  insufficient audio evidence, unavailable catalogue data, or provider
  failure. System Cleanup groups retained originals by disc, requires a valid
  HandBrake profile for requeue, reuses saved identification, and provides an
  exact-preview deletion action that cannot affect Jellyfin files.
- Retained originals reaching their configurable TTL now produce a guarded
  cleanup popup. It shows the exact file count and size and supports durable
  1-, 7-, or 30-day postponement; expiration never silently deletes Jellyfin.
- Weak or silent local audio no longer prevents a confirmed Gemini fallback.
  The request may contain runtime plus the constrained remaining catalogue
  names with zero transcript excerpts and asks Gemini for a provisional
  one-to-one best choice. Low-evidence/low-confidence results are carried
  through identify, transcode, and organization as explicitly provisional.
  Disc Dashboard and Recently Finished show the provisional marker and
  confidence, offer an exact `Play for review` action through the Windows
  default media player, and provide a filename-stem box. A reviewed rename
  preserves `.mkv`, refuses invalid Windows names and destination collisions,
  and appends a new immutable organization contract/event.
- System Cleanup now also lists legacy completed items whose durable verified
  rip contract still points to an unchanged original in rip staging. A
  digest-bound, exact-count confirmation can move those originals into the
  configured cleanup root without touching Jellyfin, after which normal
  requeue/delete controls become available. Recently Finished now detects
  queued transcodes and provides prominent navigation to the Disc Dashboard's
  exact HandBrake-profile review and start controls.
- Core Settings now persists a validated, non-secret Gemini model ID. The UI
  provides a suggested-model chooser with custom model-ID entry, and the live
  ambiguity fallback uses this saved configuration. An existing `GEMINI_MODEL`
  environment value remains a migration/default source only when no model has
  yet been persisted; API keys remain environment-only.
- Queue views now show only actionable downstream work. Completed items remain
  in durable history and are presented under Recently Finished instead of
  continuing to occupy the global or selected-disc queue. When recovery creates
  a newer durable record for the same disc fingerprint and title index, queue
  views show only that newest record. Reviewed release repair likewise requeues
  only the newest held copy of each title, preventing duplicate downstream work.
- Fresh seasonless TV discs no longer receive an automatic hard-coded release
  assignment, including known Faerie Tale Theatre test media. Their selected-
  disc queue instead requests a canonical series name and offers the general
  all-season analysis path: inspect each newest held MKV, transcribe bounded
  samples once, fetch the complete aired TMDb catalogue, and run the existing
  ordered BM25/runtime sequence model across every season. Confident sequence
  assignments are written into new private contracts and requeued; ambiguous
  or failed analysis remains held with a typed review reason. The legacy
  reviewed-release endpoint remains diagnostic-only and is no longer offered
  as the normal dashboard solution.
- Planned Titles now overlays the newest durable identification result by disc
  fingerprint and title index. The immutable collision-safe rip destination is
  still shown as the original rip target, while a newly matched pretty name
  refreshes globally even when recovery changed the internal media ID.
- The selected-disc queue on Disc Dashboard now exposes the same global
  serialized worker start/resume and pause controls as the Queue page. Resume
  still cannot bypass HandBrake or organization authorization.
- Pipeline item stages now use a consistent visual state cycle in both queue
  views: completed stages are green, the actively running stage is animated
  blue, a queued current stage is amber, review is orange, failures are red,
  and future stages remain muted. Human-readable status text distinguishes
  waiting from active ripping, matching, transcoding, and Jellyfin transfer.
- The production transcode adapter now receives the configured TV and movie
  library roots and performs a read-only destination/episode-ID collision check
  before creating an encoded destination, run directory, or HandBrake job.
  Existing Jellyfin episodes therefore stop at `library_collision` before
  encoding; the organization-stage check remains as defense in depth. The Disc
  Dashboard now exposes transcode and organization review controls for its
  selected disc and reports when Start/Resume merely unpaused a queue whose
  remaining items are all held for review.
- Library collision inspection now also runs as part of the successful
  identify-to-transcode transition. On a mixed disc, only titles whose episode
  ID or exact destination already exists are held; unrelated missing episodes
  remain queued for HandBrake. Each held item exposes two exact-digest actions:
  discard only the new pipeline media, or replace from a verified encode after
  first moving the old Jellyfin file into collision-refusing deletion staging.
  Raw rips are retained when an already-encoded copy is discarded or replaces
  a library file. Synthetic tests cover both destructive decisions; no real
  media was used during implementation.
- Recently Finished now supports browser-persistent read and cleared state,
  including mark-all-read, clear-read, clear-all, and restore-cleared controls.
  These presentation controls never delete durable history or media.
- Distribution attribution was hardened: `THIRD_PARTY_NOTICES.md` retains the
  MKV Episode Matcher and Riplex MIT notices, `docs/ATTRIBUTIONS.md` documents
  external services and tools, Help contains TMDB's required notice and an
  approved TMDB logo, and the PyInstaller build copies these files plus
  recursive installed-package metadata into binary distributions.
## Failed rip replacement authorization (2026-08-01)

- The web rip confirmation now treats failed-partial preservation as an explicit
  opt-in. With it unchecked, starting a reviewed rip previews the exact isolated
  incomplete-attempt set and shows its file count and total size before removal.
- Cleanup is bound to the reviewed disc fingerprint, title indexes, and an
  immutable metadata digest. A changed plan, active physical rip, symlink,
  non-MKV/unknown file, path escape, or verified final output prevents cleanup.
- Older API clients remain preservation-safe by default. Destructive cleanup
  requires both the exact preview digest and a dedicated confirmation field.
- No physical disc or real media was accessed while implementing this boundary.

## Per-disc missing-items policy (2026-08-01)

- The disc dashboard offers an optional `Add missing items from this disc`
  policy. The choice is stored in the private media context and propagated to
  every verified-rip contract.
- Known prior results can be shown during preparation. Every successfully
  identified item is checked against the configured Jellyfin library before
  HandBrake; collisions are held per item while unrelated missing items keep
  moving through the global downstream worker.
- A same-named movie is not sufficient to skip an ambiguous edition or
  commentary-bearing title before its streams are inspected.
## Legacy queued-plan digest compatibility (2026-08-01)

- Queued jobs created before the special-feature, selected-title, episode-map,
  and existing-output-policy context fields were added can now be rebound when
  every omitted field still has its original safe default.
- Compatibility never removes a non-default policy or assignment from the
  authorization identity. Inventory proofs, selected jobs, destinations, disc
  bindings, and private/public binding agreement remain mandatory.
- The previously blocked six-title queued job passed a read-only dispatcher
  binding validation after this repair. No MakeMKV process was started.

## Sticky HandBrake profile default (2026-08-01)

- Each loaded disc retains its own HandBrake profile choice for the current
  dashboard session. Choosing a profile on one drive does not change the
  displayed or effective profile of the other currently loaded discs.
- The most recently selected explicit profile becomes the automatic default
  for discs detected later and is persisted for the next server session.
- Profile-default persistence now uses a dedicated validated API boundary. It
  refuses unknown profile IDs and reports save failures instead of silently
  changing only the browser state.
- Focused profile tests, Ruff checks, frontend lint, TypeScript compilation,
  and the production frontend build passed.
- No optical disc, media file, encoder, or external media tool was accessed.

## Reduced review-to-queue interaction and unmatched fallback (2026-08-01)

- Choosing a rip-collision policy now creates, approves, and queues the new
  immutable collision-safe plan in one action. Physical MakeMKV execution still
  retains its final exact title-count warning and confirmation.
- Restarting verified-rip identification and starting all-season analysis now
  resume the downstream scheduler automatically instead of requiring a second
  generic queue-resume click.
- Suggested series names remove complete `Season N` and disc/DVD suffixes. For
  example, `Dragons Race to the Edge Season 1 DVD2` now suggests
  `Dragons Race to the Edge`.
- If local all-season sequence matching remains ambiguous, the user has enabled
  automatic Gemini fallback, and the analysis confirmation permits external
  fallback, bounded transcript excerpts can be ranked only against the fetched
  TMDb episode catalogue. Results are one-to-one and recorded as provisional
  with confidence. Missing catalogue or evidence still stops safely.
- Eleven focused backend tests, Ruff, frontend lint, TypeScript, and the
  production frontend build passed. No live media or provider was accessed.

## Explicit season context and automatic restart analysis (2026-08-01)

- Disc preparation now recognizes an explicit `Season N` phrase in a MakeMKV
  volume label. `Dragons Race to the Edge Season 1 DVD2` becomes series
  `Dragons Race to the Edge`, season `1`, and TV-first identification. Generic
  `DVD2`, `Disc 2`, and `Volume 2` labels are never treated as season numbers.
- New jobs with reliable label context therefore enter ordinary season matching
  and do not stop at the general all-season analysis prompt.
- For older verified-rip records already held without season context, choosing
  restart matching now launches all-season analysis automatically using the
  cleaned series label. The separate Analyze button is no longer required for
  that recovery path.
- Fifteen focused tests, Ruff, frontend lint, TypeScript, and the production
  frontend build passed.

## Non-destructive queue clearing (2026-08-01)

- The global and selected-disc queue views now offer `Clear held items`, and
  ordinary failed/review cards offer `Clear from queue` for one record.
- Clearing changes only the durable queue state to `discarded`. Original MKVs,
  partials, encoded files, contracts, event history, logs, and library media are
  not renamed, moved, or deleted.
- Bulk clearing is atomic and accepts only failed or review-held records. If an
  item becomes active before confirmation, the entire selection is refused.
- Twenty-nine focused queue/content-policy tests, Ruff, frontend lint,
  TypeScript, and the production build passed. No live media was accessed.

## Existing-rip review and optical-drive ejection (2026-08-01)

- After verified existing MKVs are accepted for identification, the disc review
  now says they are processing instead of continuing to present `final-exists`
  as an unresolved rip collision. Planned titles retain the accepted status and
  current durable match information.
- Inserted-drive cards now have an explicitly confirmed manual `Eject disc`
  action. It resolves only the selected MakeMKV drive and refuses ejection while
  that drive has authorized, queued, running, or pause-requested rip work.
- Settings now include an opt-in `Automatically eject after a successful rip`
  preference. Automatic ejection occurs only after the complete reviewed job is
  recorded completed and every selected output has passed the existing rip
  verification boundary. Failure, timeout, pause, stop, a missing disc, or
  competing work for that drive prevents ejection. An eject failure is logged
  without changing a successful rip into a failed rip.
- Ejection uses the Windows storage-eject control against the exact resolved
  optical drive, retries compatible storage access modes, and falls back to the
  exact-drive Windows CD-audio tray command for optical drivers that reject the
  storage control. The existing-rip review now also includes a directly visible
  `Start / resume matching queue` action, and eject failures are shown in an
  immediate dialog instead of only in the page-level status area. Focused tests
  inject fake inventory and eject adapters; no physical disc was read or
  ejected while implementing this change.
- Drive refresh now privately caches the exact MakeMKV-index-to-Windows-letter
  mapping. Dashboard eject uses that mapping immediately and performs the slow
  MakeMKV lookup only when the server has not yet been primed. Eject requests
  have per-drive UI state, so one tray operation no longer disables eject on
  other idle drives.
- Selected-disc record collapsing no longer lets a newer discarded recovery
  attempt hide an older active review. Existing MKVs held for
  `unmatched_disc_analysis_required` are described accurately and the review
  action launches all-season analysis instead of a queue resume that cannot
  bypass the hold.
- Recovery analysis now carries an explicit `Season N` parsed from the current
  disc label into its request, filters the authoritative episode catalogue to
  that season, and writes the season back into the revised identification
  contract. Only genuinely seasonless/mixed discs use the all-season scope.
- Queue review summaries now enumerate their hold codes, explain the available
  resolution, and link to the affected cards. Clear, collision resolution, and
  transcode-plan failures are shown immediately. Deleting a collision copy also
  retires other held/failed queue records for the same disc fingerprint and
  title index without deleting their media, preventing an older recovery
  lineage from resurfacing as the same collision.

## Automatic inserted-disc pipeline (2026-08-01)

- The Windows volume watcher now passes each refreshed drive snapshot to a
  process-local automatic-rip coordinator when automatic processing is enabled.
  A newly loaded drive is admitted once; repeated refresh/poll events cannot
  duplicate the attempt. Removing the disc rearms that drive for its next
  insertion, and discs already present at server startup are admitted by the
  startup refresh.
- Each newly loaded drive receives its own worker. Collision-free, unambiguous
  plans are prepared, authorized, queued, and executed with the configured
  MakeMKV path and isolated recovery directory. Multiple inserted drives may rip
  in parallel while titles within each drive remain sequential. A plan that
  actually requires review remains held and is never forced through.
- Verified outputs proceed through identification. Confident, collision-free
  items are automatically transcoded with the configured default HandBrake
  profile and organized into the configured Jellyfin library; review-held items
  release the global downstream worker so unrelated items continue. Automatic
  eject remains conditional on complete verified rip success and its separate
  setting.
- Settings now expose `Remember the last selected profile for future discs`.
  When enabled, a per-disc profile selection is saved as the default for later
  insertions and server restarts; existing disc overrides remain unchanged.
- Every HandBrake profile card now has a default-profile radio control. The
  selected card is highlighted and labeled `Current default`; changing it uses
  the validated persisted profile endpoint and reports success or failure.
- Fourteen focused automatic-dispatch, API-composition, profile, and collision
  tests passed with fake drive/executor boundaries. Ruff, frontend lint,
  TypeScript, and the production frontend build passed. No physical disc or
  media was accessed while implementing this phase.

## HandBrake audio-profile clarity (2026-08-01)

- The profile editor presents the source-layout preference as six always-visible
  radio choices: disc default, stereo, 2.1, 5.1, 7.1, or highest channel count.
- The UI now explains the existing adapter behavior: the preferred original
  source-layout track is retained and a stereo AAC compatibility track is also
  created. `Put stereo compatibility track first` controls only their order.
- A live output-audio summary reflects the selected order and additional-track
  retention policy. Frontend lint, TypeScript, and the production build passed.
  No HandBrake, FFmpeg, disc, or media operation was run.
- Stereo, 2.1, 5.1, and 7.1 now each store an independent bitrate preference.
  An explicitly selected layout is emitted as an AAC track using that layout's
  bitrate, alongside the separately configured stereo compatibility track.
  Disc-default and highest-available remain source passthrough choices. Older
  saved profiles and manifests receive backward-compatible bitrate defaults.
  Fifty-four focused adapter/profile/authorization tests, Ruff, frontend lint,
  TypeScript, and the production build passed; the new layouts have not yet
  been validated against real media.
- Audio profiles now have explicit ordered primary and secondary outputs. This
  supports stereo-first plus 5.1-second, highest-available passthrough first
  plus stereo second, any other distinct pair, or no secondary output. The
  adapter selects a source track with enough channels for both outputs.
  Language retention remains independent: `all specified languages` with
  `eng` retains other English tracks such as commentary and alternate mixes
  after the primary/secondary pair. Duplicate output layouts are rejected.
- Settings and HandBrake-profile save results now appear as fixed, dismissible
  success/error notifications that remain visible at any scroll position.
  The configuration button changes to `Configuration saved` after a successful
  response. Frontend lint, TypeScript, and the production build passed.
- HandBrake profile validation now also appears inline beside `Save custom
  profile`; Profile ID and Display name are visibly required and invalid values
  receive specific guidance.
- Each HandBrake profile card can assign that profile as the general, 480p,
  720p, 1080p, or 4K default. Automatic transcode authorization binds the full
  resolution mapping, FFprobe selects the source-height bucket at execution,
  and an explicit disc/queue profile still overrides it. Missing resolution
  assignments fall back to the general profile.
- Queued but not-running downstream items can be removed individually or in a
  batch. Cancellation is atomic, records a durable event, and preserves every
  staged MKV, encode, partial, contract, and log. Running work remains
  uncancellable through this control.
- Thirty-nine final focused profile, authorization, adapter, and queue tests
  passed, as did Ruff, frontend lint, TypeScript, and the production build. No
  disc or media tool was run.
- Rip-review collision handling now offers a separately reviewed deletion of
  raw staged MKVs only when both the exact planned staging file and its prior
  matched Jellyfin destination still exist. The server returns a path-redacted
  digest/count/size preview, revalidates it before deletion, and never changes
  Jellyfin. Files with ambiguous identity, missing history, or a missing
  Jellyfin destination are excluded.
- Optical tray requests are serialized in the web UI. Later requests display
  `Queued to eject` or `Queued to open`, then run after the active tray command.
  Empty detected drives remain visible and expose `Open tray`. Windows eject
  now sends both the native storage control and independent MCI door-open
  command because some drivers acknowledge one method without opening the
  tray. Cancelling and ejecting a reviewed disc also cancels restart-stale,
  non-active plans for that same drive; a genuinely attached MakeMKV executor
  remains protected.
- Twenty-six focused orchestration, eject, drive-watcher, and staged-cleanup
  tests passed. Ruff, frontend lint, TypeScript, and the production build also
  passed. No optical drive, disc, MKV, or external media program was accessed.
- Gemini retry is now an exact per-item operation. The request names one or
  more explicit recovery IDs, validates that every item is still held in the
  identify stage, and durably records `gemini_analysis_running` before the API
  reports that work started. It no longer relies on a two-request UI transition
  or silently includes every Gemini-held item in the global queue. Both the
  disc queue and Recently Finished display an immediate item-local submitting,
  running, or request-error message. Focused regression tests, Ruff, frontend
  lint, TypeScript, and the production build passed; no MKV, physical disc, or
  Gemini provider was accessed.
- Disc Dashboard drive cards and the selected-disc review now consistently use
  the newest durable orchestration job for that physical drive. When a tray is
  reused, an older review for the prior disc is replaced in the open view by
  the newest saved review, preventing prior matched-title history from being
  displayed beneath the newly detected disc label. Frontend lint, TypeScript,
  and the production build passed; no disc or media was accessed.
- Automatic bonus-title fallback is now persisted as `extras` content instead
  of an unclassified TV context. The automatic downstream worker also refuses
  to send explicit movie, extras, or mixed batches through all-season episode
  matching. This prevents movie bonus discs such as the Parent Trap test case
  from displaying or running a TV-season analysis. Three focused tests and
  Ruff checks passed; no disc, MKV, or external provider was accessed.
- New rip manifests now prefix the collision-safe staging basename with a
  sanitized, title-cased disc label. For example, a disc label resembling
  `PARENT_TRAP_1961_PARENT_TRAP_II` produces a basename beginning
  `Parent-Trap-1961-Parent-Trap-II--` while retaining the ordinal disc ID,
  inventory fingerprint, and title index required for recovery and
  deduplication. Legacy opaque basenames remain supported. Fifty-three focused
  manifest, recovery, cleanup, and queue tests passed with Ruff checks; no
  existing media was renamed or accessed.
- Failed and review-held identification cards now offer both `Remove from
  queue — keep staged rip` and `Delete staged rip permanently`. Permanent
  deletion requires a separate confirmation, resolves and size-checks the
  exact verified rip beneath the configured staging root, refuses active
  Gemini evidence analysis, leaves Jellyfin unchanged, and discards the queue
  record only after deletion succeeds. Twenty-three focused queue/API tests,
  Ruff, frontend lint, TypeScript, and the production build passed; no real
  media was deleted or accessed.
- The staged-rip deletion validator now accepts both the original verified-rip
  contract used by failed identification and the later identified contract.
  A record first removed from the active queue may subsequently delete its
  preserved exact staged rip from Recently Finished. Discarded records expose
  that action only while the recorded source still exists with its verified
  size. Movie/extras/mixed plans also remain in isolated staging until their
  destination is identified, and readable labels preserve Roman numerals such
  as `II`. Forty-five focused tests, Ruff, frontend lint, TypeScript, and the
  production build passed; no real media was changed.
- Disc cards now aggregate downstream identification state and older active rip
  records for the same tray. A completed MakeMKV job is displayed as `rip
  completed`, not whole-pipeline completion; unresolved identification turns
  the card red with a review explanation. If automatic eject is blocked by an
  earlier job still marked active, the card states that reason and opens the
  earlier job's controls. The live Parent Trap test confirmed automatic eject
  was enabled but safely skipped for exactly that competing-job condition.
- Extras classification is now evaluated before the TV season requirement in
  the identify adapter. An extras item without a season routes to bonus-feature
  evidence and the configured Gemini fallback instead of
  `unmatched_disc_analysis_required`. Thirty-eight focused adapter, queue, and
  API tests plus Ruff, frontend lint, TypeScript, and the production build
  passed; no disc or media operation was performed.
- Startup drive reconciliation no longer automatically rerips a disc whose
  inventory fingerprint already has durable rip work. The initial startup scan
  still launches genuinely new inserted discs, while a known disc is held for
  review so verified output, partials, and unresolved identification can be
  reused safely. The dashboard's unmatched-disc recovery now offers separate
  TV-series and movie/TV-movie bonus-feature routes; the latter requeues an
  immutable `extras` context into the special-feature evidence path. Nineteen
  focused tests, Ruff, frontend lint, TypeScript, and the production build
  passed. The already active physical rip was not interrupted or changed.
- The movie/TV-movie bonus-feature recovery action now continues into bounded
  local evidence and the confirmed Gemini batch when automatic Gemini fallback
  is enabled, rather than stopping at `gemini_evidence_required`. Already-held
  titles also have one batch action to start evidence and Gemini for the whole
  selected disc. The confirmation explains the bounded external transmission;
  no MKV, path, credential, or full transcript is sent. Focused Python tests,
  Ruff, frontend lint, TypeScript, and the production build passed without
  accessing real media or contacting Gemini.
- Catalogue-free Gemini recovery now handles mixed and previously unknown
  discs instead of stopping when no reviewed Riplex catalogue matches. After
  bounded local FFprobe/transcript evidence is collected, one schema-constrained
  batch classifies each title as a movie, TV episode, bonus feature, menu, or
  unknown and proposes a filesystem-safe provisional title. Confident movie
  and bonus-feature results re-enter the normal identify, transcode, collision,
  and organize pipeline; uncertain or unsupported results remain in an explicit
  manual-review state. Recovery-suffixed media IDs retain their original title
  index. Synthetic matcher, fallback, adapter, queue, and API tests passed; no
  disc, MKV, credential, or external provider was accessed.
- Automatic processing now watches the durable downstream queue for newly
  identified transcode work, including items that arrive after delayed Gemini
  review or a server restart. It builds the same validated authorization plan
  with no profile override, so each source uses its configured 480p, 720p,
  1080p, or 2160p profile and falls back to the general default only when that
  resolution has no mapping. One shared lock prevents the original rip
  continuation and the background worker from authorizing the same batch, and
  HandBrake remains globally serialized. Twenty-three focused tests and Ruff
  checks passed; HandBrake and real media were not accessed.
- Server startup now reconciles interrupted `running` and `pause_requested`
  physical-rip records to paused review state before drive processing begins.
  These stale records therefore no longer prevent the existing post-rip
  automatic eject path; a drive can be released once verified ripping is done,
  while identification, transcode, organization, and review continue from
  staging. The frontend adds a dedicated `Needs Attention` navigation view
  backed by the same durable queue records and action handlers as the dashboard,
  including Gemini/manual review, collision choices, retry, hold/clear, and
  staged-source cleanup. Twenty-two focused backend tests plus frontend lint,
  TypeScript, and production build checks passed; no disc or media operation
  was performed.

## RipWeaver publishing and deployment status (2026-08-02)

- The project and GitHub origin now use the RipWeaver name. The active remote
  is `fajis1/ripweaver`; the original upstream remains configured separately
  for attribution and future upstream comparison.
- The web application title and navigation identify the application as
  RipWeaver. Generated frontend assets are committed so the packaged FastAPI
  server serves the same interface that passed the frontend build checks.
- Third-party attribution and licensing notes are maintained in
  `THIRD_PARTY_NOTICES.md` and `docs/ATTRIBUTIONS.md`. Local credentials remain
  outside Git in the ignored `.env` and Codex/Cloudflare authentication state
  remains outside the repository.
- The owner registered the RipWeaver domain family. The intended public
  architecture places DNS and a narrowly scoped catalogue API behind
  Cloudflare; PostgreSQL, Jellyfin, media roots, and the local RipWeaver control
  API remain private. The existing `/rip` routes remain loopback/same-origin
  only until secure pairing and authentication are implemented.
- The local Windows Codex installation now has Cloudflare account, Workers
  Bindings, Builds, Documentation, and Observability MCP endpoints enabled.
  OAuth completed locally so the callback reached the same machine running
  Codex. No OAuth URL, account identifier, token, or credential is stored in
  this repository. A new Codex session is required before those tools appear
  as callable capabilities.
- Manual tray ejection now distinguishes a genuinely attached process-local
  MakeMKV executor from stale durable `running` records left by an earlier
  server process. An explicit eject still refuses a live executor, but safely
  reconciles stale claims and returns inactive authorized/queued work to review
  before opening the tray. Drive refreshes also merge partial MakeMKV results
  with previously discovered slots, so empty trays no longer disappear from
  the dashboard after a partial refresh. Nineteen focused drive, eject, and API
  tests plus Ruff and formatting checks passed; no disc was read or ejected.
- Windows drive discovery now supplements MakeMKV's partial inventory with the
  operating system's complete optical-drive list. This keeps every empty tray
  visible after a server restart without testing media readiness or spinning a
  disc. The dashboard also binds a saved rip job to the currently observed disc
  instead of choosing history by reusable drive index; changing the disc label
  clears that process-local binding, while durable matching identity remains
  the inventory fingerprint plus title index. Focused drive, eject, preparation,
  and API tests plus frontend lint, TypeScript, and production build checks
  passed; no physical disc or media file was accessed.
- Disc identity is never derived from an optical-drive index. The index is only
  a temporary hardware address for a MakeMKV command. Durable identity is the
  full inventory fingerprint, which already includes the disc label and every
  title's index and size (therefore the title count and aggregate disc-title
  size), with runtime retained as an additional discriminator. Windows volume
  changes now invalidate all process-local dashboard bindings—even when a new
  disc reuses the same label—and only a new full inventory may bind a job again.
  On 2026-08-02 the owner requested a clean identity baseline; the three local
  control databases and prior pipeline contracts were moved to a recoverable,
  credential-free application-data backup. No media, Jellyfin output, settings,
  profiles, credentials, or logs were removed.
- Automatic rip planning no longer requires episode classification before
  MakeMKV. Every nonempty title of at least eight seconds is placed in the rip
  manifest regardless of whether metadata calls it an episode, movie, extra,
  play-all title, or review item; classification begins only after the whole
  selected disc has completed and verified. A partial failure on one disc does
  not enqueue that disc for identification, while another fully completed drive
  may continue independently. The dashboard labels its manual action as a retry
  when automatic processing is enabled rather than presenting manual start as
  the normal workflow.

## Restart-safe cross-kind identification dossier (2026-08-02)

- Verified rip titles now receive a private evidence dossier keyed by disc
  inventory fingerprint, title index, exact source size and modification time,
  ASR model, and sampling-policy version. A restart or retry reuses the cached
  bounded transcript excerpts only when that complete identity still matches;
  changed media or ASR policy causes a cache miss.
- The dossier records dialogue-free summaries for local TV sequence matching,
  Gemini episode ranking, movie/TV-movie/bonus classification, and final
  synthesis. Summaries are bounded to scalar scores, margins, candidate IDs,
  confidences, dispositions, and safe rejection codes. Provider transmission
  uses only the newest twelve summaries even though the private retry history
  remains restart-safe. Source paths and transcript dialogue are not copied
  into public queue events.
- A confirmed run now uses a bounded cross-kind route. TV-oriented input tries
  the local all-season sequence model, then schema-constrained Gemini episode
  ranking, then movie/TV-movie/bonus classification using the same evidence and
  earlier attempt summaries. A descriptive result of `tv_episode` automatically
  returns to all-season matching only when that branch has not already run.
  Each route runs at most once per cycle, preventing recursive TV/movie loops;
  an explicit later retry remains possible.
- Runtime-only evidence is retained when Whisper produces no usable dialogue,
  allowing the constrained provisional Gemini behavior instead of losing the
  inspection and retranscribing indefinitely.
- ASR debug logging no longer prints the temporary audio path or raw/cleaned
  transcript. It records only transcript character counts.
- Gemini episode results require two independent structured responses to agree
  on the same catalogue ID at or above the configured confidence threshold.
  Confident partial results advance independently while null, low-confidence,
  inconsistent, or runtime-incompatible titles remain review-only. A source
  whose runtime is consistent with a play-all/compilation title cannot be
  accepted as one ordinary episode.
- The deterministic sequence matcher always receives the complete canonical
  aired catalogue. Jellyfin-present/missing state is sent to Gemini as a
  tie-break annotation only and never removes an otherwise valid candidate.
  This preserves aired adjacency and prevents a present episode from being
  forced into an unrelated missing slot.
- Forty-five focused dossier, all-season, Gemini fallback, request-schema,
  partial-result, retry-history, library-awareness, and runtime-guard tests
  pass. Ruff check and format checks pass on every touched module and focused
  test.
- Queue responses expose only the dialogue-free branch/disposition history,
  and the dashboard renders it as an ordered `Identification tried` trail. A
  broader 116-test automatic-worker, queue, adapter, API-composition, and
  matcher suite passed;
  frontend lint, TypeScript, and the production build also passed.
- The full repository suite passed 671 tests after the supervised validation
  fixes. Its seven warnings are dependency deprecations plus the pre-existing
  inaccessible repository `.pytest_cache`; the required writable audit
  basetemp was used successfully.

The separately approved ten-file Faerie Tale Theatre validation completed in
an isolated queue. The first pass used FFprobe, FFmpeg, Whisper, TMDb, and
Gemini; later retries reused the exact cached dossiers and contacted only the
catalogue/provider layers. It exposed and fixed five defects: the durable queue
rejected the real `review-ambiguous` sequence disposition; library filtering
broke canonical adjacency; valid Gemini partial results were rejected as an
invalid whole batch; the private history retained more attempts than the
provider boundary accepted; and play-all titles could be assigned one episode.
The final two-pass consensus run advanced seven stable provisional episode
matches and held three titles: one inconsistent episode-length result and both
play-all titles. No physical disc was accessed, no live application queue was
changed, and no media was renamed, moved, transcoded, deleted, or organized.

The live queue subsequently exposed two backward-compatibility gaps. A local
sequence proposal did not apply the same play-all runtime guard as Gemini, and
older identified contracts could carry synthetic names such as
`Unmatched - S01E01 - Episode 1` into HandBrake. Local proposals now apply the
runtime guard per title, so valid episode-length titles may advance while a
compilation remains held. Identification and transcode adapters both reject
placeholder series assignments. The WebUI presents rejected legacy items with
`Remove placeholder and restart matching`, which restores the durable verified
rip as the identify input without rereading, renaming, or deleting media.
All-season handoffs now carry an identification-policy version; queued handoffs
created before the runtime fix are returned to review and recomputed from their
cached evidence rather than trusted retroactively.
Server startup now also reconciles interrupted downstream `running` claims;
previously it reconciled only physical-rip jobs, so a reboot could leave the
single global worker permanently occupied without a HandBrake process. The
placeholder guard now recognizes placeholder basenames even beneath a real
series folder and blocks both transcoding and Jellyfin organization. Recovery
may restart an already encoded placeholder from its preserved verified rip,
and the WebUI provides one batch action for every held placeholder title.
Failed all-season identification cards also expose `Play staged rip for
review`; it opens only the exact preserved MKV in the Windows default player
and does not change pipeline or media state.

Downstream queue claims are now stage-aware. Identification, transcode, and
organization each retain a one-item stage limit, but an organization move may
run while an unrelated title is transcoding. Per-item stage order is unchanged,
and organization still refuses an existing destination. This prevents a fully
verified encode from displaying `organize · queued` solely because HandBrake is
working on a different title.

Automatic disc-aware matching now revisits a
`gemini_descriptive_review_required` title after another title on the exact disc
becomes identified. The prior coordinator excluded that review code and
suppressed every later attempt by fingerprint alone, so newly settled siblings
could not unlock residual elimination. Attempt suppression now includes the
resolved same-disc title-index set: changed matching evidence permits one new
analysis, while unchanged evidence remains held without a retry loop.

Failed single-open whole-disc batches now re-enter preparation through the same
classifier-derived recovery boundary as failed per-title attempts. A failed
batch's complete zero-minimum acquisition inventory no longer turns tiny menu
or control titles into rerip requirements. Preserved exact staged candidates are
shown before a rerip can be authorized; after read-only verification, only
unrecovered relevant titles remain. When every relevant title is safely staged,
already in Jellyfin, or skipped, acquisition is complete and automatic eject is
eligible even though identification/transcode work may continue.

The failed-batch finder now preserves original MakeMKV output ordinals when a
recovery plan is narrowed. For example, relevant titles 1, 3, and 4 recover
from `_t01`, `_t03`, and `_t04`, rather than being incorrectly searched as
`_t00`, `_t01`, and `_t02`. Exact batch-cohort discovery also runs before the
broad staging-tree basename scan, avoiding a long UI fallback to zero results.
The same card accepts a reviewed TV basename in
`Series - SXXEYY - Episode Title` form without an extension. RipWeaver retains
the immutable staged basename, adds `.mkv` to the planned output, queues a
manual reviewed identification, and records the accepted title against the
disc fingerprint/title index when identification completes.
Live queue diagnostics exposed an automatic-analysis retry loop for legacy
contracts whose series context was `Unmatched`. The automatic worker now
recovers the canonical series from the path-free media-ID disc-label prefix
without treating a disc ordinal as a season, attempts a fingerprint only once
per worker lifetime, and resumes an orphaned `all_season_analysis_running`
batch once after a server restart. Ambiguous results therefore settle into
review instead of repeatedly contacting catalogue/provider branches.
Correcting one of those legacy placeholder matches also exposed an immutable
contract-name collision: the first identification had already reserved the
fixed `<media-id>.identify.json` name. Identification output now retains that
original audit artifact and writes a deterministic, content-addressed revision
when a later reviewed result differs. Repeating the same corrected result is
idempotent and reuses the same revision; transcode receives only the newest
queue-bound artifact.
Transcode retries now advance past either a preserved partial or an existing
private run-log directory. A failed preflight or interrupted first attempt can
therefore use `attempt-002` instead of repeatedly colliding with
`attempt-001`. Retained-source re-encode admission now reconstructs its
identified input from the verified transcode contract and writes a new
verified-rip contract bound to the retained original. Restarting identification
on a re-encode no longer falls back to the obsolete pre-archive source path.
The Disc Dashboard now keeps a fresh-rerip preparation action visible when a
disc has identification holds. A saved `awaiting_review` job therefore cannot
trap the user between analysis and an inaccessible rerip workflow. The same
action is available in the selected-disc existing-rip panel. Exact staged-file
deletion remains separately confirmed and is allowed for one eligible inactive
title even while MakeMKV is working on a different physical drive; its client
now handles non-JSON error responses safely and refreshes the rip-job view
after success.
Eighty-three related startup, automatic-worker, analysis, adapter, and queue
tests pass; frontend lint, TypeScript, build, Ruff check, and Ruff format checks
also pass. The complete
repository suite now passes 675 tests with seven pre-existing dependency/cache
warnings.

## 2026-08-05 - play-all aggregate detection

The regular MKV matcher and the unmatched disc analysis now share a
metadata-only play-all detector. After at least two contiguous episode matches,
an unmatched title is held for review when its runtime is within 5% of the
combined episode runtime and, when sizes are available, its size is within 35%
of the combined episode sizes. The title is preserved and excluded from the
missing-episode count; it is never renamed, deleted, transcoded, or organized
automatically. The UI labels these files as likely play-all aggregates and
shows the component episodes used by the decision.

## 2026-08-05 - Jellyfin-backed staging cleanup

System Cleanup now includes a read-only scan of configured rip and encoded
roots. An encoded file qualifies only when its `encoded-staging` relative path
maps to an existing Jellyfin library file. A ripped file qualifies only when a
private verified transcode contract links it to an existing encoded file and
library destination. The UI supports 7-day, 14-day, and all-eligible scans.
Deletion requires the exact fresh plan digest and file count, revalidates every
candidate before removal, never touches Jellyfin files, and does not run as an
unattended background action.

The same panel also offers `All staging files, including unbacked`. That
explicit broader mode scans rip staging, encoded staging, and configured
cleanup staging without requiring a Jellyfin counterpart. It refuses
to delete files beneath configured Jellyfin library roots and still requires a
fresh digest-bound confirmation before deleting anything. Nested staging roots
are de-duplicated during the scan.

Cleanup previews now classify candidates as backed up or not backed up and
group them by detected disc fingerprint. Each group has its own digest-bound
delete action while the full-scan delete action remains available. Known pytest
and sample scratch directories are excluded from the broad scan.
Disk labels now use the canonical series folder from `TV Shows/<Series>` when
available, followed by the disc ordinal; the fingerprint remains part of the
internal group identity so same-numbered discs do not merge.

Queue cleanup now treats an exact staged MKV that was already removed by the
staging cleanup tool as an idempotent deletion. Queued items with missing
staged sources expose a clear-record action instead of leaving stale work in
the active queue.

Disc preparation now permits only one inventory-and-planning request per
physical drive. Automatic preparation and manual retries receive an immediate
held response when that drive is already being prepared, preventing duplicate
MakeMKV `info` processes from stalling each other on one disc.

An inserted, inactive disc can now be explicitly forgotten from its drive
card. The fingerprint-bound orchestration jobs, private bindings, pipeline
records, and learned title outcomes are removed so preparation starts without
the previous classification. This metadata reset never deletes staged MKVs,
encoded files, Jellyfin media, or logs, and it refuses while rip or downstream
work for that fingerprint is active.

The drive card also offers a separate destructive reset for exact
fingerprint-named MKVs beneath the configured rip staging root. It first shows
the exact file count and size, then requires the unchanged preview digest and
count at confirmation. It does not scan or delete encoded output, Jellyfin
media, generic MKVs, or files belonging to another disc fingerprint.

Verified-rip queue handoff now preserves an older immutable contract and uses
a content-digest contract filename when a later retry produces different
verified source metadata. A successful rerip therefore reaches identification
without overwriting prior audit contracts or being mislabeled as a MakeMKV
failure.

Automatic all-season analysis now waits until every identification item for a
disc fingerprint has left the queued/running state. This prevents an early
subset from being matched while later titles from the same recovered disc are
still entering the sequence-analysis hold.

Disc-level all-season rematching now also excludes episode IDs already learned
for that exact disc fingerprint, including matches still waiting in transcode
or organization. A recovery rematch therefore cannot reassign those accepted
episodes merely because they have not reached Jellyfin yet.

The disc-level all-season review now exposes an explicit per-scan Gemini
fallback checkbox instead of silently inheriting only the unattended global
setting. The confirmation states the bounded external evidence scope, and the
request sends Gemini authorization only when checked. Safe pipeline failures
now log the specific path-free `PipelineQueueError` diagnostic rather than only
the exception class.

New verified-rip contracts also carry the complete reviewed title-index set for
their disc. Automatic sequence analysis requires that every expected index has
been admitted before it starts; a temporarily quiet queue is no longer treated
as proof that the batch is complete. Older contracts retain the conservative
legacy fallback, while new rips receive the durable admission barrier.

Library Scan now offers a smart pipeline for an explicitly reviewed MKV set.
It reads FFprobe metadata, classifies clustered episode-length titles as TV and
dominant feature-length layouts as movie, mixed, or extras, and records the
complete selected-file index set before queue admission. TV folders use the
same durable all-season sequence analysis and optional Gemini fallback as the
disc pipeline. Movie, mixed, and extras folders enter durable descriptive
review and may use the separately confirmed Gemini fallback. The existing
regular and unmatched-TV buttons remain available as manual overrides.

A loose folder scan cannot perform exact Riplex release-catalogue matching
without the reviewed disc inventory and release catalogue that establish title
representation. Smart classification therefore routes likely bonus content to
descriptive review instead of claiming an exact release match.

The Disc Dashboard now reports both current-title MakeMKV progress and
size-weighted whole-disc progress. Per-title runs aggregate every reviewed
title using its estimated byte size, with a median-size fallback when an
estimate is unavailable; single-open runs use MakeMKV's batch percentage.
Completed-title counts advance only after the existing MKV verification
boundary emits a path-free completion event, not merely when MakeMKV prints an
internal 100-percent progress sample.

Seasonless TV analysis now resolves the canonical series before requesting an
episode catalogue. An exact TMDb title is accepted directly; ambiguous or
empty searches may use the explicitly authorized schema-constrained Gemini
fallback, whose selected TMDb ID or proposed canonical title must validate
back through TMDb before episode matching begins. Disc Dashboard rematching
prefers the unanimous canonical series stored in the verified-rip contracts
over a drive-label-derived request such as a box-set volume suffix. Catalogue
and low-confidence series failures now retain distinct review codes instead of
appearing as a generic all-season failure. Existing cross-kind routing remains
in force: automatic evidence analysis can still classify unresolved content as
TV, movie/TV movie, bonus feature, menu, or unknown, and uncertain results stop
for review rather than forcing a TV identity.
## Season-bounded OpenSubtitles recovery (2026-08-08)

- Disc-level unmatched TV recovery now uses confirmed title history to establish
  a dominant-season hypothesis after at least two non-tied assignments.
- Cached Whisper excerpts are compared independently against OpenSubtitles for
  that season before Gemini fallback. Strong matches require both the configured
  confidence threshold and a best-versus-runner-up margin; duplicate episode
  claims are held rather than resolved from DVD title order.
- Remaining titles expand to adjacent seasons directionally. Matches near the
  start of a season try the previous season first, while matches near the end
  try the next season. Only that evidence-supported neighbor is included in the
  automatic episode pass.
- OpenSubtitles attempts now have distinct private provenance and their accepted
  episode IDs are removed from subsequent Gemini candidate sets.
- With no prior episode history, representative cached transcripts survey the
  available seasons and establish the first season from independent strong
  matches. The focused pass reuses those downloaded references. Once subtitle
  evidence establishes a season block, unresolved titles may use TV-specific
  Gemini ranking only within that block and only against episodes not already
  assigned by OpenSubtitles. Titles still unresolved after that bounded pass
  continue to play-all, TV-bonus, or review handling.
- If season discovery succeeds but subtitle dialogue remains below the automatic
  acceptance threshold, Gemini episode ranking is restricted to the discovered
  season and its one evidence-supported neighbor. It must never silently expand
  that retry back to the complete series catalogue.

## Bounded season-discovery telemetry (2026-08-09)

- Seasonless discs now collect evidence from at most three spread-out anchor
  titles before broad evidence collection. Two- and three-title reviews retain
  their complete evidence set.
- Anchor evidence first surveys history-prioritized OpenSubtitles seasons. A
  confident result bounds the remaining OpenSubtitles matching to that season and its
  evidence-supported neighbor; an inconclusive provider attempt falls back to
  the existing complete-disc analysis.
- Exact-source Whisper dossiers and downloaded subtitle references are reused
  by the complete pass and across restarts.
- Path-free log records report anchor count, total title count, selected season
  scope, proposed match count, anchor elapsed milliseconds, and total local
  matching elapsed milliseconds for comparison across future discs.

## Durable matcher observability and cache coverage (2026-08-09)

- Every completed disc-level sequence-analysis attempt now stores one private,
  path-free performance record in the pipeline database. The record contains
  the canonical series, fingerprint, title and anchor counts, tested season
  scope, proposed/applied/unresolved counts, and anchor/total elapsed time. A
  read-only loopback API and the Disc Dashboard expose the latest records so
  matching behavior can be compared across future box-set volumes.
- OpenSubtitles season caches now receive an atomic, TMDb-bound completeness
  manifest after a provider search. A later run bypasses the provider only when
  that manifest is complete and every advertised episode remains in the local
  cache. Missing episodes, a changed TMDb ID, malformed metadata, failed
  downloads, and empty searches all retain retry behavior.
- Durable disc-title outcomes remain the single source of truth for learned
  identity. A new read-only coverage projection groups those outcomes by exact
  inventory fingerprint and reports title indexes, episode IDs, covered
  seasons, and non-episode outcome counts without returning library paths. The
  all-season review panel shows this coverage for the reviewed canonical series;
  it is evidence for season prioritization and review, not authority to copy a
  layout onto a different fingerprint.

## Failure evidence and passive stall reporting (2026-08-09)

- Matching-performance storage now records both completed and failed analysis
  attempts. Failed records contain only a bounded stage, diagnostic code,
  provider branches, counts, season scope, and elapsed time. Existing databases
  migrate in place; historical rows retain the default `completed` outcome.
- Telemetry writes are best-effort and cannot fail or change the matching run.
  They never contain transcript dialogue, media paths, provider credentials, or
  exception messages.
- The queue API already exposed safe per-title branch summaries. The Disc
  Dashboard now expands those summaries into candidate episode, score,
  runner-up, decision margin, runtime consistency, provider confidence, and
  play-all coverage evidence where available. Private transcript excerpts stay
  in the ignored dossier and are not returned to the browser.
- MakeMKV and downstream queue responses now classify durable activity age.
  The dashboard reports `possibly stalled` after five minutes without MakeMKV
  progress, 45 minutes of unchanged identification, six hours of unchanged
  transcoding, 15 minutes of unchanged organization, or one hour of unchanged
  asynchronous analysis. These warnings are advisory only: they never kill,
  pause, restart, retry, or otherwise mutate a process or queue item.
- Play-all identification attempts now pass the dossier allowlist and may retain
  up to 12 validated episode IDs in their public-safe summary. This repairs
  observability only and does not change play-all matching thresholds.
- OpenSubtitles review evidence now retains the best candidate, runner-up,
  decision margin, qualifying transcript-window count, and an exact path-free
  rejection reason. The dashboard exposes those fields without transcript text.
- Failed pipeline items with an unchanged retained staged MKV now expose the
  existing confirmed local playback action before retry, clearing, or permanent
  deletion. Playback revalidates the exact recorded source size and never changes
  the media file.
- Audio-less HandBrake failures now offer an explicit local OCR review. After
  confirmation, RipWeaver verifies the exact staged MKV, samples six bounded
  frames, and uses configured Tesseract OCR to flag likely warning screens or
  disc menus. The path-free classification persists across restarts and drives
  the queue's Likely removable filter; OCR text is not persisted in the queue.
  The result is advisory only, and media is never deleted automatically.
- Permanently deleting a title classified as a likely warning screen or disc
  menu may now record an explicit, reversible `fingerprint + title index` skip.
  A later preview excludes that exact title from MakeMKV, displays the saved
  reason, and offers a restore action that creates a fresh read-only review.
  Ordinary deletions and inconclusive OCR results never teach a future skip.
- A user may also explicitly mark the exact fingerprint/title currently shown
  in a stalled MakeMKV status as a repeated-read-failure skip. This changes only
  future plans: it does not stop or edit the active immutable rip, delete a
  partial, or change Jellyfin. Recovery counts separate intentionally skipped
  titles from safely present and still-missing titles, and stale title-selection
  requests are rejected if they attempt to re-authorize a saved skip. The same
  restore workflow makes the decision reversible. Failing titles remain included
  by default; RipWeaver never creates this disposition until the user confirms
  the per-title exclusion.
- Gemini bonus-feature fallback now augments bounded Whisper evidence with one
  separately labeled, six-frame local OCR excerpt when readable on-screen text
  exists. The same explicit external-evidence confirmation covers transmission;
  paths, images, full OCR output, and credentials are not sent.
- Read-only drive refresh failures now distinguish a missing MakeMKVCLI path,
  discovery timeout, and missing optical-drive records with path-free recovery
  guidance. The dashboard exposes retry and Settings actions while preserving
  last-known drive slots.

## OCR deletion, drive recovery, and UI handoff (2026-08-09)

- Silent-video OCR is an explicit exact-file operation for
  `HandBrakeNoUsableAudio` items. The button now has a busy spinner and live
  status text, and likely warning-screen results receive a prominent
  `Likely removable` treatment. OCR samples remain bounded to six frames; the
  queue stores only the classification, not OCR text, images, or media paths.
- A confirmed permanent deletion can teach a future-rip skip only when the
  durable OCR classification is `likely_warning_screen` or `likely_disc_menu`.
  The skip is keyed by exact inventory fingerprint and MakeMKV title index,
  applies during fresh automatic or reviewed planning, appears in the preview,
  and has an explicit restore action. Forgetting the complete saved disc
  identity also removes these title dispositions. Ordinary deletion remains a
  one-time media operation and does not create a skip.
- TV bonus/descriptive Gemini fallback now receives at most one labeled,
  bounded on-screen OCR excerpt in addition to the existing bounded Whisper
  evidence. This allows visible feature titles to help distinguish TV extras.
  The provider receives no image, full OCR document, local path, or credential.
- Drive discovery now permits a 120-second extended MakeMKV refresh. A separate
  nonblocking refresh mutex prevents manual, event-driven, and automatic scans
  from queueing behind one another. Cached `GET /rip/drives` status remains
  responsive while MakeMKV runs, reports `refresh_in_progress`, and rejects a
  duplicate refresh immediately. Typed path-free error codes distinguish
  timeout, missing executable, no-drive, and generic discovery failures.
- The Disc Dashboard hides stale timeout actions while a new refresh is active,
  shows the two-minute wait in the button, and presents hardware isolation steps
  only after a timeout. A valid CLI path is no longer mislabeled as broken merely
  because optical enumeration timed out.
- Current local diagnosis: the configured MakeMKV CLI launches successfully,
  but both MakeMKV all-drive discovery and the Windows CD-ROM device query timed
  out. Fast Windows logical-drive enumeration currently sees three optical
  drives, fewer than the five previously displayed. This remains an external
  drive/enclosure/USB/driver condition, not a parser or executable-path error.
  Recovery is to close MakeMKV, power-cycle external drives or hubs, reconnect
  drives individually, verify each in Windows, and restart Windows if the
  optical driver stack still hangs. Do not add unsafe per-drive guessing: the
  exact MakeMKV drive index must remain authoritative before rip preparation.
- The sidebar brand now reads `RipWeaver` and displays the live backend package
  version from `/system/status`. The current installed version is `1.3.6`; the
  frontend does not maintain a separate hard-coded display version.
- Recently Finished now hides a discarded record when both
  `staged_source_available` and `retained_source_available` are false. The
  durable audit record remains in SQLite/events, but a permanently deleted file
  is no longer shown as playable or renameable. Discarded items whose staged
  MKV was intentionally preserved remain visible for later review or deletion.
- Verification for this handoff passed: focused drive/watcher/API tests (31),
  the earlier OCR/fingerprint/Gemini focused tests (77), the broader rip API and
  orchestration regression set (68), focused Ruff checks, frontend ESLint,
  TypeScript, and the packaged Vite production build. No credentials were read
  or exposed. Tests used synthetic/fake media boundaries; diagnostic drive
  checks were read-only and did not rip, transcode, rename, move, delete, or
  eject media.

## TheDiscDB metadata integration (2026-08-10)

- RipWeaver now has an independent optional TheDiscDB integration based only on
  TheDiscDB's permissively licensed sources: its data repository is MIT and its
  web/API repository is Apache-2.0. No MKV-Auto AGPL code was copied.
- The read-only MakeMKV parser now exposes TINFO 16 source playlist/file and
  TINFO 26 segment map while retaining every original structural attribute.
- The compatibility identifier follows TheDiscDB's documented implementation:
  Blu-ray/UHD uses sorted `BDMV/STREAM/*.m2ts` file names and sizes; DVD uses
  the immediate `VIDEO_TS` files. Only the resulting identifier is sent to the
  unauthenticated GraphQL lookup. Paths, labels, serials, media contents,
  credentials, and MakeMKV output are not transmitted.
- Returned metadata never replaces MakeMKV title indexes, durations, sizes,
  streams, output names, or segment maps. Episode assignments are accepted only
  when the local source playlist matches and any segment maps present on both
  sides agree. Duplicate/conflicting records and mismatches retain ordinary
  review behavior.
- A disabled-by-default Settings switch controls the external lookup. The Disc
  Dashboard shows `matched`, `not found`, `title mismatch`, or `unavailable`
  provenance and labels per-title database matches. Lookup failure falls back
  to the existing identification pipeline and cannot stop rip preparation.
- The resulting episode assignments enter the existing immutable media context,
  so downstream identification can continue without Whisper/OCR when the exact
  disc and playlist match. Ripping, transcoding, organization, deletion, and
  ejection authorization boundaries are unchanged.
- Tests use synthetic disc folders, saved GraphQL-shaped payloads, and fake
  preparation lookups. No physical disc or real media was read while developing
  or verifying this integration.
- Verification passed all 781 Python tests, focused Ruff checks for every
  touched Python module, frontend ESLint, TypeScript, and the packaged Vite
  production build. The repository-wide Ruff/format checks still report the
  documented pre-existing findings in older modules; no unrelated mechanical
  rewrite was attempted.
- A future contribution workflow should first create a local, reviewable,
  path-free JSON proposal compatible with the MIT data schema. Publishing or
  opening a contribution must remain a separate explicit network mutation;
  RipWeaver should not copy or call MKV-Auto's AGPL contribution code.

## Extended-edition subtitle anchors (2026-08-10)

- All-season matching already collects up to six bounded Whisper excerpts per
  title. Each excerpt now checks both its normal timestamp neighborhood and a
  bounded whole-subtitle window shortlist, allowing a regular-edition subtitle
  to identify dialogue that moved after inserted scenes in a reconstructed cut.
- Only above-threshold windows vote. Added-scene excerpts that have no regular
  subtitle counterpart therefore remain neutral when at least two independent
  regular-dialogue anchors support the same episode; confidence and runner-up
  margin requirements remain unchanged.
- Whole-subtitle work is capped at 96 lexically shortlisted windows per excerpt
  before fuzzy scoring, preventing malformed or unusually long subtitle files
  from creating unbounded comparisons.
- A one-candidate packaging-label result with no TMDb aired catalogue no longer
  blocks the evidence pipeline. With already-confirmed Gemini fallback enabled,
  RipWeaver resolves a canonical series name, validates it through a fresh TMDb
  search, and only then downloads regular episode subtitle references.
- Synthetic tests cover multi-minute timeline shifts, unmatched extended-only
  dialogue, bounded long-reference search, and the Office Superfan-style
  canonical-label recovery. No disc or media was read.

## Missing-title rerip correction (2026-08-10)

- Disc preparation now checks durable title outcomes against the configured
  Jellyfin roots before creating a `missing-only` review. Television checks use
  the exact expected season folder and treat any existing filename carrying the
  same episode ID as the existing destination, including the required
  resolution-suffixed form such as ` - 1080p.mkv`. Movie history also recognizes
  the corresponding resolution-suffixed form. Only names and file metadata are
  inspected; media contents are not read.
- Titles currently present in Jellyfin are held out of a mixed missing-title
  plan and reported separately. If every reviewed title is already present, the
  review remains non-actionable for `missing-only`: each title is marked as held
  and MakeMKV cannot be queued without an explicit rerip-all choice. A missing or
  inaccessible library root fails safely into review rather than being treated
  as proof that an episode is absent.
- Retrying preparation for a drive with an older `awaiting_review` job now creates
  and binds a fresh review instead of silently returning the stale one. Active
  authorized, queued, or running work remains protected from duplicate planning.
- Regression tests cover partial and all-present Jellyfin sets where historical
  unsuffixed names have since become resolution-suffixed, plus same-drive review
  refresh. No disc was read and no media was ripped, probed, renamed, moved,
  deleted, transcoded, or ejected while implementing or testing this correction.

## Stable Windows optical-device mapping (2026-08-10)

- MakeMKV drive indexes are now treated only as temporary command addresses.
  A metadata-only Windows query hashes each current Plug-and-Play device
  identity before it reaches RipWeaver and exposes only an opaque mapping ID,
  sanitized model name, and broad connection type to the loopback dashboard.
  Raw device instance IDs and drive letters are not persisted or returned.
- The Disc Dashboard now opens a first-run/change-detection setup wizard for
  every newly observed Windows optical device. It can mark all currently
  detected drives as usable in one review, still permits per-device `Use` or
  `Ignore` choices, and saves the complete device set against an exact snapshot
  digest. Unmapped and ignored devices cannot enter automatic preparation, bind
  a disc job, start a rip, or receive tray-control requests.
- The private local map now retains only hashed identities, sanitized model and
  connection descriptors, and trusted/ignored/retired states. If a USB bridge,
  port, or Windows re-enumeration changes an identity, the new hash fails closed
  as unmapped and the UI warns when its safe descriptor resembles a prior
  trusted identity. Saving the exact wizard snapshot retires absent old trusted
  hashes so they cannot silently regain approval if they later reappear.
- The wizard can explicitly continue automatic processing for already loaded
  discs when unattended processing is enabled. The choice states that disc
  inventory/ripping may start and is separately confirmed in the API request;
  clearing it saves only the map. A Windows-only synthesized slot is never
  eligible for preparation or ripping until MakeMKV confirms that slot in a
  read-only refresh.
- A reviewed device follows its stable Windows identity when MakeMKV renumbers
  slots. A successful authoritative Windows inventory also removes disconnected
  cached slots; the earlier process-local merge no longer retains stale cards
  indefinitely. If native identity discovery is unavailable, production mapping
  fails closed instead of trusting a reusable MakeMKV number.
- Current metadata-only diagnosis found three SATA and two generic USB optical
  devices, all five of which the owner intends to use. Their presence in the
  MakeMKV GUI comes from Windows device enumeration; RipWeaver does not mount or
  create optical devices. The wizard therefore offers `Use all 5 detected
  drives` while preserving the changed-USB-identity fail-safe.
- Synthetic verification covers identity redaction, ambiguous-device refusal,
  durable decisions, USB re-enumeration warnings, old-identity retirement,
  exact-snapshot wizard saves, automatic-worker filtering, index changes,
  disconnected slot removal, API confirmation, drive preparation, ejection
  guards, and Windows event handling. All 795 Python tests, focused Ruff checks,
  frontend lint, TypeScript, and the packaged production build pass. No MakeMKV
  command or disc-media read was used for this work.

## Windows locked-drive diagnosis and recovery handoff (2026-08-10)

- A subsequent internal SATA Blu-ray-drive incident demonstrated that Windows
  device presence and media readiness are distinct. Windows reported the device
  status as healthy while reporting no loaded media for a physically inserted
  disc; File Explorer could not read the disc, software eject failed, and no
  MakeMKV process was active.
- The documented recovery order is exact-device `pnputil /restart-device`
  after model validation, followed by a real hardware power cycle if the device
  remains wedged. Broad CD-ROM class restart and device removal are explicitly
  excluded because five intentional optical drives are attached.
- USB recovery should reconnect to the same port when possible. If Windows
  produces a changed identity, RipWeaver must fail closed and reopen the mapping
  wizard. Internal SATA recovery requires a complete shutdown and removal of
  power rather than another ordinary Windows restart.
- File Explorer mount failure must not become proof that a tray is empty.
  Follow-up UI/state work should distinguish `empty`, `loaded`, and
  `loaded/unreadable or unknown`, while requiring MakeMKV confirmation before
  preparation or ripping.
- A future exact-mapped `Close tray and refresh` control is recorded, with
  active-job guards and explicit confirmation. Generic CD-audio tray commands
  are unsafe on this multi-drive system.
- The reusable operational procedure is documented in
  `docs/WINDOWS_OPTICAL_DRIVE_RECOVERY.md`. Diagnosis read only sanitized
  Windows device metadata and the process list; Codex performed no device
  restart, eject, media read, or other media mutation.

## Public RipWeaver catalogue foundation (2026-08-10)

- `ripweaver.com`, `ripweaver.net`, and `ripweaver.org` are being delegated to
  Cloudflare. The `.com` and `.net` zones activated successfully; `.org` was
  still awaiting registrar propagation at the last check. No application DNS
  record or public tunnel route has been created yet.
- The intended public boundary is `api.ripweaver.com` over HTTPS through a
  dedicated Cloudflare Tunnel. PostgreSQL must remain private on an internal
  Docker network with no host port, tunnel route, or public DNS record.
- A separate local `ripweaver-catalogue` repository now contains the initial
  FastAPI service, reviewed-revision schema, authenticated pending-submission
  queue, separately authenticated moderation operations, Alembic migration,
  private PostgreSQL Docker topology, `cloudflared` service definition, and
  collision-refusing backup helper.
- The public schema accepts structural disc metadata only and rejects unknown
  fields and path-bearing source identifiers. It has no fields for media,
  transcripts, screenshots, local paths, drive identities, Jellyfin details,
  credentials, or command output. Public lookup returns approved revisions
  only; a submitted proposal remains private until explicit moderation.
- Eleven synthetic API/configuration tests, Ruff lint and formatting, the
  initial migration, and Docker Compose interpolation validation pass. The
  Docker image build remains unverified because Docker Desktop was not running;
  no container, database, tunnel, DNS application record, or media operation
  was started.

## RipWeaver catalogue credits and best-effort support (2026-08-10)

- The separate catalogue service now issues pseudonymous installation tokens
  while storing only their SHA-256 digests. Reviewed lookups require the token;
  no personal profile, email address, media path, or drive identity is stored.
- Each installation receives ten successful uncached automatic disc
  resolutions per UTC month. A repeated disc hash, an idempotent retry, a miss,
  or a failed request consumes nothing. Monthly allowance is used before one
  non-expiring credit per accepted contribution, and contributed credits are
  used before purchased credits.
- Exhausting automatic credits returns a structured support-required response,
  not a hard denial. RipWeaver forces the prepared disc into review, prevents
  unattended authorization, shows the support choices and best-effort service
  disclosure, and permits a separately clicked manual lookup without payment.
- The support UI has a $10 minimum and a user-selected rate from $0.01 through
  $1.00 per automatic lookup. It shows the exact whole-number credits before
  checkout. Payments are described as support with lookup credits, not as a
  charitable or tax-deductible donation.
- Stripe support is implemented but disabled by default. The server creates a
  hosted checkout only after an affirmative terms acknowledgement and grants
  credits only from a signature-verified, exact-amount, idempotent webhook.
  Browser redirects never fulfill credits, provider secrets remain environment
  only, and no real Stripe account or credential has been configured.
- The displayed terms state that the independent service is best-effort,
  as-is, and as-available; backups do not guarantee uptime, data preservation,
  maintenance, support, or continued operation. Payments are generally final
  after credit issuance except where law, payment-network rules, duplicate
  charges, unauthorized charges, or incorrect fulfillment require otherwise.
- The catalogue service now has 16 passing synthetic tests plus clean Ruff
  lint/format checks. All 805 RipWeaver tests pass; frontend lint, TypeScript,
  and the production build pass. No real payment, provider call, disc read, rip,
  transcode, rename, move, delete, overwrite, or eject operation was performed.

## Hybrid catalogue consensus and contribution client (2026-08-10)

- The catalogue server now accepts schema-v2 matched-disc layouts without human
  moderation and recomputes per-title consensus under a PostgreSQL transaction
  lock. A result needs two independent installations and a strict lead; one
  upload is a candidate, ties are disputed, and a later third vote can resolve a
  conflict automatically.
- Structural identity and semantic assignment are voted separately. Cosmetic
  episode-title spelling does not split an otherwise identical episode vote,
  while manual playback, deterministic matching, local evidence, Gemini, and
  server assistance form an explicit display-label provenance order.
- A whole-disc consistency pass catches relationships such as duplicate episode
  assignments and invalid play-all references. It holds only affected titles,
  allowing confirmed episodes from a 95%-consistent disc to remain usable while
  one bonus title continues through local matching.
- RipWeaver now understands partial confirmed responses and uses only confirmed
  title assignments automatically. The unmetered help endpoint is consulted
  only after the normal lookup is missing or partial; a lone candidate appears
  in review with its episode label and is never applied as a match.
- A separate settings consent enables future matched-layout sharing. During an
  already authorized preparation read, RipWeaver retains a private path-free
  structural snapshot. A background outbox creates and sends a schema-v2 layout
  only after every selected title has a durable identification outcome. Network
  retries are idempotent and do not block media processing.
- Contributions include public disc structure, semantic assignments, and match
  provenance but exclude media, paths, the local fingerprint, Jellyfin state,
  drive identity, credentials, transcripts, screenshots, and command output.
  Server-assisted layouts may help recovery but cannot count toward quorum or
  earn exchange credit, preventing the catalogue from confirming itself.
- Validation passed all 22 catalogue-server tests, all 812 RipWeaver tests,
  focused Ruff lint and formatting checks, PostgreSQL offline migration SQL
  generation through revision `0003`, frontend ESLint and TypeScript, and the
  packaged Vite production build. Tests used synthetic inventories, contracts,
  and isolated databases only. No physical disc or media operation was
  performed.

## Desktop catalogue connection completion (2026-08-10)

- The desktop now checks `GET /v1/schema` before registration and requires the
  deployed privacy and consensus contract: schema 3, authenticated
  installations/submissions, two-installation piecewise consensus, provisional
  help, no public lookup, no human moderation, and no attachment or media
  acceptance. An incompatible or privacy-expanded endpoint stops safely.
- Settings now shows whether the saved catalogue server is reachable,
  compatible, and registered, plus the current automatic lookup allowance and
  path-free outbox counts. Registration remains a separate explicit button;
  enabling the setting alone does not silently create an installation.
- Contribution preparation is cumulative. As each title receives a durable
  identification outcome, the current matched subset becomes eligible without
  waiting for every bonus or failed title. A later cumulative layout supersedes
  older unsent retries for that content hash, preventing delayed partial data
  from replacing a newer local layout.
- A one-upload community candidate can now be accepted explicitly from the
  review card. The backend verifies that the submitted name is exactly the
  displayed candidate and records `ripweaver-catalogue-help-reviewed`; durable
  provenance therefore remains `server_assisted` and cannot form quorum or
  earn exchange credit. A different name entered after independent playback
  review remains manual evidence.
- Validation passes all 821 Python tests, frontend ESLint and the packaged Vite
  production build, plus focused Ruff lint and formatting for every changed
  Python file. The repository-wide Ruff command still reports the documented
  pre-existing findings in older CLI and router modules; they were not
  mechanically rewritten as part of the catalogue work.
- The public tunnel was rechecked read-only at
  `https://api.ripweaver.com`: readiness is healthy and the service advertises
  schema 3 with authenticated submissions, piecewise consensus, provisional
  help, quorum 2, and support checkout disabled. The owner-authorized desktop
  settings were then enabled through the loopback API and this installation was
  registered without displaying its token. Status reported 10 automatic
  lookups remaining and an empty outbox (zero snapshots, pending updates, or
  sent updates), so activation uploaded no disc layout. No payment, disc access,
  or media mutation was performed by these implementation checks.

## Exact missing-title rerip and completed-disc idle eject (2026-08-10)

- A verified title produced before another title on the same drive fails is now
  admitted to the downstream identification queue immediately. The failed rip
  still records the exact verified IDs, and retry dispatch remains limited to
  unfinished work.
- Verified-rip contracts retain the whole-disc expected title set even when a
  partial failure or a later selected-title rerip admits only part of the disc.
  Pipeline status now exposes the path-free title index so the desktop can
  reconcile a legacy failed run against exact staged identities.
- A failed drive card computes the missing set as reviewed titles minus exact
  staged pipeline sources and titles currently present in Jellyfin. Its primary
  action is now `Rerip missing items`; one confirmation creates, authorizes,
  queues, and executes a new immutable selected-title plan while preserving the
  failed attempt and every verified or library file.
- Identification review without an actual missing rip is labeled as
  identification review and no longer recommends a fresh rerip, since rereading
  an already verified MKV does not improve identification evidence.
- When automatic eject is enabled and every known title is already present in
  Jellyfin, the dashboard shows a 60-second countdown and then uses the existing
  guarded eject endpoint. `Keep disc inserted` cancels the countdown; active or
  queued drive work still causes the backend to refuse ejection safely.
- Focused synthetic API/adapter/queue tests, frontend ESLint, and TypeScript
  validation pass. No physical disc was read, ripped, or ejected, and no media
  was transcoded, renamed, moved, overwritten, or deleted during this work.

## Automatic downstream continuity and visible OCR fallback (2026-08-10)

- When unattended processing is enabled, queued HandBrake work no longer shows
  a contradictory profile-approval prompt. The dashboard reports the currently
  running encode and waiting count while the existing resolution-aware profile
  selection continues automatically.
- When automatic organization is enabled, a collision-free verified encode no
  longer waits for a redundant `Move these verified files into Jellyfin` click.
  The dashboard reports automatic placement status and the manual review plan is
  reserved for installations that intentionally disabled automatic placement.
- Television episode collision checks now distinguish resolution versions. A
  new `1080p` encode may coexist with an existing unsuffixed or different-
  resolution episode. An exact destination or another version with the same
  resolution still stops that item for review, and no existing file is ever
  overwritten or deleted automatically. Identification, transcode preflight,
  organization preview, and final placement now follow the same rule.
- Old broad episode-collision holds are rechecked once after restart under the
  exact-version rule. Only items that are now collision-free are requeued;
  exact and same-resolution conflicts remain held.
- The final content fallback's local frame OCR now creates its required isolated
  evidence directory before invoking the guarded collector. Each item records a
  durable `visual-ocr` success/review/failure entry instead of silently reducing
  a preflight rejection to a later Gemini synthesis failure.
- A likely warning screen or disc menu is excluded from episode matching and
  receives a dedicated visual-content review. The staged MKV is preserved and
  can only be deleted by an explicit user action. Legacy all-season review items
  without a durable visual result receive one automatic re-evaluation after
  restart when automatic Gemini ambiguity fallback is enabled.
- Organization now treats an already-missing original rip as “nothing to
  archive” after independently verifying the encoded input. Collision-free
  placement continues and the completed item reports that the old source was
  unavailable. An original that still exists but no longer matches its recorded
  size remains a hard safety stop; the encode and changed source are preserved.
- All 833 Python tests pass, along with focused Ruff checks, frontend ESLint,
  TypeScript, and the packaged production build. OCR and placement tests use
  synthetic files, fake collectors, and isolated temporary libraries. No
  physical disc or user media was read, transcoded, moved, overwritten,
  deleted, or ejected while implementing these changes.

## TV-related feature films (2026-08-11)

- After aired-episode matching fails, a TV-disc title lasting at least 45
  minutes is now tested as a related movie before generic bonus-feature naming.
  RipWeaver searches at most eight TMDb movie candidates using the canonical
  series name and keeps only candidates within 15 percent of the source runtime
  (with a five-minute minimum tolerance).
- Each retained movie candidate receives at most one English OpenSubtitles
  reference addressed by its exact TMDb movie ID. References use an isolated
  ID-scoped cache, so similarly named films cannot contaminate one another or
  repeatedly consume a subtitle download after the first successful fetch.
- Movie dialogue uses the same six-window, timestamp-independent anchor scorer
  as extended television episodes. A match requires two qualifying dialogue
  windows, or one exceptional 92-percent window, plus an eight-point lead over
  the runner-up. Runtime alone can never identify a movie.
- A subtitle-validated movie records its TMDb ID and is routed to the configured
  Jellyfin movie library rather than the television show's `Extras` directory.
  If no usable movie subtitle exists, Gemini may still propose a movie title,
  but that result remains explicitly provisional.
- This closes the Disc 10 classification gap represented by the 89-minute
  `The Man Called Flintstone` supplement in The Flintstones complete-series
  release. Validation uses synthetic transcripts, subtitles, provider replies,
  and contracts only; no staged MKV or physical disc was read.
- The complete Python regression suite passes, as do focused Ruff lint and
  formatting, frontend ESLint and TypeScript, and the packaged Vite production
  build.

## Legacy Superfan recovery (2026-08-11)

- Old `all_season_analysis_failed` items may predate durable identification
  attempts and therefore do not rerun merely because matcher code changed. The
  Needs Attention card now offers one explicit whole-disc retry; its confirmation
  remains the media-read/provider-lookup boundary and does not rerip the disc.
- The canonical series name submitted by either the recovery card or dashboard
  now overrides stale packaging context in the verified-rip contract. `The
  Office` can no longer be silently replaced by `The Office Superfan Episodes
  S1`.
- Recovery parsing recognizes compact `S1` and `S2-D1` labels, removes the
  Superfan-edition marker from the canonical series name, and limits each retry
  to the indicated aired season.
- On new automatic runs, only one exact, packaging-free TMDb series name may
  bypass Gemini. Any inexact singleton, ambiguous result, empty result, or name
  carrying disc/season/Superfan packaging markers is sent through the configured
  Gemini series resolver first. Gemini's canonical proposal must then validate
  through TMDb; only a failed or uncertain validated Gemini attempt reaches the
  user-name field.
## Page-independent automatic drive reconciliation (2026-08-11)

- The Windows optical-drive coordinator now performs a backend-owned periodic
  reconciliation in addition to volume events and the startup scan. A missed
  event or temporarily failed read-only inventory remains armed for retry, so
  automatic processing no longer depends on opening or refreshing the Disc
  Dashboard.
- Reconciliation defers while RipWeaver owns an active MakeMKV executor. The
  existing automatic coordinator still suppresses duplicate work for an
  unchanged loaded disc.
- A transient automatic preparation failure now rearms that unchanged disc for
  the next backend reconciliation turn. A successfully dispatched disc or one
  intentionally held for real review remains suppressed as before.
- An abandoned `awaiting_review` plan with no authorization or MakeMKV dispatch
  is no longer classified as earlier rip output. It cannot force a first-time
  disc through reuse/replacement language on the next automatic attempt.
- A rejected Gemini canonical-series proposal now retains its bounded proposed
  name, confidence, and optional TMDb ID in the private queue event stream. The
  review card displays that proposal once for the disc instead of losing the
  evidence and merely saying validation failed. Series resolution remains one
  disc-level operation shared by every held title.
- TV series discovery now strips common optical packaging markers before its
  first TMDb query, including Superfan/extended episode labels, complete-series
  text, disc/season/volume ordinals, `S2 D2`, and `CSR DIM10`. Cleaned and full
  label results are merged and deduplicated before Gemini is asked to rank up
  to five canonical names; every ranked name is independently rechecked through
  TMDb in order.
- Packaging cleanup is context-sensitive: `S2 D2` and explicit `Disc 2`
  markers are removed from a TV release query, while a standalone title token
  such as `D2: The Mighty Ducks` is preserved and remains available to Gemini.
- The drive dashboard now honors the watcher-bound current job before older
  plans for the same fingerprint and prioritizes genuinely active states during
  fallback selection. A live replacement rip is no longer mislabeled as an
  earlier job merely because an abandoned preparation plan appears first.
- A transient Windows/CIM optical-identity timeout after a successful refresh
  now preserves the process-local verified identity bindings. Busy drives no
  longer all fall back to `unmapped`; first discovery and genuinely new devices
  remain subject to explicit mapping review.
- Automatic preparation now recovers a clean job that was durably created and
  bound to the same loaded-disc fingerprint before the preparation response
  failed. The worker resumes from the persisted state, authorizing only an
  `awaiting_review` job whose preview explicitly says no review is required,
  then queueing and executing that same job. Genuine review plans and prior-disc
  work remain held. Safe failure logs identify preparation, authorization,
  queueing, or execution as the interrupted stage.

## Live multi-drive failure observation (2026-08-11)

- An automatic six-title rip on one trusted optical drive created a clean plan,
  authorized, queued, and began single-open MakeMKV execution normally. Transfer
  samples were approximately 14-16 MiB/s before the first title stopped at about
  74% and the disc reached about 14% overall.
- RipWeaver correctly persisted the terminal result as `ParallelRipError` with
  category `makemkv_failure`: zero of six titles were verified and all six
  remained unfinished. No completed result was admitted to identification.
- The MakeMKV child process remained alive after the orchestration job entered
  `failed`. The physical drive continued audible seek/retry activity. A later
  read-only refresh process exited, while the original failed-rip process
  remained present. This indicates that terminal orchestration state does not
  currently guarantee child-process settlement.
- While that orphaned process remained alive, Windows native optical identity
  discovery became unavailable. The dashboard still saw all five MakeMKV slots
  and the inserted disc label, but represented every drive as `unmapped` with
  `identity_unavailable`. The durable trusted mapping file was not deleted.
- Required follow-up: a failed executor must settle or explicitly surface its
  still-running child process before detaching; periodic drive reconciliation
  must preserve the last verified trusted snapshot during transient identity
  failure instead of replacing it with anonymous slots. Recovery must remain
  conservative: do not infer trust for a new device or changed hashed identity.
- No process was terminated and no disc was ejected during this observation.
  Stopping an orphaned MakeMKV process remains an explicit user-authorized
  operation; unrelated HandBrake work may continue independently.

## Physical-drive execution claims (2026-08-11)

- The process-local rip execution registry now atomically claims every physical
  drive index in an authorized job, in addition to claiming the durable job ID.
  A second job targeting any already-claimed drive is rejected before its
  MakeMKV adapter can run. Jobs on different drive indexes remain eligible for
  the approved parallel-across-drives behavior.
- The Disc Dashboard busy-drive response combines automatic preparation claims
  with attached physical-executor claims, so an actively ripping drive remains
  visibly busy even when preparation has finished.
- The dashboard now distinguishes those states visually: an attached running
  rip is blue and labeled `ripping`, while amber `MakeMKV busy` is reserved for
  preparation on that exact drive. A rip on one physical drive no longer marks
  another inserted drive busy; parallel-across-drives remains available.
- If the Windows watcher temporarily loses its process-local disc fingerprint
  while a rip is active, the dashboard now falls back to the exact attached
  executor whose immutable preview names that drive index. This restores the
  blue running card, title progress, whole-disc progress, and transfer rate
  without guessing from an older inactive job that reused the same tray.
- A synchronous MakeMKV execute request no longer holds the frontend's global
  control flag for the duration of the rip. Opening another disc's review is a
  local UI action that remains available, while candidate selection, manual
  identification, OCR review, and Gemini ambiguity choices use per-item busy
  state. One active drive can therefore no longer disable unrelated review
  buttons for minutes or hours.
- Per-title and single-open MakeMKV runners now settle a still-live child in
  their `finally` boundary. An unexpected progress callback, log write, stream,
  or sampling failure can no longer return to orchestration and release the
  drive claim while its MakeMKV process remains alive.
- The orchestration control database now initializes in SQLite WAL mode. Live
  progress writers from two different drives no longer force dashboard readers
  to wait behind a rollback-journal write transaction, which had left visible
  percentages and MiB/s stale even though MakeMKV was still doing sustained I/O.
  The change takes effect when RipWeaver next starts; an active rip is never
  restarted merely to change the journal mode.

## Reviewer-guided final episode matching (2026-08-11)

- A title held after conflicting episode evidence now offers a bounded scene
  description field. Pressing its explicit Gemini button confirms transmission
  of that note with the allowed episode metadata and bounded local evidence;
  the MKV, full transcript, paths, and credentials are not transmitted. The
  raw note is not written to identification history or diagnostic events.
- Reviewer scene descriptions are limited to 1,200 characters, bound to exact
  held recovery IDs, rejected if they contain a local Windows path, and used in
  both local candidate shortlisting and the two-pass Gemini episode decision.
  Only a boolean indicating that reviewer evidence was supplied is retained in
  the safe dossier.
- Scene-guided retries remain in the episode route and cannot fall through to
  bonus-feature naming. A final single held title is now eligible for disc
  sequence analysis, allowing recorded assignments from the rest of the disc
  to reduce its remaining episode candidates.
- The full synthetic suite passed (877 tests), as did Ruff, frontend lint,
  TypeScript, the production build, and diff checks. No optical drive, media
  file, MakeMKV process, or live Gemini request was accessed.

## Sequence matching boundary and audit (2026-08-12)

- Sequence matching is now documented as advisory evidence only. It may map or
  prioritize the next plausible candidates for independent comparison, but it
  must never skip the remaining identification branches or be the reason an
  episode receives its canonical name. MakeMKV title index order is not evidence
  of chronological episode order.
- Evidence-based elimination remains valid: episodes already assigned
  confidently on the same disc may be removed from the candidate pool, after
  which an unresolved title may be accepted under the separately tested
  residual-evidence rules. Jellyfin presence alone does not eliminate an
  episode, and counting upward from a prior title is not elimination evidence.
- The automatic web workflow now enforces this boundary. A sequence plan is
  still calculated for diagnostics and candidate display, but every `tv-local`
  sequence attempt is recorded as advisory review evidence. Its disposition,
  score, margin, and proposed episode are never copied into the assignment map.
  OpenSubtitles runs even when the sequence planner returns `proposed`, and
  unresolved titles continue to the separately confirmed two-pass Gemini path.
- Normal OpenSubtitles acceptance now requires two qualifying transcript
  windows at the configured threshold with a hard 70-percent floor, an 8-percent
  runner-up margin, and runtime consistency. The former single-window
  92-percent shortcut has been removed from automatic disc matching. Residual
  elimination is attempted only after a current confident assignment or a
  prior confident same-disc assignment has reduced the pool; the remaining
  title still needs its own 70-percent window and a 25-percent margin.
- A saved-metadata audit found 40 affected title records across six discs. None
  records an independent OpenSubtitles match. Seven Faerie Tale Theatre titles
  later record Gemini confirmation; 33 titles across one Flintstones disc and
  three The Office Superfan discs have only the sequence-derived assignment in
  their identification history. This audit did not read media or change queue
  state.
- New automatic contracts use identification-policy version 4 and attach one
  per-title evidence source: `opensubtitles-two-window`,
  `opensubtitles-residual-elimination`, or `gemini-two-pass`. The identify-stage
  adapter rejects an all-season contract with an older version, a missing source,
  or a sequence source. Identified contracts retain the policy and source for
  later auditing instead of reporting sequence confidence as episode evidence.
- On worker startup, queued/reviewed/failed policy-v2 sequence-only items at
  transcode are returned to their original verified rip contract and restarted
  at identification. A sequence-only item already queued at organize is held for
  explicit repair review; it is not organized automatically. Items with a later
  matched OpenSubtitles or Gemini attempt are not classified as sequence-only.
  Already organized files remain in the separate Jellyfin repair channel below.
- Synthetic regressions cover shuffled sequence suggestions, mandatory
  two-window acceptance, residual-evidence gating, all three allowed v4 evidence
  sources, v2/sequence-source rejection, and downstream quarantine. No disc,
  media file, MakeMKV process, HandBrake process, or live provider was accessed.

## Jellyfin episode-name repair channel (2026-08-12)

- Library Scan now has a separate **Verify existing episode names** workflow.
  Its first step inventories filenames and metadata only. By default it reads
  the private identification dossiers to find episode IDs from the affected
  discs that recorded a matched `tv-local` sequence attempt, then searches all
  folders below the configured Jellyfin TV root for current MKVs carrying those
  episode IDs. Unrelated television files are not admitted to this audit.
- The inventory is stored privately and returns only relative paths. The exact
  file/stat set has a stable digest and is displayed before the user can approve
  Whisper media reads and OpenSubtitles lookup. Verification runs in a
  background worker so the HTTP request and the rest of the UI remain
  responsive, and progress is committed after each file.
- Each MKV is compared only with the subtitle for the episode its current name
  claims. Confirmation requires two independent windows at the configured
  threshold or one definitive 92-percent window. Multiple usable windows with
  no qualifying support produce `mismatch`; missing references, weak audio,
  source changes, and one-window uncertainty remain `inconclusive`. This repair
  path cannot assign an alternative episode and does not call sequence matching.
- Confirmed names are immutable in the repair UI. Clear mismatches are selected
  by default for an explicit generic-rename review; inconclusive files are
  available but unselected. Generic names use `RipWeaver Unmatched - <opaque
  id>.mkv` in the existing season folder and deliberately contain no SxxExx
  token, making them eligible for a later standard Season 0X scan.
- Generic application is a separate local-control request bound to the exact
  result digest and checked file IDs. It revalidates source size and timestamp,
  preflights every destination before changing any name, refuses an existing
  destination, and never overwrites. No live Jellyfin media was read or renamed
  while implementing this channel; tests used placeholder files plus fake ASR
  and subtitle providers.
- The new focused synthetic suite has eight passing tests covering recursive
  discovery, affected-disc provenance filtering, claimed-episode-only scoring,
  private path redaction, exact generic rename, and whole-selection collision
  preflight, interrupted-worker restart reconciliation, confirmation guards,
  and non-blocking worker dispatch. Frontend lint and the production
  TypeScript/Vite build also pass.
  The automatic matching correction above is now implemented. This repair
  channel remains necessary for files that were organized before policy version
  3 could stop a sequence-only assignment.
- The repository-wide suite now passes all 892 tests. Focused Ruff lint and
  format checks pass for the new/modified repair and automatic-matching modules.
  Frontend lint, TypeScript, and the production Vite build pass. The
  repository-wide Ruff checks still report the known legacy baseline (69 lint
  findings and 39 files outside this work that would be reformatted); those
  unrelated files were not mechanically rewritten.

## Complete per-disc identification audit (2026-08-12)

- The prior queue display retained only the newest 12 of at most 20 concise
  identification attempts. It showed the best OpenSubtitles candidate and
  runner-up but could not reconstruct every candidate rejection after a retry.
- Identification now writes a separate append-only, restart-safe JSONL audit
  for each recovery ID. A fresh opaque analysis-run ID ties together catalogue
  resolution, evidence availability, advisory sequence output, local/provider
  attempts, every candidate decision, and the final matched or held result.
- OpenSubtitles audit entries cover every aired candidate in the attempted
  season scope: scored candidates retain score, rank, qualifying-window count,
  runtime result, disposition, and exact rejection rule; candidates without a
  usable reference record `subtitle_reference_unavailable`, and eliminated
  candidates retain the already-assigned or residual-margin reason.
- Both Gemini passes retain the complete bounded candidate set supplied to the
  provider, its returned selection, confidence, agreement between passes,
  runtime check, and the exact pipeline acceptance/rejection rule. The audit
  does not invent hidden Gemini reasoning or expose Gemini evidence text.
- `GET /rip/pipeline/discs/{disc_fingerprint}/identification-audit` composes the
  detailed title audits with durable rip-job events, pipeline events, title
  history, and timing runs into one path- and dialogue-redacted on-demand disc
  report. The normal
  three-second dashboard response remains concise so exhaustive logging does
  not enlarge routine UI polling.
- Audit persistence is best-effort and never controls the match. A storage
  error is logged safely without changing the identification decision. Tests
  use synthetic files/providers only; no optical drive, media, MakeMKV process,
  or live external provider was accessed while implementing this audit. The
  repository-wide suite passes all 895 tests, and focused Ruff format/lint
  checks pass for the modified audit modules.

## Evidence-anchored disc episode range fence (2026-08-12)

- Ambiguous residual and Gemini candidates are now bounded by independent
  matches from the same disc. At least two anchors must belong to one season
  and fit within the disc's known title count. The fence retains every
  contiguous window that can contain those anchors; it does not use MakeMKV
  title order and never names an episode by sequence.
- In the synthetic regression modeled on The Office S4 D2, six independent
  subtitle matches establish E07 through E12 on a seven-title disc. The
  conservative fence is E06 through E13: E13 remains available, while E04 and
  E14 cannot be supplied to Gemini. A two-pass Gemini result is still required
  for an automatic Gemini assignment; the fence itself is not evidence of a
  title's identity.
- Strong two-window OpenSubtitles assignments establish current-run anchors.
  Residual matches outside the resulting fence are returned to review before
  Gemini. Restart-safe disc history now retains the assignment evidence source
  and policy version; only current-policy OpenSubtitles outcomes or explicitly
  reviewed/deterministic outcomes may become historical anchors. Gemini and
  legacy sequence results cannot reinforce their own range.
- The private audit records the applied range, anchor/title counts, candidate
  counts before and after filtering, and every out-of-range rejection. Policy
  version 4 distinguishes these contracts from earlier automatic assignments.
  Synthetic tests only were used; no optical drive, media file, MakeMKV,
  HandBrake, or live provider was accessed. The repository-wide suite passes
  all 900 tests, and focused Ruff lint/format plus diff checks pass.

## Held wrong-episode correction boundary (2026-08-12)

- An organize-stage library collision caused by a wrong episode identity can
  now be corrected without reripping, retranscoding, renaming, moving, or
  deleting media. The boundary permits only an OpenSubtitles candidate already
  displayed for that title when two or more independently matched siblings
  establish its disc range and the candidate is the sole unassigned episode
  remaining inside that range.
- The corrected immutable transcode contract must retain every verified-media
  field exactly. Only episode metadata, destination metadata, policy
  provenance, and the reviewed display title may change. The disc-title
  history and append-only event log are updated atomically.
- A correction remains held as `corrected_identification_ready`. The UI states
  that no media has moved and requires a separate explicit confirmation before
  the existing verified encode may be placed in Jellyfin. Synthetic tests
  verify both elimination and byte preservation.

## Opt-in Jellyfin collision comparison (2026-08-16)

- Organize-stage `library_collision` cards now offer an explicit **Inspect file
  differences** action. After confirmation, RipWeaver reads only the exact
  verified pipeline encode and the single conflicting Jellyfin file with local
  FFprobe; it does not rename, move, overwrite, delete, or transcode either
  file.
- The comparison is path-redacted and displays each file's modified time, size,
  resolution and scan type, video codec, audio codecs, and container. The
  request is bound to the held artifact digest and stops if the collision or
  either file changes during inspection.
- The same card offers separate **Play new encode** and **Play existing
  Jellyfin file** controls. Each requires its own confirmation, revalidates the
  held artifact and exact single collision, and opens only the selected file in
  the Windows default media player without modifying it.
- Pre-encode collisions remain held without this comparison because there is no
  verified new encode to compare yet. Corrected identifications still proceed
  through their separate placement confirmation and will expose this comparison
  if placement discovers an actual library collision.
- Implementation tests use synthetic files and an injected FFprobe result. No
  optical drive or real media file was read while adding the feature.

## Structured season/disc label context and Gemini coherence (2026-08-16)

- Disc preparation now recognizes explicit television shorthand including
  `S4`, `S04`, `Season 4`, `D3`, `D03`, `Disc 3`, `Disk 3`, `DVD3`, and joined
  forms such as `S04D03`. Season and disc numbers are stored separately from
  the release/series hint and survive later TMDb or Gemini canonical-series
  resolution.
- A parsed season is a hard automatic candidate boundary: OpenSubtitles,
  advisory local scoring, and Gemini receive only that season. RipWeaver does
  not silently widen a parsed `S4` disc to the complete series after weak
  subtitle evidence.
- A parsed disc ordinal only reorders the complete in-season candidate set
  toward the corresponding later-season area. It never removes candidates,
  assumes MakeMKV title order, or supplies episode identity evidence.
- Before accepting assignments, RipWeaver validates the whole same-disc set,
  including independently identified durable siblings and the current run's
  proposals. Assignments must be unique, remain in one season, and fit in a
  compact episode window no wider than the known relevant-title count. This
  gate now runs even when the saved season is unknown; the observed six-title
  `E12,E11,E01,E02,E03,E04` split is therefore held for review even when two
  Gemini passes agree individually.
- Regression coverage uses synthetic labels, catalogues, and provider results;
  no optical drive, media file, or live provider was accessed.
### Extended-cut subtitle retry and season-boundary exit (2026-08-16)

- TV identification initially collects six evenly distributed Whisper windows.
  When an episode remains unresolved after the in-season OpenSubtitles pass,
  RipWeaver collects one additional offset set of up to six windows and reruns
  the same full-subtitle search. This is intended for extended/reconstructed
  cuts whose inserted dialogue or shifted scenes weaken the first sample set.
- The retry keeps the original confidence and multi-window consensus rules; an
  unmatched inserted scene is neutral and cannot lower a candidate into a
  match, while at least two independently qualifying anchors are still needed.
- The retry is cached against the exact verified source and sampling version,
  is limited to twelve total private excerpts, and cannot repeat indefinitely.
- An explicit season such as `S4` remains the automatic-assignment boundary.
  Only after the in-season subtitle retry and bounded Gemini checks fail may
  the local OpenSubtitles matcher inspect other seasons. Any such result is
  logged and exposed as an `outside-S04-review-only` candidate, is never
  assigned automatically, and consumes no additional Gemini request.
- All expected disc titles must be admitted and no title may still be queued or
  running in identification before automatic disc analysis starts. Local
  OpenSubtitles matches, the offset retry, and narrowed elimination therefore
  finish before external episode ranking begins.
- Up to twelve private Whisper windows remain available locally. Gemini receives
  at most the six strongest non-duplicate excerpts plus at most six bounded
  Whisper/subtitle passage pairs drawn from the three strongest local episode
  candidates; entire subtitle files are never transmitted.
- Every unresolved title on the disc is sent in one proposal request rather
  than four-title chunks. One confirmation request then audits the complete
  proposed one-to-one assignment map. Normal successful operation therefore
  uses zero Gemini calls when local evidence succeeds and at most two calls for
  episode ranking regardless of whether the disc has five or more misses.
- The exact path-free request body is SHA-256 keyed to a private response cache.
  An unchanged model, evidence set, candidate set, reviewer note, and matching
  context reuse the prior structured response after restart instead of spending
  credits again. Changed evidence or candidates produce a new digest.

### Release-aware subtitle variants (2026-08-16)

- Subtitle lookup now separates canonical series identity from release edition.
  `The Office Superfan Episodes` produces a `superfan` release profile plus the
  canonical fallback query `The Office`; equivalent support exists for generic
  extended/uncut labels.
- A recognized edition performs one edition-bearing OpenSubtitles search and
  one canonical/TMDb fallback search. Provider metadata is ranked as `exact`,
  `compatible`, or `generic`. An unrecognized edition remains `unresolved` and
  must not be described as an exact regular-edition match.
- RipWeaver retains at most two distinct provider releases per episode. This
  exposes alternatives without downloading every upload returned by the
  provider. Exact Superfan metadata ranks ahead of Peacock/PCOK/extended
  compatibility and regular broadcast fallbacks.
- Transcript comparison, not the release label, makes the episode decision.
  Every Whisper window compares against the retained variants and keeps only
  the strongest variant for each episode. Multiple uploads of one episode
  therefore contribute only one episode vote and cannot defeat another episode
  merely because more subtitle releases were available.
- Cache filenames and the season manifest retain the release classification and
  profile without source paths. Existing schema-1 subtitle caches are treated
  as unresolved and receive one release-aware refresh; completed schema-2
  caches restore variant classifications after restart.
- OpenSubtitles attempts record the requested edition and counts of exact,
  compatible, generic, and unresolved references. The dashboard evidence panel
  labels those counts, and a successful local match reports its selected
  reference-edition class.
- `episode_match_review` now enters the same automatic disc-level fallback as
  other unresolved TV outcomes. This closes the routing gap observed on the
  six-title season-5 disc, where the first matcher stopped before release-aware
  retry, range fencing, or batched Gemini could run.
- Tests use only synthetic provider records, subtitle text, and ASR scores. No
  optical disc, staged media, OpenSubtitles, Gemini, or other live provider was
  accessed while implementing this behavior.

### Disc ordinal candidate window (2026-08-16)

- A parsed disc ordinal now combines with the number of episode-like titles to
  order the initial candidate catalogue. For `D2` with six titles, `E07-E12`
  are considered first; `D4` with six titles considers `E19-E24` first.
- This expected window is advisory only. It removes no aired episodes, cannot
  assign an episode, and does not assume MakeMKV title order. Dialogue evidence
  still decides matches, while two independently supported same-disc matches
  may establish the stricter evidence-derived range fence.

### Durable initial-matcher decision trace (2026-08-16)

- The first local subtitle matcher now records a path- and dialogue-redacted
  trace for successful matches and review outcomes. Each sampled window retains
  its time position, transcript metrics, subtitle-variant count, every episode's
  best version-collapsed score, threshold result, release class, and rejection
  reason.
- The final record retains the selected episode, runner-up, score, window votes,
  segment and engine thresholds, and the explicit acceptance or review reason.
  Successful titles therefore remain explainable after transcoding and
  organization instead of retaining only their final filename.
- Complete candidate events use the existing append-only identification audit
  outside routine dashboard polling. Each title card has an on-demand
  `Load complete matching log` control; older runs without this evidence are
  labelled as such and require an identification retry to populate it.
- Process logs also emit one safe summary per sampled window and one final
  matcher decision. They contain episode IDs and scores but no transcript text,
  source paths, subtitle paths, credentials, or provider responses.
- Synthetic tests cover successful and held first-pass decisions, alternative
  subtitle releases, candidate rejection reasons, restart persistence, and
  dialogue/path redaction. No live media or provider was accessed.

### View-scoped adaptive dashboard polling (2026-08-16)

- Routine dashboard refreshes no longer serialize every historical pipeline
  item and rip job every three seconds. The disc dashboard requests the loaded
  and explicitly selected disc fingerprints plus any globally active rip jobs;
  the queue requests actionable work, and the attention view requests only
  failures and review holds. Existing unscoped API behavior remains available
  for explicit one-time refreshes and compatibility.
- Active visible work retains a three-second refresh cadence. An idle visible
  view backs off to twelve seconds, matching-performance history refreshes at
  most once per minute, and a hidden browser tab suspends dashboard polling.
  Returning to the tab triggers an immediate refresh.
- Queue and attention pages do not poll optical-drive status that they do not
  display. The redundant two-second selected-job poll was folded into the
  scoped dashboard snapshot, while button actions continue to update from
  their direct responses.
- Pipeline item listing now decodes its SQLite rows in one query rather than
  opening one database connection per historical item. View scopes are bounded
  to sixteen validated path-free disc fingerprints and do not change worker,
  matching, ripping, transcoding, organization, or authorization behavior.
- Synthetic tests cover scope validation, active jobs outside the selected
  disc, selected-disc terminal history, attention-only items, and empty-disc
  fallback behavior. No optical drive, media file, or external provider was
  accessed.

### Mandatory whole-disc coherence and remount-safe polling (2026-08-24)

- A seasonless-disc bug allowed Gemini's individually consistent results to
  bypass the existing set-level check. Whole-disc coherence is now a final,
  provider-independent gate immediately before any current proposal advances.
  It combines current proposals with durable same-fingerprint sibling episode
  outcomes and rejects mixed seasons, duplicate episodes, or an episode span
  wider than the known relevant-title count.
- A rejected set is held as `whole_disc_coherence_review_required`; no proposed
  title from that run is queued for transcode. The review card explains the
  stop and preserves the normal explicitly reviewed retry/manual correction
  paths. The gate rejects evidence but never invents episode identity.
- Dashboard polling retains its view scopes and adaptive 3/12-second cadence.
  Identical requests are now shared across component remounts, so moving among
  tabs cannot accumulate duplicate copies of the same slow request. Unmounted
  and hidden views schedule no further polls, and matching-performance history
  remains bounded to one request per minute across remounts.
- Pipeline response composition reads the current item contract once, reuses
  the already-loaded configuration for every visible row, and queries series
  proposal events only for the one review state that can display them.
- A durable queue pause now survives backend restart. Normal active startup
  still uses the one-minute grace period, but startup no longer converts an
  already-paused queue into an automatic delayed resume; the user must choose
  Resume explicitly.
  Synthetic focused tests, Ruff, frontend lint/type checking, and the production
  build cover these changes; no optical disc or media was read or modified.

### Restart-safe unresolved-disc coordination (2026-08-16)

- The background downstream coordinator now uses the same automatic unresolved
  review-code policy as the immediate post-rip path. In particular,
  `episode_match_review` triggers the completed-disc analysis instead of
  remaining held indefinitely after a restart.
- The durable queue now permits that review state to enter
  `all_season_analysis_running`. Previously, the coordinator selected the disc
  correctly but the transition validator rejected the batch before any media
  evidence was read, leaving the cards unchanged.
- Before deciding whether a disc is ready, the coordinator collapses duplicate
  original and `-recovery-...` queue records by inventory fingerprint and title
  index. Only the most recently updated lineage represents that physical title;
  stale records can no longer inflate the settled-title count, keep a disc
  falsely pending, or enter the analysis batch alongside their replacement.
- The coordinator still waits until every expected title has a current queue
  record and none of those current identify records is queued or running. This
  does not weaken the independent-evidence policy and does not let title order
  or sequence position name an episode.
- Regression coverage recreates a disc containing old review records, newer
  recovery records, and an in-progress recovery. It verifies that analysis
  waits for the current recovery and then receives only the newest title
  lineages. A queue-level and resolver-level handoff test also verifies the
  `episode_match_review` transition. No optical drive, media file, or provider
  was accessed by the tests.

### Exhaustive bounded TV-identification fallback (2026-08-20)

- An unresolved per-title dialogue pass now always receives one six-window
  offset retry when the initial six produce no qualifying candidate, only one
  independent vote, or a consensus whose best score remains below the final
  engine threshold. The retry reason and sampled-window count are retained in
  the redacted identification audit.
- The completed-disc coordinator now accepts one remaining unresolved title.
  That title proceeds through the existing timestamp-independent whole-subtitle
  search, cached offset Whisper evidence, sibling-history range fence, residual
  matching, and configured two-pass Gemini/content fallbacks before returning
  to review. MakeMKV title order remains non-evidence and no threshold is
  lowered.
- Independent-evidence holds enter the local disc cascade even when Gemini is
  disabled; external fallback remains controlled by its existing setting. The
  manual unmatched-TV boundary also accepts one explicitly confirmed MKV.
- Regression coverage includes zero-candidate initial passes, below-engine
  initial consensus, singleton automatic coordination, singleton resolver
  handoff, and a one-file manual unmatched request. The full suite passes with
  synthetic/saved data only; no optical drive, staged media, or live provider
  was accessed.

### Reviewed episode scope and edition-aware subtitle handoff (2026-08-25)

- A saved-data audit of one five-title Superfan disc showed that Whisper had
  retained up to twelve usable windows per unresolved title, but all 67
  OpenSubtitles references were classified as an unresolved release. The disc
  contracts still retained the `Superfan` edition marker; the disc coordinator
  lost it when it correctly replaced the packaging label with the canonical
  TMDb series name before subtitle lookup.
- Disc analysis now keeps those two identities separate. TMDb, assignment
  contracts, and Jellyfin continue to use the resolved canonical series name,
  while OpenSubtitles receives a standardized `Superfan Episodes` or `Extended`
  lookup name inferred from the exact disc's saved media context. This activates
  the existing exact/compatible/generic release search and cache separation
  without letting release metadata assign an episode.
- The manual TV-analysis boundary accepts an optional reviewed first/last
  episode for a known season. The dashboard exposes this as a disc-paperwork
  candidate range. It filters OpenSubtitles, local advisory comparison, Gemini,
  residual elimination, and coherence inputs to the stated candidates, but it
  never maps title order or range position to an episode. Every automatic name
  still requires the normal independent two-window OpenSubtitles evidence or a
  separately enabled two-pass Gemini result, followed by whole-disc coherence.
- The reviewed range is path-free and dialogue-free in the identification
  audit and API response. Invalid, incomplete, seasonless, reversed, or overly
  broad ranges stop before the background analysis begins.
- The full Python suite, focused Ruff checks, frontend lint/type checking, and
  the production build pass with coverage for the release-hint handoff,
  candidate filtering, and request forwarding. Diagnosis used only saved,
  dialogue-redacted audit data; no optical disc, MKV, transcode, organization,
  or live provider operation was performed.

### Exact-disc context reconciliation and responsive subtitle analysis (2026-08-25)

- Automatic TV recovery now reconciles the exact fingerprint's complete held
  sibling set before starting disc analysis. A valid season retained by any
  sibling narrows the complete disc even when other legacy recovery contracts
  are seasonless. Superfan, extended, unrated, and supercut packaging is
  canonicalized for the series lookup while remaining available to the
  edition-aware subtitle provider.
- Conflicting non-null seasons, conflicting canonical series names, mixed exact
  fingerprints, or an explicit non-TV sibling stop for review. RipWeaver no
  longer chooses whichever context happened to appear on the first held item
  or silently expands a known-season disc to the complete aired catalogue.
- CPU-heavy fuzzy subtitle comparisons cooperatively yield to API/WebUI threads
  while traversing a finite candidate/release work set. There is no fixed total
  matching deadline: long but advancing whole-disc analysis may finish, while
  individual provider calls retain their own bounded network behavior.
- Synthetic regressions cover mixed seasonless/Season 7 siblings, release-name
  canonicalization, conflicting-season refusal, and cooperative CPU yielding.
  No optical drive, staged MKV, provider, transcode, organization, or eject
  operation was used for validation.

### Known-season altered-cut ladder and timestamped dialogue (2026-08-25)

- A confidently known altered-cut season now tests exact and compatible
  Superfan/extended references before generic broadcast subtitles. The
  alternate-release provider retains distinct Extended, Uncut, Unrated,
  Supercut, Director's Cut, Peacock, and generic families rather than allowing
  two early provider results to hide the remaining families. Other seasons are
  still reached only after this same-season ladder is exhausted.
- Private Whisper evidence now retains each sample's source timestamp. The
  subtitle scorer tests one consistent scale/offset clock across multiple
  anchors (including offsets up to five minutes), then keeps the bounded global
  timestamp-free dialogue search for discontinuous inserted-scene jumps.
  Existing version-3 transcript dossiers are invalidated by the new sampling
  identity and will be recollected only when a separately triggered real retry
  is allowed to read that exact staged source.
- Known altered cuts receive an expanded but finite runtime envelope before
  dialogue scoring, so a long Superfan episode is not rejected by the ordinary
  broadcast-runtime guard. Independent multi-window confidence, margin,
  one-to-one assignment, play-all review, and whole-disc coherence checks still
  control automatic naming.
- Synthetic tests cover release-ladder ordering, distinct release-family
  retention, timestamp persistence, constant offset plus duration drift,
  inserted-scene global recovery, expanded altered-cut runtime, and
  cooperative progress without a total-time cutoff. Validation did not read an
  MKV, access a disc, call TMDb/OpenSubtitles/Gemini, rip, transcode, organize,
  delete, or eject anything.

### Held live Drive 4 identification validation (2026-08-25)

- A separately user-authorized validation started RipWeaver with automatic rip
  and downstream workers held, kept the durable queue paused, and read only the
  four unresolved staged Season 7 Disc 4 titles. No rip, transcode,
  organization, deletion, overwrite, or eject ran.
- The first live pass exposed and fixed four orchestration boundaries that the
  synthetic matcher tests had not exercised together: explicit episode-range
  labels are now valid sequence diagnostics; Gemini's private transaction
  recorder is excluded from the deterministic request digest; both the route
  and analyzer select the newest lineage before testing review eligibility; and
  a remaining title inherits its altered-release profile from the newest
  siblings on the exact disc.
- The full five-title disc result is coherent: the already completed title 1 is
  S07E21, title 2 matched S07E22 with four qualifying subtitle windows, title 4
  matched S07E23 after evidence-based residual reduction, title 5 matched
  S07E24 through the altered-release pass with six qualifying windows, and the
  remaining title 3 matched S07E20 after two consistent, runtime-valid Gemini
  passes. The one-title pass remained independently evidence-gated; catalogue
  elimination alone did not name it.
- Both accepted Gemini provider responses are retained only in the bounded
  private trace; the public audit records their status, candidate set,
  consistency, confidence, runtime decision, and response hashes without raw
  dialogue. Successful single-title residual analyses are now also valid
  matching-performance telemetry records.

### Held live remaining-disc identification validation (2026-08-25)

- A separately user-authorized follow-up kept automatic ripping and every
  downstream worker held while processing the two remaining inserted Season 8
  discs sequentially. The durable queue stayed paused throughout; no rip,
  transcode, organization, deletion, overwrite, or eject operation ran.
- Season 8 Disc 1 independently matched its seven unresolved titles as
  S08E01-E06 and S08E08. The existing S08E07 result participated only in the
  final whole-disc coherence check. The run established three direct anchors,
  applied seven proposals, and left zero unresolved titles after about 9.8
  minutes.
- Season 8 Disc 2 independently matched all eight titles as S08E09-E16. It also
  established three direct anchors, applied eight proposals, and left zero
  unresolved titles after about 11.9 minutes. Both successful runs demonstrate
  why the previous ten-minute total deadline was unsafe; provider calls remain
  bounded while finite CPU analysis has no arbitrary disc-wide cutoff.
- The second live run exposed a release-context loss after TMDb canonicalized
  the reviewed `Superfan Episodes` name to the broadcast series name. The
  canonical metadata remains unchanged, but subtitle lookup now retains the
  reviewed edition across that resolution boundary. The same path covers
  Superfan, Extended, Unrated, Supercut, and Director's Cut labels and avoids
  duplicating an edition suffix already present in a canonical input.
- Focused regressions and Ruff checks pass. RipWeaver was restarted in held mode
  with the corrected code, the startup read-only drive refresh settled, and all
  three validated disc outcomes remained durable while the downstream queue
  stayed paused.

### Privacy-redacted support export and Gemini capacity fallback (2026-08-29)

- The sidebar now exposes **Support & Bug Reports**. Its loopback/same-origin
  `POST /system/support-bundle` boundary creates a bounded ZIP in memory and
  returns it as a download; no archive is retained or uploaded automatically.
  The bundle contains non-secret runtime/setup status, recent path-redacted
  pipeline events, and bounded tails of direct RipWeaver application logs.
  Credentials, `.env` values, paths, media names/files, transcript dialogue,
  private provider transactions, and unrelated files are excluded or redacted.
- The report page can prepare a GitHub issue or blank-recipient email draft and
  use the operating-system share sheet where supported. Browsers still require
  the user to approve and attach the downloaded ZIP.
- System Configuration already accepts write-only TMDb, OpenSubtitles, and
  Gemini credentials. It now also persists a non-secret primary Gemini model
  plus at most two ordered fallback model IDs. Full credential values remain
  unavailable to browser responses and support exports.
- Credential reads and write-only replacements now honor the same explicit
  `MKV_MATCH_ENV_FILE` location. A source test worktree can therefore use an
  existing ignored credential file without copying, displaying, or committing
  its contents; an explicitly disabled credential file remains non-writable.
- Episode ranking, descriptive bonus analysis, and canonical-series resolution
  now use one bounded key/model order: both configured keys are tried for the
  current model, then a fallback model is allowed after HTTP 429 capacity
  exhaustion, sustained HTTP 503 overload, or an explicit unavailable-model
  response. Ordinary bad requests, invalid structured output, credential
  rejection, and network errors do not silently change models.
- Fallback results retain the model actually used, and private exact-request
  caching keys the response to that actual model. Synthetic tests exercise
  capacity, unavailable-model, generic-error, descriptive, series-resolution,
  cache, redaction, archive-bound, and in-memory download behavior. No live
  Gemini/provider request, credential, media file, or optical disc was used.

### Configurable short-title review (2026-08-29)

- The non-secret `short_title_review_seconds` setting defaults to 150 seconds
  (2 minutes 30 seconds), accepts 0 through 3600 seconds, and is editable in
  System Configuration. Zero disables the automatic short-title hold.
- New rip manifests retain the saved MakeMKV inventory duration for each title.
  After verification, a title shorter than the configured cutoff is held before
  identification. The exact duration and cutoff are stored in its private rip
  contract so a later settings change cannot silently reclassify that item.
- Review offers three reversible choices: keep the MKV and exclude it from
  matching, mark it for deletion review, or explicitly include it in normal
  matching. Exact include/skip decisions are remembered by disc fingerprint and
  title index for future preparation and disc-aware matching scope.
- Marking for deletion changes only durable review metadata. Permanent staged
  MKV deletion remains a separate existing endpoint with a second confirmation,
  exact contract/path validation, and no media-library mutation.
- Focused tests use synthetic inventory and tiny dummy files only. Validation
  does not access an optical disc, invoke MakeMKV/FFprobe/HandBrake, inspect real
  media, delete user media, organize a library, or eject a drive.
