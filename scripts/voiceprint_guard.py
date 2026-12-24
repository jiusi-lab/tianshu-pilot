#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""On-Device Chinese/English Speaker Verification ("声纹认主") Engine (`voiceprint_guard.py`).

Uses Alibaba DAMO 3D-Speaker CAM++ ONNX (`3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx`,
27 MB, 192-dim L2-normalized embedding, ~10 ms CPU inference on Apple Silicon via `onnxruntime` + pure `numpy`).
Zero PyTorch, zero cloud upload, zero raw audio persisted on disk (stores ONLY irreversible mathematical vectors).
"""

from __future__ import annotations

import json
import math
import os
import time
import urllib.request
import wave
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    import numpy as np
    HAS_NUMPY = True
except Exception:
    np = None  # type: ignore
    HAS_NUMPY = False

try:
    import onnxruntime as ort
    HAS_ORT = True
except Exception:
    ort = None  # type: ignore
    HAS_ORT = False

DEFAULT_MODEL_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/"
    "speaker-recongition-models/3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx"
)
DEFAULT_MODEL_PATH = Path.home() / ".cache" / "omni-ui-pilot" / "models" / "3dspeaker_campplus_zh_en_16k.onnx"
DEFAULT_VOICEPRINT_PATH = Path.home() / ".config" / "omni-ui-pilot" / "owner_voiceprint.json"

# Calibrated cosine-similarity thresholds for 3D-Speaker CAM++ 192-dim zh-CN/en short desktop commands
VOICEPRINT_THRESHOLDS: Dict[str, float] = {
    "relaxed": 0.54,
    "standard": 0.64,
    "strict": 0.68,
}

ENROLL_PROMPTS: Tuple[str, ...] = (
    "你好天枢",
    "天枢，开始认主",
    "天枢，打开微信",
    "天枢，查一下知识库",
    "天枢，帮我看下屏幕",
)

_CACHED_SESS: Any = None
_CACHED_MODEL_PATH: str = ""
_MEL_FBANK_CACHE: Optional[Any] = None


def _hz_to_kaldi_mel(hz: float) -> float:
    return 1127.0 * math.log(1.0 + hz / 700.0)


def _kaldi_mel_to_hz(mel: float) -> float:
    return 700.0 * (math.exp(mel / 1127.0) - 1.0)


def _build_mel_filterbank(
    sample_rate: int = 16000,
    n_fft: int = 512,
    n_mels: int = 80,
    low_freq: float = 20.0,
    high_freq: float = 7600.0,
) -> Any:
    """Build standard Kaldi 80-bin triangular Mel filterbank using pure NumPy."""
    global _MEL_FBANK_CACHE
    if _MEL_FBANK_CACHE is not None:
        return _MEL_FBANK_CACHE
    low_mel = _hz_to_kaldi_mel(low_freq)
    high_mel = _hz_to_kaldi_mel(min(high_freq, sample_rate * 0.5))
    mel_pts = np.linspace(low_mel, high_mel, n_mels + 2)
    hz_pts = np.array([_kaldi_mel_to_hz(float(m)) for m in mel_pts], dtype=np.float64)
    n_bins = n_fft // 2 + 1
    fft_freqs = np.linspace(0.0, sample_rate * 0.5, n_bins, dtype=np.float64)

    fb = np.zeros((n_mels, n_bins), dtype=np.float32)
    for m in range(n_mels):
        f_left, f_center, f_right = hz_pts[m], hz_pts[m + 1], hz_pts[m + 2]
        denom_l = max(1e-9, f_center - f_left)
        denom_r = max(1e-9, f_right - f_center)
        up = (fft_freqs - f_left) / denom_l
        down = (f_right - fft_freqs) / denom_r
        fb[m] = np.maximum(0.0, np.minimum(up, down)).astype(np.float32)
    _MEL_FBANK_CACHE = fb
    return fb


def read_wav_mono_16k(wav_path: Path) -> Tuple[Any, int]:
    """Read 16-bit PCM WAV file into float32 mono array in [-1, 1], resampled to 16 kHz."""
    if not HAS_NUMPY:
        raise RuntimeError("numpy is required for voiceprint feature extraction")
    with wave.open(str(wav_path), "rb") as wf:
        n_channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        sr = wf.getframerate()
        n_frames = wf.getnframes()
        raw = wf.readframes(n_frames)
    if sampwidth != 2:
        raise ValueError(f"unsupported_wav_sampwidth:{sampwidth}")
    pcm = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if n_channels > 1:
        pcm = pcm.reshape(-1, n_channels).mean(axis=1)
    if sr != 16000 and len(pcm) > 1:
        new_len = max(1, int(round(len(pcm) * 16000.0 / float(sr))))
        x_old = np.linspace(0.0, 1.0, len(pcm), dtype=np.float64)
        x_new = np.linspace(0.0, 1.0, new_len, dtype=np.float64)
        pcm = np.interp(x_new, x_old, pcm).astype(np.float32)
        sr = 16000
    return pcm, sr


def trim_silence_energy(samples: Any, sample_rate: int = 16000) -> Any:
    """Keep active speech frames so office background silence never dilutes speaker embeddings."""
    if len(samples) < 400:
        return samples
    frame_len = int(0.02 * sample_rate)  # 20ms = 320 samples
    n_frames = len(samples) // frame_len
    if n_frames <= 4:
        return samples
    framed = samples[: n_frames * frame_len].reshape(n_frames, frame_len)
    rms = np.sqrt(np.mean(framed * framed, axis=1) + 1e-12)
    peak = float(np.max(rms))
    if peak < 1e-4:
        return samples
    thresh = max(0.004, peak * 0.14)
    active = np.where(rms >= thresh)[0]
    if len(active) < 6:
        return samples
    # Keep a small 2-frame pad around active speech
    start = max(0, int(active[0]) - 2) * frame_len
    end = min(len(samples), (int(active[-1]) + 3) * frame_len)
    return samples[start:end]


def compute_kaldi_fbank80(samples: Any, sample_rate: int = 16000) -> Any:
    """Extract Kaldi-compatible 80-dim log-Mel Fbank + global-mean CMVN for 3D-Speaker CAM++."""
    if not HAS_NUMPY:
        raise RuntimeError("numpy is required")
    wav = np.asarray(samples, dtype=np.float32).reshape(-1)
    wav = trim_silence_energy(wav, sample_rate=sample_rate)
    if len(wav) < 400:
        raise ValueError("audio_clip_too_short")

    # DC offset removal & pre-emphasis (0.97)
    wav = wav - float(np.mean(wav))
    emph = np.empty_like(wav)
    emph[0] = wav[0]
    emph[1:] = wav[1:] - 0.97 * wav[:-1]

    win_len = 400   # 25ms @ 16kHz
    hop_len = 160   # 10ms @ 16kHz
    n_fft = 512
    n_frames = 1 + max(0, (len(emph) - win_len) // hop_len)
    if n_frames < 10:
        raise ValueError("audio_clip_too_short")

    idx = np.arange(win_len)[None, :] + (np.arange(n_frames) * hop_len)[:, None]
    frames = emph[idx]
    # Povey window (Hann^0.85, Kaldi default)
    hann = 0.5 - 0.5 * np.cos(2.0 * np.pi * np.arange(win_len, dtype=np.float32) / float(win_len - 1))
    window = np.power(np.maximum(hann, 0.0), 0.85).astype(np.float32)
    frames = frames * window[None, :]

    spec = np.fft.rfft(frames, n=n_fft, axis=1)
    power = (spec.real * spec.real + spec.imag * spec.imag).astype(np.float32)
    mel_fb = _build_mel_filterbank(sample_rate=sample_rate, n_fft=n_fft, n_mels=80)
    mel_energy = np.maximum(np.matmul(power, mel_fb.T), 1e-10)
    fbank = np.log(mel_energy).astype(np.float32)

    # Global-mean CMVN required by 3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx
    fbank = fbank - np.mean(fbank, axis=0, keepdims=True)
    return fbank


def ensure_voiceprint_model(
    model_path: Optional[Path] = None,
    *,
    auto_download: bool = False,
    timeout_sec: float = 90.0,
) -> Optional[Path]:
    mp = Path(model_path) if model_path else DEFAULT_MODEL_PATH
    if mp.exists() and mp.stat().st_size > 1_000_000:
        return mp
    if not auto_download:
        return None
    mp.parent.mkdir(parents=True, exist_ok=True)
    tmp = mp.with_suffix(".onnx.tmp")
    req = urllib.request.Request(DEFAULT_MODEL_URL, headers={"User-Agent": "omni-ui-pilot"})
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp, tmp.open("wb") as out:
        while True:
            chunk = resp.read(131072)
            if not chunk:
                break
            out.write(chunk)
    if tmp.exists() and tmp.stat().st_size > 1_000_000:
        tmp.replace(mp)
        return mp
    try:
        tmp.unlink()
    except OSError:
        pass
    return None


def _get_ort_session(model_path: Optional[Path] = None) -> Any:
    global _CACHED_SESS, _CACHED_MODEL_PATH
    if not HAS_ORT or not HAS_NUMPY:
        raise RuntimeError("onnxruntime and numpy are required for on-device voiceprint verification")
    mp = ensure_voiceprint_model(model_path, auto_download=False)
    if mp is None:
        raise FileNotFoundError(f"voiceprint_model_missing:{model_path or DEFAULT_MODEL_PATH}")
    key = str(mp.resolve())
    if _CACHED_SESS is not None and _CACHED_MODEL_PATH == key:
        return _CACHED_SESS
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 2
    opts.inter_op_num_threads = 1
    opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    _CACHED_SESS = ort.InferenceSession(key, sess_options=opts, providers=["CPUExecutionProvider"])
    _CACHED_MODEL_PATH = key
    return _CACHED_SESS


def extract_embedding_from_samples(
    samples: Any,
    sample_rate: int = 16000,
    model_path: Optional[Path] = None,
) -> Tuple[Any, Dict[str, Any]]:
    t0 = time.perf_counter()
    fbank = compute_kaldi_fbank80(samples, sample_rate=sample_rate)
    sess = _get_ort_session(model_path)
    in_name = sess.get_inputs()[0].name
    x = fbank[None, :, :].astype(np.float32)
    out = sess.run(None, {in_name: x})[0]
    vec = np.asarray(out, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(vec))
    if norm > 1e-9:
        vec = vec / norm
    return vec, {
        "frames": int(fbank.shape[0]),
        "active_sec": round(fbank.shape[0] * 0.01, 2),
        "dim": int(vec.shape[0]),
        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }


def extract_embedding_from_wav(wav_path: Path, model_path: Optional[Path] = None) -> Tuple[Any, Dict[str, Any]]:
    pcm, sr = read_wav_mono_16k(Path(wav_path))
    return extract_embedding_from_samples(pcm, sample_rate=sr, model_path=model_path)


def cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    if HAS_NUMPY:
        a = np.asarray(vec_a, dtype=np.float32).reshape(-1)
        b = np.asarray(vec_b, dtype=np.float32).reshape(-1)
        if a.shape != b.shape or a.size == 0:
            return 0.0
        na = float(np.linalg.norm(a))
        nb = float(np.linalg.norm(b))
        if na < 1e-9 or nb < 1e-9:
            return 0.0
        return float(np.dot(a, b) / (na * nb))
    if len(vec_a) != len(vec_b) or not vec_a:
        return 0.0
    dot = sum(float(x) * float(y) for x, y in zip(vec_a, vec_b))
    na = math.sqrt(sum(float(x) * float(x) for x in vec_a))
    nb = math.sqrt(sum(float(y) * float(y) for y in vec_b))
    return dot / (na * nb) if (na > 1e-9 and nb > 1e-9) else 0.0


def load_owner_voiceprint(profile_path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    p = Path(profile_path) if profile_path else DEFAULT_VOICEPRINT_PATH
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("centroid"), list) and len(data["centroid"]) >= 64:
            return data
    except Exception:
        pass
    return None


def save_owner_voiceprint(data: Dict[str, Any], profile_path: Optional[Path] = None) -> Path:
    p = Path(profile_path) if profile_path else DEFAULT_VOICEPRINT_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(p)
    return p


def set_voiceprint_preferences(
    *,
    enabled: Optional[bool] = None,
    mode: Optional[str] = None,
    profile_path: Optional[Path] = None,
) -> Dict[str, Any]:
    prof = load_owner_voiceprint(profile_path)
    if prof is None:
        return {"ok": False, "enrolled": False, "error": "voiceprint_not_enrolled"}
    if enabled is not None:
        prof["enabled"] = bool(enabled)
    if mode is not None and mode in VOICEPRINT_THRESHOLDS:
        prof["mode"] = mode
    prof["updated_ms"] = int(time.time() * 1000)
    save_owner_voiceprint(prof, profile_path)
    return voiceprint_status(profile_path=profile_path)


def clear_owner_voiceprint(profile_path: Optional[Path] = None) -> Dict[str, Any]:
    p = Path(profile_path) if profile_path else DEFAULT_VOICEPRINT_PATH
    if p.exists():
        try:
            p.unlink()
        except OSError:
            pass
    return voiceprint_status(profile_path=profile_path)


def enroll_owner_from_wavs(
    wav_paths: Sequence[Path],
    *,
    owner_name: str = "owner",
    mode: str = "standard",
    model_path: Optional[Path] = None,
    profile_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Enroll owner voiceprint centroid from 3-5 spoken WAV clips (deletes zero input files itself)."""
    if not HAS_NUMPY or not HAS_ORT:
        return {"ok": False, "error": "missing_numpy_or_onnxruntime"}
    mp = ensure_voiceprint_model(model_path, auto_download=True)
    if mp is None:
        return {"ok": False, "error": "voiceprint_model_download_failed"}

    embs: List[Any] = []
    skipped = 0
    for wp in wav_paths:
        try:
            vec, _meta = extract_embedding_from_wav(Path(wp), model_path=mp)
            embs.append(vec)
        except Exception:
            skipped += 1

    if len(embs) < 2:
        return {
            "ok": False,
            "error": "insufficient_valid_voice_samples",
            "valid_samples": len(embs),
            "skipped": skipped,
        }

    stacked = np.stack(embs, axis=0)
    centroid = np.mean(stacked, axis=0)
    cnorm = float(np.linalg.norm(centroid))
    if cnorm > 1e-9:
        centroid = centroid / cnorm

    sims = [cosine_similarity(v, centroid) for v in embs]
    consistency = round(float(sum(sims) / len(sims)), 4)
    eff_mode = mode if mode in VOICEPRINT_THRESHOLDS else "standard"

    profile = {
        "version": 2,
        "engine": "3dspeaker_campplus_zh_en_16k",
        "owner_name": str(owner_name or "owner")[:32],
        "enabled": True,
        "auto_adapt": True,
        "mode": eff_mode,
        "sample_count": len(embs),
        "adapt_count": 0,
        "last_adapt_ms": 0,
        "consistency": consistency,
        "anchor_centroid": [round(float(x), 6) for x in centroid.tolist()],
        "centroid": [round(float(x), 6) for x in centroid.tolist()],
        "samples": [[round(float(x), 6) for x in v.tolist()] for v in embs[:8]],
        "enrolled_ms": int(time.time() * 1000),
        "updated_ms": int(time.time() * 1000),
    }
    saved = save_owner_voiceprint(profile, profile_path)
    return {
        "ok": True,
        "enrolled": True,
        "enabled": True,
        "mode": eff_mode,
        "threshold": VOICEPRINT_THRESHOLDS[eff_mode],
        "sample_count": len(embs),
        "consistency": consistency,
        "profile_path": str(saved),
    }


