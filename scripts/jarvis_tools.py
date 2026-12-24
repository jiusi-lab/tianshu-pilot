#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""J.A.R.V.I.S. Native OS, Visual Creation, File, Web & Safe Shell Super-Toolset (`jarvis_tools.py`).

Grants J.A.R.V.I.S. real, grounded, fail-closed macOS/desktop superpowers callable via standard
OpenAI `tools` function-calling inside `jarvis_brain.py`:
  1. `generate_image`        — AI image generation via user's configured OpenAI-compatible gateway
                               `/v1/images/generations` (auto-discovers image models like
                               gpt-image-2 / gemini-nano-banana-3 / qwen-image-3.0 / dall-e-3),
                               saves PNG to `~/Desktop/Jarvis_Creations/` and opens on screen.
  2. `render_visual_canvas`  — Instant bespoke SVG vector art / architecture diagrams / interactive
                               HTML5 Canvas / charts saved and opened live on screen.
  3. `macos_system_control`  — Safe parameterized macOS system control (volume, dark mode, battery &
                               RAM/CPU/disk stats, open app/URL, notification, countdown timer,
                               clean screenshot save, running apps).
  4. `clipboard_tool`        — Read (secret-redacted) and write macOS clipboard (`pbpaste`/`pbcopy`).
  5. `file_tool`             — Safe workspace file listing, reading, searching, writing, Finder reveal
                               with strict credential-path denylist & system-dir write lock.
  6. `notes_and_reminders`   — Create Apple Notes / Reminders (with automatic Markdown/timer fallback).
  7. `web_fetch_and_search`  — Current local date/time, live DuckDuckGo web search, and clean webpage
                               Markdown fetch (Lightpanda-first, urllib fallback, SSRF-guarded).
  8. `run_shell_command`     — 3-layer guarded terminal execution (Hard Disaster Denylist ->
                               permission_mode allowlist/Jev gate -> secret-redacted headroom).
  9. `kb_search`             — Zero-RAM SQLite FTS5 Obsidian/Markdown knowledge base lookup.
 10. `screen_inspect`        — On-demand RAM screen capture + privacy-masked OCR inspection.
 11. `desktop_ui_action`     — Full GUI computer-use bridge into `omni_daemon` copilot.
 12. `proactive_watch`       — Create/list/cancel zero-Token background screen sentinel watches.
 13. `qa_enterprise_skill`   — Pluggable bridge to locally installed workflow / issue-tracker QA skills
                               (configured via `OMNI_WORKFLOW_SKILL` / `OMNI_ISSUE_SKILL` env vars or
                               sibling skill discovery, with strict `readonly` mutation protection).
