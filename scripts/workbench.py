#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Omni-UI-Pilot Unified CLI Workbench (`doctor` | `inspect` | `run-recipe` | `verify` | `benchmark` | `copilot`).

Headroom & Security Compliance:
  - Never prints raw screenshots or multi-thousand-line UI trees to stdout.
  - Persists full evidence (`frame_before.jpg`, `frame_after.jpg`, `execution_record.json`, `inspect.json`)
    to `--out-dir` and outputs compact JSON summaries with `file:///` deep links.
  - Resolves credentials strictly via `secret_env` environment variables; zero plaintext secrets in files.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from chunk_runner import ChunkRunner, verify_execution_record
from drivers import create_driver
from html_report_generator import generate_html_replay_report
from hud_overlay import show_hud_ring
from live_steer import LiveSteerChannel, VoiceDaemonManager, record_and_transcribe_voice_clip
from omni_daemon import daemon_status, query_daemon, start_daemon_background, stop_daemon
from portable_runtime import build_portable_skill_zip
from protocol import ActionStep, ReobserveAssertion, hamming_distance64
from reflex_loop import load_reflex_profile, run_reflex_loop
from seat_mutex import GuiSeatMutex
from stream_copilot import run_copilot_loop
from version import OMNI_RELEASE_TAG, OMNI_VERSION
from visual_grounding import discover_hover_tooltips


def cmd_onboard_check(_args: argparse.Namespace) -> int:
    from onboard_doctor import run_onboard_check

    rep = run_onboard_check()
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    return 0 if rep.get("ok") else 2


def cmd_night_shift(args: argparse.Namespace) -> int:
    act = str(args.action or "status").strip().lower()
    tasks_list: List[Dict[str, Any]] = []
    if act == "run-batch":
        if not args.batch_file:
            print(json.dumps({"ok": False, "error": "missing_--batch-file"}, ensure_ascii=False))
            return 2
        raw_b = json.loads(Path(args.batch_file).expanduser().resolve().read_text(encoding="utf-8"))
        tasks_list = raw_b if isinstance(raw_b, list) else list(raw_b.get("tasks") or [])
    payload: Dict[str, Any] = {
        "op": "night-shift",
        "action": act,
        "url_filter": args.url_filter,
        "ttl_hours": args.ttl_hours,
        "origin": args.origin,
        "deferred_id": args.deferred_id,
        "alias": args.alias,
        "platform": args.remote_platform,
        "ssh_target": args.ssh_target or "",
        "ssh_port": args.ssh_port,
        "ssh_user": args.ssh_user,
        "harmony_serial": args.harmony_serial or "",
        "probe": bool(args.probe),
        "tasks": tasks_list,
    }
    res = query_daemon(payload, timeout_sec=300.0 if act in ("run-batch", "deferred-replay") else 30.0)
    if not res.get("ok") and "daemon_unreachable" in str(res.get("error") or ""):
        start_daemon_background()
        res = query_daemon(payload, timeout_sec=300.0 if act in ("run-batch", "deferred-replay") else 30.0)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 2


def load_recipe_file(path: Path) -> Dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    steps: List[ActionStep] = []
    for i, raw in enumerate(data.get("steps") or []):
        steps.append(
            ActionStep(
                step_id=str(raw.get("step_id") or f"STEP-{i+1:02d}"),
                action=str(raw["action"]),
                selector=dict(raw.get("selector") or {}),
                to_selector=dict(raw.get("to_selector") or {}),
                delta_x=float(raw.get("delta_x", 0.0)),
                delta_y=float(raw.get("delta_y", 0.0)),
                duration_ms=int(raw.get("duration_ms", 240)),
                text=raw.get("text"),
                secret_env=raw.get("secret_env"),
                keys=raw.get("keys"),
                expected_change=str(raw.get("expected_change", "micro")),
                expect_window_change=bool(raw.get("expect_window_change", False)),
                expect_modal=bool(raw.get("expect_modal", False)),
                required=bool(raw.get("required", True)),
                risk_hint=str(raw.get("risk_hint", "")),
                settle_ms=int(raw.get("settle_ms", 40)),
                max_macro_settle_ms=int(raw.get("max_macro_settle_ms", 220)),
            )
        )
    assertions: List[ReobserveAssertion] = []
    for j, raw_a in enumerate(data.get("reobserve_assertions") or []):
        roi_raw = raw_a.get("roi_norm")
        roi_t = tuple(float(v) for v in roi_raw) if isinstance(roi_raw, (list, tuple)) and len(roi_raw) == 4 else None
        assertions.append(
            ReobserveAssertion(
                assertion_id=str(raw_a.get("assertion_id") or f"ASSERT-{j+1:02d}"),
                kind=str(raw_a["kind"]),
                expected=str(raw_a.get("expected", "")),
                role=raw_a.get("role"),
                min_delta=int(raw_a.get("min_delta", 3)),
                must_pass=bool(raw_a.get("must_pass", True)),
                from_selector=dict(raw_a.get("from_selector") or {}),
                to_selector=dict(raw_a.get("to_selector") or {}),
                template_path=raw_a.get("template_path"),
                min_confidence=float(raw_a.get("min_confidence", 0.78)),
                roi_norm=roi_t,
            )
        )
    return {"meta": data, "steps": steps, "assertions": assertions}


def cmd_doctor(args: argparse.Namespace) -> int:
    if args.platform == "all":
        report: Dict[str, Any] = {}
        for p in ("macos", "windows", "linux", "android", "ios", "harmonyos", "tabbit", "web"):
            try:
                drv = create_driver(
                    platform=p,
                    ssh_target=args.ssh_target if p in ("windows", "linux") else None,
                    ssh_port=args.ssh_port,
                    ssh_user=args.ssh_user,
                    ssh_cred_id=args.ssh_cred_id,
                    ssh_auth_mode=args.ssh_auth_mode,
                    ssh_key_path=args.ssh_key_path,
                    harmony_serial=args.harmony_serial,
                    android_serial=args.android_serial,
                    ios_udid=args.ios_udid,
                    wda_url=args.wda_url,
                )
                report[p] = drv.doctor()
            except Exception as exc:
                report[p] = {"platform": p, "ready": False, "error": str(exc)}
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    drv = create_driver(
        platform=args.platform,
        ssh_target=args.ssh_target,
        ssh_port=args.ssh_port,
        ssh_user=args.ssh_user,
        ssh_cred_id=args.ssh_cred_id,
        ssh_auth_mode=args.ssh_auth_mode,
        ssh_key_path=args.ssh_key_path,
        harmony_serial=args.harmony_serial,
        android_serial=args.android_serial,
        ios_udid=args.ios_udid,
        wda_url=args.wda_url,
    )
    info = drv.doctor()
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0 if info.get("ready") else 2


