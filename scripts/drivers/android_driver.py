#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Android (Xiaomi/HyperOS, OPPO/ColorOS/OnePlus/realme, vivo, Honor, Samsung, Pixel, Emulator)
Native UI Driver (`adb` pure-RAM core + optional `uiautomator2` accelerator).

Key real-world design points:
  1. Covers Xiaomi/Redmi (MIUI/HyperOS), OPPO/OnePlus/realme (ColorOS), vivo (OriginOS),
     HarmonyOS <=4.x (Android-compatible), and Android emulators via standard `adb`.
  2. Auto-discovers `adb` across PATH and common Homebrew / Android SDK paths.
  3. Zero-disk pure-RAM capture via `adb exec-out screencap -p` (0 Byte temp writes on phone or host!).
  4. Brand-aware `doctor()` hints (Xiaomi "USB 调试（安全设置）", OPPO "禁止权限监控",
     vivo "USB 模拟点击") plus exact `unauthorized` / `offline` / missing-toolchain diagnostics.
  5. Strict IP:port validation on wireless `adb pair` / `adb connect`, and fail-closed Chinese IME
     handling (`ENV_ANDROID_IME_REQUIRED`) when neither `uiautomator2` nor `ADBKeyBoard` is available.
"""

from __future__ import annotations

import io
import os
import re
import shlex
import shutil
import subprocess
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from PIL import Image

from protocol import (
    FramePacket,
    PointerAndWindowState,
    UINode,
    WindowMeta,
    compute_dhash64_from_pil,
    encode_pil_to_ram,
    normalize_role,
    now_ms,
)

BOUNDS_RE = re.compile(r"\[(\-?\d+),(\-?\d+)\]\[(\-?\d+),(\-?\d+)\]")
HOST_PORT_RE = re.compile(r"^(?:\[[0-9a-fA-F:]+\]|[A-Za-z0-9][A-Za-z0-9.\-]*):(\d{1,5})$")
PAIR_CODE_RE = re.compile(r"^\d{4,8}$")

ANDROID_KEYEVENT_MAP: Dict[str, int] = {
    "home": 3,
    "back": 4,
    "esc": 4,
    "escape": 4,
    "recents": 187,
    "app_switch": 187,
    "menu": 82,
    "enter": 66,
    "return": 66,
    "tab": 61,
    "space": 62,
    "backspace": 67,
    "delete": 112,
    "del": 67,
    "up": 19,
    "down": 20,
    "left": 21,
    "right": 22,
    "volume_up": 24,
    "volume_down": 25,
    "power": 26,
    "wakeup": 224,
    "sleep": 223,
}


def find_adb_binary() -> Optional[str]:
    found = shutil.which("adb")
    if found:
        return found
    home = Path.home()
    candidates = [
        "/opt/homebrew/bin/adb",
        "/usr/local/bin/adb",
        str(home / "Library/Android/sdk/platform-tools/adb"),
        str(home / "Android/Sdk/platform-tools/adb"),
        "/usr/lib/android-sdk/platform-tools/adb",
        os.path.expandvars(r"%LOCALAPPDATA%\Android\Sdk\platform-tools\adb.exe"),
    ]
    for p in candidates:
        if p and os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return None


def validate_host_port(addr: str) -> Tuple[bool, str]:
    s = str(addr or "").strip()
    m = HOST_PORT_RE.match(s)
    if not m:
        return False, "地址格式须为 IP:端口（如 192.168.1.20:5555）"
    port = int(m.group(1))
    if not (1 <= port <= 65535):
        return False, f"端口超出范围 (1-65535): {port}"
    return True, s


def list_android_devices(timeout: float = 4.0) -> List[Dict[str, Any]]:
    adb_bin = find_adb_binary()
    if not adb_bin:
        return []
    try:
        proc = subprocess.run([adb_bin, "devices", "-l"], capture_output=True, text=True, timeout=timeout, check=False)
    except Exception:
        return []
    out: List[Dict[str, Any]] = []
    for raw in (proc.stdout or "").splitlines():
        ln = raw.strip()
        if not ln or ln.startswith("List of devices") or ln.startswith("* daemon"):
            continue
        parts = ln.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1].lower()
        meta: Dict[str, str] = {}
        for tok in parts[2:]:
            if ":" in tok:
                k, v = tok.split(":", 1)
                meta[k] = v
        out.append({
            "serial": serial,
            "state": state,
            "online": state == "device",
            "model": meta.get("model", "").replace("_", " "),
            "device": meta.get("device", ""),
            "product": meta.get("product", ""),
            "transport": "wifi" if ":" in serial else "usb",
        })
    return out


def adb_pair_wireless(addr: str, pairing_code: str, timeout: float = 12.0) -> Dict[str, Any]:
    adb_bin = find_adb_binary()
    if not adb_bin:
        return {
            "ok": False,
            "error_code": "ENV_ADB_BINARY_MISSING",
            "reason": "本机未找到 adb，请先安装：brew install android-platform-tools",
        }
    ok_addr, norm_addr = validate_host_port(addr)
    if not ok_addr:
        return {"ok": False, "error_code": "INVALID_ADDR", "reason": norm_addr}
    code = str(pairing_code or "").strip()
    if not PAIR_CODE_RE.match(code):
        return {"ok": False, "error_code": "INVALID_PAIR_CODE", "reason": "配对码应为手机无线调试页面显示的 6 位数字"}
    try:
        proc = subprocess.run(
            [adb_bin, "pair", norm_addr, code],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        msg = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        ok = proc.returncode == 0 and ("successfully paired" in msg.lower() or "paired" in msg.lower())
        return {
            "ok": ok,
            "addr": norm_addr,
            "reason": msg[:220] or ("配对成功" if ok else "配对失败"),
            "error_code": "" if ok else "ENV_ADB_PAIR_FAILED",
        }
    except Exception as exc:
        return {"ok": False, "error_code": "ENV_ADB_PAIR_FAILED", "reason": str(exc)[:200]}


def adb_connect_wireless(addr: str, timeout: float = 10.0) -> Dict[str, Any]:
    adb_bin = find_adb_binary()
    if not adb_bin:
        return {
            "ok": False,
            "error_code": "ENV_ADB_BINARY_MISSING",
            "reason": "本机未找到 adb，请先安装：brew install android-platform-tools",
        }
    ok_addr, norm_addr = validate_host_port(addr)
    if not ok_addr:
        return {"ok": False, "error_code": "INVALID_ADDR", "reason": norm_addr}
    try:
        proc = subprocess.run(
            [adb_bin, "connect", norm_addr],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        msg = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        low = msg.lower()
        ok = proc.returncode == 0 and ("connected to" in low or "already connected" in low) and "cannot connect" not in low and "failed to connect" not in low
        return {
            "ok": ok,
            "serial": norm_addr,
            "reason": msg[:220] or ("连接成功" if ok else "连接失败"),
            "error_code": "" if ok else "ENV_ADB_CONNECT_FAILED",
        }
    except Exception as exc:
        return {"ok": False, "error_code": "ENV_ADB_CONNECT_FAILED", "reason": str(exc)[:200]}


def parse_android_bounds(bounds_str: str) -> Optional[Tuple[float, float, float, float]]:
    m = BOUNDS_RE.search(bounds_str or "")
    if not m:
        return None
    x1, y1, x2, y2 = float(m.group(1)), float(m.group(2)), float(m.group(3)), float(m.group(4))
    return (x1, y1, max(0.0, x2 - x1), max(0.0, y2 - y1))


def flatten_android_uiautomator_xml(xml_text: str, max_nodes: int = 200) -> List[UINode]:
    """Parse Android `uiautomator dump` XML into normalized cross-OS `UINode` list."""
    raw = str(xml_text or "")
    start = raw.find("<hierarchy")
    if start < 0:
        return []
    end = raw.rfind("</hierarchy>")
    snippet = raw[start: end + len("</hierarchy>")] if end > start else raw[start:]
    try:
        root = ET.fromstring(snippet)
    except ET.ParseError:
        return []

    out: List[UINode] = []

    def walk(elem: ET.Element, depth: int) -> None:
        if len(out) >= max_nodes or depth > 24:
            return
        if elem.tag == "node":
            a = elem.attrib
            raw_cls = a.get("class", "")
            short_role = raw_cls.rsplit(".", 1)[-1] if "." in raw_cls else raw_cls
            text = (a.get("text") or "").strip()
            desc = (a.get("content-desc") or "").strip()
            rid = (a.get("resource-id") or "").strip()
            if "/" in rid:
                rid = rid.rsplit("/", 1)[-1]
            label = text or desc or rid
            b_tuple = parse_android_bounds(a.get("bounds", ""))
            clickable = a.get("clickable", "false").lower() == "true"
            enabled = a.get("enabled", "true").lower() != "false"
            focused = a.get("focused", "false").lower() == "true"
            role_low = short_role.lower()
            if b_tuple and b_tuple[2] > 2 and b_tuple[3] > 2 and (
                label or clickable or any(k in role_low for k in ("button", "edittext", "checkbox", "switch", "toggle"))
            ):
                out.append(
                    UINode(
                        node_id=rid or f"and-{len(out)}",
                        role=normalize_role(short_role),
                        name=label[:120],
                        bounds=b_tuple,
                        enabled=enabled,
                        focused=focused,
                        raw_role=raw_cls,
                    )
                )
        for child in elem:
            if len(out) >= max_nodes:
                break
            walk(child, depth + 1)

    walk(root, 0)
    return out


def _brand_specific_hint(manufacturer: str, brand: str) -> str:
    combined = f"{manufacturer} {brand}".lower()
    if any(k in combined for k in ("xiaomi", "redmi", "poco", "blackshark")):
        return "小米/澎湃 OS 需同时开启「开发者选项 → USB 调试（安全设置）」，否则模拟点击/输入会被拦截。"
    if any(k in combined for k in ("oppo", "oneplus", "realme")):
        return "OPPO/一加/真我 ColorOS 需开启「开发者选项 → 禁止权限监控」，否则 UI 控件读取/点击可能被拦截。"
    if any(k in combined for k in ("vivo", "iqoo")):
        return "vivo/iQOO OriginOS 需开启「开发者选项 → USB 模拟点击」。"
    if "huawei" in combined or "honor" in combined:
        return "若设备已升级至纯血鸿蒙 HarmonyOS NEXT（5.x+），请改用「鸿蒙 (HDC)」驱动；HarmonyOS 4 及以下兼容 ADB。"
    return ""


class AndroidDriver:
    platform_name = "android"

    def __init__(
        self,
        serial: Optional[str] = None,
        privacy_guard: bool = True,
        max_long_edge: int = 1280,
    ) -> None:
        self.serial = (serial or "").strip() or None
        self.privacy_guard = privacy_guard
        self.max_long_edge = max_long_edge
        self._u2 = None
        self._doc_cache: Optional[Dict[str, Any]] = None
        self._doc_ts: float = 0.0
        self._screen_size_cache: Optional[Tuple[int, int]] = None
        self._init_optional_uiautomator2()

    def _init_optional_uiautomator2(self) -> None:
        try:
            import uiautomator2 as u2  # type: ignore
            self._u2 = u2.connect(self.serial) if self.serial else u2.connect()
        except Exception:
            self._u2 = None

    def _adb_cmd(self, args: List[str], timeout: float = 10.0) -> subprocess.CompletedProcess:
        adb_bin = find_adb_binary()
        if not adb_bin:
            raise RuntimeError("ENV_ADB_BINARY_MISSING: `adb` not found (install via `brew install android-platform-tools`)")
        cmd = [adb_bin]
        if self.serial:
            cmd.extend(["-s", self.serial])
        cmd.extend(args)
        return subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)

    def _getprop(self, prop: str) -> str:
        try:
            p = self._adb_cmd(["shell", "getprop", prop], timeout=4.0)
            return p.stdout.decode("utf-8", errors="replace").strip() if p.returncode == 0 else ""
        except Exception:
            return ""

    def _get_screen_size(self) -> Tuple[int, int]:
        if self._screen_size_cache:
            return self._screen_size_cache
        try:
            p = self._adb_cmd(["shell", "wm", "size"], timeout=4.0)
            txt = p.stdout.decode("utf-8", errors="replace")
            matches = re.findall(r"(\d+)\s*x\s*(\d+)", txt)
            if matches:
                w, h = int(matches[-1][0]), int(matches[-1][1])
                if w > 0 and h > 0:
                    self._screen_size_cache = (w, h)
                    return (w, h)
        except Exception:
            pass
        return (1080, 2400)

    def doctor(self) -> Dict[str, Any]:
        adb_bin = find_adb_binary()
        if not adb_bin:
            res = {
                "platform": "android",
                "ready": False,
                "error_code": "ENV_ADB_BINARY_MISSING",
                "reason": "ENV_ADB_BINARY_MISSING: 未找到 `adb` 命令（支持小米/OPPO/vivo/一加/三星/模拟器）",
                "remediation": "请先安装：brew install android-platform-tools（或安装 Android SDK platform-tools 加入 PATH）",
            }
            self._doc_cache, self._doc_ts = res, time.monotonic()
            return res

        devices = list_android_devices()
        target_dev: Optional[Dict[str, Any]] = None
        if self.serial:
            target_dev = next((d for d in devices if d["serial"] == self.serial), None)
            if not target_dev:
                res = {
                    "platform": "android",
                    "ready": False,
                    "adb_path": adb_bin,
                    "targets": [d["serial"] for d in devices],
                    "error_code": "ENV_ADB_TARGET_NOT_FOUND",
                    "reason": f"ENV_ADB_TARGET_NOT_FOUND: 未找到指定设备 '{self.serial}'",
                    "remediation": "请检查 USB 连接或使用无线配对/连接（adb pair / adb connect）",
                }
                self._doc_cache, self._doc_ts = res, time.monotonic()
                return res
        else:
            target_dev = next((d for d in devices if d["online"]), devices[0] if devices else None)

        if not target_dev:
            res = {
                "platform": "android",
                "ready": False,
                "adb_path": adb_bin,
                "targets": [],
                "error_code": "ENV_ADB_DEVICE_NOT_CONNECTED",
                "reason": "ENV_ADB_DEVICE_NOT_CONNECTED: `adb devices` 未发现已连接手机或模拟器",
                "remediation": "USB：开启开发者选项与「USB 调试」后插线授权；无线：Android 11+ 在弹窗使用「无线配对/连接」",
            }
            self._doc_cache, self._doc_ts = res, time.monotonic()
            return res

        if target_dev["state"] == "unauthorized":
            res = {
                "platform": "android",
                "ready": False,
                "adb_path": adb_bin,
                "serial": target_dev["serial"],
                "error_code": "ENV_ADB_UNAUTHORIZED",
                "reason": f"ENV_ADB_UNAUTHORIZED: 设备 {target_dev['serial']} 尚未授权调试",
                "remediation": "请在手机屏幕弹窗勾选「一律允许使用这台计算机进行调试」并点击「允许」",
            }
            self._doc_cache, self._doc_ts = res, time.monotonic()
            return res

        if not target_dev["online"]:
            res = {
                "platform": "android",
                "ready": False,
                "adb_path": adb_bin,
                "serial": target_dev["serial"],
                "error_code": "ENV_ADB_DEVICE_OFFLINE",
                "reason": f"ENV_ADB_DEVICE_OFFLINE: 设备 {target_dev['serial']} 状态为 {target_dev['state']}",
                "remediation": "请重插数据线或重新执行无线 adb connect",
            }
            self._doc_cache, self._doc_ts = res, time.monotonic()
            return res

        # Pin active serial for subsequent props if unset
        if not self.serial:
            self.serial = target_dev["serial"]
        mfr = self._getprop("ro.product.manufacturer")
        brand = self._getprop("ro.product.brand")
        model = self._getprop("ro.product.model") or target_dev.get("model") or ""
        android_ver = self._getprop("ro.build.version.release")
        sw, sh = self._get_screen_size()
        hint = _brand_specific_hint(mfr, brand)
        ime_list = ""
        try:
            p_ime = self._adb_cmd(["shell", "ime", "list", "-s"], timeout=4.0)
            ime_list = p_ime.stdout.decode("utf-8", errors="replace")
        except Exception:
            pass
        has_adb_kb = "adbkeyboard" in ime_list.lower() or "com.android.adbkeyboard" in ime_list.lower()

        res = {
            "platform": "android",
            "ready": True,
            "adb_path": adb_bin,
            "serial": target_dev["serial"],
            "transport": target_dev["transport"],
            "targets": [d["serial"] for d in devices if d["online"]],
            "manufacturer": mfr,
            "brand": brand,
            "model": model,
            "android_version": android_ver,
            "screen_size": f"{sw}x{sh}",
            "screen_w": sw,
            "screen_h": sh,
            "backend": "uiautomator2_rpc" if self._u2 is not None else "adb_cli",
            "unicode_input_ready": bool(self._u2 is not None or has_adb_kb),
            "realistic_cpm_ceiling": "90-180 actions/min",
            "warning": hint,
            "reason": f"ok_android: {brand or mfr} {model} (Android {android_ver or '?'}) · {sw}x{sh} · {target_dev['transport']}",
        }
        self._doc_cache, self._doc_ts = res, time.monotonic()
        return res

    def _ensure_ready(self) -> Dict[str, Any]:
        if self._doc_cache is not None and self._doc_cache.get("ready") and (time.monotonic() - self._doc_ts) < 8.0:
            return self._doc_cache
        return self.doctor()

    def list_windows(self) -> List[WindowMeta]:
        doc = self._ensure_ready()
        if not doc.get("ready"):
            return []
        sw, sh = self._get_screen_size()
        p = self._adb_cmd(["shell", "dumpsys", "window", "windows"], timeout=5.0)
        txt = p.stdout.decode("utf-8", errors="replace")
        m = re.search(r"mCurrentFocus=Window\{[^\s]+\s+[^\s]+\s+([^}]+)\}", txt) or re.search(r"mFocusedApp=[^\n]*?([A-Za-z0-9._]+/[A-Za-z0-9._$]+)", txt)
        title = m.group(1).strip() if m else "AndroidForeground"
        pkg = title.split("/", 1)[0] if "/" in title else title
        return [
            WindowMeta(
                window_id="android-display-0",
                pid=1,
                app_name=pkg[:60],
                title=title[:120],
                bounds=(0.0, 0.0, float(sw), float(sh)),
                is_frontmost=True,
                is_sensitive=False,
            )
        ]

    def read_pointer_and_active_window(self) -> PointerAndWindowState:
        wins = self.list_windows()
        app_nm = wins[0].app_name if wins else "android"
        title = wins[0].title if wins else ""
        return PointerAndWindowState(0.0, 0.0, 1, app_nm, title, False)

    def check_human_takeover(self, max_drift_px: float = 24.0) -> Tuple[bool, str]:
        return False, ""

    def capture_frame(self, app_name: Optional[str] = None, max_long_edge: Optional[int] = None) -> FramePacket:
        doc = self._ensure_ready()
        if not doc.get("ready"):
            raise RuntimeError(doc.get("reason", "Android device not ready"))
        if self._u2 is not None and hasattr(self._u2, "screenshot"):
            pil_img = self._u2.screenshot()
        else:
            raw = self._adb_cmd(["exec-out", "screencap", "-p"], timeout=10.0)
            if raw.returncode != 0 or not raw.stdout or not raw.stdout.startswith(b"\x89PNG"):
                raise RuntimeError("Android `exec-out screencap -p` failed or returned blank/FLAG_SECURE buffer")
            pil_img = Image.open(io.BytesIO(raw.stdout))
            pil_img.load()
        try:
            orig_w, orig_h = pil_img.size
            self._screen_size_cache = (orig_w, orig_h)
            dhash = compute_dhash64_from_pil(pil_img)
            edge = max_long_edge if max_long_edge is not None else self.max_long_edge
            jpg_bytes, enc_w, enc_h = encode_pil_to_ram(pil_img, max_long_edge=edge, fmt="JPEG", quality=78)
        finally:
            pil_img.close()
        return FramePacket(
            image_bytes=jpg_bytes,
            mime_type="image/jpeg",
            frame_w=enc_w,
            frame_h=enc_h,
            logical_origin_x=0.0,
            logical_origin_y=0.0,
            logical_w=float(orig_w),
            logical_h=float(orig_h),
            scale_factor=1.0,
            dhash64=dhash,
            timestamp_ms=now_ms(),
        )

    def dump_ui_tree(self, app_name: Optional[str] = None, max_nodes: int = 200) -> List[UINode]:
        doc = self._ensure_ready()
        if not doc.get("ready"):
            return []
        if self._u2 is not None and hasattr(self._u2, "dump_hierarchy"):
            xml_txt = self._u2.dump_hierarchy()
            return flatten_android_uiautomator_xml(xml_txt, max_nodes=max_nodes)

        remote_xml = "/data/local/tmp/omni_and_ui.xml"
        try:
            dump = self._adb_cmd(["shell", "uiautomator", "dump", remote_xml], timeout=12.0)
            if dump.returncode != 0:
                return []
            cat_p = self._adb_cmd(["shell", "cat", remote_xml], timeout=8.0)
            if cat_p.returncode != 0 or not cat_p.stdout:
                return []
            return flatten_android_uiautomator_xml(cat_p.stdout.decode("utf-8", errors="replace"), max_nodes=max_nodes)
        finally:
            try:
                self._adb_cmd(["shell", "rm", "-f", remote_xml], timeout=3.0)
            except Exception:
                pass

    def focus_app(self, app_name: str) -> None:
        target = str(app_name or "").strip()
        if not target:
            return
        if "/" in target:
            self._adb_cmd(["shell", "am", "start", "-n", target], timeout=6.0)
        else:
            self._adb_cmd(["shell", "monkey", "-p", target, "-c", "android.intent.category.LAUNCHER", "1"], timeout=6.0)
        time.sleep(0.4)

    def open_url(self, url: str, app_name: Optional[str] = None) -> None:
        self._adb_cmd(["shell", "am", "start", "-a", "android.intent.action.VIEW", "-d", shlex.quote(str(url))], timeout=6.0)

    def inject_click(self, lx: float, ly: float, button: str = "left", click_count: int = 1) -> None:
        x, y = int(round(lx)), int(round(ly))
        if self._u2 is not None:
            for i in range(max(1, click_count)):
                self._u2.click(x, y)
                if i + 1 < click_count:
                    time.sleep(0.08)
            return
        for i in range(max(1, click_count)):
            res = self._adb_cmd(["shell", "input", "tap", str(x), str(y)], timeout=6.0)
            if res.returncode != 0:
                err = res.stderr.decode("utf-8", errors="replace")[:180]
                raise RuntimeError(f"Android `input tap` failed (check Xiaomi 安全设置 / OPPO 禁止权限监控): {err}")
            if i + 1 < click_count:
                time.sleep(0.08)

    def inject_hover(self, lx: float, ly: float) -> None:
        return

    def inject_scroll(self, lx: float, ly: float, delta_x: float = 0.0, delta_y: float = 300.0) -> None:
        sw, sh = self._get_screen_size()
        ex = max(20, min(sw - 20, int(round(lx - delta_x))))
        ey = max(40, min(sh - 40, int(round(ly - delta_y))))
        self.inject_drag(lx, ly, float(ex), float(ey), duration_ms=260)

    def inject_drag(
        self,
        start_x: float,
        start_y: float,
        end_x: float,
        end_y: float,
        duration_ms: int = 260,
    ) -> None:
        x1, y1, x2, y2 = int(round(start_x)), int(round(start_y)), int(round(end_x)), int(round(end_y))
        dur = max(60, int(duration_ms))
        if self._u2 is not None and hasattr(self._u2, "swipe"):
            self._u2.swipe(x1, y1, x2, y2, duration=dur / 1000.0)
            return
        res = self._adb_cmd(["shell", "input", "swipe", str(x1), str(y1), str(x2), str(y2), str(dur)], timeout=8.0)
        if res.returncode != 0:
            raise RuntimeError(f"Android `input swipe` failed: {res.stderr.decode('utf-8', errors='replace')[:180]}")

    def type_unicode_direct(self, text: str) -> None:
        s = str(text or "")
        if not s:
            return
        if self._u2 is not None and hasattr(self._u2, "send_keys"):
            self._u2.send_keys(s)
            return
        if any(ord(ch) > 127 for ch in s):
            # Try ADBKeyBoard broadcast if installed; otherwise fail closed cleanly!
            p_ime = self._adb_cmd(["shell", "ime", "list", "-s"], timeout=4.0)
            ime_txt = p_ime.stdout.decode("utf-8", errors="replace").lower()
            if "adbkeyboard" in ime_txt or "com.android.adbkeyboard" in ime_txt:
                import base64
                b64 = base64.b64encode(s.encode("utf-8")).decode("ascii")
                res = self._adb_cmd(["shell", "am", "broadcast", "-a", "ADB_INPUT_B64", "--es", "msg", b64], timeout=6.0)
                if res.returncode == 0:
                    return
            raise RuntimeError(
                "ENV_ANDROID_IME_REQUIRED: 原生 `adb input text` 不支持中文；请安装 `uiautomator2`（pip install uiautomator2）或在手机启用 ADBKeyBoard"
            )
        encoded = s.replace(" ", "%s")
        res = self._adb_cmd(["shell", "input", "text", shlex.quote(encoded)], timeout=6.0)
        if res.returncode != 0:
            raise RuntimeError(f"Android `input text` failed: {res.stderr.decode('utf-8', errors='replace')[:160]}")

    def paste_unicode_text(self, text: str, settle_ms: int = 120) -> None:
        self.type_unicode_direct(text)
        time.sleep(max(0.06, settle_ms / 1000.0))

    def send_hotkey(self, keys: Sequence[str]) -> None:
        for k in keys:
            low = str(k).strip().lower()
            code = ANDROID_KEYEVENT_MAP.get(low)
            if code is None:
                raise RuntimeError(f"Unsupported Android keyevent: {k}")
            res = self._adb_cmd(["shell", "input", "keyevent", str(code)], timeout=5.0)
            if res.returncode != 0:
                raise RuntimeError(f"Android `input keyevent {code}` failed")
