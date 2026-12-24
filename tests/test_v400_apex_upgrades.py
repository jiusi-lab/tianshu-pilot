#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v4.0.0 Apex Upgrades Unit & Security Gate Tests.

Covers all 5 v4.0.0 upgrades:
  1. Field-level password pixel redaction (PIL pure-RAM + fail-closed blackout + live Playwright DOM)
  2. macOS Login Keychain BYOM vault (`keychain_vault.py` + 0600 fallback + migration)
  3. Generalized <1 ms Zero-LLM instant command grammar (`instant_commands.py` + copilot integration)
  4. Localhost HTTP + mandatory Bearer token MCP server (`omni_mcp_server.py --http`)
  5. Native Anthropic Messages / OpenAI Responses / Gemini REST VLM adapters & pluggable L2 multi-decider
"""

from __future__ import annotations

import http.client
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(SCRIPTS_DIR / "drivers") not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR / "drivers"))


class TestV400ApexUpgrades(unittest.TestCase):
    def test_01_password_pixel_redaction_in_ram_and_live_playwright(self) -> None:
        from protocol import redact_password_boxes_on_pil

        # 1. Pure-RAM PIL redaction masks target box to matte dark while keeping outside pixels bright
        img = Image.new("RGB", (800, 600), color=(240, 245, 250))
        redacted, cnt = redact_password_boxes_on_pil(
            img,
            [(100.0, 200.0, 240.0, 40.0)],
            logical_origin_x=0.0,
            logical_origin_y=0.0,
            logical_w=800.0,
            logical_h=600.0,
        )
        self.assertEqual(cnt, 1)
        self.assertEqual(redacted.getpixel((200, 220)), (12, 14, 18))
        self.assertEqual(redacted.getpixel((20, 20)), (240, 245, 250))

        # 2. Live headless PlaywrightWebDriver redacts visible input[type=password] on real page
        from drivers.web_driver import PlaywrightWebDriver

        drv = PlaywrightWebDriver(headless=True)
        try:
            doc = drv.doctor()
            if doc.get("ready"):
                html = (
                    "data:text/html;charset=utf-8,"
                    "<html><body style='background:rgb(255,255,255);margin:0;padding:40px'>"
                    "<div id='ok'>Public Header</div>"
                    "<input id='pw' type='password' value='MySecret99!' style='position:fixed;left:120px;top:160px;width:260px;height:40px;background:rgb(0,255,0)'/>"
                    "</body></html>"
                )
                drv.open_url(html)
                fp = drv.capture_frame(max_long_edge=1280)
                self.assertFalse(fp.privacy_masked)
                self.assertEqual(fp.redacted_password_boxes, 1)
                with Image.open(io.BytesIO(fp.image_bytes)) as dec_im:
                    # Center of password box in downscaled frame MUST be dark matte black, NOT bright green (#0f0)!
                    px = int(round((120 + 130) * dec_im.width / fp.logical_w))
                    py = int(round((160 + 20) * dec_im.height / fp.logical_h))
                    r, g, b = dec_im.convert("RGB").getpixel((px, py))
                    self.assertLess(max(r, g, b), 45, f"password pixel not redacted: {(r, g, b)}")
        finally:
            drv.close()

    def test_02_password_redaction_fail_closed_when_bounds_unavailable(self) -> None:
        from drivers.web_driver import PlaywrightWebDriver

        drv = PlaywrightWebDriver(headless=True)
        fake_page = mock.MagicMock()
        fake_page.viewport_size = {"width": 1280, "height": 720}
        # Simulate password element detected (`found=True`) yet rect extraction empty -> MUST fail-closed!
        fake_page.evaluate.return_value = {"found": True, "rects": []}
        with mock.patch.object(drv, "_ensure_page", return_value=fake_page):
            fp = drv.capture_frame()
        self.assertTrue(fp.privacy_masked)
        self.assertIn("fail_closed", fp.mask_reason)
        fake_page.screenshot.assert_not_called()

        # Simulate DOM password probe raising exception -> MUST ALSO fail-closed (never fail-open)!
        fake_page2 = mock.MagicMock()
        fake_page2.viewport_size = {"width": 1280, "height": 720}
        fake_page2.evaluate.side_effect = RuntimeError("csp_or_nav_error")
        with mock.patch.object(drv, "_ensure_page", return_value=fake_page2):
            fp2 = drv.capture_frame()
        self.assertTrue(fp2.privacy_masked)
        self.assertEqual(fp2.mask_reason, "web_password_probe_failed_fail_closed")
        fake_page2.screenshot.assert_not_called()

    def test_03_keychain_vault_store_load_migrate_and_fallback(self) -> None:
        import keychain_vault as kv

        with tempfile.TemporaryDirectory() as td:
            fb = Path(td) / ".api_key"
            fb.write_text("sk-legacyfilekey1234567890", encoding="utf-8")

            # 1. Non-Keychain fallback mode reads & writes 0600 file vault
            with mock.patch.dict(os.environ, {"OMNI_DISABLE_KEYCHAIN": "1"}):
                sec, src = kv.load_byom_api_key(fallback_path=fb)
                self.assertEqual(sec, "sk-legacyfilekey1234567890")
                self.assertEqual(src, "file_vault")

            # 2. Mocked macOS Login Keychain stores key & removes legacy plaintext file
            kc_store: dict[tuple[str, str], str] = {}

            def _fake_sec(args: list[str], timeout_sec: float = 4.0):
                cmd = args[0]
                s_idx = args.index("-s") + 1
                a_idx = args.index("-a") + 1
                key = (args[s_idx], args[a_idx])
                if cmd == "add-generic-password":
                    w_idx = args.index("-w") + 1
                    kc_store[key] = args[w_idx]
                    return 0, "", ""
                if cmd == "find-generic-password":
                    if key in kc_store:
                        return 0, kc_store[key], ""
                    return 44, "", "not found"
                if cmd == "delete-generic-password":
                    existed = key in kc_store
                    kc_store.pop(key, None)
                    return (0 if existed else 44), "", ""
                return 1, "", "unsupported"

            with mock.patch.dict(os.environ, {"OMNI_DISABLE_KEYCHAIN": "0"}), \
                 mock.patch.object(kv, "_is_macos", return_value=True), \
                 mock.patch.object(kv, "_run_security_cmd", side_effect=_fake_sec):
                mig = kv.migrate_file_vault_to_keychain(fallback_path=fb)
                self.assertTrue(mig["ok"])
                self.assertTrue(mig["migrated"])
                self.assertTrue(mig["removed_legacy_file"])
                self.assertFalse(fb.exists(), "Legacy plaintext .api_key must be removed after Keychain migration")

                sec2, src2 = kv.load_byom_api_key(fallback_path=fb)
                self.assertEqual(sec2, "sk-legacyfilekey1234567890")
                self.assertEqual(src2, "macos_keychain")

                st = kv.get_vault_status(fallback_path=fb)
                self.assertEqual(st["active_backend"], "macos_keychain")
                self.assertFalse(st["legacy_file_exists"])

                d_res = kv.delete_byom_api_key(fallback_path=fb)
                self.assertTrue(d_res["keychain_deleted"])

    def test_04_instant_zero_llm_command_grammar_and_latency(self) -> None:
        from instant_commands import parse_instant_command, try_execute_instant_command
        from stream_copilot import run_copilot_loop

        with tempfile.TemporaryDirectory() as td:
            cache_p = Path(td) / "last_inst.json"
            # Positive bilingual parses
            cases = [
                ("向下滚一点", "scroll_down"),
                ("帮我往下翻一页", "scroll_down"),
                ("scroll up a bit", "scroll_up"),
                ("回到顶部", "scroll_top"),
                ("下一个标签页", "next_tab"),
                ("previous tab", "prev_tab"),
                ("强制刷新", "hard_refresh"),
                ("返回上一页", "go_back"),
                ("放大一点", "zoom_in"),
                ("reset zoom", "zoom_reset"),
                ("打开 github.com", "open_url"),
                ("open https://example.com/docs", "open_url"),
            ]
            t0 = time.perf_counter()
            for _ in range(15):
                for text, expected in cases:
                    cmd = parse_instant_command(text, platform_name="macos", cache_path=cache_p)
                    self.assertIsNotNone(cmd, f"failed to parse instant command: {text}")
                    self.assertEqual(cmd.intent, expected)
            avg_ms = ((time.perf_counter() - t0) * 1000.0) / (15 * len(cases))
            self.assertLess(avg_ms, 1.0, f"instant grammar avg parse {avg_ms:.3f}ms >= 1.0ms")

            # Compound multi-step goals MUST return None (never hijacked!)
            for compound in (
                "打开 github.com 并登录账号",
                "向下滚动然后点击删除按钮",
                "刷新页面并检查数据是否加载成功",
                "打开计算器计算 12 乘以 34",
            ):
                self.assertIsNone(parse_instant_command(compound, platform_name="macos", cache_path=cache_p))

            # Safe repeat works for scroll, NEVER repeats close_tab, and "再滚一次" after zoom scrolls instead of zooming!
            rep_ok = parse_instant_command("再来一次", platform_name="macos", last_command_goal="向下滚一点", cache_path=cache_p)
            self.assertIsNotNone(rep_ok)
            self.assertEqual(rep_ok.intent, "repeat:scroll_down")
            self.assertIsNone(parse_instant_command("再来一次", platform_name="macos", last_command_goal="关闭标签页", cache_path=cache_p))
            rep_scroll_after_zoom = parse_instant_command("再滚一次", platform_name="macos", last_command_goal="放大一点", cache_path=cache_p)
            self.assertIsNotNone(rep_scroll_after_zoom)
            self.assertEqual(rep_scroll_after_zoom.intent, "scroll_down")
            zoom_again = parse_instant_command("再放大一点", platform_name="macos", last_command_goal="向下滚一点", cache_path=cache_p)
            self.assertIsNotNone(zoom_again)
            self.assertEqual(zoom_again.intent, "zoom_in")

            # End-to-end copilot integration with ZERO VLM endpoint configured!
            class _FastMockDriver:
                platform_name = "macos"
                background_mode = True
                def __init__(self) -> None:
                    self.scrolled = []
                    self.hotkeys = []
                    self.opened = []
                def open_url(self, u: str) -> None:
                    self.opened.append(u)

            class _FastMockRunner:
                def __init__(self, perm: str = "standard") -> None:
                    self.driver = _FastMockDriver()
                    self.target_app = "Tabbit"
                    self.permission_mode = perm
                    self.scene_profile = "office_qa"
                    self.ax_only = False
                    self.last_observed_frame = None
                def execute_steps(self, steps, assertions=None):
                    from jev_safety_gate import evaluate_action_safety
                    for st in steps:
                        lbl = "+".join(st.keys or []) if st.action == "hotkey" else st.action
                        dec = evaluate_action_safety(st.action, lbl, risk_hint=st.risk_hint, enable_jev_l2=False, permission_mode=self.permission_mode)
                        if dec.decision == "BLOCK_REQUIRE_CONFIRM":
                            return {"status": "REVIEW", "executed_step_count": 0, "circuit_breaker_events": [f"SAFETY_BLOCK:{dec.reason}"], "step_trace": []}
                        if st.action == "scroll":
                            self.driver.scrolled.append(st.delta_y)
                        elif st.action == "hotkey":
                            self.driver.hotkeys.append(list(st.keys or []))
                    return {"status": "PASS", "executed_step_count": len(steps), "circuit_breaker_events": [], "step_trace": [{"action": steps[0].action, "executed": True}]}

            r_ok = _FastMockRunner("standard")
            out = run_copilot_loop(r_ok, goal="向下滚一点", endpoint="", model="")
            self.assertEqual(out["status"], "PASS")
            self.assertEqual(out["fast_path"], "instant_zero_llm_command")
            self.assertEqual(out["six_clocks_ms"]["vlm_ms"], 0.0)
            self.assertEqual(r_ok.driver.scrolled, [320.0])

            # Readonly mode MUST still block close_tab instant command!
            r_ro = _FastMockRunner("readonly")
            out_ro = try_execute_instant_command(r_ro, "关闭当前标签页", cache_path=cache_p)
            self.assertIsNotNone(out_ro)
            self.assertEqual(out_ro["status"], "REVIEW")
            self.assertEqual(r_ro.driver.hotkeys, [])

    def test_05_mcp_http_bearer_transport_and_non_loopback_guard(self) -> None:
        import omni_mcp_server as mcp_srv

        # 1. Fail-closed bind guard refuses non-loopback without explicit remote flag + strong token
        with self.assertRaises(ValueError) as ctx1:
            mcp_srv.create_mcp_http_server(host="0.0.0.0", port=0, auth_token="x" * 32, allow_remote_bind=False)
        self.assertIn("E_NON_LOOPBACK_BIND_REFUSED", str(ctx1.exception))

        with self.assertRaises(ValueError) as ctx2:
            mcp_srv.create_mcp_http_server(host="0.0.0.0", port=0, auth_token="weak_short", allow_remote_bind=True)
        self.assertIn("E_WEAK_REMOTE_AUTH_TOKEN", str(ctx2.exception))

        # 2. Live localhost HTTP server with mandatory Bearer authentication
        token = "test_bearer_token_v400_secure_987654321"
        srv, eff_tok = mcp_srv.create_mcp_http_server(host="127.0.0.1", port=0, auth_token=token)
        self.assertEqual(eff_tok, token)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            # Host header DNS-rebinding attack on loopback -> 403
            c.request("GET", "/health", headers={"Host": "evil.attacker.invalid:8765"})
            r_rebind = c.getresponse()
            r_rebind.read()
            self.assertEqual(r_rebind.status, 403)

            # GET /health (200)
            c.request("GET", "/health")
            r_h = c.getresponse()
            body_h = json.loads(r_h.read().decode("utf-8"))
            self.assertEqual(r_h.status, 200)
            self.assertTrue(body_h["ok"])
            self.assertEqual(body_h["tools_count"], 7)

            # GET /schema without auth -> 401
            c.request("GET", "/schema")
            r_s401 = c.getresponse()
            r_s401.read()
            self.assertEqual(r_s401.status, 401)

            # GET /schema with valid Bearer -> 200 + 7 tool schemas
            c.request("GET", "/schema", headers={"Authorization": f"Bearer {token}"})
            r_s200 = c.getresponse()
            body_s = json.loads(r_s200.read().decode("utf-8"))
            self.assertEqual(r_s200.status, 200)
            self.assertEqual(len(body_s["tools"]), 7)

            # POST /mcp without Bearer -> 401
            payload_init = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}).encode()
            c.request("POST", "/mcp", body=payload_init, headers={"Content-Type": "application/json"})
            r_m401 = c.getresponse()
            r_m401.read()
            self.assertEqual(r_m401.status, 401)

            # POST /mcp with wrong Bearer -> 401
            c.request("POST", "/mcp", body=payload_init, headers={"Content-Type": "application/json", "Authorization": "Bearer wrong"})
            r_mw = c.getresponse()
            r_mw.read()
            self.assertEqual(r_mw.status, 401)

            # POST /mcp JSON-RPC batch with valid Bearer -> 200
            batch_req = json.dumps([
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            ]).encode()
            c.request("POST", "/mcp", body=batch_req, headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
            r_m200 = c.getresponse()
            batch_res = json.loads(r_m200.read().decode("utf-8"))
            self.assertEqual(r_m200.status, 200)
            self.assertEqual(len(batch_res), 2)
            from version import OMNI_VERSION
            self.assertEqual(batch_res[0]["result"]["serverInfo"]["version"], OMNI_VERSION)
            self.assertEqual(len(batch_res[1]["result"]["tools"]), 7)
            c.close()
        finally:
            srv.shutdown()
            srv.server_close()

    def test_06_native_vlm_adapters_and_anthropic_ndjson_streaming(self) -> None:
        import vlm_adapters as va

        # 1. Protocol auto-detection
        self.assertEqual(va.detect_vlm_protocol("https://api.anthropic.com/v1/messages"), "anthropic")
        self.assertEqual(va.detect_vlm_protocol("https://api.openai.com/v1/responses"), "openai_responses")
        self.assertEqual(va.detect_vlm_protocol("https://generativelanguage.googleapis.com/v1beta"), "gemini_rest")
        self.assertEqual(va.detect_vlm_protocol("https://gateway.example.com/v1", backend="anthropic"), "anthropic")

        # 2. Native Anthropic Messages request format + SSE delta parsing
        url_a, hdrs_a, body_a = va.build_native_vlm_request(
            protocol="anthropic",
            endpoint="https://api.anthropic.com",
            api_key="ant-dummy-key",
            model="claude-sonnet-4-5",
            system_prompt="SYS",
            user_text="USR",
            image_b64="QUFB",
            image_mime="image/jpeg",
            stream=True,
        )
        self.assertEqual(url_a, "https://api.anthropic.com/v1/messages")
        self.assertEqual(hdrs_a["x-api-key"], "ant-dummy-key")
        self.assertEqual(hdrs_a["anthropic-version"], "2023-06-01")
        obj_a = json.loads(body_a.decode("utf-8"))
        self.assertEqual(obj_a["system"], "SYS")
        self.assertEqual(obj_a["messages"][0]["content"][0]["type"], "image")
        self.assertEqual(obj_a["messages"][0]["content"][0]["source"]["type"], "base64")

        ant_sse = [
            b'event: content_block_delta\n',
            b'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"{\\"action\\":\\"click\\","}}\n',
            b'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"\\"selector\\":{\\"role\\":\\"button\\",\\"name\\":\\"OK\\"}}\\n"}}\n',
            b'data: {"type":"message_stop"}\n',
        ]
        self.assertEqual(
            "".join(va.iter_sse_text_deltas("anthropic", ant_sse)),
            '{"action":"click","selector":{"role":"button","name":"OK"}}\n',
        )

        # 3. Native OpenAI Responses request format + SSE parsing
        url_r, hdrs_r, body_r = va.build_native_vlm_request(
            protocol="openai_responses",
            endpoint="https://api.openai.com/v1",
            api_key="oai-dummy",
            model="gpt-5.4-mini",
            system_prompt="SYS",
            user_text="USR",
            image_b64="QUFB",
            stream=True,
        )
        self.assertEqual(url_r, "https://api.openai.com/v1/responses")
        obj_r = json.loads(body_r.decode("utf-8"))
        self.assertEqual(obj_r["instructions"], "SYS")
        self.assertEqual(obj_r["input"][0]["content"][1]["type"], "input_image")
        oai_sse = [
            b'data: {"type":"response.output_text.delta","delta":"{\\"done\\":true}\\n"}\n',
            b'data: {"type":"response.completed"}\n',
        ]
        self.assertEqual("".join(va.iter_sse_text_deltas("openai_responses", oai_sse)), '{"done":true}\n')

        # 4. Native Gemini REST request format + SSE parsing
        url_g, hdrs_g, body_g = va.build_native_vlm_request(
            protocol="gemini_rest",
            endpoint="https://generativelanguage.googleapis.com",
            api_key="gem-dummy",
            model="gemini-2.5-flash",
            system_prompt="SYS",
            user_text="USR",
            image_b64="QUFB",
            stream=True,
        )
        self.assertIn("streamGenerateContent?alt=sse", url_g)
        self.assertEqual(hdrs_g["x-goog-api-key"], "gem-dummy")
        gem_sse = [
            b'data: {"candidates":[{"content":{"parts":[{"text":"{\\"done\\":true}\\n"}]}}]}\n',
        ]
        self.assertEqual("".join(va.iter_sse_text_deltas("gemini_rest", gem_sse)), '{"done":true}\n')

    def test_07_pluggable_multi_decider_safety_gate_and_fail_closed(self) -> None:
        import jev_safety_gate as gate

        gate.clear_safety_decision_cache()

        # 1. Explicit Anthropic structured decider when TYPESAFE_API_KEY is absent
        fake_ant_resp = mock.MagicMock()
        fake_ant_resp.__enter__.return_value = fake_ant_resp
        fake_ant_resp.__exit__.return_value = False
        fake_ant_resp.read.return_value = json.dumps({
            "content": [{"type": "text", "text": '{"decision":"FORCE_CHUNK_BOUNDARY","risk_score":0.24,"reason":"authorized test record cleanup"}'}]
        }).encode("utf-8")

        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "ant-test-key-123"}, clear=False), \
             mock.patch.object(gate, "load_typesafe_api_key", return_value=""), \
             mock.patch("urllib.request.urlopen", return_value=fake_ant_resp):
            dec = gate.evaluate_action_safety(
                "click",
                "删除测试记录",
                window_title="Test Portal",
                app_name="Browser",
                allow_test_mutations=True,
                enable_jev_l2=True,
                decider_mode="anthropic_structured",
            )
        self.assertEqual(dec.decision, "FORCE_CHUNK_BOUNDARY")
        self.assertEqual(dec.tier, "L2_STRUCTURED_ANTHROPIC")

        # 2. Malformed JSON from structured decider MUST fail closed to L3_FALLBACK!
        gate.clear_safety_decision_cache()
        bad_resp = mock.MagicMock()
        bad_resp.__enter__.return_value = bad_resp
        bad_resp.__exit__.return_value = False
        bad_resp.read.return_value = json.dumps({"content": [{"type": "text", "text": "not json at all"}]}).encode("utf-8")

        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "ant-test-key-123"}, clear=False), \
             mock.patch.object(gate, "load_typesafe_api_key", return_value=""), \
             mock.patch("urllib.request.urlopen", return_value=bad_resp):
            dec_bad = gate.evaluate_action_safety(
                "click",
                "发送全员邮件",
                window_title="Mail",
                app_name="Mail",
                allow_test_mutations=False,
                enable_jev_l2=True,
                decider_mode="anthropic_structured",
            )
        self.assertEqual(dec_bad.decision, "BLOCK_REQUIRE_CONFIRM")
        self.assertEqual(dec_bad.tier, "L3_FALLBACK")

        # 3. L1_HARD_BLOCK still blocks BEFORE reaching ANY structured decider!
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("L1 hard block must NOT call LLM")):
            dec_hard = gate.evaluate_action_safety(
                "click",
                "清空数据库",
                window_title="Admin",
                app_name="Browser",
                permission_mode="full",
                decider_mode="anthropic_structured",
            )
        self.assertEqual(dec_hard.decision, "BLOCK_REQUIRE_CONFIRM")
        self.assertEqual(dec_hard.tier, "L1_HARD_BLOCK")

    def test_08_nonstream_native_adapters_and_keychain_cli_fallback(self) -> None:
        from protocol import FramePacket
        import stream_copilot as sc

        fp = FramePacket(
            image_bytes=b"\xff\xd8\xff\xe0FAKE",
            mime_type="image/jpeg",
            frame_w=320,
            frame_h=180,
            logical_origin_x=0.0,
            logical_origin_y=0.0,
            logical_w=640.0,
            logical_h=360.0,
            scale_factor=1.0,
            dhash64=1,
            timestamp_ms=1,
        )

        def _mk_resp(payload: dict):
            m = mock.MagicMock()
            m.__enter__.return_value = m
            m.__exit__.return_value = False
            m.read.return_value = json.dumps(payload).encode("utf-8")
            return m

        with mock.patch.object(sc, "_urlopen_lan_safe", return_value=_mk_resp({"content": [{"type": "text", "text": '{"done":true,"reason":"ant_ok","chunk":[]}'}]})):
            r_ant = sc.request_chunk_openai_compat("https://api.anthropic.com", "k", "claude-sonnet-4-5", "g", fp, [], 1, text_only_ocr=True, backend="anthropic")
        self.assertEqual(r_ant["reason"], "ant_ok")

        with mock.patch.object(sc, "_urlopen_lan_safe", return_value=_mk_resp({"output_text": '{"done":true,"reason":"oai_resp_ok","chunk":[]}'})):
            r_oai = sc.request_chunk_openai_compat("https://api.openai.com/v1", "k", "gpt-5.4-mini", "g", fp, [], 1, text_only_ocr=True, backend="openai_responses")
        self.assertEqual(r_oai["reason"], "oai_resp_ok")

        with mock.patch.object(sc, "_urlopen_lan_safe", return_value=_mk_resp({"candidates": [{"content": {"parts": [{"text": '{"done":true,"reason":"gem_ok","chunk":[]}'}]}}]})):
            r_gem = sc.request_chunk_openai_compat("https://generativelanguage.googleapis.com", "k", "gemini-2.5-flash", "g", fp, [], 1, text_only_ocr=True, backend="gemini_rest")
        self.assertEqual(r_gem["reason"], "gem_ok")

        # CLI read_local_api_key_vault reads macOS Keychain when vault_path is None
        with mock.patch("keychain_vault.load_byom_api_key", return_value=("sk-keychain-cli-ok", "macos_keychain")):
            self.assertEqual(sc.read_local_api_key_vault(), "sk-keychain-cli-ok")

    def test_09_hud_smoothness_zero_ipc_drag_and_cosine_driver(self) -> None:
        hud_m = (REPO_ROOT / "desktop" / "macos" / "OmniJarvisHUD.m").read_text(encoding="utf-8")
        orb_html = (REPO_ROOT / "desktop" / "macos" / "ui" / "jarvis_orb.html").read_text(encoding="utf-8")

        # 1. Native 120Hz zero-IPC Cocoa drag, zero-syscall passthrough cache, 0ms instant tap & zero-resize panel
        self.assertIn("handleNativeMouseEvent:", hud_m)
        self.assertIn("kCoreInteractiveRadius = 34.0", hud_m)
        self.assertIn("activeGuiRunCached", hud_m)
        self.assertIn("clampedCoreCenter:", hud_m)
        self.assertIn("flipSideSilentlyTo:", hud_m)
        self.assertIn("settlePanelIntoVisibleScreenAnimated:", hud_m)
        self.assertIn("showOrbContextMenuWithEvent:", hud_m)
        self.assertIn("probe_perf", hud_m)
        self.assertIn("probe_tap", hud_m)
        self.assertIn("dismissPopoverIfOutsidePoint:", hud_m)
        self.assertIn("applicationDidResignActive:", hud_m)

        # 2. Pre-rendered canvas sprites, 30/60 FPS cadence, GPU translate3d & pinned core-wrap (zero orb jump!)
        self.assertIn("ensureOrbSprites", orb_html)
        self.assertIn("onNativeCoreTap", orb_html)
        self.assertIn("dismissPopover()", orb_html)
        self.assertIn("else if (expanded || whisperOpen)", orb_html)
        self.assertIn("setDragTilt", orb_html)
        self.assertIn("getPerfMetrics", orb_html)
        self.assertIn("translate3d(0, -50%, 0)", orb_html)
        self.assertNotIn("setTimeout(() => {\n      clickTimer = null;", orb_html)

        # 3. macos_driver.inject_drag monotonic cosine ease-in-out
        import macos_driver as md

        events = []

        class _FakeQuartz:
            kCGEventSourceStatePrivate = 0
            kCGEventMouseMoved = 5
            kCGEventLeftMouseDown = 1
            kCGEventLeftMouseDragged = 6
            kCGEventLeftMouseUp = 2
            kCGMouseButtonLeft = 0
            kCGHIDEventTap = 0

            @staticmethod
            def CGEventSourceCreate(_state):
                return object()

            @staticmethod
            def CGPointMake(x, y):
                return (float(x), float(y))

            @staticmethod
            def CGEventCreateMouseEvent(_src, etype, pt, _btn):
                return (etype, float(pt[0]), float(pt[1]))

            @staticmethod
            def CGEventSetFlags(_ev, _flags):
                return None

        with mock.patch.object(md, "Quartz", _FakeQuartz), mock.patch.object(md, "HAS_QUARTZ", True):
            drv = md.MacOSDriver()
            with mock.patch.object(drv, "_post_cg_event", side_effect=lambda ev, **kw: events.append(ev)):
                drv.inject_drag(50, 80, 550, 280, duration_ms=160)
        drags = [e for e in events if e[0] == _FakeQuartz.kCGEventLeftMouseDragged]
        self.assertGreaterEqual(len(drags), 14)
        deltas = [drags[i][1] - drags[i - 1][1] for i in range(1, len(drags))]
        self.assertTrue(all(d >= 0 for d in deltas))
        self.assertGreater(deltas[len(deltas) // 2], min(deltas[0], deltas[-1]) * 1.4)

    def test_10_provider_key_isolation_and_docs_audit_contracts(self) -> None:
        import stream_copilot as sc
        from protocol import FramePacket

        # 1. Default env mapping per wire protocol + explicit override
        self.assertEqual(sc.resolve_default_api_key_env("anthropic"), "ANTHROPIC_API_KEY")
        self.assertEqual(sc.resolve_default_api_key_env("openai_responses"), "OPENAI_API_KEY")
        self.assertEqual(sc.resolve_default_api_key_env("gemini_rest"), "GEMINI_API_KEY")
        self.assertEqual(sc.resolve_default_api_key_env("gemini_live_ws"), "GEMINI_API_KEY")
        self.assertEqual(sc.resolve_default_api_key_env("anthropic", "CUSTOM_KEY_ENV"), "CUSTOM_KEY_ENV")

        # 2. P0-3 regression: GEMINI_API_KEY in env + OpenAI key in vault MUST NOT leak into --backend anthropic / openai_responses
        fp = FramePacket(
            image_bytes=b"\xff\xd8\xff\xe0FAKE",
            mime_type="image/jpeg",
            frame_w=320,
            frame_h=180,
            logical_origin_x=0.0,
            logical_origin_y=0.0,
            logical_w=640.0,
            logical_h=360.0,
            scale_factor=1.0,
            dhash64=42,
            timestamp_ms=1,
        )

        from chunk_runner import ChunkRunner

        class _MockDriver:
            platform_name = "web"
            background_mode = True

            def capture_frame(self, **_kw):
                return fp

            def dump_ui_tree(self, **_kw):
                return []

            def get_pointer_and_window(self):
                return None

        captured_keys = []

        def _fake_req(*args, **kw):
            ep = kw.get("endpoint", args[0] if len(args) > 0 else "")
            ak = kw.get("api_key", args[1] if len(args) > 1 else "")
            captured_keys.append((kw.get("backend"), ak, ep))
            return {"done": True, "reason": "ok", "chunk": []}

        # Case A: Both GEMINI_API_KEY and ANTHROPIC_API_KEY set + vault has another key -> MUST pick ANTHROPIC_API_KEY
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "gem-wrong", "ANTHROPIC_API_KEY": "ant-right", "OPENAI_API_KEY": "oai-right"}, clear=False), \
             mock.patch.object(sc, "read_local_api_key_vault", return_value="vault-wrong"), \
             mock.patch.object(sc, "_prewarm_vlm_connection"), \
             mock.patch.object(sc, "request_chunk_openai_compat", side_effect=_fake_req):
            sc.run_copilot_loop(ChunkRunner(driver=_MockDriver(), qa_mode=False, enable_jev_gate=False), goal="inspect custom dashboard table", backend="anthropic", model="claude-sonnet-4-5", api_key_env="")
            sc.run_copilot_loop(ChunkRunner(driver=_MockDriver(), qa_mode=False, enable_jev_gate=False), goal="inspect custom dashboard table", backend="openai_responses", model="gpt-4.1", api_key_env="")

        self.assertEqual(captured_keys[0][1], "ant-right")
        self.assertEqual(captured_keys[1][1], "oai-right")

        # Case B: GEMINI_API_KEY set, ANTHROPIC_API_KEY unset, vault empty -> MUST NOT leak GEMINI_API_KEY into anthropic!
        captured_keys.clear()
        clean_env = dict(os.environ)
        clean_env["GEMINI_API_KEY"] = "gem-must-not-leak"
        clean_env.pop("ANTHROPIC_API_KEY", None)
        with mock.patch.dict(os.environ, clean_env, clear=True), \
             mock.patch.object(sc, "read_local_api_key_vault", return_value=""), \
             mock.patch("pathlib.Path.is_file", return_value=False), \
             mock.patch.object(sc, "_prewarm_vlm_connection"), \
             mock.patch.object(sc, "request_chunk_openai_compat", side_effect=_fake_req):
            sc.run_copilot_loop(ChunkRunner(driver=_MockDriver(), qa_mode=False, enable_jev_gate=False), goal="inspect custom dashboard table", backend="anthropic", model="claude-sonnet-4-5", api_key_env="")
        self.assertNotEqual(captured_keys[0][1], "gem-must-not-leak")
        self.assertIn(captured_keys[0][1], ("", "EMPTY"))

        # 3. P0-1, P0-2, P1-2, P1-3 doc & example contracts
        import omni_mcp_server as oms
        ns_tool = [t for t in oms.TOOL_DEFINITIONS if t["name"] == "omni_night_shift"][0]
        ns_enum = set(ns_tool["inputSchema"]["properties"]["action"]["enum"])
        for readme_name in ("README.md", "README.zh-CN.md"):
            txt = (REPO_ROOT / readme_name).read_text(encoding="utf-8")
            self.assertIn("save_auth_vault", txt)
            self.assertIn("replay_deferred", txt)
            self.assertIn("list_targets", txt)
            self.assertNotIn("targets-list", txt)
            self.assertIn("examples/nightly_tasks.json", txt)
            self.assertIn("--with-web", txt)
        self.assertTrue({"status", "save_auth_vault", "run_batch", "replay_deferred", "list_targets"}.issubset(ns_enum))

        nightly_sample = json.loads((REPO_ROOT / "examples" / "nightly_tasks.json").read_text(encoding="utf-8"))
        self.assertIsInstance(nightly_sample.get("tasks"), list)
        self.assertGreaterEqual(len(nightly_sample["tasks"]), 2)
        self.assertIn("--with-web", (REPO_ROOT / "scripts" / "setup_skill.sh").read_text(encoding="utf-8"))
        bench_script = (REPO_ROOT / "scripts" / "run_benchmarks.py").read_text(encoding="utf-8")
        self.assertIn("gpt-4o", bench_script)
        self.assertIn("gpt-4.1", bench_script)


if __name__ == "__main__":
    unittest.main()
