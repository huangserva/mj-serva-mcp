# mj-serva-mcp

[中文文档](./README.md)

A local macOS stdio [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) server that operates your already signed-in Midjourney web session through **macOS Accessibility APIs** and **AppleScript**, letting AI coding agents (Codex, Claude Code, Antigravity, Gemini CLI, etc.) generate and download images under strict safety guardrails.

> **Risk & Compliance Notice (Please Read Carefully)**
>
> Midjourney's [Community Guidelines](https://docs.midjourney.com/hc/en-us/articles/32013696484109-Community-Guidelines) restrict account sharing and unauthorized automation. Using this tool carries a **risk of account suspension or termination**. This project is provided strictly for personal local experimentation and is not affiliated with or endorsed by Midjourney. **You assume full responsibility and all risks associated with using this software.**

---

## Why It Is Designed This Way

Most Midjourney automation tools export session cookies/tokens or expose browser remote debugging ports (CDP), creating unnecessary credential exposure. `mj-serva-mcp` takes the opposite approach — **zero credential handling, visible UI only, and fail-closed safety checks**:

| Safety Layer | How It Works |
| --- | --- |
| **No Credential Extraction** | Never reads, exports, or stores cookies, passwords, tokens, or CAPTCHAs; never enables remote debugging |
| **Visible UI Only** | Uses macOS Accessibility APIs to inspect and interact with visible controls in your signed-in **Safari** (including Safari Technology Preview) or Chromium browser (defaults to Comet; also supports Chrome, Brave, Edge, Vivaldi, Arc) |
| **Single Private Folder Lock** | Bound to exactly one configured Midjourney **Private** folder (UUID + exact folder name); aborts immediately if the active URL does not match |
| **Live Owner Verification** | Before every action, opens the folder's `Share` dialog and verifies the heading `Share “<folder_name>”`, sole member list `[<owner>, "you", "Owner"]`, and `GENERAL ACCESS Private`, then closes the modal (even on failure) |
| **Relax + Raw + Parameter Whitelist** | Always enforces `--ar <aspect> --raw --relax` and allows only a strict whitelist of trailing flags (`--p`/`--profile`, `--sref`, `--s`/`--stylize`, `--raw`, `--ar`, `--exp`, `--v 9`/`8.2`, `--relax`) with value validation; blocks `--fast`, `--turbo`, unknown `--` flags, `{}` permutations, URLs, image attachments, and control chars |
| **Dry-Run by Default** | `imagine` defaults to `submit=false`: prefills the prompt, confirms Midjourney parsed `Image · <aspect>`, `Settings` with `raw` + `Relax` (never Fast/Turbo), and clean `Attachments`, then clears the prompt |
| **Draft Protection** | Refuses to write if the prompt box is non-empty or if any image attachment, style, personalization, or Fast/Turbo setting is active |
| **Duplicate Prevention** | Uses an exclusive process file lock (`session.lock`) and per-request ledger (`<request_id>.json`): duplicate `request_id` retries return idempotently, and new submissions are blocked while any request is still `pending` |
| **Verified Downloads** | `download` only saves jobs recorded in the local ledger and visible in the configured folder; verifies owner filename prefix, PNG magic header/`IEND` trailer, minimum size, no symlinks, and atomic `.part` staging |

---

## Prerequisites & macOS Permissions

