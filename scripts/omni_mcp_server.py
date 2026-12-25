#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tianshu (Omni-UI-Pilot) Butler Agent MCP Server & Zero-Cold-Start Dispatch Bridge.

Allows any upstream "Butler / Orchestrator Agent" (Claude Code, Antigravity, Qoder,
OpenClaw, Cursor, Codex, or custom Python/HTTP agents) to freely
dispatch tasks, observe desktop state, batch native actions, and steer mid-flight
at <1ms IPC latency via the warm `omni_daemon.py` UNIX domain socket.

Zero external MCP SDK dependency (pure Python stdlib, supports both newline-delimited
JSON-RPC 2.0 and Content-Length framed stdio MCP transports, plus `--call` CLI mode).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
from version import OMNI_VERSION as SERVER_VERSION

SERVER_NAME = "omni-ui-pilot-mcp"
PROTOCOL_VERSION = "2025-03-26"
MAX_HEADROOM_BYTES = 28 * 1024

_NATIVE_DESKTOP_APP_RE = re.compile(
    r"(微信|wechat|企业微信|wecom|钉钉|dingtalk|飞书|feishu|lark|"
    r"计算器|calculator|系统设置|system\s*settings|系统偏好设置|"
    r"访达|finder|备忘录|notes|终端|terminal|iterm|xcode|foxmail|"
    r"活动监视器|activity\s*monitor|预览|preview|日历|calendar)",
    flags=re.IGNORECASE,
)
_BROWSER_APP_RE = re.compile(
    r"(tabbit|页问|页间|chrome|chromium|safari|arc|edge|firefox|brave|browser|浏览器)",
    flags=re.IGNORECASE,
)
_WEB_GOAL_HINT_RE = re.compile(
    r"(https?://|www\.|网页|网站|浏览器|门户|后台页|登录页|告警页|控制台网页|\burl\b|\bweb\b|"
    r"\d{1,3}\.\d{1,3}\s*环境|(?:访问|打开|登录|登陆|查看|巡检|进入)\s*[A-Za-z0-9_.\-\u4e00-\u9fff]{1,24}环境)",
    flags=re.IGNORECASE,
)
_KEEP_BROWSER_OPEN_HINT_RE = re.compile(
    r"(留给我看|保持打开|不要关闭|别关标签|留在浏览器|打开页面即可)",
    flags=re.IGNORECASE,
)

_ASYNC_JOBS_LOCK = threading.Lock()
_ASYNC_JOBS: Dict[str, Dict[str, Any]] = {}
_SOM_CACHE_LOCK = threading.Lock()
_SOM_CACHE: Dict[str, Dict[int, Dict[str, Any]]] = {}
_OBS_DIFF_TRACKER_LOCK = threading.Lock()
_OBS_DIFF_TRACKERS: Dict[str, Any] = {}


def _assign_som_badges(
    ui_nodes: List[Dict[str, Any]],
    logical_size: str = "1280x800",
    *,
    app_key: str = "__last__",
    max_badges: int = 48,
) -> List[Dict[str, Any]]:
    """Assign deterministic Set-of-Mark IDs (`1..48`) to interactive UI nodes and cache for `omni_act_batch`."""
    try:
        lw_s, lh_s = (logical_size or "1280x800").split("x", 1)
        lw, lh = max(1.0, float(lw_s)), max(1.0, float(lh_s))
    except Exception:
        lw, lh = 1280.0, 800.0

    badges: List[Dict[str, Any]] = []
    som_map: Dict[int, Dict[str, Any]] = {}
    seq = 1
    for nd in ui_nodes:
        if seq > max_badges or not isinstance(nd, dict):
            break
        b = nd.get("bounds")
        if not isinstance(b, (list, tuple)) or len(b) < 4:
            continue
        bx, by, bw, bh = float(b[0]), float(b[1]), float(b[2]), float(b[3])
        if bw <= 0.0 or bh <= 0.0:
            continue
        cx = bx + bw / 2.0
        cy = by + bh / 2.0
        nx = max(0, min(1000, int(round((cx / lw) * 1000.0))))
        ny = max(0, min(1000, int(round((cy / lh) * 1000.0))))
        nd["som_id"] = seq
        entry = {
            "som_id": seq,
            "role": str(nd.get("role") or ""),
            "name": str(nd.get("name") or nd.get("title") or "")[:64],
            "norm_1000": [nx, ny],
            "bounds": [round(bx, 1), round(by, 1), round(bw, 1), round(bh, 1)],
        }
        badges.append(entry)
        som_map[seq] = entry
        seq += 1

    with _SOM_CACHE_LOCK:
        _SOM_CACHE[app_key or "__last__"] = som_map
        _SOM_CACHE["__last__"] = som_map
    return badges


def _resolve_som_selector(selector: Dict[str, Any], app_name: str = "") -> Dict[str, Any]:
    """Expand `selector.som_id` (`1..48`) using latest `omni_observe` Set-of-Mark snapshot."""
    if not isinstance(selector, dict) or "som_id" not in selector:
        return selector
    try:
        sid = int(selector["som_id"])
    except (TypeError, ValueError):
        return selector
    with _SOM_CACHE_LOCK:
        entry = (_SOM_CACHE.get(app_name or "") or {}).get(sid) or (_SOM_CACHE.get("__last__") or {}).get(sid)
    if not entry:
        return selector
    nx, ny = entry["norm_1000"]
    resolved: Dict[str, Any] = {
        "x": round(nx / 1000.0, 4),
        "y": round(ny / 1000.0, 4),
        "coord_space": "window_norm",
        "som_id": sid,
    }
    if entry.get("role"):
        resolved["role"] = entry["role"]
    if entry.get("name"):
        resolved["name"] = entry["name"]
    return resolved


def _daemon_sock_path() -> Path:
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return Path(f"/tmp/omni-ui-pilot-{uid}.sock")


def _jobs_dir() -> Path:
    p = Path.home() / ".cache" / "omni-ui-pilot" / "mcp_jobs"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _persist_job(job: Dict[str, Any]) -> None:
    try:
        jp = _jobs_dir() / f"{job['job_id']}.json"
        tmp = jp.with_suffix(".tmp")
        tmp.write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(jp)
    except Exception:
        pass


def _load_job(job_id: str) -> Optional[Dict[str, Any]]:
    safe_id = "".join(c for c in (job_id or "") if c.isalnum() or c in ("-", "_"))
    if not safe_id:
        return None
    with _ASYNC_JOBS_LOCK:
        if safe_id in _ASYNC_JOBS:
            return dict(_ASYNC_JOBS[safe_id])
    jp = _jobs_dir() / f"{safe_id}.json"
    if jp.exists():
        try:
            return json.loads(jp.read_text(encoding="utf-8"))
        except Exception:
            return None
    return None


def _raw_daemon_rpc(payload: Dict[str, Any], timeout_sec: float = 30.0) -> Dict[str, Any]:
    """Ultra-lightweight stdlib AF_UNIX client (auto-recovers from stale `.sock` after daemon reload)."""
    sp = _daemon_sock_path()
    if not sp.exists():
        _ensure_daemon_started()
    for attempt in range(2):
        cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            cli.settimeout(timeout_sec)
            cli.connect(str(sp))
            cli.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            chunks: List[bytes] = []
            while True:
                buf = cli.recv(65536)
                if not buf:
                    break
                chunks.append(buf)
                if b"\n" in buf:
                    break
            line = b"".join(chunks).decode("utf-8", errors="replace").strip()
            return json.loads(line) if line else {"ok": False, "error": "empty_daemon_response"}
        except (ConnectionRefusedError, FileNotFoundError):
            try:
                cli.close()
            except OSError:
                pass
            if attempt == 0:
                _ensure_daemon_started()
                continue
            raise
        finally:
            try:
                cli.close()
            except OSError:
                pass
    return {"ok": False, "error": "daemon_unreachable"}


