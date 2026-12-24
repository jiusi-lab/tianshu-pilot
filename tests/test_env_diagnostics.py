#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Environment-diagnostic error classification tests (platform-independent).

Regression guard for the misleading capture error observed on a real machine: the macOS
ScreenCaptureKit proxy deadlocked host-wide (`SLWindowListCreateImageProxying` -> `semaphore_wait`),
every `CGWindowListCreateImage` call returned an empty image after a ~60 s stall, yet screen recording
was still granted. The old message blamed the permission dialog, sending users after a fix that was
already in place. These cases must stay distinguishable and must remain importable on Linux CI.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = SKILL_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from drivers.macos_driver import classify_empty_capture_error


class EmptyCaptureClassificationTest(unittest.TestCase):
    def test_granted_capture_reports_stalled_not_permission(self) -> None:
        """Screen recording granted + empty frame => stalled proxy, never a permission prompt."""
        err = classify_empty_capture_error(True)
        msg = str(err)
        self.assertIn("ENV_SCREENCAPTURE_STALLED", msg)
        self.assertNotIn("ENV_SCREEN_RECORDING_DENIED", msg)
        # Must NOT tell the user their permission is missing when it is not.
        self.assertNotIn("permission is missing", msg)
        self.assertNotIn("check Screen Recording permission", msg)
        # Must name a recovery path that actually works for a host-wide deadlock.
        self.assertIn("reboot", msg.lower())

    def test_missing_grant_reports_permission_denied(self) -> None:
        """Missing grant keeps its own precise code so the two causes never get conflated."""
        err = classify_empty_capture_error(False)
        msg = str(err)
        self.assertIn("ENV_SCREEN_RECORDING_DENIED", msg)
        self.assertNotIn("ENV_SCREENCAPTURE_STALLED", msg)

    def test_two_causes_are_mutually_exclusive(self) -> None:
        stalled = str(classify_empty_capture_error(True))
        denied = str(classify_empty_capture_error(False))
        self.assertNotEqual(stalled, denied)

    def test_classifier_is_a_runtimeerror(self) -> None:
        self.assertIsInstance(classify_empty_capture_error(True), RuntimeError)
        self.assertIsInstance(classify_empty_capture_error(False), RuntimeError)

    def test_stalled_hint_points_at_independent_probe(self) -> None:
        """The hint must reference `screencapture`, whose capture path is independent of CGWindowList."""
        self.assertIn("screencapture", str(classify_empty_capture_error(True)))

    def test_screen_locked_takes_precedence_over_stalled_proxy(self) -> None:
        """A locked screen must report ENV_MACOS_SCREEN_LOCKED, never tell the user to reboot."""
        err = classify_empty_capture_error(True, screen_locked=True)
        msg = str(err)
        self.assertIn("ENV_MACOS_SCREEN_LOCKED", msg)
        self.assertNotIn("ENV_SCREENCAPTURE_STALLED", msg)
        self.assertNotIn("reboot", msg.lower())


if __name__ == "__main__":
    unittest.main(verbosity=2)
