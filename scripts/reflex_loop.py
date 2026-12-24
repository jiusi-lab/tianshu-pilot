#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""System-1 (<15ms, 20-60Hz) Local RAM Pixel-Reflex Loop + System-2 Tactical Strategy Slot (`reflex_loop.py`).

Designed for legitimate high-FPS WebGL / 3D topology canvases, interactive animation stress-testing,
and self-developed / single-player / sandbox Canvas game QA where LLM round-trip latency (800-1500ms)
is too slow for frame-level micro-reactions.

Architecture:
  - System 1 (Fast Local Reflex, <15ms/tick, 0 MB ML weights, 0 cloud tokens):
      * `measure_color_bar_ratio`: <1.5ms ROI bar gauge reader (e.g. health/buffer/load bar < threshold -> reflex action).
      * `locate_color_blob_centroid`: <4ms 3x-downsampled RGB color-target tracker -> click/right_click/hover/hotkey.
  - System 2 (Slow Strategy Slot via `LiveSteerChannel` JSONL, <0.3ms poll):
      * Asynchronously updates tactical state (`"advance"` | `"retreat"` | `"hold"`) or hot-aborts mid-flight.
  - Hard Safety & Compliance Guardrails:
      * Checks physical human mouse takeover (`ABORT_HUMAN_TAKEOVER`) and `privacy_masked` on EVERY tick.
      * Hard-blocks attachment to live commercial anti-cheat protected competitive games (`ANTI_CHEAT_DENY_PATTERNS`)
        so users never risk account bans or anti-bot violations.
