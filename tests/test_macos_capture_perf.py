#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Regression guard for the macOS RAM-capture / AX-tree performance work (v2.5.2).

Split on purpose so Linux CI (``pip install Pillow`` only) still exercises the real logic:

* Pure-Pillow protocol tests (``resize_pil_for_ram`` / ``encode_prepared_to_ram`` /
  ``encode_pil_to_ram`` / ``compute_dhash64_from_pil``) ALWAYS run.
* Anything that needs Quartz / Accessibility is guarded by ``unittest.skipUnless`` and an
  additional runtime stall probe: on a host where ``CGWindowListCreateImage`` deadlocks in
  the ScreenCaptureKit proxy (30 s+) the live test skips instead of failing.
"""

from __future__ import annotations

import io
import sys
import threading
import time
import unittest
from pathlib import Path

from PIL import Image, ImageDraw

SKILL_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = SKILL_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from protocol import (  # noqa: E402
    compute_dhash64_from_pil,
    encode_pil_to_ram,
    encode_prepared_to_ram,
    hamming_distance64,
    resize_pil_for_ram,
)

try:  # Linux CI: no Quartz, pure Pillow tests below must still run.
    import Quartz  # type: ignore  # noqa: F401

    QUARTZ_AVAILABLE = True
except Exception:  # pragma: no cover - exercised on Linux CI
    Quartz = None  # type: ignore
    QUARTZ_AVAILABLE = False

try:
    from drivers import macos_driver as _mac_mod  # noqa: F401

    MACOS_NATIVE = bool(getattr(_mac_mod, "HAS_QUARTZ", False)) and bool(getattr(_mac_mod, "HAS_NATIVE_AX", False))
except Exception:  # pragma: no cover
    _mac_mod = None  # type: ignore
    MACOS_NATIVE = False

LIVE_APPS = ("Finder", "访达", "Antigravity", "OmniPilot", "页问浏览器")

# Raw AX roles that represent something the user can operate (click / type / press).
INTERACTIVE_RAW_ROLES = frozenset(
    {
        "AXButton", "AXTextField", "AXSecureTextField", "AXSearchField", "AXTextArea",
        "AXCheckBox", "AXRadioButton", "AXPopUpButton", "AXComboBox", "AXMenuButton",
        "AXDisclosureTriangle", "AXIncrementor", "AXSlider", "AXTabGroup", "AXRadioGroup",
        "AXMenuItem", "AXLink",
    }
)


def _pattern_image(width: int, height: int, mode: str = "RGB") -> Image.Image:
    """Deterministic structured picture (gradient + blocks) - dHash-stable across resampling."""
    base = Image.linear_gradient("L").resize((width, height))
    rgb = Image.merge("RGB", (base, base.rotate(0), Image.new("L", (width, height), 90)))
    draw = ImageDraw.Draw(rgb)
    step = max(8, width // 12)
    for idx, x in enumerate(range(0, width, step)):
        if idx % 2 == 0:
            draw.rectangle([x, 0, x + step // 2, height // 3], fill=(250, 30, 30))
    for idx, y in enumerate(range(height // 2, height, max(8, height // 10))):
        if idx % 2 == 0:
            draw.rectangle([0, y, width // 2, y + max(4, height // 30)], fill=(20, 220, 60))
    if mode != "RGB":
        rgb = rgb.convert(mode)
    return rgb


def _is_macos_screen_locked() -> bool:
    if not QUARTZ_AVAILABLE or Quartz is None:
        return False
    fn = getattr(Quartz, "CGSessionCopyCurrentDictionary", None)
    if not callable(fn):
        return False
    try:
        sess = fn() or {}
        return bool(sess.get("CGSSessionScreenIsLocked", False))
    except Exception:
        return False


def _call_with_timeout(fn, timeout_s: float):
    """Run fn in a daemon thread. Returns (finished, value, error).

    finished=False means the host call is wedged (ScreenCaptureKit proxy / AX lock) - callers
    turn that into ``self.skipTest`` rather than a false failure.
    """
    box = {}

    def _target():
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - re-raised in caller thread
            box["error"] = exc

    worker = threading.Thread(target=_target, daemon=True)
    worker.start()
    worker.join(timeout_s)
    if worker.is_alive():
        return False, None, None
    if "error" in box:
        raise box["error"]
    return True, box.get("value"), None


class ResizeForRamTest(unittest.TestCase):
    def test_large_image_is_downscaled_to_max_long_edge(self) -> None:
        big = _pattern_image(1200, 800)
        small = resize_pil_for_ram(big, max_long_edge=300)
        self.assertEqual(max(small.size), 300)
        self.assertEqual(small.size, (300, 200))
        self.assertEqual(small.mode, "RGB")

        tall = _pattern_image(300, 900)
        tall_small = resize_pil_for_ram(tall, max_long_edge=150)
        self.assertEqual(tall_small.size, (50, 150))

    def test_max_long_edge_nonpositive_returns_original(self) -> None:
        img = _pattern_image(400, 300)
        self.assertIs(resize_pil_for_ram(img, max_long_edge=0), img)
        self.assertIs(resize_pil_for_ram(img, max_long_edge=-8), img)

    def test_smaller_than_max_long_edge_is_not_upscaled(self) -> None:
        img = _pattern_image(120, 80)
        out = resize_pil_for_ram(img, max_long_edge=896)
        self.assertEqual(out.size, (120, 80))

    def test_non_rgb_modes_do_not_crash(self) -> None:
        for mode in ("L", "P", "RGBA", "LA", "CMYK"):
            with self.subTest(mode=mode):
                img = _pattern_image(640, 320, mode=mode)
                out = resize_pil_for_ram(img, max_long_edge=200)
                self.assertEqual(max(out.size), 200)
                self.assertEqual(out.mode, mode)


class EncodeToRamTest(unittest.TestCase):
    def test_encode_prepared_to_ram_jpeg(self) -> None:
        img = _pattern_image(320, 200)
        data, w, h = encode_prepared_to_ram(img, fmt="JPEG", quality=82)
        self.assertEqual((w, h), img.size)
        self.assertIsInstance(data, (bytes, bytearray))
        self.assertGreater(len(data), 0)
        with Image.open(io.BytesIO(data)) as decoded:
            self.assertEqual(decoded.format, "JPEG")
            self.assertEqual(decoded.size, img.size)

    def test_encode_prepared_to_ram_png_keeps_alpha(self) -> None:
        img = _pattern_image(160, 120, mode="RGBA")
        data, w, h = encode_prepared_to_ram(img, fmt="PNG")
        self.assertEqual((w, h), (160, 120))
        with Image.open(io.BytesIO(data)) as decoded:
            self.assertEqual(decoded.format, "PNG")
            self.assertEqual(decoded.size, (160, 120))
            self.assertEqual(decoded.mode, "RGBA")

    def test_encode_prepared_to_ram_rgba_as_jpeg_converts_to_rgb(self) -> None:
        img = _pattern_image(64, 48, mode="RGBA")
        data, w, h = encode_prepared_to_ram(img, fmt="JPEG", quality=80)
        self.assertEqual((w, h), (64, 48))
        with Image.open(io.BytesIO(data)) as decoded:
            self.assertEqual(decoded.format, "JPEG")
            self.assertEqual(decoded.size, (64, 48))


class DHashTest(unittest.TestCase):
    def test_same_image_twice_is_identical(self) -> None:
        img = _pattern_image(500, 320)
        self.assertEqual(compute_dhash64_from_pil(img), compute_dhash64_from_pil(img))

    def test_dhash_before_and_after_downscale_are_close(self) -> None:
        big = _pattern_image(1600, 1000)
        small = resize_pil_for_ram(big, max_long_edge=400)
        d_big = compute_dhash64_from_pil(big)
        d_small = compute_dhash64_from_pil(small)
        self.assertLess(
            hamming_distance64(d_big, d_small),
            12,
            f"dHash drifted too far across downscale: {d_big} vs {d_small}",
        )


class EncodePilToRamCrossPlatformContractTest(unittest.TestCase):
    """Other drivers (windows/linux/web/harmony/tabbit) rely on encode_pil_to_ram's (bytes, w, h)."""

    def test_returned_dimensions_match_decoded_bytes_and_max_long_edge_applies(self) -> None:
        cases = [
            ((4032, 3024), 1280, "RGB"),
            ((1000, 300), 320, "RGB"),
            ((301, 1000), 896, "RGBA"),
            ((50, 40), 1280, "RGB"),   # smaller than the edge: must NOT be upscaled
            ((700, 500), 0, "RGB"),    # 0 = keep original resolution
        ]
        for size, edge, mode in cases:
            with self.subTest(size=size, edge=edge, mode=mode):
                img = _pattern_image(*size, mode=mode)
                data, w, h = encode_pil_to_ram(img, max_long_edge=edge, fmt="JPEG", quality=80)
                with Image.open(io.BytesIO(data)) as decoded:
                    self.assertEqual((w, h), decoded.size)
                    self.assertEqual(decoded.format, "JPEG")
                if edge and max(size) > edge:
                    self.assertEqual(max(w, h), edge)
                else:
                    self.assertEqual((w, h), size)

    def test_png_output_dimensions_match_decoded_bytes(self) -> None:
        img = _pattern_image(900, 600, mode="RGBA")
        data, w, h = encode_pil_to_ram(img, max_long_edge=300, fmt="PNG")
        with Image.open(io.BytesIO(data)) as decoded:
            self.assertEqual((w, h), decoded.size)
            self.assertEqual(decoded.size, (300, 200))
            self.assertEqual(decoded.format, "PNG")


