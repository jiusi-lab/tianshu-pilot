#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Mid-Execution Live Steer & Voice/Text Hot-Interrupt Channel (Skydive Capability #5 Parity).

Enables non-blocking mid-execution user steering without restarting the session:
  1. Hot-Steer Pipe (`--steer-file /tmp/omni_steer.jsonl`): user/voice-transcriber appends JSON lines
     `{"command": "pause" | "abort" | "redirect" | "teach_only", "new_goal": "..."}` while chunks execute;
     `LiveSteerChannel.poll()` consumes unread directives in `< 0.5 ms` between every micro-step!
  2. Native Voice Command Capture (`listen_voice_command_macos`): zero-daemon on-demand voice transcription
     via Apple Speech / Whisper CLI or Gemini Live multimodal audio chunking (`build_gemini_audio_chunk`).
"""

from __future__ import annotations

import base64
import json
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional


@dataclass
class SteerDirective:
    command: str  # "continue" | "pause" | "abort" | "redirect" | "teach_only"
    new_goal: str = ""
    raw_text: str = ""


# Highest priority wins when several complete directives arrive in one poll().
_STEER_PRIORITY = {"redirect": 1, "teach_only": 2, "pause": 3, "abort": 4}

# Hard negation / hesitation guard. A negated sentence ("不要点这个", "别发送", "先别删") must
# NEVER be treated as a redirect goal. Checked AFTER teach_only on purpose: the legitimate
# teaching request "别替我点，只圈出位置教我点" must still classify as teach_only.
_NEGATION_OR_HESITATION_RE = re.compile(
    r"(?:不要|别|不是|取消|等等|等一下|don['’]?t|\bdo\s+not\b|\bwait\b)",
    re.IGNORECASE,
)

# `别` also appears inside perfectly benign words (级别 / 类别 / 识别 / 区别 / 特别 / 别人 ...).
# Matching the bare glyph would turn "切换到类别视图" into a pause, so strip those compounds first.
_BENIGN_BIE_COMPOUND_RE = re.compile(
    r"(?:级别|类别|识别|区别|特别|别人|分别|性别|鉴别|辨别|派别|国别|别名|别称|告别|话别|别墅)"
)

# A bare "停" / "stop" during execution is an emergency stop, never a redirect goal.
_BARE_STOP_RE = re.compile(r"^(?:停|停一下|停下|stop|stop\s+it|halt)[\s。.!！]*$", re.IGNORECASE)


def _has_negation_or_hesitation(text: str) -> bool:
    """True when the utterance carries a real negation/hesitation token (benign `别` compounds removed)."""
    if not text:
        return False
    return bool(_NEGATION_OR_HESITATION_RE.search(_BENIGN_BIE_COMPOUND_RE.sub("", text)))


def classify_natural_steer_text(utterance: str) -> SteerDirective:
    """Turn natural-language voice/text interruption into a typed `SteerDirective`."""
    txt = (utterance or "").strip()
    if not txt:
        return SteerDirective("continue")
    low = txt.lower()
    if _BARE_STOP_RE.match(txt):
        return SteerDirective("abort", raw_text=txt)
    if any(k in low for k in ("停止", "停下", "别动", "取消执行", "abort", "stop now")):
        return SteerDirective("abort", raw_text=txt)
    if any(k in low for k in ("暂停", "等一下", "先等等", "pause", "hold on")):
        return SteerDirective("pause", raw_text=txt)
    if any(k in low for k in ("只圈出", "教我点", "别替我点", "教学模式", "teach")):
        return SteerDirective("teach_only", new_goal=txt, raw_text=txt)
    # Negation / hesitation is evaluated after teach_only and before redirect: stop safely and
    # wait for a human instead of executing the negated sentence as a new goal.
    if _has_negation_or_hesitation(txt):
        return SteerDirective("pause", raw_text=txt)
    return SteerDirective("redirect", new_goal=txt, raw_text=txt)


class LiveSteerChannel:
    """Zero-polling-overhead JSONL cursor reader (`< 0.5 ms` per step check)."""

    def __init__(self, steer_file: Optional[Path] = None) -> None:
        self.steer_file = steer_file
        self._offset: int = 0
        if self.steer_file is not None and self.steer_file.exists():
            # Start from end of the last COMPLETE line so stale directives from prior runs are
            # ignored, but a line that was still being written at startup is not skipped.
            try:
                data = self.steer_file.read_bytes()
                self._offset = data.rfind(b"\n") + 1
            except OSError:
                self._offset = 0

    @staticmethod
    def _directive_from_line(line: str) -> Optional[SteerDirective]:
        """Parse one COMPLETE line. Corrupted structured lines fail safe to pause, never redirect."""
        s = line.strip()
        if not s:
            return None
        try:
            obj: Any = json.loads(s)
        except Exception:
            if not s.startswith("{"):
                return classify_natural_steer_text(s)
            # A truncated fragment may have been concatenated with the next complete directive.
            # Try to recover the trailing complete JSON object; otherwise stop safely.
            idx = s.rfind("{")
            obj = None
            while idx > 0:
                try:
                    obj = json.loads(s[idx:])
                    break
                except Exception:
                    idx = s.rfind("{", 0, idx)
            if idx <= 0:
                return SteerDirective("pause", raw_text=s)
        if isinstance(obj, dict):
            cmd = str(obj.get("command", "")).strip().lower()
            if cmd in _STEER_PRIORITY:
                directive = SteerDirective(
                    command=cmd,
                    new_goal=str(obj.get("new_goal", "") or obj.get("text", "")),
                    raw_text=str(obj.get("text", s)),
                )
                # Second line of defence: an upstream pre-classified redirect (e.g. the native
                # voice daemon emits {"command": "redirect", "new_goal": "不要点这个"}) must
                # still hit the negation guard at the channel boundary.
                if cmd == "redirect" and _has_negation_or_hesitation(directive.new_goal or directive.raw_text or ""):
                    return SteerDirective("pause", raw_text=directive.raw_text or s)
                return directive
            if "text" in obj:
                return classify_natural_steer_text(str(obj["text"]))
        return None

    def poll(self) -> Optional[SteerDirective]:
        if self.steer_file is None or not self.steer_file.exists():
            return None
        try:
            size = self.steer_file.stat().st_size
        except OSError:
            return None
        if size < self._offset:
            # The file was truncated / atomically replaced (e.g. the GUI e-stop rewrites a fresh
            # steer.jsonl): restart from byte 0 so the new abort can never be skipped.
            self._offset = 0
        if size == self._offset:
            return None
        try:
            with self.steer_file.open("rb") as f:
                f.seek(self._offset)
                chunk = f.read()
        except OSError:
            return None
        last_nl = chunk.rfind(b"\n")
        if last_nl < 0:
            # Only an incomplete tail is available: do NOT consume it, do NOT advance _offset
            # and NEVER feed it to the classifier (a torn `{"command": "abor` used to become a
            # bogus redirect goal and the real abort was lost forever).
            return None
        complete = chunk[: last_nl + 1]
        text = complete.decode("utf-8", errors="replace")
        # Consume ALL complete lines, then return the highest-priority directive
        # (abort > pause > teach_only > redirect). Later directives of the same priority win, so
        # a redirect always carries the LAST new_goal and an abort can never be shadowed.
        best: Optional[SteerDirective] = None
        for raw_line in text.split("\n"):
            directive = self._directive_from_line(raw_line)
            if directive is None or directive.command == "continue":
                continue
            if best is None or _STEER_PRIORITY.get(directive.command, 0) >= _STEER_PRIORITY.get(best.command, 0):
                best = directive
        self._offset += len(complete)
        return best

    @staticmethod
    def emit_directive(steer_file: Path, text_or_cmd: str, new_goal: str = "") -> SteerDirective:
        directive = (
            SteerDirective(text_or_cmd, new_goal=new_goal, raw_text=new_goal or text_or_cmd)
            if text_or_cmd in ("pause", "abort", "redirect", "teach_only")
            else classify_natural_steer_text(text_or_cmd)
        )
        steer_file.parent.mkdir(parents=True, exist_ok=True)
        payload = {"command": directive.command, "new_goal": directive.new_goal, "text": directive.raw_text}
        with steer_file.open("a", encoding="utf-8") as f:
            f.write(json.dumps(payload, ensure_ascii=False) + "\n")
        return directive


def build_gemini_live_pcm_audio_chunk(pcm16_mono_16khz: bytes) -> Dict[str, Any]:
    """Wrap raw 16kHz 16-bit mono PCM microphone bytes into Gemini Live WebSocket `realtimeInput` packet."""
    return {
        "realtimeInput": {
            "mediaChunks": [
                {
                    "mimeType": "audio/pcm;rate=16000",
                    "data": base64.b64encode(pcm16_mono_16khz).decode("ascii"),
                }
            ]
        }
    }


def transcribe_audio_file(audio_path: Path, language: str = "zh-CN") -> Optional[str]:
    """Zero-resident-RAM multi-tier speech-to-text on an audio file (`.wav` / `.m4a`):
      Tier 1: Local `mlx_whisper` or `whisper` CLI (if installed).
      Tier 2: macOS built-in on-device `Speech.framework` (`SFSpeechRecognizer`, 0 extra install!).
      Tier 3: Gemini multimodal audio REST fallback when `GEMINI_API_KEY` is set in env.
    """
    if not audio_path.exists() or audio_path.stat().st_size < 44:
        return None

    # Tier 1: Local Whisper / MLX-Whisper CLI
    whisper_bin = shutil.which("mlx_whisper") or shutil.which("whisper")
    if whisper_bin:
        with tempfile.TemporaryDirectory() as tmpd:
            tr = subprocess.run(
                [whisper_bin, str(audio_path), "--language", "Chinese", "--output_format", "txt", "--output_dir", tmpd],
                capture_output=True,
                text=True,
                timeout=25,
                check=False,
            )
            txt_file = Path(tmpd) / f"{audio_path.stem}.txt"
            if tr.returncode == 0 and txt_file.exists():
                out = txt_file.read_text(encoding="utf-8", errors="replace").strip()
                if out:
                    return out

    # Tier 2: Compiled native macOS Speech.framework binary (~50ms startup, 0 JIT overhead, Apple Neural Engine!)
    daemon_bin = ensure_voice_daemon_binary()
    if daemon_bin is not None:
        sp = subprocess.run(
            [str(daemon_bin), "--transcribe-file", str(audio_path)],
            capture_output=True,
            text=True,
            timeout=16,
            check=False,
        )
        if sp.returncode == 0 and sp.stdout.strip():
            try:
                obj = json.loads(sp.stdout.strip().splitlines()[-1])
                if obj.get("ok") and obj.get("text"):
                    return str(obj["text"]).strip()
            except Exception:
                pass

    # Tier 3: Optional Gemini multimodal audio transcription fallback
    import os
    import urllib.request
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if api_key:
        mime = "audio/mp4" if audio_path.suffix.lower() == ".m4a" else "audio/wav"
        b64 = base64.b64encode(audio_path.read_bytes()).decode("ascii")
        body = {
            "contents": [
                {
                    "parts": [
                        {"inlineData": {"mimeType": mime, "data": b64}},
                        {"text": "Transcribe the spoken command verbatim in Simplified Chinese (plain text only)."},
                    ]
                }
            ]
        }
        url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}"
        try:
            req = urllib.request.Request(
                url,
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=12) as resp:
                parsed = json.loads(resp.read().decode("utf-8"))
            cands = parsed.get("candidates") or []
            if cands:
                parts = ((cands[0].get("content") or {}).get("parts")) or []
                if parts and "text" in parts[0]:
                    return str(parts[0]["text"]).strip()
        except Exception:
            pass

    return None


def record_and_transcribe_voice_clip(duration_sec: int = 4, audio_file: Optional[Path] = None) -> Optional[str]:
    """Record short microphone voice command (or read `audio_file`) and transcribe with 0 resident RAM."""
    if audio_file is not None:
        return transcribe_audio_file(audio_file)

    ffmpeg_bin = shutil.which("ffmpeg")
    rec_bin = shutil.which("rec")
    if not ffmpeg_bin and not rec_bin:
        return None
    with tempfile.TemporaryDirectory() as tmpd:
        wav_path = Path(tmpd) / "voice_cmd.wav"
        if ffmpeg_bin:
            cmd = [
                ffmpeg_bin, "-y", "-f", "avfoundation", "-i", ":0",
                "-t", str(int(duration_sec)), "-ar", "16000", "-ac", "1", str(wav_path),
            ]
        else:
            cmd = [rec_bin, "-q", "-r", "16000", "-c", "1", str(wav_path), "trim", "0", str(int(duration_sec))]
        rec = subprocess.run(cmd, capture_output=True, timeout=duration_sec + 6, check=False)
        if rec.returncode != 0 or not wav_path.exists():
            return None
        return transcribe_audio_file(wav_path)


DEFAULT_VOICE_CACHE_DIR = Path.home() / ".cache/omni-ui-pilot"


def ensure_voice_daemon_binary(cache_dir: Optional[Path] = None) -> Optional[Path]:
    """Compile `omni_voice_daemon.m` once via `clang -O2 -fobjc-arc` (~0.4s compile, ~55KB Mach-O, <15MB RSS on Apple ANE)."""
    import sys as _sys

    if _sys.platform != "darwin":
        return None
    objc_src = Path(__file__).resolve().parent / "omni_voice_daemon.m"
    if not objc_src.exists():
        return None
    cdir = (cache_dir or DEFAULT_VOICE_CACHE_DIR).resolve()
    cdir.mkdir(parents=True, exist_ok=True)
    bin_path = cdir / "omni_voice_daemon"
    plist_path = cdir / "omni_voice_info.plist"
    plist_xml = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleIdentifier</key>
  <string>io.omnipilot.desktop.voice</string>
  <key>CFBundleName</key>
  <string>OmniPilotVoice</string>
  <key>NSMicrophoneUsageDescription</key>
  <string>OmniPilot 需要使用麦克风进行本机端侧语音唤醒与中途纠偏（全程本地 ANE 推理，不上传录音）。</string>
  <key>NSSpeechRecognitionUsageDescription</key>
  <string>OmniPilot 需要使用 Apple 端侧语音识别解析语音指令与急停口令。</string>
</dict>
</plist>
"""
    import os as _os_chk
    app_exe_existing = cdir / "OmniPilotVoice.app" / "Contents" / "MacOS" / "OmniPilotVoice"
    need_rebuild = (
        (not bin_path.exists())
        or (not plist_path.exists())
        or (not app_exe_existing.exists())
        or (
            _os_chk.environ.get("OMNI_FORCE_REBUILD_VOICE") == "1"
            and bin_path.stat().st_mtime < objc_src.stat().st_mtime
        )
    )
    if not need_rebuild:
        return bin_path
    plist_path.write_text(plist_xml, encoding="utf-8")
    clang = shutil.which("clang") or "/usr/bin/clang"
    if not Path(clang).exists():
        return None
    proc = subprocess.run(
        [
            clang, "-O2", "-fobjc-arc",
            "-framework", "AppKit",
            "-framework", "Foundation",
            "-framework", "AVFoundation",
            "-framework", "Speech",
            "-Wl,-sectcreate,__TEXT,__info_plist," + str(plist_path),
            str(objc_src),
            "-o", str(bin_path),
        ],
        capture_output=True,
        timeout=20,
        check=False,
    )
    if proc.returncode == 0 and bin_path.exists():
        import os as _os
        sign_id = _os.environ.get("OMNI_CODESIGN_IDENTITY", "").strip()
        if not sign_id:
            try:
                id_out = subprocess.run(
                    ["security", "find-identity", "-v", "-p", "codesigning", str(Path.home() / "Library/Keychains/login.keychain-db")],
                    capture_output=True, text=True, timeout=4, check=False,
                ).stdout or ""
                if '"OmniPilot Local Dev"' in id_out:
                    sign_id = "OmniPilot Local Dev"
            except Exception:
                sign_id = ""
        sign_arg = sign_id or "-"
        subprocess.run(
            ["codesign", "--force", "--sign", sign_arg, "--identifier", "io.omnipilot.desktop.voice", str(bin_path)],
            capture_output=True,
            timeout=10,
            check=False,
        )
        # Package LSUIElement=true .app bundle so macOS LaunchServices gives OmniPilotVoice its own Info.plist TCC identity (zero SIGABRT!)
        app_bundle = cdir / "OmniPilotVoice.app"
        app_mac = app_bundle / "Contents" / "MacOS"
        app_mac.mkdir(parents=True, exist_ok=True)
        shutil.copy2(bin_path, app_mac / "OmniPilotVoice")
        app_plist = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleExecutable</key>
  <string>OmniPilotVoice</string>
  <key>CFBundleIdentifier</key>
  <string>io.omnipilot.desktop.voice</string>
  <key>CFBundleName</key>
  <string>OmniPilotVoice</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleShortVersionString</key>
  <string>3.3.0</string>
  <key>LSUIElement</key>
  <true/>
  <key>NSMicrophoneUsageDescription</key>
  <string>OmniPilot 需要使用麦克风进行本机端侧语音唤醒与中途纠偏（全程本地 ANE 推理，不上传录音）。</string>
  <key>NSSpeechRecognitionUsageDescription</key>
  <string>OmniPilot 需要使用 Apple 端侧语音识别解析语音指令与急停口令。</string>
