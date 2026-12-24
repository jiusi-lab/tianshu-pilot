#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Generalized <1 ms Zero-LLM Instant Command Grammar (`instant_commands.py`, v1.0.0).

Handles high-frequency bilingual (Chinese + English) single-intent desktop/browser commands
strictly locally in <1 ms parse / <30 ms dispatch — skipping VLM network RTT (~2.2 s) and
consuming 0 LLM tokens:
  - Scrolling (down/up/little/page/top/bottom)
  - Tab navigation (next/prev/new/close/reopen)
  - Navigation (refresh/hard-reload/back/forward)
  - Zoom (in/out/reset)
  - Safe repeat ("再来一次" / "repeat" / "again" — replays ONLY non-destructive repeatable commands)
  - Direct domain / URL opening ("打开 github.com" / "open docs.python.org" — strictly single-intent)

Any multi-step goal or action with follow-up intent (login/click/search/export/send) returns None
immediately so it flows cleanly to the full VLM/AX planner without false-positive hijacking.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from protocol import ActionStep

DEFAULT_LAST_INSTANT_PATH = Path.home() / ".cache" / "omni-ui-pilot" / "last_instant_cmd.json"

_POLITE_PREFIX_RE = re.compile(
    r"^\s*(?:(?:帮我|请帮我|麻烦|请|把(?:当前)?(?:页面|网页|窗口)?|给(?:我)?|please\s+|can\s+you\s+)+)",
    flags=re.IGNORECASE,
)
_TRAILING_PUNCT_RE = re.compile(r"[\s。！!？?,.，、~～]+$")

# Multi-step / compound goal guards — NEVER hijack compound goals into an instant command!
_COMPOUND_GUARD_RE = re.compile(
    r"(?:然后|并且|并(?:登录|登陆|输入|点击|搜索|查询|发送|导出|下载|填写|提交|截图|确认|检查|核对|验证)|"
    r"登录|登陆|确认|检查|核对|验证|截图|留给我看|保持打开|"
    r"之后|接着|and\s+then|then\s+|login|sign\s*in|search\s+for|click\s+|fill\s+|verify\s+|check\s+)",
    flags=re.IGNORECASE,
)

# Scroll patterns
_SCROLL_TOP_RE = re.compile(
    r"^(?:(?:滚|滚动|滑|滑动|拉|回|跳)到(?:最)?(?:顶部|顶端|页首|开头)|回到顶部|scroll\s+to\s+top|top\s+of\s+page)$",
    flags=re.IGNORECASE,
)
_SCROLL_BOTTOM_RE = re.compile(
    r"^(?:(?:滚|滚动|滑|滑动|拉|跳)到(?:最)?(?:底部|底端|页尾|末尾)|拉到底|scroll\s+to\s+bottom|bottom\s+of\s+page)$",
    flags=re.IGNORECASE,
)
_SCROLL_DOWN_RE = re.compile(
    r"^(?:(?:向|往)下(?:滚|滚动|滑|滑动|翻)(?:动)?(?:(?P<amt>一点点?|一下|一丢丢|半页|一页|一大段|很多|多一点))?|"
    r"下(?:滚|滑|翻)(?:一点|一下|一页)?|"
    r"scroll\s+down(?:\s+(?P<en_amt>a\s+bit|slightly|a\s+little|more|a\s+lot|one\s+page))?|"
    r"page\s+down)$",
    flags=re.IGNORECASE,
)
_SCROLL_UP_RE = re.compile(
    r"^(?:(?:向|往)上(?:滚|滚动|滑|滑动|翻)(?:动)?(?:(?P<amt>一点点?|一下|一丢丢|半页|一页|一大段|很多|多一点))?|"
    r"上(?:滚|滑|翻)(?:一点|一下|一页)?|"
    r"scroll\s+up(?:\s+(?P<en_amt>a\s+bit|slightly|a\s+little|more|a\s+lot|one\s+page))?|"
    r"page\s+up)$",
    flags=re.IGNORECASE,
)

