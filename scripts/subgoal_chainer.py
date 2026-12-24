#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Multi-Stage Cross-Driver Sub-Goal Chainer, Paused Browser Resume Store & Verified Trajectory Cache.

Upgrades Tianshu (`Omni-UI-Pilot` v3.8.0) with:
1. `split_composite_subgoals(goal)`: safely decomposes multi-app / Web+Desktop composite goals into
   ordered sub-goals while keeping single-app flows (e.g. "open URL and log in", "open WeChat and message X") intact.
2. `PausedBrowserSessionStore`: persists `REVIEW`-paused browser tabs (e.g. CAPTCHA / human-in-the-loop gate)
   without discarding the pre-filled Tabbit tab, enabling 1-command checkpoint resume (`"填好验证码了，继续"`).
3. `TrajectoryCache`: bounded LRU (`120` entries, `0600` permissions, DLP-scrubbed) caching verified non-sensitive
   semantic UI trajectories (`role+name`, `ocr_text`, `hotkey`) for sub-second zero-VLM replay with fail-safe fallback.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

_APP_DOMAIN_TOKENS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("web", re.compile(r"(https?://|www\.|浏览器|网页|网站|tabbit|chrome|safari|edge|\b\d{1,3}\.\d{1,3}\s*环境)", re.I)),
    ("wechat", re.compile(r"(微信|wechat|企业微信|wecom)", re.I)),
    ("dingtalk", re.compile(r"(钉钉|dingtalk)", re.I)),
    ("feishu", re.compile(r"(飞书|feishu|lark)", re.I)),
    ("calculator", re.compile(r"(计算器|calculator)", re.I)),
    ("finder", re.compile(r"(访达|finder)", re.I)),
    ("notes", re.compile(r"(备忘录|notes)", re.I)),
    ("settings", re.compile(r"(系统设置|偏好设置|system\s*settings)", re.I)),
    ("terminal", re.compile(r"(终端|terminal|iterm)", re.I)),
    ("calendar", re.compile(r"(日历|calendar)", re.I)),
)

_NUMBERED_STAGE_SPLIT_RE = re.compile(
    r"(?:^|[；;\n]+|\s+)(?:第[一二三四五1-5]步[:：、.\s]*|\([1-5]\)\s*|[1-5][.、)\s]\s*)(?=\S)"
)

_SEQ_STAGE_CONNECTOR_RE = re.compile(
    r"[，,；;]\s*(?:然后|接着|随后|完成后(?:再)?|最后(?:再)?|再(?:去|打开|切换到|访问|回到))\s*"
)

_RESUME_GOAL_RE = re.compile(
    r"^(?:继续|接着跑|接着执行|从断点继续|继续执行|恢复执行|resume\b)"
    r"|(?:填好|输好|输入完|搞定|过了|完成).{0,8}(?:验证码|校验码|动态码|登录|认证).{0,8}(?:继续|接着)?",
    re.IGNORECASE,
)

_SENSITIVE_TRAJECTORY_SKIP_RE = re.compile(
    r"(登录|登陆|密码|口令|password|token|secret|验证码|captcha|"
    r"微信|wechat|钉钉|dingtalk|飞书|feishu|发送|群发|删除|清空|卸载|格式化|转账|支付)",
    re.IGNORECASE,
)

_REDACT_URL_QUERY_RE = re.compile(r"([?&](?:token|key|secret|password|passwd|auth|jwt|sig)=)[^&#\s]+", re.I)


def _detect_clause_domains(clause: str) -> List[str]:
    found: List[str] = []
    for name, pat in _APP_DOMAIN_TOKENS:
        if pat.search(clause or ""):
            found.append(name)
    return found


