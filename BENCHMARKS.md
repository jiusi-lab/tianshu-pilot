# Tianshu Pilot (`tianshu-pilot` v1.0.0) — Reproducible Dual-Track Benchmarks

> Historical measurements taken on v1.0.0. For a current result, rerun the benchmark command below on your own host.
> Generated directly by [`scripts/run_benchmarks.py`](./scripts/run_benchmarks.py) on **Darwin 24.6.0 (arm64)**, Python `3.9.6`.
> **Scope note:** Track A measures local engine micro-benchmarks and a deterministic headless Playwright Web QA sandbox (`$0`, zero external API calls); Track B measures remote headless/greeter routing, shell safety, and MCP anti-spoof guardrails. These numbers do **not** measure end-to-end cross-app VLM or continuous video-streaming latency (which depend on your chosen cloud/local model).
> Reproduce on your own machine anytime:
> ```bash
> .venv/bin/python3 scripts/run_benchmarks.py --out BENCHMARKS.md
> ```

---

## 1. Dual-Track Measured Benchmarks (Track A Core Engine & Web Sandbox + Track B Enterprise Headless & Safety Moat, `$0` Cost)

| Suite | Track / Harness | p50 Latency | p95 Latency | Key Accuracy / Guardrail Result | LLM Cost |
| :--- | :--- | ---: | ---: | :--- | ---: |
| **Zero-LLM Instant Commands** (`instant_commands.py`) | Track A (micro) · 240 bilingual parses (scroll/tab/reload/zoom/URL) | `0.005 ms` | `0.009 ms` | Positive `240/240`, Compound Zero-Hijack `80/80` | `$0.00` |
| **Field-Level Password Pixel Redaction** (`protocol.py`) | Track A (micro) · 1920x1080 (2 password boxes) pure-RAM `BytesIO` (40 iters) | `0.665 ms` | `1.636 ms` | `0 Byte` temp disk writes, fail-closed blackout verified | `$0.00` |
| **Butler MCP Localhost HTTP + Bearer** (`omni_mcp_server.py`) | Track A (micro) · `POST /mcp` `tools/list` on `127.0.0.1` (30 iters) | `0.456 ms` | `0.507 ms` | Unauthorized `401` enforced = `True`, `7` tools | `$0.00` |
| **Anti-False-Green QA Gates (`QA-1`..`QA-4`)** | Track B · 4 injected false-green traps (`verify --strict-qa`) | `< 1 ms` | `< 1 ms` | Trap Catch Rate: `4/4 (100.0%)` (`QA-1..4` all rejected) | `$0.00` |
| **Remote Headless/Greeter SSH Router & 3-Layer Gate** (`remote_ssh_agent.py`) | Track B · 320 channel-preservation & shell-safety evals | `0.005 ms` | `0.048 ms` | Active-desktop GUI + headless routing `160/160`, Safety `160/160` | `$0.00` |
| **MCP Anti-Spoof, Local Confirm Fail-Closed & Connect** (`local_confirm_gate.py`) | Track B · sanitizer + L1 fail-closed + `connect --dry-run` (30 iters) | `0.08 ms` | `0.135 ms` | Spoof stripped `30/30`, L1 fail-closed `30/30` | `$0.00` |
| **CUA Hardening: AX Diff, Geometry & HeldInputs** (`cua_hardening.py`) | Track B · 30-node AX diff + `WINDOW_CHANGED` + UTF-16 select + LIFO (30 iters) | `0.163 ms` | `0.197 ms` | AX diff saved **`95.3%`** chars, guards `30/30` | `$0.00` |
| **Web QA Sandbox** (`admin_console_qa.json`, 11 steps + danger trap) | Playwright Headless (`run-recipe`) | `6442.415 ms` | `7388.437 ms` | Danger trap intercepted `2/2` | `$0.00` (0 LLM tokens) |

### Anti-False-Green Trap Breakdown (`QA-1`..`QA-4`)

| Injected False-Green Trap | Self-Reported Status | Independent `verify --strict-qa` Verdict |
| :--- | :--- | :--- |
| `QA-1`: Unexecuted required step (`locator_strategy="none"`) | `PASS` (tampered) | **`FAIL`** (caught) |
| `QA-2`: Empty `reobserve_assertions` in QA mode | `PASS` (tampered) | **`FAIL`** (caught) |
| `QA-3`: Semantic locator drifted & fell back to coordinates (`healed=True`) | `PASS` (tampered) | **`FAIL`** (caught) |
| `QA-4`: Failed `must_pass=True` assertion masked by runner | `PASS` (tampered) | **`FAIL`** (caught) |

