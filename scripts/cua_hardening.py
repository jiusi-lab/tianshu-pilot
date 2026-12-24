#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CUA Precision, Token-Efficiency & Safety Hardening (`cua_hardening.py`, v1.0.0).

Implements 6 lightweight, zero-dependency, 0-extra-RAM mechanisms inspired by production
Computer Use architectures while preserving Tianshu's 8 GB M2 ceiling and QA-1..QA-4 auditability:

  1. `AXTreeDiffTracker`      — Incremental Accessibility Tree diff (`~ID` / `+ID` / `-ID`) with
                                `value_writable`, `selection_writable`, `has_unreadable_elements`,
                                and `truncated` metadata (cuts multi-round VLM prompt tokens 40-70%).
  2. `WindowGeometryGuard`    — Pre-dispatch `WINDOW_CHANGED` (resize rejects stale coordinates; pure
     & `WindowActivityWatch`    translation preserves them), `WINDOW_OBSCURED` foreground check, and
                                30 s per-window human-edit reminder tokens.
  3. `AppConsentStore`        — Persistent per-app Bundle-ID (or canonical path) consent ledger
                                (`always_allow` / `always_deny` / `session_allow` / `session_deny`).
  4. `InputGapPolicy`         — Split per-action HID quiet-gap (`keyboard`-only for show/activate vs
                                `all` HID for foreground system clicks) with `USER_ACTIVE` diagnostics.
  5. `HeldInputsTracker`      — Thread-safe LIFO ledger guaranteeing reverse-order release of held
                                modifier keys & mouse buttons on error, cancel, or abort.
  6. `compute_utf16_selection_range` & clipboard guard helpers — Surgical UTF-16 `AXSelectedTextRange`
                                targeting (`select` / `before` / `after` with context disambiguation)
                                and `PASTE_NOT_CONSUMED` / concurrent-copy-safe clipboard restore.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple


# --------------------------------------------------------------------------- #
# 1. Incremental Accessibility Tree Diff (`AXTreeDiffTracker`)
# --------------------------------------------------------------------------- #

def _node_compact_line(
    nd: Dict[str, Any],
    *,
    logical_origin_x: float = 0.0,
    logical_origin_y: float = 0.0,
    logical_w: float = 1280.0,
    logical_h: float = 800.0,
) -> str:
    """Format one normalized UI node as ultra-compact pipe line with writability & focus tags."""
    r_s = str(nd.get("role") or "")
    n_s = str(nd.get("name") or "").replace("\n", " ").strip()
    pt_s = ""
    if "norm_1000" in nd and isinstance(nd["norm_1000"], (list, tuple)) and len(nd["norm_1000"]) == 2:
        pt_s = f"@{int(nd['norm_1000'][0])},{int(nd['norm_1000'][1])}"
    else:
        b = nd.get("bounds")
        if isinstance(b, (list, tuple)) and len(b) == 4:
            lw = max(1.0, float(logical_w))
            lh = max(1.0, float(logical_h))
            cx = float(b[0]) + float(b[2]) * 0.5
            cy = float(b[1]) + float(b[3]) * 0.5
            nx = int(round(max(0.0, min(1000.0, ((cx - logical_origin_x) / lw) * 1000.0))))
            ny = int(round(max(0.0, min(1000.0, ((cy - logical_origin_y) / lh) * 1000.0))))
            pt_s = f"@{nx},{ny}"
    flags: List[str] = []
    if nd.get("focused"):
        flags.append("*")
    if nd.get("enabled") is False:
        flags.append("dis")
    if nd.get("value_writable") is True:
        flags.append("w")
    elif nd.get("value_writable") is False and r_s in ("textfield", "searchfield", "textarea", "combobox"):
        flags.append("ro")
    if nd.get("selection_writable") is True:
        flags.append("sel")
    flag_s = f"[{','.join(flags)}]" if flags else ""
    val_prev = str(nd.get("value_preview") or "").replace("\n", " ").strip()[:40]
    val_s = f"={val_prev}" if val_prev and r_s != "password" else ""
    return f"{r_s}|{n_s}{pt_s}{flag_s}{val_s}"


