# 四端原生驱动实现细节与系统边界排障指南 (macOS / Windows / Linux 信创 / 鸿蒙 NEXT)

## 1. 坐标空间与高分屏缩放不变量 (Coordinate Space Invariance)

跨端 UI 点击漂移的头号根因是**物理截图像素（Frame Pixels）与操作系统逻辑桌面坐标（Logical Desktop Coordinates）混用**：
- **macOS Retina (`2x`)**：`CGWindowListCreateImage` 抓出的图像宽高是逻辑窗口尺寸的 `2.0` 倍，且抓图后再经 `max_long_edge=1280` 降采样会产生二次比例；而 `CGEventCreateMouseEvent` 与 `AXUIElement` 始终使用**逻辑点（Logical Points）**。
- **Windows (`125% / 150% / 200%` DPI)**：未声明 DPI 感知的进程会被系统做 DPI 虚拟化缩放。`WindowsDriver` 启动时强制调用 `SetProcessDpiAwarenessContext(-4)`（`PER_MONITOR_AWARE_V2`），统一在真实物理像素空间对齐 `CopyFromScreen`、`GetCursorPos` 与 `UIAutomation BoundingRectangle`。
- **统一换算公式（`FramePacket.frame_px_to_logical`）**：
  $$x_{\text{logical}} = x_{\text{origin}} + x_{\text{frame}} \times \frac{W_{\text{logical}}}{W_{\text{frame}}}, \quad y_{\text{logical}} = y_{\text{origin}} + y_{\text{frame}} \times \frac{H_{\text{logical}}}{H_{\text{frame}}}$$
  支持副屏负坐标偏移（`logical_origin < 0`）与任意降采样分辨率。

---

## 2. Windows 远程测试三大暗坑与内置解法

1. **OpenSSH `Session 0` 服务隔离黑屏问题**：
   - **现象**：通过 `ssh Administrator@host` 登录 Windows 时，`sshd` 运行在无桌面的 `Session 0`，直接截屏会得到黑屏或报错，调 `SendInput` 无法作用于显示器所在的交互桌面（`Console Session 1`）。
   - **内置方案**：`WindowsDriver` 自动检测 `SessionId == 0`，通过临时系统计划任务 `schtasks /Create /IT /RL HIGHEST` 将单次内联 C# Worker 投递至当前活跃的交互会话（`Session 1`）执行，并在 `finally` 块自动销毁任务与临时缓冲；若机器无人登录桌面，则诚实返回 `ENV_SESSION0_ISOLATED`。
2. **目标机未安装 Python**：
   - `WindowsDriver` 采用 Windows 10/11 原生自带的 PowerShell 5.1 + `.NET Framework 4.8` `Add-Type` 即时编译内联 C#（`user32.dll` + `System.Drawing` + `UIAutomationClient`），**被测 Windows 机器无需安装 Python 或任何第三方包**。
3. **UIPI（用户界面特权隔离）**：
   - 若被测安全客户端（如杀毒终端、零信任客户端）以 `Administrator` 提权运行，非提权探针发出的 `SendInput` 会被 Windows 内核静默丢弃；务必使用管理员账户运行探针。

---

## 3. Linux 与国产信创桌面（银河麒麟 UKUI / 统信 UOS DDE）

1. **X11 会话（推荐自动化回归模式）**：
   - 统信 UOS 与银河麒麟默认 X11 会话下，`AT-SPI2`（`python3-pyatspi`，支持 Qt/GTK/DTK 控件树）+ `python3-mss`（内存抓屏）+ `xdotool` 开箱即通。
   - 若 `dump_ui_tree` 为空，检查环境变量是否开启无障碍总线：`gsettings set org.gnome.desktop.interface toolkit-accessibility true` 及 `export QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1`。
2. **Wayland 安全会话**：
   - Wayland 协议从内核与合成器层面禁止普通进程读取全局屏幕或使用 `xdotool`。
   - 必须启用 `ydotoold` 并赋予测试用户 `/dev/uinput` 写权限，否则 `doctor` 会按 Fail-Closed 原则返回 `ENV_WAYLAND_SANDBOX_BLOCKED`，绝不伪造点击成功。

---

## 4. 纯血鸿蒙 HarmonyOS NEXT（手机 / 平板 / 鸿蒙 PC）

1. **免侵入驱动架构**：
   - 优先自动加载 `hmdriver2`（通过 `hdc` 端口转发直连鸿蒙内置 `uitest daemon` Socket RPC，毫秒级控件查询与点击，无需往被测 `.hap` 里打包测试代码）；未装 `hmdriver2` 时自动回退至标准 `hdc shell uitest` CLI。
2. **前置条件**：
   - 设备开启「开发者选项 $\to$ USB 调试 / 无线调试」，宿主机可执行 `hdc list targets` 看到设备序列号。
3. **速率边界**：
   - 受 `hdc` 跨设备传输开销限制，鸿蒙端连续动作实际吞吐为 **90～180 次/分钟**，编写剧本时 `settle_ms` 建议保持在 `120~350 ms`。