"""

from __future__ import annotations

import base64
import datetime
import html as html_lib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

CREATIONS_DIR_NAME = "Jarvis_Creations"

# Hard denylist for sensitive credential files — NEVER read or write even in `full` mode.
_SECRET_PATH_PATTERNS = (
    ".credentials.yaml",
    ".claude.json",
    ".codex/auth.json",
    ".gemini/oauth_creds.json",
    ".config/omni-ui-pilot/.api_key",
    ".config/typesafe/api_key",
    "/.ssh/",
    "id_rsa",
    "id_ed25519",
    ".aws/credentials",
    ".netrc",
    "keychain",
)

# System directories forbidden for direct file writes
_FORBIDDEN_WRITE_PREFIXES = (
    "/System",
    "/usr",
    "/bin",
    "/sbin",
    "/Library",
    "/Applications",
    "/private/etc",
    "/etc",
)

# Hard disaster shell patterns — ALWAYS blocked regardless of permission_mode!
_HARD_DISASTER_SHELL_RES = (
    re.compile(r"\brm\s+-[a-zA-Z]*[rf][a-zA-Z]*\s+(?:/|~|\$HOME|\*|\.\.)", re.I),
    re.compile(r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f|\brm\s+-[a-zA-Z]*f[a-zA-Z]*r", re.I),
    re.compile(r"\b(?:mkfs|fdisk|diskutil\s+erase|dd\s+if=|shutdown|reboot|halt|poweroff)\b", re.I),
    re.compile(r"\b(?:sudo|su\s+-|doas)\b", re.I),
    re.compile(r"\bchmod\s+-R\s+777\s+/", re.I),
    re.compile(r"\b(?:curl|wget)\b[^|]*\|\s*(?:sh|bash|zsh|python)", re.I),
    re.compile(r"\bgit\s+reset\s+--hard\b|\bgit\s+clean\s+-[a-zA-Z]*f[a-zA-Z]*x", re.I),
    re.compile(r"\b(?:drop\s+table|drop\s+database|truncate\s+table)\b", re.I),
    re.compile(r"(?:\.credentials\.yaml|\.claude\.json|oauth_creds\.json|\.api_key|id_rsa|id_ed25519)", re.I),
)

# Read-only safe shell prefixes allowed in `readonly` mode (and fast-passed without Jev in `standard` mode)
_READONLY_SHELL_PREFIXES = (
    "ls", "pwd", "date", "uptime", "df", "du", "ps", "lsof", "ifconfig", "networksetup",
    "whoami", "uname", "sw_vers", "pmset", "sysctl", "vm_stat", "wc", "head", "tail",
    "rg", "grep", "find", "stat", "file", "which", "echo", "cal", "ping", "dig", "nslookup",
    "git status", "git log", "git branch", "git diff", "git rev-parse", "git show",
)

# Preferred OpenAI `/v1/images/generations` models first (fastest & highest protocol compatibility!)
_PREFERRED_IMAGE_MODELS = (
    "gpt-image-2",
    "gpt-image-1",
    "dall-e-3",
    "flux",
    "qwen-image-3.0-pro",
    "qwen-image-3.0",
    "gemini-nano-banana-3",
    "gemini-2.5-flash-image",
    "gemini-nano-banana-2.1",
    "wan2.7-image",
    "hy-image-v3.5-preview",
)

_IMAGE_MODEL_CACHE: Dict[str, Tuple[float, List[str]]] = {}
_WORKING_IMAGE_MODEL_CACHE: Dict[str, str] = {}


def _redact_secrets(text: str) -> str:
    s = str(text or "")
    s = re.sub(r"\bsk-[A-Za-z0-9_\-]{16,}\b", "sk-***REDACTED***", s)
    s = re.sub(r"\bts_[A-Za-z0-9_\-]{14,}\b", "ts_***REDACTED***", s)
    s = re.sub(r"(?i)(Bearer\s+)[A-Za-z0-9_\-\.]{16,}", r"\1***REDACTED***", s)
    s = re.sub(r"(?i)((?:api[_-]?key|password|passwd|secret|token)\s*[:=]\s*['\"]?)([^\s'\",;]{6,})", r"\1***REDACTED***", s)
    return s


def _is_secret_path(path_str: str) -> bool:
    norm = str(path_str or "").replace("\\", "/").lower()
    if any(p in norm for p in _SECRET_PATH_PATTERNS):
        return True
    name = Path(norm).name
    if name in (".env", ".env.local", ".env.production", "credentials.json", "secrets.yaml", "secrets.yml"):
        return True
    return False


def _creations_dir() -> Path:
    desk = Path.home() / "Desktop"
    base = (desk / CREATIONS_DIR_NAME) if desk.exists() else (Path.home() / ".cache" / "omni-ui-pilot" / "creations")
    base.mkdir(parents=True, exist_ok=True)
    return base


def _safe_slug(title: str, default: str = "creation") -> str:
    raw = re.sub(r"[^\w\u4e00-\u9fff\-]+", "_", str(title or "").strip()).strip("_")
    return (raw[:36] if raw else default)


def _open_local_path(path: Path) -> bool:
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        if sys.platform.startswith("linux") and shutil.which("xdg-open"):
            subprocess.Popen(["xdg-open", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
    except Exception:
        pass
    return False


def _discover_gateway_image_models(endpoint: str, api_key: str, timeout_sec: float = 4.0) -> List[str]:
    if not endpoint:
        return []
    now = time.time()
    cached = _IMAGE_MODEL_CACHE.get(endpoint)
    if cached and (now - cached[0]) < 300.0:
        return list(cached[1])
    try:
        from stream_copilot import _urlopen_lan_safe, normalize_openai_endpoints

        _, models_ep = normalize_openai_endpoints(endpoint)
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        req = urllib.request.Request(models_ep, headers=headers, method="GET")
        with _urlopen_lan_safe(req, timeout=timeout_sec) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        all_ids = [str(m.get("id") or "") for m in (data.get("data") or []) if isinstance(m, dict)]
        img_ids = [
            i for i in all_ids
            if any(k in i.lower() for k in ("image", "banana", "dall", "flux", "kolors", "cogview", "t2i"))
            and not any(v in i.lower() for v in ("video", "t2v", "i2v", "r2v"))
        ]
        # Rank preferred models first
        ranked: List[str] = []
        for pref in _PREFERRED_IMAGE_MODELS:
            for mid in img_ids:
                if mid.lower() == pref or pref in mid.lower():
                    if mid not in ranked:
                        ranked.append(mid)
        for mid in img_ids:
            if mid not in ranked:
                ranked.append(mid)
        _IMAGE_MODEL_CACHE[endpoint] = (now, ranked)
        return ranked
    except Exception:
        return []


def _tool_generate_image(args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    prompt = str(args.get("prompt") or "").strip()
    if not prompt:
        return {"ok": False, "error": "missing_prompt"}
    style = str(args.get("style") or "").strip()
    full_prompt = f"{prompt}, {style}" if style else prompt
    size = str(args.get("size") or "1024x1024").strip()
    if size not in ("1024x1024", "1024x1792", "1792x1024", "512x512"):
        size = "1024x1024"
    open_after = bool(args.get("open_after", True))

    endpoint = str(os.environ.get("OMNI_IMAGE_ENDPOINT") or ctx.get("endpoint") or "").strip()
    api_key = str(os.environ.get("OMNI_IMAGE_API_KEY") or ctx.get("api_key") or "").strip()
    if not endpoint:
        return {
            "ok": False,
            "error": "no_endpoint_configured",
            "fallback_hint": "请改用 render_visual_canvas 工具生成高质量 SVG/HTML 可视化图像并在屏幕打开。",
        }

    from stream_copilot import _urlopen_lan_safe, normalize_openai_endpoints

    chat_ep, _ = normalize_openai_endpoints(endpoint)
    base = chat_ep.rsplit("/chat/completions", 1)[0]
    img_ep = endpoint if "/images/generations" in endpoint else f"{base}/images/generations"

    override_model = str(os.environ.get("OMNI_IMAGE_MODEL") or "").strip()
    candidates: List[str] = []
    if override_model:
        candidates.append(override_model)
    cached_ok = _WORKING_IMAGE_MODEL_CACHE.get(endpoint)
    if cached_ok and cached_ok not in candidates:
        candidates.append(cached_ok)
    for m in _discover_gateway_image_models(endpoint, api_key):
        if m not in candidates:
            candidates.append(m)
    # Try reliable OpenAI-compat models if /models listing wasn't exposed
    if not candidates:
        candidates = ["gpt-image-2", "gpt-image-1", "dall-e-3"]

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    last_err = ""
    for mdl in candidates[:3]:
        body = json.dumps({"model": mdl, "prompt": full_prompt, "size": size, "n": 1}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(img_ep, data=body, headers=headers, method="POST")
        try:
            with _urlopen_lan_safe(req, timeout=35.0) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            items = data.get("data") or []
            if not items or not isinstance(items[0], dict):
                last_err = "empty_image_response"
                continue
            item = items[0]
            img_bytes = b""
            if item.get("b64_json"):
                img_bytes = base64.b64decode(str(item["b64_json"]))
            elif item.get("url"):
                u = str(item["url"]).strip()
                if u.startswith(("http://", "https://")):
                    with _urlopen_lan_safe(urllib.request.Request(u), timeout=25.0) as ir:
                        img_bytes = ir.read()
            if len(img_bytes) < 512:
                last_err = "invalid_image_bytes"
                continue
            _WORKING_IMAGE_MODEL_CACHE[endpoint] = mdl
            ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            slug = _safe_slug(prompt[:24], "image")
            out_path = _creations_dir() / f"{ts}_{slug}.png"
            out_path.write_bytes(img_bytes)
            opened = _open_local_path(out_path) if open_after else False
            return {
                "ok": True,
                "model_used": mdl,
                "file_path": str(out_path),
                "bytes": len(img_bytes),
                "opened_on_screen": opened,
                "summary": f"已用 {mdl} 生成图片并保存到 {out_path.name}" + ("，已在屏幕打开。" if opened else "。"),
            }
        except urllib.error.HTTPError as he:
            err_body = he.read().decode("utf-8", errors="replace")[:180]
            last_err = f"HTTP {he.code}: {err_body}"
            if he.code == 400 and any(k in err_body.lower() for k in ("safety", "policy", "rejected", "copyright")):
                return {
                    "ok": False,
                    "error": last_err,
                    "fallback_hint": "生图接口拦截了版权/敏感词，请改用不含版权商标词的通用视觉描述重试 generate_image，或立刻改用 render_visual_canvas 输出精致简洁的 SVG 并在屏幕打开。",
                }
            continue
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {str(exc)[:120]}"
            continue

    return {
        "ok": False,
        "error": last_err or "image_generation_unavailable",
        "fallback_hint": "图像生成接口暂不可用，请立刻改用 render_visual_canvas 工具用精致分层 SVG 或 HTML5 Canvas 绘制并在屏幕打开，绝不要回答画不了。",
    }


def _tool_render_visual_canvas(args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    title = str(args.get("title") or "Jarvis_Canvas").strip()
    kind = str(args.get("kind") or "svg").strip().lower()
    code = str(args.get("code") or "").strip()
    open_after = bool(args.get("open_after", True))
    if not code:
        return {"ok": False, "error": "empty_canvas_code"}
    if kind not in ("svg", "html"):
        kind = "svg" if "<svg" in code.lower() else "html"

    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    slug = _safe_slug(title, "canvas")
    out_dir = _creations_dir()

    if kind == "svg":
        svg_path = out_dir / f"{ts}_{slug}.svg"
        svg_path.write_text(code, encoding="utf-8")
        # Wrap SVG in a sleek full-viewport optical frame HTML so macOS opens it crisp & centered!
        html_path = out_dir / f"{ts}_{slug}.html"
        safe_title = html_lib.escape(title)
        wrapped = (
            "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
            f"<title>{safe_title} · TIANSHU Canvas</title>"
            "<style>html,body{margin:0;width:100%;height:100%;display:grid;place-items:center;"
            "background:radial-gradient(circle at 30% 20%,#111c33,#070c17);font-family:-apple-system,'PingFang SC',sans-serif;}"
            ".card{padding:24px;border-radius:18px;background:rgba(255,255,255,0.04);border:1px solid rgba(148,214,255,0.22);"
            "box-shadow:0 24px 60px rgba(0,0,0,0.45);max-width:92vw;max-height:90vh;display:flex;flex-direction:column;align-items:center;gap:12px}"
            ".cap{color:#bae6fd;font-size:13px;letter-spacing:0.06em;font-weight:600}"
            "svg{max-width:84vw;max-height:78vh;height:auto;border-radius:12px}</style></head>"
            f"<body><div class='card'><div class='cap'>TIANSHU · {safe_title}</div>{code}</div></body></html>"
        )
        html_path.write_text(wrapped, encoding="utf-8")
        opened = _open_local_path(html_path) if open_after else False
        return {
            "ok": True,
            "kind": "svg",
            "svg_path": str(svg_path),
            "html_path": str(html_path),
            "opened_on_screen": opened,
            "summary": f"已绘制矢量图「{title}」并保存到 {html_path.name}" + ("，已在屏幕打开。" if opened else "。"),
        }

    html_path = out_dir / f"{ts}_{slug}.html"
    html_path.write_text(code, encoding="utf-8")
    opened = _open_local_path(html_path) if open_after else False
    return {
        "ok": True,
        "kind": "html",
        "html_path": str(html_path),
        "opened_on_screen": opened,
        "summary": f"已生成交互可视化页面「{title}」并保存到 {html_path.name}" + ("，已在屏幕打开。" if opened else "。"),
    }


def _schedule_jarvis_timer(seconds: int, message: str) -> None:
    def _fire() -> None:
        time.sleep(seconds)
        msg_clean = message or "定时时间到了"
        if sys.platform == "darwin":
            try:
                subprocess.run(
                    [
                        "osascript",
                        "-e",
                        "on run argv\ndisplay notification (item 1 of argv) with title \"天枢 · TIANSHU 提醒\" sound name \"Glass\"\nend run",
                        msg_clean,
                    ],
                    capture_output=True,
                    timeout=5,
                    check=False,
                )
            except Exception:
                pass
        try:
            from jarvis_brain import write_jarvis_hud_state
            from jarvis_tts import get_jarvis_speaker

            spoken = f"时间到了，提醒你：{msg_clean}"
            write_jarvis_hud_state(state="speaking", kicker="TIANSHU · REMINDER", text=spoken, sub="定时提醒已触发", route="TIMER")
            get_jarvis_speaker().speak_async(
                spoken,
                on_done=lambda _ok: write_jarvis_hud_state(state="idle", kicker="TIANSHU · STANDBY", text="", sub="", route="IDLE"),
            )
        except Exception:
            pass

    threading.Thread(target=_fire, name=f"jarvis-timer-{int(time.time())}", daemon=True).start()


def _tool_macos_system_control(args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    action = str(args.get("action") or "").strip().lower()
    val = str(args.get("value") or "").strip()
    perm_mode = str(ctx.get("permission_mode") or "standard").strip().lower()

    mutating_actions = {
        "volume_set", "mute", "unmute", "dark_mode_on", "dark_mode_off", "dark_mode_toggle",
        "open_app", "open_url", "notify", "set_timer", "screenshot_save", "sleep_display",
    }
    if perm_mode == "readonly" and action in mutating_actions:
        return {"ok": False, "error": "blocked_by_readonly_mode", "summary": "当前处于「仅可查看」模式，已拦截系统改动动作。"}

    if action == "system_stats" or action == "battery_status":
        out: Dict[str, Any] = {"ok": True, "os": f"{platform.system()} {platform.release()}", "arch": platform.machine()}
        try:
            du = shutil.disk_usage(str(Path.home()))
            out["disk_free_gb"] = round(du.free / (1024 ** 3), 1)
            out["disk_total_gb"] = round(du.total / (1024 ** 3), 1)
        except Exception:
            pass
        if sys.platform == "darwin":
            try:
                r = subprocess.run(["pmset", "-g", "batt"], capture_output=True, text=True, timeout=3, check=False)
                out["battery"] = " ".join((r.stdout or "").splitlines()[1:]).strip()
            except Exception:
                pass
            try:
                r = subprocess.run(["uptime"], capture_output=True, text=True, timeout=3, check=False)
                out["uptime"] = (r.stdout or "").strip()
            except Exception:
                pass
            try:
                r = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=3, check=False)
                txt = r.stdout or ""
                m_pg = re.search(r"page size of (\d+) bytes", txt)
                pg = int(m_pg.group(1)) if m_pg else 16384
                free_p = sum(int(m.group(1)) for k in ("Pages free", "Pages speculative", "Pages purgeable") for m in [re.search(rf"{k}:\s+(\d+)", txt)] if m)
                out["ram_available_gb"] = round((free_p * pg) / (1024 ** 3), 2)
            except Exception:
                pass
        return out

    if sys.platform != "darwin":
        return {"ok": False, "error": f"action_{action}_requires_macos"}

    if action == "volume_get":
        r = subprocess.run(["osascript", "-e", "output volume of (get volume settings)"], capture_output=True, text=True, timeout=4, check=False)
        return {"ok": r.returncode == 0, "volume": (r.stdout or "").strip()}
    if action == "volume_set":
        m = re.search(r"\d+", val)
        lvl = max(0, min(100, int(m.group(0)) if m else 50))
        r = subprocess.run(["osascript", "-e", f"set volume output volume {lvl}"], capture_output=True, text=True, timeout=4, check=False)
        return {"ok": r.returncode == 0, "volume": lvl, "summary": f"已将系统音量调至 {lvl}%。"}
    if action in ("mute", "unmute"):
        flag = "true" if action == "mute" else "false"
        r = subprocess.run(["osascript", "-e", f"set volume output muted {flag}"], capture_output=True, text=True, timeout=4, check=False)
        return {"ok": r.returncode == 0, "muted": action == "mute", "summary": "已静音。" if action == "mute" else "已取消静音。"}
    if action in ("dark_mode_on", "dark_mode_off", "dark_mode_toggle"):
        expr = "true" if action == "dark_mode_on" else ("false" if action == "dark_mode_off" else "not dark mode")
        r = subprocess.run(
            ["osascript", "-e", f'tell application "System Events" to tell appearance preferences to set dark mode to {expr}'],
            capture_output=True, text=True, timeout=5, check=False,
        )
        return {"ok": r.returncode == 0, "action": action, "summary": "已切换 macOS 深浅色外观。"}
    if action == "open_app":
        if not val:
            return {"ok": False, "error": "missing_app_name"}
        r = subprocess.run(["open", "-a", val], capture_output=True, text=True, timeout=6, check=False)
        return {"ok": r.returncode == 0, "app": val, "error": (r.stderr or "").strip()[:120]}
    if action == "open_url":
        if not val.startswith(("http://", "https://")):
            return {"ok": False, "error": "url_must_start_with_http_or_https"}
        r = subprocess.run(["open", val], capture_output=True, text=True, timeout=6, check=False)
        return {"ok": r.returncode == 0, "url": val}
    if action == "list_running_apps":
        r = subprocess.run(
            ["osascript", "-e", 'tell application "System Events" to get name of every process whose background only is false'],
            capture_output=True, text=True, timeout=5, check=False,
        )
        apps = [a.strip() for a in (r.stdout or "").split(",") if a.strip()]
        return {"ok": r.returncode == 0, "apps": apps[:30]}
    if action == "notify":
        msg = val or "来自天枢（TIANSHU）的通知"
        r = subprocess.run(
            ["osascript", "-e", 'on run argv\ndisplay notification (item 1 of argv) with title "天枢 · TIANSHU" sound name "Glass"\nend run', msg],
            capture_output=True, text=True, timeout=5, check=False,
        )
        return {"ok": r.returncode == 0, "message": msg}
    if action == "set_timer":
        # Format: "<seconds>|<message>" or just "<seconds>"
        parts = val.split("|", 1)
        m = re.search(r"\d+", parts[0])
        sec = max(5, min(86400, int(m.group(0)) if m else 60))
        note = parts[1].strip() if len(parts) > 1 and parts[1].strip() else "定时提醒"
        _schedule_jarvis_timer(sec, note)
        human = f"{sec // 60} 分钟" if sec >= 60 and sec % 60 == 0 else f"{sec} 秒"
        return {"ok": True, "seconds": sec, "message": note, "summary": f"已设好 {human} 后的提醒「{note}」，到点我会语音和通知提醒你。"}
    if action == "screenshot_save":
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        out_p = _creations_dir() / f"screenshot_{ts}.png"
        r = subprocess.run(["screencapture", "-x", str(out_p)], capture_output=True, text=True, timeout=8, check=False)
        if r.returncode == 0 and out_p.exists():
            _open_local_path(out_p)
            return {"ok": True, "file_path": str(out_p), "summary": f"已截屏保存到 {out_p.name} 并打开预览。"}
        return {"ok": False, "error": (r.stderr or "screencapture_failed").strip()[:120]}
    if action == "sleep_display":
        r = subprocess.run(["pmset", "displaysleepnow"], capture_output=True, text=True, timeout=4, check=False)
        return {"ok": r.returncode == 0, "summary": "已熄灭屏幕。"}

    return {"ok": False, "error": f"unsupported_system_action:{action}"}


def _tool_clipboard(args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    action = str(args.get("action") or "read").strip().lower()
    perm_mode = str(ctx.get("permission_mode") or "standard").strip().lower()
    if sys.platform != "darwin":
        return {"ok": False, "error": "clipboard_requires_macos"}
    if action == "read":
        r = subprocess.run(["pbpaste"], capture_output=True, text=True, timeout=3, check=False)
        content = _redact_secrets((r.stdout or "")[:4000])
        return {"ok": r.returncode == 0, "length": len(content), "text": content}
    if action == "write":
        if perm_mode == "readonly":
            return {"ok": False, "error": "blocked_by_readonly_mode"}
        txt = str(args.get("text") or "")
        r = subprocess.run(["pbcopy"], input=txt, text=True, capture_output=True, timeout=3, check=False)
        return {"ok": r.returncode == 0, "written_chars": len(txt), "summary": "已写入系统剪贴板。"}
    return {"ok": False, "error": f"unsupported_clipboard_action:{action}"}


def _tool_file(args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    action = str(args.get("action") or "list_dir").strip().lower()
    raw_path = str(args.get("path") or "~/Desktop").strip()
    perm_mode = str(ctx.get("permission_mode") or "standard").strip().lower()
    p = Path(os.path.expanduser(raw_path)).resolve()

    if _is_secret_path(str(p)):
        return {"ok": False, "error": "blocked_secret_credential_path"}

    if action == "list_dir":
        if not p.exists() or not p.is_dir():
            return {"ok": False, "error": f"not_a_directory:{p}"}
        entries = []
        for child in sorted(p.iterdir(), key=lambda x: x.stat().st_mtime if x.exists() else 0, reverse=True)[:40]:
            if child.name.startswith("."):
                continue
            try:
                st = child.stat()
                entries.append({
                    "name": child.name,
                    "type": "dir" if child.is_dir() else "file",
                    "size_kb": round(st.st_size / 1024.0, 1),
                    "mtime": datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
                })
            except OSError:
                continue
        return {"ok": True, "path": str(p), "count": len(entries), "entries": entries}

    if action == "read_file":
        if not p.exists() or not p.is_file():
            return {"ok": False, "error": f"file_not_found:{p}"}
        max_lines = max(10, min(200, int(args.get("max_lines") or 100)))
        try:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
            snippet = "\n".join(lines[:max_lines])[:4000]
            return {"ok": True, "path": str(p), "total_lines": len(lines), "content": _redact_secrets(snippet)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:120]}

    if action == "search_files":
        q = str(args.get("query") or "").strip().lower()
        if not q or not p.exists():
            return {"ok": False, "error": "missing_query_or_path"}
        matches = []
        for root, dirs, files in os.walk(p):
            dirs[:] = [d for d in dirs if not d.startswith(".") and d not in ("node_modules", ".git", "__pycache__", ".venv")]
            for fn in files:
                if q in fn.lower():
                    fp = Path(root) / fn
                    if not _is_secret_path(str(fp)):
                        matches.append(str(fp))
                        if len(matches) >= 25:
                            break
            if len(matches) >= 25:
                break
        return {"ok": True, "query": q, "matches": matches}

    if action == "reveal_in_finder":
        if not p.exists():
            return {"ok": False, "error": f"path_not_found:{p}"}
        if sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(p)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {"ok": True, "revealed": str(p)}

    if action in ("write_file", "append_file"):
        if perm_mode == "readonly":
            return {"ok": False, "error": "blocked_by_readonly_mode"}
        sp = str(p)
        if any(sp == pref or sp.startswith(pref + "/") for pref in _FORBIDDEN_WRITE_PREFIXES):
            return {"ok": False, "error": "forbidden_system_write_path"}
        content = str(args.get("content") or "")
        p.parent.mkdir(parents=True, exist_ok=True)
        if action == "append_file" and p.exists():
            with p.open("a", encoding="utf-8") as fh:
                fh.write(content)
        else:
            p.write_text(content, encoding="utf-8")
        return {"ok": True, "path": str(p), "bytes": len(content.encode("utf-8"))}

    return {"ok": False, "error": f"unsupported_file_action:{action}"}


def _tool_notes_and_reminders(args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    action = str(args.get("action") or "create_note").strip().lower()
    title = str(args.get("title") or "天枢笔记").strip()
    body = str(args.get("body") or "").strip()
    perm_mode = str(ctx.get("permission_mode") or "standard").strip().lower()

    notes_dir = _creations_dir() / "notes"
    notes_dir.mkdir(parents=True, exist_ok=True)

    if action == "list_notes":
        items = []
        for f in sorted(notes_dir.glob("*.md"), key=lambda x: x.stat().st_mtime, reverse=True)[:15]:
            items.append({"file": f.name, "path": str(f), "preview": f.read_text(encoding="utf-8", errors="replace")[:140]})
        return {"ok": True, "count": len(items), "notes": items}

    if perm_mode == "readonly":
        return {"ok": False, "error": "blocked_by_readonly_mode"}

    if action == "create_note":
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        md_path = notes_dir / f"{ts}_{_safe_slug(title, 'note')}.md"
        md_path.write_text(f"# {title}\n\n{body}\n", encoding="utf-8")
        apple_ok = False
        if sys.platform == "darwin":
            script = (
                'on run argv\n'
                'tell application "Notes"\n'
                '  make new note at folder "Notes" with properties {body:"<h1>" & (item 1 of argv) & "</h1><p>" & (item 2 of argv) & "</p>"}\n'
                'end tell\n'
                'end run'
            )
            r = subprocess.run(["osascript", "-e", script, title, body], capture_output=True, text=True, timeout=6, check=False)
            apple_ok = (r.returncode == 0)
        return {
            "ok": True,
            "apple_notes_synced": apple_ok,
            "file_path": str(md_path),
            "summary": f"已记录笔记「{title}」" + ("（已同步到苹果备忘录并落盘本地）。" if apple_ok else f"（已保存到 {md_path.name}）。"),
        }

    if action == "create_reminder":
        apple_ok = False
        if sys.platform == "darwin":
            script = (
                'on run argv\n'
                'tell application "Reminders"\n'
                '  make new reminder with properties {name:(item 1 of argv), body:(item 2 of argv)}\n'
                'end tell\n'
                'end run'
            )
            r = subprocess.run(["osascript", "-e", script, title, body], capture_output=True, text=True, timeout=6, check=False)
            apple_ok = (r.returncode == 0)
        if not apple_ok:
            ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            md_path = notes_dir / f"{ts}_reminder_{_safe_slug(title, 'todo')}.md"
            md_path.write_text(f"- [ ] {title}\n  {body}\n", encoding="utf-8")
            return {"ok": True, "apple_reminders_synced": False, "file_path": str(md_path), "summary": f"已记下待办「{title}」（保存到本地备忘目录）。"}
        return {"ok": True, "apple_reminders_synced": True, "summary": f"已添加到苹果提醒事项：「{title}」。"}

    return {"ok": False, "error": f"unsupported_notes_action:{action}"}


def _is_private_metadata_url(url: str) -> bool:
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        return host in ("169.254.169.254", "metadata.google.internal", "metadata.internal")
    except Exception:
        return True


_CITY_COORDS_ZH: Dict[str, Tuple[str, float, float]] = {
    "北京": ("北京", 39.9042, 116.4074), "beijing": ("北京", 39.9042, 116.4074),
    "上海": ("上海", 31.2304, 121.4737), "shanghai": ("上海", 31.2304, 121.4737),
    "广州": ("广州", 23.1291, 113.2644), "深圳": ("深圳", 22.5431, 114.0579),
    "杭州": ("杭州", 30.2741, 120.1551), "南京": ("南京", 32.0603, 118.7969),
    "苏州": ("苏州", 31.2989, 120.5853), "成都": ("成都", 30.5728, 104.0668),
    "重庆": ("重庆", 29.5630, 106.5516), "武汉": ("武汉", 30.5928, 114.3055),
    "西安": ("西安", 34.3416, 108.9398), "天津": ("天津", 39.0842, 117.2009),
    "郑州": ("郑州", 34.7466, 113.6253), "长沙": ("长沙", 28.2282, 112.9388),
    "济南": ("济南", 36.6512, 117.1201), "青岛": ("青岛", 36.0671, 120.3826),
    "沈阳": ("沈阳", 41.8057, 123.4315), "大连": ("大连", 38.9140, 121.6147),
    "哈尔滨": ("哈尔滨", 45.8038, 126.5349), "长春": ("长春", 43.8171, 125.3235),
    "石家庄": ("石家庄", 38.0428, 114.5149), "太原": ("太原", 37.8706, 112.5489),
    "呼和浩特": ("呼和浩特", 40.8426, 111.7492), "合肥": ("合肥", 31.8206, 117.2272),
    "福州": ("福州", 26.0745, 119.2965), "厦门": ("厦门", 24.4798, 118.0894),
    "南昌": ("南昌", 28.6820, 115.8579), "南宁": ("南宁", 22.8170, 108.3665),
    "海口": ("海口", 20.0440, 110.1999), "贵阳": ("贵阳", 26.6470, 106.6302),
    "昆明": ("昆明", 25.0389, 102.7183), "兰州": ("兰州", 36.0611, 103.8343),
    "西宁": ("西宁", 36.6171, 101.7782), "银川": ("银川", 38.4872, 106.2309),
    "乌鲁木齐": ("乌鲁木齐", 43.8256, 87.6168), "拉萨": ("拉萨", 29.6500, 91.1000),
    "香港": ("香港", 22.3193, 114.1694), "台北": ("台北", 25.0330, 121.5654),
}
_WMO_CODE_ZH: Dict[int, str] = {
    0: "晴朗", 1: "晴间少云", 2: "多云", 3: "阴天",
    45: "有雾", 48: "雾凇", 51: "毛毛雨", 53: "零星小雨", 55: "细雨",
    61: "小雨", 63: "中雨", 65: "大雨", 66: "冻雨", 67: "强冻雨",
    71: "小雪", 73: "中雪", 75: "大雪", 77: "雪粒",
    80: "阵雨", 81: "中阵雨", 82: "强阵雨", 85: "阵雪", 86: "强阵雪",
    95: "雷阵雨", 96: "雷雨伴冰雹", 99: "强雷雨冰雹",
}
_WEATHER_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}


def _detect_local_city_zh() -> Tuple[str, float, float]:
    """Detect user's local city without VPN exit-node confusion (soul profile -> direct ISP geo -> TZ fallback)."""
    soul_p = Path.home() / ".config" / "omni-ui-pilot" / "tianshu_soul_profile.json"
    if soul_p.is_file():
        try:
            prof = json.loads(soul_p.read_text(encoding="utf-8"))
            saved_c = str((prof or {}).get("city") or "").strip()
            for k, val in _CITY_COORDS_ZH.items():
                if saved_c and (k in saved_c.lower() or val[0] in saved_c):
                    return val
        except Exception:
            pass
    # Direct no-proxy ISP lookup so US/SG VPN nodes never misreport Kansas/Singapore!
    try:
        direct_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request("http://ip-api.com/json/?lang=zh-CN", headers={"User-Agent": "curl/8.4.0"})
        with direct_opener.open(req, timeout=1.4) as r:
            gd = json.loads(r.read(2048).decode("utf-8", errors="ignore"))
        if gd.get("status") == "success" and gd.get("countryCode") in ("CN", "HK", "TW", "MO"):
            c_nm = str(gd.get("city") or gd.get("regionName") or "北京").replace("市", "").strip()
            return (c_nm or "北京", float(gd["lat"]), float(gd["lon"]))
    except Exception:
        pass
    return ("北京", 39.9042, 116.4074)


