#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unified Cross-OS UI Driver Factory (`macos` | `windows` | `linux` | `harmonyos`)."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path
from typing import Any, Optional

from .android_driver import AndroidDriver
from .harmony_driver import HarmonyOSDriver
from .ios_driver import IOSDriver
from .linux_driver import LinuxDriver
from .macos_driver import MacOSDriver
from .tabbit_driver import TabbitDriver
from .web_driver import PlaywrightWebDriver
from .windows_driver import WindowsDriver


def has_tabbit_cli() -> bool:
    return (Path.home() / ".local/bin/tabbit-cli").is_file() or (shutil.which("tabbit-cli") is not None)


def detect_host_platform() -> str:
    if sys.platform == "darwin":
        return "macos"
    if sys.platform == "win32":
        return "windows"
    if sys.platform.startswith("linux"):
        return "linux"
    return "macos"


def create_driver(
    platform: str = "auto",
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
    privacy_guard: bool = True,
    max_long_edge: int = 1280,
    task_name: str = "omni-ui-pilot-tabbit",
    auto_cleanup_atexit: bool = True,
    background_mode: bool = False,
    target_app: Optional[str] = None,
    atomic_restore_fallback: bool = False,
) -> Any:
    plat = (platform or "auto").strip().lower()
    if plat == "auto":
        plat = detect_host_platform()
    if plat in ("mac", "macos", "darwin"):
        return MacOSDriver(
            privacy_guard=privacy_guard,
            max_long_edge=max_long_edge,
            background_mode=background_mode,
            background_target_app=target_app,
            atomic_restore_fallback=atomic_restore_fallback,
        )
    if plat in ("win", "windows", "win32"):
        return WindowsDriver(
            ssh_target=ssh_target,
            ssh_port=ssh_port,
            ssh_user=ssh_user,
            ssh_cred_id=ssh_cred_id,
            ssh_auth_mode=ssh_auth_mode,
            ssh_key_path=ssh_key_path,
            privacy_guard=privacy_guard,
            max_long_edge=max_long_edge,
        )
    if plat in ("linux", "xinchang", "uos", "kylin"):
        return LinuxDriver(
            ssh_target=ssh_target,
            ssh_port=ssh_port,
            ssh_cred_id=ssh_cred_id,
            ssh_auth_mode=ssh_auth_mode,
            ssh_key_path=ssh_key_path,
            privacy_guard=privacy_guard,
            max_long_edge=max_long_edge,
        )
    if plat in ("android", "adb", "xiaomi", "redmi", "hyperos", "oppo", "coloros", "oneplus", "realme", "vivo", "iqoo", "honor", "安卓", "小米"):
        return AndroidDriver(
            serial=android_serial or harmony_serial,
            privacy_guard=privacy_guard,
            max_long_edge=max_long_edge,
        )
    if plat in ("ios", "iphone", "ipad", "wda", "apple", "苹果"):
        return IOSDriver(
            udid=ios_udid or harmony_serial,
            wda_url=wda_url,
            privacy_guard=privacy_guard,
            max_long_edge=max_long_edge,
        )
    if plat in ("harmony", "harmonyos", "ohos", "hongmeng", "鸿蒙"):
        return HarmonyOSDriver(
            serial=harmony_serial,
            privacy_guard=privacy_guard,
            max_long_edge=max_long_edge,
        )
    if plat in ("web", "browser", "playwright"):
        return PlaywrightWebDriver(
            privacy_guard=privacy_guard,
            max_long_edge=max_long_edge,
            auto_cleanup_atexit=auto_cleanup_atexit,
        )
    if plat == "tabbit":
        if has_tabbit_cli():
            return TabbitDriver(
                task_name=task_name,
                privacy_guard=privacy_guard,
                max_long_edge=max_long_edge,
                auto_cleanup_atexit=auto_cleanup_atexit,
            )
        # Colleague machine without Tabbit Browser -> transparent fallback to standard Playwright/CDP WebDriver!
        return PlaywrightWebDriver(
            privacy_guard=privacy_guard,
            max_long_edge=max_long_edge,
            auto_cleanup_atexit=auto_cleanup_atexit,
        )
    raise ValueError(f"Unsupported platform '{platform}' (expected macos|windows|linux|android|ios|harmonyos|tabbit|web)")