1. **OS**: macOS (uses `AppKit`, `ApplicationServices`, and `/usr/bin/osascript`).
2. **Python & `uv`**: Python 3.11+ (3.13 recommended) and [uv](https://docs.astral.sh/uv/).
3. **Browser**: **Safari** (including **Safari Technology Preview**) or a Chromium-based browser signed in to `https://www.midjourney.com/` (default: **Comet**; also configurable for **Google Chrome**, **Brave Browser**, **Microsoft Edge**, **Chromium**, **Vivaldi**, **Arc**).
   - Midjourney's web UI must be in **English** (controls are matched by English labels such as `Share`, `Prompt`, `Download image`, `Rerun`, `Close`).
   - Allow automatic multiple-file downloads for `https://www.midjourney.com` in your browser settings so saving all 4 images isn't interrupted.
   - **Safari Setup Notes**:
     - Set `MJ_BROWSER_APP=Safari` (auto-resolves to `com.apple.Safari`; or `Safari Technology Preview` for `com.apple.SafariTechnologyPreview`).
     - Allow downloads: in `Safari → Settings → Websites → Downloads`, set `midjourney.com` (or `www.midjourney.com`) to **Allow** so PNG downloads are not blocked by confirmation sheets.
     - Keep your Private folder tab active in Safari, or grant Automation permission and use `status(open_folder=true)` (if Safari has no open document window, it opens a new document window automatically).
   - Create a dedicated **Private** folder on Midjourney and note its UUID (`/folders/<UUID>`), exact display name, and your account username shown in the folder's `Share` dialog.
4. **macOS Privacy Permissions** (grant to the host app launching the MCP server, e.g., Terminal, iTerm2, Warp, Codex, Claude Code, Antigravity):
   - **Accessibility**: `System Settings → Privacy & Security → Accessibility` — enable your terminal / IDE / MCP host.
   - **Automation**: `System Settings → Privacy & Security → Automation` — allow the host to control your target browser (e.g. `Safari` or your Chromium browser; needed for `status(open_folder=true)` and Safari URL fallback if Accessibility `AXURL` is unavailable).

---

## Installation

```sh
git clone https://github.com/huangserva/mj-serva-mcp.git
cd mj-serva-mcp
uv sync --frozen
```

---

## Configuration

The server validates all required configuration at startup and **exits immediately with a clear error message** if anything required is missing or malformed.

Configuration can be supplied via **environment variables** or a local **`config.json`** (environment variables take precedence).

### Environment Variables

| Env Variable | `config.json` Key | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `MJ_FOLDER_ID` | `folder_id` | Yes | — | 36-character UUID of your Midjourney Private folder |
| `MJ_FOLDER_NAME` | `folder_name` | Yes | — | Exact display name of that Private folder in Midjourney |
| `MJ_OWNER` | `owner` | Yes | — | Midjourney username shown as `you / Owner` in the Share dialog and used as download filename prefix |
| `MJ_BROWSER_APP` | `browser_app` | No | `Comet` | Browser application name (`Safari`, `Safari Technology Preview`, `Comet`, `Google Chrome`, `Chrome`, `Brave Browser`, `Microsoft Edge`, `Chromium`, `Vivaldi`, `Arc`) |
| `MJ_BROWSER_BUNDLE_ID` | `browser_bundle_id` | No | Auto-resolved for known browsers | Explicit macOS bundle identifier if using another browser build (e.g. `com.apple.Safari`, `com.google.Chrome`) |
| `MJ_OUTPUT_DIR` | `output_dir` | No | `./downloads` | Output directory for verified PNGs (`<output_dir>/<job_id>/01.png`..`04.png`) |
| `MJ_STATE_DIR` | `state_dir` | No | `./.state` | Local state directory for request ledger (`<request_id>.json`) and `session.lock` |
| `MJ_BROWSER_DOWNLOADS_DIR` | `browser_downloads_dir` | No | `~/Downloads` | Browser download directory monitored when saving images |
| `MJ_CONFIG_FILE` | — | No | `./config.json` (if present) | Custom path to a JSON config file |

### Local `config.json`

```sh
cp config.example.json config.json
```

`config.json` is gitignored so local account settings are never committed.

---

## Registering the MCP Server

Replace `/path/to/mj-serva-mcp` with your local clone path. If you use `config.json`, you may omit the `env` entries.

### Codex

```sh
codex mcp add mj-serva \
  --env MJ_FOLDER_ID=00000000-0000-4000-8000-000000000000 \
  --env MJ_FOLDER_NAME=My-Private-Folder \
  --env MJ_OWNER=your_midjourney_username \
  --env MJ_BROWSER_APP=Comet \
  -- /path/to/mj-serva-mcp/run.sh
```

Or in `~/.codex/config.toml`:

```toml
[mcp_servers.mj-serva]
command = "/path/to/mj-serva-mcp/run.sh"

[mcp_servers.mj-serva.env]
MJ_FOLDER_ID = "00000000-0000-4000-8000-000000000000"
MJ_FOLDER_NAME = "My-Private-Folder"
MJ_OWNER = "your_midjourney_username"
MJ_BROWSER_APP = "Comet"
```

### Claude Code

```sh
claude mcp add mj-serva \
  -e MJ_FOLDER_ID=00000000-0000-4000-8000-000000000000 \
  -e MJ_FOLDER_NAME=My-Private-Folder \
  -e MJ_OWNER=your_midjourney_username \
  -e MJ_BROWSER_APP=Comet \
  -- /path/to/mj-serva-mcp/run.sh
```

Or in `.mcp.json` / `~/.claude.json`:

```json
{
  "mcpServers": {
    "mj-serva": {
      "command": "/path/to/mj-serva-mcp/run.sh",
      "env": {
        "MJ_FOLDER_ID": "00000000-0000-4000-8000-000000000000",
        "MJ_FOLDER_NAME": "My-Private-Folder",
        "MJ_OWNER": "your_midjourney_username",
        "MJ_BROWSER_APP": "Comet"
      }
    }
  }
}
```

### Antigravity

Add to Antigravity's MCP configuration (`mcp_config.json`):

```json
{
  "mcpServers": {
    "mj-serva": {
      "command": "/path/to/mj-serva-mcp/run.sh",
      "env": {
        "MJ_FOLDER_ID": "00000000-0000-4000-8000-000000000000",
        "MJ_FOLDER_NAME": "My-Private-Folder",
        "MJ_OWNER": "your_midjourney_username",
        "MJ_BROWSER_APP": "Comet"
      }
    }
  }
}
```

### Gemini CLI

Add to `~/.gemini/settings.json`:

```json
{
  "mcpServers": {
    "mj-serva": {
      "command": "/path/to/mj-serva-mcp/run.sh",
      "env": {
        "MJ_FOLDER_ID": "00000000-0000-4000-8000-000000000000",
        "MJ_FOLDER_NAME": "My-Private-Folder",
        "MJ_OWNER": "your_midjourney_username",
        "MJ_BROWSER_APP": "Comet"
      }
    }
  }
}
```

---

## Tools Reference

Recommended workflow: `status` → `imagine(submit=false)` preflight → `imagine(submit=true)` → `poll(save=true)`.

1. **`status(open_folder: bool = False)`**
   Verifies the private folder and sole owner, returning `browser_engine` (`safari` or `chromium`), visible job IDs, current input options, `prompt_empty`, and `input_blockers`. Set `open_folder=true` to open the configured folder URL in a new browser tab (or new Safari document window if none is open).
2. **`imagine(text: str, request_id: str, aspect: str = "4:5", submit: bool = False)`**
   Preflights or submits one Relax + Raw text-to-image job.
   - `text`: Prompt text (10–2000 chars body; no `{`, `}`, `://`, newlines, tabs, `—`, `–`), optionally followed by whitelisted Midjourney parameters at the end.
   - `request_id`: Idempotency key matching `[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}`. Reuse the same ID when retrying.
   - `aspect`: One of `4:5`, `3:4`, `2:3`, `1:1`, `3:2`, `16:9`, `9:16`, `21:9` (a valid `--ar` in `text` overrides the default `aspect` without duplicating `--ar`).
   - `submit`: Defaults to `false` (preflight + clear prompt). Set `true` to record in ledger and submit once.

### Allowed Midjourney Parameter Whitelist

Only the following trailing parameters are accepted (and validated) in `text`. **All other `--` flags — especially `--fast`, `--turbo`, `--draft`, `--stealth`, `--repeat`, `--iw`, `--cref`, `--sw`, `--sv`, and unknown flags — are blocked**, and `--raw --relax` is always enforced:

| Parameter | Allowed Values | Notes |
| --- | --- | --- |
| `--p <code>` / `--profile <code>` | 1–10 alphanumeric/`_`/`-` codes (max 64 chars each; optional `::weight` with `0 < w <= 1000`) | Personalization profiles and moodboard codes; URLs are rejected |
| `--sref <num_or_code>` | 1–10 numeric or alphanumeric codes (same format and optional `::weight`) | Style reference codes; image URLs are rejected |
| `--s <0-1000>` / `--stylize <0-1000>` | Integer `0..1000` | Stylization strength |
| `--raw` | No value | Raw mode (always enforced once) |
| `--ar <ratio>` | `4:5`, `3:4`, `2:3`, `1:1`, `3:2`, `16:9`, `9:16`, `21:9` | Aspect ratio |
| `--exp <0-100>` | Integer `0..100` | Experimental aesthetics |
| `--v <version>` | `9` or `8.2` | Midjourney model version |
| `--relax` | No value | Relax speed mode (always enforced; all other speed flags are blocked) |
3. **`poll(request_id: str, wait_seconds: int = 0, save: bool = False)`**
   Polls an existing request (0–40 seconds per call) without ever resubmitting. When `save=true` and complete, downloads all 4 original PNGs and returns paths + dimensions + SHA-256 digests.
4. **`download(job: str, index: int = 0)`**
   Downloads original PNG(s) for a locally recorded job visible in the folder (`index` `1..4` for a single image, or `0` for all 4). Reuses valid cached files.
5. **`restore(request_id: str, index: int = 1)`**
   Closes an interrupted job detail view (`index` `1..4`) and returns to the configured private folder.
6. **`release_pending(request_id: str, confirm_not_submitted: bool = False)`**
   Closes an unbound local `pending` record only after you manually verify on the webpage that no job was submitted. Never cancels or resends remote jobs.

### CLI Helper

```sh
uv run python client.py
uv run python client.py status
uv run python client.py imagine '{"text":"A quiet lotus garden in morning mist","request_id":"demo-01","aspect":"4:5","submit":false}'
```

---

## Troubleshooting

- **`Configuration error: Missing required setting...`**: Set `MJ_FOLDER_ID`, `MJ_FOLDER_NAME`, and `MJ_OWNER` via env vars or `config.json`.
- **`macOS Accessibility permission is unavailable`**: Enable Accessibility for your terminal / IDE / MCP host in `System Settings → Privacy & Security → Accessibility`, then restart the host.
- **`<Browser> unavailable` / `No window`**: Ensure a single instance of your configured browser is running with at least one open window.
- **`Share count=0`**: Scroll to the top of the Midjourney folder page so the `Share` button is visible, and ensure the UI language is English.
- **`Cannot verify <owner> as sole owner of private <folder>`**: Check your signed-in account, verify the folder is set to Private with no other collaborators, and confirm `MJ_OWNER` and `MJ_FOLDER_NAME`.
- **`Preserve user draft. Input blocked by ...`**: Run `status` to inspect `input_blockers`; manually clear leftover prompt text or attachments before retrying.
- **`A pending task needs poll before a new submission`**: Poll the existing pending `request_id`, or manually verify and close it with `release_pending`.
- **`Unrecognized job, no action taken`**: `download` only accepts job IDs recorded by this local installation's ledger.

---

## Limitations

- **macOS only** (relies on Accessibility APIs and AppleScript).
- **UI-dependent**: Midjourney web layout changes or non-English UI labels can break element detection.
- **Text-to-image (Raw + Relax + whitelisted flags) only**: Supports whitelisted personalization/moodboard/sref/stylize/exp/version/aspect flags, but does not support image attachments, image prompts, upscaling/variations, or Fast/Turbo modes.
- **Shared session boundary**: A Private folder does not isolate concurrent activity from other sessions logged into the same Midjourney account.

---

## Offline Safety Tests

Run the full safety test suite without any Midjourney account, browser, or macOS permissions:

```sh
uv run python -m unittest -v test_safety.py
```

---

## License

[MIT](./LICENSE)
