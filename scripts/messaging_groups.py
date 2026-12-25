"""Explicit group messages. Search terms are separate from proof of a recipient."""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Optional, Sequence, Tuple


@dataclass(frozen=True)
class GroupSend:
    query: str
    body: str
    quoted_title: bool = False
    review_reason: str = ""
    app: str = ""

    def accepts(self, title: str) -> bool:
        name = _norm(self.query)
        return _norm(title) in ({name} if self.quoted_title else {name, name + "群", name + "群聊"})


def _compact(text: str) -> str:
    # Vision inserts spaces around CJK characters. Preserve Latin word boundaries
    # and digit separators so "Team A" and "TeamA" cannot match each other.
    text = " ".join((text or "").split())
    return re.sub(r"(?<![A-Za-z0-9]) | (?![A-Za-z0-9])", "", text)


def _norm(s: str) -> str:
    return _compact(s).casefold()


# An explicit send verb follows the entire addressee. Do not split the 发 in 研发.
_ADDRESSEE = (
    r"(?:(?:企业微信|微信|钉钉|飞书|WeChat|WeCom|DingTalk|Feishu|Lark)\s*(?:(?:里面|里|中)?(?:给|向|往))?)?\s*"
    r"(?:(?:群聊|群)?[「『“\"](?P<quoted>[^」』”\"\n]{1,64})[」』”\"](?:群聊|群)?"
    r"|(?P<plain>[^，,。；;：:\n]{0,48}?)(?:群聊|群))"
    r"(?:里面|里|中|内)?\s*"
)
_CONTENT = r"\s*(?P<delimiter>[:：,，]?)\s*(?P<body>.*)$"
_GROUP_SEND = re.compile(
    r"(?:给|向|往|在|到)\s*" + _ADDRESSEE + r"[,，]?\s*"
    r"(?:发送|发(?!来|现|生|出|布)|说|留言)(?:一下)?(?:一?句话|一?[条句个段])?(?:消息|信息)?"
    + _CONTENT, re.I | re.S,
)
_SEND_TO_GROUP = re.compile(r"发(?:送|消息)?给\s*" + _ADDRESSEE + _CONTENT, re.I | re.S)
_INTRO = re.compile(
    r"(?:[，,、；;\s]*(?:并且|并|然后|再|顺便|同时|另外|以及|加上|附上)\s*|^)"
    r"(?:请|帮我)?(?:简单|简短|简要)?(?:地)?(?:介绍(?:一下|下)?你?自己|做个?自我介绍|自我介绍(?:一下)?)"
    r"[。！!\s]*$"
)
_INTRO_TEXT = "我是天枢，一款桌面助手。我可以帮你操作应用、整理信息、检查任务结果。"
_QUOTES = (('“', '”'), ('「', '」'), ('『', '』'), ('"', '"'), ("'", "'"), ('‘', '’'))
_OTHER_SEND = re.compile(r"(?:给|向|跟)[^，,。；;：:\n]{1,32}?(?:发送|发(?!研)|说|留言)")


# Time and history modifiers apply to the action only before the addressee.
# "明天给项目群发：开会" must wait. "给项目群发：明天开会" is literal content.
_NOT_NOW = re.compile(
    r"预约|定时|到时|到点|待会|等会|一会儿|晚点|稍后|回头|今晚|今早|今夜|明[早晚天日]|后天|"
    r"昨[天晚日]|前天|刚才|之前|上次|上周|下周|周[一二三四五六日天]|回顾|曾经|打算|计划|考虑|"
    r"想知道|能不能|要不要|等我|待我|经我|等.{0,12}(?:确认|同意|批准|之后|以后)|"
    r"[0-9零〇一二两三四五六七八九十]+(?:分钟|小时|秒钟?|天|点|时|号|月|日|[:：]\d+)"
)
_WAIT_FOR_USER = re.compile(
    r"(?:等|待|经|让)我.{0,6}(?:确认|同意|批准|审核|看一下|看看)|(?:只|仅)(?:起草|草拟|预览|写草稿)|"
    r"先(?:给我|让我)?(?:预览|确认|审核|过目|看一下|看看)|留作草稿|存为草稿|(?:稍后|晚点|等会)再发"
)


