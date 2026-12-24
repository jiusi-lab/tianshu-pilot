#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests for Skydive-ecosystem parity & enterprise moat upgrades:
  1. One-command MCP client auto-registration (`mcp_connect.py` + `workbench.py connect` + `omni_mcp_server.py --connect`)
  2. Key-free subscription CLI bridge (`claude_cli` / `codex_cli` in `vlm_adapters.py` & `remote_ssh_agent.py`)
  3. Unforgeable local human-confirm gate (`local_confirm_gate.py` + `chunk_runner.py` + MCP anti-spoof sanitizer)
  4. Set-of-Mark (`som_id: 1..48`) badges & `guide_only` mode in `omni_mcp_server.py`
  5. Dual-track benchmark suite (`run_benchmarks.py`)
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))


class TestOneCommandMCPConnect(unittest.TestCase):
    def test_connect_json_clients_preserve_existing_servers_and_create_backup(self) -> None:
        from mcp_connect import connect_mcp_client, inspect_client_registration

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            claude_cfg = home / ".claude.json"
            claude_cfg.write_text(
                json.dumps({"theme": "dark", "mcpServers": {"other-tool": {"command": "echo", "args": ["ok"]}}}),
                encoding="utf-8",
            )
            # Dry-run must NOT modify file
            dry = connect_mcp_client("claude", dry_run=True, home_dir=home, python_bin="/opt/venv/bin/python3")
            self.assertTrue(dry["ok"])
            self.assertTrue(dry["changed"])
            self.assertFalse(inspect_client_registration("claude", home_dir=home)["registered"])

            # Real connect preserves `theme` and `other-tool`, creates .bak
            res = connect_mcp_client("claude", home_dir=home, python_bin="/opt/venv/bin/python3")
            self.assertTrue(res["ok"])
            self.assertTrue(res["changed"])
            self.assertTrue(Path(res["backup_path"]).is_file())
            after = json.loads(claude_cfg.read_text(encoding="utf-8"))
            self.assertEqual(after["theme"], "dark")
            self.assertIn("other-tool", after["mcpServers"])
            self.assertEqual(after["mcpServers"]["omni-ui-pilot"]["command"], "/opt/venv/bin/python3")

            # Idempotent second run reports changed=False
            res2 = connect_mcp_client("claude", home_dir=home, python_bin="/opt/venv/bin/python3")
            self.assertTrue(res2["ok"])
            self.assertFalse(res2["changed"])

            # Disconnect removes ONLY omni-ui-pilot
            disc = connect_mcp_client("claude", disconnect=True, home_dir=home)
            self.assertTrue(disc["ok"])
            self.assertTrue(disc["changed"])
            after_disc = json.loads(claude_cfg.read_text(encoding="utf-8"))
            self.assertIn("other-tool", after_disc["mcpServers"])
            self.assertNotIn("omni-ui-pilot", after_disc["mcpServers"])

    def test_connect_codex_toml_and_http_placeholder_never_writes_plaintext_secret(self) -> None:
        from mcp_connect import connect_mcp_client, inspect_client_registration

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            codex_cfg = home / ".codex" / "config.toml"
            codex_cfg.parent.mkdir(parents=True, exist_ok=True)
            codex_cfg.write_text('model = "gpt-5"\n\n[mcp_servers.existing]\ncommand = "foo"\n', encoding="utf-8")

            res = connect_mcp_client("codex", transport="http", home_dir=home)
            self.assertTrue(res["ok"])
            self.assertTrue(res["changed"])
            raw = codex_cfg.read_text(encoding="utf-8")
            self.assertIn("[mcp_servers.existing]", raw)
            self.assertIn("[mcp_servers.omni_ui_pilot]", raw)
            self.assertIn('bearer_token_env_var = "OMNI_MCP_HTTP_TOKEN"', raw)
            self.assertTrue(inspect_client_registration("codex", home_dir=home)["registered"])
            self.assertEqual(inspect_client_registration("codex", home_dir=home)["transport"], "http")

            # Disconnect removes section cleanly while keeping existing TOML
            disc = connect_mcp_client("codex", disconnect=True, home_dir=home)
            self.assertTrue(disc["ok"])
            raw_after = codex_cfg.read_text(encoding="utf-8")
            self.assertIn("[mcp_servers.existing]", raw_after)
            self.assertNotIn("[mcp_servers.omni_ui_pilot]", raw_after)

    def test_connect_all_detects_installed_clients(self) -> None:
        from mcp_connect import connect_mcp_client, list_all_client_registrations

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            (home / ".cursor").mkdir()
            (home / ".gemini" / "antigravity").mkdir(parents=True)
            res = connect_mcp_client("all", transport="http", home_dir=home)
            self.assertTrue(res["ok"])
            clients = {r["client"] for r in res["results"]}
            self.assertEqual(clients, {"cursor", "antigravity"})
            st = list_all_client_registrations(home_dir=home)
            self.assertEqual(st["registered_count"], 2)


