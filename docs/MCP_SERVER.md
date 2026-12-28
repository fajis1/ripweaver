# RipWeaver MCP Server

RipWeaver ships a built-in, zero-extra-dependency [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) stdio server so AI assistants such as **Antigravity**, **Codex**, **Cursor**, and **Claude Desktop** can inspect RipWeaver state, manage queues and Family Review edits, and run guarded physical/render actions.

## Safety & Privacy Guardrails

- **Loopback only:** `--base-url` accepts only `127.0.0.1`, `localhost`, or `::1` HTTP(S) URLs with no credentials, query strings, or fragments.
- **No secrets exposed:** Settings reads use the redacted `/system/config` view. `.env`, API keys, credentials, and tokens are never read or returned.
- **No destructive media tools:** Delete, overwrite, and triage-file-moving operations are not exposed.
- **Explicit confirmation flags:** `ripweaver_eject_drive` requires `confirm_eject: true`, and `ripweaver_start_family_render` requires `confirm_render: true` alongside the exact `revision_sha256`.
- **Optional `--read-only` mode:** Hides and refuses all write and physical tools, exposing only the 10 read-only inspection tools and 3 resources.
- **Offline fallback:** When the RipWeaver Web UI is offline, read-only status, settings, jobs, Family queue, and saved Family sessions return structured local state with `"server_online": false`.

## Launching Directly

```powershell
# Full control (with confirmation flags for eject/render)
mkv-match mcp --base-url http://127.0.0.1:8001

# Strict read-only mode
mkv-match mcp --base-url http://127.0.0.1:8001 --read-only

# Or directly via module
python -m mkv_episode_matcher.mcp_server --base-url http://127.0.0.1:8001
```

## Client Configuration Snippets

### Antigravity (`~/.gemini/config/mcp_config.json`)

```json
{
  "mcpServers": {
    "ripweaver": {
      "command": "<path-to-venv>/Scripts/python.exe",
      "args": ["-m", "mkv_episode_matcher.mcp_server", "--base-url", "http://127.0.0.1:8001"]
    }
  }
}
```

### Codex CLI (`~/.codex/config.toml`)

```toml
[mcp_servers.ripweaver]
command = "<path-to-venv>/Scripts/python.exe"
args = ["-m", "mkv_episode_matcher.mcp_server", "--base-url", "http://127.0.0.1:8001"]
```

### Cursor (`~/.cursor/mcp.json`) / Claude Desktop (`claude_desktop_config.json`)

Use the same `mcpServers.ripweaver` block shown for Antigravity above. Add `"--read-only"` to `args` if you want strict read-only access.

## Tools (18)

### Read-Only (10)
| Tool | Description |
| --- | --- |
| `ripweaver_status` | Server status and version (works offline). |
| `ripweaver_get_settings` | Non-secret public configuration (works offline). |
| `ripweaver_list_drives` | Optical drives and loaded disc state. |
| `ripweaver_list_jobs` | Recent rip orchestration jobs (works offline). |
| `ripweaver_list_pipeline` | Downstream pipeline items with optional `stage`/`state` filters. |
| `ripweaver_family_queue` | Family Planning scan queue, live progress, and scan modes (works offline). |
| `ripweaver_list_family_sessions` | Saved Family Review sessions (works offline). |
| `ripweaver_get_family_session` | Session metadata, findings, edits, and bounded transcript word search (`word_query`, `max_words`). |
| `ripweaver_family_render_status` | Live render progress percentage and completion state. |
| `ripweaver_check_external_ai` | Non-waking health checks for external ASR, Ollama, LLM, and Audio Separator URLs. |

### Safe Queue & Review Controls (6)
| Tool | Description |
| --- | --- |
| `ripweaver_pipeline_pause_resume` | Pause or resume the processing pipeline (`pause` / `resume`). |
| `ripweaver_family_queue_action` | Retry or skip a Family Planning queue item (`retry` / `skip`). |
| `ripweaver_set_family_scan_mode` | Set `scan_mode` (`split_dialogue_vision`, `balanced`, `fast_vision`, `thorough`, `audio_only`, or `null`) for `video` or `disc`. |
| `ripweaver_set_default_family_scan` | Toggle automatic Family Planning default and optionally release waiting items. |
| `ripweaver_revise_family_finding` | Override a finding (`mute` / `skip` / `restore`), `undo`, or toggle `include_profanity`. |
| `ripweaver_archive_family_session` | Archive or unarchive a completed Family Review session. |

### Guarded Physical / Render Actions (2)
| Tool | Guardrail |
| --- | --- |
| `ripweaver_eject_drive` | Requires explicit `confirm_eject: true`. |
| `ripweaver_start_family_render` | Requires explicit `confirm_render: true` and exact 64-char `revision_sha256`. |

## Resources (3)

- `ripweaver://status` — Live server status and version.
- `ripweaver://family/queue` — Family Planning queue and scan mode state.
- `ripweaver://drives` — Optical drives and loaded discs.
