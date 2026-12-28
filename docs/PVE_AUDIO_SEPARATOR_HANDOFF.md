# Proxmox CT 101 Handoff: Guarded `fp32` Vocal-Stem Separation Service

This document defines the LAN-only audio-separation service on **CT 101**
(`<ct-101-lan-ip>:11440` → loopback `127.0.0.1:11441`) under `gpu-arbiter`,
matching the existing `:11438` ASR and `:11437` Bonsai services.

---

## Ready-to-Send Prompt for Your PVE Agent

```text
Deploy a guarded, LAN-only vocal-stem audio separation service on CT 101
(<ct-101-lan-ip>:11440 -> loopback 127.0.0.1:11441) behind gpu-arbiter,
following the exact same architecture, privacy hygiene, idle unload, and
fair-queue pattern as our existing :11438 ASR service.

Keep existing services (:11435 Ollama, :11437 Bonsai 27B, :11438 ASR,
:8880 Kokoro, doclayout-api.service) untouched and healthy.

1. Runtime & Model (CRITICAL Tesla P100 sm_60 constraints)
- Pin torch==2.5.1+cu124 (sm_60 present) and install audio-separator[gpu]
  (or compatible onnx/torch runtime).
- STRICT fp32 ONLY: set use_autocast=False and NEVER enable bfloat16 (bf16),
  as Tesla P100 (sm_60) has no native bf16 support.
- Pre-download and expose exact model IDs via GET /v1/models:
  - "bs-roformer-v1" (primary: BS-RoFormer ViperX 1297 or Mel-Band RoFormer
    vocal/instrumental checkpoint, strictly fp32 CUDA)
  - "mel-band-roformer-vocals" (optional alias if both checkpoints are cached)
  - "mdx-voc-ft" (optional lightweight fallback: UVR-MDX-NET-Voc_FT.onnx)

2. Warm Residency, Subprocess Isolation & Idle Unload
- Run inference in an isolated worker subprocess that keeps the loaded
  RoFormer model WARM across sequential requests for a movie (do NOT reload
  weights on every slice!).
- Auto-unload the worker back to 0 MiB VRAM after idle_timeout_seconds: 180
  (or on POST /dev/unload triggered by gpu-arbiter for Kokoro/Bonsai/ASR).
- Auto-terminate the worker on CUDA OutOfMemoryError so no VRAM is stranded.

3. Exact HTTP Contract (:11440)
- Non-waking status/discovery endpoints (must NOT load the model):
  - GET /health -> {"ok": true, "loaded_models": [...], "sleeping": true,
                    "in_flight": false, "idle_timeout_seconds": 180,
                    "dtype": "float32"}
  - GET /sep/status -> fair queue & cross-service GPU state
  - GET /v1/models -> {"data": [{"id": "bs-roformer-v1"}, ...]}
- Single-slice separation:
  - POST /v1/audio/separate (multipart/form-data)
    Fields: model (e.g. "bs-roformer-v1"), output_format ("wav_f32"),
            file (pcm_f32le mono or stereo WAV; max 120 MiB)
    Response: 200 application/zip containing EXACTLY:
      - vocals.wav (pcm_f32le)
      - instrumental.wav (pcm_f32le)
    Preserve exact input channel count (mono stays mono, stereo stays stereo)
    and return native stem sample rate (44100 or 48000 Hz; RipWeaver handles
    44.1->48 kHz resampling + exact sample length + 25 ms boundary crossfade).
- Batched movie separation (keeps RoFormer warm in ONE gpu-arbiter turn):
  - POST /v1/audio/separate-batch (multipart/form-data)
    Fields: model, output_format ("wav_f32"),
            files[] (slice_000.wav, slice_001.wav, ...; max 256 MiB total)
    Response: 200 application/zip containing for every index i:
      - {i:03d}_vocals.wav (pcm_f32le)
      - {i:03d}_instrumental.wav (pcm_f32le)

4. gpu-arbiter Integration & Privacy Hygiene
- Require/respect X-Project-Id: ripweaver for fair round-robin queuing.
- Coexist cleanly with :11435 Ollama, :11437 Bonsai 27B, :11438 ASR, and
  :8880 Kokoro: unload idle ASR/Kokoro when needed for RoFormer VRAM, and let
  higher-priority services unload idle separator cleanly.
- Never log uploaded filenames, audio content, or user paths.

5. Deliver a 5-Point Live Verification Report
1. Confirmed LAN URL (:11440), SSH tunnel flag, and GET /v1/models IDs.
2. Measured per-PID VRAM in nvidia-smi (sleeping 0 MiB vs awake fp32
   BS-RoFormer, plus confirmation of bf16=False and clean /dev/unload).
3. Live test of BOTH POST /v1/audio/separate AND POST /v1/audio/separate-batch
   using a synthetic 10 s 48 kHz stereo pcm_f32le WAV (1 kHz + 250 Hz tones),
   verifying output zip members, pcm_f32le subtype, exact channel preservation,
   and zero NaNs/clipping.
4. Measured cold load time, warm per-10s-slice latency, and RTF (and verify
   second sequential slice does NOT reload weights).
5. Verified coexistence under contention with awake Bonsai 27B (:11437) and
   Kokoro (:8880) with zero OOM, plus zero canary filename leakage in logs.
```
