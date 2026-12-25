"""Regression tests for the desktop toggle and its local IPC bridge."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import omni_daemon as daemon


class DesktopBootstrap(unittest.TestCase):
    def test_desktop_and_orb_find_the_same_managed_interpreter(self):
        shared = '".local/share/omni-ui-pilot/venv/bin/python3"'
        for name in ("OmniPilotBar.m", "OmniJarvisHUD.m"):
            source = (ROOT / "desktop" / "macos" / name).read_text()
            self.assertGreaterEqual(source.find(shared), 0, name)
            self.assertLess(source.index(shared), source.index('"/opt/homebrew/bin/python3"'), name)
        build = (ROOT / "scripts" / "build_macos_app.sh").read_text()
        self.assertEqual(build.find('build_jarvis_hud.sh" || true'), -1)

    @unittest.skipUnless(shutil.which("bash") and os.name == "posix", "requires Bash")
    def test_only_desktop_setup_prepares_the_shared_runtime(self):
        # Stub both Python executables and the build, with an isolated HOME. No installs or network.
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            scripts = root / "scripts"
            scripts.mkdir()
            setup = scripts / "setup_skill.sh"
            shutil.copyfile(ROOT / "scripts" / setup.name, setup)
            def command(path, body):
                path.parent.mkdir(exist_ok=True, parents=True)
                path.write_text("#!/bin/sh\n" + body + "\n")
                path.chmod(0o755)
            command(root / "bin/uname", "echo Darwin")
            command(scripts / "build_macos_app.sh", 'echo build >> "$HOME/calls"')
            for name, location in (("cli", ".venv"), ("desktop", ".local/share/omni-ui-pilot/venv")):
                runtime = root / location
                command(runtime / "bin/python3", 'echo ' + name + ' "$1" >> "$HOME/calls"')
                (runtime / "pyvenv.cfg").touch()
            env = {"HOME": folder, "PATH": str(root / "bin") + os.pathsep + os.environ["PATH"]}
            for args in ([], ["--with-desktop-app"], ["--with-app"]):
                (root / "calls").write_text("")
                subprocess.run(["bash", str(setup)] + args, env=env, check=True,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=12)
                calls = (root / "calls").read_text().splitlines()
                self.assertIn("cli -c", calls)
                self.assertEqual("desktop -c" in calls, bool(args))
                self.assertEqual("build" in calls, bool(args))
                if args:
                    self.assertLess(calls.index("desktop -c"), calls.index("build"))


class HudLifecycle(unittest.TestCase):
    def setUp(self):
        self.server = daemon.OmniWarmDaemon(idle_timeout_sec=1)
        self.state = dict(running=False, visible=False, installed=True, ok=True)
        for name, value in [
            ("jarvis_hud_status", lambda: self.state.copy()),
            ("start_jarvis_hud", self.start),
            ("stop_jarvis_hud", self.stop),
        ]:
            patcher = mock.patch.object(daemon, name, side_effect=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ, OMNI_NO_AUTO_JARVIS_HUD="")
        env.start()
        self.addCleanup(env.stop)

    def start(self):
        self.state.update(running=True, visible=True)
        return self.state.copy()

    def stop(self):
        self.state.update(running=False, visible=False)
        return self.state.copy()

    def request(self, action="restore", enabled=True):
        msg = dict(__hud_action=action, enabled=enabled, request_id=8)
        reply = self.server.handle_request({"op": "probe-remote", "nodes": [msg]})
        self.assertTrue(reply.get("probes"), "No HUD acknowledgment from local bridge")
        data = reply["probes"][0]
        self.assertEqual(data.get("__hud_result"), 8, "not a HUD result")
        return data

    def test_restore_enabled_on_first_launch_and_after_unexpected_exit(self):
        self.assertTrue(self.request()["visible"])
        self.stop()
        self.assertTrue(self.request()["visible"])
        self.assertEqual(daemon.start_jarvis_hud.call_count, 2)

    def test_restore_off_and_explicit_toggle(self):
        self.assertFalse(self.request(enabled=False)["running"])
        daemon.start_jarvis_hud.assert_not_called()
        self.assertTrue(self.request("toggle")["running"])
        self.assertFalse(self.request("toggle", False)["running"])
        daemon.stop_jarvis_hud.assert_called_once()

    def test_no_auto_does_not_disable_manual_control(self):
        with mock.patch.dict(os.environ, OMNI_NO_AUTO_JARVIS_HUD="1"):
            self.assertFalse(self.request()["running"])
            self.assertTrue(self.request("toggle")["running"])

    def test_console_handoff_recovers_only_a_missing_helper(self):
        self.assertTrue(self.request("handoff")["visible"])
        self.state.update(visible=False)
        self.assertFalse(self.request("handoff")["visible"])
        self.assertTrue(self.state["running"])
        daemon.start_jarvis_hud.assert_called_once()
        daemon.stop_jarvis_hud.assert_not_called()

    def test_handoff_respects_opt_out_and_never_changes_preferences(self):
        with mock.patch.dict(os.environ, OMNI_NO_AUTO_JARVIS_HUD="1"):
            self.assertTrue(self.request("handoff")["auto_disabled"])
        self.assertFalse(self.request("handoff", False)["running"])
        daemon.start_jarvis_hud.assert_not_called()
        daemon.stop_jarvis_hud.assert_not_called()

    def test_concurrent_restore_is_idempotent(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.request(), range(8)))
        self.assertTrue(all(r["visible"] for r in results))
        daemon.start_jarvis_hud.assert_called_once()

    def test_missing_helper_and_retry(self):
        daemon.start_jarvis_hud.side_effect = [
            dict(ok=False, installed=False, running=False, error="jarvis_hud_binary_missing"),
            dict(ok=True, installed=True, running=True, visible=True),
        ]
        result = self.request()
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "jarvis_hud_binary_missing")
        self.assertTrue(self.request("toggle")["visible"])

    def test_launch_exception_is_reported(self):
        daemon.start_jarvis_hud.side_effect = OSError("could not launch")
        result = self.request()
        self.assertFalse(result["ok"])
        self.assertTrue(result.get("error"))

    def test_invalid_request_cannot_toggle(self):
        self.assertFalse(self.request("toggle", "false")["ok"])
        self.assertFalse(self.request("unknown")["ok"])
        daemon.start_jarvis_hud.assert_not_called()
        daemon.stop_jarvis_hud.assert_not_called()


class DeferredControls(unittest.TestCase):
    """Only touch a disposable queue, never the signed-in user's tasks."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        patcher = mock.patch.object(Path, "home", return_value=home)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.queue = home / ".cache/omni-ui-pilot/deferred_unlock_queue.json"
        self.queue.parent.mkdir(parents=True, exist_ok=True)
        self.queue.write_text(json.dumps([{"deferred_id": "a"}, {"deferred_id": "b"}]))
        self.server = daemon.OmniWarmDaemon(idle_timeout_sec=1)

    def clear(self, ids):
        node = {"__v34_action": "night_deferred_clear", "request_id": 17, "expected_ids": ids}
        reply = self.server.handle_request({"op": "probe-remote", "nodes": [node]})
        self.assertEqual(len(reply["probes"]), 1)
        ack = reply["probes"][0]
        self.assertEqual(ack["__deferred_clear_result"], 17)
        self.assertEqual(ack["ok"], reply["ok"])
        return ack

    def test_only_confirmation_for_current_queue_can_clear(self):
        original = self.queue.read_bytes()
        for ids in (None, [], ["a", "c"], ["a"], "all"):
            self.assertFalse(self.clear(ids)["ok"])
            self.assertEqual(self.queue.read_bytes(), original)
        reply = self.clear(["a", "b"])
        self.assertTrue(reply["ok"])
        self.assertEqual(reply["removed"], 2)
        self.assertEqual(json.loads(self.queue.read_text()), [])
        self.assertFalse(self.clear(["a", "b"])["ok"])

    def test_queue_write_error_is_not_success(self):
        original = self.queue.read_bytes()
        with mock.patch("night_shift._save_deferred_list", side_effect=OSError("write error")):
            self.assertFalse(self.clear(["a", "b"])["ok"])
        self.assertEqual(self.queue.read_bytes(), original)

    def test_replay_keeps_new_items_and_rejects_concurrent_replay_or_clear(self):
        import night_shift
        seen = []

        def dispatch(item):
            seen.append(item["deferred_id"])
            if len(seen) == 1:
                self.assertFalse(night_shift.replay_deferred_unlock_tasks(lambda _: {})["ok"])
                self.assertFalse(self.clear(["a", "b"])["ok"])
                night_shift.enqueue_deferred_unlock_task("new task")
            return {"status": "PASS"}

        with mock.patch("night_shift.is_macos_screen_locked", return_value=False):
            result = night_shift.replay_deferred_unlock_tasks(dispatch)
        self.assertEqual(seen, ["a", "b"])
        self.assertEqual(result["remaining"], 1)
        self.assertEqual([x["goal"] for x in night_shift.list_deferred_unlock_tasks()], ["new task"])


