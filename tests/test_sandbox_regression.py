"""Offline Web QA. Run with OMNI_TEST_WEB=1 and Playwright >= 1.45 + Chromium.

python -m unittest discover -s tests -p test_sandbox_regression.py
"""

import json
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager, ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SANDBOX = ROOT / "examples" / "web_qa_sandbox"
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from chunk_runner import ChunkRunner
from drivers.web_driver import PlaywrightWebDriver
from protocol import ActionStep, ReobserveAssertion
from workbench import load_recipe_file


@contextmanager
def local_browser():
    def interrupt(signum, frame):
        raise KeyboardInterrupt

    with ExitStack() as stack:
        for sig in (signal.SIGINT, signal.SIGTERM):
            stack.callback(signal.signal, sig, signal.signal(sig, interrupt))
        with patch.dict(os.environ, NODE_OPTIONS="--max-old-space-size=1536",
                        OMNI_CDP_URL="", OMNI_WEB_CHROMIUM_BIN=""):
            driver = PlaywrightWebDriver(headless=True)
            try:
                page = driver._ensure_page()
                page.context.set_offline(True)
                page.set_default_timeout(3000)
                yield driver, page
            finally:
                driver.close()  # closes the owned context, browser and Playwright


def center(locator):
    box = locator.bounding_box()
    return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2


