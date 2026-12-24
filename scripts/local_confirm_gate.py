#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unforgeable Local Human-Confirm Gate (`local_confirm_gate.py`, v1.0.0).

Security invariant (preventing external MCP clients or prompt-injected agents from self-approving
high-risk desktop or remote actions):
  1. `sanitize_untrusted_mcp_args`: strips any spoofed safety-bypass keys (`no_jev`, `bypass_safety_gate`,
     `_local_confirm_token`, `local_confirm_grant`, `human_authorized_actions`, `allow_test_mutations`)
     supplied over MCP JSON-RPC.
  2. `request_local_human_confirmation`: when enabled in an interactive desktop session, displays a
     native OS confirmation dialog with `"拒绝 (默认)"` as default button and a bounded timeout
     (default 20s). Timeout, cancel, Enter key, headless CI, or errors ALWAYS fail closed (`DENY`).
  3. Process-private HMAC single-use grant: approval is cryptographically bound to
     `(action, target_label, app_name, window_title, expires_at)` using a process-ephemeral key that
     is NEVER serialized over MCP, and each grant is consumed on first verification.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

# Ephemeral per-process secret — NEVER printed, logged, or transmitted over MCP/IPC.
_PROCESS_SECRET = os.urandom(32)
_GRANT_LOCK = threading.Lock()
_CONSUMED_NONCES: Dict[str, float] = {}

# Untrusted keys that external MCP callers must NEVER be able to inject to weaken safety gates.
FORBIDDEN_UNTRUSTED_MCP_KEYS = frozenset({
    "no_jev",
    "disable_jev",
    "bypass_safety_gate",
    "skip_safety_gate",
    "local_confirm_token",
    "_local_confirm_token",
    "local_confirm_grant",
    "human_authorized_actions",
    "allow_test_mutations",
    "local_confirm_approved",
})


@dataclass
class LocalConfirmResult:
    approved: bool
    reason: str
    grant_id: str = ""
    latency_ms: float = 0.0
    channel: str = "fail_closed"


def sanitize_untrusted_mcp_args(raw_args: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    """Strip any safety-bypass / spoofed-approval keys from untrusted MCP tool arguments."""
    cleaned: Dict[str, Any] = {}
    stripped: List[str] = []
    for k, v in (raw_args or {}).items():
        if str(k).strip().lower() in FORBIDDEN_UNTRUSTED_MCP_KEYS:
            stripped.append(str(k))
            continue
        cleaned[k] = v
    return cleaned, stripped


def is_local_confirm_enabled() -> bool:
    """Return True when interactive local human confirmation is explicitly opted in on this host."""
    return os.environ.get("OMNI_MCP_LOCAL_CONFIRM", "").strip().lower() in ("1", "true", "yes", "on")


def _compute_grant_mac(nonce: str, action: str, target_label: str, app_name: str, window_title: str, expires_at: int) -> str:
    payload = f"{nonce}|{action}|{target_label}|{app_name}|{window_title}|{expires_at}".encode("utf-8")
    return hmac.new(_PROCESS_SECRET, payload, hashlib.sha256).hexdigest()


def _issue_single_use_grant(action: str, target_label: str, app_name: str, window_title: str, ttl_sec: int = 30) -> Tuple[str, int, str]:
    nonce = os.urandom(12).hex()
    expires_at = int(time.time()) + max(5, min(60, int(ttl_sec)))
    mac = _compute_grant_mac(nonce, action, target_label, app_name, window_title, expires_at)
    return nonce, expires_at, mac


def verify_and_consume_local_grant(
    *,
    nonce: str,
    expires_at: int,
    mac: str,
    action: str,
    target_label: str,
    app_name: str,
    window_title: str,
) -> bool:
    """Verify and atomically consume a single-use local confirmation grant. Fails closed on replay/expiry/mismatch."""
    if not nonce or not mac or int(time.time()) > int(expires_at):
        return False
    expected = _compute_grant_mac(nonce, action, target_label, app_name, window_title, int(expires_at))
    if not hmac.compare_digest(expected, str(mac)):
        return False
    now = time.time()
    with _GRANT_LOCK:
        # Prune expired entries
        stale = [k for k, exp in _CONSUMED_NONCES.items() if exp < now]
        for k in stale:
            _CONSUMED_NONCES.pop(k, None)
        if nonce in _CONSUMED_NONCES:
            return False
        _CONSUMED_NONCES[nonce] = float(expires_at)
    return True


def _is_headless_or_ci_env() -> bool:
    if os.environ.get("OMNI_LOCAL_CONFIRM_HEADLESS", "").strip().lower() in ("1", "true", "yes"):
        return True
    if os.environ.get("CI", "").strip().lower() in ("1", "true", "yes"):
        return True
    if sys.platform == "darwin":
        return False
    return not bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _native_macos_confirm_prompt(title: str, message: str, timeout_sec: int = 20) -> Tuple[bool, str]:
    """Show a native macOS modal confirm dialog defaulting to DENY on Enter/Cancel/Timeout."""
    safe_title = title.replace("\\", "\\\\").replace('"', "'")[:80]
    safe_msg = message.replace("\\", "\\\\").replace('"', "'").replace("\n", " | ")[:320]
    t_sec = max(5, min(45, int(timeout_sec)))
    script = (
        f'set res to display dialog "{safe_msg}" with title "{safe_title}" '
        f'buttons {{"拒绝 (默认)", "批准本次"}} default button "拒绝 (默认)" '
        f'cancel button "拒绝 (默认)" giving up after {t_sec}\n'
        'if gave up of res then\n'
        '  return "TIMEOUT"\n'
        'else if button returned of res is "批准本次" then\n'
        '  return "APPROVED"\n'
        'else\n'
        '  return "DENIED"\n'
        'end if'
    )
    try:
        proc = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=t_sec + 5,
            check=False,
        )
        out = (proc.stdout or "").strip().upper()
        if proc.returncode == 0 and out == "APPROVED":
            return True, "macos_native_user_clicked_approve"
        if out == "TIMEOUT":
            return False, "local_confirm_timeout_fail_closed"
        return False, "local_confirm_denied_by_user"
    except subprocess.TimeoutExpired:
        return False, "local_confirm_timeout_fail_closed"
    except Exception as exc:
        return False, f"local_confirm_prompt_error:{type(exc).__name__}"


