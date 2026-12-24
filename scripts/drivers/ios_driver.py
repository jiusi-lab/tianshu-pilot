#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""iOS (iPhone / iPad / Simulator) Native UI Driver via WebDriverAgent (WDA) HTTP REST.

Supports zero-heavy-SDK connectivity across:
  - USB iPhone/iPad tunneled with `tidevice wdaproxy` / `iproxy` / Xcode (`http://127.0.0.1:8100`)
  - Wi-Fi LAN iPhone/iPad running WebDriverAgent directly (`http://<device-ip>:8100`)
  - Xcode iOS Simulator running WDA

Pure-RAM screenshots (`GET /screenshot`), normalized XCUIElement tree (`GET /source?format=json`),
W3C touch actions (tap / doubleTap / swipe / drag), full Unicode/Chinese typing (`POST /wda/keys`),
and honest fail-closed diagnostics (`ENV_IOS_TOOLCHAIN_MISSING` / `ENV_IOS_WDA_NOT_RUNNING`).
"""

from __future__ import annotations

import base64
import http.client
import io
import json
import os
import shutil
import subprocess
import time
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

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

DEFAULT_WDA_URL = "http://127.0.0.1:8100"


def _find_ios_tools() -> Dict[str, Optional[str]]:
    tidevice_bin = shutil.which("tidevice")
    idevice_id_bin = shutil.which("idevice_id")
    pymd3_bin = shutil.which("pymobiledevice3")
    xcrun_bin = shutil.which("xcrun")
    has_full_xcode = False
    if xcrun_bin:
        try:
            p = subprocess.run([xcrun_bin, "simctl", "help"], capture_output=True, timeout=2.5, check=False)
            has_full_xcode = p.returncode == 0
        except Exception:
            has_full_xcode = False
    return {
        "tidevice": tidevice_bin,
        "idevice_id": idevice_id_bin,
        "pymobiledevice3": pymd3_bin,
        "xcrun": xcrun_bin,
        "full_xcode": "1" if has_full_xcode else None,
    }


def probe_wda_status(wda_url: str = DEFAULT_WDA_URL, timeout: float = 0.8) -> Dict[str, Any]:
    url = str(wda_url or DEFAULT_WDA_URL).strip().rstrip("/")
    parsed = urlsplit(url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    t0 = time.perf_counter()
    conn = None
    try:
        conn = conn_cls(host, port, timeout=timeout)
        conn.request("GET", "/status")
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", errors="replace")
        lat_ms = int(round((time.perf_counter() - t0) * 1000.0))
        if resp.status == 200:
            data = json.loads(body) if body else {}
            val = data.get("value") if isinstance(data.get("value"), dict) else {}
            os_info = val.get("os") if isinstance(val.get("os"), dict) else {}
            return {
                "online": True,
                "wda_url": url,
                "latency_ms": lat_ms,
                "session_id": str(data.get("sessionId") or val.get("sessionId") or ""),
                "os_name": str(os_info.get("name") or "iOS"),
                "os_version": str(os_info.get("version") or ""),
                "device_ip": str(val.get("ios", {}).get("ip") or "") if isinstance(val.get("ios"), dict) else "",
                "ready": bool(val.get("ready", True)),
            }
        return {"online": False, "wda_url": url, "latency_ms": -1, "error": f"http_{resp.status}"}
    except Exception as exc:
        return {"online": False, "wda_url": url, "latency_ms": -1, "error": str(exc)[:120]}
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def list_ios_devices(wda_url: Optional[str] = None) -> List[Dict[str, Any]]:
    tools = _find_ios_tools()
    devices: List[Dict[str, Any]] = []
    seen: set[str] = set()

    if tools.get("idevice_id"):
        try:
            p = subprocess.run([str(tools["idevice_id"]), "-l"], capture_output=True, text=True, timeout=3.0, check=False)
            for ln in (p.stdout or "").splitlines():
                udid = ln.strip()
                if udid and udid not in seen:
                    seen.add(udid)
                    devices.append({"udid": udid, "name": f"iOS ({udid[:8]})", "state": "usb", "online": True, "transport": "usb"})
        except Exception:
            pass

    if not devices and tools.get("tidevice"):
        try:
            p = subprocess.run([str(tools["tidevice"]), "list"], capture_output=True, text=True, timeout=4.0, check=False)
            for ln in (p.stdout or "").splitlines():
                toks = ln.strip().split()
                if toks and len(toks[0]) >= 16 and "-" in toks[0] or (toks and len(toks[0]) == 40):
                    udid = toks[0]
                    if udid not in seen:
                        seen.add(udid)
                        devices.append({"udid": udid, "name": " ".join(toks[1:3]) or f"iOS ({udid[:8]})", "state": "usb", "online": True, "transport": "usb"})
        except Exception:
            pass

    if tools.get("full_xcode") and tools.get("xcrun"):
        try:
            p = subprocess.run([str(tools["xcrun"]), "simctl", "list", "devices", "booted", "-j"], capture_output=True, text=True, timeout=3.0, check=False)
            if p.returncode == 0 and p.stdout.strip():
                obj = json.loads(p.stdout)
                for rt, items in (obj.get("devices") or {}).items():
                    for d in items or []:
                        if d.get("state") == "Booted":
                            udid = str(d.get("udid") or "")
                            if udid and udid not in seen:
                                seen.add(udid)
                                devices.append({"udid": udid, "name": str(d.get("name") or "iOS Simulator"), "state": "booted", "online": True, "transport": "sim"})
        except Exception:
            pass

    eff_wda = (wda_url or os.environ.get("OMNI_WDA_URL") or "").strip()
    if eff_wda:
        pr = probe_wda_status(eff_wda, timeout=0.6)
        if pr.get("online"):
            if devices:
                devices[0]["wda_ready"] = True
                devices[0]["wda_url"] = eff_wda
            else:
                devices.append({"udid": f"wda:{eff_wda}", "name": f"iOS WDA ({pr.get('os_version') or 'LAN'})", "state": "wda", "online": True, "wda_ready": True, "wda_url": eff_wda, "transport": "wda"})
    return devices


def flatten_ios_wda_source(source_obj: Any, max_nodes: int = 200) -> List[UINode]:
    """Normalize WDA JSON `/source?format=json` OR XML `/source` into cross-OS `UINode` list."""
    out: List[UINode] = []

    if isinstance(source_obj, str) and "<" in source_obj:
        try:
            root = ET.fromstring(source_obj[source_obj.find("<"):])
        except ET.ParseError:
            return []

        def walk_xml(el: ET.Element, depth: int) -> None:
            if len(out) >= max_nodes or depth > 24:
                return
            a = el.attrib
            raw_type = el.tag
            label = (a.get("label") or a.get("name") or a.get("value") or "").strip()
            try:
                x = float(a.get("x", 0))
                y = float(a.get("y", 0))
                w = float(a.get("width", 0))
                h = float(a.get("height", 0))
            except ValueError:
                x = y = w = h = 0.0
            enabled = a.get("enabled", "true").lower() != "false"
            visible = a.get("visible", "true").lower() != "false"
            if visible and w > 2 and h > 2 and (label or any(k in raw_type.lower() for k in ("button", "textfield", "switch", "searchfield"))):
                out.append(
                    UINode(
                        node_id=str(a.get("name") or f"ios-{len(out)}"),
                        role=normalize_role(raw_type.replace("XCUIElementType", "")),
                        name=label[:120],
                        bounds=(x, y, w, h),
                        enabled=enabled,
                        focused=False,
                        raw_role=raw_type,
                    )
                )
            for child in el:
                if len(out) >= max_nodes:
                    break
                walk_xml(child, depth + 1)

        walk_xml(root, 0)
        return out

    if isinstance(source_obj, dict):
        def walk_json(node: Dict[str, Any], depth: int) -> None:
            if not isinstance(node, dict) or len(out) >= max_nodes or depth > 24:
                return
            raw_type = str(node.get("type") or "")
            label = str(node.get("label") or node.get("name") or node.get("value") or "").strip()
            rect = node.get("rect") if isinstance(node.get("rect"), dict) else {}
            try:
                x = float(rect.get("x", 0))
                y = float(rect.get("y", 0))
                w = float(rect.get("width", 0))
                h = float(rect.get("height", 0))
            except (TypeError, ValueError):
                x = y = w = h = 0.0
            visible = str(node.get("isVisible", node.get("visible", "1"))).lower() not in ("0", "false")
            enabled = str(node.get("isEnabled", node.get("enabled", "1"))).lower() not in ("0", "false")
            if visible and w > 2 and h > 2 and (label or any(k in raw_type.lower() for k in ("button", "textfield", "switch", "searchfield"))):
                out.append(
                    UINode(
                        node_id=str(node.get("name") or f"ios-{len(out)}"),
                        role=normalize_role(raw_type.replace("XCUIElementType", "")),
                        name=label[:120],
                        bounds=(x, y, w, h),
                        enabled=enabled,
                        focused=False,
                        raw_role=raw_type,
                    )
                )
            for ch in node.get("children") or []:
                if len(out) >= max_nodes:
                    break
                walk_json(ch, depth + 1)

        walk_json(source_obj, 0)
    return out


class IOSDriver:
    platform_name = "ios"

    def __init__(
        self,
        udid: Optional[str] = None,
        wda_url: Optional[str] = None,
        privacy_guard: bool = True,
        max_long_edge: int = 1280,
    ) -> None:
        self.udid = (udid or "").strip() or None
        self.wda_url = (wda_url or os.environ.get("OMNI_WDA_URL") or DEFAULT_WDA_URL).strip().rstrip("/")
        self.privacy_guard = privacy_guard
        self.max_long_edge = max_long_edge
        self._session_id: Optional[str] = None
        self._win_size_cache: Optional[Tuple[float, float]] = None

    def _wda_request(self, method: str, path: str, payload: Optional[Dict[str, Any]] = None, timeout: float = 10.0) -> Dict[str, Any]:
        parsed = urlsplit(self.wda_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if body is not None else {}
        conn = conn_cls(host, port, timeout=timeout)
        try:
            conn.request(method.upper(), path, body=body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw) if raw else {}
            if resp.status >= 400:
                msg = (data.get("value") or {}).get("message") if isinstance(data.get("value"), dict) else raw[:200]
                raise RuntimeError(f"WDA HTTP {resp.status} {path}: {msg}")
            return data if isinstance(data, dict) else {"value": data}
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def _ensure_session(self) -> str:
        if self._session_id:
            return self._session_id
        pr = probe_wda_status(self.wda_url, timeout=1.2)
        if not pr.get("online"):
            raise RuntimeError(f"ENV_IOS_WDA_NOT_RUNNING: cannot reach WebDriverAgent at {self.wda_url}")
        if pr.get("session_id"):
            self._session_id = pr["session_id"]
            return self._session_id
        res = self._wda_request("POST", "/session", {"capabilities": {"alwaysMatch": {}}}, timeout=12.0)
        sid = str(res.get("sessionId") or (res.get("value") or {}).get("sessionId") or "")
        if not sid:
            raise RuntimeError("ENV_IOS_WDA_SESSION_FAILED: WDA did not return sessionId")
        self._session_id = sid
        return sid

    def _get_logical_size(self) -> Tuple[float, float]:
        if self._win_size_cache:
            return self._win_size_cache
        try:
            sid = self._ensure_session()
            res = self._wda_request("GET", f"/session/{sid}/window/size", timeout=4.0)
            val = res.get("value") if isinstance(res.get("value"), dict) else {}
            w, h = float(val.get("width") or 390.0), float(val.get("height") or 844.0)
            if w > 0 and h > 0:
                self._win_size_cache = (w, h)
                return (w, h)
        except Exception:
            pass
        return (390.0, 844.0)

    def doctor(self) -> Dict[str, Any]:
        tools = _find_ios_tools()
        devices = list_ios_devices(wda_url=self.wda_url)
        pr = probe_wda_status(self.wda_url, timeout=1.0)
        if pr.get("online"):
            sw, sh = self._get_logical_size()
            return {
                "platform": "ios",
                "ready": True,
                "wda_url": self.wda_url,
                "udid": self.udid or (devices[0]["udid"] if devices else ""),
                "os_version": pr.get("os_version") or "",
                "screen_size": f"{int(sw)}x{int(sh)}",
                "screen_w": int(sw),
                "screen_h": int(sh),
                "backend": "wda_http_rest",
                "realistic_cpm_ceiling": "60-120 actions/min",
                "reason": f"ok_ios_wda: iOS {pr.get('os_version') or '?'} · {self.wda_url} ({pr.get('latency_ms')}ms)",
            }

        has_any_tool = bool(tools.get("idevice_id") or tools.get("tidevice") or tools.get("pymobiledevice3") or tools.get("full_xcode"))
        if devices:
            udid = self.udid or devices[0]["udid"]
            return {
                "platform": "ios",
                "ready": False,
                "wda_url": self.wda_url,
                "targets": [d["udid"] for d in devices],
                "error_code": "ENV_IOS_WDA_NOT_RUNNING",
                "reason": f"ENV_IOS_WDA_NOT_RUNNING: 已检测到 iOS 设备 ({udid[:12]})，但 WDA 服务 {self.wda_url} 未启动",
                "remediation": (
                    f"请启动 WebDriverAgent（如：tidevice wdaproxy -u {udid} --port 8100，或在 Xcode 运行 WDA Test），"
                    "或在节点设置填写手机局域网 WDA 地址 http://<手机IP>:8100"
                ),
            }
        if not has_any_tool:
            return {
                "platform": "ios",
                "ready": False,
                "wda_url": self.wda_url,
                "targets": [],
                "error_code": "ENV_IOS_TOOLCHAIN_MISSING",
                "reason": "ENV_IOS_TOOLCHAIN_MISSING: 未检测到 Xcode / libimobiledevice / tidevice 且未连通远程 WDA",
                "remediation": "请安装 brew install libimobiledevice 与 pip install tidevice（真机签名 WDA 需完整 Xcode）",
            }
        return {
            "platform": "ios",
            "ready": False,
            "wda_url": self.wda_url,
            "targets": [],
            "error_code": "ENV_IOS_DEVICE_NOT_CONNECTED",
            "reason": "ENV_IOS_DEVICE_NOT_CONNECTED: 未检测到在线 iOS 设备或模拟器，且 WDA 不可达",
            "remediation": "请用数据线连接 iPhone/iPad 并点击「信任此电脑」，然后启动 WebDriverAgent 监听 8100 端口",
        }

    def list_windows(self) -> List[WindowMeta]:
        pr = probe_wda_status(self.wda_url, timeout=0.8)
        if not pr.get("online"):
            return []
        sw, sh = self._get_logical_size()
        bundle_id = "iOSForeground"
        try:
            res = self._wda_request("GET", "/wda/activeAppInfo", timeout=3.0)
            val = res.get("value") if isinstance(res.get("value"), dict) else {}
            bundle_id = str(val.get("bundleId") or val.get("name") or bundle_id)
        except Exception:
            pass
        return [
            WindowMeta(
                window_id="ios-display-0",
                pid=1,
                app_name=bundle_id,
                title=bundle_id,
                bounds=(0.0, 0.0, sw, sh),
                is_frontmost=True,
                is_sensitive=False,
            )
        ]

    def read_pointer_and_active_window(self) -> PointerAndWindowState:
        wins = self.list_windows()
        title = wins[0].title if wins else ""
        return PointerAndWindowState(0.0, 0.0, 1, title or "iOS", title, False)

    def check_human_takeover(self, max_drift_px: float = 24.0) -> Tuple[bool, str]:
        return False, ""

    def capture_frame(self, app_name: Optional[str] = None, max_long_edge: Optional[int] = None) -> FramePacket:
        res = self._wda_request("GET", "/screenshot", timeout=10.0)
        b64 = str(res.get("value") or "")
        if not b64:
            raise RuntimeError("ENV_IOS_WDA_SCREENSHOT_EMPTY: WDA /screenshot returned empty payload")
        raw = base64.b64decode(b64)
        lw, lh = self._get_logical_size()
        with Image.open(io.BytesIO(raw)) as pil_img:
            orig_w = float(pil_img.size[0])
            scale = round(orig_w / lw, 2) if lw > 0 else 1.0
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
            logical_w=lw,
            logical_h=lh,
            scale_factor=scale,
            dhash64=dhash,
            timestamp_ms=now_ms(),
        )

    def dump_ui_tree(self, app_name: Optional[str] = None, max_nodes: int = 200) -> List[UINode]:
        try:
            res = self._wda_request("GET", "/source?format=json", timeout=10.0)
            return flatten_ios_wda_source(res.get("value"), max_nodes=max_nodes)
        except Exception:
            try:
                res_x = self._wda_request("GET", "/source", timeout=10.0)
                return flatten_ios_wda_source(res_x.get("value"), max_nodes=max_nodes)
            except Exception:
                return []

    def focus_app(self, app_name: str) -> None:
        sid = self._ensure_session()
        self._wda_request("POST", f"/session/{sid}/wda/apps/launch", {"bundleId": str(app_name).strip()}, timeout=8.0)
        time.sleep(0.4)

    def open_url(self, url: str, app_name: Optional[str] = None) -> None:
        sid = self._ensure_session()
        self._wda_request("POST", f"/session/{sid}/url", {"url": str(url).strip()}, timeout=8.0)

    def inject_click(self, lx: float, ly: float, button: str = "left", click_count: int = 1) -> None:
        sid = self._ensure_session()
        x, y = int(round(lx)), int(round(ly))
        acts: List[Dict[str, Any]] = []
        for i in range(max(1, click_count)):
            acts.extend([
                {"type": "pointerMove", "duration": 0, "x": x, "y": y},
                {"type": "pointerDown", "button": 0},
                {"type": "pause", "duration": 40},
                {"type": "pointerUp", "button": 0},
            ])
            if i + 1 < click_count:
                acts.append({"type": "pause", "duration": 80})
        self._wda_request(
            "POST",
            f"/session/{sid}/actions",
            {"actions": [{"type": "pointer", "id": "finger1", "parameters": {"pointerType": "touch"}, "actions": acts}]},
            timeout=8.0,
        )

    def inject_hover(self, lx: float, ly: float) -> None:
        return

    def inject_scroll(self, lx: float, ly: float, delta_x: float = 0.0, delta_y: float = 300.0) -> None:
        sw, sh = self._get_logical_size()
        ex = max(12.0, min(sw - 12.0, lx - delta_x))
        ey = max(24.0, min(sh - 24.0, ly - delta_y))
        self.inject_drag(lx, ly, ex, ey, duration_ms=260)

    def inject_drag(
        self,
        start_x: float,
        start_y: float,
        end_x: float,
        end_y: float,
        duration_ms: int = 260,
    ) -> None:
        sid = self._ensure_session()
        x1, y1, x2, y2 = int(round(start_x)), int(round(start_y)), int(round(end_x)), int(round(end_y))
        dur = max(80, int(duration_ms))
        self._wda_request(
            "POST",
            f"/session/{sid}/actions",
            {
                "actions": [{
                    "type": "pointer",
                    "id": "finger1",
                    "parameters": {"pointerType": "touch"},
                    "actions": [
                        {"type": "pointerMove", "duration": 0, "x": x1, "y": y1},
                        {"type": "pointerDown", "button": 0},
                        {"type": "pause", "duration": 60},
                        {"type": "pointerMove", "duration": dur, "x": x2, "y": y2},
                        {"type": "pointerUp", "button": 0},
                    ],
                }]
            },
            timeout=10.0,
        )

    def type_unicode_direct(self, text: str) -> None:
        sid = self._ensure_session()
        self._wda_request("POST", f"/session/{sid}/wda/keys", {"value": list(str(text or ""))}, timeout=8.0)

    def paste_unicode_text(self, text: str, settle_ms: int = 120) -> None:
        self.type_unicode_direct(text)
        time.sleep(max(0.06, settle_ms / 1000.0))

    def send_hotkey(self, keys: Sequence[str]) -> None:
        for k in keys:
            low = str(k).strip().lower()
            if low == "home":
                self._wda_request("POST", "/wda/homescreen", {}, timeout=5.0)
            elif low in ("enter", "return"):
                self.type_unicode_direct("\n")
            elif low in ("volume_up", "volumeup"):
                sid = self._ensure_session()
                self._wda_request("POST", f"/session/{sid}/wda/pressButton", {"name": "volumeUp"}, timeout=5.0)
            elif low in ("volume_down", "volumedown"):
                sid = self._ensure_session()
                self._wda_request("POST", f"/session/{sid}/wda/pressButton", {"name": "volumeDown"}, timeout=5.0)
            else:
                raise RuntimeError(f"Unsupported iOS WDA key: {k}")