class AXTreeDiffTracker:
    """Computes compact baseline + incremental diffs across consecutive AX tree observations."""

    def __init__(self) -> None:
        self._last_scope: str = ""
        self._last_map: Dict[str, str] = {}
        self._last_order: List[str] = []

    def reset(self) -> None:
        self._last_scope = ""
        self._last_map = {}
        self._last_order = []

    def format_observation(
        self,
        nodes: Sequence[Dict[str, Any]],
        *,
        scope_key: str = "",
        show_diff: bool = True,
        logical_origin_x: float = 0.0,
        logical_origin_y: float = 0.0,
        logical_w: float = 1280.0,
        logical_h: float = 800.0,
        limit: int = 48,
        has_unreadable_elements: bool = False,
        truncated: bool = False,
    ) -> Dict[str, Any]:
        """Return baseline full text on first call (or scope change), else compact `~ID / +ID / -ID` diff."""
        cur_order: List[str] = []
        cur_map: Dict[str, str] = {}
        full_lines: List[str] = []
        for idx, nd in enumerate(list(nodes)[:limit]):
            if not isinstance(nd, dict):
                continue
            nid = str(nd.get("id") or nd.get("node_id") or f"n{idx + 1}")
            line = _node_compact_line(
                nd,
                logical_origin_x=logical_origin_x,
                logical_origin_y=logical_origin_y,
                logical_w=logical_w,
                logical_h=logical_h,
            )
            cur_order.append(nid)
            cur_map[nid] = line
            full_lines.append(f"{nid}:{line}")

        meta_notes: List[str] = []
        if has_unreadable_elements:
            meta_notes.append("has_unreadable_elements=true")
        if truncated:
            meta_notes.append("truncated=true")
        meta_hdr = ("[" + " ".join(meta_notes) + "]\n") if meta_notes else ""
        full_text = meta_hdr + ("\n".join(full_lines) if full_lines else "(empty)")

        can_diff = bool(show_diff and self._last_map and scope_key == self._last_scope)
        if not can_diff:
            self._last_scope = scope_key
            self._last_map = cur_map
            self._last_order = cur_order
            return {
                "is_diff": False,
                "text": full_text,
                "full_chars": len(full_text),
                "diff_chars": len(full_text),
                "token_saved_pct": 0.0,
                "added": len(cur_order),
                "changed": 0,
                "removed": 0,
                "has_unreadable_elements": bool(has_unreadable_elements),
                "truncated": bool(truncated),
            }

        added_lines: List[str] = []
        changed_lines: List[str] = []
        for nid in cur_order:
            line = cur_map[nid]
            prev = self._last_map.get(nid)
            if prev is None:
                added_lines.append(f"+{nid}:{line}")
            elif prev != line:
                changed_lines.append(f"~{nid}:{line}")
        removed_ids = [nid for nid in self._last_order if nid not in cur_map]

        diff_parts: List[str] = []
        if meta_notes:
            diff_parts.append("[" + " ".join(meta_notes) + "]")
        diff_parts.extend(changed_lines)
        diff_parts.extend(added_lines)
        if removed_ids:
            diff_parts.append("-" + ",".join(removed_ids[:24]) + (f" (+{len(removed_ids) - 24} more)" if len(removed_ids) > 24 else ""))
        diff_text = "\n".join(diff_parts) if diff_parts else "(no_ax_changes)"

        # If diff isn't meaningfully smaller than full text (e.g. full page navigation), emit fresh baseline!
        use_diff = len(diff_text) < int(len(full_text) * 0.85) or not (added_lines or changed_lines or removed_ids)
        self._last_scope = scope_key
        self._last_map = cur_map
        self._last_order = cur_order

        chosen_text = diff_text if use_diff else full_text
        saved_pct = round(max(0.0, (1.0 - len(chosen_text) / max(1, len(full_text))) * 100.0), 1)
        return {
            "is_diff": use_diff,
            "text": chosen_text,
            "full_chars": len(full_text),
            "diff_chars": len(chosen_text),
            "token_saved_pct": saved_pct,
            "added": len(added_lines),
            "changed": len(changed_lines),
            "removed": len(removed_ids),
            "has_unreadable_elements": bool(has_unreadable_elements),
            "truncated": bool(truncated),
        }


