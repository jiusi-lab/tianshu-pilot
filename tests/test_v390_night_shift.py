#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Regression tests for Tianshu (`Omni-UI-Pilot`) v3.9.0 Locked-Screen Night-Shift Suite."""

from __future__ import annotations

import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SKILL_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_DIR = SKILL_ROOT / "scripts"
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from drivers.web_driver import PlaywrightWebDriver
from night_shift import (
    CaffeinateLease,
    caffeinate_status,
    clear_auth_vault,
    clear_deferred_unlock_tasks,
    enqueue_deferred_unlock_task,
    list_auth_vault_metadata,
    list_deferred_unlock_tasks,
    list_remote_targets,
    load_auth_vault_for_url,
    register_remote_target,
    remove_remote_target,
    replay_deferred_unlock_tasks,
    resolve_locked_screen_route,
    resolve_remote_target,
    run_night_shift_batch,
    save_origin_auth_state,
)
import omni_mcp_server


class TestV390NightShift(unittest.TestCase):
    def test_01_caffeinate_lease_reference_counted_lifecycle(self) -> None:
        self.assertEqual(caffeinate_status()["active_leases"], 0)
        with CaffeinateLease(enabled=True):
            st1 = caffeinate_status()
            if sys.platform == "darwin":
                self.assertEqual(st1["active_leases"], 1)
                self.assertTrue(st1["caffeinate_running"])
            with CaffeinateLease(enabled=True):
                if sys.platform == "darwin":
                    self.assertEqual(caffeinate_status()["active_leases"], 2)
            if sys.platform == "darwin":
                self.assertEqual(caffeinate_status()["active_leases"], 1)
                self.assertTrue(caffeinate_status()["caffeinate_running"])
        st_end = caffeinate_status()
        self.assertEqual(st_end["active_leases"], 0)
        self.assertFalse(st_end["caffeinate_running"])

    def test_02_auth_session_vault_0600_permissions_ttl_and_zero_secret_echo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            vdir = Path(td) / "vault"
            meta = save_origin_auth_state(
                origin_or_url="https://10.10.20.30:8443/#/dashboard",
                cookies=[{"name": "JSESSIONID", "value": "secret_cookie_val_999", "domain": "10.10.20.30", "path": "/"}],
                local_storage={"jwt_token": "secret_jwt_abc"},
                session_storage={"tenant_id": "tenant_01"},
                ttl_hours=8.0,
                vault_dir=vdir,
            )
            self.assertTrue(meta["ok"])
            self.assertEqual(meta["origin"], "https://10.10.20.30:8443")
            self.assertEqual(meta["cookie_count"], 1)
            self.assertNotIn("secret_cookie_val_999", str(meta))
            self.assertNotIn("secret_jwt_abc", str(meta))

            files = list(vdir.glob("auth_*.json"))
            self.assertEqual(len(files), 1)
            if os.name == "posix":
                mode = stat.S_IMODE(files[0].stat().st_mode)
                self.assertEqual(mode, 0o600)

            listed = list_auth_vault_metadata(vault_dir=vdir)
            self.assertEqual(len(listed), 1)
            self.assertNotIn("secret_cookie_val_999", str(listed))

            loaded = load_auth_vault_for_url("https://10.10.20.30:8443/#/orders", vault_dir=vdir)
            self.assertIsNotNone(loaded)
            self.assertEqual((loaded or {})["local_storage"]["jwt_token"], "secret_jwt_abc")

            clear_auth_vault("all", vault_dir=vdir)
            self.assertEqual(len(list_auth_vault_metadata(vault_dir=vdir)), 0)

    def test_03_locked_screen_smart_router_separates_web_remote_and_native_gui(self) -> None:
        r_tabbit = resolve_locked_screen_route(
            goal="访问 https://10.10.20.30:8443/#/dashboard 巡检告警列表",
            app="",
            requested_platform="tabbit",
            screen_locked=True,
        )
        self.assertEqual(r_tabbit["action"], "reroute_headless_web")
        self.assertEqual(r_tabbit["platform"], "web")

        r_auto_web = resolve_locked_screen_route(
            goal="打开网页 https://example.com 查看页面标题",
            app="",
            requested_platform="auto",
            screen_locked=True,
        )
        self.assertEqual(r_auto_web["action"], "reroute_headless_web")
        self.assertEqual(r_auto_web["platform"], "web")

        r_remote = resolve_locked_screen_route(
            goal="查看客户端安全状态",
            app="",
            requested_platform="windows",
            screen_locked=True,
        )
        self.assertEqual(r_remote["action"], "run_direct")
        self.assertEqual(r_remote["platform"], "windows")

        r_native = resolve_locked_screen_route(
            goal="打开微信给张测试发送夜航巡检汇总",
            app="WeChat",
            requested_platform="auto",
            screen_locked=True,
        )
        self.assertEqual(r_native["action"], "defer_until_unlock")
        self.assertEqual(r_native["platform"], "macos")

    def test_04_deferred_unlock_queue_enqueue_and_post_unlock_replay(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            qp = Path(td) / "deferred.json"
            rec = enqueue_deferred_unlock_task(
                goal="打开微信给张测试发晨报?token=my_secret_tok",
                app="WeChat",
                queue_path=qp,
            )
            self.assertNotIn("my_secret_tok", rec["goal"])
            self.assertEqual(len(list_deferred_unlock_tasks(qp)), 1)

            with patch("night_shift.is_macos_screen_locked", return_value=True):
                still_locked = replay_deferred_unlock_tasks(lambda it: {"status": "PASS"}, queue_path=qp)
                self.assertFalse(still_locked["ok"])
                self.assertEqual(len(list_deferred_unlock_tasks(qp)), 1)

            with patch("night_shift.is_macos_screen_locked", return_value=False):
                replayed = replay_deferred_unlock_tasks(
                    lambda it: {"status": "PASS", "verdict_reason": "已补跑完成"},
                    queue_path=qp,
                )
                self.assertTrue(replayed["ok"])
                self.assertEqual(replayed["replayed"], 1)
                self.assertEqual(len(list_deferred_unlock_tasks(qp)), 0)

            clear_deferred_unlock_tasks("all", queue_path=qp)

    def test_05_remote_target_pool_registry_crud(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cp = Path(td) / "remote_targets.json"
            register_remote_target(
                alias="win-lab-01",
                platform="windows",
                ssh_target="Administrator@198.51.100.25",
                ssh_port=22,
                description="Shared Windows Session-1 VM",
                config_path=cp,
            )
            register_remote_target(
                alias="uos-lab-01",
                platform="linux",
                ssh_target="qa@198.51.100.26",
                description="Shared UOS X11 VM",
                config_path=cp,
            )
            self.assertEqual(len(list_remote_targets(probe=False, config_path=cp)), 2)
            win = resolve_remote_target("win-lab-01", config_path=cp)
            self.assertIsNotNone(win)
            self.assertEqual((win or {})["platform"], "windows")
            self.assertTrue(remove_remote_target("win-lab-01", config_path=cp))
            self.assertEqual(len(list_remote_targets(probe=False, config_path=cp)), 1)

    def test_06_night_shift_batch_fault_and_captcha_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td) / "reports"
            tasks = [
                {"goal": "巡检环境 A 首页"},
                {"goal": "巡检环境 B（会话过期触发验证码）"},
                {"goal": "巡检环境 C（模拟异常）"},
                {"goal": "在微信发送晨报"},
            ]

            def _fake_dispatch(item):
                g = item["goal"]
                if "环境 B" in g:
                    return {"status": "REVIEW", "platform": "web", "verdict_reason": "CAPTCHA_GATE_DETECTED"}
                if "环境 C" in g:
                    raise RuntimeError("transient_gateway_timeout")
                if "微信" in g:
                    return {"status": "REVIEW", "platform": "macos", "deferred_until_unlock": True, "deferred_id": "def-1", "verdict_reason": "已挂入解锁队列"}
                return {"status": "PASS", "platform": "web", "night_shift_route": "headless_web", "verdict_reason": "首页正常"}

            summary = run_night_shift_batch(tasks, _fake_dispatch, report_dir=rdir, keepalive_vault=False)
            self.assertEqual(summary["total_tasks"], 4)
            self.assertEqual(summary["counts"]["PASS"], 1)
            self.assertEqual(summary["counts"]["REVIEW"], 1)
            self.assertEqual(summary["counts"]["ERROR"], 1)
            self.assertEqual(summary["counts"]["DEFERRED"], 1)
            md_path = Path(summary["report_md_uri"].replace("file://", ""))
            self.assertTrue(md_path.is_file())
            self.assertIn("CAPTCHA_GATE_DETECTED", md_path.read_text(encoding="utf-8"))

    def test_07_mcp_night_shift_tool_registered_and_readonly_guarded(self) -> None:
        names = {t["name"] for t in omni_mcp_server.TOOL_DEFINITIONS}
        self.assertIn("omni_night_shift", names)
        with patch.dict(os.environ, {"OMNI_MCP_READONLY": "1"}):
            res = omni_mcp_server.execute_butler_tool("omni_night_shift", {"action": "run_batch", "tasks": []})
            self.assertFalse(res["ok"])
            self.assertIn("READONLY_LOCK", res["verdict_reason"])

        doc_web = PlaywrightWebDriver(auto_cleanup_atexit=False).doctor()
        self.assertIn("ready", doc_web)

    def test_08_redteam_hardening_l1_cn_db_wipe_short_ttl_and_chain_defer_propagation(self) -> None:
        from jev_safety_gate import evaluate_action_safety
        from subgoal_chainer import execute_chained_subgoals
        import time as _t

        for bad_lbl in ("清空数据表", "清空数据库", "删除数据库", "删库"):
            dec = evaluate_action_safety("click", bad_lbl, "Admin", "Tabbit", permission_mode="full")
            self.assertEqual(dec.decision, "BLOCK_REQUIRE_CONFIRM", bad_lbl)
            self.assertEqual(dec.tier, "L1_HARD_BLOCK", bad_lbl)

        with tempfile.TemporaryDirectory() as td:
            vdir = Path(td) / "v"
            save_origin_auth_state("https://10.9.8.7", cookies=[{"name": "k", "value": "v", "domain": "10.9.8.7"}], ttl_hours=0.00005, vault_dir=vdir)
            _t.sleep(0.25)
            self.assertIsNone(load_auth_vault_for_url("https://10.9.8.7", vault_dir=vdir))

        chained = execute_chained_subgoals(
            ["访问 https://example.com 查看标题", "打开微信发汇报"],
            lambda idx, raw, enr: (
                {"status": "PASS", "verdict_reason": "ok"}
                if idx == 1
                else {"status": "REVIEW", "deferred_until_unlock": True, "deferred_id": "def-99", "verdict_reason": "locked"}
            ),
        )
        self.assertTrue(chained["deferred_until_unlock"])
        self.assertEqual(chained["deferred_id"], "def-99")


if __name__ == "__main__":
    unittest.main()