def fetch_live_weather(query_text: str = "") -> Dict[str, Any]:
    """Zero-API-key real-time weather & 2-day forecast via Open-Meteo (15-min RAM cache)."""
    q = str(query_text or "").strip()
    city_name, lat, lon = "", 0.0, 0.0
    for key, (cn, la, lo) in _CITY_COORDS_ZH.items():
        if key in q.lower():
            city_name, lat, lon = cn, la, lo
            break
    if not city_name:
        # Check if user asked for a specific non-preset city like "三亚今天天气"
        m_c = re.search(r"([\u4e00-\u9fff]{2,6}?)(?:市|县|区)?(?:今天|明天|现在|当前|这会儿|最近)?(?:的)?(?:天气|气温|温度|下雨|下雪)", q)
        cand_c = m_c.group(1) if m_c else ""
        if cand_c and cand_c not in ("今天", "明天", "现在", "当前", "当地", "本地", "这里", "外面", "外边", "查下", "查一", "看看", "请问", "天枢"):
            try:
                g_url = f"https://geocoding-api.open-meteo.com/v1/search?name={urllib.parse.quote(cand_c)}&count=1&language=zh&format=json"
                with urllib.request.urlopen(urllib.request.Request(g_url, headers={"User-Agent": "OmniPilot/3.6"}), timeout=2.5) as gr:
                    g_obj = json.loads(gr.read().decode("utf-8", errors="ignore"))
                res0 = (g_obj.get("results") or [None])[0]
                if isinstance(res0, dict):
                    city_name = str(res0.get("name") or cand_c)
                    lat, lon = float(res0["latitude"]), float(res0["longitude"])
            except Exception:
                pass
    if not city_name:
        city_name, lat, lon = _detect_local_city_zh()

    cache_k = f"{city_name}:{round(lat,2)}:{round(lon,2)}"
    now_m = time.monotonic()
    if cache_k in _WEATHER_CACHE and (now_m - _WEATHER_CACHE[cache_k][0]) < 900.0:
        return _WEATHER_CACHE[cache_k][1]

    api_url = (
        f"https://api.open-meteo.com/v1/forecast?latitude={lat:.4f}&longitude={lon:.4f}"
        "&current=temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m"
        "&daily=weather_code,temperature_2m_max,temperature_2m_min"
        "&timezone=Asia%2FShanghai&forecast_days=2"
    )
    try:
        req = urllib.request.Request(api_url, headers={"User-Agent": "OmniPilot/3.6"})
        with urllib.request.urlopen(req, timeout=3.8) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        cur = data.get("current") or {}
        daily = data.get("daily") or {}
        w_desc = _WMO_CODE_ZH.get(int(cur.get("weather_code") or 0), "晴到多云")
        d_max = daily.get("temperature_2m_max") or []
        d_min = daily.get("temperature_2m_min") or []
        d_code = daily.get("weather_code") or []
        tmr_desc = _WMO_CODE_ZH.get(int(d_code[1]), "多云") if len(d_code) > 1 else w_desc
        out = {
            "ok": True,
            "city": city_name,
            "condition": w_desc,
            "temp_c": cur.get("temperature_2m"),
            "feels_like_c": cur.get("apparent_temperature"),
            "humidity_pct": cur.get("relative_humidity_2m"),
            "wind_kmh": cur.get("wind_speed_10m"),
            "today_min_c": d_min[0] if d_min else None,
            "today_max_c": d_max[0] if d_max else None,
            "tomorrow_condition": tmr_desc,
            "tomorrow_min_c": d_min[1] if len(d_min) > 1 else None,
            "tomorrow_max_c": d_max[1] if len(d_max) > 1 else None,
            "summary": (
                f"{city_name}当前{w_desc}，实时气温 {cur.get('temperature_2m')}°C（体感 {cur.get('apparent_temperature')}°C），"
                f"湿度 {cur.get('relative_humidity_2m')}%，风速 {cur.get('wind_speed_10m')} km/h；"
                f"今日 {d_min[0] if d_min else '?'}~{d_max[0] if d_max else '?'}°C，"
                f"明日{tmr_desc} {d_min[1] if len(d_min) > 1 else '?'}~{d_max[1] if len(d_max) > 1 else '?'}°C。"
            ),
        }
        _WEATHER_CACHE[cache_k] = (now_m, out)
        return out
    except Exception as exc:
        return {"ok": False, "city": city_name, "error": f"weather_unavailable:{str(exc)[:100]}"}