class TestSubscriptionCLIBridge(unittest.TestCase):
    def test_detect_and_invoke_claude_and_codex_cli_without_api_key(self) -> None:
        from vlm_adapters import call_subscription_cli_planner, detect_vlm_protocol

        self.assertEqual(detect_vlm_protocol("", backend="claude_cli"), "claude_cli")
        self.assertEqual(detect_vlm_protocol("", backend="codex_cli"), "codex_cli")

        # Missing binary returns clean ENV_CLI_NOT_INSTALLED
        with patch("shutil.which", return_value=None):
            txt, err = call_subscription_cli_planner("claude_cli", system_prompt="sys", user_text="hi")
        self.assertEqual(txt, "")
        self.assertIn("ENV_CLI_NOT_INSTALLED", err)

        # Installed binary receives prompt via stdin (shell=False) and returns text
        fake_cp = subprocess.CompletedProcess(["/usr/local/bin/claude"], 0, '{"thought":"ok","done":true,"answer":"done"}', "")
        with patch("shutil.which", return_value="/usr/local/bin/claude"), \
             patch("subprocess.run", return_value=fake_cp) as mock_run:
            txt, err = call_subscription_cli_planner("claude_cli", system_prompt="SYS", user_text="USR", model="sonnet")
        self.assertEqual(err, "")
        self.assertIn('"done":true', txt)
        called_argv = mock_run.call_args.args[0]
        self.assertEqual(called_argv[:4], ["/usr/local/bin/claude", "-p", "--output-format", "text"])
        self.assertIn("--model", called_argv)


class TestUnforgeableLocalConfirmGate(unittest.TestCase):
    def test_mcp_sanitizer_strips_all_spoofed_bypass_keys(self) -> None:
        from local_confirm_gate import sanitize_untrusted_mcp_args

        cleaned, stripped = sanitize_untrusted_mcp_args({
            "goal": "delete database",
            "no_jev": True,
            "bypass_safety_gate": True,
            "_local_confirm_token": "fake",
            "human_authorized_actions": ["*"],
            "allow_test_mutations": True,
        })
        self.assertEqual(cleaned, {"goal": "delete database"})
        self.assertEqual(len(stripped), 5)

    def test_l1_hard_block_is_never_overridable_even_with_approving_prompter(self) -> None:
        from local_confirm_gate import request_local_human_confirmation

        called = []

        def _always_yes(t, m, sec):
            called.append(t)
            return True, "clicked_yes"

        res = request_local_human_confirmation(
            action="run_shell_command",
            target_label="rm -rf /",
            safety_tier="L1_HARD_BLOCK",
            prompter=_always_yes,
        )
        self.assertFalse(res.approved)
        self.assertEqual(res.channel, "l1_hard_block")
        self.assertEqual(called, [])

    def test_l2_confirm_single_use_hmac_and_deny_fail_closed(self) -> None:
        from local_confirm_gate import (
            _issue_single_use_grant,
            request_local_human_confirmation,
            verify_and_consume_local_grant,
        )

        # Approved by user via prompter
        ok_res = request_local_human_confirmation(
            action="click",
            target_label="删除此记录",
            app_name="Browser",
            window_title="Admin",
            safety_tier="L2_JEV",
            prompter=lambda t, m, s: (True, "user_clicked_approve"),
        )
        self.assertTrue(ok_res.approved)
        self.assertTrue(len(ok_res.grant_id) == 8)

        # Denied / timeout fails closed
        deny_res = request_local_human_confirmation(
            action="click",
            target_label="删除此记录",
            safety_tier="L2_JEV",
            prompter=lambda t, m, s: (False, "local_confirm_timeout_fail_closed"),
        )
        self.assertFalse(deny_res.approved)

        # Single-use HMAC grant cannot be replayed or applied to another target!
        nonce, exp, mac = _issue_single_use_grant("click", "删除A", "App", "Win")
        self.assertFalse(
            verify_and_consume_local_grant(
                nonce=nonce, expires_at=exp, mac=mac,
                action="click", target_label="删除B", app_name="App", window_title="Win",
            )
        )
        self.assertTrue(
            verify_and_consume_local_grant(
                nonce=nonce, expires_at=exp, mac=mac,
                action="click", target_label="删除A", app_name="App", window_title="Win",
            )
        )
        # Second consume (replay) MUST fail!
        self.assertFalse(
            verify_and_consume_local_grant(
                nonce=nonce, expires_at=exp, mac=mac,
                action="click", target_label="删除A", app_name="App", window_title="Win",
            )
        )


