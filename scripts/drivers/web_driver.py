#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Universal Cross-Platform Playwright / CDP Web Driver (`--platform web`).

Removes any host lock-in to `tabbit-cli` when sharing `omni-ui-pilot` with colleagues or running in CI:
  - Connects to an existing Chrome/Edge/Lightpanda CDP endpoint when `OMNI_CDP_URL` is set, OR
  - Launches local Chromium / Chrome / MS Edge via `playwright.sync_api` with 8GB low-memory flags
    and `ignore_https_errors=True` (for intranet self-signed HTTPS environments).
  - Auto-closes owned browser contexts/instances in `close()` and `atexit` (0 zombie processes).
  - Includes `CANVAS_SCENE_GRAPH_READONLY_JS` so AntV X6/G6, LogicFlow, `bpmn-js`, Konva, Fabric.js,
    and SVG diagram nodes/ports are zero-shot discoverable in `dump_ui_tree()`.
"""

from __future__ import annotations

import atexit
import glob
import io
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple
from urllib.parse import urlsplit

from PIL import Image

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

LOW_MEM_CHROMIUM_ARGS: Tuple[str, ...] = (
    "--no-first-run",
    "--js-flags=--max-old-space-size=512",
    "--disable-gpu",
    "--disable-software-rasterizer",
    "--renderer-process-limit=2",
    "--disable-dev-shm-usage",
    "--disk-cache-size=1",
    "--media-cache-size=1",
    "--mute-audio",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--disable-background-timer-throttling",
)

_SYSTEM_BROWSER_PATHS: Tuple[str, ...] = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/usr/bin/microsoft-edge",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
)

_ACTIVE_WEB_DRIVERS: Set["PlaywrightWebDriver"] = set()


def _cleanup_all_web_drivers() -> None:
    for drv in list(_ACTIVE_WEB_DRIVERS):
        try:
            drv.close()
        except Exception:
            pass


atexit.register(_cleanup_all_web_drivers)


def _discover_fallback_chromium_executable() -> str:
    """Locate any already-installed Playwright Chromium or system Chrome/Edge binary on disk (0 extra download)."""
    cands: List[str] = []
    env_bin = (os.environ.get("OMNI_WEB_CHROMIUM_BIN") or "").strip()
    if env_bin:
        cands.append(env_bin)
    home = Path.home()
    for pat in (
        str(home / "Library/Caches/ms-playwright/chromium-*/chrome-mac*/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing"),
        str(home / "Library/Caches/ms-playwright/chromium-*/chrome-mac*/Chromium.app/Contents/MacOS/Chromium"),
        str(home / ".cache/ms-playwright/chromium-*/chrome-linux*/chrome"),
    ):
        cands.extend(sorted(glob.glob(pat), reverse=True))
    cands.extend(_SYSTEM_BROWSER_PATHS)
    for exe_p in cands:
        if exe_p and os.path.isfile(exe_p):
            return exe_p
    return ""


class PlaywrightWebDriver:
    platform_name = "web"

    def __init__(
        self,
        cdp_url: Optional[str] = None,
        headless: Optional[bool] = None,
        browser_channel: Optional[str] = None,
        privacy_guard: bool = True,
        max_long_edge: int = 1280,
        auto_cleanup_atexit: bool = True,
    ) -> None:
        self.cdp_url = (cdp_url or os.environ.get("OMNI_CDP_URL") or "").strip() or None
        self.browser_channel = (browser_channel or os.environ.get("OMNI_WEB_BROWSER") or "").strip().lower() or None
        if headless is None:
            env_hl = (os.environ.get("OMNI_WEB_HEADLESS") or "").strip().lower()
            if env_hl in ("0", "false", "no"):
                self.headless = False
            elif env_hl in ("1", "true", "yes"):
                self.headless = True
            else:
                # Default headless unless X11/Wayland/macOS/Windows interactive display is explicitly requested
                self.headless = os.environ.get("CI") == "true" or True
        else:
            self.headless = bool(headless)
        self.privacy_guard = privacy_guard
        self.max_long_edge = max_long_edge
        self.auto_cleanup_atexit = auto_cleanup_atexit

        self._pw_cm: Any = None
        self._pw: Any = None
        self._browser: Any = None
        self._owns_browser = False
        self._context: Any = None
        self._page: Any = None
        self._last_ptr: Tuple[float, float] = (0.0, 0.0)
        self.last_page_meta: Dict[str, str] = {"url": "", "title": ""}
        self.network_anomalies: List[Dict[str, Any]] = []
        self.last_downloads: List[Dict[str, Any]] = []
        self._hydrated_origins: Set[str] = set()

    def _ensure_page(self) -> Any:
        if self._page is not None:
            return self._page
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise RuntimeError(
                "ENV_PLAYWRIGHT_MISSING: Python 'playwright' package not installed. "
                "Install via: pip install playwright && playwright install chromium (or set OMNI_CDP_URL)."
            ) from exc

        self._pw_cm = sync_playwright()
        self._pw = self._pw_cm.start()
        if self.auto_cleanup_atexit:
            _ACTIVE_WEB_DRIVERS.add(self)

        if self.cdp_url:
            self._browser = self._pw.chromium.connect_over_cdp(self.cdp_url)
            self._owns_browser = False
            self._context = self._browser.new_context(
                viewport={"width": 1920, "height": 1080},
                ignore_https_errors=True,
            )
            self._page = self._context.new_page()
            return self._page

        # Respect preferred browser channel (`OMNI_WEB_BROWSER=chrome|msedge|chromium`) before auto-fallback
        channel_order: List[Optional[str]] = []
        if self.browser_channel in ("chrome", "google-chrome"):
            channel_order.extend(["chrome", None, "msedge"])
        elif self.browser_channel in ("edge", "msedge"):
            channel_order.extend(["msedge", None, "chrome"])
        else:
            channel_order.extend([None, "chrome", "msedge"])
        launch_err: Optional[Exception] = None
        for channel in channel_order:
            try:
                kwargs: Dict[str, Any] = {
                    "headless": self.headless,
                    "args": list(LOW_MEM_CHROMIUM_ARGS),
                }
                if channel:
                    kwargs["channel"] = channel
                self._browser = self._pw.chromium.launch(**kwargs)
                self._owns_browser = True
                break
            except Exception as exc:
                launch_err = exc
        if self._browser is None:
            exe_p = _discover_fallback_chromium_executable()
            if exe_p:
                try:
                    self._browser = self._pw.chromium.launch(
                        executable_path=exe_p,
                        headless=self.headless,
                        args=list(LOW_MEM_CHROMIUM_ARGS),
                    )
                    self._owns_browser = True
                except Exception as exc:
                    launch_err = exc
        if self._browser is None:
            self.close()
            raise RuntimeError(
                f"ENV_BROWSER_LAUNCH_FAILED: {launch_err} (Tip: run 'playwright install chromium' or set OMNI_CDP_URL)"
            )

        self._context = self._browser.new_context(
            viewport={"width": 1440, "height": 900},
            ignore_https_errors=True,
            accept_downloads=True,
        )
        self._page = self._context.new_page()
        return self._page

    def close(self) -> None:
        _ACTIVE_WEB_DRIVERS.discard(self)
        for obj, method in (
            (self._context, "close"),
            (self._browser if self._owns_browser else None, "close"),
            (self._pw_cm, "__exit__"),
        ):
            if obj is not None:
                try:
                    if method == "__exit__":
                        obj.__exit__(None, None, None)
                    else:
                        getattr(obj, method)()
                except Exception:
                    pass
        self._page = None
        self._context = None
        self._browser = None
        self._pw = None
        self._pw_cm = None

    def doctor(self) -> Dict[str, Any]:
        has_pw = False
        has_bundled = False
        try:
            from playwright.sync_api import sync_playwright
            has_pw = True
            with sync_playwright() as p:
                exe = p.chromium.executable_path
                has_bundled = bool(exe and os.path.isfile(exe))
        except Exception:
            pass
        sys_exe = _discover_fallback_chromium_executable()
        ready = bool(has_pw and (self.cdp_url or has_bundled or sys_exe))
        return {
            "platform": "web",
            "ready": ready,
            "playwright_python_installed": bool(has_pw),
            "bundled_chromium_installed": bool(has_bundled),
            "system_browser_path": sys_exe,
            "cdp_url": self.cdp_url,
            "headless_default": self.headless,
            "low_mem_args_count": len(LOW_MEM_CHROMIUM_ARGS),
            "install_hint": "" if ready else "pip install playwright && playwright install chromium",
        }

    def wait_for_human_idle(self, min_idle_sec: float = 0.0, timeout_sec: float = 1.0) -> bool:
        return True

    def check_human_takeover(self, max_drift_px: float = 24.0) -> Tuple[bool, str]:
        return False, ""

    def list_windows(self) -> List[WindowMeta]:
        page = self._ensure_page()
        vp = page.viewport_size or {"width": 1920, "height": 1080}
        return [
            WindowMeta(
                window_id="playwright-web-0",
                pid=os.getpid(),
                app_name="PlaywrightWeb",
                title=page.title() or page.url or "web",
                bounds=(0.0, 0.0, float(vp["width"]), float(vp["height"])),
                is_frontmost=True,
                is_sensitive=False,
            )
        ]

    def read_pointer_and_active_window(self) -> PointerAndWindowState:
        wins = self.list_windows()
        title = wins[0].title if wins else ""
        return PointerAndWindowState(self._last_ptr[0], self._last_ptr[1], os.getpid(), "PlaywrightWeb", title, False)

    def capture_frame(self, app_name: Optional[str] = None, max_long_edge: Optional[int] = None) -> FramePacket:
        from protocol import DOM_PASSWORD_RECTS_JS, create_privacy_blackout_frame, redact_password_boxes_on_pil

        page = self._ensure_page()
        vp = page.viewport_size or {"width": 1920, "height": 1080}
        lw, lh = float(vp["width"]), float(vp["height"])

        pw_boxes: List[Tuple[float, float, float, float]] = []
        pw_found = False
        pw_probe_failed = False
        try:
            probe = page.evaluate(DOM_PASSWORD_RECTS_JS) or {}
            pw_found = bool(probe.get("found"))
            pw_boxes = [tuple(r) for r in (probe.get("rects") or []) if isinstance(r, (list, tuple)) and len(r) == 4]
        except Exception:
            pw_probe_failed = True

        # Fail-closed: if password probe itself fails OR password input detected without usable geometry, refuse unmasked pixels
        if pw_probe_failed or (pw_found and not pw_boxes):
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
                mask_reason=(
                    "web_password_probe_failed_fail_closed"
                    if pw_probe_failed
                    else "web_password_field_bounds_unavailable_fail_closed"
                ),
            )

        raw_png = page.screenshot(type="png")
        redacted_cnt = 0
        with Image.open(io.BytesIO(raw_png)) as pil_img:
            rgb_img = pil_img.convert("RGB")
            if pw_boxes and not pw_probe_failed:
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

    def dump_ui_tree(self, app_name: Optional[str] = None, max_nodes: int = 260) -> List[UINode]:
        from visual_grounding import CANVAS_SCENE_GRAPH_READONLY_JS

        page = self._ensure_page()
        js_fn = f"""
        (maxN) => {{
          const out = [];
          const seen = new Set();
          const sel = '.toast, .ant-message-notice-content, .ant-notification-notice, .ant-empty-description, .ant-table-tbody td, td, [role="alert"], [role="status"], [draggable="true"], button, a, input, textarea, select, [role="button"], [role="tab"], [role="menuitem"], [role="option"], .ant-menu-item, .ant-select-item-option, .ant-btn, h1, h2, h3, h4, label, span, p, div';
          const findFieldLabel = (el) => {{
            if (el.labels && el.labels.length > 0) {{
              const lt = (el.labels[0].innerText || '').replace(/\\s+/g, ' ').trim();
              if (lt) return lt;
            }}
            const box = el.closest('.field, .form-item, .el-form-item, .ant-form-item, .ant-row');
            if (box) {{
              const lb = box.querySelector('label, .el-form-item__label, .ant-form-item-label');
              if (lb) {{
                const lt2 = (lb.innerText || '').replace(/\\s+/g, ' ').trim();
                if (lt2) return lt2;
              }}
            }}
            return '';
          }};
          const collectDeep = (root, ox, oy, depth) => {{
            const acc = [];
            if (!root || depth > 4) return acc;
            for (const el of root.querySelectorAll(sel)) acc.push([el, ox, oy]);
            for (const h of root.querySelectorAll('*')) {{
              if (h.shadowRoot) {{
                for (const sub of collectDeep(h.shadowRoot, ox, oy, depth + 1)) acc.push(sub);
              }}
              if (h.tagName && h.tagName.toLowerCase() === 'iframe') {{
                try {{
                  const fr = h.getBoundingClientRect();
                  if (fr.width >= 20 && fr.height >= 20 && h.contentDocument) {{
                    for (const sub of collectDeep(h.contentDocument, ox + fr.left, oy + fr.top, depth + 1)) acc.push(sub);
                  }}
                }} catch (e) {{}}
              }}
            }}
            return acc;
          }};
          for (const [el, offX, offY] of collectDeep(document, 0, 0, 0)) {{
            if (out.length >= maxN) break;
            if (seen.has(el)) continue;
            seen.add(el);
            const r = el.getBoundingClientRect();
            const vx = r.left + offX;
            const vy = r.top + offY;
            if (r.width < 4 || r.height < 4 || vy < 0 || vx < 0 || (vx + r.width) > window.innerWidth || (vy + r.height) > window.innerHeight) continue;
            const winV = (el.ownerDocument && el.ownerDocument.defaultView) ? el.ownerDocument.defaultView : window;
            const st = winV.getComputedStyle(el);
            const isNotice = el.classList.contains('toast') || el.classList.contains('ant-message-notice-content') || el.classList.contains('ant-notification-notice') || el.getAttribute('role') === 'alert' || el.getAttribute('role') === 'status';
            if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity) === 0 || (!isNotice && st.pointerEvents === 'none')) continue;
            const docRoot = el.getRootNode ? el.getRootNode() : (el.ownerDocument || document);
            if (!isNotice && offX === 0 && offY === 0 && docRoot === document && !el.contains(document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2))) continue;
            const tag = el.tagName.toLowerCase();
            let role = el.getAttribute('role') || '';
            if (!role && (tag === 'div' || tag === 'p') && !isNotice && el.children.length > 0) continue;
            if (!role) {{
              if (tag === 'button' || el.classList.contains('ant-btn')) role = 'button';
              else if (tag === 'input') {{
                const tp = (el.type || '').toLowerCase();
                role = tp === 'password' ? 'password' : (tp === 'checkbox' ? 'checkbox' : (tp === 'radio' ? 'radio' : (tp === 'search' ? 'searchfield' : 'textfield')));
              }}
              else if (tag === 'textarea') role = 'textfield';
              else if (tag === 'select') role = 'combobox';
              else if (tag === 'a') role = 'link';
              else role = 'text';
            }}
            const selectText = (tag === 'select' && el.options && el.selectedIndex >= 0) ? (el.options[el.selectedIndex].text || '') : '';
            const label = ((tag === 'input' || tag === 'textarea' || tag === 'select')
              ? (el.getAttribute('aria-label') || findFieldLabel(el) || selectText || el.placeholder || el.name || el.id || '')
              : (el.getAttribute('aria-label') || el.innerText || el.getAttribute('title') || '')
            ).replace(/\\s+/g, ' ').trim();
            if (!label && role !== 'textfield' && role !== 'searchfield' && role !== 'password' && role !== 'combobox') continue;
            if (label.length > 120) continue;
            out.push({{
              role,
              name: label,
              bounds: [Math.round(vx * 10) / 10, Math.round(vy * 10) / 10, Math.round(r.width * 10) / 10, Math.round(r.height * 10) / 10],
              enabled: !el.disabled,
              focused: document.activeElement === el
            }});
          }}
          {CANVAS_SCENE_GRAPH_READONLY_JS}
          return out;
        }}
        """
        items = page.evaluate(js_fn, int(max_nodes))
        nodes: List[UINode] = []
        for idx, it in enumerate(items or []):
            b = it.get("bounds") or [0, 0, 0, 0]
            raw_r = str(it.get("role") or "")
            nodes.append(
                UINode(
                    node_id=f"web-{idx}",
                    role=normalize_role(raw_r),
                    name=str(it.get("name") or ""),
                    bounds=(float(b[0]), float(b[1]), float(b[2]), float(b[3])),
                    enabled=bool(it.get("enabled", True)),
                    focused=bool(it.get("focused", False)),
                    raw_role=raw_r,
                )
            )
        return nodes

    def dump_ocr_boxes(self, app_name: Optional[str] = None) -> List[OCRBox]:
        from ocr_engine import extract_ocr_boxes_from_frame, normalize_ocr_token

        nodes = self.dump_ui_tree(app_name=app_name, max_nodes=600)
        dom_boxes = [OCRBox(text=n.name, logical_bounds=n.bounds, confidence=1.0) for n in nodes if n.name]
        try:
            fp = self.capture_frame(app_name=app_name)
            for vb in extract_ocr_boxes_from_frame(fp):
                tok = normalize_ocr_token(vb.text)
                if tok and tok not in {normalize_ocr_token(b.text) for b in dom_boxes}:
                    dom_boxes.append(vb)
        except Exception:
            pass
        return dom_boxes

    def _install_and_harvest_net_anomalies(self) -> None:
        if self._page is None:
            return
        try:
            items = self._page.evaluate(
                """() => {
                  if (!window.__omni_net_sensor__) {
                    const buf = [];
                    const pushEv = (ev) => { if (buf.length >= 24) buf.shift(); buf.push(ev); };
                    const scrub = (u) => String(u || '').replace(/([?&](?:token|key|secret|password|auth|jwt)=)[^&#]+/gi, '$1***').slice(0, 180);
                    window.__omni_net_sensor__ = { buf };
                    const origFetch = window.fetch;
                    if (typeof origFetch === 'function') {
                      window.fetch = async function(...args) {
                        const u = scrub(typeof args[0] === 'string' ? args[0] : (args[0] && args[0].url));
                        const m = String((args[1] && args[1].method) || 'GET').toUpperCase();
                        const r = await origFetch.apply(this, args);
                        if (r && r.status >= 400) {
                          let p = '';
                          try { p = (await r.clone().text()).slice(0, 160); } catch (e) {}
                          pushEv({ kind: 'fetch', method: m, status: r.status, url: u, preview: scrub(p) });
                        }
                        return r;
                      };
                    }
                    const origOpen = XMLHttpRequest.prototype.open;
                    const origSend = XMLHttpRequest.prototype.send;
                    XMLHttpRequest.prototype.open = function(method, url, ...rest) {
                      this.__omni_m = String(method || 'GET').toUpperCase();
                      this.__omni_u = scrub(url);
                      return origOpen.call(this, method, url, ...rest);
                    };
                    XMLHttpRequest.prototype.send = function(...args) {
                      this.addEventListener('loadend', () => {
                        if (this.status >= 400) {
                          let p = '';
                          try { p = String(this.responseText || '').slice(0, 160); } catch (e) {}
                          pushEv({ kind: 'xhr', method: this.__omni_m || 'GET', status: this.status, url: this.__omni_u || '', preview: scrub(p) });
                        }
                      });
                      return origSend.apply(this, args);
                    };
                    window.addEventListener('error', (e) => {
                      pushEv({ kind: 'console_error', method: 'ERR', status: 0, url: scrub(location.href), preview: scrub(e && e.message) });
                    });
                  }
                  const out = window.__omni_net_sensor__.buf.splice(0);
                  return out;
                }"""
            )
            for it in (items or []):
                if isinstance(it, dict) and len(self.network_anomalies) < 48:
                    self.network_anomalies.append(it)
        except Exception:
            pass

    def capture_tree_and_frame(
        self,
        app_name: Optional[str] = None,
        max_nodes: int = 60,
        max_long_edge: int = 1440,
    ) -> Tuple[List[UINode], FramePacket]:
        page = self._ensure_page()
        self._install_and_harvest_net_anomalies()
        try:
            self.last_page_meta = {"url": str(page.url or ""), "title": str(page.title() or "")}
        except Exception:
            pass
        nodes = self.dump_ui_tree(app_name=app_name, max_nodes=max_nodes)
        frame = self.capture_frame(app_name=app_name, max_long_edge=max_long_edge)
        return nodes, frame

    def focus_app(self, app_name: str) -> bool:
        self._ensure_page()
        return True

    def open_url(self, url: str, app_name: Optional[str] = None) -> str:
        _ = app_name
        page = self._ensure_page()
        # Hydrate Pre-Lock Auth Session Vault (cookies + localStorage + sessionStorage) before navigating!
        try:
            from night_shift import load_auth_vault_for_url
            vault = load_auth_vault_for_url(url)
            if vault and self._context is not None:
                origin = str(vault.get("origin") or "")
                if origin and origin not in self._hydrated_origins:
                    cookies = list(vault.get("cookies") or [])
                    if cookies:
                        try:
                            self._context.add_cookies(cookies)
                        except Exception:
                            pass
                    ls_items = dict(vault.get("local_storage") or {})
                    ss_items = dict(vault.get("session_storage") or {})
                    if ls_items or ss_items:
                        self._context.add_init_script(
                            f"""(() => {{
                              try {{
                                if (window.location.origin === {json.dumps(origin)}) {{
                                  const ls = {json.dumps(ls_items)};
                                  for (const [k, v] of Object.entries(ls)) window.localStorage.setItem(k, String(v));
                                  const ss = {json.dumps(ss_items)};
                                  for (const [k, v] of Object.entries(ss)) window.sessionStorage.setItem(k, String(v));
                                }}
                              }} catch (e) {{}}
                            }})();"""
                        )
                    self._hydrated_origins.add(origin)
        except Exception:
            pass
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
        self._install_and_harvest_net_anomalies()
        t0 = time.monotonic()
        while (time.monotonic() - t0) < 1.5:
            try:
                ready = page.evaluate(
                    """() => {
                      if (document.readyState === 'loading') return false;
                      const els = document.querySelectorAll('input, button, a, textarea, iframe, [role="button"], h1, h2');
                      return els.length >= 2;
                    }"""
                )
                if ready:
                    page.wait_for_timeout(100)
                    break
            except Exception:
                pass
            page.wait_for_timeout(80)
        try:
            self.last_page_meta = {"url": str(page.url or url), "title": str(page.title() or "")}
        except Exception:
            self.last_page_meta = {"url": url, "title": ""}
        self._install_and_harvest_net_anomalies()
        return "PlaywrightWeb"

    def locate_ocr_text(self, query_text: str, index: int = 0, app_name: Optional[str] = None) -> Optional[Tuple[float, float]]:
        _ = app_name
        page = self._ensure_page()
        q = "".join(query_text.split()).lower()
        if not q:
            return None
        pt = page.evaluate(
            """([q, idx]) => {
              function scan(root, ox, oy, depth) {
                const hits = [];
                if (!root || depth > 3) return hits;
                const sel = 'button, a, .ant-btn, [role="button"], [role="tab"], [role="menuitem"], [role="option"], span, label, td, div';
                for (const el of Array.from(root.querySelectorAll('*'))) {
                  if (el.shadowRoot) {
                    for (const h of scan(el.shadowRoot, ox, oy, depth + 1)) hits.push(h);
                  }
                  const tn = (el.tagName || '').toLowerCase();
                  if (tn === 'iframe' || tn === 'frame') {
                    try {
                      const fr = el.getBoundingClientRect();
                      if (fr.width >= 16 && fr.height >= 16 && el.contentDocument) {
                        for (const h of scan(el.contentDocument, ox + fr.left, oy + fr.top, depth + 1)) hits.push(h);
                      }
                    } catch (e) {}
                    continue;
                  }
                  if (!el.matches || !el.matches(sel)) continue;
                  const r = el.getBoundingClientRect();
                  if (r.width < 4 || r.height < 4) continue;
                  const vw = (el.ownerDocument && el.ownerDocument.defaultView) ? el.ownerDocument.defaultView : window;
                  const st = vw.getComputedStyle(el);
                  if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity) === 0) continue;
                  const t = (el.innerText || el.getAttribute('aria-label') || '').replace(/\\s+/g, '').toLowerCase();
                  if (!t || t.length > 60) continue;
                  if (t === q || t.includes(q)) hits.push({ el, ox, oy, exact: t === q });
                }
                hits.sort((a, b) => Number(b.exact) - Number(a.exact));
                return hits;
              }
              const pool = scan(document, 0, 0, 0);
              if (!pool.length) return null;
              const rec = (idx >= 0 && idx < pool.length) ? pool[idx] : pool[0];
              let cr = rec.el.getBoundingClientRect();
              const gx = cr.left + rec.ox;
              const gy = cr.top + rec.oy;
              if (gy < 0 || (gy + cr.height) > window.innerHeight || gx < 0 || (gx + cr.width) > window.innerWidth) {
                rec.el.scrollIntoView({ block: 'center', inline: 'center' });
                cr = rec.el.getBoundingClientRect();
              }
              return [Math.round((cr.left + rec.ox + cr.width / 2) * 100) / 100, Math.round((cr.top + rec.oy + cr.height / 2) * 100) / 100];
            }""",
            [q, int(index)],
        )
        return (float(pt[0]), float(pt[1])) if pt else None

    def download_via_click(self, lx: float, ly: float, save_dir: Optional[Path] = None) -> Dict[str, Any]:
        page = self._ensure_page()
        out_root = Path(save_dir).expanduser().resolve() if save_dir else (Path.home() / ".cache" / "omni-ui-pilot" / "downloads")
        out_root.mkdir(parents=True, exist_ok=True)
        with page.expect_download(timeout=12000) as dl_info:
            page.mouse.click(float(lx), float(ly))
        dl = dl_info.value
        fname = (dl.suggested_filename or f"download_{int(time.time())}").replace("/", "_").replace("\\", "_")
        dest = out_root / fname
        dl.save_as(str(dest))
        info = {"ok": True, "filename": fname, "path": str(dest), "size_bytes": dest.stat().st_size if dest.is_file() else 0}
        self.last_downloads.append(info)
        return info

    def execute_dom_login_fast_path(
        self,
        tenant: str = "",
        username: str = "",
        password: str = "",
        submit: bool = True,
    ) -> Dict[str, Any]:
        """Headless Playwright DOM Login Fast-Path (strict CAPTCHA compliance stop, 0 secret echo)."""
        page = self._ensure_page()
        pre_url = page.url
        switched = page.evaluate(
            """() => {
              const hasSms = Array.from(document.querySelectorAll('input, button, label, span')).some(el => {
                const r = el.getBoundingClientRect();
                return r.width > 12 && r.height > 10 && /(短信验证码|获取验证码|动态码)/.test(el.innerText || el.placeholder || '');
              });
              if (!hasSms) return false;
              for (const el of Array.from(document.querySelectorAll('[role="tab"], .ant-tabs-tab, .el-tabs__item, span, div'))) {
                const r = el.getBoundingClientRect();
                if (r.width > 20 && r.height > 14 && (el.innerText || '').trim() === '密码认证') { el.click(); return true; }
              }
              return false;
            }"""
        )
        if switched:
            page.wait_for_timeout(200)
        slots = page.evaluate(
            """() => {
              for (const old of Array.from(document.querySelectorAll('[data-omni-login-idx]'))) old.removeAttribute('data-omni-login-idx');
              const inputs = Array.from(document.querySelectorAll('input:not([type="hidden"]):not([type="checkbox"]):not([type="radio"])'));
              const out = [];
              for (let i = 0; i < inputs.length; i++) {
                const el = inputs[i];
                if (el.disabled || el.closest('.ant-tabs-tabpane-hidden, [aria-hidden="true"]')) continue;
                const r = el.getBoundingClientRect();
                if (r.width < 30 || r.height < 16 || r.right <= 0 || r.left >= window.innerWidth) continue;
                const st = window.getComputedStyle(el);
                if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity) === 0) continue;
                el.setAttribute('data-omni-login-idx', String(i));
                const box = el.closest('.el-form-item, .ant-form-item, .form-item, label') || el.parentElement;
                const lbl = box ? ((box.querySelector('label, .ant-form-item-label, .el-form-item__label') || {}).innerText || '') : '';
                const hasCapImg = !!(box && box.querySelector('img, canvas, svg[class*="captcha"], .captcha-img'));
                const hint = `${el.placeholder || ''} ${el.getAttribute('aria-label') || ''} ${el.name || ''} ${el.id || ''} ${lbl} ${hasCapImg ? 'captcha_img' : ''}`.toLowerCase();
                out.push({ idx: i, type: (el.type || 'text').toLowerCase(), id: (el.id || '').toLowerCase(), hint, readOnly: !!el.readOnly });
              }
              return out;
            }"""
        )
        pick = lambda pred: next((s for s in (slots or []) if pred(s)), None)
        cap_slot = pick(lambda s: bool(re.search(r"(验证码|校验码|动态码|captcha|verify\s*code|sms\s*code|captcha_img|\byzm\b)", s["hint"])) or s["id"] in ("code", "captcha"))
        ten_slot = pick(lambda s: bool(re.search(r"(租户|tenant|机构|组织)", s["hint"])) and s["type"] != "password")
        pwd_slot = pick(lambda s: s["type"] == "password" or bool(re.search(r"(密码|password|passwd)", s["hint"])))
        usr_slot = pick(lambda s: s not in (ten_slot, pwd_slot, cap_slot) and (bool(re.search(r"(用户|账号|账户|登录名|手机|user|account|login)", s["hint"])) or s["type"] == "text"))
        filled: List[str] = []
        for slot, val, tag in ((ten_slot, tenant, "tenant"), (usr_slot, username, "username"), (pwd_slot, password, "password")):
            if not slot or not val:
                continue
            if slot.get("readOnly"):
                filled.append(tag)
                continue
            loc = page.locator(f'input[data-omni-login-idx="{slot["idx"]}"]').first
            loc.fill(val, timeout=2000)
            filled.append(tag)
        # Strict anti-CAPTCHA compliance gate: NEVER solve or bypass CAPTCHA!
        if cap_slot is not None:
            return {
                "ok": False,
                "switched_auth_tab": bool(switched),
                "filled_fields": filled,
                "captcha_blocked": True,
                "submitted": False,
                "navigated_away": False,
                "url": page.url,
                "title": page.title(),
                "error_toast": "",
            }
        submitted = False
        if submit and "username" in filled and "password" in filled:
            btn_loc = page.locator('button:has-text("登"), [type="submit"], .ant-btn-primary').first
            if btn_loc.count() > 0:
                btn_loc.click(timeout=2500)
                submitted = True
            else:
                page.keyboard.press("Enter")
                submitted = True
        err_toast = ""
        nav_away = False
        if submitted:
            for _ in range(18):
                page.wait_for_timeout(160)
                cur_u = page.url
                if cur_u != pre_url and not re.search(r"/login\b", cur_u, re.I):
                    nav_away = True
                    break
                toast = page.evaluate(
                    """() => {
                      for (const el of Array.from(document.querySelectorAll('.ant-message-notice-content, .el-message, [role="alert"], .toast'))) {
                        const t = (el.innerText || '').replace(/\\s+/g, ' ').trim();
                        if (t && /(错误|失败|不正确|锁定|无效|invalid|incorrect|failed)/i.test(t)) return t.slice(0, 120);
                      }
                      return '';
                    }"""
                )
                if toast:
                    err_toast = str(toast)
                    break
        self.last_page_meta = {"url": page.url, "title": page.title()}
        self._install_and_harvest_net_anomalies()
        return {
            "ok": bool(submitted and (nav_away or not err_toast)),
            "switched_auth_tab": bool(switched),
            "filled_fields": filled,
            "captcha_blocked": False,
            "submitted": submitted,
            "navigated_away": nav_away,
            "url": page.url,
            "title": page.title(),
            "error_toast": err_toast,
        }

    def inject_hover(self, logical_x: float, logical_y: float) -> None:
        page = self._ensure_page()
        self._last_ptr = (logical_x, logical_y)
        page.mouse.move(float(logical_x), float(logical_y))

    def inject_click(
        self,
        logical_x: float,
        logical_y: float,
        button: str = "left",
        click_count: int = 1,
        clicks: Optional[int] = None,
    ) -> None:
        page = self._ensure_page()
        self._last_ptr = (logical_x, logical_y)
        cnt = int(clicks if clicks is not None else click_count)
        btn = "right" if button == "right" else ("middle" if button == "middle" else "left")
        page.mouse.click(float(logical_x), float(logical_y), button=btn, click_count=max(1, cnt))

    def inject_scroll(self, logical_x: float, logical_y: float, delta_x: float = 0.0, delta_y: float = 0.0) -> None:
        page = self._ensure_page()
        page.mouse.move(float(logical_x), float(logical_y))
        page.mouse.wheel(float(delta_x), float(delta_y))
        time.sleep(0.09)

    def inject_drag(
        self,
        from_x: float,
        from_y: float,
        to_x: float,
        to_y: float,
        duration_ms: int = 240,
        closed_loop: bool = False,
    ) -> None:
        _ = closed_loop
        page = self._ensure_page()
        steps = max(6, int(duration_ms // 25))
        page.mouse.move(float(from_x), float(from_y))
        # Native drop can move the source, leaving a different card under the original point.
        # Retain the original element and never replay an observed native drag.
        drag = page.evaluate_handle(
            """([x, y]) => {
              const src = document.elementFromPoint(x, y)?.closest('[draggable="true"]');
              const state = {src, started: false};
              state.mark = () => { state.started = true; };
              src?.addEventListener('dragstart', state.mark, true);
              return state;
            }""", [float(from_x), float(from_y)],
        )
        try:
            page.mouse.down()
            try:
                page.mouse.move(float(to_x), float(to_y), steps=steps)
            finally:
                page.mouse.up()
            drag.evaluate(
                """({src, started}, [fx, fy, tx, ty]) => {
                  if (started || !src?.contains(document.elementFromPoint(fx, fy))) return false;
                  const dst = document.elementFromPoint(tx, ty);
                  if (!dst || src.contains(dst)) return false;
                  const dt = new DataTransfer();
                  src.dispatchEvent(new DragEvent('dragstart', { bubbles: true, cancelable: true, dataTransfer: dt }));
                  dst.dispatchEvent(new DragEvent('dragover', { bubbles: true, cancelable: true, dataTransfer: dt }));
                  dst.dispatchEvent(new DragEvent('drop', { bubbles: true, cancelable: true, dataTransfer: dt }));
                  src.dispatchEvent(new DragEvent('dragend', { bubbles: true, cancelable: true, dataTransfer: dt }));
                  return true;
                }""",
                [float(from_x), float(from_y), float(to_x), float(to_y)],
            )
        finally:
            try:
                drag.evaluate("({src, mark}) => src?.removeEventListener('dragstart', mark, true)")
            finally:
                drag.dispose()
        self._last_ptr = (to_x, to_y)

    def _try_select_active_option(self, text: str) -> bool:
        page = self._ensure_page()
        try:
            return bool(
                page.evaluate(
                    """(val) => {
                      const el = document.activeElement;
                      if (!el || el.tagName.toLowerCase() !== 'select') return false;
                      const want = String(val || '').trim();
                      for (const opt of el.options) {
                        const t = (opt.text || '').trim();
                        if (opt.value === want || t === want || (want && t.includes(want))) {
                          el.value = opt.value;
                          el.dispatchEvent(new Event('input', { bubbles: true }));
                          el.dispatchEvent(new Event('change', { bubbles: true }));
                          return true;
                        }
                      }
                      return false;
                    }""",
                    text,
                )
            )
        except Exception:
            return False

    def _try_atomic_code_editor_set_value(self, text: str) -> bool:
        page = self._ensure_page()
        try:
            return bool(
                page.evaluate(
                    """(v) => {
                      const ae = document.activeElement;
                      if (!ae) return false;
                      const cmEl = ae.closest && ae.closest('.CodeMirror');
                      if (cmEl && cmEl.CodeMirror && typeof cmEl.CodeMirror.setValue === 'function') {
                        cmEl.CodeMirror.setValue(v);
                        return true;
                      }
                      if (window.monaco && window.monaco.editor && ae.closest && ae.closest('.monaco-editor')) {
                        const eds = window.monaco.editor.getEditors ? window.monaco.editor.getEditors() : [];
                        if (eds.length === 1 && typeof eds[0].setValue === 'function') {
                          eds[0].setValue(v);
                          return true;
                        }
                      }
                      return false;
                    }""",
                    text,
                )
            )
        except Exception:
            return False

    def type_unicode_direct(self, text: str) -> None:
        if self._try_select_active_option(text):
            return
        if self._try_atomic_code_editor_set_value(text):
            return
        page = self._ensure_page()
        page.keyboard.type(text)

    def paste_unicode_text(self, text: str, settle_ms: int = 95) -> None:
        _ = settle_ms
        if self._try_select_active_option(text):
            return
        if self._try_atomic_code_editor_set_value(text):
            return
        page = self._ensure_page()
        page.keyboard.insert_text(text)

    def invalidate_ocr_cache(self) -> None:
        pass

    def reset_takeover_baseline(self) -> None:
        pass

    def send_hotkey(self, keys: List[str]) -> None:
        page = self._ensure_page()
        norm_map = {
            "cmd": "Meta",
            "command": "Meta",
            "ctrl": "Control",
            "control": "Control",
            "alt": "Alt",
            "option": "Alt",
            "shift": "Shift",
            "enter": "Enter",
            "return": "Enter",
            "esc": "Escape",
            "escape": "Escape",
            "tab": "Tab",
            "backspace": "Backspace",
            "delete": "Delete",
            "space": " ",
        }
        mapped = [norm_map.get(k.strip().lower(), k.strip()) for k in (keys or []) if k.strip()]
        if mapped:
            page.keyboard.press("+".join(mapped))

    def upload_file(self, file_path: str, trigger_hint: str = "") -> Dict[str, Any]:
        resolved = Path(str(file_path or "").strip()).expanduser().resolve()
        if not resolved.is_file():
            raise FileNotFoundError(f"upload_file_not_found: {resolved}")
        page = self._ensure_page()
        loc = page.locator('input[type="file"]')
        if loc.count() > 0 and not trigger_hint:
            loc.first.set_input_files(str(resolved))
            return {"ok": True, "strategy": "direct_input_file", "file_name": resolved.name}
        if trigger_hint:
            with page.expect_file_chooser(timeout=4000) as fc_info:
                page.get_by_text(trigger_hint).first.click()
            fc_info.value.set_files(str(resolved))
            return {"ok": True, "strategy": "filechooser_intercept", "file_name": resolved.name}
        if loc.count() > 0:
            loc.first.set_input_files(str(resolved))
            return {"ok": True, "strategy": "fallback_input_file", "file_name": resolved.name}
        raise RuntimeError("NO_FILE_INPUT_OR_CHOOSER_FOUND")