def _quoted_body(text: str) -> Optional[str]:
    """Accept a single literal, never two quoted messages joined by another command."""
    closing = dict(_QUOTES).get(text[:1])
    if not closing:
        return None
    end = text.find(closing, 1)
    if end < 0 or text[end + 1:].strip() not in ("", "。", "."):
        return None
    return text[1:end].strip()


def parse_group_send(goal: str) -> Optional[GroupSend]:
    text = (goal or "").strip()
    # A quoted message can itself contain "发送给…群". Only the outer address counts.
    match = min((m for m in (_SEND_TO_GROUP.search(text), _GROUP_SEND.search(text)) if m),
                key=lambda m: m.start(), default=None)
    if not match:
        return None
    prefix = text[:match.start()]
    query = (match["quoted"] or match["plain"] or "").strip()
    body = match["body"].strip()
    before_body = text[:match.start("delimiter")].rstrip()
    # Only remove a composition cue after an explicit message noun.
    if match["delimiter"] not in (":", "：") and before_body.endswith(("消息", "信息", "一句话")):
        body = re.sub(r"^(?:内容是|内容为|说(?!明|话))[:：]?\s*", "", body, count=1)
    if re.search(r"(?:排查|查看|查询|看看|分析|总结|搜索|谁|记录)", prefix):
        return None
    if match["quoted"] and "群" not in text[match.start():match.start("body")]:
        return None
    # The body of a direct message can itself describe sending to a group.
    if _OTHER_SEND.search(prefix) or (match["plain"] and re.search(r"发送|(?<!研)发(?!展|布|现|起|行|货|票|挥)|说|留言", query)):
        return None
    reason = ""
    quoted = _quoted_body(body) is not None
    if (re.search(r"不要|别(?:帮|替|再|去|给|向|往|发|在|到)|不(?:用|必|发|向|给|往|在)|勿|暂缓|取消|先别|不许|不准|禁止|仅草拟|只写|只起草|草稿|先拟|先写", text[:match.start() + 1])
            or (not quoted and re.search(r"(?:别|不要|不许|不准|暂缓|先不|勿|禁止|不用|取消|不)(?:再|真的|直接|实际)?发|先别|仅草拟|只写草稿", body))):
        reason = "指令包含暂停发送或仅起草的要求，未操作群聊。"
    elif _NOT_NOW.search(prefix) or _WAIT_FOR_USER.search(prefix) or (not quoted and _WAIT_FOR_USER.search(body)):
        reason = "指令涉及时间、历史或等待确认，未立即发送。要现在发送，请单独指定群聊并用引号包住正文。"
    elif (not match["delimiter"] and not quoted and
          re.search(r"^(?:失败|错了|不了|不出去|不成功|了|过|的(?:内容|消息|信息|话|东西|文件|图片)|[得的]怎么样)|怎么没|为什么没", body)):
        reason = "这看起来是在询问历史消息或发送故障，未执行新的发送。"
    elif re.search(r"如果|假如|等到|为什么|为何|怎么|能否|是否|可否|演示|示例|举例|模拟|测试一下|解释", prefix):
        reason = "指令包含条件、提问或演示要求，未操作群聊。"
    elif not query or re.search(r"群(?:聊)?(?:和|与|及|或)|、|群发|所有群|各个群|每个群", query) or query in ("所有", "各个", "每个", "所有的"):
        reason = "请一次指定一个群聊，未执行批量发送。"
    elif prefix.endswith("转") or "转发" in prefix:
        reason = "转发需要先核对原消息和目标群，未发送。"
    elif not re.search(r"\w", body):
        reason = "请补充要发到群聊的正文，尚未发送。"
    apps = {"微信": "WeChat", "wechat": "WeChat", "企业微信": "WeCom", "wecom": "WeCom",
            "钉钉": "DingTalk", "dingtalk": "DingTalk", "飞书": "Feishu", "feishu": "Feishu", "lark": "Feishu"}
    names = re.findall(r"企业微信|微信|钉钉|飞书|wechat|wecom|dingtalk|feishu|lark",
                       text[:match.start("quoted" if match["quoted"] else "plain")].lower())
    destinations = {apps[key] for key in names}
    if len(destinations) > 1:
        reason = "请一次指定一个聊天应用，未发送。"
    return GroupSend(query, body, bool(match["quoted"]), reason, next(iter(destinations), ""))