# Tab navigation
_NEXT_TAB_RE = re.compile(
    r"^(?:(?:切到?|切换到?|看|跳到?)?下一个(?:标签页?|tab)|往右切(?:换)?标签页?|next\s+tab)$",
    flags=re.IGNORECASE,
)
_PREV_TAB_RE = re.compile(
    r"^(?:(?:切到?|切换到?|看|回|跳到?)?上一个(?:标签页?|tab)|往左切(?:换)?标签页?|prev(?:ious)?\s+tab)$",
    flags=re.IGNORECASE,
)
_NEW_TAB_RE = re.compile(
    r"^(?:(?:新开|新建|打开)(?:一个|个)?新?(?:标签页?|tab)|new\s+tab)$",
    flags=re.IGNORECASE,
)
_CLOSE_TAB_RE = re.compile(
    r"^(?:(?:关闭|关掉|关了)(?:当前|这个)?(?:标签页?|tab)|close\s+(?:this\s+|current\s+)?tab)$",
    flags=re.IGNORECASE,
)
_REOPEN_TAB_RE = re.compile(
    r"^(?:(?:恢复|重新打开)(?:刚关的|关闭的|上一个)?(?:标签页?|tab)|reopen\s+(?:closed\s+)?tab)$",
    flags=re.IGNORECASE,
)

# Navigation
_HARD_REFRESH_RE = re.compile(
    r"^(?:强制刷新(?:页面|网页)?|硬刷新|清缓存刷新|hard\s+(?:refresh|reload))$",
    flags=re.IGNORECASE,
)
_REFRESH_RE = re.compile(
    r"^(?:刷新(?:一下|页面|网页|当前页)?|重新加载|refresh(?:\s+page)?|reload(?:\s+page)?)$",
    flags=re.IGNORECASE,
)
_GO_BACK_RE = re.compile(
    r"^(?:(?:页面|网页)?(?:后退|退回|返回上一页)|上一页|go\s+back|navigate\s+back)$",
    flags=re.IGNORECASE,
)
_GO_FORWARD_RE = re.compile(
    r"^(?:(?:页面|网页)?(?:前进|前进一页)|go\s+forward|navigate\s+forward)$",
    flags=re.IGNORECASE,
)

# Zoom
_ZOOM_IN_RE = re.compile(
    r"^(?:(?:再)?(?:页面|字体|画面)?放大(?:一点|一下|一次|些)?|zoom\s+in(?:\s+(?:a\s+bit|more|again))?)$",
    flags=re.IGNORECASE,
)
_ZOOM_OUT_RE = re.compile(
    r"^(?:(?:再)?(?:页面|字体|画面)?缩小(?:一点|一下|一次|些)?|zoom\s+out(?:\s+(?:a\s+bit|more|again))?)$",
    flags=re.IGNORECASE,
)
_ZOOM_RESET_RE = re.compile(
    r"^(?:(?:重置|恢复)(?:默认)?缩放|恢复\s*100%|reset\s+zoom|actual\s+size)$",
    flags=re.IGNORECASE,
)

# Repeat last instant command (split generic repeat vs scroll-specific repeat so "再滚一次" never replays zoom!)
_REPEAT_SCROLL_RE = re.compile(
    r"^(?:再(?:滚|滑|翻)一[次下点]|继续(?:滚|滑|翻)|scroll\s+again|keep\s+scrolling)$",
    flags=re.IGNORECASE,
)
_REPEAT_RE = re.compile(
    r"^(?:再来一[次下步]|重复上[一]?次|repeat(?:\s+that)?|again|once\s+more|do\s+that\s+again)$",
    flags=re.IGNORECASE,
)

# Direct single-intent URL / domain open (must contain explicit scheme or valid public-style TLD!)
_OPEN_URL_RE = re.compile(
    r"^(?:(?:打开|访问|前往|跳转到?|open|go\s+to|visit)\s+)"
    r"(?P<target>(?:https?://[^\s，,。]+)|(?:(?:[A-Za-z0-9-]+\.)+(?:com|org|net|io|dev|ai|cn|edu|gov|app|co|me|cc|tv|xyz)(?::\d{2,5})?(?:/[^\s，,。]*)?))$",
    flags=re.IGNORECASE,
)


@dataclass
class InstantCommand:
    intent: str
    description: str
    steps: List[ActionStep] = field(default_factory=list)
    open_url: str = ""
    repeatable: bool = True
    parse_ms: float = 0.0
    raw_goal: str = ""

    def to_cache_dict(self) -> Dict[str, Any]:
        return {
            "intent": self.intent,
            "description": self.description,
            "raw_goal": self.raw_goal,
            "repeatable": self.repeatable,
            "updated_ms": int(time.time() * 1000),
        }


def _primary_mod(platform_name: str = "") -> str:
    p = (platform_name or "").strip().lower()
    if p in ("windows", "linux"):
        return "ctrl"
    if p in ("macos", "darwin"):
        return "cmd"
    return "cmd" if sys.platform == "darwin" else "ctrl"