# --------------------------------------------------------------------------- #
# 2. Pre-Dispatch Window Geometry Guard & Per-Window Human Activity Watch
# --------------------------------------------------------------------------- #

@dataclass
class WindowSnapshotGeom:
    window_id: str
    pid: int
    width: float
    height: float
    origin_x: float
    origin_y: float
    observed_at: float


class WindowGeometryGuard:
    """Validates window dimensions (`WINDOW_CHANGED`) and foreground occlusion (`WINDOW_OBSCURED`).

    Pure window translation (x/y move) keeps window-relative coordinates valid; resizing width or
    height beyond `size_tolerance_px` rejects stale coordinates fail-closed before any click fires.
    """

    def __init__(self, size_tolerance_px: float = 4.0) -> None:
        self.size_tolerance_px = max(1.0, float(size_tolerance_px))
        self._snapshots: Dict[str, WindowSnapshotGeom] = {}

    def record(self, window_id: str, pid: int, bounds: Tuple[float, float, float, float]) -> None:
        wid = str(window_id or "").strip()
        if not wid:
            return
        x, y, w, h = bounds
        if w <= 1.0 or h <= 1.0:
            return
        self._snapshots[wid] = WindowSnapshotGeom(
            window_id=wid,
            pid=int(pid or 0),
            width=float(w),
            height=float(h),
            origin_x=float(x),
            origin_y=float(y),
            observed_at=time.monotonic(),
        )

    def check_unchanged(
        self,
        window_id: str,
        current_bounds: Tuple[float, float, float, float],
    ) -> Tuple[bool, str]:
        """Return `(ok, reason)`. Fails closed with `WINDOW_CHANGED` when width/height drifted."""
        wid = str(window_id or "").strip()
        snap = self._snapshots.get(wid)
        if snap is None:
            return True, "no_baseline"
        _, _, cur_w, cur_h = current_bounds
        if cur_w <= 1.0 or cur_h <= 1.0:
            return False, f"WINDOW_CHANGED: 目标窗口 {wid} 已最小化或不可见 ({cur_w:.0f}x{cur_h:.0f})"
        dw = abs(float(cur_w) - snap.width)
        dh = abs(float(cur_h) - snap.height)
        if dw > self.size_tolerance_px or dh > self.size_tolerance_px:
            return False, (
                f"WINDOW_CHANGED: 窗口尺寸由 {snap.width:.0f}x{snap.height:.0f} 变为 "
                f"{cur_w:.0f}x{cur_h:.0f}，已拒绝旧坐标点击，需重新观测"
            )
        return True, "ok"

    @staticmethod
    def check_point_obscured(
        lx: float,
        ly: float,
        target_window_id: str,
        target_pid: int,
        front_to_back_windows: Sequence[Dict[str, Any]],
        *,
        ignore_owner_names: Sequence[str] = ("OmniPilot", "OmniJarvisHUD", "Window Server", "Dock"),
    ) -> Tuple[bool, str]:
        """Check whether any other-PID opaque window sits in FRONT of `target_window_id` at `(lx, ly)`."""
        t_wid = str(target_window_id or "").strip()
        if not t_wid:
            return False, ""
        ignore_set = {s.lower() for s in ignore_owner_names}
        for w in front_to_back_windows:
            wid = str(w.get("window_id") or w.get("kCGWindowNumber") or "").strip()
            if wid == t_wid:
                return False, ""
            pid = int(w.get("pid") or w.get("kCGWindowOwnerPID") or 0)
            if pid == int(target_pid or 0):
                continue
            owner = str(w.get("app_name") or w.get("kCGWindowOwnerName") or "").strip()
            if owner.lower() in ignore_set:
                continue
            alpha = float(w.get("alpha", w.get("kCGWindowAlpha", 1.0)))
            if alpha <= 0.05:
                continue
            layer = int(w.get("layer", w.get("kCGWindowLayer", 0)))
            if layer < 0 or layer > 110:
                continue
            b = w.get("bounds")
            if isinstance(b, (list, tuple)) and len(b) == 4:
                ox, oy, ow, oh = float(b[0]), float(b[1]), float(b[2]), float(b[3])
            else:
                bd = w.get("kCGWindowBounds") or {}
                ox = float(bd.get("X", 0.0))
                oy = float(bd.get("Y", 0.0))
                ow = float(bd.get("Width", 0.0))
                oh = float(bd.get("Height", 0.0))
            if ow <= 1.0 or oh <= 1.0:
                continue
            if ox <= lx <= (ox + ow) and oy <= ly <= (oy + oh):
                return True, f"WINDOW_OBSCURED: 目标点 ({lx:.0f},{ly:.0f}) 被前置窗口「{owner or wid}」遮挡，已取消点击"
        return False, ""


