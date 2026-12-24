#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""macOS System Audio Rolling Transcript Manager (`sys_audio_buffer.py`, v3.4.0).

On-demand (default OFF = 0% CPU) manager for `omni_sysaudio_tap.m` + 5-minute rolling
system-audio transcript ring buffer (`~/.cache/omni-ui-pilot/sys_audio_transcript.jsonl`).
Zero raw audio persisted on disk; lets J.A.R.V.I.S. answer "刚才会议/视频里说了啥".
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

CACHE_DIR = Path.home() / ".cache" / "omni-ui-pilot"
DEFAULT_TRANSCRIPT_PATH = CACHE_DIR / "sys_audio_transcript.jsonl"
DEFAULT_PID_PATH = CACHE_DIR / "sys_audio.pid"
DEFAULT_LOG_PATH = CACHE_DIR / "sys_audio.log"
DEFAULT_APP_BUNDLE = CACHE_DIR / "OmniSysAudio.app"


def _pid_alive(pid: int) -> bool:
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def read_recent_sys_audio(
    *,
    minutes: float = 5.0,
    max_lines: int = 80,
    transcript_path: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    p = Path(transcript_path) if transcript_path else DEFAULT_TRANSCRIPT_PATH
    if not p.exists():
        return []
    cutoff_ms = int((time.time() - max(0.5, float(minutes)) * 60.0) * 1000)
    out: List[Dict[str, Any]] = []
    try:
        for ln in p.read_text(encoding="utf-8", errors="ignore").splitlines():
            ln = ln.strip()
            if not ln:
                continue
            try:
                obj = json.loads(ln)
            except Exception:
                continue
            if isinstance(obj, dict) and int(obj.get("ts_ms") or 0) >= cutoff_ms and str(obj.get("text") or "").strip():
                out.append(obj)
    except Exception:
        return []
    return out[-max(1, int(max_lines)) :]


def format_sys_audio_context(
    *,
    minutes: float = 5.0,
    transcript_path: Optional[Path] = None,
) -> str:
    rows = read_recent_sys_audio(minutes=minutes, max_lines=60, transcript_path=transcript_path)
    if not rows:
        return ""
    lines = []
    for r in rows:
        t_str = time.strftime("%H:%M:%S", time.localtime(int(r["ts_ms"]) / 1000.0))
        lines.append(f"[{t_str}] {str(r['text']).strip()}")
    return "\n".join(lines)[-3200:]


def _ensure_sysaudio_binary(src_m: Path) -> Path:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    bin_path = DEFAULT_APP_BUNDLE / "Contents" / "MacOS" / "OmniSysAudio"
    if bin_path.exists() and bin_path.stat().st_mtime >= src_m.stat().st_mtime:
        return bin_path

    macos_dir = DEFAULT_APP_BUNDLE / "Contents" / "MacOS"
    macos_dir.mkdir(parents=True, exist_ok=True)
    plist = DEFAULT_APP_BUNDLE / "Contents" / "Info.plist"
    plist.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleExecutable</key><string>OmniSysAudio</string>
  <key>CFBundleIdentifier</key><string>com.omnipilot.sysaudio</string>
  <key>CFBundleName</key><string>OmniSysAudio</string>
  <key>CFBundleShortVersionString</key><string>3.4.0</string>
  <key>CFBundleVersion</key><string>340</string>
  <key>LSUIElement</key><true/>
  <key>NSSpeechRecognitionUsageDescription</key><string>OmniSysAudio 用于端侧离线转写电脑播放音频，仅保留最近 5 分钟文字字幕，不留录音。</string>
</dict></plist>
""",
        encoding="utf-8",
    )
    cmd = [
        "clang", "-O2", "-fobjc-arc",
        "-framework", "Foundation",
        "-framework", "AppKit",
        "-framework", "AVFoundation",
        "-framework", "CoreMedia",
        "-framework", "ScreenCaptureKit",
        "-framework", "Speech",
        str(src_m), "-o", str(bin_path),
    ]
    subprocess.run(cmd, check=True, capture_output=True, text=True)
    # Reuse persistent local signing cert when available (preserves TCC across rebuilds!)
    ident = "-"
    try:
        chk = subprocess.run(
            ["security", "find-identity", "-v", "-p", "codesigning"],
            capture_output=True, text=True, timeout=4,
        )
        if "OmniPilot Local Dev" in (chk.stdout or ""):
            ident = "OmniPilot Local Dev"
    except Exception:
        pass
    subprocess.run(["codesign", "--force", "--sign", ident, str(DEFAULT_APP_BUNDLE)], capture_output=True, text=True)
    return bin_path


class SysAudioManager:
    def __init__(
        self,
        *,
        transcript_path: Optional[Path] = None,
        pid_path: Optional[Path] = None,
        log_path: Optional[Path] = None,
    ) -> None:
        self.transcript_path = Path(transcript_path) if transcript_path else DEFAULT_TRANSCRIPT_PATH
        self.pid_path = Path(pid_path) if pid_path else DEFAULT_PID_PATH
        self.log_path = Path(log_path) if log_path else DEFAULT_LOG_PATH
        self.src_m = Path(__file__).resolve().parent / "omni_sysaudio_tap.m"

    def status(self) -> Dict[str, Any]:
        pid = 0
        if self.pid_path.exists():
            try:
                pid = int(self.pid_path.read_text(encoding="utf-8").strip())
            except Exception:
                pid = 0
        running = _pid_alive(pid)
        recent = read_recent_sys_audio(minutes=5.0, max_lines=100, transcript_path=self.transcript_path)
        return {
            "ok": True,
            "supported": sys.platform == "darwin",
            "running": running,
            "pid": pid if running else 0,
            "recent_lines": len(recent),
            "latest_text": str(recent[-1].get("text") or "")[:80] if recent else "",
            "transcript_path": str(self.transcript_path),
        }

    def start(self, *, locale: str = "zh-CN", max_minutes: float = 5.0) -> Dict[str, Any]:
        if sys.platform != "darwin":
            return {"ok": False, "running": False, "error": "sys_audio_macos_only"}
        st = self.status()
        if st["running"]:
            return st
        if not self.src_m.exists():
            return {"ok": False, "running": False, "error": "sys_audio_source_missing"}
        try:
            bin_p = _ensure_sysaudio_binary(self.src_m)
        except Exception as exc:
            return {"ok": False, "running": False, "error": f"compile_failed:{str(exc)[:120]}"}
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("wb") as lf:
            subprocess.Popen(
                [
                    str(bin_p),
                    "--out-file", str(self.transcript_path),
                    "--pid-file", str(self.pid_path),
                    "--locale", str(locale),
                    "--max-minutes", str(max_minutes),
                ],
                stdout=subprocess.DEVNULL,
                stderr=lf,
                start_new_session=True,
            )
        deadline = time.time() + 3.0
        while time.time() < deadline:
            s2 = self.status()
            if s2["running"]:
                return s2
            time.sleep(0.15)
        err_tail = ""
        try:
            err_tail = self.log_path.read_text(encoding="utf-8", errors="ignore").strip()[-180:]
        except Exception:
            pass
        out = self.status()
        out["ok"] = False
        out["error"] = err_tail or "sys_audio_start_timeout"
        return out

    def stop(self) -> Dict[str, Any]:
        if self.pid_path.exists():
            try:
                pid = int(self.pid_path.read_text(encoding="utf-8").strip())
                if _pid_alive(pid):
                    os.kill(pid, signal.SIGTERM)
                    time.sleep(0.2)
            except Exception:
                pass
            try:
                self.pid_path.unlink()
            except OSError:
                pass
        return self.status()