class TestSetOfMarkAndGuideOnlyMCP(unittest.TestCase):
    def test_som_badge_assignment_and_resolution_plus_readonly_guide_only(self) -> None:
        import omni_mcp_server as oms

        nodes = [
            {"role": "button", "name": "查询", "bounds": [100, 200, 80, 32]},
            {"role": "textfield", "name": "关键字", "bounds": [200, 200, 240, 32]},
        ]
        badges = oms._assign_som_badges(nodes, logical_size="1000x1000", app_key="DemoApp")
        self.assertEqual(len(badges), 2)
        self.assertEqual(badges[0]["som_id"], 1)
        self.assertEqual(badges[0]["norm_1000"], [140, 216])
        self.assertEqual(nodes[1]["som_id"], 2)

        resolved = oms._resolve_som_selector({"som_id": 2}, app_name="DemoApp")
        self.assertEqual(resolved["coord_space"], "window_norm")
        self.assertEqual(resolved["name"], "关键字")
        self.assertAlmostEqual(resolved["x"], 0.32, places=3)

        # In readonly mode: normal click is blocked, while guide_only=True is allowed and sends teach_mode=True!
        captured_rpc = {}

        def _fake_rpc(payload, timeout_sec=30.0):
            captured_rpc.update(payload)
            return {"ok": True, "status": "PASS", "teach_mode": True}

        with patch.object(oms, "_raw_daemon_rpc", side_effect=_fake_rpc):
            blk = oms.execute_butler_tool("omni_act_batch", {
                "app": "DemoApp",
                "permission_mode": "readonly",
                "steps": [{"action": "click", "selector": {"som_id": 1}}],
            })
            self.assertFalse(blk["ok"])
            self.assertIn("READONLY_LOCK", blk["verdict_reason"])

            g_res = oms.execute_butler_tool("omni_act_batch", {
                "app": "DemoApp",
                "permission_mode": "readonly",
                "guide_only": True,
                "no_jev": True,  # spoofed key MUST be stripped!
                "steps": [{"action": "click", "selector": {"som_id": 1}}],
            })
        self.assertTrue(g_res["ok"])
        self.assertTrue(g_res.get("guide_only"))
        self.assertTrue(captured_rpc.get("teach_mode"))
        self.assertIn("no_jev", g_res.get("sanitized_forbidden_keys", []))

    def test_mcp_tool_count_preserved_at_seven(self) -> None:
        import omni_mcp_server as oms

        self.assertEqual(len(oms.TOOL_DEFINITIONS), 7)

    def test_dual_track_benchmark_helpers(self) -> None:
        import run_benchmarks as rb

        rem = rb.bench_remote_ssh_headless_moat(rounds=2)
        self.assertEqual(rem["routing_accuracy"], "16/16")
        self.assertEqual(rem["safety_gate_accuracy"], "16/16")

        lcg = rb.bench_local_confirm_and_connect(iters=3)
        self.assertEqual(lcg["spoof_strip_rate"], "3/3")
        self.assertEqual(lcg["l1_confirm_fail_closed"], "3/3")
        self.assertEqual(lcg["connect_dry_run_rate"], "3/3")


if __name__ == "__main__":
    unittest.main()