def cmd_inspect(args: argparse.Namespace) -> int:
    drv = create_driver(
        platform=args.platform,
        ssh_target=args.ssh_target,
        ssh_port=args.ssh_port,
        ssh_user=args.ssh_user,
        ssh_cred_id=args.ssh_cred_id,
        ssh_auth_mode=args.ssh_auth_mode,
        ssh_key_path=args.ssh_key_path,
        harmony_serial=args.harmony_serial,
        android_serial=args.android_serial,
        ios_udid=args.ios_udid,
        wda_url=args.wda_url,
        privacy_guard=not args.no_privacy_guard,
        task_name=args.task_name,
        auto_cleanup_atexit=not args.keep_session,
    )
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        t0 = time.perf_counter()
        frame = drv.capture_frame(app_name=args.app)
        cap_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        t1 = time.perf_counter()
        nodes = drv.dump_ui_tree(app_name=args.app, max_nodes=args.max_nodes)
        tree_ms = round((time.perf_counter() - t1) * 1000.0, 2)
    finally:
        if not args.keep_session and hasattr(drv, "close"):
            drv.close()

    snap_path = out_dir / "inspect_frame.png"
    from PIL import Image as _PILImage
    import io as _io
    with _PILImage.open(_io.BytesIO(frame.image_bytes)) as _im_ins:
        _im_ins.save(snap_path, format="PNG")

    full_payload = {
        "platform": drv.platform_name,
        "target_app": args.app or "frontmost",
        "capture_latency_ms": cap_ms,
        "tree_latency_ms": tree_ms,
        "frame_meta": {
            "frame_w": frame.frame_w,
            "frame_h": frame.frame_h,
            "logical_origin": [frame.logical_origin_x, frame.logical_origin_y],
            "logical_size": [frame.logical_w, frame.logical_h],
            "scale_factor": frame.scale_factor,
            "dhash64_hex": f"{frame.dhash64:016x}",
            "privacy_masked": frame.privacy_masked,
            "mask_reason": frame.mask_reason,
            "jpeg_bytes": len(frame.image_bytes),
        },
        "ui_node_count": len(nodes),
        "ui_nodes": [n.to_compact_dict() for n in nodes],
    }
    json_path = out_dir / "inspect_report.json"
    json_path.write_text(json.dumps(full_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    # Headroom compact output (<= 20 lines + file:/// deep links)
    compact = {
        "ok": True,
        "platform": drv.platform_name,
        "capture_latency_ms": cap_ms,
        "tree_latency_ms": tree_ms,
        "frame_size": f"{frame.frame_w}x{frame.frame_h}",
        "logical_size": f"{frame.logical_w}x{frame.logical_h}",
        "scale_factor": frame.scale_factor,
        "privacy_masked": frame.privacy_masked,
        "ui_node_count": len(nodes),
        "sample_nodes": [n.to_compact_dict() for n in nodes[:8]],
        "evidence": {
            "snapshot": f"file://{snap_path}",
            "full_ui_tree": f"file://{json_path}",
        },
    }
    print(json.dumps(compact, ensure_ascii=False, indent=2))
    return 0


def _append_shared_ui_history(
    status: str,
    title: str,
    reason: str,
    platform: str,
    duration_ms: float,
    report_path: str = "",
) -> None:
    """Persist CLI / Skill executions into `~/.config/omni-ui-pilot/history.json` so `OmniPilot.app` History tab shows all runs."""
    import os as _os
    import subprocess as _sp
    if _os.environ.get("OMNI_SKIP_UI_HISTORY") == "1":
        return
    try:
        ppid = _os.getppid() if hasattr(_os, "getppid") else 0
        if ppid > 1:
            p_comm = (_sp.run(["ps", "-p", str(ppid), "-o", "comm="], capture_output=True, text=True, timeout=1, check=False).stdout or "").strip()
            if "OmniPilot" in p_comm:
                return  # OmniPilot.app records history natively in finalizeRunDict
    except Exception:
        pass
    try:
        cfg_dir = Path(_os.environ.get("OMNI_CONFIG_DIR") or (Path.home() / ".config" / "omni-ui-pilot"))
        cfg_dir.mkdir(parents=True, exist_ok=True)
        hist_p = cfg_dir / "history.json"
        items: List[Dict[str, Any]] = []
        if hist_p.is_file():
            raw = json.loads(hist_p.read_text(encoding="utf-8", errors="replace"))
            if isinstance(raw, list):
                items = [x for x in raw if isinstance(x, dict)]
        entry = {
            "status": str(status or "REVIEW"),
            "title": str(title or "OmniTask"),
            "reason": str(reason or ""),
            "platform": str(platform or "auto"),
            "duration_ms": round(float(duration_ms or 0.0), 2),
            "time": time.strftime("%H:%M:%S"),
            "report_path": str(report_path or ""),
        }
        items.insert(0, entry)
        items = items[:20]
        tmp_p = hist_p.with_suffix(".tmp")
        tmp_p.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_p.replace(hist_p)
    except Exception:
        pass


def cmd_run_recipe(args: argparse.Namespace) -> int:
    recipe_path = Path(args.recipe).resolve()
    loaded = load_recipe_file(recipe_path)
    meta = loaded["meta"]
    plat = args.platform if args.platform != "auto" else str(meta.get("platform", "auto"))
    target_app = args.app or meta.get("target_app")
    initial_url = str(meta.get("target_url") or "").strip()
    if not initial_url and meta.get("target_url_file"):
        cand_file = (recipe_path.parent / str(meta["target_url_file"])).resolve()
        initial_url = cand_file.as_uri()

    bg_mode = bool(getattr(args, "background_mode", False) or meta.get("background_mode", False))
    atomic_restore = bool(getattr(args, "atomic_restore", False) or meta.get("atomic_restore", False))
    scene_prof = getattr(args, "scene_profile", "") or str(meta.get("scene_profile") or "office_qa")
    auth_raw = str(getattr(args, "human_authorized_actions", "") or "").strip()
    auth_list = [x.strip() for x in auth_raw.split(",") if x.strip()] if auth_raw else []

    drv = create_driver(
        platform=plat,
        ssh_target=args.ssh_target,
        ssh_port=args.ssh_port,
        ssh_user=args.ssh_user,
        ssh_cred_id=args.ssh_cred_id,
        ssh_auth_mode=args.ssh_auth_mode,
        ssh_key_path=args.ssh_key_path,
        harmony_serial=args.harmony_serial,
        android_serial=args.android_serial,
        ios_udid=args.ios_udid,
        wda_url=args.wda_url,
        privacy_guard=not args.no_privacy_guard,
        task_name=args.task_name,
        auto_cleanup_atexit=not (args.keep_session and not args.close_session),
        background_mode=bg_mode,
        target_app=target_app,
        atomic_restore_fallback=atomic_restore,
    )
    steer_path = Path(args.steer_file) if args.steer_file else None
    if steer_path is None:
        vdm = VoiceDaemonManager()
        if vdm.status().get("running"):
            steer_path = vdm.steer_file
    steer_chan = LiveSteerChannel(steer_path) if steer_path else None
    runner = ChunkRunner(
        driver=drv,
        qa_mode=(not args.copilot_only and not args.teach_mode),
        strict_qa=not args.allow_healed_pass,
        allow_test_mutations=args.allow_test_mutations,
        enable_jev_gate=not args.no_jev,
        target_app=target_app,
        aim_overlay=args.aim_overlay,
        teach_mode=args.teach_mode,
        steer_channel=steer_chan,
        scene_profile=scene_prof,
        human_authorized_actions=auth_list,
        permission_mode=getattr(args, "permission_mode", None),
    )
    out_dir = Path(args.out_dir).resolve()
    should_close = args.close_session or (not args.keep_session)
    use_seat_lock = (not getattr(args, "no_seat_lock", False)) and (not bg_mode) and (drv.platform_name in ("macos", "windows", "linux"))
    seat_ctx = GuiSeatMutex(
        seat_id=f"{drv.platform_name}_{args.ssh_target or 'local'}",
        ssh_target=args.ssh_target if drv.platform_name in ("windows", "linux") else None,
        ssh_port=args.ssh_port,
        ssh_user=args.ssh_user,
        ssh_cred_id=args.ssh_cred_id,
        ssh_auth_mode=args.ssh_auth_mode,
        ssh_key_path=args.ssh_key_path,
        remote_os=drv.platform_name,
        wait_timeout_sec=float(getattr(args, "seat_timeout_sec", 90.0)),
    ) if use_seat_lock else None
    try:
        if seat_ctx is not None:
            seat_ctx.acquire()
        if initial_url and hasattr(drv, "open_url") and (not loaded["steps"] or loaded["steps"][0].action != "open_url"):
            drv.open_url(initial_url, app_name=target_app)
        res = runner.execute_steps(
            steps=loaded["steps"],
            assertions=loaded["assertions"],
            evidence_dir=out_dir,
        )
    finally:
        if seat_ctx is not None:
            seat_ctx.release()
        if should_close and hasattr(drv, "close"):
            drv.close()

    if not getattr(args, "no_html_report", False):
        try:
            html_out = generate_html_replay_report(
                record=res,
                base_dir=out_dir,
                out_html_path=out_dir / "replay_report.html",
                recipe_title=str(meta.get("name") or Path(args.recipe).name),
            )
            res.setdefault("evidence", {})["replay_html"] = f"file://{html_out}"
            last_ptr = Path.home() / ".cache" / "omni-ui-pilot" / "last_report.txt"
            last_ptr.parent.mkdir(parents=True, exist_ok=True)
            last_ptr.write_text(str(html_out), encoding="utf-8")
            from omni_daemon import append_shared_history
            append_shared_history(
                title=str(meta.get("name") or Path(args.recipe).name),
                platform=str(res.get("platform") or args.platform),
                status=str(res.get("status") or "REVIEW"),
                reason=str(res.get("verdict_reason") or ""),
                duration_ms=float(res.get("duration_ms") or 0.0),
                report_path=str(html_out),
            )
        except Exception:
            pass

    summary = {
        "recipe": meta.get("name", Path(args.recipe).name),
        "platform": res.get("platform"),
        "status": res.get("status"),
        "attribution": res.get("attribution"),
        "verdict_reason": res.get("verdict_reason"),
        "executed_steps": f"{res.get('executed_step_count', 0)}/{res.get('total_step_count', 0)}",
        "duration_ms": res.get("duration_ms"),
        "effective_actions_per_min": res.get("effective_actions_per_min"),
        "six_clocks_ms": res.get("six_clocks_ms"),
        "assertions": res.get("assertions"),
        "evidence": res.get("evidence"),
    }
    rep_uri = str((res.get("evidence") or {}).get("replay_html") or "")
    rep_file = rep_uri[7:] if rep_uri.startswith("file://") else ""
    _append_shared_ui_history(
        status=str(res.get("status") or "ERROR"),
        title=str(meta.get("name", Path(args.recipe).name)),
        reason=str(res.get("verdict_reason") or ""),
        platform=str(res.get("platform") or plat),
        duration_ms=float(res.get("duration_ms") or 0.0),
        report_path=rep_file,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if res.get("status") == "PASS" else 2


def cmd_verify(args: argparse.Namespace) -> int:
    rec_path = Path(args.record).resolve()
    record = json.loads(rec_path.read_text(encoding="utf-8"))
    if args.strict_qa:
        record["strict_qa"] = True
    verdict = verify_execution_record(record)
    out = {
        "record_file": f"file://{rec_path}",
        "recomputed_status": verdict["status"],
        "recomputed_attribution": verdict["attribution"],
        "verdict_reason": verdict["verdict_reason"],
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if verdict["status"] == "PASS" else 2


def _benchmark_median(values: List[float]) -> float:
    """Median of a non-empty timing sample (benchmark-only helper)."""
    ordered = sorted(values)
    return ordered[len(ordered) // 2]


_BENCH_CAPTURE_TIMEOUT_S = 5.0


def _benchmark_capture_guarded(drv: Any, timeout_s: float, max_long_edge: int = 960) -> Any:
    """Call capture_frame under a wall-clock deadline (daemon worker thread).

    ScreenCaptureKit / CGWindowListCreateImage can wedge indefinitely on a stuck
    WindowServer. The CLI must degrade with a structured payload instead of
    hanging, so a timed-out capture is reported as an error string.
    Returns (frame, capture_ms, error); on failure frame is None and error is set.
    """
    import threading

    box: Dict[str, Any] = {}
    done = threading.Event()

    def _run() -> None:
        t0 = time.perf_counter()
        try:
            box["frame"] = drv.capture_frame(max_long_edge=max_long_edge)
            box["ms"] = (time.perf_counter() - t0) * 1000.0
        except Exception as exc:
            box["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            done.set()

    threading.Thread(target=_run, name="benchmark-capture", daemon=True).start()
    if not done.wait(timeout_s):
        return None, 0.0, f"capture_frame exceeded {timeout_s:g}s timeout"
    if "error" in box:
        return None, 0.0, str(box["error"])
    return box.get("frame"), float(box.get("ms", 0.0)), None


def _benchmark_degraded(drv: Any, detail: str, stage: str) -> int:
    """Emit a structured degraded benchmark result and return a non-zero exit code."""
    print(json.dumps({
        "ok": False,
        "degraded": True,
        "reason": "capture_unavailable",
        "stage": stage,
        "detail": detail,
        "platform": getattr(drv, "platform_name", ""),
        "capture_timeout_s": _BENCH_CAPTURE_TIMEOUT_S,
        "note": "capture_frame 抛异常或超过超时阈值，benchmark 已降级返回，未产生任何吞吐/CPM 数字。",
    }, ensure_ascii=False, indent=2))
    return 2


def cmd_benchmark(args: argparse.Namespace) -> int:
    inject_mode = bool(getattr(args, "inject", False))
    bg_mode = bool(getattr(args, "background_mode", False)) or inject_mode
    target_app = getattr(args, "app", None)
    drv = create_driver(
        platform=args.platform,
        ssh_target=args.ssh_target,
        ssh_port=args.ssh_port,
        ssh_user=args.ssh_user,
        harmony_serial=args.harmony_serial,
        android_serial=args.android_serial,
        ios_udid=args.ios_udid,
        wda_url=args.wda_url,
        task_name=args.task_name,
        auto_cleanup_atexit=not args.keep_session,
        background_mode=bg_mode,
        target_app=target_app,
    )
    try:
        if drv.platform_name == "windows" and hasattr(drv, "run_native_chunk_benchmark"):
            win_bench = drv.run_native_chunk_benchmark(clicks=args.iterations)
            print(json.dumps({"platform": "windows", "in_session_chunk_benchmark": win_bench}, ensure_ascii=False, indent=2))
            return 0 if win_bench.get("ok") else 2

        # background_mode capture requires an app target; use the currently active app
        # when the caller did not pass --app (read-only observation, no focus change).
        if bg_mode and not (target_app or getattr(drv, "background_target_app", None)):
            boot_st = drv.read_pointer_and_active_window()
            boot_app = str(getattr(boot_st, "active_app", "") or "").strip()
            if boot_app and hasattr(drv, "background_target_app"):
                drv.background_target_app = boot_app

        # Zero-disk RAM capture warmup on local host
        cap_times: List[float] = []
        prev_hash = 0
        for _ in range(5):
            fp, cap_ms, cap_err = _benchmark_capture_guarded(drv, _BENCH_CAPTURE_TIMEOUT_S)
            if cap_err:
                return _benchmark_degraded(drv, cap_err, "warmup_capture")
            cap_times.append(cap_ms)
            _ = hamming_distance64(prev_hash, fp.dhash64)
            prev_hash = fp.dhash64

        st = drv.read_pointer_and_active_window()
        n_steps = max(4, int(args.iterations))

        # Pacing-only baseline: check_human_takeover() poll + 0.035s sleep. It injects NO input,
        # so this is explicitly NOT an actions-per-minute throughput number.
        t_chunk0 = time.perf_counter()
        for i in range(n_steps):
            took_over, reason = drv.check_human_takeover()
            if took_over:
                print(json.dumps({"aborted": reason}, ensure_ascii=False))
                return 2
            time.sleep(0.035)
        _fp, _cap_ms, cap_err = _benchmark_capture_guarded(drv, _BENCH_CAPTURE_TIMEOUT_S)
        if cap_err:
            return _benchmark_degraded(drv, cap_err, "pacing_tail_capture")
        chunk_ms = (time.perf_counter() - t_chunk0) * 1000.0

        # Real engine cost per step: the work every step truly pays for is
        # check_human_takeover() + capture_frame(max_long_edge=960).
        engine_ms_samples: List[float] = []
        for i in range(n_steps):
            t_check = time.perf_counter()
            took_over, reason = drv.check_human_takeover()
            check_ms = (time.perf_counter() - t_check) * 1000.0
            if took_over:
                print(json.dumps({"aborted": reason}, ensure_ascii=False))
                return 2
            fp, cap_ms, cap_err = _benchmark_capture_guarded(drv, _BENCH_CAPTURE_TIMEOUT_S)
            if cap_err:
                return _benchmark_degraded(drv, cap_err, "engine_capture")
            engine_ms_samples.append(check_ms + cap_ms)
            _ = hamming_distance64(prev_hash, fp.dhash64)
            prev_hash = fp.dhash64

        # Opt-in real-injection probe (--inject): background_mode only, hover primitive only
        # (never a click/hotkey); measures the injection primitive latency, not a full action.
        inject_stats: Dict[str, Any] = {
            "injection_probe_only": inject_mode,
            "inject_primitive": None,
            "injection_steps": 0,
            "action_injection_ms_per_step": None,
            "injected_effective_actions_per_min": None,
            "injection_error": None,
        }
        if inject_mode:
            injector = getattr(drv, "inject_hover", None)
            if callable(injector) and not getattr(drv, "background_mode", False):
                inject_stats["injection_error"] = "background_mode_unavailable_on_platform"
            elif callable(injector):
                cx = float(getattr(st, "cursor_x", 0.0) or 0.0)
                cy = float(getattr(st, "cursor_y", 0.0) or 0.0)
                inj_samples: List[float] = []
                for i in range(n_steps):
                    t_inj = time.perf_counter()
                    try:
                        injector(cx, cy)
                    except Exception as exc:  # optional probe must not kill the benchmark
                        inject_stats["injection_error"] = f"{type(exc).__name__}: {exc}"
                        break
                    inj_samples.append((time.perf_counter() - t_inj) * 1000.0)
                if inj_samples:
                    inj_ms = _benchmark_median(inj_samples)
                    inject_stats["inject_primitive"] = "inject_hover"
                    inject_stats["injection_steps"] = len(inj_samples)
                    inject_stats["action_injection_ms_per_step"] = round(inj_ms, 3)
                    inject_stats["injected_effective_actions_per_min"] = (
                        round(60000.0 / inj_ms, 1) if inj_ms > 0 else None
                    )
            else:
                inject_stats["injection_error"] = "driver_missing_inject_hover"
    finally:
        if not args.keep_session and hasattr(drv, "close"):
            drv.close()

    engine_ms = _benchmark_median(engine_ms_samples)
    eff_cpm = round((n_steps / (chunk_ms / 1000.0)) * 60.0, 1) if chunk_ms > 0 else None
    engine_cpm = round(60000.0 / engine_ms, 1) if engine_ms > 0 else None
    injected_ok = int(inject_stats["injection_steps"]) > 0
    note = (
        "pacing_only_actions_per_min 来自原节奏循环（每步仅 check_human_takeover 轮询 + 0.035s 节奏 sleep，"
        "另含循环末 1 次 capture_frame 与驱动 close，与旧实现同口径），"
        "不含任何真实输入注入，不可与 300 CPM 类吞吐指标比较；"
        "engine_effective_actions_per_min = 60000 / engine_ms_per_step，"
        "仅计每步 check_human_takeover() + capture_frame(max_long_edge=960) 的引擎成本，"
        "不含动作执行后的校验与观察。real_input_injected=false 表示只读基准，未向任何应用注入输入。"
    )
    if inject_mode:
        note += (
            " 已启用 --inject（background_mode）：injection_probe_only=true，"
            "仅测量单次 background-mode inject_hover 原语（无点击/无热键/不移动物理指针），"
            "injected_effective_actions_per_min 不等价于完整动作吞吐。"
        )

    report = {
        "platform": drv.platform_name,
        "ssd_temp_bytes_written": 0,
        "median_ram_capture_ms": round(_benchmark_median(cap_times), 2),
        "chunk_steps": n_steps,
        "chunk_total_ms": round(chunk_ms, 2),
        "pacing_only_actions_per_min": eff_cpm,
        "engine_steps": n_steps,
        "engine_ms_per_step": round(engine_ms, 3),
        "engine_effective_actions_per_min": engine_cpm,
        "real_input_injected": injected_ok,
        "background_mode": bg_mode,
        "active_window": st.active_app,
    }
    report.update(inject_stats)
    report["note"] = note
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


_GOAL_APP_ALIASES = (
    ("微信", "WeChat"),
    ("wechat", "WeChat"),
    ("计算器", "Calculator"),
    ("calculator", "Calculator"),
    ("safari", "Safari"),
    ("chrome", "Google Chrome"),
    ("tabbit", "Tabbit Browser"),
    ("备忘录", "Notes"),
    ("访达", "Finder"),
    ("finder", "Finder"),
    ("foxmail", "Foxmail"),
    ("终端", "Terminal"),
    ("钉钉", "DingTalk"),
    ("飞书", "Feishu"),
    ("企业微信", "WeCom"),
    ("vscode", "Visual Studio Code"),
    ("cursor", "Cursor"),
)


def _infer_target_app_from_goal(goal_text: str, drv: Any) -> Optional[str]:
    low = (goal_text or "").lower()
    for kw, app_nm in _GOAL_APP_ALIASES:
        if kw in low:
            return app_nm
    if hasattr(drv, "list_windows"):
        wins = drv.list_windows()
        def _win_name(item: Any) -> str:
            if isinstance(item, dict):
                return str(item.get("app_name") or "").strip()
            return str(getattr(item, "app_name", "") or "").strip()
        for w in wins:
            nm = _win_name(w)
            if nm and "omnipilot" not in nm.lower() and nm.lower() in low:
                return nm
        for w in wins:
            nm = _win_name(w)
            if nm and "omnipilot" not in nm.lower():
                return nm
    return None


def cmd_copilot(args: argparse.Namespace) -> int:
    scene_mode = str(getattr(args, "scene_mode", "office") or "office").strip().lower()
    if scene_mode not in ("office", "game"):
        scene_mode = "office"
    bg_mode = bool(getattr(args, "background_mode", False))
    if scene_mode == "game":
        bg_mode = False
    atomic_restore = bool(getattr(args, "atomic_restore", False))
    drv = create_driver(
        platform=args.platform,
        ssh_target=args.ssh_target,
        ssh_port=args.ssh_port,
        ssh_user=args.ssh_user,
        ssh_cred_id=args.ssh_cred_id,
        ssh_auth_mode=args.ssh_auth_mode,
        ssh_key_path=args.ssh_key_path,
        harmony_serial=args.harmony_serial,
        android_serial=args.android_serial,
        ios_udid=args.ios_udid,
        wda_url=args.wda_url,
        task_name=args.task_name,
        auto_cleanup_atexit=not args.keep_session,
        background_mode=bg_mode,
        target_app=args.app,
        atomic_restore_fallback=atomic_restore,
    )
    goal_text = args.goal
    audio_p = Path(args.audio_file) if getattr(args, "audio_file", None) else None
    if (args.voice_clip_sec > 0 or audio_p is not None) and not goal_text:
        transcribed = record_and_transcribe_voice_clip(duration_sec=args.voice_clip_sec, audio_file=audio_p)
        if not transcribed:
            print(json.dumps({"ok": False, "status": "ERROR", "verdict_reason": "voice_transcription_unavailable_or_empty"}, ensure_ascii=False))
            return 2
        goal_text = transcribed

    eff_app = (args.app or "").strip() or None
    hud_raw = getattr(args, "hud_file", None)
    hud_p = Path(str(hud_raw)) if hud_raw else None
    t_cli0 = time.perf_counter()
    if drv.platform_name == "linux" and args.ssh_target:
        from drivers.linux_driver import try_remote_linux_readonly_ssh_fastpath
        ro_res = try_remote_linux_readonly_ssh_fastpath(drv, goal_text)
        if ro_res is not None:
            ro_res["resolved_app"] = eff_app or ""
            ro_res["duration_ms"] = round((time.perf_counter() - t_cli0) * 1000.0, 2)
            _append_shared_ui_history(
                status=str(ro_res.get("status") or "PASS"),
                title=str(goal_text or "Copilot"),
                reason=str(ro_res.get("verdict_reason") or ""),
                platform="linux",
                duration_ms=float(ro_res["duration_ms"]),
                report_path="",
            )
            if not args.keep_session and hasattr(drv, "close"):
                drv.close()
            print(json.dumps(ro_res, ensure_ascii=False, indent=2))
            return 0 if ro_res.get("status") == "PASS" else 2
    auth_raw = str(getattr(args, "human_authorized_actions", "") or "").strip()
    auth_set = {x.strip().lower() for x in auth_raw.split(",") if x.strip()} if auth_raw else set()
    if drv.platform_name == "macos":
        from messaging_groups import parse_group_send
        group = parse_group_send(goal_text)
        if group:
            from jev_safety_gate import resolve_permission_mode
            from stream_copilot import group_preflight
            permission, _ = resolve_permission_mode(getattr(args, "permission_mode", None), auth_set)
            paused = group_preflight(group, eff_app or group.app, permission, scene_mode)
            if paused:
                if not args.keep_session and hasattr(drv, "close"):
                    drv.close()
                print(json.dumps({"ok": False, "status": "REVIEW", "verdict_reason": paused,
                                  "executed_step_count": 0, "total_step_count": 0, "rounds_executed": 0,
                                  "resolved_app": eff_app or group.app}, ensure_ascii=False))
                return 2
        doc_pre = drv.doctor()
        if doc_pre.get("screen_locked"):
            msg_l = "Mac 当前处于锁屏状态，请先解锁屏幕后再执行桌面操控"
            from stream_copilot import write_pilot_hud_status
            write_pilot_hud_status(hud_p, active=False, goal=goal_text, thought=msg_l, step_label="需解锁屏幕", mode=scene_mode, round_idx=0, status="REVIEW")
            out_l = {"ok": False, "status": "REVIEW", "verdict_reason": msg_l, "reason": msg_l, "last_thought": msg_l, "resolved_app": eff_app or "", "duration_ms": round((time.perf_counter() - t_cli0) * 1000.0, 2)}
            print(json.dumps(out_l, ensure_ascii=False, indent=2))
            return 2
        missing_p = []
        if not doc_pre.get("accessibility_authorized"):
            missing_p.append("辅助功能")
        if not doc_pre.get("screen_recording_authorized"):
            missing_p.append("屏幕录制")
        if missing_p:
            msg_p = f"未授予 macOS {'与'.join(missing_p)}权限：请点击顶栏「权限」→「去授权」开启 OmniPilot"
            from stream_copilot import write_pilot_hud_status
            write_pilot_hud_status(hud_p, active=False, goal=goal_text, thought=msg_p, step_label="待开启权限", mode=scene_mode, round_idx=0, status="REVIEW")
            out_p = {"ok": False, "status": "REVIEW", "verdict_reason": msg_p, "reason": msg_p, "last_thought": msg_p, "resolved_app": eff_app or "", "duration_ms": round((time.perf_counter() - t_cli0) * 1000.0, 2)}
            print(json.dumps(out_p, ensure_ascii=False, indent=2))
            return 2

    session_restore_snap = None
    if drv.platform_name == "macos":
        from omni_daemon import prepare_macos_target_session
        eff_app, bg_mode, session_restore_snap = prepare_macos_target_session(
            drv=drv, goal=goal_text, app=eff_app, bg=bg_mode, scene_mode=scene_mode
        )
    elif not eff_app and bg_mode:
        eff_app = _infer_target_app_from_goal(goal_text, drv)
        if eff_app and hasattr(drv, "background_target_app"):
            drv.background_target_app = eff_app

    steer_path_c = Path(args.steer_file) if args.steer_file else None
    if steer_path_c is None:
        vdm_c = VoiceDaemonManager()
        if vdm_c.status().get("running"):
            steer_path_c = vdm_c.steer_file
    steer_chan = LiveSteerChannel(steer_path_c) if steer_path_c else None
    eff_profile = "game_pilot" if scene_mode == "game" else getattr(args, "scene_profile", "office_qa")
    runner = ChunkRunner(
        driver=drv,
        qa_mode=False,
        strict_qa=False,
        allow_test_mutations=args.allow_test_mutations,
        enable_jev_gate=not args.no_jev,
        target_app=eff_app,
        aim_overlay=args.aim_overlay,
        teach_mode=args.teach_mode,
        steer_channel=steer_chan,
        scene_profile=eff_profile,
        human_authorized_actions=auth_set,
        auto_escalate_focus=True,
        permission_mode=getattr(args, "permission_mode", None),
    )
    eff_rounds = args.max_rounds
    if scene_mode == "game" and eff_rounds == 8:
        eff_rounds = 40
    rep_dir_c: Optional[Path] = None
    rep_file_c = ""
    if not getattr(args, "no_html_report", False):
        try:
            rep_dir_c = Path.home() / ".cache" / "omni-ui-pilot" / "reports" / f"copilot_{int(time.time() * 1000)}_{os.getpid()}"
            rep_dir_c.mkdir(parents=True, exist_ok=True)
        except Exception:
            rep_dir_c = None
    try:
        res = run_copilot_loop(
            runner=runner,
            goal=goal_text,
            backend=args.backend,
            endpoint=args.endpoint,
            model=args.model,
            api_key_env=args.api_key_env,
            max_rounds=eff_rounds,
            stream_lines=bool(getattr(args, "stream_lines", False)),
            text_only_ocr=bool(getattr(args, "text_only_ocr", False)),
            hud_path=hud_p,
            scene_mode=scene_mode,
            evidence_dir=rep_dir_c,
            kb_dir=(str(getattr(args, "kb_dir", "") or "").strip() or None),
        )
        res.setdefault("resolved_app", eff_app or "")
        res.setdefault("verdict_reason", str(res.get("reason") or ""))
        res.setdefault("duration_ms", round((time.perf_counter() - t_cli0) * 1000.0, 2))
        if rep_dir_c is not None:
            try:
                html_out_c = generate_html_replay_report(
                    record=res,
                    base_dir=rep_dir_c,
                    out_html_path=rep_dir_c / "replay_report.html",
                    recipe_title=(goal_text[:56] or "Omni-UI-Pilot Copilot"),
                )
                rep_file_c = str(html_out_c)
                res.setdefault("evidence", {})["replay_html"] = f"file://{html_out_c}"
                last_ptr_c = Path.home() / ".cache" / "omni-ui-pilot" / "last_report.txt"
                last_ptr_c.parent.mkdir(parents=True, exist_ok=True)
                last_ptr_c.write_text(rep_file_c, encoding="utf-8")
                from omni_daemon import append_shared_history
                append_shared_history(
                    title=goal_text,
                    platform=str(res.get("platform") or drv.platform_name),
                    status=str(res.get("status") or "REVIEW"),
                    reason=str(res.get("verdict_reason") or res.get("reason") or ""),
                    duration_ms=float(res.get("duration_ms") or 0.0),
                    report_path=rep_file_c,
                )
            except Exception:
                pass
        if session_restore_snap is not None and res.get("status") == "PASS" and hasattr(drv, "restore_user_desktop_state"):
            try:
                drv.restore_user_desktop_state(session_restore_snap)
            except Exception:
                pass
    except Exception as exc:
        from stream_copilot import format_copilot_error_message, resolve_default_api_key_env
        from vlm_adapters import detect_vlm_protocol
        err_s = str(exc)
        _eff_proto = detect_vlm_protocol(args.endpoint, backend=args.backend, model=args.model)
        _eff_env = resolve_default_api_key_env(_eff_proto, args.api_key_env)
        friendly = format_copilot_error_message(exc, endpoint=args.endpoint, api_key_env=_eff_env)
        res = {
            "status": "ERROR",
            "resolved_app": eff_app or "",
            "verdict_reason": friendly,
            "raw_error": err_s[:240],
            "duration_ms": round((time.perf_counter() - t_cli0) * 1000.0, 2),
        }
    finally:
        if not args.keep_session and hasattr(drv, "close"):
            drv.close()
    _append_shared_ui_history(
        status=str(res.get("status") or "REVIEW"),
        title=str(goal_text or "Copilot"),
        reason=str(res.get("verdict_reason") or res.get("reason") or ""),
        platform=str(drv.platform_name),
        duration_ms=float(res.get("duration_ms") or 0.0),
        report_path=rep_file_c,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("status") == "PASS" else 2


def cmd_steer(args: argparse.Namespace) -> int:
    utterance = args.text
    audio_p = Path(args.audio_file) if getattr(args, "audio_file", None) else None
    if (args.voice_clip_sec > 0 or audio_p is not None) and not utterance:
        utterance = record_and_transcribe_voice_clip(duration_sec=args.voice_clip_sec, audio_file=audio_p) or ""
    if not utterance:
        print(json.dumps({"ok": False, "error": "empty_steer_utterance"}, ensure_ascii=False))
        return 2
    d = LiveSteerChannel.emit_directive(Path(args.steer_file), utterance)
    print(json.dumps({"ok": True, "command": d.command, "new_goal": d.new_goal, "steer_file": f"file://{Path(args.steer_file).resolve()}"}, ensure_ascii=False, indent=2))
    return 0


def cmd_highlight(args: argparse.Namespace) -> int:
    drv = create_driver(
        platform=args.platform,
        ssh_target=args.ssh_target,
        ssh_port=args.ssh_port,
        ssh_user=args.ssh_user,
        harmony_serial=args.harmony_serial,
    )
    ok = show_hud_ring(
        driver=drv,
        lx=args.x,
        ly=args.y,
        label=args.label,
        duration_ms=args.duration_ms,
        mode="teach",
        blocking=True,
    )
    print(json.dumps({"ok": ok, "platform": drv.platform_name, "xy": [args.x, args.y], "label": args.label}, ensure_ascii=False))
    return 0 if ok else 2


def cmd_voice_daemon(args: argparse.Namespace) -> int:
    mgr = VoiceDaemonManager(Path(args.state_dir) if args.state_dir else None)
    if args.action == "start":
        res = mgr.start(idle_timeout_sec=args.idle_timeout_sec, vad_threshold=args.vad_threshold, tts_ack=args.tts_ack)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("running") else 2
    if args.action == "stop":
        res = mgr.stop()
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.action == "simulate":
        res = mgr.simulate_utterance(args.text)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 2
    st = mgr.status()
    print(json.dumps(st, ensure_ascii=False, indent=2))
    return 0


def cmd_learn_lexicon(args: argparse.Namespace) -> int:
    drv = create_driver(
        platform=args.platform,
        ssh_target=args.ssh_target,
        ssh_port=args.ssh_port,
        ssh_user=args.ssh_user,
        harmony_serial=args.harmony_serial,
        android_serial=args.android_serial,
        ios_udid=args.ios_udid,
        wda_url=args.wda_url,
        task_name=args.task_name,
        auto_cleanup_atexit=not args.keep_session,
    )
    roi = [float(x) for x in args.roi.split(",")] if args.roi else None
    seat_ctx = GuiSeatMutex(
        seat_id=f"{drv.platform_name}_{args.ssh_target or 'local'}",
        ssh_target=args.ssh_target if drv.platform_name in ("windows", "linux") else None,
        ssh_port=args.ssh_port,
        ssh_user=args.ssh_user,
        ssh_cred_id=args.ssh_cred_id,
        ssh_auth_mode=args.ssh_auth_mode,
        ssh_key_path=args.ssh_key_path,
        remote_os=drv.platform_name,
    ) if drv.platform_name in ("macos", "windows", "linux") else None
    try:
        if seat_ctx is not None:
            seat_ctx.acquire()
        if args.open_url:
            drv.open_url(args.open_url)
            time.sleep(0.5)
        res = discover_hover_tooltips(
            driver=drv,
            out_lexicon_path=Path(args.output),
            app_name=args.app,
            toolbar_roi_norm=roi,
            max_icons=args.max_icons,
            hover_ms=args.hover_ms,
        )
    finally:
        if seat_ctx is not None:
            seat_ctx.release()
        if not args.keep_session and hasattr(drv, "close"):
            drv.close()
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 2


def cmd_kb_search(args: argparse.Namespace) -> int:
    from kb_retriever import retrieve_kb_context, save_kb_dir_config

    if getattr(args, "save_kb_dir", None) is not None:
        save_kb_dir_config(str(args.save_kb_dir or ""))
    res = retrieve_kb_context(getattr(args, "kb_dir", "") or None, str(args.query or ""), top_k=int(args.top_k))
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_portable_pack(args: argparse.Namespace) -> int:
    skill_root = SCRIPT_DIR.parent
    res = build_portable_skill_zip(skill_root=skill_root, out_zip_path=Path(args.output))
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 2


def cmd_reflex_run(args: argparse.Namespace) -> int:
    prof = load_reflex_profile(Path(args.profile))
    drv = create_driver(
        platform=args.platform,
        ssh_target=args.ssh_target,
        ssh_port=args.ssh_port,
        ssh_user=args.ssh_user,
        harmony_serial=args.harmony_serial,
        android_serial=args.android_serial,
        ios_udid=args.ios_udid,
        wda_url=args.wda_url,
        task_name=args.task_name,
        auto_cleanup_atexit=not args.keep_session,
        background_mode=bool(getattr(args, "background_mode", False)),
        target_app=args.app,
    )
    steer_chan = LiveSteerChannel(Path(args.steer_file)) if args.steer_file else None
    try:
        res = run_reflex_loop(
            driver=drv,
            bar_rules=prof["bar_rules"],
            target_rules=prof["target_rules"],
            app_name=args.app,
            initial_strategy=args.strategy or prof["initial_strategy"],
            target_hz=args.hz,
            max_ticks=args.max_ticks,
            max_duration_sec=args.max_duration_sec,
            steer_channel=steer_chan,
        )
    finally:
        if not args.keep_session and hasattr(drv, "close"):
            drv.close()
    _append_shared_ui_history(
        status=str(res.get("status") or "REVIEW"),
        title=f"Reflex: {Path(args.profile).name}",
        reason=str(res.get("verdict_reason") or res.get("reason") or ""),
        platform=str(drv.platform_name),
        duration_ms=float(res.get("duration_ms") or 0.0),
        report_path="",
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("status") == "PASS" else 2


def cmd_report(args: argparse.Namespace) -> int:
    rec_path = Path(args.record).resolve()
    record = json.loads(rec_path.read_text(encoding="utf-8"))
    out_path = Path(args.out).resolve() if args.out else (rec_path.parent / "replay_report.html")
    html_p = generate_html_replay_report(
        record=record,
        base_dir=rec_path.parent,
        out_html_path=out_path,
        recipe_title=args.title or str(record.get("recipe") or rec_path.parent.name),
    )
    print(
        json.dumps(
            {
                "ok": True,
                "record": f"file://{rec_path}",
                "replay_html": f"file://{html_p}",
                "bytes": html_p.stat().st_size,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_daemon(args: argparse.Namespace) -> int:
    sock_p = Path(args.socket) if args.socket else None
    if args.action == "start":
        res = start_daemon_background(socket_path=sock_p, idle_timeout_sec=float(args.idle_timeout_sec))
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    if args.action == "stop":
        res = stop_daemon(socket_path=sock_p)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.action == "status":
        res = daemon_status(socket_path=sock_p)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.action == "ping":
        t0 = time.perf_counter()
        res = query_daemon({"op": "ping"}, socket_path=sock_p, timeout_sec=2.0)
        res["client_rtt_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    return 1


def cmd_jarvis_hud(args: argparse.Namespace) -> int:
    from omni_daemon import jarvis_hud_status, start_jarvis_hud, stop_jarvis_hud

    act = args.action
    if act == "start":
        res = start_jarvis_hud()
    elif act == "stop":
        res = stop_jarvis_hud()
    else:
        res = jarvis_hud_status()
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


def cmd_voiceprint(args: argparse.Namespace) -> int:
    from voiceprint_guard import (
        clear_owner_voiceprint,
        enroll_owner_from_wavs,
        ensure_voiceprint_model,
        set_voiceprint_preferences,
        verify_wav_against_owner,
        voiceprint_status,
    )

    act = args.action
    if act == "status":
        res = voiceprint_status()
    elif act == "download":
        mp = ensure_voiceprint_model(auto_download=True)
        res = voiceprint_status()
        res["ok"] = mp is not None
    elif act == "enroll":
        wavs = [Path(w) for w in (args.wavs or [])]
        res = enroll_owner_from_wavs(wavs, owner_name=args.owner_name, mode=args.mode)
    elif act == "verify":
        res = verify_wav_against_owner(Path(args.wav) if args.wav else None, mode_override=args.mode or None)
    elif act == "enable":
        res = set_voiceprint_preferences(enabled=True)
    elif act == "disable":
        res = set_voiceprint_preferences(enabled=False)
    elif act == "mode":
        res = set_voiceprint_preferences(mode=args.mode)
    elif act == "clear":
        res = clear_owner_voiceprint()
    else:
        res = {"ok": False, "error": f"unknown_action:{act}"}
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 2


def cmd_watch(args: argparse.Namespace) -> int:
    act = str(args.action or "list").strip().lower()
    if act == "add":
        res = query_daemon(
            {
                "op": "watch-add",
                "condition": str(args.condition or ""),
                "target_app": str(args.app or ""),
                "confirm_with_jev": not bool(getattr(args, "no_jev", False)),
            },
            timeout_sec=10.0,
        )
    elif act == "cancel":
        res = query_daemon({"op": "watch-cancel", "watch_id": str(args.watch_id or "all")}, timeout_sec=6.0)
    else:
        res = query_daemon({"op": "watch-list"}, timeout_sec=6.0)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 2


def cmd_sys_audio(args: argparse.Namespace) -> int:
    act = str(args.action or "status").strip().lower()
    if act == "recent":
        from sys_audio_buffer import read_recent_sys_audio
        rows = read_recent_sys_audio(minutes=float(args.minutes or 5.0))
        res = {"ok": True, "count": len(rows), "lines": rows}
    elif act in ("start", "stop", "status"):
        op_map = {"start": "sys-audio-start", "stop": "sys-audio-stop", "status": "sys-audio-status"}
        res = query_daemon({"op": op_map[act]}, timeout_sec=8.0)
        if not res.get("ok") and res.get("error", "").startswith("daemon_"):
            from sys_audio_buffer import SysAudioManager
            mgr = SysAudioManager()
            res = getattr(mgr, act)()
    else:
        res = {"ok": False, "error": f"unknown_action:{act}"}
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 2


def cmd_dry_run(args: argparse.Namespace) -> int:
    (void_args,) = (args,)
    res = query_daemon({"op": "dry-run"}, timeout_sec=20.0)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 2


def cmd_app_consent(args: argparse.Namespace) -> int:
    from cua_hardening import AppConsentStore

    store = AppConsentStore()
    act = str(args.action or "list").strip().lower()
    bid = str(getattr(args, "bundle_id", "") or "").strip()
    app_nm = str(getattr(args, "app_name", "") or "").strip()
    if act == "list":
        res = store.list_decisions()
    elif act == "allow":
        res = store.set_decision(decision="always_allow", bundle_id=bid, app_name=app_nm)
    elif act == "deny":
        res = store.set_decision(decision="always_deny", bundle_id=bid, app_name=app_nm)
    elif act == "revoke":
        res = store.revoke(bundle_id=bid, app_name=app_nm)
    else:
        res = {"ok": False, "error": f"unknown_action:{act}"}
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 2


def cmd_connect(args: argparse.Namespace) -> int:
    from mcp_connect import connect_mcp_client, list_all_client_registrations

    client = str(args.client or "status").strip().lower()
    if client == "status":
        res = list_all_client_registrations()
    else:
        res = connect_mcp_client(
            client,
            transport=str(getattr(args, "transport", "stdio") or "stdio"),
            http_url=str(getattr(args, "http_url", "http://127.0.0.1:8765/mcp") or "http://127.0.0.1:8765/mcp"),
            dry_run=bool(getattr(args, "dry_run", False)),
            disconnect=bool(getattr(args, "disconnect", False)),
        )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 2


def cmd_key_vault(args: argparse.Namespace) -> int:
    from keychain_vault import delete_byom_api_key, get_vault_status, migrate_file_vault_to_keychain, store_byom_api_key

    act = str(args.action or "status").strip().lower()
    if act == "status":
        res = {"ok": True, **get_vault_status()}
    elif act == "migrate":
        res = migrate_file_vault_to_keychain()
    elif act == "clear":
        res = delete_byom_api_key()
    elif act == "set":
        env_nm = str(getattr(args, "api_key_env", "OPENAI_API_KEY") or "OPENAI_API_KEY").strip()
        secret = os.environ.get(env_nm, "").strip()
        if not secret:
            res = {"ok": False, "error": f"env_var_empty:{env_nm}"}
        else:
            res = store_byom_api_key(secret)
    else:
        res = {"ok": False, "error": f"unknown_action:{act}"}
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 2


def cmd_ledger(args: argparse.Namespace) -> int:
    lim = int(getattr(args, "limit", 10) or 10)
    res = query_daemon({"op": "task-ledger", "limit": lim}, timeout_sec=5.0)
    if not res.get("ok"):
        from task_ledger import format_ledger_summary_zh, list_recent_tasks
        res = {"ok": True, "tasks": list_recent_tasks(limit=lim), "summary": format_ledger_summary_zh(limit=4)}
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_persona(args: argparse.Namespace) -> int:
    val = str(getattr(args, "persona", "") or "").strip().lower()
    req = {"op": "jarvis-persona"}
    if val in ("pragmatic", "butler"):
        req["persona"] = val
    res = query_daemon(req, timeout_sec=5.0)
    if not res.get("ok"):
        from jarvis_brain import load_jarvis_persona, save_jarvis_persona
        p = save_jarvis_persona(val) if val in ("pragmatic", "butler") else load_jarvis_persona()
        res = {"ok": True, "persona": p}
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_jarvis(args: argparse.Namespace) -> int:
    text = str(args.text or "").strip()
    speak = not bool(getattr(args, "no_speak", False))
    if getattr(args, "stop", False):
        res = query_daemon({"op": "jarvis-stop"}, timeout_sec=3.0)
        if not res.get("ok"):
            from jarvis_brain import write_jarvis_hud_state
            from jarvis_tts import get_jarvis_speaker
            get_jarvis_speaker().stop()
            write_jarvis_hud_state(state="idle", kicker="J.A.R.V.I.S · STANDBY", text="", sub="", route="STOP")
            res = {"ok": True, "stopped": True}
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if not text:
        print(json.dumps({"ok": False, "error": "missing --text"}, ensure_ascii=False))
        return 2

    # Prefer warm daemon so active HUD, screen capture & memory stay hot
    d_res = query_daemon({"op": "jarvis-turn", "utterance": text, "speak": speak}, timeout_sec=150.0)
    if d_res.get("ok") or d_res.get("route"):
        print(json.dumps(d_res, ensure_ascii=False, indent=2))
        return 0 if d_res.get("ok") else 2

    # Direct local fallback when warm daemon is not running
    from jarvis_brain import run_jarvis_turn
    from omni_daemon import _load_omni_settings_and_key

    cfg, api_key = _load_omni_settings_and_key()
    res = run_jarvis_turn(
        utterance=text,
        endpoint=str(args.endpoint or cfg.get("endpoint") or ""),
        model=str(args.model or cfg.get("model") or ""),
        api_key=api_key,
        kb_dir=str(args.kb_dir or cfg.get("kb_dir") or "") or None,
        speak=speak,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 2


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=f"Omni-UI-Pilot {OMNI_RELEASE_TAG} Cross-OS Realtime Copilot & Anti-False-Green UI QA Workbench")
    p.add_argument("--version", action="version", version=f"omni-ui-pilot {OMNI_VERSION}")
    p.add_argument("--platform", default="auto", help="auto|macos|windows|linux|android|ios|harmonyos|tabbit|web|all")
    p.add_argument("--ssh-target", default=None, help="Remote SSH host for Windows/Linux (e.g. Administrator@198.51.100.10)")
    p.add_argument("--ssh-port", type=int, default=22, help="Remote SSH port")
    p.add_argument("--ssh-user", default=None, help="Interactive desktop user on remote Windows (defaults to user in --ssh-target or Administrator)")
    p.add_argument("--ssh-cred-id", default=None, help="Opaque Keychain credential ID for SSH_ASKPASS password auth (never pass plaintext passwords on CLI)")
    p.add_argument("--ssh-auth-mode", default="key", choices=["key", "password", "auto"], help="SSH authentication mode: key | password | auto")
    p.add_argument("--ssh-key-path", default=None, help="Optional SSH private key file path")
    p.add_argument("--harmony-serial", default=None, help="HarmonyOS `hdc` target serial/IP")
    p.add_argument("--android-serial", default=None, help="Android `adb` target serial or IP:port (Xiaomi/OPPO/vivo/Samsung/Emulator)")
    p.add_argument("--ios-udid", default=None, help="iOS device UDID")
    p.add_argument("--wda-url", default=None, help="iOS WebDriverAgent URL (default http://127.0.0.1:8100)")
    p.add_argument("--task-name", default="omni-ui-pilot-tabbit", help="Isolated Tabbit task name when --platform tabbit")
    p.add_argument("--keep-session", action="store_true", help="Retain Tabbit task tab across chained multi-recipe steps (default: auto-close & discard temporary tabs!)")
    p.add_argument("--background-mode", action="store_true", help="macOS true Background Mode: occluded window capture + AXPress/AXSetValue & CGEventPostToPid with zero cursor movement or focus steal")
    p.add_argument("--atomic-restore", action="store_true", help="When a non-AX app (e.g. Qt) drops background PID events, atomically restore user cursor & foreground app after action")

    sub = p.add_subparsers(dest="subcmd", required=True)

    sub.add_parser("doctor", help="Check OS native driver permissions, DPI/Retina scale, Session-1/Wayland/HDC readiness")

    p_ins = sub.add_parser("inspect", help="Capture RAM frame + normalized UI tree and save evidence deep links")
    p_ins.add_argument("--app", default=None, help="Target app name or window title substring")
    p_ins.add_argument("--max-nodes", type=int, default=140)
    p_ins.add_argument("--no-privacy-guard", action="store_true")
    p_ins.add_argument("--out-dir", required=True)

    p_run = sub.add_parser("run-recipe", help="Execute cross-OS semantic UI recipe with 300-CPM chunking & 4 QA gates")
    p_run.add_argument("--recipe", required=True)
    p_run.add_argument("--app", default=None)
    p_run.add_argument("--out-dir", required=True)
    p_run.add_argument("--copilot-only", action="store_true", help="Disable mandatory QA assertions requirement")
    p_run.add_argument("--allow-healed-pass", action="store_true", help="Allow coordinate-healed steps to PASS instead of REVIEW")
    p_run.add_argument("--allow-test-mutations", action="store_true")
    p_run.add_argument("--no-jev", action="store_true")
    p_run.add_argument("--no-privacy-guard", action="store_true")
    p_run.add_argument("--aim-overlay", action="store_true", help="Flash click-through HUD target ring before clicking")
    p_run.add_argument("--teach-mode", action="store_true", help="Real-time teaching mode: circle target on screen without clicking")
    p_run.add_argument("--steer-file", default=None, help="JSONL hot-steer pipe for mid-execution voice/text interrupt")
    p_run.add_argument("--close-session", action="store_true", help="Close isolated browser/session handle after recipe ends")
    p_run.add_argument("--no-seat-lock", action="store_true", help="Skip GUI seat mutex lock")
    p_run.add_argument("--seat-timeout-sec", type=float, default=90.0, help="Max wait seconds for GUI seat mutex")
    p_run.add_argument("--scene-profile", default="office_qa", choices=["office_qa", "dynamic_canvas_60fps"], help="Suppress static dHash animation trips on 60FPS WebGL/canvas")
    p_run.add_argument("--human-authorized-actions", default="", help="Comma-separated human-preauthorized action verbs (e.g. 'send,enter'); NEVER bypasses L1 hard-block")
    p_run.add_argument("--permission-mode", choices=["readonly", "standard", "full"], default=None, help="3-tier permission mode: readonly (仅可查看) | standard (受控操作) | full (完全权限)")
    p_run.add_argument("--no-html-report", action="store_true", help="Skip automatic single-file replay_report.html generation")

    p_rep = sub.add_parser("report", help="Render single-file offline interactive timeline HTML replay report from execution_record.json")
    p_rep.add_argument("--record", required=True, help="Path to execution_record.json")
    p_rep.add_argument("--out", default="", help="Optional output HTML path (defaults to sibling replay_report.html)")
    p_rep.add_argument("--title", default="", help="Optional custom report title")

    p_dm = sub.add_parser("daemon", help="Manage zero-idle-CPU warm AF_UNIX resident daemon (eliminates ~550ms Python/Quartz cold start)")
    p_dm.add_argument("action", choices=["start", "stop", "status", "ping"])
    p_dm.add_argument("--socket", default="", help="Optional custom Unix socket path")
    p_dm.add_argument("--idle-timeout-sec", type=float, default=1800.0, help="Idle auto-exit seconds (default 1800 = 30 min)")

    p_ver = sub.add_parser("verify", help="Standalone Gate QA-4 zero-trust recomputation of 5-state verdict")
    p_ver.add_argument("--record", required=True)
    p_ver.add_argument("--strict-qa", action="store_true")

    p_ben = sub.add_parser("benchmark", help="Measure 0-disk RAM frame capture ms & chunk action rate (CPM)")
    p_ben.add_argument("--iterations", type=int, default=10)
    p_ben.add_argument(
        "--inject",
        action="store_true",
        help="Opt-in: also time a real background-mode injection primitive (inject_hover) per step; "
             "default is strictly read-only and injects nothing",
    )
    p_ben.add_argument(
        "--app",
        default=None,
        help="Optional target app name for background-mode capture (--inject); defaults to the active app",
    )

    p_cop = sub.add_parser("copilot", help="Run cloud Gemini Live WebSocket or LAN UI-TARS streaming copilot loop")
    p_cop.add_argument("--goal", default="")
    p_cop.add_argument("--voice-clip-sec", type=int, default=0, help="Record N-sec microphone command via ffmpeg/Speech/Whisper")
    p_cop.add_argument("--audio-file", default=None, help="Optional pre-recorded WAV/M4A voice command file")
    p_cop.add_argument("--app", default=None)
    p_cop.add_argument(
        "--backend",
        choices=["gemini_live_ws", "openai_compat", "anthropic", "openai_responses", "gemini_rest", "claude_cli", "codex_cli", "auto"],
        default="openai_compat",
    )
    p_cop.add_argument("--endpoint", default="")
    p_cop.add_argument("--model", default="")
    p_cop.add_argument(
        "--api-key-env",
        default="",
        help="Override API key env var name (auto-selected by --backend when omitted: ANTHROPIC_API_KEY / OPENAI_API_KEY / GEMINI_API_KEY)",
    )
    p_cop.add_argument("--max-rounds", type=int, default=8)
    p_cop.add_argument("--allow-test-mutations", action="store_true")
    p_cop.add_argument("--no-jev", action="store_true")
    p_cop.add_argument("--aim-overlay", action="store_true")
    p_cop.add_argument("--teach-mode", action="store_true")
    p_cop.add_argument("--steer-file", default=None)
    p_cop.add_argument("--stream-lines", action="store_true", help="Freefall-style NDJSON line-by-line streaming: execute Step 1 while Step 2 is still generating")
    p_cop.add_argument("--permission-mode", choices=["readonly", "standard", "full"], default=None, help="3-tier permission mode: readonly (仅可查看) | standard (受控操作) | full (完全权限)")
    p_cop.add_argument("--no-html-report", action="store_true", help="Skip automatic single-file replay_report.html generation")
    p_cop.add_argument("--kb-dir", default="", help="Optional local Markdown/Obsidian knowledge base directory (BYOKB; or set OMNI_KB_DIR)")
    p_cop.add_argument("--text-only-ocr", action="store_true", help="Zero-image local Neural OCR text mode for pure-text LLMs (DeepSeek / Qwen3 / corporate text gateways)")
    p_cop.add_argument("--scene-profile", default="office_qa", choices=["office_qa", "dynamic_canvas_60fps", "game_pilot"])
    p_cop.add_argument("--scene-mode", default="office", choices=["office", "game"], help="office (8-round background/QA) or game (40-round live companion with dHash idle skip & live HUD thoughts)")
    p_cop.add_argument("--hud-file", default=None, help="Atomic JSON file updated with live Chinese thought subtitles for floating HUD")
    p_cop.add_argument("--human-authorized-actions", default="", help="Comma-separated single-shot authorized action keywords")

    p_str = sub.add_parser("steer", help="Inject mid-execution live text/voice redirect or pause into an active session")
    p_str.add_argument("--steer-file", required=True)
    p_str.add_argument("--text", default="")
    p_str.add_argument("--voice-clip-sec", type=int, default=0)
    p_str.add_argument("--audio-file", default=None, help="Optional WAV/M4A voice clip to transcribe into steer directive")

    p_hl = sub.add_parser("highlight", help="Draw click-through on-screen teaching circle at logical (x, y)")
    p_hl.add_argument("--x", type=float, required=True)
    p_hl.add_argument("--y", type=float, required=True)
    p_hl.add_argument("--label", default="")
    p_hl.add_argument("--duration-ms", type=int, default=1200)

    p_vd = sub.add_parser("voice-daemon", help="Manage <15MB Apple Neural Engine full-duplex voice wake & barge-in daemon")
    p_vd.add_argument("action", choices=["start", "stop", "status", "simulate"])
    p_vd.add_argument("--idle-timeout-sec", type=int, default=86400, help="Auto-sleep timeout in seconds (default 86400 = 24h)")
    p_vd.add_argument("--vad-threshold", type=float, default=0.006, help="RMS speech onset gate")
    p_vd.add_argument("--tts-ack", action="store_true", help="Enable short echo-safe spoken acknowledgements")
    p_vd.add_argument("--text", default="", help="Simulated spoken phrase when action=simulate")
    p_vd.add_argument("--state-dir", default=None)

    p_lex = sub.add_parser("learn-lexicon", help="Non-destructively hover unlabeled toolbar icons and build visual_lexicon.json via local OCR")
    p_lex.add_argument("--output", required=True, help="Output lexicon JSON path")
    p_lex.add_argument("--app", default=None)
    p_lex.add_argument("--open-url", default="", help="Optional target URL when --platform tabbit|web")
    p_lex.add_argument("--roi", default="", help="Optional normalized toolbar ROI 'x,y,w,h' in [0..1]")
    p_lex.add_argument("--max-icons", type=int, default=16)
    p_lex.add_argument("--hover-ms", type=int, default=320)

    p_pack = sub.add_parser("portable-pack", help="Package omni-ui-pilot into a colleague-ready zero-personal-path .zip + .sha256")
    p_pack.add_argument("--output", required=True, help="Output .zip path")

    p_kb = sub.add_parser("kb-search", help="Zero-RAM SQLite FTS5 search over optional local Markdown knowledge base (BYOKB)")
    p_kb.add_argument("--query", required=True, help="Search query (e.g. 'OpsPortal 测试环境')")
    p_kb.add_argument("--kb-dir", default="", help="Local Markdown/Obsidian KB folder (falls back to OMNI_KB_DIR / kb_config.json)")
    p_kb.add_argument("--top-k", type=int, default=3)
    p_kb.add_argument("--save-kb-dir", default=None, help="Optionally save kb_dir into ~/.config/omni-ui-pilot/kb_config.json")

    p_jv = sub.add_parser("jarvis", help="Send a conversational/screen-QA/action turn to J.A.R.V.I.S. brain + 3D HUD + streaming male TTS")
    p_jv.add_argument("--text", default="", help="Spoken or typed utterance (e.g. '贾维斯，看看当前屏幕报错')")
    p_jv.add_argument("--no-speak", action="store_true", help="Disable TTS voice reply")
    p_jv.add_argument("--stop", action="store_true", help="Instant <10ms barge-in stop for TTS & running tasks")
    p_jv.add_argument("--endpoint", default="", help="Optional OpenAI-compatible endpoint override")
    p_jv.add_argument("--model", default="", help="Optional model name override")
    p_jv.add_argument("--kb-dir", default="", help="Optional BYOKB path override")

    p_jh = sub.add_parser("jarvis-hud", help="Start/stop/status the frameless 3D gold-cyan J.A.R.V.I.S. floating magnetic core HUD (macOS)")
    p_jh.add_argument("action", choices=["start", "stop", "status"])

    p_vp = sub.add_parser("voiceprint", help="Manage on-device 3D-Speaker CAM++ ONNX owner speaker verification (声纹认主)")
    p_vp.add_argument("action", choices=["status", "download", "enroll", "verify", "enable", "disable", "mode", "clear"])
    p_vp.add_argument("--wavs", nargs="*", default=[], help="3-5 WAV sample paths for enroll")
    p_vp.add_argument("--wav", default="", help="Single WAV path for verify")
    p_vp.add_argument("--mode", default="standard", choices=["relaxed", "standard", "strict"])
    p_vp.add_argument("--owner-name", default="owner")

    p_w = sub.add_parser("watch", help="Proactive 0-Token Screen Sentinel ('Tell me when...' dHash + Vision OCR + Jev)")
    p_w.add_argument("action", choices=["add", "list", "cancel"])
    p_w.add_argument("--condition", default="", help="Natural language watch condition (e.g. '部署完成时叫我')")
    p_w.add_argument("--app", default="", help="Optional target app name")
    p_w.add_argument("--watch-id", default="all", help="Watch ID to cancel (or 'all')")
    p_w.add_argument("--no-jev", action="store_true", help="Disable L2 TypeSafe Jev semantic confirmation")

    p_sa = sub.add_parser("sys-audio", help="On-demand macOS ScreenCaptureKit 5-min rolling system audio hearing")
    p_sa.add_argument("action", choices=["status", "start", "stop", "recent"])
    p_sa.add_argument("--minutes", type=float, default=5.0)

    sub.add_parser("dry-run", help="Safe Zero-Click Real-Screen Dry-Run onboarding with click-through aim rings")
    sub.add_parser("onboard-check", help="Zero-friction colleague onboarding & 6-platform driver contract self-check")

    p_ns = sub.add_parser("night-shift", help="Locked-screen Night-Shift: auth session vault, caffeinate batch runner, deferred unlock queue & remote target pool")
    p_ns.add_argument(
        "action",
        choices=[
            "status", "auth-save", "auth-list", "auth-clear", "auth-keepalive",
            "deferred-list", "deferred-replay", "deferred-clear",
            "target-add", "target-list", "target-remove", "run-batch",
        ],
    )
    p_ns.add_argument("--url-filter", default="", help="Optional URL/host filter for auth-save")
    p_ns.add_argument("--ttl-hours", type=float, default=16.0, help="Auth vault TTL in hours (default 16)")
    p_ns.add_argument("--origin", default="all", help="Origin to clear for auth-clear")
    p_ns.add_argument("--deferred-id", default="all", help="Deferred task ID to clear")
    p_ns.add_argument("--alias", default="", help="Remote lab target alias (e.g. win-lab-01)")
    p_ns.add_argument("--remote-platform", default="windows", choices=["windows", "linux", "harmonyos"])
    p_ns.add_argument("--batch-file", default="", help="JSON file of overnight tasks for run-batch")
    p_ns.add_argument("--probe", action="store_true", help="Probe TCP/HDC reachability of registered remote targets")

    p_lg = sub.add_parser("ledger", help="Inspect async background task ledger & active sentinel watches")
    p_lg.add_argument("--limit", type=int, default=10)

    p_ps = sub.add_parser("persona", help="Get or switch J.A.R.V.I.S. persona (pragmatic | butler)")
    p_ps.add_argument("persona", nargs="?", default="", choices=["", "pragmatic", "butler"])

    p_ac = sub.add_parser("app-consent", help="Manage per-app Bundle-ID persistent permission policy (always_allow / always_deny / revoke)")
    p_ac.add_argument("action", choices=["list", "allow", "deny", "revoke"])
    p_ac.add_argument("--bundle-id", default="", help="macOS Bundle ID (e.g. com.apple.calculator or com.tencent.xinWeChat)")
    p_ac.add_argument("--app-name", default="", help="Optional display app name fallback")

    p_con = sub.add_parser("connect", help="One-command MCP registration into Claude Code / Cursor / Codex / Antigravity / Qoder")
    p_con.add_argument("client", choices=["claude", "cursor", "codex", "antigravity", "qoder", "all", "status"], help="Target AI client or 'all' / 'status'")
    p_con.add_argument("--transport", choices=["stdio", "http"], default="stdio", help="MCP transport (default: stdio)")
    p_con.add_argument("--http-url", default="http://127.0.0.1:8765/mcp", help="HTTP MCP URL when --transport http")
    p_con.add_argument("--dry-run", action="store_true", help="Preview changes without modifying config files")
    p_con.add_argument("--disconnect", action="store_true", help="Remove omni-ui-pilot entry from target client config")

    p_kv = sub.add_parser("key-vault", help="Manage BYOM API key in macOS Login Keychain (with 0600 file fallback)")
    p_kv.add_argument("action", choices=["status", "set", "migrate", "clear"])
    p_kv.add_argument("--api-key-env", default="OPENAI_API_KEY", help="Env var holding key when action=set")

    p_ref = sub.add_parser("reflex-run", help="Run <15ms 25-60Hz System-1 local pixel-reflex loop + System-2 strategy hot-swap for dynamic WebGL/canvas/sandbox game QA")
    p_ref.add_argument("--profile", required=True, help="Path to reflex profile JSON (bar_rules + target_rules)")
    p_ref.add_argument("--app", default=None)
    p_ref.add_argument("--strategy", default="", help="Override initial System-2 strategy (advance|retreat|hold)")
    p_ref.add_argument("--hz", type=float, default=25.0)
    p_ref.add_argument("--max-ticks", type=int, default=60)
    p_ref.add_argument("--max-duration-sec", type=float, default=10.0)
    p_ref.add_argument("--steer-file", default=None, help="Optional JSONL steer pipe for System-2 live strategy switching")

    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    dispatch = {
        "doctor": cmd_doctor,
        "inspect": cmd_inspect,
        "run-recipe": cmd_run_recipe,
        "verify": cmd_verify,
        "benchmark": cmd_benchmark,
        "copilot": cmd_copilot,
        "steer": cmd_steer,
        "highlight": cmd_highlight,
        "voice-daemon": cmd_voice_daemon,
        "learn-lexicon": cmd_learn_lexicon,
        "portable-pack": cmd_portable_pack,
        "kb-search": cmd_kb_search,
        "jarvis": cmd_jarvis,
        "jarvis-hud": cmd_jarvis_hud,
        "voiceprint": cmd_voiceprint,
        "watch": cmd_watch,
        "sys-audio": cmd_sys_audio,
        "dry-run": cmd_dry_run,
        "onboard-check": cmd_onboard_check,
        "night-shift": cmd_night_shift,
        "app-consent": cmd_app_consent,
        "connect": cmd_connect,
        "key-vault": cmd_key_vault,
        "ledger": cmd_ledger,
        "persona": cmd_persona,
        "reflex-run": cmd_reflex_run,
        "report": cmd_report,
        "daemon": cmd_daemon,
    }
    return dispatch[args.subcmd](args)


if __name__ == "__main__":
    sys.exit(main())