class WindowActivityWatch:
    """Tracks 30 s per-window activity tokens so concurrent human edits surface a 1-line LLM reminder."""

    def __init__(self, ttl_sec: float = 30.0) -> None:
        self.ttl_sec = max(1.0, float(ttl_sec))
        self._lock = threading.Lock()
        self._tokens: Dict[str, float] = {}
        self._events: Dict[Tuple[str, str], float] = {}

    def arm(self, window_id: str, now_ts: Optional[float] = None) -> None:
        wid = str(window_id or "").strip()
        if not wid:
            return
        now = time.monotonic() if now_ts is None else float(now_ts)
        with self._lock:
            self._tokens[wid] = now + self.ttl_sec

    def record_external_activity(self, window_id: str, source: str = "human_input", now_ts: Optional[float] = None) -> bool:
        """Consume armed watch token on first external user click/key in that window. Returns True if hit."""
        wid = str(window_id or "").strip()
        if not wid:
            return False
        now = time.monotonic() if now_ts is None else float(now_ts)
        with self._lock:
            exp = self._tokens.get(wid)
            if exp is None or now > exp:
                self._tokens.pop(wid, None)
                return False
            self._tokens.pop(wid, None)
            self._events[(wid, str(source or "human_input"))] = now
            return True

    def drain_reminders(self) -> List[str]:
        """Drain deduplicated concise human-activity reminders before the next LLM planning round."""
        with self._lock:
            if not self._events:
                return []
            items = sorted(self._events.keys())
            self._events.clear()
        return [
            f"[USER_ACTIVITY_REMINDER] 检测到用户在窗口 {wid} 中进行了外部操作（{src}），请先观察最新界面再决定是否继续，切勿覆盖用户刚编辑的内容。"
            for wid, src in items
        ]


# --------------------------------------------------------------------------- #
# 3. Per-App Bundle-ID Permission Policy (`AppConsentStore`)
# --------------------------------------------------------------------------- #

DEFAULT_SENSITIVE_BUNDLE_IDS = frozenset({
    "com.apple.keychainaccess",
    "com.apple.systempreferences",
    "com.apple.systemsettings",
    "com.tencent.xinwechat",
    "com.tencent.weworkmac",
    "com.alibaba.dingtalkmac",
    "com.electron.lark",
    "com.apple.mail",
    "com.foxmail.mac",
})


