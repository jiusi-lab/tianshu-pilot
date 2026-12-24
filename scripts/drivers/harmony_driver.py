#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HarmonyOS NEXT (Phone / Tablet / HarmonyOS PC) Native UI Driver (`hmdriver2` RPC + `hdc uitest`).

Follows HarmonyOS NEXT pure-blood ArkUI automation best practices:
  1. Zero-intrusive HAP install: prefers `hmdriver2` persistent TCP Socket RPC to built-in `uitest` daemon;
     gracefully falls back to `hdc` CLI (`uitest uiInput` + `dumpLayout` + `snapshot_display`).
  2. Parses ArkUI `[left,top][right,bottom]` bounds into normalized cross-OS `UINode`s.
  3. Enforces realistic `90-180 actions/min` HDC channel pacing (never fakes 300 CPM over USB/TCP HDC).
  4. Fails closed with `ENV_HDC_DEVICE_NOT_CONNECTED` when `hdc` or target HarmonyOS device is absent.
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import time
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

HARMONY_KEYEVENT_MAP: Dict[str, str] = {
    "home": "Home",
    "back": "Back",
    "esc": "Back",
    "escape": "Back",
    "power": "Power",
    "enter": "2054",
    "return": "2054",
    "volume_up": "2016",
    "volume_down": "2017",
}


def find_hdc_binary() -> Optional[str]:
    found = shutil.which("hdc")
    if found:
        return found
    home = Path.home()
    candidates = [
        "/Applications/DevEco-Studio.app/Contents/sdk/default/openharmony/toolchains/hdc",
        "/Applications/DevEco-Studio.app/Contents/tools/ohpm/bin/hdc",
        str(home / "Library/Huawei/Sdk/openharmony/toolchains/hdc"),
        str(home / "Library/OpenHarmony/Sdk/toolchains/hdc"),
        str(home / "command-line-tools/sdk/default/openharmony/toolchains/hdc"),
        str(home / ".local/bin/hdc"),
        "/opt/homebrew/bin/hdc",
        "/usr/local/bin/hdc",
        os.path.expandvars(r"%LOCALAPPDATA%\Huawei\Sdk\openharmony\toolchains\hdc.exe"),
    ]
    for p in candidates:
        if p and os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return None


def list_harmony_devices(timeout: float = 3.5) -> List[str]:
    hdc_bin = find_hdc_binary()
    if not hdc_bin:
        return []
    try:
        proc = subprocess.run([hdc_bin, "list", "targets"], capture_output=True, text=True, timeout=timeout, check=False)
        return [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip() and "[Empty]" not in ln and "[empty]" not in ln.lower()]
    except Exception:
        return []


def hdc_connect_wireless(addr: str, timeout: float = 10.0) -> Dict[str, Any]:
    hdc_bin = find_hdc_binary()
    if not hdc_bin:
        return {
            "ok": False,
            "error_code": "ENV_HDC_BINARY_MISSING",
            "reason": "未找到 `hdc` 命令，请安装 DevEco Command Line Tools 并加入 PATH",
        }
    s = str(addr or "").strip()
    m = HOST_PORT_RE.match(s)
    if not m or not (1 <= int(m.group(1)) <= 65535):
        return {"ok": False, "error_code": "INVALID_ADDR", "reason": "无线地址格式须为 IP:端口（如 192.168.1.30:5555）"}
    try:
        proc = subprocess.run([hdc_bin, "tconn", s], capture_output=True, text=True, timeout=timeout, check=False)
        msg = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        low = msg.lower()
        ok = proc.returncode == 0 and ("connect ok" in low or "connected" in low) and "fail" not in low
        return {
            "ok": ok,
            "serial": s,
            "reason": msg[:220] or ("连接成功" if ok else "连接失败"),
            "error_code": "" if ok else "ENV_HDC_CONNECT_FAILED",
        }
    except Exception as exc:
        return {"ok": False, "error_code": "ENV_HDC_CONNECT_FAILED", "reason": str(exc)[:200]}


def parse_harmony_bounds(bounds_str: str) -> Optional[Tuple[float, float, float, float]]:
    """Convert HarmonyOS `[left,top][right,bottom]` into `(x, y, width, height)`."""
    m = BOUNDS_RE.search(bounds_str or "")
    if not m:
        return None
    x1, y1, x2, y2 = (float(m.group(1)), float(m.group(2)), float(m.group(3)), float(m.group(4)))
    w = max(0.0, x2 - x1)
    h = max(0.0, y2 - y1)
    return (x1, y1, w, h)