class CaptureRoutingTest(unittest.TestCase):
    def test_cold_tree_budget_preserves_content_and_warm_limit(self):
        budget = _mac_mod._within_ax_budget
        self.assertTrue(budget(.26, 9, 60, True))
        self.assertTrue(budget(.32, 39, 60, True))
        self.assertFalse(budget(.26, 9, 60, False))
        self.assertFalse(budget(.35, 48, 60, True))
        self.assertFalse(budget(.35, 12, 12, True))
        self.assertFalse(budget(.86, 27, 60, True))
        self.assertTrue(budget(.92, 2, 60, False))
        self.assertFalse(budget(1.46, 1, 60, True))

    def _driver(self, engine="", ping=None, version="15.7.2", locked=False):
        import os
        from unittest import mock
        quartz = mock.Mock()
        quartz.CGSessionCopyCurrentDictionary.return_value = {"CGSSessionScreenIsLocked": locked}
        quartz.CGPreflightScreenCaptureAccess.return_value = True
        quartz.CGDisplayCopyDisplayMode.return_value = None
        for patcher in (
            mock.patch.dict(os.environ, {"OMNI_MACOS_CAPTURE_ENGINE": engine, "OMNI_SIMULATE_SCREEN_LOCKED": ""}),
            mock.patch.multiple(_mac_mod, Quartz=quartz, HAS_QUARTZ=True, AppKit=None, HAS_NATIVE_AX=True),
            mock.patch.object(_mac_mod._platform, "mac_ver", return_value=(version, (), "")),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        driver = _mac_mod.MacOSDriver()
        driver._realtime_frontmost_pid_and_name = lambda: (999, "Fixture")
        driver._host_bridge_rpc = mock.Mock(return_value=ping)
        return driver

    def test_foreground_activation_ignores_larger_windows_with_same_title(self):
        from types import SimpleNamespace
        from unittest import mock
        driver = self._driver()
        driver.background_mode = False
        def win(pid, name, title, width):
            return SimpleNamespace(pid=pid, app_name=name, title=title, bounds=(0, 0, width, 650))
        driver.list_windows = lambda: [win(12, "Chrome", "微信", 1690), win(13, "企业微信", "微信", 1420),
                                       win(14, "微信", "微信", 1010)]
        driver._realtime_frontmost_pid_and_name = lambda: (14, "微信")
        driver._focus_by_title_bar_click = mock.Mock(return_value=False)
        with mock.patch.object(_mac_mod, "AX", None), mock.patch.object(_mac_mod.subprocess, "run") as launch, \
                mock.patch.object(_mac_mod.time, "sleep"):
            driver.focus_app("WeChat")
        driver._focus_by_title_bar_click.assert_not_called()
        launch.assert_not_called()

    def test_healthy_sck_beats_a_stalling_authorized_quartz_call(self):
        driver = self._driver(ping={"ok": True, "app_scr": True, "sck_available": True})
        for _ in range(2):
            self.assertTrue(driver.doctor()["host_bridge_active"])
            self.assertTrue(driver._use_host_capture_bridge)
        _mac_mod.Quartz.CGWindowListCreateImage.assert_not_called()
        driver._host_bridge_rpc.return_value = None
        self.assertEqual(driver.doctor()["screen_capture_mode"], "quartz_direct")

    def test_first_capture_without_doctor_avoids_deprecated_api(self):
        from unittest import mock
        driver = self._driver(ping={"ok": True, "app_scr": True, "sck_available": True})
        driver.list_windows = lambda: [mock.Mock(is_frontmost=True, window_id="32", bounds=(2, 3, 400, 300))]
        driver._capture_cgimage_via_host_bridge = mock.Mock(return_value="image")
        _mac_mod.Quartz.CGImageGetWidth.return_value = 400
        self.assertEqual(driver._capture_target_cgimage()[0], "image")
        _mac_mod.Quartz.CGWindowListCreateImage.assert_not_called()

    def test_unavailable_bridge_locked_screen_and_explicit_engine(self):
        healthy = {"ok": True, "app_scr": True, "sck_available": True}
        for engine, ping, locked in [
                ("", None, False), ("", dict(healthy, app_scr=False), False),
                ("", dict(healthy, sck_available=False), False),
                ("", healthy, True), ("screencapture", healthy, False), ("quartz", healthy, False)]:
            with self.subTest(engine=engine, ping=ping, locked=locked):
                driver = self._driver(engine, ping, locked=locked)
                doc = driver.doctor()
                self.assertFalse(doc["host_bridge_active"])
                if engine == "screencapture":
                    self.assertEqual(doc["screen_capture_mode"], "screencapture_cli_fallback")
                if locked or engine:
                    driver._host_bridge_rpc.assert_not_called()


    def test_bridge_loss_falls_back_only_with_local_permission_for_same_window(self):
        from unittest import mock
        for permitted in (True, False):
            with self.subTest(permitted=permitted):
                driver = self._driver(ping={"ok": True, "app_scr": True, "sck_available": True})
                driver.background_mode = False
                _mac_mod.Quartz.CGPreflightScreenCaptureAccess.return_value = permitted
                self.assertTrue(driver.doctor()["host_bridge_active"])
                driver._host_bridge_rpc.return_value = None
                driver.list_windows = lambda: [mock.Mock(is_frontmost=True, window_id="32", bounds=(2, 3, 400, 300))]
                driver._capture_cgimage_via_screencapture_cli = mock.Mock(return_value="recovered")
                _mac_mod.Quartz.CGImageGetWidth.return_value = 400
                if permitted:
                    self.assertEqual(driver._capture_target_cgimage()[0], "recovered")
                    driver._capture_cgimage_via_screencapture_cli.assert_called_once_with(
                        window_id=32, bounds=(2, 3, 400, 300), mode="window")
                else:
                    with self.assertRaises(RuntimeError):
                        driver._capture_target_cgimage()
                    driver._capture_cgimage_via_screencapture_cli.assert_not_called()
                _mac_mod.Quartz.CGWindowListCreateImage.assert_not_called()


    def test_chat_capture_does_not_match_other_application_titles(self):
        from types import SimpleNamespace
        from unittest import mock
        driver = self._driver(ping={"ok": True, "app_scr": True, "sck_available": True})
        def window(pid, owner, title):
            return SimpleNamespace(pid=pid, app_name=owner, title=title, window_id=str(pid),
                                   bounds=(0, 0, 780, 540), is_frontmost=False)
        windows = [window(7, "Browser", "微信"), window(8, "企业微信", "会话"), window(9, "微信", "群聊")]
        driver.list_windows = lambda: windows
        driver._capture_cgimage_via_host_bridge = mock.Mock(return_value="image")
        _mac_mod.Quartz.CGImageGetWidth.return_value = 780
        self.assertEqual(driver._resolve_target_pid("WeChat"), 9)
        self.assertEqual(driver._resolve_target_pid("企业微信"), 8)
        self.assertEqual(driver._capture_target_cgimage("WeChat")[5].pid, 9)
        self.assertEqual(driver._capture_target_cgimage("企业微信")[5].pid, 8)
        self.assertEqual(driver._capture_target_cgimage("WeChat")[-1], windows)
        windows.pop()
        self.assertEqual(driver._resolve_target_pid("WeChat"), 0)
        with self.assertRaisesRegex(RuntimeError, "ENV_TARGET_WINDOW_NOT_FOUND"):
            driver._capture_target_cgimage("WeChat")


class PopoverOCRTest(unittest.TestCase):
    def test_search_popover_uses_composited_pixels_and_roi_coordinates(self):
        """Run the macOS popup PNG conversion on every host, including Linux CI."""
        from unittest.mock import Mock, patch

        driver = _mac_mod.MacOSDriver()
        driver._capture_target_cgimage = Mock(return_value=(object(), -20, 60, 100, 80, object(), 0))
        driver._has_front_same_pid_popovers = Mock(return_value=True)
        driver._composite_same_pid_popovers = lambda img, win: Image.new("RGBA", img.size, "red")
        quartz, vision, foundation = Mock(), Mock(), Mock()
        quartz.CGImageGetWidth.return_value = 200
        quartz.CGImageGetHeight.return_value = 160
        quartz.CGImageGetBytesPerRow.return_value = 800
        quartz.CGDataProviderCopyData.return_value = bytes(800 * 160)
        handler = vision.VNImageRequestHandler.alloc.return_value.initWithData_options_.return_value
        handler.performRequests_error_.return_value = (True, None)
        vision.VNRecognizeTextRequest.alloc.return_value.init.return_value.results.return_value = []
        with patch.multiple(_mac_mod, HAS_VISION_OCR=True, Quartz=quartz, Vision=vision, Foundation=foundation):
            result = driver._get_vision_observations("WeChat", roi_norm=(0, 0.25, 0.5, 0.75))
        self.assertEqual(result[2:], (-20, 80, 50, 40))
        png, size = foundation.NSData.dataWithBytes_length_.call_args.args
        self.assertEqual(len(png), size)
        with Image.open(io.BytesIO(png)) as img:
            self.assertEqual(img.size, (100, 80))
            self.assertEqual(img.getpixel((0, 0)), (255, 0, 0))


@unittest.skipUnless(QUARTZ_AVAILABLE, "requires macOS Quartz")
class MacOSLiveCaptureTest(unittest.TestCase):
    """Runs only on a Mac with a working ScreenCaptureKit proxy; skips on stalls / missing grants."""

    def test_capture_frame_contract_or_skip_on_sk_host_stall(self) -> None:
        if not MACOS_NATIVE:
            self.skipTest("Quartz / ApplicationServices not available")
        if _is_macos_screen_locked():
            self.skipTest("macOS screen is locked (CGSSessionScreenIsLocked=True)")
        from drivers.macos_driver import MacOSDriver

        drv = MacOSDriver(background_mode=True, background_target_app="Finder")
        doc = drv.doctor()
        if not doc["screen_recording_authorized"]:
            self.skipTest("macOS Screen Recording permission not granted on this host")
        t_pid = drv._resolve_target_pid("Finder")
        if t_pid <= 0 or not any(w.pid == t_pid for w in drv.list_windows()):
            self.skipTest("no visible Finder window on this host")
        # The 200 ms deadlock probe applies only to the deprecated direct call.
        # A bridge request has a bounded RPC timeout. Exercise its real payload
        # contract and fail on timeout rather than silently skipping the test.
        native_rpc = doc.get("host_bridge_active", False)
        finished, frame, err = _call_with_timeout(lambda: drv.capture_frame(max_long_edge=320), 5.0 if native_rpc else 0.2)
        if not finished and not native_rpc:
            self.skipTest("CGWindowListCreateImage stalled on this host")
        self.assertTrue(finished, "ScreenCaptureKit host bridge exceeded 5s")
        if err:
            raise err
        self.assertIsNotNone(frame)
        self.assertEqual(frame.mime_type, "image/jpeg")
        self.assertLessEqual(max(frame.frame_w, frame.frame_h), 320)
        with Image.open(io.BytesIO(frame.image_bytes)) as decoded:
            self.assertEqual(decoded.size, (frame.frame_w, frame.frame_h))

        # One warm call, then a second frame must stay within the same contract (no regressions).
        finished2, frame2, err = _call_with_timeout(lambda: drv.capture_frame(max_long_edge=896), 5.0)
        if not finished2 and not native_rpc:
            self.skipTest("CGWindowListCreateImage stalled on this host")
        self.assertTrue(finished2, "Warm ScreenCaptureKit capture exceeded 5s")
        if err:
            raise err
        self.assertEqual(max(frame2.frame_w, frame2.frame_h), 896)
        with Image.open(io.BytesIO(frame2.image_bytes)) as decoded:
            self.assertEqual(decoded.size, (frame2.frame_w, frame2.frame_h))


@unittest.skipUnless(QUARTZ_AVAILABLE, "requires macOS Quartz")
class MacOSLiveUITreeTest(unittest.TestCase):
    """Grounding quality must survive the Finder AXOutline / bulk-IPC optimisation."""

    @staticmethod
    def _is_ancestor_pid(target_pid: int) -> bool:
        """Detect when the target Electron IDE is the ancestor hosting this test process itself."""
        import os as _os
        import subprocess as _sp

        cur = _os.getpid()
        for _ in range(12):
            if cur <= 1:
                return False
            if cur == target_pid:
                return True
            try:
                out = _sp.check_output(["ps", "-p", str(cur), "-o", "ppid="], text=True, timeout=1.0).strip()
                cur = int(out) if out else 0
            except Exception:
                return False
        return False

    def _dump(self, app: str, max_nodes: int = 60):
        if not MACOS_NATIVE:
            self.skipTest("Quartz / ApplicationServices not available")
        if _is_macos_screen_locked():
            self.skipTest("macOS screen is locked (CGSSessionScreenIsLocked=True)")
        from drivers.macos_driver import MacOSDriver

        drv = MacOSDriver(background_mode=True, background_target_app=app)
        if not drv.doctor()["accessibility_authorized"]:
            self.skipTest("macOS Accessibility permission not granted on this host")
        t_pid = drv._resolve_target_pid(app)
        if t_pid <= 0:
            self.skipTest(f"app not running: {app}")
        if not any(w.pid == t_pid for w in drv.list_windows()):
            self.skipTest(f"app running in menu-bar without open window: {app}")
        started = time.perf_counter()
        finished, nodes, _ = _call_with_timeout(
            lambda: drv.dump_ui_tree(app_name=app, max_nodes=max_nodes), 15.0
        )
        if not finished:
            self.skipTest(f"AX tree dump stalled on this host ({app})")
        node_list = list(nodes or [])
        named_inter = sum(1 for n in node_list if n.name.strip() and n.raw_role in INTERACTIVE_RAW_ROLES)
        if named_inter < 3 and self._is_ancestor_pid(t_pid):
            self.skipTest(f"{app} (pid={t_pid}) is the Electron host ancestor of this test runner")
        return node_list, (time.perf_counter() - started) * 1000.0

    def test_five_apps_have_nonzero_nodes_and_named_interactive_nodes(self) -> None:
        for app in LIVE_APPS:
            with self.subTest(app=app):
                nodes, _ms = self._dump(app, max_nodes=60)
                self.assertGreater(len(nodes), 0, f"{app}: empty UI tree")
                named_interactive = [
                    n for n in nodes if n.name.strip() and n.raw_role in INTERACTIVE_RAW_ROLES
                ]
                self.assertGreaterEqual(
                    len(named_interactive),
                    3,
                    f"{app}: wants >=3 named interactive nodes, got {len(named_interactive)}",
                )

    def test_finder_ui_tree_dump_median_under_250ms(self) -> None:
        # Drive the real path via the public API so a regression in either prune step is caught.
        if not MACOS_NATIVE:
            self.skipTest("Quartz / ApplicationServices not available")
        if _is_macos_screen_locked():
            self.skipTest("macOS screen is locked (CGSSessionScreenIsLocked=True)")
        from drivers.macos_driver import MacOSDriver

        drv = MacOSDriver(background_mode=True, background_target_app="Finder")
        doc = drv.doctor()
        if not doc["accessibility_authorized"]:
            self.skipTest("macOS Accessibility permission not granted on this host")
        t_pid = drv._resolve_target_pid("Finder")
        if t_pid <= 0 or not any(w.pid == t_pid for w in drv.list_windows()):
            self.skipTest("Finder has no visible window on this host")
        # Warm-up call (also the runtime stall probe: skip when the AX host wedges).
        finished, nodes, _ = _call_with_timeout(lambda: drv.dump_ui_tree(app_name="Finder", max_nodes=60), 15.0)
        if not finished:
            self.skipTest("AX tree dump stalled on this host (Finder)")
        self.assertGreaterEqual(len(nodes), 40, "Finder tree lost grounding nodes after optimisation")
        self.assertGreaterEqual(sum(1 for n in nodes if n.name.strip()), 40)

        samples = []
        for _ in range(3):
            t0 = time.perf_counter()
            ns = drv.dump_ui_tree(app_name="Finder", max_nodes=60)
            samples.append((time.perf_counter() - t0) * 1000.0)
            self.assertGreater(len(ns), 0)
        samples.sort()
        median = samples[len(samples) // 2]
        self.assertLessEqual(median, 250.0, f"Finder dump_ui_tree median {median:.1f} ms > 250 ms")


if __name__ == "__main__":
    unittest.main()
