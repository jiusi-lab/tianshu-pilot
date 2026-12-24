#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""J.A.R.V.I.S. Low-Latency Streaming Neural Male TTS Engine (`jarvis_tts.py`).

Design goals for 8GB Apple Silicon Mac:
  - 0 MB resident VRAM: uses `edge-tts` (`zh-CN-YunjianNeural`, deep calm authoritative male voice)
    piped sentence-by-sentence to macOS `afplay`, with instant zero-dependency fallback to native
    macOS `say` when offline or unreachable.
  - Sentence-level streaming: splits on Chinese/English sentence boundaries so sentence 1 starts
    speaking while sentence 2 is still synthesizing.
  - Instant <10ms barge-in (`stop()`): terminates active audio playback immediately on user click,
    new wake utterance, or stop command.
  - Echo guard lock (`~/.cache/omni-ui-pilot/jarvis_speaking.lock`): prevents `OmniPilotVoice` from
    self-triggering while Jarvis is talking.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path
from typing import Callable, List, Optional, Tuple

DEFAULT_VOICE = os.environ.get("OMNI_JARVIS_VOICE", "zh-CN-YunxiNeural").strip() or "zh-CN-YunxiNeural"
DEFAULT_RATE = os.environ.get("OMNI_JARVIS_TTS_RATE", "+1%").strip() or "+1%"
DEFAULT_PITCH = os.environ.get("OMNI_JARVIS_TTS_PITCH", "+0Hz").strip() or "+0Hz"
SPEAKING_LOCK_PATH = Path.home() / ".cache" / "omni-ui-pilot" / "jarvis_speaking.lock"
TTS_CACHE_DIR = Path.home() / ".cache" / "omni-ui-pilot" / "jarvis_tts_cache"

PERSONA_VOICES = {
    "pragmatic": DEFAULT_VOICE,
    "butler": "en-US-BrianMultilingualNeural",
    "warm": "zh-CN-XiaoxiaoNeural",
}

OMNI_TALKER_VOICES = {
    "pragmatic": "Ethan",
    "butler": "Ethan",
    "warm": "Cherry",
}

INSTANT_CUES = {
    "wake": "我在，请讲。",
    "ack_act": "收到，马上处理。",
    "ack_screen": "我看一眼屏幕。",
    "ack_kb": "查一下知识库。",
    "ack_stop": "好的，已停止。",
}

BUTLER_INSTANT_CUES = {
    "wake": "先生，我在，请吩咐。",
    "ack_act": "好的先生，立即为您办理。",
    "ack_screen": "先生，我为您检视一下当前画面。",
    "ack_kb": "正在为您检索本地档案库，先生。",
    "ack_stop": "已为您中止操作，先生。",
}

try:
    import edge_tts  # type: ignore
    HAS_EDGE_TTS = True
except Exception:
    edge_tts = None  # type: ignore
    HAS_EDGE_TTS = False


