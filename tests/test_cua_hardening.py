#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Comprehensive tests for the 6 CUA Hardening mechanisms (`cua_hardening.py` + wiring)."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

SCRIPT_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from chunk_runner import ChunkRunner
from cua_hardening import (
    AXTreeDiffTracker,
    AppConsentStore,
    HeldInputsTracker,
    InputGapSpec,
    WindowActivityWatch,
    WindowGeometryGuard,
    compute_utf16_selection_range,
    should_restore_clipboard,
    wait_for_split_input_gap,
)
from protocol import ActionStep, FramePacket, PointerAndWindowState, UINode, WindowMeta, compute_dhash64_from_pil, now_ms


def _make_frame(w: int = 800, h: int = 600, color=(240, 244, 248)) -> FramePacket:
    im = Image.new("RGB", (w, h), color=color)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return FramePacket(
        image_bytes=buf.getvalue(),
        mime_type="image/png",
        frame_w=w,
        frame_h=h,
        logical_origin_x=0.0,
        logical_origin_y=0.0,
        logical_w=float(w),
        logical_h=float(h),
        scale_factor=1.0,
        dhash64=compute_dhash64_from_pil(im),
        timestamp_ms=now_ms(),
    )


class _HardeningMockDriver:
    platform_name = "macos"
    background_mode = False
    strict_background = False
    atomic_restore_fallback = False

    def __init__(self) -> None:
        self.win_bounds = (100.0, 100.0, 800.0, 600.0)
        self.obscured = False
        self.bundle_id = "com.example.demoapp"
        self.nodes = [
            UINode("mac-0", "textfield", "用户名", (150, 180, 220, 30), enabled=True, focused=True, value_preview="alice", value_writable=True, selection_writable=True),
            UINode("mac-1", "textfield", "邮箱", (150, 230, 220, 30), enabled=True, focused=False, value_preview="", value_writable=True, selection_writable=True),
            UINode("mac-2", "textfield", "只读编号", (150, 280, 220, 30), enabled=True, focused=False, value_preview="RO-001", value_writable=False, selection_writable=False),
            UINode("mac-3", "button", "保存", (150, 340, 90, 32), enabled=True, focused=False),
        ]
        self.node_values = {"mac-0": "alice", "mac-1": "", "mac-2": "RO-001", "mac-3": "保存"}
        self.clicked = []
        self.pasted = []
        self.released = []
        self.drag_raises = False

    def capture_frame(self, app_name=None) -> FramePacket:
        return _make_frame()

    def dump_ui_tree(self, app_name=None):
        return list(self.nodes)

    def read_pointer_and_active_window(self) -> PointerAndWindowState:
        return PointerAndWindowState(200.0, 200.0, 4242, "DemoApp", "Main")

    def check_human_takeover(self):
        return False, ""

    def list_windows(self):
        return [WindowMeta("win-1", 4242, "DemoApp", "Main", self.win_bounds, is_frontmost=True)]

    def get_window_bounds_by_id(self, wid: str):
        return self.win_bounds if wid == "win-1" else None

    def check_point_obscured(self, lx, ly, wid, pid):
        if self.obscured:
            return True, "WINDOW_OBSCURED: covered by Alert"
        return False, ""

    def get_bundle_id_for_pid(self, pid: int) -> str:
        return self.bundle_id

    def inject_click(self, x, y, button="left", click_count=1):
        self.clicked.append((x, y, button, click_count))

    def inject_drag(self, x1, y1, x2, y2, duration_ms=200, closed_loop=False):
        if self.drag_raises:
            raise RuntimeError("drag_interrupted_midway")

    def perform_background_ax_set_value(self, node_id: str, text: str) -> bool:
        self.node_values[node_id] = text
        return True

    def read_node_text(self, node_id: str):
        return self.node_values.get(node_id)

    def select_text_in_node(self, node_id: str, target_text: str, mode="select", before_context="", after_context=""):
        cur = self.node_values.get(node_id, "")
        rng, rsn = compute_utf16_selection_range(cur, target_text, mode=mode, before_context=before_context, after_context=after_context)
        return (rng is not None), rsn

    def paste_unicode_text(self, text: str, **kwargs):
        self.pasted.append(text)

    def type_unicode_direct(self, text: str, **kwargs):
        self.pasted.append(text)

    def send_hotkey(self, keys):
        pass

    def release_held_input(self, rec):
        self.released.append((rec.kind, rec.code))


