# 天枢 · TIANSHU (`tianshu-pilot` v1.1.0)

**Control desktop apps with natural language, run cross-platform UI tests and check the results in a replay report.**

[简体中文](./README.zh-CN.md) | [Benchmarks](./BENCHMARKS.md) | [30s Trial Quickstart (中文)](./QUICKSTART_TRIAL.md) | [SKILL.md (Agent Skill Spec)](./SKILL.md) | [Anti-False-Green QA Spec](./references/anti-false-green-qa-spec.md) | [Cross-OS Driver Matrix](./references/cross-os-driver-matrix.md)

[![CI](https://github.com/jiusi-lab/tianshu-pilot/actions/workflows/ci.yml/badge.svg)](https://github.com/jiusi-lab/tianshu-pilot/actions/workflows/ci.yml)
[![Release](https://img.shields.io/badge/Release-v1.1.0-0ea5e9.svg)](https://github.com/jiusi-lab/tianshu-pilot/releases/tag/v1.1.0)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-3776AB.svg)](./pyproject.toml)
[![Platforms](https://img.shields.io/badge/OS-macOS%20%7C%20Windows%20%7C%20Linux%20%7C%20HarmonyOS%20NEXT%20%7C%20Web-0f766e.svg)](#architecture)

<p align="center">
  <img src="./docs/assets/social-preview.png" alt="Tianshu v1.1.0 desktop console and orb in dark mode" width="920" />
</p>

[Dark preview](./docs/assets/social-preview.png) · [Light preview](./docs/assets/desktop-light.png) · [Download v1.1.0](https://github.com/jiusi-lab/tianshu-pilot/releases/tag/v1.1.0)

## Desktop changes in v1.1.0

- **Orb visibility** is checked at startup when enabled. Press `⌥ Space` to enter a command or double-click the orb to return to the console. The redundant miniature console has been removed.
- **WeChat groups** support explicit Chinese commands such as `打开微信给星河研发群里发送：明天见，并介绍一下你自己`. Tianshu verifies the group title and member count before drafting. Quote the message to keep the wording literal.
- **Standard mode** asks for confirmation in the console. For requests made from the orb, check the draft and send it manually in WeChat. Read-only mode prevents typing. Full mode sends after verification.
- **Execution feedback** shows how many actions ran and why a task paused. Ambiguous groups, unrelated drafts and uncertain results pause for review. Check the chat history before retrying an unverified send.

## Overview

**Tianshu (`tianshu-pilot`)** is an open-source GUI automation engine, zero-dependency **MCP Server** (`stdio` + localhost `HTTP + Bearer`), and **Agent Skill** built for real engineering & QA workflows where pure browser DOM scripts stop short: **native desktop C/S apps, OS dialogs, cross-app flows, complex Shadow DOM / iframe / zero-DOM `<canvas>` editors, and unattended overnight locked-screen regression suites**.

Use it **purely as a CLI / Agent Skill / MCP Server** (no desktop app required) inside **Claude Code, Cursor, Codex, Antigravity, Qoder, or custom MCP/HTTP platforms**, or build the optional native macOS console and orb.

<p align="center">
  <img src="./docs/assets/demo-workflow.gif" alt="Direct 12-frame capture of tianshu-pilot offline HTML timeline report playing back examples/web_qa_sandbox/admin_console_qa.json" width="920" />
</p>
<p align="center">
  <sub>Direct 12-frame capture from the generated offline HTML replay report (<code>examples/web_qa_sandbox/admin_console_qa.json</code>): deterministic form fill, tab switch, filter-chip removal, search, and intentional L2 safety-gate pause at step <code>9/11</code> (<code>REVIEW</code>) before the destructive batch-delete trap.</sub>
</p>

<details>
<summary><strong>📸 High-DPI Screenshot: Offline Interactive HTML Timeline Report (2x Capture)</strong></summary>

<p align="center">
  <img src="./docs/assets/qa-timeline-report.png" alt="Direct 2x browser screenshot of generated offline HTML timeline report showing Six-Clock breakdown, QA-1..QA-4 gates, and precision target reticle" width="920" />
</p>
<p align="center">
  <sub>Note: <code>QA-1</code> ("unexecuted step") and <code>QA-4</code> ("verdict: <code>REVIEW</code>") show red indicators by design — the L2 safety gate intentionally halted execution at step <code>9/11</code> (<code>S09_OPEN_DANGER_MODAL</code>) before the destructive batch-delete action could run, while <code>3/3</code> must-pass safety assertions passed. For full verbatim <code>$0</code> benchmark tables, see <a href="./BENCHMARKS.md">BENCHMARKS.md</a> or run <code>python3 scripts/run_benchmarks.py</code>.</sub>
</p>

</details>

---

## Feature comparison

| Capability | `tianshu-pilot` (`v1.1.0`) | `OpenAI Skydive` (Commercial) | `Freefall` (`v0.3.0`) | `Playwright` / `Stagehand` | `UI-TARS-desktop` |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **License, Cost & Model Freedom** | **MIT Open Source; zero-SDK native `anthropic` / `openai_responses` / `gemini_rest` / `gemini_live_ws` / `openai_compat` (incl. air-gapped Ollama/vLLM) + key-free `claude_cli` / `codex_cli` subscription bridges + pluggable L2 Safety Decider** | Closed-source, requires ChatGPT Pro (`$100–$500/mo`) or Business Premium (weekly streaming quota), proprietary OpenAI cloud model only — no BYOM or offline mode | MIT Open Source; multi-provider native + Codex CLI + decision models | Apache/MIT; multi-LLM (JS/TS SDK) | Apache-2.0; OpenAI-compatible VLM |
| **Latency & `<1 ms` Instant Commands** | **Bilingual `< 0.01 ms` zero-LLM parse (`p50 0.006 ms`, `$0`) + deterministic AX/DOM fast-paths + native 120Hz zero-IPC floating orb (0px shift, click-outside auto-dismiss)** | **Real-time continuous desktop video & voice-interrupt streaming (very fast live feel, burns weekly streaming quota)** | `< 1 ms` instant local commands | Deterministic code fast; AI steps bound by LLM RTT | VLM polling (`0.8–2.0 s/step`) |
| **Enterprise QA & Anti-False-Green Gates** | **4 hard gates (`QA-1`..`QA-4`), 5-state attribution, independent `verify --strict-qa` (100% trap catch), offline HTML timeline report (`5xx`/Console probe)** | Interactive desktop assistant (no QA hard gates, 5-state attribution, or auditable offline report) | Interactive assistant (no QA gate / report layer) | Script assertions / LLM self-eval | Exploratory / basic log |
| **Locked-Screen Night-Shift & Target Pool** | **`caffeinate -i` lease + auto-reroute Web to headless Chromium + `0600` `AuthSessionVault` + unlock replay queue + shared remote target pool (`GuiSeatMutex`)** | Foreground live session only (no locked-screen overnight batch or target pool) | No locked-screen batch / target pool | Manual headless scripts | Foreground only |
| **Cross-OS & Intranet Penetration** | **macOS + Windows (local & agentless SSH `Session 0->1` C#) + Linux (X11/Wayland, Kylin/UOS, plus headless/greeter SSH smart channel) + HarmonyOS NEXT (`hdc`/`uitest`) + Web/CDP** | macOS / Windows via ChatGPT desktop app (no Linux/HarmonyOS or agentless remote penetration) | Native macOS / Windows / Linux desktop app (DMG/MSI/AppImage) | Web (+ mobile in some stacks) | macOS / Windows foreground |
| **Zero-Hijack Butler MCP & HTTP Bridge** | **7-tool zero-SDK MCP (`stdio` + `--http 127.0.0.1:8765` Bearer + `/schema`), 1-command `workbench.py connect <client>`, JSON Set-of-Mark (`som_id`) & readonly `guide_only`, `< 1 ms` warm daemon** | Embedded inside ChatGPT app; cannot run as a standard MCP Server for external agents or CI | Standalone desktop app | Playwright MCP (browser only) | Electron desktop GUI |
| **Privacy & Credential Hygiene** | **Sensitive-window blackout + field-level password pixel redaction (`AXSecureTextField` / `input[type=password]`, fail-closed) + per-app Bundle-ID consent (`app-consent`) + macOS native confirm gate + Login Keychain (`SecItem`) + concurrent-copy-safe `TransientType` clipboard** | Streams live desktop video & raw audio to OpenAI cloud (includes sensitive-action prompts; unsuitable for air-gapped intranets) | Pixel-level password redaction + OS Keychain | Browser isolation only | Minimal screen masking |

> Full reproducible local latency & trap-catch numbers are published in **[BENCHMARKS.md](./BENCHMARKS.md)** (`python3 scripts/run_benchmarks.py`).

---

## Architecture

```mermaid
flowchart LR
    subgraph Entry["Entry & Bridge"]
      A["Host Agent / CLI<br/>Claude · Cursor · Codex<br/>Antigravity · Qoder · CI"]
      B["Butler MCP Server<br/>stdio + HTTP Bearer<br/>7 Tools · /schema"]
    end

    subgraph Brain["Router & Safety Gate"]
      C{"<1ms Zero-LLM<br/>Instant Cmd?"}
      D["Direct Driver<br/>p50 0.006ms · $0"]
      E["Warm AF_UNIX Daemon<br/>Native VLM Adapters<br/>Anthropic/OpenAI/Gemini/Ollama"]
      F["Safety Gate<br/>L1 Hard Block → L2<br/>Domain Fence · SeatLock"]
    end

    subgraph Exec["Execution & Verification"]
      G{"Screen<br/>Locked?"}
      H["Live Silent Drivers<br/>Password Mask · Keychain<br/>macOS/Win SSH/Linux/HM/Web"]
      I["Night-Shift Mode<br/>caffeinate · Headless Web<br/>AuthVault · Defer · Pool"]
      J["Zero-Trust QA Report<br/>QA-1..QA-4 Gates<br/>Offline HTML Timeline"]
    end

    A --> B --> C
    C -->|Yes| D --> J
    C -->|Multi-step| E --> F --> G
    G -->|No| H --> J
    G -->|Yes| I --> J
```

---

## 30-Second Quick Start (Pure Skill & MCP Mode — No App Required)

### 1. Clone & Bootstrap Virtual Environment

```bash
git clone https://github.com/jiusi-lab/tianshu-pilot.git
cd tianshu-pilot
bash scripts/setup_skill.sh

# Optional: install Playwright + Chromium for `--platform web` sandboxes & full BENCHMARKS.md
bash scripts/setup_skill.sh --with-web
# Equivalent: .venv/bin/pip install ".[web]" && .venv/bin/playwright install chromium
```

Or download the portable archive and SHA-256 checksum from [Releases (`v1.1.0`)](https://github.com/jiusi-lab/tianshu-pilot/releases/tag/v1.1.0).

### 2. Run One-Command Readiness Check (`onboard-check`)

```bash
.venv/bin/python3 scripts/workbench.py onboard-check
```

### 3. Connect to Your AI Agent (Skill, Stdio MCP, or Localhost HTTP Bearer MCP)

```bash
# Mount as an Agent Skill (Claude Code / Codex / Cursor / Antigravity / Qoder):
ln -s "$(pwd)" ~/.agents/skills/omni-ui-pilot

# One-command automatic MCP client registration (writes atomic backup `.bak` before modifying):
.venv/bin/python3 scripts/workbench.py connect claude --dry-run
.venv/bin/python3 scripts/workbench.py connect all
# Supported: claude | cursor | codex | antigravity | qoder | all | status

# Or print ready-to-paste MCP client config (stdio or HTTP+Bearer):
.venv/bin/python3 scripts/omni_mcp_server.py --print-client-config claude
.venv/bin/python3 scripts/omni_mcp_server.py --print-client-config http
# Supported: claude | cursor | antigravity | codex | qoder | http

# Optional: launch localhost HTTP MCP server with mandatory Bearer auth (refuses 0.0.0.0 by default):
OMNI_MCP_HTTP_TOKEN="$(openssl rand -hex 24)" \
  .venv/bin/python3 scripts/omni_mcp_server.py --http 127.0.0.1:8765
```

| MCP Tool | Purpose |
| :--- | :--- |
| `omni_doctor` | Environment, TCC permissions, BYOM connectivity, and 6-platform driver health check |
| `omni_observe` | Zero-cursor-hijack background window frame (password-redacted) / AX tree (`show_diff` incremental diff + `[w,sel]`/`[ro]` flags) / JSON `som_id` badges / DOM / OCR |
| `omni_act_batch` | Deterministic batch action execution (`click`, `paste_text`, `fill_form`, `select_text` UTF-16 `AXSelectedText`, `read_text`, `assert_exists`, `upload_file`, `download_via_click`, `hotkey`, plus `som_id` & readonly `guide_only`) |
| `omni_dispatch_task` | High-level goal execution with `<1 ms` instant commands, background mode, headless Linux SSH `channel` (`auto`/`ssh`/`gui`), `target_alias`, `defer_if_locked`, and `resume_paused` |
| `omni_steer_or_abort` | Live mid-flight steering or immediate emergency abort |
| `omni_ask_tianshu` | Conversational screen diagnosis, BYOKB knowledge lookup, and 13 native local tools |
| `omni_night_shift` | Locked-screen night-shift control (exact `action` enum: `status`, `save_auth_vault`, `clear_auth_vault`, `keepalive_auth_vault`, `run_batch`, `replay_deferred`, `clear_deferred`, `list_targets`, `register_target`, `remove_target`) |

---

## Key Workflows (`v1.1.0`)

### 1. Native Multi-Model VLM & Pluggable L2 Safety Decider

```bash
# Native Anthropic Messages API (`/v1/messages`, x-api-key, zero external SDK)
ANTHROPIC_API_KEY="sk-ant-..." .venv/bin/python3 scripts/workbench.py \
  --platform web copilot --backend anthropic --model claude-sonnet-4-5 --stream-lines \
  --goal "Open the dashboard and inspect failed jobs"

# Also supports: --backend openai_responses | gemini_rest | gemini_live_ws | openai_compat | claude_cli | codex_cli | auto
# Pluggable L2 safety decider when TYPESAFE_API_KEY is not set:
#   export OMNI_SAFETY_DECIDER=anthropic_structured  # or openai_structured | gemini_structured | auto
# Optional macOS native human confirmation dialog for L2-blocked MCP actions (fail-closed):
#   export OMNI_MCP_LOCAL_CONFIRM=1
# Per-app Bundle-ID consent store (list | allow | deny | revoke):
#   .venv/bin/python3 scripts/workbench.py app-consent list
```

### 2. macOS Login Keychain BYOM Vault (`SecItem`)

```bash
# Check active credential backend (macOS Login Keychain vs 0600 fallback file)
.venv/bin/python3 scripts/workbench.py key-vault status

# Store or migrate legacy ~/.config/omni-ui-pilot/.api_key into macOS Login Keychain (auto-removes plaintext file)
.venv/bin/python3 scripts/workbench.py key-vault migrate
```

### 3. Locked-Screen Night-Shift & Anti-False-Green QA Replay

> Note: CLI `workbench.py night-shift` uses hyphenated subcommands (`auth-save`, `run-batch`, `deferred-replay`, `target-list`), whereas the MCP tool `omni_night_shift` uses underscored `action` enums (`save_auth_vault`, `run_batch`, `replay_deferred`, `list_targets`).

```bash
# Save active browser session into 0600 AuthSessionVault before locking screen
.venv/bin/python3 scripts/workbench.py night-shift auth-save

# Overnight fault-isolated batch (auto-holds caffeinate -i, reroutes Web to headless Chromium, defers native GUI)
.venv/bin/python3 scripts/workbench.py night-shift run-batch --batch-file examples/nightly_tasks.json

# Run deterministic Web QA recipe (requires `setup_skill.sh --with-web`) + Gate QA-4 verify + offline HTML timeline report
.venv/bin/python3 scripts/workbench.py --platform web run-recipe \
  --recipe examples/web_qa_sandbox/admin_console_qa.json --out-dir /tmp/tianshu_qa
.venv/bin/python3 scripts/workbench.py verify --record /tmp/tianshu_qa/execution_record.json --strict-qa
.venv/bin/python3 scripts/workbench.py report --record /tmp/tianshu_qa/execution_record.json
```

### 4. Optional Native macOS Desktop Console & 3D Orb (`OmniPilot.app`)

```bash
bash scripts/setup_skill.sh --with-desktop-app
open /Applications/OmniPilot.app
```

---

## Development, Benchmarks & Verification

```bash
# Run the full suite. Tests that require desktop access report skips on headless hosts.
python3 -B -m unittest discover -s tests -p "test_*.py" -v

# Reproduce local benchmarks & regenerate BENCHMARKS.md
python3 -B scripts/run_benchmarks.py --out BENCHMARKS.md

# Build verified zero-leak portable zip + .sha256
python3 -B scripts/workbench.py portable-pack --output dist/tianshu-pilot-v1.1.0-portable.zip
```

## License

[MIT](./LICENSE) © 2026 Tianshu Pilot Contributors
