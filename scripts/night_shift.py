#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tianshu Night-Shift & Unmanned Operations Engine (`night_shift.py` — v3.9.0).

Solves overnight locked-screen execution, cross-OS zero-local-VM lab sharing, and 100%-compliant
unmanned web authentication without EVER bypassing OS lock screens or cracking CAPTCHAs:

  1. `CaffeinateLease`: reference-counted `/usr/bin/caffeinate -i -w <pid>` power assertion keeping
     CPU & Wi-Fi online during active background jobs while the macOS lock screen stays 100% locked;
     releases immediately on job completion (0% idle power drain).
  2. `AuthSessionVault`: exports authenticated `cookies + localStorage + sessionStorage` from visible
     Tabbit tabs before the user locks their screen (`0700` dir, `0600` files, zero secret echo) and
     hydrates offscreen Headless `PlaywrightWebDriver` so overnight runs enter dashboards authenticated
     without hitting `/login` CAPTCHA gates.
  3. `resolve_locked_screen_route` & `DeferredUnlockQueue`: when `is_macos_screen_locked()` is True,
     auto-routes Web/B-S tasks to offscreen Headless Chromium (`platform='web'`) and safely queues
     pure native macOS window tasks (e.g. Qt WeChat desktop clicks) in `deferred_unlock_queue.json`
     for morning post-unlock replay.
  4. `RemoteTargetPool`: zero-RAM shared intranet Windows / Kylin / UOS / HarmonyOS lab registry
     (`~/.config/omni-ui-pilot/remote_targets.json`) paired with `GuiSeatMutex`.
  5. `run_night_shift_batch`: fault-isolated overnight batch runner — if 1 task encounters an expired
     session or CAPTCHA gate, it stops fail-closed as `REVIEW` while remaining tasks continue.