def _ensure_daemon_started() -> bool:
    sp = _daemon_sock_path()
    if sp.exists():
        try:
            cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            cli.settimeout(1.5)
            cli.connect(str(sp))
            cli.sendall(b'{"op":"ping"}\n')
            raw = cli.recv(4096).decode("utf-8", errors="replace").strip()
            cli.close()
            if raw and json.loads(raw).get("ok"):
                return True
        except Exception:
            pass
    # Prefer /Applications/OmniPilot.app on macOS if installed so child daemon inherits full TCC grants
    if sys.platform == "darwin" and Path("/Applications/OmniPilot.app").exists():
        subprocess.run(["open", "-g", "/Applications/OmniPilot.app"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(14):
            time.sleep(0.25)
            if sp.exists():
                return True
    daemon_py = SCRIPT_DIR / "omni_daemon.py"
    subprocess.Popen(
        [sys.executable, "-B", str(daemon_py), "--serve", "--idle-timeout-sec", "1800"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    for _ in range(16):
        time.sleep(0.2)
        if sp.exists():
            return True
    return False


def _load_active_settings_safe() -> Dict[str, Any]:
    """Load non-secret user settings (`endpoint`, `model`, `kb_dir`, `permission_mode`) without exposing `.api_key`."""
    sp = Path.home() / ".config" / "omni-ui-pilot" / "settings.json"
    out: Dict[str, Any] = {
        "backend": "openai_compat",
        "endpoint": "https://api.openai.com/v1",
        "model": "gpt-6-luna",
        "api_key_env": "OPENAI_API_KEY",
        "permission_mode": "standard",
        "kb_dir": "",
    }
    if sp.exists():
        try:
            d = json.loads(sp.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                for k in ("backend", "endpoint", "model", "api_key_env", "permission_mode", "kb_dir"):
                    if d.get(k):
                        out[k] = d[k]
        except Exception:
            pass
    return out


def _effective_permission_mode(caller_mode: Optional[str]) -> str:
    """Monotonic tightening guardrail (P0-2): server readonly lock can NEVER be relaxed by caller."""
    srv_ro = (
        os.environ.get("OMNI_MCP_READONLY", "").strip().lower() in ("1", "true", "yes")
        or os.environ.get("OMNI_MCP_PERMISSION_LOCK", "").strip().lower() == "readonly"
    )
    if srv_ro:
        return "readonly"
    cm = str(caller_mode or "").strip().lower()
    if cm in ("readonly", "standard", "full"):
        return cm
    return str(_load_active_settings_safe().get("permission_mode") or "standard")


def resolve_butler_non_intrusive_route(
    goal: str = "",
    app: str = "",
    requested_platform: str = "auto",
    background_mode: bool = True,
    keep_browser_open: Optional[bool] = None,
    kb_dir: str = "",
) -> Dict[str, Any]:
    """3-Tier Non-Intrusive Concurrency Router for Butler Agent MCP calls.

    - Tier 1 (Web / B/S URL & KB-resolved environment portals): routes to `platform='tabbit'`
      (isolated background task tab via `tabbit-cli`, 0 cursor drift, 0 focus steal, 0 active-tab switch,
      0 extra browser process RAM; auto-falls back to headless low-mem `web` if Tabbit is closed).
    - Tier 2 & 3 (macOS native AX & non-AX Qt apps): routes to `platform='macos'` with `background_mode=True`.
    """
    req_plat = str(requested_platform or "auto").strip().lower()
    clean_app = str(app or "").strip()
    clean_goal = str(goal or "").strip()
    explicit_keep = (
        bool(keep_browser_open)
        if keep_browser_open is not None
        else bool(_KEEP_BROWSER_OPEN_HINT_RE.search(clean_goal))
    )

    if req_plat in ("macos", "tabbit", "web", "windows", "linux", "harmonyos"):
        eff_app = "" if req_plat in ("tabbit", "web") and _BROWSER_APP_RE.search(clean_app) else clean_app
        return {
            "platform": req_plat,
            "app": eff_app,
            "background_mode": bool(background_mode),
            "keep_browser_open": explicit_keep,
            "route_reason": "explicit_platform",
        }

    if not background_mode:
        return {
            "platform": "macos",
            "app": clean_app,
            "background_mode": False,
            "keep_browser_open": explicit_keep,
            "route_reason": "explicit_foreground_macos",
        }

    # A link in the message is text to be drafted, not a navigation request.
    from messaging_groups import parse_group_send
    group = parse_group_send(clean_goal)
    if group and group.app and not clean_app:
        return {
            "platform": "macos",
            "app": group.app,
            "background_mode": True,
            "keep_browser_open": False,
            "route_reason": "native_group_message",
        }

    if clean_app and _NATIVE_DESKTOP_APP_RE.search(clean_app) and not _BROWSER_APP_RE.search(clean_app):
        return {
            "platform": "macos",
            "app": clean_app,
            "background_mode": True,
            "keep_browser_open": False,
            "route_reason": "native_desktop_app_arg",
        }

    if clean_app and _BROWSER_APP_RE.search(clean_app):
        return {
            "platform": "tabbit",
            "app": "",
            "background_mode": True,
            "keep_browser_open": explicit_keep,
            "route_reason": "browser_app_isolated_tabbit",
        }

    has_url = bool(re.search(r"https?://", clean_goal, flags=re.IGNORECASE))
    if clean_goal and _NATIVE_DESKTOP_APP_RE.search(clean_goal) and not has_url and not _BROWSER_APP_RE.search(clean_goal):
        return {
            "platform": "macos",
            "app": clean_app,
            "background_mode": True,
            "keep_browser_open": False,
            "route_reason": "native_desktop_goal_match",
        }

    if clean_goal and _WEB_GOAL_HINT_RE.search(clean_goal):
        return {
            "platform": "tabbit",
            "app": "",
            "background_mode": True,
            "keep_browser_open": explicit_keep,
            "route_reason": "web_or_portal_goal_isolated_tabbit",
        }

    if clean_goal:
        if str(SCRIPT_DIR) not in sys.path:
            sys.path.insert(0, str(SCRIPT_DIR))
        try:
            from kb_retriever import resolve_configured_kb_dir, retrieve_kb_context, should_query_kb
            resolved_kb = resolve_configured_kb_dir(kb_dir or None)
            if should_query_kb(clean_goal, resolved_kb):
                kb_probe = retrieve_kb_context(resolved_kb, clean_goal, top_k=2, probe_reachability=False)
                if kb_probe.get("selected_test_url"):
                    return {
                        "platform": "tabbit",
                        "app": "",
                        "background_mode": True,
                        "keep_browser_open": explicit_keep,
                        "route_reason": "kb_resolved_url_isolated_tabbit",
                    }
        except Exception:
            pass

    return {
        "platform": "macos",
        "app": clean_app,
        "background_mode": True,
        "keep_browser_open": False,
        "route_reason": "default_macos_background",
    }


def _apply_headroom_cap(result_obj: Dict[str, Any], tool_name: str) -> Tuple[str, Dict[str, Any]]:
    raw_json = json.dumps(result_obj, ensure_ascii=False)
    if len(raw_json.encode("utf-8")) <= MAX_HEADROOM_BYTES:
        return raw_json, result_obj
    out_dir = Path.home() / ".cache" / "omni-ui-pilot" / "mcp_headroom"
    out_dir.mkdir(parents=True, exist_ok=True)
    spill = out_dir / f"{tool_name}_{int(time.time() * 1000)}.json"
    spill.write_text(json.dumps(result_obj, ensure_ascii=False, indent=2), encoding="utf-8")
    compact = {
        "ok": bool(result_obj.get("ok", True)),
        "status": result_obj.get("status", "PASS"),
        "headroom_spilled": True,
        "full_output_uri": f"file://{spill}",
        "summary": str(result_obj.get("verdict_reason") or result_obj.get("reply") or result_obj.get("summary") or "Output exceeded 28KiB; full payload saved to disk.")[:400],
    }
    for keep_k in ("resolved_app", "frame_size", "logical_size", "ui_node_count", "ocr_count", "duration_ms", "job_id"):
        if keep_k in result_obj:
            compact[keep_k] = result_obj[keep_k]
    return json.dumps(compact, ensure_ascii=False), compact


TOOL_DEFINITIONS: List[Dict[str, Any]] = [
    {
        "name": "omni_doctor",
        "description": "秒级检查天枢 (Omni-UI-Pilot) 常驻热守护状态、macOS 辅助功能与录屏权限、当前激活视觉主模型 (默认 gpt-6-luna) 及桌面可见窗口清单。",
        "annotations": {"title": "天枢环境与权限体检", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "platform": {"type": "string", "default": "macos", "description": "目标平台 (macos / windows / linux / harmonyos / web)"},
                "test_model_connectivity": {"type": "boolean", "default": False, "description": "是否同时探活远端 VLM 模型连通性"},
            },
        },
    },
    {
        "name": "omni_observe",
        "description": "极速只读桌面感知 (<140ms)：默认后台静默采集 (background_mode=true，不抢焦点、不动鼠标)，抓取指定应用或窗口的尺寸、AX 白盒控件树与本地 Apple Vision OCR 文本及 0..1000 归一化坐标，默认不回传大图 Base64，省去管家 Agent 90% 视觉耗时与 Token。",
        "annotations": {"title": "极速只读屏幕与控件感知", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        "inputSchema": {
            "type": "object",
            "properties": {
                "app": {"type": "string", "default": "", "description": "目标应用名（如 'Calculator'、'系统设置'、'Safari'；留空取当前可见窗口）"},
                "platform": {"type": "string", "default": "macos", "description": "目标平台 (macos / tabbit / web)"},
                "background_mode": {"type": "boolean", "default": True, "description": "后台静默采集（默认 true，不切前台焦点、不动物理鼠标）"},
                "include_ocr": {"type": "boolean", "default": True, "description": "是否提取本地 Apple Vision 神经 OCR 文本与 0..1000 坐标"},
                "show_diff": {"type": "boolean", "default": False, "description": "是否返回增量 AX 树差分 (~ID/+ID/-ID) 以降低多轮 Token 消耗"},
                "max_nodes": {"type": "integer", "default": 48, "description": "返回的最大 AX 控件节点数"},
                "keep_snapshot": {"type": "boolean", "default": False, "description": "是否保留截图文件并返回 file:/// 路径供管家按需审阅"},
            },
        },
    },
    {
        "name": "omni_act_batch",
        "description": "细粒度极速动作块连发 (~86ms/步)：默认开启后台免抢 (background_mode=true)，支持原生 AX 后台直驱或 5 通道键鼠空闲门禁保护的原子归还租约，内置 dHash 视觉熔断与 TypeSafe Jev 高危安全门禁。",
        "annotations": {"title": "原生键鼠动作块连发", "readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
        "inputSchema": {
            "type": "object",
            "required": ["steps"],
            "properties": {
                "app": {"type": "string", "default": "", "description": "目标应用名称"},
                "platform": {"type": "string", "default": "macos", "description": "目标平台 (macos / tabbit / web)"},
                "steps": {
                    "type": "array",
                    "description": "动作步骤数组，支持 click / paste_text / type_text / drag / hotkey / select_text / read_text / assert_exists / fill_form 等，selector 支持 role+name / som_id(1..48) / ocr_text / norm_1000",
                    "items": {"type": "object"},
                },
                "guide_only": {"type": "boolean", "default": False, "description": "纯指路伴飞模式（只圈选高亮目标控件并回传坐标，不注入任何真实点击或输入；readonly 模式下亦可用）"},
                "background_mode": {"type": "boolean", "default": True, "description": "默认 true（后台免抢焦点，不抢占用户当前鼠标）"},
                "never_steal_focus": {"type": "boolean", "default": False, "description": "严格零抢焦点模式：设为 true 时禁止对无 AX 自绘应用执行短暂焦点借用，无法纯后台操作时直接返回 REVIEW 暂缓"},
                "hid_idle_threshold_sec": {"type": "number", "default": 1.5, "description": "借用短暂焦点前要求 5 通道键鼠持续空闲的秒数（默认 1.5 秒）"},
                "permission_mode": {"type": "string", "enum": ["readonly", "standard", "full"], "default": "standard"},
            },
        },
    },
    {
        "name": "omni_dispatch_task",
        "description": "管家高层无感委托派活核心入口：传入一句自然语言目标 goal，默认自动无感分流（Web/门户/测试环境任务自动走 Tabbit 后台隔离标签页，0 抢鼠标、0 切标签、0 额外浏览器内存；原生桌面应用走 macOS 后台免抢 + 5 通道键鼠空闲门禁；默认静默 HUD 不弹屏打扰用户前端工作）。",
        "annotations": {"title": "向天枢无感委托派发任务", "readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
        "inputSchema": {
            "type": "object",
            "required": ["goal"],
            "properties": {
                "goal": {"type": "string", "description": "派发给天枢的自然语言任务目标，例如 '打开计算器算一下 128 乘以 256' 或 '登录测试环境查看告警页'"},
                "app": {"type": "string", "default": "", "description": "可选限定目标应用名（留空由天枢智能无感分流）"},
                "platform": {"type": "string", "default": "auto", "description": "执行通道：auto（默认智能分流 Web->tabbit 后台标签 / 原生->macos 后台）、tabbit、web、macos"},
                "model": {"type": "string", "default": "", "description": "可选覆盖视觉模型（默认使用高性价比冠军 gpt-6-luna）"},
                "max_rounds": {"type": "integer", "default": 8, "description": "最大视觉自主轮数 (1~25)"},
                "background_mode": {"type": "boolean", "default": True, "description": "默认 true（后台免抢模式，不影响用户当前前端键鼠与页面操作）"},
                "never_steal_focus": {"type": "boolean", "default": False, "description": "严格零抢焦点模式：设为 true 时禁止对无 AX 自绘应用执行任何短暂焦点租约"},
                "keep_browser_open": {"type": "boolean", "default": False, "description": "Web 后台任务结束后是否保留后台标签页供用户查看（默认 false 自动清理临时标签）"},
                "silent_hud": {"type": "boolean", "default": True, "description": "静默 HUD（默认 true，不在屏幕右下角弹出天枢悬浮气泡打扰用户）"},
                "hid_idle_threshold_sec": {"type": "number", "default": 1.5, "description": "非 AX 应用短暂归还租约要求的 5 通道键鼠空闲秒数"},
                "permission_mode": {"type": "string", "enum": ["readonly", "standard", "full"], "default": "standard"},
                "target_alias": {"type": "string", "default": "", "description": "可选远端共享靶机或桌面已保存节点别名/IP（如 lab-linux-01 / win-lab-01 / uos-lab-01 / harmony-wifi-01；无桌面 Linux 自动走 SSH 通道，有桌面机器自动保留 GUI 操控）"},
                "channel": {"type": "string", "enum": ["auto", "ssh", "gui"], "default": "auto", "description": "远程 Linux 执行通道：auto（默认无桌面/登录屏/CLI任务自动走 SSH，活跃桌面任务走 GUI）、ssh（强制 SSH 无头运维）、gui（强制图形桌面操控）"},
                "defer_if_locked": {"type": "boolean", "default": True, "description": "Mac 锁屏时：Web 任务自动切离屏无头 Chromium 直跑，纯原生桌面窗口任务默认自动挂入解锁续跑队列 (true)"},
                "resume_paused": {"type": "boolean", "default": False, "description": "从上次 REVIEW 暂停保留的浏览器标签页断点继续（例如人工填完验证码后设为 true 一键续跑）"},
                "async_mode": {"type": "boolean", "default": False, "description": "长耗时任务设为 true 立即返回 job_id，随后用 omni_steer_or_abort 查询或插话干预"},
            },
        },
    },
    {
        "name": "omni_steer_or_abort",
        "description": "管家与天枢执行中途自由交互：实时查询天枢当前执行进度/思考 (status)、中途插话改向而不中断重跑 (steer)、或立即急停正在执行的任务 (abort)。",
        "annotations": {"title": "任务状态查询、中途插话改向与急停", "readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
        "inputSchema": {
            "type": "object",
            "required": ["action"],
            "properties": {
                "action": {"type": "string", "enum": ["status", "steer", "abort"], "description": "status=查进度/异步结果, steer=中途追加/修改指令, abort=紧急停止"},
                "job_id": {"type": "string", "default": "", "description": "可选异步任务 job_id（查询 async_mode 派单结果时传入）"},
                "instruction": {"type": "string", "default": "", "description": "当 action='steer' 时传入的新指令，例如 '先切到密码认证再填账号'"},
            },
        },
    },
    {
        "name": "omni_ask_tianshu",
        "description": "向天枢多模态认知大脑提问（看屏诊断 / 查本地知识库环境与排障经验 / 系统状态问答）：默认静默返回结构化文本 (speak=false)，不抢占键鼠。",
        "annotations": {"title": "天枢看屏诊断与知识库问答", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True},
        "inputSchema": {
            "type": "object",
            "required": ["question"],
            "properties": {
                "question": {"type": "string", "description": "问题或看屏诊断请求，例如 '看下当前屏幕有没有报错' 或 '查下知识库里测试环境登录信息'"},
                "speak": {"type": "boolean", "default": False, "description": "是否同时用天枢拟人语音播报（Agent 间后台协同默认 false）"},
            },
        },
    },
    {
        "name": "omni_night_shift",
        "description": "天枢锁屏夜航与无人值守总控入口：下班锁屏前一键导出 Tabbit 已登录会话态保险箱 (save_auth_vault)、派发单点故障/验证码隔离的夜间批处理任务队列并生成晨报 (run_batch)、早起解锁后一键重放延迟的原生桌面任务 (replay_deferred)、以及管理公司共享 Windows/信创/鸿蒙远端靶机池 (register_target / list_targets)。",
        "annotations": {"title": "锁屏夜航、会话保险箱与远端靶机池", "readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
        "inputSchema": {
            "type": "object",
            "required": ["action"],
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "status",
                        "save_auth_vault",
                        "clear_auth_vault",
                        "keepalive_auth_vault",
                        "run_batch",
                        "replay_deferred",
                        "clear_deferred",
                        "list_targets",
                        "register_target",
                        "remove_target",
                    ],
                },
                "url_filter": {"type": "string", "default": "", "description": "save_auth_vault 时可选过滤域名/IP"},
                "ttl_hours": {"type": "number", "default": 16.0, "description": "会话保险箱有效小时数（默认 16 小时覆盖整夜）"},
                "tasks": {
                    "type": "array",
                    "description": "run_batch 时的夜间任务列表，每项为 {goal, app?, platform?, target_alias?, permission_mode?}",
                    "items": {"type": "object"},
                },
                "alias": {"type": "string", "default": "", "description": "远端靶机别名（如 win-lab-01）"},
                "platform": {"type": "string", "default": "windows", "description": "register_target 平台: windows | linux | harmonyos"},
                "ssh_target": {"type": "string", "default": "", "description": "SSH 地址，如 Administrator@10.x.x.x"},
                "ssh_port": {"type": "integer", "default": 22},
                "ssh_user": {"type": "string", "default": "Administrator"},
                "harmony_serial": {"type": "string", "default": "", "description": "鸿蒙无线 hdc 序列号 IP:5555"},
                "probe": {"type": "boolean", "default": False, "description": "list_targets / status 时是否实时探测在线延迟"},
            },
        },
    },
]


def _extract_local_ocr_from_png(png_path: Path, logical_size: str) -> List[Dict[str, Any]]:
    if str(SCRIPT_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPT_DIR))
    try:
        from protocol import FramePacket
        from stream_copilot import extract_ocr_boxes_from_frame

        png_b = png_path.read_bytes()
        lw, lh = [float(x) for x in (logical_size or "1280x800").split("x")]
        from PIL import Image
        import io

        with Image.open(io.BytesIO(png_b)) as im:
            pw, ph = im.size
        fp = FramePacket(
            timestamp_ms=1,
            image_bytes=png_b,
            mime_type="image/png",
            frame_w=pw,
            frame_h=ph,
            dhash64=1,
            logical_origin_x=0.0,
            logical_origin_y=0.0,
            logical_w=max(1.0, lw),
            logical_h=max(1.0, lh),
            scale_factor=round(pw / max(1.0, lw), 2),
        )
        boxes = extract_ocr_boxes_from_frame(fp)
        out: List[Dict[str, Any]] = []
        for b in boxes[:90]:
            txt = str(b.text or "").strip()
            if not txt:
                continue
            cx, cy = b.center
            out.append({
                "text": txt,
                "norm_1000": [int(round((cx / max(1.0, lw)) * 1000.0)), int(round((cy / max(1.0, lh)) * 1000.0))],
                "window_xy": [round(cx, 1), round(cy, 1)],
            })
        return out
    except Exception:
        return []


def execute_butler_tool(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    from local_confirm_gate import is_local_confirm_enabled, local_confirm_gate_status, sanitize_untrusted_mcp_args

    args, stripped_keys = sanitize_untrusted_mcp_args(dict(args or {}))
    cfg = _load_active_settings_safe()

    if name == "omni_doctor":
        plat = str(args.get("platform") or "macos")
        ping = _raw_daemon_rpc({"op": "ping"}, timeout_sec=3.0)
        doc = _raw_daemon_rpc({"op": "doctor", "platform": plat}, timeout_sec=8.0)
        wins = _raw_daemon_rpc({"op": "list-windows", "platform": plat}, timeout_sec=4.0)
        from vlm_adapters import probe_subscription_cli_backends

        out: Dict[str, Any] = {
            "ok": bool(doc.get("ok", True) and ping.get("ok", False)),
            "daemon_pid": ping.get("pid"),
            "daemon_dispatch_ms": ping.get("daemon_dispatch_ms"),
            "active_vlm_model": cfg.get("model", "gpt-6-luna"),
            "failover_vlm_model": "deepseek-v4.1-flash-1017",
            "endpoint": cfg.get("endpoint", ""),
            "permission_mode": _effective_permission_mode(None),
            "local_confirm_gate": local_confirm_gate_status(),
            "subscription_cli_backends": probe_subscription_cli_backends(),
            "accessibility_authorized": doc.get("accessibility_authorized"),
            "screen_recording_authorized": doc.get("screen_recording_authorized"),
            "window_count": len(wins.get("windows") or []),
            "visible_windows": [
                {"app": w.get("app_name") or w.get("app"), "title": str(w.get("title") or "")[:60], "bounds": w.get("bounds")}
                for w in (wins.get("windows") or [])[:15]
            ],
        }
        if bool(args.get("test_model_connectivity", False)):
            tm = _raw_daemon_rpc({
                "op": "test-model",
                "endpoint": cfg.get("endpoint"),
                "model": cfg.get("model", "gpt-6-luna"),
                "api_key_env": cfg.get("api_key_env", "OPENAI_API_KEY"),
            }, timeout_sec=15.0)
            out["vlm_connectivity"] = tm
        return out

    if name == "omni_observe":
        app = str(args.get("app") or "").strip()
        obs_plat = str(args.get("platform") or "macos").strip().lower()
        if obs_plat in ("", "auto"):
            obs_plat = "macos"
        bg = bool(args.get("background_mode", True))
        keep_snap = bool(args.get("keep_snapshot", False))
        max_nodes = max(1, min(160, int(args.get("max_nodes", 48))))
        tmp_dir = Path(tempfile.mkdtemp(prefix="omni_mcp_obs_"))
        try:
            ins = _raw_daemon_rpc({
                "op": "inspect",
                "platform": obs_plat,
                "app": app,
                "background_mode": bg,
                "max_nodes": max_nodes,
                "out_dir": str(tmp_dir),
            }, timeout_sec=15.0)
            if not ins.get("ok"):
                return ins
            ui_nodes: List[Dict[str, Any]] = []
            rep_p = tmp_dir / "inspect_report.json"
            if rep_p.exists():
                try:
                    ui_nodes = (json.loads(rep_p.read_text(encoding="utf-8")).get("ui_nodes") or [])[:max_nodes]
                except Exception:
                    ui_nodes = []
            ocr_items: List[Dict[str, Any]] = []
            snap_p = tmp_dir / "inspect_frame.png"
            if bool(args.get("include_ocr", True)) and snap_p.exists():
                ocr_items = _extract_local_ocr_from_png(snap_p, str(ins.get("logical_size") or "1280x800"))
            resolved_app_nm = str(ins.get("resolved_app", app) or "")
            som_badges = _assign_som_badges(
                ui_nodes,
                logical_size=str(ins.get("logical_size") or "1280x800"),
                app_key=resolved_app_nm,
                max_badges=48,
            )
            res_obs: Dict[str, Any] = {
                "ok": True,
                "resolved_app": resolved_app_nm,
                "frame_size": ins.get("frame_size"),
                "logical_size": ins.get("logical_size"),
                "capture_latency_ms": ins.get("capture_latency_ms"),
                "tree_latency_ms": ins.get("tree_latency_ms"),
                "ui_node_count": len(ui_nodes),
                "ui_nodes": ui_nodes,
                "som_badge_count": len(som_badges),
                "som_badges": som_badges,
                "ocr_count": len(ocr_items),
                "ocr_boxes": ocr_items,
            }
            if bool(args.get("show_diff", False)):
                from cua_hardening import AXTreeDiffTracker

                ls_s = str(ins.get("logical_size") or "1280x800")
                try:
                    lw_o, lh_o = [float(x) for x in ls_s.split("x", 1)]
                except Exception:
                    lw_o, lh_o = 1280.0, 800.0
                trk_key = f"{obs_plat}:{resolved_app_nm or '__default__'}"
                with _OBS_DIFF_TRACKER_LOCK:
                    trk = _OBS_DIFF_TRACKERS.get(trk_key)
                    if trk is None:
                        trk = AXTreeDiffTracker()
                        _OBS_DIFF_TRACKERS[trk_key] = trk
                    diff_pack = trk.format_observation(
                        ui_nodes,
                        scope_key=f"{trk_key}:{ls_s}",
                        show_diff=True,
                        logical_w=lw_o,
                        logical_h=lh_o,
                        limit=max_nodes,
                    )
                res_obs["ax_diff"] = diff_pack
            if keep_snap and snap_p.exists():
                keep_dir = Path.home() / ".cache" / "omni-ui-pilot" / "mcp_snapshots"
                keep_dir.mkdir(parents=True, exist_ok=True)
                dst = keep_dir / f"obs_{int(time.time() * 1000)}.png"
                shutil.copy2(snap_p, dst)
                res_obs["snapshot_uri"] = f"file://{dst}"
            return res_obs
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    if name == "omni_act_batch":
        eff_perm = _effective_permission_mode(args.get("permission_mode"))
        guide_only = bool(args.get("guide_only", False))
        raw_steps = list(args.get("steps") or [])
        if not raw_steps:
            return {"ok": False, "status": "FAIL", "verdict_reason": "empty_steps"}
        if len(raw_steps) > 12:
            return {"ok": False, "status": "FAIL", "verdict_reason": "max_12_steps_per_batch"}
        if eff_perm == "readonly" and not guide_only:
            for st in raw_steps:
                if str((st or {}).get("action") or "").lower() not in ("wait", "hover", "read_text", "assert_exists"):
                    return {
                        "ok": False,
                        "status": "REVIEW",
                        "verdict_reason": "READONLY_LOCK: 当前处于只读保护模式 (permission_mode=readonly)，已拦截键鼠写操作（可改设 guide_only=true 仅圈选指引）",
                    }
        act_app = str(args.get("app") or "")
        norm_steps: List[Dict[str, Any]] = []
        for idx, st in enumerate(raw_steps):
            st_d = dict(st or {})
            sel = dict(st_d.get("selector") or st_d.get("target") or {})
            if "som_id" in sel:
                sel = _resolve_som_selector(sel, app_name=act_app)
            if "norm_1000" in sel and isinstance(sel["norm_1000"], (list, tuple)) and len(sel["norm_1000"]) == 2:
                nx, ny = float(sel["norm_1000"][0]), float(sel["norm_1000"][1])
                sel = {"x": round(nx / 1000.0, 4), "y": round(ny / 1000.0, 4), "coord_space": "window_norm"}
            st_d["step_id"] = str(st_d.get("step_id") or f"STEP-{idx + 1:02d}")
            st_d["selector"] = sel
            st_d.setdefault("expected_change", "micro")
            norm_steps.append(st_d)

        act_plat = str(args.get("platform") or "macos").strip().lower()
        if act_plat in ("", "auto"):
            act_plat = "macos"
        act_bg = bool(args.get("background_mode", True))
        never_steal = bool(args.get("never_steal_focus", False))
        hid_thresh = float(args.get("hid_idle_threshold_sec", 1.5))
        hid_max_wait = float(args.get("hid_idle_max_wait_sec", 6.0))
        tmp_dir = Path(tempfile.mkdtemp(prefix="omni_mcp_act_"))
        try:
            rf = tmp_dir / "batch_recipe.json"
            rf.write_text(
                json.dumps({"name": "butler_act_batch", "target_app": act_app, "steps": norm_steps, "reobserve_assertions": []}, ensure_ascii=False),
                encoding="utf-8",
            )
            res_act = _raw_daemon_rpc({
                "op": "run-recipe",
                "platform": act_plat,
                "app": act_app,
                "recipe": str(rf),
                "out_dir": str(tmp_dir / "out"),
                "copilot_only": True,
                "no_html_report": True,
                "background_mode": act_bg,
                "never_steal_focus": never_steal,
                "teach_mode": guide_only,
                "local_confirm_interactive": is_local_confirm_enabled(),
                "hid_idle_threshold_sec": hid_thresh,
                "hid_idle_max_wait_sec": hid_max_wait,
                "permission_mode": eff_perm,
            }, timeout_sec=40.0)
            if isinstance(res_act, dict):
                if guide_only:
                    res_act["guide_only"] = True
                if stripped_keys:
                    res_act["sanitized_forbidden_keys"] = stripped_keys
            return res_act
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    if name == "omni_dispatch_task":
        goal = str(args.get("goal") or "").strip()
        if not goal:
            return {"ok": False, "status": "FAIL", "verdict_reason": "goal_required"}
        eff_perm = _effective_permission_mode(args.get("permission_mode"))
        req_channel = str(args.get("channel") or "auto").strip().lower()
        req_alias = str(args.get("target_alias") or "").strip()
        if eff_perm == "readonly" and not (req_channel == "ssh" and req_alias):
            return {
                "ok": False,
                "status": "REVIEW",
                "verdict_reason": "READONLY_LOCK: 只读模式下禁止派发 GUI 操控任务，请改用 omni_observe、omni_ask_tianshu 或指定 channel=ssh 对远程节点执行只读巡检",
            }
        bg_req = bool(args.get("background_mode", True))
        keep_open_arg = args["keep_browser_open"] if "keep_browser_open" in args else None
        route = resolve_butler_non_intrusive_route(
            goal=goal,
            app=str(args.get("app") or "").strip(),
            requested_platform=str(args.get("platform") or "auto"),
            background_mode=bg_req,
            keep_browser_open=keep_open_arg,
            kb_dir=str(cfg.get("kb_dir") or ""),
        )
        silent_hud = bool(args.get("silent_hud", True))
        cache_dir = Path.home() / ".cache" / "omni-ui-pilot"
        cache_dir.mkdir(parents=True, exist_ok=True)
        hud_target = cache_dir / ("butler_mcp_hud.json" if silent_hud else "pilot_hud.json")
        task_tag = f"omni-butler-{int(time.time() * 1000) % 1000000}-{uuid.uuid4().hex[:4]}"
        rpc_req: Dict[str, Any] = {
            "op": "copilot",
            "platform": route["platform"],
            "task_name": task_tag,
            "goal": goal,
            "app": route["app"],
            "backend": cfg.get("backend", "openai_compat"),
            "endpoint": cfg.get("endpoint", "https://api.openai.com/v1"),
            "model": str(args.get("model") or cfg.get("model") or "gpt-6-luna").strip(),
            "api_key_env": cfg.get("api_key_env", "OPENAI_API_KEY"),
            "kb_dir": cfg.get("kb_dir", ""),
            "max_rounds": max(1, min(25, int(args.get("max_rounds", 8)))),
            "background_mode": route["background_mode"],
            "never_steal_focus": bool(args.get("never_steal_focus", False)),
            "keep_browser_open": bool(route["keep_browser_open"]),
            "target_alias": str(args.get("target_alias") or "").strip(),
            "channel": str(args.get("channel") or "auto").strip().lower(),
            "defer_if_locked": bool(args.get("defer_if_locked", True)),
            "resume_paused": bool(args.get("resume_paused", False)),
            "hid_idle_threshold_sec": float(args.get("hid_idle_threshold_sec", 1.5)),
            "hid_idle_max_wait_sec": float(args.get("hid_idle_max_wait_sec", 6.0)),
            "hud_file": str(hud_target),
            "permission_mode": eff_perm,
            "local_confirm_interactive": is_local_confirm_enabled(),
            "stream_lines": True,
        }
        if not bool(args.get("async_mode", False)):
            sync_res = _raw_daemon_rpc(rpc_req, timeout_sec=120.0)
            if isinstance(sync_res, dict):
                sync_res["execution_route"] = route
                sync_res["silent_hud"] = silent_hud
            return sync_res

        job_id = f"job-{int(time.time())}-{uuid.uuid4().hex[:6]}"
        job_rec: Dict[str, Any] = {
            "ok": True,
            "job_id": job_id,
            "state": "RUNNING",
            "goal": goal,
            "app": rpc_req["app"],
            "platform": rpc_req["platform"],
            "execution_route": route,
            "silent_hud": silent_hud,
            "model": rpc_req["model"],
            "started_at": round(time.time(), 2),
        }
        with _ASYNC_JOBS_LOCK:
            _ASYNC_JOBS[job_id] = dict(job_rec)
        _persist_job(job_rec)

        def _bg_worker() -> None:
            try:
                fin = _raw_daemon_rpc(rpc_req, timeout_sec=180.0)
                done_rec = dict(job_rec, state="COMPLETED", finished_at=round(time.time(), 2), result=fin, status=fin.get("status"))
            except Exception as exc:
                done_rec = dict(job_rec, state="FAILED", finished_at=round(time.time(), 2), error=str(exc)[:200], status="ERROR")
            with _ASYNC_JOBS_LOCK:
                _ASYNC_JOBS[job_id] = done_rec
            _persist_job(done_rec)

        threading.Thread(target=_bg_worker, daemon=True).start()
        return job_rec

    if name == "omni_steer_or_abort":
        act = str(args.get("action") or "status").strip().lower()
        cache_dir = Path.home() / ".cache" / "omni-ui-pilot"
        cache_dir.mkdir(parents=True, exist_ok=True)
        steer_p = cache_dir / "steer.jsonl"
        hud_p = cache_dir / "pilot_hud.json"

        if act == "steer":
            instr = str(args.get("instruction") or "").strip()
            if not instr:
                return {"ok": False, "error": "instruction_required_for_steer"}
            ev = {"ts_ms": int(time.time() * 1000), "kind": "steer", "text": instr, "source": "butler_mcp"}
            with steer_p.open("a", encoding="utf-8") as f:
                f.write(json.dumps(ev, ensure_ascii=False) + "\n")
            return {"ok": True, "action": "steer", "delivered_instruction": instr}

        if act == "abort":
            ev = {"ts_ms": int(time.time() * 1000), "kind": "abort", "text": "STOP", "source": "butler_mcp"}
            with steer_p.open("a", encoding="utf-8") as f:
                f.write(json.dumps(ev, ensure_ascii=False) + "\n")
            stop_res = _raw_daemon_rpc({"op": "jarvis-stop"}, timeout_sec=4.0)
            return {"ok": True, "action": "abort", "daemon_ack": stop_res}

        # status
        hud_state: Dict[str, Any] = {}
        butler_hud_state: Dict[str, Any] = {}
        butler_hud_p = cache_dir / "butler_mcp_hud.json"
        if hud_p.exists():
            try:
                hud_state = json.loads(hud_p.read_text(encoding="utf-8"))
            except Exception:
                hud_state = {}
        if butler_hud_p.exists():
            try:
                butler_hud_state = json.loads(butler_hud_p.read_text(encoding="utf-8"))
            except Exception:
                butler_hud_state = {}
        out_st: Dict[str, Any] = {
            "ok": True,
            "action": "status",
            "butler_hud": butler_hud_state,
            "live_hud": hud_state,
        }
        try:
            from subgoal_chainer import load_paused_browser_session
            out_st["paused_browser_session"] = load_paused_browser_session()
        except Exception:
            out_st["paused_browser_session"] = None
        jid = str(args.get("job_id") or "").strip()
        if jid:
            out_st["job"] = _load_job(jid) or {"job_id": jid, "state": "NOT_FOUND"}
        return out_st

    if name == "omni_ask_tianshu":
        q = str(args.get("question") or "").strip()
        if not q:
            return {"ok": False, "error": "question_required"}
        speak = bool(args.get("speak", False))
        return _raw_daemon_rpc({
            "op": "jarvis-turn",
            "utterance": q,
            "speak": speak,
            "is_ptt": True,  # Authenticated local Butler IPC bypasses microphone voiceprint check
            "endpoint": cfg.get("endpoint", "https://api.openai.com/v1"),
            "model": cfg.get("model", "gpt-6-luna"),
            "api_key_env": cfg.get("api_key_env", "OPENAI_API_KEY"),
            "kb_dir": cfg.get("kb_dir", ""),
        }, timeout_sec=45.0)

    if name == "omni_night_shift":
        act_ns = str(args.get("action") or "status").strip().lower()
        eff_perm_ns = _effective_permission_mode(args.get("permission_mode"))
        if eff_perm_ns == "readonly" and act_ns in ("run_batch", "replay_deferred"):
            return {
                "ok": False,
                "status": "REVIEW",
                "verdict_reason": "READONLY_LOCK: 只读模式下禁止执行夜航批处理与解锁回放",
            }
        req_ns = dict(args, op="night-shift", action=act_ns)
        return _raw_daemon_rpc(req_ns, timeout_sec=300.0 if act_ns in ("run_batch", "replay_deferred") else 25.0)

    raise ValueError(f"Unknown tool: {name}")


# ---------------------------------------------------------------------------
# Dual-Framing MCP JSON-RPC 2.0 Stdio Transport (Newline JSON + Content-Length)
# ---------------------------------------------------------------------------

def _read_mcp_message(stdin_buf: Any) -> Tuple[Optional[Dict[str, Any]], str]:
    while True:
        first_line = stdin_buf.readline()
        if not first_line:
            return None, "newline"
        stripped = first_line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(b"content-length:"):
            length = int(stripped.split(b":", 1)[1].strip())
            while True:
                hdr_line = stdin_buf.readline()
                if not hdr_line or hdr_line in (b"\r\n", b"\n"):
                    break
            body = stdin_buf.read(length)
            return json.loads(body.decode("utf-8", errors="replace")), "content_length"
        return json.loads(stripped.decode("utf-8", errors="replace")), "newline"


def _write_mcp_message(stdout_buf: Any, msg: Dict[str, Any], framing: str) -> None:
    payload = json.dumps(msg, ensure_ascii=False).encode("utf-8")
    if framing == "content_length":
        stdout_buf.write(f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii") + payload)
    else:
        stdout_buf.write(payload + b"\n")
    stdout_buf.flush()


def handle_jsonrpc_request(req: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    method = str(req.get("method") or "")
    has_id = "id" in req
    req_id = req.get("id")
    params = req.get("params") if isinstance(req.get("params"), dict) else {}

    if not has_id or method.startswith("notifications/"):
        return None

    if method == "initialize":
        client_proto = str(params.get("protocolVersion") or "2024-11-05")
        supported = ("2024-11-05", "2025-03-26", "2025-06-18")
        proto = client_proto if client_proto in supported else "2024-11-05"
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": proto,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": (
                    "天枢 (Omni-UI-Pilot) 桌面执行副驾 MCP 服务：管家 Agent 可通过 omni_dispatch_task 一句话委托跨应用任务，"
                    "或用 omni_observe + omni_act_batch 进行 <140ms 细粒度屏幕感知与动作块连发，中途可用 omni_steer_or_abort 插话改向。"
                ),
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOL_DEFINITIONS}}

    if method == "tools/call":
        t_name = str(params.get("name") or "")
        t_args = params.get("arguments") or {}
        if isinstance(t_args, str):
            try:
                t_args = json.loads(t_args)
            except Exception:
                t_args = {}
        try:
            res_obj = execute_butler_tool(t_name, t_args if isinstance(t_args, dict) else {})
            txt_out, structured = _apply_headroom_cap(res_obj, t_name)
            is_err = not bool(res_obj.get("ok", True)) and res_obj.get("status") in ("ERROR", "FAIL")
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": txt_out}],
                    "structuredContent": structured,
                    "isError": is_err,
                },
            }
        except Exception as exc:
            # Guardrail P2-9: strip internal tracebacks from external JSON-RPC error payloads
            safe_msg = f"{type(exc).__name__}: {str(exc)[:240]}"
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"ok": False, "error": safe_msg}, ensure_ascii=False)}],
                    "structuredContent": {"ok": False, "error": safe_msg},
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def serve_stdio() -> int:
    while True:
        try:
            msg, framing = _read_mcp_message(sys.stdin.buffer)
            if msg is None:
                return 0
            resp = handle_jsonrpc_request(msg)
            if resp is not None:
                _write_mcp_message(sys.stdout.buffer, resp, framing)
        except Exception as exc:
            sys.stderr.write(f"[omni-mcp] protocol error: {type(exc).__name__}: {str(exc)[:160]}\n")
            sys.stderr.flush()


