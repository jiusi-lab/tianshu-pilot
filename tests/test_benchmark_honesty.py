#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Benchmark honesty contract tests for `scripts/workbench.py::cmd_benchmark`.

Pure in-memory stub driver: no real screen capture, no OS permissions, no input injection.
Runnable on ubuntu-latest + Python 3.11 with only Pillow installed:

    python -B -m unittest discover -s tests -p "test_*.py" -v
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
import time
import unittest
from pathlib import Path
from typing import Optional
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import workbench  # noqa: E402


class _StubFrame:
    def __init__(self, dhash64: int):
        self.dhash64 = dhash64


class _StubPointerWindow:
    def __init__(self, cursor_x: float, cursor_y: float, active_app: str):
        self.cursor_x = cursor_x
        self.cursor_y = cursor_y
        self.active_pid = 4242
        self.active_app = active_app
        self.active_title = "Stub Window"


class StubBenchmarkDriver:
    """In-memory driver recording every capture/takeover/injection call."""

    platform_name = "stub-bench"

    def __init__(
        self,
        capture_delay_s: float = 0.001,
        inject_delay_s: float = 0.0005,
        capture_error: Optional[Exception] = None,
        capture_fail_on_call: Optional[int] = None,
    ):
        self.capture_delay_s = capture_delay_s
        self.inject_delay_s = inject_delay_s
        self.capture_error = capture_error
        self.capture_fail_on_call = capture_fail_on_call
        self.background_mode = False
        self.background_target_app = None
        self.capture_calls = []
        self.takeover_calls = 0
        self.inject_events = []
        self.closed = False
        self._hash = 0

    # --- read-only surface required by cmd_benchmark ---
    def capture_frame(self, app_name=None, max_long_edge=None):
        call_index = len(self.capture_calls)
        self.capture_calls.append({"app_name": app_name, "max_long_edge": max_long_edge})
        if self.capture_delay_s:
            time.sleep(self.capture_delay_s)
        if self.capture_fail_on_call is not None and call_index == self.capture_fail_on_call:
            raise RuntimeError("late capture failure")
        if self.capture_error is not None:
            raise self.capture_error
        self._hash += 1
        return _StubFrame(0x1000 + self._hash)

    def check_human_takeover(self, *args, **kwargs):
        self.takeover_calls += 1
        return False, ""

    def read_pointer_and_active_window(self):
        return _StubPointerWindow(100.0, 200.0, "StubApp")

    def close(self):
        self.closed = True

    # --- injection-type surface: must never be touched unless --inject is explicit ---
    def inject_hover(self, lx, ly):
        self.inject_events.append("inject_hover")
        if self.inject_delay_s:
            time.sleep(self.inject_delay_s)

    def inject_scroll(self, lx, ly, delta_x=0.0, delta_y=300.0):
        self.inject_events.append("inject_scroll")

    def inject_click(self, lx, ly, button="left", click_count=1):
        self.inject_events.append("inject_click")

    def inject_drag(self, *args, **kwargs):
        self.inject_events.append("inject_drag")

    def send_hotkey(self, keys):
        self.inject_events.append("send_hotkey")

    def type_unicode_direct(self, text):
        self.inject_events.append("type_unicode_direct")

    def paste_unicode_text(self, text, settle_ms=95):
        self.inject_events.append("paste_unicode_text")


def _benchmark_args(iterations: int = 4, inject: bool = False):
    argv = ["benchmark", "--iterations", str(iterations)]
    if inject:
        argv.append("--inject")
    return workbench.build_parser().parse_args(argv)


def _run_benchmark(args):
    stub = StubBenchmarkDriver()
    buf = io.StringIO()
    with mock.patch.object(workbench, "create_driver", return_value=stub) as create_driver:
        with contextlib.redirect_stdout(buf):
            rc = workbench.cmd_benchmark(args)
    return rc, json.loads(buf.getvalue()), stub, create_driver