class HudProcess(unittest.TestCase):
    def test_first_ping_does_not_require_ocr_or_voice(self):
        source = """
import sys
import omni_daemon
reply = omni_daemon.OmniWarmDaemon(idle_timeout_sec=1).handle_request({"op": "ping"})
assert reply["ok"] and reply["supports_jarvis"]
assert not {"Vision", "Quartz", "ocr_engine", "live_steer", "stream_copilot"}.intersection(sys.modules)
"""
        subprocess.run([sys.executable, "-B", "-c", source], cwd=ROOT / "scripts",
                       check=True, timeout=15)

    @unittest.skipUnless(sys.platform == "darwin", "macOS WindowServer")
    def test_menu_or_another_process_is_not_a_visible_panel(self):
        import Quartz
        menu = dict(kCGWindowOwnerPID=23, kCGWindowAlpha=1, kCGWindowLayer=101,
                    kCGWindowBounds={"Height": 450})
        panel = dict(menu, kCGWindowLayer=Quartz.kCGFloatingWindowLevel)
        with mock.patch.object(Quartz, "CGWindowListCopyWindowInfo", return_value=[
            menu, dict(panel, kCGWindowOwnerPID=55), dict(panel, kCGWindowAlpha=0)
        ]):
            self.assertFalse(daemon._hud_visible(23))
        with mock.patch.object(Quartz, "CGWindowListCopyWindowInfo", return_value=[panel]):
            self.assertTrue(daemon._hud_visible(23))

    @unittest.skipUnless(sys.platform == "darwin", "macOS PID files")
    def test_missing_temp_pid_recovers_from_native_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / ".cache" / "omni-ui-pilot"
            cache.mkdir(parents=True)
            (cache / "jarvis_hud.pid").write_text("8103")
            with mock.patch.object(Path, "home", return_value=Path(tmp)), \
                    mock.patch.object(daemon, "jarvis_hud_pid_path", return_value=Path(tmp) / "absent"), \
                    mock.patch.object(daemon, "_is_hud_process", side_effect=lambda pid, _: pid == 8103), \
                    mock.patch.object(daemon, "_hud_visible", return_value=True):
                self.assertEqual(daemon.jarvis_hud_status()["pid"], 8103)

    @unittest.skipUnless(sys.platform == "darwin", "macOS process identity")
    def test_reused_pid_is_not_a_hud(self):
        with tempfile.TemporaryDirectory() as tmp:
            pidfile = Path(tmp) / "hud.pid"
            pidfile.write_text(str(os.getpid()))
            with mock.patch.object(Path, "home", return_value=Path(tmp)), \
                    mock.patch.object(daemon, "jarvis_hud_pid_path", return_value=pidfile):
                self.assertFalse(daemon.jarvis_hud_status()["running"])

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for the WebKit state test")
    def test_toolbar_waits_for_real_window_and_rejects_stale_results(self):
        page = (ROOT / "desktop/macos/ui/index.html").read_text()
        self.assertFalse('id="chipHudTxt">磁堆开' in page)
        logic = page[page.index("function renderHudChip("):page.index("function runRemoteWarmAction(")]
        js = """
const assert = require('assert').strict;
const STATE = { hud_orb: true, hudStatus: null, hudRequest: 0, hudPending: false };
const chip = {addEventListener: (event,cb) => chip.click = cb}, label = {};
const closeBtn = {addEventListener: (event,cb) => closeBtn.click = cb};
const document = {getElementById: id => ({chipHud: chip, hideBtn: closeBtn}[id] || label)};
let hides = 0;
function hideConsoleWindow() { hides++; }
let last, message;
function postNative(act, data) { if (act === 'probeRemote') last = data.nodes[0]; }
function setTelemetry(txt) { message = txt; }
""" + logic + """
requestHud('restore');
assert.notEqual(label.textContent,'磁堆开');
const first = last.request_id;
receiveHud({__hud_result: first, ok: false, installed: false, running: false});
assert.notEqual(label.textContent,'磁堆开');
chip.click();
assert.equal(last.enabled,true);
receiveHud({__hud_result: last.request_id, ok:true, running:true, visible:true});
assert.equal(label.textContent,'磁堆开');
receiveHud({__hud_result:first, running:false, visible:false});
assert.equal(label.textContent,'磁堆开');
chip.click();
assert.equal(last.enabled,false);
receiveHud({__hud_result:last.request_id, ok:true, running:false, visible:false});
assert.equal(label.textContent,'磁堆关');
chip.click();
receiveHud({__hud_result:last.request_id, ok:true, running:true, visible:false});
assert.notEqual(label.textContent,'磁堆开');
chip.click();
assert.equal(last.enabled,true);
receiveHud({__hud_result:last.request_id, ok:true, running:true, visible:true});
assert.equal(label.textContent,'磁堆开');
observeHud({jarvis_hud_observed:10, jarvis_hud_running:true, jarvis_hud_visible:false});
assert.equal(label.textContent,'已隐藏');
observeHud({jarvis_hud_observed:9, jarvis_hud_running:true, jarvis_hud_visible:true});
assert.equal(label.textContent,'已隐藏');
observeHud({jarvis_hud_observed:11, jarvis_hud_running:true, jarvis_hud_visible:true});
observeHud({jarvis_hud_observed:12, jarvis_hud_running:false, jarvis_hud_visible:false});
assert.equal(last.__hud_action,'restore');
assert.equal(STATE.hudPending,true);
receiveHud({__hud_result:last.request_id, ok:true, running:true, visible:true});
closeBtn.click({});
assert.equal(last.__hud_action,'handoff');
assert.equal(hides,0);
receiveHud({__hud_result:last.request_id-1,ok:true,running:true,visible:true});
assert.equal(hides,0);
receiveHud({__hud_result:last.request_id,ok:false,running:false,error:'timeout'});
assert.equal(hides,0);
assert.equal(label.textContent,'重试');
chip.click();
receiveHud({__hud_result:last.request_id,ok:true,running:true,visible:true});
closeBtn.click({});
receiveHud({__hud_result:last.request_id,ok:true,running:true,visible:true});
assert.equal(hides,1);
assert.equal(STATE.hud_orb,true);
chip.click();
receiveHud({__hud_result:last.request_id,ok:true,running:false,visible:false});
closeBtn.click({});
assert.equal(hides,2);
assert.equal(STATE.hud_orb,false);

STATE.hud_orb = true;
STATE.hudStatus = {ok:false, error:"daemon_offline"};
observeHud({jarvis_hud_observed:13,jarvis_hud_running:false,jarvis_hud_visible:false});
assert.equal(STATE.hudPending,true);
assert.equal(last.__hud_action, "restore");
receiveHud({__hud_result:last.request_id,ok:false,error:"timeout"});
observeHud({jarvis_hud_observed:14,jarvis_hud_running:false,jarvis_hud_visible:false});
assert.equal(STATE.hudPending,false);
assert.equal(label.textContent,'重试');
closeBtn.click({});
assert.equal(hides,2);
assert.equal(last.__hud_action,'handoff');
receiveHud({__hud_result:last.request_id,ok:true,running:true,visible:true});
assert.equal(hides,3);

"""
        subprocess.run(["node", "-e", js], check=True, timeout=5)


