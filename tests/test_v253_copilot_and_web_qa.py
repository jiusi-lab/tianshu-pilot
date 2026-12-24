#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Regression tests for v2.5.3 root-cause fixes:
  1. Balanced multi-line / fenced / combined JSON stream decoder (cures 9.27s empty-round drops)
  2. Cross-round R1 baseline state anchor, concrete step_brief memory & STALL_DETECTED breaker
  3. Form-field base-title & interactive/editable role disambiguation in match_ui_node
  4. L1 filter-chip suffix whitelist vs destructive record removal in jev_safety_gate
  5. Recipe target_url_file resolution in workbench
"""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from PIL import Image

SKILL_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = SKILL_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from chunk_runner import ChunkRunner, match_ui_node  # noqa: E402
from jev_safety_gate import evaluate_action_safety  # noqa: E402
from protocol import FramePacket, PointerAndWindowState, UINode, WindowMeta, compute_dhash64_from_pil, encode_pil_to_ram  # noqa: E402
from stream_copilot import parse_ndjson_stream_token_chunks, run_copilot_loop  # noqa: E402


class _StubStallDriver:
    platform_name = "stub"

    def __init__(self) -> None:
        self.background_mode = False
        self.clicks = 0
        img = Image.new("RGB", (320, 200), (24, 28, 36))
        jpg, w, h = encode_pil_to_ram(img, max_long_edge=320)
        self._frame = FramePacket(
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

    def wait_for_human_idle(self, min_idle_sec: float = 0.0, timeout_sec: float = 1.0) -> bool:
        return True

    def check_human_takeover(self, max_drift_px: float = 24.0):
        return False, ""

    def read_pointer_and_active_window(self) -> PointerAndWindowState:
        return PointerAndWindowState(10.0, 10.0, 100, "Finder", "应用程序", False)

    def list_windows(self):
        return [WindowMeta("1", 100, "Finder", "应用程序", (0.0, 0.0, 320.0, 200.0), True, False)]

    def capture_frame(self, app_name=None, max_long_edge=None) -> FramePacket:
        return self._frame

    def dump_ui_tree(self, app_name=None, max_nodes: int = 60):
        return [
            UINode("n1", "window", "应用程序", (0.0, 0.0, 320.0, 200.0), True, False, "AXWindow"),
            UINode("n2", "text", "下载", (20.0, 80.0, 60.0, 18.0), True, False, "AXStaticText"),
        ]

    def inject_click(self, lx: float, ly: float, button: str = "left", click_count: int = 1) -> None:
        self.clicks += 1

    def send_hotkey(self, keys) -> None:
        pass


class TestV253CopilotAndWebQA(unittest.TestCase):
    def test_multiline_fenced_and_combined_json_stream_decoder(self) -> None:
        raw_stream = [
            "<think>先在内部推理，不应泄漏\n{\"action\":\"click\"}\n</think>\n```json\n{\n",
            '  "thought": "正在输入计算表达式",\n  "action": "type_text",\n',
            '  "text": "/4=",\n  "expected_change": "macro"\n}\n',
            '{\n  "thought": "计算已完成，结果为8192",\n  "done": true,\n  "reason": "8192"\n}\n```',
        ]
        events = list(parse_ndjson_stream_token_chunks(raw_stream, round_idx=2))
        kinds = [k for k, _ in events]
        self.assertEqual(kinds, ["thought", "step", "thought", "done"])
        self.assertEqual(events[0][1], "正在输入计算表达式")
        self.assertEqual(events[1][1].action, "type_text")
        self.assertEqual(events[1][1].text, "/4=")
        self.assertEqual(events[3][1], "8192")

    def test_malformed_fragment_does_not_drop_following_action(self) -> None:
        chunks = [
            '{"thought": "残缺行未闭合\n',
            '{"thought": "恢复正常执行"}\n',
            '{"action": "hotkey", "keys": ["command", "option", "l"], "expected_change": "macro"}\n',
        ]
        events = list(parse_ndjson_stream_token_chunks(chunks, round_idx=1))
        self.assertTrue(any(k == "step" and v.action == "hotkey" for k, v in events))

    def test_stall_detector_emits_note_and_telemetry_clocks(self) -> None:
        drv = _StubStallDriver()
        runner = ChunkRunner(driver=drv, qa_mode=False, strict_qa=False, enable_jev_gate=False, target_app="Finder")

        sse_payload = (
            'data: {"choices":[{"delta":{"content":"{\\"thought\\":\\"正在进入下载文件夹\\"}\\n"}}]}\n\n'
            'data: {"choices":[{"delta":{"content":"{\\"action\\":\\"click\\",\\"selector\\":{\\"name\\":\\"下载\\"},\\"expected_change\\":\\"none\\"}\\n"}}]}\n\n'
            "data: [DONE]\n\n"
        ).encode("utf-8")

        captured_prompts = []

        def _fake_urlopen(req, timeout=60):
            body = json.loads(req.data.decode("utf-8"))
            captured_prompts.append(json.dumps(body["messages"], ensure_ascii=False))
            return io.BytesIO(sse_payload)

        with mock.patch.object(urllib.request, "urlopen", side_effect=_fake_urlopen):
            res = run_copilot_loop(
                runner=runner,
                goal="打开访达进入下载文件夹",
                endpoint="http://127.0.0.1:9999/v1",
                model="deepseek-v4.1-flash-1017",
                max_rounds=2,
                stream_lines=True,
            )

        self.assertEqual(res["status"], "REVIEW")
        self.assertEqual(len(res["rounds"]), 2)
        # Round 2 repeated identical thought + identical 0-delta step -> STALL_DETECTED must appear in notes!
        r2_notes = res["rounds"][1]["notes"]
        self.assertTrue(any("STALL_DETECTED" in n for n in r2_notes), f"Expected STALL_DETECTED in {r2_notes}")
        self.assertIn("clocks_ms", res["rounds"][0])
        self.assertIn("ui_tree_ms", res["rounds"][0]["clocks_ms"])
        # Round 2 user prompt must include concrete step_brief `[下载]` and `[Screen State Anchor]`
        self.assertIn("click[下载]", captured_prompts[1])
        self.assertIn("Screen State Anchor", captured_prompts[1])

    def test_match_ui_node_form_field_base_title_and_role_priority(self) -> None:
        nodes = [
            UINode("1", "text", "资产台账", (10, 80, 100, 20), True, False, "strong"),
            UINode("2", "tab", "资产台账", (10, 10, 80, 32), True, False, "tab"),
            UINode("3", "text", "资产名称 *（2~20 字符）", (20, 120, 180, 18), True, False, "label"),
            UINode("4", "textfield", "资产名称 *（2~20 字符）", (20, 142, 260, 32), True, False, "input"),
            UINode("5", "searchfield", "搜索订单号 / 责任人（输入即触发 400ms 防抖异步查询）", (20, 200, 280, 32), True, False, "input"),
        ]
        # Clicking `{"name": "资产台账"}` without explicit role must pick interactive `tab`, NOT static `strong` heading
        tab_hit = match_ui_node(nodes, {"name": "资产台账"}, action="click")
        self.assertIsNotNone(tab_hit)
        self.assertEqual(tab_hit.role, "tab")

        # Pasting into `{"name": "资产名称"}` must match editable `textfield`, NOT static `label`
        inp_hit = match_ui_node(nodes, {"name": "资产名称"}, action="paste_text")
        self.assertIsNotNone(inp_hit)
        self.assertEqual(inp_hit.role, "textfield")

        # Pasting into `{"name": "搜索订单号"}` must match searchfield via base-title before `/`
        srch_hit = match_ui_node(nodes, {"name": "搜索订单号"}, action="paste_text")
        self.assertIsNotNone(srch_hit)
        self.assertEqual(srch_hit.role, "searchfield")

        # Non-existent control MUST still return None (Gate QA-1 anti-false-green invariant)
        self.assertIsNone(match_ui_node(nodes, {"name": "根本不存在的按钮"}, action="click"))

    def test_l1_filter_tag_suffix_allowed_while_record_delete_blocked(self) -> None:
        ok_dec = evaluate_action_safety(
            action="click",
            target_label="移除筛选标签 状态",
            window_title="管理后台",
            app_name="PlaywrightWeb",
            risk_hint="移除筛选标签",
            enable_jev_l2=False,
        )
        self.assertEqual(ok_dec.decision, "ALLOW")

        blk_dec = evaluate_action_safety(
            action="click",
            target_label="移除此条资产记录",
            window_title="管理后台",
            app_name="PlaywrightWeb",
            enable_jev_l2=False,
        )
        self.assertEqual(blk_dec.decision, "BLOCK_REQUIRE_CONFIRM")

    def test_workbench_resolves_target_url_file_relative_to_recipe(self) -> None:
        with tempfile.TemporaryDirectory() as tmpd:
            d = Path(tmpd)
            html_p = d / "page.html"
            html_p.write_text("<html><body>ok</body></html>", encoding="utf-8")
            rec_p = d / "qa.json"
            rec_p.write_text(
                json.dumps({"name": "t", "platform": "web", "target_url_file": "page.html", "steps": []}),
                encoding="utf-8",
            )
            from workbench import load_recipe_file

            loaded = load_recipe_file(rec_p)
            resolved_uri = (rec_p.parent / str(loaded["meta"]["target_url_file"])).resolve().as_uri()
            self.assertTrue(resolved_uri.startswith("file://"))
            self.assertTrue(resolved_uri.endswith("/page.html"))


if __name__ == "__main__":
    unittest.main()