"""

from __future__ import annotations

import io
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from PIL import Image

from live_steer import LiveSteerChannel
from protocol import FramePacket, flat_image_data

# Strict Compliance Guardrail: refuse to attach to commercial competitive anti-cheat protected titles
ANTI_CHEAT_DENY_PATTERNS: Tuple[str, ...] = (
    r"league\s*of\s*legends",
    r"英雄联盟",
    r"valorant",
    r"无畏契约",
    r"vanguard",
    r"vgtray",
    r"counter-?strike",
    r"\bcs2\b",
    r"apex\s*legends",
    r"fortnite",
    r"pubg",
    r"easyanticheat",
    r"battleye",
)


def check_competitive_anticheat_block(app_name: str, window_title: str) -> Tuple[bool, str]:
    combined = f"{app_name or ''} :: {window_title or ''}"
    for pat in ANTI_CHEAT_DENY_PATTERNS:
        if re.search(pat, combined, re.IGNORECASE):
            return True, f"REFLEX_BLOCKED_COMPETITIVE_ANTICHEAT:{pat}"
    return False, ""


@dataclass
class BarRatioRule:
    rule_id: str
    roi_norm: Tuple[float, float, float, float]  # (x, y, w, h) in [0..1]
    target_rgb: Tuple[int, int, int]
    tolerance: int = 58
    trigger_below: Optional[float] = 0.30
    trigger_above: Optional[float] = None
    action: str = "hotkey"  # "hotkey" | "click" | "right_click" | "set_strategy"
    keys: List[str] = field(default_factory=list)
    click_norm: Optional[Tuple[float, float]] = None
    switch_strategy_to: str = ""
    cooldown_ms: int = 500


@dataclass
class ColorTargetRule:
    rule_id: str
    roi_norm: Tuple[float, float, float, float] = (0.0, 0.0, 1.0, 1.0)
    target_rgb: Tuple[int, int, int] = (220, 45, 45)
    tolerance: int = 50
    min_pixels: int = 6
    active_strategies: Tuple[str, ...] = ("advance",)
    action: str = "right_click"  # "click" | "right_click" | "hover"
    follow_keys: List[str] = field(default_factory=list)
    cooldown_ms: int = 220


def measure_color_bar_ratio(
    frame: FramePacket,
    roi_norm: Sequence[float],
    target_rgb: Sequence[int],
    tolerance: int = 58,
) -> float:
    """Compute `[0.0 .. 1.0]` horizontal fill ratio of a colored meter/bar inside `roi_norm` in `< 1.5 ms`."""
    if not frame.image_bytes or frame.privacy_masked or len(roi_norm) != 4:
        return 0.0
    rx, ry, rw, rh = [float(v) for v in roi_norm]
    tr, tg, tb = int(target_rgb[0]), int(target_rgb[1]), int(target_rgb[2])
    tol = int(tolerance)

    with Image.open(io.BytesIO(frame.image_bytes)) as raw_im:
        rgb = raw_im.convert("RGB")
        fw, fh = rgb.size
        x0 = max(0, min(fw - 2, int(round(rx * fw))))
        y0 = max(0, min(fh - 2, int(round(ry * fh))))
        x1 = max(x0 + 2, min(fw, int(round((rx + rw) * fw))))
        y1 = max(y0 + 2, min(fh, int(round((ry + rh) * fh))))
        sub = rgb.crop((x0, y0, x1, y1))
        sw, sh = sub.size
        px = flat_image_data(sub)

    filled_cols = 0
    for col in range(sw):
        col_hits = 0
        for row in range(0, sh, max(1, sh // 6)):
            r, g, b = px[row * sw + col]
            if abs(r - tr) <= tol and abs(g - tg) <= tol and abs(b - tb) <= tol:
                col_hits += 1
        if col_hits >= 1:
            filled_cols += 1
    return round(filled_cols / float(max(1, sw)), 4)


def locate_color_blob_centroid(
    frame: FramePacket,
    roi_norm: Sequence[float],
    target_rgb: Sequence[int],
    tolerance: int = 50,
    min_pixels: int = 6,
) -> Optional[Tuple[float, float, int]]:
    """Locate centroid `(logical_x, logical_y, hit_count)` of matching RGB target pixels in `< 4 ms`."""
    if not frame.image_bytes or frame.privacy_masked or len(roi_norm) != 4:
        return None
    rx, ry, rw, rh = [float(v) for v in roi_norm]
    tr, tg, tb = int(target_rgb[0]), int(target_rgb[1]), int(target_rgb[2])
    tol = int(tolerance)

    with Image.open(io.BytesIO(frame.image_bytes)) as raw_im:
        rgb = raw_im.convert("RGB")
        fw, fh = rgb.size
        x0 = max(0, min(fw - 4, int(round(rx * fw))))
        y0 = max(0, min(fh - 4, int(round(ry * fh))))
        x1 = max(x0 + 4, min(fw, int(round((rx + rw) * fw))))
        y1 = max(y0 + 4, min(fh, int(round((ry + rh) * fh))))
        sub = rgb.crop((x0, y0, x1, y1))
        cw, ch = sub.size
        step = 3 if max(cw, ch) >= 180 else 1
        if step > 1:
            small = sub.resize((max(4, cw // step), max(4, ch // step)), Image.Resampling.NEAREST)
        else:
            small = sub
        sw, sh = small.size
        px = flat_image_data(small)

    sum_x = 0.0
    sum_y = 0.0
    hits = 0
    for sy in range(sh):
        roff = sy * sw
        for sx in range(sw):
            r, g, b = px[roff + sx]
            if abs(r - tr) <= tol and abs(g - tg) <= tol and abs(b - tb) <= tol:
                sum_x += (sx + 0.5) * step
                sum_y += (sy + 0.5) * step
                hits += 1

    if hits < max(1, int(min_pixels)):
        return None
    fx = x0 + (sum_x / float(hits))
    fy = y0 + (sum_y / float(hits))
    lx, ly = frame.frame_px_to_logical(fx, fy)
    return lx, ly, hits


def _parse_strategy_from_text(text: str) -> Optional[str]:
    low = (text or "").strip().lower()
    if low.startswith("strategy:"):
        return low.split(":", 1)[1].strip()
    if any(k in low for k in ("撤退", "后撤", "防守", "retreat", "defend")):
        return "retreat"
    if any(k in low for k in ("推进", "进攻", "前进", "advance", "attack")):
        return "advance"
    if any(k in low for k in ("原地", "待命", "保持", "hold")):
        return "hold"
    return None


def load_reflex_profile(path: Path) -> Dict[str, Any]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    bar_rules: List[BarRatioRule] = []
    for i, b in enumerate(raw.get("bar_rules") or []):
        cn = tuple(b["click_norm"]) if b.get("click_norm") else None
        bar_rules.append(
            BarRatioRule(
                rule_id=str(b.get("rule_id") or f"BAR-{i+1}"),
                roi_norm=tuple(float(v) for v in b["roi_norm"]),  # type: ignore[arg-type]
                target_rgb=tuple(int(v) for v in b["target_rgb"]),  # type: ignore[arg-type]
                tolerance=int(b.get("tolerance", 58)),
                trigger_below=float(b["trigger_below"]) if b.get("trigger_below") is not None else None,
                trigger_above=float(b["trigger_above"]) if b.get("trigger_above") is not None else None,
                action=str(b.get("action", "hotkey")),
                keys=list(b.get("keys") or []),
                click_norm=cn,  # type: ignore[arg-type]
                switch_strategy_to=str(b.get("switch_strategy_to", "")),
                cooldown_ms=int(b.get("cooldown_ms", 500)),
            )
        )
    target_rules: List[ColorTargetRule] = []
    for j, t in enumerate(raw.get("target_rules") or []):
        target_rules.append(
            ColorTargetRule(
                rule_id=str(t.get("rule_id") or f"TGT-{j+1}"),
                roi_norm=tuple(float(v) for v in (t.get("roi_norm") or [0, 0, 1, 1])),  # type: ignore[arg-type]
                target_rgb=tuple(int(v) for v in t["target_rgb"]),  # type: ignore[arg-type]
                tolerance=int(t.get("tolerance", 50)),
                min_pixels=int(t.get("min_pixels", 6)),
                active_strategies=tuple(t.get("active_strategies") or ["advance"]),
                action=str(t.get("action", "right_click")),
                follow_keys=list(t.get("follow_keys") or []),
                cooldown_ms=int(t.get("cooldown_ms", 220)),
            )
        )
    return {
        "meta": raw,
        "initial_strategy": str(raw.get("initial_strategy") or "advance"),
        "bar_rules": bar_rules,
        "target_rules": target_rules,
    }


def run_reflex_loop(
    *,
    driver: Any,
    bar_rules: Sequence[BarRatioRule],
    target_rules: Sequence[ColorTargetRule],
    app_name: Optional[str] = None,
    initial_strategy: str = "advance",
    target_hz: float = 25.0,
    max_ticks: int = 60,
    max_duration_sec: float = 10.0,
    steer_channel: Optional[LiveSteerChannel] = None,
) -> Dict[str, Any]:
    """Run bounded System-1 local pixel-reflex loop with System-2 live strategy hot-swap."""
    win_state = driver.read_pointer_and_active_window()
    blocked_ac, ac_reason = check_competitive_anticheat_block(app_name or win_state.active_app, win_state.active_title)
    if blocked_ac:
        return {
            "status": "BLOCKED_COMPLIANCE",
            "reason": ac_reason,
            "ticks_completed": 0,
            "triggered_events": [],
        }

    strategy = initial_strategy
    tick_interval = 1.0 / max(1.0, min(60.0, float(target_hz)))
    cooldown_until: Dict[str, float] = {}
    tick_latencies_ms: List[float] = []
    events: List[Dict[str, Any]] = []
    strategy_history: List[str] = [strategy]
    t_loop0 = time.perf_counter()
    stop_reason = "completed_bounded_ticks"

    for tick_idx in range(1, max_ticks + 1):
        if (time.perf_counter() - t_loop0) >= max_duration_sec:
            stop_reason = "max_duration_reached"
            break
        t0 = time.perf_counter()

        # 0. Poll System-2 Slow Commander / Voice Barge-In (<0.3ms)
        if steer_channel is not None:
            directive = steer_channel.poll()
            if directive is not None and directive.command != "continue":
                if directive.command in ("abort", "pause"):
                    stop_reason = f"LIVE_STEER_{directive.command.upper()}:{directive.raw_text}"
                    break
                new_strat = _parse_strategy_from_text(directive.new_goal or directive.raw_text)
                if new_strat and new_strat != strategy:
                    strategy = new_strat
                    strategy_history.append(strategy)

        # 1. Hardware mouse takeover check (<2ms)
        took_over, tk_reason = driver.check_human_takeover()
        if took_over:
            stop_reason = f"ABORT_HUMAN_TAKEOVER:{tk_reason}"
            break

        # 2. RAM frame capture (0 disk writes)
        frame: FramePacket = driver.capture_frame(app_name=app_name)
        if frame.privacy_masked:
            stop_reason = f"PRIVACY_MASKED:{frame.mask_reason}"
            break

        now_ms_f = time.perf_counter() * 1000.0

        # 3. Evaluate BarRatioRules (protective/threshold reflexes take priority)
        for br in bar_rules:
            if now_ms_f < cooldown_until.get(br.rule_id, 0.0):
                continue
            ratio = measure_color_bar_ratio(frame, br.roi_norm, br.target_rgb, tolerance=br.tolerance)
            fired = (br.trigger_below is not None and ratio < br.trigger_below) or (
                br.trigger_above is not None and ratio > br.trigger_above
            )
            if not fired:
                continue
            cooldown_until[br.rule_id] = now_ms_f + float(br.cooldown_ms)
            if br.switch_strategy_to and br.switch_strategy_to != strategy:
                strategy = br.switch_strategy_to
                strategy_history.append(strategy)
            if br.action == "hotkey" and br.keys:
                driver.send_hotkey(br.keys)
            elif br.action in ("click", "right_click") and br.click_norm:
                lx, ly = frame.window_norm_to_logical(br.click_norm[0], br.click_norm[1])
                driver.inject_click(lx, ly, button="right" if br.action == "right_click" else "left", click_count=1)
            events.append({"tick": tick_idx, "rule_id": br.rule_id, "bar_ratio": ratio, "action": br.action, "strategy": strategy})

        # 4. Evaluate ColorTargetRules gated by active System-2 strategy
        for tr in target_rules:
            if strategy not in tr.active_strategies:
                continue
            if now_ms_f < cooldown_until.get(tr.rule_id, 0.0):
                continue
            blob = locate_color_blob_centroid(frame, tr.roi_norm, tr.target_rgb, tolerance=tr.tolerance, min_pixels=tr.min_pixels)
            if blob is None:
                continue
            lx, ly, hits = blob
            cooldown_until[tr.rule_id] = now_ms_f + float(tr.cooldown_ms)
            if tr.action == "hover" and hasattr(driver, "inject_hover"):
                driver.inject_hover(lx, ly)
            elif tr.action in ("click", "right_click"):
                driver.inject_click(lx, ly, button="right" if tr.action == "right_click" else "left", click_count=1)
            if tr.follow_keys:
                driver.send_hotkey(tr.follow_keys)
            events.append({"tick": tick_idx, "rule_id": tr.rule_id, "xy": [lx, ly], "hits": hits, "action": tr.action, "strategy": strategy})

        elapsed_s = time.perf_counter() - t0
        tick_latencies_ms.append(round(elapsed_s * 1000.0, 2))
        sleep_rem = tick_interval - elapsed_s
        if sleep_rem > 0.001:
            time.sleep(sleep_rem)

    total_s = max(0.001, time.perf_counter() - t_loop0)
    sorted_lat = sorted(tick_latencies_ms)
    med_ms = sorted_lat[len(sorted_lat) // 2] if sorted_lat else 0.0
    return {
        "status": "REVIEW" if ("ABORT_" in stop_reason or "PRIVACY_" in stop_reason) else "PASS",
        "stop_reason": stop_reason,
        "ticks_completed": len(tick_latencies_ms),
        "median_tick_compute_ms": med_ms,
        "achieved_hz": round(len(tick_latencies_ms) / total_s, 1),
        "final_strategy": strategy,
        "strategy_history": strategy_history,
        "triggered_event_count": len(events),
        "triggered_events": events[:25],
    }
