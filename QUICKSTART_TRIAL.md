# 天枢 TIANSHU (`tianshu-pilot`) 30 秒试用上手指南（v1.1.0）

跨端实时视觉副驾、双通道管家 MCP Server（`stdio` + 本地 `HTTP Bearer`）、锁屏夜航与防假绿 UI 自动化引擎：
- **免装桌面 App 即可开跑**：直接作为 **Agent Skill** 或 **7 工具 MCP Server** 接入 Claude Code / Cursor / Codex / Antigravity / Qoder / 自研 MCP/HTTP 平台；
- **后台静默不抢鼠标 + 1ms 瞬时命令**：高频滚动/切标签/刷新/缩放/直达域名跳过 VLM（`p50 = 0.006 ms`，`$0` 成本）；复杂任务走后台静默操控；
- **密码框像素涂黑 + Login Keychain**：发帧前自动在内存中涂黑密码框（检测异常 fail-closed），BYOM Key 存入 macOS Login Keychain；
- **下班锁屏夜航**：锁屏前一键保存已登录态，夜间自动 `caffeinate` 防休眠 + 离屏无头跑批并产出晨报；
- **原生多模型与多决策器**：零外部 SDK 原生支持 `Anthropic Messages`、`OpenAI Responses`、`Gemini REST/Live WS`、`OpenAI-compat`（含本地 Ollama）；缺少 Jev Key 时可自动复用现有模型 Key 做安全门禁结构化裁决。

---

## 方式一：纯技能 / MCP 模式（推荐，30 秒搞定，免装 App）

### 1. 获取代码并初始化 `.venv`

```bash
git clone https://github.com/jiusi-lab/tianshu-pilot.git
cd tianshu-pilot
bash scripts/setup_skill.sh

# 如需运行 --platform web 沙箱或复现 BENCHMARKS.md，一并安装 Playwright 与 Chromium：
bash scripts/setup_skill.sh --with-web
# 等价手动命令：.venv/bin/pip install ".[web]" && .venv/bin/playwright install chromium
```

