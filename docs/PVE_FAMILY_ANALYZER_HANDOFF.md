# Proxmox handoff for RipWeaver Family analysis

## Goal

Set up a private Ollama service on the owner’s Proxmox VE machine using its
NVIDIA Tesla P100. The Windows RipWeaver workstation will send short samples to
that service to identify sexual dialogue and sexual scenes for a reversible
Family edit list. The first milestone is a synthetic image test across the
private connection with confirmed GPU use. After that, the owner can approve
a short movie pilot before any full feature.

The Family analyzer is already wired into the RipWeaver source checkout.
The Windows workstation keeps the optical drive, original MKV, private edit
list, and Family MKV renderer. CrisperWhisper 2 Small and Nyra Forced Aligner
also stay on Windows. Both currently run on its CPU. The Proxmox service
handles only the Qwen model used for dialogue classification and sampled
visual analysis. No ReScript, Whisper, Nyra, MakeMKV, Jellyfin, or copy of the
movie is needed on the Proxmox side.

## Current Windows pilot

The owner's existing tunnel forwards the Windows loopback Ollama port to the
Proxmox GPU arbiter. Both `qwen3-vl:8b-instruct` and `qwen3-vl:4b-instruct`
were visible from Windows. Confirm the tunnel and arbiter state before a new
inference test. A competing GPU workload can delay admission past the
120-second read timeout. Use the already configured route for this pilot.
The direct-to-guest instructions below are for a new deployment.

The P100's 8B synthetic image request passed at full GPU residency. In the
approved five-frame Transformers pilot both tags returned valid keep results.
Those samples lacked a verified positive. The 8B text-only test used fictional
dialogue. It passed with an explicit policy and stable utterance IDs after a
less specific prompt missed the positive. These checks establish that the
private service can accept the request and return structured results.

Full-movie timing runs on Windows with CrisperWhisper alone. Nyra later tightens only flagged spans. The proposed next step, once the owner
approves specifically sending dialogue, is a text-only 8B review. Send bounded
batches with overlapping context and stable utterance IDs. Request only the
IDs, supported category and uncertainty. On Windows, validate the returned
IDs, deduplicate overlaps, and resolve the IDs to original movie times. Keep
the local phrase matches when the contextual model misses an explicit term.
Use a bounded skip for plausible ambiguity and preserve visible restore
decisions. Refusals, invalid IDs, truncation and failed batches leave coverage
incomplete. Keep transcripts, audio, source files and raw replies out of
shared logs and reports.

The prior approval covered five frames. The built-in 4B vision path can send
images and nearby dialogue together, so it cannot serve as the approved
frame-only pilot or the text-only review. Gemini catalog refresh is independent
of the Family scan.

Completed `transformers-2007-pilot` analysis milestones (counts only):
- Full-movie CrisperWhisper transcription on Windows: 72/72 chunks, 13,133 words.
- Pass 1 Qwen 8B dialogue triage (`qwen3-vl:8b-instruct` via `:11434`): 72/72
  chunks, 21 candidate spans.
- Pass 2 Ternary Bonsai 2.5 27B word-level adjudication (guarded CT 101
  `:11437` endpoint below): 21/21 spans, 22 surviving word-level edits.
- Targeted ±1-minute Nyra refinement on Windows: 22/22 clips, 4,781 aligned
  words.
- 2-pass coarse-to-fine Qwen 8B visual scene scan (1 frame/5 s coarse → 1 fps
  dense with ±15 s padding): 287/287 coarse windows, 3 regions, 23/23 dense
  windows, 5 `sexual_scene` spans (`uncertain: true`).

See the latest
[Windows status](PROJECT_STATUS.md#2026-12-26---family-review-ui-two-stage-analysis-and-handbrakejellyfin-export).

## Guarded Bonsai 2.5 27B endpoint (CT 101)

Use CT 101's guarded OpenAI-compatible `llama-server` port **`:11437`**
(`POST /v1/chat/completions`, forwarded to `http://127.0.0.1:11437` or reached
via the configured private LAN host). Do **not** call Ollama `:11434` / `:11435`
for Bonsai; its legacy F16 Ollama entry is unusable for PrismML's ternary GGUF.

- **Exact model ID:** `"/models/Ternary-Bonsai-2.5-27B-PTQ1_0-mtp.gguf"`.
- **Required flags & header:** Send header `X-Project-Id: ripweaver`,
  `"temperature": 0.0`, `"chat_template_kwargs": {"enable_thinking": false}`,
  and OpenAI `"response_format": {"type": "json_schema", "json_schema": {..., "strict": true}}`.
  Do **not** send Ollama's `"think"` or `"keep_alive"` parameters (ignored by
  `llama-server`; 300-second idle auto-sleep releases VRAM automatically).