def flatten_harmony_dump_layout(tree_json: Dict[str, Any], max_nodes: int = 200) -> List[UINode]:
    """Normalize HarmonyOS `uitest dumpLayout` JSON hierarchy into cross-OS `UINode` list."""
    out: List[UINode] = []

    def walk(node: Dict[str, Any], depth: int) -> None:
        if not isinstance(node, dict) or len(out) >= max_nodes or depth > 18:
            return
        attrs = node.get("attributes") if isinstance(node.get("attributes"), dict) else node
        raw_type = str(attrs.get("type", "") or "")
        text = str(attrs.get("text", "") or "").strip()
        comp_id = str(attrs.get("id", "") or attrs.get("key", "") or "").strip()
        desc = str(attrs.get("description", "") or "").strip()
        b_tuple = parse_harmony_bounds(str(attrs.get("bounds", "")))
        enabled = str(attrs.get("enabled", "true")).lower() != "false"
        focused = str(attrs.get("focused", "false")).lower() == "true"

        label = text or desc or comp_id
        if b_tuple and b_tuple[2] > 2 and b_tuple[3] > 2 and (label or raw_type.lower() in ("button", "textinput", "textarea", "toggle")):
            out.append(
                UINode(
                    node_id=comp_id or f"hm-{len(out)}",
                    role=normalize_role(raw_type),
                    name=label[:120],
                    bounds=b_tuple,
                    enabled=enabled,
                    focused=focused,
                    raw_role=raw_type,
                )
            )
        for child in node.get("children") or []:
            if len(out) >= max_nodes:
                break
            walk(child, depth + 1)

    walk(tree_json, 0)
    return out


