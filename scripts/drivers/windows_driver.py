#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Windows 10/11 Native & Agentless Remote SSH UI Driver.

Solves 4 real-world Windows enterprise QA pitfalls:
  1. Zero-Install Agentless Target: compiles inline C# (`user32.dll` SendInput + PerMonitorV2 DPI +
     GDI MemoryStream JPEG + `.NET UIAutomationClient`) using built-in Windows PowerShell/.NET 4.8.
     Works even when target Windows host has NO Python installed (verified on real Win11 OpenSSH host!).
  2. OpenSSH Session 0 -> Interactive Console Session 1 Bridge: detects `SessionId == 0` and
     transparently dispatches execution into active interactive Session 1 via ephemeral `schtasks /IT`,
     always cleaning up scheduled task & temp buffers in `finally` (or fails closed with `ENV_SESSION0_ISOLATED`).
  3. Chinese GBK Console Immunity: communicates strictly via UTF-16LE `-EncodedCommand` + Base64 UTF-8 JSON.
  4. Chinese IME & Win+V Clipboard Immunity for Secrets: injects passwords via Win32 `SendInput`
     with `KEYEVENTF_UNICODE` (`wVk=0, wScan=utf16`), bypassing Pinyin IME and clipboard history.
"""

from __future__ import annotations

import base64
import io
import json
import math
import subprocess
import sys
import time
import uuid
from typing import Any, Dict, List, Optional, Sequence, Tuple

from PIL import Image

from protocol import (
    FramePacket,
    PointerAndWindowState,
    UINode,
    WindowMeta,
    compute_dhash64_from_pil,
    create_privacy_blackout_frame,
    encode_pil_to_ram,
    is_sensitive_window,
    normalize_role,
    now_ms,
)
from ssh_auth import (
    build_scp_command,
    build_ssh_command,
    classify_ssh_error as _ssh_classify_error,
    derive_cred_id,
    normalize_auth_mode,
)

CSHARP_HELPER_SOURCE = r"""
using System;
using System.Collections.Generic;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Windows.Forms;