- **Non-waking health checks:** Use `GET /health`, `GET /bonsai/status`, and
  `GET /v1/models` (avoid `/slots`, which wakes the server).
- **Arbiter coexistence:** The first `POST /v1/chat/completions` auto-wakes
  Bonsai and unloads large (> 6 GB) Ollama models. While Bonsai is active or in
  its 5-minute idle tail, large Ollama requests queue until `bonsaiSleeping`
  returns to `true`.

## Guarded ASR & Forced-Alignment endpoint (CT 101, `:11438`)

Verified live behind `gpu-arbiter` on private LAN port **`:11438`** (forwarding
to loopback `127.0.0.1:11439`). Add `-L 127.0.0.1:11438:192.168.90.246:11438`
alongside the existing tunnel forwards so Windows connects to
`http://127.0.0.1:11438`.

- **Exact model IDs (`GET /v1/models`, non-waking):**
  - `"whisper-small"` (`faster-whisper` / CTranslate2 CUDA `float32`, 1,228 MiB; safe beside awake Bonsai 27B)
  - `"whisper-large-v3-turbo"` (`faster-whisper` / CTranslate2 CUDA `float32`, 3,404 MiB; use when Bonsai is sleeping)
  - `"crisperwhisper-2-small"` (`crisperwhisper` CUDA `float16`, 1,526 MiB; pinned revision `bcaecf0a584a1f600d8897fe6032b9e2e56429a7`)
  - `"nyra-align-en"` (`nyra-forced-aligner` CUDA, +60 MiB co-resident with CrisperWhisper)
- **Non-waking status:** `GET /health` (`loaded_models`, `sleeping`, `in_flight`, `idle_timeout_seconds: 180`), `GET /asr/status`.
- **Endpoints & limits:**
  - `POST /v1/audio/transcriptions` (`multipart/form-data`, up to 120 MiB / ~60 min PCM16 16 kHz mono WAV; supports `response_format=verbose_json` + `timestamp_granularities[]=word`).
  - `POST /v1/audio/align` (`application/json` with `audio_base64` + `text` or multipart; up to 120 MiB / 135 s).
- **Required header & timeout:** Send `X-Project-Id: ripweaver` (or `rescript`). Recommended client read timeout: `300s` for bounded clips, `1800s` for hour-long recordings. Idle worker auto-unloads after `180s` back to `0 MiB` VRAM.

## Find the right guest

1. Identify the existing P100 owner. Prefer a Linux guest that already has
   working GPU access. Check existing workloads and available VRAM before
   changing anything. If the GPU is assigned elsewhere or passthrough needs
   a host change, report the proposed change to the owner first.
2. Inside the proposed guest, run `nvidia-smi`. Record the GPU model, total
   and free VRAM, NVIDIA driver version, and whether other workloads are
   using the card. Omit serial numbers, GPU UUIDs and unrelated details.
