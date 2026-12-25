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

RipWeaver sends up to 12 sampled frames per request at roughly one frame per
second, plus the nearby transcript excerpt if there is dialogue. It processes
one scan at a time. The original MKV and audio stream remain on Windows.
The frames and transcript excerpts sent to this guest are still private
media. Keep request bodies and model responses out of shared logs and reports.
The vision sampling can miss brief events. The pilot should measure performance
and check whether real scene boundaries are usable before relying on the filter.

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

## Return to the Windows agent

- Approved guest SSH alias or instructions for the owner to resolve it locally.
- Ollama and driver versions, P100 VRAM, and the model tag.
- Whether the exact model is loaded on GPU, the guest and tunnel test results,
  and cold and warm latency. RipWeaver’s per-window read timeout is 120 seconds.
- Any guest, driver, firewall, or service changes that still need approval.

Once those checks pass, open **Settings → Set up Family analyzer → Check Family
setup** over the running tunnel. The Windows timing tools already passed a
generated speech test, with all seven recognized words aligned by Nyra. The
planned first real test is a short, explicitly approved *Transformers* sample.
The full movie, Family render and Jellyfin placement are separate steps.