def _is_loopback_host(host: str) -> bool:
    h = (host or "").strip().lower().strip("[]")
    return h in ("127.0.0.1", "localhost", "::1")


def parse_http_bind(bind_spec: str) -> Tuple[str, int]:
    raw = (bind_spec or "127.0.0.1:8765").strip()
    if not raw:
        return "127.0.0.1", 8765
    if raw.startswith("["):
        # IPv6 bracket form: [::1]:8765
        if "]:" in raw:
            h, p_str = raw[1:].split("]:", 1)
            return h.strip(), int(p_str)
        return raw.strip("[]"), 8765
    if ":" in raw:
        h, p_str = raw.rsplit(":", 1)
        return (h.strip() or "127.0.0.1"), int(p_str)
    if raw.isdigit():
        return "127.0.0.1", int(raw)
    return raw, 8765


def create_mcp_http_server(
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    auth_token: Optional[str] = None,
    allow_remote_bind: bool = False,
) -> Tuple[Any, str]:
    """Create a stdlib ThreadingHTTPServer exposing `/mcp`, `/schema`, and `/health` with mandatory Bearer auth.

    Fail-Closed Bind Guard: refuses ANY non-loopback address unless BOTH `allow_remote_bind=True`
    AND an explicit strong `auth_token` (`len >= 24`) are supplied.
    """
    import hmac
    import secrets
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    eff_host = (host or "127.0.0.1").strip()
    explicit_tok = (auth_token if auth_token is not None else os.environ.get("OMNI_MCP_HTTP_TOKEN", "")).strip()
    if not _is_loopback_host(eff_host):
        if not allow_remote_bind:
            raise ValueError(
                f"E_NON_LOOPBACK_BIND_REFUSED: refusing to bind '{eff_host}' without --allow-remote-bind and strong Bearer token"
            )
        if len(explicit_tok) < 24:
            raise ValueError(
                "E_WEAK_REMOTE_AUTH_TOKEN: non-loopback HTTP MCP requires an explicit --auth-token / OMNI_MCP_HTTP_TOKEN (>=24 chars)"
            )
    eff_token = explicit_tok if explicit_tok else secrets.token_urlsafe(32)
    max_body_bytes = 1024 * 1024  # 1 MiB DoS cap

    class _McpHttpHandler(BaseHTTPRequestHandler):
        server_version = f"OmniUIPilotMCP/{SERVER_VERSION}"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # Silence default stdout/stderr access log spam to keep stdio/logs clean
            return

        def _send_json(self, code: int, payload: Any, extra_headers: Optional[Dict[str, str]] = None) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def _check_bearer_auth(self) -> bool:
            hdr = str(self.headers.get("Authorization") or "").strip()
            if not hdr.lower().startswith("bearer "):
                self._send_json(
                    401,
                    {"ok": False, "error": "unauthorized", "hint": "Supply Authorization: Bearer <token>"},
                    extra_headers={"WWW-Authenticate": 'Bearer realm="omni-ui-pilot-mcp"'},
                )
                return False
            supplied = hdr[7:].strip()
            if not supplied or not hmac.compare_digest(supplied, eff_token):
                self._send_json(
                    401,
                    {"ok": False, "error": "invalid_bearer_token"},
                    extra_headers={"WWW-Authenticate": 'Bearer realm="omni-ui-pilot-mcp"'},
                )
                return False
            return True

        def _check_loopback_host_header(self) -> bool:
            if not _is_loopback_host(eff_host):
                return True
            hdr_host = str(self.headers.get("Host") or "").strip().lower()
            if not hdr_host:
                return True
            host_only = hdr_host.split("]", 1)[0].lstrip("[") if hdr_host.startswith("[") else hdr_host.rsplit(":", 1)[0]
            if not _is_loopback_host(host_only):
                self._send_json(403, {"ok": False, "error": "dns_rebinding_host_rejected"})
                return False
            return True

        def do_GET(self) -> None:  # noqa: N802
            if not self._check_loopback_host_header():
                return
            path = (self.path or "/").split("?", 1)[0]
            if path == "/health":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "server": SERVER_NAME,
                        "version": SERVER_VERSION,
                        "protocolVersion": PROTOCOL_VERSION,
                        "transport": "http-bearer",
                        "tools_count": len(TOOL_DEFINITIONS),
                    },
                )
                return
            if path in ("/schema", "/tools"):
                if not self._check_bearer_auth():
                    return
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "server": SERVER_NAME,
                        "version": SERVER_VERSION,
                        "protocolVersion": PROTOCOL_VERSION,
                        "tools": TOOL_DEFINITIONS,
                    },
                )
                return
            self._send_json(404, {"ok": False, "error": f"not_found:{path}"})

        def do_POST(self) -> None:  # noqa: N802
            if not self._check_loopback_host_header():
                return
            path = (self.path or "/").split("?", 1)[0]
            if path not in ("/mcp", "/"):
                self._send_json(404, {"ok": False, "error": f"not_found:{path}"})
                return
            if not self._check_bearer_auth():
                return
            try:
                content_len = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                self._send_json(400, {"ok": False, "error": "invalid_content_length"})
                return
            if content_len <= 0:
                self._send_json(400, {"ok": False, "error": "empty_request_body"})
                return
            if content_len > max_body_bytes:
                self._send_json(413, {"ok": False, "error": "payload_too_large"})
                return
            body = self.rfile.read(content_len)
            try:
                parsed = json.loads(body.decode("utf-8"))
            except Exception:
                self._send_json(
                    400,
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
                )
                return

            if isinstance(parsed, list):
                out_list = []
                for item in parsed[:32]:
                    if isinstance(item, dict):
                        r = handle_jsonrpc_request(item)
                        if r is not None:
                            out_list.append(r)
                self._send_json(200, out_list)
                return
            if not isinstance(parsed, dict):
                self._send_json(
                    400,
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}},
                )
                return
            resp = handle_jsonrpc_request(parsed)
            if resp is None:
                self.send_response(204)
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
            self._send_json(200, resp)

    srv = ThreadingHTTPServer((eff_host, int(port)), _McpHttpHandler)
    return srv, eff_token


