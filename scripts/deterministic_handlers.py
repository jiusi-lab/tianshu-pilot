#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Modular Narrow Deterministic AX Handlers (macOS Finder Standard Folders/Search & Integer Calculator).

Decoupled from `stream_copilot.py` so the core general-purpose VLM streaming engine stays concise and
focused on cross-app visual/AX automation, while strict-background (`ax_only=True`) Finder/Calculator
flows remain independently testable and auditable.
"""

from __future__ import annotations

import operator
import re
import time
from fractions import Fraction
from typing import Any, Dict, List, Optional, Tuple

from protocol import ActionStep

_FINDER_FOLDER_ALIASES: Dict[str, Tuple[str, ...]] = {
    "应用程序": ("应用程序", "Applications"),
    "Applications": ("应用程序", "Applications"),
    "下载": ("下载", "Downloads"),
    "Downloads": ("下载", "Downloads"),
    "桌面": ("桌面", "Desktop"),
    "Desktop": ("桌面", "Desktop"),
    "文稿": ("文稿", "Documents"),
    "Documents": ("文稿", "Documents"),
}


def _finder_top_band(window_node: Any) -> float:
    """Return the logical y boundary of Finder's toolbar/search-field band."""
    return window_node.bounds[1] + max(50.0, window_node.bounds[3] * 0.12)


def _finder_scope_radio(nodes: List[Any], aliases: Tuple[str, ...]) -> Optional[Any]:
    wanted = {a.strip().casefold() for a in aliases}
    hits = [
        n for n in nodes
        if n.enabled and n.role == "radio"
        and str(n.name or "").strip('“”"\' ').strip().casefold() in wanted
    ]
    return hits[0] if len(hits) == 1 else None


def _finder_goal_spec(goal: str) -> Optional[Tuple[str, Optional[str]]]:
    """Parse a narrow, deterministic Finder goal into folder and optional query."""
    g = str(goal or "").strip()
    match = re.search(
        r"(?:在访达中)?(?:显示|进入|打开)\s*"
        r"(应用程序|Applications|下载|Downloads|桌面|Desktop|文稿|Documents)"
        r"\s*(?:文件夹|目录)?",
        g, flags=re.IGNORECASE,
    )
    if not match:
        return None
    folder = match.group(1)
    query = None
    qm = re.search(r"搜索(.*)$", g[len(match.group(0)):])
    if qm:
        raw = qm.group(1).strip(" ，,：:")
        raw = re.sub(r"^(?:包含|关键词(?:为)?|关键字(?:为)?)\s*", "", raw)
        raw = re.sub(r"(?:的)?文件[。.!?]?$", "", raw).strip().strip('“”"\'')
        query = raw or None
    return folder, query


def _finder_window_titles(runner: Any) -> List[str]:
    nodes = runner.driver.dump_ui_tree(app_name=runner.target_app)
    return [str(n.name or "").strip() for n in nodes if n.role == "window"]


def _finder_folder_matches(runner: Any, goal: str) -> bool:
    spec = _finder_goal_spec(goal)
    if not spec:
        return False
    titles = _finder_window_titles(runner)
    aliases = _FINDER_FOLDER_ALIASES.get(spec[0], (spec[0],))
    return len(titles) == 1 and titles[0] in aliases


def _verified_folder(runner: Any, goal: str) -> bool:
    if str(runner.target_app).lower() not in ("finder", "访达"):
        return False
    spec = _finder_goal_spec(goal)
    if not spec or spec[1] is not None:
        return False
    if not _finder_folder_matches(runner, goal):
        return False
    return True


def _finder_search_ready(runner: Any, goal: str, wait_ms: int = 0) -> bool:
    """Verify query field, folder scope and at least one visible result row."""
    if str(runner.target_app).lower() not in ("finder", "访达"):
        return False
    spec = _finder_goal_spec(goal)
    if not spec or not spec[1]:
        return False
    folder, query = spec
    aliases = _FINDER_FOLDER_ALIASES.get(folder, (folder,))
    deadline = time.monotonic() + max(0.0, float(wait_ms) / 1000.0)
    while True:
        nodes = runner.driver.dump_ui_tree(app_name=runner.target_app)
        windows = [n for n in nodes if n.role == "window"]
        ready = False
        if len(windows) == 1:
            win = windows[0]
            title = str(win.name or "")
            top_band = _finder_top_band(win)
            query_norm = query.strip().casefold()
            boxes = [
                n for n in nodes
                if n.role in ("textfield", "searchfield")
                and n.enabled
                and str(n.name or "").strip().casefold() == query_norm
                and n.bounds[1] <= top_band
            ]
            rows = [
                n for n in nodes
                if n.role == "textfield"
                and n.enabled
                and n.bounds[1] > top_band
                and str(n.name or "").strip()
            ]
            ready = (
                len(boxes) == 1
                and any(a in title for a in aliases)
                and len(rows) >= 1
            )
        if ready:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)