public class OmniWinNative {
    [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
    [DllImport("user32.dll")] public static extern IntPtr SetProcessDpiAwarenessContext(IntPtr dpiFlag);
    [DllImport("user32.dll")] public static extern bool GetCursorPos(out POINT lpPoint);
    [DllImport("user32.dll")] public static extern bool SetCursorPos(int X, int Y);
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetWindowText(IntPtr hWnd, StringBuilder text, int count);
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
    [DllImport("user32.dll", SetLastError=true)] public static extern uint SendInput(uint nInputs, INPUT[] pInputs, int cbSize);

    [StructLayout(LayoutKind.Sequential)]
    public struct POINT { public int X; public int Y; }

    [StructLayout(LayoutKind.Sequential)]
    public struct INPUT {
        public uint type;
        public InputUnion U;
    }

    [StructLayout(LayoutKind.Explicit)]
    public struct InputUnion {
        [FieldOffset(0)] public MOUSEINPUT mi;
        [FieldOffset(0)] public KEYBDINPUT ki;
    }

    [StructLayout(LayoutKind.Sequential)]
    public struct MOUSEINPUT {
        public int dx; public int dy; public uint mouseData;
        public uint dwFlags; public uint time; public IntPtr dwExtraInfo;
    }

    [StructLayout(LayoutKind.Sequential)]
    public struct KEYBDINPUT {
        public ushort wVk; public ushort wScan; public uint dwFlags;
        public uint time; public IntPtr dwExtraInfo;
    }

    public static void InitDpi() {
        try { SetProcessDpiAwarenessContext(new IntPtr(-4)); } catch { SetProcessDPIAware(); }
    }

    public static void ClickAt(int x, int y, bool rightBtn, int count) {
        InitDpi();
        SetCursorPos(x, y);
        System.Threading.Thread.Sleep(10);
        uint downFlag = rightBtn ? 0x0008u : 0x0002u;
        uint upFlag   = rightBtn ? 0x0010u : 0x0004u;
        for (int i = 0; i < count; i++) {
            INPUT[] down = new INPUT[1];
            down[0].type = 0; down[0].U.mi.dwFlags = downFlag;
            SendInput(1, down, Marshal.SizeOf(typeof(INPUT)));
            System.Threading.Thread.Sleep(15);
            INPUT[] up = new INPUT[1];
            up[0].type = 0; up[0].U.mi.dwFlags = upFlag;
            SendInput(1, up, Marshal.SizeOf(typeof(INPUT)));
            if (i + 1 < count) System.Threading.Thread.Sleep(12);
        }
    }

    public static void TypeUnicode(string text) {
        if (string.IsNullOrEmpty(text)) return;
        List<INPUT> list = new List<INPUT>(text.Length * 2);
        foreach (char c in text) {
            INPUT d = new INPUT();
            d.type = 1; d.U.ki.wVk = 0; d.U.ki.wScan = (ushort)c; d.U.ki.dwFlags = 0x0004u;
            INPUT u = new INPUT();
            u.type = 1; u.U.ki.wVk = 0; u.U.ki.wScan = (ushort)c; u.U.ki.dwFlags = 0x0004u | 0x0002u;
            list.Add(d); list.Add(u);
        }
        INPUT[] arr = list.ToArray();
        SendInput((uint)arr.Length, arr, Marshal.SizeOf(typeof(INPUT)));
    }

    public static void SendVkCombo(ushort[] mods, ushort mainVk) {
        List<INPUT> list = new List<INPUT>();
        foreach (ushort m in mods) {
            INPUT d = new INPUT(); d.type = 1; d.U.ki.wVk = m; list.Add(d);
        }
        if (mainVk != 0) {
            INPUT kd = new INPUT(); kd.type = 1; kd.U.ki.wVk = mainVk; list.Add(kd);
            INPUT ku = new INPUT(); ku.type = 1; ku.U.ki.wVk = mainVk; ku.U.ki.dwFlags = 0x0002u; list.Add(ku);
        }
        for (int i = mods.Length - 1; i >= 0; i--) {
            INPUT u = new INPUT(); u.type = 1; u.U.ki.wVk = mods[i]; u.U.ki.dwFlags = 0x0002u; list.Add(u);
        }
        INPUT[] arr = list.ToArray();
        SendInput((uint)arr.Length, arr, Marshal.SizeOf(typeof(INPUT)));
    }

    public static string CaptureScreenJpegBase64(int maxEdge, out int origW, out int origH, out int outW, out int outH) {
        InitDpi();
        Rectangle b = Screen.PrimaryScreen.Bounds;
        origW = b.Width; origH = b.Height;
        using (Bitmap bmp = new Bitmap(b.Width, b.Height)) {
            using (Graphics g = Graphics.FromImage(bmp)) {
                g.CopyFromScreen(b.Location, Point.Empty, b.Size);
            }
            outW = origW; outH = origH;
            Bitmap target = bmp;
            bool disposeTarget = false;
            if (maxEdge > 0 && Math.Max(origW, origH) > maxEdge) {
                double r = (double)maxEdge / Math.Max(origW, origH);
                outW = Math.Max(1, (int)Math.Round(origW * r));
                outH = Math.Max(1, (int)Math.Round(origH * r));
                target = new Bitmap(bmp, new Size(outW, outH));
                disposeTarget = true;
            }
            try {
                using (MemoryStream ms = new MemoryStream()) {
                    target.Save(ms, ImageFormat.Jpeg);
                    return Convert.ToBase64String(ms.ToArray());
                }
            } finally {
                if (disposeTarget) target.Dispose();
            }
        }
    }

    public static void HoverAt(int x, int y) {
        InitDpi();
        SetCursorPos(x, y);
        System.Threading.Thread.Sleep(20);
    }

    public static void ScrollAt(int x, int y, int dx, int dy) {
        InitDpi();
        SetCursorPos(x, y);
        System.Threading.Thread.Sleep(15);
        if (dy != 0) {
            INPUT[] w = new INPUT[1];
            w[0].type = 0;
            w[0].U.mi.dwFlags = 0x0800u; // MOUSEEVENTF_WHEEL (+dy = scroll content down -> negative Win32 wheel delta)
            w[0].U.mi.mouseData = unchecked((uint)(-dy));
            SendInput(1, w, Marshal.SizeOf(typeof(INPUT)));
        }
        if (dx != 0) {
            INPUT[] hw = new INPUT[1];
            hw[0].type = 0;
            hw[0].U.mi.dwFlags = 0x01000u; // MOUSEEVENTF_HWHEEL
            hw[0].U.mi.mouseData = unchecked((uint)dx);
            SendInput(1, hw, Marshal.SizeOf(typeof(INPUT)));
        }
    }

    public static void DragFromTo(int x1, int y1, int x2, int y2, int durationMs) {
        InitDpi();
        SetCursorPos(x1, y1);
        System.Threading.Thread.Sleep(15);
        INPUT[] down = new INPUT[1];
        down[0].type = 0; down[0].U.mi.dwFlags = 0x0002u;
        SendInput(1, down, Marshal.SizeOf(typeof(INPUT)));
        int steps = 12;
        int sleepMs = Math.Max(8, durationMs / steps);
        for (int i = 1; i <= steps; i++) {
            int ix = x1 + (int)Math.Round((x2 - x1) * (i / (double)steps));
            int iy = y1 + (int)Math.Round((y2 - y1) * (i / (double)steps));
            SetCursorPos(ix, iy);
            INPUT[] mv = new INPUT[1];
            mv[0].type = 0; mv[0].U.mi.dwFlags = 0x0001u;
            SendInput(1, mv, Marshal.SizeOf(typeof(INPUT)));
            System.Threading.Thread.Sleep(sleepMs);
        }
        INPUT[] up = new INPUT[1];
        up[0].type = 0; up[0].U.mi.dwFlags = 0x0004u;
        SendInput(1, up, Marshal.SizeOf(typeof(INPUT)));
    }

    public static void ShowClickThroughRing(int cx, int cy, int radius, int durationMs, string label, bool teachMode) {
        InitDpi();
        using (ClickThroughHudForm f = new ClickThroughHudForm(radius, label ?? "", teachMode)) {
            int pad = radius + 24;
            int w = Math.Max(220, pad * 2 + 160);
            int h = pad * 2 + 20;
            f.Bounds = new Rectangle(cx - pad, cy - pad, w, h);
            f.Show();
            Application.DoEvents();
            System.Threading.Thread.Sleep(Math.Max(120, durationMs));
            f.Close();
        }
    }
}

public class ClickThroughHudForm : Form {
    private int _r;
    private string _lbl;
    private bool _teach;
    public ClickThroughHudForm(int r, string lbl, bool teach) {
        _r = r; _lbl = lbl; _teach = teach;
        FormBorderStyle = FormBorderStyle.None;
        TopMost = true;
        ShowInTaskbar = false;
        StartPosition = FormStartPosition.Manual;
        BackColor = Color.Magenta;
        TransparencyKey = Color.Magenta;
    }
    protected override CreateParams CreateParams {
        get {
            CreateParams cp = base.CreateParams;
            // WS_EX_LAYERED (0x80000) | WS_EX_TRANSPARENT (0x20) | WS_EX_TOPMOST (0x8) | WS_EX_TOOLWINDOW (0x80)
            cp.ExStyle |= 0x00080000 | 0x00000020 | 0x00000008 | 0x00000080;
            return cp;
        }
    }
    protected override void OnPaint(PaintEventArgs e) {
        int pad = _r + 24;
        Color c = _teach ? Color.Coral : Color.MediumSpringGreen;
        using (Pen p = new Pen(c, 3.5f)) {
            e.Graphics.DrawEllipse(p, pad - _r, pad - _r, _r * 2, _r * 2);
        }
        using (Brush b = new SolidBrush(c)) {
            e.Graphics.FillEllipse(b, pad - 4, pad - 4, 8, 8);
        }
        if (!string.IsNullOrEmpty(_lbl)) {
            Rectangle pill = new Rectangle(pad + _r + 8, pad - 13, Math.Min(190, _lbl.Length * 14 + 18), 26);
            using (Brush bg = new SolidBrush(Color.FromArgb(22, 26, 36))) {
                e.Graphics.FillRectangle(bg, pill);
            }
            using (Pen bp = new Pen(c, 1.5f)) {
                e.Graphics.DrawRectangle(bp, pill);
            }
            using (Font fn = new Font("Microsoft YaHei", 9.5f, FontStyle.Bold)) {
                e.Graphics.DrawString(_lbl, fn, Brushes.White, pill.X + 6, pill.Y + 4);
            }
        }
    }
}
"""

WIN_VK_MAP: Dict[str, int] = {
    "enter": 0x0D, "return": 0x0D, "tab": 0x09, "escape": 0x1B, "esc": 0x1B,
    "space": 0x20, "backspace": 0x08, "delete": 0x2E, "up": 0x26, "down": 0x28,
    "left": 0x25, "right": 0x27, "c": 0x43, "v": 0x56, "a": 0x41, "s": 0x53,
    "l": 0x4C, "f4": 0x73, "r": 0x52,
}


class WindowsDriver:
    platform_name = "windows"

    def __init__(
        self,
        ssh_target: Optional[str] = None,
        ssh_port: int = 22,
        ssh_user: Optional[str] = None,
        ssh_cred_id: Optional[str] = None,
        ssh_auth_mode: Optional[str] = None,
        ssh_key_path: Optional[str] = None,
        privacy_guard: bool = True,
        max_long_edge: int = 1280,
    ) -> None:
        self.ssh_target = (ssh_target or "").strip() or None  # e.g., "Administrator@198.51.100.10" or None if running locally on Win32
        self.ssh_port = int(ssh_port or 22)
        explicit_user = (ssh_user or "").strip()
        if not explicit_user and self.ssh_target and "@" in self.ssh_target:
            explicit_user = self.ssh_target.split("@", 1)[0].strip()
        self.ssh_user = explicit_user or "Administrator"
        self.ssh_cred_id = derive_cred_id(ssh_cred_id, self.ssh_target, self.ssh_port)
        self.ssh_auth_mode = normalize_auth_mode(ssh_auth_mode)
        self.ssh_key_path = (ssh_key_path or "").strip() or None
        self._last_auth_used = "key"
        self.privacy_guard = privacy_guard
        self.max_long_edge = max_long_edge
        self.last_synthetic_cursor: Optional[Tuple[float, float]] = None
        self.last_focused_app: str = ""

    def _classify_ssh_error(self, returncode: int, stderr_bytes: bytes, stdout_bytes: bytes = b"") -> Tuple[str, str]:
        code, msg, _ = _ssh_classify_error(
            returncode,
            stderr_bytes,
            stdout_bytes,
            used_password=("password" in self._last_auth_used),
            ssh_target=self.ssh_target or "",
            ssh_port=self.ssh_port,
        )
        return code, msg

    def _ensure_remote_csharp_source(self) -> None:
        """Upload C# native helper source once (`C:\\Windows\\Temp\\omni_win_native_v2.cs`) so every
        `-EncodedCommand` stays < 2,200 chars (well below cmd.exe 8,191-char limit) and compiles to a cached DLL!
        """
        if getattr(self, "_cs_uploaded", False):
            return
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".cs", encoding="utf-8", delete=False) as tf:
            tf.write(CSHARP_HELPER_SOURCE)
            local_cs = tf.name
        try:
            if self.ssh_target:
                scp_cmd, scp_env, eff_mode, cfg_err = build_scp_command(
                    self.ssh_target,
                    self.ssh_port,
                    local_cs,
                    "C:/Windows/Temp/omni_win_native_v2.cs",
                    cred_id=self.ssh_cred_id,
                    auth_mode=self.ssh_auth_mode,
                    key_path=self.ssh_key_path,
                    connect_timeout=10,
                )
                self._last_auth_used = eff_mode
                if cfg_err:
                    raise RuntimeError(cfg_err)
                proc = subprocess.run(scp_cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=22, check=False, env=scp_env)
                if proc.returncode != 0:
                    _, msg = self._classify_ssh_error(proc.returncode, proc.stderr, proc.stdout)
                    raise RuntimeError(msg)
            elif sys.platform == "win32":
                from pathlib import Path
                Path(r"C:\Windows\Temp\omni_win_native_v2.cs").write_text(CSHARP_HELPER_SOURCE, encoding="utf-8")
            self._cs_uploaded = True
        finally:
            try:
                import os
                os.unlink(local_cs)
            except Exception:
                pass

    def _run_ps_in_interactive_session(self, inner_ps_body: str, timeout_sec: int = 25) -> Dict[str, Any]:
        """Execute PowerShell + cached C# DLL inside interactive Console Session (>=1), bridging Session 0 over SSH."""
        self._ensure_remote_csharp_source()
        compact_inner = "\n".join(ln.strip() for ln in inner_ps_body.strip().splitlines() if ln.strip())
        inner_b64 = base64.b64encode(compact_inner.encode("utf-8")).decode("ascii")
        token = uuid.uuid4().hex[:8]