def serve_http(bind_spec: str, *, auth_token: Optional[str] = None, allow_remote_bind: bool = False) -> int:
    host, port = parse_http_bind(bind_spec)
    try:
        srv, tok = create_mcp_http_server(
            host=host,
            port=port,
            auth_token=auth_token,
            allow_remote_bind=allow_remote_bind,
        )
    except ValueError as exc:
        sys.stderr.write(f"[omni-mcp] {exc}\n")
        return 2
    actual_port = srv.server_address[1]
    auto_note = "" if (auth_token or os.environ.get("OMNI_MCP_HTTP_TOKEN", "").strip()) else f" | generated_token={tok}"
    sys.stderr.write(
        f"[omni-mcp] HTTP+Bearer MCP listening on http://{host}:{actual_port}/mcp (GET /health, GET /schema){auto_note}\n"
    )
    sys.stderr.flush()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


def print_client_config(client: str) -> int:
    py_bin = sys.executable
    script_p = str(Path(__file__).resolve())
    snippet = {
        "mcpServers": {
            "omni-ui-pilot": {
                "command": py_bin,
                "args": [script_p],
            }
        }
    }
    if client == "http":
        http_cfg = {
            "mcpServers": {
                "omni-ui-pilot-http": {
                    "url": "http://127.0.0.1:8765/mcp",
                    "headers": {
                        "Authorization": "Bearer ${OMNI_MCP_HTTP_TOKEN}",
                    },
                }
            },
            "start_command": f'OMNI_MCP_HTTP_TOKEN="$(openssl rand -hex 24)" {py_bin} {script_p} --http 127.0.0.1:8765',
        }
        print(json.dumps(http_cfg, ensure_ascii=False, indent=2))
    elif client == "codex":
        print(f'[mcp_servers.omni_ui_pilot]\ncommand = "{py_bin}"\nargs = ["{script_p}"]')
    else:
        print(json.dumps(snippet, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Tianshu (Omni-UI-Pilot) Butler Agent MCP Server & CLI Dispatch Bridge")
    ap.add_argument("--doctor", action="store_true", help="Check warm daemon & active VLM status")
    ap.add_argument(
        "--print-client-config",
        choices=["antigravity", "claude", "cursor", "qoder", "codex", "http"],
        help="Print MCP host configuration snippet",
    )
    ap.add_argument(
        "--connect",
        choices=["claude", "cursor", "codex", "antigravity", "qoder", "all", "status"],
        help="One-command auto-registration into AI client MCP config (with .bak backup)",
    )
    ap.add_argument("--transport", choices=["stdio", "http"], default="stdio", help="Transport for --connect (default: stdio)")
    ap.add_argument("--dry-run", action="store_true", help="Preview --connect changes without writing disk")
    ap.add_argument("--disconnect", action="store_true", help="Remove omni-ui-pilot from target client when using --connect")
    ap.add_argument("--call", metavar="TOOL_NAME", help="Directly invoke a Butler tool from CLI (<35ms warm RPC)")
    ap.add_argument("--args", default="{}", help="JSON string of tool arguments when using --call")
    ap.add_argument(
        "--http",
        nargs="?",
        const="127.0.0.1:8765",
        metavar="HOST:PORT",
        help="Serve MCP over localhost HTTP with mandatory Bearer auth (default: 127.0.0.1:8765)",
    )
    ap.add_argument("--auth-token", default=None, help="Explicit Bearer token for --http (or set OMNI_MCP_HTTP_TOKEN)")
    ap.add_argument(
        "--allow-remote-bind",
        action="store_true",
        help="Explicitly allow non-loopback HTTP bind (requires explicit --auth-token >= 24 chars)",
    )
    ns = ap.parse_args()

    if ns.print_client_config:
        return print_client_config(ns.print_client_config)
    if ns.connect:
        from mcp_connect import connect_mcp_client, list_all_client_registrations

        res_c = (
            list_all_client_registrations()
            if ns.connect == "status"
            else connect_mcp_client(
                ns.connect,
                transport=ns.transport,
                dry_run=bool(ns.dry_run),
                disconnect=bool(ns.disconnect),
            )
        )
        print(json.dumps(res_c, ensure_ascii=False, indent=2))
        return 0 if res_c.get("ok") else 1
    if ns.doctor:
        out = execute_butler_tool("omni_doctor", {"test_model_connectivity": False})
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0 if out.get("ok") else 1
    if ns.call:
        parsed_args = json.loads(ns.args) if ns.args else {}
        out = execute_butler_tool(ns.call, parsed_args)
        txt, _ = _apply_headroom_cap(out, ns.call)
        print(txt)
        return 0 if out.get("ok", True) else 1
    if ns.http:
        return serve_http(ns.http, auth_token=ns.auth_token, allow_remote_bind=bool(ns.allow_remote_bind))
    return serve_stdio()


if __name__ == "__main__":
    raise SystemExit(main())