def _scroll_magnitude(amt: Optional[str], en_amt: Optional[str], raw: str) -> int:
    a = (amt or "").strip()
    ea = (en_amt or "").strip().lower()
    low = raw.lower()
    if a in ("一点", "一点点", "一下", "一丢丢") or ea in ("a bit", "slightly", "a little"):
        return 320
    if a in ("一页", "一大段", "很多", "多一点") or ea in ("more", "a lot", "one page") or "page " in low:
        return 920
    if a == "半页":
        return 560
    return 520


def _load_last_instant_goal(cache_path: Optional[Path] = None) -> Optional[str]:
    p = cache_path or DEFAULT_LAST_INSTANT_PATH
    try:
        if not p.is_file():
            return None
        d = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(d, dict) or not d.get("repeatable"):
            return None
        # Expire stale repeat state after 10 minutes
        if (time.time() * 1000.0 - float(d.get("updated_ms") or 0.0)) > 600_000.0:
            return None
        rg = str(d.get("raw_goal") or "").strip()
        return rg or None
    except Exception:
        return None


def _save_last_instant_cmd(cmd: InstantCommand, cache_path: Optional[Path] = None) -> None:
    if not cmd.repeatable or not cmd.raw_goal:
        return
    p = cache_path or DEFAULT_LAST_INSTANT_PATH
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(cmd.to_cache_dict(), ensure_ascii=False), encoding="utf-8")
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass
    except Exception:
        pass