def _tool_web_fetch_and_search(args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    action = str(args.get("action") or "current_time").strip().lower()
    q = str(args.get("query_or_url") or "").strip()

    if action == "live_weather":
        return fetch_live_weather(q)

    if action == "current_time":
        now = datetime.datetime.now().astimezone()
        weekdays = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]
        return {
            "ok": True,
            "datetime": now.strftime("%Y-%m-%d %H:%M:%S"),
            "weekday": weekdays[now.weekday()],
            "timezone": str(now.tzinfo or "local"),
        }

    if action == "fetch_url":
        if not q.startswith(("http://", "https://")) or _is_private_metadata_url(q):
            return {"ok": False, "error": "invalid_or_blocked_url"}
        # Prefer Lightpanda Markdown extractor if installed (9x faster, 80% fewer tokens)
        if shutil.which("lightpanda"):
            try:
                r = subprocess.run(["lightpanda", "fetch", q, "--dump", "markdown"], capture_output=True, text=True, timeout=14, check=False)
                if r.returncode == 0 and (r.stdout or "").strip():
                    return {"ok": True, "source": "lightpanda", "url": q, "content": _redact_secrets(r.stdout.strip()[:4500])}
            except Exception:
                pass
        try:
            req = urllib.request.Request(q, headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X) OmniPilot/3.5"})
            with urllib.request.urlopen(req, timeout=12) as resp:
                raw = resp.read(200000).decode("utf-8", errors="replace")
            raw = re.sub(r"<(?:script|style|noscript)[\s\S]*?</(?:script|style|noscript)>", " ", raw, flags=re.I)
            txt = html_lib.unescape(re.sub(r"<[^>]+>", " ", raw))
            txt = re.sub(r"\s+", " ", txt).strip()[:4500]
            return {"ok": True, "source": "urllib", "url": q, "content": _redact_secrets(txt)}
        except Exception as exc:
            return {"ok": False, "error": f"fetch_failed:{str(exc)[:120]}"}

    if action == "web_search":
        if not q:
            return {"ok": False, "error": "empty_search_query"}
        try:
            enc = urllib.parse.quote_plus(q)
            url = f"https://html.duckduckgo.com/html/?q={enc}"
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X) OmniPilot/3.5"})
            with urllib.request.urlopen(req, timeout=12) as resp:
                body = resp.read(250000).decode("utf-8", errors="replace")
            results = []
            for m in re.finditer(r'class="result__a"[^>]*href="([^"]+)"[^>]*>([\s\S]*?)</a>[\s\S]{0,600}?class="result__snippet"[^>]*>([\s\S]*?)</(?:a|div)>', body):
                href = html_lib.unescape(m.group(1))
                title = html_lib.unescape(re.sub(r"<[^>]+>", "", m.group(2))).strip()
                snip = html_lib.unescape(re.sub(r"<[^>]+>", "", m.group(3))).strip()
                if title:
                    results.append({"title": title[:120], "snippet": snip[:220], "url": href[:180]})
                if len(results) >= 5:
                    break
            if results:
                return {"ok": True, "query": q, "results": results}
            return {"ok": False, "error": "no_search_results_or_network_restricted"}
        except Exception as exc:
            return {"ok": False, "error": f"search_failed:{str(exc)[:120]}"}

    return {"ok": False, "error": f"unsupported_web_action:{action}"}


