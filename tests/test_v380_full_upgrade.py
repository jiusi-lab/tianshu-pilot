#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Comprehensive regression tests for Tianshu (`Omni-UI-Pilot`) v3.8.0 upgrades."""

from __future__ import annotations

import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SKILL_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_DIR = SKILL_ROOT / "scripts"
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from asr_refiner import refine_voice_transcript
from chunk_runner import ChunkRunner
from html_report_generator import generate_html_replay_report
from jarvis_brain import classify_jarvis_intent
from jarvis_tools import JARVIS_TOOL_SCHEMAS, execute_jarvis_tool
from jev_safety_gate import enforce_domain_permission_fence, evaluate_action_safety
import omni_mcp_server
from onboard_doctor import run_onboard_check
from protocol import ActionStep, FramePacket, OCRBox, PointerAndWindowState, UINode
from stream_copilot import resolve_messaging_dropdown_contact_point, verify_messaging_recipient_header
from subgoal_chainer import (
    TrajectoryCache,
    build_resumed_goal,
    clear_paused_browser_session,
    execute_chained_subgoals,
    is_resume_paused_intent,
    load_paused_browser_session,
    save_paused_browser_session,
    split_composite_subgoals,
)
from version import OMNI_RELEASE_TAG, OMNI_VERSION


class _DummyUploadDriver:
    platform_name = "tabbit"
    background_mode = True

    def __init__(self) -> None:
        self.uploaded = []
        self._seq = 1

    def capture_frame(self, app_name=None, max_long_edge=1280) -> FramePacket:
        self._seq += 1
        return FramePacket(
            image_bytes=b"",
            mime_type="image/png",
            frame_w=1280,
            frame_h=800,
            logical_origin_x=0.0,
            logical_origin_y=0.0,
            logical_w=1280.0,
            logical_h=800.0,
            scale_factor=2.0,
            dhash64=self._seq,
            timestamp_ms=self._seq * 10,
        )

    def dump_ui_tree(self, app_name=None, max_nodes=60):
        return [UINode("n1", "button", "上传文件", (100.0, 100.0, 80.0, 32.0))]

    def read_pointer_and_active_window(self) -> PointerAndWindowState:
        return PointerAndWindowState(10.0, 10.0, 100, "Tabbit", "Upload Portal")

    def reset_takeover_baseline(self) -> None:
        pass

    def check_human_takeover(self):
        return False, ""

    def upload_file(self, file_path: str, trigger_hint: str = ""):
        self.uploaded.append((file_path, trigger_hint))
        return {"ok": True, "file_path": file_path, "trigger_hint": trigger_hint}


class _DummyLowDpiMessagingDriver:
    platform_name = "macos"
    background_mode = True

    def __init__(self, boxes):
        self._boxes = list(boxes)

    def dump_ocr_boxes(self, app_name=None, roi_norm=None, force_refresh=False):
        return list(self._boxes)

    def invalidate_ocr_cache(self):
        pass