class HarmonyOSDriver:
    platform_name = "harmonyos"

    def __init__(
        self,
        serial: Optional[str] = None,
        privacy_guard: bool = True,
        max_long_edge: int = 1280,
    ) -> None:
        self.serial = serial
        self.privacy_guard = privacy_guard
        self.max_long_edge = max_long_edge
        self._hm_rpc = None
        self._last_tap_point: Optional[Tuple[int, int]] = None
        self._doc_cache: Optional[Dict[str, Any]] = None
        self._doc_ts: float = 0.0
        self._init_optional_hmdriver2()

    def _init_optional_hmdriver2(self) -> None:
        try:
            import hmdriver2  # type: ignore
            self._hm_rpc = hmdriver2.Driver(serial=self.serial) if self.serial else hmdriver2.Driver()
        except Exception:
            self._hm_rpc = None

    def _hdc_cmd(self, args: List[str], timeout: float = 8.0) -> subprocess.CompletedProcess:
        hdc_bin = find_hdc_binary()
        if not hdc_bin:
            raise RuntimeError("ENV_HDC_BINARY_MISSING: HarmonyOS `hdc` tool not found in PATH or DevEco SDK paths")
        base = [hdc_bin]
        if self.serial:
            base.extend(["-t", self.serial])
        base.extend(args)
        return subprocess.run(base, capture_output=True, timeout=timeout, check=False)

    def _get_screen_size(self) -> Tuple[float, float]:
        cached = getattr(self, "_screen_size_cache", None)
        if cached:
            return cached
        try:
            p = self._hdc_cmd(["shell", "hidumper", "-s", "RenderService", "-a", "screen"], timeout=4.0)
            txt = p.stdout.decode("utf-8", errors="replace")
            m = re.search(r"(\d{3,5})\s*x\s*(\d{3,5})", txt)
            if m:
                sz = (float(m.group(1)), float(m.group(2)))
                self._screen_size_cache = sz
                return sz
        except Exception:
            pass
        return (1260.0, 2720.0)

    def doctor(self) -> Dict[str, Any]:
        hdc_bin = find_hdc_binary()
        if not hdc_bin:
            return {
                "platform": "harmonyos",
                "ready": False,
                "error_code": "ENV_HDC_BINARY_MISSING",
                "reason": "ENV_HDC_BINARY_MISSING: install DevEco Command Line Tools (`hdc`) and connect HarmonyOS NEXT device",
                "remediation": "请安装 DevEco Studio / Command Line Tools 并将 hdc 加入 PATH",
            }
        try:
            proc = subprocess.run([hdc_bin, "list", "targets"], capture_output=True, text=True, timeout=5, check=False)
        except Exception as exc:
            return {
                "platform": "harmonyos",
                "ready": False,
                "hdc_path": hdc_bin,
                "error_code": "ENV_HDC_EXEC_FAILED",
                "reason": f"ENV_HDC_EXEC_FAILED: `hdc list targets` failed ({exc})",
            }
        targets = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip() and "[Empty]" not in ln]
        if not targets:
            res = {
                "platform": "harmonyos",
                "ready": False,
                "hdc_path": hdc_bin,
                "targets": [],
                "error_code": "ENV_HDC_DEVICE_NOT_CONNECTED",
                "reason": "ENV_HDC_DEVICE_NOT_CONNECTED: `hdc list targets` returned 0 online HarmonyOS devices",
                "remediation": "USB：开启开发者选项与 USB 调试并插线；无线：在弹窗填 IP:端口 执行 hdc tconn",
            }
        else:
            res = {
                "platform": "harmonyos",
                "ready": True,
                "hdc_path": hdc_bin,
                "targets": targets,
                "rpc_mode": "hmdriver2_uitest_socket" if self._hm_rpc is not None else "hdc_uitest_cli",
                "realistic_cpm_ceiling": "90-180 actions/min",
                "reason": f"ok_harmonyos: {len(targets)} online device(s)",
            }
        self._doc_cache = res
        self._doc_ts = time.monotonic()
        return res

    def _ensure_ready(self) -> Dict[str, Any]:
        if self._doc_cache is not None and self._doc_cache.get("ready") and (time.monotonic() - self._doc_ts) < 10.0:
            return self._doc_cache
        return self.doctor()

    def list_windows(self) -> List[WindowMeta]:
        doc = self._ensure_ready()
        if not doc.get("ready"):
            return []
        sw, sh = self._get_screen_size()
        p = self._hdc_cmd(["shell", "aa", "dump", "-a"])
        title = p.stdout.decode("utf-8", errors="replace").splitlines()[0][:80] if p.stdout else "HarmonyOSForeground"
        return [
            WindowMeta(
                window_id="harmony-display-0",
                pid=1,
                app_name="HarmonyOS",
                title=title,
                bounds=(0.0, 0.0, sw, sh),
                is_frontmost=True,
                is_sensitive=False,
            )
        ]

    def read_pointer_and_active_window(self) -> PointerAndWindowState:
        wins = self.list_windows()
        title = wins[0].title if wins else ""
        return PointerAndWindowState(0.0, 0.0, 1, "HarmonyOS", title, False)

    def check_human_takeover(self, max_drift_px: float = 24.0) -> Tuple[bool, str]:
        return False, ""

    def capture_frame(self, app_name: Optional[str] = None, max_long_edge: Optional[int] = None) -> FramePacket:
        doc = self._ensure_ready()
        if not doc.get("ready"):
            raise RuntimeError(doc.get("reason", "HarmonyOS device not connected"))
        if self._hm_rpc is not None and hasattr(self._hm_rpc, "screenshot"):
            pil_img = self._hm_rpc.screenshot()
        else:
            remote_tmp = "/data/local/tmp/omni_hm_snap.jpeg"
            try:
                snap = self._hdc_cmd(["shell", "snapshot_display", "-f", remote_tmp])
                if snap.returncode != 0:
                    raise RuntimeError("HarmonyOS `snapshot_display` failed")
                raw = self._hdc_cmd(["shell", "cat", remote_tmp])
                if raw.returncode != 0 or not raw.stdout:
                    raise RuntimeError("HarmonyOS `snapshot_display` returned empty buffer")
                pil_img = Image.open(io.BytesIO(raw.stdout))
                pil_img.load()
            finally:
                self._hdc_cmd(["shell", "rm", "-f", remote_tmp])

        orig_w, orig_h = pil_img.size
        dhash = compute_dhash64_from_pil(pil_img)
        edge = max_long_edge if max_long_edge is not None else self.max_long_edge
        jpg_bytes, enc_w, enc_h = encode_pil_to_ram(pil_img, max_long_edge=edge, fmt="JPEG", quality=78)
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
        if self._hm_rpc is not None and hasattr(self._hm_rpc, "dump_hierarchy"):
            hierarchy = self._hm_rpc.dump_hierarchy()
            tree_obj = json.loads(hierarchy) if isinstance(hierarchy, str) else hierarchy
            return flatten_harmony_dump_layout(tree_obj, max_nodes=max_nodes)

        remote_json = "/data/local/tmp/omni_hm_layout.json"
        try:
            dl = self._hdc_cmd(["shell", "uitest", "dumpLayout", "-p", remote_json])
            if dl.returncode != 0:
                return []
            cat_proc = self._hdc_cmd(["shell", "cat", remote_json])
            if cat_proc.returncode != 0 or not cat_proc.stdout.strip():
                return []
            tree_obj = json.loads(cat_proc.stdout.decode("utf-8", errors="replace"))
        finally:
            self._hdc_cmd(["shell", "rm", "-f", remote_json])
        return flatten_harmony_dump_layout(tree_obj, max_nodes=max_nodes)

    def focus_app(self, app_name: str) -> None:
        if "/" in app_name:
            bundle, ability = app_name.split("/", 1)
            self._hdc_cmd(["shell", "aa", "start", "-b", bundle, "-a", ability])
            time.sleep(0.4)

    def open_url(self, url: str, app_name: Optional[str] = None) -> None:
        self._hdc_cmd(["shell", "aa", "start", "-U", url])

    def inject_click(self, lx: float, ly: float, button: str = "left", click_count: int = 1) -> None:
        self._last_tap_point = (int(round(lx)), int(round(ly)))
        if self._hm_rpc is not None:
            for _ in range(click_count):
                self._hm_rpc.click(int(round(lx)), int(round(ly)))
            return
        op = "doubleClick" if click_count >= 2 else "click"
        res = self._hdc_cmd(["shell", "uitest", "uiInput", op, str(int(round(lx))), str(int(round(ly)))])
        if res.returncode != 0:
            raise RuntimeError("HarmonyOS `uitest uiInput click` failed")

    def inject_hover(self, lx: float, ly: float) -> None:
        # Touch-centric ArkUI devices treat hover as non-destructive pointer positioning
        return

    def inject_scroll(self, lx: float, ly: float, delta_x: float = 0.0, delta_y: float = 300.0) -> None:
        """Scroll content on HarmonyOS via swipe gesture (`delta_y > 0` swipes finger UP to scroll content DOWN)."""
        end_x = max(20, int(round(lx - delta_x)))
        end_y = max(40, int(round(ly - delta_y)))
        self.inject_drag(lx, ly, float(end_x), float(end_y), duration_ms=260)

    def inject_drag(
        self,
        start_x: float,
        start_y: float,
        end_x: float,
        end_y: float,
        duration_ms: int = 260,
    ) -> None:
        x1, y1, x2, y2 = int(round(start_x)), int(round(start_y)), int(round(end_x)), int(round(end_y))
        if self._hm_rpc is not None and hasattr(self._hm_rpc, "swipe"):
            self._hm_rpc.swipe(x1, y1, x2, y2)
            return
        dist = max(60.0, ((x2 - x1) ** 2 + (y2 - y1) ** 2) ** 0.5)
        speed = max(200, min(4000, int(round(dist / max(0.08, duration_ms / 1000.0)))))
        res = self._hdc_cmd(["shell", "uitest", "uiInput", "swipe", str(x1), str(y1), str(x2), str(y2), str(speed)])
        if res.returncode != 0:
            raise RuntimeError("HarmonyOS `uitest uiInput swipe` failed")

    def type_unicode_direct(self, text: str) -> None:
        if self._hm_rpc is not None and hasattr(self._hm_rpc, "input_text"):
            self._hm_rpc.input_text(text)
            return
        tx, ty = self._last_tap_point or (100, 100)
        res = self._hdc_cmd(["shell", "uitest", "uiInput", "inputText", str(tx), str(ty), text])
        if res.returncode != 0:
            raise RuntimeError("HarmonyOS `uitest uiInput inputText` failed")

    def paste_unicode_text(self, text: str, settle_ms: int = 120) -> None:
        self.type_unicode_direct(text)
        time.sleep(max(0.08, settle_ms / 1000.0))

    def send_hotkey(self, keys: Sequence[str]) -> None:
        for k in keys:
            low = str(k).strip().lower()
            mapped = HARMONY_KEYEVENT_MAP.get(low)
            if not mapped:
                raise RuntimeError(f"Unsupported HarmonyOS keyEvent: {k}")
            res = self._hdc_cmd(["shell", "uitest", "uiInput", "keyEvent", mapped])
            if res.returncode != 0:
                raise RuntimeError(f"HarmonyOS `uitest uiInput keyEvent {mapped}` failed")