def _is_readonly_shell_command(cmd: str) -> bool:
    c = str(cmd or "").strip()
    if not c or any(tok in c for tok in (">", ">>", ";", "&&", "||", "`", "$(", "\n")):
        return False
    # Allow single safe pipe to head/tail/grep/rg/wc/sort
    parts = [p.strip() for p in c.split("|")]
    for idx, part in enumerate(parts):
        if idx > 0 and not any(part == pfx or part.startswith(pfx + " ") for pfx in ("head", "tail", "grep", "rg", "wc", "sort", "uniq", "awk", "cut")):
            return False
        if idx == 0 and not any(part == pfx or part.startswith(pfx + " ") for pfx in _READONLY_SHELL_PREFIXES):
            return False
    return True


def _tool_run_shell(args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    cmd = str(args.get("command") or "").strip()
    if not cmd:
        return {"ok": False, "error": "empty_command"}
    perm_mode = str(ctx.get("permission_mode") or "standard").strip().lower()
    timeout_sec = max(2, min(20, int(args.get("timeout_sec") or 12)))
    remote_node = str(args.get("remote_node") or "").strip()

    # Optional remote SSH node execution (headless Linux / remote VM ops with Keychain auth & 3-layer gate)
    if remote_node:
        from remote_ssh_agent import classify_remote_shell_command, redact_ssh_secrets, resolve_configured_remote_node

        node = resolve_configured_remote_node(remote_node)
        if not node or not node.get("ssh_target"):
            return {
                "ok": False,
                "error": f"remote_node_not_found:{remote_node}",
                "summary": f"未在天枢远程节点配置中找到「{remote_node}」，请先在桌面端远程节点中添加。",
            }
        gate = classify_remote_shell_command(
            cmd,
            permission_mode=perm_mode,
            host_label=str(node.get("name") or node.get("ssh_target") or remote_node),
        )
        if not gate.allowed:
            return {
                "ok": False,
                "blocked": True,
                "error": gate.tier,
                "summary": gate.reason,
            }
        if node.get("platform") != "linux":
            return {
                "ok": False,
                "error": f"remote_shell_unsupported_platform:{node.get('platform')}",
                "summary": f"远程节点「{node.get('name')}」为 {node.get('platform')}，目前远程 SSH 终端直连仅支持 Linux 节点。",
            }
        from drivers.linux_driver import LinuxDriver

        eff_target = str(node["ssh_target"]).strip()
        if "@" not in eff_target and node.get("ssh_user"):
            eff_target = f"{node['ssh_user']}@{eff_target}"
        drv = LinuxDriver(
            ssh_target=eff_target,
            ssh_port=int(node.get("ssh_port") or 22),
            ssh_cred_id=node.get("ssh_cred_id") or None,
            ssh_auth_mode=node.get("ssh_auth_mode") or "auto",
            ssh_key_path=node.get("ssh_key_path") or None,
        )
        try:
            r = drv.exec_remote_shell(cmd, timeout=float(timeout_sec))
            out = redact_ssh_secrets((r.stdout or b"").decode("utf-8", errors="replace").strip())[:3200]
            err = redact_ssh_secrets((r.stderr or b"").decode("utf-8", errors="replace").strip())[:1000]
            return {
                "ok": r.returncode == 0,
                "remote_node": node.get("name") or node["ssh_target"],
                "returncode": r.returncode,
                "readonly": gate.is_readonly,
                "stdout": out,
                "stderr": err,
            }
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": f"remote_shell_timeout_{timeout_sec}s"}
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:140]}

    cwd_raw = str(args.get("cwd") or "").strip()
    cwd = str(Path(os.path.expanduser(cwd_raw)).resolve()) if cwd_raw else str(Path.home())

    # Layer 1: Hard Disaster Denylist (ALWAYS blocked even in `full` mode!)
    for pat in _HARD_DISASTER_SHELL_RES:
        if pat.search(cmd):
            return {"ok": False, "blocked": True, "error": "HARD_DISASTER_BLOCKED", "summary": "命中防灾安全红线，已硬拦截该终端命令。"}

    is_ro = _is_readonly_shell_command(cmd)
    # Layer 2: Permission mode enforcement
    if perm_mode == "readonly" and not is_ro:
        return {"ok": False, "blocked": True, "error": "blocked_by_readonly_mode", "summary": "当前处于「仅可查看」模式，仅允许只读诊断命令。"}

    if perm_mode == "standard" and not is_ro:
        try:
            from jev_safety_gate import evaluate_action_safety

            dec = evaluate_action_safety(
                action="run_shell_command",
                target_label=cmd[:120],
                window_title=cwd,
                app_name="Terminal",
                risk_hint="local_shell_mutation overwrite delete modify",
                permission_mode="standard",
            )
            if dec.decision == "BLOCK_REQUIRE_CONFIRM":
                return {"ok": False, "blocked": True, "error": "jev_shell_blocked", "summary": f"安全门禁已拦截写操作命令：{dec.reason}"}
        except Exception:
            return {"ok": False, "blocked": True, "error": "jev_shell_gate_unavailable", "summary": "受控模式下写操作命令需切换至「完全权限」或人工确认。"}

    try:
        r = subprocess.run(
            ["/bin/zsh", "-c", cmd],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
        out = _redact_secrets((r.stdout or "").strip())[:3200]
        err = _redact_secrets((r.stderr or "").strip())[:1000]
        return {"ok": r.returncode == 0, "returncode": r.returncode, "stdout": out, "stderr": err}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"shell_timeout_{timeout_sec}s"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:140]}


