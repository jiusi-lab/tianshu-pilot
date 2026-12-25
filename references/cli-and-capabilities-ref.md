# Tianshu (`tianshu-pilot` v1.1.0) CLI 与进阶能力参考手册

> 由精简后的 [`SKILL.md`](../SKILL.md) 按需展开（渐进式披露，避免每次激活技能加载 31 KB 长文）。

---

## 1. 核心 CLI 速查（统一入口：`scripts/workbench.py`）

### 环境体检与免装 App 自举
```bash
# 纯技能 / MCP 模式一键自检（TCC 深链 + 6 平台驱动契约）
python3 <SKILL_DIR>/scripts/workbench.py onboard-check

# 单端驱动与权限体检
python3 <SKILL_DIR>/scripts/workbench.py --platform macos doctor
python3 <SKILL_DIR>/scripts/workbench.py \
  --platform windows --ssh-target Administrator@198.51.100.10 --ssh-port 22 doctor

# Web 端依赖按需安装（可选）
bash <SKILL_DIR>/scripts/setup_skill.sh --with-web
```

### 后台抓帧、剧本执行与零信任复算 (`inspect` / `run-recipe` / `verify`)
```bash
# 后台无感抓帧 + 归一化控件树探查（零抢焦点）
python3 <SKILL_DIR>/scripts/workbench.py \
  --platform macos --background-mode inspect --app "Safari" --out-dir /tmp/omni_inspect

# 执行语义 UI 剧本（口令一律通过环境变量注入，严禁写进 JSON）
OMNI_TEST_USER="${OMNI_TEST_USER}" OMNI_TEST_PASS="${OMNI_TEST_PASS}" \
python3 <SKILL_DIR>/scripts/workbench.py \
  --platform macos run-recipe --recipe /path/to/recipe.json --out-dir /tmp/omni_qa_run

# Gate QA-4 独立零信任复算五态结论
python3 <SKILL_DIR>/scripts/workbench.py \
  verify --record /tmp/omni_qa_run/execution_record.json --strict-qa

# 生成单文件离线时间轴 HTML 战报
python3 <SKILL_DIR>/scripts/workbench.py report --record /tmp/omni_qa_run/execution_record.json
```

### 实时副驾、流式边吐边点与 60FPS 画布快环
```bash
# 流式副驾（--stream-lines 逐行即时派发；--backend 可选 anthropic / openai_responses / gemini_rest / gemini_live_ws / openai_compat）
ANTHROPIC_API_KEY="${ANTHROPIC_API_KEY}" \
python3 <SKILL_DIR>/scripts/workbench.py \
  --platform web copilot --backend anthropic --stream-lines --goal "打开后台列表并核对最近失败任务"

# 教学画圈（只提示位置不代点）与中途热纠偏
python3 <SKILL_DIR>/scripts/workbench.py \
  --platform macos run-recipe --recipe /path/to/recipe.json --out-dir /tmp/omni_teach --teach-mode
python3 <SKILL_DIR>/scripts/workbench.py \
  steer --steer-file /tmp/omni_steer.jsonl --text "改成先打开配置页"

# 60FPS 动态画布 / 单机沙盒快慢双环（含反作弊进程合规阻断）
python3 <SKILL_DIR>/scripts/workbench.py \
  --platform web reflex-run --profile ./reflex_profile.json --hz 30 --max-ticks 90 --steer-file /tmp/omni_steer.jsonl
```

### 性能基准、密钥库与便携打包
```bash
# 零落盘捕屏与引擎真实吞吐基准（pacing_only 不可对外当作真实吞吐）
python3 <SKILL_DIR>/scripts/workbench.py --platform macos benchmark --iterations 12

# 可复现 $0 公开基准套件
python3 <SKILL_DIR>/scripts/run_benchmarks.py

# macOS Login Keychain BYOM 密钥库管理（SecItem，零明文文件）
python3 <SKILL_DIR>/scripts/workbench.py key-vault status

# 陌生画布/工具栏零点击悬停采词 & 团队零泄漏便携包
python3 <SKILL_DIR>/scripts/workbench.py --platform auto learn-lexicon --output ./visual_lexicon/app.json --roi "0.0,0.0,1.0,0.18"
python3 <SKILL_DIR>/scripts/workbench.py portable-pack --output ./dist/tianshu-pilot-v1.1.0-portable.zip
```

### 端侧语音守护进程与锁屏夜航
```bash
# macOS ANE 原生端侧全双工语音守护（~8 MB RSS，默认 30 分钟空闲自动休眠）
python3 <SKILL_DIR>/scripts/workbench.py voice-daemon start --idle-timeout-sec 1800 --tts-ack
python3 <SKILL_DIR>/scripts/workbench.py voice-daemon status
python3 <SKILL_DIR>/scripts/workbench.py voice-daemon stop

# 锁屏夜航：保存会话态保险箱（0600）、故障隔离批处理与清晨补跑
python3 <SKILL_DIR>/scripts/workbench.py night-shift auth-save
python3 <SKILL_DIR>/scripts/workbench.py night-shift run-batch --batch-file <SKILL_DIR>/examples/nightly_tasks.json
python3 <SKILL_DIR>/scripts/workbench.py night-shift target-list
```