"""

from __future__ import annotations

import hashlib
import http.cookiejar
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

_CAFFEINATE_LOCK = threading.Lock()
_DEFERRED_EDIT_LOCK = threading.Lock()
_REPLAYING_QUEUES = set()
_CAFFEINATE_REFCOUNT = 0
_CAFFEINATE_PROC: Optional[subprocess.Popen] = None

_REDACT_QUERY_RE = re.compile(r"([?&](?:token|key|secret|password|passwd|auth|jwt|sig)=)[^&#\s]+", re.I)

_NATIVE_MAC_ONLY_APP_RE = re.compile(
    r"(微信|wechat|企业微信|wecom|钉钉|dingtalk|飞书|feishu|lark|"
    r"计算器|calculator|系统设置|system\s*settings|系统偏好设置|"
    r"访达|finder|备忘录|notes|终端|terminal|iterm|xcode|foxmail|"
    r"活动监视器|activity\s*monitor|预览|preview|日历|calendar)",
    flags=re.IGNORECASE,
)

_WEB_TASK_CUE_RE = re.compile(
    r"(https?://|www\.|网页|网站|浏览器|门户|后台页|登录页|告警页|控制台网页|\burl\b|\bweb\b|"
    r"\d{1,3}\.\d{1,3}\s*环境|(?:访问|打开|登录|登陆|查看|巡检|进入)\s*[A-Za-z0-9_.\-\u4e00-\u9fff]{1,24}环境)",
    flags=re.IGNORECASE,
)


def _scrub_url(u: str) -> str:
    return _REDACT_QUERY_RE.sub(r"\1***", str(u or "").strip())


class CaffeinateLease:
    """Reference-counted macOS idle-sleep prevention (`caffeinate -i -w <pid>`) while tasks run."""

    def __init__(self, enabled: bool = True) -> None:
        self.enabled = bool(enabled)
        self._acquired = False

    def __enter__(self) -> "CaffeinateLease":
        global _CAFFEINATE_REFCOUNT, _CAFFEINATE_PROC
        if not self.enabled or sys.platform != "darwin":
            return self
        caff_bin = shutil.which("caffeinate") or "/usr/bin/caffeinate"
        if not os.path.isfile(caff_bin):
            return self
        with _CAFFEINATE_LOCK:
            _CAFFEINATE_REFCOUNT += 1
            self._acquired = True
            if _CAFFEINATE_PROC is None or _CAFFEINATE_PROC.poll() is not None:
                try:
                    _CAFFEINATE_PROC = subprocess.Popen(
                        [caff_bin, "-i", "-w", str(os.getpid())],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                except Exception:
                    _CAFFEINATE_PROC = None
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        global _CAFFEINATE_REFCOUNT, _CAFFEINATE_PROC
        if not self._acquired:
            return
        with _CAFFEINATE_LOCK:
            self._acquired = False
            _CAFFEINATE_REFCOUNT = max(0, _CAFFEINATE_REFCOUNT - 1)
            if _CAFFEINATE_REFCOUNT == 0 and _CAFFEINATE_PROC is not None:
                try:
                    _CAFFEINATE_PROC.terminate()
                    _CAFFEINATE_PROC.wait(timeout=0.3)
                except Exception:
                    try:
                        _CAFFEINATE_PROC.kill()
                    except Exception:
                        pass
                _CAFFEINATE_PROC = None


def caffeinate_status() -> Dict[str, Any]:
    with _CAFFEINATE_LOCK:
        running = _CAFFEINATE_PROC is not None and _CAFFEINATE_PROC.poll() is None
        return {
            "active_leases": _CAFFEINATE_REFCOUNT,
            "caffeinate_running": running,
            "caffeinate_pid": _CAFFEINATE_PROC.pid if running and _CAFFEINATE_PROC else None,
        }


def is_macos_screen_locked() -> bool:
    """Detect macOS screen lock (`CGSSessionScreenIsLocked`) or explicit test simulation env."""
    sim = os.environ.get("OMNI_SIMULATE_SCREEN_LOCKED", "").strip().lower()
    if sim in ("1", "true", "yes"):
        return True
    if sim in ("0", "false", "no"):
        return False
    if sys.platform != "darwin":
        return False
    try:
        import Quartz
        sess = Quartz.CGSessionCopyCurrentDictionary() or {}
        if bool(sess.get("CGSSessionScreenIsLocked", False)):
            return True
        if "kCGSSessionOnConsoleKey" in sess and not bool(sess.get("kCGSSessionOnConsoleKey", True)):
            return True
    except Exception:
        pass
    return False


def normalize_origin(url: str) -> str:
    raw = str(url or "").strip()
    if not raw.startswith(("http://", "https://")):
        return ""
    try:
        sp = urlsplit(raw)
        if not sp.netloc:
            return ""
        return f"{sp.scheme.lower()}://{sp.netloc.lower()}"
    except Exception:
        return ""


def _auth_vault_dir(vault_dir: Optional[Path] = None) -> Path:
    d = Path(vault_dir) if vault_dir else (Path.home() / ".cache" / "omni-ui-pilot" / "auth_vault")
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def _origin_vault_file(origin: str, vault_dir: Optional[Path] = None) -> Path:
    h = hashlib.sha256(origin.encode("utf-8")).hexdigest()[:16]
    return _auth_vault_dir(vault_dir) / f"auth_{h}.json"


def save_origin_auth_state(
    origin_or_url: str,
    cookies: List[Dict[str, Any]],
    local_storage: Optional[Dict[str, str]] = None,
    session_storage: Optional[Dict[str, str]] = None,
    ttl_hours: float = 16.0,
    vault_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Save pre-lock authenticated session state (`0600` local file; returns ONLY secret-free metadata)."""
    origin = normalize_origin(origin_or_url)
    if not origin:
        raise ValueError(f"invalid_origin_url:{_scrub_url(origin_or_url)}")
    now = time.time()
    ttl_h = float(ttl_hours) if (ttl_hours is not None and float(ttl_hours) > 0.0) else 16.0
    exp = now + ttl_h * 3600.0
    ls_clean = {str(k): str(v) for k, v in (local_storage or {}).items() if k}
    ss_clean = {str(k): str(v) for k, v in (session_storage or {}).items() if k}
    clean_cookies: List[Dict[str, Any]] = []
    for c in (cookies or []):
        if not isinstance(c, dict) or not c.get("name") or "value" not in c:
            continue
        item: Dict[str, Any] = {
            "name": str(c["name"]),
            "value": str(c["value"]),
            "path": str(c.get("path") or "/"),
        }
        if c.get("domain"):
            item["domain"] = str(c["domain"])
        else:
            item["url"] = origin
        if "httpOnly" in c:
            item["httpOnly"] = bool(c["httpOnly"])
        if "secure" in c:
            item["secure"] = bool(c["secure"])
        if c.get("sameSite") in ("Strict", "Lax", "None"):
            item["sameSite"] = c["sameSite"]
        if isinstance(c.get("expires"), (int, float)) and float(c["expires"]) > 0:
            item["expires"] = float(c["expires"])
        clean_cookies.append(item)

    payload = {
        "origin": origin,
        "cookies": clean_cookies,
        "local_storage": ls_clean,
        "session_storage": ss_clean,
        "saved_at": round(now, 2),
        "expires_at": round(exp, 2),
    }
    fp = _origin_vault_file(origin, vault_dir)
    tmp = fp.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(fp)
    return {
        "ok": True,
        "origin": origin,
        "cookie_count": len(clean_cookies),
        "local_storage_keys": len(ls_clean),
        "session_storage_keys": len(ss_clean),
        "saved_at": payload["saved_at"],
        "expires_at": payload["expires_at"],
    }


