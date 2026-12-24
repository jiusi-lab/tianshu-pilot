#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Single-File Offline Interactive Timeline Replay HTML Report Generator (`html_report_generator.py`).

Zero external CDN dependencies, 0% idle CPU, self-contained base64 visual evidence:
  - Interactive Step Timeline Scrubber + Play/Pause (`←` / `→` / `Space`)
  - Precision SVG Target Reticle mapped from `target_logical_xy` & `window_logical_bounds`
  - Six-Clock Telemetry Waterfall (`capture / grounding / safety / dispatch / app_settle / verify`)
  - QA-1..QA-4 Anti-False-Green Gate Badges, Assertions Inspector & Dark/Light Toggle
"""

from __future__ import annotations

import base64
import html
import io
import json
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import unquote

from PIL import Image


def _resolve_local_file(uri_or_rel: str, base_dir: Path) -> Optional[Path]:
    if not uri_or_rel:
        return None
    s = str(uri_or_rel).strip()
    if s.startswith("file://"):
        p = Path(unquote(s[len("file://") :]))
        return p if p.is_file() else None
    cand = Path(s)
    if cand.is_file():
        return cand
    cand2 = base_dir / s
    if cand2.is_file():
        return cand2
    return None


def _encode_image_data_uri(img_path: Optional[Path], max_long_edge: int = 1120, quality: int = 78) -> str:
    if img_path is None or not img_path.is_file():
        return ""
    try:
        with Image.open(img_path) as im:
            rgb = im.convert("RGB")
            w, h = rgb.size
            longest = max(w, h)
            if longest > max_long_edge and longest > 0:
                ratio = max_long_edge / float(longest)
                rgb = rgb.resize((max(1, int(w * ratio)), max(1, int(h * ratio))), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=quality, optimize=True)
            b64 = base64.b64encode(buf.getvalue()).decode("ascii")
            return f"data:image/jpeg;base64,{b64}"
    except Exception:
        return ""


def _compute_qa_gates(record: Dict[str, Any]) -> List[Dict[str, Any]]:
    traces = record.get("step_trace") or []
    assertions = record.get("assertions") or []
    status = str(record.get("status") or "REVIEW")
    qa_mode = bool(record.get("qa_mode", True))

    any_unmatched = any(
        (not tr.get("executed")) or str(tr.get("locator_strategy", "")) == "none"
        for tr in traces
    )
    qa1_ok = (len(traces) > 0) and (not any_unmatched)

    must_asserts = [a for a in assertions if a.get("must_pass", True)]
    if len(must_asserts) > 0:
        qa2_ok = all(bool(a.get("passed")) for a in must_asserts)
        qa2_state = "ok" if qa2_ok else "bad"
        qa2_detail = f"{sum(1 for a in must_asserts if a.get('passed'))}/{len(must_asserts)} 必过断言命中"
    elif qa_mode:
        qa2_ok = False
        qa2_state = "bad"
        qa2_detail = "0/0 必过断言缺失 (QA-2 阻断)"
    else:
        qa2_ok = True
        qa2_state = "na"
        qa2_detail = "未配置独立断言（非 QA 模式）"

    healed_cnt = sum(1 for tr in traces if tr.get("healed"))
    qa3_ok = healed_cnt == 0

    qa4_ok = status == "PASS"

    return [
        {"id": "QA-1", "name": "零命中阻断", "ok": qa1_ok, "state": ("ok" if qa1_ok else "bad"), "detail": "全步精准命中" if qa1_ok else "存在未执行/未定位步骤"},
        {"id": "QA-2", "name": "终态实测断言", "ok": qa2_ok, "state": qa2_state, "detail": qa2_detail},
        {"id": "QA-3", "name": "坐标漂移监控", "ok": qa3_ok, "state": ("ok" if qa3_ok else "bad"), "detail": "0 处自愈漂移" if qa3_ok else f"检出 {healed_cnt} 处坐标漂移"},
        {"id": "QA-4", "name": "零信任复算", "ok": qa4_ok, "state": ("ok" if qa4_ok else "bad"), "detail": f"五态终判: {status}"},
    ]


def generate_html_replay_report(
    record: Dict[str, Any],
    base_dir: Path,
    out_html_path: Path,
    recipe_title: str = "",
) -> Path:
    """Render an offline self-contained timeline replay HTML file from an `execution_record.json` dict."""
    base_dir = Path(base_dir).resolve()
    out_html_path = Path(out_html_path).resolve()
    out_html_path.parent.mkdir(parents=True, exist_ok=True)

    ev = record.get("evidence") or {}
    before_uri = _encode_image_data_uri(_resolve_local_file(str(ev.get("frame_before") or ""), base_dir))
    after_uri = _encode_image_data_uri(_resolve_local_file(str(ev.get("frame_after") or ""), base_dir))

    win_bounds = record.get("window_logical_bounds") or [0.0, 0.0, 1280.0, 800.0]
    ox, oy, lw, lh = (
        float(win_bounds[0]),
        float(win_bounds[1]),
        max(1.0, float(win_bounds[2])),
        max(1.0, float(win_bounds[3])),
    )

    timeline_frames: List[Dict[str, Any]] = []
    if before_uri:
        timeline_frames.append(
            {
                "kind": "initial",
                "step_id": "BEFORE",
                "action": "initial_capture",
                "ok": True,
                "executed": True,
                "locator_strategy": "ram_capture",
                "healed": False,
                "latency_ms": float((record.get("six_clocks_ms") or {}).get("capture_ms", 0.0)),
                "circuit_breaker": "NONE",
                "safety_gate": "ALLOW",
                "error": "",
                "clocks_ms": {},
                "xy_pct": None,
                "xy_raw": None,
                "image_uri": before_uri,
            }
        )

    for idx, tr in enumerate(record.get("step_trace") or []):
        snap_uri = _encode_image_data_uri(_resolve_local_file(str(tr.get("frame_snapshot") or ""), base_dir))
        snap_fallback_note = ""
        if not snap_uri:
            snap_uri = before_uri or after_uri
            snap_fallback_note = "未单独截帧，展示最近画面"
        xy = tr.get("target_logical_xy")
        xy_pct = None
        if isinstance(xy, (list, tuple)) and len(xy) == 2:
            px = max(0.0, min(100.0, ((float(xy[0]) - ox) / lw) * 100.0))
            py = max(0.0, min(100.0, ((float(xy[1]) - oy) / lh) * 100.0))
            xy_pct = [round(px, 2), round(py, 2)]
        timeline_frames.append(
            {
                "kind": "step",
                "index": idx + 1,
                "step_id": str(tr.get("step_id") or f"STEP-{idx+1}"),
                "action": str(tr.get("action") or ""),
                "step_brief": str(tr.get("step_brief") or ""),
                "ok": bool(tr.get("ok")),
                "executed": bool(tr.get("executed")),
                "locator_strategy": str(tr.get("locator_strategy") or "none"),
                "healed": bool(tr.get("healed")),
                "latency_ms": float(tr.get("latency_ms") or 0.0),
                "dhash_delta": int(tr.get("dhash_delta") or 0),
                "circuit_breaker": str(tr.get("circuit_breaker") or "NONE"),
                "safety_gate": str(tr.get("safety_gate") or "ALLOW"),
                "error": str(tr.get("error") or ""),
                "clocks_ms": dict(tr.get("clocks_ms") or {}),
                "xy_pct": xy_pct,
                "xy_raw": list(xy) if isinstance(xy, (list, tuple)) and len(xy) == 2 else None,
                "image_uri": snap_uri,
                "snap_note": snap_fallback_note,
            }
        )

    if after_uri:
        timeline_frames.append(
            {
                "kind": "final",
                "step_id": "AFTER (QA-2)",
                "action": "reobserve_verify",
                "ok": str(record.get("status")) == "PASS",
                "executed": True,
                "locator_strategy": "reobserve",
                "healed": False,
                "latency_ms": float((record.get("six_clocks_ms") or {}).get("verify_ms", 0.0)),
                "circuit_breaker": "NONE",
                "safety_gate": "VERIFY",
                "error": "",
                "clocks_ms": {},
                "xy_pct": None,
                "xy_raw": None,
                "image_uri": after_uri,
            }
        )

    payload = {
        "title": recipe_title or str(record.get("recipe") or "Omni-UI-Pilot Replay Report"),
        "status": str(record.get("status") or "REVIEW"),
        "attribution": str(record.get("attribution") or "NONE"),
        "verdict_reason": str(record.get("verdict_reason") or ""),
        "platform": str(record.get("platform") or "unknown"),
        "background_mode": bool(record.get("background_mode", False)),
        "permission_mode": str(record.get("permission_mode") or "standard"),
        "scene_profile": str(record.get("scene_profile") or "office_qa"),
        "duration_ms": float(record.get("duration_ms") or 0.0),
        "effective_apm": float(record.get("effective_actions_per_min") or 0.0),
        "executed_step_count": int(record.get("executed_step_count") or 0),
        "total_step_count": int(record.get("total_step_count") or 0),
        "six_clocks_ms": dict(record.get("six_clocks_ms") or {}),
        "qa_gates": _compute_qa_gates(record),
        "assertions": list(record.get("assertions") or []),
        "network_anomalies": list(record.get("network_anomalies") or []),
        "downloads": list(record.get("downloads") or []),
        "circuit_breaker_events": list(record.get("circuit_breaker_events") or []),
        "frames": timeline_frames,
        "raw_json": json.dumps(record, ensure_ascii=False, indent=2),
    }

    safe_json = json.dumps(payload, ensure_ascii=False).replace("</script>", "<\\/script>")
    safe_title = html.escape(payload["title"])

    doc = f"""<!doctype html>