def _verified_finder_goal(runner: Any, goal: str, wait_ms: int = 0) -> bool:
    spec = _finder_goal_spec(goal)
    if not spec:
        return False
    if spec[1] is not None:
        return _finder_search_ready(runner, goal, wait_ms=wait_ms)
    return _verified_folder(runner, goal)


def _finder_success_reason(goal: str) -> str:
    spec = _finder_goal_spec(goal)
    if spec and spec[1] is not None:
        return "已独立核对搜索查询、范围和可见结果"
    return "已独立核对目标目录标题"


def _finder_search_via_ax(runner: Any, goal: str, session_state: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Focus and fill the unique top search field once, then verify results via AXValue."""
    if str(runner.target_app).lower() not in ("finder", "访达"):
        return None
    spec = _finder_goal_spec(goal)
    if not spec or not spec[1]:
        return None
    folder, query = spec
    aliases = _FINDER_FOLDER_ALIASES.get(folder, (folder,))
    q_norm = query.strip().casefold()
    nodes = runner.driver.dump_ui_tree(app_name=runner.target_app)
    windows = [n for n in nodes if n.role == "window"]
    if len(windows) != 1:
        return None
    win = windows[0]
    title = str(win.name or "")
    scope_ok = any(a in title for a in aliases)
    search_view = ("搜索" in title or "search" in title.lower())
    if not scope_ok:
        if not search_view or _finder_scope_radio(nodes, aliases) is None:
            return None
    top_band = _finder_top_band(win)
    fields = [
        n for n in nodes
        if n.role in ("textfield", "searchfield")
        and n.enabled
        and n.bounds[1] <= top_band
    ]
    if len(fields) != 1:
        return None
    field = fields[0]
    traces: List[Dict[str, Any]] = []
    executed = 0
    if not session_state.get("finder_search_focus_attempted"):
        session_state["finder_search_focus_attempted"] = True
        click_step = ActionStep(
            step_id="finder-search-focus",
            action="click",
            selector={"role": field.role, "name": field.name},
        )
        click_res = runner.execute_steps([click_step])
        c_traces = click_res.get("step_trace") or []
        traces.extend(c_traces)
        executed += sum(1 for t in c_traces if t.get("executed"))
        if click_res.get("circuit_breaker_events"):
            return {
                "done": False, "traces": traces, "executed": executed,
                "reason": "Finder 搜索框聚焦失败",
                "cb": click_res.get("circuit_breaker_events") or [],
            }
        fresh = runner.driver.dump_ui_tree(app_name=runner.target_app)
        fresh_fields = [
            n for n in fresh
            if n.role in ("textfield", "searchfield") and n.enabled and n.bounds[1] <= top_band
        ]
        if len(fresh_fields) == 1:
            field = fresh_fields[0]
        if str(field.name or "").strip().casefold() == q_norm:
            if _finder_search_ready(runner, goal, wait_ms=300):
                return {
                    "done": True, "traces": traces, "executed": executed,
                    "reason": _finder_success_reason(goal),
                }
    if session_state.get("finder_search_attempted"):
        return None
    session_state["finder_search_attempted"] = True
    step = ActionStep(
        step_id="finder-search-query",
        action="paste_text",
        selector={"role": field.role, "name": field.name},
        text=query,
        expected_change="micro",
    )
    result = runner.execute_steps([step])
    traces.extend(result.get("step_trace") or [])
    executed += sum(1 for t in (result.get("step_trace") or []) if t.get("executed"))
    all_cbs = list(result.get("circuit_breaker_events") or [])
    ready = executed > 0 and _finder_search_ready(runner, goal, wait_ms=350)
    if not ready and not session_state.get("finder_scope_attempted"):
        fresh = runner.driver.dump_ui_tree(app_name=runner.target_app)
        fresh_windows = [n for n in fresh if n.role == "window"]
        fresh_title = str(fresh_windows[0].name or "") if len(fresh_windows) == 1 else ""
        if not any(a in fresh_title for a in aliases):
            radio = _finder_scope_radio(fresh, aliases)
            if radio is not None:
                session_state["finder_scope_attempted"] = True
                scope_step = ActionStep(
                    step_id="finder-search-scope",
                    action="click",
                    selector={"role": "radio", "name": radio.name},
                )
                scope_result = runner.execute_steps([scope_step])
                scope_traces = scope_result.get("step_trace") or []
                traces.extend(scope_traces)
                executed += sum(1 for t in scope_traces if t.get("executed"))
                all_cbs.extend(scope_result.get("circuit_breaker_events") or [])
                if not scope_result.get("circuit_breaker_events"):
                    ready = executed > 0 and _finder_search_ready(runner, goal, wait_ms=1200)
        elif executed > 0:
            ready = _finder_search_ready(runner, goal, wait_ms=1100)
    return {
        "done": ready,
        "traces": traces,
        "executed": executed,
        "reason": _finder_success_reason(goal) if ready else "搜索查询写入后未确认可见结果",
        "cb": all_cbs,
        "status": result.get("status"),
    }


def _finder_enter_folder_via_ax(runner: Any, goal: str, session_state: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Click the exact standard Finder sidebar row for a parsed folder goal."""
    if str(runner.target_app).lower() not in ("finder", "访达"):
        return None
    spec = _finder_goal_spec(goal)
    if not spec:
        return None
    folder = spec[0]
    aliases = _FINDER_FOLDER_ALIASES.get(folder, (folder,))
    nodes = runner.driver.dump_ui_tree(app_name=runner.target_app)
    windows = [n for n in nodes if n.role == "window"]
    if len(windows) != 1:
        return None
    title = str(windows[0].name or "")
    if title in aliases:
        return None
    if spec[1] is not None and any(a in title for a in aliases):
        return None
    if session_state.get("finder_folder_attempted"):
        return None
    candidates = [
        n for n in nodes
        if n.enabled and n.role == "text"
        and str(n.name or "").strip().casefold() in {a.casefold() for a in aliases}
    ]
    if not candidates:
        return None
    if hasattr(runner.driver, "can_perform_background_ax_action"):
        actionable = [
            n for n in candidates
            if runner.driver.can_perform_background_ax_action(n.node_id)
        ]
        if len(actionable) != 1:
            return None
        chosen = actionable[0]
    else:
        chosen = candidates[0]
    session_state["finder_folder_attempted"] = True
    step = ActionStep(
        step_id="finder-folder",
        action="click",
        selector={"role": "text", "name": str(chosen.name or "").strip()},
    )
    result = runner.execute_steps([step])
    traces = result.get("step_trace") or []
    executed = sum(1 for t in traces if t.get("executed"))
    verified = False
    deadline = time.monotonic() + 0.9
    while executed > 0 and time.monotonic() <= deadline:
        if _finder_folder_matches(runner, goal):
            verified = True
            break
        time.sleep(0.08)
    complete = verified and _verified_finder_goal(runner, goal, wait_ms=0)
    return {
        "done": complete,
        "progress": verified and not complete,
        "traces": traces,
        "executed": executed,
        "reason": _finder_success_reason(goal) if complete else ("目录已切换，继续搜索" if verified else "访达目录切换未确认"),
        "cb": result.get("circuit_breaker_events") or [],
    }


def _calculator_plan(goal: str, display: str, proposed: str) -> Optional[Tuple[str, str, bool]]:
    """Validate one bounded integer operation independently of the model's answer."""
    g = re.sub(r"\s+", "", goal)
    match = re.fullmatch(
        r"(?:在计算器里|在计算器中|用计算器)?(?:计算)?(?:(\d{1,9})|(?:接着上一题的结果|把当前结果|当前结果|上次结果)再?)(乘以|除以|加上|减去|[+*/×÷-])(\d{1,9})",
        g,
    )
    if not match:
        return None
    left, symbol, right = match.groups()
    op = {"乘以": "*", "×": "*", "除以": "/", "÷": "/", "加上": "+", "减去": "-"}.get(symbol, symbol)
    expr = (left or "") + op + right + "="
    candidate = re.sub(r"\s+", "", proposed).replace("×", "*").replace("÷", "/")
    prefix = display.replace("×", "*").replace("÷", "/")
    allowed = {expr}
    if left and prefix == left + op:
        allowed.add(right + "=")
    if candidate not in allowed:
        return None
    if left is None and not re.fullmatch(r"-?\d{1,12}", display):
        return None
    if op == "/" and not int(right):
        return None
    fn = {"+": operator.add, "-": operator.sub, "*": operator.mul, "/": operator.truediv}[op]
    value = fn(Fraction(left or display), int(right))
    if value.denominator != 1 or abs(value) >= 10**12:
        return None
    return expr, str(value), left is not None


def _calculator_goal_expression(goal: str, display: str) -> Optional[Tuple[str, str, bool]]:
    """Parse a supported integer goal without consulting the remote model."""
    stripped = re.sub(r"（前序阶段[\s\S]*?）$", "", str(goal or ""))
    g = re.sub(r"\s+", "", stripped)
    match = re.fullmatch(
        r"(?:打开计算器(?:并|去)?|在计算器里|在计算器中|用计算器)?(?:计算|算一下|算)?"
        r"(?:(\d{1,9})|(?:接着上一题的结果|把当前结果|当前结果|上次结果)再?)"
        r"(乘以|除以|加上|减去|[+*/×÷-])(\d{1,9})[=＝。！!]?",
        g,
    )
    if not match:
        return None
    left, symbol, right = match.groups()
    op = {"乘以": "*", "×": "*", "除以": "/", "÷": "/", "加上": "+", "减去": "-"}.get(symbol, symbol)
    expr = (left or "") + op + right + "="
    if left is None and not re.fullmatch(r"-?\d{1,12}", display):
        return None
    if op == "/" and not int(right):
        return None
    fn = {"+": operator.add, "-": operator.sub, "*": operator.mul, "/": operator.truediv}[op]
    value = fn(Fraction(left or display), int(right))
    if value.denominator != 1 or abs(value) >= 10**12:
        return None
    return expr, str(value), left is not None


def _calc_display(nodes: List[Dict[str, Any]]) -> str:
    rows = [n for n in nodes if n.get("role") == "text"]

    def clean(row: Dict[str, Any]) -> str:
        return str(row.get("name") or "").replace(",", "").replace("−", "-").strip()

    if len(rows) == 1:
        return clean(rows[0])
    if len(rows) == 2 and all(len(n.get("bounds") or []) == 4 for n in rows):
        top, bottom = sorted(rows, key=lambda n: n["bounds"][1])
        if (
            top["bounds"][1] + top["bounds"][3] <= bottom["bounds"][1]
            and re.fullmatch(r"-?\d+[+*/×÷-]\d+", clean(top))
            and re.fullmatch(r"-?\d+", clean(bottom))
        ):
            return clean(bottom)
    return ""


def _apply_calculator_plan(
    runner: Any, goal: str, proposed: str, initial: str, notes: Optional[List[str]] = None
) -> Tuple[bool, List[Dict[str, Any]]]:
    """AX buttons only. Never emit keystrokes, retry a failed press, or trust done."""
    def observe() -> List[Dict[str, Any]]:
        return [n.to_compact_dict() for n in runner.driver.dump_ui_tree(app_name=runner.target_app)]

    traces: List[Dict[str, Any]] = []
    nodes = observe()
    display = _calc_display(nodes)
    for _ in range(3):
        if display:
            break
        # Handle macOS App Nap wake-up on idle background SwiftUI Calculator
        time.sleep(0.12)
        nodes = observe()
        display = _calc_display(nodes)
    plan = _calculator_plan(goal, display, proposed)

    def stop(code: str) -> Tuple[bool, List[Dict[str, Any]]]:
        if notes is not None:
            notes.append(code)
        return False, traces

    if not plan:
        return stop("CALC_PROPOSAL_MISMATCH")
    expr, expected, reset = plan
    # For continuations (`reset=False`), initial display MUST strictly match to prevent double-apply.
    # For fresh expressions (`reset=True`), tolerate empty pre-wake `initial` once `display` is readable.
    if not display or (display != initial and (not reset or bool(initial))):
        return stop("CALC_DISPLAY_CHANGED")
    labels = {
        "*": ("乘", "Multiply"),
        "/": ("除", "Divide"),
        "+": ("加", "Add"),
        "-": ("减", "Subtract"),
        "=": ("等于", "Equals"),
    }

    def press(names: Tuple[str, ...]) -> bool:
        hits = [n["name"] for n in nodes if n.get("role") == "button" and n.get("name") in names]
        if len(hits) != 1:
            return False
        step = ActionStep(
            step_id=f"calc-{len(traces)}",
            action="click",
            selector={"role": "button", "name": hits[0]},
            expected_change="micro",
        )
        result = runner.execute_steps([step], assertions=[])
        traces.extend(result.get("step_trace") or [])
        return (
            result.get("executed_step_count") == 1
            and not result.get("circuit_breaker_events")
            and result.get("status") not in ("FAIL", "ERROR", "TIMEOUT")
            and bool(traces)
            and bool(traces[-1].get("ok"))
        )

    prefix = display.replace("×", "*").replace("÷", "/")
    if reset and prefix.endswith(("*", "/", "+", "-")) and expr.startswith(prefix):
        expr = expr[len(prefix):]
    elif reset and display != "0":
        if not press(("全部清除", "清除", "清除所有", "All Clear", "Clear", "AC")):
            return stop("CALC_CLEAR_UNAVAILABLE")
        nodes = observe()
        if _calc_display(nodes) != "0":
            return stop("CALC_CLEAR_UNVERIFIED")
    for char in expr:
        before = _calc_display(nodes)
        if not press(labels.get(char, (char,))):
            return stop("CALC_PRESS_FAILED" if traces else "CALC_BUTTON_UNAVAILABLE")
        nodes = observe()
        if not _calc_display(nodes) or (char != "=" and _calc_display(nodes) == before):
            return stop("CALC_NO_PROGRESS")
    if _calc_display(nodes) != expected:
        return stop("CALC_RESULT_MISMATCH")
    return True, traces