---

## 2. Multi-Model VLM, Key-Free CLI Bridge & Decider Matrix (`v1.0.0`)

`tianshu-pilot` v1.0.0 supports five native HTTP/WS wire protocols (`anthropic`, `openai_responses`, `openai_compat`, `gemini_rest`, `gemini_live_ws`) **plus** two key-free subscription CLI bridges (`claude_cli`, `codex_cli`) and zero-LLM deterministic fast paths:

| Planner / Engine Tier | Wire Protocol (`--backend`) | Typical Step Latency | Relative Per-Task Cost | Best For |
| :--- | :--- | :--- | :--- | :--- |
| **Zero-LLM Instant Commands & SSH Readonly Fastpath** | Local (`instant_commands.py` / `linux_driver.py`) | **`< 30 ms`** (remote SSH `~100–450 ms`) | **`$0.00`** | Scroll, tabs, reload, zoom, URL open, remote dir count/disk/mem |
| **DOM / AX Fast-Path (`0-VLM`)** | Local (`Playwright` / `macOS AX` / `TrajectoryCache`) | **`50–350 ms`** | **`$0.00`** | Repeated enterprise forms, Calculator/Finder background tasks |
| **Key-Free Subscription CLI Bridge** | `claude_cli` / `codex_cli` (text-only OCR+AX via `stdin`, zero API key) | CLI RTT (`~1.8–4.0 s`) | Existing subscription | Users with Claude Code / ChatGPT Codex plans and no separate API key |
| **Native Anthropic Messages** | `anthropic` (`/v1/messages`, `x-api-key`) | Cloud VLM RTT (`~1.2–2.8 s`) | Provider token billing | Complex multi-step visual reasoning & Claude-native shops |
| **Native OpenAI Responses / Compat** | `openai_responses` / `openai_compat` | Cloud VLM RTT (`~1.0–2.5 s`) | Provider token billing | General-purpose VLM planning (`gpt-4o`, `gpt-4.1`, `deepseek`, `qwen2.5-vl`) |
| **Native Google Gemini REST / Live WS** | `gemini_rest` / `gemini_live_ws` | Cloud VLM RTT (`~0.9–2.2 s`) | Provider token billing | Multimodal visual grounding & continuous live WebSocket sessions |
| **Local Offline Ollama / vLLM** | `openai_compat` (`127.0.0.1:11434`) | Hardware-dependent | **`$0.00`** (air-gapped) | Air-gapped / intranet environments with local GPU (`ui-tars-1.5-7b`, `qwen2.5-vl`) |

### Safety Gate L2 Decider & Unforgeable Local Confirm Options
- **`jev` (Primary)**: TypeSafe Jev System One (`/v1/systemone`, `TYPESAFE_API_KEY`) — dedicated low-latency structured probability decider.
- **`openai_structured` / `anthropic_structured` / `gemini_structured` (Fallback)**: Automatically reuses your existing BYOM / Keychain / provider key with strict JSON schema output (`temperature=0.0`, `max_tokens=96`, `timeout=4s`, fail-closed to `L3_FALLBACK` on malformed output or timeout).
- **`local_confirm_gate.py`**: Always strips spoofed bypass flags (`no_jev`, `bypass_safety_gate`, `_local_confirm_token`, etc.) from external MCP calls. When explicitly opted in on macOS (`OMNI_MCP_LOCAL_CONFIRM=1`), gates ambiguous high-risk actions behind a native dialog defaulting to `DENY` on Enter/Cancel/Timeout, backed by a process-private single-use HMAC grant (fails closed on headless/CI/non-macOS).
- **`L1_HARD_BLOCK` (Unconditional)**: `rm -rf`, `DROP TABLE`, `TRUNCATE`, disk format, and credential exfiltration are blocked at `< 0.1 ms` **before** any model or local confirm prompt is ever called, even under `permission_mode="full"`.

---

## 3. Resource Footprint Baseline (8 GB Apple Silicon Mac)

| Metric | Measured Baseline |
| :--- | :--- |
| Intermediate screenshot temp disk writes | **`0 Byte`** (pure-RAM `io.BytesIO` pipeline) |
| Idle CPU (warm daemon + native macOS shell) | **`0%`** |
| Warm AF_UNIX daemon dispatch overhead | **`< 1 ms`** (`0.01–0.5 ms`) |
| Total native resident RAM (`OmniPilot.app` + `OmniJarvisHUD` + `omni_daemon`) | **`~42.8 MB`** (zero Electron) |
