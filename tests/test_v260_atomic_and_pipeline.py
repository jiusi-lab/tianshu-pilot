#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Regression suite for v2.6.0 architectural upgrades:
  1. Standalone paste_text / type_text atomic focus+restore under Qt归还
  2. Frontmost PID verification before ANY HID keyboard event (blocks cross-window leaks)
  3. Closed-to-tray Qt window reopen fallback under Qt归还 (with snapshot/restore)
  4. Prefetched frame & UI-tree reuse across streamed NDJSON steps (eliminating redundant captures)
  5. Qt归还 Command+F -> paste_text single-round search combo & modular deterministic_handlers
"""

from __future__ import annotations

import io
import json
import sys
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from PIL import Image

SKILL_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = SKILL_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import deterministic_handlers as dh  # noqa: E402
import omni_daemon as od  # noqa: E402
import stream_copilot as sc  # noqa: E402
from chunk_runner import ChunkRunner  # noqa: E402
from protocol import (  # noqa: E402
    ActionStep,
    FramePacket,
    PointerAndWindowState,
    UINode,
    WindowMeta,
    compute_dhash64_from_pil,
    encode_pil_to_ram,
)


def _make_stub_frame(color=(30, 34, 42)) -> FramePacket:
    img = Image.new("RGB", (320, 200), color)
    jpg, w, h = encode_pil_to_ram(img, max_long_edge=320)
    return FramePacket(
        image_bytes=jpg,
        mime_type="image/jpeg",
        frame_w=w,
        frame_h=h,
        logical_origin_x=0.0,
        logical_origin_y=0.0,
        logical_w=320.0,
        logical_h=200.0,
        scale_factor=1.0,
        dhash64=compute_dhash64_from_pil(img),
        timestamp_ms=1,
    )


class _AtomicMockMacDriver:
    platform_name = "macos"

    def __init__(self, frontmost_ok: bool = True) -> None:
        self.background_mode = True
        self.strict_background = False
        self.atomic_restore_fallback = True
        self.background_target_app = "WeChat"
        self._frontmost_ok = frontmost_ok
        self._frames = [_make_stub_frame((30, 34, 42)), _make_stub_frame((80, 120, 160))]
        self.capture_calls = 0
        self.dump_calls = 0
        self.events = []

    def wait_for_human_idle(self, min_idle_sec: float = 0.0, timeout_sec: float = 1.0) -> bool:
        return True

    def reset_takeover_baseline(self) -> None:
        pass

    def check_human_takeover(self, max_drift_px: float = 24.0):
        return False, ""

    def read_pointer_and_active_window(self) -> PointerAndWindowState:
        return PointerAndWindowState(20.0, 20.0, 200, "WeChat", "微信", False)

    def list_windows(self):
        return [WindowMeta("1", 200, "WeChat", "微信", (0.0, 0.0, 320.0, 200.0), True, False)]

    def capture_frame(self, app_name=None, max_long_edge=None) -> FramePacket:
        idx = min(self.capture_calls, len(self._frames) - 1)
        self.capture_calls += 1
        return self._frames[idx]

    def dump_ui_tree(self, app_name=None, max_nodes: int = 60):
        self.dump_calls += 1
        return [UINode("b1", "button", "发送", (260.0, 160.0, 48.0, 28.0), True, False, "AXButton")]

    def snapshot_user_desktop_state(self):
        self.events.append("snapshot")
        return {"cursor": (10.0, 10.0), "front_pid": 999}

    def restore_user_desktop_state(self, snap):
        self.events.append(("restore", snap["front_pid"]))

    def focus_app(self, app_name: str):
        self.events.append(("focus", app_name))

    def verify_frontmost_matches(self, app_name=None):
        self.events.append(("verify_frontmost", app_name))
        if self._frontmost_ok:
            return True, str(app_name or "")
        return False, "frontmost_mismatch(expected=WeChat,actual=Notes)"

    def send_hotkey(self, keys):
        self.events.append(("hotkey", list(keys)))

    def paste_unicode_text(self, text: str):
        self.events.append(("paste", text))

    def type_unicode_direct(self, text: str):
        self.events.append(("type", text))

    def inject_click(self, lx: float, ly: float, button: str = "left", click_count: int = 1):
        self.events.append(("click", lx, ly))


class TestV260AtomicAndPipeline(unittest.TestCase):
    def test_standalone_paste_under_atomic_restore_leases_and_restores_focus(self) -> None:
        drv = _AtomicMockMacDriver(frontmost_ok=True)
        runner = ChunkRunner(driver=drv, target_app="WeChat", qa_mode=False, enable_jev_gate=False)
        step = ActionStep(step_id="S-PASTE", action="paste_text", text="小明", expected_change="macro", settle_ms=10)
        res = runner.execute_steps([step])
        self.assertEqual(res["executed_step_count"], 1)
        self.assertTrue(drv.background_mode)
        self.assertEqual(drv.events[0], "snapshot")
        self.assertIn(("focus", "WeChat"), drv.events)
        self.assertIn(("verify_frontmost", "WeChat"), drv.events)
        self.assertIn(("paste", "小明"), drv.events)
        self.assertEqual(drv.events[-1], ("restore", 999))

    def test_frontmost_mismatch_hard_blocks_cross_window_keystroke_leak(self) -> None:
        drv = _AtomicMockMacDriver(frontmost_ok=False)
        runner = ChunkRunner(driver=drv, target_app="WeChat", qa_mode=False, enable_jev_gate=False)
        step = ActionStep(step_id="S-LEAK", action="paste_text", text="机密内容", expected_change="macro", settle_ms=10)
        res = runner.execute_steps([step])
        self.assertEqual(res["executed_step_count"], 0)
        self.assertTrue(any("ERR_BG_FOCUS_NOT_ACQUIRED" in e for e in res["circuit_breaker_events"]))
        # Must NEVER inject paste/hotkey into wrong window, and MUST still restore user desktop
        self.assertFalse(any(isinstance(ev, tuple) and ev[0] in ("paste", "type", "hotkey") for ev in drv.events))
        self.assertEqual(drv.events[-1], ("restore", 999))
        self.assertTrue(drv.background_mode)

    def test_closed_to_tray_qt_app_reopens_via_atomic_restore_when_bg_reopen_fails(self) -> None:
        drv = _AtomicMockMacDriver(frontmost_ok=True)
        with mock.patch("omni_daemon._ensure_macos_app_window_visible", side_effect=[False, True]) as reopen:
            eff_app, eff_bg, snap = od.prepare_macos_target_session(drv, "打开微信", "WeChat", True, "office")
        self.assertEqual(eff_app, "WeChat")
        self.assertTrue(eff_bg)
        self.assertIsNone(snap)
        self.assertFalse(drv.strict_background)
        self.assertEqual(reopen.call_count, 2)
        self.assertEqual(reopen.call_args_list[0].kwargs, {"allow_foreground": False})
        self.assertEqual(reopen.call_args_list[1].kwargs, {"allow_foreground": True})
        self.assertEqual(drv.events[0], "snapshot")
        self.assertEqual(drv.events[-1], ("restore", 999))

    def test_prefetched_frame_and_ui_nodes_avoid_redundant_capture_and_dump(self) -> None:
        drv = _AtomicMockMacDriver(frontmost_ok=True)
        drv.background_mode = False
        drv.atomic_restore_fallback = False
        runner = ChunkRunner(driver=drv, target_app="WeChat", qa_mode=False, enable_jev_gate=False)
        pre_frame = _make_stub_frame((10, 20, 30))
        pre_nodes = [UINode("b1", "button", "搜索", (100.0, 50.0, 40.0, 20.0), True, False, "AXButton")]
        step = ActionStep(step_id="S-PRE", action="click", selector={"role": "button", "name": "搜索"}, expected_change="none", settle_ms=10)
        res = runner.execute_steps([step], prefetched_frame=pre_frame, prefetched_ui_nodes=pre_nodes)
        self.assertEqual(res["executed_step_count"], 1)
        # 0 initial capture + 0 initial dump; only 1 post-step capture in _settle_and_measure_delta!
        self.assertEqual(drv.dump_calls, 0)
        self.assertEqual(drv.capture_calls, 1)
        self.assertIsNotNone(runner.last_observed_frame)

    def test_qt_atomic_allows_cmd_f_plus_search_paste_combo_in_single_lease(self) -> None:
        drv = _AtomicMockMacDriver(frontmost_ok=True)
        runner = ChunkRunner(driver=drv, target_app="WeChat", qa_mode=False, enable_jev_gate=False)
        self.assertTrue(runner.single_step_replan)
        items = [
            {"thought": "搜索联系人"},
            {"action": "hotkey", "keys": ["command", "f"], "expected_change": "none", "settle_ms": 10},
            {"action": "paste_text", "text": "小明", "expected_change": "none", "settle_ms": 10},
            {"action": "click", "selector": {"norm_1000": [120, 200]}, "expected_change": "none", "settle_ms": 10},
        ]
        with mock.patch.object(sc, "resolve_messaging_dropdown_contact_point", return_value=None):
            out = sc.dispatch_ndjson_token_stream(
                runner, [json.dumps(x) + "\n" for x in items], 1, goal="打开微信给小明发送你好", initial_frame=_make_stub_frame()
            )
        # Executed Command+F + paste_text inside ONE single continuous atomic lease (never drops focus between Cmd+F and paste!)
        self.assertEqual(out["executed_step_count"], 2)
        self.assertEqual(drv.events.count("snapshot"), 1)
        self.assertEqual(sum(1 for e in drv.events if isinstance(e, tuple) and e[0] == "focus"), 1)
        self.assertEqual(sum(1 for e in drv.events if isinstance(e, tuple) and e[0] == "restore"), 1)
        self.assertTrue(drv.background_mode)
        self.assertTrue(any("SEARCH_QUERY_PASTED" in n for n in out["round_notes"]))

    def test_qt_atomic_search_resolves_and_clicks_dropdown_contact_before_releasing_focus(self) -> None:
        drv = _AtomicMockMacDriver(frontmost_ok=True)
        runner = ChunkRunner(driver=drv, target_app="WeChat", qa_mode=False, enable_jev_gate=False)
        items = [
            {"thought": "搜索联系人"},
            {"action": "hotkey", "keys": ["command", "f"], "expected_change": "none", "settle_ms": 10},
            {"action": "paste_text", "text": "小明", "expected_change": "none", "settle_ms": 10},
        ]
        with mock.patch.object(sc, "resolve_messaging_dropdown_contact_point", return_value=(120.0, 210.0)):
            out = sc.dispatch_ndjson_token_stream(
                runner, [json.dumps(x) + "\n" for x in items], 1, goal="打开微信给小明发送你好", initial_frame=_make_stub_frame()
            )
        # ONE continuous lease: snapshot -> focus -> Cmd+F -> paste("小明") -> click(120,210) -> restore!
        self.assertEqual(out["executed_step_count"], 3)
        self.assertEqual(drv.events.count("snapshot"), 1)
        self.assertEqual(sum(1 for e in drv.events if isinstance(e, tuple) and e[0] == "restore"), 1)
        self.assertIn(("click", 120.0, 210.0), drv.events)
        self.assertEqual(drv.events[-1], ("restore", 999))
        self.assertTrue(drv.background_mode)
        self.assertTrue(any("CONTACT_CLICKED" in n for n in out["round_notes"]))

    def test_compact_pipe_tree_format_and_modular_deterministic_exports(self) -> None:
        self.assertIs(sc._finder_goal_spec, dh._finder_goal_spec)
        self.assertIs(sc._calculator_plan, dh._calculator_plan)
        drv = _AtomicMockMacDriver(frontmost_ok=True)
        drv.background_mode = False
        drv.atomic_restore_fallback = False
        runner = ChunkRunner(driver=drv, target_app="Notes", qa_mode=False, enable_jev_gate=False)
        captured = []
        sse = b'data: {"choices":[{"delta":{"content":"{\\"done\\":true,\\"reason\\":\\"ok\\"}\\n"}}]}\n\ndata: [DONE]\n\n'

        def _fake_open(req, timeout=60):
            captured.append(json.loads(req.data.decode("utf-8")))
            return io.BytesIO(sse)

        with mock.patch.object(urllib.request, "urlopen", side_effect=_fake_open):
            sc.stream_ndjson_steps_openai_compat(
                runner=runner,
                endpoint="http://127.0.0.1:9999/v1/chat/completions",
                api_key="EMPTY",
                model="deepseek-v4.1-flash-1017",
                goal="测试紧凑树",
                frame=_make_stub_frame(),
                compact_tree=[{"role": "button", "name": "保存", "bounds": [100, 50, 60, 20], "focused": True}],
                round_idx=1,
            )
        user_txt = captured[0]["messages"][1]["content"][0]["text"]
        self.assertIn("button|保存@", user_txt)
        self.assertNotIn('"norm_1000":', user_txt)

    def test_general_ax_only_done_requires_verified_mutation_and_live_state_change(self) -> None:
        drv = _AtomicMockMacDriver(frontmost_ok=True)
        drv.strict_background = True
        drv.atomic_restore_fallback = False
        drv.background_target_app = "OmniPilot"
        state = {"switched": False}

        def _tree(app_name=None, max_nodes=60):
            return [
                UINode("t1", "button", "控制台", (10, 10, 60, 24), True, not state["switched"], "AXButton"),
                UINode("t2", "button", "环境体检", (80, 10, 60, 24), True, state["switched"], "AXButton"),
            ]

        drv.dump_ui_tree = _tree
        runner = ChunkRunner(driver=drv, target_app="OmniPilot", qa_mode=False, enable_jev_gate=False)
        self.assertTrue(runner.ax_only)
        init_sig = tuple((n.role, n.name, n.focused) for n in _tree())
        # 1) Model claiming done=true with 0 verified mutations MUST STILL be refused!
        out_unverified = sc.dispatch_ndjson_token_stream(
            runner,
            ['{"done": true, "reason": "hallucinated"}\n'],
            1,
            goal="切换到环境体检",
            session_state={"ax_initial_tree_sig": init_sig, "ax_initial_dhash": 0},
        )
        self.assertFalse(out_unverified["done"])
        self.assertTrue(any("ERR_BG_FOCUS_NOT_ACQUIRED" in e for e in out_unverified["circuit_breaker_events"]))

        # 2) After a real AX mutation changes live UI tree state, general-app done=true passes!
        state["switched"] = True
        out_verified = sc.dispatch_ndjson_token_stream(
            runner,
            ['{"done": true, "reason": "已切换到环境体检"}\n'],
            2,
            goal="切换到环境体检",
            session_state={"ax_initial_tree_sig": init_sig, "ax_initial_dhash": 0, "ax_verified_mutations": 1},
        )
        self.assertTrue(out_verified["done"])
        self.assertEqual(out_verified["circuit_breaker_events"], [])

    def test_clickable_sibling_role_fallback_resolves_unique_tab_button(self) -> None:
        from chunk_runner import match_ui_node

        nodes = [
            UINode("t1", "button", "控制台", (10, 10, 60, 24), True, False, "AXButton"),
            UINode("t2", "button", "环境体检", (80, 10, 60, 24), True, False, "AXButton"),
        ]
        hit = match_ui_node(nodes, {"role": "tab", "name": "环境体检"}, action="click")
        self.assertIsNotNone(hit)
        self.assertEqual(hit.node_id, "t2")
        # Duplicate clickable names must NOT guess
        dup_nodes = nodes + [UINode("t3", "link", "环境体检", (160, 10, 60, 24), True, False, "AXLink")]
        self.assertIsNone(match_ui_node(dup_nodes, {"role": "tab", "name": "环境体检"}, action="click"))

    def test_restore_user_desktop_state_falls_back_to_open_bundle_id_without_automation_tcc(self) -> None:
        from drivers import macos_driver as md

        drv = object.__new__(md.MacOSDriver)
        drv.strict_background = False
        drv.background_mode = True
        drv.last_synthetic_cursor = None
        drv._last_synthetic_cursor_ts = 0.0
        front_seq = iter([(424, "WeChat")] * 6 + [(43018, "Antigravity")] * 4)
        drv._realtime_frontmost_pid_and_name = lambda: next(front_seq, (43018, "Antigravity"))
        fake_ns_app = mock.Mock()
        fake_ns_app.bundleIdentifier.return_value = "com.example.userapp"
        fake_appkit = mock.Mock()
        fake_appkit.NSApplicationActivateIgnoringOtherApps = 2
        fake_appkit.NSRunningApplication.runningApplicationWithProcessIdentifier_.return_value = fake_ns_app
        with (
            mock.patch.object(md, "HAS_NATIVE_AX", True),
            mock.patch.object(md, "HAS_QUARTZ", False),
            mock.patch.object(md, "AX", None),
            mock.patch.object(md, "AppKit", fake_appkit),
            mock.patch.object(md.time, "sleep"),
            mock.patch.object(md.subprocess, "run") as run_mock,
        ):
            drv.restore_user_desktop_state({"cursor": None, "front_pid": 43018, "front_name": "Antigravity"})
        run_mock.assert_called_once()
        self.assertEqual(run_mock.call_args.args[0], ["open", "-b", "com.example.userapp"])

    def test_silky_messaging_fast_path_drafts_cleanly_in_one_lease_and_pauses_before_send(self) -> None:
        drv = _AtomicMockMacDriver(frontmost_ok=True)
        runner = ChunkRunner(driver=drv, target_app="WeChat", qa_mode=False, enable_jev_gate=False)
        hdr_seq = iter([(False, "某群聊(6)"), (True, "小明")])
        with (
            mock.patch.object(sc, "verify_messaging_recipient_header", side_effect=lambda *a, **k: next(hdr_seq)),
            mock.patch.object(sc, "resolve_messaging_dropdown_contact_point", return_value=(110.0, 180.0)),
            mock.patch.object(sc, "stream_ndjson_steps_openai_compat", side_effect=AssertionError("VLM must not be called")),
        ):
            res = sc.run_copilot_loop(
                runner=runner,
                goal="打开微信给小明发送 omni真好用！",
                endpoint="https://example.invalid",
                stream_lines=True,
                max_rounds=5,
            )
        self.assertEqual(res["status"], "REVIEW")
        self.assertIn("[safety_gate_paused]", res["reason"])
        self.assertIn("小明", res["reason"])
        # ONE continuous atomic lease (1 snapshot, 1 focus, 1 restore), 0 VLM calls, Enter NOT pressed!
        self.assertEqual(drv.events.count("snapshot"), 1)
        self.assertEqual(sum(1 for e in drv.events if isinstance(e, tuple) and e[0] == "restore"), 1)
        self.assertIn(("hotkey", ["cmd", "a"]), drv.events)
        self.assertIn(("hotkey", ["backspace"]), drv.events)
        self.assertIn(("paste", "omni真好用！"), drv.events)
        self.assertNotIn(("hotkey", ["enter"]), drv.events)
        self.assertTrue(drv.background_mode)

    def test_silky_messaging_fast_path_sends_and_verifies_when_human_authorized(self) -> None:
        drv = _AtomicMockMacDriver(frontmost_ok=True)
        runner = ChunkRunner(
            driver=drv, target_app="WeChat", qa_mode=False, enable_jev_gate=False,
            human_authorized_actions=["send"],
        )
        with (
            mock.patch.object(sc, "verify_messaging_recipient_header", return_value=(True, "小明")),
            mock.patch.object(sc, "_is_expected_message_visible_in_chat", return_value=True),
            mock.patch.object(sc, "stream_ndjson_steps_openai_compat", side_effect=AssertionError("VLM must not be called")),
        ):
            res = sc.run_copilot_loop(
                runner=runner,
                goal="打开微信给小明发送 omni真好用！",
                endpoint="https://example.invalid",
                stream_lines=True,
                max_rounds=5,
            )
        self.assertEqual(res["status"], "PASS")
        self.assertIn(("hotkey", ["cmd", "a"]), drv.events)
        self.assertIn(("paste", "omni真好用！"), drv.events)
        self.assertIn(("hotkey", ["enter"]), drv.events)
        self.assertEqual(drv.events.count("snapshot"), 1)
        self.assertEqual(sum(1 for e in drv.events if isinstance(e, tuple) and e[0] == "restore"), 1)

    def test_silky_messaging_fast_path_skips_generative_joke_requests(self) -> None:
        drv = _AtomicMockMacDriver(frontmost_ok=True)
        runner = ChunkRunner(driver=drv, target_app="WeChat", qa_mode=False, enable_jev_gate=False)
        out = sc._try_silky_messaging_fast_path(
            runner=runner,
            goal="打开微信给小明发送 介绍一下技能+一个笑话",
            frame=_make_stub_frame(),
            hud_path=None,
            scene_mode="office",
            session_state={},
        )
        self.assertIsNone(out)


if __name__ == "__main__":
    unittest.main()