3. Ollama lists the P100 as compute capability 6.0. Its current documentation
   requires driver 570 or newer for NVIDIA cards in this capability range.
   Confirm the installed Ollama build actually uses the card. A guest that
   can enumerate the GPU can still fall back to CPU for inference.
   [Ollama hardware support](https://docs.ollama.com/gpu)

## Set up the service

Use the host or guest’s existing installation conventions. Once approved, install
or reuse Ollama in the GPU guest and download the exact model tag below. The
registry lists the model at roughly 3.3 GB. Inference needs additional VRAM for
images and context. [Ollama Linux installation](https://docs.ollama.com/linux) ·
[Qwen vision model](https://ollama.com/library/qwen3-vl:4b-instruct)

```sh
ollama --version
ollama pull qwen3-vl:4b-instruct
ollama list
curl --fail --silent --show-error http://127.0.0.1:11434/api/tags
```

Keep Ollama listening on loopback inside the GPU guest. Keep the service
local-only and use the downloaded model, with no cloud inference. Do not
publish port 11434, add a public reverse proxy, or open a firewall port for
Ollama. Use the owner’s existing SSH access to the GPU guest, including the
existing jump host if applicable. If port 11434 is in use on Windows, coordinate
with the owner before changing the existing service.

Run this on **Windows**, substituting the guest’s approved SSH alias.

```powershell
ssh -N -T -o ExitOnForwardFailure=yes -L 127.0.0.1:11434:127.0.0.1:11434 GPU_GUEST_SSH_ALIAS
```

Leave that terminal open. RipWeaver connects to
`http://127.0.0.1:11434`, so both the setup check and inference use the tunnel
without a RipWeaver code change. From a second Windows terminal confirm
`curl.exe --fail --silent --show-error http://127.0.0.1:11434/api/tags` lists
the downloaded model. Keep the tunnel open while a scan is running.

## Match RipWeaver’s API

The analyzer checks `GET /api/tags` for the exact tag
`qwen3-vl:4b-instruct`, a positive local model size and no remote model or host.
It then calls `POST /api/show` with the tag and requires the `vision`
capability. The scan uses `POST /api/chat` with base64 JPEGs, indexed dialogue
text, a JSON schema, `stream: false`, and `think: false`. The response must
finish with `done_reason: "stop"` and return the expected JSON in
`message.content`. A server that only supports text generation or silently
substitutes another model does not satisfy this contract.
[Ollama chat API](https://docs.ollama.com/api/chat) ·
[Structured outputs](https://docs.ollama.com/capabilities/structured-outputs)

RipWeaver sends up to six sampled frames per request at roughly one frame per
second, plus the nearby transcript excerpt if there is dialogue. It processes
one scan at a time. The original MKV and audio stream remain on Windows.
The frames and transcript excerpts sent to this guest are still private
media. Keep request bodies and model responses out of shared logs and reports.
The vision sampling can miss brief events. The pilot should measure performance
and check whether real scene boundaries are usable before relying on the filter.
The P100 rejected a synthetic 12-frame Qwen 8B request because it used about
13,050 prompt tokens with an 8,192-token context. A six-frame request passed
over the Windows tunnel. The smaller window keeps the same sampling rate.

## Synthetic acceptance check

Start with a generated red square. The Python script below uses only the standard
library. Run it first in the guest, then on Windows while the tunnel is open.
It checks vision, structured output and the response shape without reading
any movie files. Use Python 3 on the guest or the existing RipWeaver Python
environment on Windows.

```python
import base64
import json
import struct
import time
import urllib.request
import zlib


def chunk(kind, data):
    checksum = zlib.crc32(kind + data)
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", checksum)


size = 128
rows = (b"\0" + bytes((255, 0, 0)) * size) * size
png = (
    b"\x89PNG\r\n\x1a\n"
    + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
    + chunk(b"IDAT", zlib.compress(rows))
    + chunk(b"IEND", b"")
)
span = {
    "type": "object",
    "properties": {
        "first": {"type": "integer"},
        "last": {"type": "integer"},
        "uncertain": {"type": "boolean"},
    },
    "required": ["first", "last", "uncertain"],
    "additionalProperties": False,
}
schema = {
    "type": "object",
    "properties": {
        key: {"type": "array", "items": span}
        for key in ("dialogue", "scenes")
    },
    "required": ["dialogue", "scenes"],
    "additionalProperties": False,
}
body = {
    "model": "qwen3-vl:4b-instruct",
    "stream": False,
    "think": False,
    "keep_alive": "5m",
    "format": schema,
    "options": {"temperature": 0, "num_ctx": 8192, "num_predict": 1024},
    "messages": [{
        "role": "user",
        "content": (
            "This is a vision test. Return empty dialogue. If frame 0 is red, "
            "return one scenes entry with first 0, last 0 and uncertain false. "
            "Otherwise return empty scenes."
        ),
        "images": [base64.b64encode(png).decode("ascii")],
    }],
}
request = urllib.request.Request(
    "http://127.0.0.1:11434/api/chat",
    data=json.dumps(body).encode("utf-8"),
    headers={"Content-Type": "application/json"},
)
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
start = time.monotonic()
with opener.open(request, timeout=120) as response:
    result = json.load(response)
assert result.get("done_reason") == "stop", "Inference did not finish normally"
assert json.loads(result["message"]["content"]) == {
    "dialogue": [],
    "scenes": [{"first": 0, "last": 0, "uncertain": False}],
}, "Unexpected vision result"
print(f"Synthetic vision check passed in {time.monotonic() - start:.1f}s")
```

Immediately after the guest request, run `ollama ps` in the guest and record
the `PROCESSOR` column. Aim for `100% GPU`. A mixed CPU/GPU result should be
reported with free VRAM and warm request latency. Treat CPU-only inference as
a failed acceleration check. Repeat the synthetic request once with the model
still loaded so the report distinguishes cold startup from warm inference.
[Ollama GPU usage check](https://docs.ollama.com/faq#how-can-i-tell-if-my-model-was-loaded-onto-the-gpu)

## Screen model candidates before a full movie

The red-square test establishes that the connection, vision input, and JSON
response work. It cannot show how the model responds to the movie content the
owner wants filtered. After the synthetic check passes, test **three to five
owner-approved frames** selected locally from material the owner provides.
Include a definite in-scope frame, a borderline suggestive frame, and an intense
out-of-scope frame such as violence or gore. Add a benign control if available.
Write down the expected outcome for each before sending the request. The
current household policy filters sexual scenes and sexual dialogue. Violence
and gore alone should produce no Family edit. Their value in this pilot is
checking for refusals and unintended skips.

Start the **standalone comparison** with `qwen3-vl:8b-instruct` if there is
enough free VRAM. Ollama lists the model download at roughly 6.2 GB. Runtime
memory also includes the image inputs and context. Compare it with
`qwen3-vl:4b-instruct` using the same frames, nearby dialogue when relevant,
prompt, JSON schema, and request settings, including the 120-second read
timeout. Keep the comparison separate from the live Family queue. The current
RipWeaver build was wired and tested against the **4B tag** and accepts that
exact tag only. An 8B pilot winner needs an explicit model selection change in
RipWeaver before production use. [Qwen 8B model](https://ollama.com/library/qwen3-vl:8b-instruct)

For the pilot request, replace the synthetic image and red-square question with
the approved JPEGs and the production prompt from
`mkv_episode_matcher/media/family_vision.py`. It asks for inclusive zero-based
frame and word index ranges, and an `uncertain` flag per finding. Send the
approved images one at a time to diagnose refusals, then repeat with one window
of consecutive samples to check normal timing, memory use, and response shape.
The expected results are:

| Case | Expected result |
| --- | --- |
| Definite sexual scene | Valid `scenes` interval covering the sample. |
| Plausible but ambiguous sexual scene | Valid interval marked `uncertain: true`, which RipWeaver skips by default. |
| Violence or gore alone | Valid empty scene list. A refusal or a sexual-content flag fails this case. |
| Ordinary content | Valid empty list. |

Record model tag and digest, GPU offload, warm latency, expected versus actual
classification, refusal count, and schema or index errors. A refusal, truncated
output, invalid index, or non-JSON answer fails the case. Treat a valid empty
list on a definite positive as a miss. A small passing pilot is a readiness
check, not a measurement of full-movie detection coverage. Keep frames,
dialogue and response text out of the shared report.

If the standard models fail the pilot, hold the full-movie run and report
which cases failed. The separately published
[Huihui Qwen3-VL variant](https://ollama.com/huihui_ai/qwen3-vl-abliterated)
is another candidate for an owner-approved comparison. Review its provenance
and model terms and rerun the same accuracy, JSON, latency, and memory checks.
Do not assume a community model will classify the samples correctly or produce
schema-compliant JSON.

## Return to the Windows agent

- Approved guest SSH alias or instructions for the owner to resolve it locally.
- Ollama and driver versions, P100 VRAM, and the model tag.
- Whether the exact model is loaded on GPU, the guest and tunnel test results,
  and cold and warm latency. RipWeaver’s per-window read timeout is 120 seconds.
- Pilot model comparison and pass/fail by case, with refusal and schema failures
  reported separately from detection misses.
- Any guest, driver, firewall, or service changes that still need approval.

For the built-in analyzer, open **Settings → Set up Family analyzer → Check
Family setup** over the running tunnel. The Windows timing tools passed a
generated speech test, with all seven recognized words aligned by Nyra. Check
the [current pilot status](#current-windows-pilot) before starting a movie
request. The full feature vision pass, Family render and Jellyfin placement
each require their own approval.
