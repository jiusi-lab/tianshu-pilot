#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Regression suite for v2.7.0:
  1. 3-tier configurable permission_mode (`readonly` / `standard` / `full`)
     + L1 catastrophic hard-block invariance + cache key isolation
  2. Copilot real visual evidence capture (`frame_before.png`, per-step `steps/*.jpg`, `frame_after.png`)
     + honest structured Copilot assertions + Six-Clock system-op telemetry
  3. HTML Replay Report QA-2 consistency (strict FAIL in qa_mode=True, neutral N/A in qa_mode=False)
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SKILL_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = SKILL_ROOT / "scripts"
TESTS_DIR = SKILL_ROOT / "tests"
for _p in (str(SCRIPTS_DIR), str(TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import html_report_generator as hrg  # noqa: E402
import jev_safety_gate as jsg  # noqa: E402
import stream_copilot as sc  # noqa: E402
from chunk_runner import ChunkRunner  # noqa: E402
from protocol import ActionStep  # noqa: E402
from test_v260_atomic_and_pipeline import _AtomicMockMacDriver  # noqa: E402


class TestV270PermissionsAndReports(unittest.TestCase):
    def setUp(self) -> None:
        jsg.clear_safety_decision_cache()

    def test_permission_mode_resolution_and_cache_isolation(self) -> None:
        mode, toks = jsg.resolve_permission_mode(None, ["mode:readonly", "send"])
        self.assertEqual(mode, "readonly")
        self.assertEqual(toks, ["send"])

        mode_f, toks_f = jsg.resolve_permission_mode(None, ["mode:full"])
        self.assertEqual(mode_f, "full")
        self.assertEqual(toks_f, [])

        # `readonly` blocks paste_text / type_text / write clicks, allows scroll / safe read clicks
        d_ro_paste = jsg.evaluate_action_safety("paste_text", "草稿", app_name="Notes", enable_jev_l2=False, permission_mode="readonly")
        self.assertEqual(d_ro_paste.decision, "BLOCK_REQUIRE_CONFIRM")
        self.assertEqual(d_ro_paste.tier, "PERMISSION_READONLY")

        d_ro_click_del = jsg.evaluate_action_safety("click", "删除", app_name="Notes", enable_jev_l2=False, permission_mode="readonly")
        self.assertEqual(d_ro_click_del.decision, "BLOCK_REQUIRE_CONFIRM")

        d_ro_scroll = jsg.evaluate_action_safety("scroll", "列表", app_name="Notes", enable_jev_l2=False, permission_mode="readonly")
        self.assertEqual(d_ro_scroll.decision, "ALLOW")

        d_ro_nav = jsg.evaluate_action_safety("click", "环境体检", app_name="OmniPilot", enable_jev_l2=False, permission_mode="readonly")
        self.assertEqual(d_ro_nav.decision, "ALLOW")

        # `full` authorizes normal/ambiguous writes & messaging Enter without prompts
        d_full_send = jsg.evaluate_action_safety("hotkey", "enter", app_name="WeChat", risk_hint="messaging_send 发送", enable_jev_l2=False, permission_mode="full")
        self.assertEqual(d_full_send.decision, "FORCE_CHUNK_BOUNDARY")
        self.assertEqual(d_full_send.tier, "PERMISSION_FULL")

        d_full_del = jsg.evaluate_action_safety("click", "删除记录", app_name="Admin", enable_jev_l2=False, permission_mode="full")
        self.assertEqual(d_full_del.decision, "FORCE_CHUNK_BOUNDARY")

        # L1 catastrophic guardrails MUST STILL HARD-BLOCK even in `full` mode!
        d_full_rm = jsg.evaluate_action_safety("type_text", "rm -rf /", app_name="Terminal", enable_jev_l2=False, permission_mode="full")
        self.assertEqual(d_full_rm.decision, "BLOCK_REQUIRE_CONFIRM")
        self.assertEqual(d_full_rm.tier, "L1_HARD_BLOCK")

        d_full_drop = jsg.evaluate_action_safety("paste_text", "DROP TABLE users;", app_name="DB", enable_jev_l2=False, permission_mode="full")
        self.assertEqual(d_full_drop.decision, "BLOCK_REQUIRE_CONFIRM")
        self.assertEqual(d_full_drop.tier, "L1_HARD_BLOCK")

        # `standard` (default) remains fail-closed on un-authorized WeChat Enter
        d_std_send = jsg.evaluate_action_safety("hotkey", "enter", app_name="WeChat", enable_jev_l2=False, permission_mode="standard")
        self.assertEqual(d_std_send.decision, "BLOCK_REQUIRE_CONFIRM")

    def test_silky_messaging_respects_readonly_and_full_permission_modes(self) -> None:
        # 1) readonly blocks BEFORE touching WeChat at all
        drv_ro = _AtomicMockMacDriver(frontmost_ok=True)
        runner_ro = ChunkRunner(
            driver=drv_ro, target_app="WeChat", qa_mode=False, enable_jev_gate=False,
            human_authorized_actions=["mode:readonly"],
        )
        self.assertEqual(runner_ro.permission_mode, "readonly")
        with tempfile.TemporaryDirectory() as tmp:
            res_ro = sc.run_copilot_loop(
                runner=runner_ro, goal="打开微信给小明发送 你好",
                endpoint="https://example.invalid", stream_lines=True,
                evidence_dir=Path(tmp),
            )
            self.assertEqual(res_ro["status"], "REVIEW")
            self.assertIn("仅可查看", res_ro["reason"])
            self.assertEqual(drv_ro.events, [])
            self.assertTrue((Path(tmp) / "frame_before.png").is_file())
            self.assertTrue((Path(tmp) / "execution_record.json").is_file())

        # 2) full sends & verifies cleanly, writing real before/step/after frames + HTML replay report!
        drv_full = _AtomicMockMacDriver(frontmost_ok=True)
        runner_full = ChunkRunner(
            driver=drv_full, target_app="WeChat", qa_mode=False, enable_jev_gate=False,
            human_authorized_actions=["mode:full"],
        )
        self.assertEqual(runner_full.permission_mode, "full")
        with tempfile.TemporaryDirectory() as tmp:
            ev_dir = Path(tmp)
            with (
                mock.patch.object(sc, "verify_messaging_recipient_header", return_value=(True, "小明")),
                mock.patch.object(sc, "_is_expected_message_visible_in_chat", return_value=True),
            ):
                res_full = sc.run_copilot_loop(
                    runner=runner_full, goal="打开微信给小明发送 测试成功",
                    endpoint="https://example.invalid", stream_lines=True,
                    evidence_dir=ev_dir,
                )
            self.assertEqual(res_full["status"], "PASS")
            self.assertEqual(res_full["permission_mode"], "full")
            self.assertIn(("hotkey", ["enter"]), drv_full.events)
            self.assertTrue((ev_dir / "frame_before.png").is_file())
            self.assertTrue((ev_dir / "frame_after.png").is_file())
            self.assertGreaterEqual(len(res_full["step_trace"]), 2)
            self.assertTrue(all(tr.get("frame_snapshot") for tr in res_full["step_trace"]))
            self.assertTrue(any(a["assertion_id"] == "MSG-SENT-READBACK" and a["passed"] for a in res_full["assertions"]))

            rep_html = hrg.generate_html_replay_report(res_full, ev_dir, ev_dir / "replay_report.html", recipe_title="WeChat Send")
            html_txt = rep_html.read_text(encoding="utf-8")
            self.assertIn("data:image/jpeg;base64,", html_txt)
            self.assertIn("完全权限", html_txt)
            self.assertIn("MSG-SENT-READBACK", html_txt)

    def test_system_op_records_six_clocks_and_qa2_gate_consistency(self) -> None:
        drv = _AtomicMockMacDriver(frontmost_ok=True)
        drv.background_mode = False
        drv.atomic_restore_fallback = False
        runner = ChunkRunner(driver=drv, target_app="Finder", qa_mode=False, enable_jev_gate=False)
        res = runner.execute_steps([ActionStep(step_id="HK-1", action="hotkey", keys=["cmd", "f"], expected_change="none", settle_ms=20)])
        self.assertEqual(res["executed_step_count"], 1)
        tr = res["step_trace"][0]
        self.assertIn("dispatch_ms", tr["clocks_ms"])
        self.assertIn("app_settle_ms", tr["clocks_ms"])
        self.assertGreater(res["six_clocks_ms"]["app_settle_ms"], 0.0)

        # QA-2 gate: non-QA mode with 0 assertions is neutral `na` (not red bad), while strict qa_mode=True stays `bad`!
        gates_non_qa = {g["id"]: g for g in hrg._compute_qa_gates({"status": "PASS", "qa_mode": False, "step_trace": res["step_trace"], "assertions": []})}
        self.assertEqual(gates_non_qa["QA-2"]["state"], "na")
        self.assertTrue(gates_non_qa["QA-2"]["ok"])

        gates_strict_qa = {g["id"]: g for g in hrg._compute_qa_gates({"status": "FAIL", "qa_mode": True, "step_trace": res["step_trace"], "assertions": []})}
        self.assertEqual(gates_strict_qa["QA-2"]["state"], "bad")
        self.assertFalse(gates_strict_qa["QA-2"]["ok"])


class TestV271VoiceDoctorAndToolbar(unittest.TestCase):
    """v2.7.1: Real-time OmniPilotVoice TCC health classification & Doctor UI invariants."""

    def test_classify_voice_health_all_states(self) -> None:
        from live_steer import classify_voice_health

        # 1) Authorized & sleeping -> standby_ready (NEVER denied/OFF!)
        st_ready = classify_voice_health(False, {"ok": True, "auth_status_code": 3, "mic_status_code": 3, "supports_on_device_ane": True})
        self.assertEqual(st_ready["voice_state"], "standby_ready")
        self.assertTrue(st_ready["voice_authorized"])
        self.assertTrue(st_ready["voice_speech_authorized"])
        self.assertTrue(st_ready["voice_mic_authorized"])
        self.assertTrue(st_ready["voice_on_device_ane"])

        # 2) Running -> running (overrides stale codes)
        st_run = classify_voice_health(True, {"ok": True, "auth_status_code": 0, "mic_status_code": 3}, rss_mb=24.6, pid=12345)
        self.assertEqual(st_run["voice_state"], "running")
        self.assertTrue(st_run["voice_authorized"])
        self.assertEqual(st_run["voice_pid"], 12345)
        self.assertEqual(st_run["voice_rss_mb"], 24.6)

        # 3) Speech denied (1 or 2) while mic authorized -> denied_speech
        for sc in (1, 2):
            st_ds = classify_voice_health(False, {"ok": True, "auth_status_code": sc, "mic_status_code": 3})
            self.assertEqual(st_ds["voice_state"], "denied_speech")
            self.assertFalse(st_ds["voice_authorized"])
            self.assertFalse(st_ds["voice_speech_authorized"])
            self.assertTrue(st_ds["voice_mic_authorized"])

        # 4) Mic denied (1 or 2) while speech authorized -> denied_mic
        for mc in (1, 2):
            st_dm = classify_voice_health(False, {"ok": True, "auth_status_code": 3, "mic_status_code": mc})
            self.assertEqual(st_dm["voice_state"], "denied_mic")
            self.assertFalse(st_dm["voice_authorized"])
            self.assertTrue(st_dm["voice_speech_authorized"])
            self.assertFalse(st_dm["voice_mic_authorized"])

        # 5) Both denied -> denied_both
        st_db = classify_voice_health(False, {"ok": True, "auth_status_code": 1, "mic_status_code": 2})
        self.assertEqual(st_db["voice_state"], "denied_both")
        self.assertFalse(st_db["voice_authorized"])

        # 6) Not determined yet (first-time user) -> not_determined
        st_nd = classify_voice_health(False, {"ok": True, "auth_status_code": 0, "mic_status_code": 0})
        self.assertEqual(st_nd["voice_state"], "not_determined")
        self.assertFalse(st_nd["voice_authorized"])

        # 7) Unavailable / non-macOS -> unavailable
        st_un = classify_voice_health(False, {})
        self.assertEqual(st_un["voice_state"], "unavailable")
        self.assertFalse(st_un["voice_authorized"])

    def test_doctor_rpc_attaches_voice_health_fields(self) -> None:
        from unittest import mock
        import omni_daemon as od

        srv = od.OmniWarmDaemon()
        fake_drv = _AtomicMockMacDriver(frontmost_ok=True)
        fake_drv.doctor = lambda: {
            "platform": "macos",
            "ready": True,
            "accessibility_authorized": True,
            "screen_recording_authorized": True,
        }
        fake_vdm = mock.MagicMock()
        fake_vdm.status.return_value = {
            "running": False,
            "voice_state": "standby_ready",
            "voice_authorized": True,
            "voice_speech_authorized": True,
            "voice_mic_authorized": True,
            "voice_speech_code": 3,
            "voice_mic_code": 3,
            "voice_on_device_ane": True,
            "voice_rss_mb": 0.0,
            "voice_pid": None,
        }
        with mock.patch.object(srv, "_get_driver", return_value=fake_drv), mock.patch.object(
            od, "VoiceDaemonManager", return_value=fake_vdm
        ):
            doc = srv.handle_request({"op": "doctor", "platform": "macos"})
        self.assertTrue(doc["ready"])
        self.assertEqual(doc["voice_state"], "standby_ready")
        self.assertTrue(doc["voice_authorized"])
        self.assertTrue(doc["voice_speech_authorized"])
        self.assertTrue(doc["voice_mic_authorized"])
        self.assertFalse(doc["voice_running"])

    def test_desktop_ui_voice_doctor_and_payload_invariants(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        ui_html = (repo_root / "desktop" / "macos" / "ui" / "index.html").read_text(encoding="utf-8")
        # Standby authorized state must render 开启语音 + READY, never 去授权
        self.assertIn('vState === "standby_ready"', ui_html)
        self.assertIn("已授权 (语音识别 ✓ · 麦克风 ✓) · 0% CPU 休眠待机", ui_html)
        self.assertIn('const pane = vState === "denied_mic" ? "mic" : "speech";', ui_html)
        # XSS-safe rendering of doctor details
        self.assertIn("${escapeHtml(r.detail)}", ui_html)
        # No duplicate permission_mode key inside buildRunPayload
        start = ui_html.index("function buildRunPayload")
        end = ui_html.index("};", start)
        payload_block = ui_html[start:end]
        self.assertEqual(payload_block.count("permission_mode:"), 1)

    def test_v281_multi_browser_detection_and_zero_tabbit_lockin(self) -> None:
        from unittest import mock
        import omni_daemon as od

        # Simulate colleague macOS machine with Chrome + Safari and NO Tabbit installed
        def fake_exists(p: str) -> bool:
            return p in ("/Applications/Google Chrome.app", "/Applications/Safari.app")

        with mock.patch("omni_daemon.os.path.exists", side_effect=fake_exists), mock.patch(
            "shutil.which", return_value=None
        ), mock.patch.object(Path, "is_file", return_value=False):
            brs = od.detect_installed_browsers("macos")
        ids = [b["id"] for b in brs]
        self.assertIn("chrome", ids)
        self.assertIn("safari", ids)
        self.assertIn("web", ids)
        self.assertNotIn("tabbit", ids)

        # UI defaults to universal `web` and exposes #browserPopover
        repo_root = Path(__file__).resolve().parents[1]
        ui_html = (repo_root / "desktop" / "macos" / "ui" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="browserPopover"', ui_html)
        self.assertIn('browserEngine: "web"', ui_html)
        self.assertIn('cfg.browser_engine || "web"', ui_html)
        # One console window. The independent desktop orb replaces the mini panel.
        for old in ('id="collapseBtn"', 'id="compactVoiceStrip"', 'id="cVoiceRunBtn"',
                    "setCompact(", "STATE.compact", "updateCompactVoiceCaption"):
            self.assertNotIn(old, ui_html)
        for current in ('id="hideBtn"', 'id="btnInlineDictate"', 'id="chipVoice"',
                        "commitOwnerDictationText(", 'postNative("hide")'):
            self.assertIn(current, ui_html)
        # v2.9.0: BYOKB optional local KB input + pure-skill zero-app bootstrap
        self.assertIn('id="cfgKbDir"', ui_html)
        self.assertTrue((repo_root / "scripts" / "setup_skill.sh").is_file())
        skill_md = (repo_root / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("纯技能模式无需安装", skill_md)
        self.assertIn("setup_skill.sh", skill_md)


class TestV290ByokbRetrieverAndSafety(unittest.TestCase):
    """v2.9.0: Zero-RAM SQLite FTS5 BYOKB retrieval, redaction, and test-vs-prod guardrails."""

    def test_kb_fts5_selects_test_url_redacts_secrets_and_blocks_prod_only(self) -> None:
        from kb_retriever import retrieve_kb_context, sanitize_kb_snippet, should_query_kb

        with tempfile.TemporaryDirectory() as tmpd:
            kb_root = Path(tmpd) / "vault"
            cache_dir = Path(tmpd) / "cache"
            kb_root.mkdir()
            fake_sk = "sk-" + "unittestfakekey1234567890abcdef"
            (kb_root / "ops_envs.md").write_text(
                "# OpsPortal 环境清单\n"
                "- 生产环境地址：https://198.51.100.88/ops（admin/ProdSecret88!）\n"
                "- OpsPortal 测试环境地址：https://198.51.100.107:8443/ops（admin/TopSecretPass99!）\n"
                f"- OpsPortal API_KEY: {fake_sk}\n",
                encoding="utf-8",
            )
            (kb_root / "only_prod.md").write_text(
                "# 客户现网生产门户\n"
                "- 现网生产地址：https://prod-only.corp.invalid/admin\n",
                encoding="utf-8",
            )

            self.assertTrue(should_query_kb("打开浏览器随便访问OpsPortal一个环境并登录", kb_root))
            self.assertFalse(should_query_kb("打开 https://198.51.100.107:8443 登录", kb_root))

            res = retrieve_kb_context(kb_root, "打开浏览器随便访问OpsPortal一个环境", top_k=3, cache_dir=cache_dir)
            self.assertTrue(res["used"])
            # Intranet 192.168.x.x marked 生产环境 MUST be skipped in favor of explicit 测试环境!
            self.assertEqual(res["selected_test_url"], "https://198.51.100.107:8443/ops")
            self.assertGreaterEqual(res["prod_blocked_count"], 1)
            self.assertFalse(res["prod_guard_required"])
            # Credentials MUST be redacted from prompt context & snippets
            self.assertNotIn(fake_sk, res["prompt_context"])
            self.assertNotIn("TopSecretPass99!", res["prompt_context"])
            self.assertNotIn("ProdSecret88!", res["prompt_context"])
            self.assertIn("***REDACTED", res["prompt_context"])

            # Prod-only query MUST set prod_guard_required=True and NEVER auto-select prod URL
            res_prod = retrieve_kb_context(kb_root, "访问客户现网生产门户", top_k=2, cache_dir=cache_dir)
            self.assertTrue(res_prod["used"])
            self.assertEqual(res_prod["selected_test_url"], "")
            self.assertTrue(res_prod["prod_guard_required"])

            # Direct sanitizer check
            cleaned = sanitize_kb_snippet("Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.abc.def\n密码：MySecret123")
            self.assertNotIn("eyJhbGci", cleaned)
            self.assertNotIn("MySecret123", cleaned)

    def test_copilot_loop_pauses_on_prod_only_kb_hit(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmpd:
            kb_root = Path(tmpd) / "vault"
            kb_root.mkdir()
            (kb_root / "prod_portal.md").write_text(
                "# 现网生产环境入口\n- 生产环境：https://prod-portal.corp.invalid/login\n",
                encoding="utf-8",
            )
            drv = _AtomicMockMacDriver(frontmost_ok=True)
            runner = ChunkRunner(driver=drv, target_app="Safari", qa_mode=False, enable_jev_gate=False, permission_mode="standard")
            with mock.patch.object(sc, "resolve_api_key_from_env_or_zshrc", return_value="dummy-test-key"):
                res = sc.run_copilot_loop(
                    runner=runner,
                    goal="打开浏览器访问现网生产环境入口",
                    endpoint="http://127.0.0.1:19999/v1",
                    model="mock-vlm",
                    max_rounds=1,
                    stream_lines=True,
                    kb_dir=str(kb_root),
                )
            self.assertEqual(res["status"], "REVIEW")
            self.assertIn("kb_prod_guard_required", res["verdict_reason"])
            self.assertEqual(res["rounds_executed"], 0)


class TestV291MacOSTahoeHostCaptureBridge(unittest.TestCase):
    def test_host_bridge_rescues_tahoe_child_python_tcc_split(self) -> None:
        import base64
        import io
        import json
        import json
        import os
        import socket
        import threading
        from unittest import mock
        from PIL import Image
        from drivers import macos_driver as md

        if not md.HAS_QUARTZ or md.Quartz is None:
            self.skipTest("Quartz required for macOS host capture bridge unit test")

        # Build a real in-memory PNG returned by the mock OmniPilot.app ScreenCaptureKit bridge
        png_buf = io.BytesIO()
        Image.new("RGBA", (160, 120), (24, 144, 255, 255)).save(png_buf, format="PNG")
        png_b64 = base64.b64encode(png_buf.getvalue()).decode("ascii")

        sock_path = f"/tmp/omni_test_host_bridge_{os.getpid()}.sock"
        if os.path.exists(sock_path):
            os.unlink(sock_path)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(sock_path)
        srv.listen(8)
        srv.settimeout(0.5)
        stop_ev = threading.Event()

        def _serve() -> None:
            while not stop_ev.is_set():
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                try:
                    data = conn.recv(8192).decode("utf-8", errors="ignore").strip()
                    req = json.loads(data.splitlines()[0]) if data else {}
                    op = req.get("op")
                    if op == "ping":
                        resp = {"ok": True, "app_pid": 99999, "app_ax": False, "app_scr": True, "sck_available": True}
                    elif op == "list-windows":
                        resp = {
                            "ok": True,
                            "windows": [
                                {
                                    "wid": 4242,
                                    "pid": 12345,
                                    "layer": 0,
                                    "alpha": 1.0,
                                    "app": "WeChat",
                                    "title": "微信",
                                    "x": 100.0,
                                    "y": 80.0,
                                    "w": 800.0,
                                    "h": 600.0,
                                }
                            ],
                        }
                    elif op == "capture":
                        resp = {"ok": True, "engine": "sck", "width": 160, "height": 120, "png_b64": png_b64}
                    else:
                        resp = {"ok": False, "error": "unknown"}
                    conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
                finally:
                    conn.close()

        th = threading.Thread(target=_serve, daemon=True)
        th.start()
        try:
            drv = md.MacOSDriver(privacy_guard=True)
            with mock.patch.dict(os.environ, {"OMNI_HOST_CAPTURE_SOCK": sock_path}), \
                 mock.patch.object(md.Quartz, "CGSessionCopyCurrentDictionary", return_value={"CGSSessionScreenIsLocked": False}), \
                 mock.patch.object(md.Quartz, "CGPreflightScreenCaptureAccess", return_value=False), \
                 mock.patch.object(md.Quartz, "CGWindowListCreateImage", return_value=None), \
                 mock.patch.object(md.AX, "AXIsProcessTrusted", return_value=True):
                doc = drv.doctor()
                self.assertTrue(doc["screen_recording_authorized"])
                self.assertTrue(doc["host_bridge_active"])
                self.assertEqual(doc["screen_capture_mode"], "host_app_sck_bridge")
                self.assertTrue(doc["ready"])

                wins = drv.list_windows()
                self.assertEqual(len(wins), 1)
                self.assertEqual(wins[0].app_name, "WeChat")
                self.assertEqual(wins[0].title, "微信")

                pkt = drv.capture_frame(app_name="WeChat")
                self.assertGreater(len(pkt.image_bytes), 200)
                self.assertGreater(pkt.frame_w, 0)
                self.assertGreater(pkt.frame_h, 0)
                self.assertEqual(pkt.logical_w, 800.0)
                self.assertEqual(pkt.logical_h, 600.0)
        finally:
            stop_ev.set()
            srv.close()
            th.join(timeout=2.0)
            if os.path.exists(sock_path):
                os.unlink(sock_path)

    def test_native_app_source_contains_sck_bridge_and_usage_descriptions(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        objc = (repo_root / "desktop/macos/OmniPilotBar.m").read_text(encoding="utf-8")
        build_sh = (repo_root / "scripts/build_macos_app.sh").read_text(encoding="utf-8")
        self.assertIn("SCScreenshotManager", objc)
        self.assertIn("startHostCaptureBridge", objc)
        self.assertIn("OMNI_HOST_CAPTURE_SOCK", objc)
        self.assertIn("-weak_framework ScreenCaptureKit", build_sh)
        self.assertIn("NSScreenCaptureUsageDescription", build_sh)
        self.assertIn("NSAccessibilityUsageDescription", build_sh)


class TestV300BrowserAndFormReinforcement(unittest.TestCase):
    def test_generic_browser_intent_prefers_running_chromium_over_ide_and_safari(self) -> None:
        import omni_daemon as od
        from protocol import WindowMeta

        class _FakeDrv:
            def list_windows(self):
                return [
                    WindowMeta("1", 100, "Antigravity", "Antigravity", (0, 0, 1440, 900), True, False),
                    WindowMeta("2", 101, "Safari浏览器", "Safari", (0, 0, 1440, 900), False, False),
                    WindowMeta("3", 102, "页问浏览器", "安全运行管理中心", (0, 0, 1440, 900), False, False),
                ]

        picked = od._infer_daemon_target_app("打开浏览器随便访问OpsPortal一个环境吧，账号admin，登录进去", _FakeDrv())
        self.assertEqual(picked, "页问浏览器")

    def test_macos_alias_groups_include_localized_tabbit_and_safari(self) -> None:
        from drivers.macos_driver import expand_macos_app_aliases

        tabbit_al = expand_macos_app_aliases("Tabbit Browser")
        self.assertIn("页问浏览器", tabbit_al)
        safari_al = expand_macos_app_aliases("Safari")
        self.assertIn("safari浏览器", safari_al)

    def test_browser_paste_text_with_selector_auto_clears_before_typing(self) -> None:
        from protocol import ActionStep, FramePacket, PointerAndWindowState, WindowMeta

        class _BrowserPasteMockDriver:
            platform_name = "macos"
            background_mode = False
            background_target_app = "页问浏览器"
            atomic_restore_fallback = False
            strict_background = False

            def __init__(self) -> None:
                self.calls: list[tuple[str, object]] = []
                self._tick = 0

            def verify_frontmost_matches(self, app_name=None):
                return True, "页问浏览器"

            def focus_app(self, app_name=None):
                self.calls.append(("focus", app_name))

            def read_pointer_and_active_window(self):
                return PointerAndWindowState(200.0, 200.0, 102, "页问浏览器", "登录", False, 5.0)

            def check_human_takeover(self):
                return False, ""

            def reset_takeover_baseline(self):
                pass

            def list_windows(self):
                return [WindowMeta("3", 102, "页问浏览器", "登录", (0, 0, 1280, 800), True, False)]

            def dump_ui_tree(self, app_name=None, max_nodes=120):
                return []

            def capture_frame(self, app_name=None, max_long_edge=None):
                import io
                from PIL import Image
                self._tick += 1
                buf = io.BytesIO()
                Image.new("RGB", (120, 80), (20 + self._tick * 15, 40, 60)).save(buf, format="JPEG")
                return FramePacket(
                    image_bytes=buf.getvalue(), mime_type="image/jpeg",
                    frame_w=120, frame_h=80, logical_origin_x=0.0, logical_origin_y=0.0,
                    logical_w=1280.0, logical_h=800.0, scale_factor=1.0,
                    dhash64=self._tick * 0x1111111111111111, timestamp_ms=self._tick * 100,
                )

            def inject_click(self, lx, ly, button="left", click_count=1):
                self.calls.append(("click", (round(lx, 1), round(ly, 1))))

            def send_hotkey(self, keys):
                self.calls.append(("hotkey", list(keys)))

            def paste_unicode_text(self, text, settle_ms=95):
                self.calls.append(("paste", text))

        drv = _BrowserPasteMockDriver()
        runner = ChunkRunner(driver=drv, target_app="页问浏览器", qa_mode=False, enable_jev_gate=False, permission_mode="full")
        step = ActionStep(
            step_id="T-PASTE-1",
            action="paste_text",
            selector={"norm_1000": [500, 500]},
            text="admin",
            expected_change="micro",
        )
        res = runner.execute_steps([step], assertions=[])
        self.assertEqual(res["executed_step_count"], 1)
        # MUST auto-run Cmd+A and Backspace before pasting into browser input to prevent duplicate text!
        self.assertIn(("hotkey", ["cmd", "a"]), drv.calls)
        self.assertIn(("hotkey", ["backspace"]), drv.calls)
        self.assertIn(("paste", "admin"), drv.calls)
        idx_a = drv.calls.index(("hotkey", ["cmd", "a"]))
        idx_bs = drv.calls.index(("hotkey", ["backspace"]))
        idx_p = drv.calls.index(("paste", "admin"))
        self.assertLess(idx_a, idx_bs)
        self.assertLess(idx_bs, idx_p)

    def test_shared_history_persists_and_deduplicates_cli_and_app_runs(self) -> None:
        from unittest import mock
        import omni_daemon as od

        with tempfile.TemporaryDirectory() as tmpd:
            hist_p = Path(tmpd) / "history.json"
            with mock.patch.object(od, "shared_history_path", return_value=hist_p):
                od.append_shared_history(
                    title="打开浏览器登录 OpsPortal",
                    platform="macos",
                    status="PASS",
                    reason="登录成功",
                    duration_ms=12345.6,
                    report_path="file:///tmp/rep_1/replay_report.html",
                    time_str="11:04:49",
                )
                # Duplicate with same report_path (stripped of file://) must dedup instead of doubling!
                od.append_shared_history(
                    title="打开浏览器登录 OpsPortal",
                    platform="macos",
                    status="PASS",
                    reason="登录成功",
                    duration_ms=12345.6,
                    report_path="/tmp/rep_1/replay_report.html",
                    time_str="11:04:50",
                )
                items = od.load_shared_history(limit=10)
                self.assertEqual(len(items), 1)
                self.assertEqual(items[0]["report_path"], "/tmp/rep_1/replay_report.html")
                self.assertEqual(items[0]["status"], "PASS")

    def test_wechat_dropdown_ocr_typo_never_clicks_chat_history_row(self) -> None:
        from unittest import mock
        from protocol import FramePacket, OCRBox

        # Exact reproduction of real Apple Vision OCR typos on tiny light-gray WeChat dropdown headers:
        # '最常使用'->'最茶使用', '群聊'->'群翱', '聊天记录'->'扇天记录'
        boxes = [
            OCRBox("最茶使用", (230.0, 128.0, 50.0, 12.0), 0.8),
            OCRBox("测试联系人", (265.0, 174.0, 50.0, 16.0), 0.99),  # TRUE top contact!
            OCRBox("联系人", (230.0, 224.0, 42.0, 12.0), 0.95),
            OCRBox("北京 测试联系人", (270.0, 268.0, 90.0, 16.0), 0.95),
            OCRBox("群翱", (230.0, 320.0, 32.0, 12.0), 0.7),
            OCRBox("包含：测试联系人", (270.0, 378.0, 90.0, 12.0), 0.9),
            OCRBox("扇天记录", (230.0, 578.0, 50.0, 12.0), 0.7),
            OCRBox("测试联系人", (265.0, 613.0, 50.0, 16.0), 0.99),  # FORBIDDEN chat-history row!
            OCRBox("11:17", (490.0, 613.0, 40.0, 12.0), 0.95),
            OCRBox("共15条相关记录", (270.0, 655.0, 110.0, 12.0), 0.9),
        ]
        fp = FramePacket(
            image_bytes=b"fake", mime_type="image/jpeg",
            frame_w=1280, frame_h=824,
            logical_origin_x=149.0, logical_origin_y=74.0,
            logical_w=1596.0, logical_h=1028.0,
            scale_factor=2.0, dhash64=1, timestamp_ms=1,
        )
        dummy_runner = mock.MagicMock()
        dummy_runner.target_app = "WeChat"
        with mock.patch.object(sc, "extract_ocr_boxes_from_frame", return_value=boxes):
            pt = sc.resolve_messaging_dropdown_contact_point(dummy_runner, fp, "测试联系人")
        self.assertIsNotNone(pt)
        # MUST select y≈182 (top contact under 最常使用), NEVER y≈621 (聊天记录)!
        self.assertLess(pt[1], 220.0)


class TestV310JarvisCoreAndBrain(unittest.TestCase):
    def test_extract_jarvis_wake_and_homophones(self) -> None:
        import jarvis_brain as jb

        woke, bare, rest = jb.extract_jarvis_wake("贾维斯")
        self.assertTrue(woke)
        self.assertTrue(bare)
        self.assertEqual(rest, "")

        woke2, bare2, rest2 = jb.extract_jarvis_wake("家维斯，看看我屏幕上这个Postgres报错怎么回事")
        self.assertTrue(woke2)
        self.assertFalse(bare2)
        self.assertEqual(rest2, "看看我屏幕上这个Postgres报错怎么回事")

        woke3, bare3, rest3 = jb.extract_jarvis_wake("Hey Jarvis, open WeChat")
        self.assertTrue(woke3)
        self.assertFalse(bare3)
        self.assertEqual(rest3, "open WeChat")

        woke4, bare4, rest4 = jb.extract_jarvis_wake("今天下午两点开会")
        self.assertFalse(woke4)
        self.assertFalse(bare4)
        self.assertEqual(rest4, "今天下午两点开会")

    def test_classify_jarvis_intent_and_multiturn_resolution(self) -> None:
        import jarvis_brain as jb

        self.assertEqual(jb.classify_jarvis_intent("")[0], "BARE_WAKE")
        self.assertEqual(jb.classify_jarvis_intent("停下")[0], "ABORT")
        self.assertEqual(jb.classify_jarvis_intent("看看我当前屏幕上的报错怎么修")[0], "SCREEN_QA")
        self.assertEqual(jb.classify_jarvis_intent("OpsPortal 测试环境有哪些地址")[0], "KB_QA")
        self.assertEqual(jb.classify_jarvis_intent("为我介绍一下CRM产品")[0], "KB_QA")
        self.assertEqual(jb.classify_jarvis_intent("今天状态怎么样")[0], "CHAT")

        route_c, meta_c = jb.classify_jarvis_intent("给小王发个消息")
        self.assertEqual(route_c, "CLARIFY")
        self.assertEqual(meta_c.get("pending_recipient"), "小王")

        route_follow, meta_follow = jb.classify_jarvis_intent("下班一起吃饭", {"pending_recipient": "小王"})
        self.assertEqual(route_follow, "ACT")
        self.assertIn("打开微信给小王发送 下班一起吃饭", meta_follow.get("resolved_goal", ""))

        route_pron, meta_pron = jb.classify_jarvis_intent(
            "把刚才那个地址发给小王",
            {"last_url": "https://198.51.100.98/#/login"},
        )
        self.assertEqual(route_pron, "ACT")
        self.assertIn("https://198.51.100.98/#/login", meta_pron.get("resolved_goal", ""))

    def test_jarvis_tts_cleaning_and_sentence_splitting(self) -> None:
        import jarvis_tts as jt

        raw = "请看 [测试报告](https://example.com/r) 和 ```python\nprint(1)\n```。第一句已就绪！第二句继续播报。"
        cleaned = jt.clean_text_for_speech(raw)
        self.assertNotIn("```", cleaned)
        self.assertNotIn("https://", cleaned)
        self.assertIn("测试报告", cleaned)
        sents = jt.split_speech_sentences("这是一段测试文本。我们验证首句流式切分效果！并且保证每句长度合适，听感自然流畅，不会一口气太长导致延迟过大。")
        self.assertGreaterEqual(len(sents), 2)

    def test_run_jarvis_turn_screen_qa_and_clarify_flow(self) -> None:
        import json
        from unittest import mock
        import jarvis_brain as jb
        from protocol import FramePacket

        with tempfile.TemporaryDirectory() as td:
            st_p = Path(td) / "jarvis_state.json"
            mem_p = Path(td) / "jarvis_memory.json"

            # 1. Bare wake -> immediate listening reply, zero LLM call
            r1 = jb.run_jarvis_turn(
                utterance="贾维斯",
                endpoint="https://example.invalid/v1",
                model="test-vlm",
                api_key="dummy",
                speak=False,
                hud_state_path=st_p,
                memory_path=mem_p,
            )
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["route"], "BARE_WAKE")
            self.assertTrue(r1["keep_listening"])
            self.assertEqual(json.loads(st_p.read_text(encoding="utf-8"))["state"], "listening")

            # 2. SCREEN_QA -> captures frame with ZERO desktop actuation
            fake_fp = FramePacket(
                image_bytes=b"\xff\xd8\xff\xe0FAKEJPEG",
                mime_type="image/jpeg",
                frame_w=640, frame_h=360,
                logical_origin_x=0.0, logical_origin_y=0.0,
                logical_w=640.0, logical_h=360.0,
                scale_factor=1.0, dhash64=123, timestamp_ms=1,
            )
            action_spy = mock.MagicMock()
            with mock.patch.object(jb, "_call_jarvis_llm", return_value="当前页面显示数据库连接池已满。") as llm_mock:
                r2 = jb.run_jarvis_turn(
                    utterance="贾维斯，看看当前屏幕报错什么意思",
                    endpoint="https://example.invalid/v1",
                    model="test-vlm",
                    api_key="dummy",
                    capture_screen_fn=lambda: fake_fp,
                    execute_action_fn=action_spy,
                    speak=False,
                    hud_state_path=st_p,
                    memory_path=mem_p,
                )
            self.assertTrue(r2["ok"])
            self.assertEqual(r2["route"], "SCREEN_QA")
            self.assertTrue(r2["used_screen_vision"])
            action_spy.assert_not_called()
            self.assertEqual(llm_mock.call_args.kwargs["image_bytes"], fake_fp.image_bytes)

            # 3. CLARIFY -> follow-up ACT
            r3 = jb.run_jarvis_turn(
                utterance="给同事甲发消息",
                endpoint="https://example.invalid/v1",
                model="test-vlm",
                api_key="dummy",
                speak=False,
                hud_state_path=st_p,
                memory_path=mem_p,
            )
            self.assertEqual(r3["route"], "CLARIFY")
            self.assertTrue(r3["keep_listening"])

            captured_goals = []
            r4 = jb.run_jarvis_turn(
                utterance="会议推迟十分钟",
                endpoint="https://example.invalid/v1",
                model="test-vlm",
                api_key="dummy",
                execute_action_fn=lambda g: (captured_goals.append(g) or {"ok": True, "status": "PASS", "verdict_reason": "已发送"}),
                speak=False,
                hud_state_path=st_p,
                memory_path=mem_p,
            )
            self.assertEqual(r4["route"], "ACT")
            self.assertEqual(r4["status"], "PASS")
            self.assertEqual(captured_goals, ["打开微信给同事甲发送 会议推迟十分钟"])

            # 4. CLARIFY -> ABORT clears pending_recipient cleanly
            jb.run_jarvis_turn(
                utterance="给同事乙发消息",
                endpoint="https://example.invalid/v1",
                model="test-vlm",
                api_key="dummy",
                speak=False,
                hud_state_path=st_p,
                memory_path=mem_p,
            )
            r_abort = jb.run_jarvis_turn(
                utterance="算了",
                endpoint="https://example.invalid/v1",
                model="test-vlm",
                api_key="dummy",
                speak=False,
                hud_state_path=st_p,
                memory_path=mem_p,
            )
            self.assertEqual(r_abort["route"], "ABORT")
            self.assertEqual(jb.load_jarvis_memory(mem_p).get("pending_recipient"), "")

    def test_jarvis_hud_sources_are_frameless_and_portable(self) -> None:
        root = Path(__file__).resolve().parent.parent
        m_src = (root / "desktop" / "macos" / "OmniJarvisHUD.m").read_text(encoding="utf-8")
        html_src = (root / "desktop" / "macos" / "ui" / "jarvis_orb.html").read_text(encoding="utf-8")

        self.assertIn("drawsBackground", m_src)
        self.assertIn("NSApplicationActivationPolicyAccessory", m_src)
        self.assertIn("RegisterEventHotKey", m_src)
        self.assertIn("NSStatusBar", m_src)
        self.assertIn("ensureDaemonRunning", m_src)
        self.assertIn("isLikelyEchoOfJarvis", m_src)
        self.assertIn("wakeLatched", m_src)
        self.assertIn("commitVoiceCommand", m_src)
        self.assertIn("pendingCmdChangeTs", m_src)
        self.assertIn("jarvis-turn", m_src)
        self.assertIn("jarvis-stop", m_src)
        self.assertNotIn("AI实验室", m_src)
        self.assertNotIn("pythonProject", m_src)

        self.assertIn("background: transparent !important", html_src)
        self.assertIn("optical-lens", html_src)
        self.assertIn("photon-tether", html_src)
        self.assertIn('gradientUnits="userSpaceOnUse"', html_src)
        self.assertIn("data-surface", html_src)
        self.assertIn("isComposing", html_src)
        self.assertIn("hybrid", html_src)

    def test_v320_instant_cached_voice_cue_and_json_echo_lock(self) -> None:
        import json
        import threading
        from unittest import mock
        import jarvis_tts as jt

        with tempfile.TemporaryDirectory() as td:
            lock_p = Path(td) / "jarvis_speaking.lock"
            cache_dir = Path(td) / "tts_cache"
            sp = jt.JarvisSpeaker(voice="zh-CN-YunjianNeural", lock_path=lock_p)
            with mock.patch.object(jt, "TTS_CACHE_DIR", cache_dir):
                cue_p = sp._cue_cache_path("wake")
                cue_p.parent.mkdir(parents=True, exist_ok=True)
                cue_p.write_bytes(b"ID3" + b"\x00" * 512)

                done_ev = threading.Event()
                captured_lock_payload = {}

                def _fake_play(mp3_path: Path, my_gen: int) -> bool:
                    if lock_p.exists():
                        captured_lock_payload.update(json.loads(lock_p.read_text(encoding="utf-8")))
                    return True

                with mock.patch.object(sp, "_play_audio_file", side_effect=_fake_play) as play_mock:
                    ok = sp.speak_cue_async("wake", on_done=lambda _ok: done_ev.set())
                    self.assertTrue(ok)
                    self.assertTrue(done_ev.wait(timeout=2.0))
                    play_mock.assert_called_once()

                self.assertEqual(captured_lock_payload.get("text"), jt.INSTANT_CUES["wake"])
                self.assertFalse(lock_p.exists())

    def test_v330_voiceprint_dsp_enrollment_and_guard_logic(self) -> None:
        import math
        import json
        import os
        import struct
        import wave
        from unittest import mock
        import voiceprint_guard as vg

        def _write_test_wav(path: Path, freq_hz: float, dur_sec: float = 0.8, sr: int = 16000) -> None:
            n = int(sr * dur_sec)
            samples = [int(14000 * math.sin(2.0 * math.pi * freq_hz * i / sr)) for i in range(n)]
            with wave.open(str(path), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(sr)
                wf.writeframes(struct.pack(f"<{n}h", *samples))

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            prof_p = td_p / "owner_voiceprint.json"
            w1, w2, w3 = td_p / "o1.wav", td_p / "o2.wav", td_p / "stranger.wav"
            _write_test_wav(w1, 220.0)
            _write_test_wav(w2, 225.0)
            _write_test_wav(w3, 540.0)

            # Pure-numpy DSP fbank + full enroll/verify/mode/disable/clear pipeline (works in CI without ONNX download)
            if vg.HAS_NUMPY:
                import numpy as np
                pcm, sr = vg.read_wav_mono_16k(w1)
                self.assertEqual(sr, 16000)
                self.assertGreater(len(pcm), 8000)
                fb = vg.compute_kaldi_fbank80(pcm, sample_rate=sr)
                self.assertEqual(fb.ndim, 2)
                self.assertEqual(fb.shape[1], 80)
                self.assertGreater(fb.shape[0], 30)

                owner_vec = np.zeros(192, dtype=np.float32)
                owner_vec[0] = 1.0
                owner_probe_vec = np.zeros(192, dtype=np.float32)
                owner_probe_vec[0] = 0.95
                owner_probe_vec[1] = 0.31225
                stranger_vec = np.zeros(192, dtype=np.float32)
                stranger_vec[0] = 0.25
                stranger_vec[1] = 0.96825

                def _fake_extract(wav_p: Path, model_path=None):
                    nm = Path(wav_p).name
                    if nm == "stranger.wav":
                        return stranger_vec.copy(), {"latency_ms": 8.2}
                    if nm == "o2.wav":
                        return owner_probe_vec.copy(), {"latency_ms": 7.9}
                    return owner_vec.copy(), {"latency_ms": 8.0}

                dummy_model = td_p / "dummy.onnx"
                dummy_model.write_bytes(b"0" * 16)
                with (
                    mock.patch.object(vg, "HAS_ORT", True),
                    mock.patch.object(vg, "ensure_voiceprint_model", return_value=dummy_model),
                    mock.patch.object(vg, "extract_embedding_from_wav", side_effect=_fake_extract),
                ):
                    enr = vg.enroll_owner_from_wavs([w1, w2], owner_name="tester", mode="standard", profile_path=prof_p)
                    self.assertTrue(enr["ok"])
                    self.assertEqual(enr["sample_count"], 2)
                    self.assertAlmostEqual(enr["threshold"], 0.64, places=2)
                    self.assertTrue(prof_p.exists())
                    if os.name == "posix":
                        self.assertEqual(prof_p.stat().st_mode & 0o777, 0o600)

                    v_owner = vg.verify_wav_against_owner(w2, profile_path=prof_p)
                    self.assertTrue(v_owner["verified"])
                    self.assertGreater(v_owner["score"], 0.90)

                    v_stranger = vg.verify_wav_against_owner(w3, profile_path=prof_p)
                    self.assertFalse(v_stranger["verified"])
                    self.assertLess(v_stranger["score"], 0.64)
                    self.assertEqual(v_stranger["reason"], "stranger_voice_rejected")

                    cfg_strict = vg.set_voiceprint_preferences(mode="strict", profile_path=prof_p)
                    self.assertTrue(cfg_strict["ok"])
                    self.assertAlmostEqual(cfg_strict["threshold"], 0.68, places=2)

                    cfg_off = vg.set_voiceprint_preferences(enabled=False, profile_path=prof_p)
                    self.assertTrue(cfg_off["ok"])
                    self.assertFalse(cfg_off["enabled"])
                    v_bypass = vg.verify_wav_against_owner(w3, profile_path=prof_p)
                    self.assertTrue(v_bypass["verified"])
                    self.assertEqual(v_bypass["reason"], "voiceprint_disabled")

                    clr = vg.clear_owner_voiceprint(profile_path=prof_p)
                    self.assertTrue(clr["ok"])
                    self.assertFalse(prof_p.exists())
            else:
                self.assertAlmostEqual(vg.cosine_similarity([1.0, 0.0], [1.0, 0.0]), 1.0, places=4)
                self.assertAlmostEqual(vg.cosine_similarity([1.0, 0.0], [0.0, 1.0]), 0.0, places=4)

    def test_v330_voice_isolation_ptt_and_voiceprint_sources(self) -> None:
        root = Path(__file__).resolve().parent.parent
        vd_src = (root / "scripts" / "omni_voice_daemon.m").read_text(encoding="utf-8")
        hud_src = (root / "desktop" / "macos" / "OmniJarvisHUD.m").read_text(encoding="utf-8")
        html_src = (root / "desktop" / "macos" / "ui" / "jarvis_orb.html").read_text(encoding="utf-8")
        dm_src = (root / "scripts" / "omni_daemon.py").read_text(encoding="utf-8")

        self.assertIn("setVoiceProcessingEnabled:YES", vd_src)
        self.assertIn("cloneMonoPCMBuffer", vd_src)
        self.assertIn("adaptiveNoiseFloor", vd_src)
        self.assertIn("writeWav16kAtomically", vd_src)
        self.assertIn("ptt_active.lock", vd_src)
        idx_src = (root / "desktop" / "macos" / "ui" / "index.html").read_text(encoding="utf-8")
        self.assertIn("chipVp", idx_src)
        self.assertIn("omniVpAction", idx_src)

        self.assertIn("CGEventSourceKeyState", hud_src)
        self.assertIn("kVK_RightOption", hud_src)
        self.assertIn("voiceprint-enroll", hud_src)
        self.assertIn("SPEAKER_REJECTED", hud_src)
        self.assertIn("ptt_active.lock", hud_src)
        self.assertNotIn("AI实验室", hud_src)
        self.assertNotIn("pythonProject", hud_src)

        self.assertIn("vpBadge", html_src)
        self.assertIn("enrollStrip", html_src)
        self.assertIn("onPttState", html_src)
        self.assertIn("onEnrollProgress", html_src)

        self.assertIn("voiceprint-status", dm_src)
        self.assertIn("voiceprint-enroll", dm_src)
        self.assertIn("SPEAKER_REJECTED", dm_src)
        self.assertNotIn("capture_frame(target_app=", dm_src)
        self.assertIn("NSWorkspaceDidActivateApplicationNotification", hud_src)
        self.assertIn("onWorkspaceAppActivated", hud_src)

    def test_v340_proactive_sentinel_ledger_audio_and_voiceprint_ema(self) -> None:
        import math
        import json
        import os
        import struct
        import time
        import wave
        from unittest import mock
        import jarvis_brain as jb
        import proactive_sentinel as ps
        import sys_audio_buffer as sab
        import task_ledger as tl
        import voiceprint_guard as vg

        # 1. Watch intent parsing & deterministic evaluation (text / negate / change / Jev confirm)
        sp_dep = ps.parse_watch_intent_zh("部署完成时叫我")
        self.assertEqual(sp_dep["mode"], "text")
        self.assertTrue(sp_dep["confirm_with_jev"])
        self.assertTrue(len(sp_dep["keywords"]) >= 3)

        w_rule = {
            "mode": "text",
            "condition": "部署完成时叫我",
            "keywords": ["Completed", "部署成功"],
            "negate": False,
            "confirm_with_jev": True,
            "baseline_dhash": 0x1111,
        }
        r_fp = ps.evaluate_watch_against_observation(
            w_rule,
            dhash64=0x2222,
            ocr_text="step Completed 1/3 still deploying",
            jev_fn=lambda **_kw: {"used_jev": True, "condition_met": 0.08, "still_in_progress": 0.91, "triggered": False},
        )
        self.assertFalse(r_fp["triggered"])
        self.assertEqual(r_fp["reason"], "jev_suppressed_false_positive")

        r_tp = ps.evaluate_watch_against_observation(
            w_rule,
            dhash64=0x2222,
            ocr_text="deployment rolled out Status: Completed",
            jev_fn=lambda **_kw: {"used_jev": True, "condition_met": 0.92, "still_in_progress": 0.02, "triggered": True},
        )
        self.assertTrue(r_tp["triggered"])
        self.assertEqual(r_tp["reason"], "jev_semantic_confirmed")

        # 2. Task ledger durability & summary
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            lg_p = td_p / "ledger.json"
            tid = tl.record_task_start("发送验收消息", kind="ACT", target_app="WeChat", ledger_path=lg_p)
            tl.record_task_progress(tid, last_step="定位输入框", ledger_path=lg_p)
            self.assertIn("当前正在执行", tl.format_ledger_summary_zh(ledger_path=lg_p))
            tl.record_task_finish(tid, status="PASS", summary="已成功发送", duration_ms=1250.0, ledger_path=lg_p)
            summ = tl.format_ledger_summary_zh(active_watches=[{"description": "CI跑绿"}], ledger_path=lg_p)
            self.assertIn("已完成", summ)
            self.assertIn("1 条盯屏哨兵", summ)

            # 3. System audio rolling transcript formatting & old-line pruning
            sa_p = td_p / "sys_audio.jsonl"
            now_ms = int(time.time() * 1000)
            sa_p.write_text(
                f'{{"ts_ms":{now_ms - 900000},"text":"很旧的内容应被剪掉"}}\n'
                f'{{"ts_ms":{now_ms - 15000},"text":"测试环境地址是十点四十端口八零八零"}}\n',
                encoding="utf-8",
            )
            ctx_txt = sab.format_sys_audio_context(minutes=5.0, transcript_path=sa_p)
            self.assertNotIn("很旧的内容", ctx_txt)
            self.assertIn("十点四十", ctx_txt)

            # 4. Self-evolving voiceprint EMA + immutable anchor anti-drift guard
            if vg.HAS_NUMPY:
                import numpy as np
                prof_p = td_p / "vp_ema.json"
                w_a = td_p / "a.wav"
                w_b = td_p / "b.wav"
                for wp in (w_a, w_b):
                    with wave.open(str(wp), "wb") as wf:
                        wf.setnchannels(1)
                        wf.setsampwidth(2)
                        wf.setframerate(16000)
                        wf.writeframes(struct.pack("<16000h", *[int(12000 * math.sin(2 * math.pi * 240 * i / 16000)) for i in range(16000)]))

                anchor = np.zeros(192, dtype=np.float32)
                anchor[0] = 1.0
                probe_hi = np.zeros(192, dtype=np.float32)
                probe_hi[0] = 0.90
                probe_hi[1] = math.sqrt(1.0 - 0.90 * 0.90)  # cos=0.90 >= 0.74 -> adapts!
                dummy_m = td_p / "m.onnx"
                dummy_m.write_bytes(b"0" * 16)

                def _ex(wp: Path, model_path=None):
                    return (probe_hi.copy() if Path(wp).name == "b.wav" else anchor.copy()), {"latency_ms": 9.0, "active_sec": 1.1}

                with (
                    mock.patch.object(vg, "HAS_ORT", True),
                    mock.patch.object(vg, "ensure_voiceprint_model", return_value=dummy_m),
                    mock.patch.object(vg, "extract_embedding_from_wav", side_effect=_ex),
                ):
                    enr = vg.enroll_owner_from_wavs([w_a, w_a], profile_path=prof_p)
                    self.assertTrue(enr["ok"])
                    v1 = vg.verify_wav_against_owner(w_b, profile_path=prof_p, min_adapt_interval_sec=0.0)
                    self.assertTrue(v1["verified"])
                    self.assertTrue(v1["adapted"])
                    self.assertEqual(v1["adapt_count"], 1)
                    # Rate-limit blocks immediate second adaptation
                    v2 = vg.verify_wav_against_owner(w_b, profile_path=prof_p, min_adapt_interval_sec=300.0)
                    self.assertTrue(v2["verified"])
                    self.assertFalse(v2["adapted"])

            # 5. All 6 new L0 Jarvis routes + butler persona persistence
            self.assertEqual(jb.classify_jarvis_intent("部署完成时叫我")[0], "WATCH_CREATE")
            self.assertEqual(jb.classify_jarvis_intent("查看当前盯屏")[0], "WATCH_LIST")
            self.assertEqual(jb.classify_jarvis_intent("取消全部盯屏")[0], "WATCH_CANCEL")
            self.assertEqual(jb.classify_jarvis_intent("刚才会议里对方说了什么")[0], "AUDIO_QA")
            self.assertEqual(jb.classify_jarvis_intent("刚才那个任务跑到哪了")[0], "LEDGER_QA")
            self.assertEqual(jb.classify_jarvis_intent("真屏安全演练一下")[0], "DRY_RUN")
            pp = td_p / "persona.json"
            jb.save_jarvis_persona("butler", persona_path=pp)
            self.assertEqual(jb.load_jarvis_persona(persona_path=pp), "butler")

        # 6. Source structural invariants for v3.4.0 HUD, Main Console & System Audio tap
        root = Path(__file__).resolve().parent.parent
        self.assertIn("capturesAudio = YES", (root / "scripts" / "omni_sysaudio_tap.m").read_text(encoding="utf-8"))
        hud_src = (root / "desktop" / "macos" / "OmniJarvisHUD.m").read_text(encoding="utf-8")
        self.assertIn("prewarm-screen", hud_src)
        self.assertIn("menuDryRun", hud_src)
        self.assertIn("menuToggleSysAudio", hud_src)
        self.assertIn("menuTogglePersona", hud_src)
        self.assertIn("menuThemeCyber", hud_src)
        self.assertIn("evaluateEnrollPhrase", hud_src)
        self.assertIn("redoPreviousEnrollStep", hud_src)
        self.assertIn("cyber", (root / "desktop" / "macos" / "ui" / "jarvis_orb.html").read_text(encoding="utf-8"))
        self.assertIn("btnRedoEnroll", (root / "desktop" / "macos" / "ui" / "jarvis_orb.html").read_text(encoding="utf-8"))
        self.assertIn("omniV34Action", (root / "desktop" / "macos" / "ui" / "index.html").read_text(encoding="utf-8"))

    def test_v341_mark3_adaptive_crystal_console_and_surface_sync(self) -> None:
        """v3.4.1: Mark-III adaptive Light/Dark crystal console invariants & daemon surface sync."""
        from unittest import mock
        import omni_daemon as od

        root = Path(__file__).resolve().parent.parent
        html = (root / "desktop" / "macos" / "ui" / "index.html").read_text(encoding="utf-8")
        # Modern Web Guidance color-scheme & pure-color light-dark() invariants
        self.assertIn('<meta name="color-scheme" content="light dark" />', html)
        self.assertIn(':root:has(> head > meta[name="color-scheme"][content="dark"])', html)
        self.assertIn(':root:has(> head > meta[name="color-scheme"][content="light"])', html)
        self.assertNotIn("light-dark(\n    linear-gradient", html)
        self.assertNotIn("light-dark(linear-gradient", html)
        self.assertNotIn("color:#f3f4f6", html)
        self.assertIn('id="themeBtn"', html)
        self.assertIn("syncSystemSurface(doc.desktop_surface)", html)
        self.assertIn("triggerFocusDoctorRefresh", html)
        # Future builds of OmniPilotBar.m should not hard-lock VibrantDark
        bar_src = (root / "desktop" / "macos" / "OmniPilotBar.m").read_text(encoding="utf-8")
        self.assertNotIn("NSAppearanceNameVibrantDark", bar_src)

        # Daemon _detect_desktop_surface honors HUD override first, then macOS AppleInterfaceStyle
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td)
            cfg_dir = fake_home / ".config" / "omni-ui-pilot"
            cfg_dir.mkdir(parents=True)
            pos_file = cfg_dir / "jarvis_pos.json"
            pos_file.write_text('{"surface": "light"}', encoding="utf-8")
            with mock.patch("omni_daemon.Path.home", return_value=fake_home):
                self.assertEqual(od._detect_desktop_surface(), "light")
            pos_file.write_text('{"surface": "dark"}', encoding="utf-8")
            with mock.patch("omni_daemon.Path.home", return_value=fake_home):
                self.assertEqual(od._detect_desktop_surface(), "dark")
            pos_file.write_text('{"surface": "auto"}', encoding="utf-8")
            fake_light = mock.Mock(returncode=1, stdout="")
            fake_dark = mock.Mock(returncode=0, stdout="Dark\n")
            with (
                mock.patch("omni_daemon.Path.home", return_value=fake_home),
                mock.patch("omni_daemon.sys.platform", "darwin"),
                mock.patch("omni_daemon.subprocess.run", return_value=fake_light),
            ):
                self.assertEqual(od._detect_desktop_surface(), "light")
            with (
                mock.patch("omni_daemon.Path.home", return_value=fake_home),
                mock.patch("omni_daemon.sys.platform", "darwin"),
                mock.patch("omni_daemon.subprocess.run", return_value=fake_dark),
            ):
                self.assertEqual(od._detect_desktop_surface(), "dark")

    def test_v342_console_voiceprint_dictation_and_wake_guard(self) -> None:
        """v3.4.2: Main Console dictation & wake_queue must fail-closed on non-owner speech."""
        import json
        import json
        import os
        import time
        from unittest import mock
        import omni_daemon as od

        root = Path(__file__).resolve().parent.parent
        html = (root / "desktop" / "macos" / "ui" / "index.html").read_text(encoding="utf-8")
        self.assertIn('__vp_action: "verify_dictation"', html)
        self.assertIn("applyVoiceprintDictationVerdict", html)
        self.assertIn("!STATE.vpHydrated", html)
        self.assertIn("VOICEPRINT_BLOCKED", html)

        active_vp = {"enrolled": True, "enabled": True, "threshold": 0.56}
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            clip_p = td_p / "clip.wav"
            clip_p.write_bytes(b"RIFF" + b"\x00" * 6400)
            stale_p = td_p / "stale.wav"
            stale_p.write_bytes(b"RIFF" + b"\x00" * 6400)
            old_t = time.time() - 20.0
            os.utime(stale_p, (old_t, old_t))

            with (
                mock.patch("voiceprint_guard.voiceprint_status", return_value=active_vp),
                mock.patch(
                    "voiceprint_guard.verify_wav_against_owner",
                    return_value={"ok": True, "verified": False, "score": 0.08, "threshold": 0.56, "reason": "stranger_voice_rejected"},
                ),
            ):
                # 1. Stranger speech rejected
                v_rej = od._verify_dictation_voiceprint(str(clip_p), "你去做", seq=1, ptt=False)
                self.assertFalse(v_rej["verified"])
                self.assertEqual(v_rej["reason"], "stranger_voice_rejected")
                # 2. Missing/empty clip fails closed
                v_empty = od._verify_dictation_voiceprint("", "你去做", seq=2, ptt=False)
                self.assertFalse(v_empty["verified"])
                self.assertEqual(v_empty["reason"], "no_fresh_audio_clip")
                # 3. Stale clip fails closed
                v_stale = od._verify_dictation_voiceprint(str(stale_p), "你去做", seq=3, ptt=False)
                self.assertFalse(v_stale["verified"])
                self.assertEqual(v_stale["reason"], "stale_or_short_audio_clip")
                # 4. PTT owner bypass succeeds
                v_ptt = od._verify_dictation_voiceprint("", "打开微信", seq=4, ptt=True)
                self.assertTrue(v_ptt["verified"])
                # 5. wake_queue race after voice_live.json overwritten by hearing tick still blocks!
                vl = td_p / "voice_live.json"
                vl.write_text(json.dumps({"state": "hearing", "wake_matched": False, "clip_path": "", "ts_ms": int(time.time() * 1000)}), encoding="utf-8")
                wq = td_p / "wake_queue.jsonl"
                wq.write_text(json.dumps({"event": "wake", "wake_word": "Omni", "goal": "打开微信", "ts_ms": int(time.time() * 1000)}) + "\n", encoding="utf-8")
                blk = od._verify_recent_voice_wake_if_applicable("打开微信", voice_live_path=vl, wake_queue_path=wq, default_clip_path=clip_p)
                self.assertIsNotNone(blk)
                self.assertTrue(blk["blocked"])
                self.assertIn("VOICEPRINT_BLOCKED", blk["reason"])

            # 6. Owner speech verified -> passes dictation and does NOT block wake
            with (
                mock.patch("voiceprint_guard.voiceprint_status", return_value=active_vp),
                mock.patch(
                    "voiceprint_guard.verify_wav_against_owner",
                    return_value={"ok": True, "verified": True, "score": 0.79, "threshold": 0.56, "reason": "owner_verified"},
                ),
            ):
                v_ok = od._verify_dictation_voiceprint(str(clip_p), "打开微信", seq=5, ptt=False)
                self.assertTrue(v_ok["verified"])
                self.assertIsNone(od._verify_recent_voice_wake_if_applicable("打开微信", voice_live_path=vl, wake_queue_path=wq, default_clip_path=clip_p))

    def test_v350_jarvis_12_tool_super_toolset_and_safety_redlines(self) -> None:
        """v3.5.0: J.A.R.V.I.S. 12-tool ReAct super-toolset routing, canvas output & hard safety redlines."""
        from unittest import mock
        import jarvis_brain as jb
        import jarvis_tools as jt

        # 1. All 13 tools registered & L0 router sends creative/system/clock requests to TOOL
        self.assertEqual(len(jt.JARVIS_TOOL_SCHEMAS), 13)
        self.assertEqual(jb.classify_jarvis_intent("给我画一只穿战甲的猫")[0], "TOOL")
        self.assertEqual(jb.classify_jarvis_intent("把音量调到 30")[0], "TOOL")
        self.assertEqual(jb.classify_jarvis_intent("5分钟后提醒我开会")[0], "TOOL")
        self.assertEqual(jb.classify_jarvis_intent("现在几点了")[0], "TOOL")
        # Explicit WeChat send still routes directly to ACT
        self.assertEqual(jb.classify_jarvis_intent("打开微信给张三发送你好")[0], "ACT")

        # 2. Hard disaster redlines (blocked even in full mode) & readonly gating
        r_rm = jt.execute_jarvis_tool("run_shell_command", {"command": "rm -rf /"}, {"permission_mode": "full"})
        self.assertTrue(r_rm.get("blocked"))
        self.assertEqual(r_rm.get("error"), "HARD_DISASTER_BLOCKED")
        r_key = jt.execute_jarvis_tool("run_shell_command", {"command": "cat /tmp/id_rsa"}, {"permission_mode": "full"})
        self.assertTrue(r_key.get("blocked"))
        r_sec = jt.execute_jarvis_tool("file_tool", {"action": "read_file", "path": "/tmp/app/.env"}, {"permission_mode": "full"})
        self.assertFalse(r_sec.get("ok"))
        self.assertEqual(r_sec.get("error"), "blocked_secret_credential_path")
        r_sys = jt.execute_jarvis_tool("file_tool", {"action": "write_file", "path": "/System/nope.txt", "content": "x"}, {"permission_mode": "full"})
        self.assertFalse(r_sys.get("ok"))
        self.assertEqual(r_sys.get("error"), "forbidden_system_write_path")
        r_ro_vol = jt.execute_jarvis_tool("macos_system_control", {"action": "volume_set", "value": "30"}, {"permission_mode": "readonly"})
        self.assertFalse(r_ro_vol.get("ok"))
        self.assertEqual(r_ro_vol.get("error"), "blocked_by_readonly_mode")
        r_ro_sh = jt.execute_jarvis_tool("run_shell_command", {"command": "touch /tmp/x"}, {"permission_mode": "readonly"})
        self.assertTrue(r_ro_sh.get("blocked"))
        r_time = jt.execute_jarvis_tool("web_fetch_and_search", {"action": "current_time"}, {"permission_mode": "readonly"})
        self.assertTrue(r_time.get("ok"))
        self.assertIn("datetime", r_time)

        # 3. SVG visual canvas renders both .svg and optical .html cleanly
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            with mock.patch.object(jt, "_creations_dir", return_value=td_p), mock.patch.object(jt, "_open_local_path", return_value=True):
                res_svg = jt.execute_jarvis_tool(
                    "render_visual_canvas",
                    {"title": "测试架构图", "kind": "svg", "code": "<svg width='200' height='100'><rect width='200' height='100' fill='#0ea5e9'/></svg>"},
                    {"permission_mode": "full"},
                )
                self.assertTrue(res_svg.get("ok"))
                self.assertTrue(Path(res_svg["svg_path"]).exists())
                self.assertTrue(Path(res_svg["html_path"]).exists())

        # 4. Main Console Doctor renders toolset matrix row
        root = Path(__file__).resolve().parent.parent
        html = (root / "desktop" / "macos" / "ui" / "index.html").read_text(encoding="utf-8")
        self.assertIn("超级工具权限矩阵", html)

    def test_v351_screen_qa_not_hijacked_by_sentinel_and_hud_zero_overflow(self) -> None:
        """v3.5.1: Current-screen diagnosis never gets hijacked by WATCH_CREATE & HUD lens prevents overflow."""
        import jarvis_brain as jb
        import ocr_engine as oe

        self.assertEqual(jb.classify_jarvis_intent("看看我当前屏幕上是什么情况，如果有报错或待处理项直接告诉我")[0], "SCREEN_QA")
        self.assertEqual(jb.classify_jarvis_intent("帮我看一下当前屏幕，直接指出页面状态、红字报错或下一步建议")[0], "SCREEN_QA")
        self.assertEqual(jb.classify_jarvis_intent("部署完成时叫我")[0], "WATCH_CREATE")
        self.assertEqual(jb.classify_jarvis_intent("CI 变绿了就提醒我")[0], "WATCH_CREATE")
        self.assertEqual(jb.classify_jarvis_intent("盯着这个页面报错时告诉我")[0], "WATCH_CREATE")
        self.assertTrue(callable(oe.extract_plain_ocr_text))

        root = Path(__file__).resolve().parent.parent
        orb_html = (root / "desktop" / "macos" / "ui" / "jarvis_orb.html").read_text(encoding="utf-8")
        self.assertIn("function formatKicker", orb_html)
        self.assertIn("overflow: hidden;", orb_html)
        self.assertNotIn("如果有报错或待处理项直接告诉我", orb_html)

    def test_v352_hud_rich_typography_and_tts_bullet_sanitization(self) -> None:
        """v3.5.2: HUD rich structured renderer & TTS bullet sanitization invariants."""
        import jarvis_tts as jtts

        cleaned = jtts.clean_text_for_speech("共 3 条。\n• 项A\n• 项B\n→ 下一步：核对。")
        self.assertNotIn("•", cleaned)
        self.assertNotIn("→", cleaned)
        self.assertNotIn("\n", cleaned)
        self.assertIn("项A", cleaned)
        self.assertIn("下一步", cleaned)

        root = Path(__file__).resolve().parent.parent
        orb_html = (root / "desktop" / "macos" / "ui" / "jarvis_orb.html").read_text(encoding="utf-8")
        self.assertIn("function setSpeechRich", orb_html)
        self.assertIn("function formatInlineRich", orb_html)
        self.assertIn("function renderBulletRow", orb_html)
        self.assertIn("sp-next", orb_html)
        self.assertIn("sp-badge", orb_html)
        self.assertIn("sp-code", orb_html)
        self.assertIn("sp-em-ok", orb_html)
        self.assertIn("sp-item-main", orb_html)
        self.assertIn("justify-content: space-between;", orb_html)

    def test_v353_tianshu_rebrand_wake_and_legacy_compat(self) -> None:
        """v3.5.3: 天枢 (TIANSHU) brand identity, ASR homophones, and legacy alias compatibility."""
        import jarvis_brain as jb
        import voiceprint_guard as vpg

        # 1. Primary wake word + Chinese Apple Speech ASR homophones
        for sample, expected_tail in [
            ("天枢", ""),
            ("你好天枢，打开微信", "打开微信"),
            ("TIANSHU, 帮我看下屏幕", "帮我看下屏幕"),
            ("天书，查一下知识库", "查一下知识库"),
            ("天舒，打开访达", "打开访达"),
            ("天数，访问125.107环境", "访问125.107环境"),
            # Legacy compatibility aliases kept for smooth transition
            ("贾维斯，打开微信", "打开微信"),
            ("Hey Omni, 打开终端", "打开终端"),
        ]:
            matched, wake, tail = jb.extract_jarvis_wake(sample)
            self.assertTrue(matched, f"Expected wake match for {sample!r}")
            self.assertEqual(tail, expected_tail, f"Unexpected tail for {sample!r}: {tail!r}")

        # 2. Persona & enrollment prompts rebranded to 天枢 (TIANSHU)
        self.assertIn("天枢", jb.JARVIS_SYSTEM_PROMPT)
        self.assertIn("TIANSHU", jb.JARVIS_SYSTEM_PROMPT)
        self.assertNotIn("钢铁侠电影中", jb.JARVIS_BUTLER_PROMPT)
        self.assertEqual(vpg.ENROLL_PROMPTS[0], "你好天枢")
        self.assertAlmostEqual(vpg.VOICEPRINT_THRESHOLDS["standard"], 0.64, places=2)
        self.assertLessEqual(vpg.VOICEPRINT_THRESHOLDS["strict"], 0.68)

        # 3. UI & native HUD source invariants
        root = Path(__file__).resolve().parent.parent
        orb_html = (root / "desktop" / "macos" / "ui" / "jarvis_orb.html").read_text(encoding="utf-8")
        console_html = (root / "desktop" / "macos" / "ui" / "index.html").read_text(encoding="utf-8")
        hud_m = (root / "desktop" / "macos" / "OmniJarvisHUD.m").read_text(encoding="utf-8")
        self.assertIn("TIANSHU · READY", orb_html)
        self.assertIn("叫一声「天枢」", orb_html)
        self.assertIn("天枢<span class=\"brand-en\">TIANSHU</span>", console_html)
        self.assertIn('@"你好天枢"', hud_m)
        self.assertIn('@"天书"', hud_m)

    def test_v360_hybrid_asr_refiner_and_kb_ip_grounding(self) -> None:
        """v3.6.0: Hybrid ASR spoken-IP/domain refiner & KB exact IP-fragment selection (zero urls[:6] drop)."""
        import asr_refiner as ar
        import kb_retriever as kr

        fake_ips = ["10.0.20.50", "10.0.125.107", "10.0.125.110"]
        # 1. Exact reproduction of Apple SFSpeechRecognizer broken IP split ("一二 5.07" -> "125.107")
        r1 = ar.refine_voice_transcript("打开一二 5.07 环境", None, kb_ips=fake_ips, enable_sensevoice=False)
        self.assertEqual(r1["text"], "打开125.107 环境")
        r2 = ar.refine_voice_transcript("打开一二五点一零七环境", None, kb_ips=fake_ips, enable_sensevoice=False)
        self.assertEqual(r2["text"], "打开125.107环境")
        r3 = ar.refine_voice_transcript("帮我登录西阿姆二零零环境", None, kb_ips=fake_ips, enable_sensevoice=False)
        self.assertEqual(r3["text"], "帮我登录CRM200环境")
        r4 = ar.refine_voice_transcript("查看吉拉里瑞斯太普的未关闭缺陷", None, kb_ips=fake_ips, enable_sensevoice=False)
        self.assertEqual(r4["text"], "查看Jira里resType的未关闭缺陷")
        r5 = ar.refine_voice_transcript("打开微信给张三发一句天书真好用", None, kb_ips=fake_ips, enable_sensevoice=False)
        self.assertEqual(r5["text"], "打开微信给张三发一句天枢真好用")
        r6 = ar.refine_voice_transcript("天枢", None, kb_ips=fake_ips, enable_sensevoice=False)
        self.assertEqual(r6["engine"], "bare_wake_fastpath")

        # 2. KB exact IP ranking even when target URL appears AFTER the 6th URL in a doc!
        with tempfile.TemporaryDirectory() as td:
            kb_dir = Path(td) / "kb"
            cache_dir = Path(td) / "cache"
            kb_dir.mkdir(parents=True)
            doc_lines = [
                "# 测试环境汇总",
                "- 测试环境1: http://10.0.20.50/jira/",
                "- 测试环境2: https://10.0.125.101/",
                "- 测试环境3: https://10.0.125.102/",
                "- 测试环境4: https://10.0.125.103/",
                "- 测试环境5: https://10.0.125.104/",
                "- 测试环境6: https://10.0.125.105/",
                "- 测试环境7: https://10.0.125.106/",
                "- 测试环境8 (Portal 200): https://10.0.125.107:28056/#/login",
            ]
            (kb_dir / "envs.md").write_text("\n".join(doc_lines), encoding="utf-8")
            kb_res = kr.retrieve_kb_context(kb_dir, "打开125.107 环境", top_k=3, cache_dir=cache_dir, probe_reachability=False)
            self.assertIn("10.0.125.107", kb_res.get("selected_test_url", ""))

        # 3. Smart escalation rules: clean Tier-1 stays fast (<1ms), garbled/dropped/PTT escalates to Tier-2!
        esc_clean, _ = ar.needs_deep_audio_asr("打开微信给张三发消息", "打开微信给张三发消息", wav_duration_sec=2.1, is_ptt=False)
        self.assertFalse(esc_clean)
        esc_garbled, _ = ar.needs_deep_audio_asr("打开一二 5.07 环境", "打开125.07 环境", wav_duration_sec=2.1, is_ptt=False)
        self.assertTrue(esc_garbled)
        esc_dropped, _ = ar.needs_deep_audio_asr("打开", "打开", wav_duration_sec=2.4, is_ptt=False)
        self.assertTrue(esc_dropped)
        esc_ptt, _ = ar.needs_deep_audio_asr("帮我看下屏幕", "帮我看下屏幕", wav_duration_sec=1.6, is_ptt=True)
        self.assertTrue(esc_ptt)

        # 4. Default precise mode + gemini-4-carbon fallback + lowercase restype normalization
        self.assertEqual(ar.load_asr_mode(Path("/tmp/nonexistent_omni_asr_prefs_test.json")), "precise")
        self.assertIn("qwen3.5-omni-flash", ar._AUDIO_OMNI_CANDIDATES)
        self.assertIn("gemini-4-carbon", ar._AUDIO_OMNI_CANDIDATES)
        self.assertEqual(ar.repair_domain_transcript("查下Jira里restype报错", kb_ips=fake_ips), "查下Jira里resType报错")

        # 5. Doctor UI renders 3-Tier Adaptive ASR row + mode toggle
        root = Path(__file__).resolve().parent.parent
        html = (root / "desktop" / "macos" / "ui" / "index.html").read_text(encoding="utf-8")
        self.assertIn("三层自适应语音精校引擎", html)
        self.assertIn("asr_mode_toggle", html)

    def test_v361_kb_host_pinning_never_jumps_to_wrong_ip_on_stale_port(self) -> None:
        """v3.6.1: When goal specifies '125.107', probe_reachability=True NEVER falls back to '20.50' issue tracker."""
        from unittest.mock import patch
        import kb_retriever as kr

        with tempfile.TemporaryDirectory() as td:
            kb_dir = Path(td) / "kb"
            cache_dir = Path(td) / "cache"
            (kb_dir / "_System").mkdir(parents=True)
            (kb_dir / "20-Areas" / "业务" / "OpsPortal").mkdir(parents=True)

            # _System doc has a dead port :28056 on 125.107 AND a live issue-tracker 20.50 URL
            (kb_dir / "_System" / "EXPERIENCE.md").write_text(
                "# 经验\n- 测试环境示例: https://10.0.125.107:28056\n- 默认工单系统测试: http://10.0.20.50\n",
                encoding="utf-8",
            )
            # Business doc has the real port-443 portal URL
            (kb_dir / "20-Areas" / "业务" / "OpsPortal" / "overview.md").write_text(
                "# Portal 200 测试环境\n- 主测试环境: https://10.0.125.107/#/login\n",
                encoding="utf-8",
            )

            def fake_tcp_probe(url: str, timeout_sec: float = 0.65) -> bool:
                # Port 28056 is dead; port 443 on 125.107 AND port 80 on 20.50 are live
                if ":28056" in url:
                    return False
                return True

            with patch.object(kr, "_probe_tcp_reachable", side_effect=fake_tcp_probe):
                res = kr.retrieve_kb_context(kb_dir, "访问一下125.107环境", top_k=3, cache_dir=cache_dir, probe_reachability=True)
            self.assertIn("10.0.125.107", res.get("selected_test_url", ""))
            self.assertNotIn("20.50", res.get("selected_test_url", ""))
            for cand in res.get("candidate_urls") or []:
                self.assertNotIn("20.50", cand.get("url", ""))

            # Even if ONLY _System/EXPERIENCE.md existed (no overview.md), synthesized https://10.0.125.107/ wins over 20.50!
            (kb_dir / "20-Areas" / "业务" / "OpsPortal" / "overview.md").unlink()
            with patch.object(kr, "_probe_tcp_reachable", side_effect=fake_tcp_probe):
                res2 = kr.retrieve_kb_context(kb_dir, "访问125.107", top_k=3, cache_dir=cache_dir, probe_reachability=True)
            self.assertEqual(res2.get("selected_test_url"), "https://10.0.125.107/")

    def test_v362_reenroll_orb_click_listen_and_dictation_cap(self) -> None:
        """v3.6.2: Re-enroll UI buttons, orb-click 25s follow-up latch, 天数 homophone, and <4.6s dictation cap."""
        root = Path(__file__).resolve().parent.parent
        hud_src = (root / "desktop" / "macos" / "OmniJarvisHUD.m").read_text(encoding="utf-8")
        orb_src = (root / "desktop" / "macos" / "ui" / "jarvis_orb.html").read_text(encoding="utf-8")
        idx_src = (root / "desktop" / "macos" / "ui" / "index.html").read_text(encoding="utf-8")
        dm_src = (root / "scripts" / "omni_daemon.py").read_text(encoding="utf-8")

        # 1. Re-enroll button in 3D HUD & vpRow above the fold (right after optional remRow) in Main Console
        self.assertIn("btnReEnrollVp", orb_src)
        self.assertIn("vpRow,\n      voiceRow,", idx_src)
        # 2. startVoiceprintEnrollment expands & raises HUD even when collapsed; setExpanded latches 25s follow-up
        self.assertIn("[self applyExpanded:YES focusInput:NO];", hud_src)
        self.assertIn("self.followUpUntil = [[NSDate date] timeIntervalSince1970] + 25.0;", hud_src)
        self.assertIn('@"你好天枢"', hud_src)
        self.assertIn('@"天数"', hud_src)
        # 3. Dictation cloud refine capped at 4.6s so OmniPilot.app 8.0s probeRemote never drops it
        self.assertIn("cloud_max_wall_sec=4.6", dm_src)

        import asr_refiner as ar
        fixed_t = ar.repair_domain_transcript("天数，访问125.07环境", kb_ips=["10.0.125.107"])
        self.assertEqual(fixed_t, "天枢，访问125.107环境")

    def test_v363_orb_26pt_core_hittest_and_windowserver_passthrough(self) -> None:
        """v3.6.3: Collapsed 3D orb only intercepts r<=26pt core circle; outer rings & corners pass clicks through."""
        root = Path(__file__).resolve().parent.parent
        hud_src = (root / "desktop" / "macos" / "OmniJarvisHUD.m").read_text(encoding="utf-8")
        orb_src = (root / "desktop" / "macos" / "ui" / "jarvis_orb.html").read_text(encoding="utf-8")

        self.assertIn("kCoreHitRadius = 26.0", hud_src)
        self.assertIn("isScreenPointInteractive:", hud_src)
        self.assertIn("self.panel.ignoresMouseEvents = shouldIgnore;", hud_src)
        self.assertIn('@"setLensRect"', hud_src)
        self.assertIn('id="coreHit"', orb_src)
        self.assertIn("pointer-events: none;", orb_src)
        self.assertIn("syncLensHitRect", orb_src)

    def test_v364_kb_zero_leak_login_profile_and_browser_ocr_anchors(self) -> None:
        """v3.6.4: Zero-leak {{OMNI_KB_PASSWORD}} KB login profile, browser norm_1000 OCR anchors, and HUD active-run passthrough."""
        import tempfile
        from kb_retriever import OMNI_KB_PASSWORD_PLACEHOLDER, retrieve_kb_context
        from protocol import FramePacket, OCRBox
        import stream_copilot as sc

        # 1. Markdown KB extracts login_profile + RAM secret vault while keeping prompt_context 100% redacted
        with tempfile.TemporaryDirectory() as td:
            kb_dir = Path(td) / "vault"
            cache_dir = Path(td) / "cache"
            kb_dir.mkdir()
            (kb_dir / "ops_107.md").write_text(
                "# Portal 200 测试环境\n"
                "- 测试入口: https://10.0.125.107/#/login\n"
                "- 基准租户: tenant_demo_01\n"
                "- 登录账号: admin / UnitTestPass#2026\n",
                encoding="utf-8",
            )
            res = retrieve_kb_context(kb_dir, "访问 125.107 环境并登录进去", top_k=2, cache_dir=cache_dir)
            lp = res.get("login_profile") or {}
            vault = res.get("_local_secret_vault") or {}
            self.assertTrue(lp.get("matched"))
            self.assertEqual(lp.get("tenant"), "tenant_demo_01")
            self.assertEqual(lp.get("username"), "admin")
            self.assertEqual(lp.get("password_placeholder"), OMNI_KB_PASSWORD_PLACEHOLDER)
            self.assertEqual(vault.get(OMNI_KB_PASSWORD_PLACEHOLDER), "UnitTestPass#2026")
            self.assertNotIn("UnitTestPass#2026", res["prompt_context"])
            self.assertIn(OMNI_KB_PASSWORD_PLACEHOLDER, res["prompt_context"])
            self.assertIn("tenant_demo_01", res["prompt_context"])

        # 2. _build_local_ocr_summary emits norm_1000 AND synthesizes [输入框:用户名] below vertical label
        class _FakeDriver:
            def dump_ocr_boxes(self, app_name=None):
                return [
                    OCRBox(text="密码认证", logical_bounds=(740.0, 380.0, 60.0, 22.0), confidence=0.98),
                    OCRBox(text="• 用户名", logical_bounds=(720.0, 480.0, 56.0, 20.0), confidence=0.98),
                    OCRBox(text="登录", logical_bounds=(780.0, 700.0, 80.0, 34.0), confidence=0.99),
                ]

        class _FakeRunner:
            driver = _FakeDriver()
            target_app = "页问浏览器"

        fake_frame = FramePacket(
            timestamp_ms=1,
            image_bytes=b"",
            mime_type="image/jpeg",
            frame_w=1000,
            frame_h=1000,
            dhash64=1,
            logical_origin_x=0.0,
            logical_origin_y=0.0,
            logical_w=1000.0,
            logical_h=1000.0,
            scale_factor=1.0,
        )
        ocr_items = sc._build_local_ocr_summary(_FakeRunner(), fake_frame)
        self.assertTrue(all(isinstance(it.get("norm_1000"), list) and len(it["norm_1000"]) == 2 for it in ocr_items))
        synth = [it for it in ocr_items if it["text"] == "[输入框:用户名]"]
        self.assertEqual(len(synth), 1)
        self.assertGreater(synth[0]["norm_1000"][1], 490)

        # 3. OmniJarvisHUD.m makes .optical-lens click-through during active GUI automation runs
        root = Path(__file__).resolve().parent.parent
        hud_src = (root / "desktop" / "macos" / "OmniJarvisHUD.m").read_text(encoding="utf-8")
        cr_src = (root / "scripts" / "chunk_runner.py").read_text(encoding="utf-8")
        self.assertIn("omni_active_run.lock", hud_src)
        self.assertIn('_sel_keys.issubset({"focused", "clear_before_type"})', cr_src)

    def test_v370_living_voice_cognitive_soul_and_mark4_fui_hologram(self) -> None:
        """v3.7.0: Multimodal breathing voice, 3-beat autonomous thinking + follow-up listen, live weather, and Mark-IV FUI."""
        import struct
        import tempfile
        import jarvis_brain as jb
        import jarvis_tools as jtools
        import jarvis_tts as jtts

        # 1. Living TTS: conversational default voice, emotional prosody contours, and 24kHz RIFF WAV wrapper
        self.assertEqual(jtts.PERSONA_VOICES["pragmatic"], "zh-CN-YunxiNeural")
        r_q, p_q = jtts.infer_sentence_prosody("你今天打算出去走走，还是在家打两把游戏？", idx=2, total=3)
        self.assertEqual(p_q, "+2Hz")
        r_e, _ = jtts.infer_sentence_prosody("其实这种晴冷天早晚温差挺大的，记得多穿件外套。", idx=1, total=3)
        self.assertEqual(r_e, "-2%")
        raw_pcm = struct.pack("<800h", *([1200] * 800))
        wav_b = jtts.wrap_pcm16_as_wav(raw_pcm, sample_rate=24000)
        self.assertTrue(wav_b.startswith(b"RIFF"))
        self.assertGreater(len(wav_b), len(raw_pcm))

        # 2. Cognitive Soul: situational capsule, preference learning, and proactive follow-up detector
        self.assertIn("三段式自主延伸思考", jb.JARVIS_SYSTEM_PROMPT)
        self.assertTrue(jb.should_open_followup_listen("今天阳光不错，你下午打算出门透透气，还是在家休息？"))
        self.assertFalse(jb.should_open_followup_listen("音量已调至百分之三十五。"))
        cap, _ = jb.build_cognitive_context_capsule("今天状态怎么样", context_app="页问浏览器", allow_network_prefetch=False)
        self.assertIn("实时环境感知胶囊", cap)
        self.assertIn("页问浏览器", cap)

        with tempfile.TemporaryDirectory() as td:
            prof_p = Path(td) / "soul.json"
            jb.update_soul_profile_from_utterance("我在上海，今晚想玩两把金铲铲", profile_path=prof_p)
            prof = jb.load_soul_profile(prof_p)
            self.assertEqual(prof.get("city"), "上海")
            self.assertIn("打游戏/金铲铲", prof.get("recent_interests", []))

        # 3. Tool schema includes live_weather & Mark-IV FUI hologram layers exist in jarvis_orb.html
        web_spec = [s for s in jtools.JARVIS_TOOL_SCHEMAS if s["function"]["name"] == "web_fetch_and_search"][0]
        self.assertIn("live_weather", web_spec["function"]["parameters"]["properties"]["action"]["enum"])

        root = Path(__file__).resolve().parent.parent
        orb_src = (root / "desktop" / "macos" / "ui" / "jarvis_orb.html").read_text(encoding="utf-8")
        self.assertIn("vernierR", orb_src)
        self.assertIn("eqCount = 48", orb_src)
        self.assertIn("photons", orb_src)
        self.assertIn("bgLens", orb_src)

    def test_v371_tianshu_homophone_zero_tianshu_book_leak(self) -> None:
        """v3.7.1: Full-chain live & final homophone normalization ('天书' -> '天枢') with Chinese idiom protection."""
        import asr_refiner as ar

        fake_ips = ["10.0.125.107"]
        for raw, expected in [
            ("天书", "天枢"),
            ("天书，今天天气如何", "天枢，今天天气如何"),
            ("天书今天天气如何", "天枢今天天气如何"),
            ("你好天书", "你好天枢"),
            ("你好天书今天天气怎么样", "你好天枢今天天气怎么样"),
            ("嗨天书打开微信", "嗨天枢打开微信"),
            ("你是天书吗", "你是天枢吗"),
            ("每次我读天书的时候，识别的都是天书", "每次我读天枢的时候，识别的都是天书"),
            ("问一下天书这是什么报错", "问一下天枢这是什么报错"),
            ("天舒帮我看下当前屏幕", "天枢帮我看下当前屏幕"),
            ("天数访问125.07环境", "天枢访问125.107环境"),
            # Genuine Chinese idioms / common words MUST remain untouched
            ("这代码写得跟看天书一样", "这代码写得跟看天书一样"),
            ("这代码简直是天书", "这代码简直是天书"),
            ("简直是一本天书", "简直是一本天书"),
            ("无字天书", "无字天书"),
            ("请假天数不够用", "请假天数不够用"),
            ("打开听书软件", "打开听书软件"),
        ]:
            self.assertEqual(ar.repair_domain_transcript(raw, kb_ips=fake_ips), expected, f"Failed for {raw!r}")

        root = Path(__file__).resolve().parent.parent
        hud_src = (root / "desktop" / "macos" / "OmniJarvisHUD.m").read_text(encoding="utf-8")
        orb_src = (root / "desktop" / "macos" / "ui" / "jarvis_orb.html").read_text(encoding="utf-8")
        idx_src = (root / "desktop" / "macos" / "ui" / "index.html").read_text(encoding="utf-8")
        self.assertIn("normalizeLiveTianshuTranscript:", hud_src)
        self.assertIn("lastVoiceAutoReviveTs", hud_src)
        self.assertIn("normalizeTianshuText", orb_src)
        self.assertIn("normalizeTianshuText", idx_src)

    def test_v372_leading_zero_ip_asr_and_kb_url_guard(self) -> None:
        """v3.7.2: Exact repro of '打开 125.007 环境' -> '125.107' (never https://10.0.125.7), auto-escalation, & per-turn WAV snapshot."""
        import asr_refiner as ar
        import kb_retriever as kr

        fake_ips = ["10.0.125.1", "10.0.125.107", "10.0.20.50"]
        for raw, expected in [
            ("打开 125.007 环境", "打开 125.107 环境"),
            ("打开125.007环境", "打开125.107环境"),
            ("天书打开 125 007 环境", "天枢打开 125.107 环境"),
            ("访问 125 107 环境", "访问 125.107 环境"),
            ("登录 125.17 环境", "登录 125.107 环境"),
            ("打开 125.7 环境", "打开 125.107 环境"),
            ("打开 125.1 环境", "打开 125.1 环境"),
        ]:
            self.assertEqual(ar.repair_domain_transcript(raw, kb_ips=fake_ips), expected, f"Failed for {raw!r}")

        # Auto-mode MUST escalate high-stakes IP/env commands & .007 leading-zero anomalies to deep audio verification
        esc1, _ = ar.needs_deep_audio_asr("打开 125.007 环境", "打开 125.107 环境", wav_duration_sec=1.6)
        self.assertTrue(esc1)
        esc2, _ = ar.needs_deep_audio_asr("访问 125.107 环境", "访问 125.107 环境", wav_duration_sec=1.6)
        self.assertTrue(esc2)

        # KB URL resolver defense-in-depth: even unrefined '打开 125.007 环境' resolves to https://10.0.125.107/, NEVER 125.007 / 125.7
        with tempfile.TemporaryDirectory() as td:
            kb_dir = Path(td) / "kb"
            cache_dir = Path(td) / "cache"
            kb_dir.mkdir(parents=True)
            (kb_dir / "env.md").write_text("# 测试环境\n- 地址: https://10.0.125.107/\n", encoding="utf-8")
            kres = kr.retrieve_kb_context(kb_dir, "打开 125.007 环境", cache_dir=cache_dir, probe_reachability=False)
            self.assertEqual(kres.get("selected_test_url"), "https://10.0.125.107/")

        root = Path(__file__).resolve().parent.parent
        hud_src = (root / "desktop" / "macos" / "OmniJarvisHUD.m").read_text(encoding="utf-8")
        asr_src = (root / "scripts" / "asr_refiner.py").read_text(encoding="utf-8")
        self.assertIn("omni-turn-clip-", hud_src)
        self.assertIn('"enable_thinking": False', asr_src)

    def test_v373_gpt54_brain_wechat_group_diagnose_and_dead_click_breaker(self) -> None:
        """v3.7.3: GPT-5.4 compatibility, WeChat group-chat vs chat-history disambiguation, 2-phase KB diagnosis, & active-run HUD guard."""
        from dataclasses import dataclass
        import jarvis_brain as jb
        import stream_copilot as sc
        from protocol import FramePacket

        # 1. Natural WeChat group/contact open & troubleshoot intent extraction
        self.assertEqual(
            sc.extract_messaging_open_target_from_goal("排查微信里上云交付群里发的问题"),
            ("上云交付", True, True),
        )
        self.assertEqual(
            sc.extract_messaging_open_target_from_goal("打开微信进入项目交付群"),
            ("项目交付", True, False),
        )
        self.assertEqual(
            sc.extract_messaging_open_target_from_goal("看看微信里张三刚才发了什么"),
            ("张三", False, True),
        )
        # Explicit 1-on-1 send goal MUST NOT trigger read/open path
        self.assertIsNone(sc.extract_messaging_open_target_from_goal("打开微信给张三发送 你好"))

        # 2. Dropdown resolver MUST pick the `群聊` group row and STRICTLY reject `聊天记录` ('共 60 条相关聊天记录') rows!
        @dataclass
        class _FakeBox:
            text: str
            center: tuple

        class _FakeDriver:
            def dump_ocr_boxes(self, **kwargs):
                return [
                    _FakeBox("上云交付", (120.0, 40.0)),          # top search bar (ignored, y <= 58)
                    _FakeBox("联系人", (80.0, 88.0)),
                    _FakeBox("李四", (110.0, 125.0)),
                    _FakeBox("群聊", (80.0, 175.0)),
                    _FakeBox("上云交付二期群(18)", (150.0, 212.0)),
                    _FakeBox("包含: 张三、王五", (150.0, 234.0)),
                    _FakeBox("聊天记录", (85.0, 285.0)),
                    _FakeBox("即时", (110.0, 320.0)),
                    _FakeBox("共 60 条相关聊天记录", (145.0, 342.0)),
                    _FakeBox("上云交付吧", (120.0, 378.0)),
                    _FakeBox("共 136 条相关聊天记录", (150.0, 400.0)),
                ]

        class _FakeRunner:
            target_app = "微信"
            driver = _FakeDriver()

        fake_frame = FramePacket(
            image_bytes=b"",
            mime_type="image/jpeg",
            frame_w=1280,
            frame_h=800,
            logical_w=1280.0,
            logical_h=800.0,
            logical_origin_x=0.0,
            logical_origin_y=0.0,
            scale_factor=1.0,
            dhash64=123,
            timestamp_ms=1,
        )
        hit = sc.resolve_messaging_dropdown_open_target_point(_FakeRunner(), fake_frame, "上云交付", prefer_group=True)
        self.assertIsNotNone(hit)
        self.assertEqual(hit[2], "上云交付二期群(18)")
        self.assertAlmostEqual(hit[1], 212.0, places=1)

        # 2b. Closed sidebar where "公众号" is a conversation folder row WITH a right-aligned timestamp ("15:23")
        # AND a group chat ("研发测试群（5）" 15:41) has a 2nd-line preview subtitle mentioning "张三" 21pt below it
        # MUST NOT click the group preview subtitle or hide the real 1-on-1 "张三" row below!
        class _ClosedSidebarDriver:
            def dump_ocr_boxes(self, **kwargs):
                return [
                    _FakeBox("搜索", (110.0, 42.0)),
                    _FakeBox("研发测试群（5）", (140.0, 145.0)),
                    _FakeBox("15:41", (285.0, 144.0)),
                    _FakeBox("张三", (118.0, 166.0)),  # 2nd-line preview subtitle 21pt below group title!
                    _FakeBox("公众号", (125.0, 220.0)),
                    _FakeBox("15:23", (285.0, 219.0)),
                    _FakeBox("王五、张三、赵六", (175.0, 340.0)),
                    _FakeBox("15:20", (285.0, 339.0)),
                    _FakeBox("张三", (120.0, 480.0)),
                    _FakeBox("15:02", (285.0, 479.0)),
                ]

        class _ClosedSidebarRunner:
            target_app = "微信"
            driver = _ClosedSidebarDriver()

        hit_dm = sc.resolve_messaging_dropdown_open_target_point(_ClosedSidebarRunner(), fake_frame, "张三", prefer_group=False)
        self.assertIsNotNone(hit_dm)
        self.assertEqual(hit_dm[2], "张三")
        self.assertAlmostEqual(hit_dm[1], 480.0, places=1)

        # 3. `jarvis_brain` routes "排查微信里上云交付群里发的问题" to ACT (not local-window SCREEN_QA)
        rt, _ = jb.classify_jarvis_intent("排查微信里上云交付群里发的问题", {})
        self.assertEqual(rt, "ACT")

        # 4. GPT-5/6 `max_completion_tokens`, dead-click proximity breaker, and activeGuiRun HUD chatter guard present
        root = Path(__file__).resolve().parent.parent
        sc_src = (root / "scripts" / "stream_copilot.py").read_text(encoding="utf-8")
        hud_src = (root / "desktop" / "macos" / "OmniJarvisHUD.m").read_text(encoding="utf-8")
        self.assertIn("max_completion_tokens", sc_src)
        self.assertIn("same_spot_dead_click", sc_src)
        self.assertIn("activeGuiRun", hud_src)

    def test_v374_gpt6_luna_failover_and_butler_mcp_bridge(self) -> None:
        """v3.7.4: gpt-6-luna primary VLM, deepseek-v4.1-flash-1017 true-vision failover, and Butler MCP bridge."""
        import json
        import os
        from unittest.mock import patch
        import jarvis_brain as jb
        import omni_mcp_server as mcp_srv
        import stream_copilot as sc

        # 1. Default primary VLM is gpt-6-luna (remote) and ui-tars-1.5-7b (local 11434); failover is deepseek-v4.1-flash-1017
        self.assertEqual(sc.DEFAULT_PRIMARY_VLM_MODEL, "gpt-6-luna")
        self.assertEqual(sc.DEFAULT_FAILOVER_VLM_MODEL, "deepseek-v4.1-flash-1017")
        self.assertEqual(sc._default_vlm_for_endpoint("https://gateway.example.com/v1"), "gpt-6-luna")
        self.assertEqual(sc._default_vlm_for_endpoint("http://127.0.0.1:11434/v1"), "ui-tars-1.5-7b")
        # Pure KB question mentioning noun "登录入口地址" routes to KB_QA, while imperative "访问125.107并登录进去" routes to ACT
        self.assertEqual(jb.classify_jarvis_intent("查一下知识库里 OpsPortal 125.107 环境的登录入口地址和基准租户名是什么？")[0], "KB_QA")
        self.assertEqual(jb.classify_jarvis_intent("访问 125.107 环境并登录进去")[0], "ACT")

        # 1b. Browser routing MUST prefer Tabbit Browser over an open Arc window
        import omni_daemon as od

        class _ArcAndTabbitDrv:
            def list_windows(self):
                class _W:
                    def __init__(self, app_name):
                        self.app_name = app_name
                return [_W("Arc"), _W("页问浏览器")]

        with patch.object(od, "_preferred_macos_browser_from_settings", return_value="Tabbit Browser"):
            self.assertIn(od._infer_daemon_target_app("访问 125.107 环境", _ArcAndTabbitDrv()), ("页问浏览器", "Tabbit Browser"))
        with patch.object(od, "_preferred_macos_browser_from_settings", return_value=None):
            self.assertEqual(od._infer_daemon_target_app("打开浏览器访问环境", _ArcAndTabbitDrv()), "页问浏览器")
        self.assertEqual(od._canonical_macos_open_app_name("系统设置"), "System Settings")
        self.assertEqual(od._canonical_macos_open_app_name("页问浏览器"), "Tabbit Browser")

        # 2. _query_jarvis_llm sends max_completion_tokens + reasoning_effort='low' for gpt-6-luna and fails over to deepseek-v4.1-flash-1017 on HTTP 502
        seen_payloads = []

        class _FakeResp:
            def __init__(self, obj):
                self._b = json.dumps(obj).encode("utf-8")

            def read(self):
                return self._b

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def _fake_urlopen(req, timeout=20.0):
            pl = json.loads(req.data.decode("utf-8"))
            seen_payloads.append(pl)
            if pl.get("model") == "gpt-6-luna":
                import urllib.error
                raise urllib.error.HTTPError(req.full_url, 502, "Bad Gateway", None, None)
            return _FakeResp({"choices": [{"message": {"content": "异构备胎已无缝接管"}}]})

        with patch.object(sc, "_urlopen_lan_safe", side_effect=_fake_urlopen):
            ans = jb._call_jarvis_llm(
                endpoint="https://gateway.example.com/v1",
                model="",
                api_key="test-k",
                user_text="你好",
                history_turns=[],
                enable_tools=False,
            )
        self.assertEqual(ans, "异构备胎已无缝接管")
        self.assertEqual(len(seen_payloads), 2)
        self.assertEqual(seen_payloads[0]["model"], "gpt-6-luna")
        self.assertEqual(seen_payloads[0]["reasoning_effort"], "low")
        self.assertIn("max_completion_tokens", seen_payloads[0])
        self.assertEqual(seen_payloads[1]["model"], "deepseek-v4.1-flash-1017")
        self.assertEqual(seen_payloads[1]["thinking"], {"type": "disabled"})

        # 3. Butler MCP JSON-RPC 2.0 handshake, tools/list, readonly monotonic guardrail, and headroom cap
        init_res = mcp_srv.handle_jsonrpc_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
        self.assertEqual(init_res["result"]["serverInfo"]["name"], "omni-ui-pilot-mcp")
        tools_res = mcp_srv.handle_jsonrpc_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tool_names = {t["name"] for t in tools_res["result"]["tools"]}
        self.assertTrue({"omni_doctor", "omni_observe", "omni_act_batch", "omni_dispatch_task", "omni_steer_or_abort", "omni_ask_tianshu"}.issubset(tool_names))

        with patch.dict(os.environ, {"OMNI_MCP_READONLY": "1"}):
            ro_call = mcp_srv.handle_jsonrpc_request({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "omni_dispatch_task", "arguments": {"goal": "删除文件", "permission_mode": "full"}},
            })
            self.assertIn("READONLY_LOCK", ro_call["result"]["structuredContent"]["verdict_reason"])

        huge_payload = {"ok": True, "status": "PASS", "blob": "X" * 40000}
        txt_capped, struct_capped = mcp_srv._apply_headroom_cap(huge_payload, "omni_observe")
        self.assertTrue(struct_capped.get("headroom_spilled"))
        self.assertTrue(str(struct_capped.get("full_output_uri", "")).startswith("file://"))
        self.assertLessEqual(len(txt_capped.encode("utf-8")), mcp_srv.MAX_HEADROOM_BYTES)

    def test_v375_office_siri_wake_only_and_064_voiceprint_guard(self) -> None:
        """v3.7.5: Main Console drops un-woken ambient room chatter unless Right-Option PTT or #btnInlineDictate is armed, and default office voiceprint threshold is 0.64."""
        import shutil
        import subprocess
        import voiceprint_guard as vpg

        self.assertAlmostEqual(vpg.VOICEPRINT_THRESHOLDS["standard"], 0.64, places=2)
        self.assertAlmostEqual(vpg.VOICEPRINT_THRESHOLDS["strict"], 0.68, places=2)

        root = Path(__file__).resolve().parent.parent
        html = (root / "desktop" / "macos" / "ui" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="btnInlineDictate"', html)
        self.assertIn("const allowConsoleDictation = !!ev.ptt || !!STATE.manualDictateArmed;", html)
        self.assertIn("function setManualDictateArmed(armed)", html)

        # Behavioral check via Node if available: ambient un-woken speech must NEVER trigger verify_dictation or commitOwnerDictationText
        node_bin = shutil.which("node")
        if node_bin:
            start_idx = html.index("onVoiceLive(ev) {")
            end_idx = html.index("onVoiceWake(ev) {", start_idx)
            fn_body = html[start_idx:end_idx].rstrip().rstrip(",")
            js_harness = (
                "const window = { webkit: { messageHandlers: { omni: {} } } };\n"
                "const STATE = { running: false, hud_orb: true, vpEnrolled: true, vpEnabled: true, vpHydrated: true, lastVpDictSeq: 0, manualDictateArmed: false };\n"
                "let goalVal = '';\n"
                "let nativeCalls = 0;\n"
                "function normalizeTianshuText(s) { return s; }\n"
                "function isVoiceprintGuardActive() { return true; }\n"
                "function setStatus() {}\n"
                "function updateCompactVoiceCaption() {}\n"
                "function setTelemetry() {}\n"
                "function setManualDictateArmed(v) { STATE.manualDictateArmed = !!v; }\n"
                "function postNative(op, payload) {\n"
                "  nativeCalls += 1;\n"
                "  if (payload && payload.nodes && payload.nodes[0] && payload.nodes[0].ptt) commitOwnerDictationText(payload.nodes[0].text);\n"
                "}\n"
                "function commitOwnerDictationText(t) { goalVal = t; }\n"
                "const obj = { " + fn_body + " };\n"
                "obj.onVoiceLive({ state: 'hearing', text: '然后自动就给人上线', ptt: false, wake_matched: false });\n"
                "obj.onVoiceLive({ state: 'final', text: '然后自动就给人上线', ptt: false, wake_matched: false, seq: 101, clip_path: '/tmp/a.wav' });\n"
                "if (goalVal !== '' || nativeCalls !== 0) process.exit(2);\n"
                "obj.onVoiceLive({ state: 'final', text: '查看告警列表', ptt: true, wake_matched: false, seq: 102, clip_path: '/tmp/p.wav' });\n"
                "if (goalVal !== '查看告警列表' || nativeCalls !== 1) process.exit(3);\n"
                "STATE.manualDictateArmed = true;\n"
                "obj.onVoiceLive({ state: 'final', text: '打开系统设置', ptt: false, wake_matched: false, seq: 103, clip_path: '/tmp/b.wav' });\n"
                "if (STATE.manualDictateArmed !== false || nativeCalls !== 2) process.exit(4);\n"
                "console.log('NODE_OFFICE_VOICE_GUARD_OK');\n"
            )
            p = subprocess.run([node_bin, "-"], input=js_harness, capture_output=True, text=True, timeout=8, check=False)
            self.assertEqual(p.returncode, 0, f"JS behavioral check failed (rc={p.returncode}): {p.stderr}")
            self.assertIn("NODE_OFFICE_VOICE_GUARD_OK", p.stdout)


if __name__ == "__main__":
    unittest.main()