<html lang="zh-CN" data-theme="dark">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>{safe_title} — Omni-UI-Pilot Replay</title>
<style>
:root {{
  --bg: #0b1120; --surface: #111827; --surface2: #1e293b; --border: #263244;
  --text: #e2e8f0; --muted: #94a3b8; --accent: #10b981; --accent2: #06b6d4;
  --warn: #f59e0b; --danger: #f43f5e; --info: #38bdf8;
}}
[data-theme="light"] {{
  --bg: #f8fafc; --surface: #ffffff; --surface2: #f1f5f9; --border: #e2e8f0;
  --text: #0f172a; --muted: #475569; --accent: #059669; --accent2: #0891b2;
  --warn: #d97706; --danger: #e11d48; --info: #0284c7;
}}
* {{ box-sizing: border-box; }}
body {{
  margin: 0; font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", "Segoe UI", sans-serif;
  background: var(--bg); color: var(--text); line-height: 1.5;
}}
.wrap {{ max-width: 1380px; margin: 0 auto; padding: 20px 24px 48px; }}
.topbar {{
  display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 14px;
  padding: 16px 20px; border-radius: 14px; background: var(--surface); border: 1px solid var(--border);
}}
.title-row {{ display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }}
.badge {{
  display: inline-flex; align-items: center; gap: 6px; padding: 4px 11px; border-radius: 999px;
  font-size: 12px; font-weight: 700; letter-spacing: 0.04em;
}}
.badge.PASS {{ background: rgba(16,185,129,.16); color: #34d399; border: 1px solid rgba(16,185,129,.45); }}
.badge.FAIL, .badge.ERROR {{ background: rgba(244,63,94,.16); color: #fb7185; border: 1px solid rgba(244,63,94,.45); }}
.badge.REVIEW, .badge.TIMEOUT {{ background: rgba(245,158,11,.16); color: #fbbf24; border: 1px solid rgba(245,158,11,.45); }}
.badge.meta {{ background: var(--surface2); color: var(--muted); border: 1px solid var(--border); font-weight: 500; }}
.badge.bg-on {{ background: rgba(6,182,212,.14); color: #22d3ee; border: 1px solid rgba(6,182,212,.4); }}
h1 {{ margin: 0; font-size: 18px; font-weight: 700; }}
.sub {{ color: var(--muted); font-size: 12.5px; margin-top: 4px; font-family: ui-monospace, SFMono-Regular, monospace; }}
.btn {{
  cursor: pointer; border: 1px solid var(--border); background: var(--surface2); color: var(--text);
  padding: 7px 13px; border-radius: 9px; font-size: 12.5px; font-weight: 600;
  transition: border-color .15s, background .15s;
}}
.btn:hover {{ border-color: var(--accent); }}
.btn.primary {{ background: var(--accent); color: #fff; border-color: transparent; }}
.kpi-grid {{
  display: grid; grid-template-columns: repeat(auto-fit, minmax(175px, 1fr)); gap: 12px; margin-top: 14px;
}}
.card {{
  background: var(--surface); border: 1px solid var(--border); border-radius: 13px; padding: 14px 16px;
}}
.kpi-label {{ font-size: 11.5px; color: var(--muted); text-transform: uppercase; letter-spacing: .05em; }}
.kpi-val {{ font-size: 22px; font-weight: 750; margin-top: 4px; font-variant-numeric: tabular-nums; }}
.gates-row {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 10px; margin-top: 14px; }}
.gate {{ display: flex; align-items: center; gap: 10px; padding: 10px 14px; border-radius: 11px; background: var(--surface); border: 1px solid var(--border); }}
.gate-dot {{ width: 10px; height: 10px; border-radius: 50%; flex-shrink: 0; }}
.gate-dot.ok {{ background: var(--accent); }}
.gate-dot.bad {{ background: var(--danger); }}
.gate-dot.na {{ background: var(--info); }}
.main-grid {{ display: grid; grid-template-columns: 340px 1fr; gap: 16px; margin-top: 16px; align-items: start; }}
@media (max-width: 980px) {{ .main-grid {{ grid-template-columns: 1fr; }} }}
.step-list {{ display: flex; flex-direction: column; gap: 8px; max-height: 640px; overflow-y: auto; padding-right: 4px; }}
.step-item {{
  cursor: pointer; padding: 11px 13px; border-radius: 11px; background: var(--surface);
  border: 1px solid var(--border); transition: border-color .15s, transform .1s;
}}
.step-item.active {{ border-color: var(--accent); background: rgba(16,185,129,.08); }}
.step-head {{ display: flex; justify-content: space-between; align-items: center; gap: 8px; font-size: 13px; font-weight: 650; }}
.step-meta {{ display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; font-size: 11.5px; color: var(--muted); font-family: ui-monospace, monospace; }}
.pill {{ padding: 2px 7px; border-radius: 6px; background: var(--surface2); border: 1px solid var(--border); }}
.pill.ok {{ color: #34d399; border-color: rgba(16,185,129,.35); }}
.pill.bad {{ color: #fb7185; border-color: rgba(244,63,94,.4); }}
.pill.warn {{ color: #fbbf24; border-color: rgba(245,158,11,.4); }}
.stage-card {{ padding: 16px; }}
.controls {{ display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; margin-bottom: 12px; }}
.ctrl-group {{ display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }}
.stage-box {{
  position: relative; width: 100%; background: #030712; border-radius: 10px; overflow: hidden;
  border: 1px solid var(--border); display: flex; justify-content: center; align-items: center; min-height: 300px;
}}
.stage-inner {{ position: relative; display: inline-block; max-width: 100%; }}
.stage-inner img {{ display: block; max-width: 100%; max-height: 540px; width: auto; height: auto; }}
.reticle {{
  position: absolute; transform: translate(-50%, -50%); pointer-events: none; z-index: 10;
}}
.reticle-ring {{
  width: 34px; height: 34px; border-radius: 50%; border: 2.5px solid #10b981;
  box-shadow: 0 0 0 4px rgba(16,185,129,.22), 0 0 12px rgba(16,185,129,.65);
  position: relative;
}}
.reticle-dot {{
  width: 7px; height: 7px; border-radius: 50%; background: #f43f5e;
  position: absolute; top: 50%; left: 50%; transform: translate(-50%,-50%);
}}
.reticle-tag {{
  position: absolute; left: 22px; top: -10px; white-space: nowrap;
  background: rgba(15,23,42,.92); color: #ecfdf5; border: 1px solid #10b981;
  font-size: 11px; font-weight: 600; padding: 2px 7px; border-radius: 6px;
  font-family: ui-monospace, monospace;
}}
.scrubber {{ width: 100%; accent-color: var(--accent); margin-top: 10px; cursor: pointer; }}
.waterfall {{ margin-top: 16px; }}
.wf-bar {{ display: flex; height: 14px; border-radius: 999px; overflow: hidden; background: var(--surface2); margin: 10px 0; }}
.wf-seg {{ height: 100%; }}
.wf-legend {{ display: flex; flex-wrap: wrap; gap: 14px; font-size: 12px; color: var(--muted); font-variant-numeric: tabular-nums; }}
.wf-dot {{ display: inline-block; width: 9px; height: 9px; border-radius: 3px; margin-right: 5px; }}
table {{ width: 100%; border-collapse: collapse; margin-top: 10px; font-size: 13px; }}
th, td {{ text-align: left; padding: 9px 10px; border-bottom: 1px solid var(--border); }}
th {{ color: var(--muted); font-size: 11.5px; text-transform: uppercase; letter-spacing: .04em; }}
pre {{
  background: var(--surface2); padding: 14px; border-radius: 10px; overflow: auto; max-height: 360px;
  font-size: 12px; border: 1px solid var(--border);
}}
</style>
</head>
<body>
<div class="wrap">
  <div class="topbar">
    <div>
      <div class="title-row">
        <span id="statusBadge" class="badge"></span>
        <h1 id="reportTitle"></h1>
        <span id="platformBadge" class="badge meta"></span>
        <span id="bgBadge" class="badge"></span>
        <span id="permBadge" class="badge meta"></span>
      </div>
      <div id="verdictReason" class="sub"></div>
    </div>
    <div class="ctrl-group">
      <button class="btn" id="themeBtn" type="button">切换亮/暗主题</button>
    </div>
  </div>

  <div class="kpi-grid" id="kpiGrid"></div>
  <div class="gates-row" id="gatesRow"></div>

  <div class="card waterfall">
    <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
      <strong>Six-Clock 耗时瀑布流拆解 (ms)</strong>
      <span class="sub" id="clockTotal"></span>
    </div>
    <div class="wf-bar" id="wfBar"></div>
    <div class="wf-legend" id="wfLegend"></div>
  </div>

  <div class="main-grid">
    <div>
      <div style="font-size:13px;font-weight:700;margin-bottom:8px;color:var(--muted)">执行时间轴步序 (← / → / Space)</div>
      <div class="step-list" id="stepList"></div>
    </div>

    <div class="card stage-card">
      <div class="controls">
        <div class="ctrl-group">
          <button class="btn" id="prevBtn" type="button">← 上一步</button>
          <button class="btn primary" id="playBtn" type="button">▶ 自动回放</button>
          <button class="btn" id="nextBtn" type="button">下一步 →</button>
        </div>
        <div class="sub" id="frameCounter"></div>
      </div>

      <div class="stage-box">
        <div class="stage-inner" id="stageInner">
          <img id="stageImg" alt="step frame" />
          <div id="reticle" class="reticle" style="display:none">
            <div class="reticle-ring"><div class="reticle-dot"></div></div>
            <div id="reticleTag" class="reticle-tag"></div>
          </div>
        </div>
      </div>
      <input id="scrubber" class="scrubber" type="range" min="0" max="0" value="0" />
      <div id="stepDetail" class="sub" style="margin-top:8px"></div>
    </div>
  </div>

  <div class="card" style="margin-top:16px">
    <strong>终态重观测硬断言 (Gate QA-2)</strong>
    <table>
      <thead><tr><th>ID</th><th>结果</th><th>断言类型</th><th>期望值</th><th>实测观测证据</th></tr></thead>
      <tbody id="assertBody"></tbody>
    </table>
  </div>

  <div class="card" id="netProbeCard" style="margin-top:16px;display:none">
    <strong>浏览器 HTTP 4xx/5xx &amp; Console 异常探针 (Zero-RAM Ring Buffer)</strong>
    <table>
      <thead><tr><th>类型</th><th>状态/方法</th><th>URL / 来源</th><th>脱敏摘要</th></tr></thead>
      <tbody id="netProbeBody"></tbody>
    </table>
  </div>

  <div class="card" id="downloadsCard" style="margin-top:16px;display:none">
    <strong>后台确定性下载产物</strong>
    <table>
      <thead><tr><th>文件名</th><th>大小 (Bytes)</th><th>本地落盘路径</th></tr></thead>
      <tbody id="downloadsBody"></tbody>
    </table>
  </div>

  <details class="card" style="margin-top:14px">
    <summary style="cursor:pointer;font-weight:650">查看原始 execution_record.json</summary>
    <pre id="rawJson"></pre>
  </details>
</div>

<script>
const DATA = {safe_json};
let idx = 0;
let timer = null;

function esc(s) {{
  return String(s ?? "").replace(/[&<>"]/g, c => ({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}}[c]));
}}

document.getElementById("reportTitle").textContent = DATA.title;
const sb = document.getElementById("statusBadge");
sb.textContent = `${{DATA.status}} · ${{DATA.attribution}}`;
sb.className = `badge ${{DATA.status}}`;
document.getElementById("platformBadge").textContent = `Platform: ${{DATA.platform}} · ${{DATA.scene_profile}}`;
const bgb = document.getElementById("bgBadge");
bgb.textContent = DATA.background_mode ? "Background Mode · 0 抢鼠标" : "Foreground Drive";
bgb.className = DATA.background_mode ? "badge bg-on" : "badge meta";
const permMap = {{ readonly: "权限: 仅可查看", standard: "权限: 受控操作", full: "权限: 完全权限" }};
document.getElementById("permBadge").textContent = permMap[DATA.permission_mode] || `权限: ${{DATA.permission_mode}}`;
document.getElementById("verdictReason").textContent = DATA.verdict_reason || "—";

const kpis = [
  ["总耗时", `${{DATA.duration_ms.toFixed(1)}} ms`],
  ["步序完成度", `${{DATA.executed_step_count}} / ${{DATA.total_step_count}}`],
  ["有效动作速率", `${{DATA.effective_apm}} APM`],
  ["熔断拦截事件", `${{DATA.circuit_breaker_events.length}} 次`],
];
document.getElementById("kpiGrid").innerHTML = kpis.map(([k, v]) =>
  `<div class="card"><div class="kpi-label">${{esc(k)}}</div><div class="kpi-val">${{esc(v)}}</div></div>`
).join("");

document.getElementById("gatesRow").innerHTML = DATA.qa_gates.map(g => `
  <div class="gate">
    <span class="gate-dot ${{g.state || (g.ok ? 'ok' : 'bad')}}"></span>
    <div>
      <div style="font-size:13px;font-weight:700">${{esc(g.id)}} · ${{esc(g.name)}}</div>
      <div class="sub">${{esc(g.detail)}}</div>
    </div>
  </div>
`).join("");

const clockPalette = [
  ["capture_ms", "内存抓帧", "#38bdf8"],
  ["grounding_ms", "定位寻址", "#a78bfa"],
  ["vlm_ms", "VLM 规划", "#f472b6"],
  ["safety_ms", "安全门禁", "#f59e0b"],
  ["dispatch_ms", "事件直投", "#10b981"],
  ["app_settle_ms", "画面稳态", "#06b6d4"],
  ["verify_ms", "终态核验", "#ec4899"],
];
const rawSixSum = clockPalette.reduce((acc, [k]) => acc + Number(DATA.six_clocks_ms[k] || 0), 0);
const otherMs = Math.max(0, Number(DATA.duration_ms || 0) - rawSixSum);
const activeClocks = clockPalette.filter(([k]) => k !== "vlm_ms" || Number(DATA.six_clocks_ms[k] || 0) > 0);
if (otherMs > 5) activeClocks.push(["_other_ms", "框架/切窗开销", "#64748b"]);
const clockVals = {{ ...DATA.six_clocks_ms, _other_ms: otherMs }};
const sumClk = activeClocks.reduce((acc, [k]) => acc + Number(clockVals[k] || 0), 0) || 1;
document.getElementById("clockTotal").textContent = `总耗时对齐: ${{sumClk.toFixed(1)}} ms（六时钟 ${{rawSixSum.toFixed(1)}} ms）`;
document.getElementById("wfBar").innerHTML = activeClocks.map(([k, lbl, col]) => {{
  const v = Number(clockVals[k] || 0);
  const pct = (v / sumClk) * 100;
  return pct > 0 ? `<div class="wf-seg" style="width:${{pct.toFixed(2)}}%;background:${{col}}" title="${{lbl}}: ${{v.toFixed(1)}} ms"></div>` : "";
}}).join("");
document.getElementById("wfLegend").innerHTML = activeClocks.map(([k, lbl, col]) => {{
  const v = Number(clockVals[k] || 0);
  return `<span><span class="wf-dot" style="background:${{col}}"></span>${{lbl}}: <b>${{v.toFixed(1)}}ms</b></span>`;
}}).join("");

document.getElementById("assertBody").innerHTML = (DATA.assertions || []).map(a => `
  <tr>
    <td><code>${{esc(a.assertion_id)}}</code></td>
    <td><span class="pill ${{a.passed ? 'ok' : 'bad'}}">${{a.passed ? 'PASS' : 'FAIL'}}</span></td>
    <td><code>${{esc(a.kind)}}</code></td>
    <td>${{esc(a.expected || '—')}}</td>
    <td><code>${{esc(a.observed || '')}}</code></td>
  </tr>
`).join("") || `<tr><td colspan="5" style="color:var(--muted)">无终态断言</td></tr>`;

if ((DATA.network_anomalies || []).length > 0) {{
  document.getElementById("netProbeCard").style.display = "block";
  document.getElementById("netProbeBody").innerHTML = DATA.network_anomalies.map(n => `
    <tr>
      <td><span class="pill ${{Number(n.status || 500) >= 500 || n.kind !== 'fetch' && n.kind !== 'xhr' ? 'bad' : 'warn'}}">${{esc(n.kind || 'net')}}</span></td>
      <td><code>${{esc(n.method || '')}} ${{esc(n.status || '')}}</code></td>
      <td><code>${{esc(n.url || '—')}}</code></td>
      <td><code>${{esc(n.preview || n.message || '')}}</code></td>
    </tr>
  `).join("");
}}

if ((DATA.downloads || []).length > 0) {{
  document.getElementById("downloadsCard").style.display = "block";
  document.getElementById("downloadsBody").innerHTML = DATA.downloads.map(d => `
    <tr>
      <td><code>${{esc(d.filename || '')}}</code></td>
      <td><code>${{esc(d.size_bytes ?? '')}}</code></td>
      <td><code>${{esc(d.path || '')}}</code></td>
    </tr>
  `).join("");
}}

document.getElementById("rawJson").textContent = DATA.raw_json;

const frames = DATA.frames || [];
const scrubber = document.getElementById("scrubber");
scrubber.max = Math.max(0, frames.length - 1);

function renderList() {{
  document.getElementById("stepList").innerHTML = frames.map((f, i) => `
    <div class="step-item ${{i === idx ? 'active' : ''}}" data-i="${{i}}">
      <div class="step-head">
        <span>${{esc(f.step_id)}} · ${{esc(f.action)}}${{f.step_brief ? ` · ${{esc(f.step_brief)}}` : ''}}</span>
        <span class="pill ${{f.ok ? 'ok' : 'bad'}}">${{f.ok ? 'OK' : 'STOP'}}</span>
      </div>
      <div class="step-meta">
        <span class="pill">${{esc(f.locator_strategy)}}</span>
        <span class="pill">${{f.latency_ms.toFixed(1)}}ms</span>
        ${{f.healed ? '<span class="pill warn">HEALED DRIFT</span>' : ''}}
        ${{f.circuit_breaker && f.circuit_breaker !== 'NONE' ? `<span class="pill bad">${{esc(f.circuit_breaker)}}</span>` : ''}}
      </div>
    </div>
  `).join("");
  document.querySelectorAll(".step-item").forEach(el => {{
    el.addEventListener("click", () => {{ stopPlay(); setIdx(Number(el.dataset.i)); }});
  }});
}}

function setIdx(next) {{
  if (!frames.length) return;
  idx = Math.max(0, Math.min(frames.length - 1, next));
  scrubber.value = idx;
  const f = frames[idx];
  document.getElementById("frameCounter").textContent = `Frame ${{idx + 1}} / ${{frames.length}} — ${{f.step_id}}`;
  const img = document.getElementById("stageImg");
  img.src = f.image_uri || "";
  const ret = document.getElementById("reticle");
  if (f.xy_pct) {{
    ret.style.display = "block";
    ret.style.left = `${{f.xy_pct[0]}}%`;
    ret.style.top = `${{f.xy_pct[1]}}%`;
    document.getElementById("reticleTag").textContent =
      `${{f.action}} @ (${{f.xy_raw[0]}}, ${{f.xy_raw[1]}}) · ${{f.locator_strategy}}`;
  }} else {{
    ret.style.display = "none";
  }}
  const parts = [
    `strategy=${{f.locator_strategy}}`,
    `safety=${{f.safety_gate}}`,
    `breaker=${{f.circuit_breaker}}`,
    `latency=${{f.latency_ms.toFixed(1)}}ms`,
  ];
  if (f.step_brief) parts.unshift(`target=${{f.step_brief}}`);
  if (f.snap_note) parts.push(`note=${{f.snap_note}}`);
  if (f.error) parts.push(`error=${{f.error}}`);
  document.getElementById("stepDetail").textContent = parts.join("  |  ");
  renderList();
}}

function stopPlay() {{
  if (timer) {{ clearInterval(timer); timer = null; }}
  document.getElementById("playBtn").textContent = "▶ 自动回放";
}}

document.getElementById("playBtn").addEventListener("click", () => {{
  if (timer) {{ stopPlay(); return; }}
  if (idx >= frames.length - 1) setIdx(0);
  document.getElementById("playBtn").textContent = "⏸ 暂停";
  timer = setInterval(() => {{
    if (idx >= frames.length - 1) {{ stopPlay(); return; }}
    setIdx(idx + 1);
  }}, 900);
}});
document.getElementById("prevBtn").addEventListener("click", () => {{ stopPlay(); setIdx(idx - 1); }});
document.getElementById("nextBtn").addEventListener("click", () => {{ stopPlay(); setIdx(idx + 1); }});
scrubber.addEventListener("input", e => {{ stopPlay(); setIdx(Number(e.target.value)); }});
document.getElementById("themeBtn").addEventListener("click", () => {{
  const root = document.documentElement;
  root.dataset.theme = root.dataset.theme === "dark" ? "light" : "dark";
}});
document.addEventListener("keydown", e => {{
  if (e.key === "ArrowLeft") {{ stopPlay(); setIdx(idx - 1); }}
  else if (e.key === "ArrowRight") {{ stopPlay(); setIdx(idx + 1); }}
  else if (e.key === " ") {{ e.preventDefault(); document.getElementById("playBtn").click(); }}
}});

if (frames.length) setIdx(0);
</script>
</body>
</html>
"""
    out_html_path.write_text(doc, encoding="utf-8")
    return out_html_path
