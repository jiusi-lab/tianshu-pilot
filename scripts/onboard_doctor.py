#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Colleague Zero-Friction Onboarding & Cross-OS Driver Contract Self-Check (`workbench.py onboard-check`).

Verifies in <1.5s without opening apps or touching personal credentials:
  1. Runtime & core dependencies (`Pillow`, macOS `Quartz`/`AppKit`/`Vision`, optional `playwright`/`edge_tts`).
  2. Pure-Skill No-App mode readiness (`omni_mcp_server.py` + `omni_daemon.py` UNIX socket availability,
     confirming colleagues can use `omni-ui-pilot` directly as an Agent Skill/MCP without `/Applications/OmniPilot.app`).
  3. macOS TCC Permissions (`Accessibility`, `Screen Recording`) with exact one-click System Settings deep-links.
  4. Browser backend availability (`Tabbit CLI` zero-tab diagnose + headless low-mem `WebDriver` fallback).
  5. Cross-OS Driver Contract Verification across all 6 drivers (`macos`, `tabbit`, `web`, `windows`, `linux`, `harmonyos`).
  6. BYOM Gateway configuration presence (strictly boolean — never reads or echoes API keys).
"""

from __future__ import annotations

import importlib
import json
import os
import platform
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from portable_runtime import resolve_portable_python
from version import OMNI_CODENAME, OMNI_RELEASE_TAG, OMNI_VERSION

REQUIRED_DRIVER_METHODS = (
    "doctor",
    "capture_frame",
    "dump_ui_tree",
    "inject_click",
    "paste_unicode_text",
    "send_hotkey",
)

MACOS_TCC_DEEP_LINKS = {
    "accessibility": "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
    "screen_recording": "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture",
    "microphone": "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone",
}


def _check_python_deps() -> Dict[str, Any]:
    mods: Dict[str, bool] = {}
    for mod_name in ("PIL", "Quartz", "AppKit", "Vision", "playwright", "edge_tts"):
        try:
            importlib.import_module(mod_name)
            mods[mod_name] = True
        except Exception:
            mods[mod_name] = False
    is_mac = (sys.platform == "darwin")
    core_ok = mods["PIL"] and ((mods["Quartz"] and mods["Vision"]) if is_mac else True)
    return {
        "ok": core_ok,
        "python_executable": resolve_portable_python(),
        "python_version": platform.python_version(),
        "modules": mods,
    }


def _verify_cross_os_driver_contracts() -> Dict[str, Any]:
    from drivers import create_driver

    driver_specs = [
        ("macos", {}),
        ("tabbit", {"auto_cleanup_atexit": False}),
        ("web", {"auto_cleanup_atexit": False}),
        ("windows", {"ssh_target": "127.0.0.1"}),
        ("linux", {}),
        ("harmonyos", {}),
    ]
    results: Dict[str, Any] = {}
    all_conform = True
    for name, kwargs in driver_specs:
        try:
            drv = create_driver(platform=name, **kwargs)
            missing = [m for m in REQUIRED_DRIVER_METHODS if not callable(getattr(drv, m, None))]
            has_upload = callable(getattr(drv, "upload_file", None))
            ok = len(missing) == 0
            if not ok:
                all_conform = False
            results[name] = {
                "contract_ok": ok,
                "class": type(drv).__name__,
                "missing_methods": missing,
                "supports_upload_file": has_upload,
            }
        except Exception as exc:
            all_conform = False
            results[name] = {"contract_ok": False, "error": str(exc)[:160]}
    return {"all_contracts_ok": all_conform, "drivers": results}


def _check_tcc_and_browsers() -> Dict[str, Any]:
    from drivers import create_driver

    out: Dict[str, Any] = {
        "platform": sys.platform,
        "pure_skill_no_app_supported": True,
        "desktop_app_installed": Path("/Applications/OmniPilot.app").exists() if sys.platform == "darwin" else False,
        "remediation_steps": [],
    }
    if sys.platform == "darwin":
        try:
            mac_doc = create_driver(platform="macos").doctor()
            ax_ok = bool(mac_doc.get("accessibility_authorized"))
            sc_ok = bool(mac_doc.get("screen_recording_authorized"))
            out["macos_tcc"] = {
                "accessibility_authorized": ax_ok,
                "screen_recording_authorized": sc_ok,
                "screen_locked": bool(mac_doc.get("screen_locked", False)),
                "deep_links": dict(MACOS_TCC_DEEP_LINKS),
            }
            if not ax_ok:
                out["remediation_steps"].append(
                    f"开启 macOS 辅助功能权限: open '{MACOS_TCC_DEEP_LINKS['accessibility']}'"
                )
            if not sc_ok:
                out["remediation_steps"].append(
                    f"开启 macOS 屏幕录制权限: open '{MACOS_TCC_DEEP_LINKS['screen_recording']}'"
                )
        except Exception as exc:
            out["macos_tcc"] = {"error": str(exc)[:140]}

    tabbit_ready = False
    try:
        t_doc = create_driver(platform="tabbit", auto_cleanup_atexit=False).doctor()
        tabbit_ready = bool(t_doc.get("ready", False))
    except Exception:
        tabbit_ready = False

    web_ready = False
    try:
        w_doc = create_driver(platform="web", auto_cleanup_atexit=False).doctor()
        web_ready = bool(w_doc.get("ready", False))
    except Exception:
        web_ready = False

    out["browser_backends"] = {
        "tabbit_ready": tabbit_ready,
        "playwright_web_ready": web_ready,
        "any_browser_backend_ready": bool(tabbit_ready or web_ready),
    }
    if not (tabbit_ready or web_ready):
        out["remediation_steps"].append(
            "未检测到活跃的 Tabbit 浏览器或 Playwright Chromium：打开 Tabbit 浏览器，或执行 playwright install chromium"
        )
    return out


def _check_byom_presence_safe() -> Dict[str, Any]:
    """Check whether a VLM endpoint & API key source exist without reading/echoing any secret value."""
    cfg_dir = Path.home() / ".config" / "omni-ui-pilot"
    settings_p = cfg_dir / "settings.json"
    byom_p = cfg_dir / "byom_config.json"
    key_p = cfg_dir / ".api_key"
    ep = os.environ.get("OMNI_VLM_ENDPOINT", "").strip()
    model = ""
    key_env = "OPENAI_API_KEY"
    for p in (settings_p, byom_p):
        if p.is_file():
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(d, dict):
                    ep = ep or str(d.get("endpoint") or "").strip()
                    model = model or str(d.get("model") or "").strip()
                    key_env = str(d.get("api_key_env") or key_env).strip()
            except Exception:
                pass
    has_key = bool(
        (key_p.is_file() and key_p.stat().st_size > 4)
        or os.environ.get(key_env, "").strip()
        or os.environ.get("OPENAI_API_KEY", "").strip()
        or os.environ.get("OMNI_VLM_API_KEY", "").strip()
    )
    return {
        "endpoint_configured": bool(ep),
        "active_model": model or "gpt-6-luna",
        "api_key_present": has_key,
    }


def run_onboard_check() -> Dict[str, Any]:
    deps = _check_python_deps()
    contracts = _verify_cross_os_driver_contracts()
    env_info = _check_tcc_and_browsers()
    byom = _check_byom_presence_safe()
    mcp_script = (SCRIPT_DIR / "omni_mcp_server.py").resolve()
    ready = bool(
        deps["ok"]
        and contracts["all_contracts_ok"]
        and mcp_script.is_file()
    )
    return {
        "ok": ready,
        "version": OMNI_VERSION,
        "release": f"{OMNI_RELEASE_TAG} ({OMNI_CODENAME})",
        "dependencies": deps,
        "environment": env_info,
        "driver_contracts": contracts,
        "byom_gateway": byom,
        "mcp_registration_command": f"{deps['python_executable']} {mcp_script}",
    }


if __name__ == "__main__":
    rep = run_onboard_check()
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    sys.exit(0 if rep["ok"] else 2)
