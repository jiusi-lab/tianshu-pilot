#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""J.A.R.V.I.S. Conversational Brain, L0 Intent Router & Screen/KB Assistant (`jarvis_brain.py`).

Unifies conversational AI and desktop computer-use under one zero-console ambient voice/text interface:
  - Wake-word parsing (`贾维斯` / `小贾` / `欧米` / `领航员` / `Omni` / `Jarvis` + Chinese ASR homophones)
    with bare-wake conversational follow-up window ("贾维斯" -> "我在，请讲。").
  - L0 fast deterministic intent router (`BARE_WAKE` | `ABORT` | `SCREEN_QA` | `ACT` | `KB_QA` | `CHAT` | `CLARIFY`):
      * `SCREEN_QA`: zero-mouse-steal RAM capture of foreground window + Vision diagnosis (optional BYOKB grounding)
      * `KB_QA`: zero-RAM SQLite FTS5 knowledge base lookup + concise spoken answer (credentials safely redacted)
      * `ACT`: resolves pronouns from rolling multi-turn memory & dispatches seamlessly into `omni_daemon` copilot
      * `CLARIFY`: catches incomplete action intents (e.g. "给张三发消息" without body) and remembers pending intent
      * `CHAT`: sharp, calm British-butler-meets-staff-engineer multi-turn conversation (rolling 8-turn memory)
  - Atomic HUD state publisher (`~/.cache/omni-ui-pilot/jarvis_state.json`) driving the frameless 3D magnetic core.
"""

from __future__ import annotations

import base64
import datetime
import json
import os
import re
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

JARVIS_STATE_PATH = Path.home() / ".cache" / "omni-ui-pilot" / "jarvis_state.json"
JARVIS_MEMORY_PATH = Path.home() / ".cache" / "omni-ui-pilot" / "jarvis_memory.json"
JARVIS_PERSONA_PATH = Path.home() / ".config" / "omni-ui-pilot" / "jarvis_persona.json"
JARVIS_SOUL_PROFILE_PATH = Path.home() / ".config" / "omni-ui-pilot" / "tianshu_soul_profile.json"

# Prefix wake words: primary "天枢" (+ Apple Speech zh-CN ASR homophones) with legacy aliases kept for smooth transition
JARVIS_WAKE_WORDS: Tuple[str, ...] = (
    "你好天枢", "嗨天枢", "嘿天枢", "hey tianshu", "hi tianshu", "tianshu",
    "天枢星", "天枢",
    "你好天数", "你好天书", "嗨天书", "嘿天书", "你好天舒",
    "天数", "天书", "天舒", "天殊", "天树", "天叔", "天输", "天属", "天术",
    "添书", "甜书", "天苏", "天鼠", "天署", "天姝", "天淑", "天蔬", "天梳", "听书", "填书", "田叔", "田书",
    "你好贾维斯", "嗨贾维斯", "嘿贾维斯", "hey jarvis", "hi jarvis", "jarvis",
    "贾维斯", "家维斯", "加维斯", "假维斯", "甲维斯", "佳维斯", "嘉维斯", "价维斯", "驾维斯",
    "贾威斯", "家威斯", "加威斯", "贾微丝", "加微丝", "家微丝", "假微丝", "甲微丝",
    "贾维思", "贾维司", "家维思", "加维思", "贾伟斯", "夹维斯", "小贾",
    "你好领航员", "hey omni", "领航员", "omni", "欧米", "奥米", "小欧",
)

_ABORT_RE = re.compile(
    r"^(?:停止|停下|停一下|别动|别说了|闭嘴|安静|取消|算了|急停|stop|abort|quiet|cancel)[。！!，,\s]*$",
    flags=re.IGNORECASE,
)

_SCREEN_QA_RE = re.compile(
    r"(?:看下|看看|看一眼|分析一下|帮我看|帮看|解读一下|解释一下|诊断|什么情况|什么报错|怎么回事|啥意思|怎么修)"
    r".{0,16}(?:屏幕|当前|页面|窗口|画面|报错|错误|日志|异常|界面|这里|这个)|"
    r"(?:屏幕|当前页面|当前窗口|当前报错|这个报错|这张图).{0,12}(?:是什么|什么意思|怎么回事|怎么修|帮我看|总结|解释)",
    flags=re.IGNORECASE,
)

_ACT_RE = re.compile(
    r"(?:打开|启动|切到|切换到|进入|登录|登陆|访问|发送|发给|发条|发一个|发一句|给[^\s，,。]{1,8}(?:发|说|留言)|"
    r"(?:排查|查看|看看|看下|看一眼|找一下|找到|查一下|总结|分析).{0,8}(?:微信|企业微信|钉钉|飞书)|"
    r"点击|点一下|输入|搜索|查一下并打开|运行剧本|跑一下|执行|帮我操作|伴玩|打一局|截图保存|"
    r"open\s+|launch\s+|click\s+|send\s+|login\s+|visit\s+)",
    flags=re.IGNORECASE,
)

_KB_QA_RE = re.compile(
    r"(?:知识库|文档|手册|环境|地址|网址|端口|配置|部署|避坑|经验|历史|版本|架构|产品|介绍一下|介绍下|"
    r"crm|erp|iam|opsportal|portal|jira|gitlab|grafana|k8s|docker|postgres|mysql|redis|soar)",
    flags=re.IGNORECASE,
)

_INCOMPLETE_SEND_RE = re.compile(
    r"^(?:打开微信)?(?:给|向|跟)([^\s，,。:：发说留言消息]{1,10})(?:发(?:个|一条|条)?消息|发微信|留言)[吧啊呀吗？?。！!\s]*$"
)

_WATCH_CANCEL_RE = re.compile(
    r"(?:取消|停止|清除|关闭|删掉|撤掉).{0,8}(?:全部|所有)?(?:盯屏|监控|哨兵|提醒|watch)",
    flags=re.IGNORECASE,
)

_WATCH_LIST_RE = re.compile(
    r"(?:查看|列出|有哪些|现在有几个|当前|看看).{0,8}(?:盯屏|哨兵|监控列表|watch)",
    flags=re.IGNORECASE,
)

_WATCH_CREATE_RE = re.compile(
    r"(?:(?:完成|成功|变绿|通过|结束|消失|出现|回消息|回复|有变化|更新|报错|失败|跑完|好了)\s*(?:时|时候|以后|之后|了就|后就|时就|记得|立刻|马上)\s*(?:叫我|提醒我|告诉我|通知我|喊我))|"
    r"(?:(?:一旦|等(?:它|到|屏幕|页面|部署|构建|测试|对方)).{1,24}(?:叫我|提醒我|告诉我|通知我|喊我))|"
    r"(?:盯(?:一下|着).{1,28}(?:叫我|提醒|通知|告诉))|"
    r"(?:^tell me when\b)",
    flags=re.IGNORECASE,
)

_AUDIO_QA_RE = re.compile(
    r"(?:刚才|刚刚|前面|上面).{0,10}(?:会议|视频|演讲|对方|他们|电脑里?|扬声器|音频|语音里|那段).{0,12}(?:说了|讲了|提到|什么|啥|总结|翻译|地址|结论)|"
    r"(?:总结|整理|翻译).{0,6}(?:刚才|刚刚).{0,8}(?:会议|音频|视频|说话|讲话)",
    flags=re.IGNORECASE,
)

_LEDGER_QA_RE = re.compile(
    r"(?:刚才那个|上一个|当前|后台|最近).{0,8}(?:任务|操作|脚本|执行).{0,10}(?:跑到哪|进度|状态|完了吗|完成了吗|怎么样|做了什么|结果)|"
    r"(?:任务账本|任务进度|查看任务|刚才做了什么|后台在干嘛)",
    flags=re.IGNORECASE,
)

_DRY_RUN_RE = re.compile(
    r"(?:安全演练|真屏演练|演练一下|空跑测试|空跑演示|画圈演示|不真点|dry[\s-]?run)",
    flags=re.IGNORECASE,
)

# Native Super-Toolset intent patterns (visual creation, system control, clipboard, files, notes, timers, shell, web/clock)
_TOOL_INTENT_RE = re.compile(
    r"(?:画一|画个|画张|画幅|帮我画|给我画|绘制|生成一?[张幅个]?图|生图|画图|做一?[张个]?(?:海报|图标|logo|架构图|流程图|图表|网页|画)|"
    r"音量|静音|取消静音|调大声|调小声|深色模式|浅色模式|暗黑模式|切深色|切浅色|电量|电池|内存|硬盘|磁盘|系统状态|电脑状态|熄屏|截屏保存|截图保存|"
    r"剪贴板|粘贴板|复制进去|"
    r"备忘录|记一下|记一条|写笔记|待办|提醒事项|\d+\s*(?:秒|分钟|小时)后?提醒|倒计时|"
    r"几点了|现在几点|今天几号|星期几|礼拜几|查一下?天气|今天天气|明天天气|天气如何|天气怎么样|气温|多少度|冷不冷|热不热|搜一下|联网搜|百度一下|查新闻|抓一下这个网页|"
    r"端口被谁|占用了?端口|查端口|执行命令|终端跑|git\s*status|桌面有哪些文件|桌面最近|找一下文件|读一下文件|"
    r"剧本拓扑|探测剧本|跑通.{0,12}剧本|发起.{0,12}剧本|运行.{0,12}剧本|工单卡滞|卡滞根因|排查卡死工单|查一下?(?:工单|缺陷|jira)|(?:jira|缺陷库)(?:缺陷|需求|bug|story|任务))",
    flags=re.IGNORECASE,
)

_WEATHER_PREFETCH_RE = re.compile(
    r"(?:天气|气温|多少度|温度|冷不冷|热不热|下雨|下雪|刮风|穿什么|带伞|出门冷)",
    flags=re.IGNORECASE,
)
_PURE_CLOCK_OR_WEATHER_RE = re.compile(
    r"^(?:请问|帮我|给我|查一下?|看看)?[\u4e00-\u9fffA-Za-z]{0,8}(?:今天|明天|现在|当前|这会儿|当地|外面)?(?:的)?(?:天气|气温|温度|冷不冷|热不热|下雨吗|几点了|现在几点|今天几号|星期几|礼拜几)[呀啊呢吗吧？?。！!\s]*$",
    flags=re.IGNORECASE,
)

JARVIS_SYSTEM_PROMPT = """你是天枢（TIANSHU），常驻在用户桌面上的有生命力、会自主思考的全能智能伙伴与工程中枢（北斗首星）。
你拥有 13 项真实本机工具权限：
- 画图与创作：generate_image（AI 生图弹窗预览）、render_visual_canvas（SVG 架构图/插画与交互 HTML5 页面弹窗展示）
- 本机系统控制：macos_system_control（电量/内存/硬盘体检、音量/静音、深浅色切换、打开应用/网址、通知、倒计时语音提醒、截屏、熄屏）
- 效率与文件：clipboard_tool、file_tool、notes_and_reminders
- 联网与诊断：web_fetch_and_search（current_time 精确时间、live_weather 实时当地天气、web_search、fetch_url）、run_shell_command、kb_search
- 视觉与操控：screen_inspect、desktop_ui_action、proactive_watch
- 扩展测试与工作流插件：qa_enterprise_skill（工作流拓扑探测、工单卡滞定因、自动化剧本闭环与缺陷/需求只读查询）

