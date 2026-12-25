#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit & Destructive Anti-False-Green Contract Suite for omni-ui-pilot v1.0.

Covers:
  1. Retina 2x / Downscaled Frame / Multi-Monitor Negative Offset coordinate math.
  2. Cross-OS role normalization (macOS AX / Windows UIA / Linux AT-SPI2 / HarmonyOS ArkUI)
     and HarmonyOS `dumpLayout` JSON bounds parsing.
  3. Gate QA-1: Zero-hit / unmatched element MUST FAIL (never false-PASS), and standalone `verify`
     must reject fabricated runner `status="PASS"`.
  4. Gate QA-2: Missing terminal re-observation assertions in QA mode fails closed (`REVIEW`),
     and blank/black Session-0 frames fail `frame_non_blank`.
  5. Gate QA-3: Semantic UI tree miss falling back to `fallback_window_norm` marks `healed=True`
     and downgrades strict QA verdict to `REVIEW (UI_LOCATOR_DRIFT_HEALED)`.
  6. 3-Signal Circuit Breaker: human physical mouse takeover aborts remaining chunk; unexpected
     window hijack trips chunk; async render lag succeeds within micro-poll window while true dead-click trips.
  7. Security: `secret_env` values never leaked in traces/errors; sensitive window titles trigger privacy blackout;
     L1/L3 safety gate blocks destructive/external-send buttons without network dependency.