def load_auth_vault_for_url(url: str, vault_dir: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    origin = normalize_origin(url)
    if not origin:
        return None
    fp = _origin_vault_file(origin, vault_dir)
    if not fp.is_file():
        return None
    try:
        rec = json.loads(fp.read_text(encoding="utf-8"))
        if not isinstance(rec, dict):
            return None
        if float(rec.get("expires_at") or 0.0) <= time.time():
            fp.unlink(missing_ok=True)
            return None
        return rec
    except Exception:
        return None


def list_auth_vault_metadata(vault_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    """List saved origins without ever exposing cookie values or storage tokens."""
    d = _auth_vault_dir(vault_dir)
    now = time.time()
    items: List[Dict[str, Any]] = []
    for p in sorted(d.glob("auth_*.json")):
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
            exp = float(rec.get("expires_at") or 0.0)
            if exp <= now:
                p.unlink(missing_ok=True)
                continue
            items.append({
                "origin": str(rec.get("origin") or ""),
                "cookie_count": len(rec.get("cookies") or []),
                "local_storage_keys": len(rec.get("local_storage") or {}),
                "session_storage_keys": len(rec.get("session_storage") or {}),
                "saved_at": rec.get("saved_at"),
                "remaining_minutes": round((exp - now) / 60.0, 1),
            })
        except Exception:
            continue
    return items


def clear_auth_vault(origin_or_all: str = "", vault_dir: Optional[Path] = None) -> Dict[str, Any]:
    d = _auth_vault_dir(vault_dir)
    target = str(origin_or_all or "").strip()
    removed = 0
    if not target or target.lower() == "all":
        for p in d.glob("auth_*.json"):
            p.unlink(missing_ok=True)
            removed += 1
        return {"ok": True, "removed": removed}
    origin = normalize_origin(target) or target
    fp = _origin_vault_file(origin, vault_dir)
    if fp.is_file():
        fp.unlink(missing_ok=True)
        removed = 1
    return {"ok": True, "origin": origin, "removed": removed}


def _find_tabbit_cli_bin() -> Optional[str]:
    p_local = Path.home() / ".local" / "bin" / "tabbit-cli"
    if p_local.is_file() and os.access(str(p_local), os.X_OK):
        return str(p_local)
    return shutil.which("tabbit-cli")


def capture_auth_vault_from_tabbit(
    url_filter: str = "",
    ttl_hours: float = 16.0,
    vault_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Export authenticated sessions from user's open Tabbit Browser tabs into `0600` local AuthSessionVault.

    Uses `tabbit-cli diagnose` -> temporary `--claim tab:<id>` -> `finish` (NO `--discard`), so user's
    open tabs are retained 100% untouched without closing or switching focus.
    """
    cli = _find_tabbit_cli_bin()
    if not cli:
        return {"ok": False, "saved_count": 0, "saved_origins": [], "error": "tabbit_cli_not_installed"}

    filt_origin = normalize_origin(url_filter) if url_filter.startswith(("http://", "https://")) else url_filter.strip().lower()
    diag_proc = subprocess.run([cli, "diagnose"], capture_output=True, text=True, timeout=6.0, check=False)
    out_txt = diag_proc.stdout or ""
    brace_idx = out_txt.find("{")
    if diag_proc.returncode != 0 or brace_idx < 0:
        return {"ok": False, "saved_count": 0, "saved_origins": [], "error": "tabbit_browser_not_running"}

    diag = json.loads(out_txt[brace_idx:])
    avail_obj = diag.get("available") or {}
    candidate_tabs: List[Tuple[str, str]] = []
    for t_info in (avail_obj.get("tabs") or []):
        if isinstance(t_info, dict) and t_info.get("tabId") is not None:
            candidate_tabs.append((f"tab:{t_info['tabId']}", str(t_info.get("url") or "").strip()))
    for g_info in (avail_obj.get("groups") or []):
        if not isinstance(g_info, dict):
            continue
        gid = g_info.get("groupId")
        for gt in (g_info.get("tabs") or []):
            if isinstance(gt, dict):
                claim_tok = f"group:{gid}" if gid is not None else f"tab:{gt.get('tabId')}"
                candidate_tabs.append((claim_tok, str(gt.get("url") or "").strip()))

    claim_args: List[str] = []
    seen_claims = set()
    seen_orig_pre = set()
    for claim_tok, u in candidate_tabs:
        if not u.startswith(("http://", "https://")) or re.search(r"/login\b", u, re.I):
            continue
        orig_u = normalize_origin(u)
        if not orig_u or orig_u in seen_orig_pre:
            continue
        if filt_origin and filt_origin not in orig_u.lower() and filt_origin not in u.lower():
            continue
        seen_orig_pre.add(orig_u)
        if claim_tok not in seen_claims:
            seen_claims.add(claim_tok)
            claim_args.extend(["--claim", claim_tok])
        if len(seen_orig_pre) >= 8:
            break

    if not claim_args:
        return {
            "ok": False,
            "saved_count": 0,
            "saved_origins": [],
            "hint": "未在 Tabbit 中检测到已登录（非 /login）的可用标签页；请先在 Tabbit 中登录目标环境后再保存。",
        }

    snap_task = f"omni-auth-snap-{int(time.time() * 1000) % 1000000}"
    js_code = """
    (async () => {
      const ctx = (typeof context !== 'undefined' && context) ? context : (page && page.context ? page.context() : null);
      if (!ctx || !ctx.pages) return { tabs: [] };
      const tabs = [];
      for (const pg of ctx.pages()) {
        const u = pg.url() || '';
        if (!u.startsWith('http://') && !u.startsWith('https://')) continue;
        if (/\\/login\\b/i.test(u)) continue;
        const origCookies = await ctx.cookies([u]).catch(() => []);
        const st = await pg.evaluate(() => ({
          origin: window.location.origin,
          ls: Object.assign({}, window.localStorage || {}),
          ss: Object.assign({}, window.sessionStorage || {})
        })).catch(() => null);
        if (st && st.origin) {
          st.cookies = origCookies;
          tabs.push(st);
        }
      }
      return { tabs };
    })()
    """
    raw: Dict[str, Any] = {}
    try:
        cmd = [cli, "nodejs", "--task", snap_task] + claim_args + ["--timeout-ms", "8000"]
        r_js = subprocess.run(cmd, input=f"return await ({js_code.strip()});", capture_output=True, text=True, timeout=10.0, check=False)
        json_lines = [ln.strip() for ln in (r_js.stdout or "").splitlines() if ln.strip().startswith("{")]
        if json_lines:
            receipt = json.loads(json_lines[-1])
            res_obj = receipt.get("result") or {}
            if "path" in res_obj and Path(res_obj["path"]).is_file():
                f_obj = json.loads(Path(res_obj["path"]).read_text(encoding="utf-8"))
                val = f_obj.get("value", f_obj) if isinstance(f_obj, dict) else f_obj
            else:
                val = res_obj.get("value", res_obj)
            if isinstance(val, dict):
                raw = val
    finally:
        # CRITICAL: finish WITHOUT `--discard` so user's claimed tabs/groups are released & retained open!
        subprocess.run([cli, "finish", "--task", snap_task], capture_output=True, text=True, timeout=5.0, check=False)

    tabs = list((raw or {}).get("tabs") or [])
    saved_summaries: List[Dict[str, Any]] = []
    seen_origins = set()
    for tb in tabs:
        orig = str(tb.get("origin") or "").strip()
        if not orig or orig in seen_origins:
            continue
        if filt_origin and filt_origin not in orig.lower():
            continue
        meta = save_origin_auth_state(
            origin_or_url=orig,
            cookies=list(tb.get("cookies") or []),
            local_storage=dict(tb.get("ls") or {}),
            session_storage=dict(tb.get("ss") or {}),
            ttl_hours=ttl_hours,
            vault_dir=vault_dir,
        )
        saved_summaries.append(meta)
        seen_origins.add(orig)
    return {
        "ok": len(saved_summaries) > 0,
        "saved_count": len(saved_summaries),
        "saved_origins": saved_summaries,
        "hint": "" if saved_summaries else "未能从标签页读取有效会话态。",
    }


def keepalive_auth_vault_origins(vault_dir: Optional[Path] = None, timeout_sec: float = 5.0) -> Dict[str, Any]:
    """Send a lightweight cookie heartbeat to saved test origins so server-side sessions don't idle-expire."""
    d = _auth_vault_dir(vault_dir)
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    pinged: List[Dict[str, Any]] = []
    for p in sorted(d.glob("auth_*.json")):
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
            orig = str(rec.get("origin") or "")
            if not orig or float(rec.get("expires_at") or 0.0) <= time.time():
                continue
            cookie_hdr = "; ".join(f"{c['name']}={c['value']}" for c in (rec.get("cookies") or []) if c.get("name"))
            headers = {"User-Agent": "OmniPilot-NightShift/3.9"}
            if cookie_hdr:
                headers["Cookie"] = cookie_hdr
            req = urllib.request.Request(orig + "/", headers=headers, method="GET")
            opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx), urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=timeout_sec) as resp:
                code = int(resp.status)
            pinged.append({"origin": orig, "http_status": code, "ok": code < 500})
        except Exception as exc:
            pinged.append({"origin": orig if 'orig' in locals() else "", "ok": False, "error": str(exc)[:80]})
    return {"ok": True, "pinged_count": len(pinged), "results": pinged}


def resolve_locked_screen_route(
    goal: str,
    app: Optional[str],
    requested_platform: str,
    screen_locked: bool,
    kb_dir: str = "",
) -> Dict[str, Any]:
    """Decide safe execution route when macOS screen is locked (never bypasses lock screen!)."""
    req_p = str(requested_platform or "auto").strip().lower()
    clean_app = str(app or "").strip()
    clean_goal = str(goal or "").strip()
    if not screen_locked:
        return {"action": "normal", "platform": req_p, "app": clean_app, "reason": "screen_unlocked"}

    # Remote & already-headless platforms do not use local macOS WindowServer
    if req_p in ("web", "windows", "linux", "harmonyos"):
        return {"action": "run_direct", "platform": req_p, "app": clean_app, "reason": f"offscreen_or_remote:{req_p}"}

    # Headed Tabbit auto-switches to offscreen Headless PlaywrightWebDriver when Mac screen is locked!
    if req_p == "tabbit":
        return {
            "action": "reroute_headless_web",
            "platform": "web",
            "app": "",
            "reason": "macos_screen_locked_rerouted_tabbit_to_headless_web",
        }

    # For `auto` or `macos`: check if task is actually a Web/B-S URL or KB test portal task!
    is_native_app = bool(
        (clean_app and _NATIVE_MAC_ONLY_APP_RE.search(clean_app))
        or (_NATIVE_MAC_ONLY_APP_RE.search(clean_goal) and not re.search(r"https?://", clean_goal, re.I))
    )
    if not is_native_app:
        if _WEB_TASK_CUE_RE.search(clean_goal):
            return {
                "action": "reroute_headless_web",
                "platform": "web",
                "app": "",
                "reason": "macos_screen_locked_web_goal_to_headless_web",
            }
        try:
            from kb_retriever import resolve_configured_kb_dir, retrieve_kb_context, should_query_kb
            r_kb = resolve_configured_kb_dir(kb_dir or None)
            if should_query_kb(clean_goal, r_kb):
                kb_hit = retrieve_kb_context(r_kb, clean_goal, top_k=2, probe_reachability=False)
                if kb_hit.get("selected_test_url"):
                    return {
                        "action": "reroute_headless_web",
                        "platform": "web",
                        "app": "",
                        "reason": "macos_screen_locked_kb_url_to_headless_web",
                    }
        except Exception:
            pass

    return {
        "action": "defer_until_unlock",
        "platform": "macos",
        "app": clean_app,
        "reason": "macos_screen_locked_native_gui_deferred",
    }


def _deferred_queue_path(queue_path: Optional[Path] = None) -> Path:
    if queue_path is not None:
        p = Path(queue_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        return p
    root = Path.home() / ".cache" / "omni-ui-pilot"
    root.mkdir(parents=True, exist_ok=True)
    return root / "deferred_unlock_queue.json"


def list_deferred_unlock_tasks(queue_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    p = _deferred_queue_path(queue_path)
    if not p.is_file():
        return []
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return [x for x in d if isinstance(x, dict)] if isinstance(d, list) else []
    except Exception:
        return []


def _save_deferred_list(items: List[Dict[str, Any]], queue_path: Optional[Path] = None) -> None:
    p = _deferred_queue_path(queue_path)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(items[-50:], ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(p)


def enqueue_deferred_unlock_task(
    goal: str,
    app: str = "",
    platform: str = "macos",
    reason: str = "macos_screen_locked",
    extra_req: Optional[Dict[str, Any]] = None,
    queue_path: Optional[Path] = None,
) -> Dict[str, Any]:
    did = f"def-{uuid.uuid4().hex}"
    safe_extra = {}
    if isinstance(extra_req, dict):
        for k in ("permission_mode", "background_mode", "atomic_restore", "max_rounds"):
            if k in extra_req:
                safe_extra[k] = extra_req[k]
    rec = {
        "deferred_id": did,
        "goal": _scrub_url(goal)[:260],
        "app": str(app or ""),
        "platform": str(platform or "macos"),
        "reason": str(reason or "macos_screen_locked"),
        "options": safe_extra,
        "queued_at": round(time.time(), 2),
        "queued_time_str": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    with _DEFERRED_EDIT_LOCK:
        items = list_deferred_unlock_tasks(queue_path)
        items.append(rec)
        _save_deferred_list(items, queue_path)
    return rec


def clear_deferred_unlock_tasks(
    deferred_id: str = "", queue_path: Optional[Path] = None, *, expected_ids: Optional[List[str]] = None,
) -> Dict[str, Any]:
    with _DEFERRED_EDIT_LOCK:
        if _deferred_queue_path(queue_path).resolve() in _REPLAYING_QUEUES:
            return {"ok": False, "error": "replay_active", "removed": 0}
        items = list_deferred_unlock_tasks(queue_path)
        if expected_ids is not None:
            ids = [x.get("deferred_id") for x in items]
            if not ids or not all(ids) or ids != expected_ids:
                return {"ok": False, "error": "queue_changed", "removed": 0, "remaining": len(items)}
        clear_all = not deferred_id or deferred_id.lower() == "all"
        kept = [] if clear_all else [x for x in items if x.get("deferred_id") != deferred_id]
        _save_deferred_list(kept, queue_path)
        return {"ok": True, "removed": len(items) - len(kept), "remaining": len(kept)}


def replay_deferred_unlock_tasks(
    dispatch_fn: Callable[[Dict[str, Any]], Dict[str, Any]],
    queue_path: Optional[Path] = None,
) -> Dict[str, Any]:
    if is_macos_screen_locked():
        return {"ok": False, "error": "screen_still_locked", "replayed": 0}
    path = _deferred_queue_path(queue_path).resolve()
    with _DEFERRED_EDIT_LOCK:
        if path in _REPLAYING_QUEUES:
            return {"ok": False, "error": "replay_active", "replayed": 0}
        items = list_deferred_unlock_tasks(path)
        if not items:
            return {"ok": True, "replayed": 0, "results": []}
        _REPLAYING_QUEUES.add(path)
    # Dispatch can take minutes and can itself enqueue work. Never hold the edit
    # lock across a task, or replace the queue with an obsolete snapshot.
    results: List[Dict[str, Any]] = []
    try:
        for it in items:
            res = dict(dispatch_fn(it) or {})
            if not res.get("deferred_until_unlock"):
                with _DEFERRED_EDIT_LOCK:
                    current = list_deferred_unlock_tasks(path)
                    if it in current:
                        current.remove(it)
                        _save_deferred_list(current, path)
            results.append({
                "deferred_id": it.get("deferred_id"),
                "goal": it.get("goal"),
                "status": res.get("status"),
                "verdict_reason": res.get("verdict_reason", ""),
            })
        return {"ok": True, "replayed": len(results),
                "remaining": len(list_deferred_unlock_tasks(path)), "results": results}
    finally:
        with _DEFERRED_EDIT_LOCK:
            _REPLAYING_QUEUES.discard(path)


def _remote_targets_path(config_path: Optional[Path] = None) -> Path:
    if config_path is not None:
        p = Path(config_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        return p
    cfg = Path(os.environ.get("OMNI_CONFIG_DIR") or (Path.home() / ".config" / "omni-ui-pilot"))
    cfg.mkdir(parents=True, exist_ok=True)
    return cfg / "remote_targets.json"


def _load_remote_targets_map(config_path: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    p = _remote_targets_path(config_path)
    if not p.is_file():
        return {}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def register_remote_target(
    alias: str,
    platform: str,
    ssh_target: str = "",
    ssh_port: int = 22,
    ssh_user: Optional[str] = None,
    harmony_serial: str = "",
    description: str = "",
    config_path: Optional[Path] = None,
) -> Dict[str, Any]:
    key = re.sub(r"[^A-Za-z0-9_.\-]", "", str(alias or "").strip())
    plat = str(platform or "").strip().lower()
    if not key or plat not in ("windows", "linux", "android", "ios", "harmonyos"):
        raise ValueError("invalid_remote_target_alias_or_platform")
    data = _load_remote_targets_map(config_path)
    tgt = str(ssh_target or "").strip()
    eff_user = str(ssh_user or "").strip()
    if not eff_user and tgt and "@" in tgt:
        eff_user = tgt.split("@", 1)[0].strip()
    if not eff_user and plat == "windows":
        eff_user = "Administrator"
    rec = {
        "alias": key,
        "platform": plat,
        "ssh_target": tgt,
        "ssh_port": int(ssh_port or 22),
        "ssh_user": eff_user,
        "harmony_serial": str(harmony_serial or "").strip(),
        "description": str(description or "").strip(),
        "updated_at": round(time.time(), 2),
    }
    data[key] = rec
    p = _remote_targets_path(config_path)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(p)
    return rec


def resolve_remote_target(alias: str, config_path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    key = str(alias or "").strip()
    if not key:
        return None
    return _load_remote_targets_map(config_path).get(key)


def remove_remote_target(alias: str, config_path: Optional[Path] = None) -> bool:
    data = _load_remote_targets_map(config_path)
    key = str(alias or "").strip()
    if key not in data:
        return False
    del data[key]
    p = _remote_targets_path(config_path)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return True


def list_remote_targets(probe: bool = False, config_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    data = _load_remote_targets_map(config_path)
    out: List[Dict[str, Any]] = []
    for key in sorted(data.keys()):
        rec = dict(data[key])
        if probe:
            online = False
            lat_ms = None
            t0 = time.perf_counter()
            if rec.get("platform") in ("windows", "linux") and rec.get("ssh_target"):
                host = str(rec["ssh_target"]).split("@")[-1]
                port = int(rec.get("ssh_port") or 22)
                try:
                    with socket.create_connection((host, port), timeout=1.2):
                        online = True
                        lat_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                except Exception:
                    online = False
            elif rec.get("platform") == "harmonyos" and rec.get("harmony_serial") and shutil.which("hdc"):
                try:
                    r = subprocess.run(["hdc", "list", "targets"], capture_output=True, text=True, timeout=2.0, check=False)
                    online = str(rec["harmony_serial"]) in (r.stdout or "")
                    lat_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                except Exception:
                    online = False
            rec["online"] = online
            rec["latency_ms"] = lat_ms
        out.append(rec)
    return out


def run_night_shift_batch(
    tasks: List[Dict[str, Any]],
    dispatch_one_fn: Callable[[Dict[str, Any]], Dict[str, Any]],
    report_dir: Optional[Path] = None,
    keepalive_vault: bool = True,
) -> Dict[str, Any]:
    """Run an unmanned batch with `CaffeinateLease` & single-task CAPTCHA/error fault isolation."""
    out_dir = Path(report_dir) if report_dir else (Path.home() / ".cache" / "omni-ui-pilot" / "night_shift_reports")
    out_dir.mkdir(parents=True, exist_ok=True)
    t_batch0 = time.perf_counter()
    counts = {"PASS": 0, "REVIEW": 0, "DEFERRED": 0, "FAIL": 0, "ERROR": 0}
    records: List[Dict[str, Any]] = []

    with CaffeinateLease(enabled=True):
        if keepalive_vault:
            try:
                keepalive_auth_vault_origins()
            except Exception:
                pass
        for idx, raw_t in enumerate(tasks, start=1):
            t_item = dict(raw_t or {})
            t_item.setdefault("defer_if_locked", True)
            t0 = time.perf_counter()
            try:
                res = dict(dispatch_one_fn(t_item) or {})
            except Exception as exc:
                res = {
                    "ok": False,
                    "status": "ERROR",
                    "verdict_reason": f"batch_task_exception:{type(exc).__name__}:{str(exc)[:140]}",
                }
            st = str(res.get("status") or ("PASS" if res.get("ok") else "REVIEW")).upper()
            is_def = bool(res.get("deferred_until_unlock", False))
            if is_def:
                counts["DEFERRED"] += 1
            elif st in counts:
                counts[st] += 1
            else:
                counts["REVIEW"] += 1
            records.append({
                "index": idx,
                "goal": _scrub_url(str(t_item.get("goal") or "")),
                "platform": res.get("platform") or t_item.get("platform") or "auto",
                "night_shift_route": res.get("night_shift_route", ""),
                "status": "DEFERRED" if is_def else st,
                "deferred_id": res.get("deferred_id", ""),
                "verdict_reason": str(res.get("verdict_reason") or res.get("reason") or "")[:240],
                "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "evidence": res.get("evidence") or {},
            })

    total_ms = round((time.perf_counter() - t_batch0) * 1000.0, 2)
    ts_slug = time.strftime("%Y%m%d_%H%M%S")
    json_p = out_dir / f"night_shift_{ts_slug}.json"
    md_p = out_dir / f"night_shift_{ts_slug}.md"

    summary = {
        "ok": counts["FAIL"] == 0 and counts["ERROR"] == 0,
        "total_tasks": len(records),
        "counts": counts,
        "duration_ms": total_ms,
        "screen_was_locked": is_macos_screen_locked(),
        "records": records,
        "report_json_uri": f"file://{json_p.resolve()}",
        "report_md_uri": f"file://{md_p.resolve()}",
    }
    json_p.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    md_lines = [
        f"# 天枢夜航无人值守晨报 ({ts_slug})",
        "",
        f"- **总任务数**：`{len(records)}`（`PASS={counts['PASS']}` | `DEFERRED_UNLOCK={counts['DEFERRED']}` | `REVIEW={counts['REVIEW']}` | `FAIL/ERROR={counts['FAIL'] + counts['ERROR']}`）",
        f"- **总耗时**：`{total_ms} ms`",
        "",
        "| # | 状态 | 实际通道 | 任务目标 | 结论与证据 |",
        "|---|---|---|---|---|",
    ]
    for r in records:
        rep_u = (r.get("evidence") or {}).get("replay_html") or ""
        ev_cell = f"[战报]({rep_u})" if rep_u else ""
        rsn_clean = str(r["verdict_reason"]).replace("|", "/").replace("\n", " ")
        md_lines.append(
            f"| {r['index']} | `{r['status']}` | `{r['platform']}` | {r['goal']} | {rsn_clean} {ev_cell} |"
        )
    md_p.write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    return summary
