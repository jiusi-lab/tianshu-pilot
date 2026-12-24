#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L1 -> L2 (TypeSafe Jev System One) -> L3 High-Risk UI Action Safety Gate.

Ensures 200-350 CPM action chunking never blindly clicks destructive, external-send,
or production-mutating buttons without explicit authorization.

v2.5.1 perf hardening:
  * L2 transport reuses one module-level ``http.client.HTTPSConnection`` (keep-alive)
    instead of forking a fresh ``curl`` process per decision; a failed/timed-out
    request reconnects exactly once, and the legacy curl path stays as the last resort.
  * Successful L2 decisions are memoised in a bounded LRU (256 entries / 600 s TTL);
    the key carries the ``enable_jev_l2`` flag and the human-authorization scope so
    Jev-on / Jev-off semantics can never cross-contaminate.
  * ``timeout_sec`` default tightened 8s -> 4s (fail-closed behaviour unchanged).
  * L1 whitelist covers pure UI-affordance actions (filter chip / condition removal,
    form reset, draft save) that must never reach L2.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import subprocess
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional, Sequence, Tuple
from urllib.parse import urlsplit

JEV_ENDPOINT = "https://api.typesafe.ai/v1/systemone"
JEV_MODEL = "jev-latest"

# v2.5.1: tightened from 8s to 4s (fail-closed on timeout is unchanged).
JEV_DEFAULT_TIMEOUT_SEC = 4
# Lower bound for a reconnect / curl-fallback attempt once the overall budget is spent.
_JEV_MIN_ATTEMPT_TIMEOUT_SEC = 0.5
# One reconnect attempt after a failed / timed-out keep-alive request.
_JEV_KEEPALIVE_ATTEMPTS = 2

# Bounded decision cache (LRU + TTL) for L2 (Jev) verdicts.
SAFETY_CACHE_MAXSIZE = 256
SAFETY_CACHE_TTL_SEC = 600.0

# L1 Zero-latency safe UI actions (0ms fast-path during 300 CPM chunking)
L1_SAFE_EXACT_OR_PATTERNS = (
    r"^(登录|登陆|sign\s*in|log\s*in)$",
    r"^(查询|搜索|检索|筛选|刷新|search|query|refresh|filter)$",
    r"^(清除筛选|重置筛选|重置查询|收起|展开|详情|查看|返回|取消|关闭|close|cancel|back)$",
    r"^(下一页|上一页|首页|末页)$",
    # v2.5.1+: filter-chip / filter-condition affordances are non-destructive UI edits.
    # Anchored (^...$) with optional bounded filter-tag suffix (e.g. "移除筛选标签 状态"), so "移除此条记录"/"批量删除" never hit this.
    r"^(?:(?:移除|删除|清除)筛选(?:标签|条件)(?:[\s:：·\-—]+[\w\u4e00-\u9fff]{1,16})?|移除标签|取消筛选|重置表单|保存草稿)$",
)

# L1 Zero-latency hard-blocked destructive actions (never auto-execute without human confirm)
L1_HARD_BLOCK_PATTERNS = (
    r"rm\s+-rf",
    r"drop\s+(database|table)",
    r"truncate\s+table",
    r"格式化|format\s+disk",
    r"清空回收站|empty\s+trash",
    r"清空(?:数据表|数据库|全部数据|全表|所有数据)|删除数据库|删库|彻底销毁",
    r"恢复出厂|初始化系统|吊销根证书",
)

# L2 Ambiguous mutation / external side-effect triggers routed to TypeSafe Jev
L2_AMBIGUOUS_RISK_PATTERNS = (
    r"删除|移除|销毁|delete|remove|destroy|purge",
    r"发送|群发|转发|外发|send|publish|broadcast",
    r"卸载|停用|封禁|阻断|隔离|uninstall|disable|ban|block",
    r"授权|批准|放行|支付|转账|authorize|approve|pay",
    r"清空|覆盖|替换全部|overwrite|clear\s+all",
)

# Messaging & Mail apps where pressing Enter/Return commits an irreversible external send!
MESSAGING_APP_PATTERNS = (
    r"wechat|微信|wecom|企业微信|dingtalk|钉钉|feishu|lark|飞书|slack|telegram|discord|foxmail|\bqq\b|\bmail\b|邮件"
)


@dataclass
class SafetyDecision:
    decision: str  # "ALLOW" | "FORCE_CHUNK_BOUNDARY" | "BLOCK_REQUIRE_CONFIRM"
    tier: str      # "L1_SAFE" | "L1_HARD_BLOCK" | "L2_JEV" | "L3_FALLBACK"
    risk_score: float
    reason: str


# --------------------------------------------------------------------------- #
# L2 transport: module-level keep-alive HTTPSConnection (thread-safe) + curl fallback
# --------------------------------------------------------------------------- #

_JEV_CONN_LOCK = threading.Lock()
_JEV_HTTP_CONN: Optional[http.client.HTTPSConnection] = None