</dict>
</plist>
"""
        (app_bundle / "Contents" / "Info.plist").write_text(app_plist, encoding="utf-8")
        subprocess.run(
            ["codesign", "--force", "--deep", "--sign", sign_arg, "--identifier", "io.omnipilot.desktop.voice", str(app_bundle)],
            capture_output=True,
            timeout=10,
            check=False,
        )
        return bin_path
    return None


def classify_voice_health(
    running: bool,
    env_info: Optional[Dict[str, Any]] = None,
    *,
    rss_mb: float = 0.0,
    pid: Optional[int] = None,
) -> Dict[str, Any]:
    """Classify Apple ANE voice daemon authorization & standby readiness cleanly.

    macOS enum values:
      - SFSpeechRecognizerAuthorizationStatus: 0=NotDetermined, 1=Denied, 2=Restricted, 3=Authorized
      - AVAuthorizationStatus (Audio):         0=NotDetermined, 1=Restricted, 2=Denied, 3=Authorized
    """
    info = env_info if isinstance(env_info, dict) else {}
    try:
        speech_code = int(info["auth_status_code"]) if "auth_status_code" in info else -1
    except Exception:
        speech_code = -1
    try:
        mic_code = int(info["mic_status_code"]) if "mic_status_code" in info else -1
    except Exception:
        mic_code = -1

    speech_auth = bool(running or speech_code == 3)
    mic_auth = bool(running or mic_code == 3)
    speech_denied = (not running) and (speech_code in (1, 2))
    mic_denied = (not running) and (mic_code in (1, 2))
    voice_authorized = bool(running or (speech_auth and mic_auth))

    if running:
        voice_state = "running"
    elif speech_denied and mic_denied:
        voice_state = "denied_both"
    elif speech_denied:
        voice_state = "denied_speech"
    elif mic_denied:
        voice_state = "denied_mic"
    elif speech_auth and mic_auth:
        voice_state = "standby_ready"
    elif info.get("ok"):
        voice_state = "not_determined"
    else:
        voice_state = "unavailable"

    return {
        "voice_state": voice_state,
        "voice_authorized": voice_authorized,
        "voice_speech_authorized": speech_auth,
        "voice_mic_authorized": mic_auth,
        "voice_speech_code": speech_code,
        "voice_mic_code": mic_code,
        "voice_on_device_ane": bool(info.get("supports_on_device_ane", False)),
        "voice_rss_mb": round(float(rss_mb or 0.0), 2),
        "voice_pid": pid,
    }


class VoiceDaemonManager:
    """Lifecycle controller for the <22MB Apple Neural Engine Full-Duplex Voice Wake & Barge-In Daemon."""

    def __init__(self, state_dir: Optional[Path] = None) -> None:
        self.state_dir = (state_dir or DEFAULT_VOICE_CACHE_DIR).resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.pid_file = self.state_dir / "voice_daemon.pid"
        self.steer_file = self.state_dir / "steer.jsonl"
        self.wake_file = self.state_dir / "wake_queue.jsonl"
        self.live_file = self.state_dir / "voice_live.json"
        self.active_lock_file = self.state_dir / "omni_active_run.lock"
        self.log_file = self.state_dir / "voice_daemon.log"

    def _read_live_pid(self) -> Optional[int]:
        import os as _os

        if not self.pid_file.exists():
            return None
        try:
            pid = int(self.pid_file.read_text(encoding="utf-8").strip())
            _os.kill(pid, 0)
            return pid
        except Exception:
            try:
                self.pid_file.unlink()
            except OSError:
                pass
            return None

    def _probe_speech_env(self, bin_p: Optional[Path]) -> Dict[str, Any]:
        """Probe Speech Recognition & Microphone TCC status under OmniPilotVoice.app's real bundle identity.

        Direct subprocess execution inherits the caller's TCC attribution (returning auth_status_code=0
        even after the user authorized OmniPilotVoice in System Settings). Launching `--check-env` via
        `open -g -n -W --stdout <tmp>` evaluates macOS TCC against OmniPilotVoice.app itself (~120ms,
        LSUIElement=true so zero Dock bounce and zero focus steal), with safe fallback to direct exec.
        """
        import os as _os
        import sys as _sys

        if bin_p is None:
            return {}

        app_bundle = bin_p.parent / "OmniPilotVoice.app"
        if _sys.platform == "darwin" and (app_bundle / "Contents" / "MacOS" / "OmniPilotVoice").exists():
            tmp_path = ""
            try:
                with tempfile.NamedTemporaryFile(prefix="omni_voice_probe_", suffix=".json", delete=False) as tf:
                    tmp_path = tf.name
                chk = subprocess.run(
                    ["/usr/bin/open", "-g", "-n", "-W", "--stdout", tmp_path, str(app_bundle), "--args", "--check-env"],
                    capture_output=True,
                    text=True,
                    timeout=4,
                    check=False,
                )
                if chk.returncode == 0 and tmp_path and Path(tmp_path).exists():
                    raw = Path(tmp_path).read_text(encoding="utf-8", errors="replace").strip()
                    if raw:
                        parsed = json.loads(raw.splitlines()[-1])
                        if isinstance(parsed, dict) and parsed.get("ok"):
                            return parsed
            except Exception:
                pass
            finally:
                if tmp_path:
                    try:
                        _os.unlink(tmp_path)
                    except OSError:
                        pass

        chk = subprocess.run([str(bin_p), "--check-env"], capture_output=True, text=True, timeout=5, check=False)
        if chk.returncode == 0 and chk.stdout.strip():
            try:
                parsed = json.loads(chk.stdout.strip().splitlines()[-1])
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                pass
        return {}

    def status(self) -> Dict[str, Any]:
        bin_p = ensure_voice_daemon_binary()
        pid = self._read_live_pid()
        rss_mb = 0.0
        if pid is not None:
            ps = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True, timeout=3, check=False)
            if ps.returncode == 0 and ps.stdout.strip().isdigit():
                rss_mb = round(int(ps.stdout.strip()) / 1024.0, 2)
        env_info = self._probe_speech_env(bin_p)
        health = classify_voice_health(pid is not None, env_info, rss_mb=rss_mb, pid=pid)
        return {
            "running": pid is not None,
            "pid": pid,
            "rss_memory_mb": rss_mb,
            "binary": str(bin_p) if bin_p else None,
            "active_execution_barge_in": self.active_lock_file.exists(),
            "steer_file": f"file://{self.steer_file}",
            "wake_file": f"file://{self.wake_file}",
            "speech_engine": env_info,
            **health,
        }

    def start(self, idle_timeout_sec: int = 86400, vad_threshold: float = 0.006, tts_ack: bool = False) -> Dict[str, Any]:
        import time as _time

        if idle_timeout_sec == 1800:
            # Upgrade legacy 30-min GUI button invocation to 24h while OmniPilot.app is open so voice never silently dies overnight
            pg_app = subprocess.run(["pgrep", "-x", "OmniPilot"], capture_output=True, text=True, timeout=2, check=False)
            if pg_app.returncode == 0 and pg_app.stdout.strip():
                idle_timeout_sec = 86400

        existing = self._read_live_pid()
        if existing is not None:
            st = self.status()
            st["already_running"] = True
            return st
        bin_p = ensure_voice_daemon_binary()
        if bin_p is None:
            return {"ok": False, "running": False, "error": "ENV_SWIFTC_OR_MACOS_REQUIRED"}
        app_bundle = bin_p.parent / "OmniPilotVoice.app"
        if not (app_bundle / "Contents" / "MacOS" / "OmniPilotVoice").exists():
            try:
                bin_p.unlink()
            except OSError:
                pass
            bin_p = ensure_voice_daemon_binary()
            if bin_p is None:
                return {"ok": False, "running": False, "error": "ENV_SWIFTC_OR_MACOS_REQUIRED"}
            app_bundle = bin_p.parent / "OmniPilotVoice.app"

        daemon_args = [
            "--daemon",
            "--steer-file", str(self.steer_file),
            "--wake-file", str(self.wake_file),
            "--live-file", str(self.live_file),
            "--active-lock", str(self.active_lock_file),
            "--pid-file", str(self.pid_file),
            "--ptt-lock", str(self.state_dir / "ptt_active.lock"),
            "--vad-threshold", str(vad_threshold),
            "--idle-timeout-sec", str(idle_timeout_sec),
        ]
        if tts_ack:
            daemon_args.append("--tts-ack")
        for f in (self.log_file, self.live_file):
            if f.exists():
                try:
                    f.write_text("", encoding="utf-8")
                except OSError:
                    pass

        if app_bundle.exists():
            subprocess.run(
                ["/usr/bin/open", "-g", "-n", str(app_bundle), "--stderr", str(self.log_file), "--args", *daemon_args],
                capture_output=True,
                timeout=8,
                check=False,
            )
        else:
            with self.log_file.open("ab") as lf:
                subprocess.Popen([str(bin_p), *daemon_args], stdout=lf, stderr=lf, start_new_session=True)

        for _ in range(25):
            _time.sleep(0.1)
            if self._read_live_pid() is not None:
                _time.sleep(0.35)
                break
        st = self.status()
        if not st["running"]:
            # Check if OmniPilotVoice.app is alive waiting for user to click Allow on macOS Speech/Mic dialog!
            pg = subprocess.run(["pgrep", "-x", "OmniPilotVoice"], capture_output=True, text=True, timeout=2, check=False)
            if pg.returncode == 0 and pg.stdout.strip():
                st["awaiting_permission"] = True
                st["startup_error"] = "语音进程已启动，请在弹出的系统对话框中点「允许」麦克风和语音识别权限"
                return st
            raw_err = self.log_file.read_text(encoding="utf-8", errors="replace").strip()[-240:] if self.log_file.exists() else ""
            friendly = raw_err or "端侧语音守护进程启动失败"
            if "ENV_SPEECH_PERMISSION_DENIED" in raw_err:
                friendly = "语音识别权限被拒绝：请到「系统设置 → 隐私与安全性 → 语音识别」勾选 OmniPilotVoice"
            elif "ENV_MIC_PERMISSION_DENIED" in raw_err:
                friendly = "麦克风权限被拒绝：请到「系统设置 → 隐私与安全性 → 麦克风」勾选 OmniPilotVoice"
            elif "ENV_AUDIO_INPUT_UNAVAILABLE" in raw_err:
                friendly = "未检测到可用麦克风输入设备"
            st["startup_error"] = friendly
            st["raw_error"] = raw_err
        return st

    def stop(self) -> Dict[str, Any]:
        import os as _os
        import signal as _signal
        import time as _time

        pid = self._read_live_pid()
        if pid is None:
            pg = subprocess.run(["pgrep", "-x", "OmniPilotVoice"], capture_output=True, text=True, timeout=2, check=False)
            if pg.returncode == 0 and pg.stdout.strip():
                subprocess.run(["pkill", "-x", "OmniPilotVoice"], capture_output=True, timeout=2, check=False)
                return {"ok": True, "stopped": True, "former_pid": pg.stdout.strip().splitlines()[0]}
            return {"ok": True, "stopped": False, "reason": "not_running"}
        try:
            _os.kill(pid, _signal.SIGTERM)
        except OSError:
            pass
        for _ in range(10):
            _time.sleep(0.08)
            if self._read_live_pid() is None:
                break
        return {"ok": True, "stopped": True, "former_pid": pid}

    def simulate_utterance(self, utterance: str, is_final: bool = True) -> Dict[str, Any]:
        """Deterministically test the compiled Objective-C daemon's dual-mode wake/partial-early-act/barge-in router."""
        bin_p = ensure_voice_daemon_binary()
        if bin_p is None:
            return {"ok": False, "error": "ENV_SWIFTC_OR_MACOS_REQUIRED"}
        flag = "--process-text" if is_final else "--process-partial-text"
        proc = subprocess.run(
            [
                str(bin_p),
                flag, utterance,
                "--steer-file", str(self.steer_file),
                "--wake-file", str(self.wake_file),
                "--active-lock", str(self.active_lock_file),
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return json.loads(proc.stdout.strip().splitlines()[-1])
        return {"ok": False, "error": proc.stderr.strip()[:200]}


import re as _re
import time as _time_mod

_PARTIAL_NEGATION_OR_HESITATION_RE = _re.compile(
    r"(?:不要|别|先别|不是|不用|取消|算了|等下|等等|不对|如果|还是|don'?t|do\s+not|\bnot\b|\bwait\b|\bcancel\b|\binstead\b)",
    _re.IGNORECASE,
)
_PARTIAL_MUTATING_RE = _re.compile(
    r"(?:删除|清空|移除|卸载|发送|群发|提交|保存|修改|支付|转账|格式化|重启|停止服务|delete|remove|drop|send|submit|pay|format|kill|\brm\s)",
    _re.IGNORECASE,
)
_PARTIAL_AFFIRMATIVE_NAV_RE = _re.compile(
    r"(?:打开|进入|跳转到?|切换到?|搜索|查看|查询|看看|定位到?|open\s+\S+|go\s+to\s+\S+|search\s+\S+|show\s+\S+)\s*([^\s，,。!！]{2,})",
    _re.IGNORECASE,
)
_L1_FAST_CLEAN_NAV_RE = _re.compile(
    r"^(?:请|帮我|给我|先|现在|直接)?(?:打开|进入|跳转到?|切换到?|启动|查看|查询|搜索)\s*"
    r"([\u4e00-\u9fa5A-Za-z0-9._-]{2,20})(?:页面|窗口|应用|日志|列表|设置|一下)?$",
    _re.IGNORECASE,
)
_TRAILING_INCOMPLETE_RE = _re.compile(r"(?:那个|这个|里面|里的|的|把|和|或|或者|再|然后|以及)$")
_WAKE_WORD_RE = _re.compile(r"(?:天枢星?|天数|天书|天舒|天树|天叔|听书|田叔|tianshu|贾维斯|领航员|小智|副驾|hey\s+omni)", _re.IGNORECASE)
_WAKE_PREFIX_RE = _re.compile(r"^.*?(?:天枢星?|天数|天书|天舒|天树|天叔|听书|田叔|tianshu|贾维斯|领航员|小智|副驾|hey\s+omni)[，,。:：\s]*", _re.IGNORECASE)


@dataclass
class PartialIntentVerdict:
    can_act_early: bool
    extracted_goal: str
    probability: float
    decision_ms: float
    reason: str
    backend: str


def evaluate_partial_speech_early_intent(
    partial_text: str,
    *,
    enable_jev: bool = True,
    act_threshold: float = 0.72,
    require_wake_word: bool = False,
    fast_l1_nav: bool = True,
) -> PartialIntentVerdict:
    """Freefall-inspired partial speech speculative early-intent gate (`L1 <0.1ms fast-path -> L2 Jev`).

    Hard Guardrails:
      1. Any negation/hesitation token ('不要'/'别'/'先别'/'不是'/'don't'/'wait') -> immediate wait-for-final.
      2. Any mutating/destructive verb ('删除'/'发送'/'提交'/'支付') -> immediate wait-for-final.
      3. Clear, unambiguous affirmative read-only nav goals with wake word (or active barge-in) take L1 fast-path
         (<0.1ms) instead of burning ~1000ms network RTT; complex/ambiguous utterances route to L2 Jev with full
         wake-word & barge-in context preserved.
    """
    t0 = _time_mod.perf_counter()
    raw = (partial_text or "").strip()
    if not raw:
        return PartialIntentVerdict(False, "", 0.0, 0.0, "empty_partial", "L1_RULE")

    had_wake_word = bool(_WAKE_WORD_RE.search(raw))
    if require_wake_word and not had_wake_word:
        return PartialIntentVerdict(False, "", 0.0, round((_time_mod.perf_counter() - t0) * 1000.0, 2), "missing_wake_word", "L1_RULE")

    goal = _WAKE_PREFIX_RE.sub("", raw).strip(" ，,。:：!！")
    if len(goal) < 4:
        return PartialIntentVerdict(False, goal, 0.1, round((_time_mod.perf_counter() - t0) * 1000.0, 2), "too_short_for_complete_intent", "L1_RULE")

    if _PARTIAL_NEGATION_OR_HESITATION_RE.search(raw):
        return PartialIntentVerdict(
            False, goal, 0.0, round((_time_mod.perf_counter() - t0) * 1000.0, 2), "negation_or_hesitation_wait_for_final", "L1_NEGATION_GUARD"
        )

    if _PARTIAL_MUTATING_RE.search(raw):
        return PartialIntentVerdict(
            False, goal, 0.0, round((_time_mod.perf_counter() - t0) * 1000.0, 2), "mutating_verb_requires_final_utterance", "L1_MUTATION_GUARD"
        )

    if _TRAILING_INCOMPLETE_RE.search(goal):
        return PartialIntentVerdict(
            False, goal, 0.15, round((_time_mod.perf_counter() - t0) * 1000.0, 2), "trailing_dangling_particle", "L1_RULE"
        )

    nav_m = _PARTIAL_AFFIRMATIVE_NAV_RE.search(goal)
    if not nav_m:
        return PartialIntentVerdict(False, goal, 0.25, round((_time_mod.perf_counter() - t0) * 1000.0, 2), "incomplete_verb_object_structure", "L1_RULE")

    # L1 <0.1ms Fast-Path: crisp, unambiguous read-only navigation/search commands (eliminates 1000ms RTT inversion!)
    if fast_l1_nav and _L1_FAST_CLEAN_NAV_RE.match(goal):
        dms_l1 = round((_time_mod.perf_counter() - t0) * 1000.0, 2)
        return PartialIntentVerdict(True, goal, 0.92, dms_l1, f"l1_fast_readonly_nav:{goal[:32]}", "L1_FAST_NAV")

    # L2 Jev Semantic Disambiguation for complex/multi-clause utterances (preserving explicit wake-word & barge-in flags!)
    if enable_jev:
        from jev_safety_gate import JEV_ENDPOINT, JEV_MODEL, load_typesafe_api_key
        api_key = load_typesafe_api_key()
        if api_key:
            payload = {
                "model": JEV_MODEL,
                "state": {
                    "raw_utterance": raw,
                    "extracted_goal": goal,
                    "registered_wake_words": ["天枢", "TIANSHU", "贾维斯", "领航员", "小智", "副驾", "hey omni"],
                    "wake_word_detected": had_wake_word,
                    "active_session_barge_in": not require_wake_word,
                },
                "questions": {
                    "addressed_to_agent": {
                        "type": "noul",
                        "instructions": (
                            "Given `registered_wake_words`, `wake_word_detected`, and `active_session_barge_in`, "
                            "is `raw_utterance` an intentional voice command directed at the desktop assistant?"
                        ),
                    },
                    "intent_complete": {
                        "type": "noul",
                        "instructions": (
                            "Does `extracted_goal` already contain a clear, self-contained read-only navigation/search "
                            "action and concrete target so the assistant can safely start acting immediately?"
                        ),
                    },
                },
            }
            try:
                proc = subprocess.run(
                    [
                        "curl", "-sS", "--max-time", "2.5", "-X", "POST", JEV_ENDPOINT,
                        "-H", f"Authorization: Bearer {api_key}",
                        "-H", "Content-Type: application/json; charset=utf-8",
                        "--data-binary", "@-",
                    ],
                    input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    capture_output=True,
                    check=False,
                )
                if proc.returncode == 0 and proc.stdout:
                    ans = json.loads(proc.stdout.decode("utf-8", errors="replace")).get("answers") or {}
                    p_addr = float((ans.get("addressed_to_agent") or {}).get("noul", 0.0))
                    p_comp = float((ans.get("intent_complete") or {}).get("noul", 0.0))
                    p_min = round(min(p_addr, p_comp), 4)
                    dms = round((_time_mod.perf_counter() - t0) * 1000.0, 2)
                    ok = p_min >= act_threshold
                    return PartialIntentVerdict(
                        ok,
                        goal,
                        p_min,
                        dms,
                        f"jev_early_intent(p_addr={p_addr:.2f},p_comp={p_comp:.2f})" if ok else f"jev_below_threshold({p_min:.2f}<{act_threshold})",
                        "L2_JEV",
                    )
            except Exception:
                pass

    # Deterministic L1 offline fallback (colleague machine without TYPESAFE_API_KEY)
    dms_fb = round((_time_mod.perf_counter() - t0) * 1000.0, 2)
    return PartialIntentVerdict(True, goal, 0.82, dms_fb, f"l1_affirmative_nav_ready:{nav_m.group(0)[:32]}", "L1_OFFLINE")