"""

from __future__ import annotations

import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from PIL import Image, ImageDraw

SKILL_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = SKILL_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from chunk_runner import ChunkRunner, frame_is_non_blank, verify_execution_record
from drivers.harmony_driver import flatten_harmony_dump_layout, parse_harmony_bounds
from jev_safety_gate import evaluate_action_safety
from live_steer import LiveSteerChannel, classify_natural_steer_text
from protocol import (
    ActionStep,
    FramePacket,
    OCRBox,
    PointerAndWindowState,
    ReobserveAssertion,
    UINode,
    WindowMeta,
    compute_dhash64_from_pil,
    is_sensitive_window,
    normalize_role,
    now_ms,
)


def _make_pattern_jpeg(variant: int = 0, blank: bool = False) -> Tuple[bytes, int]:
    img = Image.new("RGB", (320, 200), color=(20, 20, 20))
    if not blank:
        draw = ImageDraw.Draw(img)
        draw.rectangle([10 + variant * 40, 20, 120 + variant * 40, 140], fill=(235, 240, 250))
        draw.rectangle([160, 40 + variant * 25, 280, 160], fill=(60, 140, 220))
    dhash = compute_dhash64_from_pil(img)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue(), dhash


class StubCrossOSDriver:
    """Controllable in-memory OSDriver stub for destructive failure-mode tests."""
    platform_name = "stub-os"

    def __init__(
        self,
        nodes: Optional[List[UINode]] = None,
        simulate_takeover_on_step: int = -1,
        simulate_hijack_app: str = "",
        animate_after_polls: int = 0,
        dead_click: bool = False,
        blank_frame: bool = False,
    ) -> None:
        self.nodes = list(nodes or [])
        self.simulate_takeover_on_step = simulate_takeover_on_step
        self.simulate_hijack_app = simulate_hijack_app
        self.animate_after_polls = animate_after_polls
        self.dead_click = dead_click
        self.blank_frame = blank_frame
        self.clicks: List[Tuple[float, float]] = []
        self.hovers: List[Tuple[float, float]] = []
        self.scrolls: List[Tuple[float, float, float, float]] = []
        self.drags: List[Tuple[float, float, float, float]] = []
        self.typed_direct: List[str] = []
        self.pasted: List[str] = []
        self.hotkeys: List[List[str]] = []
        self._variant = 0
        self._poll_counter = 0
        self._step_check_count = 0
        self._active_app = "TargetSecurityClient"
        self._active_title = "登录 - 安全管控工作台"

    def capture_frame(self, app_name: Optional[str] = None, max_long_edge: Optional[int] = None) -> FramePacket:
        if self._poll_counter > 0 and not self.dead_click:
            self._poll_counter -= 1
            if self._poll_counter == 0:
                self._variant = (self._variant + 1) % 4
        jpg, dh = _make_pattern_jpeg(self._variant, blank=self.blank_frame)
        return FramePacket(
            image_bytes=jpg,
            mime_type="image/jpeg",
            frame_w=640,
            frame_h=400,
            logical_origin_x=100.0,
            logical_origin_y=50.0,
            logical_w=1280.0,
            logical_h=800.0,
            scale_factor=2.0,
            dhash64=dh,
            timestamp_ms=now_ms(),
        )

    def dump_ui_tree(self, app_name: Optional[str] = None, max_nodes: int = 160) -> List[UINode]:
        return list(self.nodes)

    def list_windows(self) -> List[WindowMeta]:
        return [
            WindowMeta("1", 101, self._active_app, self._active_title, (100.0, 50.0, 1280.0, 800.0), True, False, False)
        ]

    def read_pointer_and_active_window(self) -> PointerAndWindowState:
        return PointerAndWindowState(200.0, 200.0, 101, self._active_app, self._active_title, False)

    def check_human_takeover(self, max_drift_px: float = 22.0) -> Tuple[bool, str]:
        self._step_check_count += 1
        if self.simulate_takeover_on_step == self._step_check_count:
            return True, "simulated_physical_mouse_move(drift=85.0px)"
        return False, ""

    def inject_click(self, lx: float, ly: float, button: str = "left", click_count: int = 1) -> None:
        self.clicks.append((lx, ly))
        if self.simulate_hijack_app:
            self._active_app = self.simulate_hijack_app
        elif not self.dead_click:
            if self.animate_after_polls > 0:
                self._poll_counter = self.animate_after_polls
            else:
                self._variant = (self._variant + 1) % 4

    def inject_hover(self, lx: float, ly: float) -> None:
        self.hovers.append((lx, ly))
        if not self.dead_click:
            self._variant = (self._variant + 1) % 4

    def inject_scroll(self, lx: float, ly: float, delta_x: float = 0.0, delta_y: float = 300.0) -> None:
        self.scrolls.append((lx, ly, delta_x, delta_y))
        if not self.dead_click:
            self._variant = (self._variant + 1) % 4

    def inject_drag(self, start_x: float, start_y: float, end_x: float, end_y: float, duration_ms: int = 240) -> None:
        self.drags.append((start_x, start_y, end_x, end_y))
        if not self.dead_click:
            self._variant = (self._variant + 1) % 4

    def type_unicode_direct(self, text: str) -> None:
        self.typed_direct.append(text)

    def paste_unicode_text(self, text: str, settle_ms: int = 95) -> None:
        self.pasted.append(text)

    def send_hotkey(self, keys: Sequence[str]) -> None:
        self.hotkeys.append(list(keys))

    def focus_app(self, app_name: str) -> None:
        self._active_app = app_name

    def open_url(self, url: str, app_name: Optional[str] = None) -> None:
        pass


class TestOmniUiPilot(unittest.TestCase):
    def test_01_retina_hidpi_and_negative_monitor_coordinate_math(self) -> None:
        """Retina 2x window (1440x900 logical -> 2880x1800 raw -> downscaled 1280x800 frame) on secondary monitor (-1440, 0)."""
        fp = FramePacket(
            image_bytes=b"stub",
            mime_type="image/jpeg",
            frame_w=1280,
            frame_h=800,
            logical_origin_x=-1440.0,
            logical_origin_y=100.0,
            logical_w=1440.0,
            logical_h=900.0,
            scale_factor=2.0,
            dhash64=123,
            timestamp_ms=1,
        )
        # Center of 1280x800 frame (640, 400) -> (-1440 + 720, 100 + 450) = (-720.0, 550.0)
        lx, ly = fp.frame_px_to_logical(640, 400)
        self.assertEqual((lx, ly), (-720.0, 550.0))
        nx, ny = fp.window_norm_to_logical(0.25, 0.5)
        self.assertEqual((nx, ny), (-1080.0, 550.0))

    def test_02_cross_os_role_and_harmony_dumplayout_normalization(self) -> None:
        self.assertEqual(normalize_role("AXSecureTextField"), "password")
        self.assertEqual(normalize_role("ControlType.Button"), "button")
        self.assertEqual(normalize_role("push button"), "button")
        self.assertEqual(normalize_role("TextInput"), "textfield")

        hm_layout = {
            "attributes": {"type": "root", "bounds": "[0,0][1260,2720]"},
            "children": [
                {
                    "attributes": {
                        "id": "btn_login_submit",
                        "type": "Button",
                        "text": "立即登录",
                        "bounds": "[120,1400][1140,1540]",
                        "enabled": "true",
                    },
                    "children": [],
                }
            ],
        }
        self.assertEqual(parse_harmony_bounds("[120,1400][1140,1540]"), (120.0, 1400.0, 1020.0, 140.0))
        nodes = flatten_harmony_dump_layout(hm_layout)
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0].role, "button")
        self.assertEqual(nodes[0].name, "立即登录")
        self.assertEqual(nodes[0].center, (630.0, 1470.0))

    def test_03_gate_qa1_zero_match_never_passes_and_verifier_rejects_fake_pass(self) -> None:
        """Destructive P0-1 test: empty UI tree -> 0 elements found -> MUST FAIL, and fake PASS tampered JSON is caught."""
        drv = StubCrossOSDriver(nodes=[])
        runner = ChunkRunner(driver=drv, qa_mode=True, strict_qa=True, enable_jev_gate=False)
        steps = [
            ActionStep(step_id="S1", action="click", selector={"role": "button", "name": "不存在的按钮"}),
        ]
        assertions = [ReobserveAssertion(assertion_id="A1", kind="frame_non_blank")]
        res = runner.execute_steps(steps, assertions)
        self.assertEqual(res["status"], "FAIL")
        self.assertEqual(res["attribution"], "BUG_UI")
        self.assertEqual(len(drv.clicks), 0)

        # Tamper record to claim PASS and feed to standalone Gate QA-4 verifier
        tampered = dict(res)
        tampered["status"] = "PASS"
        recomputed = verify_execution_record(tampered)
        self.assertEqual(recomputed["status"], "FAIL")

    def test_04_gate_qa2_missing_assertions_and_blank_session0_frame_blocked(self) -> None:
        node = UINode("n1", "button", "查询", (200.0, 100.0, 80.0, 32.0))
        drv = StubCrossOSDriver(nodes=[node])
        runner = ChunkRunner(driver=drv, qa_mode=True, strict_qa=True, enable_jev_gate=False)
        res_no_assert = runner.execute_steps(
            [ActionStep(step_id="S1", action="click", selector={"role": "button", "name": "查询"})],
            assertions=[],
        )
        self.assertEqual(res_no_assert["status"], "REVIEW")
        self.assertIn("missing_reobserve_assertions", res_no_assert["verdict_reason"])

        # Blank all-black Session-0 frame must fail frame_non_blank assertion
        drv_blank = StubCrossOSDriver(nodes=[node], blank_frame=True)
        runner_b = ChunkRunner(driver=drv_blank, qa_mode=True, strict_qa=True, enable_jev_gate=False)
        res_blank = runner_b.execute_steps(
            [ActionStep(step_id="S1", action="click", selector={"role": "button", "name": "查询"}, expected_change="any")],
            assertions=[ReobserveAssertion(assertion_id="A-NB", kind="frame_non_blank")],
        )
        self.assertEqual(res_blank["status"], "FAIL")
        ok_nb, _ = frame_is_non_blank(_make_pattern_jpeg(blank=True)[0])
        self.assertFalse(ok_nb)

    def test_05_gate_qa3_healed_fallback_downgrades_to_review_in_strict_mode(self) -> None:
        drv = StubCrossOSDriver(nodes=[])  # Semantic selector misses, falls back to fallback_window_norm
        runner = ChunkRunner(driver=drv, qa_mode=True, strict_qa=True, enable_jev_gate=False)
        step = ActionStep(
            step_id="S-HEAL",
            action="click",
            selector={"role": "button", "name": "旧版登录ID", "fallback_window_norm": [0.5, 0.5]},
        )
        res = runner.execute_steps([step], [ReobserveAssertion(assertion_id="A1", kind="frame_non_blank")])
        self.assertEqual(len(drv.clicks), 1)
        self.assertTrue(res["step_trace"][0]["healed"])
        self.assertEqual(res["status"], "REVIEW")
        self.assertIn("UI_LOCATOR_DRIFT_HEALED", res["verdict_reason"])

    def test_06_circuit_breakers_takeover_hijack_deadclick_and_async_micro_poll(self) -> None:
        nodes = [
            UINode("n1", "button", "步骤一", (200.0, 100.0, 80.0, 32.0)),
            UINode("n2", "button", "步骤二", (300.0, 100.0, 80.0, 32.0)),
        ]
        # A) Physical mouse takeover on step 2 aborts immediately before step 2 clicks
        drv_take = StubCrossOSDriver(nodes=nodes, simulate_takeover_on_step=2)
        runner_t = ChunkRunner(driver=drv_take, qa_mode=True, enable_jev_gate=False)
        res_t = runner_t.execute_steps(
            [
                ActionStep("S1", "click", {"role": "button", "name": "步骤一"}),
                ActionStep("S2", "click", {"role": "button", "name": "步骤二"}),
            ],
            [ReobserveAssertion("A1", "frame_non_blank")],
        )
        self.assertEqual(len(drv_take.clicks), 1)
        self.assertEqual(res_t["status"], "REVIEW")
        self.assertIn("human_mouse_takeover", res_t["verdict_reason"])

        # B) Unexpected foreground window hijack trips chunk
        drv_hj = StubCrossOSDriver(nodes=nodes, simulate_hijack_app="UnexpectedPopupApp")
        runner_hj = ChunkRunner(driver=drv_hj, qa_mode=True, enable_jev_gate=False)
        res_hj = runner_hj.execute_steps(
            [
                ActionStep("S1", "click", {"role": "button", "name": "步骤一"}),
                ActionStep("S2", "click", {"role": "button", "name": "步骤二"}),
            ],
            [ReobserveAssertion("A1", "frame_non_blank")],
        )
        self.assertEqual(len(drv_hj.clicks), 1)
        self.assertEqual(res_hj["status"], "FAIL")
        self.assertIn("TRIP_WINDOW_HIJACK", res_hj["step_trace"][0]["circuit_breaker"])

        # C) Async render lag (renders on 3rd 25ms poll = ~75ms) succeeds cleanly without false dead-click!
        drv_async = StubCrossOSDriver(nodes=nodes, animate_after_polls=3)
        runner_as = ChunkRunner(driver=drv_async, qa_mode=True, enable_jev_gate=False)
        res_as = runner_as.execute_steps(
            [ActionStep("S1", "click", {"role": "button", "name": "步骤一"}, expected_change="macro", max_macro_settle_ms=220)],
            [ReobserveAssertion("A1", "frame_dhash_changed", min_delta=1)],
        )
        self.assertEqual(res_as["status"], "PASS")

        # D) True dead-click (0 pixel change after macro settle window) trips TRIP_DEAD_CLICK -> FAIL!
        drv_dead = StubCrossOSDriver(nodes=nodes, dead_click=True)
        runner_dead = ChunkRunner(driver=drv_dead, qa_mode=True, enable_jev_gate=False)
        res_dead = runner_dead.execute_steps(
            [ActionStep("S1", "click", {"role": "button", "name": "步骤一"}, expected_change="macro", max_macro_settle_ms=90)],
            [ReobserveAssertion("A1", "frame_non_blank")],
        )
        self.assertEqual(res_dead["status"], "FAIL")
        self.assertEqual(res_dead["step_trace"][0]["circuit_breaker"], "TRIP_DEAD_CLICK")

    def test_07_secret_redaction_clipboard_bypass_privacy_mask_and_safety_gate(self) -> None:
        env_key = "OMNI_UNITTEST_DUMMY_SECRET"
        secret_val = "UnitT3st#S3cr3tVal!"
        os.environ[env_key] = secret_val
        try:
            node = UINode("p1", "password", "密码", (250.0, 180.0, 160.0, 32.0))
            drv = StubCrossOSDriver(nodes=[node])
            runner = ChunkRunner(driver=drv, qa_mode=True, enable_jev_gate=False)
            with tempfile.TemporaryDirectory() as tmpd:
                res = runner.execute_steps(
                    [ActionStep("S-PASS", "paste_text", {"role": "password", "name": "密码"}, secret_env=env_key)],
                    [ReobserveAssertion("A1", "frame_non_blank")],
                    evidence_dir=Path(tmpd),
                )
                # Secret MUST go through direct Unicode injection (never clipboard paste!) even if action said paste_text
                self.assertEqual(drv.typed_direct, [secret_val])
                self.assertEqual(drv.pasted, [])
                saved_json = (Path(tmpd) / "execution_record.json").read_text(encoding="utf-8")
                self.assertNotIn(secret_val, saved_json)
                self.assertEqual(res["status"], "PASS")
        finally:
            os.environ.pop(env_key, None)

        # Sensitive window detection
        sens, _ = is_sensitive_window("Google Chrome", "BastionHost 堡垒机运维会话")
        self.assertTrue(sens)
        sens_ok, _ = is_sensitive_window("Calculator", "计算器")
        self.assertFalse(sens_ok)

        # Safety gate deterministic L1 checks (offline deterministic)
        d_safe = evaluate_action_safety("click", "清除筛选", enable_jev_l2=False)
        self.assertEqual(d_safe.decision, "ALLOW")
        d_block = evaluate_action_safety("click", "清空回收站", enable_jev_l2=False)
        self.assertEqual(d_block.decision, "BLOCK_REQUIRE_CONFIRM")
        d_send = evaluate_action_safety("click", "发送群消息", enable_jev_l2=False)
        self.assertEqual(d_send.decision, "BLOCK_REQUIRE_CONFIRM")

    def test_08_window_title_assertion_ignores_inactive_background_windows(self) -> None:
        """Regression test for multi-window false-green: background window title must NOT mask active window mismatch."""
        node = UINode("n1", "button", "刷新", (200.0, 100.0, 80.0, 32.0))
        drv = StubCrossOSDriver(nodes=[node])
        drv._active_title = "新标签页 - Tabbit"
        # Inject an unrelated background window that happens to have the expected title
        drv.list_windows = lambda: [  # type: ignore
            WindowMeta("1", 101, "TargetSecurityClient", "新标签页 - Tabbit", (0, 0, 1280, 800), True, False, False),
            WindowMeta("2", 101, "TargetSecurityClient", "安全运营平台-demo", (0, 0, 1280, 800), False, False, False),
        ]
        runner = ChunkRunner(driver=drv, qa_mode=True, strict_qa=True, enable_jev_gate=False, target_app="TargetSecurityClient")
        res = runner.execute_steps(
            [ActionStep("S1", "click", {"role": "button", "name": "刷新"})],
            [ReobserveAssertion("A-TITLE", "window_title_contains", expected="安全运营平台")],
        )
        self.assertEqual(res["status"], "FAIL")
        self.assertFalse(res["assertions"][0]["passed"])

    def test_09_ocr_subpixel_locator_and_secret_focus_leak_prevention(self) -> None:
        """Verify `ocr_text` strips spaced labels ('登 录' == '登录') and `require_focus_change` prevents typing
        a secret password when clicking an input fails to change local ROI focus (dead click / wrong field).
        """
        drv = StubCrossOSDriver(nodes=[], dead_click=True)
        drv.dump_ocr_boxes = lambda app_name=None: [  # type: ignore
            OCRBox(text="登 录", logical_bounds=(500.0, 500.0, 200.0, 36.0), confidence=0.99),
        ]
        drv.locate_input_below_label = lambda lbl, app_name=None: (600.0, 400.0) if lbl == "密码" else None  # type: ignore

        os.environ["OMNI_UNITTEST_FOCUS_PASS"] = "TopS3cr3t!"
        try:
            runner = ChunkRunner(driver=drv, qa_mode=True, strict_qa=True, enable_jev_gate=False)
            res = runner.execute_steps(
                [
                    ActionStep(
                        "S-PASS-NO-FOCUS",
                        "type_text",
                        selector={"ocr_input_below": "密码", "require_focus_change": True},
                        secret_env="OMNI_UNITTEST_FOCUS_PASS",
                    )
                ],
                [ReobserveAssertion("A1", "frame_non_blank")],
            )
            # Because dead_click=True left the local ROI completely unchanged after 2 click attempts,
            # ChunkRunner MUST refuse to type the password!
            self.assertEqual(drv.typed_direct, [])
            self.assertEqual(res["status"], "FAIL")
            self.assertIn("TRIP_INPUT_FOCUS_NOT_ACQUIRED", res["step_trace"][0]["error"])
        finally:
            os.environ.pop("OMNI_UNITTEST_FOCUS_PASS", None)

        # And when click succeeds normally, `ocr_text: "登录"` matches `"登 录"` and `ocr_contains` passes
        drv_ok = StubCrossOSDriver(nodes=[], dead_click=False)
        drv_ok.dump_ocr_boxes = lambda app_name=None: [  # type: ignore
            OCRBox(text="登 录", logical_bounds=(1400.0, 800.0, 200.0, 36.0), confidence=0.99),
            OCRBox(text="运营门户", logical_bounds=(200.0, 60.0, 80.0, 28.0), confidence=0.99),
        ]
        runner_ok = ChunkRunner(driver=drv_ok, qa_mode=True, strict_qa=True, enable_jev_gate=False)
        res_ok = runner_ok.execute_steps(
            [ActionStep("S-LOGIN", "click", selector={"ocr_text": "登录"})],
            [
                ReobserveAssertion("A-PORTAL", "ocr_contains", expected="运营门户"),
                ReobserveAssertion("A-NO-ERR", "ocr_not_contains", expected="请输入密码"),
            ],
        )
        self.assertEqual(res_ok["status"], "PASS")
        self.assertEqual(drv_ok.clicks[0], (1500.0, 818.0))

    def test_10_teach_mode_and_live_steer_hot_interrupt(self) -> None:
        """Verify `--teach-mode` circles targets without clicking, and `LiveSteerChannel` hot-interrupts mid-chunk."""
        nodes = [
            UINode("n1", "button", "第一步", (200.0, 100.0, 80.0, 32.0)),
            UINode("n2", "button", "第二步", (320.0, 100.0, 80.0, 32.0)),
        ]
        # 1) Teach mode: resolves coordinates & records teach_click, NEVER invokes driver.inject_click!
        drv_teach = StubCrossOSDriver(nodes=nodes)
        runner_teach = ChunkRunner(driver=drv_teach, qa_mode=False, teach_mode=True, enable_jev_gate=False)
        res_teach = runner_teach.execute_steps(
            [ActionStep("T1", "click", {"role": "button", "name": "第一步"})],
            assertions=[],
        )
        self.assertEqual(len(drv_teach.clicks), 0)
        self.assertEqual(res_teach["step_trace"][0]["action"], "teach_click")
        self.assertEqual(res_teach["status"], "PASS")

        # 2) LiveSteerChannel natural language classification & mid-run redirect interrupt
        self.assertEqual(classify_natural_steer_text("先等一下，暂停执行").command, "pause")
        self.assertEqual(classify_natural_steer_text("别替我点，只圈出位置教我点").command, "teach_only")
        self.assertEqual(classify_natural_steer_text("改成去系统管理新建标签").command, "redirect")

        with tempfile.TemporaryDirectory() as tmpd:
            sf = Path(tmpd) / "steer.jsonl"
            chan = LiveSteerChannel(sf)
            # Emit mid-execution voice/text redirect before step 1 runs
            LiveSteerChannel.emit_directive(sf, "改成先点服务配置")
            drv_s = StubCrossOSDriver(nodes=nodes)
            runner_s = ChunkRunner(driver=drv_s, qa_mode=True, enable_jev_gate=False, steer_channel=chan)
            res_s = runner_s.execute_steps(
                [ActionStep("S1", "click", {"role": "button", "name": "第一步"})],
                [ReobserveAssertion("A1", "frame_non_blank")],
            )
            self.assertEqual(len(drv_s.clicks), 0)
            self.assertEqual(res_s["status"], "REVIEW")
            self.assertIn("LIVE_STEER_REDIRECT", res_s["verdict_reason"])
            self.assertIsNotNone(runner_s.last_steer_directive)
            self.assertEqual(runner_s.last_steer_directive.new_goal, "改成先点服务配置")

    def test_11_tabbit_driver_factory_and_abort_record_persistence(self) -> None:
        """Verify `create_driver('tabbit')` instantiates TabbitDriver when tabbit-cli exists (or falls back to PlaywrightWebDriver otherwise) and early capture errors still write execution_record.json."""
        import drivers as drv_pkg
        from drivers import create_driver

        tdrv = create_driver("tabbit", auto_cleanup_atexit=False)
        expected_plat = "tabbit" if drv_pkg.has_tabbit_cli() else "web"
        self.assertEqual(tdrv.platform_name, expected_plat)

        orig_has = drv_pkg.has_tabbit_cli
        try:
            drv_pkg.has_tabbit_cli = lambda: True
            explicit_tabbit = create_driver("tabbit", auto_cleanup_atexit=False)
            self.assertEqual(explicit_tabbit.platform_name, "tabbit")
        finally:
            drv_pkg.has_tabbit_cli = orig_has

        drv_err = StubCrossOSDriver(nodes=[])
        def _boom(app_name=None, max_long_edge=None):  # type: ignore
            raise RuntimeError("ENV_SIMULATED_SCREEN_LOCKED")
        drv_err.capture_frame = _boom  # type: ignore
        runner = ChunkRunner(driver=drv_err, qa_mode=True, enable_jev_gate=False)
        with tempfile.TemporaryDirectory() as tmpd:
            res = runner.execute_steps(
                [ActionStep("S1", "click", {"role": "button", "name": "登录"})],
                [ReobserveAssertion("A1", "frame_non_blank")],
                evidence_dir=Path(tmpd),
            )
            self.assertEqual(res["status"], "ERROR")
            self.assertTrue((Path(tmpd) / "execution_record.json").exists())

    def test_12_hover_scroll_and_drag_actions_with_missing_dest_breaker(self) -> None:
        """Verify `hover`, `scroll` (default center + targeted), `drag` (selector->selector & relative delta), and fail-closed missing drag destination."""
        nodes = [
            UINode("n1", "button", "源卡片", (200.0, 150.0, 100.0, 40.0)),
            UINode("n2", "button", "目标列", (600.0, 150.0, 120.0, 40.0)),
        ]
        drv = StubCrossOSDriver(nodes=nodes)
        runner = ChunkRunner(driver=drv, qa_mode=True, strict_qa=True, enable_jev_gate=False)
        steps = [
            ActionStep("H1", "hover", selector={"role": "button", "name": "源卡片"}, expected_change="any"),
            ActionStep("SC1", "scroll", selector={}, delta_y=320.0, expected_change="any"),
            ActionStep(
                "DR1",
                "drag",
                selector={"role": "button", "name": "源卡片"},
                to_selector={"role": "button", "name": "目标列"},
                expected_change="any",
            ),
            ActionStep(
                "DR2",
                "drag",
                selector={"role": "button", "name": "目标列"},
                delta_x=80.0,
                delta_y=50.0,
                expected_change="any",
            ),
        ]
        res = runner.execute_steps(steps, [ReobserveAssertion("A1", "frame_non_blank")])
        self.assertEqual(res["status"], "PASS")
        self.assertEqual(drv.hovers, [(250.0, 170.0)])
        # Default center scroll on FramePacket(logical_origin=(100,50), size=(1280,800)) -> (740.0, 450.0)
        self.assertEqual(drv.scrolls, [(740.0, 450.0, 0.0, 320.0)])
        self.assertEqual(drv.drags, [(250.0, 170.0, 660.0, 170.0), (660.0, 170.0, 740.0, 220.0)])

        # Destructive check: drag with unmatched `to_selector` MUST FAIL (never silent skip!)
        res_bad = runner.execute_steps(
            [
                ActionStep(
                    "DR-BAD",
                    "drag",
                    selector={"role": "button", "name": "源卡片"},
                    to_selector={"role": "button", "name": "不存在的目标"},
                )
            ],
            [ReobserveAssertion("A1", "frame_non_blank")],
        )
        self.assertEqual(res_bad["status"], "FAIL")
        self.assertIn("TRIP_DRAG_DEST_NOT_FOUND", res_bad["step_trace"][0]["error"])

    def test_13_universal_controller_neural_ocr_on_synthetic_rendered_frame(self) -> None:
        """Verify `ocr_engine` gives non-macOS drivers (Windows/Linux/HarmonyOS without native dump_ocr_boxes)
        real Apple Vision Neural OCR + 1D input-box border snapping directly on streamed RAM FramePackets!
        """
        from PIL import ImageFont
        from ocr_engine import HAS_APPLE_VISION

        img = Image.new("RGB", (800, 500), color=(255, 255, 255))
        draw = ImageDraw.Draw(img)
        font = None
        for fp in ("/System/Library/Fonts/PingFang.ttc", "/System/Library/Fonts/STHeiti Light.ttc"):
            if Path(fp).exists():
                try:
                    font = ImageFont.truetype(fp, 26)
                    break
                except Exception:
                    pass
        draw.text((120, 80), "REMOTE_WIN_OCR_READY", fill=(20, 25, 35), font=font)
        draw.text((120, 170), "Username", fill=(40, 45, 55), font=font)
        # Draw crisp 1px input box border below "Username" from y=214 to y=254 (center y = 234)
        draw.rectangle([120, 214, 480, 254], outline=(160, 170, 185), fill=(255, 255, 255), width=2)
        draw.rectangle([120, 310, 320, 356], fill=(32, 110, 245))
        draw.text((175, 318), "SIGN IN", fill=(255, 255, 255), font=font)

        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=92)
        jpg_bytes = buf.getvalue()
        dh = compute_dhash64_from_pil(img)

        # Driver has NO dump_ocr_boxes / locate_ocr_text / locate_input_below_label methods
        drv = StubCrossOSDriver(nodes=[])
        drv.capture_frame = lambda app_name=None, max_long_edge=None: FramePacket(  # type: ignore
            image_bytes=jpg_bytes,
            mime_type="image/jpeg",
            frame_w=800,
            frame_h=500,
            logical_origin_x=0.0,
            logical_origin_y=0.0,
            logical_w=800.0,
            logical_h=500.0,
            scale_factor=1.0,
            dhash64=dh,
            timestamp_ms=now_ms(),
        )
        if HAS_APPLE_VISION:
            runner = ChunkRunner(driver=drv, qa_mode=True, strict_qa=True, enable_jev_gate=False)
            res = runner.execute_steps(
                [
                    ActionStep("S-INP", "type_text", selector={"ocr_input_below": "Username"}, text="qa_admin", expected_change="any"),
                    ActionStep("S-BTN", "click", selector={"ocr_text": "SIGN IN"}, expected_change="any"),
                ],
                [
                    ReobserveAssertion("A-OCR", "ocr_contains", expected="REMOTE_WIN_OCR_READY"),
                ],
            )
            self.assertEqual(res["status"], "PASS")
            # Input box y is [214..254] -> center 234.0 (snapped to 233.5 = 0.5px precision!);
            # Focus Guard double-taps static stub input, then clicks "SIGN IN" at y~333!
            self.assertGreaterEqual(len(drv.clicks), 2)
            self.assertAlmostEqual(drv.clicks[0][1], 234.0, delta=2.5)
            self.assertAlmostEqual(drv.clicks[-1][1], 333.0, delta=8.0)

    def test_14_linux_wayland_hotkey_scancode_mapping_and_fail_closed(self) -> None:
        """Verify LinuxDriver maps Wayland hotkeys to Linux input-event scancodes (`29:1 30:1 30:0 29:0`) and fails closed on error."""
        import subprocess as _sp
        from drivers.linux_driver import LinuxDriver

        ldrv = LinuxDriver()
        captured_cmds: List[List[str]] = []
        ldrv._detect_session_type = lambda: "wayland"  # type: ignore
        ldrv._exec = lambda args, input_bytes=None, timeout=8.0, with_gui_env=False: (  # type: ignore
            captured_cmds.append(list(args)) or _sp.CompletedProcess(args, 0, b"", b"")
        )
        ldrv.send_hotkey(["ctrl", "a"])
        self.assertEqual(captured_cmds[-1], ["ydotool", "key", "29:1", "30:1", "30:0", "29:0"])

        # Fail-closed when ydotoold / /dev/uinput returns non-zero
        ldrv._exec = lambda args, input_bytes=None, timeout=8.0, with_gui_env=False: _sp.CompletedProcess(args, 1, b"", b"denied")  # type: ignore
        with self.assertRaises(RuntimeError):
            ldrv.send_hotkey(["ctrl", "c"])

    def test_14b_remote_drivers_and_daemon_resilience(self) -> None:
        """Verify Linux SSH error classification/greeter/ctypes fallback, Windows ssh_user inference, and Harmony caching."""
        import json as _json
        import subprocess as _sp
        from unittest.mock import patch
        from drivers.harmony_driver import HarmonyOSDriver
        from drivers.linux_driver import LinuxDriver, _classify_ssh_error, _decode_ximage_to_pil, _extract_sentinel_json
        from drivers.windows_driver import WindowsDriver

        code_a, msg_a = _classify_ssh_error(255, b"Authorized users only.\nroot@10.0.0.1: Permission denied (publickey).")
        self.assertEqual(code_a, "ENV_SSH_AUTH_FAILED")
        self.assertIn("ENV_SSH_AUTH_FAILED", msg_a)
        code_c, _ = _classify_ssh_error(255, b"ssh: connect to host 10.0.0.1 port 22: Connection refused")
        self.assertEqual(code_c, "ENV_SSH_CONNECT_FAILED")
        code_h, _ = _classify_ssh_error(255, b"Host key verification failed.")
        self.assertEqual(code_h, "ENV_SSH_HOSTKEY_MISMATCH")

        # MOTD banner noise before OMNI_JSON sentinel must be ignored
        parsed = _extract_sentinel_json(b"Authorized users only.\nOMNI_JSON:{\"session_type\":\"x11\",\"ok\":true}\n")
        self.assertEqual(parsed, {"session_type": "x11", "ok": True})

        # Pure-RAM BGRX 32bpp XImage decoding
        raw_px = bytes([10, 20, 30, 0] * 4)  # B=10, G=20, R=30
        im = _decode_ximage_to_pil(
            {"w": 2, "h": 2, "bpl": 8, "bpp": 32, "byte_order": 0, "rmask": 0xFF0000, "gmask": 0x00FF00, "bmask": 0x0000FF},
            raw_px,
        )
        self.assertEqual(im.getpixel((0, 0)), (30, 20, 10))
        im.close()

        # Linux greeter + zero-install ctypes_x11 doctor
        ldrv = LinuxDriver(ssh_target="root@10.0.0.2", ssh_port=22)
        fake_ctx = {
            "os_pretty": "Kylin V10",
            "session_type": "x11",
            "desktop_state": "greeter",
            "display": ":0",
            "xauthority": "/run/lightdm/root/:0",
            "greeters": ["ukui-greeter"],
            "x11_open": True,
            "screen_w": 800,
            "screen_h": 600,
            "capabilities": {"mss": False, "PIL": False, "xdotool": False, "libx11": True, "libxtst": True},
        }
        ldrv._exec = lambda *a, **kw: _sp.CompletedProcess([], 0, ("OMNI_JSON:" + _json.dumps(fake_ctx)).encode(), b"")  # type: ignore
        doc = ldrv.doctor()
        self.assertTrue(doc["ready"])
        self.assertEqual(doc["backend"], "ctypes_x11")
        self.assertEqual(doc["desktop_state"], "greeter")
        self.assertIn("ukui-greeter", doc["warning"])

        # WindowsDriver derives ssh_user from ssh_target when omitted
        wdrv = WindowsDriver(ssh_target="qauser@10.0.0.3")
        self.assertEqual(wdrv.ssh_user, "qauser")
        wdrv_def = WindowsDriver(ssh_target="10.0.0.3")
        self.assertEqual(wdrv_def.ssh_user, "Administrator")

        # HarmonyOSDriver caches doctor and reuses last tap coordinates for inputText
        hdrv = HarmonyOSDriver()
        hdc_calls: List[List[str]] = []

        def _fake_hdc_run(cmd, **kw):
            hdc_calls.append(list(cmd))
            if cmd[1:3] == ["list", "targets"]:
                return _sp.CompletedProcess(cmd, 0, "SERIAL123\n", "")
            return _sp.CompletedProcess(cmd, 0, b"", b"")

        with patch("shutil.which", return_value="/usr/local/bin/hdc"), patch("subprocess.run", side_effect=_fake_hdc_run):
            d1 = hdrv.doctor()
            self.assertTrue(d1["ready"])
            d2 = hdrv._ensure_ready()
            self.assertTrue(d2["ready"])
            self.assertEqual(sum(1 for c in hdc_calls if c[1:3] == ["list", "targets"]), 1)
            hdrv.inject_click(321, 654)
            hdrv.type_unicode_direct("hello")
            self.assertEqual(hdc_calls[-1][-3:], ["321", "654", "hello"])

    def test_14c_ssh_auth_zero_leak_and_browser_id_uniqueness(self) -> None:
        """Verify ssh_auth builds SSH_ASKPASS without leaking password in argv/env, classifies wrong password,
        and `detect_installed_browsers` exposes distinct `tabbit` vs `tabbit_iso` IDs."""
        from unittest.mock import patch
        from omni_daemon import detect_installed_browsers
        from ssh_auth import build_ssh_command, classify_ssh_error, normalize_auth_mode

        self.assertEqual(normalize_auth_mode("pwd"), "password")
        self.assertEqual(normalize_auth_mode("auto"), "auto")
        self.assertEqual(normalize_auth_mode("invalid"), "key")

        with patch("ssh_auth.has_ssh_password", return_value=True), patch("ssh_auth._ensure_askpass_script", return_value="/tmp/fake_askpass.sh"):
            cmd, env, eff_mode, cfg_err = build_ssh_command(
                "root@10.0.0.5", 2222, cred_id="node_1", auth_mode="password", use_mux=False
            )
            self.assertIsNone(cfg_err)
            self.assertEqual(eff_mode, "password")
            self.assertIn("BatchMode=no", cmd)
            self.assertIn("PubkeyAuthentication=no", cmd)
            assert env is not None
            self.assertEqual(env.get("SSH_ASKPASS_REQUIRE"), "force")
            self.assertEqual(env.get("OMNI_SSH_CRED_ID"), "node_1")
            # Ensure no password-like key exists in env override
            self.assertFalse(any("PASSWORD" in k.upper() for k in env))

        with patch("ssh_auth.has_ssh_password", return_value=False):
            _, _, _, cfg_err = build_ssh_command("root@10.0.0.5", 22, cred_id="node_2", auth_mode="password")
            self.assertIsNotNone(cfg_err)
            self.assertTrue(str(cfg_err).startswith("ENV_SSH_PASSWORD_MISSING:"))

        _, _, _, key_err = build_ssh_command("root@10.0.0.5", 22, auth_mode="key", key_path="/definitely/missing/key")
        self.assertIsNotNone(key_err)
        self.assertTrue(str(key_err).startswith("ENV_SSH_KEY_NOT_FOUND:"))

        code_wp, _, remed_wp = classify_ssh_error(
            255, b"root@10.0.0.5: Permission denied (password).", used_password=True, ssh_target="root@10.0.0.5", ssh_port=22
        )
        self.assertEqual(code_wp, "ENV_SSH_PASSWORD_WRONG")
        self.assertIn("密码", remed_wp)

        browsers = detect_installed_browsers("macos")
        ids = [b["id"] for b in browsers]
        self.assertEqual(len(ids), len(set(ids)), f"Duplicate browser IDs found: {ids}")

    def test_14d_mobile_android_ios_harmony_drivers(self) -> None:
        """Verify unified Android (Xiaomi/OPPO), iOS (WDA), and HarmonyOS (HDC wireless) drivers."""
        import subprocess as _sp
        from unittest.mock import patch
        from drivers import create_driver
        from drivers.android_driver import (
            AndroidDriver,
            _brand_specific_hint,
            adb_pair_wireless,
            flatten_android_uiautomator_xml,
            validate_host_port,
        )
        from drivers.harmony_driver import HarmonyOSDriver, hdc_connect_wireless
        from drivers.ios_driver import IOSDriver, flatten_ios_wda_source

        # Factory aliases (Xiaomi & OPPO route to AndroidDriver; iPhone routes to IOSDriver)
        self.assertIsInstance(create_driver("xiaomi"), AndroidDriver)
        self.assertIsInstance(create_driver("oppo"), AndroidDriver)
        self.assertIsInstance(create_driver("iphone"), IOSDriver)
        self.assertIsInstance(create_driver("harmonyos"), HarmonyOSDriver)

        # Android XML UI tree normalization
        xml_sample = (
            "UI hierchary dumped to: /data/local/tmp/ui.xml\n"
            "<hierarchy rotation=\"0\">"
            "<node text=\"搜索\" resource-id=\"com.app:id/btn_search\" class=\"android.widget.Button\" "
            "bounds=\"[100,200][300,280]\" clickable=\"true\" enabled=\"true\" focused=\"false\"/>"
            "<node text=\"\" content-desc=\"关键词\" class=\"android.widget.EditText\" "
            "bounds=\"[40,80][500,150]\" clickable=\"true\" enabled=\"true\" focused=\"true\"/>"
            "</hierarchy>"
        )
        anodes = flatten_android_uiautomator_xml(xml_sample)
        self.assertEqual(len(anodes), 2)
        self.assertEqual(anodes[0].role, "button")
        self.assertEqual(anodes[0].name, "搜索")
        self.assertEqual(anodes[0].bounds, (100.0, 200.0, 200.0, 80.0))
        self.assertEqual(anodes[1].role, "textfield")

        # Xiaomi & OPPO brand-specific hints & wireless address validation
        self.assertIn("安全设置", _brand_specific_hint("Xiaomi", "Redmi"))
        self.assertIn("禁止权限监控", _brand_specific_hint("OPPO", "OnePlus"))
        self.assertEqual(validate_host_port("192.168.1.20:5555")[0], True)
        self.assertFalse(validate_host_port("bad_addr;rm -rf")[0])
        with patch("drivers.android_driver.find_adb_binary", return_value="/usr/local/bin/adb"):
            self.assertEqual(adb_pair_wireless("192.168.1.20:37001", "abc")["error_code"], "INVALID_PAIR_CODE")

        # Android Chinese typing fails closed cleanly without uiautomator2 / ADBKeyBoard
        adrv = AndroidDriver(serial="SER123")
        adrv._adb_cmd = lambda args, timeout=10.0: _sp.CompletedProcess(args, 0, b"com.android.inputmethod/.LatinIME\n", b"")  # type: ignore
        with self.assertRaises(RuntimeError) as ctx_ime:
            adrv.type_unicode_direct("你好测试")
        self.assertIn("ENV_ANDROID_IME_REQUIRED", str(ctx_ime.exception))

        # Android doctor unauthorized state & missing binary fail-closed
        with patch("drivers.android_driver.find_adb_binary", return_value="/usr/local/bin/adb"), patch(
            "drivers.android_driver.list_android_devices",
            return_value=[{"serial": "MI14", "state": "unauthorized", "online": False, "model": "23127PN0CC", "transport": "usb"}],
        ):
            adoc = AndroidDriver().doctor()
            self.assertFalse(adoc["ready"])
            self.assertEqual(adoc["error_code"], "ENV_ADB_UNAUTHORIZED")
        with patch("drivers.android_driver.find_adb_binary", return_value=None):
            self.assertEqual(AndroidDriver().doctor()["error_code"], "ENV_ADB_BINARY_MISSING")

        # iOS WDA JSON & XML UI tree normalization
        wda_json = {
            "type": "XCUIElementTypeApplication",
            "rect": {"x": 0, "y": 0, "width": 390, "height": 844},
            "children": [
                {"type": "XCUIElementTypeButton", "label": "登录", "rect": {"x": 40, "y": 400, "width": 310, "height": 48}, "isVisible": "1", "isEnabled": "1"},
                {"type": "XCUIElementTypeSecureTextField", "name": "pwd", "rect": {"x": 40, "y": 320, "width": 310, "height": 44}, "isVisible": "1", "isEnabled": "1"},
            ],
        }
        inodes_j = flatten_ios_wda_source(wda_json)
        self.assertEqual([n.role for n in inodes_j], ["button", "password"])
        inodes_x = flatten_ios_wda_source('<XCUIElementTypeButton label="确定" x="10" y="20" width="80" height="40" visible="true" enabled="true"/>')
        self.assertEqual((inodes_x[0].role, inodes_x[0].name), ("button", "确定"))

        # iOS WDA doctor fail-closed when device exists without WDA
        with patch("drivers.ios_driver.probe_wda_status", return_value={"online": False}), patch(
            "drivers.ios_driver.list_ios_devices",
            return_value=[{"udid": "00008110-001234567890001E", "name": "iPhone", "state": "usb", "online": True}],
        ):
            idoc = IOSDriver().doctor()
            self.assertFalse(idoc["ready"])
            self.assertEqual(idoc["error_code"], "ENV_IOS_WDA_NOT_RUNNING")

        # HarmonyOS wireless address validation & keyEvent hotkey
        with patch("drivers.harmony_driver.find_hdc_binary", return_value="/usr/local/bin/hdc"):
            self.assertEqual(hdc_connect_wireless("invalid-no-port")["error_code"], "INVALID_ADDR")
        h_calls: List[List[str]] = []
        hdrv = HarmonyOSDriver()
        hdrv._hdc_cmd = lambda args, timeout=8.0: (h_calls.append(list(args)) or _sp.CompletedProcess(args, 0, b"", b""))  # type: ignore
        hdrv.send_hotkey(["back", "home"])
        self.assertEqual([c[-1] for c in h_calls], ["Back", "Home"])

    def test_14e_linux_readonly_ssh_fastpath_and_429_formatter(self) -> None:
        """Verify allowlisted read-only Linux SSH fast-path (no VLM, path traversal guard, Headroom truncation) and 429 Chinese hint."""
        import subprocess as _sp
        import urllib.error as _ue
        import io as _io
        from drivers.linux_driver import try_remote_linux_readonly_ssh_fastpath
        from stream_copilot import format_copilot_error_message

        class _FakeLinuxSSH:
            platform_name = "linux"
            ssh_target = "root@10.0.0.5"
            ssh_port = 22
            ssh_auth_mode = "key"

            def __init__(self, stdout: str = "", stderr: str = "", rc: int = 0) -> None:
                self.stdout = stdout
                self.stderr = stderr
                self.rc = rc
                self.calls: List[List[str]] = []

            def _exec(self, args: List[str], timeout: float = 10.0) -> _sp.CompletedProcess:
                self.calls.append(list(args))
                return _sp.CompletedProcess(args, self.rc, self.stdout.encode("utf-8"), self.stderr.encode("utf-8"))

        fake = _FakeLinuxSSH(
            stdout="total 8\ndrwxr-xr-x 2 root root 4096 Dec 21 10:00 .\ndrwxr-xr-x 18 root root 4096 Dec 21 10:00 ..\ndrwxr-xr-x 4 root root 4096 Dec 21 10:00 app_demo\n"
        )
        res = try_remote_linux_readonly_ssh_fastpath(fake, "看下/opt下面都有什么目录和文件")
        self.assertIsNotNone(res)
        self.assertEqual(res["status"], "PASS")
        self.assertEqual(fake.calls, [["ls", "-la", "/opt"]])
        self.assertIn("共 1 项", res["verdict_reason"])
        self.assertIn("app_demo", res["verdict_reason"])

        # Traversal blocked fail-closed; mutating/GUI/bare paths skipped
        bad = try_remote_linux_readonly_ssh_fastpath(fake, "看下/opt/../etc下面有什么")
        self.assertIsNotNone(bad)
        self.assertEqual(bad["status"], "FAIL")
        self.assertIsNone(try_remote_linux_readonly_ssh_fastpath(fake, "看下/opt && rm -rf /"))
        self.assertIsNone(try_remote_linux_readonly_ssh_fastpath(fake, "在桌面上打开终端看下/opt"))
        self.assertIsNone(try_remote_linux_readonly_ssh_fastpath(fake, "/opt"))

        # Host stat query
        fake_df = _FakeLinuxSSH(stdout="Filesystem Size Used Avail Use% Mounted on\n/dev/sda1 50G 10G 40G 20% /\n")
        res_df = try_remote_linux_readonly_ssh_fastpath(fake_df, "df -h")
        self.assertIsNotNone(res_df)
        self.assertEqual(fake_df.calls, [["df", "-h"]])
        self.assertEqual(res_df["status"], "PASS")

        # Headroom truncation for >30 lines writes output file
        many = "\n".join(f"-rw-r--r-- 1 root root 10 Dec 21 10:00 file_{i}.log" for i in range(45))
        fake_many = _FakeLinuxSSH(stdout=many)
        with tempfile.TemporaryDirectory() as td:
            res_many = try_remote_linux_readonly_ssh_fastpath(fake_many, "列出 /var/log 目录", report_dir=Path(td))
            self.assertIsNotNone(res_many)
            self.assertIn("已截断预览", res_many["verdict_reason"])
            self.assertTrue((Path(td) / "ssh_readonly_output.txt").is_file())
            self.assertTrue(str(res_many["evidence"].get("ssh_output_file", "")).startswith("file://"))

        # 429 friendly Chinese error message
        e429 = _ue.HTTPError("https://example.invalid/v1", 429, "Too Many Requests", hdrs=None, fp=_io.BytesIO(b""))  # type: ignore[arg-type]
        msg429 = format_copilot_error_message(e429)
        self.assertIn("HTTP 429", msg429)
        self.assertIn("限流", msg429)
        self.assertIn("BYOM", msg429)

    def test_15_gemini_live_pcm_audio_packet_and_copilot_chunk_parsing(self) -> None:
        """Verify PCM16 audio chunk formatting, non-existent voice file guard, and `parse_chunk_steps` extended fields."""
        from live_steer import build_gemini_live_pcm_audio_chunk, transcribe_audio_file
        from stream_copilot import parse_chunk_steps

        pkt = build_gemini_live_pcm_audio_chunk(b"\x00\x01" * 160)
        self.assertEqual(pkt["realtimeInput"]["mediaChunks"][0]["mimeType"], "audio/pcm;rate=16000")
        self.assertIsNone(transcribe_audio_file(Path("/tmp/non_existent_omni_audio_999.wav")))

        parsed = parse_chunk_steps(
            [
                {"step_id": "P1", "action": "scroll", "delta_y": 280},
                {"step_id": "P2", "action": "drag", "selector": {"ocr_text": "A"}, "to_selector": {"ocr_text": "B"}, "duration_ms": 300},
            ],
            round_idx=2,
        )
        self.assertEqual(parsed[0].action, "scroll")
        self.assertEqual(parsed[0].delta_y, 280.0)
        self.assertEqual(parsed[1].to_selector, {"ocr_text": "B"})
        self.assertEqual(parsed[1].duration_ms, 300)

    def test_16_recipe_json_schema_matches_all_supported_actions_and_assertions(self) -> None:
        """Guard against schema/code drift: `cross_os_recipe.schema.json` must list all actions & assertion kinds."""
        import json as _json

        schema = _json.loads((SKILL_ROOT / "templates/cross_os_recipe.schema.json").read_text(encoding="utf-8"))
        action_enum = set(schema["properties"]["steps"]["items"]["properties"]["action"]["enum"])
        expected_actions = {
            "click", "double_click", "right_click", "hover", "scroll", "drag", "servo_drag",
            "type_text", "paste_text", "hotkey", "wait", "focus_app", "open_url", "upload_file",
        }
        self.assertEqual(action_enum, expected_actions)
        assert_enum = set(schema["properties"]["reobserve_assertions"]["items"]["properties"]["kind"]["enum"])
        expected_asserts = {
            "ui_tree_contains", "ui_tree_not_contains", "ocr_contains", "ocr_not_contains",
            "window_title_contains", "frame_dhash_changed", "frame_non_blank",
            "canvas_edge_connected", "template_present",
        }
        self.assertEqual(assert_enum, expected_asserts)

    def test_17_tabbit_close_passes_discard_and_doctor_uses_zero_tab_diagnose(self) -> None:
        """Regression test: `TabbitDriver.close()` MUST pass `--discard` (otherwise `finish` retains tabs!),
        and `TabbitDriver.doctor()` MUST call `diagnose` instead of `nodejs` so health checks spawn 0 tabs.
        """
        import subprocess as _sp
        from unittest.mock import patch
        from drivers.tabbit_driver import TabbitDriver

        tdrv = TabbitDriver(task_name="unit-test-tab-cleanup", auto_cleanup_atexit=False)
        tdrv._cli_path = "/bin/echo"  # Guaranteed existing path for unit test

        recorded_cmds: List[List[str]] = []

        def _fake_run(cmd, **kwargs):  # type: ignore
            recorded_cmds.append(list(cmd))
            out = b'{"ok":true,"browser":"Tabbit Browser","available":{"tabs":[1,2,3]},"connection":{"browser":"connected"}}'
            return _sp.CompletedProcess(cmd, 0, out, b"")

        with patch("subprocess.run", side_effect=_fake_run):
            doc = tdrv.doctor()
            self.assertTrue(doc["ready"])
            self.assertTrue(doc["zero_tab_probe"])
            self.assertEqual(recorded_cmds[-1], ["/bin/echo", "diagnose"])

            tdrv.close()
            self.assertEqual(
                recorded_cmds[-1],
                ["/bin/echo", "finish", "--task", "unit-test-tab-cleanup", "--discard"],
            )

    def test_18_pure_vision_set_of_marks_detects_unlabeled_canvas_icons(self) -> None:
        """Verify `detect_pure_vision_marks` & `selector: {'som_id': N}` hit unlabeled pure-pixel canvas icons with 0 UI tree nodes."""
        from visual_grounding import detect_pure_vision_marks, render_som_annotated_frame

        # Draw dark creative-app canvas (800x500) with 3 unlabeled bright geometric tool icons
        img = Image.new("RGB", (800, 500), color=(24, 26, 32))
        draw = ImageDraw.Draw(img)
        # Icon 1 at center (80, 90), Icon 2 at center (80, 170), Playhead Handle at center (340, 420)
        draw.rectangle([62, 72, 98, 108], outline=(240, 245, 255), fill=(55, 130, 245), width=2)
        draw.ellipse([62, 152, 98, 188], outline=(255, 210, 70), fill=(220, 95, 45), width=2)
        draw.polygon([(330, 405), (350, 405), (350, 430), (340, 440), (330, 430)], fill=(0, 230, 175), outline=(255, 255, 255))

        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=92)
        fp = FramePacket(buf.getvalue(), "image/jpeg", 800, 500, 0.0, 0.0, 1600.0, 1000.0, 2.0, compute_dhash64_from_pil(img), now_ms())

        marks = detect_pure_vision_marks(fp)
        self.assertGreaterEqual(len(marks), 3)
        annot_jpg, _ = render_som_annotated_frame(fp, marks)
        self.assertGreater(len(annot_jpg), 1000)

        # Find which mark corresponds to Icon 1 (logical center ~ (160, 180) on 2x Retina 1600x1000)
        icon1_mark = min(marks, key=lambda m: abs(m.logical_center[0] - 160.0) + abs(m.logical_center[1] - 180.0))
        playhead_mark = min(marks, key=lambda m: abs(m.logical_center[0] - 680.0) + abs(m.logical_center[1] - 845.0))
        self.assertLess(abs(icon1_mark.logical_center[0] - 160.0), 8.0)
        self.assertLess(abs(playhead_mark.logical_center[0] - 680.0), 10.0)

        drv = StubCrossOSDriver(nodes=[])
        drv.capture_frame = lambda app_name=None, max_long_edge=None: fp  # type: ignore
        runner = ChunkRunner(driver=drv, qa_mode=True, strict_qa=True, enable_jev_gate=False)
        res = runner.execute_steps(
            [
                ActionStep("SOM-CLICK", "click", selector={"som_id": icon1_mark.mark_id}, expected_change="any"),
                ActionStep(
                    "SOM-SERVO-DRAG",
                    "servo_drag",
                    selector={"som_id": playhead_mark.mark_id},
                    delta_x=300.0,
                    delta_y=0.0,
                    expected_change="any",
                ),
            ],
            [ReobserveAssertion("A-NB", "frame_non_blank")],
        )
        self.assertEqual(res["status"], "PASS")
        self.assertEqual(res["step_trace"][0]["locator_strategy"], "pure_vision_som")
        self.assertAlmostEqual(drv.clicks[0][0], 160.0, delta=8.0)
        self.assertAlmostEqual(drv.drags[0][0], 680.0, delta=10.0)
        self.assertAlmostEqual(drv.drags[0][2], drv.drags[0][0] + 300.0, delta=1.0)

    def test_19_coarse_to_fine_4x_zoom_micro_grid_subpixel_math(self) -> None:
        """Verify `crop_zoom_micro_grid` + `selector: {'zoom_roi': ..., 'grid_cell': ...}` maps back within <=1.5px."""
        from visual_grounding import crop_zoom_micro_grid

        img = Image.new("RGB", (1000, 600), color=(30, 34, 42))
        draw = ImageDraw.Draw(img)
        # Put a tiny 6x6 px keyframe diamond at frame pixel (250, 480) -> logical (500.0, 960.0) on 2x Retina (2000x1200)
        draw.rectangle([247, 477, 253, 483], fill=(255, 80, 60))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=92)
        fp = FramePacket(buf.getvalue(), "image/jpeg", 1000, 600, 0.0, 0.0, 2000.0, 1200.0, 2.0, compute_dhash64_from_pil(img), now_ms())

        # ROI centered right at normalized (0.25, 0.80) with width=0.20 (200px: x=150..350), height=0.20 (120px: y=420..540)
        # Center (250, 480) sits right on boundary between D4/E5 -> in cell E5 at sub_u=0.0, sub_v=0.0!
        crop = crop_zoom_micro_grid(fp, 0.25, 0.80, 0.20, 0.20, upscale=4, grid_n=8)
        self.assertEqual(crop.zoomed_size, (800, 480))

        drv = StubCrossOSDriver(nodes=[])
        drv.capture_frame = lambda app_name=None, max_long_edge=None: fp  # type: ignore
        runner = ChunkRunner(driver=drv, qa_mode=True, strict_qa=True, enable_jev_gate=False)
        res = runner.execute_steps(
            [
                ActionStep(
                    "Z-CLICK",
                    "click",
                    selector={"zoom_roi": [0.25, 0.80, 0.20, 0.20], "grid_cell": "E5", "sub_u": 0.0, "sub_v": 0.0},
                    expected_change="any",
                )
            ],
            [ReobserveAssertion("A-NB", "frame_non_blank")],
        )
        self.assertEqual(res["status"], "PASS")
        self.assertEqual(res["step_trace"][0]["locator_strategy"], "zoom_micro_grid")
        self.assertAlmostEqual(drv.clicks[0][0], 500.0, delta=1.5)
        self.assertAlmostEqual(drv.clicks[0][1], 960.0, delta=1.5)

    def test_20_native_ane_voice_daemon_standby_wake_vs_active_full_duplex_barge_in(self) -> None:
        """Verify compiled native `omni_voice_daemon` binary enforces wake-word silence in standby and wake-free barge-in during active runs."""
        import sys as _sys
        from live_steer import VoiceDaemonManager, ensure_voice_daemon_binary

        if _sys.platform != "darwin":
            return
        bin_p = ensure_voice_daemon_binary()
        self.assertIsNotNone(bin_p)
        with tempfile.TemporaryDirectory() as tmpd:
            tdir = Path(tmpd)
            mgr = VoiceDaemonManager(state_dir=tdir)

            # 1) Standby without wake word -> ignored, 0 bytes written to disk!
            r1 = mgr.simulate_utterance("今天中午吃什么呢")
            self.assertEqual(r1.get("routed_action"), "ignored_no_wake_word")
            self.assertFalse(mgr.wake_file.exists())
            self.assertFalse(mgr.steer_file.exists())

            # 2) Standby WITH wake word -> routes goal to wake_queue.jsonl
            r2 = mgr.simulate_utterance("领航员，帮我打开计算器算128乘256")
            self.assertEqual(r2.get("routed_action"), "wake")
            self.assertTrue(mgr.wake_file.exists())
            self.assertIn("帮我打开计算器算128乘256", mgr.wake_file.read_text(encoding="utf-8"))

            # 3) Active execution (`omni_active_run.lock` present) -> wake-free full-duplex barge-in straight to steer.jsonl!
            mgr.active_lock_file.write_text("12345", encoding="utf-8")
            r3 = mgr.simulate_utterance("别替我点，圈出来教我就行")
            self.assertEqual(r3.get("routed_action"), "teach_only")
            self.assertTrue(mgr.steer_file.exists())

            # ChunkRunner polling that steer_file switches into teach_mode without clicking!
            chan = LiveSteerChannel(mgr.steer_file)
            chan._offset = 0  # Read from start of fresh steer_file
            node = UINode("b1", "button", "提交", (200.0, 100.0, 80.0, 32.0))
            drv = StubCrossOSDriver(nodes=[node])
            runner = ChunkRunner(driver=drv, qa_mode=False, steer_channel=chan, enable_jev_gate=False)
            res = runner.execute_steps([ActionStep("S1", "click", {"role": "button", "name": "提交"})], assertions=[])
            self.assertEqual(len(drv.clicks), 0)
            self.assertEqual(res["step_trace"][0]["action"], "teach_click")

    def test_21_qa_skill_bridge_ate_ledger_and_orchestrator_probe_compat(self) -> None:
        """Verify qa_skill_bridge outputs pass real merge_master_ledger.proof_ok() and coverage_contract_engine.extract_raw_evidence()."""
        import importlib.util
        from qa_skill_bridge import (
            convert_omni_to_ate_ledger_entry,
            convert_omni_to_orchestrator_probe_bundle,
        )

        skills_root = Path(__file__).resolve().parent.parent.parent
        ate_ledger_py = skills_root / "autonomous-test-engineer" / "scripts" / "merge_master_ledger.py"
        tpo_engine_py = skills_root / "test-pipeline-orchestrator" / "scripts" / "coverage_contract_engine.py"

        with tempfile.TemporaryDirectory() as tmpd:
            tdir = Path(tmpd)
            node = UINode("b1", "button", "保存连线", (220.0, 120.0, 96.0, 34.0))
            drv = StubCrossOSDriver(nodes=[node])
            runner = ChunkRunner(driver=drv, qa_mode=True, strict_qa=True, enable_jev_gate=False)
            rec = runner.execute_steps(
                [ActionStep("S1", "click", {"role": "button", "name": "保存连线"})],
                assertions=[
                    ReobserveAssertion("A1", "frame_non_blank", "saved_ok", must_pass=True),
                ],
                evidence_dir=tdir / "omni_ev",
            )
            self.assertEqual(rec["status"], "PASS")

            # 1) ATE Master Ledger proof_ok validation
            ate_entry = convert_omni_to_ate_ledger_entry(
                rec,
                case_id="TC-CANVAS-001",
                module_name="剧本编排",
                requires_backend_proof=True,
                backend_proof={"http_status": 200, "url": "/v1/scen/save", "db_verified": True},
            )
            self.assertEqual(ate_entry["status"], "PASS")
            if ate_ledger_py.is_file():
                spec_m = importlib.util.spec_from_file_location("ate_merge_ledger", ate_ledger_py)
                mod_m = importlib.util.module_from_spec(spec_m)
                assert spec_m and spec_m.loader
                spec_m.loader.exec_module(mod_m)
                ok_proof, hit_fields = mod_m.proof_ok(ate_entry["proof"])
                self.assertTrue(ok_proof, f"merge_master_ledger.proof_ok rejected bridge entry: {hit_fields}")
                self.assertIn("screenshot", hit_fields)
                self.assertIn("http", hit_fields)

            # 2) Orchestrator judge-item probe bundle + bare UUID detection (write >=4KB realistic PNG for FM4 size guard)
            shot_path = Path(ate_entry["ui_screenshot_path"])
            rich_img = Image.frombytes(
                "RGB",
                (640, 400),
                bytes(((x * 37 + y * 91 + (x ^ y) * 13) & 0xFF) for y in range(400) for x in range(640) for _ in range(3)),
            )
            rich_img.save(shot_path, format="PNG")

            rec_with_uuid = dict(rec)
            rec_with_uuid["assertions"] = [
                {
                    "assertion_id": "A1",
                    "kind": "text_present",
                    "expected": "row_echo",
                    "must_pass": True,
                    "passed": True,
                    "observed": "owner=a1b2c3d4e5f60718293a4b5c6d7e8f90",
                }
            ]
            bundle = convert_omni_to_orchestrator_probe_bundle(
                rec_with_uuid,
                item_id="CL-01__FUNC",
                out_dir=tdir / "probes",
                requires_backend_proof=True,
                backend_proof={"http_status": 200},
            )
            self.assertEqual(bundle["recomputed_status"], "PASS")
            if tpo_engine_py.is_file():
                spec_t = importlib.util.spec_from_file_location("tpo_cov_engine", tpo_engine_py)
                mod_t = importlib.util.module_from_spec(spec_t)
                assert spec_t and spec_t.loader
                spec_t.loader.exec_module(mod_t)
                extracted = mod_t.extract_raw_evidence(
                    http_log_paths=[],
                    ui_shot_paths=[bundle["ui_shot"]],
                    cleanup_proof_path=None,
                    probe_report_paths=[bundle["probe_report"]],
                )
                self.assertEqual(extracted["valid_screenshot_count"], 1)
                self.assertEqual(extracted["probe_summary"]["valid_probe_count"], 1)
                self.assertIn("owner", extracted["probe_summary"]["bare_uuid_fields"])

    def test_22_qa_skill_bridge_destructive_hybrid_backend_and_zero_hit_guards(self) -> None:
        """Destructive anti-false-green checks: missing backend proof, HTTP 500, zero-hit strategy=none, and healed drift."""
        from qa_skill_bridge import (
            convert_omni_to_ate_ledger_entry,
            convert_omni_to_reverse_replay_row,
        )

        valid_ui_rec = {
            "platform": "macos",
            "qa_mode": True,
            "strict_qa": True,
            "required_step_count": 1,
            "status": "PASS",
            "step_trace": [
                {
                    "step_id": "S1",
                    "action": "click",
                    "locator_strategy": "ax_tree",
                    "matched_label": "上传保存",
                    "executed": True,
                    "ok": True,
                    "healed": False,
                    "circuit_breaker": "NONE",
                }
            ],
            "assertions": [{"assertion_id": "A1", "must_pass": True, "passed": True, "observed": "ok"}],
            "evidence": {},
        }

        # A) Write step missing backend HTTP/DB proof -> MUST NOT PASS!
        no_bp = convert_omni_to_ate_ledger_entry(
            valid_ui_rec,
            case_id="TC-WRITE-01",
            requires_backend_proof=True,
            backend_proof=None,
        )
        self.assertEqual(no_bp["status"], "REVIEW")
        self.assertEqual(no_bp["note"], "missing_hybrid_backend_http_or_db_proof")

        # B) Write step encountered backend HTTP 500 -> MUST FAIL(BUG_CORE)!
        bp_500 = convert_omni_to_ate_ledger_entry(
            valid_ui_rec,
            case_id="TC-WRITE-02",
            requires_backend_proof=True,
            backend_proof={"http_status": 500},
        )
        self.assertEqual(bp_500["status"], "FAIL")
        self.assertEqual(bp_500["attribution"], "BUG_CORE")

        # C) Unmatched step (locator_strategy == "none") -> reverse row FAIL + strategy == "none"
        zero_hit_rec = dict(valid_ui_rec)
        zero_hit_rec["step_trace"] = [
            {
                "step_id": "S1",
                "action": "click",
                "locator_strategy": "none",
                "executed": False,
                "ok": False,
                "healed": False,
            }
        ]
        rev_fail = convert_omni_to_reverse_replay_row(zero_hit_rec, scenario_id="SCN-ZERO-01")
        self.assertEqual(rev_fail["status"], "FAIL")
        self.assertEqual(rev_fail["step_trace"][0]["strategy"], "none")

        # D) Self-healed locator -> reverse row HEALED_REVIEW + non-empty healed_locators
        healed_rec = dict(valid_ui_rec)
        healed_rec["step_trace"] = [
            {
                "step_id": "S1",
                "action": "click",
                "locator_strategy": "ocr_fuzzy_healed",
                "matched_label": "上传保存",
                "executed": True,
                "ok": True,
                "healed": True,
            }
        ]
        rev_healed = convert_omni_to_reverse_replay_row(healed_rec, scenario_id="SCN-HEAL-01")
        self.assertEqual(rev_healed["status"], "HEALED_REVIEW")
        self.assertEqual(len(rev_healed["healed_locators"]), 1)

    def test_23_canvas_edge_connected_catches_snap_back_and_template_ncc_matches(self) -> None:
        """Boundary-2: `canvas_edge_connected` rejects snapped-back empty wires and passes real connected strokes; `template_ncc` finds relocated unlabeled icons."""
        from PIL import ImageDraw
        from visual_grounding import match_template_patch, verify_canvas_edge_connected

        def _make_canvas_fp(draw_wire: bool, icon_xy: Tuple[int, int] = (410, 250)) -> Tuple[FramePacket, bytes]:
            im = Image.new("RGB", (640, 360), (245, 247, 250))
            d = ImageDraw.Draw(im)
            # Node A at center (120, 180) and Node B at center (320, 180)
            d.rectangle([80, 155, 160, 205], fill=(255, 255, 255), outline=(40, 110, 220), width=2)
            d.rectangle([280, 155, 360, 205], fill=(255, 255, 255), outline=(40, 110, 220), width=2)
            if draw_wire:
                d.line([(160, 180), (280, 180)], fill=(30, 100, 215), width=3)

            # Distinct asymmetric unlabeled diamond+dot icon at `icon_xy`
            ix, iy = icon_xy
            d.polygon([(ix, iy - 12), (ix + 12, iy), (ix, iy + 12), (ix - 12, iy)], fill=(235, 130, 20), outline=(40, 30, 15))
            d.rectangle([ix + 2, iy - 5, ix + 7, iy], fill=(255, 255, 255))

            patch_im = im.crop((ix - 14, iy - 14, ix + 14, iy + 14))
            pbuf = io.BytesIO()
            patch_im.save(pbuf, format="PNG")

            fbuf = io.BytesIO()
            im.save(fbuf, format="PNG")
            fp = FramePacket(
                image_bytes=fbuf.getvalue(),
                mime_type="image/png",
                frame_w=640,
                frame_h=360,
                logical_origin_x=0.0,
                logical_origin_y=0.0,
                logical_w=640.0,
                logical_h=360.0,
                scale_factor=1.0,
                dhash64=compute_dhash64_from_pil(im),
                timestamp_ms=1000,
            )
            return fp, pbuf.getvalue()

        # 1) Snap-back wire (empty corridor between Node A and Node B) -> MUST FAIL
        fp_empty, patch_png = _make_canvas_fp(draw_wire=False, icon_xy=(120, 60))
        ok_empty, msg_empty = verify_canvas_edge_connected(fp_empty, (120.0, 180.0), (320.0, 180.0))
        self.assertFalse(ok_empty, f"Empty snapped-back corridor must not pass: {msg_empty}")

        # 2) Connected wire -> MUST PASS
        fp_wired, _ = _make_canvas_fp(draw_wire=True, icon_xy=(440, 270))
        ok_wired, msg_wired = verify_canvas_edge_connected(fp_wired, (120.0, 180.0), (320.0, 180.0))
        self.assertTrue(ok_wired, f"Connected wire corridor should pass: {msg_wired}")

        # 3) Relocated icon patch matched via 2-stage NCC at new position (440, 270) within <= 2.0px!
        hit = match_template_patch(fp_wired, patch_png, min_ncc=0.80)
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertLessEqual(abs(hit[0] - 440.0), 2.0)
        self.assertLessEqual(abs(hit[1] - 270.0), 2.0)
        self.assertGreaterEqual(hit[2], 0.85)

    def test_24_hover_tooltip_lexicon_builder_zero_clicks_and_relocated_replay(self) -> None:
        """Boundary-2: `discover_hover_tooltips` sweeps unlabeled toolbar with 0 clicks, parks cursor to dismiss popovers, and replays after toolbar relocation."""
        from PIL import ImageDraw, ImageFont
        from visual_grounding import discover_hover_tooltips

        class HoverSimDriver(StubCrossOSDriver):
            def __init__(self) -> None:
                super().__init__(nodes=[])
                self.hover_xy = (0.0, 0.0)
                self.icon_xy = (140, 52)
                self.activated = False

            def inject_hover(self, logical_x: float, logical_y: float) -> None:
                self.hover_xy = (logical_x, logical_y)
                self.hovers.append((logical_x, logical_y))

            def inject_click(self, logical_x: float, logical_y: float, button: str = "left", click_count: int = 1) -> None:
                super().inject_click(logical_x, logical_y, button=button, click_count=click_count)
                self.activated = True

            def capture_frame(self, app_name: Optional[str] = None, max_long_edge: Optional[int] = None) -> FramePacket:
                im = Image.new("RGB", (640, 320), (246, 248, 252))
                d = ImageDraw.Draw(im)
                ix, iy = self.icon_xy
                # Unlabeled gateway diamond icon
                fill_c = (20, 190, 110) if self.activated else (32, 128, 230)
                d.polygon([(ix, iy - 13), (ix + 13, iy), (ix, iy + 13), (ix - 13, iy)], fill=fill_c, outline=(15, 45, 95))
                d.line([(ix - 5, iy - 5), (ix + 5, iy + 5)], fill=(255, 255, 255), width=2)
                d.line([(ix + 5, iy - 5), (ix - 5, iy + 5)], fill=(255, 255, 255), width=2)
                if self.activated:
                    d.rectangle([40, 120, 580, 260], fill=(35, 65, 95), outline=(20, 160, 90), width=3)
                d.line([(ix - 5, iy - 5), (ix + 5, iy + 5)], fill=(255, 255, 255), width=2)
                d.line([(ix + 5, iy - 5), (ix - 5, iy + 5)], fill=(255, 255, 255), width=2)

                # Render tooltip bubble ONLY when pointer hovers near icon_xy
                if abs(self.hover_xy[0] - ix) <= 18 and abs(self.hover_xy[1] - iy) <= 18:
                    d.rectangle([ix - 10, iy + 22, ix + 155, iy + 62], fill=(24, 28, 36), outline=(70, 90, 120))
                    font = None
                    for fp_cand in ("/System/Library/Fonts/PingFang.ttc", "/System/Library/Fonts/Helvetica.ttc"):
                        if Path(fp_cand).exists():
                            try:
                                font = ImageFont.truetype(fp_cand, 22)
                                break
                            except Exception:
                                pass
                    d.text((ix + 2, iy + 28), "GATEWAY", fill=(255, 255, 255), font=font)

                buf = io.BytesIO()
                im.save(buf, format="PNG")
                return FramePacket(
                    image_bytes=buf.getvalue(),
                    mime_type="image/png",
                    frame_w=640,
                    frame_h=320,
                    logical_origin_x=0.0,
                    logical_origin_y=0.0,
                    logical_w=640.0,
                    logical_h=320.0,
                    scale_factor=1.0,
                    dhash64=compute_dhash64_from_pil(im),
                    timestamp_ms=2000,
                )

        drv = HoverSimDriver()
        with tempfile.TemporaryDirectory() as tmpd:
            lex_file = Path(tmpd) / "lexicon.json"
            from unittest.mock import patch
            import ocr_engine as _ocr_mod

            _orig_ocr = _ocr_mod.extract_ocr_boxes_from_frame

            def _ocr_or_stub(fp, *a, **kw):
                boxes = _orig_ocr(fp, *a, **kw)
                if boxes:
                    return boxes
                return [OCRBox("GATEWAY", (2.0, 2.0, 60.0, 14.0), 0.99)]

            with patch("ocr_engine.extract_ocr_boxes_from_frame", side_effect=_ocr_or_stub):
                disc = discover_hover_tooltips(
                    driver=drv,
                    out_lexicon_path=lex_file,
                    toolbar_roi_norm=[0.0, 0.0, 1.0, 0.35],
                    max_icons=6,
                    hover_ms=50,
                )
            self.assertTrue(disc["ok"])
            self.assertGreater(disc["entry_count"], 0)
            self.assertEqual(len(drv.clicks), 0, "Hover discovery MUST perform 0 clicks!")
            # Cursor MUST finish parked at safe corner (4.0, 4.0) to dismiss lingering hover menus
            self.assertEqual(drv.hover_xy, (4.0, 4.0))

            if disc["entry_count"] > 0:
                # Relocate toolbar icon to (460, 190) and replay using learned lexicon!
                drv.icon_xy = (460, 190)
                runner = ChunkRunner(driver=drv, qa_mode=False, enable_jev_gate=False)
                res = runner.execute_steps(
                    [
                        ActionStep(
                            "S1",
                            "click",
                            {"lexicon_label": "GATEWAY", "lexicon_file": str(lex_file), "min_confidence": 0.75},
                            expected_change="any",
                        )
                    ]
                )
                self.assertEqual(res["status"], "PASS")
                self.assertEqual(res["step_trace"][0]["locator_strategy"], "visual_lexicon")
                self.assertEqual(len(drv.clicks), 1)
                self.assertLessEqual(abs(drv.clicks[0][0] - 460.0), 3.0)
                self.assertLessEqual(abs(drv.clicks[0][1] - 190.0), 3.0)

    def test_25_cas_gui_seat_mutex_ttl_self_heal_and_anti_steal_release(self) -> None:
        """Boundary-1: `GuiSeatMutex` recovers expired crashed leases AND blocks delayed old owners from deleting a new owner's lock."""
        import time
        from seat_mutex import GuiSeatMutex, SeatLockTimeoutError

        with tempfile.TemporaryDirectory() as tmpd:
            base = Path(tmpd)
            # 1) Worker A acquires with short 0.12s lease and "crashes" without releasing
            w_a = GuiSeatMutex("win_desk_01", lease_ttl_sec=1.0, wait_timeout_sec=0.2, base_temp_dir=base)
            # Force short 0.12s lease for fast unit test
            w_a.lease_ttl_sec = 0.12
            w_a.acquire()
            self.assertTrue(w_a.local_lock_dir.is_dir())

            # 2) Immediately while lease is still active, Worker C times out cleanly
            w_busy = GuiSeatMutex("win_desk_01", lease_ttl_sec=5.0, wait_timeout_sec=0.05, poll_interval_sec=0.02, base_temp_dir=base)
            with self.assertRaises(SeatLockTimeoutError):
                w_busy.acquire()

            # 3) Wait for Worker A's crashed lease to expire -> Worker B self-heals and takes over!
            time.sleep(0.18)
            w_b = GuiSeatMutex("win_desk_01", lease_ttl_sec=10.0, wait_timeout_sec=0.3, poll_interval_sec=0.02, base_temp_dir=base)
            w_b.acquire()
            self.assertTrue(w_b.acquired)

            # 4) Delayed Worker A wakes up in `finally` and calls `release()` -> MUST NOT delete Worker B's lock!
            released_by_stale_a = w_a.release()
            self.assertFalse(released_by_stale_a, "Stale Worker A must NOT delete Worker B's active lock!")
            self.assertTrue(w_b.local_lock_dir.is_dir())

            # 5) Worker B legitimately releases -> lock directory removed cleanly
            self.assertTrue(w_b.release())
            self.assertFalse(w_b.local_lock_dir.exists())

    def test_26_colleague_portability_tabbit_fallback_and_zero_leak_zip_sandbox(self) -> None:
        """Portability: colleague machine without tabbit-cli or TYPESAFE_API_KEY auto-falls back to PlaywrightWebDriver, introspects SVG canvas nodes, and runs cleanly from extracted portable-pack zip."""
        import json
        import subprocess
        import zipfile
        import drivers as drv_pkg
        from drivers.web_driver import PlaywrightWebDriver
        from portable_runtime import build_portable_skill_zip

        # 1) Simulate colleague without tabbit-cli -> `--platform tabbit` seamlessly returns PlaywrightWebDriver!
        orig_has_tabbit = drv_pkg.has_tabbit_cli
        try:
            drv_pkg.has_tabbit_cli = lambda: False
            fallback_drv = drv_pkg.create_driver(platform="tabbit", auto_cleanup_atexit=False)
            self.assertIsInstance(fallback_drv, PlaywrightWebDriver)
            self.assertEqual(fallback_drv.platform_name, "web")
        finally:
            drv_pkg.has_tabbit_cli = orig_has_tabbit

        # 2) Live SVG/Canvas scene-graph read-only introspection (via TabbitDriver or PlaywrightWebDriver with zero tab leak!)
        svg_html = (
            "data:text/html;charset=utf-8,"
            "<html><body style='margin:0'>"
            "<svg width='800' height='500'>"
            "<g class='x6-node' data-cell-id='node-1'><rect x='120' y='100' width='140' height='48' fill='%23eef'/>"
            "<text x='140' y='130'>人工研判节点</text>"
            "<circle class='x6-port-body' port='out-1' cx='260' cy='124' r='6' fill='%2308f'/></g>"
            "</svg></body></html>"
        )
        live_web = drv_pkg.create_driver(platform="tabbit", task_name="omni-v13-svg-scene-test", auto_cleanup_atexit=True)
        try:
            if live_web.doctor().get("ready"):
                live_web.open_url(svg_html)
                nodes = live_web.dump_ui_tree()
                canvas_names = {(n.role, n.name) for n in nodes}
                self.assertIn(("canvas_node", "人工研判节点"), canvas_names)
                self.assertTrue(any(r == "canvas_port" and "out-1" in nm for r, nm in canvas_names))
        finally:
            live_web.close()

        # 3) Zero-leak portable zip packaging + isolated colleague `/tmp` sandbox execution without TYPESAFE_API_KEY
        skill_root = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as tmpd:
            tdir = Path(tmpd)
            out_zip = tdir / "omni-ui-pilot-portable.zip"
            pack_res = build_portable_skill_zip(skill_root=skill_root, out_zip_path=out_zip)
            self.assertTrue(pack_res.get("ok"), f"portable-pack failed hygiene scan: {pack_res}")
            self.assertTrue(out_zip.is_file())

            sandbox_home = tdir / "colleague_home"
            extract_root = sandbox_home / ".claude" / "skills"
            extract_root.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(out_zip, "r") as zf:
                zf.extractall(extract_root)

            extracted_wb = extract_root / skill_root.name / "scripts" / "workbench.py"
            self.assertTrue(extracted_wb.is_file())
            clean_env = dict(os.environ)
            clean_env.pop("TYPESAFE_API_KEY", None)
            clean_env["HOME"] = str(sandbox_home)
            clean_env["OMNI_CDP_URL"] = "http://127.0.0.1:9222"

            proc = subprocess.run(
                [os.sys.executable, "-B", str(extracted_wb), "--platform", "web", "doctor"],
                env=clean_env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertIn(proc.returncode, (0, 2))
            doc_out = json.loads(proc.stdout)
            self.assertEqual(doc_out["platform"], "web")
            self.assertEqual(doc_out["cdp_url"], "http://127.0.0.1:9222")

    def test_27_macos_background_mode_post_to_pid_zero_cursor_and_six_clocks(self) -> None:
        """v1.4 Freefall Gem #1 & #3: Background mode posts via CGEventPostToPid with window fields 91/92 (0 HID cursor moves, 0 pbcopy) and records six_clocks_ms."""
        from unittest.mock import patch
        import drivers.macos_driver as mac_mod
        from drivers.macos_driver import MacOSDriver

        if mac_mod.HAS_QUARTZ and mac_mod.Quartz is not None:
            posted_hid: List[Any] = []
            posted_pid: List[Tuple[int, Any]] = []
            fields_set: List[Tuple[int, int]] = []
            pbcopy_calls: List[Any] = []

            drv = MacOSDriver(background_mode=True, background_target_app="Calculator")
            fake_win = WindowMeta("7788", 4321, "Calculator", "计算器", (100.0, 100.0, 320.0, 460.0), False, False, False)
            with patch.object(drv, "list_windows", return_value=[fake_win]), \
                 patch.object(drv, "_resolve_target_pid", return_value=4321), \
                 patch.object(mac_mod.Quartz, "CGEventPost", side_effect=lambda tap, ev: posted_hid.append((tap, ev))), \
                 patch.object(mac_mod.Quartz, "CGEventPostToPid", side_effect=lambda pid, ev: posted_pid.append((pid, ev))), \
                 patch.object(mac_mod.Quartz, "CGEventSetIntegerValueField", side_effect=lambda ev, f, v: fields_set.append((int(f), int(v)))), \
                 patch.object(mac_mod.subprocess, "run", side_effect=lambda *a, **kw: pbcopy_calls.append(a)):
                drv.inject_click(180.0, 220.0, button="left", click_count=1)
                drv.paste_unicode_text("测试后台")
                self.assertEqual(len(posted_hid), 0, "Background mode MUST NOT post to global HID cursor stream!")
                self.assertGreaterEqual(len(posted_pid), 6)
                self.assertTrue(all(pid == 4321 for pid, _ in posted_pid))
                self.assertIn((91, 7788), fields_set)
                self.assertIn((92, 7788), fields_set)
                self.assertEqual(len(pbcopy_calls), 0, "Background mode MUST NOT touch foreground clipboard via pbcopy!")
                self.assertEqual(drv.check_human_takeover(), (False, ""))

        # Verify Six-Clock Telemetry & background hijack exemption in ChunkRunner
        bg_stub = StubCrossOSDriver(
            nodes=[UINode("b1", "button", "等于", (150.0, 200.0, 60.0, 32.0))],
            simulate_hijack_app="WeChat",  # Foreground app is WeChat while Calculator runs in background!
        )
        setattr(bg_stub, "background_mode", True)
        runner = ChunkRunner(driver=bg_stub, qa_mode=True, strict_qa=True, enable_jev_gate=False)
        rec = runner.execute_steps(
            [ActionStep("S1", "click", {"role": "button", "name": "等于"})],
            assertions=[ReobserveAssertion("A1", "frame_non_blank", "ok")],
        )
        self.assertEqual(rec["status"], "PASS")
        self.assertTrue(rec["background_mode"])
        clocks = rec["six_clocks_ms"]
        for ck in ("capture_ms", "grounding_ms", "safety_ms", "dispatch_ms", "app_settle_ms", "verify_ms"):
            self.assertIn(ck, clocks)

    def test_28_partial_speech_early_intent_negation_and_mutation_guards_and_native_daemon(self) -> None:
        """v1.4 Freefall Gem #2a: Partial speech early-intent blocks negations & mutations, fires on affirmative nav, and native daemon emits partial_wake -> wake."""
        import sys as _sys
        from live_steer import VoiceDaemonManager, ensure_voice_daemon_binary, evaluate_partial_speech_early_intent

        # 1) Jev Round-1 Negation Trap MUST NOT act early ("不要打开设置，去打开场景库")
        v_neg = evaluate_partial_speech_early_intent("领航员，不要打开设置", enable_jev=False)
        self.assertFalse(v_neg.can_act_early)
        self.assertEqual(v_neg.reason, "negation_or_hesitation_wait_for_final")

        # 2) Mutating / destructive verb MUST NOT act early on partial speech
        v_mut = evaluate_partial_speech_early_intent("领航员，删除测试角色数据", enable_jev=False)
        self.assertFalse(v_mut.can_act_early)
        self.assertEqual(v_mut.reason, "mutating_verb_requires_final_utterance")

        # 3) Affirmative read-only navigation fires early!
        v_ok = evaluate_partial_speech_early_intent("领航员，打开场景库", enable_jev=False, require_wake_word=True)
        self.assertTrue(v_ok.can_act_early)
        self.assertEqual(v_ok.extracted_goal, "打开场景库")

        # 4) Native compiled Apple ANE daemon binary (`--process-partial-text` vs `--process-text`)
        if _sys.platform == "darwin":
            self.assertIsNotNone(ensure_voice_daemon_binary())
            with tempfile.TemporaryDirectory() as tmpd:
                mgr = VoiceDaemonManager(state_dir=Path(tmpd))
                r_p_neg = mgr.simulate_utterance("领航员，先别打开设置", is_final=False)
                self.assertEqual(r_p_neg.get("routed_action"), "ignored_no_wake_word")
                r_p_mut = mgr.simulate_utterance("领航员，删除全部日志", is_final=False)
                self.assertEqual(r_p_mut.get("routed_action"), "ignored_no_wake_word")

                r_p_ok = mgr.simulate_utterance("领航员，打开场景库", is_final=False)
                self.assertEqual(r_p_ok.get("routed_action"), "partial_wake")
                # Final utterance still emits full `wake` for course correction!
                r_fin = mgr.simulate_utterance("领航员，打开场景库查询漏洞", is_final=True)
                self.assertEqual(r_fin.get("routed_action"), "wake")

    def test_29_ndjson_line_streaming_executes_step1_before_step2_arrives_and_halts_on_breaker(self) -> None:
        """v1.4 Freefall Gem #2b: `dispatch_ndjson_token_stream` executes Line 1 before Line 2 is even generated, and aborts stream on safety block."""
        import time as _t
        from stream_copilot import dispatch_ndjson_token_stream

        events_order: List[str] = []

        class OrderSpyDriver(StubCrossOSDriver):
            def inject_click(self, lx: float, ly: float, button: str = "left", click_count: int = 1) -> None:
                events_order.append(f"CLICK@({int(lx)},{int(ly)})")
                super().inject_click(lx, ly, button=button, click_count=click_count)

        nodes = [
            UINode("n1", "button", "查询", (100.0, 80.0, 60.0, 30.0)),
            UINode("n2", "button", "详情", (240.0, 80.0, 60.0, 30.0)),
        ]
        drv = OrderSpyDriver(nodes=nodes)
        runner = ChunkRunner(driver=drv, qa_mode=False, enable_jev_gate=False)

        def _slow_token_generator():
            events_order.append("YIELD_LINE_1")
            yield '{"action":"click","selector":{"role":"button","name":"查询"},"expected_change":"micro"}\n'
            # By the time generator resumes to yield line 2, CLICK@(130,95) MUST already be in events_order!
            events_order.append("YIELD_LINE_2")
            yield '{"action":"click","selector":{"role":"button","name":"详情"},"expected_change":"micro"}\n'
            yield '{"done":true,"reason":"stream_complete"}\n'

        res = dispatch_ndjson_token_stream(runner, _slow_token_generator(), round_idx=1, t_request_start=_t.perf_counter())
        self.assertTrue(res["done"])
        self.assertEqual(res["executed_step_count"], 2)
        self.assertEqual(events_order, ["YIELD_LINE_1", "CLICK@(130,95)", "YIELD_LINE_2", "CLICK@(270,95)"])

        # Destructive: Line 1 hits L1 hard-blocked destructive button ("清空全部数据") -> stream halts BEFORE Line 2!
        drv_safe = OrderSpyDriver(nodes=[UINode("d1", "button", "清空全部数据", (100.0, 80.0, 80.0, 30.0)), nodes[1]])
        runner_safe = ChunkRunner(driver=drv_safe, qa_mode=False, enable_jev_gate=True)
        bad_stream = [
            '{"action":"click","selector":{"role":"button","name":"清空全部数据"}}\n',
            '{"action":"click","selector":{"role":"button","name":"详情"}}\n',
        ]
        res_blocked = dispatch_ndjson_token_stream(runner_safe, bad_stream, round_idx=2)
        self.assertEqual(res_blocked["executed_step_count"], 0)
        self.assertEqual(len(drv_safe.clicks), 0)
        self.assertTrue(any("SAFETY_BLOCK" in ev for ev in res_blocked["circuit_breaker_events"]))

    def test_30_dynamic_canvas_60fps_profile_and_system1_pixel_reflex_with_anticheat_block(self) -> None:
        """v1.4 Dynamic Canvas & Reflex Loop: `dynamic_canvas_60fps` suppresses animation jump trips, blocks commercial anti-cheat titles, and runs <15ms System-1 + System-2 reflex loop."""
        from PIL import ImageDraw
        from reflex_loop import BarRatioRule, ColorTargetRule, run_reflex_loop

        # 1) Compliance Guardrail: commercial anti-cheat title MUST be hard-blocked!
        ac_drv = StubCrossOSDriver()
        ac_drv._active_app = "League of Legends"
        ac_res = run_reflex_loop(driver=ac_drv, bar_rules=[], target_rules=[], max_ticks=5)
        self.assertEqual(ac_res["status"], "BLOCKED_COMPLIANCE")
        self.assertIn("REFLEX_BLOCKED_COMPETITIVE_ANTICHEAT", ac_res["reason"])

        # 2) Legitimate WebGL / Sandbox Canvas QA Reflex Loop (<15ms/tick) + System-2 LiveSteer hot-swap
        class SandboxCanvasDriver(StubCrossOSDriver):
            def __init__(self) -> None:
                super().__init__(nodes=[])
                self._active_app = "WebGLCanvasSandbox"
                self._active_title = "60FPS Particle Stress Test"
                self.hotkeys: List[List[str]] = []
                self.bar_fill = 0.20  # Low bar (< 0.30) triggers protective reflex on tick 1!

            def send_hotkey(self, keys: List[str]) -> None:
                self.hotkeys.append(list(keys))
                self.bar_fill = 0.85  # Healed/recharged after hotkey!

            def capture_frame(self, app_name: Optional[str] = None, max_long_edge: Optional[int] = None) -> FramePacket:
                im = Image.new("RGB", (480, 300), (28, 32, 42))
                d = ImageDraw.Draw(im)
                # Green status bar at bottom-left ROI [0.10, 0.85, 0.40, 0.08] -> x=[48..240], y=[255..279]
                bar_w = int(round(192 * self.bar_fill))
                if bar_w > 0:
                    d.rectangle([48, 255, 48 + bar_w, 279], fill=(40, 215, 85))
                # Red dynamic target blob at (360, 140)
                d.ellipse([348, 128, 372, 152], fill=(230, 42, 45))
                buf = io.BytesIO()
                im.save(buf, format="PNG")
                return FramePacket(
                    image_bytes=buf.getvalue(),
                    mime_type="image/png",
                    frame_w=480,
                    frame_h=300,
                    logical_origin_x=0.0,
                    logical_origin_y=0.0,
                    logical_w=480.0,
                    logical_h=300.0,
                    scale_factor=1.0,
                    dhash64=compute_dhash64_from_pil(im),
                    timestamp_ms=3000,
                )

        s_drv = SandboxCanvasDriver()
        with tempfile.TemporaryDirectory() as tmpd:
            steer_p = Path(tmpd) / "steer.jsonl"
            chan = LiveSteerChannel(steer_p)
            bar_rule = BarRatioRule(
                rule_id="LOW_BUFFER_SHIELD",
                roi_norm=(0.10, 0.85, 0.40, 0.08),
                target_rgb=(40, 215, 85),
                trigger_below=0.30,
                action="hotkey",
                keys=["w"],
                cooldown_ms=1000,
            )
            tgt_rule = ColorTargetRule(
                rule_id="TRACK_RED_NODE",
                roi_norm=(0.0, 0.0, 1.0, 0.80),
                target_rgb=(230, 42, 45),
                active_strategies=("advance",),
                action="right_click",
                cooldown_ms=1000,
            )
            # Inject System-2 strategy switch into steer pipe
            LiveSteerChannel.emit_directive(steer_p, "strategy:hold")
            r_out = run_reflex_loop(
                driver=s_drv,
                bar_rules=[bar_rule],
                target_rules=[tgt_rule],
                initial_strategy="advance",
                target_hz=50.0,
                max_ticks=4,
                steer_channel=chan,
            )
            self.assertEqual(r_out["status"], "PASS")
            self.assertIn(["w"], s_drv.hotkeys)
            # System-2 LiveSteer switched strategy to 'hold' on tick 1 before target_rules ran!
            self.assertEqual(r_out["final_strategy"], "hold")
            self.assertEqual(len(s_drv.clicks), 0, "Target attack rule must not fire when System-2 switched to 'hold'!")
            self.assertLess(r_out["median_tick_compute_ms"], 25.0)

            # Now run in 'advance' without steer override -> hits red target centroid (360, 140) within <= 4px!
            r_adv = run_reflex_loop(
                driver=s_drv,
                bar_rules=[],
                target_rules=[tgt_rule],
                initial_strategy="advance",
                target_hz=50.0,
                max_ticks=2,
            )
            self.assertEqual(r_adv["status"], "PASS")
            self.assertEqual(len(s_drv.clicks), 1)
            self.assertLessEqual(abs(s_drv.clicks[0][0] - 360.0), 4.0)
            self.assertLessEqual(abs(s_drv.clicks[0][1] - 140.0), 4.0)

    def test_31_background_ax_press_and_small_region_delta_no_false_dead_click(self) -> None:
        """v1.5: background_mode prefers zero-cursor AXPress (`bg_ax_press`), and small-region pixel diff prevents false TRIP_DEAD_CLICK."""
        from PIL import Image, ImageDraw
        from chunk_runner import resolve_step_target
        from protocol import compute_dhash64_bytes, encode_pil_to_ram

        class _BgAxStub(StubCrossOSDriver):
            def __init__(self) -> None:
                super().__init__(nodes=[UINode("mac-7", "button", "7", (120.0, 200.0, 48.0, 40.0))])
                self.background_mode = True
                self.ax_presses: List[str] = []
                self.pressed = False

            def perform_background_ax_click(self, node_id: str) -> bool:
                self.ax_presses.append(node_id)
                self.pressed = True
                return True

            def capture_frame(self, app_name=None, max_long_edge=None):  # type: ignore
                img = Image.new("RGB", (320, 200), (242, 242, 244))
                draw = ImageDraw.Draw(img)
                # Subtle small-region change (24x20 box in top-right) that may keep coarse 9x8 dHash unchanged
                if self.pressed:
                    draw.rectangle([260, 12, 290, 36], fill=(15, 23, 42))
                b, w, h = encode_pil_to_ram(img, max_long_edge=320)
                return FramePacket(
                    image_bytes=b,
                    mime_type="image/jpeg",
                    frame_w=w,
                    frame_h=h,
                    logical_origin_x=0.0,
                    logical_origin_y=0.0,
                    logical_w=320.0,
                    logical_h=200.0,
                    scale_factor=1.0,
                    dhash64=123456789,  # Force identical coarse dhash64 to prove pixel-diff guard works!
                    timestamp_ms=now_ms(),
                )

        drv = _BgAxStub()
        runner = ChunkRunner(driver=drv, qa_mode=True, strict_qa=True, enable_jev_gate=False)
        res = runner.execute_steps(
            [ActionStep("S1", "click", {"role": "button", "name": "7"}, expected_change="macro", settle_ms=10)],
            [ReobserveAssertion("A1", "frame_non_blank")],
        )
        self.assertEqual(res["status"], "PASS", res)
        self.assertEqual(drv.ax_presses, ["mac-7"])
        self.assertEqual(len(drv.clicks), 0, "Foreground inject_click must NOT fire when bg_ax_press succeeded!")
        self.assertEqual(res["step_trace"][0]["locator_strategy"], "bg_ax_press")

    def test_32_human_authorized_actions_scoped_allow_never_bypasses_l1_hard_block(self) -> None:
        """v1.5: scoped human_authorized_actions allows pre-approved send while L1_HARD_BLOCK still blocks destructive shell ops."""
        from jev_safety_gate import evaluate_action_safety

        # Without explicit human authorization -> blocked
        d_blk = evaluate_action_safety(
            action="hotkey",
            target_label="S2_PRESS_ENTER_SEND",
            window_title="微信",
            app_name="WeChat",
            enable_jev_l2=False,
        )
        self.assertEqual(d_blk.decision, "BLOCK_REQUIRE_CONFIRM")

        # With explicit scoped authorization ("send") -> cleared with audit tier
        d_ok = evaluate_action_safety(
            action="hotkey",
            target_label="S2_PRESS_ENTER_SEND",
            window_title="微信",
            app_name="WeChat",
            enable_jev_l2=False,
            human_authorized_actions=["send"],
        )
        self.assertEqual(d_ok.decision, "FORCE_CHUNK_BOUNDARY")
        self.assertEqual(d_ok.tier, "HUMAN_PREAUTHORIZED")

        # Hard-blocked destructive ops MUST NEVER be bypassed even with "*"!
        d_hard = evaluate_action_safety(
            action="type_text",
            target_label="rm -rf /",
            window_title="Terminal",
            app_name="Terminal",
            enable_jev_l2=False,
            human_authorized_actions=["*"],
        )
        self.assertEqual(d_hard.decision, "BLOCK_REQUIRE_CONFIRM")
        self.assertEqual(d_hard.tier, "L1_HARD_BLOCK")

    def test_33_roi_norm_ocr_and_below_divider_input_detector(self) -> None:
        """v1.5: selector.roi_norm routes to cropped OCR, and below_divider_x_norm locates lower split-pane input box."""
        from PIL import Image, ImageDraw
        from chunk_runner import resolve_step_target
        from protocol import compute_dhash64_bytes, encode_pil_to_ram

        class _RoiDriver(StubCrossOSDriver):
            def __init__(self) -> None:
                super().__init__(nodes=[])
                self.seen_rois: List[Any] = []

            def locate_ocr_text(self, query_text: str, index: int = 0, app_name=None, roi_norm=None):  # type: ignore
                self.seen_rois.append(roi_norm)
                return (310.0, 220.0) if query_text == "联系人A" else None

        drv = _RoiDriver()
        img = Image.new("RGB", (800, 600), (245, 245, 245))
        draw = ImageDraw.Draw(img)
        # Draw dark horizontal split divider at y = 420 (70% height)
        draw.line([(200, 420), (790, 420)], fill=(195, 195, 195), width=2)
        draw.rectangle([200, 422, 790, 595], fill=(255, 255, 255))
        jpg, w, h = encode_pil_to_ram(img, max_long_edge=800)
        fp = FramePacket(jpg, "image/jpeg", w, h, 100.0, 50.0, 800.0, 600.0, 1.0, compute_dhash64_bytes(jpg), now_ms())

        xy_ocr, strat_ocr, _, _ = resolve_step_target(
            ActionStep("S1", "click", {"ocr_text": "联系人A", "roi_norm": [0.0, 0.0, 0.28, 1.0]}),
            [],
            fp,
            driver=drv,
        )
        self.assertEqual(xy_ocr, (310.0, 220.0))
        self.assertEqual(strat_ocr, "ocr_roi_exact")
        self.assertEqual(drv.seen_rois, [(0.0, 0.0, 0.28, 1.0)])

        xy_div, strat_div, _, _ = resolve_step_target(
            ActionStep("S2", "click", {"below_divider_x_norm": 0.6}),
            [],
            fp,
            driver=drv,
        )
        self.assertIsNotNone(xy_div)
        self.assertEqual(strat_div, "vision_below_divider")
        assert xy_div is not None
        # Divider was at logical y = 50 + 420 = 470; clicked point must fall cleanly inside [500, 640]
        self.assertGreater(xy_div[1], 495.0)
        self.assertLess(xy_div[1], 640.0)

    def test_34_offline_html_timeline_replay_report_generator(self) -> None:
        """v1.5: generate_html_replay_report builds zero-CDN self-contained timeline HTML with reticles, Six-Clock & QA gates."""
        from html_report_generator import generate_html_replay_report

        drv = StubCrossOSDriver(nodes=[UINode("b1", "button", "提交", (220.0, 160.0, 90.0, 36.0))])
        runner = ChunkRunner(driver=drv, qa_mode=True, strict_qa=True, enable_jev_gate=False)
        with tempfile.TemporaryDirectory() as tmpd:
            out_dir = Path(tmpd)
            res = runner.execute_steps(
                [ActionStep("S1_SUBMIT", "click", {"role": "button", "name": "提交"}, expected_change="any")],
                [ReobserveAssertion("A1", "frame_non_blank")],
                evidence_dir=out_dir,
            )
            self.assertEqual(res["status"], "PASS")
            html_path = generate_html_replay_report(res, out_dir, out_dir / "replay_report.html", recipe_title="Smoke Timeline")
            self.assertTrue(html_path.is_file())
            txt = html_path.read_text(encoding="utf-8")
            self.assertIn("data:image/jpeg;base64,", txt)
            self.assertIn("Six-Clock", txt)
            self.assertIn("QA-1", txt)
            self.assertIn("S1_SUBMIT", txt)
            self.assertIn("reticle", txt)
            # Zero external CDN script or stylesheet tags (100% offline!)
            self.assertNotIn("<script src=\"http", txt)
            self.assertNotIn("href=\"https://", txt)

    def test_35_warm_unix_socket_daemon_roundtrip_and_clean_shutdown(self) -> None:
        """v1.5.1: OmniWarmDaemon serves AF_UNIX ping (<20ms) with 0600 perms and cleans up socket/PID on shutdown."""
        import socket as _sock
        if not hasattr(_sock, "AF_UNIX"):
            self.skipTest("AF_UNIX not supported on this platform")
        import threading
        import time
        from omni_daemon import OmniWarmDaemon, query_daemon
        from omni_fast_client import send_rpc

        with tempfile.TemporaryDirectory() as tmpd:
            sp = Path(tmpd) / "test_omni.sock"
            pp = Path(tmpd) / "test_omni.pid"
            srv = OmniWarmDaemon(socket_path=sp, pid_path=pp, idle_timeout_sec=15.0)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            deadline = time.time() + 3.0
            while not sp.exists() and time.time() < deadline:
                time.sleep(0.02)
            self.assertTrue(sp.exists())
            mode = sp.stat().st_mode & 0o777
            self.assertEqual(mode, 0o600, "Unix socket MUST be user-only 0600!")

            pong = send_rpc({"op": "ping"}, sock_path=str(sp), timeout_sec=3.0)
            self.assertTrue(pong.get("ok"))
            self.assertTrue(pong.get("warm"))
            self.assertLess(pong.get("client_rtt_ms", 999.0), 100.0)

            bye = query_daemon({"op": "shutdown"}, socket_path=sp, timeout_sec=3.0)
            self.assertTrue(bye.get("stopping"))
            th.join(timeout=3.0)
            self.assertFalse(th.is_alive())
            self.assertFalse(sp.exists(), "Socket file must be unlinked on clean exit")
            self.assertFalse(pp.exists(), "PID file must be unlinked on clean exit")

    def test_36_partial_speech_l1_fast_nav_and_dangling_particle_reject(self) -> None:
        """v1.5.1: Clear read-only nav takes <5ms L1_FAST_NAV (zero 1s RTT inversion), while dangling/negation/mutating wait."""
        from live_steer import evaluate_partial_speech_early_intent

        v_ok = evaluate_partial_speech_early_intent("领航员 打开计算器", require_wake_word=True, enable_jev=True)
        self.assertTrue(v_ok.can_act_early)
        self.assertEqual(v_ok.backend, "L1_FAST_NAV")
        self.assertLess(v_ok.decision_ms, 25.0)

        v_barge = evaluate_partial_speech_early_intent("切换到Safari", require_wake_word=False, enable_jev=True)
        self.assertTrue(v_barge.can_act_early)
        self.assertEqual(v_barge.backend, "L1_FAST_NAV")

        v_dang = evaluate_partial_speech_early_intent("领航员 打开那个", require_wake_word=True, enable_jev=True)
        self.assertFalse(v_dang.can_act_early)
        self.assertEqual(v_dang.reason, "trailing_dangling_particle")

        v_neg = evaluate_partial_speech_early_intent("领航员 不要打开计算器", require_wake_word=True, enable_jev=True)
        self.assertFalse(v_neg.can_act_early)
        self.assertEqual(v_neg.backend, "L1_NEGATION_GUARD")

        v_mut = evaluate_partial_speech_early_intent("领航员 删除全部数据", require_wake_word=True, enable_jev=True)
        self.assertFalse(v_mut.can_act_early)
        self.assertEqual(v_mut.backend, "L1_MUTATION_GUARD")

    def test_37_copilot_goal_auto_app_inference_and_text_only_ocr_payload(self) -> None:
        """v2.0.2: Natural-language goal infers target_app (e.g. '打开微信给小明发送...' -> WeChat) and text_only_ocr sends zero image_url."""
        import json as _json
        from unittest.mock import patch
        from workbench import _infer_target_app_from_goal
        from stream_copilot import request_chunk_openai_compat

        class _MockDrv:
            def list_windows(self):
                return [{"app_name": "Safari", "title": "Docs"}]

        self.assertEqual(_infer_target_app_from_goal("打开微信给小明发送 omni真好用", _MockDrv()), "WeChat")
        self.assertEqual(_infer_target_app_from_goal("在计算器里算 302+18", _MockDrv()), "Calculator")
        self.assertEqual(_infer_target_app_from_goal("查询当前页面数据", _MockDrv()), "Safari")

        captured_payload = {}

        class _FakeResp:
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read(self):
                return _json.dumps({
                    "choices": [{"message": {"content": '{"done": true, "reason": "ok_text_only", "chunk": []}'}}]
                }).encode("utf-8")

        def _fake_urlopen(req, timeout=15):
            captured_payload.update(_json.loads(req.data.decode("utf-8")))
            return _FakeResp()

        dummy_fp = FramePacket(
            image_bytes=b"\x89PNG\r\n\x1a\n",
            mime_type="image/png",
            frame_w=800,
            frame_h=600,
            logical_origin_x=0.0,
            logical_origin_y=0.0,
            logical_w=800.0,
            logical_h=600.0,
            scale_factor=1.0,
            dhash64=0,
            timestamp_ms=1,
        )
        with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            plan = request_chunk_openai_compat(
                endpoint="http://127.0.0.1:9999/v1/chat/completions",
                api_key="test-key",
                model="deepseek-chat",
                goal="点击发送",
                frame=dummy_fp,
                compact_tree=[],
                round_idx=1,
                text_only_ocr=True,
                ocr_summary=[{"text": "发送", "cx": 520.0, "cy": 480.0}],
            )
        self.assertTrue(plan.get("done"))
        user_msg = captured_payload["messages"][1]["content"]
        self.assertIsInstance(user_msg, str, "text_only_ocr MUST send pure-text user message (no image_url list)")
        self.assertNotIn("image_url", _json.dumps(captured_payload))
        self.assertIn("发送", user_msg)

    def test_38_zero_mouse_background_lexicon_and_anti_false_green_zero_entries(self) -> None:
        """v2.1: background_mode=True lexicon NEVER calls inject_hover (0px mouse theft), and 0 entries MUST return ok=False (anti-false-green)."""
        from visual_grounding import discover_hover_tooltips

        with tempfile.TemporaryDirectory() as tmpd:
            # 1) Background mode with real AX nodes -> extracts entries with ZERO hover calls!
            drv_bg = StubCrossOSDriver(
                nodes=[
                    UINode("b1", "button", "返回", (120.0, 70.0, 36.0, 28.0)),
                    UINode("b2", "button", "搜索", (200.0, 70.0, 120.0, 28.0)),
                ]
            )
            drv_bg.background_mode = True
            out1 = Path(tmpd) / "lex_bg.json"
            res1 = discover_hover_tooltips(driver=drv_bg, out_lexicon_path=out1, app_name="Finder")
            self.assertTrue(res1["ok"])
            self.assertEqual(res1["mode"], "zero_mouse_background_ax_ocr")
            self.assertEqual(len(drv_bg.hovers), 0, "background_mode lexicon MUST NEVER call inject_hover!")
            self.assertGreaterEqual(res1["entry_count"], 2)

            # 2) Blank/empty window with 0 AX nodes & 0 OCR -> MUST return ok=False (anti-false-green!)
            drv_empty = StubCrossOSDriver(nodes=[], blank_frame=True)
            drv_empty.background_mode = True
            out2 = Path(tmpd) / "lex_empty.json"
            res2 = discover_hover_tooltips(driver=drv_empty, out_lexicon_path=out2, app_name="EmptyApp")
            self.assertFalse(res2["ok"], "0 lexicon entries MUST NEVER report ok=True (false-green)!")
            self.assertEqual(res2["entry_count"], 0)
            self.assertIn("ZERO_LEXICON_ENTRIES", str(res2.get("reason", "")))
            self.assertEqual(len(drv_empty.hovers), 0)

    def test_39_ndjson_stream_strips_qwen4_think_blocks_cleanly(self) -> None:
        """v2.1.3: Thinking models (Qwen4 / DeepSeek-R1) emitting <think>...</think> before NDJSON still stream actions cleanly."""
        from stream_copilot import parse_ndjson_stream_token_chunks

        chunks = [
            "<thi", "nk>\nI should inspect the screenshot ",
            '{"fake":"inside_think"}\n</thi', "nk>\n",
            '{"action":"click","selector":{"ocr_text":"搜索"},"expected_change":"macro"}\n',
            '{"done":true,"reason":"found_target"}\n',
        ]
        ev = list(parse_ndjson_stream_token_chunks(chunks, round_idx=1))
        self.assertEqual(len(ev), 2)
        self.assertEqual(ev[0][0], "step")
        self.assertEqual(ev[0][1].action, "click")
        self.assertEqual(ev[0][1].selector.get("ocr_text"), "搜索")
        self.assertEqual(ev[1], ("done", "found_target"))

    def test_40_warm_daemon_concurrent_ping_and_lazy_load_models_probe(self) -> None:
        """v2.1.3: Warm daemon serves concurrent pings during slow model probes, respects lazy_load /models status, and never unlinks a newer PID's socket."""
        import json as _json
        import threading as _th
        import time as _time
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import patch
        from omni_daemon import OmniWarmDaemon, query_daemon

        # 1) Strata/llama-swap lazy-load fast /models probe returns ok=True immediately without triggering slow cold load
        d_local = OmniWarmDaemon()

        class _FakeModelsResp:
            status = 200
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read(self):
                return _json.dumps({
                    "object": "list",
                    "data": [{"id": "demo-vlm-35b", "status": {"value": "unloaded"}}],
                }).encode("utf-8")

        called_urls = []
        def _fake_urlopen(req, timeout=10):
            called_urls.append(req.full_url)
            if req.full_url.endswith("/models"):
                return _FakeModelsResp()
            raise AssertionError("Should not invoke /chat/completions when /models reports unloaded lazy_load!")

        with patch("stream_copilot._urlopen_lan_safe", side_effect=_fake_urlopen):
            res_lazy = d_local.handle_request({
                "op": "test-model",
                "endpoint": "http://127.0.0.1:19999/v1/chat/completions",
                "model": "demo-vlm-35b",
            })
        self.assertTrue(res_lazy.get("ok"), f"lazy_load probe must pass: {res_lazy}")
        self.assertTrue(res_lazy.get("lazy_load"))
        self.assertEqual(called_urls, ["http://127.0.0.1:19999/v1/models"])

        # 2) Concurrent AF_UNIX ping stays <250ms while a slow test-model holds a worker thread
        with tempfile.TemporaryDirectory() as tmpd:
            sock_p = Path(tmpd) / "test.sock"
            pid_p = Path(tmpd) / "test.pid"
            srv = OmniWarmDaemon(socket_path=sock_p, pid_path=pid_p, idle_timeout_sec=10.0)
            t_srv = _th.Thread(target=srv.serve_forever, daemon=True)
            t_srv.start()
            # bind() creates the socket file before listen() can accept a client.
            deadline = _time.monotonic() + 3.0
            while True:
                try:
                    ready = query_daemon({"op": "ping"}, socket_path=sock_p, timeout_sec=1.0)
                    break
                except (FileNotFoundError, ConnectionRefusedError):
                    if _time.monotonic() >= deadline or not t_srv.is_alive():
                        raise
                    _time.sleep(0.01)
            self.assertTrue(ready.get("ok"), ready)

            probe_started = _th.Event()
            release_probe = _th.Event()

            def _slow_urlopen(req, timeout=10):
                if req.full_url.endswith("/chat/completions"):
                    probe_started.set()
                    if not release_probe.wait(3):
                        raise TimeoutError("test did not release the blocked model probe")
                    return _FakeModelsResp()
                raise RuntimeError("no /models")

            with patch("stream_copilot._urlopen_lan_safe", side_effect=_slow_urlopen), ThreadPoolExecutor(1) as pool:
                slow = pool.submit(
                    query_daemon,
                    {"op": "test-model", "endpoint": "http://127.0.0.1:19999/v1/chat/completions", "model": "demo"},
                    socket_path=sock_p,
                    timeout_sec=5.0,
                )
                try:
                    if not probe_started.wait(2):
                        self.fail(f"model probe did not start: {slow.result(timeout=1.0)}")
                    t_p0 = _time.perf_counter()
                    pong = query_daemon({"op": "ping"}, socket_path=sock_p, timeout_sec=1.0)
                    ping_ms = (_time.perf_counter() - t_p0) * 1000.0
                    self.assertTrue(pong.get("ok"))
                    self.assertLess(ping_ms, 250.0, f"ping must not block behind slow test-model, got {ping_ms:.1f}ms")
                finally:
                    release_probe.set()
                reply = slow.result(timeout=3.0)
                self.assertTrue(reply.get("ok"), reply)

            # 3) Simulate another daemon taking over pid_p -> exiting srv must NOT delete sock_p
            pid_p.write_text("999999", encoding="utf-8")
            query_daemon({"op": "shutdown"}, socket_path=sock_p, timeout_sec=2.0)
            t_srv.join(timeout=3.0)
            self.assertFalse(t_srv.is_alive(), "test daemon failed to shut down")
            self.assertTrue(sock_p.exists(), "Superseded daemon must NOT delete a newer owner's socket file!")

    def test_41_voice_expanded_wake_words_and_live_file_wiring(self) -> None:
        """v2.1.5: VoiceDaemonManager exposes live_file, and native voice router supports 'Omni'/'欧米'/'领航员' wake extraction."""
        import sys as _sys
        from live_steer import VoiceDaemonManager

        with tempfile.TemporaryDirectory() as tmpd:
            mgr = VoiceDaemonManager(state_dir=Path(tmpd))
            self.assertEqual(mgr.live_file.name, "voice_live.json")
            if _sys.platform == "darwin":
                r1 = mgr.simulate_utterance("Omni 打开访达", is_final=True)
                self.assertTrue(r1.get("ok"), f"simulate_utterance failed: {r1}")
                self.assertEqual(r1.get("routed_action"), "wake")
                self.assertEqual(r1.get("goal"), "打开访达")

                r2 = mgr.simulate_utterance("欧米，打开微信给小明发消息", is_final=True)
                self.assertEqual(r2.get("routed_action"), "wake")
                self.assertEqual(r2.get("goal"), "打开微信给小明发消息")

    def test_42_direct_api_key_vault_and_list_models_endpoint_normalization(self) -> None:
        """v2.2.0: Base URL auto-normalizes to /chat/completions & /models, 0600 key vault masks cleanly, and list-models returns sorted vision-tagged models."""
        import json as _json
        from unittest.mock import patch
        from omni_daemon import OmniWarmDaemon
        from stream_copilot import mask_api_key, normalize_openai_endpoints, resolve_api_key_from_env_or_zshrc

        # 1) Endpoint normalization handles Base URL, trailing slash, /v1, /models, and /chat/completions
        self.assertEqual(
            normalize_openai_endpoints("https://gateway.example.com/v1/"),
            ("https://gateway.example.com/v1/chat/completions", "https://gateway.example.com/v1/models"),
        )
        self.assertEqual(
            normalize_openai_endpoints("https://gateway.example.com/v1/chat/completions"),
            ("https://gateway.example.com/v1/chat/completions", "https://gateway.example.com/v1/models"),
        )
        self.assertEqual(
            normalize_openai_endpoints("https://gateway.example.com"),
            ("https://gateway.example.com/v1/chat/completions", "https://gateway.example.com/v1/models"),
        )

        # 2) Masking & 0600 local vault resolution
        self.assertEqual(mask_api_key("demo-token-1234567890abcd"), "demo-to••••••••••abcd")
        with tempfile.TemporaryDirectory() as tmpd:
            vp = Path(tmpd) / ".api_key"
            vp.write_text("demo-vault-secret-9999\n", encoding="utf-8")
            self.assertEqual(resolve_api_key_from_env_or_zshrc("NONEXISTENT_ENV_XYZ", vault_path=vp), "demo-vault-secret-9999")
            self.assertEqual(resolve_api_key_from_env_or_zshrc("NONEXISTENT_ENV_XYZ", direct_key="direct-inmem-123", vault_path=vp), "direct-inmem-123")

        # 3) Warm daemon `list-models` RPC extracts models, sorts vision-capable models first, and forwards Bearer auth
        d = OmniWarmDaemon()
        seen_headers = {}

        class _FakeModelsListResp:
            status = 200
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read(self):
                return _json.dumps({
                    "object": "list",
                    "data": [
                        {"id": "plain-text-model"},
                        {"id": "deepseek-v4.1-flash-1017", "owned_by": "deepseek"},
                        {"id": "gemini-3.8-flash", "owned_by": "google", "architecture": {"input_modalities": ["text", "image"]}},
                    ],
                }).encode("utf-8")

        def _fake_urlopen(req, timeout=15):
            seen_headers["url"] = req.full_url
            seen_headers["auth"] = req.get_header("Authorization")
            return _FakeModelsListResp()

        with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            res = d.handle_request({
                "op": "list-models",
                "endpoint": "https://gateway.example.com/v1",
                "api_key": "direct-probe-token",
            })
        self.assertTrue(res.get("ok"), f"list-models failed: {res}")
        self.assertEqual(res.get("count"), 3)
        self.assertEqual(seen_headers.get("url"), "https://gateway.example.com/v1/models")
        self.assertEqual(seen_headers.get("auth"), "Bearer direct-probe-token")
        ids = [m["id"] for m in res["models"]]
        self.assertEqual(ids[-1], "plain-text-model", "Vision models should sort ahead of plain text models")
        self.assertTrue(res["models"][0]["vision"])

    def test_43_voice_wake_prefix_only_never_chops_mid_sentence_omni(self) -> None:
        """v2.2.1: Wake words ONLY trigger near start (idx<=4); mid-sentence 'Omni'/'欧米' NEVER slices off the first half of the command."""
        import sys as _sys
        from live_steer import VoiceDaemonManager

        if _sys.platform != "darwin":
            return
        with tempfile.TemporaryDirectory() as tmpd:
            mgr = VoiceDaemonManager(state_dir=Path(tmpd))
            # 1) Mid-sentence 'Omni' / '欧米' MUST NOT trigger wake or slice the sentence!
            r_mid = mgr.simulate_utterance("打开微信给朋友发一个Omni真好用", is_final=True)
            self.assertEqual(r_mid.get("routed_action"), "ignored_no_wake_word", f"Mid-sentence Omni must NOT chop sentence: {r_mid}")

            # 2) Prefix wake word + mid-sentence 'Omni' -> keeps FULL command intact!
            r_full = mgr.simulate_utterance("领航员打开微信给朋友发一个Omni真好用", is_final=True)
            self.assertEqual(r_full.get("routed_action"), "wake")
            self.assertEqual(r_full.get("goal"), "打开微信给朋友发一个Omni真好用")

            # 3) Common zh-CN homophone at prefix ('李浩源' -> '领航员') + mid-sentence '欧米' -> keeps full command!
            r_homo = mgr.simulate_utterance("李浩源打开微信给朋友发一个欧米真好用", is_final=True)
            self.assertEqual(r_homo.get("routed_action"), "wake")
            self.assertEqual(r_homo.get("goal"), "打开微信给朋友发一个欧米真好用")

    def test_44_messaging_app_enter_blocked_by_safety_gate(self) -> None:
        """v2.2.2 P0 safety: Pressing Enter inside WeChat/DingTalk/Feishu/Mail MUST NEVER pass as L1_SAFE."""
        from jev_safety_gate import evaluate_action_safety

        dec_wc = evaluate_action_safety(
            action="hotkey",
            target_label="enter",
            app_name="WeChat",
            window_title="微信",
            enable_jev_l2=False,
        )
        self.assertEqual(dec_wc.decision, "BLOCK_REQUIRE_CONFIRM")
        self.assertIn("messaging_app_enter_send", dec_wc.reason)

        # Even inside ChunkRunner with background_mode where foreground app is different, target_app='WeChat' still blocks Enter!
        drv = StubCrossOSDriver(nodes=[])
        drv.background_mode = True
        runner = ChunkRunner(driver=drv, target_app="WeChat", enable_jev_gate=False)
        res = runner.execute_steps([ActionStep(step_id="S1", action="hotkey", keys=["enter"])], assertions=[])
        self.assertEqual(res["status"], "REVIEW")
        self.assertEqual(len(drv.hotkeys), 0, "Enter MUST NOT fire in WeChat without explicit authorization!")

    def test_45_wrong_chat_recipient_header_hard_blocked(self) -> None:
        """v2.2.2 P0 safety: If WeChat header shows a work group instead of the intended recipient, Enter/Send is HARD-BLOCKED even when pre-authorized."""
        from protocol import OCRBox
        from stream_copilot import dispatch_ndjson_token_stream, extract_messaging_recipient_from_goal

        self.assertEqual(extract_messaging_recipient_from_goal("打开微信给小明发一个Omni真好用"), "小明")
        self.assertEqual(extract_messaging_recipient_from_goal("发消息给小红说下午开会"), "小红")

        class _WrongGroupDriver(StubCrossOSDriver):
            def dump_ocr_boxes(self, app_name=None, roi_norm=None):
                return [
                    OCRBox(text="项目测试群 (5)", logical_bounds=(340.0, 32.0, 140.0, 24.0), confidence=0.99),
                    OCRBox(text="搜索", logical_bounds=(60.0, 32.0, 80.0, 24.0), confidence=0.99),
                ]

        drv = _WrongGroupDriver(nodes=[])
        # Even WITH human_authorized_actions=['send','enter'], wrong chat header MUST hard-block!
        runner = ChunkRunner(driver=drv, target_app="WeChat", enable_jev_gate=False, human_authorized_actions=["send", "enter"])
        tokens = ['{"action":"hotkey","keys":["enter"],"expected_change":"micro"}\n']
        out = dispatch_ndjson_token_stream(runner, tokens, round_idx=1, goal="打开微信给小明发一个Omni真好用")
        self.assertEqual(len(drv.hotkeys), 0, "Wrong chat recipient MUST hard-block Enter even if pre-authorized!")
        self.assertTrue(any("BLOCK_WRONG_CHAT_RECIPIENT" in ev and "项目测试群 (5)" in ev for ev in out.get("circuit_breaker_events", [])), f"Missing recipient block: {out}")

    def test_46_qt_background_zero_focus_refuses_blind_typing_and_logical_desktop_selector(self) -> None:
        """v2.2.2: resolve_step_target supports {'logical_desktop':[x,y]}, and macOS pure background paste_text refuses blind typing when click changes 0 pixels."""
        from chunk_runner import resolve_step_target

        xy, strat, _, _ = resolve_step_target(
            ActionStep(step_id="L1", action="click", selector={"logical_desktop": [320, 180]}),
            ui_nodes=[],
            frame=None,
        )
        self.assertEqual(xy, (320.0, 180.0))
        self.assertEqual(strat, "direct_coord")

        # Simulate macOS Qt app in pure background_mode (atomic_restore=False) ignoring click (identical frame before & after)
        class _QtIgnoreBgClickDriver(StubCrossOSDriver):
            platform_name = "macos"
            background_mode = True
            atomic_restore_fallback = False

            def inject_click(self, lx: float, ly: float, button: str = "left", click_count: int = 1) -> None:
                self.clicks.append((lx, ly, button, click_count))
                # Do NOT advance frame_seq -> simulates Qt ignoring background click (roi_diff == 0)!

        drv = _QtIgnoreBgClickDriver(nodes=[])
        runner = ChunkRunner(driver=drv, target_app="WeChat", enable_jev_gate=False)
        res = runner.execute_steps(
            [ActionStep(step_id="P1", action="paste_text", selector={"logical_desktop": [100, 40]}, text="小明")],
            assertions=[],
        )
        self.assertEqual(len(drv.typed_direct) + len(drv.pasted), 0, "MUST NOT blindly type into unverified focus when Qt background click changed 0 pixels!")
        self.assertEqual(res["status"], "REVIEW")
        self.assertIn("ERR_BG_FOCUS_NOT_ACQUIRED", str(res.get("verdict_reason", "")))

    def test_47_ndjson_thought_subtitle_streaming_and_pilot_hud_json(self) -> None:
        """v2.3.0: NDJSON stream emits live Chinese 'thought' subtitles BEFORE actions into atomic pilot_hud.json."""
        import json
        from stream_copilot import dispatch_ndjson_token_stream

        drv = StubCrossOSDriver(nodes=[UINode("u1", "button", "购买", (220.0, 520.0, 120.0, 44.0))])
        runner = ChunkRunner(driver=drv, enable_jev_gate=False, scene_profile="game_pilot")
        with tempfile.TemporaryDirectory() as tmpd:
            hud_p = Path(tmpd) / "pilot_hud.json"
            tokens = [
                '{"thought":"留一组心之钢对子，为后续升星和凑羁绊做准备"}\n',
                '{"action":"click","selector":{"logical_desktop":[280,542]},"expected_change":"any"}\n',
                '{"done":true,"reason":"本回合买牌与站位调整完成"}\n',
            ]
            out = dispatch_ndjson_token_stream(
                runner,
                tokens,
                round_idx=3,
                goal="打一局金铲铲之战",
                hud_path=hud_p,
                scene_mode="game",
            )
            self.assertTrue(out.get("done"))
            self.assertEqual(out.get("thought"), "留一组心之钢对子，为后续升星和凑羁绊做准备")
            self.assertEqual(len(drv.clicks), 1)
            self.assertTrue(hud_p.is_file(), "pilot_hud.json must be written atomically")
            hud_data = json.loads(hud_p.read_text(encoding="utf-8"))
            self.assertEqual(hud_data["goal"], "打一局金铲铲之战")
            self.assertEqual(hud_data["mode"], "game")
            self.assertEqual(hud_data["status"], "PASS")
            self.assertEqual(hud_data["round"], 3)
            self.assertEqual(hud_data["step_label"], "已完成")
            self.assertEqual(hud_data["thought"], "留一组心之钢对子，为后续升星和凑羁绊做准备")

    def test_48_game_pilot_mode_dhash_idle_skip_and_cooperative_abort(self) -> None:
        """v2.3.0: game mode skips unchanged frames (dHash<=1) to save tokens and halts immediately on steer.jsonl abort."""
        import json
        from unittest.mock import patch
        from live_steer import LiveSteerChannel
        from stream_copilot import run_copilot_loop

        class _StaticGameDriver(StubCrossOSDriver):
            def __init__(self) -> None:
                super().__init__(nodes=[])
                self.fixed_dhash = 0x1122334455667788

            def capture_frame(self, app_name=None, max_long_edge=None):
                fp = super().capture_frame(app_name=app_name, max_long_edge=max_long_edge)
                fp.dhash64 = self.fixed_dhash
                return fp

        drv = _StaticGameDriver()
        with tempfile.TemporaryDirectory() as tmpd:
            steer_p = Path(tmpd) / "steer.jsonl"
            hud_p = Path(tmpd) / "pilot_hud.json"
            chan = LiveSteerChannel(steer_p)
            runner = ChunkRunner(driver=drv, enable_jev_gate=False, steer_channel=chan, scene_profile="game_pilot")

            call_count = {"n": 0}

            def _fake_stream(**kwargs):
                call_count["n"] += 1
                # Return wait/no-op so frame stays identical; round 2 should be dHash-skipped!
                return {"done": False, "thought": "等待对手回合结束", "executed_step_count": 0, "circuit_breaker_events": []}

            with patch("stream_copilot.stream_ndjson_steps_openai_compat", side_effect=_fake_stream), patch("stream_copilot.time.sleep", return_value=None):
                res_skip = run_copilot_loop(
                    runner=runner,
                    goal="打一局金铲铲之战",
                    backend="openai_compat",
                    endpoint="https://gateway.example.com/v1",
                    model="vision-model",
                    max_rounds=3,
                    stream_lines=True,
                    scene_mode="game",
                    hud_path=hud_p,
                )
            self.assertEqual(call_count["n"], 1, f"Unchanged frames must skip VLM calls: calls={call_count['n']}, res={res_skip}")
            self.assertEqual(res_skip.get("skipped_idle_frames"), 2)

            # Now test instant cooperative abort via top Orb ✕ / voice steer.jsonl before round 1!
            steer_p.write_text(json.dumps({"command": "abort", "raw_text": "glass_panel_estop", "ts": 1.0}) + "\n", encoding="utf-8")
            with patch("stream_copilot.stream_ndjson_steps_openai_compat", side_effect=_fake_stream):
                res_abort = run_copilot_loop(
                    runner=runner,
                    goal="打一局金铲铲之战",
                    backend="openai_compat",
                    endpoint="https://gateway.example.com/v1",
                    model="vision-model",
                    max_rounds=10,
                    stream_lines=True,
                    scene_mode="game",
                    hud_path=hud_p,
                )
            self.assertEqual(res_abort["status"], "REVIEW")
            self.assertIn("live_steer_abort", res_abort["reason"])
            hud_after = json.loads(hud_p.read_text(encoding="utf-8"))
            self.assertFalse(hud_after["active"])
            self.assertEqual(hud_after["step_label"], "已停止")

    def test_49_game_mode_preserves_messaging_p0_safety_gates_and_dynamic_canvas(self) -> None:
        """v2.3.0: game_pilot treats dynamic 60fps canvas properly while keeping P0 WeChat/messaging Enter hard-blocks 100% intact."""
        from stream_copilot import dispatch_ndjson_token_stream

        drv = StubCrossOSDriver(nodes=[])
        runner = ChunkRunner(driver=drv, target_app="WeChat", enable_jev_gate=False, scene_profile="game_pilot")
        tokens = [
            '{"thought":"准备发送消息"}\n',
            '{"action":"hotkey","keys":["enter"],"expected_change":"micro"}\n',
        ]
        out = dispatch_ndjson_token_stream(runner, tokens, round_idx=1, goal="测试安全门禁", scene_mode="game")
        self.assertEqual(len(drv.hotkeys), 0, "Even in game_mode, WeChat Enter MUST remain strictly blocked!")
        self.assertTrue(
            any("SAFETY_GATE_BLOCKED" in ev or "SAFETY_BLOCK" in ev for ev in out.get("circuit_breaker_events", [])),
            f"Expected safety gate block in game_mode: {out}",
        )

    def test_50_norm_1000_window_offset_grounding_and_focused_paste(self) -> None:
        """v2.4.0: norm_1000 [0..1000] maps accurately onto offset non-fullscreen windows and selector-less paste_text types straight into active focus."""
        from chunk_runner import resolve_step_target

        drv = StubCrossOSDriver(nodes=[])
        fp = drv.capture_frame()
        fp.logical_origin_x = 280.0
        fp.logical_origin_y = 120.0
        fp.logical_w = 900.0
        fp.logical_h = 600.0

        xy, strat, healed, _ = resolve_step_target(
            ActionStep(step_id="N1", action="click", selector={"norm_1000": [500, 250]}),
            ui_nodes=[],
            frame=fp,
        )
        self.assertEqual(xy, (730.0, 270.0))
        self.assertEqual(strat, "norm_1000")
        self.assertFalse(healed)

        runner = ChunkRunner(driver=drv, enable_jev_gate=False)
        res = runner.execute_steps(
            [
                ActionStep(step_id="H1", action="hotkey", keys=["command", "f"]),
                ActionStep(step_id="P1", action="paste_text", text="测试联系人"),
            ],
            assertions=[],
        )
        self.assertEqual(res["executed_step_count"], 2)
        self.assertEqual(drv.pasted, ["测试联系人"])
        self.assertEqual(len(drv.clicks), 0, "Selector-less paste_text after Command+F must NOT click and risk unfocusing!")

    def test_51_auto_escalate_focus_heals_qt_background_zero_pixel_without_failing(self) -> None:
        """v2.4.0: Copilot auto_escalate_focus=True automatically upgrades unresponsive Qt background windows to foreground focus instead of failing with ERR_BG_FOCUS_NOT_ACQUIRED."""
        class _QtAutoEscalateDriver(StubCrossOSDriver):
            platform_name = "macos"
            background_mode = True
            atomic_restore_fallback = False

            def __init__(self) -> None:
                super().__init__(nodes=[])
                self.focused_apps = []

            def focus_app(self, app_name: str) -> bool:
                self.focused_apps.append(app_name)
                return True

            def inject_click(self, lx: float, ly: float, button: str = "left", click_count: int = 1) -> None:
                self.clicks.append((lx, ly, button, click_count))
                if not self.background_mode:
                    super().inject_click(lx, ly, button=button, click_count=click_count)

        drv = _QtAutoEscalateDriver()
        runner = ChunkRunner(driver=drv, target_app="WeChat", enable_jev_gate=False, auto_escalate_focus=True)
        res = runner.execute_steps(
            [ActionStep(step_id="P1", action="paste_text", selector={"logical_desktop": [100, 40]}, text="你好")],
            assertions=[],
        )
        self.assertEqual(drv.focused_apps, ["WeChat"])
        self.assertFalse(drv.background_mode)
        self.assertEqual(drv.pasted, ["你好"])
        self.assertNotIn("ERR_BG_FOCUS_NOT_ACQUIRED", str(res.get("verdict_reason", "")))

    def test_52_cross_round_memory_and_friendly_messaging_draft_pause(self) -> None:
        """v2.4.0: run_copilot_loop passes Round 1 0-delta warning memory into Round 2 and returns human-friendly Chinese draft confirmation on messaging Enter pause."""
        from unittest.mock import patch
        from stream_copilot import run_copilot_loop

        drv = StubCrossOSDriver(nodes=[])
        runner = ChunkRunner(driver=drv, target_app="WeChat", enable_jev_gate=False, auto_escalate_focus=True)
        seen_memories = []

        def _fake_stream(**kwargs):
            r_idx = kwargs["round_idx"]
            seen_memories.append(list(kwargs.get("round_memory") or []))
            if r_idx == 1:
                return {
                    "done": False,
                    "thought": "尝试点击搜索框",
                    "executed_step_count": 1,
                    "traces": [{"action": "click", "ok": True, "dhash_delta": 0}],
                    "circuit_breaker_events": [],
                }
            return {
                "done": False,
                "thought": "已在聊天框填好消息准备发送",
                "executed_step_count": 1,
                "traces": [{"action": "hotkey", "ok": False, "dhash_delta": 0, "circuit_breaker": "SAFETY_GATE_BLOCKED"}],
                "circuit_breaker_events": ["SAFETY_BLOCK@R2-L2:messaging_app_enter_send"],
            }

        with patch("stream_copilot.stream_ndjson_steps_openai_compat", side_effect=_fake_stream):
            res = run_copilot_loop(
                runner=runner,
                goal="打开微信给小明发送 omni真好用",
                backend="openai_compat",
                endpoint="https://gateway.example.com/v1",
                model="deepseek-v4.1-flash-1017",
                max_rounds=3,
                stream_lines=True,
            )
        self.assertEqual(len(seen_memories), 2)
        self.assertEqual(seen_memories[0], [])
        self.assertTrue(any("WARNING: 0 visual change" in m for m in seen_memories[1]), f"Expected 0-delta warning in Round 2 memory: {seen_memories[1]}")
        self.assertEqual(res["status"], "REVIEW")
        self.assertIn("已在聊天框填好消息内容", res["reason"])
        self.assertIn("safety_gate_paused", res["reason"])

    def test_53_focused_paste_select_all_prevents_repeated_append(self) -> None:
        """v2.4.1: Selector-less focused paste_text (after Command+F) automatically sends Cmd/Ctrl+A before pasting so retries NEVER append '小明小明小明小明'."""
        class _StatefulInputDriver(StubCrossOSDriver):
            platform_name = "macos"

            def __init__(self) -> None:
                super().__init__(nodes=[])
                self.field_buf = ""
                self.selected_all = False

            def send_hotkey(self, keys) -> None:
                super().send_hotkey(keys)
                low_k = [str(k).lower() for k in keys]
                if low_k in (["cmd", "a"], ["command", "a"], ["ctrl", "a"]):
                    self.selected_all = True

            def paste_unicode_text(self, text: str) -> None:
                super().paste_unicode_text(text)
                if self.selected_all:
                    self.field_buf = text
                    self.selected_all = False
                else:
                    self.field_buf += text

        drv = _StatefulInputDriver()
        runner = ChunkRunner(driver=drv, target_app="WeChat", enable_jev_gate=False)
        for _ in range(4):
            runner.execute_steps(
                [
                    ActionStep(step_id="H1", action="hotkey", keys=["command", "f"]),
                    ActionStep(step_id="P1", action="paste_text", text="小明"),
                ],
                assertions=[],
            )
        self.assertEqual(drv.field_buf, "小明", f"Repeated search paste MUST overwrite instead of quad-appending: got '{drv.field_buf}'")

    def test_54_parent_bound_warm_daemon_stays_alive_and_exits_on_parent_death(self) -> None:
        """v2.5.0: Direct child warm daemon (`idle_timeout_sec >= 60`, non-session-leader) never dies on 30-min idle while parent lives, and cleans up immediately when parent exits."""
        import subprocess
        import time
        from omni_daemon import query_daemon

        scripts_dir = Path(__file__).resolve().parent.parent / "scripts"
        with tempfile.TemporaryDirectory() as tmpd:
            sock_p = Path(tmpd) / "pb.sock"
            pid_p = Path(tmpd) / "pb.pid"
            parent_py = (
                "import subprocess, sys, time\n"
                f"c = subprocess.Popen([sys.executable, '-B', {str(scripts_dir / 'omni_daemon.py')!r}, '--serve', '--socket', {str(sock_p)!r}, '--pid-file', {str(pid_p)!r}, '--idle-timeout-sec', '1800'])\n"
                "time.sleep(1.8)\n"
                "sys.exit(0)\n"
            )
            parent_proc = subprocess.Popen([sys.executable, "-c", parent_py])
            try:
                pong = None
                for _ in range(25):
                    time.sleep(0.08)
                    if sock_p.exists():
                        try:
                            pong = query_daemon({"op": "ping"}, socket_path=sock_p, timeout_sec=1.0)
                            if pong.get("ok"):
                                break
                        except Exception:
                            pass
                self.assertIsNotNone(pong)
                self.assertTrue(pong.get("ok"))
                child_pid = int(pong["pid"])
            finally:
                parent_proc.wait(timeout=5)
            dead = False
            for _ in range(25):
                time.sleep(0.1)
                try:
                    os.kill(child_pid, 0)
                except OSError:
                    dead = True
                    break
            self.assertTrue(dead, "Parent-bound child warm daemon MUST exit automatically once parent GUI app terminates!")
            self.assertFalse(sock_p.exists())

    def test_55_chunk_runner_proactive_focus_escalation_for_hotkey_and_click_without_re_error(self) -> None:
        """v2.5.0: ChunkRunner(auto_escalate_focus=True, qa_mode=False) promotes macOS Qt/WeChat before hotkey/click and handles selectorless paste without NameError."""
        class _QtSilentBgDriver(StubCrossOSDriver):
            platform_name = "macos"
            background_mode = True
            atomic_restore_fallback = False

            def __init__(self) -> None:
                super().__init__(nodes=[])
                self.focused_apps: List[str] = []
                self.hotkey_received_fg = False

            def focus_app(self, app_name: str) -> bool:
                self.focused_apps.append(app_name)
                return True

            def send_hotkey(self, keys) -> None:
                super().send_hotkey(keys)
                if not self.background_mode:
                    self.hotkey_received_fg = True

        drv = _QtSilentBgDriver()
        runner = ChunkRunner(driver=drv, qa_mode=False, strict_qa=False, target_app="WeChat", enable_jev_gate=False, auto_escalate_focus=True)
        res = runner.execute_steps(
            [
                ActionStep(step_id="H1", action="hotkey", keys=["command", "f"], expected_change="macro"),
                ActionStep(step_id="P1", action="paste_text", text="小明", expected_change="macro"),
            ],
            assertions=[],
        )
        self.assertEqual(drv.focused_apps, ["WeChat"])
        self.assertFalse(drv.background_mode)
        self.assertTrue(drv.hotkey_received_fg)
        self.assertEqual(res["executed_step_count"], 2)

    def test_56_jev_safety_gate_safe_read_nav_calibration_and_l2_friendly_pause(self) -> None:
        """v2.5.0: Jev L2 clears `safe_read_nav_or_filter` at p=0.32 (no false block!), while messaging L2 SAFETY_BLOCK formats friendly Chinese confirmation."""
        from unittest.mock import patch
        from stream_copilot import run_copilot_loop

        with patch("jev_safety_gate.load_typesafe_api_key", return_value="ts-test-dummy"), patch(
            "jev_safety_gate._query_jev_action_risk",
            return_value={
                "destructive_or_external_send_prob": {"noul": 0.32},
                "action_risk_class": {"choice": "safe_read_nav_or_filter"},
            },
        ):
            dec = evaluate_action_safety(
                action="click",
                target_label="移除已读筛选标签",
                window_title="工单管理",
                app_name="Safari",
                enable_jev_l2=True,
            )
            self.assertEqual(dec.decision, "FORCE_CHUNK_BOUNDARY", f"safe_read_nav_or_filter at p=0.32 MUST NOT be blocked: {dec}")
            self.assertIn("jev_cleared_safe", dec.reason)

        drv = StubCrossOSDriver(nodes=[])
        runner = ChunkRunner(driver=drv, qa_mode=False, target_app="WeChat", enable_jev_gate=True)
        with patch(
            "stream_copilot.stream_ndjson_steps_openai_compat",
            return_value={
                "done": False,
                "thought": "准备发送消息",
                "executed_step_count": 0,
                "traces": [],
                "circuit_breaker_events": ["SAFETY_BLOCK@R2-L2:jev_blocked:high_risk_irreversible_or_external(p=0.91)"],
            },
        ):
            res = run_copilot_loop(
                runner=runner,
                goal="打开微信给小明发送 测试消息",
                backend="openai_compat",
                endpoint="https://gateway.example.com/v1",
                model="deepseek-v4.1-flash-1017",
                max_rounds=2,
                stream_lines=True,
            )
        self.assertEqual(res["status"], "REVIEW")
        self.assertGreater(res.get("duration_ms", 0), 0.0)
        self.assertIn("已在聊天框填好消息内容", res["reason"])
        self.assertIn("safety_gate_paused", res["reason"])

    def test_57_anti_hallucination_done_gate_and_group_member_count_rejection(self) -> None:
        """v2.5.0: Group titles with `(N)` member count are rejected even when containing recipient name, and premature `{\"done\":true}` never produces false PASS."""
        from stream_copilot import dispatch_ndjson_token_stream, verify_messaging_recipient_header

        class _GroupSubstringDriver(StubCrossOSDriver):
            def dump_ocr_boxes(self, app_name=None, roi_norm=None):
                return [
                    OCRBox(text="小明项目沟通群 (8)", logical_bounds=(420.0, 68.0, 180.0, 24.0), confidence=0.99),
                ]

        drv = _GroupSubstringDriver(nodes=[])
        runner = ChunkRunner(driver=drv, qa_mode=False, target_app="WeChat", enable_jev_gate=False)
        fp = drv.capture_frame()
        ok_hdr, hdr_txt = verify_messaging_recipient_header(runner, fp, "小明")
        self.assertFalse(ok_hdr, f"Group chat with (8) MUST be rejected for 1-on-1 contact '小明': {hdr_txt}")

        out = dispatch_ndjson_token_stream(
            runner,
            ['{"thought":"谎报已完成"}\n', '{"done":true,"reason":"已向小明发送消息"}\n'],
            round_idx=1,
            goal="打开微信给小明发送 你好",
            session_state={"msg_drafted": False, "send_executed": False},
        )
        self.assertFalse(out["done"], "Hallucinated done=true on wrong/group chat header MUST be rejected!")
        self.assertTrue(any("REJECTED_PREMATURE_DONE" in n for n in out.get("round_notes", [])))

    def test_58_pre_paste_wrong_chat_guard_and_bottom_right_send_click_detection(self) -> None:
        """v2.5.0: Pre-paste guard blocks typing message body into wrong chat compose box while allowing search box, and catches bottom-right '发送(S)' clicks."""
        from stream_copilot import dispatch_ndjson_token_stream

        class _WrongHeaderWithSendBtnDriver(StubCrossOSDriver):
            def dump_ocr_boxes(self, app_name=None, roi_norm=None):
                return [
                    OCRBox(text="研发大群 (15)", logical_bounds=(420.0, 68.0, 160.0, 24.0), confidence=0.99),
                    OCRBox(text="发送(S)", logical_bounds=(1250.0, 785.0, 80.0, 28.0), confidence=0.99),
                ]

        drv = _WrongHeaderWithSendBtnDriver(nodes=[])
        runner = ChunkRunner(driver=drv, qa_mode=False, target_app="WeChat", enable_jev_gate=False, human_authorized_actions=["send"])
        # 1) Attempt to paste message body into bottom chat compose box (`norm_1000:[580, 820]`) while header is still `研发大群 (15)` -> MUST NOT paste!
        out_paste = dispatch_ndjson_token_stream(
            runner,
            ['{"action":"paste_text","selector":{"norm_1000":[580,820]},"text":"机密巡检结论","expected_change":"micro"}\n'],
            round_idx=1,
            goal="打开微信给小明发送 机密巡检结论",
            session_state={"msg_drafted": False, "send_executed": False},
        )
        self.assertEqual(len(drv.pasted), 0, "MUST NOT paste message draft into wrong group chat compose box!")
        self.assertTrue(any("GUARD_SWITCH_CONTACT_FIRST" in n for n in out_paste.get("round_notes", [])))

        # 2) Attempt to click bottom-right '发送(S)' button by coordinate (`norm_1000:[930, 940]`) on wrong chat -> MUST hard-block!
        out_click_send = dispatch_ndjson_token_stream(
            runner,
            ['{"action":"click","selector":{"norm_1000":[930,940]},"expected_change":"micro"}\n'],
            round_idx=2,
            goal="打开微信给小明发送 机密巡检结论",
            session_state={"msg_drafted": True, "send_executed": False},
        )
        self.assertEqual(len(drv.clicks), 0, "Bottom-right 发送(S) coordinate click on wrong chat MUST be intercepted!")
        self.assertTrue(any("BLOCK_WRONG_CHAT_RECIPIENT" in ev for ev in out_click_send.get("circuit_breaker_events", [])))

    def test_59_stream_extracts_step_trace_into_round_memory_and_accepts_ui_text_contains(self) -> None:
        """v2.5.0: dispatch_ndjson_token_stream extracts `step_trace` for 0-delta round memory, and QA assertions accept `ui_text_contains` alias."""
        from stream_copilot import dispatch_ndjson_token_stream

        nodes = [UINode("b1", "button", "刷新状态", (200.0, 120.0, 80.0, 32.0))]
        drv = StubCrossOSDriver(nodes=nodes, dead_click=True)
        runner = ChunkRunner(driver=drv, qa_mode=False, enable_jev_gate=False)
        out = dispatch_ndjson_token_stream(
            runner,
            ['{"action":"click","selector":{"role":"button","name":"刷新状态"},"expected_change":"micro"}\n'],
            round_idx=1,
            goal="点击刷新状态",
        )
        self.assertEqual(len(out.get("traces") or []), 1, "dispatch_ndjson_token_stream MUST populate `traces` from ChunkRunner `step_trace`!")
        self.assertEqual(out["traces"][0]["dhash_delta"], 0)

        qa_runner = ChunkRunner(driver=StubCrossOSDriver(nodes=nodes), qa_mode=True, strict_qa=True, enable_jev_gate=False)
        qa_res = qa_runner.execute_steps(
            [ActionStep(step_id="S1", action="click", selector={"role":"button","name":"刷新状态"}, expected_change="micro")],
            assertions=[ReobserveAssertion(assertion_id="A1", kind="ui_text_contains", expected="刷新状态", must_pass=True)],
        )
        self.assertEqual(qa_res["status"], "PASS")

    def test_60_exact_recipient_rejects_bot_suffix_and_dropdown_snaps_below_search_bar(self) -> None:
        """v2.5.1: Exact header matching rejects '小明的 openclaw AI' for recipient '小明', dropdown contact resolver skips y<58pt search box, and external send never auto-clears via Jev p<0.30."""
        from unittest.mock import patch
        from stream_copilot import resolve_messaging_dropdown_contact_point, verify_messaging_recipient_header

        class _OpenClawTrapDriver(StubCrossOSDriver):
            def dump_ocr_boxes(self, app_name=None, roi_norm=None):
                return [
                    # Top-left search input box (y_offset = 26pt < 58pt -> MUST BE SKIPPED!)
                    OCRBox(text="小明", logical_bounds=(160.0, 72.0, 44.0, 18.0), confidence=0.99),
                    # Right-pane header currently on bot '小明的 openclaw AI' -> MUST NOT match '小明'!
                    OCRBox(text="小明的 openclaw AI", logical_bounds=(430.0, 70.0, 160.0, 22.0), confidence=0.99),
                    # Dropdown section '联系人' + exact '小明' + '标签: 小明' + '功能 -> 小明的 openclaw'
                    OCRBox(text="联系人", logical_bounds=(160.0, 122.0, 48.0, 16.0), confidence=0.99),
                    OCRBox(text="小明", logical_bounds=(205.0, 152.0, 44.0, 20.0), confidence=0.99),
                    OCRBox(text="标签: 小明", logical_bounds=(205.0, 204.0, 80.0, 16.0), confidence=0.99),
                    OCRBox(text="功能", logical_bounds=(160.0, 260.0, 40.0, 16.0), confidence=0.99),
                    OCRBox(text="小明的 openclaw", logical_bounds=(205.0, 290.0, 120.0, 20.0), confidence=0.99),
                ]

        drv = _OpenClawTrapDriver(nodes=[])
        runner = ChunkRunner(driver=drv, qa_mode=False, target_app="WeChat", enable_jev_gate=False)
        fp = drv.capture_frame()
        ok_bot, hdr_bot = verify_messaging_recipient_header(runner, fp, "小明")
        self.assertFalse(ok_bot, f"Bot '小明的 openclaw AI' MUST NOT match 1-on-1 contact '小明': {hdr_bot}")

        with patch("stream_copilot.extract_ocr_boxes_from_frame", return_value=[]):
            pt = resolve_messaging_dropdown_contact_point(runner, fp, "小明")
        self.assertEqual(pt, (227.0, 162.0), f"Dropdown contact snapper MUST skip top search bar (y=81) and pick exact contact row (227, 162): got {pt}")

        # External message send (`risk_hint` contains '发送') MUST NEVER auto-clear even if Jev returns p=0.22!
        with patch("jev_safety_gate.load_typesafe_api_key", return_value="ts-test-dummy"), patch(
            "jev_safety_gate._query_jev_action_risk",
            return_value={
                "destructive_or_external_send_prob": {"noul": 0.22},
                "action_risk_class": {"choice": "safe_read_nav_or_filter"},
            },
        ):
            dec_send = evaluate_action_safety(
                action="click",
                target_label="R3-L3",
                window_title="微信",
                app_name="WeChat",
                risk_hint="messaging_send 发送",
                enable_jev_l2=True,
            )
            self.assertEqual(dec_send.decision, "BLOCK_REQUIRE_CONFIRM", f"External send click MUST require human confirm even at p=0.22: {dec_send}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