class BenchmarkHonestyContractTest(unittest.TestCase):
    def test_default_output_reports_honest_pacing_and_measured_engine_cost(self):
        rc, data, stub, create_driver = _run_benchmark(_benchmark_args(iterations=4))
        self.assertEqual(rc, 0)
        # Honesty fields required by the contract.
        self.assertIs(data.get("real_input_injected"), False)
        self.assertIn("pacing_only_actions_per_min", data)
        self.assertIn("engine_effective_actions_per_min", data)
        self.assertGreater(data.get("engine_ms_per_step", 0), 0)
        note = str(data.get("note", ""))
        self.assertTrue(
            ("不可" in note) or ("not comparable" in note.lower()),
            "note must say the pacing figure is not comparable to a real CPM metric",
        )
        # The fake throughput field name must no longer be emitted.
        self.assertNotIn("effective_actions_per_min", data)
        # Existing legacy fields must be preserved.
        for legacy_key in (
            "median_ram_capture_ms",
            "chunk_steps",
            "chunk_total_ms",
            "ssd_temp_bytes_written",
            "active_window",
        ):
            self.assertIn(legacy_key, data)
        self.assertEqual(data["chunk_steps"], 4)
        self.assertEqual(data["active_window"], "StubApp")

    def test_default_mode_never_calls_any_injection_method(self):
        rc, data, stub, _ = _run_benchmark(_benchmark_args(iterations=4))
        self.assertEqual(rc, 0)
        self.assertEqual(stub.inject_events, [], "default benchmark must be strictly read-only")
        self.assertIsNone(data.get("inject_primitive"))
        self.assertIsNone(data.get("action_injection_ms_per_step"))
        self.assertIsNone(data.get("injected_effective_actions_per_min"))
        self.assertIs(data.get("injection_probe_only"), False)

    def test_default_mode_does_not_ask_driver_for_background_mode(self):
        _, _, _, create_driver = _run_benchmark(_benchmark_args(iterations=4))
        self.assertIs(create_driver.call_args.kwargs.get("background_mode"), False)

    def test_engine_loop_uses_takeover_poll_plus_960px_capture(self):
        _, data, stub, _ = _run_benchmark(_benchmark_args(iterations=4))
        self.assertTrue(all(c["max_long_edge"] == 960 for c in stub.capture_calls))
        # 5 warmup captures + 1 pacing tail capture + 4 engine-step captures
        self.assertEqual(len(stub.capture_calls), 10)
        self.assertGreaterEqual(stub.takeover_calls, 8)
        self.assertGreater(data["engine_effective_actions_per_min"], 0)

    def test_inject_flag_is_opt_in_and_defaults_off(self):
        self.assertIs(workbench.build_parser().parse_args(["benchmark"]).inject, False)
        self.assertIs(workbench.build_parser().parse_args(["benchmark", "--inject"]).inject, True)

    def test_inject_mode_uses_background_mode_and_measures_only_the_primitive(self):
        args = _benchmark_args(iterations=4, inject=True)
        stub = StubBenchmarkDriver()
        stub.background_mode = True
        buf = io.StringIO()
        with mock.patch.object(workbench, "create_driver", return_value=stub) as create_driver:
            with contextlib.redirect_stdout(buf):
                rc = workbench.cmd_benchmark(args)
        data = json.loads(buf.getvalue())
        self.assertEqual(rc, 0)
        self.assertIs(create_driver.call_args.kwargs.get("background_mode"), True)
        self.assertIs(data["real_input_injected"], True)
        self.assertIs(data["injection_probe_only"], True)
        self.assertEqual(data["inject_primitive"], "inject_hover")
        self.assertEqual(stub.inject_events.count("inject_hover"), 4)
        self.assertGreater(data["action_injection_ms_per_step"], 0)
        self.assertGreater(data["injected_effective_actions_per_min"], 0)
        self.assertEqual(stub.background_target_app, "StubApp")
        # Only the harmless hover primitive is ever used: never click/scroll/hotkey.
        self.assertEqual(set(stub.inject_events), {"inject_hover"})

    def test_inject_is_refused_when_driver_is_not_in_background_mode(self):
        args = _benchmark_args(iterations=4, inject=True)
        stub = StubBenchmarkDriver()  # background_mode stays False
        buf = io.StringIO()
        with mock.patch.object(workbench, "create_driver", return_value=stub):
            with contextlib.redirect_stdout(buf):
                rc = workbench.cmd_benchmark(args)
        data = json.loads(buf.getvalue())
        self.assertEqual(rc, 0)
        self.assertEqual(stub.inject_events, [])
        self.assertIs(data["real_input_injected"], False)
        self.assertEqual(data["injection_error"], "background_mode_unavailable_on_platform")

    def test_capture_exception_degrades_with_nonzero_exit(self):
        stub = StubBenchmarkDriver(capture_error=RuntimeError("CGWindowListCreateImage returned empty image"))
        buf = io.StringIO()
        with mock.patch.object(workbench, "create_driver", return_value=stub):
            with contextlib.redirect_stdout(buf):
                rc = workbench.cmd_benchmark(_benchmark_args(iterations=4))
        data = json.loads(buf.getvalue())
        self.assertNotEqual(rc, 0)
        self.assertIs(data["ok"], False)
        self.assertIs(data["degraded"], True)
        self.assertEqual(data["reason"], "capture_unavailable")
        self.assertEqual(data["stage"], "warmup_capture")
        self.assertIn("CGWindowListCreateImage returned empty image", data["detail"])
        self.assertNotIn("engine_effective_actions_per_min", data)

    def test_capture_timeout_degrades_instead_of_hanging(self):
        stub = StubBenchmarkDriver(capture_delay_s=1.0)
        buf = io.StringIO()
        t0 = time.perf_counter()
        with mock.patch.object(workbench, "_BENCH_CAPTURE_TIMEOUT_S", 0.05), mock.patch.object(
            workbench, "create_driver", return_value=stub
        ):
            with contextlib.redirect_stdout(buf):
                rc = workbench.cmd_benchmark(_benchmark_args(iterations=4))
        elapsed = time.perf_counter() - t0
        data = json.loads(buf.getvalue())
        self.assertNotEqual(rc, 0)
        self.assertIs(data["ok"], False)
        self.assertIs(data["degraded"], True)
        self.assertEqual(data["reason"], "capture_unavailable")
        self.assertEqual(data["stage"], "warmup_capture")
        self.assertIn("timeout", data["detail"])
        self.assertLess(elapsed, 0.9, "guarded capture must not wait for the stuck capture to finish")

    def test_capture_failure_in_engine_loop_degrades_with_stage(self):
        # 5 warmup + 1 pacing-tail call succeed; the first engine-loop capture (index 6) fails.
        stub = StubBenchmarkDriver(capture_fail_on_call=6)
        buf = io.StringIO()
        with mock.patch.object(workbench, "create_driver", return_value=stub):
            with contextlib.redirect_stdout(buf):
                rc = workbench.cmd_benchmark(_benchmark_args(iterations=4))
        data = json.loads(buf.getvalue())
        self.assertNotEqual(rc, 0)
        self.assertIs(data["degraded"], True)
        self.assertEqual(data["reason"], "capture_unavailable")
        self.assertEqual(data["stage"], "engine_capture")


if __name__ == "__main__":
    unittest.main(verbosity=2)
