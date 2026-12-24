"""Offline regression: never use the real desktop or a model endpoint."""
import json
import sys
import tempfile
import unittest
import dataclasses
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from test_v253_copilot_and_web_qa import _StubStallDriver
from chunk_runner import ChunkRunner
from drivers.macos_driver import MacOSDriver
from omni_daemon import (
    OmniWarmDaemon,
    _degrade_non_ax_background_to_qt_lease,
    prepare_macos_target_session,
)
from protocol import ActionStep, UINode
import stream_copilot as sc


class BackgroundIsolation(unittest.TestCase):
    def setUp(self):
        self.d = _StubStallDriver()
        self.d.platform_name = 'macos'
        for name in ('inject_click', 'type_unicode_direct', 'paste_unicode_text', 'send_hotkey', 'focus_app'):
            setattr(self.d, name, Mock(side_effect=AssertionError(name)))
            self.addCleanup(getattr(self.d, name).assert_not_called)
        with patch('omni_daemon._ensure_macos_app_window_visible', return_value=True):
            prepare_macos_target_session(drv=self.d, goal='计算', app='Calculator', bg=True, scene_mode='office')
        self.runner = ChunkRunner(driver=self.d, target_app='Calculator', qa_mode=False, auto_escalate_focus=True, enable_jev_gate=False)

    def test_no_global_fallback_when_another_app_has_focus(self):
        for action in ('type_text', 'paste_text', 'hotkey', 'open_url', 'focus_app', 'click'):
            step = ActionStep(step_id='a', action=action, text='/4=', keys=['enter'])
            result = self.runner.execute_steps([step])
            self.assertEqual(result['executed_step_count'], 0)
            self.assertIn('ERR_BG_FOCUS_NOT_ACQUIRED', str(result['circuit_breaker_events']))
        self.assertTrue(self.d.background_mode)
        self.assertFalse(self.runner.auto_escalate_focus)

    def test_no_coordinate_retry_after_ax_failure_or_zero_change(self):
        self.d.dump_ui_tree = Mock(return_value=[UINode('k', 'button', '8', (2, 2, 30, 30))])
        self.d.perform_background_ax_click = Mock(side_effect=[False, True])
        step = ActionStep(step_id='b', action='click', selector={'role':'button', 'name':'8'})
        for count in (0, 1):
            self.assertEqual(self.runner.execute_steps([step])['executed_step_count'], count)
        self.assertEqual(self.d.perform_background_ax_click.call_count, 2)

    def test_no_cached_target_leak(self):
        daemon = OmniWarmDaemon()
        with patch('omni_daemon.create_driver', side_effect=lambda **kw: NS(platform_name='macos', background_mode=kw['background_mode'])):
            old = daemon._get_driver(platform='macos', background_mode=True, target_app='Finder')
            old.background_mode = False
            new = daemon._get_driver(platform='macos', background_mode=True, target_app='Calculator')
            self.assertIsNot(old, new)
            self.assertTrue(new.background_mode)

    def test_lost_replaced_duplicate_window_and_global_sink(self):
        d = object.__new__(MacOSDriver)
        d.strict_background = d.background_mode = True
        d._bound_window = None
        win, other = NS(pid=5, window_id='a'), NS(pid=5, window_id='b')
        d._check_bound_window([win], 5)
        for windows in ([], [win, other]):
            with self.assertRaises(RuntimeError):
                d._check_bound_window(windows, 5)
        # Navigating a single-window app can allocate a new CGWindowID. It is
        # safe to follow only when the PID still exposes one candidate window.
        self.assertIs(d._check_bound_window([other], 5), other)
        d.background_mode = False
        with self.assertRaisesRegex(RuntimeError, 'AX-only'):
            d._post_cg_event(None)

    def test_expression_and_result_independent_of_model(self):
        self.assertEqual(sc._calculator_plan('在计算器里计算 17 乘以 6', '0', '17*6=')[1], '102')
        self.assertEqual(sc._calculator_plan('接着上一题的结果再除以 3', '102', '/3=')[1], '34')
        self.assertEqual(sc._calculator_plan('把当前结果再加上 7', '34', '+7=')[1], '41')
        for bad in ('/3=/3=', '/4=', '34=', ''):
            self.assertIsNone(sc._calculator_plan('接着上一题的结果再除以 3', '102', bad))
        self.assertIsNone(sc._calculator_plan('当前结果除以0', '10', '/0='))
        self.assertIsNone(sc._calculator_plan('当前结果除以3', '128×', '/3='))
        self.assertEqual(
            sc._calculator_goal_expression('在计算器里计算 128 乘以 256', '0'),
            ('128*256=', '32768', True))
        self.assertEqual(
            sc._calculator_goal_expression('把当前结果再加上 1808', '8192'),
            ('+1808=', '10000', False))
        self.assertIsNone(sc._calculator_goal_expression('当前结果除以0', '42'))

    def test_model_done_alone_and_stale_display_refused(self):
        for item in ({'done':True}, {'action':'type_text', 'text':'/4='}):
            result = sc.dispatch_ndjson_token_stream(self.runner, [json.dumps(item)+'\n'], 1,
                goal='当前结果除以4', session_state={'calc_initial':'100'})
            self.assertFalse(result['done'])
            self.assertEqual(result['executed_step_count'], 0)

    def test_ambiguous_contact(self):
        boxes = [NS(center=(40,y),text=name) for y,name in [(65,'Contacts'),(80,'fixture'),(108,'fixture')]]
        with patch.object(sc, 'extract_ocr_boxes_from_frame', return_value=boxes):
            self.assertIsNone(sc.resolve_messaging_dropdown_contact_point(self.runner, self.d._frame, 'fixture'))
            boxes.pop()
            self.assertEqual(sc.resolve_messaging_dropdown_contact_point(self.runner, self.d._frame, 'fixture'), (40,80))

    def test_contact_snaps_to_most_used_exact_row_and_skips_forbidden_sections(self):
        boxes = [
            NS(center=(50, 70), text='目标联系人'),        # top search field, above sections
            NS(center=(50, 100), text='最常使用'),
            NS(center=(55, 130), text='目标联系人'),       # correct exact result (expected)
            NS(center=(50, 170), text='联系人'),
            NS(center=(50, 200), text='另一联系人'),
            NS(center=(50, 215), text='标签：目标联系人'), # tag lookalike must not match
            NS(center=(50, 250), text='群聊'),
            NS(center=(55, 280), text='目标联系人'),       # exact text in forbidden group section
            NS(center=(50, 320), text='功能'),
            NS(center=(55, 350), text='目标联系人'),       # bot/function result
            NS(center=(50, 390), text='聊天记录'),
            NS(center=(55, 420), text='目标联系人'),       # chat-record result
        ]
        with patch.object(sc, 'extract_ocr_boxes_from_frame', return_value=boxes):
            self.assertEqual(
                sc.resolve_messaging_dropdown_contact_point(self.runner, self.d._frame, '目标联系人'),
                (55, 130))

    def test_contact_in_forbidden_section_never_matches(self):
        boxes = [
            NS(center=(50, 100), text='最常使用'),
            NS(center=(50, 140), text='不同的人'),
            NS(center=(50, 180), text='群聊'),
            NS(center=(55, 210), text='目标联系人'),
        ]
        with patch.object(sc, 'extract_ocr_boxes_from_frame', return_value=boxes):
            self.assertIsNone(sc.resolve_messaging_dropdown_contact_point(
                self.runner, self.d._frame, '目标联系人'))

    def test_contact_most_used_survives_missing_section_heading(self):
        boxes = [
            NS(center=(50, 40), text='目标联系人'),   # top search field, filtered by y
            NS(center=(55, 80), text='目标联系人'),   # top result, header OCR missed
            NS(center=(50, 120), text='联系人'),
            NS(center=(50, 150), text='另一联系人'),
            NS(center=(50, 190), text='群聊'),
        ]
        with patch.object(sc, 'extract_ocr_boxes_from_frame', return_value=boxes):
            self.assertEqual(
                sc.resolve_messaging_dropdown_contact_point(self.runner, self.d._frame, '目标联系人'),
                (55, 80))

    def test_contact_same_name_in_two_allowed_sections_is_ambiguous(self):
        boxes = [
            NS(center=(50, 100), text='最常使用'),
            NS(center=(55, 130), text='目标联系人'),
            NS(center=(50, 170), text='联系人'),
            NS(center=(55, 200), text='目标联系人'),
        ]
        with patch.object(sc, 'extract_ocr_boxes_from_frame', return_value=boxes):
            self.assertIsNone(sc.resolve_messaging_dropdown_contact_point(
                self.runner, self.d._frame, '目标联系人'))

    def test_contact_not_unique_stops_after_first_round(self):
        self.runner.target_app = 'WeChat'
        self.d.background_target_app = 'WeChat'
        fake = {'thought': '点击目标联系人', 'done': False, 'executed_step_count': 0,
                'traces': [], 'round_notes': ['CONTACT_NOT_UNIQUE: 未能唯一定位'],
                'circuit_breaker_events': [], 'time_to_first_action_ms': 10,
                'total_round_ms': 20}
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(sc, 'resolve_api_key_from_env_or_zshrc', return_value=''), \
                patch.object(sc, '_prewarm_vlm_connection'), \
                patch.object(sc, 'stream_ndjson_steps_openai_compat', return_value=fake):
            hud = Path(tmp) / 'hud.json'
            result = sc.run_copilot_loop(
                self.runner, '在微信里给目标联系人发送消息',
                endpoint='https://example.invalid', stream_lines=True,
                max_rounds=8, hud_path=hud)
        self.assertEqual(result['status'], 'REVIEW')
        self.assertEqual(result['rounds_executed'], 1)
        self.assertIn('CONTACT_NOT_UNIQUE', result['reason'])

    def test_header_verification_invalidates_driver_ocr_cache_first(self):
        calls = []
        self.d.invalidate_ocr_cache = lambda: calls.append('invalidate')
        def dump(**kwargs):
            calls.append('dump')
            return [NS(center=(150, 10), text='目标联系人')]
        self.d.dump_ocr_boxes = dump
        ok, header = sc.verify_messaging_recipient_header(
            self.runner, self.d._frame, '目标联系人')
        self.assertTrue(ok)
        self.assertEqual(calls[:2], ['invalidate', 'dump'])

    def test_contact_click_selector_by_name_still_gets_ocr_snap(self):
        self.runner.target_app = 'WeChat'
        self.d.background_target_app = 'WeChat'
        self.runner.execute_steps = Mock(return_value={
            'step_trace': [], 'executed_step_count': 1, 'circuit_breaker_events': [],
        })
        item = {'action': 'click', 'selector': {'role': 'text', 'name': '目标联系人'}}
        with (patch.object(sc, 'verify_messaging_recipient_header', return_value=(False, 'old')),
              patch.object(sc, 'resolve_messaging_dropdown_contact_point', return_value=(111, 222))):
            sc.dispatch_ndjson_token_stream(
                self.runner, [json.dumps(item) + '\n'], 1,
                goal='给目标联系人发送消息')
        step = self.runner.execute_steps.call_args.args[0][0]
        self.assertEqual(step.selector, {'logical_desktop': [111, 222]})

    def test_contact_not_unique_retries_a_fresh_frame_before_stopping(self):
        self.runner.target_app = 'WeChat'
        self.d.background_target_app = 'WeChat'
        self.runner.execute_steps = Mock(return_value={
            'step_trace': [], 'executed_step_count': 1, 'circuit_breaker_events': [],
        })
        self.d.capture_frame = Mock(return_value=self.d._frame)
        item = {'action': 'click', 'selector': {'role': 'text', 'name': '目标联系人'}}
        with (patch.object(sc, 'verify_messaging_recipient_header', return_value=(False, 'old')),
              patch.object(sc, 'resolve_messaging_dropdown_contact_point', side_effect=[None, (321, 654)])):
            sc.dispatch_ndjson_token_stream(
                self.runner, [json.dumps(item) + '\n'], 1,
                goal='给目标联系人发送消息')
        step = self.runner.execute_steps.call_args.args[0][0]
        self.assertEqual(step.selector, {'logical_desktop': [321, 654]})
        self.assertGreaterEqual(self.d.capture_frame.call_count, 2)

    def test_error_releases_hud(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(sc,'resolve_api_key_from_env_or_zshrc',return_value=''), patch.object(sc,'_prewarm_vlm_connection'), patch.object(sc,'stream_ndjson_steps_openai_compat',side_effect=TimeoutError):
            path = Path(tmp)/'hud.json'
            with self.assertRaises(TimeoutError):
                sc.run_copilot_loop(self.runner, '计算', endpoint='https://example.invalid', stream_lines=True, hud_path=path)
            hud = json.loads(path.read_text())
            self.assertFalse(hud['active'])
            self.assertEqual(hud['status'], 'ERROR')
            self.assertTrue(hud['thought'])

    def test_ax_value_written_once(self):
        self.d.dump_ui_tree = Mock(return_value=[UINode('q', 'searchfield', 'Search', (2, 2, 30, 30))])
        self.d.perform_background_ax_set_value = Mock(return_value=True)
        step = ActionStep(step_id='q', action='paste_text', selector={'role':'searchfield','name':'Search'}, text='fixture')
        result = self.runner.execute_steps([step])
        self.assertEqual(result['executed_step_count'], 1)
        self.d.perform_background_ax_set_value.assert_called_once_with('q', 'fixture')

    def test_partial_expression_and_wrong_final_readback(self):
        self.assertEqual(sc._calculator_plan('计算12乘以6', '12×', '6=')[1], '72')
        self.assertIsNone(sc._calculator_plan('计算12乘以6', '12+', '6='))
        state = ['12×']
        def tree(**kw):
            return [UINode('display', 'text', state[0], (1,1,90,20))] + [
                UINode(k, 'button', k, (3,30,20,20)) for k in ('6', '等于')]
        self.d.dump_ui_tree = tree
        for value, expected in [('72', True), ('76', False)]:
            state[0] = '12×'
            def press(k):
                state[0] = '12×6' if k == '6' else value
                return True
            self.d.perform_background_ax_click = Mock(side_effect=press)
            ok, trace = sc._apply_calculator_plan(self.runner, '计算12乘以6', '12*6=', '12×')
            self.assertEqual(len(trace), 2)
            self.assertEqual(ok, expected)

    def test_folder_not_sidebar_or_search(self):
        self.runner.target_app = 'Finder'
        self.assertTrue(sc._verified_folder(self.runner, '在访达中显示应用程序文件夹'))
        self.assertFalse(sc._verified_folder(self.runner, '在访达中进入下载文件夹'))
        self.assertFalse(sc._verified_folder(self.runner, '在访达中进入应用程序文件夹并搜索fixture'))
        self.assertEqual(sc._finder_goal_spec('在访达中进入下载文件夹，并搜索包含 omni 的文件'), ('下载', 'omni'))

    def test_result_is_lower_row_not_expression_or_other_history(self):
        upper = dict(role='text', name='12×6', bounds=[0,10,60,20])
        lower = dict(role='text', name='72', bounds=[0,32,60,24])
        self.assertEqual(sc._calc_display([lower, upper]), '72')
        self.assertEqual(sc._calc_display([dict(upper, name='12'), lower]), '')
        self.assertEqual(sc._calc_display([upper, dict(lower, bounds=[0,12,60,24])]), '')

    def test_ax_side_effect_is_not_downgraded_when_post_read_fails(self):
        self.d.dump_ui_tree = Mock(return_value=[UINode('app', 'text', '应用程序', (4, 4, 70, 18))])
        self.d.perform_background_ax_click = Mock(return_value=True)
        frame = self.d._frame
        self.d.capture_frame = Mock(side_effect=[
            frame,
            RuntimeError('post-action frame read failed'),
            frame,
        ])
        step = ActionStep(step_id='nav', action='click', selector={'role': 'text', 'name': '应用程序'})
        result = self.runner.execute_steps([step])
        self.assertEqual(result['executed_step_count'], 1)
        trace = result['step_trace'][0]
        self.assertTrue(trace['executed'])
        self.assertFalse(trace['ok'])
        self.assertIn('post-action frame read failed', trace['error'])
        self.assertTrue(any('post_action_unverified' in x for x in result['circuit_breaker_events']))

    def test_exact_ax_macro_change_is_not_a_dead_click_or_jump(self):
        self.d.dump_ui_tree = Mock(return_value=[UINode('app', 'text', '应用程序', (4, 4, 70, 18))])
        self.d.perform_background_ax_click = Mock(return_value=True)
        f1 = self.d._frame
        f2 = dataclasses.replace(f1, dhash64=f1.dhash64 ^ ((1 << 64) - 1))
        self.d.capture_frame = Mock(side_effect=[f1, f2])
        step = ActionStep(step_id='nav', action='click',
                          selector={'role': 'text', 'name': '应用程序'}, expected_change='micro')
        result = self.runner.execute_steps([step])
        self.assertEqual(result['executed_step_count'], 1)
        self.assertTrue(result['step_trace'][0]['ok'])
        self.assertEqual(result['step_trace'][0]['circuit_breaker'], 'NONE')

    def test_duplicate_text_is_disambiguated_by_ax_action_only(self):
        from protocol import UINode
        self.d.dump_ui_tree = Mock(return_value=[
            UINode('title', 'text', '下载', (100, 10, 40, 20)),
            UINode('sidebar', 'text', '下载', (10, 120, 40, 20)),
            UINode('other', 'text', '另一项', (10, 160, 40, 20)),
        ])
        self.d.can_perform_background_ax_action = Mock(side_effect=lambda nid: nid == 'sidebar')
        self.d.perform_background_ax_click = Mock(return_value=True)
        step = ActionStep(step_id='nav', action='click', selector={'role': 'text', 'name': '下载'})
        result = self.runner.execute_steps([step])
        self.assertEqual(result['executed_step_count'], 1)
        self.d.perform_background_ax_click.assert_called_once_with('sidebar')

    def test_two_actionable_duplicates_still_refused(self):
        from protocol import UINode
        self.d.dump_ui_tree = Mock(return_value=[
            UINode('a', 'text', '下载', (100, 10, 40, 20)),
            UINode('b', 'text', '下载', (10, 120, 40, 20)),
        ])
        self.d.can_perform_background_ax_action = Mock(return_value=True)
        self.d.perform_background_ax_click = Mock(return_value=True)
        step = ActionStep(step_id='nav', action='click', selector={'role': 'text', 'name': '下载'})
        result = self.runner.execute_steps([step])
        self.assertEqual(result['executed_step_count'], 0)
        self.d.perform_background_ax_click.assert_not_called()

    def test_unique_unnamed_textfield_can_be_targeted_but_other_blank_names_cannot(self):
        self.d.dump_ui_tree = Mock(return_value=[
            UINode('win', 'window', '下载', (0, 0, 300, 200)),
            UINode('q', 'textfield', '', (120, 10, 100, 20)),
        ])
        self.d.perform_background_ax_click = Mock(return_value=True)
        ok_step = ActionStep(step_id='q', action='click',
                             selector={'role': 'textfield', 'name': ''})
        result = self.runner.execute_steps([ok_step])
        self.assertEqual(result['executed_step_count'], 1)
        self.d.perform_background_ax_click.assert_called_once_with('q')
        self.d.perform_background_ax_click.reset_mock()
        bad_step = ActionStep(step_id='b', action='click',
                              selector={'role': 'button', 'name': ''})
        result = self.runner.execute_steps([bad_step])
        self.assertEqual(result['executed_step_count'], 0)
        self.d.perform_background_ax_click.assert_not_called()

    def test_finder_search_requires_query_scope_and_visible_result_rows(self):
        self.runner.target_app = 'Finder'
        good = [
            UINode('w', 'window', '正在搜索“下载”', (0, 0, 300, 200)),
            UINode('q', 'textfield', 'omni', (120, 10, 100, 20)),
            UINode('r1', 'textfield', 'report.md', (10, 80, 100, 18)),
        ]
        self.d.dump_ui_tree = Mock(return_value=good)
        self.assertTrue(sc._finder_search_ready(
            self.runner, '在访达中进入下载文件夹，并搜索包含 omni 的文件'))
        self.assertFalse(sc._finder_search_ready(
            self.runner, '在访达中显示应用程序文件夹'))
        # A query field without a visible result row is still in progress.
        self.d.dump_ui_tree = Mock(return_value=good[:2])
        self.assertFalse(sc._finder_search_ready(
            self.runner, '在访达中进入下载文件夹，并搜索包含 omni 的文件'))
        # A file row just below the toolbar must not be mistaken for the
        # search field (real Finder: toolbar field y=454, first row y=528).
        self.d.dump_ui_tree = Mock(return_value=[
            UINode('w', 'window', '下载', (0, 0, 300, 400)),
            UINode('q', 'textfield', '', (120, 10, 100, 20)),
            UINode('row', 'textfield', 'report.md', (10, 60, 100, 18)),
        ])
        spec = sc._finder_top_band(self.d.dump_ui_tree.return_value[0])
        self.assertLess(spec, 60)

    def test_satisfied_finder_search_passes_before_calling_the_model(self):
        self.runner.target_app = 'Finder'
        self.d.background_target_app = 'Finder'
        self.d.dump_ui_tree = Mock(return_value=[
            UINode('w', 'window', '正在搜索“下载”', (0, 0, 300, 200)),
            UINode('q', 'textfield', 'omni', (120, 10, 100, 20)),
            UINode('r1', 'textfield', 'report.md', (10, 80, 100, 18)),
        ])
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(sc, 'resolve_api_key_from_env_or_zshrc', return_value=''), \
                patch.object(sc, '_prewarm_vlm_connection'), \
                patch.object(sc, 'stream_ndjson_steps_openai_compat',
                             side_effect=AssertionError('model must not be called')) as model:
            hud = Path(tmp) / 'hud.json'
            result = sc.run_copilot_loop(
                self.runner,
                '在访达中进入下载文件夹，并搜索包含 omni 的文件',
                endpoint='https://example.invalid', stream_lines=True, hud_path=hud,
            )
            model.assert_not_called()
            state = json.loads(hud.read_text())
            self.assertFalse(state['active'])
            self.assertEqual(state['status'], 'PASS')
        self.assertEqual(result['status'], 'PASS')
        self.assertTrue(result['rounds'][-1]['precheck_complete'])

    def test_deterministic_finder_search_writes_once_then_verifies(self):
        self.runner.target_app = 'Finder'
        self.d.background_target_app = 'Finder'
        state = {'value': '', 'pasted': False}
        def tree(**kw):
            name = '正在搜索“下载”' if state['pasted'] else '下载'
            rows = [UINode('r1', 'textfield', 'report.md', (10, 80, 100, 18))] if state['pasted'] else []
            return [
                UINode('w', 'window', name, (0, 0, 300, 200)),
                UINode('q', 'textfield', state['value'], (120, 10, 100, 20)),
            ] + rows
        self.d.dump_ui_tree = Mock(side_effect=tree)
        def run(steps):
            step = steps[0]
            if step.action == 'paste_text':
                state['value'] = step.text
                state['pasted'] = True
            return {
                'step_trace': [{'action': step.action, 'executed': True, 'ok': True}],
                'circuit_breaker_events': [],
            }
        self.runner.execute_steps = Mock(side_effect=run)
        session = {}
        result = sc._finder_search_via_ax(
            self.runner,
            '在访达中进入下载文件夹，并搜索包含 omni 的文件',
            session,
        )
        self.assertTrue(result['done'])
        self.assertTrue(session['finder_search_attempted'])
        self.assertTrue(session['finder_search_focus_attempted'])
        steps = [c.args[0][0] for c in self.runner.execute_steps.call_args_list]
        self.assertEqual([s.action for s in steps], ['click', 'paste_text'])
        self.assertEqual(steps[1].text, 'omni')
        self.assertEqual(steps[0].selector, {'role': 'textfield', 'name': ''})
        self.assertEqual(self.runner.execute_steps.call_count, 2)

    def test_finder_search_clicks_matching_scope_when_finder_defaults_to_this_mac(self):
        self.runner.target_app = 'Finder'
        self.d.background_target_app = 'Finder'
        mutable = {'value': '', 'scope': False, 'pasted': False}
        def tree(**kw):
            title = '正在搜索“下载”' if mutable['scope'] else '正在搜索“这台Mac”'
            rows = [UINode('r1', 'textfield', 'report.md', (10, 90, 100, 18))] \
                if mutable['scope'] and mutable['pasted'] else []
            return [
                UINode('w', 'window', title, (0, 0, 300, 400)),
                UINode('q', 'textfield', mutable['value'], (120, 10, 100, 20)),
                UINode('scope', 'radio', '“下载”', (80, 20, 50, 18)),
            ] + rows
        self.d.dump_ui_tree = Mock(side_effect=tree)
        def run(steps):
            step = steps[0]
            if step.action == 'paste_text':
                mutable['value'] = step.text
                mutable['pasted'] = True
            elif step.selector.get('role') == 'radio':
                self.assertEqual(step.selector.get('name'), '“下载”')
                mutable['scope'] = True
            return {
                'step_trace': [{'action': step.action, 'executed': True, 'ok': True}],
                'circuit_breaker_events': [],
            }
        self.runner.execute_steps = Mock(side_effect=run)
        result = sc._finder_search_via_ax(
            self.runner, '在访达中进入下载文件夹，并搜索包含 omni 的文件', {})
        self.assertTrue(result['done'])
        self.assertEqual(result['executed'], 3)
        roles = [c.args[0][0].selector.get('role')
                 for c in self.runner.execute_steps.call_args_list]
        self.assertEqual(roles, ['textfield', 'textfield', 'radio'])

    def test_new_copilot_request_replaces_stale_hud_before_doctor(self):
        with tempfile.TemporaryDirectory() as tmp:
            hud = Path(tmp) / 'hud.json'
            hud.write_text(json.dumps({'active': False, 'status': 'REVIEW', 'thought': 'stale'}))
            daemon = OmniWarmDaemon()
            fake = NS(platform_name='macos')
            seen = []
            def doctor():
                seen.append(json.loads(hud.read_text()))
                return {'screen_locked': True}
            fake.doctor = doctor
            with patch.object(daemon, '_get_driver', return_value=fake):
                result = daemon.handle_request({
                    'op': 'copilot', 'platform': 'macos', 'goal': '在访达中显示下载文件夹',
                    'app': 'Finder', 'background_mode': True, 'hud_file': str(hud),
                })
            self.assertTrue(seen)
            self.assertEqual(seen[0]['status'], 'RUN')
            self.assertTrue(seen[0]['active'])
            self.assertEqual(result['status'], 'REVIEW')
            final = json.loads(hud.read_text())
            self.assertFalse(final['active'])

    def test_prepare_background_reopens_closed_window_without_activation(self):
        with patch('omni_daemon._ensure_macos_app_window_visible', return_value=True) as reopen:
            eff_app, eff_bg, snap = prepare_macos_target_session(
                self.d, '打开微信窗口', 'WeChat', True, 'office')
        self.assertEqual(eff_app, 'WeChat')
        self.assertTrue(eff_bg)
        self.assertIsNone(snap)
        reopen.assert_called_once_with('WeChat', self.d, allow_foreground=False)
        self.assertTrue(self.d.strict_background)
        self.assertTrue(self.d.background_mode)

    def test_explicit_atomic_restore_is_not_ax_only(self):
        self.d.atomic_restore_fallback = True
        with patch('omni_daemon._ensure_macos_app_window_visible', return_value=True) as reopen:
            eff_app, eff_bg, _ = prepare_macos_target_session(
                self.d, '打开微信窗口', 'WeChat', True, 'office')
            self.assertFalse(self.d.strict_background)
            self.assertTrue(eff_bg)
            self.assertTrue(self.d.background_mode)
            reopen.assert_called_once_with('WeChat', self.d, allow_foreground=False)

    def test_atomic_restore_runner_uses_one_step_replan(self):
        self.d.atomic_restore_fallback = True
        with patch('omni_daemon._ensure_macos_app_window_visible', return_value=True):
            prepare_macos_target_session(self.d, '打开微信窗口', 'WeChat', True, 'office')
        self.d.background_target_app = 'WeChat'
        runner = ChunkRunner(driver=self.d, target_app='WeChat', qa_mode=False,
                             auto_escalate_focus=False, enable_jev_gate=False)
        self.assertFalse(runner.ax_only)
        self.assertTrue(runner.single_step_replan)
        runner.execute_steps = Mock(return_value={
            'step_trace': [], 'executed_step_count': 1, 'circuit_breaker_events': [],
        })
        items = [
            {'action': 'click', 'selector': {'role': 'button', 'name': 'A'}},
            {'action': 'click', 'selector': {'role': 'button', 'name': 'B'}},
        ]
        result = sc.dispatch_ndjson_token_stream(
            runner, [json.dumps(x) + '\n' for x in items], 1, goal='打开微信窗口')
        self.assertEqual(runner.execute_steps.call_count, 1)
        self.assertEqual(result['executed_step_count'], 1)

    def test_atomic_restore_foreground_lease_is_restored_after_click(self):
        d = _StubStallDriver()
        d.platform_name = 'macos'
        d.atomic_restore_fallback = True
        d.background_mode = True
        d.strict_background = False
        d.snapshot_user_desktop_state = Mock(return_value={'previous': 'desktop'})
        d.restore_user_desktop_state = Mock()
        d.focus_app = Mock()
        d.inject_click = Mock()
        runner = ChunkRunner(driver=d, target_app='WeChat', qa_mode=False,
                             auto_escalate_focus=False, enable_jev_gate=False)
        step = ActionStep(step_id='atomic-click', action='click',
                          selector={'norm_1000': [500, 500]})
        result = runner.execute_steps([step])
        self.assertEqual(result['executed_step_count'], 1)
        d.snapshot_user_desktop_state.assert_called_once()
        d.restore_user_desktop_state.assert_called_once_with({'previous': 'desktop'})
        d.focus_app.assert_called_once_with('WeChat')
        d.inject_click.assert_called_once()
        self.assertTrue(d.background_mode)

    def test_background_reopen_is_background_only(self):
        with patch('omni_daemon._has_visible_window_for_app', side_effect=[False, True]), \
                patch('omni_daemon.subprocess.run') as run_mock, \
                patch('omni_daemon.time.sleep'):
            ok = __import__('omni_daemon')._ensure_macos_app_window_visible(
                'WeChat', self.d, allow_foreground=False)
        self.assertTrue(ok)
        self.assertEqual(run_mock.call_args.args[0], ['open', '-g', '-a', 'WeChat'])
        self.assertEqual(run_mock.call_count, 1)

    def _guard_runner(self, frontmost_seq):
        d = _StubStallDriver()
        d.platform_name = 'macos'
        d.background_mode = False
        d.verify_frontmost_matches = Mock(side_effect=frontmost_seq)
        d.focus_app = Mock()
        return ChunkRunner(driver=d, target_app='WeChat', qa_mode=False,
                           auto_escalate_focus=False, enable_jev_gate=False)

    def test_keyboard_guard_reactivates_target_once_before_refusing(self):
        # Our own floating panel can win the activation race once; the guard
        # must retry instead of aborting a verified run.
        runner = self._guard_runner([(False, 'frontmost_mismatch'), (True, 'WeChat')])
        runner._assert_target_frontmost_before_keyboard()
        runner.driver.focus_app.assert_called_once_with('WeChat')
        self.assertEqual(runner.driver.verify_frontmost_matches.call_count, 2)

    def test_keyboard_guard_still_refuses_when_reactivation_fails(self):
        runner = self._guard_runner([(False, 'frontmost_mismatch'), (False, 'frontmost_mismatch')])
        with self.assertRaisesRegex(RuntimeError, 'ERR_BG_FOCUS_NOT_ACQUIRED'):
            runner._assert_target_frontmost_before_keyboard()
        runner.driver.focus_app.assert_called_once_with('WeChat')

    def test_title_bar_focus_point_avoids_traffic_lights(self):
        point = MacOSDriver._pick_title_bar_point((200.0, 140.0, 1000.0, 800.0))
        self.assertEqual(point, (736.0, 150.0))   # centre of the strip, 10pt down
        # Missing / degenerate windows are never clicked blindly.
        self.assertIsNone(MacOSDriver._pick_title_bar_point(None))
        self.assertIsNone(MacOSDriver._pick_title_bar_point((0.0, 0.0, 10.0, 10.0)))

    def test_title_bar_focus_avoids_own_floating_panel_occlusion(self):
        # Real incident: the OmniPilot HUD panel sits above the middle of the
        # WeChat window, so a centre click hit our own non-activating panel and
        # WeChat never became frontmost.
        bounds = (213.0, 126.0, 1444.0, 953.0)
        panel = (620.0, 91.0, 680.0, 420.0)
        point = MacOSDriver._pick_title_bar_point(bounds, [panel])
        self.assertIsNotNone(point)
        x, y = point
        self.assertEqual(y, 136.0)
        self.assertGreaterEqual(x, 297.0)
        self.assertLess(x, 620.0)      # strictly left of the occluding panel
        # A strip that is fully covered yields no point instead of a blind click.
        self.assertIsNone(MacOSDriver._pick_title_bar_point(bounds, [(0.0, 0.0, 4000.0, 4000.0)]))

    def test_background_non_ax_app_auto_uses_qt_lease(self):
        def _stub():
            return NS(atomic_restore_fallback=False, strict_background=True,
                      snapshot_user_desktop_state=lambda: {'prev': 1})

        wechat = _stub()
        self.assertTrue(_degrade_non_ax_background_to_qt_lease(wechat, 'WeChat', True))
        self.assertTrue(wechat.atomic_restore_fallback)
        self.assertFalse(wechat.strict_background)

        # AX-native apps keep pure background mode untouched.
        finder = _stub()
        self.assertFalse(_degrade_non_ax_background_to_qt_lease(finder, 'Finder', True))
        self.assertFalse(finder.atomic_restore_fallback)
        self.assertTrue(finder.strict_background)

        # Foreground runs and already-leased drivers are never rewritten.
        foreground = _stub()
        self.assertFalse(_degrade_non_ax_background_to_qt_lease(foreground, 'WeChat', False))
        self.assertFalse(foreground.atomic_restore_fallback)
        leased = NS(atomic_restore_fallback=True, strict_background=False,
                    snapshot_user_desktop_state=lambda: {})
        self.assertFalse(_degrade_non_ax_background_to_qt_lease(leased, 'WeChat', True))

    def test_copilot_missing_window_reports_review_not_error(self):
        fake = NS(platform_name='macos')
        fake.doctor = lambda: {'screen_locked': False, 'accessibility_authorized': True,
                               'screen_recording_authorized': True}
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(OmniWarmDaemon, '_get_driver', return_value=fake), \
                patch('omni_daemon._ensure_macos_app_window_visible', return_value=False), \
                patch('omni_daemon._has_visible_window_for_app', return_value=False):
            daemon = OmniWarmDaemon()
            result = daemon.handle_request({
                'op': 'copilot', 'platform': 'macos', 'goal': '打开微信窗口',
                'app': 'WeChat', 'background_mode': True,
                'hud_file': str(Path(tmp) / 'hud.json'),
            })
        self.assertEqual(result['status'], 'REVIEW')
        self.assertIn('可见窗口', result['verdict_reason'])

    def test_copilot_non_ax_background_stops_with_actionable_review(self):
        fake = NS(platform_name='macos')
        fake.doctor = lambda: {'screen_locked': False, 'accessibility_authorized': True,
                               'screen_recording_authorized': True}
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(OmniWarmDaemon, '_get_driver', return_value=fake), \
                patch('omni_daemon._ensure_macos_app_window_visible', return_value=True), \
                patch('omni_daemon._has_visible_window_for_app', return_value=True):
            daemon = OmniWarmDaemon()
            result = daemon.handle_request({
                'op': 'copilot', 'platform': 'macos', 'goal': '打开微信窗口',
                'app': 'WeChat', 'background_mode': True,
                'hud_file': str(Path(tmp) / 'hud.json'),
            })
        self.assertEqual(result['status'], 'REVIEW')
        self.assertIn('后台免抢', result['verdict_reason'])

    def test_deterministic_finder_folder_uses_actionable_sidebar_row(self):
        self.runner.target_app = 'Finder'
        self.d.background_target_app = 'Finder'
        mutable = {'title': '应用程序'}
        def tree(**kw):
            return [
                UINode('w', 'window', mutable['title'], (0, 0, 300, 200)),
                UINode('sidebar', 'text', '下载', (10, 120, 60, 18)),
            ]
        self.d.dump_ui_tree = Mock(side_effect=tree)
        self.d.can_perform_background_ax_action = Mock(return_value=True)
        def run(steps):
            step = steps[0]
            self.assertEqual(step.action, 'click')
            self.assertEqual(step.selector, {'role': 'text', 'name': '下载'})
            mutable['title'] = '下载'
            return {
                'step_trace': [{'action': 'click', 'executed': True, 'ok': True}],
                'circuit_breaker_events': [],
            }
        self.runner.execute_steps = Mock(side_effect=run)
        result = sc._finder_enter_folder_via_ax(
            self.runner, '在访达中显示下载文件夹，不打开任何文件', {})
        self.assertTrue(result['done'])
        self.assertEqual(result['executed'], 1)
        # Both the folder scope title and query must remain exact.
        self.d.dump_ui_tree = Mock(return_value=[
            UINode('w', 'window', '正在搜索“应用程序”', (0, 0, 300, 200)),
            UINode('q', 'textfield', 'omni', (120, 10, 100, 20)),
            UINode('r1', 'textfield', 'report.md', (10, 80, 100, 18)),
        ])
        self.assertFalse(sc._finder_search_ready(
            self.runner, '在访达中进入下载文件夹，并搜索包含 omni 的文件'))

    def test_ax_nonzero_attempt_is_executed_and_state_readback_can_pass(self):
        self.runner.target_app = 'Finder'
        self.d.background_target_app = 'Finder'
        self.d.dump_ui_tree = Mock(return_value=[
            UINode('w', 'window', '应用程序', (0, 0, 300, 200)),
            UINode('app', 'text', '应用程序', (10, 60, 60, 18)),
        ])
        self.d.perform_background_ax_click = Mock(return_value=False)
        self.d.last_ax_attempted = True
        self.d.last_ax_error = 'AX action attempted with non-zero result (AXOpen -25205)'
        item = {'action': 'click', 'selector': {'role': 'text', 'name': '应用程序'}}
        result = sc.dispatch_ndjson_token_stream(
            self.runner,
            [json.dumps(item) + '\n'],
            1,
            goal='在访达中显示应用程序文件夹，不打开任何文件',
        )
        self.assertTrue(result['done'])
        self.assertEqual(result['executed_step_count'], 1)
        self.assertTrue(result['traces'][-1]['executed'])
        self.assertTrue(any('post_action_unverified' in e
                            for e in (result['traces'][-1].get('circuit_breaker') or []))
                        or result['traces'][-1].get('circuit_breaker'))

    def test_butler_mcp_non_intrusive_router_and_silent_hud(self):
        import omni_mcp_server as mcp

        r_web = mcp.resolve_butler_non_intrusive_route(
            goal='登录测试环境查看告警页标题', app='', requested_platform='auto', background_mode=True
        )
        self.assertEqual(r_web['platform'], 'tabbit')
        self.assertTrue(r_web['background_mode'])
        self.assertFalse(r_web['keep_browser_open'])

        r_keep = mcp.resolve_butler_non_intrusive_route(
            goal='打开 https://portal.example.test/login 留给我看', app='', requested_platform='auto', background_mode=True
        )
        self.assertEqual(r_keep['platform'], 'tabbit')
        self.assertTrue(r_keep['keep_browser_open'])

        r_native = mcp.resolve_butler_non_intrusive_route(
            goal='打开计算器算一下 128 乘以 256', app='', requested_platform='auto', background_mode=True
        )
        self.assertEqual(r_native['platform'], 'macos')
        self.assertTrue(r_native['background_mode'])

        r_wechat = mcp.resolve_butler_non_intrusive_route(
            goal='在微信里给同事发一条测试通知', app='微信', requested_platform='auto', background_mode=True
        )
        self.assertEqual(r_wechat['platform'], 'macos')
        self.assertEqual(r_wechat['app'], '微信')
        self.assertTrue(r_wechat['background_mode'])

        captured_rpc = {}

        def _fake_rpc(payload, timeout_sec=30.0):
            captured_rpc.update(payload)
            return {'ok': True, 'status': 'PASS', 'platform': payload.get('platform')}

        with patch.object(mcp, '_raw_daemon_rpc', side_effect=_fake_rpc), \
                patch.object(mcp, '_load_active_settings_safe', return_value={
                    'backend': 'openai_compat',
                    'endpoint': 'https://api.example.test/v1',
                    'model': 'gpt-6-luna',
                    'api_key_env': 'OPENAI_API_KEY',
                    'permission_mode': 'standard',
                    'kb_dir': '',
                }):
            res = mcp.execute_butler_tool('omni_dispatch_task', {'goal': '访问 https://portal.example.test 查看标题'})
        self.assertTrue(res['ok'])
        self.assertEqual(captured_rpc['platform'], 'tabbit')
        self.assertTrue(captured_rpc['background_mode'])
        self.assertTrue(str(captured_rpc['hud_file']).endswith('butler_mcp_hud.json'))

    def test_5channel_hid_idle_guard_blocks_typing_collision_in_single_and_multi_step_leases(self):
        drv = MacOSDriver(background_mode=True, background_target_app='WeChat', atomic_restore_fallback=True,
                          hid_idle_threshold_sec=1.5, hid_idle_max_wait_sec=0.02)
        # Simulate live race: mouse has been still for 9.4s while user just pressed a key 0.07s ago!
        with patch.object(drv, 'read_hid_idle_seconds', return_value={
            'key_down': 0.07, 'mouse_move': 9.4, 'left_click': 9.3, 'right_click': 73.0, 'scroll': 11.0,
            'min_idle_sec': 0.07,
        }):
            with self.assertRaisesRegex(RuntimeError, 'USER_HID_BUSY_DEFERRED'):
                drv.wait_for_user_hid_idle()

        stub = _StubStallDriver()
        stub.platform_name = 'macos'
        stub.atomic_restore_fallback = True
        stub.background_mode = True
        stub.strict_background = False
        stub.snapshot_user_desktop_state = Mock(return_value={'previous': 'desktop'})
        stub.restore_user_desktop_state = Mock()
        stub.focus_app = Mock()
        stub.inject_click = Mock()
        stub.wait_for_user_hid_idle = Mock(
            side_effect=RuntimeError('ERR_BG_FOCUS_NOT_ACQUIRED: USER_HID_BUSY_DEFERRED (min_idle=0.07s < 1.50s)')
        )
        runner = ChunkRunner(driver=stub, target_app='WeChat', qa_mode=False,
                             auto_escalate_focus=False, enable_jev_gate=False)

        # Single-step atomic lease must defer cleanly without focusing or clicking
        s1 = ActionStep(step_id='s1', action='click', selector={'norm_1000': [500, 500]})
        res1 = runner.execute_steps([s1])
        self.assertEqual(res1['status'], 'REVIEW')
        self.assertEqual(res1['executed_step_count'], 0)
        self.assertIn('USER_HID_BUSY_DEFERRED', res1['verdict_reason'])
        stub.focus_app.assert_not_called()
        stub.inject_click.assert_not_called()

        # Multi-step outer atomic lease must ALSO defer cleanly into REVIEW without unhandled exception
        s2 = ActionStep(step_id='s2', action='click', selector={'norm_1000': [600, 500]})
        res2 = runner.execute_steps([s1, s2])
        self.assertEqual(res2['status'], 'REVIEW')
        self.assertEqual(res2['executed_step_count'], 0)
        self.assertIn('USER_HID_BUSY_DEFERRED', res2['verdict_reason'])
        stub.focus_app.assert_not_called()
        stub.inject_click.assert_not_called()

    def test_never_steal_focus_and_ephemeral_browser_driver_cleanup(self):
        from omni_daemon import _cleanup_ephemeral_browser_driver

        tab_drv = NS(platform_name='tabbit', close=Mock())
        _cleanup_ephemeral_browser_driver(tab_drv, keep_open=True)
        tab_drv.close.assert_not_called()
        _cleanup_ephemeral_browser_driver(tab_drv, keep_open=False)
        tab_drv.close.assert_called_once()

        web_drv = NS(platform_name='web', close=Mock())
        _cleanup_ephemeral_browser_driver(web_drv, keep_open=True)
        web_drv.close.assert_called_once()

        fake = NS(
            platform_name='macos',
            atomic_restore_fallback=False,
            strict_background=True,
            snapshot_user_desktop_state=lambda: {'prev': 1},
        )
        fake.doctor = lambda: {'screen_locked': False, 'accessibility_authorized': True,
                               'screen_recording_authorized': True}
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(OmniWarmDaemon, '_get_driver', return_value=fake), \
                patch('omni_daemon._ensure_macos_app_window_visible', return_value=True), \
                patch('omni_daemon._has_visible_window_for_app', return_value=True):
            daemon = OmniWarmDaemon()
            result = daemon.handle_request({
                'op': 'copilot', 'platform': 'macos', 'goal': '在微信发消息',
                'app': 'WeChat', 'background_mode': True, 'never_steal_focus': True,
                'hud_file': str(Path(tmp) / 'hud.json'),
            })
        self.assertEqual(result['status'], 'REVIEW')
        self.assertIn('NEVER_STEAL_FOCUS_DEFERRED', result['verdict_reason'])

    def test_tabbit_dom_readonly_and_captcha_compliant_login_fastpaths(self):
        fake_frame = _StubStallDriver().capture_frame()
        drv = NS(
            platform_name='tabbit',
            background_mode=True,
            last_page_meta={'url': 'https://portal.example.test/#/login', 'title': '安全运营平台'},
        )
        runner = ChunkRunner(driver=drv, target_app='Tabbit', qa_mode=False, enable_jev_gate=False)
        sample_tree = [
            {'role': 'tab', 'name': '密码认证'},
            {'role': 'tab', 'name': '短信认证'},
            {'role': 'textfield', 'name': '用户名'},
            {'role': 'password', 'name': '密码'},
            {'role': 'button', 'name': '登录'},
        ]

        # 1) Read-only page-load / auth-method check finishes in 0 VLM calls
        cp = sc.WorkflowCheckpointTracker()
        sess = {}
        out_ro, _, _, _ = sc._try_tabbit_dom_fast_path(
            runner=runner,
            goal='访问 https://portal.example.test/#/login 确认登录页面已加载即可，不用输入账号密码',
            nav_url='https://portal.example.test/#/login',
            tree=sample_tree,
            frame=fake_frame,
            kb_summary={},
            session_state=sess,
            cp_tracker=cp,
            hud_path=None,
            scene_mode='office',
        )
        self.assertIsNotNone(out_ro)
        self.assertEqual(out_ro['status'], 'PASS')
        self.assertEqual(out_ro['dom_fast_path'], 'readonly_page_verify')
        self.assertIn('密码认证', out_ro['reason'])
        self.assertEqual(len(cp.to_list()), 1)

        # 2) HTTP error page (502 Bad Gateway) NEVER false-passes the DOM fast-path
        drv_err = NS(
            platform_name='tabbit',
            background_mode=True,
            last_page_meta={'url': 'https://portal.example.test/#/login', 'title': '502 Bad Gateway'},
        )
        runner_err = ChunkRunner(driver=drv_err, target_app='Tabbit', qa_mode=False, enable_jev_gate=False)
        out_502, _, _, _ = sc._try_tabbit_dom_fast_path(
            runner=runner_err,
            goal='访问 https://portal.example.test/#/login 确认登录页面已加载即可，不用输入账号密码',
            nav_url='https://portal.example.test/#/login',
            tree=[{'role': 'text', 'name': '502 Bad Gateway'}],
            frame=fake_frame,
            kb_summary={},
            session_state={},
            cp_tracker=sc.WorkflowCheckpointTracker(),
            hud_path=None,
            scene_mode='office',
        )
        self.assertIsNone(out_502)

        # 3) CAPTCHA-gated login pre-fills fields and immediately pauses with REVIEW (anti-CAPTCHA compliance!)
        drv.execute_dom_login_fast_path = Mock(return_value={
            'ok': False,
            'captcha_blocked': True,
            'switched_auth_tab': True,
            'filled_fields': ['tenant', 'username', 'password'],
            'reason': 'CAPTCHA_GATE_DETECTED',
        })
        out_cap, _, _, _ = sc._try_tabbit_dom_fast_path(
            runner=runner,
            goal='登录测试环境',
            nav_url='https://portal.example.test/#/login',
            tree=sample_tree,
            frame=fake_frame,
            kb_summary={'login_profile': {'matched': True, 'tenant': 'demo_t', 'username': 'demo_u', 'has_password': True}},
            session_state={'_local_secret_vault': {'{{OMNI_KB_PASSWORD}}': 'Secret#123'}},
            cp_tracker=sc.WorkflowCheckpointTracker(),
            hud_path=None,
            scene_mode='office',
        )
        self.assertIsNotNone(out_cap)
        self.assertEqual(out_cap['status'], 'REVIEW')
        self.assertIn('CAPTCHA_GATE_DETECTED', out_cap['reason'])

        # 4) CAPTCHA-free login submits and transitions URL in 1 batch
        drv.execute_dom_login_fast_path = Mock(return_value={
            'ok': True,
            'captcha_blocked': False,
            'submitted': True,
            'filled_fields': ['username', 'password'],
            'url_before': 'https://portal.example.test/#/login',
            'url_after': 'https://portal.example.test/#/dashboard',
            'title_after': '工作台总览',
            'toast_text': '',
        })
        drv.capture_tree_and_frame = Mock(return_value=([UINode('d1', 'text', '工作台总览', (10, 10, 120, 24))], fake_frame))
        out_login, _, _, _ = sc._try_tabbit_dom_fast_path(
            runner=runner,
            goal='登录测试环境',
            nav_url='https://portal.example.test/#/login',
            tree=sample_tree,
            frame=fake_frame,
            kb_summary={'login_profile': {'matched': True, 'tenant': '', 'username': 'demo_u', 'has_password': True}},
            session_state={'_local_secret_vault': {'{{OMNI_KB_PASSWORD}}': 'Secret#123'}},
            cp_tracker=sc.WorkflowCheckpointTracker(),
            hud_path=None,
            scene_mode='office',
        )
        self.assertIsNotNone(out_login)
        self.assertEqual(out_login['status'], 'PASS')
        self.assertEqual(out_login['dom_fast_path'], 'atomic_dom_login')

    def test_workflow_checkpoint_tracker_and_safe_modal_self_healing(self):
        cp = sc.WorkflowCheckpointTracker()
        self.assertIsNotNone(cp.record('URL_NAVIGATED', 0, digest='https://portal.example.test', dhash64=11))
        # Identical duplicate stage+digest is deduplicated
        self.assertIsNone(cp.record('URL_NAVIGATED', 0, digest='https://portal.example.test', dhash64=11))
        self.assertIsNotNone(cp.record('UI_STATE_ADVANCED', 1, digest='告警列表', dhash64=29, detail='进入告警菜单'))
        self.assertEqual(len(cp.to_list()), 2)
        prompt_stalled = cp.format_prompt_context(cur_round=2, stall_streak=1)
        self.assertIn('CP-01@R0', prompt_stalled)
        self.assertIn('CP-02@R1', prompt_stalled)
        self.assertIn('CHECKPOINT RECOVERY', prompt_stalled)

        # Dangerous / ambiguous buttons must NEVER be auto-clicked by modal self-healer
        runner_mock = Mock()
        runner_mock.execute_steps = Mock(return_value={'executed_step_count': 1, 'step_trace': [{'action': 'click', 'executed': True, 'ok': True}]})
        unsafe_nodes = [
            UINode('u1', 'button', '确定', (10, 10, 60, 24)),
            UINode('u2', 'button', '删除', (80, 10, 60, 24)),
            UINode('u3', 'button', '取消', (150, 10, 60, 24)),
            UINode('u4', 'button', '授权', (220, 10, 60, 24)),
        ]
        self.assertIsNone(sc._try_self_heal_unexpected_overlay(runner_mock, unsafe_nodes, round_idx=2))
        runner_mock.execute_steps.assert_not_called()

        # Safe guide/announcement dismiss button IS auto-clicked
        safe_nodes = unsafe_nodes + [UINode('s1', 'button', '我知道了', (300, 10, 80, 24))]
        healed = sc._try_self_heal_unexpected_overlay(runner_mock, safe_nodes, round_idx=2)
        self.assertIsNotNone(healed)
        self.assertEqual(healed['dismissed_label'], '我知道了')
        runner_mock.execute_steps.assert_called_once()

    def test_kb_markdown_rejects_http_verbs_and_login_rejection_returns_review(self):
        import tempfile
        import kb_retriever as kr

        with tempfile.TemporaryDirectory() as td:
            kb_root = Path(td)
            doc = kb_root / 'portal_auth_notes.md'
            doc.write_text(
                '# 测试环境认证说明\n'
                '- 访问入口: https://198.51.100.42/#/login\n'
                '- 登录验证码接口: GET /v1/login/code\n'
                '- 登录提交接口: POST /api/auth/login\n'
                '- 默认租户: tenant_alpha\n'
                '- 测试登录账号: qa_lead / DemoPass#2026\n',
                encoding='utf-8',
            )
            meta, raw_pw = kr._extract_markdown_login_credentials(
                kb_root,
                'https://198.51.100.42/#/login',
                'portal_auth_notes.md',
                [],
            )
            self.assertEqual(meta.get('tenant'), 'tenant_alpha')
            self.assertEqual(meta.get('username'), 'qa_lead')
            self.assertEqual(raw_pw, 'DemoPass#2026')

        # DOM login fast-path must return REVIEW (never false PASS) when toast reports credential rejection
        drv = Mock()
        drv.platform_name = 'tabbit'
        drv.last_page_meta = {'url': 'https://portal.example.test/#/login', 'title': '统一认证门户'}
        drv.execute_dom_login_fast_path = Mock(return_value={
            'ok': True,
            'captcha_blocked': False,
            'submitted': True,
            'filled_fields': ['username', 'password'],
            'url_before': 'https://portal.example.test/#/login',
            'url_after': 'https://portal.example.test/#/login',
            'title_after': '统一认证门户',
            'toast_text': '用户名或密码错误',
        })
        fake_frame = sc.FramePacket(
            image_bytes=b'fake', mime_type='image/jpeg', frame_w=1440, frame_h=900,
            logical_origin_x=0.0, logical_origin_y=0.0, logical_w=1440.0, logical_h=900.0,
            scale_factor=1.0, dhash64=12345, timestamp_ms=1000,
        )
        drv.capture_tree_and_frame = Mock(return_value=([UINode('i1', 'textfield', '用户名', (10, 10, 120, 28))], fake_frame))
        runner = Mock()
        runner.driver = drv
        sample_tree = [
            {'id': 'i1', 'role': 'textfield', 'name': '请输入用户名', 'bounds': [800, 320, 240, 36]},
            {'id': 'i2', 'role': 'password', 'name': '请输入密码', 'bounds': [800, 380, 240, 36]},
        ]
        out_rej, _, _, _ = sc._try_tabbit_dom_fast_path(
            runner=runner,
            goal='登录测试环境',
            nav_url='https://portal.example.test/#/login',
            tree=sample_tree,
            frame=fake_frame,
            kb_summary={'login_profile': {'matched': True, 'tenant': '', 'username': 'demo_u', 'has_password': True}},
            session_state={'_local_secret_vault': {'{{OMNI_KB_PASSWORD}}': 'Wrong#123'}},
            cp_tracker=sc.WorkflowCheckpointTracker(),
            hud_path=None,
            scene_mode='office',
        )
        self.assertIsNotNone(out_rej)
        self.assertEqual(out_rej['status'], 'REVIEW')
        self.assertEqual(out_rej['dom_fast_path'], 'login_auth_rejected_paused')
        self.assertIn('LOGIN_AUTH_REJECTED', out_rej['reason'])

        # SPA tenant hash normalization (#/login -> #/TENANT01/login) must NEVER trigger false-PASS url_changed!
        drv.execute_dom_login_fast_path = Mock(return_value={
            'ok': True,
            'captcha_blocked': False,
            'submitted': True,
            'filled_fields': ['tenant', 'username', 'password'],
            'url_before': 'https://portal.example.test/#/login',
            'url_after': 'https://portal.example.test/#/TENANT01/login',
            'left_login_route': False,
            'title_after': '统一认证门户',
            'toast_text': '',
        })
        out_hash_still_login, next_raw, _, _ = sc._try_tabbit_dom_fast_path(
            runner=runner,
            goal='登录测试环境',
            nav_url='https://portal.example.test/#/login',
            tree=sample_tree,
            frame=fake_frame,
            kb_summary={'login_profile': {'matched': True, 'tenant': 't1', 'username': 'demo_u', 'has_password': True}},
            session_state={'_local_secret_vault': {'{{OMNI_KB_PASSWORD}}': 'Pass#123'}},
            cp_tracker=sc.WorkflowCheckpointTracker(),
            hud_path=None,
            scene_mode='office',
        )
        self.assertIsNone(out_hash_still_login)
        self.assertIsNotNone(next_raw)

    def test_dark_mode_wide_wechat_green_contact_ocr_and_typo_resilience(self):
        import glob as _glob
        import io as _io
        from PIL import Image as _Image, ImageDraw as _ImageDraw, ImageFont as _ImageFont
        from protocol import OCRBox, encode_pil_to_ram

        # 1) Header typo & trailing ⓘ icon resilience + strict anti-wrong-recipient safety
        fake_f = sc.FramePacket(
            image_bytes=b'fake', mime_type='image/png', frame_w=1578, frame_h=780,
            logical_origin_x=80.0, logical_origin_y=185.0, logical_w=1578.0, logical_h=780.0,
            scale_factor=2.0, dhash64=99, timestamp_ms=1000,
        )
        stub_drv = Mock()
        stub_drv.dump_ocr_boxes = Mock(return_value=[
            OCRBox('Q 凌飞', (145.0, 205.0, 50.0, 16.0), 0.9),
            OCRBox('朕系人', (145.0, 238.0, 42.0, 14.0), 0.5),  # 1-char Vision typo on dark-mode 11pt '联系人'
            OCRBox('凌飞 ⓘ', (148.0, 275.0, 56.0, 18.0), 0.8),  # Exact contact with WeChat 4.0 trailing info glyph
            OCRBox('群脉', (145.0, 325.0, 36.0, 14.0), 0.4),    # 1-char Vision typo on '群聊'
            OCRBox('客户端排障群', (148.0, 365.0, 120.0, 18.0), 0.9),
            OCRBox('包合：产品部-常凌飞', (148.0, 390.0, 140.0, 14.0), 0.4),  # 1-char typo on '包含：'
            OCRBox('憲着金部（9）', (145.0, 430.0, 80.0, 14.0), 0.3),
        ])
        runner = Mock()
        runner.target_app = '微信'
        runner.driver = stub_drv
        pt = sc.resolve_messaging_dropdown_contact_point(runner, fake_f, '凌飞')
        self.assertIsNotNone(pt)
        self.assertAlmostEqual(pt[1], 284.0, delta=2.0)

        # Safety check: if ONLY group subtitle '包合：产品部-常凌飞' exists (no 1-on-1 contact row), MUST return None!
        stub_drv.dump_ocr_boxes = Mock(return_value=[
            OCRBox('朕系人', (145.0, 238.0, 42.0, 14.0), 0.5),
            OCRBox('凌云', (148.0, 275.0, 46.0, 18.0), 0.8),
            OCRBox('客户端排障群', (148.0, 365.0, 120.0, 18.0), 0.9),
            OCRBox('包台；凌飞', (148.0, 390.0, 90.0, 14.0), 0.4),
        ])
        self.assertIsNone(sc.resolve_messaging_dropdown_contact_point(runner, fake_f, '凌飞'))

        # 2) Real Apple Vision Neural OCR on wide 3156x1560 (1578x780 logical) Dark-Mode WeChat green #07C160 contact
        if sys.platform == 'darwin':
            font_cands = ['/System/Library/Fonts/STHeiti Medium.ttc', '/System/Library/Fonts/Hiragino Sans GB.ttc'] + _glob.glob('/System/Library/Fonts/*.ttc')
            font_path = next((p for p in font_cands if Path(p).exists()), '')
            if font_path:
                im = _Image.new('RGB', (3156, 1560), (25, 25, 25))
                dr = _ImageDraw.Draw(im)
                f_hdr = _ImageFont.truetype(font_path, 22)
                f_nm = _ImageFont.truetype(font_path, 26)
                dr.rectangle([16, 16, 620, 1500], fill=(36, 36, 36))
                dr.rounded_rectangle([32, 26, 520, 82], radius=8, fill=(48, 48, 48))
                dr.text((76, 40), '凌飞', fill=(220, 220, 220), font=f_nm)
                dr.text((40, 108), '联系人', fill=(135, 135, 135), font=f_hdr)
                dr.text((136, 176), '凌飞', fill=(7, 193, 96), font=f_nm)
                dr.text((40, 268), '群聊', fill=(135, 135, 135), font=f_hdr)
                dr.text((136, 326), '技术交流群', fill=(220, 220, 220), font=f_nm)
                dr.text((136, 362), '包含: 凌飞', fill=(130, 130, 130), font=f_hdr)
                png_b, fw, fh = encode_pil_to_ram(im, max_long_edge=3200, fmt='PNG')
                real_dark_fp = sc.FramePacket(
                    image_bytes=png_b, mime_type='image/png', frame_w=fw, frame_h=fh,
                    logical_origin_x=80.0, logical_origin_y=185.0, logical_w=1578.0, logical_h=780.0,
                    scale_factor=2.0, dhash64=101, timestamp_ms=2000,
                )
                no_stub_runner = Mock()
                no_stub_runner.target_app = '微信'
                no_stub_runner.driver = object()
                real_pt = sc.resolve_messaging_dropdown_contact_point(no_stub_runner, real_dark_fp, '凌飞')
                self.assertIsNotNone(real_pt)
                # Contact row sits around logical_y = 185 + 176/2 + 7 = ~280 (strictly between 联系人@239 and 群聊@319)
                self.assertTrue(255.0 <= real_pt[1] <= 305.0, f'Unexpected y={real_pt[1]}')

                # 3) Duplicate exact contact ambiguity MUST fail-closed (never fall through to a coarser OCR pass!)
                im_dup = _Image.new('RGB', (3156, 1560), (25, 25, 25))
                dr_dup = _ImageDraw.Draw(im_dup)
                dr_dup.rectangle([16, 16, 620, 1500], fill=(36, 36, 36))
                dr_dup.text((40, 108), '联系人', fill=(135, 135, 135), font=f_hdr)
                dr_dup.text((136, 176), '凌飞', fill=(7, 193, 96), font=f_nm)
                dr_dup.text((560, 178), 'ⓘ', fill=(135, 135, 135), font=f_hdr)
                dr_dup.text((136, 276), '凌飞', fill=(7, 193, 96), font=f_nm)
                dr_dup.text((560, 278), 'ⓘ', fill=(135, 135, 135), font=f_hdr)
                dup_b, dfw, dfh = encode_pil_to_ram(im_dup, max_long_edge=3200, fmt='PNG')
                dup_fp = sc.FramePacket(dup_b, 'image/png', dfw, dfh, 80.0, 185.0, 1578.0, 780.0, 2.0, 102, 2001)
                self.assertIsNone(sc.resolve_messaging_dropdown_contact_point(no_stub_runner, dup_fp, '凌飞'))

                # 4) Wide dark-mode 2-char right-pane chat header ('凌飞') must NOT split into '凌 | K'
                im_hdr = _Image.new('RGB', (3156, 1560), (25, 25, 25))
                dr_hdr = _ImageDraw.Draw(im_hdr)
                f_title = _ImageFont.truetype(font_path, 30)
                dr_hdr.text((680, 38), '凌飞', fill=(228, 228, 228), font=f_title)
                hb, hfw, hfh = encode_pil_to_ram(im_hdr, max_long_edge=2560, fmt='JPEG', quality=85)
                hdr_fp = sc.FramePacket(hb, 'image/jpeg', hfw, hfh, 80.0, 185.0, 1578.0, 780.0, 2.0, 103, 2002)
                ok_h, obs_h = sc.verify_messaging_recipient_header(no_stub_runner, hdr_fp, '凌飞')
                self.assertTrue(ok_h, f'Expected exact dark-mode header match, got {obs_h!r}')


if __name__ == '__main__':
    unittest.main()