class TestAXTreeDiffAndWritability(unittest.TestCase):
    def test_baseline_then_incremental_diff_saves_tokens(self) -> None:
        trk = AXTreeDiffTracker()
        base_nodes = [
            {"id": f"mac-{i}", "role": "button", "name": f"操作按钮_{i}", "bounds": [10, i * 30, 120, 26], "enabled": True, "focused": (i == 0)}
            for i in range(25)
        ]
        base_nodes[1]["role"] = "textfield"
        base_nodes[1]["value_writable"] = True
        base_nodes[1]["selection_writable"] = True
        base_nodes[2]["role"] = "textfield"
        base_nodes[2]["value_writable"] = False

        r1 = trk.format_observation(base_nodes, scope_key="macos:Demo:1280x800", show_diff=True)
        self.assertFalse(r1["is_diff"])
        self.assertIn("[w,sel]", r1["text"])
        self.assertIn("[ro]", r1["text"])

        # Round 2: only 1 node changes + 1 new node added + 1 removed -> >75% token reduction!
        round2 = [dict(n) for n in base_nodes if n["id"] != "mac-24"]
        round2[1]["value_preview"] = "hello"
        round2.append({"id": "mac-25", "role": "text", "name": "保存成功", "bounds": [20, 740, 100, 22], "enabled": True, "focused": False})

        r2 = trk.format_observation(round2, scope_key="macos:Demo:1280x800", show_diff=True, has_unreadable_elements=True, truncated=True)
        self.assertTrue(r2["is_diff"])
        self.assertGreater(r2["token_saved_pct"], 70.0)
        self.assertIn("~mac-1:", r2["text"])
        self.assertIn("+mac-25:", r2["text"])
        self.assertIn("-mac-24", r2["text"])
        self.assertIn("has_unreadable_elements=true", r2["text"])
        self.assertIn("truncated=true", r2["text"])


class TestGeometryGuardAndHumanWatch(unittest.TestCase):
    def test_window_move_allowed_but_resize_rejected_fail_closed(self) -> None:
        g = WindowGeometryGuard(size_tolerance_px=4.0)
        g.record("win-1", 100, (50.0, 50.0, 800.0, 600.0))
        # Pure translation (window moved) -> OK!
        ok_move, _ = g.check_unchanged("win-1", (240.0, 120.0, 800.0, 600.0))
        self.assertTrue(ok_move)
        # Resized -> WINDOW_CHANGED!
        ok_resize, msg = g.check_unchanged("win-1", (240.0, 120.0, 1024.0, 768.0))
        self.assertFalse(ok_resize)
        self.assertIn("WINDOW_CHANGED", msg)

    def test_point_obscured_ignores_hud_and_catches_real_occluder(self) -> None:
        wins = [
            {"window_id": "hud-1", "pid": 999, "app_name": "OmniPilot", "alpha": 1.0, "layer": 25, "bounds": [0, 0, 1200, 900]},
            {"window_id": "popup-2", "pid": 777, "app_name": "Finder", "alpha": 1.0, "layer": 0, "bounds": [100, 100, 300, 300]},
            {"window_id": "target-1", "pid": 555, "app_name": "DemoApp", "alpha": 1.0, "layer": 0, "bounds": [50, 50, 800, 600]},
        ]
        obs, msg = WindowGeometryGuard.check_point_obscured(200, 200, "target-1", 555, wins)
        self.assertTrue(obs)
        self.assertIn("WINDOW_OBSCURED", msg)
        self.assertIn("Finder", msg)

        # Outside Finder's bounds -> NOT obscured (OmniPilot HUD ignored)
        obs2, _ = WindowGeometryGuard.check_point_obscured(600, 500, "target-1", 555, wins)
        self.assertFalse(obs2)

    def test_window_activity_watch_dedup_reminder(self) -> None:
        w = WindowActivityWatch(ttl_sec=30.0)
        w.arm("win-9", now_ts=100.0)
        self.assertTrue(w.record_external_activity("win-9", source="human_keyboard", now_ts=110.0))
        # Second call before re-arm returns False (token consumed)
        self.assertFalse(w.record_external_activity("win-9", source="human_keyboard", now_ts=111.0))
        rems = w.drain_reminders()
        self.assertEqual(len(rems), 1)
        self.assertIn("USER_ACTIVITY_REMINDER", rems[0])
        self.assertEqual(w.drain_reminders(), [])