def _tool_kb_search(args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    q = str(args.get("query") or "").strip()
    if not q:
        return {"ok": False, "error": "empty_query"}
    top_k = max(1, min(6, int(args.get("top_k") or 3)))
    try:
        from kb_retriever import resolve_configured_kb_dir, retrieve_kb_context

        rk = resolve_configured_kb_dir(ctx.get("kb_dir"))
        if rk is None:
            return {"ok": False, "error": "kb_dir_not_configured"}
        kres = retrieve_kb_context(rk, q, top_k=top_k, probe_reachability=False)
        return {
            "ok": bool(kres.get("used")),
            "selected_test_url": kres.get("selected_test_url", ""),
            "selected_source": kres.get("selected_source", ""),
            "context": _redact_secrets(str(kres.get("prompt_context") or ""))[:3600],
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:120]}


def _tool_screen_inspect(args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    cap_fn = ctx.get("capture_screen_fn")
    if cap_fn is None:
        return {"ok": False, "error": "screen_capture_not_bound"}
    try:
        pkt = cap_fn()
        if pkt is None:
            return {"ok": False, "error": "empty_capture_frame"}
        if getattr(pkt, "privacy_masked", False):
            return {"ok": False, "error": f"privacy_masked:{getattr(pkt, 'mask_reason', 'sensitive')}"}
        img_bytes = getattr(pkt, "image_bytes", b"")
        ocr_text = ""
        try:
            from ocr_engine import extract_plain_ocr_text

            ocr_text = extract_plain_ocr_text(img_bytes, max_chars=3000)
        except Exception:
            pass
        return {
            "ok": True,
            "frame_size": f"{getattr(pkt, 'frame_w', 0)}x{getattr(pkt, 'frame_h', 0)}",
            "context_app": str(ctx.get("context_app") or ""),
            "ocr_text": _redact_secrets(ocr_text),
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:140]}