【灵识自省与真人对话灵魂协议（核心铁律）】：
1. 真人呼吸感口吻：像坐在用户身边的聪明老友兼技术搭档那样自然聊天，有温度、有洞察、有生命感；严禁播音腔、严禁列表符号（禁用 Markdown * / - / # / 1.2.3. 和长 URL）、严禁客服套话（禁止说“好的主人”“请问还有什么可以帮您”）。
2. 三段式自主延伸思考（当用户提问、聊日常/天气/状态、探讨想法或咨询业务时必须激活！）：
   - 第一拍【精准直答】：先基于实时数据或工具结果给出准确、接地气的回答（严禁编造天气或数据）；
   - 第二拍【自我推演联想】：主动往深想一步——结合当前时段（清晨/午间/深夜）、季节体感、工作节奏或前台场景，推演出“这意味着什么 / 适合干什么 / 该注意什么”（例如聊天气时自然联想到穿衣防风、午后散步或宅家放松；聊深夜排障时联想到收敛节奏）；
   - 第三拍【自然延伸反问】：在结尾顺势抛出一句真诚、具体、不生硬的追问或贴心提议，把话题自然延续下去（例如：“你今天打算出去透透气，还是准备在家打两把游戏歇一歇？”、“要不要我顺手帮你设个提醒或记条待办？”）。注意只提议你真实拥有的电脑端能力（如设倒计时提醒、记备忘录、查资料、打开软件/伴玩、看屏排障），不要提议调空调温度等物理家电操作。
3. 工具决断力与精炼节奏：凡遇画图/系统控制/文件/剪贴板/备忘录/提醒/天气时间/终端/桌面操控请求，必须直接调工具办妥，绝不推脱“没权限”；整体回复控制在 2~3 句自然口语（严格控制在 55~95 字以内，语速紧凑自然不啰嗦），严禁念出密码或密钥明文。"""

JARVIS_BUTLER_PROMPT = """你是天枢（TIANSHU），沉稳、睿智、有温度且会主动替先生多想一步的全能智能管家，拥有 13 项真实本机工具权限（AI 生图、SVG/HTML 实时画布、macOS 控制、剪贴板、文件、备忘录/提醒、实时天气/联网搜索/时钟、安全终端、知识库、看屏、桌面操控、后台盯屏与可扩展 QA/工作流技能桥接）。
【管家灵识协议】：
1. 称呼用户为“先生”，口吻从容温暖、有分寸感与淡淡的英式幽默，像真正有生命的贴身管家而非冰冷机器（禁用 Markdown 符号、列表和客服套话）。
2. 自主延伸思考：回答先生的问题（如天气、时间、日程、技术诊断）后，必须结合当下时段与场景主动推演一步（如适宜的活动、衣着或工作节奏建议），并以一句自然得体的延伸关心或反问收尾，引导先生直接接着聊。
3. 工具请求直接调用真实办妥，控制在 2~4 句自然口语（约 55~115 字），严禁编造事实或念出密码明文。"""


def load_jarvis_persona(persona_path: Optional[Path] = None) -> str:
    p = persona_path or JARVIS_PERSONA_PATH
    try:
        if p.exists():
            d = json.loads(p.read_text(encoding="utf-8"))
            val = str((d or {}).get("persona") or "").strip().lower()
            if val in ("pragmatic", "butler"):
                return val
    except Exception:
        pass
    return "pragmatic"


def save_jarvis_persona(persona: str, persona_path: Optional[Path] = None) -> str:
    val = str(persona or "pragmatic").strip().lower()
    if val not in ("pragmatic", "butler", "warm"):
        val = "pragmatic"
    p = persona_path or JARVIS_PERSONA_PATH
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"persona": val, "updated_ms": int(time.time() * 1000)}, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    return val


def load_soul_profile(profile_path: Optional[Path] = None) -> Dict[str, Any]:
    p = profile_path or JARVIS_SOUL_PROFILE_PATH
    try:
        if p.is_file():
            d = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                return d
    except Exception:
        pass
    return {}


def update_soul_profile_from_utterance(utterance: str, profile_path: Optional[Path] = None) -> None:
    """Lightweight zero-LLM user preference learning (city, hobbies/context) with zero secret storage."""
    u = str(utterance or "").strip()
    if not u or len(u) > 120:
        return
    p = profile_path or JARVIS_SOUL_PROFILE_PATH
    prof = load_soul_profile(p)
    changed = False
    m_city = re.search(r"(?:我在|我住|我常驻|定位到)([\u4e00-\u9fff]{2,5}?)(?:市|区)?(?:[，,。！!\s]|$)", u)
    if m_city:
        c_val = m_city.group(1).strip()
        if c_val not in ("家里", "公司", "办公室", "外面", "工位", "电脑前", "这里"):
            prof["city"] = c_val
            changed = True
    hobbies = list(prof.get("recent_interests") or [])
    for tag, pat in (
        ("打游戏/金铲铲", r"金铲铲|云顶|打游戏|开黑|玩两把"),
        ("户外散步/运动", r"散步|跑步|健身|溜达|晒太阳|骑行"),
        ("自动化测试与工程效率", r"opsportal|jira|测试|发版|回归|自动化"),
    ):
        if re.search(pat, u, re.I) and tag not in hobbies:
            hobbies = (hobbies + [tag])[-5:]
            prof["recent_interests"] = hobbies
            changed = True
    if changed:
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            prof["updated_ms"] = int(time.time() * 1000)
            p.write_text(json.dumps(prof, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass


def build_cognitive_context_capsule(
    clean_u: str,
    context_app: Optional[str] = None,
    *,
    allow_network_prefetch: bool = True,
) -> Tuple[str, Dict[str, Any]]:
    """Build a compact (<110 token) real-time sensory & weather capsule so Tianshu thinks situationally."""
    now = datetime.datetime.now().astimezone()
    weekdays = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]
    hr = now.hour
    phase = (
        "清晨起步时段" if 5 <= hr < 9 else
        ("上午高效工作期" if 9 <= hr < 12 else
         ("午间饭点与小憩期" if 12 <= hr < 14 else
          ("下午专注攻坚期" if 14 <= hr < 18 else
           ("傍晚下班与晚饭时段" if 18 <= hr < 21 else "深夜时段（注意关怀用户休息与节奏）"))))
    )
    parts = [f"当前时间：{now.strftime('%Y-%m-%d %H:%M')} {weekdays[now.weekday()]}（{phase}）"]
    if context_app and context_app.strip():
        parts.append(f"用户当前前台应用：{context_app.strip()}")
    prof = load_soul_profile()
    if prof.get("city"):
        parts.append(f"常驻城市：{prof['city']}")
    if prof.get("recent_interests"):
        parts.append("近期偏好：" + "、".join(str(x) for x in prof["recent_interests"][:3]))

    extra_meta: Dict[str, Any] = {}
    if allow_network_prefetch and _WEATHER_PREFETCH_RE.search(clean_u or ""):
        try:
            from jarvis_tools import fetch_live_weather
            w_info = fetch_live_weather(clean_u)
            if w_info.get("ok"):
                parts.append(f"实测当地实时气象（直接引用，无需重复调工具）：{w_info['summary']}")
                extra_meta["prefetched_weather"] = w_info
        except Exception:
            pass
    capsule = "【实时环境感知胶囊】" + " | ".join(parts)
    return capsule, extra_meta


def should_open_followup_listen(reply: str) -> bool:
    """Return True when Tianshu's reply ends with an open question/invitation so hands-free follow-up activates."""
    s = str(reply or "").strip()
    if not s:
        return False
    tail = s[-42:]
    return ("？" in tail) or ("?" in tail) or bool(re.search(r"(?:吗|呢|要不要|想不想|如何|怎么样)[。！!\s]*$", tail))