class AppConsentStore:
    """Persistent per-app Bundle-ID (or canonical path) consent ledger (`0600` JSON + session grants)."""

    def __init__(self, store_path: Optional[Path] = None) -> None:
        self.store_path = (
            Path(store_path)
            if store_path is not None
            else (Path.home() / ".config" / "omni-ui-pilot" / "app_consent.json")
        )
        self._lock = threading.Lock()
        self._session_grants: Dict[str, str] = {}

    @staticmethod
    def normalize_app_key(bundle_id: str = "", exec_path: str = "", app_name: str = "") -> str:
        bid = (bundle_id or "").strip()
        if bid:
            return f"bundle:{bid}"
        ep = (exec_path or "").strip()
        if ep:
            return f"path:{os.path.realpath(ep)}"
        nm = (app_name or "").strip().lower()
        return f"name:{nm}" if nm else ""

    def _load_persistent(self) -> Dict[str, Dict[str, Any]]:
        if not self.store_path.is_file():
            return {}
        try:
            raw = json.loads(self.store_path.read_text(encoding="utf-8"))
            apps = raw.get("apps") if isinstance(raw, dict) else {}
            return dict(apps) if isinstance(apps, dict) else {}
        except Exception:
            return {}

    def _save_persistent(self, apps: Dict[str, Dict[str, Any]]) -> None:
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "updated_at": round(time.time(), 2), "apps": apps}
        tmp = self.store_path.with_name(f".{self.store_path.name}.tmp.{os.getpid()}")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(self.store_path)

    def set_decision(
        self,
        *,
        decision: str,
        bundle_id: str = "",
        exec_path: str = "",
        app_name: str = "",
    ) -> Dict[str, Any]:
        dec = (decision or "").strip().lower()
        if dec not in ("always_allow", "always_deny", "session_allow", "session_deny"):
            raise ValueError(f"Unsupported consent decision: {decision}")
        key = self.normalize_app_key(bundle_id=bundle_id, exec_path=exec_path, app_name=app_name)
        if not key:
            raise ValueError("App identity (bundle_id, exec_path, or app_name) is required")
        with self._lock:
            if dec in ("session_allow", "session_deny"):
                self._session_grants[key] = dec
            else:
                apps = self._load_persistent()
                apps[key] = {
                    "decision": dec,
                    "bundle_id": bundle_id.strip(),
                    "app_name": app_name.strip(),
                    "updated_at": round(time.time(), 2),
                }
                self._save_persistent(apps)
                self._session_grants.pop(key, None)
        return {"ok": True, "key": key, "decision": dec}

    def revoke(self, *, bundle_id: str = "", exec_path: str = "", app_name: str = "", key: str = "") -> Dict[str, Any]:
        target_key = key.strip() or self.normalize_app_key(bundle_id=bundle_id, exec_path=exec_path, app_name=app_name)
        with self._lock:
            removed_session = self._session_grants.pop(target_key, None) is not None
            apps = self._load_persistent()
            removed_persist = apps.pop(target_key, None) is not None
            if removed_persist:
                self._save_persistent(apps)
        return {"ok": True, "key": target_key, "removed": bool(removed_session or removed_persist)}

    def list_decisions(self) -> Dict[str, Any]:
        with self._lock:
            persisted = self._load_persistent()
            session_copy = dict(self._session_grants)
        return {"ok": True, "store_path": str(self.store_path), "persistent": persisted, "session": session_copy}

    def evaluate(
        self,
        *,
        bundle_id: str = "",
        exec_path: str = "",
        app_name: str = "",
        permission_mode: str = "standard",
    ) -> Dict[str, Any]:
        """Evaluate effective consent for an app. Priority: always_deny > always_allow > session > sensitive default."""
        key = self.normalize_app_key(bundle_id=bundle_id, exec_path=exec_path, app_name=app_name)
        alt_name_key = self.normalize_app_key(app_name=app_name) if app_name else ""
        with self._lock:
            apps = self._load_persistent()
            rec = apps.get(key) or (apps.get(alt_name_key) if alt_name_key else None)
            sess = self._session_grants.get(key) or (self._session_grants.get(alt_name_key) if alt_name_key else None)

        if rec and rec.get("decision") == "always_deny":
            return {"allowed": False, "policy": "always_deny", "require_confirm": False, "key": key, "reason": f"APP_CONSENT_DENIED: 应用「{app_name or bundle_id}」已被设为始终拒绝"}
        if rec and rec.get("decision") == "always_allow":
            return {"allowed": True, "policy": "always_allow", "require_confirm": False, "key": key, "reason": "app_always_allowed"}
        if sess == "session_deny":
            return {"allowed": False, "policy": "session_deny", "require_confirm": False, "key": key, "reason": f"APP_CONSENT_DENIED: 应用「{app_name or bundle_id}」在本会话被拒绝"}
        if sess == "session_allow":
            return {"allowed": True, "policy": "session_allow", "require_confirm": False, "key": key, "reason": "app_session_allowed"}

        bid_low = (bundle_id or "").strip().lower()
        if bid_low in DEFAULT_SENSITIVE_BUNDLE_IDS and (permission_mode or "standard").strip().lower() == "standard":
            return {
                "allowed": True,
                "policy": "sensitive_default_guard",
                "require_confirm": True,
                "key": key,
                "reason": f"高敏感应用 ({bid_low}) 未在白名单中，涉及写入/发送需确认",
            }
        return {"allowed": True, "policy": "default_allow", "require_confirm": False, "key": key, "reason": "default_allow"}