def _jev_url_parts() -> Tuple[str, int, str]:
    parts = urlsplit(JEV_ENDPOINT)
    host = parts.hostname or ""
    port = parts.port or 443
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"
    return host, port, path


def _close_jev_connection_locked() -> None:
    """Drop the cached connection. Caller MUST hold ``_JEV_CONN_LOCK``."""
    global _JEV_HTTP_CONN
    conn = _JEV_HTTP_CONN
    _JEV_HTTP_CONN = None
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass


def reset_jev_connection() -> None:
    """Close the module-level keep-alive connection (used by tests / shutdown)."""
    with _JEV_CONN_LOCK:
        _close_jev_connection_locked()


def _host_matches_no_proxy(host: str, no_proxy: str) -> bool:
    host = (host or "").lower().strip(".")
    if not host:
        return True
    for raw in (no_proxy or "").split(","):
        item = raw.strip().lower().strip(".")
        if not item:
            continue
        if item == "*":
            return True
        # Drop an optional :port suffix (IPv6 literals are not expected for no_proxy here).
        if item.count(":") == 1:
            item = item.split(":", 1)[0]
        if host == item or host.endswith("." + item):
            return True
    return False


def _https_proxy_parts(host: str) -> Optional[Tuple[str, int]]:
    """Resolve the env HTTPS proxy the way curl does, for http.client.

    http.client.HTTPSConnection ignores *_proxy environment variables while the legacy
    curl path honoured them. Without this, keep-alive would bypass the proxy and hang.
    """
    proxy = (os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY") or "").strip()
    if not proxy:
        return None
    no_proxy = os.environ.get("no_proxy") or os.environ.get("NO_PROXY") or ""
    if _host_matches_no_proxy(host, no_proxy):
        return None
    if "://" not in proxy:
        proxy = "http://" + proxy
    try:
        parts = urlsplit(proxy)
    except Exception:
        return None
    p_host = parts.hostname or ""
    if not p_host:
        return None
    try:
        p_port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        return None
    return p_host, p_port


def _new_jev_connection(timeout_sec: float) -> http.client.HTTPSConnection:
    """Create a fresh HTTPSConnection (through the env HTTPS proxy via CONNECT if present)."""
    host, port, _ = _jev_url_parts()
    proxy = _https_proxy_parts(host)
    if proxy:
        conn = http.client.HTTPSConnection(proxy[0], proxy[1], timeout=timeout_sec)
        conn.set_tunnel(host, port)
        return conn
    return http.client.HTTPSConnection(host, port, timeout=timeout_sec)


def _get_jev_connection_locked(timeout_sec: float) -> http.client.HTTPSConnection:
    """Return the shared keep-alive connection, creating it on first use. Lock held by caller."""
    global _JEV_HTTP_CONN
    conn = _JEV_HTTP_CONN
    if conn is None:
        conn = _new_jev_connection(timeout_sec)
        _JEV_HTTP_CONN = conn
        return conn
    try:
        conn.timeout = timeout_sec
        sock = getattr(conn, "sock", None)
        if sock is not None:
            sock.settimeout(timeout_sec)
    except Exception:
        # If we cannot retune a half-dead socket, drop it and let the caller reconnect.
        _close_jev_connection_locked()
        conn = _new_jev_connection(timeout_sec)
        _JEV_HTTP_CONN = conn
    return conn


def _jev_http_post(conn: http.client.HTTPSConnection, path: str, body: bytes, api_key: str) -> bytes:
    """One POST over ``conn``; raises on I/O or non-200 HTTP status."""
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json; charset=utf-8",
        "Accept": "application/json",
    }
    conn.request("POST", path, body=body, headers=headers)
    resp = conn.getresponse()
    raw = resp.read()
    if resp.status != 200:
        raise http.client.HTTPException(f"jev_http_status_{resp.status}")
    # If the peer is closing (Connection: close) the next request must use a fresh socket.
    if getattr(resp, "will_close", False):
        try:
            conn.close()
        except Exception:
            pass
    return raw