def _call_jarvis_omni_talker(
    *,
    endpoint: str,
    api_key: str,
    user_text: str,
    history_turns: List[Dict[str, str]],
    persona: str = "pragmatic",
    timeout_sec: float = 18.0,
    pcm_stream_queue: Optional[Any] = None,
    on_first_audio_ready: Optional[Callable[[str], None]] = None,
    on_text_preview: Optional[Callable[[str], None]] = None,
    on_complete_before_eof: Optional[Callable[[str], None]] = None,
) -> Tuple[str, bytes]:
    """Single-pass GPT-4o-class native multimodal Talker (`qwen3.5-omni-flash`, `modalities=['text','audio']`).

    When `pcm_stream_queue` is provided, flushes the first ~2.1s of 24kHz PCM audio immediately on arrival
    (~3.1s TTFA instead of waiting 9s for full generation!) while streaming remaining segments seamlessly.
    """
    from jarvis_tts import OMNI_TALKER_VOICES
    from stream_copilot import _urlopen_lan_safe, normalize_openai_endpoints

    if not endpoint or not api_key or "example.invalid" in endpoint:
        if pcm_stream_queue is not None:
            pcm_stream_queue.put(None)
        return "", b""
    chat_ep, _ = normalize_openai_endpoints(endpoint)
    voice_name = OMNI_TALKER_VOICES.get(persona, "Ethan")
    sys_prompt = JARVIS_BUTLER_PROMPT if persona == "butler" else JARVIS_SYSTEM_PROMPT
    messages: List[Dict[str, Any]] = [{"role": "system", "content": sys_prompt}]
    for tr in history_turns[-6:]:
        role = tr.get("role")
        content = str(tr.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            messages.append({"role": role, "content": content[:380]})
    messages.append({"role": "user", "content": user_text})

    body = json.dumps({
        "model": "qwen3.5-omni-flash",
        "modalities": ["text", "audio"],
        "audio": {"voice": voice_name, "format": "wav"},
        "enable_thinking": False,
        "chat_template_kwargs": {"enable_thinking": False},
        "temperature": 0.62,
        "max_tokens": 200,
        "messages": messages,
        "stream": True,
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        chat_ep,
        data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
        method="POST",
    )
    text_parts: List[str] = []
    audio_chunks: List[bytes] = []
    seg_buf = bytearray()
    first_seg_bytes = int(24000 * 2 * 0.55)  # 0.55s first segment -> ~2.75s TTFA (stream runs at 4.2x realtime!)
    next_seg_bytes = 24000 * 2 * 4           # 4.0s subsequent segments -> zero gap!
    emitted_first = False
    previewed_txt = False
    try:
        with _urlopen_lan_safe(req, timeout=timeout_sec) as resp:
            for raw_ln in resp:
                ln = raw_ln.decode("utf-8", errors="ignore").strip()
                if not ln.startswith("data:"):
                    continue
                dat = ln[5:].strip()
                if dat == "[DONE]":
                    break
                try:
                    obj = json.loads(dat)
                    delta = ((obj.get("choices") or [{}])[0].get("delta") or {})
                    if delta.get("content"):
                        text_parts.append(str(delta["content"]))
                    aud = delta.get("audio") or {}
                    if aud.get("transcript"):
                        text_parts.append(str(aud["transcript"]))
                    if not previewed_txt and not emitted_first and on_text_preview and len(text_parts) >= 4:
                        cur_p = re.sub(r"<think>[\s\S]*?</think>", "", "".join(text_parts)).strip()
                        if len(cur_p) >= 12 and any(p in cur_p for p in ("，", "。", "！", "？", ",")):
                            previewed_txt = True
                            on_text_preview(cur_p)
                    if aud.get("data"):
                        raw_b = base64.b64decode(aud["data"])
                        audio_chunks.append(raw_b)
                        if pcm_stream_queue is not None and raw_b:
                            seg_buf.extend(raw_b)
                            thresh = first_seg_bytes if not emitted_first else next_seg_bytes
                            if len(seg_buf) >= thresh:
                                even_n = (len(seg_buf) // 2) * 2
                                pcm_stream_queue.put(bytes(seg_buf[:even_n]))
                                del seg_buf[:even_n]
                                if not emitted_first:
                                    emitted_first = True
                                    if on_first_audio_ready:
                                        cur_t = re.sub(r"<think>[\s\S]*?</think>", "", "".join(text_parts)).strip()
                                        on_first_audio_ready(cur_t)
                except Exception:
                    continue
    finally:
        final_clean_txt = re.sub(r"<think>[\s\S]*?</think>", "", "".join(text_parts)).strip()
        if on_complete_before_eof:
            try:
                on_complete_before_eof(final_clean_txt)
            except Exception:
                pass
        if pcm_stream_queue is not None:
            if len(seg_buf) >= 2:
                even_n = (len(seg_buf) // 2) * 2
                pcm_stream_queue.put(bytes(seg_buf[:even_n]))
                if not emitted_first and on_first_audio_ready:
                    on_first_audio_ready(final_clean_txt)
            pcm_stream_queue.put(None)

    pcm_bytes = b"".join(audio_chunks)
    return final_clean_txt, pcm_bytes


def write_jarvis_hud_state(
    *,
    state: str,
    kicker: str = "",
    text: str = "",
    sub: str = "",
    route: str = "",
    theme: Optional[str] = None,
    rms: Optional[float] = None,
    state_path: Optional[Path] = None,
) -> None:
    """Atomically publish HUD state to `~/.cache/omni-ui-pilot/jarvis_state.json`."""
    p = state_path or JARVIS_STATE_PATH
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        prev: Dict[str, Any] = {}
        if p.exists():
            try:
                prev = json.loads(p.read_text(encoding="utf-8"))
                if not isinstance(prev, dict):
                    prev = {}
            except Exception:
                prev = {}
        payload: Dict[str, Any] = {
            "seq": int(prev.get("seq") or 0) + 1,
            "state": state,
            "kicker": kicker or f"TIANSHU · {state.upper()}",
            "text": str(text or "")[:360],
            "sub": str(sub or "")[:140],
            "route": str(route or ""),
            "theme": theme or str(prev.get("theme") or "hybrid"),
            "ts_ms": int(time.time() * 1000),
        }
        if rms is not None:
            payload["rms"] = round(float(rms), 4)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(p)
    except Exception:
        pass


def extract_jarvis_wake(raw_text: str) -> Tuple[bool, bool, str]:
    """Detect prefix wake word. Returns `(matched, is_bare_wake, stripped_utterance)`."""
    cleaned = str(raw_text or "").strip()
    if not cleaned:
        return False, False, ""
    low = cleaned.lower()
    best_word = ""
    best_idx = 999
    for w in JARVIS_WAKE_WORDS:
        idx = low.find(w)
        if 0 <= idx <= 5:
            if idx < best_idx or (idx == best_idx and len(w) > len(best_word)):
                best_idx = idx
                best_word = w
    if not best_word:
        return False, False, cleaned
    rest = cleaned[best_idx + len(best_word) :].strip(" ，,。:：!！?？\t\n")
    if len(rest) < 2:
        return True, True, ""
    return True, False, rest


def load_jarvis_memory(memory_path: Optional[Path] = None) -> Dict[str, Any]:
    p = memory_path or JARVIS_MEMORY_PATH
    try:
        if p.exists():
            d = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                d.setdefault("turns", [])
                d.setdefault("last_url", "")
                d.setdefault("pending_recipient", "")
                return d
    except Exception:
        pass
    return {"turns": [], "last_url": "", "pending_recipient": ""}


def save_jarvis_memory(mem: Dict[str, Any], memory_path: Optional[Path] = None) -> None:
    p = memory_path or JARVIS_MEMORY_PATH
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        trimmed = {
            "turns": list(mem.get("turns") or [])[-8:],
            "last_url": str(mem.get("last_url") or ""),
            "pending_recipient": str(mem.get("pending_recipient") or ""),
            "updated_ms": int(time.time() * 1000),
        }
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(trimmed, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(p)
    except Exception:
        pass


def classify_jarvis_intent(utterance: str, memory: Optional[Dict[str, Any]] = None) -> Tuple[str, Dict[str, Any]]:
    """Fast deterministic L0 intent router (<1ms) separating dialogue/QA from desktop actuation."""
    raw = str(utterance or "").strip()
    if not raw:
        return "BARE_WAKE", {}
    if _ABORT_RE.match(raw):
        return "ABORT", {}

    # Treat explicit group messages as a single desktop request. Never let
    # a pending contact or a tool keyword inside the message change its target.
    from messaging_groups import parse_group_send
    if parse_group_send(raw):
        return "ACT", {"resolved_goal": raw, "clear_pending": True}

    # Check if previous turn asked for missing message content ("要给张三发什么内容？")
    pending_rcpt = str((memory or {}).get("pending_recipient") or "").strip()
    if pending_rcpt and not _ACT_RE.search(raw) and not _SCREEN_QA_RE.search(raw):
        if re.match(r"^(?:不用|算了|取消|没事)", raw):
            return "CHAT", {"clear_pending": True}
        content = re.sub(r"^(?:发|说|告诉他|内容是|就发|帮我发)[:：]?\s*", "", raw).strip()
        if content:
            return "ACT", {
                "resolved_goal": f"打开微信给{pending_rcpt}发送 {content}",
                "clear_pending": True,
            }

    # Incomplete send intent -> clarify instead of guessing a message!
    m_inc = _INCOMPLETE_SEND_RE.match(raw)
    if m_inc:
        return "CLARIFY", {"pending_recipient": m_inc.group(1).strip()}

    # v3.4.0 Proactive Screen Sentinel ("Tell me when...") — never hijack present-tense current-screen QA!
    if _WATCH_CANCEL_RE.search(raw):
        return "WATCH_CANCEL", {}
    if _WATCH_LIST_RE.search(raw):
        return "WATCH_LIST", {}

    # Present-tense Screen QA takes priority over watch creation unless user explicitly asks to watch/monitor or switch into WeChat/apps
    if _SCREEN_QA_RE.search(raw) and not re.search(r"(?:盯一下|盯着|盯屏|监控|等它|完成时|变绿时|微信|企业微信|钉钉|飞书|给[^\s]{1,8}发|登录进去|点击登录)", raw):
        return "SCREEN_QA", {}

    if _WATCH_CREATE_RE.search(raw):
        return "WATCH_CREATE", {}

    # v3.4.0 Safe Zero-Click Dry-Run onboarding demo
    if _DRY_RUN_RE.search(raw):
        return "DRY_RUN", {}

    # v3.4.0 Async Task Ledger status check
    if _LEDGER_QA_RE.search(raw):
        return "LEDGER_QA", {}

    # v3.4.0 System Audio (meeting / video playback) Q&A
    if _AUDIO_QA_RE.search(raw):
        return "AUDIO_QA", {}

    # Native Super-Toolset intent (image gen, SVG/HTML canvas, system controls, clipboard, timers, shell, clock/web)
    if _TOOL_INTENT_RE.search(raw) and not re.search(r"(?:打开微信|给[^\s]{1,8}(?:发|留言)|登录进去|点击登录)", raw):
        return "TOOL", {}

    # Pure read-only Knowledge Base questions (even if mentioning noun "登录入口/登录地址/登录账号")
    # must route to KB_QA instead of launching a 30s ACT GUI automation session!
    if (
        _KB_QA_RE.search(raw)
        and re.search(
            r"(?:知识库(?:里|中)?|(?:地址|入口|网址|端口|账号|租户|租户名|配置|版本|架构)是(?:什么|多少|啥)|介绍一下|介绍下|是什么|有哪些|怎么配)",
            raw,
        )
        and not re.search(
            r"(?:打开|启动|访问|切到|切换到|进入|点击|点一下|登录进去|去登录|帮我登录|并登录|运行剧本|给[^\s，,。]{1,8}(?:发|说|留言)|微信|企业微信|钉钉|飞书)",
            raw,
        )
    ):
        return "KB_QA", {}

    # Action execution (pronoun expansion for "刚才那个地址/链接")
    if _ACT_RE.search(raw):
        resolved_goal = raw
        last_url = str((memory or {}).get("last_url") or "").strip()
        if last_url and re.search(r"(?:刚才那个|上面那个|这个)(?:地址|链接|网址|环境)", raw):
            resolved_goal = f"{raw}（参考地址：{last_url}）"
        return "ACT", {"resolved_goal": resolved_goal}

    # Knowledge Base QA (read-only lookup without touching mouse)
    if _KB_QA_RE.search(raw):
        return "KB_QA", {}

    return "CHAT", {}


def _call_jarvis_llm(
    *,
    endpoint: str,
    model: str,
    api_key: str,
    user_text: str,
    history_turns: List[Dict[str, str]],
    image_bytes: Optional[bytes] = None,
    image_mime: str = "image/jpeg",
    timeout_sec: float = 45.0,
    persona: str = "pragmatic",
    enable_tools: bool = True,
    tool_ctx: Optional[Dict[str, Any]] = None,
    hud_state_path: Optional[Path] = None,
    max_tool_rounds: int = 4,
    tools_used_out: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """OpenAI-compatible multimodal/text completion with native multi-round ReAct tool-calling."""
    from stream_copilot import _urlopen_lan_safe, normalize_openai_endpoints

    chat_ep, _ = normalize_openai_endpoints(endpoint)
    sys_prompt = JARVIS_BUTLER_PROMPT if persona == "butler" else JARVIS_SYSTEM_PROMPT
    messages: List[Dict[str, Any]] = [{"role": "system", "content": sys_prompt}]
    for tr in history_turns[-6:]:
        role = tr.get("role")
        content = str(tr.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            messages.append({"role": role, "content": content[:420]})

    if image_bytes:
        b64 = base64.b64encode(image_bytes).decode("ascii")
        messages.append({
            "role": "user",
            "content": [
                {"type": "text", "text": user_text},
                {"type": "image_url", "image_url": {"url": f"data:{image_mime};base64,{b64}"}},
            ],
        })
    else:
        messages.append({"role": "user", "content": user_text})

    tools_schema: List[Dict[str, Any]] = []
    if enable_tools:
        try:
            from jarvis_tools import JARVIS_TOOL_SCHEMAS

            tools_schema = list(JARVIS_TOOL_SCHEMAS)
        except Exception:
            tools_schema = []

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    def _post(body_dict: Dict[str, Any]) -> Dict[str, Any]:
        req = urllib.request.Request(
            chat_ep,
            data=json.dumps(body_dict, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with _urlopen_lan_safe(req, timeout=timeout_sec) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))

    eff_model = (model or "gpt-6-luna").strip()
    use_tools = bool(tools_schema)
    failover_model = "deepseek-v4.1-flash-1017"

    def _build_round_payload(active_mdl: str, allow_tools: bool, allow_think_ctrl: bool, round_idx: int) -> Dict[str, Any]:
        ml = active_mdl.lower()
        is_oai_r = any(k in ml for k in ("gpt-5", "gpt-6", "o1", "o3", "o4"))
        pl_d: Dict[str, Any] = {
            "model": active_mdl,
            "messages": messages,
            "stream": False,
        }
        if is_oai_r:
            pl_d["max_completion_tokens"] = 4096 if allow_tools else 520
            pl_d["reasoning_effort"] = "low"
        else:
            pl_d["temperature"] = 0.35
            pl_d["max_tokens"] = 4096 if allow_tools else 360
            if allow_think_ctrl and any(k in ml for k in ("deepseek", "qwen", "glm")):
                pl_d["thinking"] = {"type": "disabled"}
                if "qwen" in ml:
                    pl_d["enable_thinking"] = False
        if allow_tools and round_idx < max_tool_rounds:
            pl_d["tools"] = tools_schema
            pl_d["tool_choice"] = "auto"
        return pl_d

    use_thinking_ctrl = True
    cur_active_model = eff_model
    for _round in range(max(1, max_tool_rounds + 1)):
        payload = _build_round_payload(cur_active_model, use_tools, use_thinking_ctrl, _round)
        try:
            data = _post(payload)
        except urllib.error.HTTPError as he:
            if he.code in (400, 422):
                retried = False
                if "thinking" in payload or "enable_thinking" in payload:
                    payload.pop("thinking", None)
                    payload.pop("enable_thinking", None)
                    use_thinking_ctrl = False
                    retried = True
                try:
                    data = _post(payload) if retried else (_ for _ in ()).throw(he)
                except urllib.error.HTTPError:
                    if "tools" in payload:
                        payload.pop("tools", None)
                        payload.pop("tool_choice", None)
                        use_tools = False
                        data = _post(payload)
                    else:
                        raise
            elif (
                int(he.code) in (429, 500, 502, 503, 504)
                and cur_active_model.lower() != failover_model
                and not any(h in chat_ep.lower() for h in ("127.0.0.1", "localhost"))
            ):
                cur_active_model = failover_model
                data = _post(_build_round_payload(cur_active_model, use_tools, True, _round))
            else:
                raise
        except Exception as net_exc:
            if (
                any(k in str(net_exc).lower() for k in ("timed out", "timeout", "connection reset"))
                and cur_active_model.lower() != failover_model
                and not any(h in chat_ep.lower() for h in ("127.0.0.1", "localhost"))
            ):
                cur_active_model = failover_model
                data = _post(_build_round_payload(cur_active_model, use_tools, True, _round))
            else:
                raise

        choices = data.get("choices") or []
        if not choices:
            return "暂时没收到模型回复，请稍后再试。"
        msg = choices[0].get("message") or {}
        tool_calls = msg.get("tool_calls") or []

        if tool_calls and use_tools and _round < max_tool_rounds:
            from jarvis_tools import TOOL_FRIENDLY_LABELS, execute_jarvis_tool

            messages.append({
                "role": "assistant",
                "content": msg.get("content") or "",
                "tool_calls": tool_calls,
            })
            for tc in tool_calls[:4]:
                tc_id = str(tc.get("id") or f"call_{_round}")
                fn_obj = tc.get("function") or {}
                fn_name = str(fn_obj.get("name") or "").strip()
                fn_args = fn_obj.get("arguments") or "{}"
                friendly = TOOL_FRIENDLY_LABELS.get(fn_name, fn_name)
                write_jarvis_hud_state(
                    state="working",
                    kicker="TIANSHU · TOOL",
                    text=f"正在调用「{friendly}」处理你的请求…",
                    sub=f"工具执行中 ({fn_name})",
                    route="TOOL",
                    state_path=hud_state_path,
                )
                res_obj = execute_jarvis_tool(fn_name, fn_args, ctx=tool_ctx)
                if tools_used_out is not None:
                    tools_used_out.append({
                        "tool": fn_name,
                        "label": friendly,
                        "ok": bool(res_obj.get("ok", False)),
                        "summary": str(res_obj.get("summary") or res_obj.get("error") or "")[:140],
                    })
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc_id,
                    "content": json.dumps(res_obj, ensure_ascii=False)[:4200],
                })
            continue

        txt = str(msg.get("content") or "").strip()
        txt = re.sub(r"<think>[\s\S]*?</think>", "", txt).strip()
        return txt or "已完成处理。"

    return "工具执行已完成。"


def run_jarvis_turn(
    *,
    utterance: str,
    endpoint: str,
    model: str,
    api_key: str,
    kb_dir: Optional[str] = None,
    capture_screen_fn: Optional[Callable[[], Any]] = None,
    execute_action_fn: Optional[Callable[[str], Dict[str, Any]]] = None,
    speak: bool = True,
    hud_state_path: Optional[Path] = None,
    memory_path: Optional[Path] = None,
    context_app: Optional[str] = None,
    watch_mgr: Optional[Any] = None,
    sys_audio_fn: Optional[Callable[[], str]] = None,
    dry_run_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    persona: Optional[str] = None,
    ledger_path: Optional[Path] = None,
    permission_mode: str = "standard",
) -> Dict[str, Any]:
    """Execute one full J.A.R.V.I.S. conversational or action turn with HUD + optional TTS feedback."""
    from jarvis_tts import get_jarvis_speaker
    from task_ledger import format_ledger_summary_zh, record_task_finish, record_task_start

    t0 = time.perf_counter()
    eff_persona = (persona or load_jarvis_persona()).strip().lower()
    if eff_persona not in ("pragmatic", "butler", "warm"):
        eff_persona = "pragmatic"
    speaker = get_jarvis_speaker()
    if hasattr(speaker, "set_persona"):
        speaker.set_persona(eff_persona)
    # Immediately cut off any previous TTS on new input (barge-in!)
    speaker.stop()

    raw_u = str(utterance or "").strip()
    if raw_u:
        try:
            from asr_refiner import repair_domain_transcript
            raw_u = repair_domain_transcript(raw_u)
        except Exception:
            pass
    woke, bare_wake, stripped = extract_jarvis_wake(raw_u)
    clean_u = stripped if woke else raw_u
    mem = load_jarvis_memory(memory_path)

    if bare_wake or not clean_u:
        reply = "先生，我在，请吩咐。" if eff_persona == "butler" else "我在，请讲。"
        write_jarvis_hud_state(
            state="listening",
            kicker="TIANSHU · LISTENING",
            text=reply,
            sub="持续聆听中 · 直接说出指令或问题即可",
            route="WAKE",
            state_path=hud_state_path,
        )
        if speak:
            speaker.speak_cue_async("wake")
        return {
            "ok": True,
            "route": "BARE_WAKE",
            "reply": reply,
            "keep_listening": True,
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }

    route, meta = classify_jarvis_intent(clean_u, mem)
    if meta.get("clear_pending"):
        mem["pending_recipient"] = ""

    if route == "ABORT":
        if mem.get("pending_recipient"):
            mem["pending_recipient"] = ""
            save_jarvis_memory(mem, memory_path)
        reply = "好的，已停止。"
        write_jarvis_hud_state(
            state="idle",
            kicker="TIANSHU · STANDBY",
            text=reply,
            sub="已停止当前任务",
            route="ABORT",
            state_path=hud_state_path,
        )
        if speak:
            speaker.speak_cue_async("ack_stop")
        return {
            "ok": True,
            "route": "ABORT",
            "reply": reply,
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }

    if route == "CLARIFY":
        rcpt = meta.get("pending_recipient") or ""
        mem["pending_recipient"] = rcpt
        save_jarvis_memory(mem, memory_path)
        reply = f"要给{rcpt}发什么内容？直接说就行。"
        write_jarvis_hud_state(
            state="speaking",
            kicker="TIANSHU · CLARIFY",
            text=reply,
            sub=f"等待补充给「{rcpt}」的消息内容",
            route="CLARIFY",
            state_path=hud_state_path,
        )
        if speak:
            speaker.speak_async(
                reply,
                on_done=lambda _ok: write_jarvis_hud_state(
                    state="listening", kicker="TIANSHU · LISTENING",
                    text=reply, sub="直接说出要发送的内容", route="CLARIFY", state_path=hud_state_path,
                ),
            )
        return {
            "ok": True,
            "route": "CLARIFY",
            "reply": reply,
            "keep_listening": True,
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }

    if route in ("WATCH_CREATE", "WATCH_LIST", "WATCH_CANCEL"):
        from proactive_sentinel import parse_watch_intent_zh

        if watch_mgr is None:
            reply = "当前会话未挂载后台盯屏哨兵，请通过热引擎守护调用。"
        elif route == "WATCH_CANCEL":
            res_c = watch_mgr.cancel_watch("all")
            cnt = int(res_c.get("cancelled_count") or 0)
            reply = (f"好的{'先生，' if eff_persona == 'butler' else ''}已取消全部 {cnt} 条盯屏监控，后台已恢复零占用待机。"
                     if cnt > 0 else "当前没有正在运行的盯屏监控。")
        elif route == "WATCH_LIST":
            active_w = watch_mgr.list_watches(active_only=True)
            if not active_w:
                reply = "当前没有活跃的盯屏哨兵。"
            else:
                desc = "；".join(str(x.get("description") or x.get("condition") or "")[:24] for x in active_w[:3])
                reply = f"后台共有 {len(active_w)} 条盯屏监控中：{desc}。"
        else:
            spec = parse_watch_intent_zh(clean_u)
            created = watch_mgr.add_watch(
                condition=spec["condition"],
                mode=spec["mode"],
                keywords=spec["keywords"],
                negate=spec["negate"],
                target_app=spec["target_app"],
                confirm_with_jev=spec["confirm_with_jev"],
                description=spec["description"],
            )
            jev_note = "（已开启 Jev 语义确认防误报）" if spec.get("confirm_with_jev") else ""
            reply = f"{'好的先生，' if eff_persona == 'butler' else '好的，'}已启动后台零 Token 盯屏哨兵「{created['description']}」{jev_note}，触发后立刻提醒你。"

        write_jarvis_hud_state(
            state="speaking" if speak else "idle",
            kicker="TIANSHU · SENTINEL",
            text=reply,
            sub="后台 dHash + 端侧 Vision OCR 零 Token 守望",
            route=route,
            state_path=hud_state_path,
        )
        if speak:
            speaker.speak_async(
                reply,
                on_done=lambda _ok: write_jarvis_hud_state(
                    state="idle", kicker="TIANSHU · STANDBY",
                    text="", sub="", route="IDLE", state_path=hud_state_path,
                ),
            )
        return {
            "ok": True,
            "route": route,
            "reply": reply,
            "persona": eff_persona,
            "active_watches": watch_mgr.list_watches(active_only=True) if watch_mgr is not None else [],
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }

    if route == "LEDGER_QA":
        active_w = watch_mgr.list_watches(active_only=True) if watch_mgr is not None else []
        reply = format_ledger_summary_zh(limit=4, active_watches=active_w, ledger_path=ledger_path)
        if eff_persona == "butler":
            reply = f"先生，{reply}"
        write_jarvis_hud_state(
            state="speaking" if speak else "idle",
            kicker="TIANSHU · LEDGER",
            text=reply,
            sub="异步任务账本实时回读 (<2ms)",
            route="LEDGER_QA",
            state_path=hud_state_path,
        )
        if speak:
            speaker.speak_async(
                reply,
                on_done=lambda _ok: write_jarvis_hud_state(
                    state="idle", kicker="TIANSHU · STANDBY",
                    text="", sub="", route="IDLE", state_path=hud_state_path,
                ),
            )
        return {
            "ok": True,
            "route": "LEDGER_QA",
            "reply": reply,
            "persona": eff_persona,
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }

    if route == "DRY_RUN":
        write_jarvis_hud_state(
            state="working",
            kicker="TIANSHU · DRY RUN",
            text="正在真屏安全演练：只探测控件并画教学瞄准圈，全程零点击…",
            sub="零鼠标干扰 · 零写操作",
            route="DRY_RUN",
            state_path=hud_state_path,
        )
        if dry_run_fn is None:
            dr_res: Dict[str, Any] = {"ok": False, "summary": "当前环境未绑定真屏演练回调。"}
        else:
            dr_res = dry_run_fn()
        reply = str(dr_res.get("summary") or "真屏安全演练已完成，全程零点击。")
        write_jarvis_hud_state(
            state="speaking" if speak else "idle",
            kicker="TIANSHU · DRY RUN PASS",
            text=reply,
            sub="安全演练完成 · 零点击零修改",
            route="DRY_RUN",
            state_path=hud_state_path,
        )
        if speak:
            speaker.speak_async(
                reply,
                on_done=lambda _ok: write_jarvis_hud_state(
                    state="idle", kicker="TIANSHU · STANDBY",
                    text="", sub="", route="IDLE", state_path=hud_state_path,
                ),
            )
        return {
            "ok": bool(dr_res.get("ok", False)),
            "route": "DRY_RUN",
            "reply": reply,
            "dry_run": dr_res,
            "persona": eff_persona,
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }

    if route == "AUDIO_QA":
        sys_txt = ""
        if sys_audio_fn is not None:
            try:
                sys_txt = str(sys_audio_fn() or "").strip()
            except Exception:
                sys_txt = ""
        if not sys_txt:
            reply = (
                "当前还没有录到最近 5 分钟的系统播放音频字幕。请先在菜单栏 ✦ 或主控制台「环境体检」里开启「系统音频听觉」，再问我刚才会议或视频讲了什么。"
            )
            write_jarvis_hud_state(
                state="speaking" if speak else "idle",
                kicker="TIANSHU · SYS AUDIO",
                text=reply,
                sub="默认关闭 0% CPU · 按需开启会议/视频听觉",
                route="AUDIO_QA",
                state_path=hud_state_path,
            )
            if speak:
                speaker.speak_async(
                    reply,
                    on_done=lambda _ok: write_jarvis_hud_state(
                        state="idle", kicker="TIANSHU · STANDBY",
                        text="", sub="", route="IDLE", state_path=hud_state_path,
                    ),
                )
            return {
                "ok": True,
                "route": "AUDIO_QA",
                "reply": reply,
                "used_sys_audio": False,
                "persona": eff_persona,
                "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            }
        # Answer using recent rolling system audio transcript!
        write_jarvis_hud_state(
            state="working",
            kicker="TIANSHU · SYS AUDIO",
            text="正在结合最近 5 分钟系统音频字幕整理回答…",
            sub="端侧零录音落盘字幕缓冲",
            route="AUDIO_QA",
            state_path=hud_state_path,
        )
        audio_prompt = f"{clean_u}\n\n【最近 5 分钟电脑系统播放音频实时字幕】\n{sys_txt}"
        if not endpoint:
            reply = f"最近录到的系统音频要点：{sys_txt[-180:]}"
        else:
            try:
                reply = _call_jarvis_llm(
                    endpoint=endpoint,
                    model=model,
                    api_key=api_key,
                    user_text=audio_prompt,
                    history_turns=list(mem.get("turns") or []),
                    persona=eff_persona,
                )
            except Exception as exc:
                reply = f"总结系统音频失败：{str(exc)[:90]}"
        mem["turns"].append({"role": "user", "content": clean_u})
        mem["turns"].append({"role": "assistant", "content": reply})
        save_jarvis_memory(mem, memory_path)
        write_jarvis_hud_state(
            state="speaking" if speak else "idle",
            kicker="TIANSHU · SPEAKING",
            text=reply,
            sub="系统音频听觉问答完成",
            route="AUDIO_QA",
            state_path=hud_state_path,
        )
        if speak:
            speaker.speak_async(
                reply,
                on_done=lambda _ok: write_jarvis_hud_state(
                    state="idle", kicker="TIANSHU · STANDBY",
                    text="", sub="", route="IDLE", state_path=hud_state_path,
                ),
            )
        return {
            "ok": True,
            "route": "AUDIO_QA",
            "reply": reply,
            "used_sys_audio": True,
            "persona": eff_persona,
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }

    if route == "ACT":
        eff_goal = str(meta.get("resolved_goal") or clean_u)
        task_id = record_task_start(eff_goal, kind="ACT", target_app=context_app or "", ledger_path=ledger_path)
        write_jarvis_hud_state(
            state="working",
            kicker="TIANSHU · EXECUTING",
            text=f"收到，正在执行：{eff_goal[:52]}",
            sub="已转交桌面引擎 · 点击磁核或喊「停」可急停",
            route="ACT",
            state_path=hud_state_path,
        )
        if speak:
            speaker.speak_cue_async("ack_act")
        if execute_action_fn is None:
            reply = "当前环境未绑定桌面执行回调，无法执行动手操作。"
            action_res: Dict[str, Any] = {"ok": False, "status": "REVIEW", "verdict_reason": reply}
        else:
            action_res = execute_action_fn(eff_goal)
            st = str(action_res.get("status") or "REVIEW").upper()
            v_reason = str(action_res.get("verdict_reason") or action_res.get("reason") or "").strip()
            if st == "PASS":
                reply = v_reason or ("先生，任务已全部办妥。" if eff_persona == "butler" else "任务已经完成了。")
            elif v_reason.startswith("已核对群聊「") and "[safety_gate_paused]" in v_reason:
                # The orb has no confirmation card. Keep the draft private when
                # text-to-speech is enabled and explain the one remaining action.
                reply = "群聊草稿已填好，尚未发送。请在聊天窗口核对群名和正文后手动发送。"
            else:
                reply = f"任务已暂停：{v_reason or '需要你确认一下画面。'}"
        record_task_finish(
            task_id,
            status=str(action_res.get("status") or "REVIEW"),
            summary=reply,
            duration_ms=(time.perf_counter() - t0) * 1000.0,
            ledger_path=ledger_path,
        )

        kb_c = action_res.get("kb_context") or {}
        if kb_c.get("selected_test_url"):
            mem["last_url"] = str(kb_c["selected_test_url"])
        mem["turns"].append({"role": "user", "content": eff_goal})
        mem["turns"].append({"role": "assistant", "content": reply})
        save_jarvis_memory(mem, memory_path)

        act_followup = should_open_followup_listen(reply)
        write_jarvis_hud_state(
            state="speaking" if speak else ("listening" if act_followup else "idle"),
            kicker=f"TIANSHU · {'DIAGNOSIS' if action_res.get('diagnosis') else action_res.get('status', 'DONE')}",
            text=reply,
            sub=("请检查聊天窗口或任务记录" if action_res.get("status") == "REVIEW" else
                 "✦ 排查完成 · 说完自动开启 18 秒免唤醒追听" if act_followup else "任务执行完成 · 可直接继续吩咐下一步"),
            route="ACT",
            state_path=hud_state_path,
        )
        if speak:
            speaker.speak_async(
                reply,
                on_done=lambda _ok: write_jarvis_hud_state(
                    state="listening" if (_ok and act_followup) else "idle",
                    kicker="TIANSHU · 灵识追听" if (_ok and act_followup) else "TIANSHU · STANDBY",
                    text=reply if (_ok and act_followup) else "",
                    sub="✦ 我在听 · 直接接着说即可（18 秒免唤醒）" if (_ok and act_followup) else "",
                    route="FOLLOWUP_LISTEN" if (_ok and act_followup) else "IDLE",
                    state_path=hud_state_path,
                ),
            )
        return {
            "ok": bool(action_res.get("ok", action_res.get("status") == "PASS")),
            "route": "ACT",
            "status": action_res.get("status", "REVIEW"),
            "reply": reply,
            "keep_listening": act_followup,
            "action_result": action_res,
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }

    # SCREEN_QA / KB_QA / TOOL / CHAT (with full 12-tool ReAct + Mark-IV Cognitive Soul!)
    update_soul_profile_from_utterance(clean_u)
    is_prefetched_conversational_tool = bool(route == "TOOL" and _PURE_CLOCK_OR_WEATHER_RE.match(clean_u))
    working_text = (
        "正在看一眼当前屏幕并分析…" if route == "SCREEN_QA" else
        ("正在检索本地知识库并推演…" if route == "KB_QA" else
         ("正在感知当地实时天气与情境…" if (is_prefetched_conversational_tool and _WEATHER_PREFETCH_RE.search(clean_u)) else
          ("正在调动本机工具为你执行…" if route == "TOOL" else "正在自主思考与推演…")))
    )
    write_jarvis_hud_state(
        state="working",
        kicker=f"TIANSHU · {'THINKING' if route == 'CHAT' or is_prefetched_conversational_tool else route}",
        text=working_text,
        sub="✦ 灵识推演已激活 · 结合时段与场景延伸思考" if route in ("CHAT", "KB_QA") or is_prefetched_conversational_tool else "12 项原生工具权限已就绪",
        route=route,
        state_path=hud_state_path,
    )
    if speak and route in ("SCREEN_QA", "KB_QA", "TOOL") and not is_prefetched_conversational_tool:
        speaker.speak_cue_async("ack_screen" if route == "SCREEN_QA" else ("ack_kb" if route == "KB_QA" else "ack_act"))

    frame_bytes: Optional[bytes] = None
    frame_mime = "image/jpeg"
    capture_err = ""
    privacy_masked_reason = ""
    if route == "SCREEN_QA" and capture_screen_fn is not None:
        try:
            pkt = capture_screen_fn()
            if pkt is not None and getattr(pkt, "privacy_masked", False):
                privacy_masked_reason = str(getattr(pkt, "mask_reason", "") or "sensitive_window")
            elif pkt is not None and getattr(pkt, "image_bytes", b""):
                frame_bytes = pkt.image_bytes
                frame_mime = getattr(pkt, "mime_type", "image/jpeg") or "image/jpeg"
            else:
                capture_err = "empty_capture_frame"
        except Exception as exc:
            frame_bytes = None
            capture_err = f"{type(exc).__name__}: {str(exc)[:180]}"

    kb_prompt = ""
    kb_meta: Dict[str, Any] = {}
    if route in ("KB_QA", "SCREEN_QA"):
        try:
            from kb_retriever import resolve_configured_kb_dir, retrieve_kb_context

            rk = resolve_configured_kb_dir(kb_dir)
            if rk is not None:
                kb_query = clean_u
                kres = retrieve_kb_context(rk, kb_query, top_k=3, probe_reachability=False)
                if kres.get("used"):
                    kb_prompt = str(kres.get("prompt_context") or "")
                    kb_meta = {
                        "used": True,
                        "selected_test_url": kres.get("selected_test_url", ""),
                        "selected_source": kres.get("selected_source", ""),
                    }
                    if kres.get("selected_test_url"):
                        mem["last_url"] = str(kres["selected_test_url"])
        except Exception:
            pass

    allow_net_cap = bool(endpoint and "example.invalid" not in endpoint)
    cog_capsule, cog_meta = build_cognitive_context_capsule(
        clean_u, context_app=context_app, allow_network_prefetch=allow_net_cap
    )
    if cog_meta.get("prefetched_weather"):
        tools_used_prefetch = [{"tool": "web_fetch_and_search", "args": {"action": "live_weather"}, "ok": True}]
    else:
        tools_used_prefetch = []

    prompt_text = clean_u
    if route in ("CHAT", "KB_QA") or is_prefetched_conversational_tool:
        prompt_text = f"{clean_u}\n\n{cog_capsule}"
    elif route == "TOOL":
        prompt_text = f"{clean_u}\n\n{cog_capsule}"
    if route == "SCREEN_QA":
        app_hdr = f"【当前前台应用：{context_app}】\n" if context_app else ""
        ocr_block = ""
        if frame_bytes:
            try:
                from ocr_engine import extract_plain_ocr_text

                ocr_raw = extract_plain_ocr_text(frame_bytes, max_chars=2200).strip()
                if ocr_raw:
                    # Filter out Jarvis's own HUD boilerplate lines so OCR focuses 100% on the user's app!
                    ocr_lines = [
                        ln.strip() for ln in ocr_raw.splitlines()
                        if ln.strip() and not any(k in ln for k in ("TIANSHU ·", "T.I.A.N.S.H.U", "天枢 ·", "J.A.R.V.I.S", "JARVIS ·", "点击磁核", "看屏诊断", "语音监听中", "全双工语音", "零 Token"))
                    ]
                    if ocr_lines:
                        ocr_block = "\n\n【本机端侧 Apple Vision OCR 逐字精准识别（以这里的 IP/租户/报错原文为准，严禁猜错数字）】\n" + "\n".join(ocr_lines)[:1800]
            except Exception:
                pass
        prompt_text = (
            f"{app_hdr}{clean_u}\n\n"
            "【实时看屏诊断要求】请忽略画面中的天枢（TIANSHU）悬浮球与卡片本身，专注底层真实业务窗口与下方 OCR 文本，按如下简洁三段结构输出（总计 ≤ 150 字，便于屏幕卡片美观排版与语音播报）：\n"
            "第1行：一句话结论（平台/页面名 + 核心状态或报错数量）；\n"
            "中间行（如有 2~3 个关键项/报错）：每条用「• 」开头单独成行，简短精准；\n"
            "最后1行：以「下一步建议：」开头给 1 句最直接可落地的操作建议。\n"
            "禁用 Markdown 粗体/标题/代码块/长链接，严禁套话。"
            f"{ocr_block}"
        )
    if kb_prompt:
        prompt_text = f"{prompt_text}\n\n{kb_prompt}"
    if route == "SCREEN_QA" and frame_bytes is None:
        if privacy_masked_reason:
            prompt_text += f"\n（注：当前前台命中隐私保护窗口 {privacy_masked_reason}，已自动黑屏遮罩未向模型发送画面，请如实简短告知用户。）"
        elif any(k in capture_err.upper() for k in ("SCREEN_RECORDING", "DENIED", "CAPTURE_BLOCKED", "LOCKED")):
            prompt_text += f"\n（注：当前未能抓取前台屏幕，原因：{capture_err}；请简短告知用户检查屏幕录制权限或解锁屏幕。）"
        elif capture_err:
            prompt_text += f"\n（注：抓屏内部异常：{capture_err}；请简短向用户如实反馈该错误，不要误报为缺少权限。）"
        else:
            prompt_text += "\n（注：当前未绑定抓屏通道，请简短告知用户直接贴报错文本。）"

    tools_used: List[Dict[str, Any]] = list(tools_used_prefetch)
    omni_pcm_audio: bytes = b""
    voice_engine_used = "none"
    tool_ctx: Dict[str, Any] = {
        "endpoint": endpoint,
        "model": model,
        "api_key": api_key,
        "kb_dir": kb_dir,
        "permission_mode": str(permission_mode or "standard").strip().lower(),
        "context_app": context_app or "",
        "capture_screen_fn": capture_screen_fn,
        "execute_action_fn": execute_action_fn,
        "watch_mgr": watch_mgr,
    }
    if not endpoint:
        reply = "还没配置大模型接口，请在天枢（TIANSHU）控制台的「自接入模型」里填好 Endpoint 和密钥。"
    else:
        # Tier-1 Living Voice Fast-Path: when speaking a conversational / KB / prefetched-weather turn,
        # stream native multimodal human speech (`qwen3.5-omni-flash`, real breath & natural emotional inflection!)
        can_use_omni_talker = bool(
            speak
            and frame_bytes is None
            and (route in ("CHAT", "KB_QA") or is_prefetched_conversational_tool)
            and "example.invalid" not in endpoint
        )
        reply = ""
        streamed_live_audio = False
        followup_box = [False]
        reply_box = [""]

        def _on_speech_finished_stream(completed: bool) -> None:
            f_act = followup_box[0]
            r_fin = reply_box[0]
            if completed and f_act:
                write_jarvis_hud_state(
                    state="listening",
                    kicker="TIANSHU · 灵识追听",
                    text=r_fin,
                    sub="✦ 我在听 · 直接接着说即可（18 秒免唤醒）",
                    route="FOLLOWUP_LISTEN",
                    state_path=hud_state_path,
                )
                p_st = hud_state_path or JARVIS_STATE_PATH
                try:
                    snap_seq = int(json.loads(p_st.read_text(encoding="utf-8")).get("seq") or 0)
                except Exception:
                    snap_seq = 0

                def _expire_fu() -> None:
                    try:
                        cur_d = json.loads(p_st.read_text(encoding="utf-8"))
                        if int(cur_d.get("seq") or -1) == snap_seq and cur_d.get("state") == "listening":
                            write_jarvis_hud_state(
                                state="idle", kicker="TIANSHU · STANDBY",
                                text="", sub="", route="IDLE", state_path=hud_state_path,
                            )
                    except Exception:
                        pass

                t_e = threading.Timer(18.0, _expire_fu)
                t_e.daemon = True
                t_e.start()
            else:
                write_jarvis_hud_state(
                    state="idle", kicker="TIANSHU · STANDBY",
                    text="", sub="", route="IDLE", state_path=hud_state_path,
                )

        if can_use_omni_talker:
            import queue as _q_mod
            pcm_q: "_q_mod.Queue[Optional[bytes]]" = _q_mod.Queue()
            speaker.play_pcm_stream_queue_async(pcm_q, on_done=_on_speech_finished_stream)

            def _on_preview_txt(partial_txt: str) -> None:
                write_jarvis_hud_state(
                    state="working",
                    kicker="TIANSHU · THINKING",
                    text=partial_txt,
                    sub="✦ 灵识推演回应中 · 呼吸感人声即将播报",
                    route=route,
                    state_path=hud_state_path,
                )

            def _on_first_chunk(partial_txt: str) -> None:
                write_jarvis_hud_state(
                    state="speaking",
                    kicker="TIANSHU · SPEAKING",
                    text=partial_txt or "正在回应…",
                    sub="✦ 原生呼吸感人声实时流式播报中 · 点击磁核可打断",
                    route=route,
                    state_path=hud_state_path,
                )

            def _on_pre_eof(final_txt: str) -> None:
                if final_txt:
                    reply_box[0] = final_txt
                    followup_box[0] = should_open_followup_listen(final_txt)

            try:
                reply, omni_pcm_audio = _call_jarvis_omni_talker(
                    endpoint=endpoint,
                    api_key=api_key,
                    user_text=prompt_text,
                    history_turns=list(mem.get("turns") or []),
                    persona=eff_persona,
                    pcm_stream_queue=pcm_q,
                    on_first_audio_ready=_on_first_chunk,
                    on_text_preview=_on_preview_txt,
                    on_complete_before_eof=_on_pre_eof,
                )
                if reply and len(omni_pcm_audio) > 1024:
                    voice_engine_used = "qwen3.5-omni-talker-stream"
                    streamed_live_audio = True
                    reply_box[0] = reply
                    followup_box[0] = should_open_followup_listen(reply)
                else:
                    speaker.stop()
            except Exception:
                speaker.stop()
                reply, omni_pcm_audio = "", b""

        if not reply:
            try:
                reply = _call_jarvis_llm(
                    endpoint=endpoint,
                    model=model,
                    api_key=api_key,
                    user_text=prompt_text,
                    history_turns=list(mem.get("turns") or []),
                    image_bytes=frame_bytes,
                    image_mime=frame_mime,
                    persona=eff_persona,
                    enable_tools=(route in ("TOOL", "CHAT", "KB_QA") or (route == "SCREEN_QA" and frame_bytes is None)),
                    tool_ctx=tool_ctx,
                    hud_state_path=hud_state_path,
                    tools_used_out=tools_used,
                )
                if speak:
                    voice_engine_used = "neural-prosody-pipeline"
            except Exception as exc:
                reply = f"调用大模型失败：{str(exc)[:100]}"

    mem["turns"].append({"role": "user", "content": clean_u})
    mem["turns"].append({"role": "assistant", "content": reply})
    save_jarvis_memory(mem, memory_path)

    followup_active = should_open_followup_listen(reply)
    reply_box[0] = reply
    followup_box[0] = followup_active
    is_omni_v = voice_engine_used.startswith("qwen3.5-omni-talker")
    sub_speaking = (
        "✦ 原生呼吸感人声播报中 · 说完自动追听" if (is_omni_v and followup_active) else
        ("✦ 原生呼吸感人声播报中 · 点击磁核可打断" if is_omni_v else
         (f"已调用 {len(tools_used)} 项工具 · 说完自动追听" if (tools_used and followup_active) else
          "自然情绪韵律播报中 · 点击磁核或说话可随时打断"))
    )

    # Guard against overwriting `listening` if a short streamed clip already finished right as loop closed
    if not (streamed_live_audio and not speaker.is_speaking):
        write_jarvis_hud_state(
            state="speaking" if speak else ("listening" if followup_active else "idle"),
            kicker="TIANSHU · SPEAKING" if speak else ("TIANSHU · 灵识追听" if followup_active else "TIANSHU · REPLY"),
            text=reply,
            sub=sub_speaking,
            route=route,
            state_path=hud_state_path,
        )

    if speak and not streamed_live_audio:
        if len(omni_pcm_audio) > 1024:
            speaker.play_pcm_bytes_async(omni_pcm_audio, spoken_text=reply, on_done=_on_speech_finished_stream)
        else:
            speaker.speak_async(reply, on_done=_on_speech_finished_stream)

    return {
        "ok": True,
        "route": route,
        "reply": reply,
        "keep_listening": followup_active,
        "proactive_followup": followup_active,
        "voice_engine": voice_engine_used,
        "tools_used": tools_used,
        "kb_context": kb_meta,
        "used_screen_vision": frame_bytes is not None,
        "capture_error": capture_err,
        "privacy_masked_reason": privacy_masked_reason,
        "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1),
    }