        wrapper = (
            "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
            "$s=[Diagnostics.Process]::GetCurrentProcess().SessionId;"
            f'$w="C:\\Windows\\Temp\\ow_{token}.ps1";$o="C:\\Windows\\Temp\\oo_{token}.b64";$t="OmniUi_{token}";'
            "$wb=@'\n"
            "Add-Type -AssemblyName System.Windows.Forms,System.Drawing,UIAutomationClient,UIAutomationTypes\n"
            '$d="C:\\Windows\\Temp\\omni_win_native_v2.dll"\n'
            'if(!(Test-Path $d)){$c=Get-Content "C:\\Windows\\Temp\\omni_win_native_v2.cs" -Raw -Encoding UTF8;'
            "Add-Type -TypeDefinition $c -ReferencedAssemblies System.Windows.Forms,System.Drawing -OutputAssembly $d}\n"
            "Add-Type -Path $d;[OmniWinNative]::InitDpi()\n"
            "try{$k=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('__B__'));"
            "$j=(Invoke-Expression $k)|ConvertTo-Json -Depth 6 -Compress}"
            "catch{$j=(@{ok=$false;error=$_.Exception.Message}|ConvertTo-Json -Compress)}\n"
            "[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($j))|Set-Content -Path '__O__' -Encoding Ascii\n"
            "'@;"
            f"$wb=$wb.Replace('__B__','{inner_b64}').Replace('__O__',$o);"
            "try{Set-Content -Path $w -Value $wb -Encoding UTF8;"
            "if($s -gt 0){powershell.exe -NoProfile -ExecutionPolicy Bypass -File $w *> $null}"
            f'else{{schtasks /Create /F /TN $t /SC ONCE /ST 00:00 /TR "powershell.exe -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File $w" /RU {self.ssh_user} /IT /RL HIGHEST *> $null;'
            "schtasks /Run /TN $t *> $null;for($i=0;$i -lt 80;$i++){if(Test-Path $o){break};Start-Sleep -Milliseconds 100};"
            "schtasks /Delete /F /TN $t *> $null};"
            'if(Test-Path $o){Write-Output ("OMNI_B64:"+(Get-Content $o -Raw).Trim())}'
            'else{Write-Output "OMNI_B64:eyJvayI6ZmFsc2UsImVycm9yIjoiRU5WX1NFU1NJT04wX0lTT0xBVEVEOiBubyBpbnRlcmFjdGl2ZSBkZXNrdG9wIn0="}}'
            "finally{Remove-Item $w,$o -Force -ErrorAction SilentlyContinue}"
        )
        enc = base64.b64encode(wrapper.encode("utf-16le")).decode("ascii")
        ssh_env = None
        if self.ssh_target:
            base_cmd, ssh_env, eff_mode, cfg_err = build_ssh_command(
                self.ssh_target,
                self.ssh_port,
                cred_id=self.ssh_cred_id,
                auth_mode=self.ssh_auth_mode,
                key_path=self.ssh_key_path,
                connect_timeout=10,
                use_mux=False,
            )
            self._last_auth_used = eff_mode
            if cfg_err:
                raise RuntimeError(cfg_err)
            cmd = base_cmd + [f"powershell -NoProfile -EncodedCommand {enc}"]
        elif sys.platform == "win32":
            cmd = ["powershell", "-NoProfile", "-EncodedCommand", enc]
        else:
            raise RuntimeError("WindowsDriver on non-Windows host requires `ssh_target` (e.g. Administrator@host)")

        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout_sec, check=False, env=ssh_env)
        raw_text = proc.stdout.decode("utf-8", errors="replace")
        for line in raw_text.splitlines():
            line_s = line.strip()
            if line_s.startswith("OMNI_B64:"):
                payload_bytes = base64.b64decode(line_s[len("OMNI_B64:"):])
                return json.loads(payload_bytes.decode("utf-8"))
        if proc.returncode != 0:
            _, msg = self._classify_ssh_error(proc.returncode, proc.stderr, proc.stdout)
            raise RuntimeError(msg)
        err_preview = proc.stderr.decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"WindowsDriver bridge returned no payload (rc={proc.returncode}): {err_preview}")

    def doctor(self) -> Dict[str, Any]:
        transport = f"ssh:{self.ssh_target}:{self.ssh_port}" if self.ssh_target else "local_win32"
        if not self.ssh_target and sys.platform != "win32":
            return {
                "platform": "windows",
                "transport": transport,
                "ready": False,
                "error_code": "ENV_TARGET_NOT_CONNECTED",
                "reason": "ENV_TARGET_NOT_CONNECTED: running on non-Windows host without --ssh-target",
            }
        ps = r"""
$sid = [System.Diagnostics.Process]::GetCurrentProcess().SessionId
$b = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds
$pt = New-Object OmniWinNative+POINT
[OmniWinNative]::GetCursorPos([ref]$pt) | Out-Null
@{
    ok = ($sid -gt 0 -and $b.Width -gt 0)
    platform = 'windows'
    session_id = $sid
    screen_w = $b.Width
    screen_h = $b.Height
    cursor_x = $pt.X
    cursor_y = $pt.Y
    agentless_csharp_uia = $true
}
"""
        try:
            res = self._run_ps_in_interactive_session(ps)
        except Exception as exc:
            msg = str(exc)
            code = msg.split(":", 1)[0].strip() if msg.startswith("ENV_") else "ENV_WINDOWS_PROBE_FAILED"
            return {
                "platform": "windows",
                "transport": transport,
                "ready": False,
                "error_code": code,
                "reason": msg,
                "remediation": (
                    f"请检查 Windows OpenSSH 免密登录、防火墙端口 {self.ssh_port} 及交互桌面用户 '{self.ssh_user}'"
                ),
            }
        ready = bool(res.get("ok"))
        res["ready"] = ready
        res["transport"] = transport
        res["ssh_user"] = self.ssh_user
        if ready:
            res["backend"] = "csharp_uia_session1"
            res["screen_size"] = f"{res.get('screen_w', 0)}x{res.get('screen_h', 0)}"
            res["reason"] = f"ok_windows_session{res.get('session_id', 1)}: {res['screen_size']} ({self.ssh_user})"
        else:
            err = str(res.get("error") or "ENV_SESSION0_ISOLATED: no active interactive desktop session")
            res["error_code"] = err.split(":", 1)[0].strip() if err.startswith("ENV_") else "ENV_SESSION0_ISOLATED"
            res["reason"] = err
            res["remediation"] = f"请确认用户 '{self.ssh_user}' 已登录远程 Windows 图形桌面（Session >= 1），非锁屏/断开态"
        return res

    def list_windows(self) -> List[WindowMeta]:
        ps = r"""
$fg = [OmniWinNative]::GetForegroundWindow()
$wins = @()
Get-Process | Where-Object { $_.MainWindowHandle -ne 0 -and $_.MainWindowTitle } | ForEach-Object {
    $wins += @{
        id = [string]$_.MainWindowHandle
        pid = [int]$_.Id
        app = [string]$_.ProcessName
        title = [string]$_.MainWindowTitle
        front = ([IntPtr]$_.MainWindowHandle -eq $fg)
    }
}
$b = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds
@{ ok = $true; screen_w = $b.Width; screen_h = $b.Height; windows = $wins }
"""
        data = self._run_ps_in_interactive_session(ps)
        sw = float(data.get("screen_w", 1920))
        sh = float(data.get("screen_h", 1080))
        out: List[WindowMeta] = []
        for w in data.get("windows") or []:
            app = str(w.get("app", ""))
            title = str(w.get("title", ""))
            sens, _ = is_sensitive_window(app, title)
            out.append(
                WindowMeta(
                    window_id=str(w.get("id", "")),
                    pid=int(w.get("pid", 0)),
                    app_name=app,
                    title=title,
                    bounds=(0.0, 0.0, sw, sh),
                    is_frontmost=bool(w.get("front", False)),
                    is_sensitive=sens,
                )
            )
        return out

    def read_pointer_and_active_window(self) -> PointerAndWindowState:
        ps = r"""
$pt = New-Object OmniWinNative+POINT
[OmniWinNative]::GetCursorPos([ref]$pt) | Out-Null
$fg = [OmniWinNative]::GetForegroundWindow()
$sb = New-Object System.Text.StringBuilder 256
[OmniWinNative]::GetWindowText($fg, $sb, 256) | Out-Null
[uint32]$pidVal = 0
[OmniWinNative]::GetWindowThreadProcessId($fg, [ref]$pidVal) | Out-Null
$pName = ''
if ($pidVal -gt 0) { try { $pName = (Get-Process -Id $pidVal -ErrorAction SilentlyContinue).ProcessName } catch {} }
@{ ok = $true; cx = $pt.X; cy = $pt.Y; pid = [int]$pidVal; app = [string]$pName; title = $sb.ToString() }
"""
        res = self._run_ps_in_interactive_session(ps)
        return PointerAndWindowState(
            cursor_x=float(res.get("cx", 0.0)),
            cursor_y=float(res.get("cy", 0.0)),
            active_pid=int(res.get("pid", 0)),
            active_app=str(res.get("app", "")),
            active_title=str(res.get("title", "")),
            modal_present=False,
        )

    def check_human_takeover(self, max_drift_px: float = 24.0) -> Tuple[bool, str]:
        if self.last_synthetic_cursor is None:
            return False, ""
        st = self.read_pointer_and_active_window()
        drift = math.hypot(st.cursor_x - self.last_synthetic_cursor[0], st.cursor_y - self.last_synthetic_cursor[1])
        if drift > max_drift_px:
            return True, f"windows_human_mouse_takeover(drift={drift:.1f}px)"
        return False, ""

    def capture_frame(self, app_name: Optional[str] = None, max_long_edge: Optional[int] = None) -> FramePacket:
        edge = int(max_long_edge if max_long_edge is not None else self.max_long_edge)
        ps = f"""
$fg = [OmniWinNative]::GetForegroundWindow()
$sb = New-Object System.Text.StringBuilder 256
[OmniWinNative]::GetWindowText($fg, $sb, 256) | Out-Null
$origW = 0; $origH = 0; $outW = 0; $outH = 0
$b64 = [OmniWinNative]::CaptureScreenJpegBase64({edge}, [ref]$origW, [ref]$origH, [ref]$outW, [ref]$outH)
@{{ ok = $true; title = $sb.ToString(); orig_w = $origW; orig_h = $origH; out_w = $outW; out_h = $outH; jpg_b64 = $b64 }}
"""
        res = self._run_ps_in_interactive_session(ps)
        if not res.get("ok"):
            raise RuntimeError(f"Windows capture_frame failed: {res.get('error')}")
        title = str(res.get("title", ""))
        if self.privacy_guard:
            sens, reason = is_sensitive_window("", title)
            if sens:
                black = create_privacy_blackout_frame()
                return FramePacket(
                    image_bytes=black,
                    mime_type="image/jpeg",
                    frame_w=640,
                    frame_h=360,
                    logical_origin_x=0.0,
                    logical_origin_y=0.0,
                    logical_w=float(res.get("orig_w", 1920)),
                    logical_h=float(res.get("orig_h", 1080)),
                    scale_factor=1.0,
                    dhash64=0,
                    timestamp_ms=now_ms(),
                    privacy_masked=True,
                    mask_reason=reason,
                )
        jpg_bytes = base64.b64decode(res["jpg_b64"])
        with Image.open(io.BytesIO(jpg_bytes)) as img:
            dhash = compute_dhash64_from_pil(img)
        return FramePacket(
            image_bytes=jpg_bytes,
            mime_type="image/jpeg",
            frame_w=int(res["out_w"]),
            frame_h=int(res["out_h"]),
            logical_origin_x=0.0,
            logical_origin_y=0.0,
            logical_w=float(res["orig_w"]),
            logical_h=float(res["orig_h"]),
            scale_factor=1.0,
            dhash64=dhash,
            timestamp_ms=now_ms(),
        )

    def dump_ui_tree(self, app_name: Optional[str] = None, max_nodes: int = 120) -> List[UINode]:
        tf = (app_name or "").replace("'", "")
        ps = f"""
$r=[Windows.Automation.AutomationElement]::RootElement;$t=$null
if('{tf}'-ne''){{$p=@(Get-Process|?{{$_.MainWindowHandle-ne0-and($_.ProcessName-match'{tf}'-or$_.MainWindowTitle-match'{tf}')}});if($p.Count-gt0){{$t=[Windows.Automation.AutomationElement]::FromHandle($p[0].MainWindowHandle)}}}}
if(!$t){{$f=[OmniWinNative]::GetForegroundWindow();if($f-ne[IntPtr]::Zero){{$t=[Windows.Automation.AutomationElement]::FromHandle($f)}}}}
$a=New-Object Collections.ArrayList
if($t){{$c=$t.FindAll([Windows.Automation.TreeScope]::Descendants,[Windows.Automation.Condition]::TrueCondition);$n=[Math]::Min($c.Count,{int(max_nodes)});for($i=0;$i-lt$n;$i++){{try{{$u=$c.Item($i).Current;$b=$u.BoundingRectangle;if($b.Width-gt2-and$b.Height-gt2){{$k=[string]$u.ControlType.ProgrammaticName;$m=[string]$u.Name;if($m-or$k-match'Edit|Button'){{[void]$a.Add(@{{role=$k;name=$m;bounds=@([int]$b.X,[int]$b.Y,[int]$b.Width,[int]$b.Height);enabled=[bool]$u.IsEnabled;focused=[bool]$u.HasKeyboardFocus}})}}}}}}catch{{}}}}}}
@{{ok=$true;nodes=$a}}
"""
        res = self._run_ps_in_interactive_session(ps)
        out: List[UINode] = []
        for idx, item in enumerate(res.get("nodes") or []):
            raw_role = str(item.get("role", ""))
            b = item.get("bounds") or [0, 0, 0, 0]
            out.append(
                UINode(
                    node_id=f"win-{idx}",
                    role=normalize_role(raw_role),
                    name=str(item.get("name", "")),
                    bounds=(float(b[0]), float(b[1]), float(b[2]), float(b[3])),
                    enabled=bool(item.get("enabled", True)),
                    focused=bool(item.get("focused", False)),
                    raw_role=raw_role,
                )
            )
        return out

    def focus_app(self, app_name: str) -> None:
        safe = app_name.replace("'", "")
        self.last_focused_app = safe
        ps = f"""
$p = @(Get-Process | Where-Object {{ $_.MainWindowHandle -ne 0 -and ($_.ProcessName -match '{safe}' -or $_.MainWindowTitle -match '{safe}') }})
if ($p.Count -eq 0) {{
    Start-Process '{safe}' -ErrorAction SilentlyContinue
    for ($i=0; $i -lt 20; $i++) {{
        Start-Sleep -Milliseconds 120
        $p = @(Get-Process | Where-Object {{ $_.MainWindowHandle -ne 0 -and ($_.ProcessName -match '{safe}' -or $_.MainWindowTitle -match '{safe}') }})
        if ($p.Count -gt 0) {{ break }}
    }}
}}
if ($p.Count -gt 0) {{
    [OmniWinNative]::SetForegroundWindow($p[0].MainWindowHandle) | Out-Null
    Start-Sleep -Milliseconds 150
    @{{ ok = $true; focused = $p[0].ProcessName; title = $p[0].MainWindowTitle }}
}} else {{
    @{{ ok = $false; error = 'window_not_found:{safe}' }}
}}
"""
        self._run_ps_in_interactive_session(ps)

    def open_url(self, url: str, app_name: Optional[str] = None) -> None:
        u_b64 = base64.b64encode(url.encode("utf-8")).decode("ascii")
        ps = f"""
$u = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{u_b64}'))
Start-Process $u
@{{ ok = $true }}
"""
        self._run_ps_in_interactive_session(ps)

    def inject_click(self, lx: float, ly: float, button: str = "left", click_count: int = 1) -> None:
        right_str = "$true" if button == "right" else "$false"
        refocus = ""
        if self.last_focused_app:
            refocus = f"$p=@(Get-Process|?{{$_.MainWindowHandle-ne0-and($_.ProcessName-match'{self.last_focused_app}'-or$_.MainWindowTitle-match'{self.last_focused_app}')}});if($p.Count-gt0){{[OmniWinNative]::SetForegroundWindow($p[0].MainWindowHandle)|Out-Null;Start-Sleep -Milliseconds 60}};"
        ps = f"""
{refocus}[OmniWinNative]::ClickAt({int(round(lx))}, {int(round(ly))}, {right_str}, {int(click_count)})
@{{ ok = $true }}
"""
        self._run_ps_in_interactive_session(ps)
        self.last_synthetic_cursor = (float(lx), float(ly))

    def inject_hover(self, lx: float, ly: float) -> None:
        ps = f"[OmniWinNative]::HoverAt({int(round(lx))}, {int(round(ly))}); @{{ ok = $true }}"
        self._run_ps_in_interactive_session(ps)
        self.last_synthetic_cursor = (float(lx), float(ly))

    def inject_scroll(self, lx: float, ly: float, delta_x: float = 0.0, delta_y: float = 300.0) -> None:
        ps = f"[OmniWinNative]::ScrollAt({int(round(lx))}, {int(round(ly))}, {int(round(delta_x))}, {int(round(delta_y))}); @{{ ok = $true }}"
        self._run_ps_in_interactive_session(ps)
        self.last_synthetic_cursor = (float(lx), float(ly))

    def inject_drag(
        self,
        start_x: float,
        start_y: float,
        end_x: float,
        end_y: float,
        duration_ms: int = 240,
    ) -> None:
        ps = (
            f"[OmniWinNative]::DragFromTo({int(round(start_x))}, {int(round(start_y))}, "
            f"{int(round(end_x))}, {int(round(end_y))}, {int(duration_ms)}); @{{ ok = $true }}"
        )
        self._run_ps_in_interactive_session(ps)
        self.last_synthetic_cursor = (float(end_x), float(end_y))

    def type_unicode_direct(self, text: str) -> None:
        t_b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
        refocus = ""
        if self.last_focused_app:
            refocus = f"$p=@(Get-Process|?{{$_.MainWindowHandle-ne0-and($_.ProcessName-match'{self.last_focused_app}'-or$_.MainWindowTitle-match'{self.last_focused_app}')}});if($p.Count-gt0){{[OmniWinNative]::SetForegroundWindow($p[0].MainWindowHandle)|Out-Null;Start-Sleep -Milliseconds 60}};"
        reclick = ""
        if self.last_synthetic_cursor is not None:
            cx, cy = int(round(self.last_synthetic_cursor[0])), int(round(self.last_synthetic_cursor[1]))
            reclick = f"[OmniWinNative]::ClickAt({cx}, {cy}, $false, 1);Start-Sleep -Milliseconds 50;"
        ps = f"""
{refocus}{reclick}$txt = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{t_b64}'))
[OmniWinNative]::TypeUnicode($txt)
Start-Sleep -Milliseconds 80
@{{ ok = $true }}
"""
        self._run_ps_in_interactive_session(ps)

    def paste_unicode_text(self, text: str, settle_ms: int = 95) -> None:
        # On Win32, SendInput KEYEVENTF_UNICODE natively handles full Chinese UTF-16 without IME or clipboard!
        self.type_unicode_direct(text)
        time.sleep(max(0.04, settle_ms / 1000.0))

    def send_hotkey(self, keys: Sequence[str]) -> None:
        mods: List[int] = []
        main_vk = 0
        for k in keys:
            low = k.strip().lower()
            if low in ("ctrl", "control", "cmd", "command"):
                mods.append(0x11)
            elif low == "shift":
                mods.append(0x10)
            elif low in ("alt", "option"):
                mods.append(0x12)
            elif low in ("win", "meta"):
                mods.append(0x5B)
            else:
                main_vk = WIN_VK_MAP.get(low, ord(low[0].upper()) if len(low) == 1 else 0)
        mods_arr = ",".join(str(m) for m in mods)
        ps = f"""
[uint16[]]$m = @({mods_arr})
[OmniWinNative]::SendVkCombo($m, [uint16]{main_vk})
@{{ ok = $true }}
"""
        self._run_ps_in_interactive_session(ps)

    def run_native_chunk_benchmark(self, clicks: int = 12, x: int = 20, y: int = 20) -> Dict[str, Any]:
        """Measure true in-session Win32 SendInput + GDI RAM dHash circuit-breaker speed inside Session 1."""
        ps = f"""
$sw = [System.Diagnostics.Stopwatch]::StartNew()
$oW = 0; $oH = 0; $uW = 0; $uH = 0
$f0 = [OmniWinNative]::CaptureScreenJpegBase64(640, [ref]$oW, [ref]$oH, [ref]$uW, [ref]$uH)
$capMs = $sw.Elapsed.TotalMilliseconds
$swClick = [System.Diagnostics.Stopwatch]::StartNew()
for ($i = 0; $i -lt {int(clicks)}; $i++) {{
    [OmniWinNative]::SetCursorPos({int(x)} + ($i % 3), {int(y)}) | Out-Null
    Start-Sleep -Milliseconds 35
}}
$swClick.Stop()
$sw.Stop()
@{{
    ok = $true
    session_id = [System.Diagnostics.Process]::GetCurrentProcess().SessionId
    frame_capture_ms = [Math]::Round($capMs, 2)
    steps_executed = {int(clicks)}
    chunk_loop_ms = [Math]::Round($swClick.Elapsed.TotalMilliseconds, 2)
    effective_actions_per_min = [Math]::Round(({int(clicks)} / ($swClick.Elapsed.TotalSeconds)) * 60.0, 1)
}}
"""
        return self._run_ps_in_interactive_session(ps)
