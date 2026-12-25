#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""macOS High-Speed Native UI Driver (Quartz RAM Capture + <2ms CGEventPost + HID Takeover Sensor).

Key properties for 8GB M2 Mac:
  - 0-byte disk churn during frame capture (`CGWindowListCreateImage` -> `PIL.Image` -> RAM `BytesIO`).
  - Exact Retina 2x / multi-display logical-to-pixel ratio calculation (`logical_w / raw_px_w`).
  - `< 2 ms` mouse click/move/scroll via `Quartz.CGEventPost`.
  - Physical hardware mouse takeover detection via `CGEventSourceSecondsSinceLastEventType(HIDSystemState)`.
  - Secret text injection via `CGEventKeyboardSetUnicodeString` (bypasses Chinese IME AND never touches NSPasteboard).
  - Non-secret Chinese/Unicode text via clipboard backup -> `pbcopy` -> `Cmd+V` -> 90ms settle -> clipboard restore.
"""

from __future__ import annotations

import base64
import io
import json
import math
import os
import platform as _platform
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from PIL import Image

from protocol import (
    FramePacket,
    OCRBox,
    PointerAndWindowState,
    UINode,
    WindowMeta,
    compute_dhash64_from_pil,
    create_privacy_blackout_frame,
    encode_prepared_to_ram,
    encode_pil_to_ram,
    is_sensitive_window,
    normalize_role,
    now_ms,
    redact_password_boxes_on_pil,
    resize_pil_for_ram,
)

try:
    import AppKit
    import ApplicationServices as AX
    import Quartz
    HAS_QUARTZ = True
    HAS_NATIVE_AX = True
except ImportError:
    try:
        import Quartz
        HAS_QUARTZ = True
    except ImportError:
        Quartz = None  # type: ignore
        HAS_QUARTZ = False
    AppKit = None  # type: ignore
    AX = None  # type: ignore
    HAS_NATIVE_AX = False

try:
    import Foundation
    import Vision
    HAS_VISION_OCR = True
except ImportError:
    Foundation = None  # type: ignore
    Vision = None  # type: ignore
    HAS_VISION_OCR = False

# macOS virtual keycodes for common keys
MAC_KEYCODES: Dict[str, int] = {
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9,
    "b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17, "1": 18, "2": 19,
    "3": 20, "4": 21, "6": 22, "5": 23, "=": 24, "9": 25, "7": 26, "-": 27, "8": 28,
    "0": 29, "]": 30, "o": 31, "u": 32, "[": 33, "i": 34, "p": 35, "enter": 36,
    "return": 36, "l": 37, "j": 38, "'": 39, "k": 40, ";": 41, "\\": 42, ",": 43,
    "/": 44, "n": 45, "m": 46, ".": 47, "tab": 48, "space": 49, "escape": 53, "esc": 53,
    "backspace": 51, "delete": 117, "up": 126, "down": 125, "left": 123, "right": 124,
}


_MACOS_APP_SYNONYM_GROUPS: Tuple[Tuple[str, ...], ...] = (
    ("wechat", "微信", "weixin"),
    ("calculator", "计算器"),
    ("finder", "访达"),
    ("notes", "备忘录"),
    ("terminal", "终端"),
    ("system settings", "system preferences", "系统设置", "系统偏好设置"),
    ("preview", "预览"),
    ("activity monitor", "活动监视器"),
    ("calendar", "日历"),
    ("mail", "邮件"),
    ("safari", "safari浏览器"),
    ("google chrome", "chrome", "谷歌浏览器"),
    ("tabbit", "tabbit browser", "页问浏览器", "页问"),
    ("microsoft edge", "edge", "微软浏览器"),
    ("arc", "arc browser"),
    ("firefox", "火狐", "火狐浏览器"),
    ("brave", "brave browser"),
    ("dingtalk", "钉钉"),
    ("feishu", "lark", "飞书"),
    ("wecom", "wxwork", "企业微信"),
)


def expand_macos_app_aliases(app_name: Optional[str]) -> Tuple[str, ...]:
    raw = (app_name or "").strip().lower()
    if not raw:
        return ()
    out = [raw]
    exact = next((grp for grp in _MACOS_APP_SYNONYM_GROUPS if raw in grp), None)
    for grp in _MACOS_APP_SYNONYM_GROUPS:
        if grp == exact or (exact is None and any(g in raw for g in grp)):
            for item in grp:
                if item not in out:
                    out.append(item)
    return tuple(out)


def classify_empty_capture_error(screen_recording_granted: bool, screen_locked: bool = False) -> RuntimeError:
    """Map an empty `CGWindowListCreateImage` result to a precise, actionable error.

    Kept as a pure function so it is unit-testable on non-macOS CI runners where Quartz is absent.
    Distinguishes 3 mutually exclusive root causes:
      1) `screen_locked=True` -> `ENV_MACOS_SCREEN_LOCKED` (unlock display; NEVER tell user to reboot!)
      2) `screen_recording_granted=True` -> `ENV_SCREENCAPTURE_STALLED` (ScreenCaptureKit proxy wedged)
      3) `screen_recording_granted=False` -> `ENV_SCREEN_RECORDING_DENIED` (missing TCC grant)
    """
    if screen_locked:
        return RuntimeError(
            "ENV_MACOS_SCREEN_LOCKED: CGWindowListCreateImage returned an empty image because the macOS "
            "display session is locked (CGSSessionScreenIsLocked=True). Unlock the screen and retry."
        )
    if screen_recording_granted:
        return RuntimeError(
            "ENV_SCREENCAPTURE_STALLED: CGWindowListCreateImage returned an empty image while screen "
            "recording IS granted — the macOS ScreenCaptureKit proxy has stalled for this login session. "
            "Recovery: log out / reboot (a process restart does not clear it). "
            "Verify quickly with `screencapture -x /tmp/probe.png`, which uses a different capture path."
        )
    return RuntimeError(
        "ENV_SCREEN_RECORDING_DENIED: CGWindowListCreateImage returned an empty image and the screen "
        "recording grant is missing. Grant 系统设置 → 隐私与安全性 → 屏幕录制 to the host app, then retry."
    )


def _within_ax_budget(elapsed: float, count: int, limit: int, cold: bool) -> bool:
    if elapsed <= .22:
        return True
    if count < 8:
        return elapsed < 1.45
    return cold and elapsed < .85 and count < min(limit, 48)


class MacOSDriver:
    platform_name = "macos"

    def __init__(
        self,
        privacy_guard: bool = True,
        max_long_edge: int = 1280,
        background_mode: bool = False,
        background_target_app: Optional[str] = None,
        atomic_restore_fallback: bool = False,
        hid_idle_threshold_sec: float = 1.5,
        hid_idle_max_wait_sec: float = 6.0,
    ) -> None:
        self.privacy_guard = privacy_guard
        self.max_long_edge = max_long_edge
        self.background_mode = bool(background_mode)
        self.strict_background = False
        self._bound_window = None
        self.last_ax_action = ""
        self.last_ax_error = ""
        self.last_ax_attempted = False
        self.background_target_app: Optional[str] = (background_target_app or "").strip() or None
        self.atomic_restore_fallback = bool(atomic_restore_fallback)
        self.hid_idle_threshold_sec = max(0.0, float(hid_idle_threshold_sec))
        self.hid_idle_max_wait_sec = max(0.0, float(hid_idle_max_wait_sec))
        self.last_synthetic_cursor: Optional[Tuple[float, float]] = None
        self.last_synthetic_ts: float = 0.0
        self._ocr_cache_ts: float = 0.0
        self._ocr_cache_app: Optional[str] = None
        self._ocr_cache_data: Optional[Tuple[List[Any], Any, float, float, float, float]] = None
        self._ocr_cache_map: Dict[Tuple[Any, ...], Tuple[float, Tuple[List[Any], Any, float, float, float, float]]] = {}
        self._ax_element_cache: Dict[str, Any] = {}
        self._use_host_capture_bridge: bool = False
        self._capture_route_checked = False
        self._use_screencapture_cli_fallback: bool = (
            os.environ.get("OMNI_MACOS_CAPTURE_ENGINE", "").strip().lower() == "screencapture"
        )
        self._screen_capture_mode: str = (
            "screencapture_cli_fallback" if self._use_screencapture_cli_fallback else "quartz_direct"
        )
        # Bootstrap the WindowServer connection without a Dock icon.
        if AppKit is not None and threading.current_thread() is threading.main_thread():
            try:
                ns_app = AppKit.NSApplication.sharedApplication()
                if ns_app is not None and hasattr(AppKit, "NSApplicationActivationPolicyProhibited"):
                    ns_app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyProhibited)
            except Exception:
                pass

    def invalidate_ocr_cache(self) -> None:
        self._ocr_cache_ts = 0.0
        self._ocr_cache_data = None
        self._ocr_cache_map.clear()

    def _host_bridge_socket_path(self) -> Optional[str]:
        """Locate the local 0600 AF_UNIX host capture bridge exposed by OmniPilot.app (macOS 14-26.5 Tahoe)."""
        cands = []
        env_p = (os.environ.get("OMNI_HOST_CAPTURE_SOCK") or "").strip()
        if env_p:
            cands.append(env_p)
        if hasattr(os, "getuid"):
            cands.append(f"/tmp/omni-ui-pilot-host-{os.getuid()}.sock")
        my_uid = os.getuid() if hasattr(os, "getuid") else None
        for p in cands:
            try:
                st = os.stat(p)
                if my_uid is not None and st.st_uid != my_uid:
                    continue
                return p
            except OSError:
                continue
        return None

    def _host_bridge_rpc(self, payload: Dict[str, Any], timeout: float = 4.5) -> Optional[Dict[str, Any]]:
        sock_path = self._host_bridge_socket_path()
        if not sock_path:
            return None
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.settimeout(timeout)
            s.connect(sock_path)
            wire = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
            s.sendall(wire)
            chunks: List[bytes] = []
            while True:
                b = s.recv(65536)
                if not b:
                    break
                chunks.append(b)
                if b"\n" in b:
                    break
            raw = b"".join(chunks).decode("utf-8", errors="ignore").strip()
            if not raw:
                return None
            return json.loads(raw.splitlines()[0])
        except Exception:
            return None
        finally:
            try:
                s.close()
            except Exception:
                pass

    def _select_host_bridge(self, direct_allowed: bool) -> bool:
        """Prefer the authorized host on modern macOS even when preflight says yes.

        Preflight describes permission only. The deprecated Quartz XPC call can
        still block for 30 seconds on the first frame. Never probe on every ROI.
        """
        self._capture_route_checked = True
        engine = os.environ.get("OMNI_MACOS_CAPTURE_ENGINE", "").strip().lower()
        major = _platform.mac_ver()[0].split(".")[0]
        modern = major.isdigit() and int(major) >= 15
        self._use_host_capture_bridge = False
        if direct_allowed and (engine in ("quartz", "quartz_direct", "screencapture")
                               or not (modern or os.environ.get("OMNI_HOST_CAPTURE_SOCK"))):
            return False
        ping = self._host_bridge_rpc({"op": "ping"}, timeout=0.45 if direct_allowed else 1.5)
        self._use_host_capture_bridge = bool(
            ping and ping.get("ok") and ping.get("app_scr") and ping.get("sck_available", True)
        )
        if self._use_host_capture_bridge:
            self._screen_capture_mode = "host_app_sck_bridge"
        return self._use_host_capture_bridge

    def _png_bytes_to_cgimage(self, png_bytes: bytes) -> Any:
        if not HAS_QUARTZ or Quartz is None or not png_bytes:
            return None
        try:
            src = Quartz.CGImageSourceCreateWithData(png_bytes, None)
            if src is None:
                return None
            return Quartz.CGImageSourceCreateImageAtIndex(src, 0, None)
        except Exception:
            return None

    def _capture_cgimage_via_host_bridge(
        self,
        window_id: int = 0,
        bounds: Optional[Tuple[float, float, float, float]] = None,
        mode: str = "window",
    ) -> Any:
        req: Dict[str, Any] = {
            "op": "capture",
            "window_id": int(window_id or 0),
            "mode": mode if mode in ("window", "screen") else ("window" if window_id else "screen"),
        }
        if bounds is not None and len(bounds) == 4:
            req["x"], req["y"], req["w"], req["h"] = (
                float(bounds[0]),
                float(bounds[1]),
                float(bounds[2]),
                float(bounds[3]),
            )
        resp = self._host_bridge_rpc(req, timeout=5.0)
        if not resp or not resp.get("ok"):
            return None
        b64 = str(resp.get("png_b64") or "")
        if not b64:
            return None
        try:
            png_bytes = base64.b64decode(b64)
        except Exception:
            return None
        cg = self._png_bytes_to_cgimage(png_bytes)
        if cg is not None and Quartz.CGImageGetWidth(cg) > 0:
            self._use_host_capture_bridge = True
            self._screen_capture_mode = "host_app_sck_bridge"
            return cg
        return None

    def _capture_cgimage_via_screencapture_cli(
        self,
        window_id: int = 0,
        bounds: Optional[Tuple[float, float, float, float]] = None,
        mode: str = "window",
    ) -> Any:
        """Fast (~250 ms) Apple-signed `screencapture` fallback when deprecated `CGWindowListCreateImage` stalls 30s on macOS 15+."""
        if not HAS_QUARTZ or Quartz is None:
            return None
        tmp_path = ""
        try:
            fd, tmp_path = tempfile.mkstemp(prefix="omni_sc_", suffix=".png")
            os.close(fd)
            os.chmod(tmp_path, 0o600)
            cmd = ["screencapture", "-x", "-t", "png"]
            if mode == "window" and int(window_id or 0) > 0:
                cmd.extend(["-o", "-l", str(int(window_id))])
            elif bounds is not None and len(bounds) == 4:
                bx, by, bw, bh = bounds
                cmd.append(f"-R{int(round(bx))},{int(round(by))},{max(1, int(round(bw)))},{max(1, int(round(bh)))}")
            cmd.append(tmp_path)
            proc = subprocess.run(cmd, capture_output=True, timeout=6.0, check=False)
            if proc.returncode != 0 or not os.path.exists(tmp_path):
                return None
            with open(tmp_path, "rb") as fh:
                png_bytes = fh.read()
            if not png_bytes:
                return None
            cg = self._png_bytes_to_cgimage(png_bytes)
            if cg is not None and Quartz.CGImageGetWidth(cg) > 0:
                self._screen_capture_mode = "screencapture_cli_fallback"
                return cg
            return None
        except Exception:
            return None
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def _quartz_window_list_create_image(self, rect: Any, list_opt: Any, wid: int, img_opt: Any) -> Any:
        """Wrapper around `CGWindowListCreateImage` that auto-trips fast `screencapture` fallback on macOS 15+ 30s XPC stalls."""
        t0 = time.perf_counter()
        cg = Quartz.CGWindowListCreateImage(rect, list_opt, wid, img_opt)
        if (time.perf_counter() - t0) >= 4.0:
            self._use_screencapture_cli_fallback = True
            self._screen_capture_mode = "screencapture_cli_fallback"
        return cg

    def _probe_real_quartz_capture(self) -> bool:
        """Fallback probe when CGPreflightScreenCaptureAccess() returns a stale False on modern macOS."""
        if not HAS_QUARTZ or Quartz is None:
            return False
        try:
            my_pid = os.getpid()
            raw_list = Quartz.CGWindowListCopyWindowInfo(
                Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
                Quartz.kCGNullWindowID,
            ) or []
            foreign_named = [
                w for w in raw_list
                if int(w.get("kCGWindowLayer", 0)) == 0
                and int(w.get("kCGWindowOwnerPID", 0)) != my_pid
                and str(w.get("kCGWindowName", "") or "").strip()
            ]
            if not foreign_named:
                return False
            sample = foreign_named[0]
            wid = int(sample.get("kCGWindowNumber", 0))
            bd = sample.get("kCGWindowBounds") or {}
            bw = float(bd.get("Width", 0.0))
            bh = float(bd.get("Height", 0.0))
            if wid <= 0 or bw < 20 or bh < 20:
                return False
            img = Quartz.CGWindowListCreateImage(
                Quartz.CGRectMake(float(bd.get("X", 0.0)), float(bd.get("Y", 0.0)), min(64.0, bw), min(64.0, bh)),
                Quartz.kCGWindowListOptionIncludingWindow,
                wid,
                Quartz.kCGWindowImageBoundsIgnoreFraming,
            )
            return bool(img is not None and Quartz.CGImageGetWidth(img) > 0)
        except Exception:
            return False

    def doctor(self) -> Dict[str, Any]:
        ax_ok = False
        front_app = ""
        if HAS_NATIVE_AX and AX is not None:
            try:
                ax_ok = bool(AX.AXIsProcessTrusted())
            except Exception:
                ax_ok = False
        if HAS_NATIVE_AX:
            try:
                _, rt_name = self._realtime_frontmost_pid_and_name()
                if rt_name:
                    front_app = rt_name
            except Exception:
                pass
        if not front_app and AppKit is not None:
            try:
                fa = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
                if fa is not None:
                    front_app = str(fa.localizedName() or "")
            except Exception:
                pass
        if not front_app:
            try:
                proc = subprocess.run(
                    [
                        "osascript", "-e",
                        'tell application "System Events" to get name of first application process whose frontmost is true',
                    ],
                    capture_output=True,
                    text=True,
                    timeout=3,
                )
                if proc.returncode == 0:
                    front_app = proc.stdout.strip()
                    if not HAS_NATIVE_AX:
                        ax_ok = True
            except Exception:
                pass

        screen_ok = False
        screen_locked = False
        scale_factor = 1.0
        capture_mode = "denied"
        if HAS_QUARTZ:
            sess = Quartz.CGSessionCopyCurrentDictionary() or {}
            screen_locked = bool(sess.get("CGSSessionScreenIsLocked", False))
            if not screen_locked and "kCGSSessionOnConsoleKey" in sess and not bool(sess.get("kCGSSessionOnConsoleKey", True)):
                screen_locked = True
            _sim_lock = os.environ.get("OMNI_SIMULATE_SCREEN_LOCKED", "").strip().lower()
            if _sim_lock in ("1", "true", "yes"):
                screen_locked = True
            elif _sim_lock in ("0", "false", "no"):
                screen_locked = False
            preflight = getattr(Quartz, "CGPreflightScreenCaptureAccess", None)
            if callable(preflight):
                screen_ok = bool(preflight())
                if screen_ok:
                    capture_mode = "quartz_direct"
            try:
                did = Quartz.CGMainDisplayID()
                mode = Quartz.CGDisplayCopyDisplayMode(did)
                if mode is not None:
                    lw = float(Quartz.CGDisplayModeGetWidth(mode) or 0)
                    pw = float(Quartz.CGDisplayModeGetPixelWidth(mode) or 0)
                    if lw > 0 and pw > 0:
                        scale_factor = round(pw / lw, 2)
            except Exception:
                scale_factor = 2.0
            if not callable(preflight):
                img = Quartz.CGWindowListCreateImage(
                    Quartz.CGRectMake(0, 0, 64, 64),
                    Quartz.kCGWindowListOptionOnScreenOnly,
                    Quartz.kCGNullWindowID,
                    Quartz.kCGWindowImageDefault,
                )
                if img is not None and Quartz.CGImageGetWidth(img) > 0:
                    scale_factor = round(Quartz.CGImageGetWidth(img) / 64.0, 2)
                    screen_ok = True
                    capture_mode = "quartz_direct"

            if not screen_locked:
                if self._select_host_bridge(screen_ok):
                    screen_ok = True
                    capture_mode = "host_app_sck_bridge"
                elif not screen_ok and self._probe_real_quartz_capture():
                    screen_ok = True
                    capture_mode = "quartz_real_probe"
                elif screen_ok and self._use_screencapture_cli_fallback:
                    capture_mode = "screencapture_cli_fallback"
            self._screen_capture_mode = capture_mode

        reason = "ok"
        if screen_locked:
            reason = "ENV_MACOS_SCREEN_LOCKED: unlock screen for desktop GUI automation"
        elif not screen_ok:
            mac_ver = _platform.mac_ver()[0] or ""
            major = int(mac_ver.split(".")[0]) if mac_ver and mac_ver.split(".")[0].isdigit() else 0
            if major >= 26:
                reason = (
                    "ENV_SCREEN_RECORDING_DENIED: macOS 26+ blocks unbundled child Python ScreenCapture; "
                    "grant Screen Recording to OmniPilot.app (or host app) and keep OmniPilot.app ScreenCaptureKit bridge running"
                )
            else:
                reason = "ENV_SCREEN_RECORDING_DENIED: grant Screen Recording permission in System Settings"
        elif not ax_ok:
            reason = "ENV_ACCESSIBILITY_DENIED: grant Accessibility permission in System Settings"

        return {
            "platform": "macos",
            "ready": bool(HAS_QUARTZ and ax_ok and screen_ok and not screen_locked),
            "has_quartz": HAS_QUARTZ,
            "accessibility_authorized": ax_ok,
            "screen_recording_authorized": screen_ok,
            "screen_capture_mode": capture_mode,
            "host_bridge_active": capture_mode == "host_app_sck_bridge",
            "screen_locked": screen_locked,
            "reason": reason,
            "detected_retina_scale": scale_factor,
            "frontmost_app": front_app,
            "python_realpath": os.path.realpath(sys.executable),
            "zero_disk_ram_capture": HAS_QUARTZ,
        }

    def list_windows(self) -> List[WindowMeta]:
        if not HAS_QUARTZ:
            return []
        # When running under macOS 26+ host-bridge mode (or direct preflight == False), ask OmniPilot.app
        # for the window list so foreign window titles (kCGWindowName) are never redacted by TCC!
        preflight = getattr(Quartz, "CGPreflightScreenCaptureAccess", None)
        need_bridge_list = self._use_host_capture_bridge or (callable(preflight) and not bool(preflight()))
        if need_bridge_list:
            br = self._host_bridge_rpc({"op": "list-windows"}, timeout=2.0)
            if br and br.get("ok") and isinstance(br.get("windows"), list):
                out_b: List[WindowMeta] = []
                front_owner_b: Optional[str] = None
                for w in br["windows"]:
                    if int(w.get("layer", 0)) != 0:
                        continue
                    owner = str(w.get("app", "") or "")
                    title = str(w.get("title", "") or "")
                    bx, by = float(w.get("x", 0.0)), float(w.get("y", 0.0))
                    bw, bh = float(w.get("w", 0.0)), float(w.get("h", 0.0))
                    if bw < 40 or bh < 40:
                        continue
                    if front_owner_b is None and owner:
                        front_owner_b = owner
                    wid = str(w.get("wid", ""))
                    pid = int(w.get("pid", 0))
                    sens, _ = is_sensitive_window(owner, title)
                    out_b.append(
                        WindowMeta(
                            window_id=wid,
                            pid=pid,
                            app_name=owner,
                            title=title,
                            bounds=(bx, by, bw, bh),
                            is_frontmost=(front_owner_b is not None and owner == front_owner_b),
                            is_sensitive=sens,
                        )
                    )
                if out_b:
                    return out_b

        # CGWindowListCopyWindowInfo returns windows in strict front-to-back z-order (<0.5ms, 0 subprocess spawn!)
        raw_list = Quartz.CGWindowListCopyWindowInfo(
            Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
            Quartz.kCGNullWindowID,
        )
        out: List[WindowMeta] = []
        front_owner: Optional[str] = None
        for w in raw_list or []:
            layer = int(w.get("kCGWindowLayer", 0))
            if layer != 0:
                continue
            owner = str(w.get("kCGWindowOwnerName", "") or "")
            title = str(w.get("kCGWindowName", "") or "")
            bounds_dict = w.get("kCGWindowBounds") or {}
            bx = float(bounds_dict.get("X", 0.0))
            by = float(bounds_dict.get("Y", 0.0))
            bw = float(bounds_dict.get("Width", 0.0))
            bh = float(bounds_dict.get("Height", 0.0))
            if bw < 40 or bh < 40:
                continue
            if front_owner is None and owner:
                front_owner = owner
            wid = str(w.get("kCGWindowNumber", ""))
            pid = int(w.get("kCGWindowOwnerPID", 0))
            sens, _ = is_sensitive_window(owner, title)
            out.append(
                WindowMeta(
                    window_id=wid,
                    pid=pid,
                    app_name=owner,
                    title=title,
                    bounds=(bx, by, bw, bh),
                    is_frontmost=(front_owner is not None and owner == front_owner),
                    is_sensitive=sens,
                )
            )
        return out

    def _get_frontmost_app_name(self) -> str:
        try:
            proc = subprocess.run(
                [
                    "osascript", "-e",
                    'tell application "System Events" to get name of first application process whose frontmost is true',
                ],
                capture_output=True,
                text=True,
                timeout=2.5,
            )
            return proc.stdout.strip() if proc.returncode == 0 else ""
        except Exception:
            return ""

    def read_pointer_and_active_window(self) -> PointerAndWindowState:
        cx, cy = 0.0, 0.0
        hid_idle: Optional[float] = None
        if HAS_QUARTZ:
            ev = Quartz.CGEventCreate(None)
            loc = Quartz.CGEventGetLocation(ev)
            cx, cy = round(float(loc.x), 2), round(float(loc.y), 2)
            hid_idle = float(
                Quartz.CGEventSourceSecondsSinceLastEventType(
                    Quartz.kCGEventSourceStateHIDSystemState,
                    Quartz.kCGEventMouseMoved,
                )
            )
        wins = self.list_windows()
        active_pid = 0
        active_app = ""
        active_title = ""
        for w in wins:
            if w.is_frontmost:
                active_pid = w.pid
                active_app = w.app_name
                active_title = w.title
                break
        if not active_app and wins:
            active_pid = wins[0].pid
            active_app = wins[0].app_name
            active_title = wins[0].title
        return PointerAndWindowState(
            cursor_x=cx,
            cursor_y=cy,
            active_pid=active_pid,
            active_app=active_app,
            active_title=active_title,
            modal_present=False,
            hid_mouse_idle_sec=hid_idle,
        )

    def wait_for_human_idle(self, min_idle_sec: float = 1.8, timeout_sec: float = 10.0) -> bool:
        """Politely wait for physical mouse/trackpad to settle before starting desktop automation."""
        if self.background_mode or not HAS_QUARTZ or min_idle_sec <= 0:
            return True
        deadline = time.time() + timeout_sec
        while time.time() < deadline:
            hid_idle = float(
                Quartz.CGEventSourceSecondsSinceLastEventType(
                    Quartz.kCGEventSourceStateHIDSystemState,
                    Quartz.kCGEventMouseMoved,
                )
            )
            if hid_idle >= min_idle_sec:
                return True
            time.sleep(0.25)
        return False

    def reset_takeover_baseline(self) -> None:
        """Clear previous session/chunk synthetic cursor baseline so user mouse moves between tasks NEVER false-trigger takeover!"""
        self.last_synthetic_cursor = None
        self.last_synthetic_ts = 0.0

    def check_human_takeover(self, max_drift_px: float = 22.0) -> Tuple[bool, str]:
        """Hardware-grade <2ms human mouse override check (disabled in background_mode where real pointer stays user's)."""
        if self.background_mode or self.last_synthetic_cursor is None or not HAS_QUARTZ:
            return False, ""
        elapsed_since_synth = max(0.001, time.time() - self.last_synthetic_ts)
        # Stale synthetic cursor from >2.2s ago (across VLM thinking rounds or previous tasks) is no longer an active burst
        if elapsed_since_synth > 2.2:
            self.last_synthetic_cursor = None
            return False, ""
        ev = Quartz.CGEventCreate(None)
        loc = Quartz.CGEventGetLocation(ev)
        drift = math.hypot(float(loc.x) - self.last_synthetic_cursor[0], float(loc.y) - self.last_synthetic_cursor[1])
        hid_idle = float(
            Quartz.CGEventSourceSecondsSinceLastEventType(
                Quartz.kCGEventSourceStateHIDSystemState,
                Quartz.kCGEventMouseMoved,
            )
        )
        # Trigger takeover ONLY if cursor drifted AND physical HID moved DURING our active synthetic burst
        if drift > max_drift_px and hid_idle < (elapsed_since_synth + 0.08):
            return True, f"human_mouse_takeover(drift={drift:.1f}px,hid_idle={hid_idle:.3f}s)"
        return False, ""

    def read_hid_idle_seconds(self) -> Dict[str, float]:
        """Read 5-channel physical HID idle durations (KeyDown, MouseMoved, LeftClick, RightClick, Scroll).

        Essential before borrowing a ~100ms atomic foreground lease on non-AX Qt apps: checking mouse alone
        misses active keyboard typing when the pointer is stationary.
        """
        if not HAS_QUARTZ:
            return {
                "key_down": 999.0,
                "mouse_move": 999.0,
                "left_click": 999.0,
                "right_click": 999.0,
                "scroll": 999.0,
                "min_idle_sec": 999.0,
            }
        channels = {
            "key_down": Quartz.kCGEventKeyDown,
            "key_up": Quartz.kCGEventKeyUp,
            "flags_changed": Quartz.kCGEventFlagsChanged,
            "mouse_move": Quartz.kCGEventMouseMoved,
            "left_click": Quartz.kCGEventLeftMouseDown,
            "right_click": Quartz.kCGEventRightMouseDown,
            "scroll": Quartz.kCGEventScrollWheel,
        }
        out: Dict[str, float] = {}
        for name, ev_type in channels.items():
            out[name] = round(
                max(
                    0.0,
                    float(
                        Quartz.CGEventSourceSecondsSinceLastEventType(
                            Quartz.kCGEventSourceStateHIDSystemState,
                            ev_type,
                        )
                    ),
                ),
                3,
            )
        out["min_idle_sec"] = min(out.values())
        return out

    def wait_for_input_gap(
        self,
        action_kind: str = "system_input",
        quiet_for_sec: Optional[float] = None,
        max_wait_sec: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Per-action split quiet-gap wait (`keyboard`-only for show/activate vs `all` HID for system_input)."""
        from cua_hardening import DEFAULT_INPUT_GAPS, InputGapSpec, wait_for_split_input_gap

        base = DEFAULT_INPUT_GAPS.get(action_kind, DEFAULT_INPUT_GAPS["system_input"])
        override = InputGapSpec(
            quiet_for_sec=base.quiet_for_sec if quiet_for_sec is None else max(0.0, float(quiet_for_sec)),
            max_wait_sec=base.max_wait_sec if max_wait_sec is None else max(0.0, float(max_wait_sec)),
            events=base.events,
        )
        return wait_for_split_input_gap(self.read_hid_idle_seconds, action_kind=action_kind, spec_override=override)

    def get_bundle_id_for_pid(self, pid: int) -> str:
        """Resolve macOS CFBundleIdentifier for a running PID (empty string if unavailable)."""
        if pid <= 0 or AppKit is None:
            return ""
        try:
            app_obj = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(int(pid))
            if app_obj is not None:
                bid = app_obj.bundleIdentifier()
                if bid:
                    return str(bid)
        except Exception:
            pass
        return ""

    def get_window_bounds_by_id(self, window_id: str) -> Optional[Tuple[float, float, float, float]]:
        wid = str(window_id or "").strip()
        if not wid:
            return None
        for w in self.list_windows():
            if str(w.window_id) == wid:
                return w.bounds
        return None

    def check_point_obscured(self, lx: float, ly: float, target_window_id: str, target_pid: int) -> Tuple[bool, str]:
        """Check whether another opaque window covers `(lx, ly)` ahead of `target_window_id`."""
        if not HAS_QUARTZ or not target_window_id:
            return False, ""
        try:
            raw_list = Quartz.CGWindowListCopyWindowInfo(
                Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
                Quartz.kCGNullWindowID,
            ) or []
        except Exception:
            return False, ""
        from cua_hardening import WindowGeometryGuard

        return WindowGeometryGuard.check_point_obscured(
            lx=lx,
            ly=ly,
            target_window_id=str(target_window_id),
            target_pid=int(target_pid or 0),
            front_to_back_windows=list(raw_list),
        )

    def wait_for_user_hid_idle(
        self,
        min_idle_sec: Optional[float] = None,
        max_wait_sec: Optional[float] = None,
    ) -> Dict[str, float]:
        """Wait until all 5 keyboard+mouse HID channels are idle >= `min_idle_sec` before an atomic focus lease.

        Raises `RuntimeError('ERR_BG_FOCUS_NOT_ACQUIRED: USER_HID_BUSY_DEFERRED ...')` without touching
        window focus or physical cursor if the user remains continuously active past `max_wait_sec`.
        """
        thresh = self.hid_idle_threshold_sec if min_idle_sec is None else max(0.0, float(min_idle_sec))
        budget = self.hid_idle_max_wait_sec if max_wait_sec is None else max(0.0, float(max_wait_sec))
        info = self.read_hid_idle_seconds()
        if thresh <= 0.0 or info["min_idle_sec"] >= thresh:
            return info
        deadline = time.monotonic() + budget
        while time.monotonic() < deadline:
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            time.sleep(min(0.08, rem))
            info = self.read_hid_idle_seconds()
            if info["min_idle_sec"] >= thresh:
                return info
        raise RuntimeError(
            "ERR_BG_FOCUS_NOT_ACQUIRED: USER_HID_BUSY_DEFERRED "
            f"(min_idle={info['min_idle_sec']:.2f}s < {thresh:.2f}s, "
            f"key={info['key_down']:.2f}s, mouse={info['mouse_move']:.2f}s)"
        )

    def _resolve_target_pid(self, app_name: Optional[str]) -> int:
        if not app_name:
            return 0
        aliases = expand_macos_app_aliases(app_name)
        if not aliases:
            return 0
        visible_wins = self.list_windows()
        visible_pids = {w.pid for w in visible_wins}
        if self.strict_background:
            owners = {w.pid for w in visible_wins if (w.app_name or '').lower() in aliases and w.pid > 0}
            if len(owners) != 1:
                raise RuntimeError('ERR_BG_FOCUS_NOT_ACQUIRED: ambiguous or missing owner')
            return owners.pop()
        # Prefer an exact owner over a helper process or an unrelated title.
        # In particular, 企业微信 is a different application from 微信.
        exact_chat = "wechat" in aliases or "wecom" in aliases
        for w in visible_wins:
            if (w.app_name or "").lower() in aliases:
                return w.pid
        if not exact_chat:
            for w in visible_wins:
                if any(al in (w.app_name or "").lower() for al in aliases):
                    return w.pid
        if HAS_NATIVE_AX and AppKit is not None:
            # Pump the run loop only before the NSWorkspace fallback: it is a fixed ~5 ms sleep and the
            # Quartz CGWindowList fast path above is real-time without it.
            if HAS_QUARTZ and hasattr(Quartz, "CFRunLoopRunInMode"):
                try:
                    Quartz.CFRunLoopRunInMode(Quartz.kCFRunLoopDefaultMode, 0.005, False)
                except Exception:
                    pass
            ws = AppKit.NSWorkspace.sharedWorkspace()
            regular_exact: List[int] = []
            regular_sub: List[int] = []
            other_hits: List[int] = []
            for app in ws.runningApplications():
                loc_nm = str(app.localizedName() or "")
                bnd_id = str(app.bundleIdentifier() or "")
                exe_nm = str(app.executableURL().lastPathComponent() if app.executableURL() else "")
                pid = int(app.processIdentifier())
                is_reg = int(app.activationPolicy()) == 0  # NSApplicationActivationPolicyRegular
                loc_l, exe_l, bnd_l = loc_nm.lower(), exe_nm.lower(), bnd_id.lower()
                if any(al in (loc_l, exe_l, bnd_l) for al in aliases):
                    (regular_exact if is_reg else other_hits).append(pid)
                elif not exact_chat and any(al in f"{loc_l} {exe_l} {bnd_l}" for al in aliases):
                    (regular_sub if is_reg else other_hits).append(pid)
            for bucket in (regular_exact, regular_sub, other_hits):
                for pid in bucket:
                    if pid in visible_pids:
                        return pid
            for bucket in (regular_exact, regular_sub, other_hits):
                if bucket:
                    return bucket[0]
        if exact_chat:
            return 0
        for w in visible_wins:
            if any(al in w.app_name.lower() or al in w.title.lower() for al in aliases):
                return w.pid
        return 0

    def _capture_target_cgimage(self, app_name: Optional[str] = None) -> Tuple[Any, float, float, float, float, Optional[WindowMeta], List[WindowMeta]]:
        if not HAS_QUARTZ:
            raise RuntimeError("pyobjc-framework-Quartz is required for zero-disk macOS capture")
        sess = Quartz.CGSessionCopyCurrentDictionary() or {}
        if bool(sess.get("CGSSessionScreenIsLocked", False)):
            raise RuntimeError(
                "ENV_MACOS_SCREEN_LOCKED: macOS screen is locked (Quartz returns blank frames while locked); unlock screen to run desktop GUI"
            )
        if not self._capture_route_checked and not self._use_host_capture_bridge:
            preflight = getattr(Quartz, "CGPreflightScreenCaptureAccess", None)
            self._select_host_bridge(not callable(preflight) or bool(preflight()))
        wins = self.list_windows()
        target_win: Optional[WindowMeta] = None
        eff_app = (app_name or self.background_target_app or "").strip() or None
        if eff_app:
            t_pid = self._resolve_target_pid(eff_app)
            aliases = expand_macos_app_aliases(eff_app)
            if self.strict_background:
                target_win = self._check_bound_window(wins, t_pid)
            candidates = [w for w in wins if w.pid == t_pid] if t_pid > 0 else wins
            if "wechat" in aliases or "wecom" in aliases:
                candidates = [w for w in candidates if w.app_name.lower() in aliases]
            # 1) Prefer exact main-window title match first (e.g. '微信' / 'WeChat' main window over detached '微信 (窗口)' sub-window!)
            for w in (() if target_win else candidates):
                t_clean = (w.title or "").strip().lower()
                if t_clean and t_clean in aliases:
                    target_win = w
                    break
            # 2) Next prefer title substring match (excluding detached '(窗口)' sub-windows when main window exists)
            if target_win is None:
                for w in candidates:
                    t_low = (w.title or "").lower()
                    if any(al in t_low for al in aliases) and "(窗口)" not in t_low:
                        target_win = w
                        break
            if target_win is None:
                for w in candidates:
                    if any(al in (w.title or "").lower() for al in aliases):
                        target_win = w
                        break
            if target_win is None:
                # Pick the largest primary layer-0 window of target_pid so a small 280x320 search popover never hijacks target_win!
                pid_cands = [w for w in candidates if t_pid > 0 or w.app_name.lower() in aliases]
                if pid_cands:
                    target_win = max(pid_cands, key=lambda w: w.bounds[2] * w.bounds[3])
            if target_win is None:
                raise RuntimeError(f"ENV_TARGET_WINDOW_NOT_FOUND: no visible macOS window matched '{eff_app}'")
        elif self.background_mode:
            raise RuntimeError("ENV_BACKGROUND_TARGET_REQUIRED: background_mode requires --app / target_app so foreground windows are never captured")
        elif wins:
            for w in wins:
                if w.is_frontmost:
                    target_win = w
                    break

        cg_img = None
        if target_win:
            lx, ly, lw, lh = target_win.bounds
            rect = Quartz.CGRectMake(lx, ly, lw, lh)
            if self._use_screencapture_cli_fallback and not self._use_host_capture_bridge:
                cg_img = self._capture_cgimage_via_screencapture_cli(
                    window_id=int(target_win.window_id),
                    bounds=(lx, ly, lw, lh),
                    mode="window",
                )
            elif not self._use_host_capture_bridge:
                cg_img = self._quartz_window_list_create_image(
                    rect,
                    Quartz.kCGWindowListOptionIncludingWindow,
                    int(target_win.window_id),
                    Quartz.kCGWindowImageBoundsIgnoreFraming,
                )
            if cg_img is None or Quartz.CGImageGetWidth(cg_img) == 0:
                cg_img = self._capture_cgimage_via_host_bridge(
                    window_id=int(target_win.window_id),
                    bounds=(lx, ly, lw, lh),
                    mode="window",
                )
            # A healthy ping cannot guarantee the next frame. Only use the
            # signed window-specific fallback with local recording permission.
            preflight = getattr(Quartz, "CGPreflightScreenCaptureAccess", None)
            if ((cg_img is None or Quartz.CGImageGetWidth(cg_img) == 0)
                    and (not self._use_host_capture_bridge or (callable(preflight) and preflight()))):
                cg_img = self._capture_cgimage_via_screencapture_cli(
                    window_id=int(target_win.window_id),
                    bounds=(lx, ly, lw, lh),
                    mode="window",
                )
            if ((cg_img is None or Quartz.CGImageGetWidth(cg_img) == 0)
                    and not self.background_mode and not eff_app and not self._use_host_capture_bridge):
                if self._use_screencapture_cli_fallback and not self._use_host_capture_bridge:
                    cg_img = self._capture_cgimage_via_screencapture_cli(
                        window_id=0,
                        bounds=(lx, ly, lw, lh),
                        mode="screen",
                    )
                elif not self._use_host_capture_bridge:
                    cg_img = self._quartz_window_list_create_image(
                        rect,
                        Quartz.kCGWindowListOptionOnScreenOnly,
                        Quartz.kCGNullWindowID,
                        Quartz.kCGWindowImageDefault,
                    )
                if cg_img is None or Quartz.CGImageGetWidth(cg_img) == 0:
                    cg_img = self._capture_cgimage_via_host_bridge(
                        window_id=0,
                        bounds=(lx, ly, lw, lh),
                        mode="screen",
                    )
        else:
            main_bounds = Quartz.CGDisplayBounds(Quartz.CGMainDisplayID())
            lx = float(main_bounds.origin.x)
            ly = float(main_bounds.origin.y)
            lw = float(main_bounds.size.width)
            lh = float(main_bounds.size.height)
            if self._use_screencapture_cli_fallback and not self._use_host_capture_bridge:
                cg_img = self._capture_cgimage_via_screencapture_cli(
                    window_id=0,
                    bounds=(lx, ly, lw, lh),
                    mode="screen",
                )
            elif not self._use_host_capture_bridge:
                cg_img = self._quartz_window_list_create_image(
                    main_bounds,
                    Quartz.kCGWindowListOptionOnScreenOnly,
                    Quartz.kCGNullWindowID,
                    Quartz.kCGWindowImageDefault,
                )
            if cg_img is None or Quartz.CGImageGetWidth(cg_img) == 0:
                cg_img = self._capture_cgimage_via_host_bridge(
                    window_id=0,
                    bounds=(lx, ly, lw, lh),
                    mode="screen",
                )
            if (cg_img is None or Quartz.CGImageGetWidth(cg_img) == 0) and not self._use_host_capture_bridge:
                cg_img = self._capture_cgimage_via_screencapture_cli(
                    window_id=0,
                    bounds=(lx, ly, lw, lh),
                    mode="screen",
                )

        if cg_img is None or Quartz.CGImageGetWidth(cg_img) == 0:
            is_locked = False
            sess_fn = getattr(Quartz, "CGSessionCopyCurrentDictionary", None)
            if callable(sess_fn):
                try:
                    sess_d = sess_fn() or {}
                    is_locked = bool(sess_d.get("CGSSessionScreenIsLocked", False))
                except Exception:
                    is_locked = False
            preflight_fn = getattr(Quartz, "CGPreflightScreenCaptureAccess", None)
            granted = True
            if callable(preflight_fn):
                try:
                    granted = bool(preflight_fn())
                except Exception:
                    granted = True
            raise classify_empty_capture_error(granted, screen_locked=is_locked)
        return cg_img, lx, ly, lw, lh, target_win, wins

    def _composite_same_pid_popovers(self, base_pil: Image.Image, target_win: Optional[WindowMeta]) -> Image.Image:
        """Alpha-composite any open child popovers/dropdowns/menus/sheets of `target_win.pid` onto `base_pil`.

        Fixes macOS Qt/Cocoa apps (e.g. WeChat search results popover, browser select menus, context menus) where
        `kCGWindowListOptionIncludingWindow` on the main window alone completely omits child popup CGWindows,
        while still excluding OmniPilot's own floating HUD panels and other apps!
        """
        if target_win is None or target_win.pid <= 0 or not HAS_QUARTZ:
            return base_pil
        try:
            raw_list = Quartz.CGWindowListCopyWindowInfo(
                Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
                Quartz.kCGNullWindowID,
            ) or []
        except Exception:
            return base_pil

        lx, ly, lw, lh = target_win.bounds
        if lw <= 1 or lh <= 1:
            return base_pil
        main_wid = int(target_win.window_id)
        t_pid = int(target_win.pid)
        overlays = []
        for w in raw_list:
            if int(w.get("kCGWindowOwnerPID", 0)) != t_pid:
                continue
            wid = int(w.get("kCGWindowNumber", 0))
            if wid <= 0 or wid == main_wid:
                continue
            layer = int(w.get("kCGWindowLayer", 0))
            # Skip menu-bar status item icons (layer == 25) and negative desktop layers; keep 0..105 (popovers/menus/modals)
            if layer < 0 or layer == 25 or layer > 110:
                continue
            if float(w.get("kCGWindowAlpha", 1.0)) <= 0.05:
                continue
            bd = w.get("kCGWindowBounds") or {}
            ox, oy = float(bd.get("X", 0.0)), float(bd.get("Y", 0.0))
            ow, oh = float(bd.get("Width", 0.0)), float(bd.get("Height", 0.0))
            if ow < 48 or oh < 48:
                continue
            # Skip if this window is actually behind main_wid in Z-order? Wait: only keep windows that appear BEFORE main_wid in front-to-back raw_list!
            overlays.append((wid, ox, oy, ow, oh))

        # Re-filter strictly to windows in FRONT of main_wid in raw_list Z-order
        front_ids = set()
        for w in raw_list:
            wid = int(w.get("kCGWindowNumber", 0))
            if wid == main_wid:
                break
            if int(w.get("kCGWindowOwnerPID", 0)) == t_pid:
                front_ids.add(wid)
        overlays = [ov for ov in overlays if ov[0] in front_ids]
        if not overlays:
            return base_pil

        scale_x = base_pil.width / lw
        scale_y = base_pil.height / lh
        comp = base_pil.convert("RGBA")
        # Composite in back-to-front order (reverse of front-to-back raw_list)
        for wid, ox, oy, ow, oh in reversed(overlays):
            # Check intersection with main window bounds
            if (ox + ow) <= lx or ox >= (lx + lw) or (oy + oh) <= ly or oy >= (ly + lh):
                continue
            ov_rect = Quartz.CGRectMake(ox, oy, ow, oh)
            ov_cg = None
            if self._use_screencapture_cli_fallback and not self._use_host_capture_bridge:
                ov_cg = self._capture_cgimage_via_screencapture_cli(
                    window_id=wid,
                    bounds=(ox, oy, ow, oh),
                    mode="window",
                )
            elif not self._use_host_capture_bridge:
                ov_cg = self._quartz_window_list_create_image(
                    ov_rect,
                    Quartz.kCGWindowListOptionIncludingWindow,
                    wid,
                    Quartz.kCGWindowImageBoundsIgnoreFraming,
                )
            if ov_cg is None or Quartz.CGImageGetWidth(ov_cg) == 0:
                ov_cg = self._capture_cgimage_via_host_bridge(
                    window_id=wid,
                    bounds=(ox, oy, ow, oh),
                    mode="window",
                )
            if ov_cg is None or Quartz.CGImageGetWidth(ov_cg) == 0:
                continue
            ow_px = int(Quartz.CGImageGetWidth(ov_cg))
            oh_px = int(Quartz.CGImageGetHeight(ov_cg))
            bpr = int(Quartz.CGImageGetBytesPerRow(ov_cg))
            prov = Quartz.CGImageGetDataProvider(ov_cg)
            rdata = Quartz.CGDataProviderCopyData(prov)
            ov_pil = Image.frombytes("RGBA", (ow_px, oh_px), bytes(rdata), "raw", "BGRA", bpr, 1)
            target_px_w = max(1, int(round(ow * scale_x)))
            target_px_h = max(1, int(round(oh * scale_y)))
            if (ov_pil.width, ov_pil.height) != (target_px_w, target_px_h):
                ov_pil = ov_pil.resize((target_px_w, target_px_h), Image.Resampling.BILINEAR)
            dx = int(round((ox - lx) * scale_x))
            dy = int(round((oy - ly) * scale_y))
            comp.paste(ov_pil, (dx, dy), ov_pil)
        return comp

    def _has_front_same_pid_popovers(self, target_win: Optional[WindowMeta]) -> bool:
        """Fast (<1.5 ms) check whether `target_win` currently has any front-most same-PID child popover/dropdown."""
        if target_win is None or target_win.pid <= 0 or not HAS_QUARTZ:
            return False
        try:
            raw_list = Quartz.CGWindowListCopyWindowInfo(
                Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
                Quartz.kCGNullWindowID,
            ) or []
        except Exception:
            return False
        lx, ly, lw, lh = target_win.bounds
        main_wid = int(target_win.window_id)
        t_pid = int(target_win.pid)
        for w in raw_list:
            wid = int(w.get("kCGWindowNumber", 0))
            if wid == main_wid:
                break
            if int(w.get("kCGWindowOwnerPID", 0)) != t_pid or wid <= 0:
                continue
            layer = int(w.get("kCGWindowLayer", 0))
            if layer < 0 or layer == 25 or layer > 110:
                continue
            if float(w.get("kCGWindowAlpha", 1.0)) <= 0.05:
                continue
            bd = w.get("kCGWindowBounds") or {}
            ox, oy = float(bd.get("X", 0.0)), float(bd.get("Y", 0.0))
            ow, oh = float(bd.get("Width", 0.0)), float(bd.get("Height", 0.0))
            if ow >= 48 and oh >= 48 and (ox + ow) > lx and ox < (lx + lw) and (oy + oh) > ly and oy < (ly + lh):
                return True
        return False

    def _detect_focused_password_boxes(
        self, target_win: Optional[WindowMeta]
    ) -> Tuple[bool, List[Tuple[float, float, float, float]]]:
        """Detect focused macOS `AXSecureTextField` bounds for field-level pixel redaction.

        Returns `(detected_secure_field, logical_boxes)`.
        If `detected_secure_field` is True yet `logical_boxes` is empty, caller MUST fail-closed!
        """
        if not HAS_NATIVE_AX or AX is None:
            return False, []
        boxes: List[Tuple[float, float, float, float]] = []
        found_secure = False
        roots: List[Any] = []
        try:
            roots.append(AX.AXUIElementCreateSystemWide())
        except Exception:
            pass
        if target_win is not None and int(getattr(target_win, "pid", 0) or 0) > 0:
            try:
                roots.append(AX.AXUIElementCreateApplication(int(target_win.pid)))
            except Exception:
                pass
        seen_boxes: set[Tuple[int, int, int, int]] = set()
        for root_el in roots:
            try:
                err, focused = AX.AXUIElementCopyAttributeValue(
                    root_el, "AXFocusedUIElement", None
                )
                if err != 0 or focused is None:
                    continue
                _, role = AX.AXUIElementCopyAttributeValue(focused, "AXRole", None)
                _, subrole = AX.AXUIElementCopyAttributeValue(focused, "AXSubrole", None)
                if str(role or "") != "AXSecureTextField" and str(subrole or "") != "AXSecureTextField":
                    continue
                found_secure = True
                ep, pos_val = AX.AXUIElementCopyAttributeValue(focused, "AXPosition", None)
                es, size_val = AX.AXUIElementCopyAttributeValue(focused, "AXSize", None)
                if ep == 0 and es == 0 and pos_val is not None and size_val is not None:
                    ok_p, pt = AX.AXValueGetValue(
                        pos_val, AX.kAXValueCGPointType, None
                    )
                    ok_s, sz = AX.AXValueGetValue(
                        size_val, AX.kAXValueCGSizeType, None
                    )
                    if ok_p and ok_s and float(sz.width) > 1.0 and float(sz.height) > 1.0:
                        tup = (float(pt.x), float(pt.y), float(sz.width), float(sz.height))
                        sig = (int(tup[0]), int(tup[1]), int(tup[2]), int(tup[3]))
                        if sig not in seen_boxes:
                            seen_boxes.add(sig)
                            boxes.append(tup)
            except Exception:
                continue
        return found_secure, boxes

    def capture_frame(
        self,
        app_name: Optional[str] = None,
        max_long_edge: Optional[int] = None,
        fmt: str = "JPEG",
        quality: int = 82,
    ) -> FramePacket:
        cg_img, lx, ly, lw, lh, target_win, wins = self._capture_target_cgimage(app_name=app_name)

        # Privacy window blackout check before capturing pixels for cloud streaming
        if self.privacy_guard:
            check_list = [target_win] if target_win else wins[:3]
            for cand in check_list:
                if cand and cand.is_sensitive:
                    black = create_privacy_blackout_frame()
                    bx, by, bw, bh = cand.bounds
                    return FramePacket(
                        image_bytes=black,
                        mime_type="image/jpeg",
                        frame_w=640,
                        frame_h=360,
                        logical_origin_x=bx,
                        logical_origin_y=by,
                        logical_w=max(1.0, bw),
                        logical_h=max(1.0, bh),
                        scale_factor=1.0,
                        dhash64=0,
                        timestamp_ms=now_ms(),
                        privacy_masked=True,
                        mask_reason=f"sensitive_window:{cand.app_name}:{cand.title[:30]}",
                    )

        raw_w = int(Quartz.CGImageGetWidth(cg_img))
        raw_h = int(Quartz.CGImageGetHeight(cg_img))
        bytes_per_row = int(Quartz.CGImageGetBytesPerRow(cg_img))
        provider = Quartz.CGImageGetDataProvider(cg_img)
        raw_data = Quartz.CGDataProviderCopyData(provider)
        pil_img = Image.frombytes("RGBA", (raw_w, raw_h), bytes(raw_data), "raw", "BGRA", bytes_per_row, 1)
        pil_img = self._composite_same_pid_popovers(pil_img, target_win)

        redacted_pw_cnt = 0
        if self.privacy_guard:
            found_sec, sec_boxes = self._detect_focused_password_boxes(target_win)
            if found_sec:
                if not sec_boxes:
                    black = create_privacy_blackout_frame()
                    return FramePacket(
                        image_bytes=black,
                        mime_type="image/jpeg",
                        frame_w=640,
                        frame_h=360,
                        logical_origin_x=lx,
                        logical_origin_y=ly,
                        logical_w=max(1.0, lw),
                        logical_h=max(1.0, lh),
                        scale_factor=1.0,
                        dhash64=0,
                        timestamp_ms=now_ms(),
                        privacy_masked=True,
                        mask_reason="password_field_bounds_unavailable_fail_closed",
                    )
                pil_img, redacted_pw_cnt = redact_password_boxes_on_pil(
                    pil_img,
                    sec_boxes,
                    logical_origin_x=lx,
                    logical_origin_y=ly,
                    logical_w=lw,
                    logical_h=lh,
                )

        edge = max_long_edge if max_long_edge is not None else self.max_long_edge
        # Downscale ONCE and derive both dHash and encoded buffer from `small`.
        small = resize_pil_for_ram(pil_img, max_long_edge=edge)
        dhash = compute_dhash64_from_pil(small)
        fmt_up = "PNG" if str(fmt or "JPEG").upper() == "PNG" else "JPEG"
        enc_bytes, enc_w, enc_h = encode_prepared_to_ram(small, fmt=fmt_up, quality=int(quality))
        scale_factor = round(raw_w / max(1.0, lw), 3)

        return FramePacket(
            image_bytes=enc_bytes,
            mime_type=("image/png" if fmt_up == "PNG" else "image/jpeg"),
            frame_w=enc_w,
            frame_h=enc_h,
            logical_origin_x=lx,
            logical_origin_y=ly,
            logical_w=lw,
            logical_h=lh,
            scale_factor=scale_factor,
            dhash64=dhash,
            timestamp_ms=now_ms(),
            redacted_password_boxes=redacted_pw_cnt,
        )

    def _get_vision_observations(
        self,
        app_name: Optional[str] = None,
        cache_ttl: float = 2.2,
        roi_norm: Optional[Tuple[float, float, float, float]] = None,
        recognition_level: int = 0,
    ) -> Optional[Tuple[List[Any], Any, float, float, float, float]]:
        if not HAS_VISION_OCR or Vision is None:
            return None
        roi_key = tuple(round(float(v), 4) for v in roi_norm) if roi_norm and len(roi_norm) == 4 else None
        cache_key = (app_name or self.background_target_app or "", roi_key, int(recognition_level))
        now = time.time()
        cached = self._ocr_cache_map.get(cache_key)
        if cached is not None and (now - cached[0]) <= cache_ttl:
            return cached[1]
        cg_img, lx, ly, lw, lh, target_win, _ = self._capture_target_cgimage(app_name=app_name)
        eff_img = cg_img
        eff_lx, eff_ly, eff_lw, eff_lh = lx, ly, lw, lh
        has_popover = self._has_front_same_pid_popovers(target_win)

        if has_popover and Foundation is not None:
            # Composite child popovers (e.g. WeChat Qt6 search dropdown!) at FULL native 2x Retina lossless resolution
            raw_w = int(Quartz.CGImageGetWidth(cg_img))
            raw_h = int(Quartz.CGImageGetHeight(cg_img))
            bpr = int(Quartz.CGImageGetBytesPerRow(cg_img))
            prov = Quartz.CGImageGetDataProvider(cg_img)
            rdata = Quartz.CGDataProviderCopyData(prov)
            pil_full = Image.frombytes("RGBA", (raw_w, raw_h), bytes(rdata), "raw", "BGRA", bpr, 1)
            pil_full = self._composite_same_pid_popovers(pil_full, target_win)
            if roi_key is not None:
                rx1 = max(0.0, min(1.0, roi_key[0]))
                ry1 = max(0.0, min(1.0, roi_key[1]))
                rx2 = max(rx1 + 0.01, min(1.0, roi_key[2]))
                ry2 = max(ry1 + 0.01, min(1.0, roi_key[3]))
                pil_full = pil_full.crop((
                    int(round(rx1 * raw_w)),
                    int(round(ry1 * raw_h)),
                    max(1, int(round(rx2 * raw_w))),
                    max(1, int(round(ry2 * raw_h))),
                ))
                eff_lx = lx + rx1 * lw
                eff_ly = ly + ry1 * lh
                eff_lw = (rx2 - rx1) * lw
                eff_lh = (ry2 - ry1) * lh
            buf_png = io.BytesIO()
            pil_full.convert("RGB").save(buf_png, format="PNG")
            png_raw = buf_png.getvalue()
            ns_data = Foundation.NSData.dataWithBytes_length_(png_raw, len(png_raw))
            handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(ns_data, None)
        else:
            if roi_key is not None:
                rx1 = max(0.0, min(1.0, roi_key[0]))
                ry1 = max(0.0, min(1.0, roi_key[1]))
                rx2 = max(rx1 + 0.01, min(1.0, roi_key[2]))
                ry2 = max(ry1 + 0.01, min(1.0, roi_key[3]))
                w_px = float(Quartz.CGImageGetWidth(cg_img))
                h_px = float(Quartz.CGImageGetHeight(cg_img))
                crop_rect = Quartz.CGRectMake(rx1 * w_px, ry1 * h_px, (rx2 - rx1) * w_px, (ry2 - ry1) * h_px)
                cropped = Quartz.CGImageCreateWithImageInRect(cg_img, crop_rect)
                if cropped is not None and Quartz.CGImageGetWidth(cropped) > 0:
                    eff_img = cropped
                    eff_lx = lx + rx1 * lw
                    eff_ly = ly + ry1 * lh
                    eff_lw = (rx2 - rx1) * lw
                    eff_lh = (ry2 - ry1) * lh
            handler = Vision.VNImageRequestHandler.alloc().initWithCGImage_options_(eff_img, None)

        req = Vision.VNRecognizeTextRequest.alloc().init()
        req.setRecognitionLanguages_(["zh-Hans", "en-US"])
        req.setRecognitionLevel_(int(recognition_level))
        req.setUsesLanguageCorrection_(False)
        ok, _ = handler.performRequests_error_([req], None)
        if not ok:
            return None
        obs_list = list(req.results() or [])
        packed = (obs_list, eff_img, eff_lx, eff_ly, eff_lw, eff_lh)
        self._ocr_cache_map[cache_key] = (now, packed)
        if roi_key is None and recognition_level == 0:
            self._ocr_cache_data = packed
            self._ocr_cache_app = app_name
            self._ocr_cache_ts = now
        return packed

    def dump_ocr_boxes(
        self,
        app_name: Optional[str] = None,
        force_refresh: bool = False,
        roi_norm: Optional[Tuple[float, float, float, float]] = None,
        fast_mode: bool = False,
    ) -> List[OCRBox]:
        """Run lossless Apple Vision Neural OCR in unified RAM (supports zero-copy CGImage ROI crop for 5-28x speedup)."""
        if force_refresh:
            self.invalidate_ocr_cache()
        level = 1 if fast_mode else 0
        res = self._get_vision_observations(app_name=app_name, roi_norm=roi_norm, recognition_level=level)
        if res is None:
            return []
        obs_list, _, lx, ly, lw, lh = res
        boxes: List[OCRBox] = []
        for obs in obs_list:
            cands = obs.topCandidates_(3)
            if not cands:
                continue
            cand = cands[0]
            txt = str(cand.string() or "").strip()
            if not txt:
                continue
            alts = tuple(
                s_alt for c in list(cands)[1:]
                for s_alt in (str(c.string() or "").strip(),)
                if s_alt and s_alt != txt
            )
            bb = obs.boundingBox()
            bx = round(lx + float(bb.origin.x) * lw, 2)
            by = round(ly + (1.0 - float(bb.origin.y) - float(bb.size.height)) * lh, 2)
            bw = round(float(bb.size.width) * lw, 2)
            bh = round(float(bb.size.height) * lh, 2)
            boxes.append(OCRBox(text=txt, logical_bounds=(bx, by, bw, bh), confidence=float(cand.confidence()), alt_texts=alts))
        return boxes

    def locate_ocr_text(
        self,
        query_text: str,
        index: int = 0,
        app_name: Optional[str] = None,
        roi_norm: Optional[Tuple[float, float, float, float]] = None,
    ) -> Optional[Tuple[float, float]]:
        """Character-range sub-pixel locator with smart ROI cropping & Fast-ASCII -> Accurate cascade."""
        if not HAS_VISION_OCR or Vision is None or Foundation is None:
            return None
        q_clean = "".join(query_text.split())
        if not q_clean:
            return None
        import re as _re
        pattern = _re.compile(r"\s*".join(_re.escape(ch) for ch in q_clean), _re.IGNORECASE)
        is_pure_ascii = all(ord(ch) < 128 for ch in q_clean)
        levels = (1, 0) if is_pure_ascii else (0,)

        for level in levels:
            res = self._get_vision_observations(app_name=app_name, roi_norm=roi_norm, recognition_level=level)
            if res is None:
                continue
            obs_list, _, lx, ly, lw, lh = res
            exact_line_matches: List[Tuple[float, float]] = []
            sub_range_matches: List[Tuple[float, float]] = []
            for obs in obs_list:
                cands = obs.topCandidates_(1)
                if not cands:
                    continue
                cand = cands[0]
                s = str(cand.string() or "")
                if not s:
                    continue
                for m in pattern.finditer(s):
                    span_start, span_end = m.start(), m.end()
                    sub_box_obj, _ = cand.boundingBoxForRange_error_(
                        Foundation.NSMakeRange(span_start, span_end - span_start), None
                    )
                    bb = sub_box_obj.boundingBox() if sub_box_obj is not None else obs.boundingBox()
                    cx = round(lx + (float(bb.origin.x) + float(bb.size.width) / 2.0) * lw, 2)
                    cy = round(ly + (1.0 - float(bb.origin.y) - float(bb.size.height) / 2.0) * lh, 2)
                    s_stripped = "".join(ch for ch in s if ch not in " \t•*·")
                    if s_stripped.lower() == q_clean.lower():
                        exact_line_matches.append((cx, cy))
                    else:
                        sub_range_matches.append((cx, cy))
            all_hits = exact_line_matches + sub_range_matches
            if all_hits:
                return all_hits[index] if 0 <= index < len(all_hits) else all_hits[0]
        return None

    def locate_input_below_label(self, label_query: str, app_name: Optional[str] = None) -> Optional[Tuple[float, float]]:
        """Find form label via lossless Retina OCR, then geometrically snap to the exact vertical center
        of the input box directly below that label using 1D Retina border detection!
        """
        res = self._get_vision_observations(app_name=app_name)
        if res is None:
            return None
        obs_list, cg_img, lx, ly, lw, lh = res

        norm_want = "".join(label_query.split()).lower()
        best_obs = None
        fuzzy_obs = None
        for obs in obs_list:
            cands = obs.topCandidates_(1)
            if not cands:
                continue
            raw_t = str(cands[0].string() or "")
            cleaned = "".join(ch for ch in raw_t if ch not in " •*·:：").lower()
            if cleaned == norm_want:
                best_obs = obs
                break
            if fuzzy_obs is None and norm_want in cleaned and len(cleaned) <= len(norm_want) + 4:
                fuzzy_obs = obs
        if best_obs is None:
            best_obs = fuzzy_obs
        if best_obs is None:
            return None

        bb = best_obs.boundingBox()
        raw_w = int(Quartz.CGImageGetWidth(cg_img))
        raw_h = int(Quartz.CGImageGetHeight(cg_img))
        bytes_per_row = int(Quartz.CGImageGetBytesPerRow(cg_img))
        raw_data = Quartz.CGDataProviderCopyData(Quartz.CGImageGetDataProvider(cg_img))
        pil_img = Image.frombytes("RGBA", (raw_w, raw_h), bytes(raw_data), "raw", "BGRA", bytes_per_row, 1).convert("RGB")

        # Label bottom in raw Retina pixels; probe x shifted right of left-prefix icon (+85 logical pt)
        scale_x = raw_w / max(1.0, lw)
        scale_y = raw_h / max(1.0, lh)
        label_left_px = int(round(float(bb.origin.x) * raw_w))
        label_bot_px = int(round((1.0 - float(bb.origin.y)) * raw_h))
        probe_x = min(raw_w - 10, max(10, label_left_px + int(round(90.0 * scale_x))))
        scan_y_start = min(raw_h - 5, max(1, label_bot_px + int(round(2.0 * scale_y))))
        scan_y_end = min(raw_h - 2, label_bot_px + int(round(68.0 * scale_y)))

        # Detect input box top border -> white interior -> bottom border
        def _lum(y_px: int) -> float:
            r, g, b = pil_img.getpixel((probe_x, y_px))
            return (r + g + b) / 3.0

        top_border_y: Optional[int] = None
        bot_border_y: Optional[int] = None
        y_cur = scan_y_start
        while y_cur < scan_y_end:
            if _lum(y_cur) < 248.0:
                top_border_y = y_cur
                break
            y_cur += 1

        if top_border_y is not None:
            # Advance into interior (>=251), then find bottom border (<249) across at least 16 logical pt height
            min_box_h_px = int(round(18.0 * scale_y))
            y_interior = top_border_y + min_box_h_px
            while y_interior < scan_y_end:
                if _lum(y_interior) < 249.0:
                    bot_border_y = y_interior
                    break
                y_interior += 1

        if top_border_y is not None and bot_border_y is not None and (bot_border_y - top_border_y) >= int(16 * scale_y):
            center_y_px = (top_border_y + bot_border_y) / 2.0
        else:
            center_y_px = label_bot_px + 26.0 * scale_y

        target_lx = round(lx + (probe_x / scale_x), 2)
        target_ly = round(ly + (center_y_px / scale_y), 2)
        return (target_lx, target_ly)

    def locate_input_right_of_label(
        self,
        label_query: str,
        offset_x_pt: float = 80.0,
        index: int = 0,
        app_name: Optional[str] = None,
    ) -> Optional[Tuple[float, float]]:
        """Find horizontal form label (e.g. '* 资产组名称:' or search label '名称') via character-range Retina OCR,
        and return the input box center immediately to the right of that label!
        """
        if not HAS_VISION_OCR or Vision is None or Foundation is None:
            return None
        res = self._get_vision_observations(app_name=app_name)
        if res is None:
            return None
        obs_list, _, lx, ly, lw, lh = res
        q_clean = "".join(label_query.split())
        if not q_clean:
            return None
        import re as _re
        pattern = _re.compile(r"\s*".join(_re.escape(ch) for ch in q_clean), _re.IGNORECASE)

        exact_hits: List[Tuple[float, float]] = []
        sub_hits: List[Tuple[float, float]] = []
        for obs in obs_list:
            cands = obs.topCandidates_(1)
            if not cands:
                continue
            cand = cands[0]
            s = str(cand.string() or "")
            if not s:
                continue
            for m in pattern.finditer(s):
                sub_box_obj, _ = cand.boundingBoxForRange_error_(
                    Foundation.NSMakeRange(m.start(), m.end() - m.start()), None
                )
                bb = sub_box_obj.boundingBox() if sub_box_obj is not None else obs.boundingBox()
                right_edge_lx = lx + (float(bb.origin.x) + float(bb.size.width)) * lw
                mid_ly = ly + (1.0 - float(bb.origin.y) - float(bb.size.height) / 2.0) * lh
                pt = (round(min(lx + lw - 20.0, right_edge_lx + offset_x_pt), 2), round(mid_ly, 2))
                s_stripped = "".join(ch for ch in s if ch not in " \t•*·:：")
                if s_stripped.lower() == q_clean.lower():
                    exact_hits.append(pt)
                else:
                    sub_hits.append(pt)
        pool = exact_hits + sub_hits
        if not pool:
            return None
        return pool[index] if 0 <= index < len(pool) else pool[0]

    def dump_ui_tree(self, app_name: Optional[str] = None, max_nodes: int = 180) -> List[UINode]:
        """Extract bounded Accessibility UI tree via native C/PyObjC AXUIElement (<30ms, English/Chinese locale-safe)."""
        target_pid = self._resolve_target_pid(app_name)
        if target_pid <= 0:
            wins = self.list_windows()
            for w in wins:
                if w.is_frontmost:
                    target_pid = w.pid
                    break
            if target_pid <= 0 and wins:
                target_pid = wins[0].pid

        if HAS_NATIVE_AX and AX is not None and target_pid > 0:
            from collections import deque as _deque

            root = AX.AXUIElementCreateApplication(target_pid)
            # Unlock background Chromium/Electron/Tabbit/VSCode WebArea Accessibility DOM without stealing focus.
            # Use CoreFoundation.kCFBooleanTrue so PyObjC passes CFBooleanRef instead of NSNumber(1).
            try:
                import CoreFoundation as _CF
                _cf_true = getattr(_CF, "kCFBooleanTrue", True)
            except Exception:
                _CF = None  # type: ignore
                _cf_true = True
            for _ax_flag in ("AXManualAccessibility", "AXEnhancedUserInterface"):
                try:
                    AX.AXUIElementSetAttributeValue(root, _ax_flag, _cf_true)
                except Exception:
                    pass
            nodes: List[UINode] = []
            self._ax_element_cache.clear()
            keep_roles = {
                "AXButton", "AXTextField", "AXSecureTextField", "AXSearchField", "AXTextArea",
                "AXCheckBox", "AXRadioButton", "AXPopUpButton", "AXComboBox", "AXMenuButton",
                "AXDisclosureTriangle", "AXIncrementor", "AXSlider", "AXTabGroup", "AXRadioGroup",
                "AXMenuItem", "AXLink", "AXStaticText", "AXHeading", "AXWindow", "AXSheet",
            }
            skip_roles = {"AXMenuBar", "AXMenuBarItem"}

            def _attr(el: Any, key: str) -> Any:
                err, val = AX.AXUIElementCopyAttributeValue(el, key, None)
                return val if err == 0 else None

            def _clean_text(s: Any) -> str:
                if s is None:
                    return ""
                txt = str(s)
                for ch in ("\u200e", "\u200f", "\u200b", "\ufeff"):
                    txt = txt.replace(ch, "")
                return txt.strip()

            # Bulk attribute fetch: every per-node property used below is pulled in ONE cross-process
            # IPC instead of up to 12 serial calls. Measured ~4x faster per element on Finder/Chrome.
            # v2.5.2: AXRole/AXSubrole and the child lists join the SAME batch, so a visited element
            # costs exactly one IPC (was 4-5: AXRole + bulk + AXVisibleChildren + AXChildren [+AXSubrole]).
            _BULK_ATTRS = (
                "AXRole", "AXSubrole", "AXTitle", "AXDescription", "AXHelp", "AXPlaceholderValue",
                "AXValue", "AXPosition", "AXSize", "AXEnabled", "AXFocused",
                "AXVisibleChildren", "AXChildren", "AXVisibleRows",
            )
            # Finder's content view is an AXOutline of 137 rows (142 children). AXChildren materialises
            # the whole flattened row list and floods the BFS queue; AXVisibleRows is the 19-row visible
            # subset (AXVisibleChildren is unsupported there: err -25205).
            _COLLECTION_ROLES = frozenset({"AXOutline", "AXTable", "AXList", "AXBrowser"})
            _HAS_BULK_ATTRS = callable(getattr(AX, "AXUIElementCopyMultipleAttributeValues", None))
            _HAS_AXVALUE_TYPE = callable(getattr(AX, "AXValueGetType", None))
            _AXVALUE_ERR_TYPE = int(getattr(AX, "kAXValueTypeAXError", 5))
            _AXVALUE_ILLEGAL_TYPE = int(getattr(AX, "kAXValueTypeIllegal", 0))

            def _scrub_bulk_value(val_b: Any) -> Any:
                """A failed attribute returns an AXValueRef wrapping an AX error (-25205), NOT nil.

                `bool()` on that placeholder is True and `str()` is `<AXValue 0x...>`, so leaving it
                unscrubbed silently poisons control labels. Discriminate on the AXValue type code.
                """
                if val_b is None or not _HAS_AXVALUE_TYPE:
                    return val_b
                try:
                    if hasattr(Quartz, "CFGetTypeID") and Quartz.CFGetTypeID(val_b) != AX.AXValueGetTypeID():
                        return val_b
                    if int(AX.AXValueGetType(val_b)) in (_AXVALUE_ERR_TYPE, _AXVALUE_ILLEGAL_TYPE):
                        return None
                except Exception:
                    return val_b
                return val_b

            def _attrs_bulk(el: Any) -> Dict[str, Any]:
                if not _HAS_BULK_ATTRS:
                    return {key: _attr(el, key) for key in _BULK_ATTRS}
                try:
                    err_b, vals_b = AX.AXUIElementCopyMultipleAttributeValues(el, list(_BULK_ATTRS), 0, None)
                except Exception:
                    return {key: _attr(el, key) for key in _BULK_ATTRS}
                if err_b != 0 or vals_b is None:
                    return {key: _attr(el, key) for key in _BULK_ATTRS}
                out_b: Dict[str, Any] = {}
                for idx_b, key_b in enumerate(_BULK_ATTRS):
                    try:
                        out_b[key_b] = _scrub_bulk_value(vals_b[idx_b])
                    except Exception:
                        out_b[key_b] = None
                return out_b

            # Start directly from the active/main window of target_pid (never waste budget on hidden AXMenuBar or tiny floating HUD orbs!)
            seed_roots: List[Any] = []
            for win_key in ("AXFocusedWindow", "AXMainWindow"):
                w_el = _attr(root, win_key)
                if w_el is not None:
                    seed_roots.append(w_el)
                    break
            if not seed_roots:
                all_wins = _attr(root, "AXWindows")
                if all_wins:
                    win_list = list(all_wins)
                    if len(win_list) > 1:
                        def _win_area(w_ref: Any) -> float:
                            try:
                                sz_w = _attr(w_ref, "AXSize")
                                if sz_w is not None:
                                    ok_w, sz_v = AX.AXValueGetValue(sz_w, AX.kAXValueCGSizeType, None)
                                    if ok_w:
                                        return float(sz_v.width) * float(sz_v.height)
                            except Exception:
                                pass
                            return 0.0
                        win_list.sort(key=_win_area, reverse=True)
                    seed_roots.append(win_list[0])
            if not seed_roots:
                seed_roots = [root]

            # A cold AX service may return toolbar buttons before it has even
            # reached the content pane. Allow the first traversal of each PID
            # extra time, but stop the extension as soon as enough nodes arrive.
            cold = getattr(self, "_last_ax_tree_pid", None) != target_pid
            t_start = time.perf_counter()
            queue = _deque((el, 0) for el in seed_roots)
            visited_count = 0
            max_visits = max(480, max_nodes * 10)
            skip_subroles = {"AXCloseButton", "AXMinimizeButton", "AXZoomButton", "AXFullScreenButton"}
            _cf_equal_fn = getattr(_CF, "CFEqual", None) if _CF is not None else None

            while queue and len(nodes) < max_nodes and visited_count < max_visits:
                if not _within_ax_budget(time.perf_counter() - t_start, len(nodes), max_nodes, cold):
                    break
                el, depth = queue.popleft()
                if el is None or depth > 24:
                    continue
                if depth > 0 and callable(_cf_equal_fn):
                    try:
                        if _cf_equal_fn(el, root):
                            continue
                    except Exception:
                        pass
                visited_count += 1
                bulk = _attrs_bulk(el)
                raw_role = str(bulk.get("AXRole") or "")
                if raw_role in skip_roles or (depth > 0 and raw_role == "AXApplication"):
                    continue
                if raw_role == "AXButton" and str(bulk.get("AXSubrole") or "") in skip_subroles:
                    continue

                is_interesting = raw_role in keep_roles
                label = ""
                if is_interesting or raw_role in ("AXRow", "AXOutlineRow", "AXCell", "AXGroup"):
                    label = (
                        _clean_text(bulk.get("AXTitle"))
                        or _clean_text(bulk.get("AXDescription"))
                        or _clean_text(bulk.get("AXHelp"))
                        or _clean_text(bulk.get("AXPlaceholderValue"))
                    )
                    if not label and raw_role != "AXSecureTextField":
                        val = bulk.get("AXValue")
                        if isinstance(val, (str, int, float)):
                            label = _clean_text(val)[:80]
                    # For generic containers (AXGroup/AXRow), only keep if explicitly labeled AND interactive/pressable
                    if not is_interesting and label:
                        act_set = set()
                        if raw_role not in ("AXRow", "AXOutlineRow"):
                            err_act, acts = AX.AXUIElementCopyActionNames(el, None)
                            act_set = set(list(acts or [])) if err_act == 0 else set()
                        if raw_role in ("AXRow", "AXOutlineRow") or "AXPress" in act_set or "AXShowMenu" in act_set:
                            is_interesting = True

                if is_interesting:
                    pos_v = bulk.get("AXPosition")
                    sz_v = bulk.get("AXSize")
                    if pos_v is not None and sz_v is not None and (
                        label
                        or "TextField" in raw_role
                        or "TextArea" in raw_role
                        or "SearchField" in raw_role
                        or raw_role in ("AXButton", "AXComboBox")
                    ):
                        ok_p, pt = AX.AXValueGetValue(pos_v, AX.kAXValueCGPointType, None)
                        ok_s, sz = AX.AXValueGetValue(sz_v, AX.kAXValueCGSizeType, None)
                        if ok_p and ok_s and float(sz.width) > 2.0 and float(sz.height) > 2.0:
                            en_v = bulk.get("AXEnabled")
                            foc_v = bulk.get("AXFocused")
                            val_writable: Optional[bool] = None
                            sel_writable: Optional[bool] = None
                            val_prev = ""
                            if raw_role in ("AXTextField", "AXTextArea", "AXSearchField", "AXComboBox", "AXIncrementor", "AXSecureTextField"):
                                try:
                                    err_w, settable_v = AX.AXUIElementIsAttributeSettable(el, "AXValue", None)
                                    if err_w == 0:
                                        val_writable = bool(settable_v)
                                except Exception:
                                    val_writable = None
                                if raw_role != "AXSecureTextField":
                                    try:
                                        err_s, settable_s = AX.AXUIElementIsAttributeSettable(el, "AXSelectedTextRange", None)
                                        if err_s == 0:
                                            sel_writable = bool(settable_s)
                                    except Exception:
                                        sel_writable = None
                                    raw_val = bulk.get("AXValue")
                                    if isinstance(raw_val, (str, int, float)):
                                        val_prev = str(raw_val).strip()[:80]
                            nid = f"mac-{len(nodes)}"
                            self._ax_element_cache[nid] = el
                            nodes.append(
                                UINode(
                                    node_id=nid,
                                    role=normalize_role(raw_role),
                                    name=label[:120],
                                    bounds=(round(float(pt.x), 1), round(float(pt.y), 1), round(float(sz.width), 1), round(float(sz.height), 1)),
                                    enabled=(bool(en_v) if en_v is not None else True),
                                    focused=bool(foc_v),
                                    value_preview=val_prev,
                                    raw_role=raw_role,
                                    value_writable=val_writable,
                                    selection_writable=sel_writable,
                                )
                            )

                if raw_role in _COLLECTION_ROLES:
                    # Prefer the visible row subset; never fall back to the whole AXChildren list once
                    # AXVisibleRows answered (an empty visible list means nothing is on screen to ground).
                    vis_rows = bulk.get("AXVisibleRows")
                    if vis_rows is not None:
                        children = vis_rows
                    else:
                        children = bulk.get("AXVisibleChildren") or bulk.get("AXChildren")
                else:
                    children = bulk.get("AXVisibleChildren") or bulk.get("AXChildren")
                if children:
                    for child in list(children)[:90]:
                        queue.append((child, depth + 1))

            if nodes:
                self._last_ax_tree_pid = target_pid
            self.last_tree_meta = {
                "truncated": bool(len(nodes) >= max_nodes or visited_count >= max_visits or bool(queue)),
                "visited_count": visited_count,
                "node_count": len(nodes),
                "has_unreadable_elements": False,
            }
            return nodes

        jxa = r"""
        ObjC.import('stdlib');
        const se = Application('System Events');
        const targetName = $.getenv('OMNI_TARGET_APP') || '';
        const targetPid = parseInt($.getenv('OMNI_TARGET_PID') || '0', 10);
        const maxNodes = parseInt($.getenv('OMNI_MAX_NODES') || '180', 10);
        const t0 = Date.now();
        let proc = null;
        if (targetPid > 0) {
          const byPid = se.applicationProcesses.whose({unixId: targetPid})();
          if (byPid.length > 0) proc = byPid[0];
        }
        if (!proc && targetName) {
          const matches = se.applicationProcesses.whose({name: {_contains: targetName}})();
          if (matches.length > 0) proc = matches[0];
        }
        if (!proc) {
          const fronts = se.applicationProcesses.whose({frontmost: true})();
          if (fronts.length > 0) proc = fronts[0];
        }
        const out = [];
        function walk(el, depth) {
          if (!el || out.length >= maxNodes || depth > 7 || (Date.now() - t0) > 1800) return;
          let role = '', title = '', desc = '', val = '', pos = null, sz = null, en = true, foc = false;
          try { role = String(el.role() || ''); } catch (e) { return; }
          try { title = String(el.title() || ''); } catch (e) {}
          try { if (!title) desc = String(el.description() || ''); } catch (e) {}
          try {
            if (role !== 'AXSecureTextField' && !title && !desc) {
              const v = el.value();
              if (typeof v === 'string' && v.length <= 80) val = v;
            }
          } catch (e) {}
          try { pos = el.position(); sz = el.size(); } catch (e) {}
          try { en = Boolean(el.enabled()); } catch (e) {}
          try { foc = Boolean(el.focused()); } catch (e) {}
          const label = (title || desc || val || '').trim();
          if (pos && sz && sz[0] > 2 && sz[1] > 2) {
            const keepRole = ['AXButton','AXTextField','AXSecureTextField','AXTextArea','AXCheckBox','AXRadioButton','AXPopUpButton','AXComboBox','AXMenuItem','AXLink','AXStaticText','AXWindow','AXSheet','AXTabGroup'].indexOf(role) >= 0;
            if (keepRole && (label || role.indexOf('TextField') >= 0 || role.indexOf('TextArea') >= 0 || role.indexOf('SearchField') >= 0 || role === 'AXButton' || role === 'AXComboBox')) {
              out.push({
                role: role,
                name: label.slice(0, 120),
                bounds: [Number(pos[0]), Number(pos[1]), Number(sz[0]), Number(sz[1])],
                enabled: en,
                focused: foc
              });
            }
          }
          if (out.length >= maxNodes || depth >= 7 || (Date.now() - t0) > 1800) return;
          let kids = [];
          try { kids = el.uiElements(); } catch (e) { kids = []; }
          const kLim = Math.min(kids.length, 60);
          for (let i = 0; i < kLim && out.length < maxNodes; i++) {
            walk(kids[i], depth + 1);
          }
        }
        if (proc) {
          let wins = [];
          try { wins = proc.windows(); } catch (e) { wins = []; }
          for (let w = 0; w < Math.min(wins.length, 2) && out.length < maxNodes; w++) {
            walk(wins[w], 0);
          }
        }
        JSON.stringify(out);
        """
        env = dict(subprocess.os.environ)
        env["OMNI_TARGET_APP"] = app_name or ""
        env["OMNI_TARGET_PID"] = str(target_pid)
        env["OMNI_MAX_NODES"] = str(max_nodes)
        try:
            proc = subprocess.run(
                ["osascript", "-l", "JavaScript", "-e", jxa],
                capture_output=True,
                text=True,
                env=env,
                timeout=4.5,
            )
            if proc.returncode != 0 or not proc.stdout.strip():
                return []
            items = json.loads(proc.stdout.strip())
            nodes: List[UINode] = []
            for idx, item in enumerate(items):
                raw_role = str(item.get("role", ""))
                b = item.get("bounds", [0, 0, 0, 0])
                nodes.append(
                    UINode(
                        node_id=f"mac-{idx}",
                        role=normalize_role(raw_role),
                        name=str(item.get("name", "")),
                        bounds=(float(b[0]), float(b[1]), float(b[2]), float(b[3])),
                        enabled=bool(item.get("enabled", True)),
                        focused=bool(item.get("focused", False)),
                        raw_role=raw_role,
                    )
                )
            self.last_tree_meta = {
                "truncated": bool(len(nodes) >= max_nodes or visited_count >= max_visits or bool(queue)),
                "visited_count": visited_count,
                "node_count": len(nodes),
                "has_unreadable_elements": False,
            }
            return nodes
        except Exception:
            return []

    def focus_app(self, app_name: str) -> None:
        """Activate app by PID via NSRunningApplication (or bind background target without stealing focus in background_mode)."""
        if self.background_mode:
            self.background_target_app = (app_name or "").strip() or self.background_target_app
            if self.background_target_app and self._resolve_target_pid(self.background_target_app) <= 0:
                subprocess.run(["open", "-g", "-a", self.background_target_app], capture_output=True, timeout=4, check=False)
                time.sleep(0.25)
            return
        target_win: Optional[WindowMeta] = None
        aliases = expand_macos_app_aliases(app_name)
        def matches_window(w: WindowMeta) -> bool:
            owner = (w.app_name or "").lower()
            if "wechat" in aliases or "wecom" in aliases:
                return owner in aliases
            return any(al in (w.title or "").lower() or al in owner for al in aliases)

        def main_window() -> Optional[WindowMeta]:
            matches = []
            for w in self.list_windows():
                if not matches_window(w):
                    continue
                try:
                    area = float(w.bounds[2]) * float(w.bounds[3])
                except (TypeError, ValueError, IndexError):
                    continue
                if area >= 200 * 150:
                    matches.append((area, w))
            return max(matches, key=lambda pair: pair[0])[1] if matches else None

        if aliases:
            target_win = main_window()
        t_pid = target_win.pid if target_win else self._resolve_target_pid(app_name)
        if target_win is None and aliases:
            # Qt apps closed to the tray (or localized Chinese app names like '系统设置' / '页问浏览器')
            # must resolve to their canonical bundle name before `open -a` so LaunchServices always finds them!
            _open_alias_map = {
                "系统设置": "System Settings",
                "系统偏好设置": "System Settings",
                "system preferences": "System Settings",
                "页问浏览器": "Tabbit Browser",
                "页问": "Tabbit Browser",
                "tabbit": "Tabbit Browser",
                "计算器": "Calculator",
                "访达": "Finder",
                "备忘录": "Notes",
                "终端": "Terminal",
                "微信": "WeChat",
                "safari浏览器": "Safari",
            }
            open_target = _open_alias_map.get((app_name or "").strip().lower(), app_name)
            subprocess.run(["open", "-a", open_target], capture_output=True, timeout=4, check=False)
            for _ in range(40):
                target_win = main_window()
                if target_win is not None:
                    break
                time.sleep(0.03)
            if target_win is not None and target_win.pid > 0:
                t_pid = target_win.pid
        def _appkit_activate() -> bool:
            """Ask AppKit/LaunchServices to make the target the active app."""
            if not (HAS_NATIVE_AX and AppKit is not None and t_pid > 0):
                return False
            ns_app = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(t_pid)
            if ns_app is None:
                return False
            # A hidden app (WeChat closed to tray) cannot become frontmost until unhidden.
            if hasattr(ns_app, "isHidden") and bool(ns_app.isHidden()):
                try:
                    ns_app.unhide()
                except Exception:
                    pass
            opts = int(AppKit.NSApplicationActivateIgnoringOtherApps)
            if hasattr(AppKit, "NSApplicationActivateAllWindows"):
                opts |= int(AppKit.NSApplicationActivateAllWindows)
            try:
                ns_app.activateWithOptions_(opts)
            except Exception:
                return False
            return True

        def _frontmost_is_target() -> bool:
            if t_pid <= 0:
                return False
            f_pid, _ = self._realtime_frontmost_pid_and_name()
            return f_pid == t_pid

        def _wait_frontmost(rounds: int) -> bool:
            for _ in range(rounds):
                if _frontmost_is_target():
                    return True
                time.sleep(0.02)
            return _frontmost_is_target()

        def _cf_bool_true() -> Any:
            try:
                import CoreFoundation as _CF
                return getattr(_CF, "kCFBooleanTrue", True)
            except Exception:
                return True

        def _raise_windows() -> None:
            if not (HAS_NATIVE_AX and AX is not None and t_pid > 0):
                return
            try:
                cf_true = _cf_bool_true()
                app_ref = AX.AXUIElementCreateApplication(t_pid)
                err, ax_wins = AX.AXUIElementCopyAttributeValue(app_ref, "AXWindows", None)
                if err == 0 and ax_wins:
                    for aw in ax_wins:
                        e_t, w_title = AX.AXUIElementCopyAttributeValue(aw, "AXTitle", None)
                        if not aliases or (e_t == 0 and w_title and any(al in str(w_title).lower() for al in aliases)):
                            AX.AXUIElementPerformAction(aw, "AXRaise")
                            AX.AXUIElementSetAttributeValue(aw, "AXMain", cf_true)
                            AX.AXUIElementSetAttributeValue(aw, "AXFocused", cf_true)
                            break
            except Exception:
                pass

        def _ax_frontmost() -> bool:
            """kAXFrontmost is the one activation channel a TCC-granted helper can trust."""
            if not (HAS_NATIVE_AX and AX is not None and t_pid > 0):
                return False
            try:
                app_ref_fm = AX.AXUIElementCreateApplication(t_pid)
                return AX.AXUIElementSetAttributeValue(app_ref_fm, "AXFrontmost", _cf_bool_true()) == 0
            except Exception:
                return False

        if _frontmost_is_target():
            _raise_windows()
            return

        _ax_frontmost()
        _raise_windows()
        _appkit_activate()
        focused = _wait_frontmost(5)
        if not focused and HAS_NATIVE_AX and AppKit is not None and t_pid > 0:
            # Fast LaunchServices `open -b <bundle_id>` works without AppleEvents Automation TCC!
            try:
                ns_target = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(t_pid)
                bid = str(ns_target.bundleIdentifier() or "") if ns_target is not None else ""
                if bid:
                    subprocess.run(["open", "-b", bid], capture_output=True, timeout=2.5, check=False)
                    focused = _wait_frontmost(8)
            except Exception:
                pass
        if not focused:
            # What a real user does, and the one path the window server always
            # honours: click the empty title-bar strip of the target window. It
            # makes the owning app frontmost/key without touching any control.
            click_win = target_win
            if click_win is None and aliases:
                for w in self.list_windows():
                    if matches_window(w):
                        click_win = w
                        break
            if self._focus_by_title_bar_click(click_win):
                focused = _wait_frontmost(12)
        if not focused:
            subprocess.run(["open", "-a", app_name], capture_output=True, timeout=3, check=False)
            focused = _wait_frontmost(8)
        if not focused:
            subprocess.run(
                ["osascript", "-e", f'tell application "{app_name}" to activate'],
                capture_output=True,
                timeout=2.5,
                check=False,
            )
            focused = _wait_frontmost(10)
        if not focused:
            # Activation on a busy desktop can still settle briefly; give one final short wait.
            _wait_frontmost(20)
        if not (HAS_NATIVE_AX and AppKit is not None and t_pid > 0):
            time.sleep(0.08)
        _raise_windows()
        time.sleep(0.015)

    @staticmethod
    def _pick_title_bar_point(
        bounds: Any,
        front_rects: Sequence[Tuple[float, float, float, float]] = (),
    ) -> Optional[Tuple[float, float]]:
        """Pick an unoccluded point on a window's empty title strip.

        10 pt below the top edge stays above any toolbar control; the left
        84 pt are skipped so the traffic-light buttons are never hit. Points
        covered by a window in front (typically our own floating HUD panel)
        are rejected, because a click there would hit that panel instead.
        """
        try:
            wx, wy, ww, wh = (float(v) for v in bounds)
        except Exception:
            return None
        if ww < 80.0 or wh < 60.0:
            return None
        cy = wy + 10.0
        left = wx + min(84.0, ww * 0.25)
        right = wx + ww - 12.0
        if right <= left:
            return None

        def _covered(cx: float) -> bool:
            for rx, ry, rw, rh in front_rects:
                if rx <= cx <= rx + rw and ry <= cy <= ry + rh:
                    return True
            return False

        center = (left + right) / 2.0
        if not _covered(center):
            return (round(center, 2), round(cy, 2))
        span = right - left
        for step in range(1, 25):
            for cand in (left + span * step / 25.0, right - span * step / 25.0):
                if left <= cand <= right and not _covered(cand):
                    return (round(cand, 2), round(cy, 2))
        return None

    def _focus_by_title_bar_click(self, win: Optional[WindowMeta]) -> bool:
        """Focus a window the way a user does: one HID click on its title strip.

        `NSRunningApplication.activateWithOptions_` and `open -a` are silently
        ignored for daemon/helper processes, which left every foreground run
        stuck behind our own floating panel. Clicking the title strip is handled
        by the window server itself, so it raises and keys the window without
        activating any control inside the app.
        """
        if win is None or not HAS_QUARTZ:
            return False
        try:
            wx, wy = float(win.bounds[0]), float(win.bounds[1])
        except Exception:
            return False
        t_pid = int(getattr(win, "pid", 0) or 0)
        front_rects: List[Tuple[float, float, float, float]] = []
        try:
            info = Quartz.CGWindowListCopyWindowInfo(
                Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
                Quartz.kCGNullWindowID,
            ) or []
        except Exception:
            info = []
        # Walk front-to-back and collect only the windows above our target.
        for w in info:
            try:
                layer = int(w.get("kCGWindowLayer", 0))
                if layer < 0:
                    continue
                b = w.get("kCGWindowBounds") or {}
                rx, ry = float(b.get("X", 0.0)), float(b.get("Y", 0.0))
                rw, rh = float(b.get("Width", 0.0)), float(b.get("Height", 0.0))
            except Exception:
                continue
            if rw < 2.0 or rh < 2.0:
                continue
            if float(w.get("kCGWindowAlpha", 1.0)) <= 0.05:
                continue
            o_pid = int(w.get("kCGWindowOwnerPID", 0))
            o_name = str(w.get("kCGWindowOwnerName") or "")
            if o_pid == t_pid or (abs(rx - wx) < 2.0 and abs(ry - wy) < 2.0):
                break  # reached the target itself; everything after is behind it
            # Ignore system chrome: menu-bar strips and the Dock's full-screen proxy
            # window never swallow a click meant for an app window.
            if o_name in ("Window Server", "Dock", "程序坞", "Control Center", "控制中心",
                          "SystemUIServer", "Spotlight", "聚焦", "TextInputMenuAgent"):
                continue
            if ry <= 60.0 and rh <= 60.0:
                continue
            front_rects.append((rx, ry, rw, rh))
        point = self._pick_title_bar_point(win.bounds, front_rects)
        if point is None:
            return False
        try:
            self.inject_click(point[0], point[1], button="left", click_count=1)
        except Exception:
            return False
        return True

    def _realtime_frontmost_pid_and_name(self) -> Tuple[int, str]:
        """Read true real-time macOS frontmost PID/name even inside a headless daemon with no NSRunLoop."""
        if HAS_NATIVE_AX and AX is not None:
            try:
                sw = AX.AXUIElementCreateSystemWide()
                err_fa, fapp = AX.AXUIElementCopyAttributeValue(sw, "AXFocusedApplication", None)
                if err_fa == 0 and fapp is not None:
                    err_p, ax_pid = AX.AXUIElementGetPid(fapp, None)
                    if err_p == 0 and int(ax_pid or 0) > 0:
                        err_t, ax_title = AX.AXUIElementCopyAttributeValue(fapp, "AXTitle", None)
                        return int(ax_pid), (str(ax_title or "") if err_t == 0 else "")
            except Exception:
                pass
        if HAS_QUARTZ and hasattr(Quartz, "CFRunLoopRunInMode"):
            try:
                Quartz.CFRunLoopRunInMode(Quartz.kCFRunLoopDefaultMode, 0.002, False)
            except Exception:
                pass
        if HAS_NATIVE_AX and AppKit is not None:
            try:
                fa = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
                if fa is not None:
                    return int(fa.processIdentifier()), str(fa.localizedName() or "")
            except Exception:
                pass
        return 0, ""

    def verify_frontmost_matches(self, app_name: Optional[str]) -> Tuple[bool, str]:
        """Verify macOS frontmost application PID matches `app_name` before injecting global HID keyboard events."""
        target = (app_name or self.background_target_app or "").strip()
        if not target or not HAS_NATIVE_AX or (AppKit is None and AX is None):
            return True, ""
        t_pid = self._resolve_target_pid(target)
        if t_pid <= 0:
            return False, f"target_pid_not_found:{target}"
        f_pid, f_name = self._realtime_frontmost_pid_and_name()
        if f_pid == t_pid:
            return True, f_name
        return False, f"frontmost_mismatch(expected={target}[pid={t_pid}],actual={f_name}[pid={f_pid}])"

    def open_url(self, url: str, app_name: Optional[str] = None) -> str:
        """Navigate to `url` by reusing an existing same-origin or blank tab first, returning the opened browser app name."""
        from urllib.parse import urlparse

        parsed = urlparse(url)
        origin_prefix = f"{parsed.scheme}://{parsed.netloc}" if (parsed.scheme and parsed.netloc) else url
        known_browsers = (
            "Google Chrome", "Tabbit Browser", "Tabbit", "页问浏览器",
            "Microsoft Edge", "Arc", "Brave Browser", "Firefox", "Safari", "Safari浏览器",
        )
        # Prefer Chromium browsers over Safari when picking a browser to open URLs
        # (macOS Safari blocks self-signed intranet HTTPS sites with a TouchID/OS password modal!).
        def _configured_preferred_browser() -> Optional[str]:
            try:
                from pathlib import Path as _P
                sp = _P.home() / ".config" / "omni-ui-pilot" / "settings.json"
                be = ""
                if sp.exists():
                    be = str((json.loads(sp.read_text(encoding="utf-8")) or {}).get("browser_engine") or "").strip().lower()
            except Exception:
                be = ""
            b_map = {
                "tabbit": ("Tabbit Browser", "/Applications/Tabbit Browser.app"),
                "chrome": ("Google Chrome", "/Applications/Google Chrome.app"),
                "edge": ("Microsoft Edge", "/Applications/Microsoft Edge.app"),
                "safari": ("Safari", "/Applications/Safari.app"),
                "brave": ("Brave Browser", "/Applications/Brave Browser.app"),
                "firefox": ("Firefox", "/Applications/Firefox.app"),
                "chromium": ("Chromium", "/Applications/Chromium.app"),
                "arc": ("Arc", "/Applications/Arc.app"),
            }
            if be in b_map and os.path.exists(b_map[be][1]):
                return b_map[be][0]
            if os.path.exists("/Applications/Tabbit Browser.app"):
                return "Tabbit Browser"
            return None

        browser_candidates: List[str] = []
        if app_name and any(k in app_name.lower() for k in ("chrome", "safari", "edge", "arc", "brave", "firefox", "tabbit", "chromium", "页问")):
            browser_candidates.append(app_name)
        if not browser_candidates:
            # 1) Always honor user's configured browser_engine (e.g. Tabbit Browser) FIRST, never letting an open Arc window hijack URLs!
            pref_cfg_b = _configured_preferred_browser()
            if pref_cfg_b:
                browser_candidates.append(pref_cfg_b)
            # 2) Then prefer Tabbit / Chrome / Edge ahead of Arc and Safari among running windows
            priority_running = (
                "Tabbit Browser", "页问浏览器", "Tabbit",
                "Google Chrome", "Microsoft Edge", "Brave Browser", "Arc", "Safari", "Safari浏览器",
            )
            try:
                running_set = {(w.app_name or "").strip() for w in self.list_windows() if (w.app_name or "").strip()}
                for pb in priority_running:
                    if pb in running_set and pb not in browser_candidates:
                        browser_candidates.append(pb)
            except Exception:
                pass
            # 3) Then prefer installed Chromium desktop browsers (Tabbit first!) ahead of Arc and Safari
            for b_nm, b_path in (
                ("Tabbit Browser", "/Applications/Tabbit Browser.app"),
                ("Tabbit", "/Applications/Tabbit.app"),
                ("Google Chrome", "/Applications/Google Chrome.app"),
                ("Microsoft Edge", "/Applications/Microsoft Edge.app"),
                ("Brave Browser", "/Applications/Brave Browser.app"),
                ("Arc", "/Applications/Arc.app"),
                ("Safari", "/Applications/Safari.app"),
            ):
                if b_nm not in browser_candidates and os.path.exists(b_path):
                    browser_candidates.append(b_nm)
            if "Safari" not in browser_candidates:
                browser_candidates.append("Safari")

        def _canonical_open_app_name(raw_nm: str) -> str:
            low_n = (raw_nm or "").strip().lower()
            if low_n in ("页问浏览器", "页问", "tabbit") and os.path.exists("/Applications/Tabbit Browser.app"):
                return "Tabbit Browser"
            if low_n == "safari浏览器":
                return "Safari"
            return raw_nm

        for raw_b_app in browser_candidates:
            b_app = _canonical_open_app_name(raw_b_app)
            if not b_app:
                continue
            low_b = b_app.lower()
            if "firefox" in low_b:
                continue
            if "safari" in low_b:
                jxa = f"""
                function run() {{
                  const app = Application({json.dumps(b_app)});
                  if (!app.running() || app.windows.length === 0) return 'NO_WIN';
                  const prefix = {json.dumps(origin_prefix)};
                  const target = {json.dumps(url)};
                  for (let w = 0; w < app.windows.length; w++) {{
                    const tabs = app.windows[w].tabs();
                    for (let t = 0; t < tabs.length; t++) {{
                      const u = String(tabs[t].url() || '');
                      if (u.startsWith(prefix) || u === '' || u === 'favorites://' || u === 'about:blank') {{
                        tabs[t].url = target;
                        app.windows[w].currentTab = tabs[t];
                        app.activate();
                        return 'REUSED';
                      }}
                    }}
                  }}
                  return 'NO_MATCH';
                }}
                """
            else:
                jxa = f"""
                function run() {{
                  const sys = Application('System Events');
                  if (!sys.processes.whose({{name: {json.dumps(b_app)}}}).length) return 'NOT_RUNNING';
                  const app = Application({json.dumps(b_app)});
                  if (!app.windows || app.windows.length === 0) return 'NO_WIN';
                  const prefix = {json.dumps(origin_prefix)};
                  const target = {json.dumps(url)};
                  for (let w = 0; w < app.windows.length; w++) {{
                    const tabs = app.windows[w].tabs();
                    for (let t = 0; t < tabs.length; t++) {{
                      const u = String(tabs[t].url() || '');
                      if (u.startsWith(prefix) || u === 'about:blank' || u.startsWith('chrome://newtab')) {{
                        app.windows[w].activeTabIndex = t + 1;
                        tabs[t].url = target;
                        app.activate();
                        return 'REUSED';
                      }}
                    }}
                  }}
                  return 'NO_MATCH';
                }}
                """
            try:
                proc = subprocess.run(
                    ["osascript", "-l", "JavaScript", "-e", jxa],
                    capture_output=True,
                    text=True,
                    timeout=3.0,
                    check=False,
                )
                if proc.returncode == 0 and "REUSED" in (proc.stdout or ""):
                    time.sleep(0.35)
                    return b_app
            except Exception:
                pass

        chosen_app = _canonical_open_app_name(browser_candidates[0]) if browser_candidates else "Safari"
        cmd = ["open"]
        if self.background_mode:
            cmd.append("-g")
        if chosen_app:
            cmd.extend(["-a", chosen_app])
        cmd.append(url)
        subprocess.run(cmd, capture_output=True, timeout=5, check=False)
        # Wait briefly for browser window to appear and activate
        for _ in range(10):
            time.sleep(0.15)
            try:
                if self._resolve_target_pid(chosen_app) > 0:
                    break
            except Exception:
                break
        if not self.background_mode:
            try:
                self.focus_app(chosen_app)
            except Exception:
                pass
        return chosen_app

    def _resolve_background_pid_and_wid(self, lx: Optional[float] = None, ly: Optional[float] = None) -> Tuple[int, int]:
        """Resolve `(pid, window_id)` for background CGEventPostToPid dispatch without moving global cursor."""
        wins = self.list_windows()
        if self.background_target_app:
            low = self.background_target_app.lower()
            t_pid = self._resolve_target_pid(self.background_target_app)
            matched = [
                w for w in wins
                if (t_pid > 0 and w.pid == t_pid) or low in w.app_name.lower() or low in w.title.lower()
            ]
            if lx is not None and ly is not None:
                for w in matched:
                    wx, wy, ww, wh = w.bounds
                    if wx <= lx <= wx + ww and wy <= ly <= wy + wh:
                        return w.pid, int(w.window_id or 0)
            if matched:
                return matched[0].pid, int(matched[0].window_id or 0)
            if t_pid > 0:
                return t_pid, 0
        if lx is not None and ly is not None:
            for w in wins:
                wx, wy, ww, wh = w.bounds
                if wx <= lx <= wx + ww and wy <= ly <= wy + wh:
                    return w.pid, int(w.window_id or 0)
        raise RuntimeError(
            f"ENV_BACKGROUND_TARGET_NOT_FOUND: cannot resolve background PID/window for '{self.background_target_app}'"
        )

    def _check_bound_window(self, wins, pid):
        candidates = [w for w in wins if w.pid == pid and w.window_id and pid > 0]
        if len(candidates) != 1 or not self.background_mode:
            raise RuntimeError('ERR_BG_FOCUS_NOT_ACQUIRED: need one visible target window')
        win = candidates[0]
        identity = (pid, win.window_id)
        # A Finder navigation or a window being replaced may allocate a new
        # CGWindowID while this PID still has exactly one actionable window.
        # Rebind only that unique same-process window; never choose among two.
        self._bound_window = identity
        return win

    def _check_ax_owner(self, element):
        if self.strict_background:
            err, pid = AX.AXUIElementGetPid(element, None)
            if err or not self._bound_window or pid != self._bound_window[0]:
                raise RuntimeError('ERR_BG_FOCUS_NOT_ACQUIRED: unbound AX element')
            self._check_bound_window(self.list_windows(), pid)

    def perform_background_ax_click(self, node_id: str) -> bool:
        """True zero-cursor, zero-focus-steal background click via AXUIElementPerformAction.

        Checks `el` and up to 2 non-window `AXParent` containers (e.g. Finder sidebar `AXStaticText`
        inside an `AXCell` whose action is `AXOpen`, or label inside `AXButton` with `AXPress`).
        """
        self.last_ax_error = ""
        self.last_ax_attempted = False
        if not HAS_NATIVE_AX or AX is None:
            self.last_ax_error = "native AX unavailable"
            return False
        el = self._ax_element_cache.get(node_id)
        if el is None:
            self.last_ax_error = "node id not in current AX snapshot"
            return False
        container_stop_roles = {"AXWindow", "AXApplication", "AXOutline", "AXTable", "AXList", "AXScrollArea", "AXSplitGroup"}
        cur = el
        attempts = []
        for depth in range(3):
            if cur is None:
                break
            try:
                if depth > 0:
                    err_r, role_v = AX.AXUIElementCopyAttributeValue(cur, "AXRole", None)
                    if err_r == 0 and str(role_v or "") in container_stop_roles:
                        break
                err_a, acts_v = AX.AXUIElementCopyActionNames(cur, None)
                act_list = [str(a) for a in (acts_v or [])] if err_a == 0 else []
                role_name = "unknown"
                if depth > 0:
                    err_r, role_v = AX.AXUIElementCopyAttributeValue(cur, "AXRole", None)
                    if err_r == 0:
                        role_name = str(role_v or "unknown")
                attempts.append(f"{role_name}:{depth}:{','.join(act_list) or 'no-actions'}")
                chosen_act = ""
                for candidate in ("AXPress", "AXOpen", "AXConfirm", "AXPick"):
                    if candidate in act_list:
                        chosen_act = candidate
                        break
                if not chosen_act and depth == 0 and not act_list:
                    # Some custom controls don't advertise ActionNames until invoked; only probe AXPress on depth 0 if truly pressable role
                    err_r0, role_0 = AX.AXUIElementCopyAttributeValue(cur, "AXRole", None)
                    if err_r0 == 0 and str(role_0 or "") in ("AXButton", "AXCheckBox", "AXRadioButton", "AXMenuItem", "AXPopUpButton", "AXTab"):
                        chosen_act = "AXPress"
                if chosen_act:
                    self._check_ax_owner(cur)
                    self.last_ax_attempted = True
                    err = AX.AXUIElementPerformAction(cur, chosen_act)
                    if err == 0:
                        self.last_ax_action = f'{chosen_act}:{depth}'
                        self.invalidate_ocr_cache()
                        return True
                    attempts.append(f'perform:{chosen_act}:depth={depth}:err={err}')
                    # Finder can mutate its sidebar selection/window even when
                    # AXOpen returns attribute unsupported. Do not probe another
                    # ancestor after this attempt: the action may already have
                    # taken effect and a second AX action could duplicate it.
                    self.last_ax_action = f'{chosen_act}:{depth}:err={err}'
                    self.last_ax_error = "AX action attempted with non-zero result (" + " | ".join(attempts[:6]) + ")"
                    self.invalidate_ocr_cache()
                    return False
                err_p, parent_el = AX.AXUIElementCopyAttributeValue(cur, "AXParent", None)
                cur = parent_el if err_p == 0 else None
            except RuntimeError:
                raise
            except Exception as exc:
                self.last_ax_error = f"AX API error at depth {depth}: {type(exc).__name__}: {str(exc)[:120]}"
                return False
        self.last_ax_error = "no AX action on target/ancestors (" + " | ".join(attempts[:6]) + ")"
        return False

    def can_perform_background_ax_action(self, node_id: str) -> bool:
        """Probe the same AX action chain as perform_background_ax_click without invoking it.

        Used only to disambiguate a label repeated in a window title and a
        clickable sidebar row. It never treats an arbitrary non-actionable text
        node (e.g. a window title) as clickable.
        """
        if not HAS_NATIVE_AX or AX is None:
            return False
        el = self._ax_element_cache.get(node_id)
        if el is None:
            return False
        container_stop_roles = {"AXWindow", "AXApplication", "AXOutline", "AXTable", "AXList", "AXScrollArea", "AXSplitGroup"}
        cur = el
        for depth in range(3):
            if cur is None:
                return False
            try:
                if depth > 0:
                    err_r, role_v = AX.AXUIElementCopyAttributeValue(cur, "AXRole", None)
                    if err_r == 0 and str(role_v or "") in container_stop_roles:
                        return False
                err_a, acts_v = AX.AXUIElementCopyActionNames(cur, None)
                act_list = [str(a) for a in (acts_v or [])] if err_a == 0 else []
                if any(a in act_list for a in ("AXPress", "AXOpen", "AXConfirm", "AXPick")):
                    return True
                if depth == 0 and not act_list:
                    err_r0, role_0 = AX.AXUIElementCopyAttributeValue(cur, "AXRole", None)
                    if err_r0 == 0 and str(role_0 or "") in ("AXButton", "AXCheckBox", "AXRadioButton", "AXMenuItem", "AXPopUpButton", "AXTab"):
                        return True
                err_p, parent_el = AX.AXUIElementCopyAttributeValue(cur, "AXParent", None)
                cur = parent_el if err_p == 0 else None
            except Exception:
                return False
        return False

    def read_node_text(self, node_id: str) -> Optional[str]:
        """Read current AXValue / AXTitle directly from a cached macOS AX element (zero screenshot)."""
        if not HAS_NATIVE_AX or AX is None:
            return None
        el = self._ax_element_cache.get(node_id)
        if el is None:
            return None
        try:
            err_r, raw_role = AX.AXUIElementCopyAttributeValue(el, "AXRole", None)
            if err_r == 0 and str(raw_role or "") == "AXSecureTextField":
                return "[REDACTED_PASSWORD]"
            for attr in ("AXValue", "AXTitle", "AXDescription"):
                err_v, val = AX.AXUIElementCopyAttributeValue(el, attr, None)
                if err_v == 0 and val is not None:
                    s = str(val).strip()
                    if s:
                        return s
        except Exception:
            return None
        return ""

    def select_text_in_node(
        self,
        node_id: str,
        target_text: str,
        *,
        mode: str = "select",
        before_context: str = "",
        after_context: str = "",
    ) -> Tuple[bool, str]:
        """Surgically set `AXSelectedTextRange` (UTF-16 CFRange) on a writable AX text element."""
        if not HAS_NATIVE_AX or AX is None or Foundation is None:
            return False, "SELECT_TEXT_AX_UNAVAILABLE"
        el = self._ax_element_cache.get(node_id)
        if el is None:
            return False, "SELECT_TEXT_NODE_NOT_IN_SNAPSHOT"
        try:
            self._check_ax_owner(el)
            err_w, settable = AX.AXUIElementIsAttributeSettable(el, "AXSelectedTextRange", None)
            if err_w == 0 and not bool(settable):
                return False, "SELECT_TEXT_NOT_WRITABLE"
            err_v, val = AX.AXUIElementCopyAttributeValue(el, "AXValue", None)
            if err_v != 0 or not isinstance(val, str):
                return False, "SELECT_TEXT_VALUE_UNREADABLE"
            from cua_hardening import compute_utf16_selection_range

            u16_range, reason = compute_utf16_selection_range(
                val,
                target_text,
                mode=mode,
                before_context=before_context,
                after_context=after_context,
            )
            if u16_range is None:
                return False, reason
            cf_range = Foundation.CFRange(u16_range[0], u16_range[1])
            ax_val = AX.AXValueCreate(AX.kAXValueCFRangeType, cf_range)
            if ax_val is None:
                return False, "SELECT_TEXT_AXVALUE_CREATE_FAILED"
            err_set = AX.AXUIElementSetAttributeValue(el, "AXSelectedTextRange", ax_val)
            if err_set != 0:
                return False, f"SELECT_TEXT_AX_ERROR:{err_set}"
            self.invalidate_ocr_cache()
            return True, f"selected_utf16_range:{u16_range[0]}:{u16_range[1]}"
        except Exception as exc:
            return False, f"SELECT_TEXT_EXCEPTION:{type(exc).__name__}:{str(exc)[:100]}"

    def replace_selected_text_in_node(self, node_id: str, replacement: str) -> Tuple[bool, str]:
        """Replace the active `AXSelectedTextRange` directly via `AXSelectedText` (zero focus steal, zero clipboard)."""
        if not HAS_NATIVE_AX or AX is None:
            return False, "REPLACE_SELECTED_AX_UNAVAILABLE"
        el = self._ax_element_cache.get(node_id)
        if el is None:
            return False, "REPLACE_SELECTED_NODE_NOT_IN_SNAPSHOT"
        try:
            self._check_ax_owner(el)
            err_w, settable = AX.AXUIElementIsAttributeSettable(el, "AXSelectedText", None)
            if err_w == 0 and not bool(settable):
                return False, "REPLACE_SELECTED_NOT_WRITABLE"
            err_set = AX.AXUIElementSetAttributeValue(el, "AXSelectedText", str(replacement))
            if err_set != 0:
                return False, f"REPLACE_SELECTED_AX_ERROR:{err_set}"
            self.invalidate_ocr_cache()
            return True, "replaced_via_ax_selected_text"
        except Exception as exc:
            return False, f"REPLACE_SELECTED_EXCEPTION:{type(exc).__name__}:{str(exc)[:100]}"

    def release_held_input(self, rec: Any) -> None:
        """Release a single held keyboard key or mouse button tracked by `HeldInputsTracker`."""
        if not HAS_QUARTZ:
            return
        src = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStatePrivate)
        kind = str(getattr(rec, "kind", "") or "")
        code = str(getattr(rec, "code", "") or "").lower()
        if kind == "mouse":
            cur = self.last_synthetic_cursor or (0.0, 0.0)
            p = Quartz.CGPointMake(float(cur[0]), float(cur[1]))
            btn_map = {
                "left": (Quartz.kCGEventLeftMouseUp, Quartz.kCGMouseButtonLeft),
                "right": (Quartz.kCGEventRightMouseUp, Quartz.kCGMouseButtonRight),
                "middle": (Quartz.kCGEventOtherMouseUp, Quartz.kCGMouseButtonCenter),
            }
            ev_t, btn = btn_map.get(code, btn_map["left"])
            up = Quartz.CGEventCreateMouseEvent(src, ev_t, p, btn)
            Quartz.CGEventSetFlags(up, 0)
            self._post_cg_event(up, lx=cur[0], ly=cur[1], is_mouse=True)
        elif kind == "key":
            mod_codes = {"cmd": 55, "command": 55, "shift": 56, "alt": 58, "option": 58, "ctrl": 59, "control": 59}
            kc = mod_codes.get(code, MAC_KEYCODES.get(code))
            if kc is not None:
                up = Quartz.CGEventCreateKeyboardEvent(src, int(kc), False)
                Quartz.CGEventSetFlags(up, 0)
                self._post_cg_event(up, is_mouse=False)

    def perform_background_ax_set_value(self, node_id: str, text: str) -> bool:
        """True zero-cursor, zero-focus-steal background text input via AXValue for native AX textfields."""
        if not HAS_NATIVE_AX or AX is None:
            return False
        el = self._ax_element_cache.get(node_id)
        if el is None:
            return False
        try:
            self._check_ax_owner(el)
            err = AX.AXUIElementSetAttributeValue(el, "AXValue", str(text))
            if err == 0:
                self.invalidate_ocr_cache()
                return True
        except Exception:
            return False
        return False

    def snapshot_user_desktop_state(self) -> Dict[str, Any]:
        """Snapshot current physical cursor & real-time foreground app PID/name so atomic_restore_fallback never strands the user."""
        snap: Dict[str, Any] = {"cursor": None, "front_pid": 0, "front_name": ""}
        if HAS_QUARTZ:
            loc = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
            snap["cursor"] = (float(loc.x), float(loc.y))
        f_pid, f_name = self._realtime_frontmost_pid_and_name()
        if f_pid > 0:
            snap["front_pid"] = f_pid
        if f_name:
            snap["front_name"] = f_name
        return snap

    def restore_user_desktop_state(self, snap: Dict[str, Any]) -> None:
        """Instantly warp cursor back and reliably restore user's original foreground app after atomic Qt/non-AX fallback."""
        cur = snap.get("cursor")

        def _warp_cursor() -> None:
            if HAS_QUARTZ and cur is not None:
                try:
                    Quartz.CGWarpMouseCursorPosition(Quartz.CGPointMake(float(cur[0]), float(cur[1])))
                    self.last_synthetic_cursor = (float(cur[0]), float(cur[1]))
                    self._last_synthetic_cursor_ts = time.monotonic()
                except Exception:
                    pass

        _warp_cursor()
        fpid = int(snap.get("front_pid") or 0)
        if not (HAS_NATIVE_AX and fpid > 0):
            return
        cur_pid, _ = self._realtime_frontmost_pid_and_name()
        if cur_pid == fpid:
            return
        if AX is not None:
            try:
                import CoreFoundation as _CF
                cf_true = getattr(_CF, "kCFBooleanTrue", True)
                AX.AXUIElementSetAttributeValue(AX.AXUIElementCreateApplication(fpid), "AXFrontmost", cf_true)
            except Exception:
                pass
        bundle_id = ""
        if AppKit is not None:
            try:
                prev_app = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(fpid)
                if prev_app is not None:
                    bundle_id = str(prev_app.bundleIdentifier() or "")
                    prev_app.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
            except Exception:
                pass
        for _ in range(5):
            if self._realtime_frontmost_pid_and_name()[0] == fpid:
                _warp_cursor()
                return
            time.sleep(0.015)
        # Fallback 1 (ZERO AppleEvents/Automation TCC required): LaunchServices `open -b <bundle_id>`
        if bundle_id:
            try:
                subprocess.run(["open", "-b", bundle_id], capture_output=True, timeout=2.5, check=False)
                for _ in range(10):
                    if self._realtime_frontmost_pid_and_name()[0] == fpid:
                        _warp_cursor()
                        return
                    time.sleep(0.015)
            except Exception:
                pass
        # Fallback 2 (pure Accessibility/HID, ZERO Automation TCC): click empty title-bar strip of user's window, then warp cursor back
        if not self.strict_background:
            prev_win = None
            try:
                for w in self.list_windows():
                    if w.pid == fpid:
                        prev_win = w
                        break
            except Exception:
                prev_win = None
            if prev_win is not None:
                prev_bg = self.background_mode
                try:
                    self.background_mode = False
                    if self._focus_by_title_bar_click(prev_win):
                        for _ in range(10):
                            if self._realtime_frontmost_pid_and_name()[0] == fpid:
                                break
                            time.sleep(0.015)
                finally:
                    self.background_mode = prev_bg
                    _warp_cursor()
                if self._realtime_frontmost_pid_and_name()[0] == fpid:
                    return
        # Fallback 3 (for callers that DO hold System Events Automation TCC)
        try:
            subprocess.run(
                [
                    "osascript",
                    "-e",
                    f'tell application "System Events" to set frontmost of first process whose unix id is {fpid} to true',
                ],
                capture_output=True,
                timeout=2.0,
                check=False,
            )
            for _ in range(6):
                if self._realtime_frontmost_pid_and_name()[0] == fpid:
                    break
                time.sleep(0.015)
        except Exception:
            pass
        _warp_cursor()

    def _post_cg_event(self, ev: Any, lx: Optional[float] = None, ly: Optional[float] = None, is_mouse: bool = False) -> None:
        """Post CGEvent to HID stream (Drive mode) OR directly to target PID with window fields 91/92 (Background mode)."""
        if self.strict_background:
            raise RuntimeError('ERR_BG_FOCUS_NOT_ACQUIRED: AX-only request')
        if not self.background_mode:
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
            return
        pid, wid = self._resolve_background_pid_and_wid(lx=lx, ly=ly)
        if is_mouse and wid > 0:
            # Field 91: kCGMouseEventWindowUnderMousePointer, Field 92: kCGMouseEventWindowUnderMousePointerThatCanHandleThisEvent
            Quartz.CGEventSetIntegerValueField(ev, 91, int(wid))
            Quartz.CGEventSetIntegerValueField(ev, 92, int(wid))
        Quartz.CGEventPostToPid(int(pid), ev)

    def inject_click(self, lx: float, ly: float, button: str = "left", click_count: int = 1) -> None:
        if not HAS_QUARTZ:
            raise RuntimeError("Quartz required for high-precision click injection")
        src = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStatePrivate)
        pt = Quartz.CGPointMake(float(lx), float(ly))
        if not self.background_mode:
            move_ev = Quartz.CGEventCreateMouseEvent(src, Quartz.kCGEventMouseMoved, pt, Quartz.kCGMouseButtonLeft)
            Quartz.CGEventSetFlags(move_ev, 0)
            self._post_cg_event(move_ev, lx=lx, ly=ly, is_mouse=True)
            time.sleep(0.010)  # Hover settle so Blink/WebKit/Electron updates hit-test target

        if button == "right":
            down_type, up_type, btn = Quartz.kCGEventRightMouseDown, Quartz.kCGEventRightMouseUp, Quartz.kCGMouseButtonRight
        else:
            down_type, up_type, btn = Quartz.kCGEventLeftMouseDown, Quartz.kCGEventLeftMouseUp, Quartz.kCGMouseButtonLeft

        for c in range(1, click_count + 1):
            down = Quartz.CGEventCreateMouseEvent(src, down_type, pt, btn)
            Quartz.CGEventSetFlags(down, 0)
            Quartz.CGEventSetIntegerValueField(down, Quartz.kCGMouseEventClickState, c)
            self._post_cg_event(down, lx=lx, ly=ly, is_mouse=True)
            time.sleep(0.016)  # Press dwell prevents dropped mousedown->focus on <input type="password">
            up = Quartz.CGEventCreateMouseEvent(src, up_type, pt, btn)
            Quartz.CGEventSetFlags(up, 0)
            Quartz.CGEventSetIntegerValueField(up, Quartz.kCGMouseEventClickState, c)
            self._post_cg_event(up, lx=lx, ly=ly, is_mouse=True)
            if c < click_count:
                time.sleep(0.012)

        time.sleep(0.020)
        if not self.background_mode:
            self.last_synthetic_cursor = (float(lx), float(ly))
            self.last_synthetic_ts = time.time()

    def inject_hover(self, lx: float, ly: float) -> None:
        if not HAS_QUARTZ:
            raise RuntimeError("Quartz required for hover injection")
        src = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStatePrivate)
        pt = Quartz.CGPointMake(float(lx), float(ly))
        mv = Quartz.CGEventCreateMouseEvent(src, Quartz.kCGEventMouseMoved, pt, Quartz.kCGMouseButtonLeft)
        Quartz.CGEventSetFlags(mv, 0)
        self._post_cg_event(mv, lx=lx, ly=ly, is_mouse=True)
        time.sleep(0.025)
        if not self.background_mode:
            self.last_synthetic_cursor = (float(lx), float(ly))
            self.last_synthetic_ts = time.time()

    def inject_scroll(self, lx: float, ly: float, delta_x: float = 0.0, delta_y: float = 300.0) -> None:
        """Scroll at `(lx, ly)`. Unified cross-OS convention: `delta_y > 0` scrolls content DOWN (advances page)."""
        if not HAS_QUARTZ:
            raise RuntimeError("Quartz required for scroll wheel injection")
        if not self.background_mode:
            self.inject_hover(lx, ly)
        src = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStatePrivate)
        wheel_y = -int(round(delta_y))
        wheel_x = -int(round(delta_x))
        ev = Quartz.CGEventCreateScrollWheelEvent(src, Quartz.kCGScrollEventUnitPixel, 2, wheel_y, wheel_x)
        Quartz.CGEventSetLocation(ev, Quartz.CGPointMake(float(lx), float(ly)))
        Quartz.CGEventSetFlags(ev, 0)
        self._post_cg_event(ev, lx=lx, ly=ly, is_mouse=True)
        time.sleep(0.040)
        if not self.background_mode:
            self.last_synthetic_ts = time.time()

    def inject_drag(
        self,
        start_x: float,
        start_y: float,
        end_x: float,
        end_y: float,
        duration_ms: int = 240,
        closed_loop: bool = False,
    ) -> None:
        if not HAS_QUARTZ:
            raise RuntimeError("Quartz required for mouse drag injection")
        src = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStatePrivate)
        p0 = Quartz.CGPointMake(float(start_x), float(start_y))
        if not self.background_mode:
            mv = Quartz.CGEventCreateMouseEvent(src, Quartz.kCGEventMouseMoved, p0, Quartz.kCGMouseButtonLeft)
            Quartz.CGEventSetFlags(mv, 0)
            self._post_cg_event(mv, lx=start_x, ly=start_y, is_mouse=True)
            time.sleep(0.015)

        down = Quartz.CGEventCreateMouseEvent(src, Quartz.kCGEventLeftMouseDown, p0, Quartz.kCGMouseButtonLeft)
        Quartz.CGEventSetFlags(down, 0)
        self._post_cg_event(down, lx=start_x, ly=start_y, is_mouse=True)
        time.sleep(0.025 if closed_loop else 0.020)

        if closed_loop:
            for i in range(1, 9):
                t = 0.75 * (i / 8.0)
                ix, iy = float(start_x + (end_x - start_x) * t), float(start_y + (end_y - start_y) * t)
                dr = Quartz.CGEventCreateMouseEvent(src, Quartz.kCGEventLeftMouseDragged, Quartz.CGPointMake(ix, iy), Quartz.kCGMouseButtonLeft)
                Quartz.CGEventSetFlags(dr, 0)
                self._post_cg_event(dr, lx=ix, ly=iy, is_mouse=True)
                time.sleep(max(0.008, (duration_ms * 0.65 / 1000.0) / 8.0))
            _ = Quartz.CGWindowListCreateImage(
                Quartz.CGRectMake(float(min(start_x, end_x)), float(min(start_y, end_y)), 64.0, 64.0),
                Quartz.kCGWindowListOptionOnScreenOnly,
                Quartz.kCGNullWindowID,
                Quartz.kCGWindowImageDefault,
            )
            time.sleep(0.025)
            for j in range(1, 7):
                t = 0.75 + 0.25 * (j / 6.0)
                jx, jy = float(start_x + (end_x - start_x) * t), float(start_y + (end_y - start_y) * t)
                dr2 = Quartz.CGEventCreateMouseEvent(src, Quartz.kCGEventLeftMouseDragged, Quartz.CGPointMake(jx, jy), Quartz.kCGMouseButtonLeft)
                Quartz.CGEventSetFlags(dr2, 0)
                self._post_cg_event(dr2, lx=jx, ly=jy, is_mouse=True)
                time.sleep(max(0.010, (duration_ms * 0.35 / 1000.0) / 6.0))
            time.sleep(0.035)
        else:
            # Smooth cosine ease-in-out drag curve (60-120Hz cadence, zero jerky linear start/stop)
            steps = max(14, min(28, int(round(max(120, duration_ms) / 11.0))))
            step_sleep = max(0.006, (duration_ms / 1000.0) / steps)
            for i in range(1, steps + 1):
                u = i / float(steps)
                t = 0.5 - 0.5 * math.cos(math.pi * u)
                ix = float(start_x + (end_x - start_x) * t)
                iy = float(start_y + (end_y - start_y) * t)
                dr = Quartz.CGEventCreateMouseEvent(src, Quartz.kCGEventLeftMouseDragged, Quartz.CGPointMake(ix, iy), Quartz.kCGMouseButtonLeft)
                Quartz.CGEventSetFlags(dr, 0)
                self._post_cg_event(dr, lx=ix, ly=iy, is_mouse=True)
                time.sleep(step_sleep)

        p1 = Quartz.CGPointMake(float(end_x), float(end_y))
        up = Quartz.CGEventCreateMouseEvent(src, Quartz.kCGEventLeftMouseUp, p1, Quartz.kCGMouseButtonLeft)
        Quartz.CGEventSetFlags(up, 0)
        self._post_cg_event(up, lx=end_x, ly=end_y, is_mouse=True)
        time.sleep(0.025)
        if not self.background_mode:
            self.last_synthetic_cursor = (float(end_x), float(end_y))
            self.last_synthetic_ts = time.time()

    def type_unicode_direct(self, text: str, event_interval_ms: float = 0.25) -> None:
        """Inject text directly via private-source Quartz Unicode events with flags=0 (immune to sticky Cmd/Ctrl & IME!)."""
        if not HAS_QUARTZ:
            raise RuntimeError("Quartz required for direct Unicode key injection")
        src = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStatePrivate)
        gap_s = max(0.0, min(0.05, float(event_interval_ms) / 1000.0))
        for ch in text:
            # CoreGraphics `CGEventKeyboardSetUnicodeString` takes UTF-16 UniChar count (2 for non-BMP emoji, 1 for BMP)!
            u16_len = len(ch.encode("utf-16-le")) // 2
            down = Quartz.CGEventCreateKeyboardEvent(src, 0, True)
            Quartz.CGEventSetFlags(down, 0)
            Quartz.CGEventKeyboardSetUnicodeString(down, u16_len, ch)
            self._post_cg_event(down, is_mouse=False)
            if gap_s > 0.0:
                time.sleep(gap_s)
            up = Quartz.CGEventCreateKeyboardEvent(src, 0, False)
            Quartz.CGEventSetFlags(up, 0)
            Quartz.CGEventKeyboardSetUnicodeString(up, u16_len, ch)
            self._post_cg_event(up, is_mouse=False)
            if gap_s > 0.0:
                time.sleep(gap_s)

    def paste_unicode_text(
        self,
        text: str,
        settle_ms: int = 95,
        concealed: bool = False,
        fmt: str = "text",
        verify_consumed: bool = False,
        paste_read_timeout_ms: int = 1000,
    ) -> None:
        """Safe UTF-8/HTML clipboard paste with `TransientType`, multi-format backup (32MB cap), and concurrent-copy guard."""
        if self.background_mode:
            self.type_unicode_direct(text)
            time.sleep(max(0.04, settle_ms / 1000.0))
            return
        if AppKit is not None and Foundation is not None and hasattr(AppKit, "NSPasteboard"):
            from cua_hardening import should_restore_clipboard

            pb = AppKit.NSPasteboard.generalPasteboard()
            str_type = getattr(AppKit, "NSPasteboardTypeString", "public.utf8-plain-text")
            html_type = getattr(AppKit, "NSPasteboardTypeHTML", "public.html")
            max_clip_bytes = 32 * 1024 * 1024
            saved_formats: List[Tuple[str, Any]] = []
            saved_bytes = 0
            try:
                cur_types = list(pb.types() or [])
                for tp in cur_types:
                    tp_s = str(tp)
                    if tp_s.startswith("org.nspasteboard."):
                        continue
                    data_obj = pb.dataForType_(tp)
                    if data_obj is not None:
                        d_len = int(data_obj.length())
                        if saved_bytes + d_len <= max_clip_bytes:
                            saved_formats.append((tp_s, data_obj))
                            saved_bytes += d_len
            except Exception:
                saved_formats = []

            empty_data = Foundation.NSData.data()
            eff_fmt = (fmt or "text").strip().lower()
            types = [str_type]
            if eff_fmt == "html":
                types.insert(0, html_type)
            types.extend(["org.nspasteboard.TransientType", "org.nspasteboard.AutoGeneratedType"])
            if concealed:
                types.append("org.nspasteboard.ConcealedType")

            cc_after_write = -1
            try:
                pb.clearContents()
                pb.declareTypes_owner_(types, None)
                if eff_fmt == "html":
                    html_bytes = str(text).encode("utf-8")
                    pb.setData_forType_(Foundation.NSData.dataWithBytes_length_(html_bytes, len(html_bytes)), html_type)
                    plain_fb = re.sub(r"<[^>]+>", "", str(text))
                    pb.setString_forType_(plain_fb, str_type)
                else:
                    pb.setString_forType_(str(text), str_type)
                for m_t in ("org.nspasteboard.TransientType", "org.nspasteboard.AutoGeneratedType", *(["org.nspasteboard.ConcealedType"] if concealed else [])):
                    pb.setData_forType_(empty_data, m_t)
                cc_after_write = int(pb.changeCount())
                self.send_hotkey(["cmd", "v"])
                wait_s = max(0.06, settle_ms / 1000.0)
                if verify_consumed:
                    # Wait boundedly for target app focus/value reflection when explicitly requested
                    deadline_v = time.monotonic() + max(wait_s, min(2.0, float(paste_read_timeout_ms) / 1000.0))
                    time.sleep(wait_s)
                    consumed = True
                    if HAS_NATIVE_AX and AX is not None:
                        try:
                            sys_el = AX.AXUIElementCreateSystemWide()
                            err_f, foc_el = AX.AXUIElementCopyAttributeValue(sys_el, "AXFocusedUIElement", None)
                            if err_f == 0 and foc_el is not None:
                                err_r, role_f = AX.AXUIElementCopyAttributeValue(foc_el, "AXRole", None)
                                if err_r == 0 and str(role_f or "") != "AXSecureTextField":
                                    probe_txt = str(text).strip()[:24]
                                    if probe_txt:
                                        consumed = False
                                        while time.monotonic() < deadline_v:
                                            err_v, val_f = AX.AXUIElementCopyAttributeValue(foc_el, "AXValue", None)
                                            if err_v == 0 and isinstance(val_f, str) and probe_txt in val_f:
                                                consumed = True
                                                break
                                            time.sleep(0.04)
                        except Exception:
                            consumed = True
                    if not consumed:
                        raise RuntimeError("PASTE_NOT_CONSUMED: 目标控件未消费剪贴板粘贴内容")
                else:
                    time.sleep(wait_s)
            finally:
                try:
                    # Only restore original clipboard if user did NOT perform a newer copy during the paste!
                    if cc_after_write < 0 or should_restore_clipboard(cc_after_write, int(pb.changeCount())):
                        pb.clearContents()
                        if saved_formats:
                            r_types = [t for t, _ in saved_formats] + ["org.nspasteboard.AutoGeneratedType"]
                            pb.declareTypes_owner_(r_types, None)
                            for tp_s, d_obj in saved_formats:
                                pb.setData_forType_(d_obj, tp_s)
                            pb.setData_forType_(empty_data, "org.nspasteboard.AutoGeneratedType")
                except Exception:
                    pass
            return
        old_clip = b""
        try:
            p = subprocess.run(["pbpaste"], capture_output=True, timeout=2)
            old_clip = p.stdout
        except Exception:
            old_clip = b""
        try:
            subprocess.run(["pbcopy"], input=text.encode("utf-8"), timeout=2, check=True)
            self.send_hotkey(["cmd", "v"])
            time.sleep(max(0.06, settle_ms / 1000.0))
        finally:
            try:
                subprocess.run(["pbcopy"], input=old_clip, timeout=2, check=False)
            except Exception:
                pass

    def send_hotkey(self, keys: Sequence[str]) -> None:
        if not HAS_QUARTZ or not keys:
            return
        src = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStatePrivate)
        flags = 0
        mod_keycodes: List[int] = []
        main_key: Optional[str] = None
        for k in keys:
            low = k.strip().lower()
            if low in ("cmd", "command", "meta"):
                flags |= Quartz.kCGEventFlagMaskCommand
                mod_keycodes.append(55)
            elif low in ("shift",):
                flags |= Quartz.kCGEventFlagMaskShift
                mod_keycodes.append(56)
            elif low in ("alt", "option", "opt"):
                flags |= Quartz.kCGEventFlagMaskAlternate
                mod_keycodes.append(58)
            elif low in ("ctrl", "control"):
                flags |= Quartz.kCGEventFlagMaskControl
                mod_keycodes.append(59)
            else:
                main_key = low
        if main_key is None:
            return
        keycode = MAC_KEYCODES.get(main_key)
        if keycode is None:
            self.type_unicode_direct(main_key)
            return
        down = Quartz.CGEventCreateKeyboardEvent(src, keycode, True)
        Quartz.CGEventSetFlags(down, flags)
        self._post_cg_event(down, is_mouse=False)
        up = Quartz.CGEventCreateKeyboardEvent(src, keycode, False)
        Quartz.CGEventSetFlags(up, flags)
        self._post_cg_event(up, is_mouse=False)
        for mk in reversed(mod_keycodes):
            m_up = Quartz.CGEventCreateKeyboardEvent(src, mk, False)
            Quartz.CGEventSetFlags(m_up, 0)
            self._post_cg_event(m_up, is_mouse=False)
        time.sleep(0.015)
