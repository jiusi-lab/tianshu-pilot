# Omni-UI-Pilot 防假绿硬门禁规约 (QA-1 ~ QA-4) 与五态归因映射

## 1. 设计背景

在 200～350 次/分钟的高速预测动作块（Action Chunking）模式下，如果仅以“脚本进程退出码为 0 / 未抛出异常”判定测试通过，一旦控件未命中、弹窗遮挡或点击死区，就会制造极其危险的 **E2E 假绿（False Green）**。因此 `--qa-mode` 强制启用四道硬门禁。

---

## 2. 四道防假绿硬门禁

### 门禁 QA-1：零操作 / 未命中定位严禁判 PASS
- 每个 `ActionStep` 执行后强制写入结构化 `StepTrace`（含 `executed: bool`, `ok: bool`, `locator_strategy`）。
- 只要存在任一 `required=True` 的步骤未执行（`executed=False`）、定位失配（`locator_strategy="none"`）或触发熔断（`circuit_breaker != "NONE"`），最终结论强制判为 **`FAIL`（归因 `BUG_UI`）**（若系环境权限/断连报错则判 `ERROR` / `ENV_UNSTABLE`）。

### 门禁 QA-2：强制终态实时回读断言 (`reobserve_assertions`)
- `qa_mode=True` 下，`reobserve_assertions` 列表为空时**禁止判 `PASS`**，自动降级为 `REVIEW (missing_reobserve_assertions_in_qa_mode)`。
- 所有断言必须在动作流跑完后，对目标系统的**实时最新状态**重新采样核验：
  - `ui_tree_contains` / `ui_tree_not_contains`：实时回读目标窗口控件树验证登录后菜单/元素出现或报错消失；
  - `window_title_contains`：实时回读系统窗口标题变更；
  - `frame_dhash_changed`：校验操作前后画面感知哈希距离 $\ge \text{min\_delta}$；
  - `frame_non_blank`：校验抓回图像亮度分布跨度 $\ge 8$，拦截 Windows `Session 0` 全黑屏或录屏未授权空帧。

### 门禁 QA-3：自愈坐标漂移显式降级 (`UI_LOCATOR_DRIFT`)
- 当步骤声明了语义选择器（`role` / `name`），但控件树未匹配到、退化依赖 `fallback_window_norm` 或视觉坐标点通时，轨迹强制打标 `healed=True`。
- 在默认严格测试模式（`strict_qa=True`）下，即使终态断言通过，总状态也会自动降级为 **`REVIEW`（`UI_LOCATOR_DRIFT_HEALED`）**，防止前端误删无障碍标签或篡改控件结构被静默放过。

### 门禁 QA-4：独立零信任复算器 (`workbench.py verify`)
- CI 与流水线验收时必须调用独立的 `verify --record execution_record.json --strict-qa` 子命令。
- `verify` 完全忽略记录中的自述状态字段，直接从底层 `step_trace`、`assertions` 与 `circuit_breaker_events` 重新推导五态结论，并以非 0 退出码阻断任何非 `PASS` 记录。

---

## 3. 五态模型与六维归因对齐表

| 五态结论 | 触发条件 | 默认六维归因 | 下游流转 (`test-pipeline-orchestrator`) |
| :--- | :--- | :--- | :--- |
| **`PASS`** | 全步骤 `executed & ok`、零漂移（`healed=0`）、终态必过断言 100% 命中 | `NONE` | 核销覆盖契约检查点，清理临时测试数据 |
| **`FAIL`** | 控件定位失败、死点熔断 (`TRIP_DEAD_CLICK`)、终态业务断言不匹配 | `BUG_UI` / `BUG_CORE` | **保留失败现场与前后截图深链**，移交零误报终审 |
| **`ERROR`** | `ENV_SESSION0_ISOLATED`、Wayland/TCC 权限缺失、`hdc` 设备离线、SSH 断连 | `ENV_UNSTABLE` | 报障环境/授权修复后重跑，**严禁提研发缺陷单** |
| **`TIMEOUT`** | 界面卡死或目标响应超出硬阈值 | `ENV_UNSTABLE` / `BUG_CORE` | 结合后端日志定因排查 |
| **`REVIEW`** | 人工移动鼠标急停、Jev 高危拦截待确认、无终态断言、或坐标自愈漂移 (`healed=True`) | `REVIEW_REQUIRED` | 进入人工复核队列，禁止充当 CI 绿灯放行 |