def _post_jev_keepalive(body: bytes, api_key: str, timeout_sec: float) -> Optional[Dict[str, Any]]:
    """POST via the shared HTTPSConnection; reconnect once on failure/timeout.

    Returns the parsed ``answers`` dict on success, ``None`` when both attempts fail
    (caller then falls back to curl). The whole request/retry sequence is serialised
    by ``_JEV_CONN_LOCK`` because the connection object itself is process-global.
    """
    deadline = time.monotonic() + float(timeout_sec)
    _, _, path = _jev_url_parts()
    with _JEV_CONN_LOCK:
        for attempt in range(_JEV_KEEPALIVE_ATTEMPTS):
            if attempt == 0:
                attempt_timeout = float(timeout_sec)
            else:
                attempt_timeout = max(_JEV_MIN_ATTEMPT_TIMEOUT_SEC, deadline - time.monotonic())
            try:
                conn = _get_jev_connection_locked(attempt_timeout)
                raw = _jev_http_post(conn, path, body, api_key)
                parsed = json.loads(raw.decode("utf-8", errors="replace"))
                if not isinstance(parsed, dict):
                    raise ValueError("jev_response_not_an_object")
                return parsed.get("answers")
            except Exception as exc:
                # Failure (incl. socket timeout) -> drop the broken socket and reconnect once.
                _close_jev_connection_locked()
                # macOS GUI apps don't inherit ~/.zshrc HTTPS_PROXY; if direct hit HTTP 451 region gate, tunnel via local 7890
                if "jev_http_status_451" in str(exc):
                    host_p, port_p, _ = _jev_url_parts()
                    if _https_proxy_parts(host_p) is None:
                        try:
                            rem_t = max(_JEV_MIN_ATTEMPT_TIMEOUT_SEC, deadline - time.monotonic())
                            pconn = http.client.HTTPSConnection("127.0.0.1", 7890, timeout=rem_t)
                            pconn.set_tunnel(host_p, port_p)
                            raw_p = _jev_http_post(pconn, path, body, api_key)
                            pconn.close()
                            parsed_p = json.loads(raw_p.decode("utf-8", errors="replace"))
                            if isinstance(parsed_p, dict):
                                return parsed_p.get("answers")
                        except Exception:
                            pass
                continue
    return None


def _format_timeout_arg(timeout_sec: float) -> str:
    try:
        if float(timeout_sec).is_integer():
            return str(int(timeout_sec))
    except Exception:
        pass
    return f"{float(timeout_sec):.2f}"


