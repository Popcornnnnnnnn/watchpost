# Watchpost (`watchpost-agent`)

[![CI](https://github.com/Popcornnnnnnnn/watchpost/actions/workflows/ci.yml/badge.svg)](https://github.com/Popcornnnnnnnn/watchpost/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/Popcornnnnnnnn/watchpost)](https://github.com/Popcornnnnnnnn/watchpost/releases/latest)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue)](https://github.com/Popcornnnnnnnn/watchpost/blob/main/LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)](https://www.python.org/downloads/)
[![Website](https://img.shields.io/badge/website-watchpost.popcornnn.xyz-0f172a)](https://watchpost.popcornnn.xyz)

**English** · [简体中文](README.zh-CN.md)

**Website:** [watchpost.popcornnn.xyz](https://watchpost.popcornnn.xyz)

**Headless local background bridge for your coding agent (`Apache-2.0`).**
Watches selected chat channels, runs local triage + your coding agent (`Antigravity`, `Codex`, `Claude Code`, `Gemini CLI`, with automatic primary→backup failover), and delivers concise diagnoses and **1-tap-copy draft replies** strictly to your phone or DM—never auto-sending to external senders.

![Watchpost overview](site/assets/og-watchpost.png)

## Install with your AI agent

Skip manual bot setup, `.env` wiring, and daemon flags — send this to **Claude Code, Codex, Cursor, or any coding agent**:

```text
Install and set up https://github.com/Popcornnnnnnnn/watchpost on my machine. Follow its README: install watchpost-agent via uv or pipx, help me pair my notification channel (e.g. Telegram) and enroll my first chat channel, install the background service, and verify everything passes `watchpost doctor --live`.
```

## How It Works

```mermaid
flowchart LR
    A["Feishu · Slack · Discord · Telegram · DingTalk · WeCom · SDK Plugins"] --> B["Watchpost Daemon (Debouncer · Cross-Channel Memory · Quiet Hours · Whisper ASR)"]
    B --> C["Primary Agent (e.g. Claude Code / Codex / Gemini / Antigravity)\n↳ Read-Only Until 'go' · Safe Failover"]
    C --> D["Owner Entrance (Telegram · iMessage · Slack/Discord DM · WeCom · ntfy · Bark · Pushover)"]
    D -->|"#N / go / skip / /brief / /mute / /new / voice / image"| B
```

## Key Capabilities

- **Draft-First 4-Mode Triage & Strict `"go"` Approval Gate:** Distinguishes quick Q&A/advice/FYIs from real bugs, diagnoses safely (`assistant_only`, `diagnose_only`, `auto_fix`), and requires explicit approval (`go` / `approve` / `执行` / `批准`, or `skip` to dismiss) while holding a pending proposal before touching code.
- **Per-Channel CLI Sandbox Enforcement:** Enforces read-only/plan flags during diagnosis and only enables file-editing flags for verified `approved_go` turns or explicit `auto_fix` or `auto_merge` channels:

| Backend | Read-Only (`assistant_only` / `diagnose_only`) | Writable (`approved_go` / `auto_fix`) | Timeout Cleanup |
| --- | --- | --- | --- |
| `codex` | `--sandbox read-only` (start) / `-c sandbox_mode="read-only"` (resume) | `--sandbox workspace-write` / `-c sandbox_mode="workspace-write"` | `kill_process_tree` (`SIGKILL` process group) |
| `claude_code` | `--permission-mode plan` | `--permission-mode acceptEdits` | `kill_process_tree` (`SIGKILL` process group) |
| `gemini_cli` | `--approval-mode plan` | `--approval-mode auto_edit` | `kill_process_tree` (`SIGKILL` process group) |
| `antigravity` | Local `agentapi` turn + Stop Hook | `agentapi` turn + Stop Hook | `kill_process_tree` (`SIGKILL` process group) |

- **Quiet Hours + Morning Briefing:** Suppress notifications during configured overnight hours (for example `23:00–08:00`) while silently diagnosing incoming messages and flushing one clean morning briefing (`auto_brief_on_end`), plus `/brief`, `/mute 2h`, `/unmute`, and urgent keyword breakthrough.
- **Cross-Channel "Same Incident" Memory & Prompt Fencing:** Feeds recent incident digests from sibling channels sharing a workspace while wrapping untrusted external chat inputs, reply previews, and memory entries in randomized per-prompt `<untrusted_chat_data_{nonce}>` fences.
- **Hardened Control API & Isolated `webhook_port`:** Local control routes on `--api-port 8787` enforce a `0o600` Bearer token (`~/.local/share/watchpost/api.token`), loopback `Host` allowlist, and browser `Origin` blocking. Expose an optional separate `webhook_port` (e.g., `8788`) for public reverse tunnels so `/api/*` control routes stay local-only.
- **10 Native Integrations + Out-of-Process Plugin SDK:** Built-in support for **Feishu / Lark**, **Slack**, **Discord**, **Telegram** (outbound + shared-hub inbound), **DingTalk**, **WeCom (企业微信)**, **macOS iMessage**, **ntfy**, **Bark**, and **Pushover**, plus a clean-room WhatsApp stdio SDK template ([`examples/whatsapp_plugin_template.py`](https://github.com/Popcornnnnnnnn/watchpost/blob/main/examples/whatsapp_plugin_template.py)).
- **Background Service & Reliability Controls:** Single-instance `watchpost.lock`, token-scoped Telegram polling with `409`/`429` backoff, secret redaction across logs/HTTP errors, periodic media pruning, and `watchpost service install|status|uninstall` (`launchd` / `systemd --user`).

## Strict admission and isolated fixes

For Feishu groups or DMs, start with a channel like this in `config.json`. Replace the example IDs and workspace.

```json
{
  "id": "swap", "name": "Station", "adapter": "feishu",
  "external_chat_id": "oc_example", "chat_type": "group",
  "trigger_mode": "inferred_issue", "autonomy_mode": "observe",
  "topic_scope": "Battery swap station control faults and code changes",
  "allowed_senders": ["ou_engineer"], "qa_action": "ignore",
  "workspace_dir": "/path/to/station",
  "merge_policy": {"target_branch": "main", "max_changed_lines": 150,
                   "verify_cmd": ["./scripts/verify-offline"]}
}
```

Set `WATCHPOST_ASSESSOR_BASE_URL` (including `/v1`), `WATCHPOST_ASSESSOR_MODEL` and, if needed, `WATCHPOST_ASSESSOR_API_KEY` in the daemon process environment. Strict admission sends eligible text to this endpoint, even without a mention. An empty sender list allows all eligible senders. Media-only messages, uncertain results and classifier failures never start workers. Use `qa_action: "read_only"` for separate question drafts.

Both `observe` and `auto_merge` enforce strict admission. Inspect SQLite decisions with `watchpost observe list`, authenticated `GET /api/observe`, or the 12-hour summary in `/brief`. Observation skips coding agents and repo access. Keep `inferred_issue` when graduating to `diagnose_only` or `auto_fix`.

Git writes after `go` or during automatic fixes use `watchpost/<thread_id>` under the database directory's `worktrees/` folder. Keep that directory outside the repo. Unmerged work stays available for review. `auto_merge` defaults to `worker_privilege: "high"` and local merging. Other modes default to standard privilege and require `merge_policy.enabled: true` for automatic integration. Worktrees isolate files only. High privilege can access the host. Use trusted workers and a separate OS sandbox for untrusted code.

The host checks each new commit and the final diff. It rejects merge commits, binary changes, excessive cumulative lines and forbidden paths (default `.github`, `.env*`, `.gitmodules`). The daemon keeps observations for 30 days. For a standard worker that cannot write Git metadata, explicitly set `merge_policy.commit_standard_changes` to `true` to let the host commit non-ignored edits from a clean worktree before checking them.

Replace the sample `verify_cmd` with your offline test argv. It runs on a fresh candidate with a temporary home, restricted filesystem and no external network. macOS requires `sandbox-exec` and Linux requires usable `bubblewrap`. Sandbox failures block merging. A changed primary HEAD, target or checkout status during execution triggers an alert. This detects drift and cannot undo direct host writes.

Local merging requires a clean checkout of the target. Explicit `gh_pr_merge` fetches the remote base and publishes the worker branch using origin and GitHub CLI. It leaves local branches alone. GitHub pins only the PR head. Watchpost checks the resulting parents and tree **after** merging and alerts on a mismatch. Inspect the remote PR before retrying. A consumed `go` is never replayed automatically.

<details>
<summary><strong>Manual setup, CLI commands &amp; Plugin SDK reference (for agents or manual install)</strong></summary>

## Quickstart (5-Minute Onboarding)

Requires Python `3.11+`:

```bash
# Recommended: install CLI globally from GitHub via uv or pipx
uv tool install git+https://github.com/Popcornnnnnnnn/watchpost.git
# or: pipx install git+https://github.com/Popcornnnnnnnn/watchpost.git

# Or install from source
git clone https://github.com/Popcornnnnnnnn/watchpost.git && cd watchpost
uv sync --all-extras

# Or run the multi-arch GHCR container (amd64 / arm64; mount config/data + agent CLI)
docker run --rm ghcr.io/popcornnnnnnnn/watchpost:latest demo
```

### 1. Guided Setup & `.env` Credentials
```bash
# Writes 0600 ~/.config/watchpost/config.json (with optional 0600 ~/.config/watchpost/.env)
watchpost setup

# Pair Telegram bot with nonce-verified private /start link (uploads avatar + / commands)
watchpost telegram-setup --token "$TELEGRAM_BOT_TOKEN" --test-message
# Or inspect recent chat IDs manually:
watchpost telegram-whoami
```

### 2. Enroll Channels & Verify
```bash
watchpost channels list-remote --adapter feishu
watchpost channels add --adapter feishu --chat-id "oc_..." --name "Support" \
  --chat-type group --trigger mention_owner --autonomy diagnose_only --workspace ~/repo
watchpost channels list
watchpost channels remove --id <channel_id>

watchpost doctor --live
watchpost run --once --seed
```

### 3. Run Continuously or Install Background Service
```bash
# Foreground daemon
watchpost run --api-port 8787

# Or install launchd (macOS) / systemd --user (Linux) auto-start unit
watchpost service install --print-only   # preview plist/service unit
watchpost service install
watchpost service status
watchpost service uninstall
```

*(Note on WeCom: `/api/webhooks/wecom` verifies SHA1 `msg_signature` and expects plaintext XML or JSON payloads, or traffic forwarded behind an upstream AES decryption proxy.)*

### Guided Agent Skill
```bash
watchpost install-skill --target claude   # or codex | antigravity
```

### Control API Authentication
Local `/api/*` endpoints on `api_port` require the auto-generated `0o600` token next to your SQLite DB (`~/.local/share/watchpost/api.token`):
```bash
TOKEN="$(cat ~/.local/share/watchpost/api.token)"
curl -s -X POST -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8787/api/reload
```

### Plugin SDK Quickstart (`ChannelPlugin` & `NotifierPlugin`)
```bash
watchpost plugins scaffold --kind channel --name my_bridge --dest ./plugins/my_bridge
watchpost plugins check --kind channel --test-fetch --cmd python3 ./plugins/my_bridge/plugin.py

# Reference templates (Channel, Notifier, and WhatsApp bridge):
watchpost plugins check --kind channel --test-fetch --cmd python3 examples/channel_plugin_template.py
watchpost plugins check --kind channel --test-fetch --cmd python3 examples/whatsapp_plugin_template.py
watchpost plugins check --kind notifier --cmd python3 examples/notifier_plugin_template.py
```

### Antigravity Stop Hook Integration
```bash
uv run --project /path/to/watchpost watchpost hook-stop
```

### Interactive Sandbox, API & Tests
```bash
watchpost sandbox-ui --backend mock       # 2-column browser simulator (IME-safe + debounce)
watchpost sandbox-ui --backend codex --cwd /path/to/repo --autonomy diagnose_only
watchpost sandbox --backend mock          # terminal REPL alternative
watchpost demo                            # scripted offline simulation
watchpost serve --host 127.0.0.1 --port 8787 --db ./data/watchpost.db
uv run pytest -q
```

> Use `sandbox-ui` (`http://127.0.0.1:8799`) to chat on the left as an outside colleague and reply/approve `"go"` on the right as your phone.

</details>

## Architecture, License & Roadmap

- **License boundary:** Core is `Apache-2.0` (official APIs and OS/CLI protocols only). Copyleft desktop bridges such as `wechat-mcp` (`GPL-3.0`) stay separate out-of-process external plugin scripts invoked over JSON stdin/stdout—never imported into Watchpost.
- **Full docs:** [Architecture](https://github.com/Popcornnnnnnnn/watchpost/blob/main/docs/ARCHITECTURE.md) · [Plugin SDK](https://github.com/Popcornnnnnnnn/watchpost/blob/main/docs/PLUGIN_SDK.md) · [Platform Roadmap](https://github.com/Popcornnnnnnnn/watchpost/blob/main/docs/PLATFORM_ROADMAP.md) · [Security Policy](https://github.com/Popcornnnnnnnn/watchpost/blob/main/SECURITY.md) · [Changelog](https://github.com/Popcornnnnnnnn/watchpost/blob/main/CHANGELOG.md) · [License](https://github.com/Popcornnnnnnnn/watchpost/blob/main/LICENSE)
