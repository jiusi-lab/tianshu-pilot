#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Robustness / security regression tests for `scripts/live_steer.py` (v2.5.1).

Pure stdlib `unittest` only: no pytest fixtures, no macOS frameworks, no network.
Runs under the CI command:
    python -B -m unittest discover -s tests -p "test_*.py"

Covers three real defects:
  1. Torn JSONL write: the incomplete tail must be held (offset untouched, never classified),
     and the real `abort` must arrive once the trailing newline lands.
  2. Multiple directives in one poll: abort > pause > teach_only > redirect wins; an abort is
     never shadowed by a following redirect, and a redirect carries the LAST new_goal.
  3. Negation / hesitation hard guard: "不要点这个" / "别发送" / "先别删" become pause (never
     redirect), while the teaching phrase keeps teach_only and "改成…" stays redirect.
  4. Empty-file poll latency: median of 500 polls is < 0.5 ms.
"""

from __future__ import annotations

import json
import statistics
import sys
import tempfile
import time
import unittest
from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = SKILL_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from live_steer import LiveSteerChannel, classify_natural_steer_text


def _line(obj) -> str:
    return json.dumps(obj, ensure_ascii=False) + "\n"


class TestTornWriteHalfLineProtection(unittest.TestCase):
    """Defect 1: an incomplete line must never be classified and must never advance _offset."""

    def test_torn_abort_is_held_then_delivered_after_newline(self) -> None:
        with tempfile.TemporaryDirectory() as tmpd:
            steer_file = Path(tmpd) / "steer.jsonl"
            steer_file.write_text("", encoding="utf-8")
            chan = LiveSteerChannel(steer_file)

            # First half of the abort line (exactly the real torn-write shape).
            with steer_file.open("ab") as f:
                f.write(b'{"command": "abor')
            d1 = chan.poll()
            # Must neither guess abort nor fall back to a bogus redirect(new_goal='{"command": "abor').
            self.assertIsNone(d1)
            self.assertEqual(chan._offset, 0, "offset must not advance past the incomplete tail")

            # Second half arrives. Now the full abort line is visible.
            with steer_file.open("ab") as f:
                f.write(b't", "text": "stop"}\n')
            d2 = chan.poll()
            self.assertIsNotNone(d2)
            self.assertEqual(d2.command, "abort")
            self.assertEqual(chan._offset, steer_file.stat().st_size)
            # Everything was consumed; a further poll must be a no-op.
            self.assertIsNone(chan.poll())

    def test_complete_line_then_partial_tail_returns_the_complete_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmpd:
            steer_file = Path(tmpd) / "steer.jsonl"
            steer_file.write_text("", encoding="utf-8")
            chan = LiveSteerChannel(steer_file)
            with steer_file.open("ab") as f:
                f.write(_line({"command": "abort"}).encode("utf-8"))
                f.write(b'{"command": "redirect", "new_goal": "\xe5\x88\x87')  # torn UTF-8 redirect
            d = chan.poll()
            self.assertIsNotNone(d)
            self.assertEqual(d.command, "abort")
            consumed = steer_file.stat().st_size - len(b'{"command": "redirect", "new_goal": "\xe5\x88\x87')
            self.assertEqual(chan._offset, consumed)

            # Finishing the torn redirect makes it readable in the next poll.
            with steer_file.open("ab") as f:
                f.write("换成去日志中心".encode("utf-8") + b'"}\n')
            d2 = chan.poll()
            self.assertIsNotNone(d2)
            self.assertEqual(d2.command, "redirect")
            self.assertIn("日志中心", d2.new_goal)

    def test_channel_created_mid_write_does_not_skip_the_in_flight_line(self) -> None:
        with tempfile.TemporaryDirectory() as tmpd:
            steer_file = Path(tmpd) / "steer.jsonl"
            steer_file.write_bytes(b'{"command": "abor')  # no newline yet
            chan = LiveSteerChannel(steer_file)
            self.assertIsNone(chan.poll())
            with steer_file.open("ab") as f:
                f.write(b't"}\n')
            d = chan.poll()
            self.assertIsNotNone(d)
            self.assertEqual(d.command, "abort")

    def test_stale_complete_lines_are_still_ignored_at_startup(self) -> None:
        with tempfile.TemporaryDirectory() as tmpd:
            steer_file = Path(tmpd) / "steer.jsonl"
            steer_file.write_text(_line({"command": "abort"}), encoding="utf-8")
            chan = LiveSteerChannel(steer_file)
            self.assertIsNone(chan.poll())
            with steer_file.open("ab") as f:
                f.write(_line({"command": "pause"}).encode("utf-8"))
            d = chan.poll()
            self.assertIsNotNone(d)
            self.assertEqual(d.command, "pause")

    def test_truncated_file_restarts_from_zero_so_new_abort_is_not_lost(self) -> None:
        with tempfile.TemporaryDirectory() as tmpd:
            steer_file = Path(tmpd) / "steer.jsonl"
            steer_file.write_text("", encoding="utf-8")
            chan = LiveSteerChannel(steer_file)
            with steer_file.open("ab") as f:
                f.write(_line({"command": "redirect", "new_goal": "改成去系统管理新建标签"}).encode("utf-8"))
            self.assertEqual(chan.poll().command, "redirect")
            self.assertGreater(chan._offset, 0)
            # The GUI e-stop atomically replaces steer.jsonl with a shorter fresh abort line.
            steer_file.write_text(_line({"command": "abort"}), encoding="utf-8")
            d = chan.poll()
            self.assertIsNotNone(d)
            self.assertEqual(d.command, "abort")

    def test_corrupted_structured_line_fails_safe_to_pause_not_redirect(self) -> None:
        with tempfile.TemporaryDirectory() as tmpd:
            steer_file = Path(tmpd) / "steer.jsonl"
            steer_file.write_text("", encoding="utf-8")
            chan = LiveSteerChannel(steer_file)
            steer_file.write_text(
                '{"command": "redirect", "new_goal": "切成半截"\n', encoding="utf-8"
            )
            d = chan.poll()
            self.assertIsNotNone(d)
            self.assertEqual(d.command, "pause")
            self.assertEqual(d.new_goal, "")

    def test_torn_fragment_glued_to_next_complete_line_recovers_the_complete_directive(self) -> None:
        with tempfile.TemporaryDirectory() as tmpd:
            steer_file = Path(tmpd) / "steer.jsonl"
            steer_file.write_text("", encoding="utf-8")
            chan = LiveSteerChannel(steer_file)
            with steer_file.open("ab") as f:
                f.write(b'{"command": "abor')
                f.write(_line({"command": "redirect", "new_goal": "改成去系统管理新建标签"}).encode("utf-8"))
            d = chan.poll()
            self.assertIsNotNone(d)
            self.assertEqual(d.command, "redirect")
            self.assertEqual(d.new_goal, "改成去系统管理新建标签")


class TestMultiDirectivePriority(unittest.TestCase):
    """Defect 2: consume all complete lines; highest priority wins; abort can never be lost."""

    def _poll_lines(self, *lines: str):
        with tempfile.TemporaryDirectory() as tmpd:
            steer_file = Path(tmpd) / "steer.jsonl"
            steer_file.write_text("", encoding="utf-8")
            chan = LiveSteerChannel(steer_file)
            with steer_file.open("ab") as f:
                f.write("".join(lines).encode("utf-8"))
            d = chan.poll()
            self.assertIsNone(chan.poll(), "all complete lines must be consumed in one poll")
            return d

    def test_abort_followed_by_redirect_returns_abort(self) -> None:
        d = self._poll_lines(
            _line({"command": "abort"}),
            _line({"command": "redirect", "new_goal": "改成去系统管理新建标签"}),
        )
        self.assertIsNotNone(d)
        self.assertEqual(d.command, "abort")

    def test_redirect_then_pause_then_teach_only_returns_pause(self) -> None:
        d = self._poll_lines(
            _line({"command": "redirect", "new_goal": "改成去系统管理新建标签"}),
            _line({"command": "pause"}),
            _line({"command": "teach_only", "new_goal": "只圈出位置"}),
        )
        self.assertIsNotNone(d)
        self.assertEqual(d.command, "pause")

    def test_priority_order_matrix(self) -> None:
        cases = [
            (["redirect", "teach_only"], "teach_only"),
            (["teach_only", "redirect"], "teach_only"),
            (["pause", "abort"], "abort"),
            (["abort", "pause", "redirect"], "abort"),
            (["redirect", "pause"], "pause"),
            (["redirect", "redirect"], "redirect"),
        ]
        for order, expected in cases:
            with self.subTest(order=order):
                lines = []
                for i, cmd in enumerate(order):
                    obj = {"command": cmd}
                    if cmd in ("redirect", "teach_only"):
                        obj["new_goal"] = f"目标{i}"
                    lines.append(_line(obj))
                d = self._poll_lines(*lines)
                self.assertIsNotNone(d)
                self.assertEqual(d.command, expected)

    def test_redirect_uses_the_last_new_goal(self) -> None:
        d = self._poll_lines(
            _line({"command": "redirect", "new_goal": "改成先去设置"}),
            _line({"command": "redirect", "new_goal": "改成去系统管理新建标签"}),
        )
        self.assertIsNotNone(d)
        self.assertEqual(d.command, "redirect")
        self.assertEqual(d.new_goal, "改成去系统管理新建标签")

    def test_plain_text_lines_are_classified_and_ranked_too(self) -> None:
        d = self._poll_lines("改成去系统管理新建标签\n", "暂停\n")
        self.assertIsNotNone(d)
        self.assertEqual(d.command, "pause")

    def test_json_text_field_goes_through_negation_guard(self) -> None:
        d = self._poll_lines(_line({"text": "不要点这个"}))
        self.assertIsNotNone(d)
        self.assertEqual(d.command, "pause")
        self.assertEqual(d.new_goal, "")


class TestNegationHardGuard(unittest.TestCase):
    """Defect 3: negation / hesitation must pause, never redirect; teach_only is checked first."""

    def test_negation_matrix_is_pause(self) -> None:
        for utterance in ("不要点这个", "别发送", "先别删"):
            with self.subTest(utterance=utterance):
                d = classify_natural_steer_text(utterance)
                self.assertEqual(d.command, "pause")
                self.assertEqual(d.new_goal, "")
                self.assertNotEqual(d.command, "redirect")

    def test_teach_only_phrase_survives_the_negation_guard(self) -> None:
        d = classify_natural_steer_text("别替我点，只圈出位置教我点")
        self.assertEqual(d.command, "teach_only")
        self.assertEqual(d.new_goal, "别替我点，只圈出位置教我点")

    def test_plain_redirect_is_unaffected(self) -> None:
        d = classify_natural_steer_text("改成去系统管理新建标签")
        self.assertEqual(d.command, "redirect")
        self.assertEqual(d.new_goal, "改成去系统管理新建标签")

    def test_hesitation_words_are_pause(self) -> None:
        for utterance in ("先等一下，暂停执行", "等等，先看看", "不是这个", "取消", "wait a second", "don't click that"):
            with self.subTest(utterance=utterance):
                self.assertEqual(classify_natural_steer_text(utterance).command, "pause")

    def test_explicit_abort_still_wins_over_negation_guard(self) -> None:
        for utterance in ("停止", "别动", "abort"):
            with self.subTest(utterance=utterance):
                self.assertEqual(classify_natural_steer_text(utterance).command, "abort")

    def test_empty_text_is_continue(self) -> None:
        self.assertEqual(classify_natural_steer_text("   ").command, "continue")

    def test_preclassified_redirect_with_negated_goal_is_paused_at_channel_boundary(self) -> None:
        """An upstream (voice daemon) explicit redirect carrying a negated goal must not execute."""
        with tempfile.TemporaryDirectory() as tmpd:
            steer_file = Path(tmpd) / "steer.jsonl"
            steer_file.write_text("", encoding="utf-8")
            chan = LiveSteerChannel(steer_file)
            with steer_file.open("ab") as f:
                f.write(_line({"command": "redirect", "new_goal": "不要点这个"}).encode("utf-8"))
            d = chan.poll()
            self.assertIsNotNone(d)
            self.assertEqual(d.command, "pause")
            self.assertEqual(d.new_goal, "")

    def test_affirmative_structured_redirect_is_still_a_redirect(self) -> None:
        with tempfile.TemporaryDirectory() as tmpd:
            steer_file = Path(tmpd) / "steer.jsonl"
            steer_file.write_text("", encoding="utf-8")
            chan = LiveSteerChannel(steer_file)
            with steer_file.open("ab") as f:
                f.write(_line({"command": "redirect", "new_goal": "改成去系统管理新建标签"}).encode("utf-8"))
            d = chan.poll()
            self.assertIsNotNone(d)
            self.assertEqual(d.command, "redirect")
            self.assertEqual(d.new_goal, "改成去系统管理新建标签")


class TestPollLatency(unittest.TestCase):
    """`poll()` on a quiet file must stay far below the 0.5 ms per-step budget."""

    def test_empty_file_500_polls_median_under_half_millisecond(self) -> None:
        with tempfile.TemporaryDirectory() as tmpd:
            steer_file = Path(tmpd) / "steer.jsonl"
            steer_file.write_text("", encoding="utf-8")
            chan = LiveSteerChannel(steer_file)
            for _ in range(20):  # warm-up (first stat call)
                chan.poll()
            samples_ms = []
            for _ in range(500):
                t0 = time.perf_counter()
                d = chan.poll()
                samples_ms.append((time.perf_counter() - t0) * 1000.0)
                self.assertIsNone(d)
            median_ms = statistics.median(samples_ms)
            self.assertLess(median_ms, 0.5, f"median poll latency {median_ms:.3f} ms >= 0.5 ms")

    def test_poll_with_held_partial_tail_is_fast_and_side_effect_free(self) -> None:
        with tempfile.TemporaryDirectory() as tmpd:
            steer_file = Path(tmpd) / "steer.jsonl"
            steer_file.write_bytes(b'{"command": "abor')
            chan = LiveSteerChannel(steer_file)
            samples_ms = []
            for _ in range(200):
                t0 = time.perf_counter()
                self.assertIsNone(chan.poll())
                samples_ms.append((time.perf_counter() - t0) * 1000.0)
            self.assertLess(statistics.median(samples_ms), 0.5)
            self.assertEqual(chan._offset, 0)


if __name__ == "__main__":
    unittest.main()