def group_draft(target: GroupSend, generative: re.Pattern) -> Optional[str]:
    """Compose a short introduction locally. Never paste a writing instruction."""
    body = target.body
    if target.review_reason or not body:
        return None
    quoted = _quoted_body(body)
    if quoted is not None:
        return quoted
    intro = _INTRO.search(body)
    literal = body[:intro.start()].strip() if intro else body
    if literal[:1] in dict(_QUOTES) and (not intro or _quoted_body(literal) is None):
        return None
    if (generative.search(literal) or _OTHER_SEND.search(literal) or _SEND_TO_GROUP.search(literal)
            or re.search(r"(?:请|帮我)?(?:写|拟|编)(?:一|个|段|份|封|篇|条)|(?:再|然后|并且?|顺便)(?:帮我|给|打开|发送|转发|告诉|通知|@)", literal)):
        return None
    if not intro:
        return literal
    literal = literal.strip("“”「」\"'")
    if literal and not re.search(r"[。！？!?…]$", literal):
        literal += "。"
    return (literal or "大家好，") + _INTRO_TEXT


_COUNT = r"[(（]\s*([1-9]\d{0,4})\s*[)）]"
_COUNT_END = re.compile(_COUNT + r"$")
_SKIP_SECTION = re.compile(
    r"^(?:联系人|通讯录|朋友|功能|聊天记录|聊天文件|搜索网络|网络结果|公众号|小程序|服务号|视频号|搜一搜|"
    r"查看全部|contacts|chat ?history|messages|official ?accounts|files|web ?search)"
)


def group_row(frame: Any, boxes: Sequence[Any], target: GroupSend) -> Tuple[str, Optional[Tuple[float, float]], str]:
    """Require a unique group title, not a contact, match subtitle, or chat-history row."""
    x0, y0 = frame.logical_origin_x, frame.logical_origin_y
    right = x0 + min(400, frame.logical_w * 0.36)
    top = y0 + max(58, frame.logical_h * 0.062)
    lines = sorted((b.center[1], b.center[0], _norm(b.text)) for b in boxes
                   if x0 <= b.center[0] <= right and top < b.center[1] < y0 + frame.logical_h and _norm(b.text))
    if not lines:
        return "unreadable", None, ""
    section = ""
    matches = []
    for y, x, text in lines:
        if re.fullmatch(r"(?:群聊|群组|group ?chats?|groups?)(?:[(（]\d+[)）])?", text):
            section = "groups"
            continue
        if text in ("最常使用", "最近使用", "常用", "frequentlyused", "frequently used", "recent"):
            section = "recent"
            continue
        if _SKIP_SECTION.search(text):
            section = "skip"
            continue
        count = _COUNT_END.search(text)
        title = text[:count.start()] if count else text
        if section == "skip" or not target.accepts(title):
            continue
        recent_group = section == "recent" and title.endswith(("群", "群聊"))
        if section != "groups" and not recent_group and not (count and int(count[1]) > 1):
            continue
        if any(y + 5 < by < y + 46 and re.search(r"相关.{0,4}记录|共\d+条|matching ?messages", info)
               for by, _, info in lines):
            continue
        if not any(abs(y - hy) < 8 and title == htitle for _, hy, htitle in matches):
            matches.append((x, y, title))
    if len(matches) != 1:
        return ("ambiguous" if matches else "not_found"), None, ""
    x, y, title = matches[0]
    return "unique", (x, y), title


