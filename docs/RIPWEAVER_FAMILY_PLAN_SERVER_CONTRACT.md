# RipWeaver Family Plan Server Contract

This specification defines the optional server endpoints that allow RipWeaver
desktop installations to upload reviewed Family Review planning choices and
apply matching plans to discs sharing the same fingerprint.

All payloads are **strictly path-free and transcript-free**: never store or
accept dialogue quotes, transcript text, word lists, audio, video, file paths,
drive serial numbers, or credentials.

---

## 1. Capability Advertisement (`GET /v1/schema`)

Keep existing `schema_version: 4` fields unchanged for backwards compatibility,
and add these three optional fields:

```json
{
  "schema_version": 4,
  "service_version": "1.x.y",
  "family_plans_supported": true,
  "family_plan_schema_version": 1,
  "family_plan_submissions_quarantined": true
}
```

Client behavior:
- Existing servers omitting `family_plans_supported` remain fully compatible
  with normal disc-layout lookup and submissions.
- The desktop outbox holds queued Family Plans cleanly until the server
  advertises `"family_plans_supported": true`.

---

## 2. Submit Family Plan (`POST /v1/family-plans/submissions`)

### Request Headers
- `Authorization: Bearer <installation_access_token>` (`rwc_...`)
- `Idempotency-Key: family-plan-<payload_sha256>` (64-hex SHA-256 of canonical sorted compact JSON)
- `X-RipWeaver-Version: <client_version>`
- `Content-Type: application/json`

### Request Body Schema (`schema_version: 1`, `extra: forbid`)