class TestConsentInputGapHeldInputsAndUTF16(unittest.TestCase):
    def test_per_app_bundle_id_consent_persistence_and_priority(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            st = AppConsentStore(store_path=Path(td) / "app_consent.json")
            # Default sensitive app triggers guard in standard mode
            ev_sens = st.evaluate(bundle_id="com.tencent.xinWeChat", app_name="WeChat", permission_mode="standard")
            self.assertTrue(ev_sens["require_confirm"])

            # Persistent always_deny blocks immediately
            st.set_decision(decision="always_deny", bundle_id="com.tencent.xinWeChat", app_name="WeChat")
            ev_deny = st.evaluate(bundle_id="com.tencent.xinWeChat", app_name="WeChat", permission_mode="full")
            self.assertFalse(ev_deny["allowed"])
            self.assertIn("APP_CONSENT_DENIED", ev_deny["reason"])

            # Revoke restores default behavior
            rev = st.revoke(bundle_id="com.tencent.xinWeChat")
            self.assertTrue(rev["removed"])
            ev_after = st.evaluate(bundle_id="com.tencent.xinWeChat", app_name="WeChat", permission_mode="full")
            self.assertTrue(ev_after["allowed"])

    def test_split_input_gap_keyboard_does_not_block_on_mouse_move(self) -> None:
        # User is moving mouse (mouse_move=0.05s) but keyboard is idle (key_down=2.0s)
        hid = {"key_down": 2.0, "key_up": 2.0, "flags_changed": 2.0, "mouse_move": 0.05, "left_click": 5.0, "min_idle_sec": 0.05}
        # `show` checks keyboard-only -> passes immediately!
        ok_show = wait_for_split_input_gap(lambda: hid, action_kind="show", sleep_fn=lambda _: None)
        self.assertTrue(ok_show["ok"])
        self.assertEqual(ok_show["events"], "keyboard")

        # `system_input` checks all HID -> fails cleanly with USER_ACTIVE!
        with self.assertRaises(RuntimeError) as ctx:
            wait_for_split_input_gap(
                lambda: hid,
                action_kind="system_input",
                spec_override=InputGapSpec(quiet_for_sec=0.5, max_wait_sec=0.0, events="all"),
                sleep_fn=lambda _: None,
            )
        self.assertIn("USER_ACTIVE", str(ctx.exception))

    def test_held_inputs_lifo_reverse_release(self) -> None:
        trk = HeldInputsTracker()
        trk.mark_down("key", "cmd")
        trk.mark_down("key", "shift")
        trk.mark_down("mouse", "left")
        order = []
        released, errs = trk.release_all(lambda rec: order.append((rec.kind, rec.code)))
        self.assertEqual(errs, [])
        self.assertEqual(len(released), 3)
        self.assertEqual(order, [("mouse", "left"), ("key", "shift"), ("key", "cmd")])
        self.assertEqual(trk.snapshot(), [])

    def test_utf16_selection_range_emoji_surrogate_and_ambiguity_guard(self) -> None:
        # Emoji 😀 occupies 2 UTF-16 code units!
        txt = "你好😀世界，测试世界"
        # Ambiguous "世界" without context MUST fail closed
        r_amb, msg_amb = compute_utf16_selection_range(txt, "世界")
        self.assertIsNone(r_amb)
        self.assertIn("AMBIGUOUS", msg_amb)

        # With before_context="😀" -> exact UTF-16 offset = len("你好"(2) + "😀"(2)) = 4, len("世界") = 2
        r_ok, _ = compute_utf16_selection_range(txt, "世界", mode="select", before_context="😀")
        self.assertEqual(r_ok, (4, 2))
        r_after, _ = compute_utf16_selection_range(txt, "世界", mode="after", before_context="😀")
        self.assertEqual(r_after, (6, 0))

        # Clipboard restore guard respects concurrent user copy
        self.assertTrue(should_restore_clipboard(10, 10))
        self.assertFalse(should_restore_clipboard(10, 11))


class TestChunkRunnerHardeningIntegration(unittest.TestCase):
    def test_chunk_runner_blocks_window_changed_and_obscured(self) -> None:
        drv = _HardeningMockDriver()
        runner = ChunkRunner(driver=drv, qa_mode=False, enable_jev_gate=False, target_app="DemoApp")
        with tempfile.TemporaryDirectory() as td:
            runner.app_consent_store = AppConsentStore(store_path=Path(td) / "consent.json")
            # Resize window between initial observation and click -> WINDOW_CHANGED!
            orig_list = drv.list_windows

            def _resize_on_check(wid):
                return (100.0, 100.0, 1280.0, 900.0)

            drv.get_window_bounds_by_id = _resize_on_check
            res = runner.execute_steps([ActionStep("S1", "click", selector={"role": "button", "name": "保存"})])
            self.assertNotEqual(res["status"], "PASS")
            self.assertTrue(any("WINDOW_CHANGED" in ev for ev in res["circuit_breaker_events"]))
            self.assertEqual(drv.clicked, [])

            # Restore size, enable occlusion -> WINDOW_OBSCURED!
            drv.get_window_bounds_by_id = lambda wid: drv.win_bounds
            drv.obscured = True
            res2 = runner.execute_steps([ActionStep("S2", "click", selector={"role": "button", "name": "保存"})])
            self.assertNotEqual(res2["status"], "PASS")
            self.assertTrue(any("WINDOW_OBSCURED" in ev for ev in res2["circuit_breaker_events"]))
            self.assertEqual(drv.clicked, [])

    def test_chunk_runner_fill_form_read_text_assert_exists_select_text_and_held_release(self) -> None:
        drv = _HardeningMockDriver()
        runner = ChunkRunner(driver=drv, qa_mode=False, enable_jev_gate=False, target_app="DemoApp")
        with tempfile.TemporaryDirectory() as td:
            runner.app_consent_store = AppConsentStore(store_path=Path(td) / "consent.json")
            steps = [
                ActionStep("S1", "assert_exists", selector={"role": "button", "name": "保存"}),
                ActionStep("S2", "fill_form", selector={
                    "verify_readback": True,
                    "fields": [
                        {"selector": {"role": "textfield", "name": "用户名"}, "text": "demo_qa"},
                        {"selector": {"role": "textfield", "name": "邮箱"}, "text": "qa@example.com"},
                    ],
                }),
                ActionStep("S3", "read_text", selector={"role": "textfield", "name": "用户名"}),
                ActionStep("S4", "select_text", selector={"role": "textfield", "name": "用户名", "target_text": "qa", "replace_with": "pro"}),
            ]
            res = runner.execute_steps(steps)
            self.assertEqual(res["status"], "PASS")
            self.assertEqual(drv.node_values["mac-0"], "demo_qa")
            self.assertEqual(drv.node_values["mac-1"], "qa@example.com")
            self.assertIn("read_text:demo_qa", res["step_trace"][2]["error"])
            self.assertEqual(drv.pasted, ["pro"])

            # Drag failure MUST release held mouse-left button via HeldInputsTracker!
            drv.drag_raises = True
            res_drag = runner.execute_steps([
                ActionStep("S5", "drag", selector={"role": "button", "name": "保存"}, delta_x=50, delta_y=0),
            ])
            self.assertNotEqual(res_drag["status"], "PASS")
            self.assertEqual(drv.released, [("mouse", "left")])

            # Per-app always_deny blocks execution cleanly before any step fires
            runner.app_consent_store.set_decision(decision="always_deny", bundle_id="com.example.demoapp", app_name="DemoApp")
            res_deny = runner.execute_steps([ActionStep("S6", "assert_exists", selector={"role": "button", "name": "保存"})])
            self.assertEqual(res_deny["status"], "REVIEW")
            self.assertIn("APP_CONSENT_DENIED", res_deny["verdict_reason"])


class TestMacOSDriverLiveBugRegressions(unittest.TestCase):
    def test_type_unicode_direct_uses_utf16_unichar_length_for_emoji(self) -> None:
        from types import SimpleNamespace
        from drivers import macos_driver as md

        recorded = []

        class _FakeQuartz:
            kCGEventSourceStatePrivate = 1

            @staticmethod
            def CGEventSourceCreate(state):
                return ("src", state)

            @staticmethod
            def CGEventCreateKeyboardEvent(src, keycode, is_down):
                return {"src": src, "keycode": keycode, "down": is_down}

            @staticmethod
            def CGEventSetFlags(ev, flags):
                ev["flags"] = flags

            @staticmethod
            def CGEventKeyboardSetUnicodeString(ev, u16_len, text):
                recorded.append((bool(ev["down"]), int(u16_len), str(text)))

        drv = md.MacOSDriver(background_mode=False)
        posted = []
        drv._post_cg_event = lambda ev, **kw: posted.append(ev)  # type: ignore[method-assign]
        with patch.object(md, "HAS_QUARTZ", True), patch.object(md, "Quartz", _FakeQuartz):
            drv.type_unicode_direct("天a😀", event_interval_ms=0.0)

        self.assertEqual(
            recorded,
            [
                (True, 1, "天"),
                (False, 1, "天"),
                (True, 1, "a"),
                (False, 1, "a"),
                (True, 2, "😀"),
                (False, 2, "😀"),
            ],
        )
        self.assertEqual(len(posted), 6)

    def test_empty_ax_textarea_retained_in_dump_ui_tree(self) -> None:
        from types import SimpleNamespace
        from drivers import macos_driver as md

        textarea = {
            "AXRole": "AXTextArea",
            "AXTitle": "",
            "AXDescription": "",
            "AXValue": "",
            "AXPosition": ("pt", 120.0, 140.0),
            "AXSize": ("sz", 500.0, 320.0),
            "AXEnabled": True,
            "AXFocused": True,
            "AXChildren": [],
        }
        scroll = {
            "AXRole": "AXScrollArea",
            "AXPosition": ("pt", 120.0, 140.0),
            "AXSize": ("sz", 500.0, 320.0),
            "AXChildren": [textarea],
        }
        win = {
            "AXRole": "AXWindow",
            "AXTitle": "untitled.txt",
            "AXPosition": ("pt", 100.0, 100.0),
            "AXSize": ("sz", 600.0, 400.0),
            "AXEnabled": True,
            "AXFocused": True,
            "AXChildren": [scroll],
        }
        app_root = {"AXRole": "AXApplication", "AXFocusedWindow": win, "AXWindows": [win]}

        class _FakeAX:
            kAXValueCGPointType = 1
            kAXValueCGSizeType = 2

            @staticmethod
            def AXUIElementCreateApplication(pid):
                return app_root

            @staticmethod
            def AXUIElementSetAttributeValue(el, attr, val):
                return 0

            @staticmethod
            def AXUIElementCopyAttributeValue(el, attr, _unused):
                if isinstance(el, dict) and attr in el:
                    return 0, el[attr]
                return -25212, None

            @staticmethod
            def AXUIElementIsAttributeSettable(el, attr, _unused):
                return 0, (el is textarea and attr in ("AXValue", "AXSelectedTextRange"))

            @staticmethod
            def AXValueGetValue(val, typ, _unused):
                if typ == 1 and isinstance(val, tuple) and val[0] == "pt":
                    return True, SimpleNamespace(x=val[1], y=val[2])
                if typ == 2 and isinstance(val, tuple) and val[0] == "sz":
                    return True, SimpleNamespace(width=val[1], height=val[2])
                return False, None

        drv = md.MacOSDriver(background_mode=False)
        drv._resolve_target_pid = lambda app_name: 4242  # type: ignore[method-assign]
        with patch.object(md, "HAS_NATIVE_AX", True), patch.object(md, "AX", _FakeAX):
            nodes = drv.dump_ui_tree(app_name="TextEdit")

        ta_nodes = [n for n in nodes if n.raw_role == "AXTextArea"]
        self.assertEqual(len(ta_nodes), 1)
        self.assertTrue(ta_nodes[0].value_writable)
        self.assertTrue(ta_nodes[0].selection_writable)

    def test_select_text_prefers_ax_selected_text_and_verifies_readback(self) -> None:
        drv = _HardeningMockDriver()
        drv.node_values["mac-0"] = "hello😀世界"
        replaced_calls = []

        def _fake_replace(node_id: str, rep: str):
            replaced_calls.append((node_id, rep))
            drv.node_values[node_id] = drv.node_values[node_id].replace("世界", rep, 1)
            return True, "replaced_via_ax_selected_text"

        drv.replace_selected_text_in_node = _fake_replace  # type: ignore[attr-defined]
        runner = ChunkRunner(driver=drv, qa_mode=False, enable_jev_gate=False, target_app="DemoApp")
        with tempfile.TemporaryDirectory() as td:
            runner.app_consent_store = AppConsentStore(store_path=Path(td) / "consent.json")
            res = runner.execute_steps([
                ActionStep(
                    "S1",
                    "select_text",
                    selector={"role": "textfield", "name": "用户名", "target_text": "世界", "before_context": "😀", "replace_with": "TIANSHU"},
                )
            ])
            self.assertEqual(res["status"], "PASS")
            self.assertEqual(replaced_calls, [("mac-0", "TIANSHU")])
            self.assertEqual(drv.pasted, [])  # Never touched clipboard/Cmd+V!
            self.assertEqual(res["step_trace"][0]["locator_strategy"], "bg_ax_select_replace")
            self.assertEqual(drv.node_values["mac-0"], "hello😀TIANSHU")

            # Anti-false-green: if AXSelectedText claims success but readback did NOT change -> FAIL!
            drv.replace_selected_text_in_node = lambda nid, rep: (True, "replaced_via_ax_selected_text")  # type: ignore[attr-defined]
            res_fg = runner.execute_steps([
                ActionStep(
                    "S2",
                    "select_text",
                    selector={"role": "textfield", "name": "用户名", "target_text": "TIANSHU", "replace_with": "NEWVAL"},
                )
            ])
            self.assertNotEqual(res_fg["status"], "PASS")
            self.assertIn("SELECT_TEXT_REPLACE_READBACK_MISMATCH", res_fg["step_trace"][0]["error"])


if __name__ == "__main__":
    unittest.main()
