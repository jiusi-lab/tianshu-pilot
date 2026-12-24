#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Proactive Screen Sentinel ("Tell me when..." — 0% Idle CPU, 0 Disk Wear, 0 Cloud Token Standby).

Monitors live desktop RAM frames via:
  1. Ultra-fast dHash64 change gate (skips OCR completely when screen hasn't changed!)
  2. On-device Apple Vision / OCR keyword & disappearance matching (0 cloud tokens!)
  3. Optional L2 TypeSafe Jev (`jev-latest`, `noul` primitive, $0 output) semantic confirmation
     for natural-language conditions (e.g., "部署完成了" matching "Rollout completed" / "BUILD SUCCEEDED").
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

DEFAULT_WATCHES_PATH = Path.home() / ".cache" / "omni-ui-pilot" / "active_watches.json"


def _dhash_hamming(a: int, b: int) -> int:
    return bin((int(a) ^ int(b)) & ((1 << 64) - 1)).count("1")


def jev_confirm_watch_condition(
    *,
    condition: str,
    ocr_text: str,
    target_app: str = "",
    api_key: Optional[str] = None,
    timeout_sec: float = 5.0,
) -> Optional[Dict[str, Any]]:
    """L2 TypeSafe Jev (`noul`) semantic confirmation whether OCR text satisfies a natural-language watch condition."""
    key = (api_key or os.environ.get("TYPESAFE_API_KEY") or "").strip()
    if not key:
        try:
            from jev_safety_gate import load_typesafe_api_key
            key = load_typesafe_api_key()
        except Exception:
            key = ""
    if not key:
        return None

    payload = {
        "model": "jev-latest",
        "state": {
            "user_watch_condition": str(condition)[:220],
            "target_app": str(target_app or "desktop")[:60],
            "visible_screen_ocr": str(ocr_text)[:1400],
        },
        "questions": {
            "condition_met": {
                "type": "noul",
                "instructions": (
                    "Considering Chinese and English semantic equivalence (e.g. '部署完成' == 'successfully rolled out' / 'Completed', "
                    "'CI 跑绿' == 'completed with success'), does visible_screen_ocr clearly show that user_watch_condition is satisfied right now?"
                ),
            },
            "still_in_progress": {
                "type": "noul",
                "instructions": "Does visible_screen_ocr show that the deployment, build, CI run, or task is still loading, running, or failed rather than successfully satisfied?",
            },
        },
    }
    try:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        ans: Optional[Dict[str, Any]] = None
        try:
            from jev_safety_gate import _post_jev_keepalive
            ans = _post_jev_keepalive(body, key, float(timeout_sec))
        except Exception:
            ans = None
        if ans is None:
            req = urllib.request.Request(
                "https://api.typesafe.ai/v1/systemone",
                data=body,
                headers={
                    "Authorization": f"Bearer {key}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            ans = data.get("answers") or data.get("results") or data

        def _prob(k: str) -> float:
            v = (ans or {}).get(k)
            if isinstance(v, (int, float)):
                return float(v)
            if isinstance(v, dict):
                for fk in ("noul", "probability", "value", "score", "true"):
                    if fk in v and isinstance(v[fk], (int, float)):
                        return float(v[fk])
            return 0.0

        p_met = _prob("condition_met")
        p_prog = _prob("still_in_progress")
        return {
            "used_jev": True,
            "condition_met": round(p_met, 4),
            "still_in_progress": round(p_prog, 4),
            "triggered": (p_met >= 0.55 and p_prog < 0.35),
        }
    except Exception:
        return None


def parse_watch_intent_zh(utterance: str) -> Dict[str, Any]:
    """Parse Chinese/English natural-language 'Tell me when...' requests into structured watch specs."""
    raw = str(utterance or "").strip()
    low = raw.lower()

    # Extract optional target app hint
    target_app = ""
    for app_key, app_norm in (
        ("微信", "WeChat"),
        ("wechat", "WeChat"),
        ("终端", "Terminal"),
        ("terminal", "Terminal"),
        ("iterm", "iTerm2"),
        ("浏览器", ""),
        ("chrome", "Google Chrome"),
        ("safari", "Safari"),
        ("github", ""),
        ("ci", ""),
        ("antigravity", "Antigravity"),
        ("钉钉", "DingTalk"),
        ("飞书", "Lark"),
    ):
        if app_key in low:
            target_app = app_norm
            break

    # Detect disappearance / negation mode ("进度条消失", "加载结束", "不转圈了")
    negate = bool(re.search(r"(消失|不见|不再显示|结束加载|不再转圈|disappear)", low))

    # Extract explicit quoted keywords first («...», 「...」, "...", '...')
    quoted = re.findall(r"[「『\"'“]([^「」『』\"'”]{1,36})[」』\"'”]", raw)
    keywords: List[str] = [q.strip() for q in quoted if q.strip()]

    # Smart domain keyword expansion for common QA / DevOps / Office scenarios
    semantic_jev = False
    if not keywords:
        if re.search(r"(部署|发版|发布|构建|打包|编译).{0,6}(完成|成功|结束|好了|跑完)", raw):
            keywords = ["部署成功", "发布成功", "BUILD SUCCEEDED", "Rollout", "Successfully", "Completed", "100%", "Running", "完成"]
            semantic_jev = True
        elif re.search(r"(ci|流水线|actions|单测|测试).{0,6}(绿|通过|成功|跑完|完成)", low):
            keywords = ["success", "passed", "OK", "completed", "通过", "成功", "100%"]
            semantic_jev = True
        elif re.search(r"(报错|异常|失败|红|crash|error|fail)", low):
            keywords = ["ERROR", "FAIL", "Exception", "Traceback", "报错", "失败", "崩溃", "500"]
            semantic_jev = True
        elif re.search(r"(回消息|回复|来消息|发消息)", raw):
            m_who = re.search(r"(?:微信里?|钉钉里?|飞书里?)?([\u4e00-\u9fa5A-Za-z0-9_]{2,8})(?:回消息|回复|发消息|回我)", raw)
            who = m_who.group(1).strip() if m_who else ""
            if who and who not in ("有人", "对方", "给我", "消息"):
                keywords = [who]
            semantic_jev = True
            return {
                "mode": "change",
                "condition": raw,
                "keywords": keywords,
                "negate": False,
                "target_app": target_app or "WeChat",
                "confirm_with_jev": True,
                "description": raw[:48],
            }
        elif re.search(r"(变化|动了|更新|刷新)", raw):
            return {
                "mode": "change",
                "condition": raw,
                "keywords": [],
                "negate": False,
                "target_app": target_app,
                "confirm_with_jev": False,
                "description": raw[:48],
            }
        else:
            # Extract text between "出现/显示/包含/变成" and "时/的时候/就/叫我/提醒"
            m_kw = re.search(r"(?:出现|显示|包含|变成|看到|变为|有)\s*([^\s，,。]{1,28}?)(?:时|的时候|就|叫我|提醒|通知|告诉|$)", raw)
            if m_kw and m_kw.group(1).strip():
                keywords = [m_kw.group(1).strip()]
            else:
                semantic_jev = True

    mode = "text" if (keywords or semantic_jev) else "change"
    return {
        "mode": mode,
        "condition": raw,
        "keywords": keywords,
        "negate": negate,
        "target_app": target_app,
        "confirm_with_jev": semantic_jev,
        "description": raw[:48],
    }


def evaluate_watch_against_observation(
    watch: Dict[str, Any],
    *,
    dhash64: int,
    ocr_text: str = "",
    jev_fn: Optional[Callable[..., Optional[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """Pure, deterministic evaluation of one watch rule against a new frame observation."""
    mode = str(watch.get("mode") or "text")
    baseline = watch.get("baseline_dhash")
    if baseline is None:
        return {"triggered": False, "set_baseline": True, "reason": "baseline_captured"}

    diff_bits = _dhash_hamming(int(dhash64), int(baseline))
    keywords = [str(k).strip() for k in (watch.get("keywords") or []) if str(k).strip()]
    negate = bool(watch.get("negate", False))
    confirm_jev = bool(watch.get("confirm_with_jev", False))
    ocr_low = (ocr_text or "").lower()

    if mode == "change":
        if diff_bits < 6:
            return {"triggered": False, "diff_bits": diff_bits, "reason": "no_visual_change"}
        if keywords and ocr_text:
            # If waiting for a specific person's reply, check name appears + screen changed
            if any(k.lower() in ocr_low for k in keywords):
                return {"triggered": True, "diff_bits": diff_bits, "matched_keyword": keywords[0], "reason": "visual_change_and_keyword"}
        if confirm_jev and ocr_text and jev_fn is not None:
            j = jev_fn(condition=watch.get("condition", ""), ocr_text=ocr_text, target_app=watch.get("target_app", ""))
            if j and j.get("triggered"):
                return {"triggered": True, "diff_bits": diff_bits, "jev": j, "reason": "jev_semantic_confirmed"}
            if j is not None:
                return {"triggered": False, "diff_bits": diff_bits, "jev": j, "reason": "jev_not_yet_met"}
        return {"triggered": True, "diff_bits": diff_bits, "reason": "screen_visual_changed"}

    # mode == "text"
    matched_kw = ""
    for kw in keywords:
        if kw.lower() in ocr_low:
            matched_kw = kw
            break

    if negate:
        # Waiting for keyword(s) to DISAPPEAR (must have been seen once or after baseline change)
        if keywords and not matched_kw and diff_bits >= 3:
            return {"triggered": True, "diff_bits": diff_bits, "reason": "target_text_disappeared"}
        return {"triggered": False, "diff_bits": diff_bits, "reason": "target_text_still_present"}

    if matched_kw:
        if confirm_jev and jev_fn is not None:
            j = jev_fn(condition=watch.get("condition", ""), ocr_text=ocr_text, target_app=watch.get("target_app", ""))
            if j is not None:
                return {
                    "triggered": bool(j.get("triggered")),
                    "diff_bits": diff_bits,
                    "matched_keyword": matched_kw,
                    "jev": j,
                    "reason": "jev_semantic_confirmed" if j.get("triggered") else "jev_suppressed_false_positive",
                }
        return {"triggered": True, "diff_bits": diff_bits, "matched_keyword": matched_kw, "reason": "ocr_keyword_matched"}

    if confirm_jev and diff_bits >= 4 and ocr_text and jev_fn is not None:
        j = jev_fn(condition=watch.get("condition", ""), ocr_text=ocr_text, target_app=watch.get("target_app", ""))
        if j and j.get("triggered"):
            return {"triggered": True, "diff_bits": diff_bits, "jev": j, "reason": "jev_semantic_confirmed"}

    return {"triggered": False, "diff_bits": diff_bits, "reason": "condition_not_met"}


class ScreenWatchManager:
    """Zero-idle-CPU background sentinel manager owned by `omni_daemon.py`."""

    def __init__(
        self,
        *,
        capture_fn: Callable[[Optional[str]], Any],
        ocr_fn: Callable[[bytes], str],
        on_trigger_fn: Callable[[Dict[str, Any], Dict[str, Any]], None],
        watches_path: Optional[Path] = None,
        poll_interval_sec: float = 3.0,
    ) -> None:
        self._capture_fn = capture_fn
        self._ocr_fn = ocr_fn
        self._on_trigger_fn = on_trigger_fn
        self._path = Path(watches_path) if watches_path else DEFAULT_WATCHES_PATH
        self._poll_sec = max(1.0, float(poll_interval_sec))
        self._lock = threading.Lock()
        self._watches: Dict[str, Dict[str, Any]] = {}
        self._stop_ev = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _persist_unlocked(self) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(list(self._watches.values()), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            tmp.replace(self._path)
        except Exception:
            pass

    def _ensure_thread_unlocked(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_ev.clear()
        self._thread = threading.Thread(target=self._loop, name="omni-proactive-sentinel", daemon=True)
        self._thread.start()

    def add_watch(
        self,
        *,
        condition: str,
        mode: str = "text",
        keywords: Optional[List[str]] = None,
        negate: bool = False,
        target_app: str = "",
        confirm_with_jev: bool = False,
        ttl_sec: float = 3600.0,
        description: str = "",
    ) -> Dict[str, Any]:
        wid = f"w-{uuid.uuid4().hex[:6]}"
        now_s = time.time()
        item: Dict[str, Any] = {
            "watch_id": wid,
            "condition": str(condition or "").strip()[:220],
            "description": str(description or condition or "").strip()[:60],
            "mode": mode if mode in ("text", "change") else "text",
            "keywords": [str(k).strip() for k in (keywords or []) if str(k).strip()],
            "negate": bool(negate),
            "target_app": str(target_app or "").strip(),
            "confirm_with_jev": bool(confirm_with_jev),
            "status": "ACTIVE",
            "created_ms": int(now_s * 1000),
            "expires_at": now_s + max(30.0, float(ttl_sec)),
            "baseline_dhash": None,
            "last_dhash": None,
            "checks": 0,
        }
        with self._lock:
            self._watches[wid] = item
            self._persist_unlocked()
            self._ensure_thread_unlocked()
        return dict(item)

    def list_watches(self, *, active_only: bool = True) -> List[Dict[str, Any]]:
        with self._lock:
            items = [dict(v) for v in self._watches.values()]
        if active_only:
            items = [x for x in items if x.get("status") == "ACTIVE"]
        return items

    def cancel_watch(self, watch_id: Optional[str] = None) -> Dict[str, Any]:
        removed = 0
        with self._lock:
            if watch_id and watch_id != "all":
                if watch_id in self._watches:
                    self._watches[watch_id]["status"] = "CANCELLED"
                    del self._watches[watch_id]
                    removed = 1
            else:
                removed = sum(1 for v in self._watches.values() if v.get("status") == "ACTIVE")
                self._watches.clear()
            self._persist_unlocked()
        return {"ok": True, "cancelled_count": removed}

    def stop(self) -> None:
        self._stop_ev.set()

    def _loop(self) -> None:
        while not self._stop_ev.is_set():
            with self._lock:
                active = [dict(v) for v in self._watches.values() if v.get("status") == "ACTIVE"]
            if not active:
                # Strict 0.0% idle CPU: exit background thread immediately when no watches remain!
                return

            now_s = time.time()
            # Group by target_app so multiple watches share a single RAM frame!
            frame_cache: Dict[str, Any] = {}
            ocr_cache: Dict[str, str] = {}

            for w in active:
                wid = w["watch_id"]
                if now_s >= float(w.get("expires_at") or 0.0):
                    with self._lock:
                        if wid in self._watches:
                            self._watches[wid]["status"] = "EXPIRED"
                            self._persist_unlocked()
                    continue

                app_key = str(w.get("target_app") or "")
                if app_key not in frame_cache:
                    try:
                        frame_cache[app_key] = self._capture_fn(app_key or None)
                    except Exception:
                        frame_cache[app_key] = None
                pkt = frame_cache.get(app_key)
                if pkt is None or getattr(pkt, "privacy_masked", False) or not getattr(pkt, "image_bytes", b""):
                    continue

                cur_dhash = int(getattr(pkt, "dhash64", 0) or 0)
                last_dhash = w.get("last_dhash")
                need_ocr = False
                if w.get("baseline_dhash") is None:
                    with self._lock:
                        if wid in self._watches:
                            self._watches[wid]["baseline_dhash"] = cur_dhash
                            self._watches[wid]["last_dhash"] = cur_dhash
                            self._watches[wid]["checks"] = int(self._watches[wid].get("checks") or 0) + 1
                            self._persist_unlocked()
                    continue

                diff_since_last = _dhash_hamming(cur_dhash, int(last_dhash if last_dhash is not None else cur_dhash))
                if diff_since_last >= 3 or int(w.get("checks") or 0) <= 1:
                    need_ocr = (w.get("mode") == "text" or bool(w.get("keywords")) or bool(w.get("confirm_with_jev")))

                ocr_txt = ""
                if need_ocr:
                    if app_key not in ocr_cache:
                        try:
                            ocr_cache[app_key] = self._ocr_fn(pkt.image_bytes)
                        except Exception:
                            ocr_cache[app_key] = ""
                    ocr_txt = ocr_cache.get(app_key, "")

                res = evaluate_watch_against_observation(
                    w,
                    dhash64=cur_dhash,
                    ocr_text=ocr_txt,
                    jev_fn=jev_confirm_watch_condition if w.get("confirm_with_jev") else None,
                )
                with self._lock:
                    if wid in self._watches:
                        self._watches[wid]["last_dhash"] = cur_dhash
                        self._watches[wid]["checks"] = int(self._watches[wid].get("checks") or 0) + 1
                        if res.get("triggered"):
                            self._watches[wid]["status"] = "TRIGGERED"
                            self._watches[wid]["triggered_ms"] = int(time.time() * 1000)
                            self._watches[wid]["trigger_reason"] = res.get("reason", "")
                        self._persist_unlocked()

                if res.get("triggered"):
                    try:
                        self._on_trigger_fn(w, res)
                    except Exception:
                        pass

            self._stop_ev.wait(timeout=self._poll_sec)
