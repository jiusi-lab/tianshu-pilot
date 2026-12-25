---
name: tianshu-pilot
description: 跨端实时视觉副驾、零外部 SDK 双通道 MCP Server（Stdio + 本地 HTTP Bearer）、锁屏夜航无人值守与防假绿原生/画布 UI 自动化引擎 (`tianshu-pilot` v1.1.0)。统一覆盖 macOS、Windows（免装 Python 远程 SSH Session 0->1 穿透）、Linux/信创（X11 & Wayland 显式区分）、HarmonyOS NEXT 与 Web/CDP；内置内存级密码框涂黑（fail-closed）、<1ms 零 LLM 瞬时命令、L1->L2->L3 高危拦截与四道防假绿硬门禁（QA-1~QA-4）。当用户需要操控原生桌面/跨应用串联、处理浏览器沙箱外弹窗/UKey、操作零 DOM <canvas>、执行锁屏夜间回归或接入管家 MCP 时触发。
---

# 天枢 · TIANSHU (`tianshu-pilot` v1.1.0)

> 填补纯浏览器脚本触达不到的原生桌面 C/S 软件、OS 系统弹窗、跨应用串联与零 DOM `<canvas>` 编辑器，同时解决「AI 干活抢鼠标」与「锁屏后回归中断」。完整 CLI、桥接脚本与底层能力细则见 [`references/cli-and-capabilities-ref.md`](references/cli-and-capabilities-ref.md)。

## 0. 首次运行与免装 App 约定（Agent 必读）

- **纯技能模式无需安装 `OmniPilot.app`，也无需填写外部模型 API Key**：在 Claude Code / Cursor / Codex / Antigravity / Qoder 中当技能或 MCP 调用时，宿主 AI 自己就是大脑；仅独立运行 `OmniPilot.app` 或 `workbench.py copilot` 才需 BYOM 模型密钥。
- **解释器与自举**：优先使用 `<SKILL_DIR>/.venv/bin/python3`；若缺 `PIL` / `Quartz`，立即执行 `bash <SKILL_DIR>/scripts/setup_skill.sh`（跑 `--platform web` 加 `--with-web`；仅用户要求桌面浮窗时加 `--with-desktop-app`）。
- **macOS 权限归属**：优先复用热守护 socket（`/tmp/omni-ui-pilot-<uid>.sock`）；未装 App 时直接复用当前宿主应用的「辅助功能 / 屏幕录制」权限（报 `ENV_SCREEN_RECORDING_DENIED` / `ENV_ACCESSIBILITY_DENIED` 时引导授权宿主本身），**勿因缺少 `OmniPilot.app` 阻断执行**。若宿主机为 **macOS 26.x** 且系统拦截无壳子 `python3` 录屏继承，执行一次 `bash <SKILL_DIR>/scripts/setup_skill.sh --with-desktop-app && open /Applications/OmniPilot.app` 走内置 ScreenCaptureKit 宿主桥接。
- **管家 Agent 无感并发（默认零抢鼠标、零切窗口）**：
  1. Web / URL 任务自动分流后台隔离标签（`platform="tabbit"` / `"web"`，跑完回收临时标签；仅目标明示保留或传 `keep_browser_open=true` 时保留）；
  2. macOS 原生 AX 应用默认 `background_mode=true`（被遮挡抓帧 + `AXPress`/`AXValue` 后台直驱，`0 Byte` SSD 临时截图写入）；
  3. 无 AX 自绘应用内置 5 通道键鼠空闲 `>= 1.5 s` 门禁（打字中不借焦点；`never_steal_focus=true` 严格零焦点暂缓，`silent_hud=true` 静默无气泡）；CLI 调用默认加 `--background-mode`，除非用户要求前台演示。

## 1. L0 路由分流

