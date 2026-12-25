#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Zero-Idle-CPU Warm Unix-Socket Resident Daemon for Omni-UI-Pilot (`omni_daemon.py`).

Keeps the local control channel available while heavier services warm up.
  - Loads drivers and OCR on demand, then reuses the imported modules across tasks.
  - Blocks inside OS kernel `select.select()` with 0.0% idle CPU and exits automatically after
    `idle_timeout_sec` (default 1800s = 30 min) with full socket & PID cleanup.
  - Strictly user-scoped Unix domain socket (`0600` permissions, `/tmp/omni-ui-pilot-<uid>.sock`).
"""

from __future__ import annotations

import argparse
import io
import json
import os
import queue
import select
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))


# Importing the driver factory and planner also loads Quartz and Vision on macOS.
# The menu bar must be able to ping the daemon and restore the orb before OCR is needed.
def VoiceDaemonManager() -> Any:
    from live_steer import VoiceDaemonManager as Manager
    return Manager()


def create_driver(*args: Any, **kwargs: Any) -> Any:
    from drivers import create_driver as factory
    return factory(*args, **kwargs)


def run_copilot_loop(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    from stream_copilot import run_copilot_loop as run
    return run(*args, **kwargs)


def resolve_api_key_from_env_or_zshrc(*args: Any, **kwargs: Any) -> str:
    from stream_copilot import resolve_api_key_from_env_or_zshrc as resolve
    return resolve(*args, **kwargs)


def _probe_credential(req: Dict[str, Any], key_env: str, direct_key: str = "") -> Tuple[str, str]:
    from keychain_vault import KeychainReadError
    try:
        key = resolve_api_key_from_env_or_zshrc(
            key_env, direct_key=direct_key, prefer_env=direct_key.startswith("$"),
            interactive_keychain=req.get("interactive_keychain") is True,
        )
        return key, ""
    except KeychainReadError as exc:
        return "", str(exc)
    except Exception:
        return "", "读取本机密钥失败，请检查钥匙串或环境变量。"


def jarvis_hud_pid_path() -> Path:
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return Path(f"/tmp/omni-jarvis-hud-{uid}.pid")


def jarvis_hud_bin_path() -> Path:
    cands = [
        Path.home() / ".local" / "share" / "omni-ui-pilot" / "bin" / "OmniJarvisHUD",
        SCRIPT_DIR.parent / "dist" / "OmniJarvisHUD",
    ]
    for c in cands:
        if c.exists() and os.access(c, os.X_OK):
            return c
    return cands[0]


def _is_hud_process(pid: int, binary: Path) -> bool:
    # A recycled PID must never be treated as a HUD or receive SIGTERM.
    if not 1 < pid <= 0x7fffffff or sys.platform != "darwin":
        return False
    import ctypes
    buf = ctypes.create_string_buffer(4096)
    size = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidpath(pid, buf, len(buf))
    return size > 0 and Path(os.fsdecode(buf.value)).resolve() == binary.resolve()


def _hud_visible(pid: int) -> bool:
    # A hidden panel still owns a status icon and may have an open menu.
    import Quartz
    windows = Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionOnScreenOnly,
                                                Quartz.kCGNullWindowID)
    return any(w.get("kCGWindowOwnerPID") == pid and w.get("kCGWindowAlpha", 0) > 0
               and w.get("kCGWindowLayer") == Quartz.kCGFloatingWindowLevel
               and w.get("kCGWindowBounds", {}).get("Height", 0) >= 120
               for w in windows or ())


def jarvis_hud_status() -> Dict[str, Any]:
    bp = jarvis_hud_bin_path()
    # The native helper publishes both markers. macOS can purge /tmp.
    cache_pid = Path.home() / ".cache" / "omni-ui-pilot" / "jarvis_hud.pid"
    pid = 0
    for marker in (jarvis_hud_pid_path(), cache_pid):
        try:
            candidate = int(marker.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            continue
        if _is_hud_process(candidate, bp):
            pid = candidate
            break
    running = pid > 0
    return {
        "ok": True,
        "running": running,
        "visible": running and _hud_visible(pid),
        "pid": pid,
        "installed": bp.is_file() and os.access(bp, os.X_OK),
        "binary": str(bp),
    }


def _wait_for_hud_window() -> Dict[str, Any]:
    for _ in range(30):
        time.sleep(0.08)
        st = jarvis_hud_status()
        if st["visible"]:
            return st
    return dict(st, ok=False, error="jarvis_hud_window_timeout")


def start_jarvis_hud() -> Dict[str, Any]:
    st = jarvis_hud_status()
    if st["running"]:
        if st["visible"]:
            return st
        from AppKit import NSDistributedNotificationCenter
        NSDistributedNotificationCenter.defaultCenter().postNotificationName_object_userInfo_deliverImmediately_(
            "com.omnipilot.jarvis.show", None, None, True)
        return _wait_for_hud_window()
    if sys.platform != "darwin":
        st["ok"] = False
        st["error"] = "jarvis_hud_macos_only"
        return st
    bp = jarvis_hud_bin_path()
    if not (bp.exists() and os.access(bp, os.X_OK)):
        build_sh = SCRIPT_DIR / "build_jarvis_hud.sh"
        if build_sh.exists():
            subprocess.run(["bash", str(build_sh)], capture_output=True, timeout=25, check=False)
            bp = jarvis_hud_bin_path()
    if not (bp.exists() and os.access(bp, os.X_OK)):
        return {"ok": False, "running": False, "installed": False, "error": "jarvis_hud_binary_missing"}
    try:
        subprocess.Popen(
            [str(bp)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return _wait_for_hud_window()
    except Exception as exc:
        return {"ok": False, "running": False, "installed": True, "error": str(exc)}


def stop_jarvis_hud() -> Dict[str, Any]:
    st = jarvis_hud_status()
    if not st["running"]:
        return st
    try:
        os.kill(st["pid"], signal.SIGTERM)
    except ProcessLookupError:
        return jarvis_hud_status()
    except OSError:
        return dict(st, ok=False, error="jarvis_hud_stop_failed")
    for _ in range(20):
        time.sleep(0.05)
        if not _is_hud_process(st["pid"], Path(st["binary"])):
            return jarvis_hud_status()
    return dict(jarvis_hud_status(), ok=False, error="jarvis_hud_stop_timeout")


# probe-remote is the installed WebKit shell's existing local control bridge.
# Serialize its worker threads. A diagnostic/CLI request alone must not open a window.
_hud_lock = threading.Lock()


def _sync_hud(request: Dict[str, Any]) -> Dict[str, Any]:
    action, enabled = request.get("__hud_action"), request.get("enabled")
    if action not in ("restore", "toggle", "handoff") or not isinstance(enabled, bool):
        return {"ok": False, "error": "invalid_hud_request"}
    with _hud_lock:
        try:
            st = jarvis_hud_status()
            # A close request may revive a crashed helper, never unhide or stop it.
            if action == "handoff" and (st["running"] or not enabled):
                return st
            if action != "toggle" and os.environ.get("OMNI_NO_AUTO_JARVIS_HUD"):
                return dict(st, auto_disabled=True)
            if enabled and not st.get("visible"):
                st = start_jarvis_hud()
            elif not enabled and st["running"]:
                st = stop_jarvis_hud()
            return st
        except (OSError, subprocess.SubprocessError, ImportError) as exc:
            return {"ok": False, "error": "jarvis_hud_" + type(exc).__name__}


def _verify_dictation_voiceprint(
    clip_path: str,
    text: str,
    seq: Any = 0,
    ptt: bool = False,
    *,
    max_clip_age_sec: float = 8.0,
) -> Dict[str, Any]:
    """Fail-closed CAM++ voiceprint gate for Main Console dictation (zero OmniPilot.app rebuild)."""
    from voiceprint_guard import verify_wav_against_owner, voiceprint_status

    enr_lock = Path.home() / ".cache" / "omni-ui-pilot" / "vp_enrolling.lock"
    if enr_lock.exists():
        try:
            if (time.time() - enr_lock.stat().st_mtime) < 180.0:
                return {
                    "id": "__vp_dictation_verdict__",
                    "__vp_dictation_verdict": True,
                    "verified": False,
                    "enforced": False,
                    "enrolling": True,
                    "score": 0.0,
                    "threshold": 0.64,
                    "reason": "voiceprint_enrolling_skip",
                    "text": "",
                    "raw_text": text,
                    "asr_engine": "skipped",
                    "seq": seq,
                }
        except OSError:
            pass

    st = voiceprint_status()
    enrolled = bool(st.get("enrolled"))
    enabled = bool(st.get("enabled"))
    threshold = float(st.get("threshold") or 0.64)
    def _refine_for_dictation(raw_t: str, wav_p: Optional[Path], *, ptt_flag: bool = False) -> Tuple[str, str]:
        try:
            from asr_refiner import refine_voice_transcript
            cfg_d, vk_d = _load_omni_settings_and_key()
            ep_d = str(cfg_d.get("endpoint") or "").strip()
            k_d = vk_d or resolve_api_key_from_env_or_zshrc(str(cfg_d.get("api_key_env") or "OPENAI_API_KEY"))
            # Cap cloud audio budget at <=4.6s so OmniPilot.app's 8.0s probeRemote timeout NEVER drops dictation!
            rr = refine_voice_transcript(
                raw_t,
                wav_p,
                endpoint=ep_d,
                api_key=k_d,
                is_ptt=ptt_flag,
                cloud_timeout_sec=4.2,
                cloud_max_wall_sec=4.6,
            )
            return str(rr.get("text") or raw_t), str(rr.get("engine") or "tier1_kb_ip_refiner")
        except Exception:
            return raw_t, "fallback"

    if not (enrolled and enabled):
        cp_opt = Path(str(clip_path or "").strip()) if str(clip_path or "").strip() else None
        if cp_opt and (not cp_opt.exists() or (time.time() - cp_opt.stat().st_mtime) > max_clip_age_sec):
            cp_opt = None
        ref_t, eng = _refine_for_dictation(text, cp_opt, ptt_flag=ptt)
        return {
            "id": "__vp_dictation_verdict__",
            "__vp_dictation_verdict": True,
            "verified": True,
            "enforced": False,
            "score": 1.0,
            "threshold": 0.0,
            "reason": "voiceprint_inactive",
            "text": ref_t,
            "raw_text": text,
            "asr_engine": eng,
            "seq": seq,
        }
    if ptt:
        cp_opt = Path(str(clip_path or "").strip()) if str(clip_path or "").strip() else None
        if cp_opt and (not cp_opt.exists() or (time.time() - cp_opt.stat().st_mtime) > max_clip_age_sec):
            cp_opt = None
        ref_t, eng = _refine_for_dictation(text, cp_opt, ptt_flag=True)
        return {
            "id": "__vp_dictation_verdict__",
            "__vp_dictation_verdict": True,
            "verified": True,
            "enforced": True,
            "score": 1.0,
            "threshold": threshold,
            "reason": "ptt_owner_confirmed",
            "text": ref_t,
            "raw_text": text,
            "asr_engine": eng,
            "seq": seq,
        }
    cp = str(clip_path or "").strip()
    if not cp:
        return {
            "id": "__vp_dictation_verdict__",
            "__vp_dictation_verdict": True,
            "verified": False,
            "enforced": True,
            "score": 0.0,
            "threshold": threshold,
            "reason": "no_fresh_audio_clip",
            "text": text,
            "seq": seq,
        }
    p = Path(cp)
    try:
        stt = p.stat()
        age = time.time() - stt.st_mtime
        if stt.st_size < 3200 or age > max_clip_age_sec:
            return {
                "id": "__vp_dictation_verdict__",
                "__vp_dictation_verdict": True,
                "verified": False,
                "enforced": True,
                "score": 0.0,
                "threshold": threshold,
                "reason": "stale_or_short_audio_clip" if age > max_clip_age_sec else "audio_clip_too_short",
                "text": text,
                "seq": seq,
            }
    except OSError:
        return {
            "id": "__vp_dictation_verdict__",
            "__vp_dictation_verdict": True,
            "verified": False,
            "enforced": True,
            "score": 0.0,
            "threshold": threshold,
            "reason": "voice_clip_missing",
            "text": text,
            "seq": seq,
        }
    ver = verify_wav_against_owner(p)
    passed = bool(ver.get("ok")) and bool(ver.get("verified"))
    out_text = text
    asr_eng = "skipped"
    if passed:
        out_text, asr_eng = _refine_for_dictation(text, p)
    return {
        "id": "__vp_dictation_verdict__",
        "__vp_dictation_verdict": True,
        "verified": passed,
        "enforced": True,
        "score": round(float(ver.get("score") or 0.0), 4),
        "threshold": round(float(ver.get("threshold") or threshold), 4),
        "reason": str(ver.get("reason") or ("owner_verified" if passed else "stranger_voice_rejected")),
        "text": out_text,
        "raw_text": text,
        "asr_engine": asr_eng,
        "seq": seq,
    }


def _verify_recent_voice_wake_if_applicable(
    goal: str,
    *,
    voice_live_path: Optional[Path] = None,
    wake_queue_path: Optional[Path] = None,
    default_clip_path: Optional[Path] = None,
    max_event_age_sec: float = 6.5,
) -> Optional[Dict[str, Any]]:
    """Block non-owner hands-free voice wakes (`wake_queue.jsonl` + `voice_live.json`) before `copilot` acts."""
    from voiceprint_guard import voiceprint_status

    st = voiceprint_status()
    if not (bool(st.get("enrolled")) and bool(st.get("enabled"))):
        return None
    cache_dir = Path.home() / ".cache" / "omni-ui-pilot"
    vl_path = voice_live_path or (cache_dir / "voice_live.json")
    wq_path = wake_queue_path or (cache_dir / "wake_queue.jsonl")
    now_ms = time.time() * 1000.0
    g_clean = str(goal or "").strip()
    if not g_clean:
        return None

    matched_wake = False
    clip_cand = ""
    seq_val: Any = 0

    # 1) Check voice_live.json (may have been overwritten by a subsequent 220ms `hearing` tick)
    if vl_path.exists():
        try:
            ev = json.loads(vl_path.read_text(encoding="utf-8"))
            if isinstance(ev, dict):
                if bool(ev.get("ptt")) and abs(now_ms - int(ev.get("ts_ms") or 0)) <= (max_event_age_sec * 1000.0):
                    return None
                if ev.get("clip_path"):
                    clip_cand = str(ev.get("clip_path") or "").strip()
                ts_ms = int(ev.get("ts_ms") or 0)
                ev_goal = str(ev.get("goal") or "").strip()
                if (
                    bool(ev.get("wake_matched"))
                    and ts_ms > 0
                    and abs(now_ms - ts_ms) <= (max_event_age_sec * 1000.0)
                    and ev_goal
                    and (ev_goal == g_clean or ev_goal in g_clean or g_clean in ev_goal)
                ):
                    matched_wake = True
                    seq_val = ev.get("seq", 0)
        except Exception:
            pass

    # 2) Also check append-only wake_queue.jsonl so a 220ms `hearing` heartbeat can NEVER erase wake detection!
    if not matched_wake and wq_path.exists():
        try:
            lines = [ln.strip() for ln in wq_path.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip()]
            for ln in reversed(lines[-6:]):
                ev = json.loads(ln)
                if not isinstance(ev, dict):
                    continue
                ts_ms = int(ev.get("ts_ms") or 0)
                if ts_ms <= 0 or abs(now_ms - ts_ms) > (max_event_age_sec * 1000.0):
                    continue
                ev_goal = str(ev.get("goal") or "").strip()
                if ev_goal and (ev_goal == g_clean or ev_goal in g_clean or g_clean in ev_goal):
                    matched_wake = True
                    seq_val = ts_ms
                    break
        except Exception:
            pass

    if not matched_wake:
        return None

    # Check live PTT lock before enforcing
    if (cache_dir / "ptt_active.lock").exists():
        return None
    if not clip_cand:
        fallback_clip = default_clip_path or Path(f"/tmp/omni-voice-latest-{os.getuid()}.wav")
        if fallback_clip.exists():
            clip_cand = str(fallback_clip)

    ver = _verify_dictation_voiceprint(
        clip_cand,
        g_clean,
        seq=seq_val,
        ptt=False,
        max_clip_age_sec=max(8.0, max_event_age_sec + 2.0),
    )
    if ver.get("verified"):
        return None
    sc = ver.get("score", 0.0)
    th = ver.get("threshold", 0.64)
    return {
        "blocked": True,
        "score": sc,
        "threshold": th,
        "reason": f"VOICEPRINT_BLOCKED: 非主人声纹唤醒已静默拦截 (score={sc} < {th}, {ver.get('reason')})",
        "summary": f"🛡 声纹认主已拦截非主人语音唤醒（相似度 {sc:.2f} < 阈值 {th:.2f}）",
    }


def _detect_desktop_surface() -> str:
    """Detect effective macOS/HUD surface ('light' | 'dark') so Main Console stays visually unified with Mark-III HUD."""
    try:
        hud_cfg = Path.home() / ".config" / "omni-ui-pilot" / "jarvis_pos.json"
        if hud_cfg.exists():
            data = json.loads(hud_cfg.read_text(encoding="utf-8"))
            sf = str(data.get("surface") or "").strip().lower()
            if sf in ("light", "dark"):
                return sf
    except Exception:
        pass
    if sys.platform == "darwin":
        try:
            r = subprocess.run(
                ["defaults", "read", "-g", "AppleInterfaceStyle"],
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
            )
            if r.returncode == 0 and "dark" in (r.stdout or "").lower():
                return "dark"
            return "light"
        except Exception:
            return "dark"
    return "dark"


def _load_omni_settings_and_key() -> Tuple[Dict[str, Any], str]:
    cfg_dir = Path.home() / ".config" / "omni-ui-pilot"
    cfg: Dict[str, Any] = {}
    sp = cfg_dir / "settings.json"
    if sp.exists():
        try:
            raw = json.loads(sp.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cfg = raw
        except Exception:
            pass
    api_key = ""
    vault = cfg_dir / ".api_key"
    try:
        from keychain_vault import load_byom_api_key
        api_key, _ = load_byom_api_key(fallback_path=vault)
    except Exception:
        if vault.exists():
            try:
                api_key = vault.read_text(encoding="utf-8").strip()
            except Exception:
                api_key = ""
    if not api_key:
        env_nm = str(cfg.get("api_key_env") or "OPENAI_API_KEY").strip() or "OPENAI_API_KEY"
        api_key = resolve_api_key_from_env_or_zshrc(env_nm)
    return cfg, api_key


def _has_visible_window_for_app(app_name: str, drv: Any) -> bool:
    if not app_name or not hasattr(drv, "list_windows"):
        return False
    try:
        from drivers.macos_driver import expand_macos_app_aliases
        aliases = expand_macos_app_aliases(app_name)
    except Exception:
        aliases = (app_name.lower(),)
    try:
        t_pid = drv._resolve_target_pid(app_name) if hasattr(drv, "_resolve_target_pid") else 0
    except Exception:
        t_pid = 0
    for w in drv.list_windows():
        own_l = (getattr(w, "app_name", "") or "").lower()
        tit_l = (getattr(w, "title", "") or "").lower()
        if ("wechat" in aliases or "wecom" in aliases) and own_l not in aliases:
            continue
        if (t_pid > 0 and getattr(w, "pid", 0) == t_pid) or any(al in own_l or al in tit_l for al in aliases):
            return True
    return False


def _canonical_macos_open_app_name(app_name: str) -> str:
    low = (app_name or "").strip().lower()
    mapping = {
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
    return mapping.get(low, app_name)


def _preferred_macos_browser_from_settings() -> Optional[str]:
    try:
        cfg, _ = _load_omni_settings_and_key()
        be = str(cfg.get("browser_engine") or "").strip().lower()
    except Exception:
        be = ""
    engine_map = {
        "tabbit": ("Tabbit Browser", ("/Applications/Tabbit Browser.app", "/Applications/Tabbit.app")),
        "chrome": ("Google Chrome", ("/Applications/Google Chrome.app",)),
        "edge": ("Microsoft Edge", ("/Applications/Microsoft Edge.app",)),
        "safari": ("Safari", ("/Applications/Safari.app", "/System/Cryptexes/App/System/Applications/Safari.app")),
        "brave": ("Brave Browser", ("/Applications/Brave Browser.app",)),
        "firefox": ("Firefox", ("/Applications/Firefox.app",)),
        "chromium": ("Chromium", ("/Applications/Chromium.app",)),
        "arc": ("Arc", ("/Applications/Arc.app",)),
    }
    if be in engine_map:
        app_nm, paths = engine_map[be]
        if any(os.path.exists(p) for p in paths):
            return app_nm
    if os.path.exists("/Applications/Tabbit Browser.app"):
        return "Tabbit Browser"
    return None


def _ensure_macos_app_window_visible(
    app_name: Optional[str], drv: Any, allow_foreground: bool = True
) -> bool:
    if not app_name or getattr(drv, "platform_name", "") != "macos":
        return False
    if _has_visible_window_for_app(app_name, drv):
        return True
    open_target = _canonical_macos_open_app_name(app_name)
    # Closed-to-tray or cold-launched macOS apps can take 1.5-3.0s on 8GB M2 to map their first CGWindow under `open -g`
    subprocess.run(["open", "-g", "-a", open_target], capture_output=True, timeout=4, check=False)
    for _ in range(24):
        time.sleep(0.15)
        if _has_visible_window_for_app(app_name, drv):
            return True
    if not allow_foreground:
        return False
    # Some Qt/macOS apps only recreate closed main window when activated via `open -a`
    subprocess.run(["open", "-a", open_target], capture_output=True, timeout=4, check=False)
    for _ in range(10):
        time.sleep(0.15)
        if _has_visible_window_for_app(app_name, drv):
            return True
    return False


_DAEMON_APP_ALIASES: Tuple[Tuple[str, str], ...] = (
    ("企业微信", "WeCom"),
    ("微信", "WeChat"),
    ("wechat", "WeChat"),
    ("计算器", "Calculator"),
    ("calculator", "Calculator"),
    ("访达", "Finder"),
    ("finder", "Finder"),
    ("safari", "Safari"),
    ("chrome", "Google Chrome"),
    ("谷歌浏览器", "Google Chrome"),
    ("edge", "Microsoft Edge"),
    ("微软浏览器", "Microsoft Edge"),
    ("arc", "Arc"),
    ("firefox", "Firefox"),
    ("火狐", "Firefox"),
    ("brave", "Brave Browser"),
    ("chromium", "Chromium"),
    ("tabbit", "Tabbit Browser"),
    ("页问浏览器", "Tabbit Browser"),
    ("页问", "Tabbit Browser"),
    ("系统设置", "System Settings"),
    ("system settings", "System Settings"),
    ("foxmail", "Foxmail"),
    ("备忘录", "Notes"),
    ("终端", "Terminal"),
    ("钉钉", "DingTalk"),
    ("飞书", "Feishu"),
    ("vscode", "Visual Studio Code"),
    ("cursor", "Cursor"),
    ("金铲铲", "我的安卓"),
    ("安卓", "我的安卓"),
    ("mumu", "MuMu"),
    ("playcover", "PlayCover"),
)


def detect_installed_browsers(host_platform: Optional[str] = None) -> List[Dict[str, Any]]:
    """Detect mainstream desktop browsers + universal Web (Playwright/CDP) without locking to Tabbit."""
    import platform as _pf
    import shutil as _sh

    plat = (host_platform or "").strip().lower()
    if not plat:
        sys_nm = _pf.system().lower()
        plat = "macos" if sys_nm == "darwin" else ("windows" if sys_nm == "windows" else "linux")

    found: List[Dict[str, Any]] = []
    if plat == "macos":
        candidates = [
            ("tabbit", "Tabbit (页问)", "Tabbit Browser", ("/Applications/Tabbit Browser.app", "/Applications/Tabbit.app")),
            ("chrome", "Chrome", "Google Chrome", ("/Applications/Google Chrome.app",)),
            ("edge", "Edge", "Microsoft Edge", ("/Applications/Microsoft Edge.app",)),
            ("safari", "Safari", "Safari", ("/Applications/Safari.app", "/System/Cryptexes/App/System/Applications/Safari.app")),
            ("arc", "Arc", "Arc", ("/Applications/Arc.app",)),
            ("firefox", "Firefox", "Firefox", ("/Applications/Firefox.app",)),
            ("brave", "Brave", "Brave Browser", ("/Applications/Brave Browser.app",)),
            ("chromium", "Chromium", "Chromium", ("/Applications/Chromium.app",)),
        ]
        for bid, label, app_name, paths in candidates:
            if any(os.path.exists(p) for p in paths):
                found.append({
                    "id": bid,
                    "label": label,
                    "app_name": app_name,
                    "kind": "desktop_browser",
                    "platform": "macos",
                    "installed": True,
                })
    elif plat == "windows":
        candidates = [
            ("chrome", "Chrome", "Chrome", (r"C:\Program Files\Google\Chrome\Application\chrome.exe", r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe")),
            ("edge", "Edge", "Edge", (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe", r"C:\Program Files\Microsoft\Edge\Application\msedge.exe")),
            ("firefox", "Firefox", "Firefox", (r"C:\Program Files\Mozilla Firefox\firefox.exe",)),
            ("brave", "Brave", "Brave", (r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe",)),
        ]
        for bid, label, app_name, paths in candidates:
            if any(os.path.exists(p) for p in paths):
                found.append({
                    "id": bid,
                    "label": label,
                    "app_name": app_name,
                    "kind": "desktop_browser",
                    "platform": "windows",
                    "installed": True,
                })
    else:
        for bid, label, app_name, bins in (
            ("chrome", "Chrome", "google-chrome", ("google-chrome", "google-chrome-stable")),
            ("edge", "Edge", "microsoft-edge", ("microsoft-edge",)),
            ("chromium", "Chromium", "chromium", ("chromium", "chromium-browser")),
            ("firefox", "Firefox", "firefox", ("firefox",)),
            ("brave", "Brave", "brave-browser", ("brave-browser",)),
        ):
            if any(_sh.which(b) for b in bins):
                found.append({
                    "id": bid,
                    "label": label,
                    "app_name": app_name,
                    "kind": "desktop_browser",
                    "platform": "linux",
                    "installed": True,
                })

    # Universal cross-platform Web engine (Playwright / Chrome / Edge / CDP — zero Tabbit dependency!)
    found.append({
        "id": "web",
        "label": "通用 Web",
        "app_name": "",
        "kind": "web_engine",
        "platform": "web",
        "installed": True,
    })

    # Optional Tabbit isolated browser engine (ONLY exposed when actually installed on host)
    has_tabbit = bool(
        _sh.which("tabbit-cli")
        or (Path.home() / ".local/bin/tabbit-cli").is_file()
        or os.path.exists("/Applications/Tabbit Browser.app")
        or os.path.exists("/Applications/Tabbit.app")
    )
    if has_tabbit:
        found.append({
            "id": "tabbit_iso",
            "label": "Tabbit",
            "app_name": "Tabbit Browser",
            "kind": "web_engine",
            "platform": "tabbit",
            "installed": True,
        })
    return found


def _infer_daemon_target_app(goal_text: str, drv: Any) -> Optional[str]:
    import re as _re_inf

    from messaging_groups import parse_group_send
    group = parse_group_send(goal_text)
    if group:
        if group.app:
            return group.app
        # Do not route by the text being sent. Only infer a unique visible client.
        from drivers.macos_driver import expand_macos_app_aliases
        names = {(getattr(w, "app_name", "") or "").strip().lower()
                 for w in (drv.list_windows() if hasattr(drv, "list_windows") else [])}
        clients = [app for app in ("WeChat", "WeCom", "DingTalk", "Feishu")
                   if names.intersection(expand_macos_app_aliases(app))]
        return clients[0] if len(clients) == 1 else None
    low = (goal_text or "").lower()
    for kw, app_nm in _DAEMON_APP_ALIASES:
        if kw in low:
            return app_nm
    # Generic browser / URL / web-environment intent ("打开浏览器", "访问...环境", "https://..."):
    # resolve to an active or installed desktop browser instead of falling back to whatever IDE is behind OmniPilot!
    wants_browser = bool(
        _re_inf.search(r"(浏览器|browser|网页|网站|https?://)", low)
        or (_re_inf.search(r"(访问|登录|打开)", low) and _re_inf.search(r"(环境|系统|后台|平台|门户|crm|erp|iam|portal|ops|jira|gitlab|grafana|k8s)", low))
    )
    if wants_browser:
        running_b = set()
        if hasattr(drv, "list_windows"):
            running_b = {
                (getattr(w, "app_name", "") or "").strip()
                for w in drv.list_windows()
                if (getattr(w, "app_name", "") or "").strip()
            }
        pref_b = _preferred_macos_browser_from_settings()
        if pref_b:
            if pref_b == "Tabbit Browser" and "页问浏览器" in running_b:
                return "页问浏览器"
            return pref_b
        # Priority order strictly prefers Tabbit / Chrome / Edge ahead of Arc and Safari
        priority_browsers = (
            "页问浏览器", "Tabbit Browser", "Tabbit",
            "Google Chrome", "Microsoft Edge", "Brave Browser", "Arc", "Firefox", "Safari", "Safari浏览器",
        )
        if running_b:
            for pb in priority_browsers:
                if pb in running_b and "safari" not in pb.lower():
                    return pb
            for pb in priority_browsers:
                if pb in running_b:
                    return pb
        installed = detect_installed_browsers("macos")
        for b in installed:
            nm = str(b.get("app_name") or "")
            if nm and "safari" not in nm.lower():
                return nm
        for b in installed:
            if b.get("kind") == "desktop_browser" and b.get("app_name"):
                return str(b["app_name"])
        return "Safari"
    if hasattr(drv, "list_windows"):
        wins = drv.list_windows()
        for w in wins:
            nm = (getattr(w, "app_name", "") or "").strip()
            if nm and "omnipilot" not in nm.lower() and nm.lower() in low:
                return nm
        for w in wins:
            nm = (getattr(w, "app_name", "") or "").strip()
            if nm and "omnipilot" not in nm.lower():
                return nm
    return None


def prepare_macos_target_session(
    drv: Any,
    goal: str,
    app: Optional[str],
    bg: bool,
    scene_mode: str = "office",
) -> Tuple[Optional[str], bool, Any]:
    """Shared Warm-Daemon & CLI target app resolution, closed-window reopen, and non-AX foreground focus upgrade.

    Guarantees 100% identical behavior whether invoked through AF_UNIX Warm Daemon or CLI `workbench.py copilot`.
    """
    import re as _re_focus

    eff_app = (app or "").strip() or None
    if not eff_app and (bg or getattr(drv, "platform_name", "") == "macos"):
        eff_app = _infer_daemon_target_app(goal, drv)
        if eff_app and hasattr(drv, "background_target_app"):
            drv.background_target_app = eff_app
    if bg and getattr(drv, "platform_name", "") == "macos" and scene_mode != "game":
        # An explicit background request never authorizes foreground promotion.
        drv.background_target_app = eff_app
        drv.background_mode = True
        atomic_ok = bool(getattr(drv, "atomic_restore_fallback", False))
        if eff_app:
            # Reopening a closed/hidden app window with `open -g` does not
            # activate the app. Only if `open -g` fails AND the user explicitly
            # enabled Qt归还 (`atomic_restore_fallback=True`), use a snapshot/restore
            # foreground reopen so closed-to-tray Qt windows (e.g. WeChat) recover cleanly.
            opened = _ensure_macos_app_window_visible(eff_app, drv, allow_foreground=False)
            if not opened and atomic_ok:
                snap_open = drv.snapshot_user_desktop_state() if hasattr(drv, "snapshot_user_desktop_state") else None
                try:
                    _ensure_macos_app_window_visible(eff_app, drv, allow_foreground=True)
                finally:
                    if snap_open is not None and hasattr(drv, "restore_user_desktop_state"):
                        drv.restore_user_desktop_state(snap_open)
        # The explicit Qt归还 switch is the user's consent for per-action
        # foreground leases with snapshot/restore. Without it stay AX-only.
        drv.strict_background = not atomic_ok
        return eff_app, True, None
    if eff_app and getattr(drv, "platform_name", "") == "macos":
        _ensure_macos_app_window_visible(eff_app, drv)

    explicit_open = bool(_re_focus.search(r"^\s*(打开|启动|切到|切换到|进入|open|launch|switch\s+to)", goal or "", flags=_re_focus.IGNORECASE))
    from chunk_runner import NON_AX_APP_RE
    is_non_ax_app = bool(eff_app and NON_AX_APP_RE.search(eff_app))
    session_restore_snap = None
    eff_bg = bool(bg)
    if getattr(drv, "platform_name", "") == "macos" and eff_app:
        if explicit_open:
            # An open-style goal ("打开/进入 <app>") only needs foreground activation when the target
            # has no visible window to drive. If the caller explicitly asked for background mode and
            # the window is already on screen, yanking focus would grab the user's cursor for nothing
            # and silently violate the no-steal guarantee.
            if bg and _has_visible_window_for_app(eff_app, drv):
                eff_bg = True
                drv.background_mode = True
            else:
                eff_bg = False
                drv.background_mode = False
                drv.focus_app(eff_app)
                time.sleep(0.12)
        elif eff_bg and scene_mode != "game":
            need_fg = is_non_ax_app
            if not need_fg:
                try:
                    probe_ax = drv.dump_ui_tree(app_name=eff_app, max_nodes=12)
                    interactive_ax = [n for n in probe_ax if n.role in ("button", "textfield", "link", "menuitem", "tab")]
                    if len(interactive_ax) < 2:
                        need_fg = True
                except Exception:
                    pass
            if need_fg:
                if hasattr(drv, "snapshot_user_desktop_state"):
                    session_restore_snap = drv.snapshot_user_desktop_state()
                eff_bg = False
                drv.background_mode = False
                drv.focus_app(eff_app)
                time.sleep(0.12)
        elif not eff_bg:
            # Foreground task with a known target app (even when goal doesn't start with "打开/启动",
            # e.g. app="系统设置", goal="在系统设置左侧点击通用") MUST focus eff_app so CGEventPost hits it!
            drv.background_mode = False
            drv.focus_app(eff_app)
            time.sleep(0.15)
    return eff_app, eff_bg, session_restore_snap


def _degrade_non_ax_background_to_qt_lease(drv: Any, app: Optional[str], bg: bool) -> bool:
    """Upgrade a strict-background run on a Qt/non-AX app to per-action Qt leases.

    WeChat/DingTalk/Feishu expose no AX input tree and commonly ignore
    `CGEventPostToPid` keyboard events, so a strict background run could never
    type anything and used to stop at the preflight. Granting the snapshot /
    restore lease keeps the no-long-term-steal promise (the user's focus and
    cursor are put back after every action) while still letting the task finish.
    """
    if not bg or not app:
        return False
    if bool(getattr(drv, "atomic_restore_fallback", False)):
        return False
    from chunk_runner import NON_AX_APP_RE
    if not NON_AX_APP_RE.search(str(app)):
        return False
    if not hasattr(drv, "snapshot_user_desktop_state"):
        return False
    drv.atomic_restore_fallback = True
    drv.strict_background = False
    return True


def _cleanup_ephemeral_browser_driver(drv: Any, keep_open: bool = False) -> None:
    """Release ephemeral browser handles inside Warm Daemon so 8GB M2 never leaks Chromium RAM or orphan tabs."""
    if drv is None:
        return
    pname = str(getattr(drv, "platform_name", "") or "").lower()
    if pname == "web" and hasattr(drv, "close"):
        try:
            drv.close()
        except Exception:
            pass
    elif pname == "tabbit" and (not keep_open) and hasattr(drv, "close"):
        try:
            drv.close()
        except Exception:
            pass


def default_socket_path() -> Path:
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return Path(f"/tmp/omni-ui-pilot-{uid}.sock")


def default_pid_path() -> Path:
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return Path(f"/tmp/omni-ui-pilot-{uid}.pid")


def shared_history_path() -> Path:
    return Path.home() / ".config" / "omni-ui-pilot" / "history.json"


def load_shared_history(limit: int = 20) -> List[Dict[str, Any]]:
    p = shared_history_path()
    try:
        if not p.exists():
            return []
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            return []
        return [x for x in data if isinstance(x, dict)][: max(1, int(limit))]
    except Exception:
        return []


def append_shared_history(
    *,
    title: str,
    platform: str,
    status: str,
    reason: str,
    duration_ms: float,
    report_path: str = "",
    time_str: Optional[str] = None,
) -> None:
    """Persist CLI / Agent / Warm-Daemon runs into ~/.config/omni-ui-pilot/history.json (deduped by report_path)."""
    try:
        p = shared_history_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        existing = load_shared_history(limit=30)
        clean_rep = str(report_path or "").strip()
        if clean_rep.startswith("file://"):
            clean_rep = clean_rep[7:]
        entry = {
            "status": str(status or "DONE").upper(),
            "reason": str(reason or "")[:240],
            "duration_ms": round(float(duration_ms or 0.0), 2),
            "time": time_str or time.strftime("%H:%M:%S"),
            "platform": str(platform or "macos"),
            "title": str(title or "任务")[:160],
            "report_path": clean_rep,
        }
        deduped = [entry]
        for old in existing:
            old_rep = str(old.get("report_path") or "").strip()
            if clean_rep and old_rep and old_rep == clean_rep:
                continue
            if (not clean_rep) and old.get("time") == entry["time"] and old.get("title") == entry["title"]:
                continue
            deduped.append(old)
            if len(deduped) >= 24:
                break
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(deduped, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(p)
    except Exception:
        pass


def _load_recipe_dict(path: Path) -> Dict[str, Any]:
    from protocol import ActionStep, ReobserveAssertion
    data = json.loads(path.read_text(encoding="utf-8"))
    steps: List[ActionStep] = []
    for i, raw in enumerate(data.get("steps") or []):
        steps.append(
            ActionStep(
                step_id=str(raw.get("step_id") or f"STEP-{i+1:02d}"),
                action=str(raw["action"]),
                selector=dict(raw.get("selector") or {}),
                to_selector=dict(raw.get("to_selector") or {}),
                delta_x=float(raw.get("delta_x", 0.0)),
                delta_y=float(raw.get("delta_y", 0.0)),
                duration_ms=int(raw.get("duration_ms", 240)),
                text=raw.get("text"),
                secret_env=raw.get("secret_env"),
                keys=raw.get("keys"),
                expected_change=str(raw.get("expected_change", "micro")),
                expect_window_change=bool(raw.get("expect_window_change", False)),
                expect_modal=bool(raw.get("expect_modal", False)),
                required=bool(raw.get("required", True)),
                risk_hint=str(raw.get("risk_hint", "")),
                settle_ms=int(raw.get("settle_ms", 40)),
                max_macro_settle_ms=int(raw.get("max_macro_settle_ms", 220)),
            )
        )
    assertions: List[ReobserveAssertion] = []
    for j, raw_a in enumerate(data.get("reobserve_assertions") or []):
        roi_raw = raw_a.get("roi_norm")
        roi_t = tuple(float(v) for v in roi_raw) if isinstance(roi_raw, (list, tuple)) and len(roi_raw) == 4 else None
        assertions.append(
            ReobserveAssertion(
                assertion_id=str(raw_a.get("assertion_id") or f"ASSERT-{j+1:02d}"),
                kind=str(raw_a["kind"]),
                expected=str(raw_a.get("expected", "")),
                role=raw_a.get("role"),
                min_delta=int(raw_a.get("min_delta", 3)),
                must_pass=bool(raw_a.get("must_pass", True)),
                from_selector=dict(raw_a.get("from_selector") or {}),
                to_selector=dict(raw_a.get("to_selector") or {}),
                template_path=raw_a.get("template_path"),
                min_confidence=float(raw_a.get("min_confidence", 0.78)),
                roi_norm=roi_t,
            )
        )
    return {"meta": data, "steps": steps, "assertions": assertions}


def _load_default_permission_mode() -> Optional[str]:
    try:
        cfg_p = Path.home() / ".config" / "omni-ui-pilot" / "settings.json"
        if cfg_p.is_file():
            data = json.loads(cfg_p.read_text(encoding="utf-8"))
            pm = str(data.get("permission_mode") or "").strip().lower()
            if pm in ("readonly", "standard", "full"):
                return pm
    except Exception:
        pass
    return None


def _resolve_req_permission_mode(req: Dict[str, Any], auth_list: Sequence[str]) -> Optional[str]:
    explicit = str(req.get("permission_mode") or "").strip().lower()
    if explicit in ("readonly", "standard", "full"):
        return explicit
    for tok in auth_list:
        t = str(tok).strip().lower()
        if t.startswith("mode:") and t[5:].strip() in ("readonly", "standard", "full"):
            return t[5:].strip()
    return _load_default_permission_mode()


class OmniWarmDaemon:
    """Single-process pre-warmed AF_UNIX RPC server with 0% idle CPU and automatic idle shutdown."""

    def __init__(
        self,
        socket_path: Optional[Path] = None,
        pid_path: Optional[Path] = None,
        idle_timeout_sec: float = 1800.0,
    ) -> None:
        self.socket_path = Path(socket_path) if socket_path else default_socket_path()
        self.pid_path = Path(pid_path) if pid_path else default_pid_path()
        raw_idle = float(idle_timeout_sec)
        self.idle_timeout_sec = 0.0 if raw_idle <= 0.0 else max(0.5, raw_idle)
        self._initial_ppid = os.getppid() if hasattr(os, "getppid") else 0
        try:
            self._is_session_leader = hasattr(os, "getsid") and (os.getsid(0) == os.getpid())
        except OSError:
            self._is_session_leader = False
        self._parent_bound = (not self._is_session_leader) and (self._initial_ppid > 1) and (self.idle_timeout_sec >= 60.0)
        self.started_at = time.time()
        self.requests_served = 0
        self._stop_flag = False
        self._driver_cache: Dict[Tuple[Any, ...], Any] = {}
        self._ui_lock = threading.Lock()
        self._ui_queue: "queue.Queue[Tuple[Dict[str, Any], threading.Event, Dict[str, Any]]]" = queue.Queue()
        self._ui_busy = False
        self._state_lock = threading.Lock()
        self._active_requests = 0
        self._last_activity = time.time()
        self._prewarm_lock = threading.Lock()
        self._prewarmed_frame: Optional[Any] = None
        self._prewarmed_ts: float = 0.0
        self._watch_mgr: Optional[Any] = None
        self._sys_audio_mgr: Optional[Any] = None

    def _prewarm_services(self) -> None:
        try:
            from kb_retriever import prewarm_dlp_env_cache_async
            prewarm_dlp_env_cache_async()
        except Exception:
            pass
        if self.idle_timeout_sec < 60.0:
            return
        # No configured endpoint means there is no connection to prewarm.
        if not (Path.home() / ".config" / "omni-ui-pilot" / "settings.json").is_file():
            return
        try:
            from asr_refiner import prewarm_gateway_audio_conn_async
            cfg, key = _load_omni_settings_and_key()
            prewarm_gateway_audio_conn_async(str(cfg.get("endpoint") or "").strip(), key)
        except Exception:
            # Optional warm-up must not prevent local operation.
            pass

    def _get_sys_audio_mgr(self) -> Any:
        if self._sys_audio_mgr is None:
            from sys_audio_buffer import SysAudioManager
            self._sys_audio_mgr = SysAudioManager()
        return self._sys_audio_mgr

    def _get_watch_mgr(self) -> Any:
        if self._watch_mgr is None:
            from ocr_engine import extract_ocr_boxes_from_frame
            from proactive_sentinel import ScreenWatchManager
            from jarvis_brain import write_jarvis_hud_state
            from jarvis_tts import get_jarvis_speaker
            from task_ledger import record_task_finish, record_task_start

            def _capture_for_sentinel(app_name: Optional[str]) -> Any:
                # Non-intrusive: skip tick if foreground UI operation is currently active!
                with self._state_lock:
                    if self._ui_busy:
                        return None
                r = self._handle_request_safe({"op": "_sentinel-capture", "app": app_name or ""})
                return r.get("frame") if isinstance(r, dict) and r.get("ok") else None

            def _ocr_for_sentinel(img_bytes: bytes) -> str:
                from protocol import FramePacket
                fp = FramePacket(
                    image_bytes=img_bytes, mime_type="image/jpeg",
                    frame_w=960, frame_h=540, logical_origin_x=0.0, logical_origin_y=0.0,
                    logical_w=960.0, logical_h=540.0, scale_factor=1.0, dhash64=0, timestamp_ms=int(time.time() * 1000),
                )
                boxes = extract_ocr_boxes_from_frame(fp)
                return "\n".join(b.text for b in boxes if getattr(b, "text", ""))[:2200]

            def _on_sentinel_trigger(watch: Dict[str, Any], res: Dict[str, Any]) -> None:
                desc = str(watch.get("description") or watch.get("condition") or "屏幕监控条件")
                kw = str(res.get("matched_keyword") or "").strip()
                msg = f"盯屏哨兵触发提醒：「{desc}」已达成" + (f"（检测到 {kw}）" if kw else "") + "。"
                tid = record_task_start(f"盯屏提醒: {desc}", kind="SENTINEL", target_app=str(watch.get("target_app") or ""))
                record_task_finish(tid, status="PASS", summary=msg, duration_ms=0.0)
                write_jarvis_hud_state(
                    state="speaking",
                    kicker="TIANSHU · SENTINEL ALERT",
                    text=msg,
                    sub="零 Token 后台守望已命中 · 点击磁核收起",
                    route="SENTINEL",
                )
                try:
                    get_jarvis_speaker().speak_async(
                        msg,
                        on_done=lambda _ok: write_jarvis_hud_state(
                            state="idle", kicker="TIANSHU · STANDBY", text="", sub="", route="IDLE",
                        ),
                    )
                except Exception:
                    pass

            self._watch_mgr = ScreenWatchManager(
                capture_fn=_capture_for_sentinel,
                ocr_fn=_ocr_for_sentinel,
                on_trigger_fn=_on_sentinel_trigger,
                poll_interval_sec=3.0,
            )
        return self._watch_mgr

    def _run_safe_dry_run(self) -> Dict[str, Any]:
        """Zero-Click Real-Screen Dry-Run onboarding: detects real UI controls & flashes aim rings without clicking!"""
        from hud_overlay import show_hud_ring
        from task_ledger import record_task_finish, record_task_start

        t0 = time.perf_counter()
        tid = record_task_start("真屏安全演练 (Zero-Click Dry-Run)", kind="DRY_RUN")
        drv = self._get_driver(platform="auto", background_mode=False, privacy_guard=True)
        frame = drv.capture_frame(app_name=None, max_long_edge=1280)
        if getattr(frame, "privacy_masked", False):
            msg = "当前前台为敏感隐私窗口，已自动黑屏保护跳过演练。"
            record_task_finish(tid, status="REVIEW", summary=msg, duration_ms=(time.perf_counter() - t0) * 1000.0)
            return {"ok": True, "zero_clicks": True, "privacy_masked": True, "previewed_targets": [], "summary": msg}

        nodes = drv.dump_ui_tree(app_name=None, max_nodes=80)
        picked: List[Dict[str, Any]] = []
        used_pts: List[Tuple[float, float]] = []
        preferred_roles = {"button", "textfield", "searchfield", "tab", "link", "checkbox", "menuitem"}
        for n in nodes:
            nm = (getattr(n, "name", "") or "").strip()
            rl = (getattr(n, "role", "") or "").strip().lower()
            bx, by, bw, bh = getattr(n, "bounds", (0.0, 0.0, 0.0, 0.0))
            if not nm or bw < 16 or bh < 12 or bw > 900 or bh > 260:
                continue
            if any(bad in nm.lower() for bad in ("omnipilot", "omnijarvis")):
                continue
            cx, cy = bx + bw / 2.0, by + bh / 2.0
            if cx < 10 or cy < 10:
                continue
            if any(abs(cx - px) < 70 and abs(cy - py) < 40 for px, py in used_pts):
                continue
            if rl in preferred_roles or len(picked) < 3:
                picked.append({"name": nm[:28], "role": rl or "ax", "x": round(cx, 1), "y": round(cy, 1)})
                used_pts.append((cx, cy))
                if len(picked) >= 3:
                    break

        ocr_box_count = 0
        if len(picked) < 3:
            try:
                from ocr_engine import extract_ocr_boxes_from_frame
                ocr_boxes = extract_ocr_boxes_from_frame(frame)
                ocr_box_count = len(ocr_boxes)
                for ob in ocr_boxes:
                    txt = (getattr(ob, "text", "") or "").strip()
                    bx, by, bw, bh = getattr(ob, "logical_bounds", (0.0, 0.0, 0.0, 0.0))
                    if len(txt) < 2 or len(txt) > 24 or bw < 18 or bh < 10 or bw > 420:
                        continue
                    if any(bad in txt.lower() for bad in ("omnipilot", "omnijarvis")):
                        continue
                    cx, cy = bx + bw / 2.0, by + bh / 2.0
                    if cx < 20 or cy < 36:
                        continue
                    if any(abs(cx - px) < 110 and abs(cy - py) < 60 for px, py in used_pts):
                        continue
                    picked.append({"name": txt[:24], "role": "vision_ocr", "x": round(cx, 1), "y": round(cy, 1)})
                    used_pts.append((cx, cy))
                    if len(picked) >= 3:
                        break
            except Exception:
                pass

        for idx, pt in enumerate(picked):
            show_hud_ring(
                drv,
                pt["x"],
                pt["y"],
                label=f"Dry-Run #{idx + 1}: {pt['name'][:14]}",
                duration_ms=900,
                radius=26.0,
                mode="teach",
                blocking=False,
            )
            time.sleep(0.18)

        dur_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        names = "、".join(p["name"] for p in picked) if picked else "当前屏幕区域"
        summary = (
            f"真屏安全演练通过：实时探测 {len(nodes)} 个原生控件"
            + (f" + {ocr_box_count} 处端侧 Vision OCR 元素" if ocr_box_count else "")
            + f"，已画圈瞄准「{names}」，全程零点击零干扰（{dur_ms:.0f} ms）。"
        )
        record_task_finish(tid, status="PASS", summary=summary, duration_ms=dur_ms)
        return {
            "ok": True,
            "zero_clicks": True,
            "frame_size": f"{frame.frame_w}x{frame.frame_h}",
            "ui_node_count": len(nodes),
            "ocr_box_count": ocr_box_count,
            "previewed_targets": picked,
            "duration_ms": dur_ms,
            "summary": summary,
        }

    def _get_driver(
        self,
        platform: str = "auto",
        background_mode: bool = False,
        target_app: Optional[str] = None,
        atomic_restore: bool = False,
        privacy_guard: bool = True,
        ssh_target: Optional[str] = None,
        ssh_port: int = 22,
        ssh_user: Optional[str] = None,
        ssh_cred_id: Optional[str] = None,
        ssh_auth_mode: Optional[str] = None,
        ssh_key_path: Optional[str] = None,
        harmony_serial: Optional[str] = None,
        android_serial: Optional[str] = None,
        ios_udid: Optional[str] = None,
        wda_url: Optional[str] = None,
        task_name: Optional[str] = None,
    ) -> Any:
        eff_task = (task_name or "").strip() or f"omni-bg-{os.getpid()}-{self.requests_served}"
        norm_ssh_target = (ssh_target or "").strip() or None
        norm_ssh_port = int(ssh_port or 22)
        norm_ssh_user = (ssh_user or "").strip() or None
        norm_cred_id = (ssh_cred_id or "").strip() or None
        norm_auth_mode = (ssh_auth_mode or "key").strip().lower()
        norm_key_path = (ssh_key_path or "").strip() or None
        norm_hm_serial = (harmony_serial or "").strip() or None
        norm_and_serial = (android_serial or "").strip() or None
        norm_ios_udid = (ios_udid or "").strip() or None
        norm_wda_url = (wda_url or "").strip() or None
        key = (
            (platform or "auto").lower(),
            bool(background_mode),
            bool(atomic_restore),
            bool(privacy_guard),
            norm_ssh_target or "",
            norm_ssh_port,
            norm_ssh_user or "",
            norm_cred_id or "",
            norm_auth_mode,
            norm_key_path or "",
            norm_hm_serial or "",
            norm_and_serial or "",
            norm_ios_udid or "",
            norm_wda_url or "",
        )
        drv = self._driver_cache.get(key)
        if drv is None:
            drv = create_driver(
                platform=platform,
                ssh_target=norm_ssh_target,
                ssh_port=norm_ssh_port,
                ssh_user=norm_ssh_user,
                ssh_cred_id=norm_cred_id,
                ssh_auth_mode=norm_auth_mode,
                ssh_key_path=norm_key_path,
                harmony_serial=norm_hm_serial,
                android_serial=norm_and_serial,
                ios_udid=norm_ios_udid,
                wda_url=norm_wda_url,
                privacy_guard=privacy_guard,
                background_mode=background_mode,
                target_app=target_app,
                atomic_restore_fallback=atomic_restore,
                task_name=eff_task,
                auto_cleanup_atexit=False,
            )
            # If Tabbit CLI binary exists on disk while Tabbit Browser app is currently closed,
            # transparently fall back to low-mem headless Playwright WebDriver so background web tasks still run!
            if (platform or "").strip().lower() == "tabbit" and getattr(drv, "platform_name", "") == "tabbit":
                try:
                    if not bool(drv.doctor().get("ready", False)):
                        drv = create_driver(
                            platform="web",
                            privacy_guard=privacy_guard,
                            auto_cleanup_atexit=False,
                        )
                except Exception:
                    pass
            # Only cache lightweight native drivers (never hold long-lived browser handles)
            # Concurrent doctor requests must not mutate a running Mac driver's target or AX cache.
            if getattr(drv, "platform_name", "") in ("windows", "linux"):
                self._driver_cache[key] = drv
        else:
            if hasattr(drv, "background_target_app"):
                drv.background_target_app = (target_app or "").strip() or None
            if hasattr(drv, "invalidate_ocr_cache"):
                drv.invalidate_ocr_cache()
            if hasattr(drv, "reset_takeover_baseline"):
                drv.reset_takeover_baseline()
        return drv

    def handle_request(self, req: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.perf_counter()
        self.requests_served += 1
        op = str(req.get("op") or "ping").strip().lower()

        if op == "ping":
            from version import OMNI_VERSION
            return {
                "ok": True,
                "warm": True,
                "version": OMNI_VERSION,
                "supports_copilot": True,
                "supports_learn_lexicon": True,
                "supports_v21_host": True,
                "supports_test_model": True,
                "supports_list_models": True,
                "supports_game_hud": True,
                "supports_jarvis": True,
                "pid": os.getpid(),
                "uptime_sec": round(time.time() - self.started_at, 2),
                "requests_served": self.requests_served,
                "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }

        if op == "list-models":
            import urllib.error as _uerr
            import urllib.request as _ureq
            from stream_copilot import _urlopen_lan_safe, normalize_openai_endpoints
            raw_ep = str(req.get("endpoint") or "").strip()
            key_env = str(req.get("api_key_env") or "OPENAI_API_KEY").strip()
            direct_key = str(req.get("api_key") or "").strip()
            if not raw_ep:
                return {"ok": False, "models": [], "message": "请先填写 Endpoint（例如 https://.../v1 或完整 /v1/chat/completions）"}
            _, models_ep = normalize_openai_endpoints(raw_ep)
            api_key, error = _probe_credential(req, key_env, direct_key)
            if error:
                return {"ok": False, "models": [], "message": error}
            headers = {"Accept": "application/json"}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
            mt0 = time.perf_counter()
            candidates = [models_ep]
            alt_ep = raw_ep.rstrip("/") + "/models"
            if alt_ep not in candidates and not raw_ep.rstrip("/").endswith("/chat/completions"):
                candidates.append(alt_ep)
            last_err = ""
            last_code = 0
            for cand_url in candidates:
                m_req = _ureq.Request(cand_url, headers=headers, method="GET")
                try:
                    with _urlopen_lan_safe(m_req, timeout=15) as resp:
                        raw_body = resp.read().decode("utf-8", errors="replace")
                        obj = json.loads(raw_body)
                        items_out: List[Dict[str, Any]] = []
                        raw_list = obj.get("data") if isinstance(obj, dict) else (obj if isinstance(obj, list) else None)
                        if raw_list is None and isinstance(obj, dict) and isinstance(obj.get("models"), list):
                            raw_list = obj.get("models")
                        for it in (raw_list or []):
                            if isinstance(it, str):
                                mid = it.strip()
                                if mid:
                                    items_out.append({"id": mid, "owned_by": "", "status": "", "vision": False})
                                continue
                            if not isinstance(it, dict):
                                continue
                            mid = str(it.get("id") or it.get("name") or it.get("model") or "").strip()
                            if not mid:
                                continue
                            st = it.get("status")
                            st_val = str(st.get("value") if isinstance(st, dict) else (st or ""))
                            arch = it.get("architecture") if isinstance(it.get("architecture"), dict) else {}
                            mods = arch.get("input_modalities") if isinstance(arch.get("input_modalities"), list) else []
                            low_id = mid.lower()
                            is_vis = (
                                "image" in [str(x).lower() for x in mods]
                                or any(
                                    k in low_id
                                    for k in (
                                        "vl", "vision", "gpt-4o", "gpt-4.1", "gpt-5", "gpt-6",
                                        "claude", "gemini", "qwen3.5-omni", "qwen3.6", "qwen3.7",
                                        "qwen3.8", "qwen4", "v4.1", "glm-5.3-flash", "kimi-k2.5",
                                        "kimi-k2.6", "kimi-k3", "ui-tars",
                                    )
                                )
                            )
                            if not st_val:
                                if low_id == "gpt-6-luna":
                                    st_val = "★首选·$0.1高准度"
                                elif low_id == "deepseek-v4.1-flash-1017":
                                    st_val = "★推荐·极速备胎"
                                elif low_id == "qwen3.6-flash":
                                    st_val = "高性价比视觉"
                            items_out.append({
                                "id": mid,
                                "owned_by": str(it.get("owned_by") or ""),
                                "status": st_val,
                                "vision": is_vis,
                            })
                        _pin_rank = {"gpt-6-luna": 0, "deepseek-v4.1-flash-1017": 1, "qwen3.6-flash": 2, "gpt-6.2-sol": 3}
                        items_out.sort(key=lambda x: (_pin_rank.get(x["id"].lower(), 10 if x["vision"] else 20), x["id"].lower()))
                        ms = round((time.perf_counter() - mt0) * 1000.0, 1)
                        return {
                            "ok": True,
                            "models": items_out,
                            "count": len(items_out),
                            "models_url": cand_url,
                            "latency_ms": ms,
                            "message": f"已获取 {len(items_out)} 个可用模型 · {ms}ms",
                        }
                except _uerr.HTTPError as he:
                    last_code = he.code
                    if he.code in (401, 403):
                        ms = round((time.perf_counter() - mt0) * 1000.0, 1)
                        return {"ok": False, "status_code": he.code, "models": [], "latency_ms": ms, "message": f"鉴权失败 HTTP {he.code}：请检查 API 密钥是否有效"}
                    last_err = f"HTTP {he.code}"
                except Exception as exc:
                    last_err = str(exc)[:140]
            ms = round((time.perf_counter() - mt0) * 1000.0, 1)
            msg = f"获取模型列表失败（{last_err or '未知错误'}），若网关未开放 /models 接口可直接手动输入模型名"
            return {"ok": False, "status_code": last_code, "models": [], "latency_ms": ms, "message": msg}

        if op == "test-model":
            import urllib.error as _uerr
            import urllib.request as _ureq
            from stream_copilot import _urlopen_lan_safe, normalize_openai_endpoints
            raw_ep = str(req.get("endpoint") or "").strip()
            mdl = str(req.get("model") or "").strip()
            key_env = str(req.get("api_key_env") or "OPENAI_API_KEY").strip()
            direct_key = str(req.get("api_key") or "").strip()
            if not raw_ep:
                return {"ok": False, "message": "请先填写模型 Endpoint（例如 https://.../v1 或 /v1/chat/completions）"}
            ep, models_ep = normalize_openai_endpoints(raw_ep)
            api_key, error = _probe_credential(req, key_env, direct_key)
            if error:
                return {"ok": False, "message": error, "latency_ms": 0.0}
            headers = {"Content-Type": "application/json"}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
            mt0 = time.perf_counter()
            # Fast lazy-load pre-probe: Strata / llama-swap / vLLM expose /models in <20ms and report unloaded weights without triggering a 50s cold load
            if models_ep:
                try:
                    m_req = _ureq.Request(models_ep, headers={k: v for k, v in headers.items() if k != "Content-Type"}, method="GET")
                    with _urlopen_lan_safe(m_req, timeout=2.5) as m_resp:
                        m_raw = m_resp.read().decode("utf-8", errors="replace")
                        m_obj = json.loads(m_raw)
                        entries = m_obj.get("data") if isinstance(m_obj, dict) else None
                        if isinstance(entries, list) and entries:
                            matched = None
                            for it in entries:
                                if isinstance(it, dict) and mdl and str(it.get("id") or "") == mdl:
                                    matched = it
                                    break
                            if matched is None and not mdl and len(entries) == 1 and isinstance(entries[0], dict):
                                matched = entries[0]
                            if matched is not None:
                                st = matched.get("status")
                                st_val = str(st.get("value") if isinstance(st, dict) else (st or "")).lower()
                                if st_val == "unloaded":
                                    ms = round((time.perf_counter() - mt0) * 1000.0, 1)
                                    m_id = str(matched.get("id") or mdl or "default")
                                    return {
                                        "ok": True,
                                        "status_code": 200,
                                        "lazy_load": True,
                                        "latency_ms": ms,
                                        "message": f"模型网关已连通 ({m_id}) · 懒加载待命中（首次执行自动加载） · {ms}ms",
                                    }
                except Exception:
                    pass

            eff_test_mdl = (mdl or "gpt-6-luna").strip()
            tm_low = eff_test_mdl.lower()
            if any(k in tm_low for k in ("gpt-5", "gpt-6", "o1", "o3", "o4")):
                ping_payload: Dict[str, Any] = {
                    "model": eff_test_mdl,
                    "max_completion_tokens": 16,
                    "reasoning_effort": "low",
                    "messages": [{"role": "user", "content": "ping"}],
                }
            else:
                ping_payload = {
                    "model": eff_test_mdl,
                    "max_tokens": 8,
                    "temperature": 0.0,
                    "messages": [{"role": "user", "content": "ping"}],
                }
                if "qwen" in tm_low:
                    ping_payload["enable_thinking"] = False
            body_bytes = json.dumps(ping_payload).encode("utf-8")
            u_req = _ureq.Request(ep, data=body_bytes, headers=headers, method="POST")
            try:
                with _urlopen_lan_safe(u_req, timeout=30) as resp:
                    code = int(getattr(resp, "status", 200))
                    ms = round((time.perf_counter() - mt0) * 1000.0, 1)
                    return {"ok": True, "status_code": code, "latency_ms": ms, "message": f"模型连通 PASS ({mdl or 'default'}) · HTTP {code} · {ms}ms"}
            except _uerr.HTTPError as he:
                ms = round((time.perf_counter() - mt0) * 1000.0, 1)
                if he.code in (401, 403):
                    msg = f"鉴权失败 HTTP {he.code}：请检查 API 密钥是否填写正确"
                else:
                    msg = f"接口返回 HTTP {he.code}（请检查模型名 '{mdl}' 或点「获取可用模型」核对）"
                return {"ok": False, "status_code": he.code, "latency_ms": ms, "message": msg}
            except Exception as exc:
                ms = round((time.perf_counter() - mt0) * 1000.0, 1)
                err_txt = str(exc)[:140]
                if "timed out" in err_txt.lower():
                    return {"ok": False, "latency_ms": ms, "message": "请求超时（若为 Strata/Ollama 懒加载大模型，首次加载需约 45-60 秒，请稍后再试）"}
                return {"ok": False, "latency_ms": ms, "message": f"连接失败：{err_txt}"}

        if op == "host-info":
            import platform as _pf
            import shutil as _sh
            sys_nm = _pf.system().lower()
            host_plat = "macos" if sys_nm == "darwin" else ("windows" if sys_nm == "windows" else "linux")
            os_label = f"macOS {_pf.mac_ver()[0]}" if host_plat == "macos" else f"{_pf.system()} {_pf.release()}"
            hdc_devices: List[str] = []
            adb_devices: List[Dict[str, Any]] = []
            ios_devices: List[Dict[str, Any]] = []
            mobile_toolchains: Dict[str, bool] = {"adb": False, "hdc": False, "ios": False}
            try:
                from drivers.harmony_driver import find_hdc_binary, list_harmony_devices
                mobile_toolchains["hdc"] = bool(find_hdc_binary())
                hdc_devices = list_harmony_devices()
            except Exception:
                pass
            try:
                from drivers.android_driver import find_adb_binary, list_android_devices
                mobile_toolchains["adb"] = bool(find_adb_binary())
                adb_devices = list_android_devices()
            except Exception:
                pass
            try:
                from drivers.ios_driver import _find_ios_tools, list_ios_devices
                itools = _find_ios_tools()
                mobile_toolchains["ios"] = bool(itools.get("idevice_id") or itools.get("tidevice") or itools.get("pymobiledevice3") or itools.get("full_xcode"))
                ios_devices = list_ios_devices(wda_url=os.environ.get("OMNI_WDA_URL"))
            except Exception:
                pass
            detected_browsers = detect_installed_browsers(host_plat)
            has_tabbit = any(b.get("id") == "tabbit" for b in detected_browsers)
            default_browser = next(
                (b["id"] for b in detected_browsers if b.get("kind") == "desktop_browser"),
                "web",
            )
            kb_dir_cur = ""
            try:
                from kb_retriever import resolve_configured_kb_dir
                kb_p = resolve_configured_kb_dir()
                kb_dir_cur = str(kb_p) if kb_p is not None else ""
            except Exception:
                kb_dir_cur = ""
            jh = jarvis_hud_status()
            return {
                "ok": True,
                "host_platform": host_plat,
                "host_os_label": os_label,
                "arch": _pf.machine(),
                "has_tabbit": has_tabbit,
                "detected_browsers": detected_browsers,
                "default_browser": default_browser,
                "kb_dir": kb_dir_cur,
                "hdc_devices": hdc_devices,
                "adb_devices": adb_devices,
                "ios_devices": ios_devices,
                "mobile_toolchains": mobile_toolchains,
                "jarvis_hud_running": bool(jh.get("running", False)),
                "jarvis_hud_installed": bool(jh.get("installed", False)),
                "recent_history": load_shared_history(limit=20),
                "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }

        if op == "kb-search":
            from kb_retriever import retrieve_kb_context, save_kb_dir_config
            if "save_kb_dir" in req:
                save_kb_dir_config(str(req.get("save_kb_dir") or ""))
            kb_res = retrieve_kb_context(
                req.get("kb_dir"),
                str(req.get("query") or ""),
                top_k=int(req.get("top_k", 3)),
            )
            kb_res["ok"] = True
            kb_res["daemon_dispatch_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
            return kb_res

        if op == "probe-remote":
            nodes_in = req.get("nodes") or []
            if (isinstance(nodes_in, list) and len(nodes_in) == 1 and
                    isinstance(nodes_in[0], dict) and "__hud_action" in nodes_in[0]):
                node = nodes_in[0]
                status = _sync_hud(node)
                result = {"__hud_result": node.get("request_id"), "observed": time.monotonic()}
                for key in ("ok", "installed", "running", "visible", "auto_disabled", "error"):
                    if key in status:
                        result[key] = status[key]
                return {"ok": status["ok"], "probes": [result]}
            # Silent zero-TCC bridge for Main Console hot-UI voiceprint controls (works without rebuilding OmniPilot.app!)
            for nd in nodes_in:
                if isinstance(nd, dict) and nd.get("__vp_action"):
                    vp_act = str(nd.get("__vp_action") or "").strip().lower()
                    cmd_path = Path.home() / ".cache" / "omni-ui-pilot" / "jarvis_cmd.json"
                    cmd_path.parent.mkdir(parents=True, exist_ok=True)
                    from voiceprint_guard import clear_owner_voiceprint, set_voiceprint_preferences, voiceprint_status
                    vp_res: Dict[str, Any]
                    if vp_act == "enroll":
                        if sys.platform == "darwin":
                            try:
                                vdm = VoiceDaemonManager()
                                if not vdm.status().get("running"):
                                    vdm.start()
                            except Exception:
                                pass
                            try:
                                start_jarvis_hud()
                            except Exception:
                                pass
                        cmd_path.write_text(json.dumps({"action": "start_enroll", "ts_ms": int(time.time() * 1000)}), encoding="utf-8")
                        vp_res = voiceprint_status()
                        vp_res["triggered"] = "start_enroll"
                    elif vp_act == "toggle":
                        cur = voiceprint_status()
                        if cur.get("enrolled"):
                            vp_res = set_voiceprint_preferences(enabled=not bool(cur.get("enabled")))
                            cmd_path.write_text(json.dumps({"action": "refresh_vp", "ts_ms": int(time.time() * 1000)}), encoding="utf-8")
                        else:
                            vp_res = cur
                    elif vp_act == "mode":
                        md = str(nd.get("mode") or "standard").strip().lower()
                        vp_res = set_voiceprint_preferences(mode=md)
                        cmd_path.write_text(json.dumps({"action": "refresh_vp", "ts_ms": int(time.time() * 1000)}), encoding="utf-8")
                    elif vp_act == "clear":
                        vp_res = clear_owner_voiceprint()
                        cmd_path.write_text(json.dumps({"action": "refresh_vp", "ts_ms": int(time.time() * 1000)}), encoding="utf-8")
                    elif vp_act == "verify_dictation":
                        verdict = _verify_dictation_voiceprint(
                            str(nd.get("clip_path") or ""),
                            str(nd.get("text") or ""),
                            seq=nd.get("seq", 0),
                            ptt=bool(nd.get("ptt", False)),
                        )
                        return {
                            "ok": True,
                            "probes": [verdict],
                            "voiceprint": verdict,
                            "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                        }
                    else:
                        vp_res = voiceprint_status()
                    return {"ok": True, "probes": [], "voiceprint": vp_res, "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2)}

                if isinstance(nd, dict) and nd.get("__v34_action"):
                    v34_act = str(nd.get("__v34_action") or "").strip().lower()
                    cmd_path = Path.home() / ".cache" / "omni-ui-pilot" / "jarvis_cmd.json"
                    cmd_path.parent.mkdir(parents=True, exist_ok=True)
                    if v34_act == "dry_run":
                        dr = self._handle_request_safe({"op": "dry-run"})
                        return {"ok": True, "probes": [], "dry_run": dr, "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2)}
                    if v34_act == "sys_audio_toggle":
                        mgr = self._get_sys_audio_mgr()
                        st_now = mgr.status()
                        sa_res = mgr.stop() if st_now.get("running") else mgr.start()
                        return {"ok": True, "probes": [], "sys_audio": sa_res, "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2)}
                    if v34_act == "asr_mode_toggle":
                        from asr_refiner import load_asr_mode, save_asr_mode
                        cur_m = load_asr_mode()
                        nxt_m = "auto" if cur_m == "precise" else "precise"
                        save_asr_mode(nxt_m)
                        return {"ok": True, "probes": [], "asr_mode": nxt_m, "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2)}
                    if v34_act == "persona_toggle":
                        from jarvis_brain import load_jarvis_persona, save_jarvis_persona
                        from jarvis_tts import get_jarvis_speaker
                        cur_p = load_jarvis_persona()
                        nxt_p = "butler" if cur_p == "pragmatic" else "pragmatic"
                        save_jarvis_persona(nxt_p)
                        sp = get_jarvis_speaker()
                        if hasattr(sp, "set_persona"):
                            sp.set_persona(nxt_p)
                            sp.prewarm_cues_async()
                        cmd_path.write_text(json.dumps({"action": "refresh_vp", "ts_ms": int(time.time() * 1000)}), encoding="utf-8")
                        return {"ok": True, "probes": [], "persona": nxt_p, "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2)}
                    if v34_act == "watch_cancel_all":
                        wc = self._get_watch_mgr().cancel_watch("all")
                        return {"ok": True, "probes": [], "watch_cancel": wc, "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2)}
                    if v34_act == "watch_add_quick":
                        cond = str(nd.get("condition") or "页面出现完成或成功时叫我").strip()
                        from proactive_sentinel import parse_watch_intent_zh
                        sp = parse_watch_intent_zh(cond)
                        created = self._get_watch_mgr().add_watch(**sp)
                        return {"ok": True, "probes": [], "watch_added": created, "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2)}
                    if v34_act == "night_auth_save":
                        ns_res = self.handle_request({"op": "night-shift", "action": "auth-save"})
                        return {"ok": bool(ns_res.get("ok")), "probes": [], "night_shift": ns_res, "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2)}
                    if v34_act == "night_auth_clear":
                        ns_res = self.handle_request({"op": "night-shift", "action": "auth-clear"})
                        return {"ok": True, "probes": [], "night_shift": ns_res, "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2)}
                    if v34_act == "night_deferred_replay":
                        ns_res = self.handle_request({"op": "night-shift", "action": "deferred-replay"})
                        return {"ok": bool(ns_res.get("ok")), "probes": [], "night_shift": ns_res, "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2)}
                    if v34_act == "night_deferred_clear":
                        # The installed shell forwards only probes to the console.
                        from night_shift import clear_deferred_unlock_tasks
                        request_id = nd.get("request_id")
                        ids = nd.get("expected_ids")
                        if type(request_id) is not int or request_id < 1 or not isinstance(ids, list) or not ids:
                            ns_res = {"ok": False, "error": "confirmation_required"}
                        else:
                            try:
                                ns_res = clear_deferred_unlock_tasks(expected_ids=ids)
                            except OSError:
                                ns_res = {"ok": False, "error": "queue_write_failed"}
                        ack = dict(ns_res, __deferred_clear_result=request_id)
                        return {"ok": ns_res["ok"], "probes": [ack], "night_shift": ns_res,
                                "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2)}

                if isinstance(nd, dict) and nd.get("__remote_action"):
                    r_act = str(nd.get("__remote_action") or "").strip().lower()
                    r_id = str(nd.get("id") or "")
                    r_plat = str(nd.get("platform") or "linux").strip().lower()
                    r_ssh = str(nd.get("ssh_target") or "").strip() or None
                    try:
                        r_port = int(nd.get("ssh_port") or 22)
                    except (TypeError, ValueError):
                        r_port = 22
                    r_user = str(nd.get("ssh_user") or "").strip() or None
                    r_cred = str(nd.get("ssh_cred_id") or r_id or "").strip() or None
                    r_auth = str(nd.get("ssh_auth_mode") or nd.get("auth_mode") or "key").strip().lower()
                    r_keyp = str(nd.get("ssh_key_path") or nd.get("key_path") or "").strip() or None
                    r_hm = str(nd.get("harmony_serial") or "").strip() or None
                    r_and = str(nd.get("android_serial") or "").strip() or None
                    r_ios = str(nd.get("ios_udid") or "").strip() or None
                    r_wda = str(nd.get("wda_url") or "").strip() or None
                    r_app = str(nd.get("app") or "").strip() or None
                    if r_act == "pair_android":
                        from drivers.android_driver import adb_pair_wireless
                        pr_res = adb_pair_wireless(str(nd.get("pair_addr") or nd.get("addr") or ""), str(nd.get("pair_code") or ""))
                        pr_res.update({"id": r_id, "__remote_mobile_result": True, "action": "pair_android"})
                        return {"ok": bool(pr_res.get("ok")), "probes": [pr_res], "remote_mobile": pr_res, "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2)}
                    if r_act == "connect_android":
                        from drivers.android_driver import adb_connect_wireless
                        c_res = adb_connect_wireless(str(nd.get("addr") or r_and or ""))
                        c_res.update({"id": r_id, "__remote_mobile_result": True, "action": "connect_android"})
                        return {"ok": bool(c_res.get("ok")), "probes": [c_res], "remote_mobile": c_res, "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2)}
                    if r_act == "connect_harmony":
                        from drivers.harmony_driver import hdc_connect_wireless
                        h_res = hdc_connect_wireless(str(nd.get("addr") or r_hm or ""))
                        h_res.update({"id": r_id, "__remote_mobile_result": True, "action": "connect_harmony"})
                        return {"ok": bool(h_res.get("ok")), "probes": [h_res], "remote_mobile": h_res, "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2)}
                    if r_act == "mobile_key":
                        key_nm = str(nd.get("key") or "").strip().lower()
                        if key_nm not in ("back", "home", "recents", "enter", "volume_up", "volume_down"):
                            mk_err = {"ok": False, "id": r_id, "error": f"unsupported_mobile_key:{key_nm}", "__remote_mobile_result": True, "action": "mobile_key"}
                            return {"ok": False, "probes": [mk_err], "remote_mobile": mk_err}
                        try:
                            mdrv = self._get_driver(platform=r_plat, harmony_serial=r_hm, android_serial=r_and, ios_udid=r_ios, wda_url=r_wda)
                            mdrv.send_hotkey([key_nm])
                            mk_ok = {"ok": True, "id": r_id, "key": key_nm, "__remote_mobile_result": True, "action": "mobile_key"}
                            return {"ok": True, "probes": [mk_ok], "remote_mobile": mk_ok}
                        except Exception as exc_mk:
                            mk_fail = {"ok": False, "id": r_id, "error": str(exc_mk), "__remote_mobile_result": True, "action": "mobile_key"}
                            return {"ok": False, "probes": [mk_fail], "remote_mobile": mk_fail}
                    if r_act == "save_auth":
                        from ssh_auth import derive_cred_id, store_ssh_password
                        cid = derive_cred_id(r_cred, r_ssh, r_port)
                        pw_val = str(nd.get("password") or "")
                        s_res = store_ssh_password(cid, pw_val)
                        # Invalidate cached SSH drivers for this node so updated password takes effect immediately
                        for k_c in [k for k in self._driver_cache if len(k) >= 8 and k[7] == cid]:
                            try:
                                d_old = self._driver_cache.pop(k_c)
                                if hasattr(d_old, "close"):
                                    d_old.close()
                            except Exception:
                                pass
                        s_res.update({"id": r_id, "__remote_auth_result": True, "action": "save_auth"})
                        return {"ok": bool(s_res.get("ok")), "probes": [s_res], "remote_auth": s_res, "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2)}
                    if r_act == "delete_auth":
                        from ssh_auth import delete_ssh_password, derive_cred_id
                        cid = derive_cred_id(r_cred, r_ssh, r_port)
                        del_r = delete_ssh_password(cid)
                        for k_c in [k for k in self._driver_cache if len(k) >= 8 and k[7] == cid]:
                            self._driver_cache.pop(k_c, None)
                        out_a = {"ok": True, "id": r_id, "cred_id": cid, "has_password": False, "__remote_auth_result": True, "action": "delete_auth", **del_r}
                        return {"ok": True, "probes": [out_a], "remote_auth": out_a, "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2)}
                    if r_act == "auth_status":
                        from ssh_auth import derive_cred_id, has_ssh_password
                        ids_in = nd.get("ids") if isinstance(nd.get("ids"), list) else ([r_id] if r_id else [])
                        status_map = {str(x): has_ssh_password(derive_cred_id(str(x))) for x in ids_in if x}
                        out_st = {"ok": True, "id": r_id, "has_password_map": status_map, "__remote_auth_result": True, "action": "auth_status"}
                        return {"ok": True, "probes": [out_st], "remote_auth": out_st, "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2)}
                    if r_act == "deploy_key":
                        from ssh_auth import deploy_ssh_public_key, derive_cred_id
                        cid = derive_cred_id(r_cred, r_ssh, r_port)
                        dk = deploy_ssh_public_key(
                            r_ssh or "",
                            r_port,
                            cred_id=cid,
                            auth_mode=r_auth if r_auth != "key" else "password",
                            key_path=r_keyp,
                            platform=r_plat,
                        )
                        dk.update({"id": r_id, "__remote_auth_result": True, "action": "deploy_key"})
                        return {"ok": bool(dk.get("ok")), "probes": [dk], "remote_auth": dk, "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2)}
                    if r_act == "doctor":
                        r_res = self.handle_request({
                            "op": "doctor",
                            "platform": r_plat,
                            "ssh_target": r_ssh,
                            "ssh_port": r_port,
                            "ssh_user": r_user,
                            "ssh_cred_id": r_cred,
                            "ssh_auth_mode": r_auth,
                            "ssh_key_path": r_keyp,
                            "harmony_serial": r_hm,
                            "android_serial": r_and,
                            "ios_udid": r_ios,
                            "wda_url": r_wda,
                        })
                        r_res["id"] = r_id
                        r_res["__remote_doctor_result"] = True
                        r_res["__silent"] = bool(nd.get("silent", False))
                        return {"ok": True, "probes": [r_res], "remote_doctor": r_res, "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2)}
                    if r_act == "inspect":
                        r_out = str(nd.get("out_dir") or f"/tmp/omni_bar_inspect_{int(time.time())}")
                        r_res = self.handle_request({
                            "op": "inspect",
                            "platform": r_plat,
                            "ssh_target": r_ssh,
                            "ssh_port": r_port,
                            "ssh_user": r_user,
                            "ssh_cred_id": r_cred,
                            "ssh_auth_mode": r_auth,
                            "ssh_key_path": r_keyp,
                            "harmony_serial": r_hm,
                            "android_serial": r_and,
                            "ios_udid": r_ios,
                            "wda_url": r_wda,
                            "app": r_app,
                            "out_dir": r_out,
                            "no_privacy_guard": True,
                        })
                        r_res["id"] = r_id
                        r_res["__remote_inspect_result"] = True
                        return {"ok": True, "probes": [r_res], "remote_inspect": r_res, "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2)}
                    return {"ok": False, "probes": [], "error": f"unsupported_remote_action:{r_act}"}

            def _parse_host_port(raw_target: str, raw_port: Any) -> Tuple[str, int]:
                tgt = (raw_target or "").strip()
                hp = tgt.split("@", 1)[-1] if "@" in tgt else tgt
                port_i = 22
                try:
                    port_i = int(raw_port or 22)
                except (TypeError, ValueError):
                    port_i = 22
                if hp.startswith("[") and "]:" in hp:
                    h_part, p_part = hp[1:].split("]:", 1)
                    if p_part.isdigit():
                        return h_part, int(p_part)
                    return h_part, port_i
                if hp.count(":") == 1:
                    h_part, p_part = hp.rsplit(":", 1)
                    if p_part.isdigit():
                        return h_part.strip(), int(p_part)
                return hp.strip(), port_i

            valid_nodes = [nd for nd in nodes_in[:12] if isinstance(nd, dict)]
            hdc_online: List[str] = []
            adb_online: Dict[str, str] = {}
            if any(str(nd.get("platform") or "").lower() == "harmonyos" for nd in valid_nodes):
                try:
                    from drivers.harmony_driver import list_harmony_devices
                    hdc_online = list_harmony_devices(timeout=2.0)
                except Exception:
                    hdc_online = []
            if any(str(nd.get("platform") or "").lower() == "android" for nd in valid_nodes):
                try:
                    from drivers.android_driver import list_android_devices
                    adb_online = {d["serial"]: d["state"] for d in list_android_devices(timeout=2.5)}
                except Exception:
                    adb_online = {}

            def _probe_one(nd: Dict[str, Any]) -> Dict[str, Any]:
                nid = str(nd.get("id") or "")
                kind = str(nd.get("platform") or "windows").strip().lower()
                if kind == "harmonyos":
                    ser = str(nd.get("harmony_serial") or "").strip()
                    online = (ser in hdc_online) if ser else bool(hdc_online)
                    return {"id": nid, "online": online, "latency_ms": 0 if online else -1, "transport": "hdc"}
                if kind == "android":
                    ser = str(nd.get("android_serial") or nd.get("harmony_serial") or "").strip()
                    if ser:
                        st = adb_online.get(ser, "")
                        return {"id": nid, "online": st == "device", "latency_ms": 0 if st == "device" else -1, "transport": "adb", "state": st or "offline"}
                    any_ok = any(st == "device" for st in adb_online.values())
                    return {"id": nid, "online": any_ok, "latency_ms": 0 if any_ok else -1, "transport": "adb"}
                if kind == "ios":
                    from drivers.ios_driver import DEFAULT_WDA_URL, probe_wda_status
                    wda_u = str(nd.get("wda_url") or DEFAULT_WDA_URL).strip()
                    wp = probe_wda_status(wda_u, timeout=0.8)
                    return {"id": nid, "online": bool(wp.get("online")), "latency_ms": int(wp.get("latency_ms", -1)), "transport": "wda"}
                host, port = _parse_host_port(str(nd.get("ssh_target") or ""), nd.get("ssh_port"))
                online = False
                lat_ms = -1
                if host:
                    s_t0 = time.perf_counter()
                    try:
                        with socket.create_connection((host, port), timeout=1.2):
                            online = True
                            lat_ms = int(round((time.perf_counter() - s_t0) * 1000.0))
                    except Exception:
                        online = False
                return {"id": nid, "online": online, "latency_ms": lat_ms, "transport": "tcp"}

            results: List[Dict[str, Any]] = []
            if valid_nodes:
                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(max_workers=min(8, len(valid_nodes))) as ex:
                    results = list(ex.map(_probe_one, valid_nodes))
            return {"ok": True, "probes": results, "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2)}

        if op == "shutdown":
            self._stop_flag = True
            return {"ok": True, "stopping": True, "pid": os.getpid()}

        if op == "doctor":
            plat = str(req.get("platform") or "auto")
            doc_ssh = str(req.get("ssh_target") or "").strip() or None
            doc_port = int(req.get("ssh_port") or 22)
            doc_user = str(req.get("ssh_user") or "").strip() or None
            doc_cred = str(req.get("ssh_cred_id") or "").strip() or None
            doc_auth = str(req.get("ssh_auth_mode") or "key").strip().lower()
            doc_keyp = str(req.get("ssh_key_path") or "").strip() or None
            doc_hm = str(req.get("harmony_serial") or "").strip() or None
            doc_and = str(req.get("android_serial") or "").strip() or None
            doc_ios = str(req.get("ios_udid") or "").strip() or None
            doc_wda = str(req.get("wda_url") or "").strip() or None
            drv = self._get_driver(
                platform=plat,
                background_mode=bool(req.get("background_mode", False)),
                ssh_target=doc_ssh,
                ssh_port=doc_port,
                ssh_user=doc_user,
                ssh_cred_id=doc_cred,
                ssh_auth_mode=doc_auth,
                ssh_key_path=doc_keyp,
                harmony_serial=doc_hm,
                android_serial=doc_and,
                ios_udid=doc_ios,
                wda_url=doc_wda,
            )
            try:
                doc = drv.doctor()
            except Exception as exc:
                doc = {
                    "platform": getattr(drv, "platform_name", plat),
                    "ready": False,
                    "error_code": "ENV_DOCTOR_FAILED",
                    "reason": str(exc),
                }
            if getattr(drv, "platform_name", "") != "macos":
                doc["warm_daemon"] = True
                doc["daemon_dispatch_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
                return doc
            if getattr(drv, "platform_name", "") == "macos":
                try:
                    v_st = VoiceDaemonManager().status()
                    doc["voice_running"] = bool(v_st.get("running", False))
                    for vk in (
                        "voice_state",
                        "voice_authorized",
                        "voice_speech_authorized",
                        "voice_mic_authorized",
                        "voice_speech_code",
                        "voice_mic_code",
                        "voice_on_device_ane",
                        "voice_rss_mb",
                        "voice_pid",
                    ):
                        if vk in v_st:
                            doc[vk] = v_st[vk]
                except Exception:
                    pass
            doc["warm_daemon"] = True
            try:
                from version import OMNI_VERSION
                doc["omni_version"] = OMNI_VERSION
            except Exception:
                doc["omni_version"] = "3.8.0"
            try:
                from subgoal_chainer import load_paused_browser_session
                doc["paused_browser_session"] = load_paused_browser_session()
            except Exception:
                doc["paused_browser_session"] = None
            try:
                from night_shift import (
                    caffeinate_status,
                    list_auth_vault_metadata,
                    list_deferred_unlock_tasks,
                    list_remote_targets,
                )
                def_tasks = list_deferred_unlock_tasks()
                doc["night_shift"] = {
                    "auth_vault_origins": list_auth_vault_metadata(),
                    "deferred_unlock_count": len(def_tasks),
                    "deferred_unlock_ids": [task.get("deferred_id") for task in def_tasks],
                    "deferred_unlock_tasks": def_tasks[:5],
                    "remote_targets": list_remote_targets(probe=False),
                    "caffeinate": caffeinate_status(),
                }
            except Exception:
                doc["night_shift"] = {}
            doc["jarvis_hud_observed"] = time.monotonic()
            jh = jarvis_hud_status()
            doc["jarvis_hud_running"] = bool(jh.get("running", False))
            doc["jarvis_hud_visible"] = bool(jh.get("visible", False))
            doc["jarvis_hud_installed"] = bool(jh.get("installed", False))
            try:
                from voiceprint_guard import voiceprint_status
                doc["voiceprint"] = voiceprint_status()
            except Exception:
                pass
            try:
                from asr_refiner import asr_engine_status, unload_sensevoice_if_idle
                unload_sensevoice_if_idle()
                cfg_asr, vk_asr = _load_omni_settings_and_key()
                ep_asr = str(cfg_asr.get("endpoint") or "").strip()
                k_asr = vk_asr or resolve_api_key_from_env_or_zshrc(str(cfg_asr.get("api_key_env") or "OPENAI_API_KEY"))
                doc["asr_engine"] = asr_engine_status(endpoint=ep_asr, api_key=k_asr)
            except Exception:
                pass
            try:
                from jarvis_brain import load_jarvis_persona
                from jarvis_tools import jarvis_toolset_summary
                from task_ledger import list_recent_tasks
                cfg_doc, vk_doc = _load_omni_settings_and_key()
                ep_doc = str(cfg_doc.get("endpoint") or "").strip()
                k_doc = vk_doc or resolve_api_key_from_env_or_zshrc(str(cfg_doc.get("api_key_env") or "OPENAI_API_KEY"))
                doc["jarvis_persona"] = load_jarvis_persona()
                doc["active_watches"] = self._watch_mgr.list_watches(active_only=True) if self._watch_mgr is not None else []
                doc["sys_audio"] = self._get_sys_audio_mgr().status()
                doc["task_ledger"] = list_recent_tasks(limit=6)
                doc["jarvis_tools"] = jarvis_toolset_summary(
                    permission_mode=str(cfg_doc.get("permission_mode") or "standard"),
                    endpoint=ep_doc,
                    api_key=k_doc,
                )
            except Exception:
                pass
            doc["recent_history"] = load_shared_history(limit=20)
            doc["desktop_surface"] = _detect_desktop_surface()
            doc["daemon_dispatch_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
            return doc

        if op == "list-windows":
            plat = str(req.get("platform") or "auto")
            drv = self._get_driver(platform=plat, background_mode=False)
            seen = []
            items = []
            for w in drv.list_windows():
                nm = (w.app_name or "").strip()
                if not nm or "omnipilot" in nm.lower():
                    continue
                if nm not in seen:
                    seen.append(nm)
                    items.append({"app_name": nm, "title": (w.title or "")[:60]})
            return {"ok": True, "windows": items[:20]}

        if op == "inspect":
            from PIL import Image
            plat = str(req.get("platform") or "auto")
            app = (req.get("app") or "").strip() or None
            bg = bool(req.get("background_mode", False))
            ins_ssh = str(req.get("ssh_target") or "").strip() or None
            ins_port = int(req.get("ssh_port") or 22)
            ins_user = str(req.get("ssh_user") or "").strip() or None
            ins_cred = str(req.get("ssh_cred_id") or "").strip() or None
            ins_auth = str(req.get("ssh_auth_mode") or "key").strip().lower()
            ins_keyp = str(req.get("ssh_key_path") or "").strip() or None
            ins_hm = str(req.get("harmony_serial") or "").strip() or None
            ins_and = str(req.get("android_serial") or "").strip() or None
            ins_ios = str(req.get("ios_udid") or "").strip() or None
            ins_wda = str(req.get("wda_url") or "").strip() or None
            out_dir = Path(str(req.get("out_dir") or f"/tmp/omni_warm_inspect_{int(time.time())}")).resolve()
            out_dir.mkdir(parents=True, exist_ok=True)
            drv = self._get_driver(
                platform=plat,
                background_mode=bg,
                target_app=app,
                privacy_guard=not bool(req.get("no_privacy_guard", False)),
                ssh_target=ins_ssh,
                ssh_port=ins_port,
                ssh_user=ins_user,
                ssh_cred_id=ins_cred,
                ssh_auth_mode=ins_auth,
                ssh_key_path=ins_keyp,
                harmony_serial=ins_hm,
                android_serial=ins_and,
                ios_udid=ins_ios,
                wda_url=ins_wda,
                task_name=str(req.get("task_name") or f"omni-ins-{int(time.time() * 1000) % 1000000}"),
            )
            keep_browser_open = bool(req.get("keep_browser_open", False))
            try:
                if not app and bg and hasattr(drv, "list_windows"):
                    for w in drv.list_windows():
                        if w.app_name and "omnipilot" not in w.app_name.lower():
                            app = w.app_name
                            if hasattr(drv, "background_target_app"):
                                drv.background_target_app = app
                            break
                t_cap = time.perf_counter()
                frame = drv.capture_frame(app_name=app)
                cap_ms = round((time.perf_counter() - t_cap) * 1000.0, 2)
                t_tree = time.perf_counter()
                nodes = drv.dump_ui_tree(app_name=app, max_nodes=int(req.get("max_nodes", 140)))
                tree_ms = round((time.perf_counter() - t_tree) * 1000.0, 2)

                snap_path = out_dir / "inspect_frame.png"
                with Image.open(io.BytesIO(frame.image_bytes)) as im:
                    im.save(snap_path, format="PNG")
                json_path = out_dir / "inspect_report.json"
                json_path.write_text(
                    json.dumps(
                        {
                            "platform": drv.platform_name,
                            "ui_node_count": len(nodes),
                            "ui_nodes": [n.to_compact_dict() for n in nodes],
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                    encoding="utf-8",
                )
                ctx_meta = getattr(drv, "_ctx_cache", None) if isinstance(getattr(drv, "_ctx_cache", None), dict) else {}
                return {
                    "ok": True,
                    "warm_daemon": True,
                    "platform": drv.platform_name,
                    "desktop_state": str(ctx_meta.get("desktop_state") or ""),
                    "session_type": str(ctx_meta.get("session_type") or ""),
                    "resolved_app": app or "",
                    "capture_latency_ms": cap_ms,
                    "tree_latency_ms": tree_ms,
                    "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    "frame_size": f"{frame.frame_w}x{frame.frame_h}",
                    "logical_size": f"{frame.logical_w}x{frame.logical_h}",
                    "ui_node_count": len(nodes),
                    "evidence": {
                        "snapshot": f"file://{snap_path}",
                        "full_ui_tree": f"file://{json_path}",
                    },
                }
            except Exception as exc:
                err_s = str(exc)
                return {
                    "ok": False,
                    "warm_daemon": True,
                    "platform": getattr(drv, "platform_name", plat),
                    "status": "ERROR",
                    "error": err_s,
                    "reason": err_s,
                    "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                }
            finally:
                _cleanup_ephemeral_browser_driver(drv, keep_open=keep_browser_open)

        if op == "run-recipe":
            from html_report_generator import generate_html_replay_report
            from chunk_runner import ChunkRunner
            recipe_p = Path(str(req["recipe"])).resolve()
            loaded = _load_recipe_dict(recipe_p)
            meta = loaded["meta"]
            plat = str(req.get("platform") or "auto")
            if plat == "auto":
                plat = str(meta.get("platform", "auto"))
            target_app = req.get("app") or meta.get("target_app")
            initial_url = str(req.get("target_url") or meta.get("target_url") or "").strip()
            if not initial_url and meta.get("target_url_file"):
                initial_url = (recipe_p.parent / str(meta["target_url_file"])).resolve().as_uri()
            bg = bool(req.get("background_mode", False) or meta.get("background_mode", False))
            atomic_restore = bool(req.get("atomic_restore", False) or meta.get("atomic_restore", False))
            scene_prof = str(req.get("scene_profile") or meta.get("scene_profile") or "office_qa")
            auth_raw = req.get("human_authorized_actions") or []
            if isinstance(auth_raw, str):
                auth_list = [x.strip() for x in auth_raw.split(",") if x.strip()]
            else:
                auth_list = [str(x).strip() for x in auth_raw if str(x).strip()]

            never_steal = bool(req.get("never_steal_focus", False))
            if never_steal:
                atomic_restore = False
            keep_browser_open = bool(req.get("keep_browser_open", False))

            from night_shift import CaffeinateLease, is_macos_screen_locked
            night_shift_route = ""
            if is_macos_screen_locked() and plat.strip().lower() == "tabbit":
                plat = "web"
                night_shift_route = "macos_screen_locked_rerouted_tabbit_to_headless_web"

            eff_perm = _resolve_req_permission_mode(req, auth_list)
            if initial_url:
                try:
                    from jev_safety_gate import enforce_domain_permission_fence
                    eff_perm, _ = enforce_domain_permission_fence(eff_perm, initial_url)
                except Exception:
                    pass

            rec_ssh = str(req.get("ssh_target") or "").strip() or None
            rec_port = int(req.get("ssh_port") or 22)
            rec_user = str(req.get("ssh_user") or "").strip() or None
            rec_cred = str(req.get("ssh_cred_id") or "").strip() or None
            rec_auth = str(req.get("ssh_auth_mode") or "key").strip().lower()
            rec_keyp = str(req.get("ssh_key_path") or "").strip() or None
            rec_hm = str(req.get("harmony_serial") or "").strip() or None
            rec_and = str(req.get("android_serial") or "").strip() or None
            rec_ios = str(req.get("ios_udid") or "").strip() or None
            rec_wda = str(req.get("wda_url") or "").strip() or None
            caff_rec = CaffeinateLease(enabled=True)
            caff_rec.__enter__()
            seat_rec = None
            if plat.strip().lower() in ("windows", "linux") and rec_ssh:
                from seat_mutex import GuiSeatMutex
                seat_rec = GuiSeatMutex(
                    seat_id=f"{plat.strip().lower()}_{rec_ssh}",
                    ssh_target=rec_ssh,
                    ssh_port=rec_port,
                    ssh_user=rec_user,
                    ssh_cred_id=rec_cred,
                    ssh_auth_mode=rec_auth,
                    ssh_key_path=rec_keyp,
                    remote_os=plat.strip().lower(),
                    wait_timeout_sec=float(req.get("seat_timeout_sec", 90.0)),
                )
            drv = self._get_driver(
                platform=plat,
                background_mode=bg,
                target_app=target_app,
                atomic_restore=atomic_restore,
                privacy_guard=not bool(req.get("no_privacy_guard", False)),
                ssh_target=rec_ssh,
                ssh_port=rec_port,
                ssh_user=rec_user,
                ssh_cred_id=rec_cred,
                ssh_auth_mode=rec_auth,
                ssh_key_path=rec_keyp,
                harmony_serial=rec_hm,
                android_serial=rec_and,
                ios_udid=rec_ios,
                wda_url=rec_wda,
                task_name=str(req.get("task_name") or f"omni-rec-{int(time.time() * 1000) % 1000000}"),
            )
            if "hid_idle_threshold_sec" in req and hasattr(drv, "hid_idle_threshold_sec"):
                drv.hid_idle_threshold_sec = max(0.0, float(req["hid_idle_threshold_sec"]))
            if "hid_idle_max_wait_sec" in req and hasattr(drv, "hid_idle_max_wait_sec"):
                drv.hid_idle_max_wait_sec = max(0.0, float(req["hid_idle_max_wait_sec"]))
            try:
                if seat_rec is not None:
                    seat_rec.acquire()
                steer_raw = req.get("steer_file")
                steer_p = Path(str(steer_raw)) if steer_raw else None
                if steer_p is None:
                    vdm = VoiceDaemonManager()
                    if vdm.status().get("running"):
                        steer_p = vdm.steer_file
                from live_steer import LiveSteerChannel
                steer_chan = LiveSteerChannel(steer_p) if steer_p else None

                if target_app and drv.platform_name == "macos":
                    _ensure_macos_app_window_visible(target_app, drv, allow_foreground=(not bg))
                    if bg:
                        drv.strict_background = not bool(getattr(drv, "atomic_restore_fallback", False))
                        if not never_steal:
                            _degrade_non_ax_background_to_qt_lease(drv, target_app, bg)
                if initial_url and hasattr(drv, "open_url") and (not loaded["steps"] or loaded["steps"][0].action != "open_url"):
                    drv.open_url(initial_url, app_name=target_app)
                runner = ChunkRunner(
                    driver=drv,
                    qa_mode=(not bool(req.get("copilot_only", False)) and not bool(req.get("teach_mode", False))),
                    strict_qa=not bool(req.get("allow_healed_pass", False)),
                    allow_test_mutations=bool(req.get("allow_test_mutations", False)),
                    enable_jev_gate=not bool(req.get("no_jev", False)),
                    target_app=target_app,
                    aim_overlay=bool(req.get("aim_overlay", False)),
                    teach_mode=bool(req.get("teach_mode", False)),
                    steer_channel=steer_chan,
                    scene_profile=scene_prof,
                    human_authorized_actions=auth_list,
                    auto_escalate_focus=(not bg),
                    permission_mode=eff_perm,
                    local_confirm_interactive=bool(req.get("local_confirm_interactive", False)),
                )
                out_dir = Path(str(req.get("out_dir") or f"/tmp/omni_warm_run_{int(time.time())}")).resolve()
                res = runner.execute_steps(
                    steps=loaded["steps"],
                    assertions=loaded["assertions"],
                    evidence_dir=out_dir,
                )
                if hasattr(drv, "_install_and_harvest_net_anomalies"):
                    try:
                        time.sleep(0.12)
                        drv._install_and_harvest_net_anomalies()
                    except Exception:
                        pass
                net_anoms = list(getattr(drv, "network_anomalies", None) or [])
                if net_anoms:
                    res["network_anomalies"] = net_anoms
                dl_items = list(getattr(drv, "last_downloads", None) or [])
                if dl_items:
                    res["downloads"] = dl_items
                if not bool(req.get("no_html_report", False)):
                    try:
                        html_out = generate_html_replay_report(
                            record=res,
                            base_dir=out_dir,
                            out_html_path=out_dir / "replay_report.html",
                            recipe_title=str(meta.get("name") or recipe_p.name),
                        )
                        res.setdefault("evidence", {})["replay_html"] = f"file://{html_out}"
                        last_ptr = Path.home() / ".cache" / "omni-ui-pilot" / "last_report.txt"
                        last_ptr.parent.mkdir(parents=True, exist_ok=True)
                        last_ptr.write_text(str(html_out), encoding="utf-8")
                    except Exception:
                        pass
                append_shared_history(
                    title=str(meta.get("name") or recipe_p.name),
                    platform=str(res.get("platform") or plat),
                    status=str(res.get("status") or "REVIEW"),
                    reason=str(res.get("verdict_reason") or ""),
                    duration_ms=float(res.get("duration_ms") or 0.0),
                    report_path=str((res.get("evidence") or {}).get("replay_html") or ""),
                )
                return {
                    "ok": res.get("status") == "PASS",
                    "warm_daemon": True,
                    "recipe": meta.get("name", recipe_p.name),
                    "platform": res.get("platform"),
                    "night_shift_route": night_shift_route,
                    "status": res.get("status"),
                    "attribution": res.get("attribution"),
                    "verdict_reason": res.get("verdict_reason"),
                    "executed_steps": f"{res.get('executed_step_count', 0)}/{res.get('total_step_count', 0)}",
                    "duration_ms": res.get("duration_ms"),
                    "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    "effective_actions_per_min": res.get("effective_actions_per_min"),
                    "six_clocks_ms": res.get("six_clocks_ms"),
                    "assertions": res.get("assertions"),
                    "network_anomalies": net_anoms,
                    "downloads": dl_items,
                    "evidence": res.get("evidence"),
                }
            finally:
                if seat_rec is not None:
                    seat_rec.release()
                caff_rec.__exit__(None, None, None)
                _cleanup_ephemeral_browser_driver(drv, keep_open=keep_browser_open)

        if op == "night-shift":
            from night_shift import (
                caffeinate_status,
                capture_auth_vault_from_tabbit,
                clear_auth_vault,
                clear_deferred_unlock_tasks,
                is_macos_screen_locked,
                keepalive_auth_vault_origins,
                list_auth_vault_metadata,
                list_deferred_unlock_tasks,
                list_remote_targets,
                register_remote_target,
                remove_remote_target,
                replay_deferred_unlock_tasks,
                run_night_shift_batch,
            )
            act_ns = str(req.get("action") or "status").strip().lower()
            if act_ns == "status":
                return {
                    "ok": True,
                    "screen_locked": is_macos_screen_locked(),
                    "caffeinate": caffeinate_status(),
                    "auth_vault_origins": list_auth_vault_metadata(),
                    "deferred_unlock_tasks": list_deferred_unlock_tasks(),
                    "remote_targets": list_remote_targets(probe=bool(req.get("probe", False))),
                }
            if act_ns in ("auth-save", "save_auth_vault"):
                return capture_auth_vault_from_tabbit(
                    url_filter=str(req.get("url_filter") or ""),
                    ttl_hours=float(req.get("ttl_hours", 16.0)),
                )
            if act_ns in ("auth-list", "list_auth_vault"):
                return {"ok": True, "auth_vault_origins": list_auth_vault_metadata()}
            if act_ns in ("auth-clear", "clear_auth_vault"):
                return clear_auth_vault(str(req.get("origin") or "all"))
            if act_ns in ("auth-keepalive", "keepalive_auth_vault"):
                return keepalive_auth_vault_origins()
            if act_ns in ("deferred-list", "list_deferred"):
                return {"ok": True, "deferred_unlock_tasks": list_deferred_unlock_tasks()}
            if act_ns in ("deferred-clear", "clear_deferred"):
                return clear_deferred_unlock_tasks(str(req.get("deferred_id") or "all"))
            if act_ns in ("deferred-replay", "replay_deferred"):
                def _replay_one(item: Dict[str, Any]) -> Dict[str, Any]:
                    cfg_r, _ = _load_omni_settings_and_key()
                    sub_req = {
                        "op": "copilot",
                        "goal": item.get("goal", ""),
                        "app": item.get("app", ""),
                        "platform": item.get("platform", "macos"),
                        "endpoint": cfg_r.get("endpoint", ""),
                        "model": cfg_r.get("model", "gpt-6-luna"),
                        "api_key_env": cfg_r.get("api_key_env", "OPENAI_API_KEY"),
                        "kb_dir": cfg_r.get("kb_dir", ""),
                        "defer_if_locked": True,
                    }
                    sub_req.update(dict(item.get("options") or {}))
                    return self.handle_request(sub_req)

                return replay_deferred_unlock_tasks(_replay_one)
            if act_ns in ("target-add", "register_target"):
                rec_t = register_remote_target(
                    alias=str(req.get("alias") or ""),
                    platform=str(req.get("platform") or "windows"),
                    ssh_target=str(req.get("ssh_target") or ""),
                    ssh_port=int(req.get("ssh_port") or 22),
                    ssh_user=str(req.get("ssh_user") or "").strip() or None,
                    harmony_serial=str(req.get("harmony_serial") or ""),
                    description=str(req.get("description") or ""),
                )
                return {"ok": True, "target": rec_t}
            if act_ns in ("target-list", "list_targets"):
                return {"ok": True, "remote_targets": list_remote_targets(probe=bool(req.get("probe", False)))}
            if act_ns in ("target-remove", "remove_target"):
                return {"ok": remove_remote_target(str(req.get("alias") or ""))}
            if act_ns in ("run-batch", "run_batch"):
                raw_tasks = list(req.get("tasks") or [])
                cfg_b, _ = _load_omni_settings_and_key()

                def _batch_one(t_item: Dict[str, Any]) -> Dict[str, Any]:
                    b_req = {
                        "op": "copilot",
                        "endpoint": cfg_b.get("endpoint", ""),
                        "model": cfg_b.get("model", "gpt-6-luna"),
                        "api_key_env": cfg_b.get("api_key_env", "OPENAI_API_KEY"),
                        "kb_dir": cfg_b.get("kb_dir", ""),
                        "background_mode": True,
                        "defer_if_locked": True,
                    }
                    b_req.update(t_item)
                    return self.handle_request(b_req)

                return run_night_shift_batch(raw_tasks, _batch_one)
            return {"ok": False, "error": f"unsupported_night_shift_action:{act_ns}"}

        if op == "paused-session":
            from subgoal_chainer import clear_paused_browser_session, load_paused_browser_session
            if str(req.get("action") or "get").lower() == "clear":
                clear_paused_browser_session()
                return {"ok": True, "paused_session": None}
            return {"ok": True, "paused_session": load_paused_browser_session()}

        if op == "copilot":
            from html_report_generator import generate_html_replay_report
            from chunk_runner import ChunkRunner, NON_AX_APP_RE
            goal = str(req.get("goal") or "").strip()
            orig_goal = goal
            if not str(req.get("human_authorized_actions") or "").strip():
                vp_block = _verify_recent_voice_wake_if_applicable(goal)
                if vp_block is not None:
                    return {
                        "ok": False,
                        "status": "REVIEW",
                        "verdict_reason": vp_block["reason"],
                        "last_thought": vp_block["summary"],
                        "summary": vp_block["summary"],
                        "voiceprint": vp_block,
                        "resolved_app": str(req.get("app") or ""),
                        "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    }
            # Multi-Stage Cross-Driver Sub-Goal Chainer (local Web + Desktop composite workflow decomposition only;
            # never hijack explicit remote SSH / mobile device tasks onto local macOS/Tabbit!)
            _is_explicit_remote = bool(
                str(req.get("ssh_target") or "").strip()
                or str(req.get("target_alias") or "").strip()
                or str(req.get("platform") or "").strip().lower() in ("linux", "windows", "harmonyos", "android", "ios")
            )
            from messaging_groups import parse_group_send
            group_message = parse_group_send(goal)
            auth_raw = req.get("human_authorized_actions") or []
            tokens = auth_raw.split(",") if isinstance(auth_raw, str) else auth_raw
            auth_list = [str(x).strip() for x in tokens if str(x).strip()]
            permission_mode = _resolve_req_permission_mode(req, auth_list)
            if group_message and not _is_explicit_remote:
                from stream_copilot import group_preflight
                target = str(req.get("app") or group_message.app or "").strip()
                paused = group_preflight(group_message, target, permission_mode,
                                         str(req.get("scene_mode") or "office"), bool(req.get("ax_only")))
                if paused:
                    return {
                        "ok": False, "warm_daemon": True, "status": "REVIEW",
                        "platform": str(req.get("platform") or "auto"), "resolved_app": target,
                        "verdict_reason": paused, "last_thought": paused, "permission_mode": permission_mode,
                        "rounds": [], "rounds_executed": 0, "executed_step_count": 0, "total_step_count": 0,
                        "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    }
            if not bool(req.get("_subgoal_stage", False)) and not _is_explicit_remote and not group_message:
                try:
                    from subgoal_chainer import execute_chained_subgoals, split_composite_subgoals
                    subgoals = split_composite_subgoals(goal)
                    if len(subgoals) >= 2:
                        from omni_mcp_server import resolve_butler_non_intrusive_route

                        def _run_one_stage(idx_s: int, raw_sg: str, enriched_sg: str) -> Dict[str, Any]:
                            st_route = resolve_butler_non_intrusive_route(
                                goal=raw_sg,
                                app="",
                                requested_platform="auto",
                                background_mode=bool(req.get("background_mode", True)),
                                keep_browser_open=req.get("keep_browser_open"),
                                kb_dir=str(req.get("kb_dir") or ""),
                            )
                            st_req = dict(
                                req,
                                _subgoal_stage=True,
                                goal=enriched_sg,
                                platform=st_route["platform"],
                                app=st_route["app"],
                                background_mode=st_route["background_mode"],
                                keep_browser_open=st_route["keep_browser_open"],
                                task_name=f"omni-chain-s{idx_s}-{int(time.time() * 1000) % 1000000}",
                            )
                            return self.handle_request(st_req)

                        return execute_chained_subgoals(subgoals, _run_one_stage)
                except Exception:
                    pass

            plat = str(req.get("platform") or "auto")
            ssh_target_c: Optional[str] = (str(req.get("ssh_target") or "").strip() or None)
            ssh_port_c = int(req.get("ssh_port") or 22)
            ssh_user_c: Optional[str] = (str(req.get("ssh_user") or "").strip() or None)
            ssh_cred_c: Optional[str] = (str(req.get("ssh_cred_id") or "").strip() or None)
            ssh_auth_c: str = str(req.get("ssh_auth_mode") or "key").strip().lower()
            ssh_keyp_c: Optional[str] = (str(req.get("ssh_key_path") or "").strip() or None)
            harmony_serial_c: Optional[str] = (str(req.get("harmony_serial") or "").strip() or None)
            android_serial_c: Optional[str] = (str(req.get("android_serial") or "").strip() or None)
            ios_udid_c: Optional[str] = (str(req.get("ios_udid") or "").strip() or None)
            wda_url_c: Optional[str] = (str(req.get("wda_url") or "").strip() or None)
            target_alias = str(req.get("target_alias") or "").strip()
            if target_alias:
                from night_shift import resolve_remote_target
                rt = resolve_remote_target(target_alias)
                if not rt:
                    from remote_ssh_agent import resolve_configured_remote_node
                    rt = resolve_configured_remote_node(target_alias)
                if not rt:
                    return {
                        "ok": False,
                        "status": "FAIL",
                        "verdict_reason": f"未找到已注册的远端靶机别名 '{target_alias}'（请在天枢远程节点面板添加，或通过 night-shift target-add 注册）",
                    }
                plat = str(rt.get("platform") or plat)
                ssh_target_c = str(rt.get("ssh_target") or "").strip() or ssh_target_c
                ssh_port_c = int(rt.get("ssh_port") or ssh_port_c)
                ssh_user_c = str(rt.get("ssh_user") or ssh_user_c)
                ssh_cred_c = str(rt.get("ssh_cred_id") or "").strip() or ssh_cred_c
                if str(rt.get("ssh_auth_mode") or "").strip():
                    ssh_auth_c = str(rt["ssh_auth_mode"]).strip().lower()
                ssh_keyp_c = str(rt.get("ssh_key_path") or "").strip() or ssh_keyp_c
                harmony_serial_c = str(rt.get("harmony_serial") or "").strip() or harmony_serial_c

            scene_mode = str(req.get("scene_mode") or "office").strip().lower()
            if scene_mode not in ("office", "game"):
                scene_mode = "office"
            bg = bool(req.get("background_mode", False))
            if scene_mode == "game":
                bg = False  # Games & Android emulators require direct foreground mouse/drag/hotkey input
            never_steal = bool(req.get("never_steal_focus", False))
            atomic_restore = False if never_steal else bool(req.get("atomic_restore", False))
            keep_browser_open = bool(req.get("keep_browser_open", False))
            app = (req.get("app") or "").strip() or None
            eff_task_name = str(req.get("task_name") or f"omni-cop-{int(time.time() * 1000) % 1000000}-{self.requests_served}")
            resumed_from_pause = False
            try:
                from subgoal_chainer import build_resumed_goal, is_resume_paused_intent, load_paused_browser_session
                if not group_message and is_resume_paused_intent(goal, explicit_resume=bool(req.get("resume_paused", False))):
                    paused_rec = load_paused_browser_session()
                    if paused_rec and paused_rec.get("task_name"):
                        plat = str(paused_rec.get("platform") or "tabbit")
                        eff_task_name = str(paused_rec["task_name"])
                        goal = build_resumed_goal(goal, paused_rec)
                        app = None
                        resumed_from_pause = True
            except Exception:
                pass

            # v3.9.0 Locked-Screen Night-Shift Auto-Router (Web/Tabbit -> offscreen Headless Chromium before driver spawn)
            night_shift_route = ""
            from night_shift import (
                CaffeinateLease,
                enqueue_deferred_unlock_task,
                is_macos_screen_locked,
                resolve_locked_screen_route,
            )
            if not group_message and is_macos_screen_locked():
                ls_route = resolve_locked_screen_route(
                    goal=goal,
                    app=app,
                    requested_platform=plat,
                    screen_locked=True,
                    kb_dir=str(req.get("kb_dir") or ""),
                )
                if ls_route["action"] == "reroute_headless_web":
                    plat = "web"
                    app = None
                    night_shift_route = str(ls_route["reason"])

            final_status_for_cleanup = "PASS"
            caff_lease = CaffeinateLease(enabled=True)
            caff_lease.__enter__()
            seat_ctx = None
            if plat in ("windows", "linux") and ssh_target_c:
                from seat_mutex import GuiSeatMutex
                seat_ctx = GuiSeatMutex(
                    seat_id=f"{plat}_{ssh_target_c}",
                    ssh_target=ssh_target_c,
                    ssh_port=ssh_port_c,
                    ssh_user=ssh_user_c,
                    ssh_cred_id=ssh_cred_c,
                    ssh_auth_mode=ssh_auth_c,
                    ssh_key_path=ssh_keyp_c,
                    remote_os=plat,
                    wait_timeout_sec=float(req.get("seat_timeout_sec", 90.0)),
                )
            drv = self._get_driver(
                platform=plat,
                background_mode=bg,
                target_app=app,
                atomic_restore=atomic_restore,
                privacy_guard=not bool(req.get("no_privacy_guard", False)),
                ssh_target=ssh_target_c,
                ssh_port=ssh_port_c,
                ssh_user=ssh_user_c,
                ssh_cred_id=ssh_cred_c,
                ssh_auth_mode=ssh_auth_c,
                ssh_key_path=ssh_keyp_c,
                harmony_serial=harmony_serial_c,
                android_serial=android_serial_c,
                ios_udid=ios_udid_c,
                wda_url=wda_url_c,
                task_name=eff_task_name,
            )
            if "hid_idle_threshold_sec" in req and hasattr(drv, "hid_idle_threshold_sec"):
                drv.hid_idle_threshold_sec = max(0.0, float(req["hid_idle_threshold_sec"]))
            if "hid_idle_max_wait_sec" in req and hasattr(drv, "hid_idle_max_wait_sec"):
                drv.hid_idle_max_wait_sec = max(0.0, float(req["hid_idle_max_wait_sec"]))
            try:
                if drv.platform_name == "linux" and ssh_target_c:
                    from drivers.linux_driver import try_remote_linux_readonly_ssh_fastpath
                    from remote_ssh_agent import decide_remote_execution_channel, run_remote_ssh_agent
                    from stream_copilot import write_pilot_hud_status as _write_ro_hud

                    hud_raw_ro = req.get("hud_file")
                    hud_p_ro = Path(str(hud_raw_ro)) if hud_raw_ro else (Path.home() / ".cache/omni-ui-pilot/pilot_hud.json")
                    force_channel = str(req.get("channel") or "auto").strip().lower()
                    if force_channel != "gui":
                        ro_res = try_remote_linux_readonly_ssh_fastpath(drv, goal)
                        if ro_res is not None:
                            ro_status = str(ro_res.get("status") or "PASS")
                            ro_reason = str(ro_res.get("verdict_reason") or "")
                            ro_dur = round((time.perf_counter() - t0) * 1000.0, 2)
                            ro_res["duration_ms"] = ro_dur
                            ro_res["resolved_app"] = app or ""
                            _write_ro_hud(
                                hud_p_ro, active=False, goal=goal, thought=str(ro_res.get("last_thought") or ro_reason[:80]),
                                step_label="SSH 直查完成", mode=scene_mode, round_idx=0, status=ro_status,
                            )
                            append_shared_history(
                                title=goal,
                                platform="linux",
                                status=ro_status,
                                reason=ro_reason,
                                duration_ms=ro_dur,
                                report_path=str((ro_res.get("evidence") or {}).get("replay_html") or ""),
                            )
                            final_status_for_cleanup = ro_status
                            return ro_res

                    # L1: Probe remote Linux desktop state (cached) & route headless/greeter/CLI tasks to SSH Agent
                    # while strictly preserving GUI VLM execution on active graphical desktops!
                    ctx_probe = drv._get_context()
                    last_ssh_err = getattr(drv, "_last_ssh_error", None)
                    if not ctx_probe and last_ssh_err:
                        err_code_p, err_msg_p, _ = last_ssh_err
                        ssh_ready_p = err_code_p == "ENV_REMOTE_PYTHON_MISSING"
                        gui_ready_p = False
                        d_state_p = "headless" if ssh_ready_p else "unreachable"
                        os_pretty_p = "Linux"
                    else:
                        err_code_p, err_msg_p = "", ""
                        ssh_ready_p = True
                        sess_p = str(ctx_probe.get("session_type") or "headless")
                        d_state_p = str(ctx_probe.get("desktop_state") or "headless")
                        os_pretty_p = str(ctx_probe.get("os_pretty") or "Linux")
                        caps_p = ctx_probe.get("capabilities") or {}
                        if sess_p == "x11":
                            gui_ready_p = (
                                drv._choose_x11_backend(ctx_probe) != "none"
                                and not (not ctx_probe.get("x11_open") and ctx_probe.get("x11_error"))
                            )
                        elif sess_p == "wayland":
                            gui_ready_p = bool(caps_p.get("ydotool") and caps_p.get("uinput_writable") and caps_p.get("grim"))
                        else:
                            gui_ready_p = False

                    route_dec = decide_remote_execution_channel(
                        goal=goal,
                        target_app=app,
                        desktop_state=d_state_p,
                        gui_ready=gui_ready_p,
                        ssh_ready=ssh_ready_p,
                        force_channel=force_channel,
                        ssh_error_code=err_code_p,
                        ssh_error_msg=err_msg_p,
                    )
                    if route_dec["channel"] == "ssh_agent":
                        auth_raw_ssh = req.get("human_authorized_actions") or []
                        auth_list_ssh = (
                            [x.strip() for x in auth_raw_ssh.split(",") if x.strip()]
                            if isinstance(auth_raw_ssh, str)
                            else [str(x).strip() for x in auth_raw_ssh if str(x).strip()]
                        )
                        eff_perm_ssh = _resolve_req_permission_mode(req, auth_list_ssh)
                        ssh_res = run_remote_ssh_agent(
                            drv=drv,
                            goal=goal,
                            backend=str(req.get("backend") or "openai_compat"),
                            endpoint=str(req.get("endpoint") or ""),
                            model=str(req.get("model") or ""),
                            api_key_env=str(req.get("api_key_env") or ""),
                            permission_mode=eff_perm_ssh,
                            max_rounds=min(6, max(1, int(req.get("max_rounds", 5)))),
                            desktop_state=d_state_p,
                            os_pretty=os_pretty_p,
                            hud_path=hud_p_ro,
                            scene_mode=scene_mode,
                            enable_jev=not bool(req.get("no_jev", False)),
                        )
                        ssh_status = str(ssh_res.get("status") or "REVIEW")
                        ssh_reason = str(ssh_res.get("verdict_reason") or "")
                        ssh_dur = round((time.perf_counter() - t0) * 1000.0, 2)
                        ssh_res["duration_ms"] = ssh_dur
                        ssh_res["resolved_app"] = app or ""
                        ssh_res["channel_route"] = route_dec
                        append_shared_history(
                            title=goal,
                            platform="linux",
                            status=ssh_status,
                            reason=ssh_reason,
                            duration_ms=ssh_dur,
                            report_path="",
                        )
                        final_status_for_cleanup = ssh_status
                        return ssh_res
                    if route_dec["channel"] in ("fail_closed_no_gui", "fail_closed_ssh_error"):
                        fc_status = "ERROR" if route_dec["channel"] == "fail_closed_ssh_error" else "REVIEW"
                        fc_reason = str(route_dec.get("reason") or "远程目标不可执行图形任务")
                        fc_dur = round((time.perf_counter() - t0) * 1000.0, 2)
                        _write_ro_hud(
                            hud_p_ro, active=False, goal=goal, thought=fc_reason[:120],
                            step_label="无图形桌面" if fc_status == "REVIEW" else "SSH 连接异常",
                            mode=scene_mode, round_idx=0, status=fc_status,
                        )
                        append_shared_history(
                            title=goal,
                            platform="linux",
                            status=fc_status,
                            reason=fc_reason,
                            duration_ms=fc_dur,
                            report_path="",
                        )
                        final_status_for_cleanup = fc_status
                        return {
                            "ok": False,
                            "warm_daemon": True,
                            "platform": "linux",
                            "status": fc_status,
                            "fast_path": "ssh_channel_guard",
                            "desktop_state": d_state_p,
                            "channel_route": route_dec,
                            "resolved_app": app or "",
                            "verdict_reason": fc_reason,
                            "last_thought": fc_reason,
                            "rounds_executed": 0,
                            "duration_ms": fc_dur,
                            "six_clocks_ms": {},
                            "evidence": {},
                            "rounds": [],
                        }
                if seat_ctx is not None:
                    seat_ctx.acquire()
                hud_raw = req.get("hud_file")
                hud_p = Path(str(hud_raw)) if hud_raw else (Path.home() / ".cache/omni-ui-pilot/pilot_hud.json")
                from stream_copilot import write_pilot_hud_status as _write_initial_hud
                _write_initial_hud(
                    hud_p, active=True, goal=goal,
                    thought="正在检查目标窗口，准备执行", step_label="准备任务",
                    mode=scene_mode, round_idx=0, status="RUN",
                )
                if drv.platform_name == "macos":
                    doc_pre = drv.doctor()
                    if doc_pre.get("screen_locked"):
                        from stream_copilot import write_pilot_hud_status
                        if bool(req.get("defer_if_locked", True)):
                            def_rec = enqueue_deferred_unlock_task(
                                goal=orig_goal,
                                app=app or "",
                                platform="macos",
                                reason="macos_screen_locked_native_gui_deferred",
                                extra_req=req,
                            )
                            msg_def = (
                                f"Mac 当前处于锁屏安全态，原生桌面窗口任务已自动挂入『解锁续跑队列』"
                                f"（ID={def_rec['deferred_id']}），屏幕解锁后可一键续跑。"
                            )
                            write_pilot_hud_status(hud_p, active=False, goal=goal, thought=msg_def, step_label="锁屏已挂起", mode=scene_mode, round_idx=0, status="REVIEW")
                            return {
                                "ok": False,
                                "warm_daemon": True,
                                "platform": "macos",
                                "status": "REVIEW",
                                "deferred_until_unlock": True,
                                "deferred_id": def_rec["deferred_id"],
                                "night_shift_route": "macos_screen_locked_native_gui_deferred",
                                "resolved_app": app or "",
                                "verdict_reason": msg_def,
                                "last_thought": msg_def,
                                "rounds_executed": 0,
                                "rounds": [],
                                "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                            }
                        msg_l = "Mac 当前处于锁屏状态，请先解锁屏幕后再执行桌面操控"
                        write_pilot_hud_status(hud_p, active=False, goal=goal, thought=msg_l, step_label="需解锁屏幕", mode=scene_mode, round_idx=0, status="REVIEW")
                        return {"ok": False, "status": "REVIEW", "verdict_reason": msg_l, "last_thought": msg_l, "resolved_app": app or "", "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2)}
                    missing_p = []
                    if not doc_pre.get("accessibility_authorized"):
                        missing_p.append("辅助功能")
                    if not doc_pre.get("screen_recording_authorized"):
                        missing_p.append("屏幕录制")
                    if missing_p:
                        msg_p = f"未授予 macOS {'与'.join(missing_p)}权限：请点击顶栏「权限」→「去授权」开启 OmniPilot（永久签名证书，开启一次后永久免弹窗）"
                        from stream_copilot import write_pilot_hud_status
                        write_pilot_hud_status(hud_p, active=False, goal=goal, thought=msg_p, step_label="待开启权限", mode=scene_mode, round_idx=0, status="REVIEW")
                        return {"ok": False, "status": "REVIEW", "verdict_reason": msg_p, "last_thought": msg_p, "resolved_app": app or "", "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2)}
                app, bg, session_restore_snap = prepare_macos_target_session(
                    drv=drv, goal=goal, app=app, bg=bg, scene_mode=scene_mode
                )
                qt_lease_auto = False
                if drv.platform_name == "macos" and bg and app and not never_steal:
                    qt_lease_auto = _degrade_non_ax_background_to_qt_lease(drv, app, bg)
                    if qt_lease_auto:
                        from stream_copilot import write_pilot_hud_status
                        write_pilot_hud_status(
                            hud_p, active=True, goal=goal,
                            thought=f"「{app}」没有 AX 控件树，本次自动改用「Qt归还」：键鼠空闲间隙短暂借用前台，随后立即还原焦点与光标",
                            step_label="自动 Qt 归还", mode=scene_mode, round_idx=0, status="RUN",
                        )
                if (
                    drv.platform_name == "macos"
                    and bg
                    and app
                    and not _has_visible_window_for_app(app, drv)
                ):
                    if qt_lease_auto:
                        if hasattr(drv, "wait_for_user_hid_idle"):
                            try:
                                drv.wait_for_user_hid_idle()
                            except RuntimeError as hid_exc:
                                msg_busy = (
                                    f"检测到您正在操作键盘或鼠标，已按免打扰策略暂缓唤出「{app}」窗口（未切换前台、未移动鼠标）。 "
                                    f"[{str(hid_exc)[:120]}]"
                                )
                                from stream_copilot import write_pilot_hud_status
                                write_pilot_hud_status(
                                    hud_p, active=False, goal=goal, thought=msg_busy,
                                    step_label="键鼠忙碌暂缓", mode=scene_mode, round_idx=0, status="REVIEW",
                                )
                                return {
                                    "ok": False, "warm_daemon": True, "platform": drv.platform_name,
                                    "status": "REVIEW", "resolved_app": app or "",
                                    "verdict_reason": msg_busy, "last_thought": msg_busy,
                                    "rounds_executed": 0, "rounds": [],
                                    "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                                }
                        # The lease already allows a short foreground reopen for a
                        # closed-to-tray Qt window; retry before giving up.
                        snap_vis = drv.snapshot_user_desktop_state() if hasattr(drv, "snapshot_user_desktop_state") else None
                        try:
                            _ensure_macos_app_window_visible(app, drv, allow_foreground=True)
                        finally:
                            if snap_vis is not None and hasattr(drv, "restore_user_desktop_state"):
                                drv.restore_user_desktop_state(snap_vis)
                    if not _has_visible_window_for_app(app, drv):
                        msg = (
                            f"未检测到「{app}」的可见窗口。已尝试后台唤出但仍未成功；"
                            "请先手动打开该应用窗口，或关闭「后台免抢」后重试。"
                        )
                        from stream_copilot import write_pilot_hud_status
                        write_pilot_hud_status(
                            hud_p, active=False, goal=goal, thought=msg,
                            step_label="无可见窗口", mode=scene_mode, round_idx=0, status="REVIEW",
                        )
                        return {
                            "ok": False, "warm_daemon": True, "platform": drv.platform_name,
                            "status": "REVIEW", "resolved_app": app or "",
                            "verdict_reason": msg, "last_thought": msg,
                            "rounds_executed": 0, "rounds": [],
                            "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                        }
                if (
                    drv.platform_name == "macos"
                    and bg
                    and app
                    and not bool(getattr(drv, "atomic_restore_fallback", False))
                    and NON_AX_APP_RE.search(app)
                ):
                    # Reachable when never_steal_focus=True OR when the driver cannot snapshot/restore at all.
                    if never_steal:
                        msg = (
                            f"「{app}」是非 AX/Qt 自绘应用，当前开启了严格零抢焦点 (never_steal_focus)；"
                            "已按免打扰策略安全暂缓，未切换前台、未移动鼠标。[NEVER_STEAL_FOCUS_DEFERRED]"
                        )
                    else:
                        msg = (
                            f"「{app}」是非 AX/Qt 应用，且当前驱动无法执行 Qt归还；"
                            "已停止，未切换前台。请关闭「后台免抢」后重试。"
                        )
                    from stream_copilot import write_pilot_hud_status
                    write_pilot_hud_status(
                        hud_p, active=False, goal=goal, thought=msg,
                        step_label="免打扰暂缓" if never_steal else "需前台模式", mode=scene_mode, round_idx=0, status="REVIEW",
                    )
                    return {
                        "ok": False, "warm_daemon": True, "platform": drv.platform_name,
                        "status": "REVIEW", "resolved_app": app or "",
                        "verdict_reason": msg, "last_thought": msg,
                        "rounds_executed": 0, "rounds": [],
                        "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    }

                steer_raw = req.get("steer_file")
                steer_p = Path(str(steer_raw)) if steer_raw else None
                from live_steer import LiveSteerChannel
                steer_chan = LiveSteerChannel(steer_p) if steer_p else None
                runner = ChunkRunner(
                    driver=drv,
                    qa_mode=False,
                    strict_qa=False,
                    allow_test_mutations=bool(req.get("allow_test_mutations", False)),
                    enable_jev_gate=not bool(req.get("no_jev", False)),
                    target_app=app,
                    aim_overlay=bool(req.get("aim_overlay", False)),
                    teach_mode=bool(req.get("teach_mode", False)),
                    steer_channel=steer_chan,
                    scene_profile=("game_pilot" if scene_mode == "game" else str(req.get("scene_profile") or "office_qa")),
                    human_authorized_actions=auth_list,
                    auto_escalate_focus=not bg,
                    permission_mode=permission_mode,
                    local_confirm_interactive=bool(req.get("local_confirm_interactive", False)),
                )
                endpoint = str(req.get("endpoint") or "")
                api_key_env = str(req.get("api_key_env") or "OPENAI_API_KEY")
                default_rounds = 40 if scene_mode == "game" else 12
                reports_root = Path.home() / ".cache" / "omni-ui-pilot" / "reports"
                copilot_report_dir: Optional[Path] = None
                if not bool(req.get("no_html_report", False)):
                    try:
                        copilot_report_dir = reports_root / f"copilot_{int(time.time() * 1000)}_{os.getpid()}"
                        copilot_report_dir.mkdir(parents=True, exist_ok=True)
                        # Auto-prune old copilot report dirs (keep latest 30) so disk never bloats
                        existing_dirs = sorted(
                            [p for p in reports_root.iterdir() if p.is_dir() and p.name.startswith("copilot_")],
                            key=lambda p: p.stat().st_mtime,
                            reverse=True,
                        )
                        for stale_d in existing_dirs[30:]:
                            import shutil as _shutil
                            _shutil.rmtree(stale_d, ignore_errors=True)
                    except Exception:
                        copilot_report_dir = None
                try:
                    res = run_copilot_loop(
                        runner=runner,
                        goal=goal,
                        backend=str(req.get("backend") or "openai_compat"),
                        endpoint=endpoint,
                        model=str(req.get("model") or ""),
                        api_key_env=api_key_env,
                        max_rounds=int(req.get("max_rounds", default_rounds)),
                        stream_lines=bool(req.get("stream_lines", True)),
                        text_only_ocr=bool(req.get("text_only_ocr", False)),
                        scene_mode=scene_mode,
                        hud_path=hud_p,
                        evidence_dir=copilot_report_dir,
                        kb_dir=(str(req.get("kb_dir") or "").strip() or None),
                    )
                    status = str(res.get("status") or "REVIEW")
                    final_status_for_cleanup = status
                    if session_restore_snap is not None and status == "PASS" and hasattr(drv, "restore_user_desktop_state"):
                        try:
                            drv.restore_user_desktop_state(session_restore_snap)
                        except Exception:
                            pass
                    reason = str(res.get("verdict_reason") or res.get("reason") or "")
                    paused_task_out = ""
                    try:
                        from subgoal_chainer import clear_paused_browser_session, save_paused_browser_session
                        if status == "REVIEW" and getattr(drv, "platform_name", "") == "tabbit":
                            cur_u_p = str((getattr(drv, "last_page_meta", None) or {}).get("url") or "")
                            save_paused_browser_session(
                                task_name=eff_task_name,
                                platform=drv.platform_name,
                                url=cur_u_p,
                                goal=orig_goal,
                                reason=reason,
                                checkpoints=res.get("checkpoints") or [],
                            )
                            paused_task_out = eff_task_name
                        elif resumed_from_pause and status == "PASS":
                            clear_paused_browser_session()
                    except Exception:
                        pass
                    ev_dict = dict(res.get("evidence") or {})
                    if copilot_report_dir is not None and not bool(req.get("no_html_report", False)):
                        try:
                            html_out = generate_html_replay_report(
                                record=res,
                                base_dir=copilot_report_dir,
                                out_html_path=copilot_report_dir / "replay_report.html",
                                recipe_title=(goal[:56] or "Omni-UI-Pilot Copilot"),
                            )
                            ev_dict["replay_html"] = f"file://{html_out}"
                            last_ptr = Path.home() / ".cache" / "omni-ui-pilot" / "last_report.txt"
                            last_ptr.parent.mkdir(parents=True, exist_ok=True)
                            last_ptr.write_text(str(html_out), encoding="utf-8")
                        except Exception:
                            pass
                    try:
                        # The desktop UI only persists a one-line history summary;
                        # keep the full per-round trace locally so REVIEW cases can
                        # be diagnosed without rerunning/driving the target app.
                        (Path.home() / ".cache/omni-ui-pilot/last_run_trace.json").write_text(
                            json.dumps({
                                "status": status,
                                "reason": reason,
                                "permission_mode": runner.permission_mode,
                                "report_path": ev_dict.get("replay_html", ""),
                                "six_clocks_ms": res.get("six_clocks_ms") or {},
                                "rounds": res.get("rounds") or [],
                            }, ensure_ascii=False, default=str),
                            encoding="utf-8",
                        )
                    except Exception:
                        pass
                    dur_total_c = round((time.perf_counter() - t0) * 1000.0, 2)
                    append_shared_history(
                        title=goal,
                        platform=str(drv.platform_name),
                        status=status,
                        reason=reason,
                        duration_ms=dur_total_c,
                        report_path=str(ev_dict.get("replay_html") or ""),
                    )
                    return {
                        "ok": status == "PASS",
                        "warm_daemon": True,
                        "platform": drv.platform_name,
                        "status": status,
                        "resolved_app": app or "",
                        "permission_mode": runner.permission_mode,
                        "verdict_reason": reason,
                        "last_thought": res.get("last_thought", ""),
                        "rounds_executed": res.get("rounds_executed", 0),
                        "executed_step_count": res.get("executed_step_count"),
                        "total_step_count": res.get("total_step_count"),
                        "pending_group_title": res.get("pending_group_title", ""),
                        "duration_ms": dur_total_c,
                        "six_clocks_ms": res.get("six_clocks_ms") or {},
                        "checkpoints": res.get("checkpoints") or [],
                        "dom_fast_path": res.get("dom_fast_path") or "",
                        "night_shift_route": night_shift_route,
                        "paused_browser_task": paused_task_out,
                        "network_anomalies": res.get("network_anomalies") or [],
                        "downloads": res.get("downloads") or [],
                        "evidence": ev_dict,
                        "rounds": res.get("rounds") or [],
                    }
                except Exception as exc:
                    from stream_copilot import format_copilot_error_message
                    err_s = str(exc)
                    friendly = format_copilot_error_message(exc, endpoint=endpoint, api_key_env=api_key_env)
                    return {
                        "ok": False,
                        "warm_daemon": True,
                        "platform": drv.platform_name,
                        "status": "ERROR",
                        "resolved_app": app or "",
                        "verdict_reason": friendly,
                        "raw_error": err_s[:240],
                        "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    }
            finally:
                if seat_ctx is not None:
                    try:
                        seat_ctx.release()
                    except Exception:
                        pass
                caff_lease.__exit__(None, None, None)
                _cleanup_ephemeral_browser_driver(
                    drv, keep_open=bool(keep_browser_open or final_status_for_cleanup == "REVIEW")
                )

        if op == "learn-lexicon":
            from visual_grounding import discover_hover_tooltips
            plat = str(req.get("platform") or "auto")
            app = (req.get("app") or "").strip() or None
            bg = bool(req.get("background_mode", True))
            out_lex = Path(str(req.get("output") or f"/tmp/omni_lexicon_{int(time.time())}.json")).resolve()
            roi_raw = req.get("roi")
            roi = [float(x) for x in roi_raw.split(",")] if isinstance(roi_raw, str) and roi_raw.strip() else (list(roi_raw) if isinstance(roi_raw, list) else [0.0, 0.0, 1.0, 0.18])
            drv = self._get_driver(
                platform=plat,
                background_mode=bg,
                target_app=app,
                privacy_guard=not bool(req.get("no_privacy_guard", False)),
            )
            if not app and hasattr(drv, "list_windows"):
                for w in drv.list_windows():
                    nm = (getattr(w, "app_name", "") or "").strip()
                    if nm and "omnipilot" not in nm.lower():
                        app = nm
                        if hasattr(drv, "background_target_app"):
                            drv.background_target_app = app
                        break
            if app and drv.platform_name == "macos":
                _ensure_macos_app_window_visible(app, drv)
            res = discover_hover_tooltips(
                driver=drv,
                out_lexicon_path=out_lex,
                app_name=app,
                toolbar_roi_norm=roi,
                max_icons=int(req.get("max_icons", 16)),
                hover_ms=int(req.get("hover_ms", 260)),
            )
            res["warm_daemon"] = True
            res["background_mode"] = bg
            res["resolved_app"] = app or ""
            res["output"] = str(out_lex)
            res["daemon_dispatch_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
            return res

        if op == "jarvis-hud":
            act = str(req.get("action") or "status").strip().lower()
            if act == "start":
                try:
                    from jarvis_tts import get_jarvis_speaker
                    get_jarvis_speaker().prewarm_cues_async()
                except Exception:
                    pass
                try:
                    from asr_refiner import prewarm_gateway_audio_conn_async
                    cfg_pw, vk_pw = _load_omni_settings_and_key()
                    ep_pw = str(cfg_pw.get("endpoint") or "").strip()
                    k_pw = vk_pw or resolve_api_key_from_env_or_zshrc(str(cfg_pw.get("api_key_env") or "OPENAI_API_KEY"))
                    prewarm_gateway_audio_conn_async(ep_pw, k_pw)
                except Exception:
                    pass
                st = start_jarvis_hud()
            elif act == "stop":
                st = stop_jarvis_hud()
            else:
                st = jarvis_hud_status()
            st["daemon_dispatch_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
            return st

        if op == "jarvis-stop":
            from jarvis_brain import write_jarvis_hud_state
            from jarvis_tts import get_jarvis_speaker
            get_jarvis_speaker().stop()
            try:
                steer_p = Path.home() / ".cache" / "omni-ui-pilot" / "steer.jsonl"
                steer_p.parent.mkdir(parents=True, exist_ok=True)
                with steer_p.open("a", encoding="utf-8") as sf:
                    sf.write(json.dumps({
                        "command": "abort",
                        "source": "jarvis_barge_in",
                        "ts_ms": int(time.time() * 1000),
                    }, ensure_ascii=False) + "\n")
            except Exception:
                pass
            write_jarvis_hud_state(
                state="idle",
                kicker="TIANSHU · STANDBY",
                text="",
                sub="",
                route="STOP",
            )
            return {"ok": True, "stopped": True, "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2)}

        if op == "voiceprint-status":
            from voiceprint_guard import voiceprint_status
            st = voiceprint_status()
            st["daemon_dispatch_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
            return st

        if op == "voiceprint-enroll":
            from voiceprint_guard import enroll_owner_from_wavs
            raw_wavs = req.get("wav_paths") or []
            wav_paths = [Path(str(w)) for w in raw_wavs if str(w).strip()]
            mode_val = str(req.get("mode") or "standard").strip().lower()
            owner_nm = str(req.get("owner_name") or "owner").strip()
            res = enroll_owner_from_wavs(wav_paths, owner_name=owner_nm, mode=mode_val)
            # Privacy hygiene: delete temporary enrollment WAV clips immediately after vector extraction!
            if bool(req.get("cleanup_wavs", True)):
                for wp in wav_paths:
                    try:
                        if wp.exists() and str(wp).startswith("/tmp/omni_enroll_"):
                            wp.unlink()
                    except OSError:
                        pass
            res["daemon_dispatch_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
            return res

        if op == "voiceprint-config":
            from voiceprint_guard import set_voiceprint_preferences
            en = req.get("enabled") if "enabled" in req else None
            md_val = str(req.get("mode") or "").strip().lower() or None
            res = set_voiceprint_preferences(enabled=en, mode=md_val)
            res["daemon_dispatch_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
            return res

        if op == "voiceprint-clear":
            from voiceprint_guard import clear_owner_voiceprint
            res = clear_owner_voiceprint()
            res["daemon_dispatch_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
            return res

        if op == "voiceprint-verify":
            from voiceprint_guard import verify_wav_against_owner
            clip_p = Path(str(req.get("wav_path") or "")) if req.get("wav_path") else None
            res = verify_wav_against_owner(clip_p, mode_override=str(req.get("mode") or "").strip().lower() or None)
            res["daemon_dispatch_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
            return res

        if op == "_sentinel-capture":
            app_nm = str(req.get("app") or "").strip() or None
            drv = self._get_driver(platform="auto", background_mode=bool(app_nm), privacy_guard=True)
            pkt = drv.capture_frame(app_name=app_nm, max_long_edge=960)
            return {"ok": True, "frame": pkt}

        if op == "prewarm-screen":
            drv = self._get_driver(platform="auto", background_mode=False, privacy_guard=True)
            pkt = drv.capture_frame(app_name=None, max_long_edge=1280)
            with self._prewarm_lock:
                self._prewarmed_frame = pkt
                self._prewarmed_ts = time.time()
            return {
                "ok": True,
                "prewarmed": True,
                "frame_size": f"{pkt.frame_w}x{pkt.frame_h}",
                "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }

        if op == "dry-run":
            res_dr = self._run_safe_dry_run()
            res_dr["daemon_dispatch_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
            return res_dr

        if op == "watch-add":
            from proactive_sentinel import parse_watch_intent_zh
            cond = str(req.get("condition") or "").strip()
            spec = parse_watch_intent_zh(cond)
            if req.get("mode") in ("text", "change"):
                spec["mode"] = str(req["mode"])
            if isinstance(req.get("keywords"), list) and req["keywords"]:
                spec["keywords"] = [str(x) for x in req["keywords"]]
            if req.get("target_app"):
                spec["target_app"] = str(req["target_app"])
            if "confirm_with_jev" in req:
                spec["confirm_with_jev"] = bool(req["confirm_with_jev"])
            created = self._get_watch_mgr().add_watch(**spec)
            return {"ok": True, "watch": created, "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2)}

        if op == "watch-list":
            items = self._watch_mgr.list_watches(active_only=bool(req.get("active_only", True))) if self._watch_mgr is not None else []
            return {"ok": True, "watches": items, "count": len(items), "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2)}

        if op == "watch-cancel":
            wid = str(req.get("watch_id") or "all").strip()
            res_c = self._watch_mgr.cancel_watch(wid) if self._watch_mgr is not None else {"ok": True, "cancelled_count": 0}
            res_c["daemon_dispatch_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
            return res_c

        if op == "task-ledger":
            from task_ledger import format_ledger_summary_zh, list_recent_tasks
            active_w = self._watch_mgr.list_watches(active_only=True) if self._watch_mgr is not None else []
            lim = int(req.get("limit") or 10)
            return {
                "ok": True,
                "tasks": list_recent_tasks(limit=lim),
                "active_watches": active_w,
                "summary": format_ledger_summary_zh(limit=4, active_watches=active_w),
                "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }

        if op == "sys-audio-status":
            st_sa = self._get_sys_audio_mgr().status()
            st_sa["daemon_dispatch_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
            return st_sa

        if op == "sys-audio-start":
            st_sa = self._get_sys_audio_mgr().start(locale=str(req.get("locale") or "zh-CN"))
            st_sa["daemon_dispatch_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
            return st_sa

        if op == "sys-audio-stop":
            st_sa = self._get_sys_audio_mgr().stop()
            st_sa["daemon_dispatch_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
            return st_sa

        if op == "jarvis-persona":
            from jarvis_brain import load_jarvis_persona, save_jarvis_persona
            from jarvis_tts import get_jarvis_speaker
            if req.get("persona"):
                p_new = save_jarvis_persona(str(req["persona"]))
                sp = get_jarvis_speaker()
                if hasattr(sp, "set_persona"):
                    sp.set_persona(p_new)
                    sp.prewarm_cues_async()
            else:
                p_new = load_jarvis_persona()
            return {"ok": True, "persona": p_new, "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2)}

        if op == "jarvis-turn":
            from jarvis_brain import run_jarvis_turn
            cfg, vault_key = _load_omni_settings_and_key()
            utterance = str(req.get("utterance") or req.get("text") or "").strip()
            speak_flag = bool(req.get("speak", True))
            voice_clip = str(req.get("voice_clip") or "").strip()
            is_ptt = bool(req.get("is_ptt", False))
            ep = str(req.get("endpoint") or cfg.get("endpoint") or "").strip()
            mdl = str(req.get("model") or cfg.get("model") or "gpt-6-luna").strip()
            api_key_env = str(req.get("api_key_env") or cfg.get("api_key_env") or "OPENAI_API_KEY").strip()
            api_key = str(req.get("api_key") or "").strip() or vault_key or resolve_api_key_from_env_or_zshrc(api_key_env)
            kb_dir_val = str(req.get("kb_dir") or cfg.get("kb_dir") or "").strip() or None

            speaker_meta: Dict[str, Any] = {"enrolled": False, "verified": True, "score": 1.0, "is_ptt": is_ptt}
            if voice_clip and not is_ptt:
                try:
                    from voiceprint_guard import verify_wav_against_owner
                    vres = verify_wav_against_owner(Path(voice_clip))
                    speaker_meta = vres
                    if vres.get("enrolled") and vres.get("enabled") and not vres.get("verified", True):
                        return {
                            "ok": True,
                            "route": "SPEAKER_REJECTED",
                            "reply": "",
                            "speaker_verified": False,
                            "speaker_enrolled": True,
                            "speaker_score": vres.get("score", 0.0),
                            "speaker_threshold": vres.get("threshold", 0.56),
                            "speaker_reason": vres.get("reason", "stranger_voice_rejected"),
                            "daemon_dispatch_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                        }
                except Exception:
                    pass

            # 3-Tier Adaptive Hybrid ASR refinement (0 MB RAM Tier-1 + Smart Qwen-Omni Tier-2 + Swap-Guarded Local Tier-3)
            raw_utterance = utterance
            asr_meta: Dict[str, Any] = {}
            try:
                from asr_refiner import refine_voice_transcript
                asr_meta = refine_voice_transcript(
                    utterance,
                    voice_clip or None,
                    endpoint=ep,
                    api_key=api_key,
                    is_ptt=is_ptt,
                )
                refined_u = str(asr_meta.get("text") or "").strip()
                if refined_u:
                    utterance = refined_u
                    if asr_meta.get("changed") and len(utterance) >= 2:
                        from jarvis_brain import write_jarvis_hud_state
                        write_jarvis_hud_state(
                            state="working",
                            kicker="TIANSHU · EXECUTING",
                            text=f"收到，正在处理：「{utterance}」",
                            sub=f"已精校识别 ({asr_meta.get('engine', 'ASR')} · {asr_meta.get('ms', 0)}ms)",
                            route="VOICE",
                        )
            except Exception:
                pass

            ctx_app_req = str(req.get("context_app") or "").strip()

            def _capture_foreground_ram() -> Any:
                # Hit speculative pre-warmed RAM frame in <0.1ms if captured within last 4.5s!
                with self._prewarm_lock:
                    if self._prewarmed_frame is not None and (time.time() - self._prewarmed_ts) <= 4.5:
                        pkt = self._prewarmed_frame
                        self._prewarmed_frame = None
                        self._prewarmed_ts = 0.0
                        return pkt
                # Otherwise capture fresh visible screen (full display @ 1600px, privacy_guard=True, 0 disk I/O!)
                drv = self._get_driver(platform="auto", background_mode=False, privacy_guard=True)
                return drv.capture_frame(app_name=None, max_long_edge=1600)

            def _read_sys_audio_ctx() -> str:
                from sys_audio_buffer import format_sys_audio_context
                return format_sys_audio_context(minutes=5.0)

            eff_perm_mode = str(req.get("permission_mode") or cfg.get("permission_mode") or "standard").strip().lower()

            def _exec_desktop_goal(goal_str: str) -> Dict[str, Any]:
                steer_p = str(Path.home() / ".cache" / "omni-ui-pilot" / "steer.jsonl")
                return self.handle_request({
                    "op": "copilot",
                    "goal": goal_str,
                    "platform": "auto",
                    "backend": str(cfg.get("backend") or "openai_compat"),
                    "endpoint": ep,
                    "model": mdl,
                    "api_key": api_key,
                    "api_key_env": api_key_env,
                    "kb_dir": kb_dir_val or "",
                    "background_mode": bool(cfg.get("background_mode", False)),
                    "atomic_restore": bool(cfg.get("atomic_restore", True)),
                    "permission_mode": eff_perm_mode,
                    "human_authorized_actions": f"mode:{eff_perm_mode}",
                    "text_only_ocr": bool(cfg.get("text_only_ocr", False)),
                    "steer_file": steer_p,
                    "max_rounds": 8,
                })

            jres = run_jarvis_turn(
                utterance=utterance,
                endpoint=ep,
                model=mdl,
                api_key=api_key,
                kb_dir=kb_dir_val,
                capture_screen_fn=_capture_foreground_ram,
                execute_action_fn=_exec_desktop_goal,
                speak=speak_flag,
                context_app=ctx_app_req or None,
                watch_mgr=self._get_watch_mgr(),
                sys_audio_fn=_read_sys_audio_ctx,
                dry_run_fn=self._run_safe_dry_run,
                permission_mode=eff_perm_mode,
            )
            jres["speaker_verified"] = bool(speaker_meta.get("verified", True))
            jres["speaker_enrolled"] = bool(speaker_meta.get("enrolled", False))
            jres["speaker_score"] = float(speaker_meta.get("score", 1.0))
            jres["is_ptt"] = is_ptt
            jres["raw_utterance"] = raw_utterance
            jres["refined_utterance"] = utterance
            if asr_meta:
                jres["asr_engine"] = asr_meta.get("engine", "")
                jres["asr_ms"] = asr_meta.get("ms", 0.0)
            jres["daemon_dispatch_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
            return jres

        return {"ok": False, "error": f"unsupported_op:{op}"}

    def _handle_request_safe(self, req: Dict[str, Any]) -> Dict[str, Any]:
        op = str(req.get("op") or "ping").strip().lower()
        # Pure network/status/read-only non-capture RPCs & instant barge-in run concurrently in worker threads (<1ms ping!)
        if op in (
            "ping", "host-info", "probe-remote", "list-models", "test-model", "doctor",
            "list-windows", "kb-search", "jarvis-stop", "jarvis-hud",
            "voiceprint-status", "voiceprint-enroll", "voiceprint-config", "voiceprint-clear", "voiceprint-verify",
            "watch-add", "watch-list", "watch-cancel", "task-ledger",
            "sys-audio-status", "sys-audio-start", "sys-audio-stop", "jarvis-persona",
            "shutdown",
        ):
            return self.handle_request(req)
        # macOS Sequoia 15 requires CGWindowListCreateImage & AppKit UI ops on the main thread (avoids 30s WindowServer stall!)
        if threading.current_thread() is threading.main_thread():
            return self.handle_request(req)
        with self._state_lock:
            if self._ui_busy:
                return {"ok": False, "status": "ERROR", "error": "BUSY_ACTIVE_RUN", "verdict_reason": "上一条任务仍在执行中，请先点击「急停」后再发起新任务"}
            self._ui_busy = True
        done_ev = threading.Event()
        box: Dict[str, Any] = {}
        self._ui_queue.put((req, done_ev, box))
        done_ev.wait()
        return box.get("resp", {"ok": False, "error": "ui_dispatch_failed"})

    def _serve_connection(self, conn: socket.socket) -> None:
        with self._state_lock:
            self._active_requests += 1
            self._last_activity = time.time()
        try:
            conn.settimeout(30.0)
            chunks: List[bytes] = []
            while True:
                buf = conn.recv(65536)
                if not buf:
                    break
                chunks.append(buf)
                if b"\n" in buf:
                    break
            raw_line = b"".join(chunks).decode("utf-8", errors="replace").strip()
            if not raw_line:
                resp = {"ok": False, "error": "empty_request"}
            else:
                try:
                    req = json.loads(raw_line)
                    resp = self._handle_request_safe(req)
                except Exception as exc:
                    resp = {"ok": False, "error": str(exc)}
            out_bytes = (json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8")
            conn.sendall(out_bytes)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass
            with self._state_lock:
                self._active_requests = max(0, self._active_requests - 1)
                self._last_activity = time.time()

    def serve_forever(self) -> None:
        if not hasattr(socket, "AF_UNIX"):
            raise RuntimeError("AF_UNIX sockets are not supported on this platform")
        if self.socket_path.exists():
            try:
                self.socket_path.unlink()
            except OSError:
                pass
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        # Atomic 0600 socket creation (eliminates Linux TOCTOU world-connectable window before chmod!)
        old_umask = os.umask(0o177)
        try:
            srv.bind(str(self.socket_path))
        finally:
            os.umask(old_umask)
        try:
            os.chmod(self.socket_path, 0o600)
        except OSError:
            pass
        srv.listen(16)
        my_pid_str = str(os.getpid())
        self.pid_path.write_text(my_pid_str, encoding="utf-8")

        def _sig_stop(_signum: int, _frame: Any) -> None:
            self._stop_flag = True

        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGTERM, _sig_stop)
            signal.signal(signal.SIGINT, _sig_stop)

        self._last_activity = time.time()

        def _accept_loop() -> None:
            while not self._stop_flag:
                try:
                    ready, _, _ = select.select([srv], [], [], 0.5)
                except (InterruptedError, OSError, ValueError):
                    continue
                if not ready:
                    continue
                try:
                    conn, _ = srv.accept()
                except OSError:
                    break
                t = threading.Thread(target=self._serve_connection, args=(conn,), daemon=True)
                t.start()

        accept_thread = threading.Thread(target=_accept_loop, daemon=True)
        accept_thread.start()
        try:
            # Accept health checks first. AppKit stays on the main thread and is
            # initialized before this thread services the first capture request.
            if sys.platform == "darwin" and threading.current_thread() is threading.main_thread():
                try:
                    import AppKit as _ak
                    ns_app = _ak.NSApplication.sharedApplication()
                    if ns_app is not None and hasattr(_ak, "NSApplicationActivationPolicyProhibited"):
                        ns_app.setActivationPolicy_(_ak.NSApplicationActivationPolicyProhibited)
                except Exception:
                    pass
            if threading.current_thread() is threading.main_thread():
                threading.Thread(target=self._prewarm_services, daemon=True).start()
            # Main thread services UI/Quartz/AX/Vision queue (0% idle CPU via blocking Queue.get timeout)
            while not self._stop_flag:
                if self._parent_bound:
                    cur_ppid = os.getppid() if hasattr(os, "getppid") else 1
                    if cur_ppid == self._initial_ppid:
                        # Managed direct child of OmniPilot.app: stay warm 24/7 at 0.0% CPU as long as OmniPilot.app is open!
                        with self._state_lock:
                            self._last_activity = time.time()
                    else:
                        # OmniPilot.app exited -> clean up child warm daemon immediately once active request drains
                        with self._state_lock:
                            if self._active_requests == 0:
                                break
                with self._state_lock:
                    active = self._active_requests
                    idle_elapsed = time.time() - self._last_activity
                if self.idle_timeout_sec > 0.0 and active == 0 and idle_elapsed >= self.idle_timeout_sec:
                    break
                try:
                    req, done_ev, box = self._ui_queue.get(timeout=0.5)
                except queue.Empty:
                    continue
                try:
                    box["resp"] = self.handle_request(req)
                except Exception as exc:
                    box["resp"] = {"ok": False, "error": str(exc)}
                finally:
                    with self._state_lock:
                        self._ui_busy = False
                        self._last_activity = time.time()
                    done_ev.set()
        finally:
            self._stop_flag = True
            try:
                srv.close()
            except OSError:
                pass
            accept_thread.join(timeout=1.0)
            # Only unlink socket/pid if we are still the recorded owner (never wipe a replacement daemon's socket)
            still_owner = True
            try:
                if self.pid_path.exists():
                    still_owner = self.pid_path.read_text(encoding="utf-8").strip() == my_pid_str
            except OSError:
                still_owner = False
            if still_owner:
                for p in (self.socket_path, self.pid_path):
                    try:
                        if p.exists():
                            p.unlink()
                    except OSError:
                        pass


def query_daemon(
    payload: Dict[str, Any],
    socket_path: Optional[Path] = None,
    timeout_sec: float = 45.0,
) -> Dict[str, Any]:
    sock_p = Path(socket_path) if socket_path else default_socket_path()
    cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    cli.settimeout(timeout_sec)
    try:
        cli.connect(str(sock_p))
        cli.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        chunks: List[bytes] = []
        while True:
            buf = cli.recv(65536)
            if not buf:
                break
            chunks.append(buf)
            if b"\n" in buf:
                break
        return json.loads(b"".join(chunks).decode("utf-8", errors="replace").strip())
    finally:
        try:
            cli.close()
        except OSError:
            pass


def start_daemon_background(
    socket_path: Optional[Path] = None,
    pid_path: Optional[Path] = None,
    idle_timeout_sec: float = 1800.0,
) -> Dict[str, Any]:
    sock_p = Path(socket_path) if socket_path else default_socket_path()
    pid_p = Path(pid_path) if pid_path else default_pid_path()
    if sock_p.exists():
        try:
            pong = query_daemon({"op": "ping"}, socket_path=sock_p, timeout_sec=1.5)
            if pong.get("ok"):
                return {"ok": True, "already_running": True, "socket": str(sock_p), **pong}
        except Exception:
            # Verify existing PID isn't merely busy before unlinking socket
            if pid_p.exists():
                try:
                    old_pid = int(pid_p.read_text(encoding="utf-8").strip())
                    os.kill(old_pid, 0)
                    time.sleep(0.25)
                    pong2 = query_daemon({"op": "ping"}, socket_path=sock_p, timeout_sec=2.0)
                    if pong2.get("ok"):
                        return {"ok": True, "already_running": True, "socket": str(sock_p), **pong2}
                except Exception:
                    pass
            try:
                sock_p.unlink()
            except OSError:
                pass

    cmd = [
        sys.executable,
        "-B",
        str(Path(__file__).resolve()),
        "--serve",
        "--socket",
        str(sock_p),
        "--pid-file",
        str(pid_p),
        "--idle-timeout-sec",
        str(idle_timeout_sec),
    ]
    subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    deadline = time.time() + 6.0
    while time.time() < deadline:
        if sock_p.exists():
            try:
                pong = query_daemon({"op": "ping"}, socket_path=sock_p, timeout_sec=1.0)
                if pong.get("ok"):
                    return {"ok": True, "started": True, "socket": str(sock_p), **pong}
            except Exception:
                pass
        time.sleep(0.08)
    return {"ok": False, "error": "daemon_start_timeout", "socket": str(sock_p)}


def stop_daemon(socket_path: Optional[Path] = None, pid_path: Optional[Path] = None) -> Dict[str, Any]:
    sock_p = Path(socket_path) if socket_path else default_socket_path()
    pid_p = Path(pid_path) if pid_path else default_pid_path()
    if sock_p.exists():
        try:
            res = query_daemon({"op": "shutdown"}, socket_path=sock_p, timeout_sec=2.0)
            time.sleep(0.1)
            return {"ok": True, "stopped": True, **res}
        except Exception:
            pass
    if pid_p.exists():
        try:
            pid = int(pid_p.read_text(encoding="utf-8").strip())
            os.kill(pid, signal.SIGTERM)
        except Exception:
            pass
        try:
            pid_p.unlink()
        except OSError:
            pass
    if sock_p.exists():
        try:
            sock_p.unlink()
        except OSError:
            pass
    return {"ok": True, "stopped": True}


def daemon_status(socket_path: Optional[Path] = None) -> Dict[str, Any]:
    sock_p = Path(socket_path) if socket_path else default_socket_path()
    if not sock_p.exists():
        return {"running": False, "socket": str(sock_p)}
    try:
        pong = query_daemon({"op": "ping"}, socket_path=sock_p, timeout_sec=1.5)
        return {"running": bool(pong.get("ok")), "socket": str(sock_p), **pong}
    except Exception as exc:
        return {"running": False, "socket": str(sock_p), "error": str(exc)}


def main() -> int:
    ap = argparse.ArgumentParser(description="Omni-UI-Pilot Warm Unix-Socket Daemon")
    ap.add_argument("--serve", action="store_true")
    ap.add_argument("--socket", default=str(default_socket_path()))
    ap.add_argument("--pid-file", default=str(default_pid_path()))
    ap.add_argument("--idle-timeout-sec", type=float, default=1800.0)
    args = ap.parse_args()
    if args.serve:
        OmniWarmDaemon(
            socket_path=Path(args.socket),
            pid_path=Path(args.pid_file),
            idle_timeout_sec=args.idle_timeout_sec,
        ).serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
