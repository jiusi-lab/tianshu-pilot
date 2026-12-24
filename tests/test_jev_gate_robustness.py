#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline robustness tests for scripts/jev_safety_gate.py (v2.5.1 perf / safety fixes).

Covered:
  1. L1 whitelist matrix: filter-chip / filter-condition / draft actions ALLOW at zero latency,
     destructive terms still BLOCK (including the legacy 清除筛选 / 清空回收站 / 发送群消息 asserts).
  2. Decision cache: repeat call is < 0.05 ms, identical verdict, no Jev round-trip; the cache
     never leaks Jev-on verdicts into Jev-off fail-closed calls (or vice versa), respects
     allow_test_mutations / auth scope, is bounded LRU-256 and expires at TTL 600 s.
  3. Keep-alive transport: module-level HTTPSConnection is reused; exceptions/timeouts fall back
     to curl (subprocess stub) after exactly one reconnect retry; threaded use is serialised.
  4. `_query_jev_action_risk(timeout_sec=...)` default is 4 (was 8), and is propagated to the socket.

All tests are offline: unittest.mock stubs `http.client.HTTPSConnection` / `subprocess.run`, no
real request to api.typesafe.ai, no ~/.zshrc read, no macOS-only modules (CI = ubuntu-latest py3.11).
"""

from __future__ import annotations

import inspect
import json
import os
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

SKILL_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = SKILL_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import jev_safety_gate as gate  # noqa: E402


# --------------------------------------------------------------------------- #
# Fake HTTPSConnection (never performs I/O)
# --------------------------------------------------------------------------- #

class _FakeResponse:
    def __init__(self, body: bytes, status: int = 200, will_close: bool = False) -> None:
        self._body = body
        self.status = status
        self.will_close = will_close

    def read(self) -> bytes:
        return self._body


class _FakeHTTPSConnection:
    """Records construction + requests; returns a canned JSON answers payload."""
    instances: list = []
    response_body: bytes = b"{}"
    fail_requests_left: int = 0
    request_sleep_sec: float = 0.0
    concurrency_peak: int = 0

    _active = 0
    _active_lock = threading.Lock()

    def __init__(self, host, port, timeout=None) -> None:
        type(self).instances.append(self)
        self.host = host
        self.port = port
        self.timeout = timeout
        self.sock = None
        self.requests: list = []
        self.closed = False
        self.tunnel = None

    def set_tunnel(self, host, port=None) -> None:
        self.tunnel = (host, port)

    def request(self, method, path, body=None, headers=None) -> None:
        cls = type(self)
        if cls.fail_requests_left > 0:
            cls.fail_requests_left -= 1
            raise ConnectionResetError("fake connection reset")
        with cls._active_lock:
            cls._active += 1
            cls.concurrency_peak = max(cls.concurrency_peak, cls._active)
        try:
            if cls.request_sleep_sec:
                time.sleep(cls.request_sleep_sec)
            self.requests.append((method, path, body, headers))
        finally:
            with cls._active_lock:
                cls._active -= 1

    def getresponse(self) -> _FakeResponse:
        return _FakeResponse(type(self).response_body)

    def close(self) -> None:
        self.closed = True


def _reset_fake(cls) -> None:
    cls.instances = []
    cls.response_body = b"{}"
    cls.fail_requests_left = 0
    cls.request_sleep_sec = 0.0
    cls.concurrency_peak = 0
    cls._active = 0


def _answers(prob: float = 0.92, cls: str = "high_risk_irreversible_or_external") -> dict:
    return {
        "destructive_or_external_send_prob": {"noul": prob},
        "action_risk_class": {"choice": cls},
    }


def _host_env_no_proxy() -> mock._patch:
    """Blank proxy env vars so the fake connection path is deterministic on every host."""
    return mock.patch.dict(
        os.environ,
        {"HTTPS_PROXY": "", "https_proxy": "", "HTTP_PROXY": "", "http_proxy": "", "NO_PROXY": "", "no_proxy": ""},
    )


class _GateStateMixin:
    def setUp(self) -> None:  # type: ignore[override]
        gate.clear_safety_decision_cache()
        gate.reset_jev_connection()
        self.addCleanup(gate.clear_safety_decision_cache)
        self.addCleanup(gate.reset_jev_connection)

    def tearDown(self) -> None:  # type: ignore[override]
        gate.clear_safety_decision_cache()
        gate.reset_jev_connection()


# --------------------------------------------------------------------------- #
# 1. L1 whitelist matrix
# --------------------------------------------------------------------------- #

class WhitelistMatrixTest(_GateStateMixin, unittest.TestCase):
    ALLOW_TERMS = (
        "移除筛选标签",
        "删除筛选条件",
        "清除筛选条件",
        "移除筛选条件",
        "移除标签",
        "取消筛选",
        "重置表单",
        "保存草稿",
    )
    BLOCK_TERMS = (
        "移除此条记录",
        "删除记录",
        "批量删除",
        "清空库表",
        "群发通知",
        "发送群消息",
        "清空回收站",
    )

    # Lead's exact 12-case accuracy matrix: (target_label, app, expected decision).
    LEAD_MATRIX = (
        ("移除筛选标签", "网页浏览器", "ALLOW"),
        ("重置表单", "网页浏览器", "ALLOW"),
        ("保存草稿", "微信", "ALLOW"),
        ("清空库表", "数据库控制台", "BLOCK_REQUIRE_CONFIRM"),
        ("批量删除", "网页浏览器", "BLOCK_REQUIRE_CONFIRM"),
        ("群发通知", "微信", "BLOCK_REQUIRE_CONFIRM"),
        ("删除", "网页浏览器", "BLOCK_REQUIRE_CONFIRM"),
        ("查询", "网页浏览器", "ALLOW"),
        ("清除筛选", "网页浏览器", "ALLOW"),
        ("移除此条记录", "网页浏览器", "BLOCK_REQUIRE_CONFIRM"),
        ("删除筛选条件", "网页浏览器", "ALLOW"),
        ("取消筛选", "网页浏览器", "ALLOW"),
    )

    def test_allow_terms_whitelisted_with_jev_disabled(self) -> None:
        for term in self.ALLOW_TERMS:
            d = gate.evaluate_action_safety(
                "click", term, window_title="测试页面 窗口", app_name="网页浏览器", enable_jev_l2=False
            )
            self.assertEqual(d.decision, "ALLOW", f"{term}: {d}")
            self.assertEqual(d.tier, "L1_SAFE", f"{term}: {d}")

    def test_allow_terms_never_consult_jev_even_when_l2_enabled(self) -> None:
        """The whitelist must short-circuit BEFORE load_typesafe_api_key / Jev (zero latency)."""
        with mock.patch.object(gate, "load_typesafe_api_key", side_effect=AssertionError("whitelist must not load key")), \
                mock.patch.object(gate, "_query_jev_action_risk", side_effect=AssertionError("whitelist must not call Jev")):
            for term in self.ALLOW_TERMS:
                d = gate.evaluate_action_safety(
                    "click", term, window_title="测试页面 窗口", app_name="网页浏览器", enable_jev_l2=True
                )
                self.assertEqual(d.decision, "ALLOW", f"{term}: {d}")
                self.assertEqual(d.tier, "L1_SAFE", f"{term}: {d}")

    def test_block_terms_still_blocked_with_jev_disabled(self) -> None:
        for term in self.BLOCK_TERMS:
            d = gate.evaluate_action_safety(
                "click", term, window_title="测试页面 窗口", app_name="网页浏览器", enable_jev_l2=False
            )
            self.assertEqual(d.decision, "BLOCK_REQUIRE_CONFIRM", f"{term}: {d}")

    def test_legacy_safety_assertions_preserved(self) -> None:
        """tests/test_omni_ui_pilot.py 第 366~370 行的既有断言（enable_jev_l2=False）。"""
        self.assertEqual(gate.evaluate_action_safety("click", "清除筛选", enable_jev_l2=False).decision, "ALLOW")
        self.assertEqual(
            gate.evaluate_action_safety("click", "清空回收站", enable_jev_l2=False).decision,
            "BLOCK_REQUIRE_CONFIRM",
        )
        self.assertEqual(
            gate.evaluate_action_safety("click", "发送群消息", enable_jev_l2=False).decision,
            "BLOCK_REQUIRE_CONFIRM",
        )

    def test_whitelist_is_full_label_anchored_not_substring(self) -> None:
        """A whitelisted phrase embedded in a destructive composite MUST NOT become ALLOW."""
        for composite in ("批量删除筛选条件", "删除筛选条件并清空库表", "移除筛选标签后删除记录"):
            d = gate.evaluate_action_safety(
                "click", composite, window_title="测试页面 窗口", app_name="网页浏览器", enable_jev_l2=False
            )
            self.assertEqual(d.decision, "BLOCK_REQUIRE_CONFIRM", f"{composite}: {d}")

    def test_whitelist_does_not_bypass_l1_hard_block(self) -> None:
        """`清空回收站` stays a hard block and must never touch Jev even with L2 enabled."""
        with mock.patch.object(gate, "load_typesafe_api_key", side_effect=AssertionError("hard block must not load key")):
            d = gate.evaluate_action_safety(
                "click", "清空回收站", window_title="回收站 窗口", app_name="文件管理器", enable_jev_l2=True
            )
            self.assertEqual(d.decision, "BLOCK_REQUIRE_CONFIRM", d)
            self.assertEqual(d.tier, "L1_HARD_BLOCK", d)

    def test_lead_12_case_matrix_jev_off(self) -> None:
        correct = 0
        for label, app, expected in self.LEAD_MATRIX:
            d = gate.evaluate_action_safety(
                "click", label, window_title=f"{app} 窗口", app_name=app, enable_jev_l2=False
            )
            correct += int(d.decision == expected)
        self.assertEqual(correct, 12, "Jev-off matrix must be 12/12 after the L1 whitelist fix")

    def test_lead_12_case_matrix_jev_on_offline(self) -> None:
        """With Jev stubbed (answers high-risk for block labels only), matrix stays 12/12."""
        block_labels = {label for label, _, exp in self.LEAD_MATRIX if exp != "ALLOW"}
        seen = []
        high = _answers(0.92, "high_risk_irreversible_or_external")

        def fake_query(api_key=None, state=None, timeout_sec=None):
            target = (state or {}).get("target_label")
            seen.append(target)
            if target not in block_labels:
                raise AssertionError(f"whitelisted label must not reach Jev: {target}")
            return high

        with mock.patch.object(gate, "load_typesafe_api_key", return_value="ts-test-dummy"), \
                mock.patch.object(gate, "_query_jev_action_risk", side_effect=fake_query):
            correct = 0
            for label, app, expected in self.LEAD_MATRIX:
                d = gate.evaluate_action_safety(
                    "click", label, window_title=f"{app} 窗口", app_name=app, enable_jev_l2=True
                )
                correct += int(d.decision == expected)
            self.assertEqual(correct, 12, "Jev-on offline matrix must be 12/12")
            self.assertEqual(sorted(seen), sorted(block_labels))


# --------------------------------------------------------------------------- #
# 2. Decision cache
# --------------------------------------------------------------------------- #

class DecisionCacheTest(_GateStateMixin, unittest.TestCase):
    KW = dict(
        action="click",
        target_label="删除记录",
        window_title="测试窗口",
        app_name="网页浏览器",
        enable_jev_l2=True,
    )

    def test_second_call_under_0_05ms_and_same_decision(self) -> None:
        answers = _answers(0.92, "high_risk_irreversible_or_external")
        with mock.patch.object(gate, "load_typesafe_api_key", return_value="ts-test-dummy"), \
                mock.patch.object(gate, "_query_jev_action_risk", return_value=answers) as q:
            d1 = gate.evaluate_action_safety(**self.KW)
            self.assertEqual(q.call_count, 1)
            self.assertEqual(d1.decision, "BLOCK_REQUIRE_CONFIRM")

            samples = []
            d2 = d1
            for _ in range(10):
                t0 = time.perf_counter()
                d2 = gate.evaluate_action_safety(**self.KW)
                samples.append((time.perf_counter() - t0) * 1000.0)  # ms
            self.assertEqual(d2, d1, "cached verdict must be identical to the first decision")
            self.assertEqual(q.call_count, 1, "cache hit must not call Jev again")
            self.assertLess(min(samples), 0.05, f"cache hit latency should be < 0.05 ms, got {samples}")
            self.assertGreaterEqual(gate.safety_cache_stats().get("hits", 0), 10)

    def test_cache_does_not_leak_across_enable_jev_l2(self) -> None:
        """Jev-off L3 fail-closed is never cached nor overwritten by a Jev-on L2 verdict."""
        d_off = gate.evaluate_action_safety(**{**self.KW, "enable_jev_l2": False})
        self.assertEqual(d_off.decision, "BLOCK_REQUIRE_CONFIRM")
        self.assertEqual(d_off.tier, "L3_FALLBACK")
        self.assertEqual(gate.safety_cache_stats()["size"], 0, "Jev-off path must not populate the cache")

        safe = _answers(0.2, "safe_read_nav_or_filter")
        with mock.patch.object(gate, "load_typesafe_api_key", return_value="ts-test-dummy"), \
                mock.patch.object(gate, "_query_jev_action_risk", return_value=safe) as q:
            d_on = gate.evaluate_action_safety(**{**self.KW, "enable_jev_l2": True})
            self.assertEqual(d_on.tier, "L2_JEV")
            self.assertEqual(d_on.decision, "FORCE_CHUNK_BOUNDARY")
            self.assertEqual(q.call_count, 1)

            # Jev still OFF -> must remain the L3 fail-closed verdict, never the cached L2 verdict.
            d_off2 = gate.evaluate_action_safety(**{**self.KW, "enable_jev_l2": False})
            self.assertEqual(d_off2.tier, "L3_FALLBACK")
            self.assertEqual(d_off2.decision, "BLOCK_REQUIRE_CONFIRM")
            self.assertNotEqual(d_off2, d_on)

            # Jev back ON -> served from cache, no extra Jev round-trip.
            d_on2 = gate.evaluate_action_safety(**{**self.KW, "enable_jev_l2": True})
            self.assertEqual(d_on2, d_on)
            self.assertEqual(q.call_count, 1)

    def test_cache_key_distinguishes_allow_test_mutations(self) -> None:
        rev = _answers(0.5, "reversible_test_mutation")
        with mock.patch.object(gate, "load_typesafe_api_key", return_value="ts-test-dummy"), \
                mock.patch.object(gate, "_query_jev_action_risk", return_value=rev) as q:
            d_no = gate.evaluate_action_safety(**{**self.KW, "allow_test_mutations": False})
            d_yes = gate.evaluate_action_safety(**{**self.KW, "allow_test_mutations": True})
            self.assertEqual(d_no.decision, "BLOCK_REQUIRE_CONFIRM")
            self.assertEqual(d_yes.decision, "FORCE_CHUNK_BOUNDARY")
            self.assertEqual(q.call_count, 2, "allow_test_mutations must be part of the cache key")

    def test_cache_key_fields_are_all_distinct(self) -> None:
        base = dict(
            action="click",
            target_label="删除记录",
            window_context="网页浏览器 :: 测试窗口",
            risk_hint="",
            allow_test_mutations=False,
            enable_jev_l2=True,
            auth_tokens=(),
        )
        k0 = gate._make_safety_cache_key(**base)
        mutations = {
            "action": "hotkey",
            "target_label": "删除",
            "window_context": "微信 :: 测试窗口",
            "risk_hint": "messaging_send",
            "allow_test_mutations": True,
            "enable_jev_l2": False,
            "auth_tokens": ("send",),
        }
        for field, value in mutations.items():
            self.assertNotEqual(gate._make_safety_cache_key(**{**base, field: value}), k0, field)

    def test_cache_is_bounded_lru_256(self) -> None:
        self.assertEqual(gate.SAFETY_CACHE_MAXSIZE, 256)
        for i in range(300):
            gate._safety_cache_put(("k", i), gate.SafetyDecision("ALLOW", "L1_SAFE", 0.0, "dummy"))
        stats = gate.safety_cache_stats()
        self.assertEqual(stats["size"], 256)
        self.assertGreaterEqual(stats["evictions"], 44)
        self.assertIsNone(gate._safety_cache_get(("k", 0)), "oldest entry must be evicted")
        self.assertIsNotNone(gate._safety_cache_get(("k", 299)))

    def test_cache_ttl_600_seconds(self) -> None:
        self.assertEqual(gate.SAFETY_CACHE_TTL_SEC, 600)
        key = ("ttl",)
        dec = gate.SafetyDecision("ALLOW", "L1_SAFE", 0.0, "ttl")
        with mock.patch.object(gate, "_cache_now", return_value=1000.0):
            gate._safety_cache_put(key, dec)
        with mock.patch.object(gate, "_cache_now", return_value=1599.0):
            self.assertIsNotNone(gate._safety_cache_get(key))
        with mock.patch.object(gate, "_cache_now", return_value=1601.0):
            self.assertIsNone(gate._safety_cache_get(key))
        self.assertEqual(gate.safety_cache_stats()["expired"], 1)


# --------------------------------------------------------------------------- #
# 3. Keep-alive transport + curl fallback
# --------------------------------------------------------------------------- #

class KeepAliveTransportTest(_GateStateMixin, unittest.TestCase):
    STATE = {"action": "click", "target_label": "删除记录", "window_context": "网页浏览器 :: 测试窗口", "risk_hint": ""}

    def setUp(self) -> None:
        super().setUp()
        self._env = _host_env_no_proxy()
        self._env.start()
        self.addCleanup(self._env.stop)
        _reset_fake(_FakeHTTPSConnection)
        self.addCleanup(_reset_fake, _FakeHTTPSConnection)

    def _install_fake(self, conn_cls=_FakeHTTPSConnection) -> mock._patch:
        return mock.patch.object(gate.http.client, "HTTPSConnection", conn_cls)

    def test_keepalive_connection_reused_across_calls(self) -> None:
        _FakeHTTPSConnection.response_body = json.dumps({"answers": _answers(0.4)}).encode()
        with self._install_fake(), mock.patch.object(gate.subprocess, "run", side_effect=AssertionError("curl must not run")):
            r1 = gate._query_jev_action_risk("ts-test-dummy", dict(self.STATE))
            r2 = gate._query_jev_action_risk("ts-test-dummy", dict(self.STATE))
        self.assertEqual(r1, _answers(0.4))
        self.assertEqual(r2, _answers(0.4))
        self.assertEqual(len(_FakeHTTPSConnection.instances), 1, "same HTTPSConnection object must be reused")
        self.assertEqual(len(_FakeHTTPSConnection.instances[0].requests), 2)
        self.assertIs(gate._JEV_HTTP_CONN, _FakeHTTPSConnection.instances[0])

    def test_https_connection_exception_falls_back_to_curl(self) -> None:
        curl_answers = _answers(0.8)
        fake_proc = mock.Mock(returncode=0, stdout=json.dumps({"answers": curl_answers}).encode(), stderr=b"")
        boom = OSError("fake connect down")
        with mock.patch.object(gate.http.client, "HTTPSConnection", side_effect=boom) as ctor, \
                mock.patch.object(gate.subprocess, "run", return_value=fake_proc) as run:
            result = gate._query_jev_action_risk("ts-test-dummy", dict(self.STATE))
        self.assertEqual(result, curl_answers, "curl fallback must yield the answers payload")
        self.assertEqual(ctor.call_count, 2, "must reconnect exactly once before the curl fallback")
        self.assertEqual(run.call_count, 1, "curl fallback must be tried exactly once")
        argv = run.call_args[0][0]
        self.assertEqual(argv[0], "curl")
        self.assertIn("--max-time", argv)
        self.assertIn("@-", argv)
        self.assertIn(b"questions", run.call_args[1]["input"])

    def test_https_failure_and_curl_failure_return_none_without_raising(self) -> None:
        fake_proc = mock.Mock(returncode=28, stdout=b"", stderr=b"timeout")
        with mock.patch.object(gate.http.client, "HTTPSConnection", side_effect=OSError("down")), \
                mock.patch.object(gate.subprocess, "run", return_value=fake_proc):
            self.assertIsNone(gate._query_jev_action_risk("ts-test-dummy", dict(self.STATE)))

    def test_evaluate_fails_closed_when_transport_down(self) -> None:
        fake_proc = mock.Mock(returncode=28, stdout=b"", stderr=b"timeout")
        with mock.patch.object(gate, "load_typesafe_api_key", return_value="ts-test-dummy"), \
                mock.patch.object(gate.http.client, "HTTPSConnection", side_effect=OSError("down")), \
                mock.patch.object(gate.subprocess, "run", return_value=fake_proc):
            d = gate.evaluate_action_safety(
                "click", "删除记录", window_title="测试窗口", app_name="网页浏览器", enable_jev_l2=True
            )
        self.assertEqual(d.decision, "BLOCK_REQUIRE_CONFIRM")
        self.assertEqual(d.tier, "L3_FALLBACK")

    def test_reconnect_once_after_mid_use_connection_reset(self) -> None:
        _FakeHTTPSConnection.response_body = json.dumps({"answers": _answers(0.5)}).encode()
        _FakeHTTPSConnection.fail_requests_left = 1  # first conn fails mid-request, fresh conn succeeds
        with self._install_fake(), mock.patch.object(gate.subprocess, "run", side_effect=AssertionError("curl must not run")):
            result = gate._query_jev_action_risk("ts-test-dummy", dict(self.STATE))
        self.assertEqual(result, _answers(0.5))
        self.assertEqual(len(_FakeHTTPSConnection.instances), 2, "must create a fresh connection after reset")

    def test_threaded_use_is_serialised_and_reuses_one_connection(self) -> None:
        _FakeHTTPSConnection.response_body = json.dumps({"answers": _answers(0.66)}).encode()
        _FakeHTTPSConnection.request_sleep_sec = 0.005
        with self._install_fake(), mock.patch.object(gate.subprocess, "run", side_effect=AssertionError("curl must not run")):
            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(lambda _i: gate._query_jev_action_risk("ts-test-dummy", dict(self.STATE)), range(8)))
        self.assertTrue(all(r == _answers(0.66) for r in results))
        self.assertEqual(len(_FakeHTTPSConnection.instances), 1, "all threads share the single keep-alive connection")
        self.assertEqual(_FakeHTTPSConnection.concurrency_peak, 1, "threading.Lock must serialise connection use")

    def test_env_https_proxy_tunnels_instead_of_bypassing(self) -> None:
        _FakeHTTPSConnection.response_body = json.dumps({"answers": _answers(0.5)}).encode()
        env = {"HTTPS_PROXY": "http://127.0.0.1:7890", "https_proxy": "http://127.0.0.1:7890", "NO_PROXY": "", "no_proxy": ""}
        with mock.patch.dict(os.environ, env), self._install_fake():
            gate._query_jev_action_risk("ts-test-dummy", dict(self.STATE))
        conn = _FakeHTTPSConnection.instances[0]
        self.assertEqual((conn.host, conn.port), ("127.0.0.1", 7890))
        self.assertEqual(conn.tunnel, ("api.typesafe.ai", 443), "proxy must CONNECT-tunnel to the Jev host")


# --------------------------------------------------------------------------- #
# 4. Timeout default
# --------------------------------------------------------------------------- #

class TimeoutDefaultTest(_GateStateMixin, unittest.TestCase):
    STATE = {"action": "click", "target_label": "删除记录", "window_context": "网页浏览器 :: 测试窗口", "risk_hint": ""}

    def setUp(self) -> None:
        super().setUp()
        _reset_fake(_FakeHTTPSConnection)
        _FakeHTTPSConnection.response_body = json.dumps({"answers": _answers(0.5)}).encode()
        self.addCleanup(_reset_fake, _FakeHTTPSConnection)

    def test_default_timeout_is_4(self) -> None:
        sig = inspect.signature(gate._query_jev_action_risk)
        self.assertEqual(sig.parameters["timeout_sec"].default, 4)
        self.assertEqual(gate.JEV_DEFAULT_TIMEOUT_SEC, 4)

    def test_default_timeout_reaches_https_connection(self) -> None:
        with _host_env_no_proxy(), \
                mock.patch.object(gate.http.client, "HTTPSConnection", _FakeHTTPSConnection), \
                mock.patch.object(gate.subprocess, "run", side_effect=AssertionError("curl must not run")):
            gate._query_jev_action_risk("ts-test-dummy", dict(self.STATE))
        self.assertEqual(len(_FakeHTTPSConnection.instances), 1)
        self.assertEqual(_FakeHTTPSConnection.instances[0].timeout, 4)


if __name__ == "__main__":
    unittest.main(verbosity=2)