| Field | Type | Validation |
| --- | --- | --- |
| `schema_version` | integer | Must equal `1` |
| `mode` | string | Must equal `"ripweaver-family-plan"` |
| `disc_fingerprint` | string | 16 lowercase hex chars (`^[0-9a-f]{16}$`) |
| `content_hash` | string \| null | 32 uppercase hex chars (`^[0-9A-F]{32}$`) |
| `title_index` | integer \| null | `0..9999` |
| `source_file` | string \| null | `^[A-Za-z0-9_.-]{1,96}$` |
| `segment_map` | string[] | Each token `^[A-Za-z0-9_.-]{1,32}$` |
| `media_type` | string \| null | `"dvd"`, `"bluray"`, or `"uhd"` |
| `media_title` | string \| null | Max 300 chars; reject `/` and `\` |
| `media_year` | integer \| null | `1880..2100` |
| `duration_ms` | integer | `1..43200000` |
| `completed_categories` | string[] | Unique subset of `"profanity"`, `"sexual_dialogue"`, `"sexual_scene"` |
| `include_profanity` | boolean | Strict boolean |
| `revision_sha256` | string | 64 lowercase hex chars |
| `decisions` | object[] | Max 5000 items, unique `finding_id` |
| `range_restores` | object[] | Max 500 `{start_ms, end_ms}` items |
| `effective_edits` | object[] | Max 5000 `{start_ms, end_ms, action}` items |

Each item in `decisions`:
- `finding_id`: `^[a-zA-Z0-9_-]{1,80}$`
- `category`: `"profanity" | "sexual_dialogue" | "sexual_scene"`
- `modality`: `"audio" | "video"`
- `tier`: `^[a-z0-9_-]{1,32}$` or `null`
- `uncertain`: boolean
- `original_start_ms`, `original_end_ms`: `0 <= start < end <= duration_ms`
- `final_decision`: `"restore" | "mute" | "skip" | "disabled"`
- `final_start_ms`, `final_end_ms`: both `null` for `"restore"` / `"disabled"`; otherwise `0 <= start < end <= duration_ms`
- `user_modified`: boolean
- `source`: `"ai_finding" | "manual"`

### Synthetic Request Example

```json
{
  "schema_version": 1,
  "mode": "ripweaver-family-plan",
  "disc_fingerprint": "0123456789abcdef",
  "content_hash": "ABCDEF0123456789ABCDEF0123456789",
  "title_index": 4,
  "source_file": "00800.mpls",
  "segment_map": ["501", "502"],
  "media_type": "bluray",
  "media_title": "Example Movie",
  "media_year": 2007,
  "duration_ms": 8640000,
  "completed_categories": ["sexual_dialogue", "sexual_scene", "profanity"],
  "include_profanity": true,
  "revision_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "decisions": [
    {
      "finding_id": "dlg-0001",
      "category": "sexual_dialogue",
      "modality": "audio",
      "tier": "mild",
      "uncertain": false,
      "original_start_ms": 120000,
      "original_end_ms": 123500,
      "final_decision": "restore",
      "final_start_ms": null,
      "final_end_ms": null,
      "user_modified": true,
      "source": "ai_finding"
    },
    {
      "finding_id": "vis-0001",
      "category": "sexual_scene",
      "modality": "video",
      "tier": null,
      "uncertain": true,
      "original_start_ms": 2400000,
      "original_end_ms": 2445000,
      "final_decision": "skip",
      "final_start_ms": 2398000,
      "final_end_ms": 2448000,
      "user_modified": true,
      "source": "ai_finding"
    }
  ],
  "range_restores": [],
  "effective_edits": [
    { "start_ms": 2398000, "end_ms": 2448000, "action": "skip" }
  ]
}
```

### Server-Side Validation & Privacy Rules
1. Reject unknown keys (`extra: forbid`).
2. Reject payloads larger than `4 MiB`.
3. Compute `payload_sha256` from canonical JSON (`sort_keys=True, separators=(",", ":"), ensure_ascii=False`).
4. Treat repeated `Idempotency-Key` values for the same installation as idempotent and return the original receipt.
5. Store new submissions in **pending quarantine** (`publication_eligible: false`) until reviewed or promoted by consensus/moderation.

### Response (`202 Accepted`)

```json
{
  "submission_id": "fps_01JXYZEXAMPLE123",
  "disc_fingerprint": "0123456789abcdef",
  "payload_sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
  "status": "pending",
  "validation_version": 1,
  "publication_eligible": false
}
```

Error codes:
- `401`: missing/invalid installation token
- `400` / `422`: schema or privacy validation failure

---

## 3. Look Up Family Plans (`GET /v1/family-plans/by-fingerprint/{disc_fingerprint}`)

### Request Headers
- `Authorization: Bearer <installation_access_token>`

### Optional Query Parameters
- `content_hash`: 32 uppercase hex chars (exact disc release match)
- `title_index`: integer (`0..9999`)
- `duration_ms`: integer (`1..43200000`) — server may filter to plans within `±2000 ms`

### Response (`200 OK`)

Return `404 Not Found` (or `200 OK` with `"plans": []`) when no plan exists.

```json
{
  "disc_fingerprint": "0123456789abcdef",
  "plans": [
    {
      "plan_id": "fp_01JXYZPLAN001",
      "content_hash": "ABCDEF0123456789ABCDEF0123456789",
      "title_index": 4,
      "state": "confirmed",
      "independent_support": 2,
      "plan": {
        "schema_version": 1,
        "mode": "ripweaver-family-plan",
        "disc_fingerprint": "0123456789abcdef",
        "duration_ms": 8640000,
        "completed_categories": ["sexual_dialogue", "sexual_scene", "profanity"],
        "include_profanity": true,
        "revision_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "decisions": [],
        "range_restores": [],
        "effective_edits": [
          { "start_ms": 2398000, "end_ms": 2448000, "action": "skip" }
        ]
      }
    }
  ]
}
```

Notes for server implementation:
- Clients accept either full `decisions` arrays (preserving original findings,
  tiers, and kept/restored items) or minimal `effective_edits`-only plans.
- Clients enforce a local `±2000 ms` duration guard before applying any plan to
  an open session or local MKV so theatrical and extended cuts never mix.
- Moderation recommendation: keep submissions quarantined (`pending`) until
  reviewed or corroborated by multiple independent installations; publish
  consensus plans as `state: "confirmed"` and single-user hints (if offered)
  as `state: "provisional"`.