# --------------------------------------------------------------------------- #
# 4. Split Per-Action InputGap Policy (`InputGapPolicy`)
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class InputGapSpec:
    quiet_for_sec: float
    max_wait_sec: float
    events: str  # "keyboard" | "all"


DEFAULT_INPUT_GAPS: Dict[str, InputGapSpec] = {
    "show": InputGapSpec(quiet_for_sec=0.5, max_wait_sec=2.0, events="keyboard"),
    "activate": InputGapSpec(quiet_for_sec=1.0, max_wait_sec=4.0, events="keyboard"),
    "system_input": InputGapSpec(quiet_for_sec=0.5, max_wait_sec=1.0, events="all"),
}


def compute_idle_for_scope(hid_info: Dict[str, float], events_scope: str) -> float:
    """Return effective idle seconds for `events='keyboard'` vs `events='all'`."""
    scope = (events_scope or "all").strip().lower()
    if scope == "keyboard":
        kb_keys = [k for k in ("key_down", "key_up", "flags_changed") if k in hid_info]
        if kb_keys:
            return min(float(hid_info[k]) for k in kb_keys)
        return float(hid_info.get("key_down", hid_info.get("min_idle_sec", 999.0)))
    return float(hid_info.get("min_idle_sec", 999.0))


def wait_for_split_input_gap(
    read_hid_fn: Callable[[], Dict[str, float]],
    *,
    action_kind: str = "system_input",
    spec_override: Optional[InputGapSpec] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    """Wait for action-specific quiet gap (`keyboard` vs `all`); raises clear `USER_ACTIVE` error if busy."""
    spec = spec_override or DEFAULT_INPUT_GAPS.get(action_kind, DEFAULT_INPUT_GAPS["system_input"])
    info = read_hid_fn()
    idle = compute_idle_for_scope(info, spec.events)
    if spec.quiet_for_sec <= 0.0 or idle >= spec.quiet_for_sec:
        return {"ok": True, "action_kind": action_kind, "events": spec.events, "idle_sec": idle, "hid": info}
    deadline = time.monotonic() + max(0.0, spec.max_wait_sec)
    while time.monotonic() < deadline:
        rem = deadline - time.monotonic()
        if rem <= 0:
            break
        sleep_fn(min(0.06, rem))
        info = read_hid_fn()
        idle = compute_idle_for_scope(info, spec.events)
        if idle >= spec.quiet_for_sec:
            return {"ok": True, "action_kind": action_kind, "events": spec.events, "idle_sec": idle, "hid": info}
    raise RuntimeError(
        f"USER_ACTIVE: {action_kind} ({spec.events} quiet={spec.quiet_for_sec:.2f}s) "
        f"deferred (idle={idle:.2f}s, key={info.get('key_down', 0.0):.2f}s, mouse={info.get('mouse_move', 0.0):.2f}s)"
    )


# --------------------------------------------------------------------------- #
# 5. HeldInputs LIFO Ledger (`HeldInputsTracker`)
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class HeldInputRecord:
    kind: str  # "key" | "mouse"
    code: str  # key name / modifier / mouse button ("left"|"right"|"middle")
    target: str = ""
    acquired_at: float = field(default_factory=time.monotonic)


class HeldInputsTracker:
    """Tracks held keys/mouse buttons and releases them in strict LIFO order on error/cancel/exit."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stack: List[HeldInputRecord] = []

    def mark_down(self, kind: str, code: str, target: str = "") -> HeldInputRecord:
        rec = HeldInputRecord(kind=str(kind), code=str(code), target=str(target))
        with self._lock:
            self._stack.append(rec)
        return rec

    def mark_up(self, kind: str, code: str) -> bool:
        with self._lock:
            for idx in range(len(self._stack) - 1, -1, -1):
                if self._stack[idx].kind == kind and self._stack[idx].code == code:
                    self._stack.pop(idx)
                    return True
        return False

    def snapshot(self) -> List[HeldInputRecord]:
        with self._lock:
            return list(self._stack)

    def release_all(self, release_fn: Callable[[HeldInputRecord], None]) -> Tuple[List[HeldInputRecord], List[str]]:
        """Release all remaining held inputs in reverse (LIFO) order. Returns `(released, errors)`."""
        with self._lock:
            pending = list(reversed(self._stack))
            self._stack.clear()
        released: List[HeldInputRecord] = []
        errors: List[str] = []
        for rec in pending:
            try:
                release_fn(rec)
                released.append(rec)
            except Exception as exc:
                errors.append(f"{rec.kind}:{rec.code}:{type(exc).__name__}:{str(exc)[:80]}")
        return released, errors


# --------------------------------------------------------------------------- #
# 6. Surgical UTF-16 Text Selection (`AXSelectedTextRange`) & Clipboard Helpers
# --------------------------------------------------------------------------- #

def _utf16_len(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def compute_utf16_selection_range(
    full_text: str,
    target_text: str,
    *,
    mode: str = "select",
    before_context: str = "",
    after_context: str = "",
) -> Tuple[Optional[Tuple[int, int]], str]:
    """Resolve exact UTF-16 `(location, length)` for `AXSelectedTextRange`.

    Fails closed when `target_text` is missing or ambiguous (multiple matches without sufficient
    `before_context` / `after_context`) so surgical edits never corrupt the wrong occurrence.
    """
    src = str(full_text or "")
    needle = str(target_text or "")
    eff_mode = (mode or "select").strip().lower()
    if eff_mode not in ("select", "before", "after"):
        return None, f"SELECT_TEXT_INVALID_MODE:{eff_mode}"
    if not needle:
        return None, "SELECT_TEXT_EMPTY_TARGET"

    matches: List[int] = []
    start = 0
    while True:
        idx = src.find(needle, start)
        if idx < 0:
            break
        matches.append(idx)
        start = idx + 1

    if not matches:
        return None, f"SELECT_TEXT_NOT_FOUND:{needle[:40]}"

    if before_context or after_context:
        filtered: List[int] = []
        for pos in matches:
            ok_before = (not before_context) or src[:pos].endswith(before_context)
            ok_after = (not after_context) or src[pos + len(needle) :].startswith(after_context)
            if ok_before and ok_after:
                filtered.append(pos)
        matches = filtered

    if not matches:
        return None, "SELECT_TEXT_CONTEXT_MISMATCH"
    if len(matches) > 1:
        return None, f"SELECT_TEXT_AMBIGUOUS:matched_{len(matches)}_occurrences"

    char_pos = matches[0]
    u16_loc = _utf16_len(src[:char_pos])
    u16_len = _utf16_len(needle)
    if eff_mode == "before":
        return (u16_loc, 0), "ok"
    if eff_mode == "after":
        return (u16_loc + u16_len, 0), "ok"
    return (u16_loc, u16_len), "ok"


def should_restore_clipboard(
    change_count_after_write: int,
    change_count_before_restore: int,
) -> bool:
    """Restore original clipboard ONLY if the user did not perform a newer copy during the paste."""
    return int(change_count_before_restore) == int(change_count_after_write)