def parse_instant_command(
    goal: str,
    *,
    platform_name: str = "",
    last_command_goal: Optional[str] = None,
    cache_path: Optional[Path] = None,
) -> Optional[InstantCommand]:
    """Parse a high-frequency single-intent command in <1 ms without touching any LLM."""
    t0 = time.perf_counter()
    raw = str(goal or "").strip()
    if not raw or len(raw) > 120:
        return None
    if _COMPOUND_GUARD_RE.search(raw):
        return None

    clean = _TRAILING_PUNCT_RE.sub("", _POLITE_PREFIX_RE.sub("", raw)).strip()
    if not clean:
        return None

    mod = _primary_mod(platform_name)

    # Scroll-specific repeat ("再滚一次"/"继续滑"): replay ONLY if previous command was scroll, else default scroll_down
    if _REPEAT_SCROLL_RE.match(clean):
        prev_goal = last_command_goal or _load_last_instant_goal(cache_path=cache_path)
        if prev_goal and not _REPEAT_SCROLL_RE.match(prev_goal) and not _REPEAT_RE.match(prev_goal):
            replayed = parse_instant_command(prev_goal, platform_name=platform_name, last_command_goal=None, cache_path=cache_path)
            if replayed is not None and replayed.repeatable and replayed.intent.startswith("scroll_"):
                replayed.intent = f"repeat:{replayed.intent}"
                replayed.description = f"继续滚动：{replayed.description}"
                replayed.parse_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                return replayed
        return InstantCommand(
            intent="scroll_down",
            description="继续向下滚动 420px",
            steps=[ActionStep("INST-SCROLL-CONT", "scroll", delta_y=420.0, expected_change="none", settle_ms=60)],
            repeatable=True,
            parse_ms=round((time.perf_counter() - t0) * 1000.0, 3),
            raw_goal="向下滚一点",
        )

    # Generic repeat last repeatable command ("再来一次"/"repeat")
    if _REPEAT_RE.match(clean):
        prev_goal = last_command_goal or _load_last_instant_goal(cache_path=cache_path)
        if not prev_goal or _REPEAT_RE.match(_TRAILING_PUNCT_RE.sub("", _POLITE_PREFIX_RE.sub("", prev_goal)).strip()):
            return None
        replayed = parse_instant_command(
            prev_goal,
            platform_name=platform_name,
            last_command_goal=None,
            cache_path=cache_path,
        )
        if replayed is None or not replayed.repeatable:
            return None
        replayed.intent = f"repeat:{replayed.intent}"
        replayed.description = f"重复执行：{replayed.description}"
        replayed.parse_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return replayed

    def _mk(intent: str, desc: str, steps: List[ActionStep], *, open_url: str = "", repeatable: bool = True) -> InstantCommand:
        return InstantCommand(
            intent=intent,
            description=desc,
            steps=steps,
            open_url=open_url,
            repeatable=repeatable,
            parse_ms=round((time.perf_counter() - t0) * 1000.0, 3),
            raw_goal=clean,
        )

    if _SCROLL_TOP_RE.match(clean):
        keys = ["cmd", "up"] if mod == "cmd" else ["ctrl", "home"]
        return _mk("scroll_top", "滚动至页面顶部", [ActionStep("INST-SCROLL-TOP", "hotkey", keys=keys, expected_change="none", settle_ms=80)])

    if _SCROLL_BOTTOM_RE.match(clean):
        keys = ["cmd", "down"] if mod == "cmd" else ["ctrl", "end"]
        return _mk("scroll_bottom", "滚动至页面底部", [ActionStep("INST-SCROLL-BOT", "hotkey", keys=keys, expected_change="none", settle_ms=80)])

    m_sd = _SCROLL_DOWN_RE.match(clean)
    if m_sd:
        dy = _scroll_magnitude(m_sd.group("amt"), m_sd.group("en_amt"), clean)
        return _mk("scroll_down", f"向下滚动 {dy}px", [ActionStep("INST-SCROLL-DN", "scroll", delta_y=float(dy), expected_change="none", settle_ms=60)])

    m_su = _SCROLL_UP_RE.match(clean)
    if m_su:
        dy = _scroll_magnitude(m_su.group("amt"), m_su.group("en_amt"), clean)
        return _mk("scroll_up", f"向上滚动 {dy}px", [ActionStep("INST-SCROLL-UP", "scroll", delta_y=float(-dy), expected_change="none", settle_ms=60)])

    if _NEXT_TAB_RE.match(clean):
        return _mk("next_tab", "切换到下一个标签页", [ActionStep("INST-TAB-NEXT", "hotkey", keys=["ctrl", "tab"], expected_change="none", settle_ms=80)])

    if _PREV_TAB_RE.match(clean):
        return _mk("prev_tab", "切换到上一个标签页", [ActionStep("INST-TAB-PREV", "hotkey", keys=["ctrl", "shift", "tab"], expected_change="none", settle_ms=80)])

    if _NEW_TAB_RE.match(clean):
        return _mk("new_tab", "新建标签页", [ActionStep("INST-TAB-NEW", "hotkey", keys=[mod, "t"], expected_change="none", settle_ms=100)], repeatable=False)

    if _CLOSE_TAB_RE.match(clean):
        return _mk(
            "close_tab",
            "关闭当前标签页",
            [ActionStep("INST-TAB-CLOSE", "hotkey", keys=[mod, "w"], risk_hint="关闭标签页 close_tab", expected_change="none", settle_ms=100)],
            repeatable=False,
        )

    if _REOPEN_TAB_RE.match(clean):
        return _mk("reopen_tab", "恢复刚关闭的标签页", [ActionStep("INST-TAB-REOPEN", "hotkey", keys=[mod, "shift", "t"], expected_change="none", settle_ms=120)], repeatable=False)

    if _HARD_REFRESH_RE.match(clean):
        return _mk("hard_refresh", "强制刷新当前页面", [ActionStep("INST-RELOAD-HARD", "hotkey", keys=[mod, "shift", "r"], expected_change="none", settle_ms=180)])

    if _REFRESH_RE.match(clean):
        return _mk("refresh", "刷新当前页面", [ActionStep("INST-RELOAD", "hotkey", keys=[mod, "r"], expected_change="none", settle_ms=150)])

    if _GO_BACK_RE.match(clean):
        keys = ["cmd", "["] if mod == "cmd" else ["alt", "left"]
        return _mk("go_back", "后退至上一页", [ActionStep("INST-BACK", "hotkey", keys=keys, expected_change="none", settle_ms=120)])

    if _GO_FORWARD_RE.match(clean):
        keys = ["cmd", "]"] if mod == "cmd" else ["alt", "right"]
        return _mk("go_forward", "前进至下一页", [ActionStep("INST-FWD", "hotkey", keys=keys, expected_change="none", settle_ms=120)])

    if _ZOOM_IN_RE.match(clean):
        return _mk("zoom_in", "放大视图", [ActionStep("INST-ZOOM-IN", "hotkey", keys=[mod, "="], expected_change="none", settle_ms=60)])

    if _ZOOM_OUT_RE.match(clean):
        return _mk("zoom_out", "缩小视图", [ActionStep("INST-ZOOM-OUT", "hotkey", keys=[mod, "-"], expected_change="none", settle_ms=60)])

    if _ZOOM_RESET_RE.match(clean):
        return _mk("zoom_reset", "重置视图缩放为 100%", [ActionStep("INST-ZOOM-RST", "hotkey", keys=[mod, "0"], expected_change="none", settle_ms=60)], repeatable=False)

    m_url = _OPEN_URL_RE.match(clean)
    if m_url:
        tgt = m_url.group("target").strip().rstrip(".,;:")
        if not re.match(r"^https?://", tgt, flags=re.IGNORECASE):
            tgt = f"https://{tgt}"
        return _mk("open_url", f"直达网址 {tgt}", [], open_url=tgt, repeatable=False)

    return None