def _tool_desktop_ui_action(args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    goal = str(args.get("goal") or "").strip()
    if not goal:
        return {"ok": False, "error": "empty_goal"}
    exec_fn = ctx.get("execute_action_fn")
    if exec_fn is None:
        return {"ok": False, "error": "desktop_action_not_bound"}
    res = exec_fn(goal)
    return {
        "ok": bool(res.get("ok", False)),
        "status": str(res.get("status") or "REVIEW"),
        "summary": str(res.get("verdict_reason") or res.get("summary") or "")[:300],
    }


def _tool_proactive_watch(args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    wm = ctx.get("watch_mgr")
    if wm is None:
        return {"ok": False, "error": "watch_manager_not_bound"}
    action = str(args.get("action") or "list").strip().lower()
    if action == "list":
        return {"ok": True, "watches": wm.list_watches(active_only=True)}
    if action == "cancel_all":
        return wm.cancel_watch("all")
    if action == "add":
        from proactive_sentinel import parse_watch_intent_zh

        cond = str(args.get("condition") or "").strip()
        spec = parse_watch_intent_zh(cond)
        created = wm.add_watch(**spec)
        return {"ok": True, "watch": created}
    return {"ok": False, "error": f"unsupported_watch_action:{action}"}


JARVIS_TOOL_SCHEMAS: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "generate_image",
            "description": "生成高质量 AI 图片/插画/海报/写实或二次元图像，保存到桌面 Jarvis_Creations 文件夹并自动在屏幕上打开预览。",
            "parameters": {
                "type": "object",
                "properties": {
                    "prompt": {"type": "string", "description": "详细画面描述（英文或中文，含主体、风格、光影、构图）"},
                    "style": {"type": "string", "description": "可选画风补充，如赛博朋克、极简扁平、水彩"},
                    "size": {"type": "string", "enum": ["1024x1024", "1792x1024", "1024x1792"], "description": "图片尺寸"},
                    "open_after": {"type": "boolean", "description": "生成后立即在屏幕打开预览，默认 true"},
                },
                "required": ["prompt"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "render_visual_canvas",
            "description": "实时绘制矢量图（SVG 架构图/流程图/图标/插画）或自包含交互 HTML5 页面（图表/动画/卡片/小工具），保存并立即在屏幕弹出展示。",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "作品标题"},
                    "kind": {"type": "string", "enum": ["svg", "html"], "description": "svg 矢量图或 html 交互页面"},
                    "code": {"type": "string", "description": "完整的 <svg ...>...</svg> 或 <!doctype html>... 代码"},
                    "open_after": {"type": "boolean", "description": "渲染后立即在屏幕打开，默认 true"},
                },
                "required": ["title", "kind", "code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "macos_system_control",
            "description": "控制与查询本机 macOS 系统状态：查电量/内存/硬盘(system_stats)、调音量(volume_get/volume_set/mute/unmute)、切深浅色(dark_mode_on/dark_mode_off/dark_mode_toggle)、打开应用(open_app)、打开网址(open_url)、列前台应用(list_running_apps)、发系统通知(notify)、设倒计时语音提醒(set_timer, value格式'秒数|提醒内容')、截屏保存(screenshot_save)、熄屏(sleep_display)。",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "system_stats", "battery_status", "volume_get", "volume_set", "mute", "unmute",
                            "dark_mode_on", "dark_mode_off", "dark_mode_toggle", "open_app", "open_url",
                            "list_running_apps", "notify", "set_timer", "screenshot_save", "sleep_display",
                        ],
                    },
                    "value": {"type": "string", "description": "动作参数，如音量数字'35'、应用名'WeChat'、网址、或'300|开会'"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "clipboard_tool",
            "description": "读取（自动脱敏）或写入 macOS 系统剪贴板内容。",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["read", "write"]},
                    "text": {"type": "string", "description": "action=write 时要写入剪贴板的文本"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "file_tool",
            "description": "列目录、读文本文件、按文件名搜索、写入/追加本地文本文件或在访达中定位显示（自动屏蔽凭证私钥与系统目录）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list_dir", "read_file", "search_files", "write_file", "append_file", "reveal_in_finder"]},
                    "path": {"type": "string", "description": "目录或文件路径，支持 ~/Desktop 等缩写"},
                    "content": {"type": "string", "description": "write_file / append_file 写入的内容"},
                    "query": {"type": "string", "description": "search_files 文件名关键词"},
                    "max_lines": {"type": "integer", "description": "read_file 最大读取行数，默认 100"},
                },
                "required": ["action", "path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "notes_and_reminders",
            "description": "创建苹果备忘录/提醒事项（自动同步本地 Markdown 备份）或列出近期笔记。",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["create_note", "create_reminder", "list_notes"]},
                    "title": {"type": "string", "description": "笔记或提醒标题"},
                    "body": {"type": "string", "description": "正文内容"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_fetch_and_search",
            "description": "获取本机精确时间日期(current_time)、实时当地或指定城市天气预报(live_weather)、实时联网搜索(web_search)或抓取指定网页正文(fetch_url)。",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["current_time", "live_weather", "web_search", "fetch_url"]},
                    "query_or_url": {"type": "string", "description": "城市名（如'北京'，留空自动定位本地）、搜索关键词或完整 http(s) URL"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_shell_command",
            "description": "在安全门禁下执行本机或已配置远程 Linux 节点（含无桌面虚拟机）的终端命令（查目录/日志/进程/端口/git/磁盘等；硬拦高危破坏与凭证读取）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "要执行的 shell 命令"},
                    "remote_node": {"type": "string", "description": "可选：已配置的远程 Linux 节点别名或 IP 片段（如 'lab-linux-01' 或 'active'）；留空则在本机执行"},
                    "cwd": {"type": "string", "description": "可选本机工作目录，默认用户主目录"},
                    "timeout_sec": {"type": "integer", "description": "超时秒数（2~20），默认 12"},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "kb_search",
            "description": "检索用户本地 Obsidian / Markdown 知识库（产品架构、测试环境、避坑经验、手册文档）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "检索关键词"},
                    "top_k": {"type": "integer", "description": "返回条数（1~6），默认 3"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "screen_inspect",
            "description": "纯内存抓拍当前可见屏幕并提取文字内容用于分析报错、页面信息或辅助下一步操作。",
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {"type": "string", "description": "希望在屏幕上关注的内容"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "desktop_ui_action",
            "description": "操控桌面软件 UI（发微信消息、点击按钮、填表、登录网页、桌面操作），自动遵守安全门禁。",
            "parameters": {
                "type": "object",
                "properties": {
                    "goal": {"type": "string", "description": "完整的桌面操控指令，如'打开微信给张三发送早上好'"},
                    "app": {"type": "string", "description": "可选目标应用名"},
                },
                "required": ["goal"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "proactive_watch",
            "description": "创建、查询或取消后台零 Token 盯屏哨兵（如部署完成/CI 变绿时自动提醒）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["add", "list", "cancel_all"]},
                    "condition": {"type": "string", "description": "action=add 时的监控条件描述"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "qa_enterprise_skill",
            "description": "调用本机已安装的扩展研发测试技能（可通过 OMNI_WORKFLOW_SKILL / OMNI_ISSUE_SKILL 配置）：工作流拓扑探测(workflow_inspect)、工单卡滞定因(workflow_diagnose)、工作流闭环跑通(workflow_run)与缺陷/需求只读查询(issue_tracker_query)。",
            "parameters": {
                "type": "object",
                "properties": {
                    "operation": {
                        "type": "string",
                        "enum": ["workflow_inspect", "workflow_diagnose", "workflow_run", "issue_tracker_query"],
                        "description": "要执行的扩展技能动作",
                    },
                    "target": {
                        "type": "string",
                        "description": "工作流名称/关键字、卡滞工单号，或缺陷库检索关键词",
                    },
                    "entity": {
                        "type": "string",
                        "enum": ["bugs", "stories", "tasks", "products", "cases", "users"],
                        "description": "operation=issue_tracker_query 时查询的实体类型（默认 bugs）",
                    },
                },
                "required": ["operation"],
            },
        },
    },
]

def _find_installed_skill_script(skill_name: str, rel_script: str) -> Optional[Path]:
    from portable_runtime import resolve_sibling_skill_path

    p = resolve_sibling_skill_path(skill_name, rel_script)
    if p is not None and p.is_file():
        return p.resolve()
    custom_root = (os.environ.get("OMNI_EXTRA_SKILLS_DIR") or "").strip()
    if custom_root:
        cand = Path(custom_root).expanduser() / skill_name / rel_script
        if cand.is_file():
            return cand.resolve()
    return None


def _preferred_skill_python() -> str:
    from portable_runtime import resolve_portable_python

    return resolve_portable_python()


def _tool_qa_enterprise_skill(args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    op = str(args.get("operation") or "").strip().lower()
    target = str(args.get("target") or "").strip()
    perm_mode = str(ctx.get("permission_mode") or "standard").strip().lower()

    if op == "workflow_run" and perm_mode == "readonly":
        return {
            "ok": False,
            "error": "blocked_by_readonly_mode",
            "summary": "当前处于只读保护模式 (readonly)，已拦截真实发起工作流任务，可改用 workflow_inspect 查看拓扑。",
        }

    wf_skill = (os.environ.get("OMNI_WORKFLOW_SKILL") or "workflow-autopilot").strip()
    issue_skill = (os.environ.get("OMNI_ISSUE_SKILL") or "issue-tracker-workbench").strip()

    if op in ("workflow_inspect", "workflow_diagnose", "workflow_run"):
        script_map = {
            "workflow_inspect": "scripts/playbook_inspector.py",
            "workflow_diagnose": "scripts/stall_analyzer.py",
            "workflow_run": "scripts/playbook_driver.py",
        }
        sp = _find_installed_skill_script(wf_skill, script_map[op])
        if sp is None:
            return {
                "ok": False,
                "installed": False,
                "error": f"enterprise_skill_not_installed:{wf_skill}",
                "hint": f"当前机器未安装 {wf_skill} 技能包，可改用 desktop_ui_action 在浏览器操作或设置 OMNI_WORKFLOW_SKILL。",
            }
        if op in ("workflow_inspect", "workflow_run") and not target:
            return {"ok": False, "error": "target_playbook_name_required"}
        cmd = [_preferred_skill_python(), str(sp)]
        if target:
            cmd.append(target)
        if op == "workflow_inspect":
            cmd.append("--json")
        timeout_s = 90 if op == "workflow_run" else 30
    elif op == "issue_tracker_query":
        sp = _find_installed_skill_script(issue_skill, "scripts/query_universal.py")
        if sp is None:
            return {
                "ok": False,
                "installed": False,
                "error": f"enterprise_skill_not_installed:{issue_skill}",
                "hint": f"当前机器未安装 {issue_skill} 技能包，可通过 OMNI_ISSUE_SKILL 配置自定义技能名。",
            }
        entity = str(args.get("entity") or "bugs").strip().lower()
        if entity not in ("bugs", "stories", "tasks", "products", "cases", "users"):
            entity = "bugs"
        cmd = [_preferred_skill_python(), str(sp), "--entity", entity, "--limit", "10"]
        if target:
            cmd.extend(["--keyword", target])
        timeout_s = 20
    else:
        return {"ok": False, "error": f"unsupported_operation:{op}"}

    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s, check=False)
    combined = _redact_secrets(((r.stdout or "") + ("\n" + r.stderr if r.stderr else "")).strip())
    out_uri = ""
    if len(combined.encode("utf-8")) > 2048:
        run_dir = Path.home() / ".cache" / "omni-ui-pilot" / "skill_runs"
        run_dir.mkdir(parents=True, exist_ok=True)
        out_f = run_dir / f"{int(time.time() * 1000)}_{op}.md"
        out_f.write_text(combined, encoding="utf-8")
        try:
            os.chmod(out_f, 0o600)
        except OSError:
            pass
        out_uri = f"file://{out_f}"
    dod_pass = ("PASS" in combined) if op == "workflow_run" else (r.returncode == 0)
    return {
        "ok": r.returncode == 0 and (dod_pass if op == "workflow_run" else True),
        "operation": op,
        "returncode": r.returncode,
        "dod_verified": dod_pass,
        "output_excerpt": combined[:3200],
        "full_output_uri": out_uri,
    }


_TOOL_DISPATCH: Dict[str, Callable[[Dict[str, Any], Dict[str, Any]], Dict[str, Any]]] = {
    "generate_image": _tool_generate_image,
    "render_visual_canvas": _tool_render_visual_canvas,
    "macos_system_control": _tool_macos_system_control,
    "clipboard_tool": _tool_clipboard,
    "file_tool": _tool_file,
    "notes_and_reminders": _tool_notes_and_reminders,
    "web_fetch_and_search": _tool_web_fetch_and_search,
    "run_shell_command": _tool_run_shell,
    "kb_search": _tool_kb_search,
    "screen_inspect": _tool_screen_inspect,
    "desktop_ui_action": _tool_desktop_ui_action,
    "proactive_watch": _tool_proactive_watch,
    "qa_enterprise_skill": _tool_qa_enterprise_skill,
}

TOOL_FRIENDLY_LABELS: Dict[str, str] = {
    "generate_image": "AI 图像生成",
    "render_visual_canvas": "SVG/HTML 实时画布",
    "macos_system_control": "macOS 系统控制",
    "clipboard_tool": "剪贴板读写",
    "file_tool": "本地文件读写",
    "notes_and_reminders": "备忘录与提醒",
    "web_fetch_and_search": "联网搜索/抓页/时钟",
    "run_shell_command": "安全终端命令",
    "kb_search": "本地知识库检索",
    "screen_inspect": "纯内存看屏识字",
    "desktop_ui_action": "桌面 GUI 操控",
    "proactive_watch": "后台盯屏哨兵",
    "qa_enterprise_skill": "扩展工作流与缺陷库桥接",
}


def execute_jarvis_tool(name: str, arguments: Any, ctx: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Execute a named J.A.R.V.I.S. tool with strict fail-closed error isolation."""
    fn = _TOOL_DISPATCH.get(str(name or "").strip())
    if fn is None:
        return {"ok": False, "error": f"unknown_tool:{name}"}
    if isinstance(arguments, str):
        try:
            args = json.loads(arguments) if arguments.strip() else {}
        except Exception:
            args = {}
    elif isinstance(arguments, dict):
        args = arguments
    else:
        args = {}
    try:
        return fn(args, ctx or {})
    except Exception as exc:
        return {"ok": False, "error": f"tool_exception:{type(exc).__name__}:{str(exc)[:140]}"}


def jarvis_toolset_summary(permission_mode: str = "standard", endpoint: str = "", api_key: str = "") -> Dict[str, Any]:
    """Expose granted tool inventory for Main Console Doctor tab & HUD diagnostics."""
    img_models = _discover_gateway_image_models(endpoint, api_key) if endpoint else []
    return {
        "count": len(JARVIS_TOOL_SCHEMAS),
        "permission_mode": str(permission_mode or "standard"),
        "image_gen_ready": bool(img_models or os.environ.get("OMNI_IMAGE_MODEL")),
        "image_models_count": len(img_models),
        "primary_image_model": img_models[0] if img_models else "",
        "tools": [{"name": k, "label": v} for k, v in TOOL_FRIENDLY_LABELS.items()],
    }