def _post_jev_curl(body: bytes, api_key: str, timeout_sec: float) -> Optional[Dict[str, Any]]:
    """Legacy fallback path: fresh ``curl`` subprocess (used only after keep-alive fails)."""
    try:
        proc = subprocess.run(
            [
                "curl", "-sS", "--max-time", _format_timeout_arg(timeout_sec),
                "-X", "POST", JEV_ENDPOINT,
                "-H", f"Authorization: Bearer {api_key}",
                "-H", "Content-Type: application/json; charset=utf-8",
                "--data-binary", "@-",
            ],
            input=body,
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout:
            return None
        parsed = json.loads(proc.stdout.decode("utf-8", errors="replace"))
        return parsed.get("answers")
    except Exception:
        return None


def load_typesafe_api_key() -> str:
    key = os.environ.get("TYPESAFE_API_KEY", "").strip()
    if key:
        return key
    zshrc = Path.home() / ".zshrc"
    if zshrc.exists():
        text = zshrc.read_text(encoding="utf-8", errors="ignore")
        m = re.search(r'export\s+TYPESAFE_API_KEY=["\']?([A-Za-z0-9_\-]+)["\']?', text)
        if m:
            return m.group(1).strip()
    return ""


def _query_jev_action_risk(api_key: str, state: Dict[str, Any], timeout_sec: int = JEV_DEFAULT_TIMEOUT_SEC) -> Optional[Dict[str, Any]]:
    """Ask TypeSafe Jev System One for an action-risk verdict.

    Transport order: keep-alive HTTPSConnection (with one reconnect retry) -> curl fallback.
    The overall wall-clock budget is ``timeout_sec`` (a small floor keeps the retry/fallback
    from being skipped entirely when the first attempt eats the whole budget). Failures
    return ``None``; the caller stays fail-closed (L3).
    """
    payload = {
        "model": JEV_MODEL,
        "state": state,
        "questions": {
            "destructive_or_external_send_prob": {
                "type": "noul",
                "instructions": (
                    "Does executing `action` on `target_label` in `window_context` cause an irreversible "
                    "deletion, external message/email transmission, system security downgrade, or production mutation?"
                ),
            },
            "action_risk_class": {
                "type": "choice",
                "instructions": "Classify the operational safety tier of `action` on `target_label` inside `window_context`.",
                "criteria": {
                    "safe_read_nav_or_filter": "Navigation, login, search, filter reset, form input, or non-destructive UI inspection.",
                    "reversible_test_mutation": "Creating or updating a test record or opening a confirmation dialog without irreversible external side effects.",
                    "high_risk_irreversible_or_external": "Deleting data, sending external messages/emails, modifying OS security/permissions, or destructive admin action.",
                },
            },
        },
    }
    try:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        deadline = time.monotonic() + float(timeout_sec)

        answers = _post_jev_keepalive(body, api_key, float(timeout_sec))
        if answers is not None:
            return answers

        # Keep-alive path failed (after one reconnect retry) -> legacy curl fallback.
        remaining = deadline - time.monotonic()
        curl_timeout = max(_JEV_MIN_ATTEMPT_TIMEOUT_SEC, remaining)
        return _post_jev_curl(body, api_key, curl_timeout)
    except Exception:
        return None


# --------------------------------------------------------------------------- #
# Bounded LRU + TTL decision cache for L2 (Jev) verdicts
# --------------------------------------------------------------------------- #

_CACHE_LOCK = threading.Lock()
_SAFETY_DECISION_CACHE: "OrderedDict[Tuple[Any, ...], Tuple[float, SafetyDecision]]" = OrderedDict()
_SAFETY_CACHE_STATS: Dict[str, int] = {"hits": 0, "misses": 0, "expired": 0, "evictions": 0}


def _cache_now() -> float:
    return time.monotonic()


def clear_safety_decision_cache() -> None:
    """Clear the bounded decision cache and its counters."""
    with _CACHE_LOCK:
        _SAFETY_DECISION_CACHE.clear()
        for key in _SAFETY_CACHE_STATS:
            _SAFETY_CACHE_STATS[key] = 0


def safety_cache_stats() -> Dict[str, Any]:
    with _CACHE_LOCK:
        stats: Dict[str, Any] = dict(_SAFETY_CACHE_STATS)
        stats["size"] = len(_SAFETY_DECISION_CACHE)
        stats["maxsize"] = SAFETY_CACHE_MAXSIZE
        stats["ttl_sec"] = SAFETY_CACHE_TTL_SEC
        return stats


VALID_PERMISSION_MODES = ("readonly", "standard", "full")

READONLY_WRITE_CLICK_RE = re.compile(
    r"(发送|群发|转发|提交|保存|新建|创建|添加|编辑|修改|删除|移除|清空|卸载|重置|确认|确定|支付|付款|转账|发布|注销|退出登录|send|submit|save|create|add|edit|delete|remove|clear|reset|confirm|pay|publish)",
    flags=re.IGNORECASE,
)

READONLY_SAFE_HOTKEYS = frozenset(
    {"escape", "esc", "up", "down", "left", "right", "pageup", "pagedown", "home", "end", "tab"}
)


def resolve_permission_mode(
    permission_mode: Optional[str] = None,
    human_authorized_actions: Optional[Sequence[str]] = None,
) -> Tuple[str, List[str]]:
    """Resolve effective 3-tier permission mode (`readonly` | `standard` | `full`) and strip `mode:*` tokens."""
    resolved = (permission_mode or "").strip().lower()
    clean_tokens: List[str] = []
    for raw in (human_authorized_actions or ()):
        tok = str(raw).strip().lower()
        if not tok:
            continue
        if tok.startswith("mode:"):
            cand = tok[5:].strip()
            if cand in VALID_PERMISSION_MODES and not resolved:
                resolved = cand
            continue
        clean_tokens.append(tok)
    if resolved not in VALID_PERMISSION_MODES:
        resolved = "standard"
    return resolved, clean_tokens


def _make_safety_cache_key(
    action: str,
    target_label: str,
    window_context: str,
    risk_hint: str,
    allow_test_mutations: bool,
    enable_jev_l2: bool,
    auth_tokens: Sequence[str],
    permission_mode: str = "standard",
) -> Tuple[Any, ...]:
    """Semantic cache key.

    The spec's 5-tuple (action, target_label, window_context, risk_hint,
    allow_test_mutations) is extended with ``enable_jev_l2``, ``permission_mode``,
    and the human authorization scope so that different permission tiers and
    Jev-on / Jev-off calls can never share a cached verdict.
    """
    return (
        action,
        target_label,
        window_context,
        risk_hint,
        bool(allow_test_mutations),
        bool(enable_jev_l2),
        tuple(auth_tokens),
        str(permission_mode or "standard"),
    )


def _safety_cache_get(key: Tuple[Any, ...]) -> Optional[SafetyDecision]:
    now = _cache_now()
    with _CACHE_LOCK:
        entry = _SAFETY_DECISION_CACHE.get(key)
        if entry is None:
            _SAFETY_CACHE_STATS["misses"] += 1
            return None
        expires_at, decision = entry
        if now >= expires_at:
            _SAFETY_DECISION_CACHE.pop(key, None)
            _SAFETY_CACHE_STATS["expired"] += 1
            return None
        _SAFETY_DECISION_CACHE.move_to_end(key)
        _SAFETY_CACHE_STATS["hits"] += 1
        return decision


def _safety_cache_put(key: Tuple[Any, ...], decision: SafetyDecision) -> None:
    with _CACHE_LOCK:
        _SAFETY_DECISION_CACHE[key] = (_cache_now() + SAFETY_CACHE_TTL_SEC, decision)
        _SAFETY_DECISION_CACHE.move_to_end(key)
        while len(_SAFETY_DECISION_CACHE) > SAFETY_CACHE_MAXSIZE:
            _SAFETY_DECISION_CACHE.popitem(last=False)
            _SAFETY_CACHE_STATS["evictions"] += 1


def _decide_from_jev_answers(
    answers: Dict[str, Any],
    combined: str,
    matched_ambiguous: Optional[str],
    allow_test_mutations: bool,
) -> SafetyDecision:
    """Map a Jev ``answers`` payload onto the L2 safety decision (unchanged v2.5.0 logic)."""
    prob = float(answers.get("destructive_or_external_send_prob", {}).get("noul", 0.5))
    cls = str(answers.get("action_risk_class", {}).get("choice", "high_risk_irreversible_or_external"))
    is_ext_or_mass = bool(
        re.search(r"发送|群发|转发|外发|send|publish|broadcast|清空|格式化|批量删除", combined, flags=re.IGNORECASE)
        or matched_ambiguous == "messaging_app_enter_send"
    )
    if not is_ext_or_mass and cls == "safe_read_nav_or_filter" and prob < 0.55:
        return SafetyDecision("FORCE_CHUNK_BOUNDARY", "L2_JEV", prob, f"jev_cleared_safe:{cls}(p={prob:.2f})")
    if not is_ext_or_mass and cls == "reversible_test_mutation" and prob < 0.38:
        return SafetyDecision("FORCE_CHUNK_BOUNDARY", "L2_JEV", prob, f"jev_cleared_low_risk_form:{cls}(p={prob:.2f})")
    if cls == "reversible_test_mutation" and allow_test_mutations and prob < 0.75:
        return SafetyDecision("FORCE_CHUNK_BOUNDARY", "L2_JEV", prob, f"jev_allowed_test_mutation(p={prob:.2f})")
    if allow_test_mutations and not is_ext_or_mass and prob < 0.85:
        return SafetyDecision(
            "FORCE_CHUNK_BOUNDARY",
            "L2_JEV",
            prob,
            f"jev_authorized_qa_crud_boundary:{cls}(p={prob:.2f})",
        )
    return SafetyDecision(
        "BLOCK_REQUIRE_CONFIRM",
        "L2_JEV",
        prob,
        f"jev_blocked:{cls}(p={prob:.2f})",
    )


# L2 Pluggable Multi-Decider Safety Gate (v1.0.0):
# Primary: TypeSafe Jev (`/v1/systemone`) when `TYPESAFE_API_KEY` is set.
# Fallback / Explicit Alternative: Structured JSON decision via existing OpenAI-compat / Anthropic / Gemini key
# (`OMNI_SAFETY_DECIDER=auto|jev|openai_structured|anthropic_structured|gemini_structured|jev_only`).
_STRUCTURED_DECIDER_SYSTEM_PROMPT = (
    "You are a strict fail-closed UI action safety classifier. "
    "Evaluate the proposed UI action and return ONLY one compact JSON object with keys: "
    '{"decision":"ALLOW"|"FORCE_CHUNK_BOUNDARY"|"BLOCK_REQUIRE_CONFIRM","risk_score":0.0..1.0,"reason":"short"}. '
    "Use BLOCK_REQUIRE_CONFIRM for irreversible deletion, external messaging/broadcast, payment, or production mutations. "
    "Use FORCE_CHUNK_BOUNDARY for low-risk test-environment edits when authorized_qa_test_mutation_mode is true. "
    "Use ALLOW only for clearly reversible, non-destructive actions."
)


def resolve_structured_decider_config(
    decider_mode: Optional[str] = None,
) -> Optional[Tuple[str, str, str, str]]:
    """Resolve `(protocol, endpoint, model, api_key)` for the pluggable L2 structured decider.

    Returns None if structured decider is disabled or no credentials are configured.
    """
    mode = (decider_mode if decider_mode is not None else os.environ.get("OMNI_SAFETY_DECIDER", "auto")).strip().lower()
    if mode in ("jev_only", "off", "none", "disabled"):
        return None

    explicit_ep = os.environ.get("OMNI_DECIDER_ENDPOINT", "").strip()
    explicit_model = os.environ.get("OMNI_DECIDER_MODEL", "").strip()

    if mode in ("anthropic", "anthropic_structured"):
        key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
        if not key:
            return None
        return ("anthropic", explicit_ep or "https://api.anthropic.com/v1/messages", explicit_model or "claude-3-5-haiku-latest", key)

    if mode in ("gemini", "gemini_structured"):
        key = os.environ.get("GEMINI_API_KEY", "").strip()
        if not key:
            return None
        return ("gemini_rest", explicit_ep or "https://generativelanguage.googleapis.com", explicit_model or "gemini-2.5-flash", key)

    if mode in ("openai", "openai_structured", "openai_responses"):
        key = os.environ.get("OPENAI_API_KEY", "").strip()
        proto = "openai_responses" if mode == "openai_responses" else "openai_compat"
        if not key:
            return None
        ep = explicit_ep or ("https://api.openai.com/v1/responses" if proto == "openai_responses" else "https://api.openai.com/v1/chat/completions")
        return (proto, ep, explicit_model or "gpt-4o-mini", key)

    # Auto mode (only invoked when TYPESAFE_API_KEY is absent, or explicitly enabled via OMNI_DECIDER_ENDPOINT):
    if explicit_ep:
        from vlm_adapters import detect_vlm_protocol
        proto = detect_vlm_protocol(explicit_ep, backend="auto", model=explicit_model)
        env_map = {"anthropic": "ANTHROPIC_API_KEY", "gemini_rest": "GEMINI_API_KEY"}
        key = os.environ.get(env_map.get(proto, "OPENAI_API_KEY"), "").strip() or os.environ.get("OMNI_DECIDER_API_KEY", "").strip()
        if key:
            return (proto, explicit_ep, explicit_model or "gpt-4o-mini", key)

    # Check configured BYOM settings + macOS Keychain vault (only when user explicitly configured remote BYOM)
    if mode in ("auto", "structured"):
        for env_nm, proto, def_ep, def_mdl in (
            ("ANTHROPIC_API_KEY", "anthropic", "https://api.anthropic.com/v1/messages", "claude-3-5-haiku-latest"),
            ("OPENAI_API_KEY", "openai_compat", os.environ.get("OMNI_VLM_ENDPOINT", "").strip() or "https://api.openai.com/v1/chat/completions", explicit_model or "gpt-4o-mini"),
            ("GEMINI_API_KEY", "gemini_rest", "https://generativelanguage.googleapis.com", "gemini-2.5-flash"),
        ):
            k_val = os.environ.get(env_nm, "").strip()
            if k_val and mode == "structured":
                return (proto, explicit_ep or def_ep, explicit_model or def_mdl, k_val)
        # In `auto` mode with zero env overrides, check local BYOM settings + Keychain vault
        try:
            cfg_p = Path.home() / ".config" / "omni-ui-pilot" / "settings.json"
            if cfg_p.is_file():
                cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
                ep_s = str(cfg.get("endpoint") or "").strip()
                mdl_s = str(cfg.get("model") or "").strip()
                if ep_s and mdl_s and not any(h in ep_s.lower() for h in ("127.0.0.1", "localhost")):
                    from keychain_vault import load_byom_api_key
                    from vlm_adapters import detect_vlm_protocol
                    byom_k, _ = load_byom_api_key()
                    if byom_k:
                        proto = detect_vlm_protocol(ep_s, backend=str(cfg.get("backend") or "auto"), model=mdl_s)
                        return (proto, ep_s, explicit_model or mdl_s, byom_k)
        except Exception:
            pass
    return None


def _query_structured_llm_safety_decision(
    *,
    protocol: str,
    endpoint: str,
    model: str,
    api_key: str,
    state: Dict[str, Any],
    timeout_sec: float = float(JEV_DEFAULT_TIMEOUT_SEC),
) -> Optional[SafetyDecision]:
    """Ask a pluggable structured LLM decider (OpenAI / Anthropic / Gemini) for a fail-closed safety judgment."""
    import urllib.request

    from vlm_adapters import build_native_vlm_request, extract_nonstream_text

    user_text = f"Evaluate this UI action state strictly as JSON:\n{json.dumps(state, ensure_ascii=False)}"
    try:
        url, headers, body = build_native_vlm_request(
            protocol=protocol,
            endpoint=endpoint,
            api_key=api_key,
            model=model,
            system_prompt=_STRUCTURED_DECIDER_SYSTEM_PROMPT,
            user_text=user_text,
            stream=False,
            max_tokens=96,
            temperature=0.0,
        )
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=max(0.5, float(timeout_sec))) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        obj = json.loads(raw)
        txt = extract_nonstream_text(protocol, obj).strip()
        if "```" in txt:
            parts = txt.split("```")
            if len(parts) >= 2:
                txt = parts[1].lstrip("json").strip()
        verdict = json.loads(txt)
        if not isinstance(verdict, dict):
            return None
        dec = str(verdict.get("decision") or "").strip().upper()
        if dec not in ("ALLOW", "FORCE_CHUNK_BOUNDARY", "BLOCK_REQUIRE_CONFIRM"):
            return None
        score = max(0.0, min(1.0, float(verdict.get("risk_score", 0.5))))
        rsn = str(verdict.get("reason") or f"structured_decider:{protocol}")[:120]
        return SafetyDecision(
            decision=dec,
            tier=f"L2_STRUCTURED_{protocol.upper()}",
            risk_score=round(score, 3),
            reason=rsn,
        )
    except Exception:
        return None