def group_header(frame: Any, boxes: Sequence[Any], target: GroupSend, selected: str = "") -> str:
    """A group must have an exact right-pane title plus an adjacent member count."""
    x0, y0 = frame.logical_origin_x, frame.logical_origin_y
    left = x0 + min(260, frame.logical_w * 0.25)
    right = x0 + frame.logical_w * 0.80
    bottom = y0 + min(70, max(54, frame.logical_h * 0.11))
    header = [b for b in boxes if left <= b.center[0] <= right and y0 <= b.center[1] <= bottom and b.text]
    if any("搜索聊天记录" in _norm(b.text) for b in header):
        return ""
    titles = set()
    for b in header:
        text = _norm(b.text)
        count = _COUNT_END.search(text)
        if count:
            title = text[:count.start()]
        else:
            title = text
            for c in header:
                if c.center[0] <= b.center[0] or abs(c.center[1] - b.center[1]) > 9:
                    continue
                gap = c.logical_bounds[0] - b.logical_bounds[0] - b.logical_bounds[2]
                if -8 <= gap <= 36:
                    count = re.fullmatch(_COUNT, _norm(c.text))
                    if count:
                        break
        if title and count and int(count[1]) > 1:
            titles.add(title)
    if len(titles) != 1:
        return ""
    title = titles.pop()
    return title if target.accepts(title) and (not selected or title == _norm(selected)) else ""


@dataclass(frozen=True)
class GroupView:
    title: str = ""
    draft: str = "unreadable"
    in_history: bool = False
    failed: bool = False


def _message_text(text: str) -> str:
    # Vision may insert spaces between CJK glyphs and substitute full-width
    # punctuation. Keep decimal points, case and symbols significant.
    import unicodedata
    return _compact(unicodedata.normalize("NFKC", text))


def group_view(frame: Any, boxes: Sequence[Any], target: GroupSend, selected: str,
               message: str, divider: float) -> GroupView:
    """Read one coherent frame. A blank or masked frame cannot prove an empty draft."""
    if frame.privacy_masked or not boxes:
        return GroupView()
    title = group_header(frame, boxes, target, selected)
    if not title:
        return GroupView()
    # WeChat for Mac can expose its bottom toolbar as several OCR glyphs.
    # Ignore only small controls aligned with a positively identified Send button.
    def send_control(b):
        return (b.center[0] - frame.logical_origin_x > .83 * frame.logical_w
                and b.center[1] - frame.logical_origin_y > .92 * frame.logical_h
                and b.logical_bounds[2] <= 112
                and re.fullmatch(r"[▽▾▼⌄∨⌵]?(?:发送(?:\(S\))?|Send)", _message_text(b.text)))

    buttons = [b.center[1] for b in boxes if send_control(b)]
    incoming = []
    composer = []
    failed = False
    for b in boxes:
        x, y = b.center
        xn = (x - frame.logical_origin_x) / frame.logical_w
        yn = (y - frame.logical_origin_y) / frame.logical_h
        text = _message_text(b.text)
        if not text:
            continue
        if 0.25 <= xn < 1 and divider < yn < 1:
            if send_control(b):
                continue
            if ((xn < .40 or xn > .83) and b.logical_bounds[2] < 54 and len(text) <= 3
                    and any(abs(y - button_y) <= 6 for button_y in buttons)):
                continue
            composer.append((y, x, text))
        elif .44 <= xn < 1 and .1 < yn <= divider:
            incoming.append((y, x, text))
            failed |= bool(re.search(r"发送失败|重新发送|未送达|failed ?to ?send|not ?delivered", text, re.I))

    want = _message_text(message)
    draft = "empty" if not composer else "other"
    if want and "".join(t for _, _, t in sorted(composer)) == want:
        draft = "same"
    history = sorted(incoming)
    for index in range(len(history)):
        seen = ""
        last_y = history[index][0]
        for y, _, text in history[index:]:
            if y - last_y > 36:
                break
            seen += text
            last_y = y
            if seen == want:
                return GroupView(title, draft, True, failed)
            if not want.startswith(seen):
                break
    return GroupView(title, draft, False, failed)