- **纯 Web DOM 常规回归**：优先用 Playwright / `tabbit-browser`（DOM 级最快）。
- **必须由 `tianshu-pilot` 接管**：C/S 安全客户端与安装向导、OS 原生文件对话框/UKey/SSO 唤起、跨桌面应用串联、零 DOM `<canvas>` / Shadow DOM / iframe 编辑器、信创 Linux / 鸿蒙 NEXT 原生应用，以及锁屏夜间无人值守回归。
- **四端驱动权限与物理边界**：详见 [`references/cross-os-driver-matrix.md`](references/cross-os-driver-matrix.md)（macOS TCC、Windows `Session 0->1` & UIPI、Linux X11 vs Wayland Fail-Closed、HarmonyOS `hdc` 速率边界）。

## 2. 四道防假绿硬门禁（`--qa-mode`）

遵循五态模型（`PASS` / `FAIL` / `ERROR` / `TIMEOUT` / `REVIEW`）与六维归因，详见 [`references/anti-false-green-qa-spec.md`](references/anti-false-green-qa-spec.md)：

- **QA-1**：任一必选步骤未执行或 `locator_strategy="none"` → 判 `FAIL`；
- **QA-2**：缺少终态实时回读断言（`ui_tree_*` / `ocr_*` / `window_title_contains` / `frame_dhash_changed` / `frame_non_blank`）→ 降级 `REVIEW`；
- **QA-3**：语义选择器失配、靠视觉/坐标自愈点通 (`healed=True`) → 严格模式下判 `REVIEW (UI_LOCATOR_DRIFT)`；
- **QA-4**：以独立 `workbench.py verify --strict-qa` 复算 `execution_record.json` 为准，不采信执行器自述（非 `PASS` 以非 0 退出码阻断）。

## 3. 核心护栏与安全底线

- 凭据一律经环境变量（`secret_env`）注入，严禁写入 JSON 剧本；抓帧管线在编码前执行**字段级密码框像素涂黑**（异常 fail-closed 整帧黑屏），并支持敏感应用整窗遮罩与 macOS Login Keychain 存储；HTTP MCP 模式默认强制回环 `127.0.0.1` + Bearer 鉴权。
- 命中删除/发送/卸载/格式化/授权/清空等高危动作强制切分 Chunk，经 `L1 -> L2 (Jev 或 OMNI_SAFETY_DECIDER) -> L3` 拦截待人工确认。
- 对外引用性能指标时须区分 `engine_effective_actions_per_min` 与含远端模型延迟的 `time_to_first_action_ms`，严禁把 `pacing_only` 当作真实动作吞吐。

## 4. 7 大 MCP 工具与最小常用命令

- **MCP 工具**（`scripts/omni_mcp_server.py`，支持 `stdio` 与本地 `HTTP + Bearer`）：`omni_doctor`、`omni_observe`、`omni_act_batch`、`omni_dispatch_task`、`omni_steer_or_abort`、`omni_ask_tianshu`、`omni_night_shift`。
- **常用命令**（完整参数与进阶命令见 [`references/cli-and-capabilities-ref.md`](references/cli-and-capabilities-ref.md)）：

```bash
# 自检 / 后台探测 / 剧本执行与独立复算
python3 <SKILL_DIR>/scripts/workbench.py onboard-check
python3 <SKILL_DIR>/scripts/workbench.py --platform macos --background-mode inspect --app "Safari" --out-dir /tmp/omni_inspect
python3 <SKILL_DIR>/scripts/workbench.py --platform macos run-recipe --recipe /path/to/recipe.json --out-dir /tmp/omni_qa_run
python3 <SKILL_DIR>/scripts/workbench.py verify --record /tmp/omni_qa_run/execution_record.json --strict-qa

# 零冷启动 MCP 调用 / 锁屏夜航 / 团队便携包
python3 <SKILL_DIR>/scripts/omni_mcp_server.py --call omni_doctor --args '{"test_model_connectivity":true}'
python3 <SKILL_DIR>/scripts/workbench.py night-shift run-batch --batch-file <SKILL_DIR>/examples/nightly_tasks.json
python3 <SKILL_DIR>/scripts/workbench.py portable-pack --output ./dist/tianshu-pilot-v1.1.0-portable.zip
```