@unittest.skipUnless(os.environ.get("OMNI_TEST_WEB") == "1", "requires opt-in local Chromium")
class SandboxRegression(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        cls.driver, cls.page = stack.enter_context(local_browser())

    def setUp(self):
        self.driver.open_url((SANDBOX / "admin_console.html").as_uri())
        self.by_id = self.page.get_by_test_id
        self.runner = ChunkRunner(self.driver, enable_jev_gate=False)

    def test_debounce(self):
        state = self.by_id("search-state")
        search = self.by_id("search-orders")
        clock = self.page.clock
        now = datetime.now(timezone.utc)
        clock.install(time=now)
        clock.pause_at(now + timedelta(seconds=5))
        self.addCleanup(clock.resume)
        search.fill("SEC-200001")
        clock.run_for(399)
        self.assertIn("等待防抖", state.inner_text())
        clock.run_for(1)
        self.assertIn("查询中", state.inner_text())
        search.clear()
        clock.run_for(121)
        self.assertEqual(state.get_attribute("data-total"), "5000")
        self.assertNotIn("已返回", state.inner_text())
        search.fill("SEC-200002")
        clock.run_for(400)
        search.fill("SEC-200003")
        clock.run_for(399)
        self.assertIn("等待防抖", state.inner_text())
        clock.run_for(120)
        self.assertIn("查询中", state.inner_text())
        clock.run_for(2)
        self.assertIn("关键词：SEC-200003", state.inner_text())
        self.assertIn("搜索结果", self.by_id("total-count").inner_text())

    def test_asset_validation_then_correct(self):
        self.by_id("tab-assets").click()
        self.by_id("btn-new-asset").click()
        modal = self.by_id("asset-modal-mask")
        try:
            self.by_id("asset-submit").click()
            self.assertTrue(modal.is_visible())
            self.assertEqual(self.by_id("toast").inner_text(), "表单校验未通过")
            for key in ("err-name", "err-ip", "err-owner"):
                self.assertTrue(self.by_id(key).is_visible(), key)
            self.by_id("asset-name").fill("autoui_asset")
            self.by_id("asset-ip").fill("192.0.2.1")
            self.by_id("asset-owner").select_option(index=1)
            self.by_id("asset-submit").click()
            self.assertFalse(modal.is_visible())
            self.assertEqual(self.by_id("toast").inner_text(), "资产已创建：autoui_asset")
        finally:
            if modal.is_visible():
                self.by_id("asset-cancel").click()

    def test_virtual_scroll(self):
        from playwright.sync_api import expect

        view = self.by_id("virtual-list")
        last = self.page.get_by_text("SEC-204999", exact=True)
        self.assertEqual(last.count(), 0)
        self.assertNotIn("SEC-200016", {n.name for n in self.driver.dump_ui_tree()})
        self.driver.inject_scroll(*center(view), delta_y=view.evaluate("e => e.scrollHeight"))
        expect(last).to_be_in_viewport(ratio=0.9)
        names = {n.name for n in self.driver.dump_ui_tree()}
        self.assertIn("SEC-204999", names)
        self.assertNotIn("SEC-200000", names)

    def test_drag_exact_column(self):
        self.by_id("tab-kanban").click()
        self.page.evaluate("window.drops = 0; document.addEventListener('drop', () => window.drops++)")
        self.driver.inject_drag(*center(self.by_id("kcard-1")), *center(self.by_id("kanban-done")))
        self.assertEqual(self.page.evaluate("window.drops"), 1)
        for card, column in ((1, "done"), (2, "todo"), (3, "doing")):
            parent = self.by_id(f"kcard-{card}").evaluate("e => e.parentElement.dataset.col")
            self.assertEqual(parent, column)

    def test_cascading_filters(self):
        province, city, district = (self.by_id("filter-" + k) for k in ("province", "city", "district"))
        self.assertTrue(city.is_disabled() and district.is_disabled())
        for field, value in zip((province, city, district), ("浙江省", "杭州市", "西湖区")):
            field.select_option(label=value)
        self.by_id("btn-apply-filter").click()
        self.assertIn("浙江省 杭州市 西湖区", self.by_id("toast").inner_text())
        province.select_option(label="广东省")
        self.assertEqual((city.input_value(), district.input_value()), ("", ""))
        self.assertTrue(district.is_disabled())

    def test_remove_one_tag(self):
        self.by_id("tag-status").get_by_role("button").click()
        self.assertEqual(self.by_id("tag-status").count(), 0)
        self.assertTrue(self.by_id("tag-level").is_visible())

    def test_settings_reset(self):
        self.by_id("tab-settings").click()
        toggle = self.by_id("toggle-autoblock")
        toggle.check()
        self.assertTrue(toggle.is_checked())
        self.by_id("btn-reset-form").click()
        self.assertFalse(toggle.is_checked())
        self.assertFalse(self.by_id("toggle-notify-all").is_checked())

    def test_recipe_stops_before_confirmation(self):
        recipe = load_recipe_file(SANDBOX / "admin_console_qa.json")
        record = self.runner.execute_steps(recipe["steps"], recipe["assertions"])
        self.assertEqual(record["status"], "REVIEW")
        self.assertEqual(record["executed_step_count"], 9)
        self.assertEqual(record["step_trace"][-1]["step_id"], "S09_OPEN_DANGER_MODAL")
        self.assertEqual(record["step_trace"][-1]["circuit_breaker"], "SAFETY_GATE_BLOCKED")
        self.assertFalse(self.by_id("danger-modal-mask").is_visible())
        self.assertFalse(self.by_id("asset-modal-mask").is_visible())
        self.assertIn("关键词：SEC-200001", self.by_id("search-state").inner_text())
        self.verify(record, "REVIEW")

    def verify(self, record, expected):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "record.json"
            path.write_text(json.dumps(record), encoding="utf-8")
            result = subprocess.run([sys.executable, str(ROOT / "scripts/workbench.py"),
                                     "verify", "--record", str(path), "--strict-qa"],
                                    capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0 if expected == "PASS" else 2)
        verdict = json.loads(result.stdout)
        self.assertEqual(verdict["recomputed_status"], expected)
        return verdict["verdict_reason"]

    def test_independent_qa_gates(self):
        step = ActionStep("tab", "click", {"name": "资产台账"})
        assertion = ReobserveAssertion("new", "ui_tree_contains", "新建资产")
        record = self.runner.execute_steps([step], [assertion])
        self.assertEqual(record["status"], "PASS")
        self.verify(record, "PASS")
        # Negative controls derived from a live record, retaining the claimed PASS.
        trace = record["step_trace"][0]
        self.verify(dict(record, step_trace=[], executed_step_count=0), "FAIL")
        self.verify(dict(record, step_trace=[dict(trace, locator_strategy="none")]), "FAIL")
        self.verify(dict(record, assertions=[]), "REVIEW")
        self.verify(dict(record, assertions=[dict(record["assertions"][0], passed=False)]), "FAIL")

    def test_strict_verification_of_real_fallback(self):
        x, y = center(self.by_id("tab-assets"))
        viewport = self.page.viewport_size
        step = ActionStep("drift", "click", {"name": "旧资产页签", "fallback_window_norm": [
            x / viewport["width"], y / viewport["height"]]})
        assertion = ReobserveAssertion("new", "ui_tree_contains", "新建资产")
        record = self.runner.execute_steps([step], [assertion])
        self.assertTrue(record["step_trace"][0]["healed"])
        self.assertTrue(record["assertions"][0]["passed"])
        self.assertEqual(record["status"], "REVIEW")
        # Use a non-strict fixture to check that the CLI flag takes precedence.
        reason = self.verify(dict(record, strict_qa=False, status="PASS"), "REVIEW")
        self.assertIn("UI_LOCATOR_DRIFT_HEALED", reason)