def verify_wav_against_owner(
    wav_path: Optional[Path],
    *,
    mode_override: Optional[str] = None,
    model_path: Optional[Path] = None,
    profile_path: Optional[Path] = None,
    auto_adapt: Optional[bool] = None,
    min_adapt_interval_sec: float = 300.0,
) -> Dict[str, Any]:
    """Verify whether a WAV clip matches the enrolled owner's voiceprint (<15ms on M2)."""
    prof = load_owner_voiceprint(profile_path)
    if prof is None:
        return {
            "ok": True,
            "verified": True,
            "enrolled": False,
            "enabled": False,
            "score": 1.0,
            "threshold": 0.0,
            "mode": "unconfigured",
            "reason": "voiceprint_not_enrolled",
        }
    if not bool(prof.get("enabled", True)):
        return {
            "ok": True,
            "verified": True,
            "enrolled": True,
            "enabled": False,
            "score": 1.0,
            "threshold": 0.0,
            "mode": str(prof.get("mode") or "standard"),
            "reason": "voiceprint_disabled",
        }
    eff_mode = (
        mode_override
        if (mode_override and mode_override in VOICEPRINT_THRESHOLDS)
        else str(prof.get("mode") or "standard")
    )
    threshold = float(VOICEPRINT_THRESHOLDS.get(eff_mode, VOICEPRINT_THRESHOLDS["standard"]))

    if not wav_path or not Path(wav_path).exists():
        return {
            "ok": True,
            "verified": False,
            "enrolled": True,
            "enabled": True,
            "score": 0.0,
            "threshold": threshold,
            "mode": eff_mode,
            "reason": "voice_clip_missing",
        }

    try:
        vec, meta = extract_embedding_from_wav(Path(wav_path), model_path=model_path)
    except ValueError as ve:
        return {
            "ok": True,
            "verified": False,
            "enrolled": True,
            "enabled": True,
            "score": 0.0,
            "threshold": threshold,
            "mode": eff_mode,
            "reason": str(ve),
        }
    except Exception as exc:
        # If runtime/model unavailable, fail-open only with explicit warning rather than deadlocking user
        return {
            "ok": False,
            "verified": True,
            "enrolled": True,
            "enabled": True,
            "score": 0.0,
            "threshold": threshold,
            "mode": eff_mode,
            "reason": f"voiceprint_runtime_error:{str(exc)[:80]}",
        }

    centroid = prof.get("centroid") or []
    sim_centroid = cosine_similarity(vec, centroid)
    # Blend centroid + max enrolled sample similarity (tightened 0.82/0.18 to resist single-sample office false accepts)
    sample_vecs = prof.get("samples") or []
    sim_best = max([cosine_similarity(vec, sv) for sv in sample_vecs], default=sim_centroid)
    score = round(0.82 * sim_centroid + 0.18 * sim_best, 4)
    verified = score >= threshold

    # v3.4.0 Self-Evolving Voiceprint EMA with Dual Immutable-Anchor Anti-Drift Guard:
    # 1. Requires high confidence (>= max(threshold+0.16, 0.74)) AND >= 0.55s active speech
    # 2. Rate-limited (default 300s cooldown) with conservative alpha = 0.03
    # 3. Verifies BOTH the probe itself against immutable enrollment anchor (>= 0.72)
    #    AND the updated centroid against immutable enrollment anchor (>= 0.85)!
    adapted = False
    adapt_count = int(prof.get("adapt_count") or 0)
    do_adapt = bool(prof.get("auto_adapt", True)) if auto_adapt is None else bool(auto_adapt)
    now_ms = int(time.time() * 1000)
    last_adapt_ms = int(prof.get("last_adapt_ms") or 0)
    active_sec = float(meta.get("active_sec") or 0.0)
    adapt_floor = max(threshold + 0.16, 0.74)
    if (
        verified
        and do_adapt
        and score >= adapt_floor
        and score < 0.992
        and (active_sec >= 0.55 or active_sec == 0.0)
        and (now_ms - last_adapt_ms) >= int(max(0.0, min_adapt_interval_sec) * 1000)
        and len(centroid) >= 64
    ):
        try:
            probe_list = [float(x) for x in (vec.tolist() if hasattr(vec, "tolist") else vec)]
            anchor = prof.get("anchor_centroid") or centroid
            if len(probe_list) == len(centroid) and cosine_similarity(probe_list, anchor) >= 0.72:
                alpha = 0.03
                blended = [(1.0 - alpha) * float(c) + alpha * float(p) for c, p in zip(centroid, probe_list)]
                bnorm = math.sqrt(sum(v * v for v in blended))
                if bnorm > 1e-9:
                    new_centroid = [round(v / bnorm, 6) for v in blended]
                    if cosine_similarity(new_centroid, anchor) >= 0.85:
                        prof["anchor_centroid"] = anchor
                        prof["centroid"] = new_centroid
                        adapt_count += 1
                        prof["adapt_count"] = adapt_count
                        prof["last_adapt_ms"] = now_ms
                        prof["updated_ms"] = now_ms
                        save_owner_voiceprint(prof, profile_path)
                        adapted = True
        except Exception:
            adapted = False

    return {
        "ok": True,
        "verified": verified,
        "enrolled": True,
        "enabled": True,
        "score": score,
        "centroid_score": round(sim_centroid, 4),
        "best_sample_score": round(sim_best, 4),
        "threshold": threshold,
        "mode": eff_mode,
        "latency_ms": meta.get("latency_ms", 0.0),
        "active_sec": active_sec,
        "adapted": adapted,
        "adapt_count": adapt_count,
        "reason": "owner_verified" if verified else "stranger_voice_rejected",
    }


def voiceprint_status(
    model_path: Optional[Path] = None,
    profile_path: Optional[Path] = None,
) -> Dict[str, Any]:
    mp = Path(model_path) if model_path else DEFAULT_MODEL_PATH
    prof = load_owner_voiceprint(profile_path)
    mode = str((prof or {}).get("mode") or "standard")
    return {
        "ok": True,
        "has_numpy": HAS_NUMPY,
        "has_onnxruntime": HAS_ORT,
        "model_ready": mp.exists() and mp.stat().st_size > 1_000_000,
        "model_path": str(mp),
        "enrolled": prof is not None,
        "enabled": bool((prof or {}).get("enabled", False)),
        "auto_adapt": bool((prof or {}).get("auto_adapt", True)),
        "adapt_count": int((prof or {}).get("adapt_count", 0)),
        "mode": mode,
        "threshold": VOICEPRINT_THRESHOLDS.get(mode, 0.56),
        "sample_count": int((prof or {}).get("sample_count", 0)),
        "consistency": float((prof or {}).get("consistency", 0.0)),
        "prompts": list(ENROLL_PROMPTS),
    }