def request_local_human_confirmation(
    *,
    action: str,
    target_label: str,
    app_name: str = "",
    window_title: str = "",
    safety_reason: str = "",
    safety_tier: str = "L2_JEV",
    timeout_sec: int = 20,
    prompter: Optional[Callable[[str, str, int], Tuple[bool, str]]] = None,
) -> LocalConfirmResult:
    """Ask the physical local desktop user to approve a high-risk action blocked by L2/L3 safety gate.

    Note: `L1_HARD_BLOCK` catastrophic actions (rm -rf, DROP DATABASE, disk wipe) are NEVER eligible
    for one-click approval here and always fail closed immediately.
    """
    t0 = time.perf_counter()
    if str(safety_tier or "").upper() == "L1_HARD_BLOCK":
        return LocalConfirmResult(
            approved=False,
            reason="l1_hard_block_not_overridable_by_local_confirm",
            latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            channel="l1_hard_block",
        )

    if prompter is None and _is_headless_or_ci_env():
        return LocalConfirmResult(
            approved=False,
            reason="local_confirm_headless_fail_closed",
            latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            channel="headless_fail_closed",
        )

    title = "天枢安全门禁 · 本地人工确认"
    msg = (
        f"外部任务请求执行高危操作（安全层已拦截）：\n"
        f"动作：{action} | 目标：{target_label[:64] or '(未命名)'}\n"
        f"窗口：{app_name or 'Desktop'} · {window_title[:48]}\n"
        f"拦截原因：{safety_reason[:100]}\n"
        f"仅当你亲自确认安全时点击「批准本次」，超时或回车将默认拒绝。"
    )

    if prompter is not None:
        ok, ch_reason = prompter(title, msg, int(timeout_sec))
        channel = "custom_prompter"
    elif sys.platform == "darwin":
        ok, ch_reason = _native_macos_confirm_prompt(title, msg, timeout_sec=timeout_sec)
        channel = "macos_native_dialog"
    else:
        return LocalConfirmResult(
            approved=False,
            reason="local_confirm_unsupported_os_fail_closed",
            latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            channel="unsupported_os_fail_closed",
        )

    dur = round((time.perf_counter() - t0) * 1000.0, 2)
    if not ok:
        return LocalConfirmResult(approved=False, reason=ch_reason, latency_ms=dur, channel=channel)

    nonce, expires_at, mac = _issue_single_use_grant(action, target_label, app_name, window_title, ttl_sec=30)
    verified = verify_and_consume_local_grant(
        nonce=nonce,
        expires_at=expires_at,
        mac=mac,
        action=action,
        target_label=target_label,
        app_name=app_name,
        window_title=window_title,
    )
    if not verified:
        return LocalConfirmResult(
            approved=False,
            reason="local_confirm_grant_verification_failed",
            latency_ms=dur,
            channel=channel,
        )
    return LocalConfirmResult(
        approved=True,
        reason=f"local_human_approved:{ch_reason}",
        grant_id=nonce[:8],
        latency_ms=dur,
        channel=channel,
    )


def local_confirm_gate_status() -> Dict[str, Any]:
    return {
        "available": sys.platform == "darwin",
        "interactive_enabled": is_local_confirm_enabled(),
        "headless_fail_closed": _is_headless_or_ci_env(),
        "unforgeable_mcp_sanitizer": True,
    }