def split_composite_subgoals(goal: str) -> List[str]:
    """Split explicit multi-stage / cross-application goals into ordered sub-goals (max 5).

    Leaves single-app multi-action instructions (e.g. '访问测试环境并登录进去', '打开微信给某人发消息')
    as a single stage (`[goal]`) so existing fast-paths and single-session loops run unaltered.
    """
    raw = str(goal or "").strip()
    if len(raw) < 16:
        return [raw] if raw else []

    # 1. Explicit numbered stages: "1. 访问... 2. 打开计算器..." or "第一步...；第二步..."
    if re.search(r"(?:^|\s|；|;)(?:第一步|1[.、)])\s*\S+.*(?:第二步|2[.、)])\s*\S+", raw):
        parts = [p.strip(" ，,；;。") for p in _NUMBERED_STAGE_SPLIT_RE.split(raw) if p and p.strip(" ，,；;。")]
        if 2 <= len(parts) <= 5:
            return parts

    # 2. Cross-domain sequential connectors: "先在浏览器访问 https://...，然后打开计算器..."
    if _SEQ_STAGE_CONNECTOR_RE.search(raw):
        raw_clean = re.sub(r"^先(?:去|在)?\s*", "", raw)
        clauses = [c.strip(" ，,；;。") for c in _SEQ_STAGE_CONNECTOR_RE.split(raw_clean) if c and c.strip(" ，,；;。")]
        if 2 <= len(clauses) <= 5:
            merged: List[str] = []
            prev_domains: List[str] = []
            for cl in clauses:
                cur_domains = _detect_clause_domains(cl)
                # Split only when the new clause introduces a distinct target application/domain!
                if merged and (not cur_domains or set(cur_domains) == set(prev_domains)):
                    merged[-1] = f"{merged[-1]}，然后{cl}"
                else:
                    merged.append(cl)
                    if cur_domains:
                        prev_domains = cur_domains
            if len(merged) >= 2 and all(len(m) >= 5 for m in merged):
                return merged[:5]

    return [raw]


_NEEDS_UPSTREAM_CONTEXT_RE = re.compile(
    r"(结果|标题|内容|状态|报错|告警|刚才|上一步|前序|上面|把它|这个|发给|发送|留言|写入|记到|记录|备忘|保存|粘贴|汇总)",
    re.IGNORECASE,
)


def execute_chained_subgoals(
    subgoals: List[str],
    run_stage_fn: Callable[[int, str, str], Dict[str, Any]],
) -> Dict[str, Any]:
    """Execute decomposed `subgoals` sequentially, passing Stage N's verified summary into Stage N+1.

    Injects upstream text into `enriched_sg` only when Stage N+1 references upstream context/messaging/notes
    (keeping self-contained deterministic goals like '在计算器中计算 24*25' clean for 0-VLM AX fast-paths!).
    Halts fail-closed on the first non-`PASS` stage (`REVIEW`/`FAIL`/`ERROR`/`TIMEOUT`).
    """
    stage_results: List[Dict[str, Any]] = []
    prev_summary = ""
    t0 = time.perf_counter()

    for idx, sg in enumerate(subgoals, start=1):
        enriched = sg
        if prev_summary and _NEEDS_UPSTREAM_CONTEXT_RE.search(sg):
            clean_prev = prev_summary
            if not re.search(r"(网址|链接|地址|url)", sg, re.IGNORECASE):
                clean_prev = re.sub(r"https?://\S+", "", clean_prev).strip()
            enriched = f"{sg}（前序阶段 S{idx - 1} 已完成结果摘要：{clean_prev[:180]}）"
        res = dict(run_stage_fn(idx, sg, enriched) or {})
        st = str(res.get("status") or ("PASS" if res.get("ok") else "REVIEW"))
        rsn = str(res.get("verdict_reason") or res.get("reason") or res.get("last_thought") or "")
        stage_results.append({
            "stage_index": idx,
            "subgoal": sg,
            "platform": res.get("platform", ""),
            "resolved_app": res.get("resolved_app", ""),
            "status": st,
            "verdict_reason": rsn,
            "duration_ms": res.get("duration_ms", 0.0),
            "evidence": res.get("evidence") or {},
        })
        if st != "PASS":
            return {
                "ok": False,
                "chained": True,
                "status": st,
                "completed_stages": idx - 1,
                "total_stages": len(subgoals),
                "halted_at_stage": idx,
                "verdict_reason": f"[多阶段串联停在 S{idx}/{len(subgoals)}] {rsn}",
                "stages": stage_results,
                "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "paused_browser_task": res.get("paused_browser_task") or "",
                "deferred_until_unlock": bool(res.get("deferred_until_unlock", False)),
                "deferred_id": str(res.get("deferred_id") or ""),
                "evidence": res.get("evidence") or {},
            }
        prev_summary = rsn or f"已完成 {sg[:48]}"

    combined_rsn = " -> ".join(f"[S{s['stage_index']}] {s['verdict_reason'][:72]}" for s in stage_results)
    return {
        "ok": True,
        "chained": True,
        "status": "PASS",
        "completed_stages": len(subgoals),
        "total_stages": len(subgoals),
        "verdict_reason": combined_rsn,
        "stages": stage_results,
        "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        "evidence": (stage_results[-1].get("evidence") or {}) if stage_results else {},
    }