> 也可直接从 [Releases v1.1.0](https://github.com/jiusi-lab/tianshu-pilot/releases/tag/v1.1.0) 下载 `tianshu-pilot-v1.1.0-portable.zip` 解压后执行 `bash scripts/setup_skill.sh`。

### 2. 一键开箱自检

```bash
.venv/bin/python3 scripts/workbench.py onboard-check
```

### 3. 接入你的 AI 客户端或自研平台

- **作为 Skill 挂载**：
  ```bash
  ln -s "$(pwd)" ~/.agents/skills/omni-ui-pilot        # Claude Code / Codex / 通用
  # ln -s "$(pwd)" ~/.cursor/skills/omni-ui-pilot      # Cursor
  # ln -s "$(pwd)" ~/.gemini/config/skills/omni-ui-pilot # Antigravity / Gemini CLI
  # ln -s "$(pwd)" ~/.qoder/skills/omni-ui-pilot       # Qoder
  ```
- **作为 Stdio MCP Server 一键自动接入**（写入前自动 `.bak` 备份，或仅打印配置）：
  ```bash
  .venv/bin/python3 scripts/workbench.py connect claude --dry-run
  .venv/bin/python3 scripts/workbench.py connect all
  # 或仅打印配置：.venv/bin/python3 scripts/omni_mcp_server.py --print-client-config claude
  # 可选值：claude | cursor | antigravity | codex | qoder | http
  ```
- **作为本地 HTTP + Bearer 鉴权 MCP 服务启动**（适合自研平台 / 非 stdio 宿主）：
  ```bash
  OMNI_MCP_HTTP_TOKEN="$(openssl rand -hex 24)" \
    .venv/bin/python3 scripts/omni_mcp_server.py --http 127.0.0.1:8765
  # 提供 GET /health、GET /schema（Bearer 鉴权）与 POST /mcp（Bearer 鉴权 JSON-RPC 2.0）
  ```

### 4. macOS 权限开启（仅操控本机原生桌面软件时需要）

打开 **「系统设置 → 隐私与安全性」**，给宿主软件（Cursor / Claude / Antigravity / Qoder / 终端）勾选 **辅助功能** 与 **屏幕录制**。纯跑 Web 无头自动化（`--platform web` / 锁屏夜航）**无需任何 macOS 录屏或辅助功能权限**。

---

## 方式二（可选）安装 macOS 主控制台和桌面磁堆

先退出正在运行的天枢，再运行以下命令。

```bash
bash scripts/setup_skill.sh --with-desktop-app
open /Applications/OmniPilot.app
```

安装脚本会给控制台和磁堆准备共用的 Python 环境，位置在 `~/.local/share/omni-ui-pilot/venv`。命令行仍使用项目内的 `.venv`。如果以前手动指定过 Python，天枢会保留可执行的路径。若体检报告缺少依赖，请在模型设置里将 Python 路径改为上述共用环境下的 `bin/python3`。

开启磁堆后，按 `⌥ Space` 可以输入指令，双击磁堆可以回到主控制台。第一次试用群聊时，建议选择「受控操作」。核对草稿后再确认发送。需要等待、定时或预览的请求会暂停，请勿把暂停当作已经预约。

---

## 6 条最值得马上试的命令

```bash
# 1. 开箱体检（6 平台驱动契约 + 权限诊断）
.venv/bin/python3 scripts/workbench.py onboard-check

# 2. 一键复现本机实测基准（瞬时命令 / 密码像素涂黑 / HTTP MCP / 防假绿 4 门禁 / Web QA 沙箱）
.venv/bin/python3 scripts/run_benchmarks.py --out BENCHMARKS.md

# 3. 检查 / 迁移 BYOM 密钥至 macOS Login Keychain
.venv/bin/python3 scripts/workbench.py key-vault status
.venv/bin/python3 scripts/workbench.py key-vault migrate

# 4. 运行 Web QA 沙箱剧本（需先执行 bash scripts/setup_skill.sh --with-web）+ Gate QA-4 复算 + 离线时间轴战报
.venv/bin/python3 scripts/workbench.py --platform web run-recipe \
  --recipe examples/web_qa_sandbox/admin_console_qa.json --out-dir /tmp/tianshu_demo
.venv/bin/python3 scripts/workbench.py verify --record /tmp/tianshu_demo/execution_record.json --strict-qa
.venv/bin/python3 scripts/workbench.py report --record /tmp/tianshu_demo/execution_record.json

# 5. 原生 Anthropic Messages 驱动（无需安装 anthropic SDK，自动读取 ANTHROPIC_API_KEY，不串用 GEMINI_API_KEY）
ANTHROPIC_API_KEY="sk-ant-..." .venv/bin/python3 scripts/workbench.py \
  --platform web copilot --backend anthropic --model claude-sonnet-4-5 --stream-lines --goal "向下滚一点"

# 6. 锁屏夜航：保存登录态 -> 跑批样板 -> 查看状态 -> 解锁后补跑挂起任务
.venv/bin/python3 scripts/workbench.py night-shift auth-save
.venv/bin/python3 scripts/workbench.py night-shift run-batch --batch-file examples/nightly_tasks.json
.venv/bin/python3 scripts/workbench.py night-shift status
.venv/bin/python3 scripts/workbench.py night-shift deferred-replay
```

---

## 常见问题

1. **只装 Skill/MCP 需要配大模型 API Key 吗？**
   - 当你在 Claude Code / Cursor / Antigravity / Qoder 里把天枢当工具调用时，**宿主 AI 自己就是大脑**，执行 `omni_observe` / `omni_act_batch` / `run-recipe` / `night-shift` / 瞬时命令 **无需填写任何 API Key**。
2. **没有 TypeSafe Jev Key 会有功能折损吗？**
   - `v1.1.0` 内置可插拔 L2 安全决策器：未配置 `TYPESAFE_API_KEY` 时可设置 `OMNI_SAFETY_DECIDER=openai_structured|anthropic_structured|gemini_structured`（或 `auto` 自动复用已有 BYOM Key）执行严格 JSON 安全裁决，异常自动 fail-closed 回退 L3。
3. **没有 Tabbit 浏览器能用吗？**
   - 完全可以！未安装 `tabbit-cli` 时自动无缝切换至标准 Playwright / Chrome / Edge / CDP 驱动。
4. **遇到问题去哪里反馈？**
   - 直接在 [GitHub Issues](https://github.com/jiusi-lab/tianshu-pilot/issues) 反馈，附上 `onboard-check` 输出即可快速定位。