@unittest.skipUnless(os.environ.get("OMNI_TEST_WEB") == "1", "opt-in offline Chromium smoke")
class HudWebUI(unittest.TestCase):
    """Exercise both real pages offline. The bridge records commands but never executes them."""

    def test_console_and_orb(self):
        import signal
        from drivers.web_driver import PlaywrightWebDriver

        def interrupt(*_):
            raise KeyboardInterrupt

        handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
        with mock.patch.dict(os.environ, OMNI_CDP_URL=""):
            browser = PlaywrightWebDriver(headless=True, browser_channel="chromium")
        try:
            for sig in handlers:
                signal.signal(sig, interrupt)
            page = browser._ensure_page()
            page.context.set_offline(True)
            page.emulate_media(reduced_motion="reduce")
            page.set_default_timeout(10000)
            page.add_init_script("""
                window.actions = [];
                const bridge = {postMessage: msg => window.actions.push(msg)};
                window.webkit = {messageHandlers: {omni: bridge, jarvis: bridge}};
                window.AudioContext = window.webkitAudioContext = undefined;
            """)
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            ui = ROOT / "desktop" / "macos" / "ui"
            sample = "核对 1.005、7.001 和《天书》"
            compose = """el => {
                el.dispatchEvent(new CompositionEvent("compositionstart"));
                el.dispatchEvent(new KeyboardEvent("keydown", {key:"Enter",isComposing:true}));
                el.dispatchEvent(new CompositionEvent("compositionend"));
                el.dispatchEvent(new KeyboardEvent("keydown", {key:"Enter"}));
            }"""

            def messages(action):
                return page.evaluate("a => actions.filter(m => m.action === a)", action)

            page.set_viewport_size({"width": 680, "height": 440})
            page.goto((ui / "index.html").as_uri())
            page.evaluate("__omniBridge.hydrate({hud_orb:true, background_mode:true})")
            goal = page.locator("#goalInput")
            goal.fill(sample)
            goal.evaluate(compose)
            self.assertFalse(messages("run"))
            page.wait_for_timeout(120)
            for _ in range(2):  # A rapid second Enter must not start another task.
                goal.press("Enter")
            self.assertEqual([m["input"] for m in messages("run")], [sample])
            self.assertTrue(page.locator("#stopBtn").is_enabled())
            page.evaluate("__omniBridge.setRunning(false)")
            page.locator("#appInput").fill("Another target")
            page.locator("#qaReplayLast").click()
            self.assertEqual(len(messages("run")), 1)
            self.assertIn("核对", page.locator("#telMsg").inner_text())
            page.evaluate("""() => {
                requestHud("restore");
                __omniBridge.onRunResult({status:"PASS",summary:"测试结果".repeat(60),
                    six_clocks_ms:{capture_ms:50,dispatch_ms:100,verify_ms:40}});
                __omniBridge.onRemoteProbes({probes:[{__hud_result:STATE.hudRequest,
                    ok:true,running:true,visible:true}]});
            }""")
            self.assertEqual(page.locator("#telTag").inner_text(), "PASS")
            self.assertTrue(page.locator("#qaOpenReport").evaluate(
                "el => el.getBoundingClientRect().bottom <= innerHeight"))
            page.evaluate("__omniBridge.onDaemonReady({ok:false})")
            self.assertIn("重启", page.locator("#telMsg").inner_text())
            self.assertEqual(page.locator("#chipHudTxt").inner_text(), "重试")
            page.locator("#chipHud").click()
            self.assertEqual(len(messages("restartDaemon")), 1)

            page.evaluate("""() => {
                STATE.remoteNodes = Array.from({length: 22}, (_,i) => ({
                    id:"test-"+i, platform:"linux", name:"演示 "+i, ssh_target:"test.invalid"
                }));
                __omniBridge.onDoctorResult({paused_browser_session:{task_name:"示例"}});
            }""")
            page.locator("#btnScopeRemote").click()
            page.set_viewport_size({"width": 680, "height": 548})
            page.locator("#remotePopover .pop-scroll").evaluate("el => el.scrollTop = el.scrollHeight")
            self.assertTrue(page.locator("#btnShowAddNode").evaluate(
                "el => el.getBoundingClientRect().bottom <= innerHeight"))
            page.locator("#btnShowAddNode").click()
            self.assertTrue(page.locator("#newNodeName").is_visible())
            page.keyboard.press("Escape")
            self.assertFalse(page.locator("#remotePopover").is_visible())

            page.evaluate("""__omniBridge.onDoctorResult({
                night_shift:{deferred_unlock_count:2,deferred_unlock_ids:["a","b"]}
            })""")
            clear = page.locator("#clearDeferredBtn")
            clear.click()
            self.assertTrue(page.locator("#cancelDeferredBtn").evaluate("el => el === document.activeElement"))
            page.keyboard.press("Escape")
            self.assertTrue(clear.is_visible())
            pending = "msgs => msgs.flatMap(m => m.nodes || []).filter(n => n.__v34_action === 'night_deferred_clear')"
            self.assertFalse(page.evaluate(pending, messages("probeRemote")))
            page.evaluate("omniV34Action('night_deferred_clear')")
            page.locator("#confirmDeferredBtn").click()
            requests = page.evaluate(pending, messages("probeRemote"))
            self.assertEqual(len(requests), 1)
            self.assertEqual(requests[0]["expected_ids"], ["a", "b"])
            page.evaluate("""id => __omniBridge.onRemoteProbes({probes:[
                {__deferred_clear_result:id,ok:false}]})""", requests[0]["request_id"])
            self.assertTrue(clear.is_visible())
            self.assertIn("失败", page.locator("#pendingStrip").inner_text())

            page.set_viewport_size({"width": 674, "height": 240})
            page.goto((ui / "jarvis_orb.html").as_uri())
            page.evaluate("__jarvis.onNativeCoreTap()")
            draft = page.locator("#whisperInput")
            draft.fill(sample)
            draft.evaluate(compose)
            self.assertFalse(messages("ask"))
            page.evaluate("__jarvis.onState({state:'working'})")
            self.assertFalse(draft.is_visible())
            self.assertIn("WORKING", page.locator("#kickerTxt").inner_text())
            page.evaluate("__jarvis.onNativeCoreTap(); __jarvis.onNativeCoreTap()")
            self.assertEqual(len(messages("bargeIn")), 1)
            self.assertEqual(draft.input_value(), sample)
            page.wait_for_timeout(160)
            draft.press("Enter")
            self.assertEqual([m["text"] for m in messages("ask")], [sample])
            page.evaluate("__jarvis.onState({state:'idle'})")
            page.wait_for_timeout(250)
            frames = "__jarvis.getPerfMetrics().frame_count"
            count = page.evaluate(frames)
            page.wait_for_timeout(280)
            self.assertEqual(page.evaluate(frames), count)

            # Headless tabs stay visible. Exercise the page's actual visibility
            # handler with a local fixture, keeping the real animation clock.
            page.emulate_media(reduced_motion="no-preference")
            page.wait_for_function(f"n => {frames} > n + 3", arg=count)
            page.evaluate("""() => {
                Object.defineProperty(document, 'hidden', {configurable:true, value:true});
                document.dispatchEvent(new Event('visibilitychange'));
            }""")
            count = page.evaluate(frames)
            page.wait_for_timeout(250)
            self.assertEqual(page.evaluate(frames), count)
            page.evaluate("""() => {
                delete document.hidden;
                document.dispatchEvent(new Event('visibilitychange'));
            }""")
            page.wait_for_function(f"n => {frames} > n + 3", arg=count)
            self.assertFalse(errors)
        finally:
            browser.close()
            for sig, handler in handlers.items():
                signal.signal(sig, handler)


if __name__ == "__main__":
    unittest.main()