class TestV380FullUpgrade(unittest.TestCase):
    def test_01_unified_version_and_mcp_version(self) -> None:
        self.assertRegex(OMNI_VERSION, r"^\d+\.\d+\.\d+$")
        self.assertEqual(OMNI_RELEASE_TAG, "v" + OMNI_VERSION)
        project = (SKILL_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        version = re.search(r'^version\s*=\s*"([^"]+)"', project, re.M)
        self.assertIsNotNone(version)
        self.assertEqual(version[1], OMNI_VERSION)
        script = (SCRIPT_DIR / "build_macos_app.sh").read_text(encoding="utf-8")
        self.assertIn("from version import OMNI_VERSION", script)
        self.assertIn("<string>${APP_VERSION}</string>", script)
        self.assertIn("<string>${APP_BUILD}</string>", script)
        self.assertEqual(omni_mcp_server.SERVER_VERSION, OMNI_VERSION)

    def test_02_domain_permission_fence_and_readonly_upload_block(self) -> None:
        mode_lab, rsn_lab = enforce_domain_permission_fence("full", "http://127.0.0.1:8080/#/dashboard")
        self.assertEqual(mode_lab, "full")
        self.assertEqual(rsn_lab, "")

        mode_lan, rsn_lan = enforce_domain_permission_fence("full", "https://10.20.30.40:8443/#/login")
        self.assertEqual(mode_lan, "full")
        self.assertEqual(rsn_lan, "")

        mode_ext, rsn_ext = enforce_domain_permission_fence("full", "https://console.cloud-example.com/admin")
        self.assertEqual(mode_ext, "standard")
        self.assertIn("domain_fence_downgraded_full_to_standard", rsn_ext)

        mode_prod, rsn_prod = enforce_domain_permission_fence("full", "https://prod.internal.local/portal")
        self.assertEqual(mode_prod, "standard")
        self.assertIn("domain_fence_downgraded_full_to_standard", rsn_prod)

        dec = evaluate_action_safety(
            action="upload_file",
            target_label="/tmp/sample.xlsx",
            window_title="Portal",
            app_name="Tabbit",
            permission_mode="readonly",
        )
        self.assertEqual(dec.decision, "BLOCK_REQUIRE_CONFIRM")
        self.assertIn("upload_file", dec.reason)

    def test_03_chunk_runner_executes_upload_file_action(self) -> None:
        drv = _DummyUploadDriver()
        runner = ChunkRunner(driver=drv, qa_mode=False, enable_jev_gate=False, permission_mode="standard")
        step = ActionStep(
            step_id="UP-01",
            action="upload_file",
            text="/tmp/demo_import.xlsx",
            selector={"trigger_hint": "导入模板"},
        )
        res = runner.execute_steps([step], assertions=[])
        self.assertEqual(res["executed_step_count"], 1)
        self.assertEqual(drv.uploaded, [("/tmp/demo_import.xlsx", "导入模板")])

    def test_04_html_report_renders_network_anomalies_and_downloads(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            rec = {
                "status": "PASS",
                "platform": "tabbit",
                "duration_ms": 420.5,
                "executed_step_count": 1,
                "total_step_count": 1,
                "verdict_reason": "报表导出与网络探针校验完成",
                "step_trace": [{"step_id": "S1", "action": "click", "executed": True, "ok": True, "locator_strategy": "ui_tree", "latency_ms": 45.0}],
                "network_anomalies": [
                    {"kind": "xhr", "method": "POST", "status": 500, "url": "http://127.0.0.1:9000/api/v1/save", "preview": "Internal Server Error"}
                ],
                "downloads": [
                    {"filename": "audit_export.xlsx", "size_bytes": 4096, "path": "/tmp/audit_export.xlsx"}
                ],
            }
            out_html = generate_html_replay_report(rec, base, base / "replay_report.html", recipe_title="ProbeTest")
            html_txt = out_html.read_text(encoding="utf-8")
            self.assertIn("netProbeCard", html_txt)
            self.assertIn("Internal Server Error", html_txt)
            self.assertIn("audit_export.xlsx", html_txt)

    def test_05_subgoal_chainer_and_paused_session_resume(self) -> None:
        self.assertEqual(len(split_composite_subgoals("访问 https://10.0.0.5/#/login 并登录进去")), 1)
        self.assertEqual(len(split_composite_subgoals("打开微信给张测试发一句下午开会")), 1)

        multi = split_composite_subgoals("先在浏览器访问 https://example.com 查看页面标题，然后打开计算器计算 16*32")
        self.assertEqual(len(multi), 2)
        self.assertIn("https://example.com", multi[0])
        self.assertIn("计算器", multi[1])

        numbered = split_composite_subgoals("1. 打开访达进入下载目录；2. 打开计算器计算 9*9")
        self.assertEqual(len(numbered), 2)

        seen_prompts = []

        def _fake_stage(idx: int, raw_sg: str, enriched_sg: str):
            seen_prompts.append(enriched_sg)
            return {"ok": True, "status": "PASS", "platform": "tabbit" if idx == 1 else "macos", "verdict_reason": f"完成阶段{idx}", "duration_ms": 50.0}

        # Self-contained Stage 2 stays clean for deterministic AX fast-paths
        chained_res = execute_chained_subgoals(multi, _fake_stage)
        self.assertTrue(chained_res["ok"])
        self.assertEqual(chained_res["completed_stages"], 2)
        self.assertNotIn("前序阶段", seen_prompts[1])

        # Upstream-referencing Stage 2 receives Stage 1's verified summary
        seen_ctx_prompts = []
        execute_chained_subgoals(
            ["访问 https://example.com 查看页面标题", "把刚才的标题记录到备忘录"],
            lambda idx, r, e: (seen_ctx_prompts.append(e) or {"ok": True, "status": "PASS", "verdict_reason": "Example Domain"}),
        )
        self.assertIn("前序阶段 S1 已完成结果摘要", seen_ctx_prompts[1])

        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            saved = save_paused_browser_session(
                task_name="omni-cop-1234",
                platform="tabbit",
                url="https://10.0.0.8/#/login?token=super_secret_123",
                goal="访问 10.0.0.8 环境并登录",
                reason="CAPTCHA_GATE_DETECTED",
                cache_dir=cdir,
            )
            self.assertNotIn("super_secret_123", saved["url"])
            loaded = load_paused_browser_session(cache_dir=cdir)
            self.assertIsNotNone(loaded)
            self.assertTrue(is_resume_paused_intent("填好验证码了，继续"))
            self.assertTrue(is_resume_paused_intent("从断点继续"))
            resumed_g = build_resumed_goal("填好验证码了，继续", loaded or {})
            self.assertIn("访问 10.0.0.8 环境并登录", resumed_g)
            clear_paused_browser_session(cache_dir=cdir)
            self.assertIsNone(load_paused_browser_session(cache_dir=cdir))

    def test_06_trajectory_cache_stores_semantic_and_skips_sensitive(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tc = TrajectoryCache(cache_path=Path(td) / "traj.json")
            self.assertFalse(tc.is_cacheable_goal("打开登录页输入密码"))
            self.assertFalse(tc.is_cacheable_goal("打开微信给张测试发送消息"))

            ok = tc.record_verified_steps(
                platform="macos",
                app_or_url="Calculator",
                goal="在计算器中按下清除并计算 12*12",
                step_traces=[
                    {"executed": True, "ok": True, "action": "hotkey", "keys": ["escape"]},
                    {"executed": True, "ok": True, "action": "type_text", "selector": {"role": "window", "name": "计算器"}, "text": "12*12="},
                ],
            )
            self.assertTrue(ok)
            hit = tc.lookup("macos", "Calculator", "在计算器中按下清除并计算 12*12")
            self.assertIsNotNone(hit)
            self.assertEqual(len(hit or []), 2)
            tc.invalidate("macos", "Calculator", "在计算器中按下清除并计算 12*12")
            self.assertIsNone(tc.lookup("macos", "Calculator", "在计算器中按下清除并计算 12*12"))

    def test_07_low_dpi_1x_external_monitor_cjk_alt_candidates_recovery(self) -> None:
        low_dpi_frame = FramePacket(
            image_bytes=b"",
            mime_type="image/png",
            frame_w=1200,
            frame_h=760,
            logical_origin_x=-1920.0,  # Negative secondary monitor origin!
            logical_origin_y=0.0,
            logical_w=1200.0,
            logical_h=760.0,
            scale_factor=1.0,  # 1x non-Retina 1080p display
            dhash64=42,
            timestamp_ms=100,
        )
        boxes = [
            OCRBox("联系人", (-1880.0, 90.0, 60.0, 18.0), 0.9),
            OCRBox("张测式", (-1860.0, 132.0, 56.0, 20.0), 0.62, alt_texts=("张测试",)),
            OCRBox("张测试", (-1480.0, 24.0, 60.0, 22.0), 0.71),
        ]
        drv = _DummyLowDpiMessagingDriver(boxes)
        runner = ChunkRunner(driver=drv, qa_mode=False, enable_jev_gate=False, target_app="WeChat")
        pt = resolve_messaging_dropdown_contact_point(runner, low_dpi_frame, "张测试")
        self.assertIsNotNone(pt)
        self.assertLess(pt[0], -1700.0)  # Preserves negative secondary-monitor logical coordinate!

        # Unrelated contact must still NOT match
        self.assertIsNone(resolve_messaging_dropdown_contact_point(runner, low_dpi_frame, "李开发"))

        # Header verification on 1x display also recovers via alt_texts while rejecting group (N)
        hdr_boxes = [OCRBox("张测式", (-1480.0, 24.0, 60.0, 22.0), 0.64, alt_texts=("张测试",))]
        runner_hdr = ChunkRunner(driver=_DummyLowDpiMessagingDriver(hdr_boxes), qa_mode=False, enable_jev_gate=False, target_app="WeChat")
        ok_h, _ = verify_messaging_recipient_header(runner_hdr, low_dpi_frame, "张测试")
        self.assertTrue(ok_h)

    def test_08_asr_clean_instant_command_bypasses_cloud_while_ip_escalates(self) -> None:
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
            wav_p = Path(tf.name)
            # Minimal valid non-silent PCM16 WAV (~0.9s)
            import struct
            import wave
            with wave.open(str(wav_p), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(struct.pack("<" + "h" * 14400, *([1800, -1800] * 7200)))
        try:
            with patch("asr_refiner._wav_speech_stats", return_value=(1.2, True)), patch("asr_refiner.transcribe_wav_qwen_omni") as mock_cloud:
                res_clean = refine_voice_transcript(
                    "天书，今天天气怎么样",
                    wav_path=wav_p,
                    endpoint="https://api.example.com/v1",
                    api_key="dummy",
                    mode="precise",
                    enable_sensevoice=False,
                )
                self.assertEqual(mock_cloud.call_count, 0)
                self.assertIn("今天天气怎么样", res_clean["text"])

                mock_cloud.return_value = {"ok": True, "text": "访问 10.20.30.40 环境", "engine": "qwen3.5-omni-flash"}
                res_ip = refine_voice_transcript(
                    "访问 185.07 环境",
                    wav_path=wav_p,
                    endpoint="https://api.example.com/v1",
                    api_key="dummy",
                    mode="precise",
                    enable_sensevoice=False,
                )
                self.assertEqual(mock_cloud.call_count, 1)
                self.assertIn("10.20.30.40", res_ip["text"])
        finally:
            wav_p.unlink(missing_ok=True)

    def test_09_enterprise_qa_skill_tool_mounted_and_readonly_guarded(self) -> None:
        self.assertEqual(len(JARVIS_TOOL_SCHEMAS), 13)
        names = {t["function"]["name"] for t in JARVIS_TOOL_SCHEMAS}
        self.assertIn("qa_enterprise_skill", names)

        intent, _ = classify_jarvis_intent("帮我探测一下合规风险流程的剧本拓扑")
        self.assertEqual(intent, "TOOL")

        blocked = execute_jarvis_tool(
            "qa_enterprise_skill",
            {"operation": "workflow_run", "target": "示例剧本"},
            {"permission_mode": "readonly"},
        )
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["error"], "blocked_by_readonly_mode")

    def test_10_onboard_doctor_verifies_all_six_platform_driver_contracts(self) -> None:
        rep = run_onboard_check()
        self.assertEqual(rep["version"], OMNI_VERSION)
        contracts = rep["driver_contracts"]
        self.assertTrue(contracts["all_contracts_ok"])
        for plat in ("macos", "tabbit", "web", "windows", "linux", "harmonyos"):
            self.assertTrue(contracts["drivers"][plat]["contract_ok"], f"{plat} failed contract check")
        self.assertTrue(contracts["drivers"]["tabbit"]["supports_upload_file"])
        self.assertTrue(contracts["drivers"]["web"]["supports_upload_file"])


if __name__ == "__main__":
    unittest.main()
