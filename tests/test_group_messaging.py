"""WeChat group routing and send safeguards. No real chat client or network."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import stream_copilot as sc
from chunk_runner import ChunkRunner
from protocol import OCRBox
from test_v260_atomic_and_pipeline import _AtomicMockMacDriver


GOAL = "打开微信给星河研发群里发送 今天上线了！！！ 并介绍一下你自己"


def box(text, x, y, width=70):
    return OCRBox(text, (x - width / 2, y - 8, width, 16), 0.99)


class GroupRouting(unittest.TestCase):
    def test_extracts_group_and_separates_composition_request(self):
        self.assertEqual(sc.extract_messaging_recipient_from_goal(GOAL), "星河研发")
        self.assertEqual(sc.extract_messaging_message_from_goal(GOAL), "今天上线了！！！ 并介绍一下你自己")
        for phrase in ("给星河研发群里发：明天见", "向星河研发群聊中发送消息：明天见",
                       "在微信群聊「星河研发」里发送明天见", "往星河研发群内发一条消息：明天见"):
            with self.subTest(phrase=phrase):
                self.assertEqual(sc.extract_messaging_recipient_from_goal(phrase), "星河研发")
                self.assertEqual(sc.extract_messaging_message_from_goal(phrase), "明天见")

    def test_no_confusion_with_inspection_and_direct_messages(self):
        from messaging_groups import parse_group_send
        for phrase in ("排查微信里星河研发群里发的问题", "查询星河研发群里发了什么", "给小明发明天见",
                       "打开微信给小明发送请加入星河研发群", "给小明发群聊截图", "打开项目群"):
            self.assertIsNone(parse_group_send(phrase), phrase)
        self.assertEqual(sc.extract_messaging_recipient_from_goal("给小明发明天见"), "小明")

    def test_no_send_for_negation_or_multiple_groups(self):
        from messaging_groups import parse_group_send
        for phrase in ("不要给星河研发群里发送消息：测试", "给星河群和远航群发消息：测试", "先给星河群里发测试，别发送"):
            target = parse_group_send(phrase)
            self.assertTrue(target and target.review_reason, phrase)

    def test_routing_uses_first_addressee_and_ignores_quoted_instructions(self):
        from messaging_groups import parse_group_send
        for phrase in ("在微信里给星河研发群发：明天见", "帮我在微信给星河研发群发：明天见",
                       "用WeChat给星河研发群里发送：明天见"):
            parsed = parse_group_send(phrase)
            self.assertEqual((parsed.app, parsed.query, parsed.body), ("WeChat", "星河研发", "明天见"), phrase)
        p = parse_group_send("打开微信给星河群里发：“请把照片发送给远航群，谢谢”")
        self.assertIsNotNone(p)
        self.assertEqual(p.query, "星河")
        self.assertEqual(sc.group_draft(p, sc._GENERATIVE_MSG_PAYLOAD_RE), "请把照片发送给远航群，谢谢")

    def test_ambiguous_or_conditional_goals_pause_before_input(self):
        from messaging_groups import parse_group_send
        for phrase in ("不要在微信给星河群里发：测试", "别在星河群里发测试", "不用给星河群发送测试",
                       "给星河群里发：明天见，且发给远航群：再见", "给星河群发明天见，再发给远航群晚安",
                       "如果明天下雨就给星河群发取消", "为什么给星河群发送失败了", "暂时不向星河群发送明天见",
                       "请勿给星河群发送：测试", "禁止向星河群发送本月报告", "请给星河群发送测试，先不发"):
            target = parse_group_send(phrase)
            self.assertTrue(target and (target.review_reason or
                            not sc.group_draft(target, sc._GENERATIVE_MSG_PAYLOAD_RE)), phrase)

    def test_preserve_quoted_and_literal_negation_inside_the_message(self):
        from messaging_groups import parse_group_send
        for phrase, expected in (("给星河群发“请勿迟到”", "请勿迟到"),
                                 ("给星河群发送：明天不用开会", "明天不用开会"),
                                 ("给星河群发：记得取消预约", "记得取消预约"),
                                 ("给星河群发：“不要发送文件”", "不要发送文件"),
                                 ("给星河群发送：我不在办公室", "我不在办公室"),
                                 ("给星河群发：确认后别发重复的通知", None),
                                 ("请勿给星河群发“明天开会”", None),
                                 ("只写草稿，给星河群发送：明天见", None)):
            self.assertEqual(sc.group_draft(parse_group_send(phrase), sc._GENERATIVE_MSG_PAYLOAD_RE),
                             expected, phrase)

    def test_filler_words_do_not_land_in_the_draft(self):
        from messaging_groups import parse_group_send
        for goal in ("帮我给星河群发一下：你好", "给星河群发个消息说你好", "请在星河群里发一下消息，内容是你好",
                     "打开微信，给星河群发一条信息：你好", "给星河群发送：你好", "给星河群说一句话：你好"):
            self.assertEqual(parse_group_send(goal).body, "你好", goal)
        for literal in ("说个好消息", "内容是重点", "一下就完成", "说明天开放", "一条新路线"):
            p = parse_group_send("给星河群发送：" + literal)
            self.assertEqual(p.body, literal)

    def test_history_and_failure_descriptions_never_become_new_messages(self):
        from messaging_groups import parse_group_send
        for phrase in ("在微信给星河群发送的内容是什么", "昨天在星河群发送了什么", "刚才在星河群说了什么",
                       "给星河群发消息失败了", "给星河群发送失败，帮我看看", "给星河群里发错了怎么办",
                       "给星河群发了什么", "在星河群发的消息怎么没了", "我在星河群发送过消息吗",
                       "给星河群发送：测试，先别发", "不要用微信给星河群发：测试"):
            parsed = parse_group_send(phrase)
            self.assertTrue(parsed and parsed.review_reason, phrase)

    def test_distinct_english_group_titles_and_word_boundaries_do_not_merge(self):
        from messaging_groups import group_view, parse_group_send
        request = parse_group_send("给微信群「Team A」发：Now here")
        self.assertTrue(request.accepts("Team A"))
        self.assertFalse(request.accepts("TeamA"))
        frame = SimpleNamespace(logical_w=1100, logical_h=800, logical_origin_x=0, logical_origin_y=0, privacy_masked=False)
        for content, want in (("Now here", "same"), ("Nowhere", "other"), ("now here", "other")):
            view = group_view(frame, [box("Team A(18)", 425, 32), box(content, 600, 652)],
                              request, "", "Now here", .72)
            self.assertEqual(view.draft, want, content)

    def test_group_title_requires_exact_match_and_group_evidence(self):
        from messaging_groups import parse_group_send, group_header
        frame = SimpleNamespace(logical_w=1100, logical_h=800, logical_origin_x=0, logical_origin_y=0)
        intent = parse_group_send(GOAL)
        for valid in ([box("星河研发（18）", 405, 32)], [box("星河研发群", 390, 31), box("(8)", 455, 32)]):
            self.assertTrue(group_header(frame, valid, intent), valid)
        for invalid in ([box("星河研发", 390, 32)], [box("星河研发测试(8)", 420, 33)],
                        [box("星河研发(8)", 122, 32)], [box("星河研发(8)", 422, 139)],
                        [box("星河研发", 390, 30), box("(9)", 742, 30)],
                        [box("星河研发(8)", 390, 30), box("搜索聊天记录", 590, 30)]):
            self.assertFalse(group_header(frame, invalid, intent), invalid)

    def test_group_rows_reject_contacts_subtitles_history_and_duplicates(self):
        from messaging_groups import parse_group_send, group_row
        frame = SimpleNamespace(logical_w=1100, logical_h=800, logical_origin_x=0, logical_origin_y=0)
        target = parse_group_send(GOAL)
        contacts = [box("星河研发", 120, 30), box("联系人", 80, 82), box("星河研发", 140, 119)]
        groups = [box("群聊", 75, 161), box("星河研发测试群", 150, 210), box("包含：星河研发", 152, 232)]
        history = [box("聊天记录", 90, 382), box("星河研发", 136, 430)]
        hit = box("星河研发群", 128, 281)
        multiple = [hit, box("星河研发", 127, 330)]
        self.assertEqual(group_row(frame, contacts + groups + history, target)[0], "not_found")
        self.assertEqual(group_row(frame, contacts + groups + multiple + history, target)[0], "ambiguous")
        self.assertEqual(group_row(frame, contacts + groups + [hit, hit] + history, target),
                         ("unique", (128, 281), "星河研发群"))
        self.assertEqual(group_row(frame, [], target)[0], "unreadable")
        self.assertEqual(group_row(frame, [box("群聊", 90, 90), hit, box("共 20 条相关聊天记录", 123, 299)], target)[0], "not_found")

    def test_direct_body_is_not_reparsed_as_an_addressee(self):
        from messaging_groups import parse_group_send
        for text in ("给小明发项目群里发的图", "给小明发：在星河群里发的图", "给小明发送请在星河群里发公告",
                     "打开微信，查看星河群里发的消息", "看看在星河群里发送的消息", "给「小明」发测试"):
            self.assertIsNone(parse_group_send(text), text)

    def test_group_variants_negation_and_incomplete_body(self):
        from messaging_groups import parse_group_send
        for goal in ("发给星河研发群里：明天见", "给星河研发群发条消息：明天见",
                     "给微信群「星河研发」发一句话，明天见", "在星河研发群里说：明天见"):
            intent = parse_group_send(goal)
            self.assertIsNotNone(intent, goal)
            self.assertEqual((intent.query, intent.body, intent.review_reason), ("星河研发", "明天见", ""), goal)
        for goal in ("给星河群里发消息", "别给星河群发消息：测试", "先别给星河群发明天见",
                     "转发给星河群：链接", "给所有群发通知", "给星河、晨光群发消息：你好",
                     "给星河群里发：测试，再给小明发：测试", "给群里发一条消息", "给星河群里发：……"):
            intent = parse_group_send(goal)
            self.assertTrue(intent and (intent.review_reason or not sc.group_draft(intent, sc._GENERATIVE_MSG_PAYLOAD_RE)), goal)

    def test_composition_stays_local_or_waits_for_a_literal_body(self):
        from messaging_groups import parse_group_send
        for text in ("帮我写一份活动通知", "请写个总结", "介绍一下这个项目", "写一首诗", "你好，并打开网页"):
            intent = parse_group_send("给星河群里发：" + text)
            self.assertIsNone(sc.group_draft(intent, sc._GENERATIVE_MSG_PAYLOAD_RE), text)
        for text in ("大家好，顺便简短介绍一下你自己", "“大家好”并做个自我介绍"):
            intent = parse_group_send("给星河群里发：" + text)
            self.assertTrue(sc.group_draft(intent, sc._GENERATIVE_MSG_PAYLOAD_RE).startswith("大家好。我是天枢"))

    def test_bottom_toolbar_glyphs_are_not_a_draft(self):
        from messaging_groups import parse_group_send, group_view
        f = SimpleNamespace(logical_w=1518, logical_h=849, logical_origin_x=0, logical_origin_y=0, privacy_masked=False)
        b = [box("星河研发群(12)", 398, 29), box("□", 402, 816, 18), box("Aa", 446, 815, 35),
             box("◇", 488, 815, 18), box("▽", 1420, 815, 20), box("发送", 1469, 814, 26)]
        def inspect(extra):
            return group_view(f, b + extra, parse_group_send(GOAL), "星河研发群", "明天见", .664)
        self.assertEqual(inspect([]).draft, "empty")
        self.assertEqual(inspect([box("明天见", 422, 630)]).draft, "same")
        self.assertEqual(inspect([box("真实草稿", 422, 630)]).draft, "other")
        self.assertEqual(inspect([box("另一个内容", 666, 816)]).draft, "other")

    def test_merged_send_control_and_short_draft_fragments_are_distinct(self):
        from messaging_groups import parse_group_send, group_view
        f = SimpleNamespace(logical_w=1518, logical_h=849, logical_origin_x=0, logical_origin_y=0, privacy_masked=False)
        b = [box("星河研发群(12)", 398, 29), box("□", 402, 816, 18), box("Aa", 446, 815, 35)]
        def inspect(label, extra=()):
            boxes = b + [box(label, 1446, 816, 72)] + list(extra)
            return group_view(f, boxes, parse_group_send(GOAL), "星河研发群", "明天见", .664)
        for label in ("▽ 发送", "⌄ 发送", "发送(S)", "Send"):
            self.assertEqual(inspect(label).draft, "empty")
            self.assertEqual(inspect(label, [box("明天见", 425, 623)]).draft, "same")
            self.assertEqual(inspect(label, [box("OK", 710, 816, 33)]).draft, "other")
            self.assertEqual(inspect(label, [box("撤销", 425, 800, 32)]).draft, "other")
        self.assertEqual(inspect("取消发送").draft, "other")
        self.assertEqual(inspect("未发送").draft, "other")

    def test_app_in_the_body_cannot_replace_the_addressee_application(self):
        from omni_daemon import _infer_daemon_target_app
        for command, want in (("打开企业微信给星河群发：你好", "WeCom"),
                              ("打开钉钉给星河群发：微信见", "DingTalk"),
                              ("打开微信给星河群发：请看 Chrome", "WeChat")):
            self.assertEqual(_infer_daemon_target_app(command, GroupDriver()), want)

    def test_implicit_app_is_determined_by_visible_chat_clients_not_message_text(self):
        from omni_daemon import _infer_daemon_target_app
        driver = GroupDriver()
        for body in ("微信见", "请打开 Chrome", "飞书见", "请看 https://example.com/"):
            self.assertEqual(_infer_daemon_target_app("给星河群里发：" + body, driver), "WeChat")
        driver.list_windows = lambda: [SimpleNamespace(app_name="浏览器"), SimpleNamespace(app_name="WeChat"),
                                       SimpleNamespace(app_name="企业微信")]
        self.assertIsNone(_infer_daemon_target_app("给星河群里发：飞书见", driver))
        driver.list_windows = lambda: [SimpleNamespace(app_name="浏览器")]
        self.assertIsNone(_infer_daemon_target_app("给星河群里发：微信见", driver))

    def test_recent_group_must_be_independently_verified(self):
        from messaging_groups import group_row, parse_group_send
        frame = SimpleNamespace(logical_w=1518, logical_h=849, logical_origin_x=0, logical_origin_y=0)
        target = parse_group_send(GOAL)
        rows = [box("最常使用", 95, 76), box("星河研发群", 127, 123)]
        self.assertEqual(group_row(frame, rows, target)[0], "unique")
        self.assertEqual(group_row(frame, rows + [box("群聊", 85, 180), box("星河研发", 139, 222)], target)[0],
                         "ambiguous")
        self.assertEqual(group_row(frame, [box("联系人", 95, 76), rows[-1]], target)[0], "not_found")
        self.assertEqual(group_row(frame, [box("聊天记录", 95, 76), rows[-1]], target)[0], "not_found")
        self.assertEqual(group_row(frame, [box("最常使用", 96, 78), box("星河研发", 130, 126)], target)[0], "not_found")


class GroupDriver(_AtomicMockMacDriver):
    """Stateful local chat simulator. The only 'send' is an append to self.sent."""

    def __init__(self, rows=None, opened="", after_click="星河研发群(12)"):
        super().__init__()
        self.rows = rows if rows is not None else [box("联系人", 70, 80), box("星河研发", 126, 118),
                                                   box("群聊", 70, 162), box("星河研发群", 148, 216)]
        self.title = opened or "其他聊天"
        self.after_click = after_click
        self.search = False
        self.search_text = ""
        self.draft = ""
        self.sent = []
        self.change_on_draft = False
        self.hide_receipt = False
        self.broken_ocr = False
        for f in self._frames:
            f.logical_w, f.logical_h = 1100, 800

    def send_hotkey(self, keys):
        super().send_hotkey(keys)
        if list(keys) == ["cmd", "f"]:
            self.search = True
        if list(keys) == ["enter"]:
            self.sent.append(self.draft)
            self.draft = ""

    def paste_unicode_text(self, text):
        super().paste_unicode_text(text)
        if self.search:
            self.search_text = text
        else:
            self.draft = text
            if self.change_on_draft:
                self.title = "其他群（12）"

    def inject_click(self, lx, ly, button="left", click_count=1):
        super().inject_click(lx, ly, button, click_count)
        if 40 <= lx < 310 and 12 <= ly < 54:
            self.search = True
        if self.search and lx < 320 and ly > 60:
            self.search = False
            self.title = self.after_click

    def dump_ocr_boxes(self, **kwargs):
        if self.broken_ocr:
            raise RuntimeError("synthetic vision unavailable")
        out = [box(self.title, 410, 31), box("搜索", 83, 32)]
        if self.search and self.search_text:
            out.extend(self.rows)
        if self.draft:
            out.append(box(self.draft, 684, 701))
        if self.sent and not self.hide_receipt:
            out.append(box(self.sent[-1], 815, 500))
        return out


class GroupFlow(unittest.TestCase):
    def run_goal(self, driver, goal=GOAL, mode="standard", actions=(), evidence_dir=None):
        runner = ChunkRunner(driver=driver, target_app="WeChat", permission_mode=mode,
                             enable_jev_gate=False, human_authorized_actions=actions)
        with mock.patch.object(sc, "_prewarm_vlm_connection", side_effect=AssertionError("unexpected network")), \
                mock.patch.object(sc, "stream_ndjson_steps_openai_compat", side_effect=AssertionError("unexpected VLM")), \
                mock.patch.object(sc, "extract_ocr_boxes_from_frame", return_value=[]), \
                mock.patch.object(sc, "extract_sidebar_roi_ocr_boxes", return_value=[]), \
                mock.patch.object(sc, "extract_header_roi_ocr_boxes", return_value=[]), \
                mock.patch("time.sleep"):
            return sc.run_copilot_loop(runner, goal, stream_lines=True, evidence_dir=evidence_dir)

    def test_standard_drafts_once_and_waits(self):
        d = GroupDriver()
        result = self.run_goal(d)
        self.assertEqual(result["status"], "REVIEW")
        self.assertIn("safety_gate_paused", result["reason"])
        self.assertEqual(d.search_text, "星河研发")
        self.assertTrue(d.draft.startswith("今天上线了！！！"))
        self.assertIn("我是天枢", d.draft)
        self.assertNotIn("介绍一下", d.draft)
        self.assertEqual(d.sent, [])
        self.assertEqual(d.events.count("snapshot"), 1)
        self.assertEqual(sum(e[0] == "restore" for e in d.events), 1)

    def test_authorized_and_full_simulated_send_once(self):
        for mode, actions in (("standard", ["send"]), ("full", [])):
            with self.subTest(mode=mode):
                d = GroupDriver()
                result = self.run_goal(d, mode=mode, actions=actions)
                self.assertEqual(result["status"], "PASS", result["reason"])
                self.assertEqual(len(d.sent), 1)
                self.assertIn("我是天枢", d.sent[0])
                self.assertEqual(result["rounds_executed"], 1)

    def test_readonly_and_negated_request_do_not_touch_chat(self):
        for mode, goal in (("readonly", GOAL), ("full", "不要给星河研发群发消息：演练")):
            d = GroupDriver()
            self.assertEqual(self.run_goal(d, goal, mode)["status"], "REVIEW")
            self.assertEqual(d.events, [])

    def test_mismatches_never_draft(self):
        for rows, code in (([box("群聊", 80, 80), box("星河研发", 140, 150), box("星河研发", 140, 213)], "GROUP_AMBIGUOUS"),
                           ([box("联系人", 81, 80), box("星河研发", 140, 168)], "GROUP_NOT_FOUND"),
                           ([box("群聊", 81, 80), box("星河研发二群", 140, 168)], "GROUP_NOT_FOUND")):
            with self.subTest(code=code):
                d = GroupDriver(rows)
                res = self.run_goal(d, mode="full")
                self.assertEqual(res["status"], "REVIEW")
                self.assertIn(code, res["reason"])
                self.assertFalse(d.draft or d.sent or [e for e in d.events if e[0] == "click" and e[2] > 60])

    def test_wrong_open_chat_never_drafts(self):
        for title in ("星河研发群", "星河研发二群(12)", "星河研发(12)", "其他群(10)"):
            with self.subTest(title=title):
                d = GroupDriver(after_click=title)
                res = self.run_goal(d, mode="full")
                self.assertIn("BLOCK_WRONG_CHAT_RECIPIENT", res["reason"])
                self.assertFalse(d.draft or d.sent)

    def test_read_only_guard_after_draft_and_incomplete_receipt(self):
        d = GroupDriver(opened="星河研发（8）")
        d.change_on_draft = True
        result = self.run_goal(d, mode="full")
        self.assertIn("BLOCK_WRONG_CHAT_RECIPIENT", result["reason"])
        self.assertFalse(d.sent)
        self.assertFalse(d.search_text)
        d = GroupDriver(opened="星河研发（8）")
        d.hide_receipt = True
        result = self.run_goal(d, mode="full")
        self.assertEqual(result["status"], "REVIEW")
        self.assertEqual(len(d.sent), 1)
        self.assertIn("回执", result["reason"])

    def test_vision_failure_is_not_reported_as_duplicate(self):
        d = GroupDriver()
        d.broken_ocr = True
        res = self.run_goal(d, mode="full")
        self.assertEqual(res["status"], "REVIEW")
        self.assertIn("GROUP_OCR_UNAVAILABLE", res["reason"])
        self.assertFalse(d.sent or d.draft)

    def test_quoted_body_is_literal(self):
        d = GroupDriver(opened="星河研发（8）")
        res = self.run_goal(d, "给星河研发群里发：“请介绍一下你自己”")
        self.assertEqual(res["status"], "REVIEW")
        self.assertEqual(d.draft, "请介绍一下你自己")
        self.assertFalse(d.sent)

    def test_unrelated_draft_is_preserved_and_never_sent(self):
        for mode in ("standard", "full"):
            d = GroupDriver(opened="星河研发群（8）")
            d.draft = "用户编辑中的内容"
            result = self.run_goal(d, mode=mode)
            self.assertIn("GROUP_EXISTING_DRAFT", result["reason"])
            self.assertEqual(d.draft, "用户编辑中的内容")
            self.assertFalse(d.sent or [e for e in d.events if e[0] in ("paste", "hotkey")])

    def test_confirmation_reuses_verified_draft_and_refuses_changed_context(self):
        for change in ("none", "clear", "edit", "title"):
            d = GroupDriver()
            self.assertIn("safety_gate_paused", self.run_goal(d)["reason"])
            original = d.draft
            if change == "clear":
                d.draft = ""
            elif change == "edit":
                d.draft += "另加一行"
            elif change == "title":
                d.title = "其他会话（5）"
            d.events.clear()
            out = self.run_goal(d, actions=["send", "confirm_group_draft"])
            self.assertEqual(out["status"], "PASS" if change == "none" else "REVIEW", change)
            self.assertEqual(d.sent, [original] if change == "none" else [], change)
            self.assertFalse([e for e in d.events if e[0] == "paste"], change)
            self.assertFalse([e for e in d.events if e[0] == "hotkey" and e[1] != ["enter"]], change)

    def test_duplicate_visible_in_chat_cannot_be_sent_again(self):
        d = GroupDriver(opened="星河研发群（8）")
        self.assertEqual(self.run_goal(d, mode="full")["status"], "PASS")
        out = self.run_goal(d, mode="full")
        self.assertIn("GROUP_DUPLICATE", out["reason"])
        self.assertEqual(len(d.sent), 1)
        self.assertFalse(d.draft)

    def test_additional_lines_and_wrong_amount_block_send(self):
        class CorruptDraft(GroupDriver):
            def dump_ocr_boxes(self, **kw):
                boxes = super().dump_ocr_boxes(**kw)
                if self.draft:
                    boxes.append(box("不属于本次消息", 672, 720))
                return boxes

        d = CorruptDraft(opened="星河研发群(10)")
        result = self.run_goal(d, mode="full")
        self.assertIn("GROUP_DRAFT_UNVERIFIED", result["reason"])
        self.assertFalse(d.sent)
        d = GroupDriver(opened="星河研发群(10)")
        d.draft = "费用15元"
        result = self.run_goal(d, "给星河研发群里发：费用1.5元", "full")
        self.assertIn("GROUP_EXISTING_DRAFT", result["reason"])
        self.assertFalse(d.sent)

    def test_enter_alone_cannot_authorize_a_group_message(self):
        for scope in ("enter", "return", "取消发送"):
            d = GroupDriver(opened="星河研发群(10)")
            result = self.run_goal(d, actions=[scope])
            self.assertEqual(result["status"], "REVIEW")
            self.assertFalse(d.sent)

    def test_block_composition_and_unsupported_vision_before_network(self):
        for raw in ("给星河群里发送：写一份工作报告", "给星河群里发条消息", "给星河群里发送：先别发"):
            d = GroupDriver()
            self.assertEqual(self.run_goal(d, raw, "full")["status"], "REVIEW")
            self.assertFalse(d.events)

    def test_ocr_blackout_after_enter_never_confirms_delivery(self):
        class BlindAfterSend(GroupDriver):
            def dump_ocr_boxes(self, **kw):
                return [] if self.sent else super().dump_ocr_boxes(**kw)
        d = BlindAfterSend(opened="星河研发群（8）")
        result = self.run_goal(d, mode="full")
        self.assertEqual(result["status"], "REVIEW")
        self.assertEqual(len(d.sent), 1)

    def test_search_uses_empty_visible_field_without_clearing_chat(self):
        d = GroupDriver()
        res = self.run_goal(d)
        self.assertIn("safety_gate_paused", res["reason"])
        self.assertIn(("click", 83, 32), d.events)
        self.assertFalse([e for e in d.events if e[0] == "hotkey"])
        for prior in ("现有搜索词", "搜索聊天记录"):
            class Occupied(GroupDriver):
                def dump_ocr_boxes(self, **kw):
                    return [box(prior, 106, 29), box("其他聊天", 465, 29)]
            d = Occupied()
            result = self.run_goal(d, mode="full")
            self.assertEqual(result["status"], "REVIEW")
            self.assertFalse(d.sent or d.draft or [e for e in d.events if e[0] in ("paste", "hotkey", "click")])

    def test_displayed_send_error_cannot_pass(self):
        class Failed(GroupDriver):
            def dump_ocr_boxes(self, **kw):
                return super().dump_ocr_boxes(**kw) + ([box("发送失败", 815, 532)] if self.sent else [])
        d = Failed(opened="星河研发群(18)")
        self.assertEqual(self.run_goal(d, mode="full")["status"], "REVIEW")
        self.assertEqual(len(d.sent), 1)

    def test_no_group_screenshots_in_replay_directory(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            d = GroupDriver(opened="星河研发群(18)")
            result = self.run_goal(d, mode="full", evidence_dir=Path(folder))
            self.assertEqual(result["status"], "PASS")
            self.assertTrue((Path(folder) / "execution_record.json").is_file())
            self.assertFalse([p.name for p in Path(folder).rglob("*") if p.suffix in (".jpg", ".png")])

    def test_long_group_name_beats_a_pending_direct_message_in_orb(self):
        from jarvis_brain import classify_jarvis_intent
        command = "在星河远航人工智能体验交流群里说：明天见"
        route, meta = classify_jarvis_intent(command, {"pending_recipient": "小宜"})
        self.assertEqual(route, "ACT")
        self.assertEqual(meta["resolved_goal"], command)


class DesktopDispatch(unittest.TestCase):
    def dispatch(self, orb=False, goal=GOAL, mode="standard", app="", actions="", driver=None,
                 atomic=True, never_steal=False, background=True):
        import contextlib
        import tempfile
        import omni_daemon as daemon
        import jarvis_brain as brain

        d = driver or GroupDriver()
        d.atomic_restore_fallback = atomic and not never_steal
        d.strict_background = not d.atomic_restore_fallback
        d.background_mode = background
        d.doctor = lambda: {"screen_recording_authorized": True, "accessibility_authorized": True}
        host = daemon.OmniWarmDaemon()
        d.driver_opened = False
        def open_driver(**kwargs):
            d.driver_opened = True
            return d
        host._get_driver = open_driver
        host._get_watch_mgr = lambda: None
        with tempfile.TemporaryDirectory() as folder, contextlib.ExitStack() as stack:
            home = Path(folder)
            stack.enter_context(mock.patch.object(Path, "home", return_value=home))
            stack.enter_context(mock.patch.object(daemon, "_load_omni_settings_and_key", return_value=(
                dict(permission_mode=mode, background_mode=background, atomic_restore=atomic), "")))
            stack.enter_context(mock.patch.object(daemon, "resolve_api_key_from_env_or_zshrc", return_value=""))
            stack.enter_context(mock.patch.object(daemon, "append_shared_history"))
            stack.enter_context(mock.patch.object(daemon, "_ensure_macos_app_window_visible", return_value=True))
            stack.enter_context(mock.patch("night_shift.CaffeinateLease"))
            stack.enter_context(mock.patch("night_shift.is_macos_screen_locked", return_value=False))
            stack.enter_context(mock.patch("jarvis_tts.get_jarvis_speaker"))
            stack.enter_context(mock.patch.object(brain, "load_jarvis_memory", return_value={"turns": []}))
            stack.enter_context(mock.patch.object(brain, "save_jarvis_memory"))
            stack.enter_context(mock.patch.object(brain, "write_jarvis_hud_state"))
            stack.enter_context(mock.patch("task_ledger.record_task_start", return_value="local"))
            stack.enter_context(mock.patch("task_ledger.record_task_finish"))
            for name in ("extract_header_roi_ocr_boxes", "extract_ocr_boxes_from_frame", "extract_sidebar_roi_ocr_boxes"):
                stack.enter_context(mock.patch.object(sc, name, return_value=[]))
            stack.enter_context(mock.patch.object(sc, "_prewarm_vlm_connection", side_effect=AssertionError("unexpected VLM")))
            stack.enter_context(mock.patch("socket.socket.connect", side_effect=AssertionError("unexpected network")))
            stack.enter_context(mock.patch("time.sleep"))
            if orb:
                result = host.handle_request(dict(op="jarvis-turn", utterance=goal, speak=False))
                self.assertEqual(result["route"], "ACT")
                self.assertNotIn("safety_gate_paused", result["reply"])
                if mode == "full":
                    self.assertIn("已发送", result["reply"])
                    self.assertNotIn("我是天枢", result["reply"])
                    self.assertNotIn("星河", result["reply"])
                else:
                    self.assertIn("未发送", result["reply"])
                return d, result["action_result"]
            return d, host.handle_request(dict(op="copilot", goal=goal, platform="macos", app=app,
                                              background_mode=background, atomic_restore=atomic, permission_mode=mode,
                                              never_steal_focus=never_steal,
                                              human_authorized_actions=actions or "mode:" + mode, no_html_report=True))

    def test_actual_desktop_and_orb_dispatch(self):
        for orb in (False, True):
            with self.subTest(orb=orb):
                driver, res = self.dispatch(orb)
                self.assertEqual(res["status"], "REVIEW", res.get("verdict_reason"))
                self.assertEqual(res["resolved_app"], "WeChat")
                self.assertIn("safety_gate_paused", res["verdict_reason"])
                self.assertEqual(driver.search_text, "星河研发")
                self.assertEqual(res["pending_group_title"], "星河研发群")
                self.assertIn("我是天枢", driver.draft)
                self.assertFalse(driver.sent)

    def test_orb_success_does_not_read_the_message_aloud(self):
        d, res = self.dispatch(orb=True, mode="full", atomic=False)
        self.assertEqual(res["status"], "PASS")
        self.assertEqual(len(d.sent), 1)

    def test_pause_descriptions_before_dispatch_and_send_quoted_notices(self):
        for cmd in ("给星河研发群发送失败，帮我查一下", "请勿给星河研发群发送通知",
                    "刚才在星河研发群说了什么", "在微信给星河研发群发过什么"):
            d, result = self.dispatch(mode="full", goal=cmd)
            self.assertEqual(result["status"], "REVIEW", cmd)
            self.assertFalse(d.driver_opened or d.events or d.sent, cmd)
        d, result = self.dispatch(mode="full", goal="打开微信给星河研发群发个消息说“不要迟到”")
        self.assertEqual(d.sent, ["不要迟到"])
        self.assertEqual(result["status"], "PASS")

    def test_delayed_historical_or_unapproved_messages_do_not_wake_a_client(self):
        for cmd in ("请别帮我给星河研发群发明天见", "给星河研发群发明天见，等我确认后再发",
                    "等我同意后再给星河研发群发：早上好", "给星河研发群发：明天见，只起草",
                    "给星河研发群发：你好，先预览", "明天上午9点给星河研发群发：早上好",
                    "十分钟后给星河研发群发：早安", "昨天给星河研发群发“收到”",
                    "今天15:00给星河研发群发：下午好", "给星河研发群发：你好，先给我过目",
                    "回顾昨天给星河研发群发的通知", "我想知道给星河研发群发你好行不行",
                    "给星河研发群发“你好”，再给小宜发“早安”", "给星河研发群发“还没写完",
                    "给星河研发群发“早安”，等我确认", "不要帮我打开微信给星河研发群发：测试"):
            with self.subTest(command=cmd):
                d, result = self.dispatch(mode="full", app="WeChat", goal=cmd)
                self.assertEqual(result["status"], "REVIEW")
                self.assertEqual(result["executed_step_count"], 0)
                self.assertFalse(d.driver_opened or d.events or d.sent)

    def test_timing_in_the_message_is_literal_and_quoted_text_stays_intact(self):
        for body, expected in (("明天上午9点开会，别迟到", "明天上午9点开会，别迟到"),
                               ("“请等我确认后再发”", "请等我确认后再发"),
                               ("“明天见”。", "明天见"),
                               ("“请大家确认后再发货！”", "请大家确认后再发货！"),
                               ("看完材料后给我回复", "看完材料后给我回复")):
            with self.subTest(body=body):
                d, result = self.dispatch(mode="full", app="WeChat", goal="打开微信给星河研发群发：" + body)
                self.assertEqual(result["status"], "PASS")
                self.assertEqual(d.sent, [expected])

    def test_details_and_duplicate_titles_do_not_authorize_a_send(self):
        for text in ("给星河研发群发明天见，再给远航群发早上好",
                     "打开微信，给星河研发群发一条消息说今天见，另外发给远航群早上好"):
            d, result = self.dispatch(mode="full", goal=text)
            self.assertEqual(result["status"], "REVIEW")
            self.assertFalse(d.sent or d.events)

    def test_mcp_uses_native_group_route_for_quoted_urls(self):
        from omni_mcp_server import resolve_butler_non_intrusive_route
        route = resolve_butler_non_intrusive_route(goal="打开微信给星河研发群发：“请看 https://example.com/”")
        self.assertEqual((route["platform"], route["app"]), ("macos", "WeChat"))

    def test_full_background_auto_lease_and_never_steal(self):
        d, result = self.dispatch(mode="full", atomic=False)
        self.assertEqual(result["status"], "PASS", result.get("verdict_reason"))
        self.assertTrue(d.atomic_restore_fallback)
        self.assertEqual(len(d.sent), 1)
        self.assertIn("我是天枢", d.sent[0])
        self.assertGreaterEqual(result["executed_step_count"], 4)
        self.assertIn(("restore", 999), d.events)
        d, result = self.dispatch(mode="full", atomic=False, never_steal=True)
        self.assertEqual(result["status"], "REVIEW")
        self.assertIn("NEVER_STEAL_FOCUS_DEFERRED", result["verdict_reason"])
        self.assertFalse(d.sent or d.events or d.draft)

    def test_preflight_never_opens_an_app_for_unsafe_group_goals(self):
        for mode, goal, app in (("readonly", GOAL, ""), ("full", "不要" + GOAL, ""),
                                ("full", GOAL, "WeCom"), ("full", GOAL, "Safari"),
                                ("full", "给星河群发：写一篇总结", "WeChat")):
            with self.subTest(mode=mode, goal=goal, app=app):
                d, result = self.dispatch(mode=mode, goal=goal, app=app, background=False)
                self.assertEqual(result["status"], "REVIEW")
                self.assertFalse(d.driver_opened or d.events or d.sent or d.draft)

    def test_cli_fallback_rejects_group_writes_before_opening_any_window(self):
        import contextlib
        import io
        import json
        import workbench
        for mode, goal in (("readonly", GOAL), ("full", "请勿" + GOAL)):
            cli = workbench.build_parser().parse_args(
                ["--platform", "macos", "copilot", "--goal", goal, "--permission-mode", mode, "--no-html-report"])
            console = io.StringIO()
            d = GroupDriver()
            d.doctor = lambda: {"screen_recording_authorized": True, "accessibility_authorized": True}
            with contextlib.redirect_stdout(console), mock.patch.object(workbench, "create_driver", return_value=d), \
                    mock.patch("omni_daemon.prepare_macos_target_session", side_effect=AssertionError("unexpected focus")):
                self.assertEqual(workbench.cmd_copilot(cli), 2)
            result = json.loads(console.getvalue())
            self.assertEqual(result["status"], "REVIEW")
            self.assertEqual(result["executed_step_count"], 0)
            self.assertFalse(d.sent or d.events)

    def test_wecom_and_wechat_honor_the_same_no_focus_preference(self):
        from chunk_runner import NON_AX_APP_RE
        for name in ("WeChat", "WeCom", "微信", "企业微信", "WXWork"):
            self.assertIsNotNone(NON_AX_APP_RE.search(name), name)

    def test_target_context_and_content_survive_approval(self):
        from urllib.parse import quote
        driver, res = self.dispatch()
        self.assertIn("safety_gate_paused", res["verdict_reason"])
        requested = driver.draft
        scope = "mode:standard,send,confirm_group_draft:" + quote("星河研发群")
        driver.title = "星河研发(9)"
        _, res = self.dispatch(actions=scope, driver=driver)
        self.assertEqual(res["status"], "REVIEW")
        self.assertFalse(driver.sent)
        driver.title = "星河研发群(9)"
        _, res = self.dispatch(actions=scope, driver=driver)
        self.assertEqual(res["status"], "PASS", res.get("verdict_reason"))
        self.assertEqual(driver.sent, [requested])

    def test_quoted_link_in_group_body_is_not_navigation(self):
        d, result = self.dispatch(goal="打开微信给星河研发群里发：“请看 https://example.com/”")
        self.assertIn("safety_gate_paused", result["verdict_reason"])
        self.assertEqual(d.draft, "请看 https://example.com/")
        self.assertFalse(d.sent)

    def test_readonly_and_negation_do_not_focus_or_write(self):
        for mode, goal in [("readonly", GOAL), ("full", "不要给星河研发群里发送：测试")]:
            d, result = self.dispatch(mode=mode, goal=goal)
            self.assertEqual(result["status"], "REVIEW")
            self.assertFalse(d.events or d.sent or d.draft)


if __name__ == "__main__":
    unittest.main()