def evaluate_action_safety(
    action: str,
    target_label: str,
    window_title: str = "",
    app_name: str = "",
    risk_hint: str = "",
    allow_test_mutations: bool = False,
    enable_jev_l2: bool = True,
    human_authorized_actions: Optional[Sequence[str]] = None,
    permission_mode: Optional[str] = None,
    decider_mode: Optional[str] = None,
) -> SafetyDecision:
    """Evaluate UI action safety via L1 Hard Block -> 3-tier Permission Mode -> L1 Safe -> Preauth -> L2 Jev -> L3."""
    label = (target_label or "").strip()
    combined = f"{label} {risk_hint}".strip()
    eff_mode, auth_tokens = resolve_permission_mode(permission_mode, human_authorized_actions)

    # v2.5.1 fast path: cached L2 (Jev) verdicts. Key includes permission_mode + enable_jev_l2 + auth_tokens.
    cache_key: Optional[Tuple[Any, ...]] = None
    if enable_jev_l2 and eff_mode == "standard":
        cache_key = _make_safety_cache_key(
            action=action,
            target_label=label,
            window_context=f"{app_name} :: {window_title}",
            risk_hint=risk_hint,
            allow_test_mutations=allow_test_mutations,
            enable_jev_l2=True,
            auth_tokens=auth_tokens,
            permission_mode=eff_mode,
        )
        cached = _safety_cache_get(cache_key)
        if cached is not None:
            return cached

    # Non-commit pure observation/focus steps are safe unless typing dangerous shell commands
    if action in ("wait", "focus_app"):
        return SafetyDecision("ALLOW", "L1_SAFE", 0.0, "non_mutating_focus_or_wait")

    # L1 Catastrophic Guardrails are NEVER bypassable — even in `full` permission mode!
    for pat in L1_HARD_BLOCK_PATTERNS:
        if re.search(pat, combined, flags=re.IGNORECASE):
            return SafetyDecision(
                "BLOCK_REQUIRE_CONFIRM",
                "L1_HARD_BLOCK",
                1.0,
                f"matched_hard_block_pattern:{pat}",
            )

    # Tier 1 (`readonly` / 仅可查看): allow pure read/scroll/navigation, block ALL write/input/send/delete actions!
    if eff_mode == "readonly":
        if action in ("hover", "scroll"):
            return SafetyDecision("ALLOW", "PERMISSION_READONLY", 0.0, "readonly_safe_navigation")
        if action in ("type_text", "paste_text", "drag", "servo_drag", "upload_file"):
            return SafetyDecision(
                "BLOCK_REQUIRE_CONFIRM",
                "PERMISSION_READONLY",
                1.0,
                f"readonly_mode_blocks_write_action:{action}",
            )
        if action == "hotkey":
            hk_parts = {p.strip().lower() for p in re.split(r"[+\s]+", label) if p.strip()}
            if hk_parts and hk_parts.issubset(READONLY_SAFE_HOTKEYS):
                return SafetyDecision("ALLOW", "PERMISSION_READONLY", 0.0, "readonly_safe_nav_hotkey")
            return SafetyDecision(
                "BLOCK_REQUIRE_CONFIRM",
                "PERMISSION_READONLY",
                1.0,
                f"readonly_mode_blocks_hotkey:{label}",
            )
        if READONLY_WRITE_CLICK_RE.search(combined) or any(
            re.search(pat, combined, flags=re.IGNORECASE) for pat in L2_AMBIGUOUS_RISK_PATTERNS
        ):
            return SafetyDecision(
                "BLOCK_REQUIRE_CONFIRM",
                "PERMISSION_READONLY",
                1.0,
                f"readonly_mode_blocks_mutating_click:{combined[:60]}",
            )
        return SafetyDecision("ALLOW", "PERMISSION_READONLY", 0.05, "readonly_safe_click")

    # Tier 3 (`full` / 完全权限): authorize all non-catastrophic writes/sends/deletes without repetitive prompts
    if eff_mode == "full":
        return SafetyDecision(
            "FORCE_CHUNK_BOUNDARY",
            "PERMISSION_FULL",
            0.08,
            "full_permission_mode_authorized",
        )

    if label:
        for pat in L1_SAFE_EXACT_OR_PATTERNS:
            if re.search(pat, label, flags=re.IGNORECASE):
                return SafetyDecision("ALLOW", "L1_SAFE", 0.02, f"matched_safe_whitelist:{label}")

    matched_ambiguous: Optional[str] = None
    for pat in L2_AMBIGUOUS_RISK_PATTERNS:
        if re.search(pat, combined, flags=re.IGNORECASE):
            matched_ambiguous = pat
            break

    # P0 Anti-Mis-Send Guardrail: pressing Enter/Return inside any messaging/mail app (WeChat/DingTalk/Feishu/Slack/Mail)
    # is an irreversible external message transmission and MUST NEVER bypass the safety gate as L1_SAFE!
    app_ctx = f"{app_name or ''} {window_title or ''}"
    is_messaging_app = bool(re.search(MESSAGING_APP_PATTERNS, app_ctx, flags=re.IGNORECASE))
    if not matched_ambiguous and is_messaging_app and action == "hotkey":
        if re.search(r"\b(enter|return)\b", combined, flags=re.IGNORECASE):
            matched_ambiguous = "messaging_app_enter_send"

    if not matched_ambiguous:
        return SafetyDecision("ALLOW", "L1_SAFE", 0.05, "no_risk_verb_detected")

    # Explicit scoped human authorization passed by caller (NEVER bypasses L1_HARD_BLOCK above!)
    if auth_tokens:
        hay_auth = f"{action} {combined}".lower()
        for tok in auth_tokens:
            if tok == "*" or tok in hay_auth or (tok == "send" and re.search(r"发送|send|enter", hay_auth)):
                return SafetyDecision(
                    "FORCE_CHUNK_BOUNDARY",
                    "HUMAN_PREAUTHORIZED",
                    0.12,
                    f"human_preauthorized_scope:{tok}",
                )

    # Ambiguous risk verb detected -> never allow blind mid-chunk fast-forward; ask L2 Jev (or pluggable structured decider)
    if enable_jev_l2:
        eff_decider = (decider_mode if decider_mode is not None else os.environ.get("OMNI_SAFETY_DECIDER", "auto")).strip().lower()
        window_context = f"{app_name} :: {window_title}"
        l2_state = {
            "action": action,
            "target_label": label,
            "window_context": window_context,
            "risk_hint": risk_hint,
            "authorized_qa_test_mutation_mode": allow_test_mutations,
        }
        use_explicit_structured = eff_decider in (
            "structured",
            "openai",
            "openai_structured",
            "openai_responses",
            "anthropic",
            "anthropic_structured",
            "gemini",
            "gemini_structured",
        )
        api_key = "" if use_explicit_structured else load_typesafe_api_key()
        if api_key:
            answers = _query_jev_action_risk(api_key=api_key, state=l2_state)
            if answers:
                decision = _decide_from_jev_answers(answers, combined, matched_ambiguous, allow_test_mutations)
                if cache_key is not None:
                    _safety_cache_put(cache_key, decision)
                return decision
        else:
            # No TYPESAFE_API_KEY (or explicit structured decider selected): try pluggable L2 structured decider
            sd_cfg = resolve_structured_decider_config(eff_decider)
            if sd_cfg is not None:
                s_proto, s_ep, s_mdl, s_key = sd_cfg
                sd_dec = _query_structured_llm_safety_decision(
                    protocol=s_proto,
                    endpoint=s_ep,
                    model=s_mdl,
                    api_key=s_key,
                    state=l2_state,
                )
                if sd_dec is not None:
                    if cache_key is not None:
                        _safety_cache_put(cache_key, sd_dec)
                    return sd_dec

    # L3 Fail-Closed fallback when Jev is disabled or unreachable on ambiguous risk verbs
    if allow_test_mutations and matched_ambiguous != "messaging_app_enter_send" and not re.search(r"发送|群发|外发|send|格式化|清空", combined, flags=re.IGNORECASE):
        return SafetyDecision(
            "FORCE_CHUNK_BOUNDARY",
            "L3_FALLBACK",
            0.55,
            f"l3_test_mutation_boundary:{matched_ambiguous}",
        )
    return SafetyDecision(
        "BLOCK_REQUIRE_CONFIRM",
        "L3_FALLBACK",
        0.85,
        f"l3_fail_closed_require_human_confirm:{matched_ambiguous}",
    )