### MCP 服务接入与本地 HTTP + Bearer 模式
```bash
# 生成客户端接入配置（claude | cursor | antigravity | codex | qoder | http）
python3 <SKILL_DIR>/scripts/omni_mcp_server.py --print-client-config claude

# 启动本地回环 HTTP + 强制 Bearer 鉴权服务（默认拒绝绑定 0.0.0.0）
OMNI_MCP_HTTP_TOKEN="$(openssl rand -hex 24)" \
python3 <SKILL_DIR>/scripts/omni_mcp_server.py --http 127.0.0.1:8765

# 零冷启动 CLI 单次调用
python3 <SKILL_DIR>/scripts/omni_mcp_server.py --call omni_doctor --args '{"test_model_connectivity":true}'
python3 <SKILL_DIR>/scripts/omni_mcp_server.py --call omni_dispatch_task --args '{"goal":"在计算器中计算 128 乘以 256","app":"Calculator"}'
```

---

## 2. 上游测试工作台桥接 (`scripts/qa_skill_bridge.py`)

`scripts/qa_skill_bridge.py` 自动执行 `verify_execution_record(..., strict_qa=True)` 与混合写操作后端证据门禁，可将 `execution_record.json` 转换为标准账本或探针包：

```bash
# 转通用主账本 JSONL
python3 <SKILL_DIR>/scripts/qa_skill_bridge.py \
  convert-record --record /tmp/omni_qa_run/execution_record.json \
  --format ate-ledger --id TC-CANVAS-001 --module "FlowCanvas" --append-to ./qa_workspace/ledger.jsonl

# 转回放场景 JSONL（保留定位策略与 healed 漂移标记）
python3 <SKILL_DIR>/scripts/qa_skill_bridge.py \
  convert-record --record /tmp/omni_qa_run/execution_record.json \
  --format reverse-jsonl --id SCN-NATIVE-01 --module "bastion-session" --append-to ./suite/replay-results.jsonl

# 转原子裁判探针包（写操作强制携带 --backend-proof）
python3 <SKILL_DIR>/scripts/qa_skill_bridge.py \
  convert-record --record /tmp/omni_qa_run/execution_record.json \
  --format orchestrator-probe --id CL-01-FUNC --out-dir ./artifacts/s4_probes --requires-backend-proof --backend-proof ./http_summary.json
```

---

## 3. 架构级核心能力要点

- **纯内存零落盘与 `< 12 ms` 三信号熔断**：`io.BytesIO` 内存流转（SSD 临时截图写 `0 Byte`）；人工移动鼠标 `> 22 px` 即触发 `ABORT_HUMAN_TAKEOVER`；前台进程意外跳变触发 `TRIP_WINDOW_HIJACK`；`dHash64` 区分 `"micro"`（`35–40 ms`）与 `"macro"`（微轮询至多 `220 ms`）防死点 (`TRIP_DEAD_CLICK`)。
- **四级亚像素定位与防串框**：Tier 1 原生白盒控件树 (`0.0 px`) → Tier 2a/2b 控制器端无损 OCR + 1D 框居中吸附（目标机免装 OCR）→ Tier 2c 纯视觉无文字图标自动打标 (`som_id`) → Tier 2d `4×` 局部放大微网格 (`zoom_roi` + `grid_cell`) + 闭环伺服拖拽；键入前核验焦点环，失败触发 `TRIP_INPUT_FOCUS_NOT_ACQUIRED` 防密码误入明文框。
- **字段级密码涂黑与零剪贴板凭据**：`secret_env` 口令走底层 Unicode 直注（绕开输入法且不入剪贴板）；抓帧管线在编码前探测 `AXSecureTextField` / `input[type=password]`（含 Shadow DOM / 同源 iframe）并做内存级像素涂黑，检测异常强制 **fail-closed 整帧黑屏**；BYOM 密钥支持迁入 macOS Login Keychain (`SecItem`)。
- **泛化 `< 1 ms` 零 LLM 瞬时命令与多协议适配器**：`instant_commands.py`（中英文单意图高频短指令 `p50 = 0.006 ms`，`$0` 成本）跳过 VLM 并仍受安全门禁约束；`vlm_adapters.py` 零外部 SDK 支持原生 `anthropic`、`openai_responses`、`gemini_rest`、`gemini_live_ws`、`openai_compat` 及可插拔 L2 决策器。
- **深层 Web、锁屏夜航与共享靶机池**：支持 Shadow DOM / 同源 iframe 穿透、Monaco/CodeMirror 写入、无弹窗文件上传下载、HTTP `4xx/5xx` & Console 探针；锁屏自动持有作用域 `caffeinate -i` 并将 Web 任务切换至离屏无头 Chromium、原生任务挂入 `deferred_unlock_queue.json`；`AuthSessionVault`（`0600`）免验证码续跑；`remote_targets.json` + `GuiSeatMutex` 支持多人共享靶机池。
- **吞吐口径诚实性说明**：`pacing_only_actions_per_min` 仅含 sleep 不含真实注入，不可对外宣称；可信上限是 `engine_ms_per_step` 派生的 `engine_effective_actions_per_min`（macOS 实测 `~86 ms/步 ≈ 697 次/分`），端到端热轮次 `time_to_first_action_ms` 主要受远端模型首 token 延迟主导。
- **可选原生外壳与伴生能力**：`bash <SKILL_DIR>/scripts/build_macos_app.sh` 可编译 `~200 KB` 零 Electron 原生 `OmniPilot.app`（常驻 `~42.8 MB`）；伴生 `OmniJarvisHUD` 悬浮核支持 4 套光学皮肤、声纹认主与零点击演练（`dry-run`）。