def try_execute_instant_command(
    runner: Any,
    goal: str,
    *,
    session_state: Optional[Dict[str, Any]] = None,
    cache_path: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """Attempt zero-LLM instant execution before entering the VLM planner loop.

    Returns a standard copilot result dict if matched and executed; otherwise returns None.
    """
    plat = str(getattr(runner.driver, "platform_name", "") or "")
    last_g = (session_state or {}).get("_last_instant_goal")
    cmd = parse_instant_command(goal, platform_name=plat, last_command_goal=last_g, cache_path=cache_path)
    if cmd is None:
        return None

    t0 = time.perf_counter()
    if cmd.open_url:
        if hasattr(runner.driver, "open_url"):
            try:
                from jev_safety_gate import enforce_domain_permission_fence
                fenced_perm, fence_rsn = enforce_domain_permission_fence(
                    getattr(runner, "permission_mode", "standard"), cmd.open_url
                )
                if fence_rsn and fenced_perm != getattr(runner, "permission_mode", "standard"):
                    runner.permission_mode = fenced_perm
            except Exception:
                pass
            try:
                runner.driver.open_url(cmd.open_url)
            except TypeError:
                runner.driver.open_url(cmd.open_url)
            dur_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return {
                "status": "PASS",
                "reason": f"零 LLM 瞬时直达：{cmd.description}",
                "verdict_reason": f"零 LLM 瞬时直达：{cmd.description}",
                "last_thought": cmd.description,
                "fast_path": "instant_zero_llm_command",
                "instant_intent": cmd.intent,
                "instant_parse_ms": cmd.parse_ms,
                "rounds_executed": 0,
                "executed_step_count": 1,
                "total_step_count": 1,
                "step_trace": [{
                    "step_id": "INST-OPEN-URL",
                    "action": "open_url",
                    "executed": True,
                    "locator_strategy": "instant_grammar",
                    "step_brief": cmd.open_url[:80],
                    "clocks_ms": {"grounding_ms": cmd.parse_ms, "safety_ms": 0.0, "dispatch_ms": dur_ms, "app_settle_ms": 0.0},
                }],
                "rounds": [{
                    "round": 0,
                    "fast_path": "instant_zero_llm_command",
                    "intent": cmd.intent,
                    "parse_ms": cmd.parse_ms,
                    "total_round_ms": dur_ms,
                    "executed": 1,
                    "thought": cmd.description,
                }],
                "skipped_idle_frames": 0,
            }
        return None

    # Execute steps through ChunkRunner so ALL safety gates (readonly/L1/seat-mutex) remain enforced!
    exec_res = runner.execute_steps(cmd.steps, assertions=[])
    dur_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    cbs = list(exec_res.get("circuit_breaker_events") or [])
    exec_cnt = int(exec_res.get("executed_step_count") or 0)
    traces = list(exec_res.get("step_trace") or [])
    blocked = exec_res.get("status") in ("REVIEW", "FAIL", "ERROR") or any("SAFETY_BLOCK" in str(ev) for ev in cbs)
    if not blocked and exec_cnt > 0:
        _save_last_instant_cmd(cmd, cache_path=cache_path)
        if session_state is not None and cmd.repeatable:
            session_state["_last_instant_goal"] = cmd.raw_goal

    status_out = "REVIEW" if blocked else ("PASS" if exec_cnt > 0 else "FAIL")
    reason_out = (
        f"瞬时指令已被安全门禁拦截：{cbs[0] if cbs else exec_res.get('verdict_reason', '')}"
        if blocked
        else f"零 LLM 瞬时执行完成（{cmd.parse_ms:.2f}ms 解析 / {dur_ms:.1f}ms 总耗时）：{cmd.description}"
    )
    return {
        "status": status_out,
        "reason": reason_out,
        "verdict_reason": reason_out,
        "last_thought": cmd.description,
        "fast_path": "instant_zero_llm_command",
        "instant_intent": cmd.intent,
        "instant_parse_ms": cmd.parse_ms,
        "rounds_executed": 0,
        "executed_step_count": exec_cnt,
        "total_step_count": len(cmd.steps),
        "step_trace": traces,
        "circuit_breaker_events": cbs,
        "rounds": [{
            "round": 0,
            "fast_path": "instant_zero_llm_command",
            "intent": cmd.intent,
            "parse_ms": cmd.parse_ms,
            "total_round_ms": dur_ms,
            "executed": exec_cnt,
            "thought": cmd.description,
            "cb": cbs,
        }],
        "skipped_idle_frames": 0,
    }
