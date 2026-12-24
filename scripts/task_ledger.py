#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Durable Thread-Safe Async Background Task Ledger (`task_ledger.py`, v3.4.0).

Inspired by CUHK-Shenzhen's Jarvis Coordination Ledger (Arxiv:2610.23804):
tracks every live & recent desktop/vision/watch task in a tiny atomic JSON file
(`~/.cache/omni-ui-pilot/task_ledger.json`, 0600) so the user can ask
"刚才那个任务跑到哪了" mid-run in <2 ms without disturbing foreground execution.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

DEFAULT_LEDGER_PATH = Path.home() / ".cache" / "omni-ui-pilot" / "task_ledger.json"
_LEDGER_LOCK = threading.Lock()


def _load_unlocked(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            return [x for x in raw if isinstance(x, dict)]
    except Exception:
        pass
    return []


def _save_unlocked(entries: List[Dict[str, Any]], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(entries[:25], ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(path)


def record_task_start(
    goal: str,
    *,
    kind: str = "ACT",
    target_app: str = "",
    ledger_path: Optional[Path] = None,
) -> str:
    p = Path(ledger_path) if ledger_path else DEFAULT_LEDGER_PATH
    tid = f"t-{uuid.uuid4().hex[:8]}"
    now_ms = int(time.time() * 1000)
    entry = {
        "task_id": tid,
        "kind": str(kind or "ACT").upper(),
        "goal": str(goal or "").strip()[:160],
        "target_app": str(target_app or "").strip()[:48],
        "status": "RUNNING",
        "last_step": "已启动执行",
        "summary": "",
        "started_ms": now_ms,
        "updated_ms": now_ms,
        "duration_ms": 0.0,
    }
    with _LEDGER_LOCK:
        items = _load_unlocked(p)
        items.insert(0, entry)
        _save_unlocked(items, p)
    return tid


def record_task_progress(
    task_id: str,
    *,
    last_step: str,
    ledger_path: Optional[Path] = None,
) -> None:
    if not task_id:
        return
    p = Path(ledger_path) if ledger_path else DEFAULT_LEDGER_PATH
    now_ms = int(time.time() * 1000)
    with _LEDGER_LOCK:
        items = _load_unlocked(p)
        for it in items:
            if it.get("task_id") == task_id:
                it["last_step"] = str(last_step or "")[:140]
                it["updated_ms"] = now_ms
                it["duration_ms"] = round(max(0.0, float(now_ms - int(it.get("started_ms") or now_ms))), 1)
                break
        _save_unlocked(items, p)


def record_task_finish(
    task_id: str,
    *,
    status: str,
    summary: str = "",
    duration_ms: Optional[float] = None,
    ledger_path: Optional[Path] = None,
) -> None:
    if not task_id:
        return
    p = Path(ledger_path) if ledger_path else DEFAULT_LEDGER_PATH
    now_ms = int(time.time() * 1000)
    with _LEDGER_LOCK:
        items = _load_unlocked(p)
        for it in items:
            if it.get("task_id") == task_id:
                it["status"] = str(status or "PASS").upper()
                it["summary"] = str(summary or "")[:200]
                it["updated_ms"] = now_ms
                if duration_ms is not None:
                    it["duration_ms"] = round(float(duration_ms), 1)
                else:
                    it["duration_ms"] = round(max(0.0, float(now_ms - int(it.get("started_ms") or now_ms))), 1)
                break
        _save_unlocked(items, p)


def list_recent_tasks(
    limit: int = 8,
    *,
    ledger_path: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    p = Path(ledger_path) if ledger_path else DEFAULT_LEDGER_PATH
    with _LEDGER_LOCK:
        items = _load_unlocked(p)
    return items[: max(1, int(limit))]


def format_ledger_summary_zh(
    *,
    limit: int = 4,
    active_watches: Optional[List[Dict[str, Any]]] = None,
    ledger_path: Optional[Path] = None,
) -> str:
    items = list_recent_tasks(limit=limit, ledger_path=ledger_path)
    running = [x for x in items if x.get("status") == "RUNNING"]
    parts: List[str] = []
    if running:
        cur = running[0]
        sec = max(0.1, (int(time.time() * 1000) - int(cur.get("started_ms") or int(time.time() * 1000))) / 1000.0)
        parts.append(f"当前正在执行「{cur.get('goal', '')[:32]}」（已运行 {sec:.1f} 秒，阶段：{cur.get('last_step', '处理中')}）")
    elif items:
        latest = items[0]
        st_map = {"PASS": "已完成", "REVIEW": "待确认", "FAIL": "未通过", "ABORT": "已停止", "ERROR": "异常"}
        st_zh = st_map.get(str(latest.get("status") or ""), str(latest.get("status") or ""))
        dur_s = float(latest.get("duration_ms") or 0.0) / 1000.0
        tail = f"：{latest.get('summary', '')[:45]}" if latest.get("summary") else ""
        parts.append(f"最近一条任务「{latest.get('goal', '')[:30]}」{st_zh}（耗时 {dur_s:.1f} 秒）{tail}")
    else:
        parts.append("当前还没有正在运行或近期的任务记录")

    if active_watches:
        labels = [str(w.get("description") or w.get("condition") or "")[:24] for w in active_watches[:3]]
        parts.append(f"后台有 {len(active_watches)} 条盯屏哨兵监控中（{'；'.join(labels)}）")
    return "。".join(parts) + "。"
