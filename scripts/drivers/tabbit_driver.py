#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Lock-Screen-Immune Unattended Tabbit Browser Driver for Omni-UI-Pilot (`--platform tabbit`).

Implements the exact same `OSDriver` 6-primitive contract (`capture_frame`, `dump_ui_tree`,
`inject_click`, `type_unicode_direct`, `paste_unicode_text`, `send_hotkey`, `open_url`) on top
of `~/.local/bin/tabbit-cli` persistent task spaces.

Why this exists alongside `MacOSDriver`:
  - When macOS physical screen is locked (`CGSSessionScreenIsLocked == True`, e.g. user away at lunch
    or overnight unattended regression), macOS security blanks `Quartz.CGWindowListCreateImage` to black
    and blocks `CGEventPost`.
  - `TabbitDriver` runs the EXACT SAME `omni-ui-pilot` semantic JSON recipes (`ChunkRunner` + `dHash`
    circuit breaker + `TypeSafe Jev` safety gate + `QA-1..QA-4` standalone `verify`) inside an isolated
    Tabbit task tab even while the workstation screen is locked!
"""

from __future__ import annotations

import atexit
import base64
import io
import json
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from PIL import Image

_ACTIVE_TABBIT_DRIVERS: Set["TabbitDriver"] = set()


def _cleanup_all_active_tabbit_drivers() -> None:
    for drv in list(_ACTIVE_TABBIT_DRIVERS):
        try:
            drv.close()
        except Exception:
            pass


atexit.register(_cleanup_all_active_tabbit_drivers)

from protocol import (
    FramePacket,
    OCRBox,
    PointerAndWindowState,
    UINode,
    WindowMeta,
    compute_dhash64_from_pil,
    encode_pil_to_ram,
    normalize_role,
    now_ms,
)


class TabbitDriver:
    platform_name = "tabbit"

    def __init__(
        self,
        task_name: str = "omni-ui-pilot-tabbit",
        privacy_guard: bool = True,
        max_long_edge: int = 1280,
        auto_cleanup_atexit: bool = True,
    ) -> None:
        self.task_name = task_name
        self._base_task_name = task_name
        self._task_seq = 0
        self.privacy_guard = privacy_guard
        self.max_long_edge = max_long_edge
        self.auto_cleanup_atexit = auto_cleanup_atexit
        self.background_mode = True
        self._task_touched = False
        self._fused_cache_ts: float = 0.0
        self._fused_cache_nodes: Optional[List[UINode]] = None
        self._fused_cache_frame: Optional[FramePacket] = None
        self.last_page_meta: Dict[str, str] = {"url": "", "title": ""}
        self.network_anomalies: List[Dict[str, Any]] = []
        self.last_downloads: List[Dict[str, Any]] = []
        self._cli_path = str(Path.home() / ".local/bin/tabbit-cli")
        if not Path(self._cli_path).exists():
            found = shutil.which("tabbit-cli")
            if found:
                self._cli_path = found

    def _run_js(self, js_code: str, timeout_ms: int = 25000) -> Any:
        if not Path(self._cli_path).exists():
            raise RuntimeError("ENV_TABBIT_CLI_MISSING: ~/.local/bin/tabbit-cli not found")
        cmd = [self._cli_path, "nodejs", "--task", self.task_name, "--timeout-ms", str(int(timeout_ms))]
        if not self._task_touched:
            cmd.append("--group")
            self._task_touched = True
            if self.auto_cleanup_atexit:
                _ACTIVE_TABBIT_DRIVERS.add(self)
        proc = subprocess.run(
            cmd,
            input=js_code.encode("utf-8"),
            capture_output=True,
            timeout=max(10.0, timeout_ms / 1000.0 + 5.0),
            check=False,
        )
        out_txt = proc.stdout.decode("utf-8", errors="replace")
        json_lines = [ln.strip() for ln in out_txt.splitlines() if ln.strip().startswith("{")]
        if not json_lines:
            raise RuntimeError(f"tabbit-cli returned no JSON receipt (rc={proc.returncode}): {proc.stderr.decode('utf-8','replace')[:200]}")
        receipt = json.loads(json_lines[-1])
        if receipt.get("status") != "succeeded":
            err = (receipt.get("result") or {}).get("error") or receipt.get("error") or str(receipt)
            raise RuntimeError(f"tabbit-cli evaluation failed: {str(err)[:240]}")
        res = receipt.get("result") or {}
        if "path" in res and Path(res["path"]).exists():
            file_obj = json.loads(Path(res["path"]).read_text(encoding="utf-8"))
            return file_obj.get("value", file_obj) if isinstance(file_obj, dict) else file_obj
        return res.get("value")

    def invalidate_ocr_cache(self) -> None:
        self._fused_cache_ts = 0.0
        self._fused_cache_nodes = None
        self._fused_cache_frame = None

    def close(self) -> None:
        """Close task space AND discard task-created tabs (`--discard`) so 0 orphan tabs remain in user's browser!"""
        self.invalidate_ocr_cache()
        _ACTIVE_TABBIT_DRIVERS.discard(self)
        finished_task = self.task_name
        self._task_touched = False
        self._task_seq += 1
        self.task_name = f"{self._base_task_name}-{self._task_seq}"
        if Path(self._cli_path).exists():
            subprocess.run(
                [self._cli_path, "finish", "--task", finished_task, "--discard"],
                capture_output=True,
                timeout=6,
                check=False,
            )

    def doctor(self) -> Dict[str, Any]:
        """Zero-tab health probe via `tabbit-cli diagnose` (never spawns an `about:blank` tab!)."""
        exists = Path(self._cli_path).exists()
        if not exists:
            return {"platform": "tabbit", "ready": False, "reason": "ENV_TABBIT_CLI_MISSING"}
        try:
            proc = subprocess.run([self._cli_path, "diagnose"], capture_output=True, timeout=6, check=False)
            out_txt = proc.stdout.decode("utf-8", errors="replace")
            json_lines = [ln.strip() for ln in out_txt.splitlines() if ln.strip().startswith("{")]
            if not json_lines:
                return {"platform": "tabbit", "ready": False, "reason": f"diagnose_no_json(rc={proc.returncode})"}
            diag = json.loads(json_lines[-1])
            ok = bool(diag.get("ok")) and (diag.get("connection") or {}).get("browser") == "connected"
            return {
                "platform": "tabbit",
                "ready": ok,
                "lock_screen_immune": True,
                "zero_tab_probe": True,
                "browser": diag.get("browser", "Tabbit Browser"),
                "open_user_tab_count": len(((diag.get("available") or {}).get("tabs")) or []),
            }
        except Exception as exc:
            return {"platform": "tabbit", "ready": False, "reason": str(exc)}

    def list_windows(self) -> List[WindowMeta]:
        info = self._run_js(
            "const vp = page.viewportSize() || {width: 1440, height: 900}; return { title: await page.title(), w: vp.width, h: vp.height };"
        )
        w = float((info or {}).get("w") or 1440.0)
        h = float((info or {}).get("h") or 900.0)
        title = str((info or {}).get("title") or "")
        return [
            WindowMeta(
                window_id=self.task_name,
                pid=1,
                app_name="Tabbit",
                title=title,
                bounds=(0.0, 0.0, w, h),
                is_frontmost=True,
                is_sensitive=False,
            )
        ]

    def read_pointer_and_active_window(self) -> PointerAndWindowState:
        wins = self.list_windows()
        title = wins[0].title if wins else ""
        return PointerAndWindowState(0.0, 0.0, 1, "Tabbit", title, False)

    def check_human_takeover(self, max_drift_px: float = 24.0) -> Tuple[bool, str]:
        return False, ""

    @staticmethod
    def _net_sensor_install_and_harvest_js() -> str:
        """Idempotent in-page HTTP 4xx/5xx (fetch + XHR) & JS error ring-buffer sensor (scrubs secrets)."""
        return """
            (() => {
              if (!window.__omniNetHookInstalled) {
                window.__omniNetHookInstalled = true;
                window.__omniAnomalies = [];
                const pushAnom = (item) => {
                  try {
                    if (!Array.isArray(window.__omniAnomalies)) window.__omniAnomalies = [];
                    if (window.__omniAnomalies.length >= 24) window.__omniAnomalies.shift();
                    const cleanUrl = String(item.url || '').replace(/([?&](?:token|access_token|password|pwd|secret|key)=)[^&]+/gi, '$1***');
                    const cleanMsg = String(item.message || '').replace(/(Bearer\\s+)[A-Za-z0-9._\\-]+/gi, '$1***').slice(0, 220);
                    window.__omniAnomalies.push({
                      kind: String(item.kind || 'http_error'),
                      status: Number(item.status || 0),
                      method: String(item.method || ''),
                      url: cleanUrl.slice(0, 200),
                      message: cleanMsg,
                      ts: Date.now()
                    });
                  } catch (e) {}
                };
                const origFetch = window.fetch;
                if (typeof origFetch === 'function') {
                  window.fetch = async function(...args) {
                    const reqUrl = (args[0] && args[0].url) ? args[0].url : String(args[0] || '');
                    const method = (args[1] && args[1].method) ? args[1].method : 'GET';
                    try {
                      const resp = await origFetch.apply(this, args);
                      if (resp && resp.status >= 400) {
                        let snippet = resp.statusText || '';
                        try {
                          const txt = await resp.clone().text();
                          if (txt) snippet = txt.slice(0, 180);
                        } catch (e) {}
                        pushAnom({ kind: 'fetch_http_' + resp.status, status: resp.status, method, url: reqUrl, message: snippet });
                      }
                      return resp;
                    } catch (err) {
                      pushAnom({ kind: 'fetch_network_error', status: 0, method, url: reqUrl, message: String(err || '') });
                      throw err;
                    }
                  };
                }
                const origOpen = XMLHttpRequest.prototype.open;
                const origSend = XMLHttpRequest.prototype.send;
                XMLHttpRequest.prototype.open = function(method, url, ...rest) {
                  this.__omniMeta = { method: String(method || 'GET'), url: String(url || '') };
                  return origOpen.call(this, method, url, ...rest);
                };
                XMLHttpRequest.prototype.send = function(...args) {
                  this.addEventListener('loadend', function() {
                    try {
                      if (this.status >= 400) {
                        const meta = this.__omniMeta || {};
                        const bodyTxt = (typeof this.responseText === 'string') ? this.responseText.slice(0, 180) : '';
                        pushAnom({ kind: 'xhr_http_' + this.status, status: this.status, method: meta.method, url: meta.url, message: bodyTxt });
                      }
                    } catch (e) {}
                  });
                  return origSend.apply(this, args);
                };
                window.addEventListener('error', (ev) => {
                  pushAnom({ kind: 'js_error', status: 0, method: 'RUNTIME', url: location.href, message: String((ev && ev.message) || '') });
                });
                window.addEventListener('unhandledrejection', (ev) => {
                  pushAnom({ kind: 'unhandled_promise', status: 0, method: 'PROMISE', url: location.href, message: String((ev && ev.reason) || '') });
                });
              }
              const list = Array.isArray(window.__omniAnomalies) ? window.__omniAnomalies.slice() : [];
              window.__omniAnomalies = [];
              return list;
            })()
        """

    def _absorb_anomalies(self, items: Any) -> None:
        if not isinstance(items, list):
            return
        for it in items:
            if isinstance(it, dict) and len(self.network_anomalies) < 40:
                self.network_anomalies.append(it)

    @staticmethod
    def _dom_tree_extractor_js_expr(max_nodes: int) -> str:
        from visual_grounding import CANVAS_SCENE_GRAPH_READONLY_JS
        return f"""
            (maxN) => {{
            const out = [];
            const seen = new Set();
            const prioritySel = '.ant-message-notice-content, .ant-notification-notice, .el-message__content, .ant-empty-description, .ant-table-tbody td, .ant-modal-content button, .el-dialog button, .ant-popover button, .action-icon-btn, .ant-input-search-button, button, a, input, textarea, [role="button"], [role="tab"], [role="menuitem"], [role="option"], .ant-menu-item, .ant-menu-submenu-title, .ant-select-item-option, .el-tabs__item, .ant-tabs-tab, .ant-btn, .el-button, h1, h2, h3, h4, label, p, td, th, span, div';
            function inferIconSemantic(el) {{
              const cls = ((typeof el.className === 'string' ? el.className : '') + ' ' + (el.getAttribute('data-testid') || '')).toLowerCase();
              if (cls.includes('icon-btn-edit') || cls.includes('-btn-edit') || cls.includes('anticon-edit')) return '编辑';
              if (cls.includes('icon-btn-delete') || cls.includes('icon-btn-del') || cls.includes('-btn-delete') || cls.includes('delete-icon') || cls.includes('anticon-delete')) return '删除';
              if (cls.includes('icon-btn-details') || cls.includes('-btn-detail')) return '详情';
              if (cls.includes('icon-btn-export') || cls.includes('-btn-export')) return '导出';
              if (cls.includes('ant-input-search-button') || cls.includes('anticon-search')) return '搜索';
              return '';
            }}
            // Recursively traverse top document + open shadowRoots + same-origin iframes (offsetting iframe bounds into viewport coords!)
            function collectCandidatesDeep(rootDocOrShadow, offsetX, offsetY, depth) {{
              const entries = [];
              if (!rootDocOrShadow || depth > 4) return entries;
              let matched = [];
              try {{ matched = Array.from(rootDocOrShadow.querySelectorAll(prioritySel)); }} catch (e) {{ matched = []; }}
              for (const el of matched) {{
                entries.push([el, offsetX, offsetY]);
              }}
              let allNodes = [];
              try {{ allNodes = Array.from(rootDocOrShadow.querySelectorAll('*')); }} catch (e) {{ allNodes = []; }}
              for (const host of allNodes) {{
                if (host.shadowRoot) {{
                  for (const sub of collectCandidatesDeep(host.shadowRoot, offsetX, offsetY, depth + 1)) entries.push(sub);
                }}
                if (host.tagName && host.tagName.toLowerCase() === 'iframe') {{
                  try {{
                    const fr = host.getBoundingClientRect();
                    if (fr.width >= 20 && fr.height >= 20 && host.contentDocument) {{
                      for (const sub of collectCandidatesDeep(host.contentDocument, offsetX + fr.left, offsetY + fr.top, depth + 1)) entries.push(sub);
                    }}
                  }} catch (e) {{}}
                }}
              }}
              return entries;
            }}
            const candidates = collectCandidatesDeep(document, 0, 0, 0);
            for (const [el, offX, offY] of candidates) {{
              if (out.length >= maxN) break;
              if (seen.has(el)) continue;
              seen.add(el);
              const r = el.getBoundingClientRect();
              const vx = r.left + offX;
              const vy = r.top + offY;
              if (r.width < 4 || r.height < 4 || vy < 0 || vx < 0 || (vx + r.width) > window.innerWidth || (vy + r.height) > window.innerHeight) continue;
              const winView = (el.ownerDocument && el.ownerDocument.defaultView) ? el.ownerDocument.defaultView : window;
              const st = winView.getComputedStyle(el);
              if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity) === 0 || st.pointerEvents === 'none') continue;
              const tag = el.tagName.toLowerCase();
              const iconSem = inferIconSemantic(el);
              let role = el.getAttribute('role') || '';
              if (!role) {{
                if (el.classList.contains('el-tabs__item') || el.classList.contains('ant-tabs-tab')) role = 'tab';
                else if (iconSem || tag === 'button' || el.classList.contains('ant-btn') || el.classList.contains('el-button')) role = 'button';
                else if (tag === 'input') role = el.type === 'password' ? 'password' : (el.type === 'file' ? 'button' : 'textfield');
                else if (tag === 'textarea') role = 'textfield';
                else if (tag === 'a') role = 'link';
                else if (el.classList.contains('ant-menu-item') || el.classList.contains('ant-menu-submenu-title')) role = 'menuitem';
                else if ((tag === 'span' || tag === 'div' || tag === 'p' || tag === 'label' || /^h[1-4]$/.test(tag)) && el.children.length === 0) role = 'text';
                else if (tag === 'td' || tag === 'th' || el.classList.contains('ant-empty-description') || el.classList.contains('ant-message-notice-content') || el.classList.contains('el-message__content')) role = 'text';
              }}
              if (!role) continue;
              let label = '';
              if (tag === 'input' || tag === 'textarea') {{
                label = el.placeholder || el.getAttribute('aria-label') || el.id || el.name || '';
                if (!label) {{
                  const item = el.closest('.ant-form-item, .el-form-item');
                  if (item) {{
                    const lbl = item.querySelector('label');
                    if (lbl) label = (lbl.innerText || '').trim();
                  }}
                }}
              }} else {{
                label = (el.innerText || el.getAttribute('aria-label') || el.getAttribute('title') || iconSem || '').trim();
              }}
              label = label.replace(/\\s+/g, ' ').trim();
              if (!label && role !== 'textfield' && role !== 'password') continue;
              if (label.length > 120) continue;
              out.push({{
                role,
                name: label,
                bounds: [Math.round(vx * 10) / 10, Math.round(vy * 10) / 10, Math.round(r.width * 10) / 10, Math.round(r.height * 10) / 10],
                enabled: !el.disabled,
                focused: (el.ownerDocument ? el.ownerDocument.activeElement : document.activeElement) === el
              }});
            }}
            {CANVAS_SCENE_GRAPH_READONLY_JS}
            return out;
            }}
        """

    @staticmethod
    def _items_to_uinodes(items: Any) -> List[UINode]:
        nodes: List[UINode] = []
        for idx, it in enumerate(items or []):
            b = it.get("bounds") or [0, 0, 0, 0]
            raw_r = str(it.get("role", ""))
            nodes.append(
                UINode(
                    node_id=f"tab-{idx}",
                    role=normalize_role(raw_r),
                    name=str(it.get("name", "")),
                    bounds=(float(b[0]), float(b[1]), float(b[2]), float(b[3])),
                    enabled=bool(it.get("enabled", True)),
                    focused=bool(it.get("focused", False)),
                    raw_role=raw_r,
                )
            )
        return nodes

    def _decode_shot_to_frame(self, res: Dict[str, Any], max_long_edge: Optional[int] = None) -> FramePacket:
        shot_path = str((res or {}).get("path") or "")
        if shot_path and Path(shot_path).exists():
            p_shot = Path(shot_path)
            raw_img = p_shot.read_bytes()
            try:
                p_shot.unlink()
            except OSError:
                pass
        else:
            raw_img = base64.b64decode(res["b64"])
        lw, lh = float(res["w"]), float(res["h"])
        pw_probe = res.get("pw_probe") if isinstance(res.get("pw_probe"), dict) else {}
        pw_found = bool(pw_probe.get("found"))
        pw_boxes = [
            tuple(r) for r in (pw_probe.get("rects") or [])
            if isinstance(r, (list, tuple)) and len(r) == 4
        ]
        if pw_found and not pw_boxes:
            from protocol import create_privacy_blackout_frame
            return FramePacket(
                image_bytes=create_privacy_blackout_frame(),
                mime_type="image/jpeg",
                frame_w=640,
                frame_h=360,
                logical_origin_x=0.0,
                logical_origin_y=0.0,
                logical_w=max(1.0, lw),
                logical_h=max(1.0, lh),
                scale_factor=1.0,
                dhash64=0,
                timestamp_ms=now_ms(),
                privacy_masked=True,
                mask_reason="tabbit_password_field_bounds_unavailable_fail_closed",
            )
        redacted_cnt = 0
        with Image.open(io.BytesIO(raw_img)) as pil_img:
            rgb_img = pil_img.convert("RGB")
            if pw_boxes:
                from protocol import redact_password_boxes_on_pil
                rgb_img, redacted_cnt = redact_password_boxes_on_pil(
                    rgb_img,
                    pw_boxes,
                    logical_origin_x=0.0,
                    logical_origin_y=0.0,
                    logical_w=lw,
                    logical_h=lh,
                )
            dhash = compute_dhash64_from_pil(rgb_img)
            edge = max_long_edge if max_long_edge is not None else self.max_long_edge
            jpg_bytes, enc_w, enc_h = encode_pil_to_ram(rgb_img, max_long_edge=edge, fmt="JPEG", quality=82)
        return FramePacket(
            image_bytes=jpg_bytes,
            mime_type="image/jpeg",
            frame_w=enc_w,
            frame_h=enc_h,
            logical_origin_x=0.0,
            logical_origin_y=0.0,
            logical_w=lw,
            logical_h=lh,
            scale_factor=1.0,
            dhash64=dhash,
            timestamp_ms=now_ms(),
            redacted_password_boxes=redacted_cnt,
        )

    def capture_tree_and_frame(
        self,
        app_name: Optional[str] = None,
        max_nodes: int = 120,
        max_long_edge: Optional[int] = None,
    ) -> Tuple[List[UINode], FramePacket]:
        """Single-RPC fused DOM UI tree + JPEG viewport capture (cuts 2 tabbit-cli forks & PNG overhead in half!)."""
        now_t = time.monotonic()
        if (
            self._fused_cache_nodes is not None
            and self._fused_cache_frame is not None
            and (now_t - self._fused_cache_ts) <= 1.5
            and len(self._fused_cache_nodes) >= min(4, max_nodes)
        ):
            return list(self._fused_cache_nodes[:max_nodes]), self._fused_cache_frame

        fn_js = self._dom_tree_extractor_js_expr(max_nodes)
        net_js = self._net_sensor_install_and_harvest_js()
        from protocol import DOM_PASSWORD_RECTS_JS
        res = self._run_js(
            f"""
            let vp = page.viewportSize();
            if (!vp || vp.width < 1366) {{
              await page.setViewportSize({{ width: 1440, height: 900 }});
              vp = {{ width: 1440, height: 900 }};
            }}
            const [items, shot, titleStr, anoms, pwProbe] = await Promise.all([
              page.evaluate({fn_js}, {int(max_nodes)}),
              page.screenshot({{ type: 'png' }}),
              page.title().catch(() => ''),
              page.evaluate(() => {net_js}).catch(() => []),
              page.evaluate({DOM_PASSWORD_RECTS_JS}).catch(() => ({{ found: false, rects: [] }}))
            ]);
            const urlStr = page.url();
            if (Buffer.isBuffer(shot)) {{
              return {{ items, anomalies: anoms, pw_probe: pwProbe, b64: shot.toString('base64'), path: '', w: vp.width, h: vp.height, title: titleStr, url: urlStr }};
            }}
            return {{ items, anomalies: anoms, pw_probe: pwProbe, path: (shot && shot.path) ? String(shot.path) : '', b64: '', w: vp.width, h: vp.height, title: titleStr, url: urlStr }};
            """
        )
        self._absorb_anomalies((res or {}).get("anomalies"))
        self.last_page_meta = {
            "url": str((res or {}).get("url") or ""),
            "title": str((res or {}).get("title") or ""),
        }
        nodes = self._items_to_uinodes((res or {}).get("items") or [])
        fp = self._decode_shot_to_frame(res or {}, max_long_edge=max_long_edge)
        self._fused_cache_nodes = nodes
        self._fused_cache_frame = fp
        self._fused_cache_ts = time.monotonic()
        return list(nodes[:max_nodes]), fp

    def capture_frame(self, app_name: Optional[str] = None, max_long_edge: Optional[int] = None) -> FramePacket:
        if (
            self._fused_cache_frame is not None
            and (time.monotonic() - self._fused_cache_ts) <= 1.5
        ):
            return self._fused_cache_frame
        from protocol import DOM_PASSWORD_RECTS_JS
        res = self._run_js(
            f"""
            let vp = page.viewportSize();
            if (!vp || vp.width < 1366) {{
              await page.setViewportSize({{ width: 1440, height: 900 }});
              vp = {{ width: 1440, height: 900 }};
            }}
            const [shot, pwProbe] = await Promise.all([
              page.screenshot({{ type: 'png' }}),
              page.evaluate({DOM_PASSWORD_RECTS_JS}).catch(() => ({{ found: false, rects: [] }}))
            ]);
            if (Buffer.isBuffer(shot)) {{
              return {{ b64: shot.toString('base64'), path: '', w: vp.width, h: vp.height, pw_probe: pwProbe }};
            }}
            return {{ path: (shot && shot.path) ? String(shot.path) : '', b64: '', w: vp.width, h: vp.height, pw_probe: pwProbe }};
            """
        )
        return self._decode_shot_to_frame(res or {}, max_long_edge=max_long_edge)

    def dump_ui_tree(self, app_name: Optional[str] = None, max_nodes: int = 260) -> List[UINode]:
        if (
            self._fused_cache_nodes is not None
            and (time.monotonic() - self._fused_cache_ts) <= 1.5
            and len(self._fused_cache_nodes) >= min(4, max_nodes)
        ):
            return list(self._fused_cache_nodes[:max_nodes])
        fn_js = self._dom_tree_extractor_js_expr(max_nodes)
        items = self._run_js(f"return await page.evaluate({fn_js}, {int(max_nodes)});")
        return self._items_to_uinodes(items)

    def dump_ocr_boxes(self, app_name: Optional[str] = None) -> List[OCRBox]:
        from ocr_engine import extract_ocr_boxes_from_frame, normalize_ocr_token
        nodes = self.dump_ui_tree(app_name=app_name, max_nodes=900)
        dom_boxes = [OCRBox(text=n.name, logical_bounds=n.bounds, confidence=1.0) for n in nodes if n.name]
        try:
            fp = self.capture_frame(app_name=app_name)
            vis_boxes = extract_ocr_boxes_from_frame(fp)
            seen = {normalize_ocr_token(b.text) for b in dom_boxes if b.text}
            for vb in vis_boxes:
                tok = normalize_ocr_token(vb.text)
                if tok and tok not in seen:
                    dom_boxes.append(vb)
                    seen.add(tok)
        except Exception:
            pass
        return dom_boxes

    def locate_ocr_text(self, query_text: str, index: int = 0, app_name: Optional[str] = None) -> Optional[Tuple[float, float]]:
        q = "".join(query_text.split()).lower()
        pt = self._run_js(
            f"""
            return await page.evaluate(([q, idx]) => {{
            function inferIconText(el) {{
              const cls = ((typeof el.className === 'string' ? el.className : '') + ' ' + (el.getAttribute('data-testid') || '')).toLowerCase();
              if (cls.includes('icon-btn-edit') || cls.includes('-btn-edit') || cls.includes('anticon-edit')) return '编辑';
              if (cls.includes('icon-btn-delete') || cls.includes('icon-btn-del') || cls.includes('-btn-delete') || cls.includes('delete-icon') || cls.includes('anticon-delete')) return '删除';
              if (cls.includes('icon-btn-details') || cls.includes('-btn-detail')) return '详情';
              if (cls.includes('icon-btn-export') || cls.includes('-btn-export')) return '导出';
              if (cls.includes('ant-input-search-button') || cls.includes('anticon-search')) return '搜索';
              return '';
            }}
            function scanRoot(root, ox, oy, depth) {{
              const btnExact = [];
              const btnSub = [];
              const txtExact = [];
              const txtSub = [];
              const offFoldBtn = [];
              const offFoldTxt = [];
              const interactiveSel = '.action-icon-btn, .ant-input-search-button, button, a, .ant-btn, [role="button"], [role="tab"], [role="menuitem"], [role="option"], .ant-menu-item, .ant-menu-submenu-title, .ant-select-item-option, .ant-checkbox-wrapper, .ant-radio-wrapper';
              const els = root.querySelectorAll ? Array.from(root.querySelectorAll('*')) : [];
              for (const el of els) {{
                if ((depth || 0) < 3) {{
                  if (el.shadowRoot) {{
                    const sh = scanRoot(el.shadowRoot, ox || 0, oy || 0, (depth || 0) + 1);
                    for (const item of sh) offFoldBtn.push(item);
                  }}
                  const tn = (el.tagName || '').toLowerCase();
                  if (tn === 'iframe' || tn === 'frame') {{
                    try {{
                      const fr = el.getBoundingClientRect();
                      if (fr.width >= 16 && fr.height >= 16 && el.contentDocument) {{
                        const sub = scanRoot(el.contentDocument, (ox || 0) + fr.left, (oy || 0) + fr.top, (depth || 0) + 1);
                        for (const item of sub) btnExact.push(item);
                      }}
                    }} catch (e) {{}}
                    continue;
                  }}
                }}
                const iconSem = inferIconText(el);
                const isInteractive = Boolean(iconSem || (el.matches && el.matches(interactiveSel)));
                if (!isInteractive) {{
                  const tagL = (el.tagName || '').toLowerCase();
                  if (!['span', 'label', 'td', 'div', 'th'].includes(tagL)) continue;
                  if (el.children.length > 1) continue;
                  if (el.querySelector && el.querySelector('button, a, input, .ant-btn, .action-icon-btn')) continue;
                }}
                const r = el.getBoundingClientRect();
                if (r.width < 4 || r.height < 4) continue;
                const viewW = (el.ownerDocument && el.ownerDocument.defaultView) ? el.ownerDocument.defaultView : window;
                const st = viewW.getComputedStyle(el);
                if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity) === 0 || st.pointerEvents === 'none') continue;
                const rawT = ((el.innerText || '') || iconSem).replace(/\\s+/g, '').toLowerCase();
                const cleanT = rawT.replace(/^\\+/, '');
                if (!rawT || rawT.length > 60) continue;
                const gl = r.left + (ox || 0);
                const gt = r.top + (oy || 0);
                const gr = r.right + (ox || 0);
                const gb = r.bottom + (oy || 0);
                const inVp = (gt >= 0 && gl >= 0 && gr <= window.innerWidth && gb <= window.innerHeight);
                const rec = {{ el, ox: ox || 0, oy: oy || 0 }};
                if (inVp) {{
                  if (rawT === q || cleanT === q) {{
                    if (isInteractive) btnExact.push(rec);
                    else txtExact.push(rec);
                  }} else if (rawT.includes(q)) {{
                    if (isInteractive) btnSub.push(rec);
                    else txtSub.push(rec);
                  }}
                }} else {{
                  // Off-fold vertically OR horizontally scrolled right in wide enterprise AntD/ElTable!
                  if (rawT === q || cleanT === q || rawT.includes(q)) {{
                    if (isInteractive) offFoldBtn.push(rec);
                    else offFoldTxt.push(rec);
                  }}
                }}
              }}
              return btnExact.concat(txtExact, btnSub, txtSub, offFoldBtn, offFoldTxt);
            }}
            const topPopups = Array.from(document.querySelectorAll('.ant-popover:not(.ant-popover-hidden), .ant-select-dropdown:not(.ant-select-dropdown-hidden), .ant-dropdown:not(.ant-dropdown-hidden)'))
              .filter(el => {{
                const r = el.getBoundingClientRect();
                const st = window.getComputedStyle(el);
                return r.width > 20 && r.height > 20 && st.display !== 'none' && st.visibility !== 'hidden';
              }});
            const modals = Array.from(document.querySelectorAll('[role="dialog"], .ant-modal, .ant-modal-content, .ant-drawer-content'))
              .filter(el => {{
                const r = el.getBoundingClientRect();
                const st = window.getComputedStyle(el);
                return r.width > 20 && r.height > 20 && st.display !== 'none' && st.visibility !== 'hidden';
              }});
            let pool = [];
            if (topPopups.length > 0) {{
              pool = scanRoot(topPopups[topPopups.length - 1], 0, 0, 0);
            }}
            if (pool.length === 0 && modals.length > 0) {{
              pool = scanRoot(modals[modals.length - 1], 0, 0, 0);
            }}
            if (pool.length === 0) {{
              pool = scanRoot(document, 0, 0, 0);
            }}
            if (pool.length === 0) return null;
            const chosenRec = (idx >= 0 && idx < pool.length) ? pool[idx] : pool[0];
            const chosen = chosenRec.el;
            let cr = chosen.getBoundingClientRect();
            const gx0 = cr.left + chosenRec.ox;
            const gy0 = cr.top + chosenRec.oy;
            if (gy0 < 0 || (gy0 + cr.height) > window.innerHeight || gx0 < 0 || (gx0 + cr.width) > window.innerWidth) {{
              chosen.scrollIntoView({{ block: 'center', inline: 'center' }});
              cr = chosen.getBoundingClientRect();
            }}
            return [Math.round((cr.left + chosenRec.ox + cr.width / 2) * 100) / 100, Math.round((cr.top + chosenRec.oy + cr.height / 2) * 100) / 100];
            }}, [{json.dumps(q)}, {int(index)}]);
            """
        )
        return (float(pt[0]), float(pt[1])) if pt else None

    def locate_input_below_label(self, label_query: str, app_name: Optional[str] = None) -> Optional[Tuple[float, float]]:
        return self._locate_form_input(label_query)

    def locate_input_right_of_label(
        self, label_query: str, offset_x_pt: float = 80.0, index: int = 0, app_name: Optional[str] = None
    ) -> Optional[Tuple[float, float]]:
        return self._locate_form_input(label_query, index=index)

    def _locate_form_input(self, label_query: str, index: int = 0) -> Optional[Tuple[float, float]]:
        q = "".join(ch for ch in label_query if ch not in " *•·:：").lower()
        pt = self._run_js(
            f"""
            return await page.evaluate(([q, idx]) => {{
            function isVisibleBox(el) {{
              if (!el) return false;
              const r = el.getBoundingClientRect();
              if (r.width < 14 || r.height < 12) return false;
              const st = window.getComputedStyle(el);
              if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity) === 0 || st.pointerEvents === 'none') return false;
              return true;
            }}
            function scanInputs(root) {{
              const hits = [];
              for (const item of Array.from(root.querySelectorAll('.ant-form-item, .el-form-item, .form-item'))) {{
                const lbl = item.querySelector('label, .ant-form-item-label, .el-form-item__label');
                if (!lbl) continue;
                const lt = (lbl.innerText || '').replace(/[\\s*•·:：]/g, '').toLowerCase();
                if (lt === q || lt.includes(q)) {{
                  const candidates = Array.from(item.querySelectorAll('.ant-select, .ant-select-selector, textarea, input:not([type="hidden"])'));
                  const inp = candidates.find(isVisibleBox);
                  if (inp) hits.push(inp);
                }}
              }}
              for (const selBox of Array.from(root.querySelectorAll('.ant-select, .ant-select-selector'))) {{
                if (!isVisibleBox(selBox)) continue;
                const sTxt = (selBox.innerText || '').replace(/\\s+/g, '').toLowerCase();
                if (sTxt.includes(q)) hits.push(selBox);
              }}
              for (const inp of Array.from(root.querySelectorAll('input:not([type="hidden"]), textarea'))) {{
                if (!isVisibleBox(inp)) continue;
                const ph = ((inp.placeholder || '') + ' ' + (inp.id || '')).replace(/\\s+/g, '').toLowerCase();
                if (ph.includes(q)) hits.push(inp);
              }}
              return hits;
            }}
            const overlays = Array.from(document.querySelectorAll('[role="dialog"], .ant-modal, .ant-modal-content, .ant-drawer-content'))
              .filter(el => {{
                const r = el.getBoundingClientRect();
                const st = window.getComputedStyle(el);
                return r.width > 20 && r.height > 20 && st.display !== 'none' && st.visibility !== 'hidden';
              }});
            let hits = [];
            if (overlays.length > 0) hits = scanInputs(overlays[overlays.length - 1]);
            if (hits.length === 0) hits = scanInputs(document);
            if (hits.length === 0) return null;
            const chosen = (idx >= 0 && idx < hits.length) ? hits[idx] : hits[0];
            let cr = chosen.getBoundingClientRect();
            if (cr.top < 0 || cr.bottom > window.innerHeight) {{
              chosen.scrollIntoView({{ block: 'center', inline: 'nearest' }});
              cr = chosen.getBoundingClientRect();
            }}
            return [Math.round((cr.left + cr.width / 2) * 100) / 100, Math.round((cr.top + cr.height / 2) * 100) / 100];
            }}, [{json.dumps(q)}, {int(index)}]);
            """
        )
        return (float(pt[0]), float(pt[1])) if pt else None

    def focus_app(self, app_name: str) -> None:
        self._run_js("let vp = page.viewportSize(); if (!vp || vp.width < 1800) { await page.setViewportSize({width: 1920, height: 1080}); } return true;")

    def open_url(self, url: str, app_name: Optional[str] = None) -> str:
        self.invalidate_ocr_cache()
        fn_js = self._dom_tree_extractor_js_expr(120)
        net_js = self._net_sensor_install_and_harvest_js()
        meta = self._run_js(
            f"""
            const vp = {{ width: 1440, height: 900 }};
            await page.setViewportSize(vp);
            try {{
              await page.goto({json.dumps(url)}, {{waitUntil: 'domcontentloaded', timeout: 20000}});
            }} catch (err) {{
              const msg = String(err || '');
              if (!msg.includes('ERR_CERT_') && !msg.includes('SSL')) throw err;
              await page.waitForTimeout(350);
              const bypassed = await page.evaluate(() => {{
                const directProceed = document.querySelector('#proceed-link');
                if (directProceed) {{ directProceed.click(); return true; }}
                const detailsBtn = document.querySelector('#details-button');
                if (detailsBtn) {{
                  detailsBtn.click();
                  const p2 = document.querySelector('#proceed-link');
                  if (p2) {{ p2.click(); return true; }}
                }}
                return false;
              }}).catch(() => false);
              if (bypassed) {{
                await page.waitForLoadState('domcontentloaded', {{timeout: 15000}}).catch(() => {{}});
              }}
            }}
            // Same-Origin sessionStorage Hydration: if this fresh task tab landed on /login while another open Tabbit tab
            // on the EXACT SAME origin is already authenticated, clone same-origin sessionStorage so user doesn't re-login!
            try {{
              const curU = new URL(page.url());
              const ctx = (typeof context !== 'undefined' && context) ? context : (page && page.context ? page.context() : null);
              if (/\\/login/i.test(curU.pathname + curU.hash) && ctx && ctx.pages) {{
                for (const sib of ctx.pages()) {{
                  if (sib === page) continue;
                  const sibUrlStr = sib.url();
                  if (!sibUrlStr || /\\/login/i.test(sibUrlStr)) continue;
                  const sibU = new URL(sibUrlStr);
                  if (sibU.origin !== curU.origin) continue;
                  const entries = await sib.evaluate(() => Object.entries(window.sessionStorage || {{}})).catch(() => []);
                  if (entries && entries.length > 0) {{
                    await page.evaluate((kvs) => {{
                      for (const [k, v] of kvs) window.sessionStorage.setItem(k, v);
                    }}, entries);
                    await page.goto({json.dumps(url)}, {{waitUntil: 'domcontentloaded', timeout: 12000}}).catch(() => {{}});
                    break;
                  }}
                }}
              }}
            }} catch (e) {{}}
            await page.evaluate(() => {net_js}).catch(() => []);
            const tStart = Date.now();
            while (Date.now() - tStart < 1800) {{
              const domReady = await page.evaluate(() => {{
                if (document.readyState === 'loading') return false;
                const els = document.querySelectorAll('input, button, a, textarea, iframe, [role="tab"], [role="button"], h1, h2, svg text');
                let vis = 0;
                for (const el of els) {{
                  const r = el.getBoundingClientRect();
                  if (r.width >= 4 && r.height >= 4) {{
                    vis += 1;
                    if (vis >= 2) return true;
                  }}
                }}
                return document.readyState === 'complete' && vis >= 1;
              }}).catch(() => false);
              if (domReady) {{
                await page.waitForTimeout(120);
                break;
              }}
              await page.waitForTimeout(90);
            }}
            const [items, shot, titleStr, anoms] = await Promise.all([
              page.evaluate({fn_js}, 120).catch(() => []),
              page.screenshot({{ type: 'png' }}),
              page.title().catch(() => ''),
              page.evaluate(() => {net_js}).catch(() => [])
            ]);
            const urlStr = page.url();
            if (Buffer.isBuffer(shot)) {{
              return {{ items, anomalies: anoms, b64: shot.toString('base64'), path: '', w: vp.width, h: vp.height, url: urlStr, title: titleStr }};
            }}
            return {{ items, anomalies: anoms, path: (shot && shot.path) ? String(shot.path) : '', b64: '', w: vp.width, h: vp.height, url: urlStr, title: titleStr }};
            """
        )
        if isinstance(meta, dict):
            self._absorb_anomalies(meta.get("anomalies"))
            self.last_page_meta = {
                "url": str(meta.get("url") or url),
                "title": str(meta.get("title") or ""),
            }
            if (meta.get("b64") or meta.get("path")) and meta.get("w") and meta.get("h"):
                try:
                    self._fused_cache_nodes = self._items_to_uinodes(meta.get("items") or [])
                    self._fused_cache_frame = self._decode_shot_to_frame(meta)
                    self._fused_cache_ts = time.monotonic()
                except Exception:
                    self.invalidate_ocr_cache()
        return "Tabbit"

    def upload_file(self, file_path: str, trigger_hint: str = "") -> Dict[str, Any]:
        """Background zero-NSOpenPanel file upload (`<input type='file'>` direct or `filechooser` interception)."""
        self.invalidate_ocr_cache()
        resolved = Path(str(file_path or "").strip()).expanduser().resolve()
        if not resolved.is_file():
            raise FileNotFoundError(f"upload_file_not_found: {resolved}")
        fp_str = str(resolved)
        hint_str = str(trigger_hint or "").strip()
        res = self._run_js(
            f"""
            const [filePath, hint] = [{json.dumps(fp_str)}, {json.dumps(hint_str)}];
            // Strategy 1: direct <input type="file"> (including hidden AntD/ElementUI upload inputs in top doc or same-origin iframes!)
            const fileInputs = page.locator('input[type="file"]');
            const cnt = await fileInputs.count().catch(() => 0);
            if (cnt > 0 && !hint) {{
              await fileInputs.first().setInputFiles(filePath, {{ timeout: 6000 }});
              await page.waitForTimeout(220);
              return {{ ok: true, strategy: 'direct_input_file', file_name: filePath.split('/').pop() }};
            }}
            if (hint) {{
              const fcPromise = page.waitForEvent('filechooser', {{ timeout: 4500 }}).catch(() => null);
              const clicked = await page.evaluate((h) => {{
                const q = h.replace(/\\s+/g, '').toLowerCase();
                const cands = Array.from(document.querySelectorAll('button, .ant-upload, .el-upload, [role="button"], label, a, span'));
                for (const el of cands) {{
                  const r = el.getBoundingClientRect();
                  if (r.width < 12 || r.height < 12) continue;
                  const t = (el.innerText || el.getAttribute('aria-label') || '').replace(/\\s+/g, '').toLowerCase();
                  if (t === q || (q && t.includes(q))) {{ el.click(); return true; }}
                }}
                return false;
              }}, hint);
              if (clicked) {{
                const fc = await fcPromise;
                if (fc) {{
                  await fc.setFiles(filePath);
                  await page.waitForTimeout(220);
                  return {{ ok: true, strategy: 'filechooser_intercept', file_name: filePath.split('/').pop() }};
                }}
              }}
            }}
            if (cnt > 0) {{
              await fileInputs.first().setInputFiles(filePath, {{ timeout: 6000 }});
              await page.waitForTimeout(220);
              return {{ ok: true, strategy: 'fallback_input_file', file_name: filePath.split('/').pop() }};
            }}
            for (const fr of page.frames()) {{
              if (fr === page.mainFrame()) continue;
              const fCnt = await fr.locator('input[type="file"]').count().catch(() => 0);
              if (fCnt > 0) {{
                await fr.locator('input[type="file"]').first().setInputFiles(filePath, {{ timeout: 6000 }});
                await page.waitForTimeout(220);
                return {{ ok: true, strategy: 'iframe_input_file', file_name: filePath.split('/').pop() }};
              }}
            }}
            throw new Error('NO_FILE_INPUT_OR_CHOOSER_FOUND');
            """
        )
        return dict(res or {"ok": True})

    def download_via_click(self, lx: float, ly: float, save_dir: Optional[Path] = None) -> Dict[str, Any]:
        """Click an export/download trigger in background and capture the downloaded file deterministically.

        Handles all 3 real-world browser/Tabbit download paths:
          1. Direct `<a href=... [download]>` authenticated in-page fetch (0 native Save-As dialog, <60ms).
          2. Button-triggered JS `Blob` (`URL.createObjectURL` + `a.click()`) or `window.open` export.
          3. Standard Playwright `download` event OR Tabbit native `~/Downloads` drop fallback.
        """
        self.invalidate_ocr_cache()
        t_click0 = time.time()
        out_root = Path(save_dir).expanduser().resolve() if save_dir else (Path.home() / ".cache" / "omni-ui-pilot" / "downloads")
        out_root.mkdir(parents=True, exist_ok=True)
        res = self._run_js(
            f"""
            const [x, y, outDir] = [{float(lx)}, {float(ly)}, {json.dumps(str(out_root))}];
            // Install in-page anchor/blob/window.open export interceptor
            const preAnchor = await page.evaluate(([px, py]) => {{
              window.__omni_captured_dl__ = null;
              if (!window.__omni_dl_hooked__) {{
                window.__omni_dl_hooked__ = true;
                const origClick = HTMLAnchorElement.prototype.click;
                HTMLAnchorElement.prototype.click = function(...args) {{
                  if (this.href && (this.hasAttribute('download') || this.href.startsWith('blob:') || this.href.startsWith('data:'))) {{
                    window.__omni_captured_dl__ = {{ href: this.href, name: this.getAttribute('download') || '' }};
                    return;
                  }}
                  return origClick.apply(this, args);
                }};
              }}
              const el = document.elementFromPoint(px, py);
              const a = el && el.closest ? el.closest('a[href]') : null;
              if (a && a.href && (a.hasAttribute('download') || /\\.(csv|xlsx?|xls|pdf|zip|json|txt)(\\?|$)/i.test(a.href))) {{
                return {{ href: a.href, name: a.getAttribute('download') || '' }};
              }}
              return null;
            }}, [x, y]).catch(() => null);

            async function fetchInPageAsBase64(targetHref, suggestedName) {{
              return await page.evaluate(async ([u, sName]) => {{
                const resp = await fetch(u, {{ credentials: 'include' }});
                const cd = resp.headers.get('content-disposition') || '';
                let fn = sName || '';
                const m = cd.match(/filename\\*?=(?:UTF-8'')?["']?([^"';\\n]+)/i);
                if (!fn && m) fn = decodeURIComponent(m[1].trim());
                if (!fn) fn = (u.split('?')[0].split('/').pop() || ('download_' + Date.now()));
                const ab = await resp.arrayBuffer();
                const bytes = new Uint8Array(ab);
                let bin = '';
                const chunk = 0x8000;
                for (let i = 0; i < bytes.length; i += chunk) {{
                  bin += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
                }}
                return {{ ok: resp.ok, status: resp.status, filename: fn, b64: btoa(bin) }};
              }}, [targetHref, suggestedName]);
            }}

            if (preAnchor && preAnchor.href) {{
              return await fetchInPageAsBase64(preAnchor.href, preAnchor.name);
            }}

            const [dl] = await Promise.all([
              page.waitForEvent('download', {{ timeout: 2400 }}).catch(() => null),
              page.mouse.click(x, y)
            ]);
            if (dl) {{
              const fname = dl.suggestedFilename() || ('download_' + Date.now());
              const dest = outDir + '/' + fname.replace(/[\\/\\\\]/g, '_');
              await dl.saveAs(dest);
              return {{ ok: true, filename: fname, path: dest }};
            }}
            await page.waitForTimeout(250);
            const postCap = await page.evaluate(() => window.__omni_captured_dl__).catch(() => null);
            if (postCap && postCap.href) {{
              return await fetchInPageAsBase64(postCap.href, postCap.name);
            }}
            return {{ ok: false, fallback_scan: true }};
            """
        )
        info = dict(res or {})
        if info.get("b64"):
            raw_bytes = base64.b64decode(info.pop("b64"))
            safe_name = str(info.get("filename") or f"download_{int(time.time())}").replace("/", "_").replace("\\", "_")
            dest_p = out_root / safe_name
            dest_p.write_bytes(raw_bytes)
            info["filename"] = safe_name
            info["path"] = str(dest_p)
            info["ok"] = True
        elif info.get("fallback_scan"):
            dl_home = Path.home() / "Downloads"
            if dl_home.is_dir():
                recent = sorted(
                    [p for p in dl_home.iterdir() if p.is_file() and not p.name.endswith(".crdownload") and p.stat().st_mtime >= (t_click0 - 0.5)],
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                )
                if recent:
                    import shutil as _shutil
                    dest_p = out_root / recent[0].name
                    _shutil.copy2(recent[0], dest_p)
                    info = {"ok": True, "filename": recent[0].name, "path": str(dest_p)}
        if info.get("path") and Path(info["path"]).is_file():
            info["size_bytes"] = Path(info["path"]).stat().st_size
            self.last_downloads.append(info)
        return info

    def execute_dom_login_fast_path(
        self,
        tenant: str = "",
        username: str = "",
        password: str = "",
        submit: bool = True,
    ) -> Dict[str, Any]:
        """Single-RPC Playwright DOM Login Fast-Path (~350ms total vs 3 VLM rounds / 15 CLI spawns).

        Switches to Password Auth tab if present, fills Tenant/Username/Password directly via DOM events
        (0 clipboard use, 0 secret echo), and strictly halts with `captcha_blocked=True` if a CAPTCHA/SMS
        challenge input is visible (never attempts to solve or bypass CAPTCHAs).
        """
        self.invalidate_ocr_cache()
        res = self._run_js(
            f"""
            const [tenantVal, userVal, passVal, doSubmit] = [{json.dumps(tenant)}, {json.dumps(username)}, {json.dumps(password)}, {json.dumps(bool(submit))}];
            const urlBefore = page.url();
            const filled = [];
            let switchedAuthTab = false;

            // 1. Switch from SMS/QR tab to Password Auth tab if present
            const tabClicked = await page.evaluate(() => {{
              const tabRe = /^(密码认证|账号登录|账密登录|密码登录|账号密码|password\\s*login)$/i;
              const cands = Array.from(document.querySelectorAll('[role="tab"], .el-tabs__item, .ant-tabs-tab, .login-tab, span, div, li'));
              for (const el of cands) {{
                const t = (el.innerText || '').replace(/\\s+/g, '').trim();
                if (!tabRe.test(t)) continue;
                const r = el.getBoundingClientRect();
                if (r.width < 20 || r.height < 14 || r.width > 260) continue;
                const cls = String(el.className || '');
                if (!cls.includes('is-active') && !cls.includes('active') && el.getAttribute('aria-selected') !== 'true') {{
                  el.click();
                  return true;
                }}
                return false;
              }}
              return false;
            }}).catch(() => false);
            if (tabClicked) {{
              switchedAuthTab = true;
              await page.waitForTimeout(220);
            }}

            // 2. Locate visible inputs in the ACTIVE tabpane/viewport (skip off-screen AntD/ElTabs carousel panes!)
            const slots = await page.evaluate(() => {{
              function isActiveVisible(el, minW, minH) {{
                if (!el || el.disabled) return false;
                if (el.closest('.ant-tabs-tabpane-hidden, .el-tab-pane[style*="display: none"], [aria-hidden="true"]')) return false;
                const r = el.getBoundingClientRect();
                if (r.width < minW || r.height < minH) return false;
                if (r.right <= 0 || r.left >= window.innerWidth || r.bottom <= 0 || r.top >= window.innerHeight) return false;
                const st = window.getComputedStyle(el);
                if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity) === 0) return false;
                return true;
              }}
              for (const old of Array.from(document.querySelectorAll('[data-omni-login-idx]'))) {{
                old.removeAttribute('data-omni-login-idx');
              }}
              const inputs = Array.from(document.querySelectorAll('input:not([type="hidden"]):not([type="checkbox"]):not([type="radio"])'));
              const visible = [];
              for (let i = 0; i < inputs.length; i++) {{
                const el = inputs[i];
                if (!isActiveVisible(el, 30, 16)) continue;
                el.setAttribute('data-omni-login-idx', String(i));
                const formItem = el.closest('.el-form-item, .ant-form-item, .form-item, label') || el.parentElement;
                const nearLbl = formItem ? ((formItem.querySelector('label, .ant-form-item-label, .el-form-item__label, .label') || {{}}).innerText || '') : '';
                const hasCaptchaImg = !!(formItem && formItem.querySelector('img, canvas, svg[class*="captcha"], .captcha-img'));
                const hint = `${{el.placeholder || ''}} ${{el.getAttribute('aria-label') || ''}} ${{el.name || ''}} ${{el.id || ''}} ${{nearLbl}} ${{hasCaptchaImg ? 'captcha_img' : ''}}`.toLowerCase();
                visible.push({{ idx: i, type: (el.type || 'text').toLowerCase(), id: (el.id || '').toLowerCase(), hint, readOnly: !!el.readOnly }});
              }}
              return visible;
            }});

            function pickSlot(pred) {{
              return slots.find(pred) || null;
            }}

            const captchaSlot = pickSlot(s => /(验证码|校验码|动态码|captcha|verify\\s*code|sms\\s*code|captcha_img|\\byzm\\b)/i.test(s.hint) || s.id === 'code' || s.id === 'captcha');
            const tenantSlot = pickSlot(s => /(租户|tenant|机构|组织)/i.test(s.hint) && s.type !== 'password');
            const passSlot = pickSlot(s => s.type === 'password' || /(密码|password|passwd)/i.test(s.hint));
            const userSlot = pickSlot(s => (!tenantSlot || s.idx !== tenantSlot.idx) && (!passSlot || s.idx !== passSlot.idx) && (!captchaSlot || s.idx !== captchaSlot.idx) && (/(用户|账号|账户|登录名|手机|user|account|login)/i.test(s.hint) || s.type === 'text'));

            async function fillSlot(slot, val, tag) {{
              if (!slot || slot.idx < 0 || !val) return false;
              if (slot.readOnly) {{
                // Ant Design / Element UI readonly <input role="combobox"> select box:
                // 1) Check if current displayed selection already matches `val` (0ms fast-skip!)
                const alreadySelected = await page.evaluate(([idx, v]) => {{
                  const inp = document.querySelector(`input[data-omni-login-idx="${{idx}}"]`);
                  if (!inp) return false;
                  const box = inp.closest('.ant-select, .el-select, .ant-form-item, .el-form-item') || inp.parentElement;
                  const txt = (box ? (box.innerText || '') : '') + ' ' + (inp.value || '');
                  return txt.toLowerCase().includes(String(v).toLowerCase());
                }}, [slot.idx, val]).catch(() => false);
                if (alreadySelected) {{
                  filled.push(tag);
                  return true;
                }}
                // 2) Otherwise open dropdown and click matching option
                await page.locator(`input[data-omni-login-idx="${{idx}}"]`.replace('${{idx}}', String(slot.idx))).first().click({{ timeout: 1500, force: true }}).catch(() => {{}});
                await page.waitForTimeout(180);
                const picked = await page.evaluate((v) => {{
                  const opts = Array.from(document.querySelectorAll('.ant-select-item-option, .el-select-dropdown__item, [role="option"]'));
                  for (const o of opts) {{
                    const r = o.getBoundingClientRect();
                    if (r.width > 10 && r.height > 10 && (o.innerText || '').toLowerCase().includes(String(v).toLowerCase())) {{
                      o.click();
                      return true;
                    }}
                  }}
                  return false;
                }}, val).catch(() => false);
                if (picked) filled.push(tag);
                return picked;
              }}
              const loc = page.locator(`input[data-omni-login-idx="${{slot.idx}}"]`).first();
              await loc.click({{ timeout: 2000 }}).catch(() => {{}});
              await loc.fill(val, {{ timeout: 2000 }});
              filled.push(tag);
              return true;
            }}

            if (tenantVal && tenantSlot) await fillSlot(tenantSlot, tenantVal, 'tenant');
            if (userVal && userSlot) await fillSlot(userSlot, userVal, 'username');
            if (passVal && passSlot) await fillSlot(passSlot, passVal, 'password');

            // Strict compliance gate: if a CAPTCHA or SMS code input is visible on the active login form, STOP immediately!
            if (captchaSlot) {{
              return {{
                ok: false,
                captcha_blocked: true,
                switched_auth_tab: switchedAuthTab,
                filled_fields: filled,
                url_before: urlBefore,
                url_after: page.url(),
                title_after: await page.title().catch(() => ''),
                reason: 'CAPTCHA_GATE_DETECTED'
              }};
            }}

            let submitted = false;
            let urlBeforeSubmit = page.url();
            const isLoginRoute = (u) => /\\/login(?:[?#\\/]|$)/i.test(String(u || ''));
            if (doSubmit && filled.includes('username') && filled.includes('password')) {{
              urlBeforeSubmit = page.url();
              const taggedSubmit = await page.evaluate(() => {{
                for (const old of Array.from(document.querySelectorAll('[data-omni-login-submit]'))) {{
                  old.removeAttribute('data-omni-login-submit');
                }}
                const btnRe = /^(登\\s*录|登\\s*陆|sign\\s*in|log\\s*in|提交)$/i;
                const btns = Array.from(document.querySelectorAll('button, [role="button"], .el-button, .ant-btn, input[type="submit"]'));
                for (const b of btns) {{
                  if (b.disabled) continue;
                  if (b.closest('.ant-tabs-tabpane-hidden, .el-tab-pane[style*="display: none"], [aria-hidden="true"]')) continue;
                  const r = b.getBoundingClientRect();
                  if (r.width < 30 || r.height < 18) continue;
                  if (r.right <= 0 || r.left >= window.innerWidth || r.bottom <= 0 || r.top >= window.innerHeight) continue;
                  const st = window.getComputedStyle(b);
                  if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity) === 0) continue;
                  const txt = (b.innerText || b.value || '').trim();
                  if (btnRe.test(txt)) {{
                    b.setAttribute('data-omni-login-submit', '1');
                    return true;
                  }}
                }}
                return false;
              }}).catch(() => false);
              let btnClicked = false;
              if (taggedSubmit) {{
                await page.locator('[data-omni-login-submit="1"]').first().click({{ timeout: 2000 }}).then(() => {{ btnClicked = true; }}).catch(() => {{}});
              }}
              if (!btnClicked && passSlot) {{
                await page.locator(`input[data-omni-login-idx="${{passSlot.idx}}"]`).first().press('Enter', {{ timeout: 1500 }}).then(() => {{ btnClicked = true; }}).catch(() => {{}});
              }}
              let toastEarly = '';
              if (btnClicked) {{
                submitted = true;
                const tSub = Date.now();
                while (Date.now() - tSub < 3200) {{
                  await page.waitForTimeout(160);
                  const curToast = await page.evaluate(() => {{
                    const el = document.querySelector('.el-message__content, .ant-message-notice-content, .el-notification__content, .ant-notification-notice-description, .ant-notification-notice-message, .ant-form-item-explain-error, .el-form-item__error, [role="alert"]');
                    return el ? (el.innerText || '').trim().slice(0, 120) : '';
                  }}).catch(() => '');
                  if (curToast) {{
                    toastEarly = curToast;
                    if (/(错误|失败|无效|不正确|锁定|不存在|过期|error|invalid|failed)/i.test(curToast)) break;
                  }}
                  const curU = page.url();
                  if (curU !== urlBeforeSubmit && !isLoginRoute(curU)) {{
                    await page.waitForTimeout(220);
                    break;
                  }}
                }}
              }}
            }}

            const toastLate = await page.evaluate(() => {{
              const el = document.querySelector('.el-message__content, .ant-message-notice-content, .el-notification__content, .ant-notification-notice-description, .ant-notification-notice-message, .ant-form-item-explain-error, .el-form-item__error, [role="alert"]');
              return el ? (el.innerText || '').trim().slice(0, 120) : '';
            }}).catch(() => '');
            const toastTxt = (typeof toastEarly === 'string' && toastEarly) ? toastEarly : toastLate;

            const finalUrl = page.url();
            return {{
              ok: submitted || (filled.length > 0 && !doSubmit),
              captcha_blocked: false,
              switched_auth_tab: switchedAuthTab,
              submitted,
              filled_fields: filled,
              url_before: urlBeforeSubmit || urlBefore,
              url_after: finalUrl,
              left_login_route: Boolean(finalUrl && finalUrl !== (urlBeforeSubmit || urlBefore) && !isLoginRoute(finalUrl)),
              title_after: await page.title().catch(() => ''),
              toast_text: toastTxt
            }};
            """
        )
        self.invalidate_ocr_cache()
        return dict(res or {})

    def inject_click(self, lx: float, ly: float, button: str = "left", click_count: int = 1) -> None:
        self.invalidate_ocr_cache()
        self._run_js(
            f"""
            const shouldSkip = await page.evaluate(([x, y]) => {{
              const hit = document.elementFromPoint(x, y);
              const subTitle = hit && hit.closest ? hit.closest('.ant-menu-submenu-title') : null;
              if (subTitle && subTitle.parentElement && subTitle.parentElement.classList.contains('ant-menu-submenu-open')) {{
                return true;
              }}
              return false;
            }}, [{float(lx)}, {float(ly)}]);
            if (!shouldSkip) {{
              await page.mouse.click({float(lx)}, {float(ly)}, {{button: {json.dumps(button)}, clickCount: {int(click_count)}}});
            }}
            await page.waitForTimeout(120);
            return true;
            """
        )

    def inject_hover(self, lx: float, ly: float) -> None:
        self._run_js(f"await page.mouse.move({float(lx)}, {float(ly)}); await page.waitForTimeout(80); return true;")

    def inject_scroll(self, lx: float, ly: float, delta_x: float = 0.0, delta_y: float = 300.0) -> None:
        self.invalidate_ocr_cache()
        self._run_js(
            f"await page.mouse.move({float(lx)}, {float(ly)}); await page.mouse.wheel({float(delta_x)}, {float(delta_y)}); await page.waitForTimeout(140); return true;"
        )

    def inject_drag(
        self,
        start_x: float,
        start_y: float,
        end_x: float,
        end_y: float,
        duration_ms: int = 240,
        closed_loop: bool = False,
    ) -> None:
        self.invalidate_ocr_cache()
        if closed_loop:
            mid_x = round(start_x + (end_x - start_x) * 0.75, 2)
            mid_y = round(start_y + (end_y - start_y) * 0.75, 2)
            self._run_js(
                f"""
                await page.mouse.move({float(start_x)}, {float(start_y)});
                await page.mouse.down();
                await page.waitForTimeout(25);
                await page.mouse.move({mid_x}, {mid_y}, {{ steps: 10 }});
                await page.waitForTimeout(30);
                await page.mouse.move({float(end_x)}, {float(end_y)}, {{ steps: 8 }});
                await page.waitForTimeout(40);
                await page.mouse.up();
                await page.waitForTimeout(80);
                return true;
                """
            )
            return
        self._run_js(
            f"""
            await page.mouse.move({float(start_x)}, {float(start_y)});
            await page.mouse.down();
            await page.mouse.move({float(end_x)}, {float(end_y)}, {{ steps: 12 }});
            await page.waitForTimeout({max(20, int(duration_ms // 4))});
            await page.mouse.up();
            await page.waitForTimeout(100);
            return true;
            """
        )

    def show_dom_hud_ring(
        self,
        lx: float,
        ly: float,
        label: str = "",
        duration_ms: int = 320,
        radius: float = 22.0,
        mode: str = "aim",
        blocking: bool = False,
    ) -> bool:
        """Render a zero-interference (`pointer-events: none`) glowing HUD target/teaching ring inside Tabbit viewport."""
        color = "#ff5232" if mode == "teach" else "#0ad6a6"
        halo = "rgba(255, 82, 50, 0.26)" if mode == "teach" else "rgba(10, 214, 166, 0.24)"
        wait_ms = max(120, int(duration_ms)) if blocking else 30
        self._run_js(
            f"""
            await page.evaluate(([x, y, r, lbl, col, haloCol, ttl]) => {{
              const old = document.getElementById('__omni_hud_ring__');
              if (old) old.remove();
              const root = document.createElement('div');
              root.id = '__omni_hud_ring__';
              root.style.cssText = 'position:fixed;inset:0;pointer-events:none;z-index:2147483647;';
              const ring = document.createElement('div');
              ring.style.cssText = `position:fixed;left:${{x - r}}px;top:${{y - r}}px;width:${{r * 2}}px;height:${{r * 2}}px;border-radius:50%;border:3px solid ${{col}};box-shadow:0 0 0 6px ${{haloCol}};box-sizing:border-box;pointer-events:none;`;
              const dot = document.createElement('div');
              dot.style.cssText = `position:fixed;left:${{x - 3.5}}px;top:${{y - 3.5}}px;width:7px;height:7px;border-radius:50%;background:${{col}};pointer-events:none;`;
              root.appendChild(ring);
              root.appendChild(dot);
              if (lbl) {{
                const pill = document.createElement('div');
                pill.textContent = lbl;
                pill.style.cssText = `position:fixed;left:${{x + r + 8}}px;top:${{y - 13}}px;padding:3px 10px;border-radius:8px;background:rgba(16,20,28,0.9);border:1.5px solid ${{col}};color:#fff;font:600 12px/18px -apple-system,sans-serif;white-space:nowrap;pointer-events:none;`;
                root.appendChild(pill);
              }}
              document.documentElement.appendChild(root);
              setTimeout(() => {{ if (root.parentNode) root.remove(); }}, ttl);
            }}, [{float(lx)}, {float(ly)}, {float(radius)}, {json.dumps(label[:24])}, {json.dumps(color)}, {json.dumps(halo)}, {max(180, int(duration_ms))}]);
            await page.waitForTimeout({wait_ms});
            return true;
            """
        )
        return True

    def type_unicode_direct(self, text: str) -> None:
        self.invalidate_ocr_cache()
        self._run_js(
            f"""
            const val = {json.dumps(text)};
            // Atomic injection for Monaco / CodeMirror / ACE code editors so YAML/JSON/SQL indentation never garbles!
            const handledByEditor = await page.evaluate((v) => {{
              const ae = document.activeElement;
              if (ae) {{
                const cmEl = ae.closest && ae.closest('.CodeMirror');
                if (cmEl && cmEl.CodeMirror && typeof cmEl.CodeMirror.setValue === 'function') {{
                  cmEl.CodeMirror.setValue(v);
                  return true;
                }}
                if (window.monaco && window.monaco.editor && ae.closest && ae.closest('.monaco-editor')) {{
                  const eds = window.monaco.editor.getEditors ? window.monaco.editor.getEditors() : [];
                  if (eds.length === 1 && typeof eds[0].setValue === 'function') {{
                    eds[0].setValue(v);
                    return true;
                  }}
                }}
              }}
              return false;
            }}, val).catch(() => false);
            if (!handledByEditor) {{
              await page.keyboard.insertText(val);
            }}
            await page.waitForTimeout(60);
            return true;
            """
        )

    def paste_unicode_text(self, text: str, settle_ms: int = 95) -> None:
        self.invalidate_ocr_cache()
        self.type_unicode_direct(text)
        time.sleep(max(0.04, settle_ms / 1000.0))

    def send_hotkey(self, keys: Sequence[str]) -> None:
        self.invalidate_ocr_cache()
        mapped: List[str] = []
        for k in keys:
            low = k.strip().lower()
            if low in ("cmd", "command", "meta"):
                mapped.append("Meta")
            elif low in ("ctrl", "control"):
                mapped.append("Control")
            elif low == "shift":
                mapped.append("Shift")
            elif low in ("alt", "option", "opt"):
                mapped.append("Alt")
            elif low in ("enter", "return"):
                mapped.append("Enter")
            elif low == "backspace":
                mapped.append("Backspace")
            elif low in ("esc", "escape"):
                mapped.append("Escape")
            elif low == "tab":
                mapped.append("Tab")
            else:
                mapped.append(low if len(low) == 1 else k)
        combo = "+".join(mapped)
        self._run_js(f"await page.keyboard.press({json.dumps(combo)}); await page.waitForTimeout(40); return true;")