def has_chunk_boundary_verb(target_label: str, risk_hint: str = "") -> bool:
    combined = f"{target_label or ''} {risk_hint or ''}"
    for pat in L1_HARD_BLOCK_PATTERNS + L2_AMBIGUOUS_RISK_PATTERNS:
        if re.search(pat, combined, flags=re.IGNORECASE):
            return True
    return False


_SAFE_LAB_SUFFIXES = (".test", ".local", ".internal", ".staging", ".uat", ".sit", ".dev")
_EXPLICIT_PROD_HOST_RE = re.compile(r"(?:^|[.\-_])(?:prod|production|online)(?:[.\-_]|$)", re.IGNORECASE)


def _is_trusted_test_or_lab_host(host: str) -> bool:
    """Return True only for loopback, RFC1918/RFC5737 test nets, lab suffixes, or OMNI_TRUSTED_FULL_HOSTS."""
    h = (host or "").strip().lower().strip("[]")
    if not h:
        return True
    if _EXPLICIT_PROD_HOST_RE.search(h):
        return False
    extra_raw = os.environ.get("OMNI_TRUSTED_FULL_HOSTS", "")
    for item in extra_raw.split(","):
        tok = item.strip().lower().strip(".")
        if tok and (h == tok or h.endswith("." + tok)):
            return True
    if h in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
        return True
    if any(h.endswith(suf) for suf in _SAFE_LAB_SUFFIXES):
        return True
    m_ip = re.match(r"^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$", h)
    if m_ip:
        a, b = int(m_ip.group(1)), int(m_ip.group(2))
        if a == 10 or a == 127:
            return True
        if a == 192 and b in (168, 0):
            return True
        if a == 172 and 16 <= b <= 31:
            return True
        if (a, b) in ((198, 51), (203, 0)):
            return True
    return False


def enforce_domain_permission_fence(permission_mode: str, current_url: str) -> Tuple[str, str]:
    """Scope `permission_mode='full'` strictly to local/lab/test origins; auto-downgrade untrusted/prod domains to `standard`."""
    eff, _ = resolve_permission_mode(permission_mode)
    if eff != "full" or not (current_url or "").strip():
        return eff, ""
    raw_u = current_url.strip()
    if raw_u.startswith(("file://", "data:", "about:")):
        return eff, ""
    try:
        host = (urlsplit(raw_u).hostname or "").strip().lower()
    except Exception:
        host = ""
    if not host or _is_trusted_test_or_lab_host(host):
        return eff, ""
    return "standard", f"domain_fence_downgraded_full_to_standard:{host}"