def _paused_session_path(cache_dir: Optional[Path] = None) -> Path:
    root = Path(cache_dir) if cache_dir else (Path.home() / ".cache" / "omni-ui-pilot")
    root.mkdir(parents=True, exist_ok=True)
    return root / "paused_browser_session.json"


def _scrub_url_safe(url: str) -> str:
    return _REDACT_URL_QUERY_RE.sub(r"\1***", str(url or "").strip())


def save_paused_browser_session(
    task_name: str,
    platform: str,
    url: str,
    goal: str,
    reason: str,
    checkpoints: Optional[List[Dict[str, Any]]] = None,
    cache_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    p = _paused_session_path(cache_dir)
    rec = {
        "task_name": str(task_name or "").strip(),
        "platform": str(platform or "tabbit").strip(),
        "url": _scrub_url_safe(url),
        "original_goal": _REDACT_URL_QUERY_RE.sub(r"\1***", str(goal or "").strip())[:240],
        "pause_reason": str(reason or "")[:240],
        "checkpoints": list(checkpoints or [])[-8:],
        "saved_at": round(time.time(), 2),
    }
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(p)
    return rec


def load_paused_browser_session(max_age_sec: float = 1800.0, cache_dir: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    p = _paused_session_path(cache_dir)
    if not p.is_file():
        return None
    try:
        rec = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(rec, dict) or not rec.get("task_name"):
            return None
        age = time.time() - float(rec.get("saved_at") or 0.0)
        if age > max_age_sec:
            p.unlink(missing_ok=True)
            return None
        return rec
    except Exception:
        return None


def clear_paused_browser_session(cache_dir: Optional[Path] = None) -> None:
    try:
        _paused_session_path(cache_dir).unlink(missing_ok=True)
    except Exception:
        pass


def is_resume_paused_intent(goal: str, explicit_resume: bool = False) -> bool:
    if explicit_resume:
        return True
    g = str(goal or "").strip()
    if not g:
        return False
    return bool(_RESUME_GOAL_RE.search(g))


def build_resumed_goal(user_goal: str, paused_rec: Dict[str, Any]) -> str:
    orig = str(paused_rec.get("original_goal") or "").strip()
    ug = str(user_goal or "").strip()
    if not orig:
        return ug
    if len(ug) <= 18 or _RESUME_GOAL_RE.match(ug):
        return f"继续完成任务：{orig}（用户已在当前浏览器标签页完成验证码/人工确认，请直接基于当前已加载画面继续验证或执行后续操作，禁止重新跳转回登录页）"
    return f"{ug}（接续已打开标签页断点：{orig[:100]}）"


class TrajectoryCache:
    """Self-evolving verified UI step cache (0600 local file, DLP-safe, bounded 120-entry LRU)."""

    def __init__(self, cache_path: Optional[Path] = None, max_entries: int = 120) -> None:
        root = Path.home() / ".cache" / "omni-ui-pilot"
        root.mkdir(parents=True, exist_ok=True)
        self.path = Path(cache_path) if cache_path else (root / "trajectory_cache.json")
        self.max_entries = max(8, int(max_entries))

    @staticmethod
    def is_cacheable_goal(goal: str) -> bool:
        g = str(goal or "").strip()
        if not g or len(g) > 220:
            return False
        if _SENSITIVE_TRAJECTORY_SKIP_RE.search(g):
            return False
        return True

    @staticmethod
    def make_key(platform: str, app_or_url: str, goal: str) -> str:
        plat = str(platform or "").strip().lower()
        target = str(app_or_url or "").strip().lower()
        if target.startswith(("http://", "https://")):
            try:
                sp = urlsplit(target)
                target = f"{sp.scheme}://{sp.netloc}{sp.path}"
            except Exception:
                pass
        norm_goal = re.sub(r"\s+", " ", str(goal or "").strip().lower())
        digest = hashlib.sha256(f"{plat}|{target}|{norm_goal}".encode("utf-8")).hexdigest()[:24]
        return digest

    def _load_all(self) -> Dict[str, Dict[str, Any]]:
        if not self.path.is_file():
            return {}
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def _save_all(self, data: Dict[str, Dict[str, Any]]) -> None:
        if len(data) > self.max_entries:
            items = sorted(data.items(), key=lambda kv: float((kv[1] or {}).get("updated_at") or 0.0), reverse=True)
            data = dict(items[: self.max_entries])
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(self.path)

    def record_verified_steps(
        self,
        platform: str,
        app_or_url: str,
        goal: str,
        step_traces: List[Dict[str, Any]],
    ) -> bool:
        """Record semantic steps from a verified `PASS` run (excludes blind pixel clicks & sensitive goals)."""
        if not self.is_cacheable_goal(goal):
            return False
        clean_steps: List[Dict[str, Any]] = []
        for tr in (step_traces or []):
            if not tr.get("executed") or not tr.get("ok"):
                return False
            act = str(tr.get("action") or "")
            strat = str(tr.get("locator_strategy") or "")
            sel = dict(tr.get("selector") or {})
            if act in ("hotkey", "wait"):
                clean_steps.append({
                    "action": act,
                    "keys": list(tr.get("keys") or []),
                    "settle_ms": int(tr.get("settle_ms") or 60),
                })
            elif act in ("click", "double_click", "type_text", "paste_text"):
                # Only cache deterministic semantic selectors (role+name or ocr_text), NEVER fragile pixel coordinates!
                sem_sel = {k: v for k, v in sel.items() if k in ("role", "name", "name_contains", "ocr_text") and v}
                if not sem_sel and act in ("click", "double_click"):
                    if strat not in ("ui_tree_semantic", "ocr_subpixel"):
                        return False
                    return False
                txt = str(tr.get("text") or "")
                if _SENSITIVE_TRAJECTORY_SKIP_RE.search(txt):
                    return False
                clean_steps.append({
                    "action": act,
                    "selector": sem_sel,
                    "text": txt if act in ("type_text", "paste_text") else None,
                })
            else:
                return False
        if not (1 <= len(clean_steps) <= 8):
            return False
        key = self.make_key(platform, app_or_url, goal)
        data = self._load_all()
        prev_hits = int((data.get(key) or {}).get("hits") or 0)
        data[key] = {
            "platform": str(platform or ""),
            "steps": clean_steps,
            "hits": prev_hits,
            "updated_at": round(time.time(), 2),
        }
        self._save_all(data)
        return True

    def lookup(self, platform: str, app_or_url: str, goal: str) -> Optional[List[Dict[str, Any]]]:
        if not self.is_cacheable_goal(goal):
            return None
        key = self.make_key(platform, app_or_url, goal)
        data = self._load_all()
        rec = data.get(key)
        if not isinstance(rec, dict) or not isinstance(rec.get("steps"), list) or not rec["steps"]:
            return None
        rec["hits"] = int(rec.get("hits") or 0) + 1
        rec["updated_at"] = round(time.time(), 2)
        data[key] = rec
        try:
            self._save_all(data)
        except Exception:
            pass
        return list(rec["steps"])

    def invalidate(self, platform: str, app_or_url: str, goal: str) -> None:
        key = self.make_key(platform, app_or_url, goal)
        data = self._load_all()
        if key in data:
            del data[key]
            self._save_all(data)
