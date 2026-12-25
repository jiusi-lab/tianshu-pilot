# 天枢 · TIANSHU (`tianshu-pilot` v1.1.0)

**用自然语言操作桌面应用，运行跨端界面测试，再用执行记录核对结果。**

[English](./README.md) | [实测基准 BENCHMARKS.md](./BENCHMARKS.md) | [30 秒试用上手](./QUICKSTART_TRIAL.md) | [SKILL.md (Agent 技能规范)](./SKILL.md) | [防假绿四门禁规约](./references/anti-false-green-qa-spec.md) | [跨平台驱动矩阵](./references/cross-os-driver-matrix.md)

[![CI](https://github.com/jiusi-lab/tianshu-pilot/actions/workflows/ci.yml/badge.svg)](https://github.com/jiusi-lab/tianshu-pilot/actions/workflows/ci.yml)
[![Release](https://img.shields.io/badge/Release-v1.1.0-0ea5e9.svg)](https://github.com/jiusi-lab/tianshu-pilot/releases/tag/v1.1.0)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-3776AB.svg)](./pyproject.toml)
[![Platforms](https://img.shields.io/badge/OS-macOS%20%7C%20Windows%20%7C%20Linux%20%7C%20HarmonyOS%20NEXT%20%7C%20Web-0f766e.svg)](#整体架构)

<p align="center">
  <img src="./docs/assets/social-preview.png" alt="天枢 v1.1.0 的主控制台和桌面磁堆，深空配色" width="920" />
</p>

[查看深色界面](./docs/assets/social-preview.png) · [查看浅色界面](./docs/assets/desktop-light.png) · [下载 v1.1.0](https://github.com/jiusi-lab/tianshu-pilot/releases/tag/v1.1.0)

## v1.1.0 桌面更新

- **磁堆**开启后，天枢会在启动时检查它是否出现在屏幕上。按 `⌥ Space` 打开对话，双击磁堆返回主控制台。控制台不再缩成第二个浮窗。
- **微信群聊**支持包含自我介绍的指令，例如 `打开微信给星河研发群里发送：明天见，并介绍一下你自己`。天枢先核对群名和人数，再填写草稿。需要逐字发送时，请用引号包住正文。
- **受控操作**会在主控制台显示草稿，等你确认后再发送。如果从磁堆发起，请到微信核对草稿并手动发送。**仅可查看**不会输入文字。**完全权限**会在核对通过后直接发送。
- **执行反馈**显示实际操作步数和暂停原因。遇到同名群、已有其他草稿或无法核实的窗口，天枢会暂停。若无法核实发送结果，请先检查聊天记录，以免重复发送。

## 项目简介

**天枢（`tianshu-pilot`）** 是一套面向真实研发与测试场景的开源桌面/Web UI 自动化引擎、零外部 SDK **MCP Server**（同时支持 `stdio` 与本地 `HTTP + Bearer`）与 **Agent Skill**：补齐纯浏览器脚本触达不到的**原生桌面 C/S 软件、系统弹窗、跨应用串联、Shadow DOM / iframe / 零 DOM `<canvas>` 编辑器**，并解决“**AI 干活时抢鼠标**”和“**下班锁屏后回归任务就中断**”两个日常痛点。

- **纯技能 / MCP 模式免装桌面 App**：30 秒直接接入 **Claude Code / Cursor / Codex / Antigravity / Qoder** 或任意自研 MCP/HTTP 平台。
- **可选 macOS 客户端**。编译 `OmniPilot.app` 后可使用主控制台和桌面磁堆。

<p align="center">
  <img src="./docs/assets/demo-workflow.gif" alt="天枢 tianshu-pilot 离线 HTML 战报 12 帧实景回放（examples/web_qa_sandbox/admin_console_qa.json）" width="920" />
</p>
<p align="center">
  <sub>直接录自本机实跑 <code>examples/web_qa_sandbox/admin_console_qa.json</code> 产出的离线 HTML 时间轴战报（12 帧连续实拍）：表单填写、切 Tab、移除筛选标签、检索，并在第 <code>9/11</code> 步触发 L2 安全门禁主动拦截红色「批量删除」陷阱，进入 <code>REVIEW</code> 态。</sub>
</p>

<details>
<summary><strong>📸 高清实景截图：单文件离线 HTML 时间轴战报（2x 浏览器直截）</strong></summary>

<p align="center">
  <img src="./docs/assets/qa-timeline-report.png" alt="单文件离线交互式 HTML 时间轴战报 2x 实景截图（含 Six-Clock 耗时拆解、QA-1..QA-4 门禁与精准目标靶标）" width="920" />
</p>
<p align="center">
  <sub>说明：图中 <code>QA-1</code>（存在未执行步骤）与 <code>QA-4</code>（五态终判：<code>REVIEW</code>）亮红属预期表现——安全门禁在第 <code>9/11</code> 步（<code>S09_OPEN_DANGER_MODAL</code>）主动阻断了高危批量删除弹窗，后续破坏性步骤未执行，且 <code>3/3</code> 必过安全断言全部命中。完整可复现 <code>$0</code> 基准数据请见 <a href="./BENCHMARKS.md">BENCHMARKS.md</a>（随时运行 <code>python3 scripts/run_benchmarks.py</code> 验证）。</sub>
</p>

</details>

---

## 功能对照

| 能力维度 | 天枢 `tianshu-pilot` (`v1.1.0`) | `OpenAI Skydive`（商业标杆） | `Freefall` (`v0.3.0`) | `Playwright` / `Stagehand` | `UI-TARS-desktop` |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **开源协议、成本与模型自由** | **MIT 开源免费；零 SDK 原生支持 `anthropic` / `openai_responses` / `gemini_rest` / `gemini_live_ws` / `openai_compat`（含离线 Ollama/vLLM）+ 免 Key 订阅桥接（`claude_cli` / `codex_cli`）+ 可插拔 L2 安全决策器** | 闭源绑定 ChatGPT 订阅（Pro `$100–$500/月` 或 Business Premium，按周计视音频额度），仅限 OpenAI 云端闭源模型，不可离线/自换模型 | MIT 开源；多模型原生 + Codex CLI + 多决策模型 | Apache/MIT 开源；多模型（JS/TS SDK） | Apache-2.0 开源；OpenAI 兼容 VLM |
| **交互延迟与 1ms 瞬时命令** | **中英文泛化 `< 1 ms` 零 LLM 瞬时命令（`p50 = 0.006 ms`，`$0`）+ AX/DOM 确定性快路径 + 120Hz 原生零 IPC 悬浮球（0 px 位移、点空白自动收起）** | **原生实时视频流 + 语音打断，连续视觉操作体验极快**（但持续推流消耗订阅额度） | `< 1 ms` 本地瞬时命令 | 确定性脚本极快；AI 步骤受 LLM 延迟约束 | 依赖 VLM 轮询（`0.8–2.0 s/步`） |
| **企业级 QA 闭环与防假绿门禁** | **四道 QA 硬门禁（`QA-1`~`QA-4`，陷阱拦截率 `100%`）+ 五态归因 + 独立零信任 `verify --strict-qa` + 离线 HTML 时间轴战报（含 `5xx`/Console 探针）** | 交互式操作助手，无 QA 防假绿门禁、无五态归因与可审计离线战报 | 偏向交互式副驾，无 QA 门禁与战报层 | 需手工写断言或 LLM 自评 | 探索式运行，仅基础日志 |
| **锁屏夜航与共享靶机运维** | **`caffeinate -i` 防休眠 + 锁屏自动切离屏无头 Chromium + `0600` `AuthSessionVault` + 解锁补跑队列 + 共享远端靶机池与 `GuiSeatMutex` 座位锁** | 仅前台桌面实时运行，不支持下班锁屏无人值守夜航与靶机池 | 无锁屏无人值守夜航与靶机池 | 需自行维护无头脚本 | 仅前台运行，锁屏即中断 |
| **跨平台与企业/信创穿透** | **macOS + Windows（含被测机零 Python 远程 SSH `Session 0->1` C# 穿透）+ Linux/信创（银河麒麟/统信 X11 & Wayland，无桌面/登录屏自动走 SSH 智能通道）+ 鸿蒙 NEXT + Web/CDP** | macOS / Windows（ChatGPT 官方客户端；不支持 Linux/信创/鸿蒙及远程无侵入穿透） | 原生桌面客户端（macOS/Win/Linux，提供 DMG/MSI/AppImage 安装包） | Web（部分框架含移动端） | macOS / Windows 前台 |
| **无感后台 MCP 与双通道接入** | **7 工具纯标准库 MCP（`stdio` + `--http 127.0.0.1:8765` 强制 Bearer + `/schema`），一键 `workbench.py connect`，JSON 编号 `som_id` + 只读教学 `guide_only`，`< 1 ms` 热引擎** | 内嵌于 ChatGPT 桌面客户端，无法作为标准 MCP Server 接入外部 Agent 或 CI | 独立桌面客户端形态 | 浏览器 Playwright MCP | Electron 桌面客户端 |
| **细粒度隐私保护与凭据库** | **敏感应用整窗黑屏 + 字段级密码框像素涂黑（`AXSecureTextField` / `input[type=password]`，异常 fail-closed）+ 按应用 Bundle-ID 持久化授权（`app-consent`）+ macOS 原生确认弹窗 + Login Keychain (`SecItem`) + 并发复制防覆盖无痕剪贴板** | 持续向 OpenAI 云端推流桌面实时画面与音频（内置敏感操作确认，不适用纯内网/涉密场景） | 字段级密码像素涂黑 + OS Keychain | 仅浏览器隔离 | 缺少细粒度密码涂黑 |

> 全部本机可复现延迟与防假绿实测数据见 **[BENCHMARKS.md](./BENCHMARKS.md)**（随时运行 `python3 scripts/run_benchmarks.py --out BENCHMARKS.md` 复现）。

---

## 整体架构

```mermaid
flowchart LR
    subgraph Entry["接入层"]
      A["主 AI Agent / CLI<br/>Claude · Cursor · Codex<br/>Antigravity · Qoder · CI"]
      B["MCP Server<br/>stdio + HTTP Bearer<br/>7 工具 / /schema"]
    end

    subgraph Brain["路由与安全门禁"]
      C{"1ms 零 LLM<br/>瞬时命令?"}
      D["直通驱动执行<br/>p50 0.006ms · $0"]
      E["AF_UNIX 热守护<br/>多协议原生 VLM<br/>Anthropic/OpenAI/Gemini/Ollama"]
      F["安全门禁<br/>L1 硬拦截 → L2 决策<br/>域名围栏 · GuiSeatMutex"]
    end

    subgraph Exec["跨端执行与闭环"]
      G{"已锁屏?"}
      H["在线静默执行<br/>密码框涂黑 · Keychain<br/>macOS/Win SSH/Linux/鸿蒙/Web"]
      I["锁屏夜航模式<br/>caffeinate · 无头 Web<br/>AuthVault · 解锁补跑 · 靶机池"]
      J["防假绿验收与战报<br/>QA-1..QA-4 零信任复算<br/>单文件离线 HTML 战报"]
    end

    A --> B --> C
    C -->|命中| D --> J
    C -->|复杂任务| E --> F --> G
    G -->|否| H --> J
    G -->|是| I --> J
```

---

## 30 秒快速上手（纯技能 / MCP 模式，免装 App）

### 1. 克隆并初始化最小环境

```bash
git clone https://github.com/jiusi-lab/tianshu-pilot.git
cd tianshu-pilot
bash scripts/setup_skill.sh

# 如需运行 --platform web 沙箱或复现 BENCHMARKS.md（全新环境按需安装 Playwright + Chromium）：
bash scripts/setup_skill.sh --with-web
# 等价手动命令：.venv/bin/pip install ".[web]" && .venv/bin/playwright install chromium
```

也可以直接从 [GitHub Releases (`v1.1.0`)](https://github.com/jiusi-lab/tianshu-pilot/releases/tag/v1.1.0) 下载便携包和对应的 SHA-256 校验文件，压缩包名为 `tianshu-pilot-v1.1.0-portable.zip`。

### 2. 一键开箱体检（`onboard-check`）

```bash
.venv/bin/python3 scripts/workbench.py onboard-check
```

### 3. 接入 AI 客户端（Skill / Stdio MCP / 本地 HTTP Bearer MCP）

```bash
# 方式 A：作为标准 Agent Skill 挂载（Claude Code / Codex / Cursor / Antigravity / Qoder）
ln -s "$(pwd)" ~/.agents/skills/omni-ui-pilot

# 方式 B：一键自动注册 MCP 客户端配置（写入前自动创建 .bak 备份）
.venv/bin/python3 scripts/workbench.py connect claude --dry-run
.venv/bin/python3 scripts/workbench.py connect all
# 支持：claude | cursor | codex | antigravity | qoder | all | status

# 或仅打印配置文本（stdio / HTTP+Bearer）：
.venv/bin/python3 scripts/omni_mcp_server.py --print-client-config claude
.venv/bin/python3 scripts/omni_mcp_server.py --print-client-config http
# 支持：claude | cursor | antigravity | codex | qoder | http

# 方式 C：启动本地 HTTP + 强制 Bearer 鉴权 MCP 服务（默认拒绝绑定 0.0.0.0，防公网/局域网裸奔）
OMNI_MCP_HTTP_TOKEN="$(openssl rand -hex 24)" \
  .venv/bin/python3 scripts/omni_mcp_server.py --http 127.0.0.1:8765
```

| MCP 工具名 | 用途说明 |
| :--- | :--- |
| `omni_doctor` | 环境体检、TCC 权限诊断、BYOM 连通性与 6 平台驱动自检 |
| `omni_observe` | 零抢鼠标后台抓帧（自动密码框像素涂黑）/ 增量 AX 控件树（`show_diff` + `[w,sel]`/`[ro]`）/ JSON `som_id` 编号 / DOM / OCR 观测 |
| `omni_act_batch` | 确定性批量动作执行（`click`、`paste_text`、`fill_form`、`select_text` UTF-16 原生后台直替、`read_text`、`assert_exists`、`upload_file`、`download_via_click`、`hotkey`，支持 `som_id` 与只读 `guide_only`） |
| `omni_dispatch_task` | 高层自然语言目标执行，支持 `< 1 ms` 瞬时命令、后台静默、无桌面 Linux 远端 SSH 通道（`channel=auto\|ssh\|gui`）、`target_alias`、`defer_if_locked` 与 `resume_paused` |
| `omni_steer_or_abort` | 任务执行中途纠偏或瞬时急停 |
| `omni_ask_tianshu` | 对话式看屏诊断、本地知识库检索（BYOKB）与原生工具箱调用 |
| `omni_night_shift` | 锁屏夜航总控（真实 `action` 枚举：`status`、`save_auth_vault`、`clear_auth_vault`、`keepalive_auth_vault`、`run_batch`、`replay_deferred`、`clear_deferred`、`list_targets`、`register_target`、`remove_target`） |

---

## 核心能力实战（v1.1.0）

### 1. 原生多协议模型 & 免 Jev Key 可插拔安全决策器

```bash
# 直连原生 Anthropic Messages API (`/v1/messages`，零外部 SDK)
ANTHROPIC_API_KEY="sk-ant-..." .venv/bin/python3 scripts/workbench.py \
  --platform web copilot --backend anthropic --model claude-sonnet-4-5 --stream-lines \
  --goal "打开后台列表并核对最近失败任务"

# 同样原生支持：--backend openai_responses | gemini_rest | gemini_live_ws | openai_compat | claude_cli | codex_cli | auto
# 当未配置 TYPESAFE_API_KEY 时，可自动复用现有模型 Key 走严格 JSON 安全裁决（fail-closed）：
#   export OMNI_SAFETY_DECIDER=anthropic_structured  # 或 openai_structured | gemini_structured | auto
# 可选开启 macOS 原生人工确认弹窗（L2 拦截时本地弹窗 fail-closed 确认）：
#   export OMNI_MCP_LOCAL_CONFIRM=1
# 按应用 Bundle-ID 管理持久化授权策略（list | allow | deny | revoke）：
#   .venv/bin/python3 scripts/workbench.py app-consent list
```

### 2. macOS Login Keychain 凭据库 (`SecItem`) 与密码框像素涂黑

```bash
# 查看当前 BYOM 凭据存储后端（macOS Login Keychain / 0600 文件兜底）
.venv/bin/python3 scripts/workbench.py key-vault status

# 将旧版 ~/.config/omni-ui-pilot/.api_key 一键迁入 macOS Login Keychain（成功后自动删除明文文件）
.venv/bin/python3 scripts/workbench.py key-vault migrate
```

抓帧管线在编码发帧前自动识别 `AXSecureTextField` 与网页 `input[type=password]`（含 Shadow DOM / 同源 iframe）并在纯内存中涂黑；若检测到密码框但无法获取坐标，强制触发 **fail-closed 整帧黑屏**，绝不外泄未涂黑像素。

### 3. 下班锁屏夜航 + 防假绿回归与离线战报

> 说明：CLI `workbench.py night-shift` 使用短横线子命令（`auth-save` / `run-batch` / `deferred-replay` / `target-list`）；MCP 工具 `omni_night_shift` 使用下划线 `action` 枚举（`save_auth_vault` / `run_batch` / `replay_deferred` / `list_targets`）。

```bash
# 锁屏前保存已登录态 -> 锁屏自动切离屏无头跑批 -> 次日解锁补跑原生桌面任务
.venv/bin/python3 scripts/workbench.py night-shift auth-save
.venv/bin/python3 scripts/workbench.py night-shift run-batch --batch-file examples/nightly_tasks.json
.venv/bin/python3 scripts/workbench.py night-shift deferred-replay

# 运行 Web QA 沙箱剧本（需先执行 bash scripts/setup_skill.sh --with-web）+ Gate QA-4 零信任复算 + 离线时间轴战报
.venv/bin/python3 scripts/workbench.py --platform web run-recipe \
  --recipe examples/web_qa_sandbox/admin_console_qa.json --out-dir /tmp/tianshu_qa
.venv/bin/python3 scripts/workbench.py verify --record /tmp/tianshu_qa/execution_record.json --strict-qa
.venv/bin/python3 scripts/workbench.py report --record /tmp/tianshu_qa/execution_record.json
```

### 4. 可选：编译原生 macOS 悬浮控制台 (`OmniPilot.app`)

```bash
bash scripts/setup_skill.sh --with-desktop-app
open /Applications/OmniPilot.app
```

---

## 本地自测、基准复现与零泄漏打包

```bash
# 运行单元、文档和回归测试。依赖本机窗口和权限的测试会报告跳过原因。
python3 -B -m unittest discover -s tests -p "test_*.py" -v

# 复现本机实测基准并刷新 BENCHMARKS.md
python3 -B scripts/run_benchmarks.py --out BENCHMARKS.md

# 导出经 DLP 严格扫描校验的便携包 + .sha256
python3 -B scripts/workbench.py portable-pack --output dist/tianshu-pilot-v1.1.0-portable.zip
```

## 开源协议

[MIT](./LICENSE) © 2026 Tianshu Pilot Contributors