def clean_text_for_speech(text: str, max_chars: int = 340) -> str:
    """Strip markdown formatting, file links, raw URLs, and code fences while preserving natural breath punctuation."""
    s = str(text or "").strip()
    if not s:
        return ""
    s = re.sub(r"```[\s\S]*?```", "，代码已展示在屏幕上，", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    s = re.sub(r"https?://\S+", " 目标地址 ", s)
    s = re.sub(r"file://\S+", "", s)
    s = re.sub(r"[*_`#>|~•·▸→✦]+", " ", s)
    s = re.sub(r"(?:^|\n)\s*[-–—]\s+", "，", s)
    s = re.sub(r"\n+", "。", s)
    s = re.sub(r"\[safety_gate_paused\]", "", s, flags=re.IGNORECASE)
    s = re.sub(r"[。，；]{2,}", "。", s)
    s = re.sub(r"\s+", " ", s).strip(" ；;，,")
    if len(s) > max_chars:
        cut = s[:max_chars]
        m = re.search(r"^(.+[。！？!?.])", cut)
        s = m.group(1) if m else (cut.rstrip("，,、 ") + "。")
    return s


def infer_sentence_prosody(sentence: str, idx: int = 0, total: int = 1, base_rate: str = DEFAULT_RATE, base_pitch: str = DEFAULT_PITCH) -> Tuple[str, str]:
    """Infer natural human emotional prosody contour (rate, pitch) per sentence role so speech breathes."""
    s = (sentence or "").strip()
    if not s:
        return base_rate, base_pitch
    # Curious / inviting follow-up question at the end -> gentle upward lilt, unhurried cadence
    if s.endswith(("？", "?")) or re.search(r"(?:吗|呢|吧|如何|怎么样|想不想|要不要)[。！？!?]*$", s):
        return "+0%", "+2Hz"
    # Reflective / empathetic / associative reasoning clause -> warm, slightly slower thoughtful cadence
    if any(k in s for k in ("其实", "不过", "看样子", "适合", "建议", "顺便", "挺冷", "挺热", "早点休息", "别太累", "温差")):
        return "-2%", "+0Hz"
    # Short opening clause -> responsive & crisp
    if idx == 0 and len(s) <= 22:
        return "+2%", base_pitch
    return base_rate, base_pitch


def wrap_pcm16_as_wav(pcm_bytes: bytes, sample_rate: int = 24000, channels: int = 1) -> bytes:
    """Wrap raw 16-bit signed little-endian PCM bytes (e.g. from qwen3.5-omni-flash) into a valid RIFF WAV."""
    if not pcm_bytes:
        return b""
    if pcm_bytes[:4] == b"RIFF":
        return pcm_bytes
    if len(pcm_bytes) % 2 == 1:
        pcm_bytes = pcm_bytes[:-1]
    buf_path_io = __import__("io").BytesIO()
    with wave.open(buf_path_io, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf_path_io.getvalue()


def split_speech_sentences(text: str) -> List[str]:
    """Split cleaned text into natural breath-sized clauses (short first clause for <1.1s TTFA!)."""
    cleaned = clean_text_for_speech(text)
    if not cleaned:
        return []
    parts = re.split(r"(?<=[。！？!?;；\n])", cleaned)
    out: List[str] = []
    buf = ""
    for p in parts:
        chunk = p.strip()
        if not chunk:
            continue
        # Keep first sentence crisp (<= 26 chars) so first audio starts playing in ~1.0s while s_1..s_n prefetch!
        limit = 26 if not out else 48
        if buf and (len(buf) + len(chunk) <= limit):
            buf = (buf + " " + chunk).strip()
        elif not buf and len(chunk) <= limit:
            buf = chunk
        else:
            if buf:
                out.append(buf)
                buf = ""
            if not out and len(chunk) > 32 and "，" in chunk:
                first_c, rest_c = chunk.split("，", 1)
                if len(first_c.strip()) >= 8:
                    out.append(first_c.strip() + "，")
                    buf = rest_c.strip()
                    continue
            buf = chunk
    if buf:
        out.append(buf)
    return out[:7]


def _pick_macos_say_voice() -> Optional[str]:
    if sys.platform != "darwin" or not shutil.which("say"):
        return None
    try:
        raw = subprocess.run(["say", "-v", "?"], capture_output=True, text=True, timeout=2.0, check=False).stdout or ""
    except Exception:
        return None
    preferred = (
        "Eddy (中文（中国大陆）)",
        "Reed (中文（中国大陆）)",
        "Tingting",
        "Ting-Ting",
        "Sinji",
    )
    for pref in preferred:
        if pref in raw:
            return pref
    for ln in raw.splitlines():
        if "zh_CN" in ln:
            return ln.split("  ")[0].strip()
    return None


class JarvisSpeaker:
    """Thread-safe interruptible streaming TTS speaker with anti-echo lockfile."""

    def __init__(
        self,
        voice: str = DEFAULT_VOICE,
        rate: str = DEFAULT_RATE,
        pitch: str = DEFAULT_PITCH,
        lock_path: Optional[Path] = None,
    ) -> None:
        self.voice = voice
        self.rate = rate
        self.pitch = pitch
        self.lock_path = lock_path or SPEAKING_LOCK_PATH
        self._lock = threading.Lock()
        self._gen = 0
        self._active_proc: Optional[subprocess.Popen] = None
        self._speaking = False
        self._say_voice: Optional[str] = None
        self._say_voice_checked = False

    @property
    def is_speaking(self) -> bool:
        with self._lock:
            return self._speaking

    def _set_echo_lock(self, active: bool, spoken_text: str = "") -> None:
        try:
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
            if active:
                import json as _json
                payload = _json.dumps(
                    {"ts_ms": int(time.time() * 1000), "text": str(spoken_text or "")[:200]},
                    ensure_ascii=False,
                )
                self.lock_path.write_text(payload, encoding="utf-8")
            elif self.lock_path.exists():
                self.lock_path.unlink()
        except Exception:
            pass

    def set_persona(self, persona: str) -> None:
        p = str(persona or "pragmatic").strip().lower()
        if p not in PERSONA_VOICES:
            p = "pragmatic"
        self.persona = p
        self.voice = PERSONA_VOICES[p]
        self.pitch = "+0Hz"

    def _active_cues(self) -> dict:
        return BUTLER_INSTANT_CUES if getattr(self, "persona", "pragmatic") == "butler" else INSTANT_CUES

    def _omni_voice_name(self) -> str:
        return OMNI_TALKER_VOICES.get(getattr(self, "persona", "pragmatic"), "Ethan")

    def _omni_cue_cache_path(self, cue_name: str) -> Path:
        return TTS_CACHE_DIR / f"omni_{self._omni_voice_name()}" / f"{cue_name}.wav"

    def _cue_cache_path(self, cue_name: str) -> Path:
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", self.voice or "default")
        return TTS_CACHE_DIR / slug / f"{cue_name}.mp3"

    def _resolve_omni_gateway(self) -> Tuple[str, str]:
        """Resolve OpenAI-compatible multimodal gateway (endpoint, api_key) for living voice synthesis."""
        if os.environ.get("OMNI_DISABLE_OMNI_TTS", "").strip() == "1":
            return "", ""
        # Skip network calls inside unittest harnesses unless explicitly enabled
        if "unittest" in sys.modules and os.environ.get("OMNI_ALLOW_OMNI_TTS_IN_TESTS", "") != "1":
            return "", ""
        try:
            import json as _json
            from stream_copilot import normalize_openai_endpoints, resolve_api_key_from_env_or_zshrc

            byom = Path.home() / ".config" / "omni-ui-pilot" / "byom_config.json"
            cfg = _json.loads(byom.read_text(encoding="utf-8")) if byom.exists() else {}
            ep = str(cfg.get("endpoint") or os.environ.get("OMNI_VLM_ENDPOINT") or "https://api.openai.com/v1").strip()
            key = str(
                cfg.get("api_key")
                or resolve_api_key_from_env_or_zshrc("OPENAI_API_KEY")
                or resolve_api_key_from_env_or_zshrc("OMNI_VLM_API_KEY")
                or ""
            ).strip()
            if not ep or not key or "example.invalid" in ep:
                return "", ""
            chat_ep, _ = normalize_openai_endpoints(ep)
            return chat_ep, key
        except Exception:
            return "", ""

    def _synth_omni_to_wav(self, phrase: str, out_wav: Path, *, timeout_sec: float = 8.0) -> bool:
        """Synthesize a short phrase with `qwen3.5-omni-flash` living human voice (`Ethan`/`Cherry`) to 24kHz WAV."""
        chat_ep, key = self._resolve_omni_gateway()
        if not chat_ep or not key:
            return False
        try:
            import base64 as _b64
            import json as _json
            import urllib.request as _ureq
            from stream_copilot import _urlopen_lan_safe

            body = _json.dumps({
                "model": "qwen3.5-omni-flash",
                "modalities": ["text", "audio"],
                "audio": {"voice": self._omni_voice_name(), "format": "wav"},
                "enable_thinking": False,
                "chat_template_kwargs": {"enable_thinking": False},
                "temperature": 0.35,
                "max_tokens": 90,
                "stream": True,
                "messages": [
                    {"role": "system", "content": "你是语音合成声带。请用自然温暖、带真人轻微呼吸感的口吻，一字不差地原样朗读用户输入的那句话，绝对不要增删改任何字词。"},
                    {"role": "user", "content": phrase},
                ],
            }, ensure_ascii=False).encode("utf-8")
            req = _ureq.Request(
                chat_ep,
                data=body,
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
                method="POST",
            )
            chunks: List[bytes] = []
            with _urlopen_lan_safe(req, timeout=timeout_sec) as resp:
                for raw_ln in resp:
                    ln = raw_ln.decode("utf-8", errors="ignore").strip()
                    if not ln.startswith("data:"):
                        continue
                    dat = ln[5:].strip()
                    if dat == "[DONE]":
                        break
                    try:
                        obj = _json.loads(dat)
                        ad = (((obj.get("choices") or [{}])[0].get("delta") or {}).get("audio") or {}).get("data")
                        if ad:
                            chunks.append(_b64.b64decode(ad))
                    except Exception:
                        continue
            pcm = b"".join(chunks)
            if len(pcm) < 2400:
                return False
            wav_bytes = wrap_pcm16_as_wav(pcm, sample_rate=24000)
            out_wav.parent.mkdir(parents=True, exist_ok=True)
            out_wav.write_bytes(wav_bytes)
            return out_wav.exists() and out_wav.stat().st_size > 1024
        except Exception:
            return False

    def prewarm_cues_async(self) -> None:
        """Warm local <20ms living human voice cues (`omni_Ethan/*.wav`) + Edge fallback once in background."""
        cues = dict(self._active_cues())

        def _warm() -> None:
            # Purge retired sports-announcer cache if present
            shutil.rmtree(TTS_CACHE_DIR / "zh-CN-YunjianNeural", ignore_errors=True)
            for key, phrase in cues.items():
                ow = self._omni_cue_cache_path(key)
                if not (ow.exists() and ow.stat().st_size > 1024):
                    tmp_w = ow.with_suffix(".wav.tmp")
                    if self._synth_omni_to_wav(phrase, tmp_w, timeout_sec=9.0):
                        tmp_w.replace(ow)
                    else:
                        tmp_w.unlink(missing_ok=True)
                if HAS_EDGE_TTS:
                    p = self._cue_cache_path(key)
                    if not (p.exists() and p.stat().st_size > 256):
                        try:
                            p.parent.mkdir(parents=True, exist_ok=True)
                            tmp = p.with_suffix(".mp3.tmp")
                            if self._synth_edge_to_file(phrase, tmp):
                                tmp.replace(p)
                        except Exception:
                            pass

        threading.Thread(target=_warm, name="jarvis-tts-prewarm", daemon=True).start()

    def speak_cue_async(
        self,
        cue_name: str,
        *,
        on_done: Optional[Callable[[bool], None]] = None,
    ) -> bool:
        """Play a pre-cached instant (<20ms) living human voice cue (`omni_Ethan` first, Edge fallback second)."""
        cues = self._active_cues()
        phrase = cues.get(cue_name) or INSTANT_CUES.get(cue_name) or ""
        if not phrase:
            return False
        omni_cached = self._omni_cue_cache_path(cue_name)
        edge_cached = self._cue_cache_path(cue_name)
        cached = omni_cached if (omni_cached.exists() and omni_cached.stat().st_size > 1024) else edge_cached
        if cached.exists() and cached.stat().st_size > 256:
            self.stop()
            with self._lock:
                self._gen += 1
                my_gen = self._gen
                self._speaking = True
            self._set_echo_lock(True, phrase)

            def _play_cached() -> None:
                interrupted = False
                try:
                    ok = self._play_audio_file(cached, my_gen)
                    if not ok:
                        with self._lock:
                            if my_gen == self._gen:
                                self._speak_via_macos_say(phrase, my_gen)
                finally:
                    with self._lock:
                        if my_gen == self._gen:
                            self._speaking = False
                            self._set_echo_lock(False)
                        else:
                            interrupted = True
                    if on_done:
                        try:
                            on_done(not interrupted)
                        except Exception:
                            pass

            threading.Thread(target=_play_cached, name="jarvis-tts-cue", daemon=True).start()
            return True
        # First-time miss: speak normally AND trigger background cache warm for next time
        self.prewarm_cues_async()
        return self.speak_async(phrase, on_done=on_done)

    def stop(self) -> None:
        """Instant <10ms barge-in interrupt."""
        with self._lock:
            self._gen += 1
            proc = self._active_proc
            self._active_proc = None
            self._speaking = False
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=0.2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        self._set_echo_lock(False)

    def _synth_edge_to_file(self, sentence: str, out_mp3: Path, *, rate: Optional[str] = None, pitch: Optional[str] = None) -> bool:
        if not HAS_EDGE_TTS or edge_tts is None:
            return False
        eff_rate = rate if rate is not None else self.rate
        eff_pitch = pitch if pitch is not None else self.pitch

        async def _run(v_name: str) -> None:
            comm = edge_tts.Communicate(sentence, voice=v_name, rate=eff_rate, pitch=eff_pitch)
            await comm.save(str(out_mp3))

        try:
            asyncio.run(asyncio.wait_for(_run(self.voice), timeout=6.5))
            if out_mp3.exists() and out_mp3.stat().st_size > 256:
                return True
        except Exception:
            pass
        # Fallback if MultilingualNeural had a transient blip
        if self.voice != "zh-CN-YunxiNeural":
            try:
                asyncio.run(asyncio.wait_for(_run("zh-CN-YunxiNeural"), timeout=5.5))
                return out_mp3.exists() and out_mp3.stat().st_size > 256
            except Exception:
                return False
        return False

    def _play_audio_file(self, mp3_path: Path, my_gen: int) -> bool:
        player = shutil.which("afplay") if sys.platform == "darwin" else (shutil.which("ffplay") or shutil.which("mpg123"))
        if not player:
            return False
        cmd = [player, str(mp3_path)] if player.endswith("afplay") else [player, "-nodisp", "-autoexit", "-loglevel", "quiet", str(mp3_path)]
        with self._lock:
            if my_gen != self._gen:
                return False
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self._active_proc = proc
        ptt_lock = self.lock_path.parent / "ptt_active.lock"
        try:
            while True:
                rc = proc.poll()
                if rc is not None:
                    return rc == 0
                with self._lock:
                    aborted = (my_gen != self._gen)
                if aborted or ptt_lock.exists():
                    try:
                        proc.terminate()
                        proc.wait(timeout=0.12)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                    if ptt_lock.exists():
                        self.stop()
                    return False
                time.sleep(0.025)
        finally:
            with self._lock:
                if self._active_proc is proc:
                    self._active_proc = None

    def _speak_via_macos_say(self, sentence: str, my_gen: int) -> bool:
        if sys.platform != "darwin" or not shutil.which("say"):
            return False
        if not self._say_voice_checked:
            self._say_voice = _pick_macos_say_voice()
            self._say_voice_checked = True
        cmd = ["say", "-r", "205"]
        if self._say_voice:
            cmd.extend(["-v", self._say_voice])
        cmd.append(sentence)
        with self._lock:
            if my_gen != self._gen:
                return False
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self._active_proc = proc
        try:
            return proc.wait() == 0
        finally:
            with self._lock:
                if self._active_proc is proc:
                    self._active_proc = None

    def play_pcm_bytes_async(
        self,
        pcm_or_wav_bytes: bytes,
        spoken_text: str = "",
        *,
        sample_rate: int = 24000,
        on_start: Optional[Callable[[], None]] = None,
        on_done: Optional[Callable[[bool], None]] = None,
    ) -> bool:
        """Play native end-to-end multimodal human audio (e.g. qwen3.5-omni-flash 24kHz PCM) with <10ms barge-in."""
        wav_data = wrap_pcm16_as_wav(pcm_or_wav_bytes, sample_rate=sample_rate)
        if len(wav_data) <= 64:
            return False
        self.stop()
        with self._lock:
            self._gen += 1
            my_gen = self._gen
            self._speaking = True
        self._set_echo_lock(True, clean_text_for_speech(spoken_text) or "天枢语音回复")

        def _play_worker() -> None:
            interrupted = False
            if on_start:
                try:
                    on_start()
                except Exception:
                    pass
            tmp_dir = Path(tempfile.mkdtemp(prefix="omni_talker_wav_"))
            try:
                wav_p = tmp_dir / "reply.wav"
                wav_p.write_bytes(wav_data)
                ok = self._play_audio_file(wav_p, my_gen)
                if not ok and spoken_text:
                    with self._lock:
                        still_mine = (my_gen == self._gen)
                    if still_mine:
                        self._speak_via_macos_say(clean_text_for_speech(spoken_text), my_gen)
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                with self._lock:
                    if my_gen == self._gen:
                        self._speaking = False
                        self._set_echo_lock(False)
                    else:
                        interrupted = True
                if on_done:
                    try:
                        on_done(not interrupted)
                    except Exception:
                        pass

        threading.Thread(target=_play_worker, name="jarvis-omni-talker", daemon=True).start()
        return True

    def play_pcm_stream_queue_async(
        self,
        pcm_queue: "Any",
        *,
        sample_rate: int = 24000,
        on_start: Optional[Callable[[], None]] = None,
        on_done: Optional[Callable[[bool], None]] = None,
    ) -> int:
        """Play streaming 24kHz PCM16 segments from a `queue.Queue[Optional[bytes]]` as soon as the first ~2s arrives!

        Eliminates waiting 9s for a full 20s speech reply to finish generating — cuts Time-to-First-Audio to ~3.1s
        with zero gap between consecutive segments and <10ms barge-in (`stop()`).
        """
        self.stop()
        with self._lock:
            self._gen += 1
            my_gen = self._gen
            self._speaking = True
        self._set_echo_lock(True, "天枢实时语音回复")

        def _stream_worker() -> None:
            interrupted = False
            started_cb = False
            tmp_dir = Path(tempfile.mkdtemp(prefix="omni_talker_stream_"))
            seg_idx = 0
            try:
                while True:
                    with self._lock:
                        if my_gen != self._gen:
                            interrupted = True
                            break
                    try:
                        seg_pcm = pcm_queue.get(timeout=18.0)
                    except Exception:
                        break
                    if seg_pcm is None:
                        break
                    if not seg_pcm:
                        continue
                    if not started_cb and on_start:
                        started_cb = True
                        try:
                            on_start()
                        except Exception:
                            pass
                    wav_data = wrap_pcm16_as_wav(seg_pcm, sample_rate=sample_rate)
                    seg_p = tmp_dir / f"seg_{seg_idx}.wav"
                    seg_idx += 1
                    seg_p.write_bytes(wav_data)
                    self._play_audio_file(seg_p, my_gen)
                    seg_p.unlink(missing_ok=True)
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                with self._lock:
                    if my_gen == self._gen:
                        self._speaking = False
                        self._set_echo_lock(False)
                    else:
                        interrupted = True
                if on_done:
                    try:
                        on_done(not interrupted)
                    except Exception:
                        pass

        threading.Thread(target=_stream_worker, name="jarvis-omni-stream", daemon=True).start()
        return my_gen

    def _stream_omni_verbatim(self, clean_spoken: str, my_gen: int, on_start: Optional[Callable[[], None]] = None) -> bool:
        """Stream verbatim `qwen3.5-omni-flash` living voice (`Ethan`/`Cherry`) for TOOL/SCREEN_QA/ACT replies."""
        chat_ep, key = self._resolve_omni_gateway()
        if not chat_ep or not key or not clean_spoken:
            return False
        import base64 as _b64
        import json as _json
        import queue as _q_mod
        import urllib.request as _ureq
        from stream_copilot import _urlopen_lan_safe

        seg_q: "_q_mod.Queue[Optional[bytes]]" = _q_mod.Queue()
        got_audio = [False]

        def _producer() -> None:
            buf = bytearray()
            first_bytes = int(24000 * 2 * 0.55)
            next_bytes = int(24000 * 2 * 3.5)
            emitted = False
            try:
                body = _json.dumps({
                    "model": "qwen3.5-omni-flash",
                    "modalities": ["text", "audio"],
                    "audio": {"voice": self._omni_voice_name(), "format": "wav"},
                    "enable_thinking": False,
                    "chat_template_kwargs": {"enable_thinking": False},
                    "temperature": 0.35,
                    "max_tokens": 180,
                    "stream": True,
                    "messages": [
                        {"role": "system", "content": "你是天枢的真人语音声带。请用自然温和、带真人呼吸感与情绪起伏的口吻，一字不差地原样朗读用户输入的内容，绝对不要增删改任何字词。"},
                        {"role": "user", "content": clean_spoken},
                    ],
                }, ensure_ascii=False).encode("utf-8")
                req = _ureq.Request(
                    chat_ep,
                    data=body,
                    headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
                    method="POST",
                )
                with _urlopen_lan_safe(req, timeout=8.5) as resp:
                    for raw_ln in resp:
                        with self._lock:
                            if my_gen != self._gen:
                                break
                        ln = raw_ln.decode("utf-8", errors="ignore").strip()
                        if not ln.startswith("data:"):
                            continue
                        dat = ln[5:].strip()
                        if dat == "[DONE]":
                            break
                        try:
                            obj = _json.loads(dat)
                            ad = (((obj.get("choices") or [{}])[0].get("delta") or {}).get("audio") or {}).get("data")
                            if ad:
                                rb = _b64.b64decode(ad)
                                if rb:
                                    got_audio[0] = True
                                    buf.extend(rb)
                                    th = first_bytes if not emitted else next_bytes
                                    if len(buf) >= th:
                                        ev = (len(buf) // 2) * 2
                                        seg_q.put(bytes(buf[:ev]))
                                        del buf[:ev]
                                        emitted = True
                        except Exception:
                            continue
            except Exception:
                pass
            finally:
                if len(buf) >= 2:
                    ev = (len(buf) // 2) * 2
                    seg_q.put(bytes(buf[:ev]))
                seg_q.put(None)

        threading.Thread(target=_producer, name="jarvis-omni-verbatim", daemon=True).start()
        tmp_dir = Path(tempfile.mkdtemp(prefix="omni_verbatim_"))
        played_any = False
        idx = 0
        try:
            while True:
                with self._lock:
                    if my_gen != self._gen:
                        return True
                try:
                    seg = seg_q.get(timeout=5.5 if not played_any else 12.0)
                except Exception:
                    break
                if seg is None:
                    break
                if not played_any and on_start:
                    try:
                        on_start()
                    except Exception:
                        pass
                played_any = True
                wp = tmp_dir / f"v_{idx}.wav"
                idx += 1
                wp.write_bytes(wrap_pcm16_as_wav(seg, sample_rate=24000))
                self._play_audio_file(wp, my_gen)
                wp.unlink(missing_ok=True)
            return played_any and got_audio[0]
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def speak_async(
        self,
        text: str,
        *,
        on_start: Optional[Callable[[], None]] = None,
        on_done: Optional[Callable[[bool], None]] = None,
        prefer_edge: bool = True,
        prefer_omni: bool = True,
    ) -> bool:
        """Speak text asynchronously: Tier-1 unified `Ethan`/`Cherry` living voice -> Tier-2 parallel Edge prosody -> Tier-3 macOS `say`."""
        sentences = split_speech_sentences(text)
        if not sentences:
            return False
        self.stop()
        with self._lock:
            self._gen += 1
            my_gen = self._gen
            self._speaking = True
        full_clean = " ".join(sentences)
        self._set_echo_lock(True, full_clean)

        def _worker() -> None:
            interrupted = False
            started_called = False

            def _fire_start() -> None:
                nonlocal started_called
                if not started_called and on_start:
                    started_called = True
                    try:
                        on_start()
                    except Exception:
                        pass

            tmp_dir = Path(tempfile.mkdtemp(prefix="omni_jarvis_tts_"))
            pool: Optional[ThreadPoolExecutor] = None
            try:
                # Tier-1: Unified Living Multimodal Voice (`Ethan` / `Cherry`) so TOOL/SCREEN_QA/ACT sound identical to CHAT!
                if prefer_omni and len(full_clean) <= 220:
                    if self._stream_omni_verbatim(full_clean, my_gen, on_start=_fire_start):
                        return
                _fire_start()
                use_edge = prefer_edge and HAS_EDGE_TTS
                total_s = len(sentences)
                futures = []
                if use_edge:
                    pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="tts-prefetch")
                    for idx, sent in enumerate(sentences):
                        mp3_p = tmp_dir / f"s_{idx}.mp3"
                        s_rate, s_pitch = infer_sentence_prosody(sent, idx=idx, total=total_s, base_rate=self.rate, base_pitch=self.pitch)
                        futures.append((mp3_p, pool.submit(self._synth_edge_to_file, sent, mp3_p, rate=s_rate, pitch=s_pitch)))

                for idx, sent in enumerate(sentences):
                    with self._lock:
                        if my_gen != self._gen:
                            interrupted = True
                            break
                    played = False
                    if use_edge and idx < len(futures):
                        mp3_p, fut = futures[idx]
                        ok_syn = False
                        try:
                            ok_syn = bool(fut.result(timeout=7.0))
                        except Exception:
                            ok_syn = False
                        if ok_syn:
                            played = self._play_audio_file(mp3_p, my_gen)
                            # Natural 65ms human micro-breath between clauses (never robotic run-on, never 2s dead stall!)
                            if played and idx + 1 < total_s:
                                time.sleep(0.065)
                        else:
                            use_edge = False
                    if not played:
                        with self._lock:
                            if my_gen != self._gen:
                                interrupted = True
                                break
                        self._speak_via_macos_say(sent, my_gen)
            finally:
                if pool is not None:
                    pool.shutdown(wait=False, cancel_futures=True)
                shutil.rmtree(tmp_dir, ignore_errors=True)
                with self._lock:
                    if my_gen == self._gen:
                        self._speaking = False
                        self._set_echo_lock(False)
                    else:
                        interrupted = True
                if on_done:
                    try:
                        on_done(not interrupted)
                    except Exception:
                        pass

        threading.Thread(target=_worker, name="jarvis-tts", daemon=True).start()
        return True


_GLOBAL_SPEAKER: Optional[JarvisSpeaker] = None


def get_jarvis_speaker() -> JarvisSpeaker:
    global _GLOBAL_SPEAKER
    if _GLOBAL_SPEAKER is None:
        _GLOBAL_SPEAKER = JarvisSpeaker()
    return _GLOBAL_SPEAKER
