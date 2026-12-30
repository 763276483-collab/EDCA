"""Declarative local styling of an EDCA reply, annotation or floating input bar."""
from __future__ import annotations

import re
import unicodedata

from .skydive_dialogue import contains_sensitive


_CARD = (r"(?:回答框|回复框|文字框|文本框|对话框|讲解框|批注框?|屏幕批注|卡片|[这那]个框|"
         r"(?:回答|回复|解释|文字)卡片?|回答内容|回复内容|(?:回答|回复|解释)(?=的?(?:字|文字|文本|更好读|读起来)))")
_BAR = r"(?:悬浮|浮动)(?:的)?输入(?:条|栏|框)"
_AVOID = re.compile(
    rf"(?:请你?|麻烦你?)?(?:帮我)?(?:别|不要)(?:再)?让(?:这[个张]|那[个张])?"
    rf"(?:{_CARD}|框|矿)(?:再)?(?:遮挡|挡|遮)(?:住|着|到)?(?:这个|那个)?"
    r"(?:公式|图表|原文|内容|文字|图片|图|正文|题目|答案)"
)
_FONT = r"(?:文字|文本|字体|字号|字形|字色|字)(?:的)?(?:大小|颜色|粗细)?"
_OWNER = r"(?:edca的?|你的?|刚才的|当前的|现在的|这[个张条段些]|那[个张条段些]){0,3}"
_OBJECT = re.compile(
    rf"{_OWNER}(?:(?P<bar>{_BAR})|(?P<card>{_CARD})|(?P<font>{_FONT}))"
    r"(?:里面|里|中|上)?的?"
)
_LEAD = re.compile(
    r"麻烦你?|请你?|你帮我|你(?=把|将)|我想(?:要)?(?=把|让|将)|帮我|帮忙|给我|把它|将它|把|将|让|稍微|稍稍|整体|继续|再|然后|接着|顺便|并且?|同时|还有|以及|和"
)
_PROPERTY = re.compile(r"颜色|粗细|大小|样式|外观|位置")
_SET = re.compile(r"(?:调整|设置|修改|更改|改变|改|调|设|换|变)(?:一下)?(?:成|到|为|得|至)?")
_RESET = re.compile(r"(?:恢复|还原|重置)(?:到|为|成)?(?:默认|原来)(?:的)?(?:样式|外观|字体|字号|设置|格式)?")
_COMPLAINT = re.compile(r"(?:实在)?(?:太|有点|有些|偏)(?:小|大|细|粗|淡|浅|暗|亮)了?")
_READABILITY = re.compile(
    r"(?:读起来|阅读起来|看起来|看着|阅读时)?(?:更|再|稍微)?"
    r"(?:省眼睛|好读|易读|容易读|清楚|清晰|显眼|醒目|容易看清|舒服)(?:一?点儿?|些|一些)?"
)
_COLORS = {
    "红": "#FF0000", "橙": "#FF8800", "黄": "#FFFF00", "绿": "#00AA55", "青": "#00FFFF",
    "蓝": "#0000FF", "紫": "#9933FF", "粉": "#FF69B4", "黑": "#000000", "白": "#FFFFFF",
    "灰": "#808080", "浅蓝": "#87CEFA", "深蓝": "#00008B", "天蓝": "#00BFFF",
    "金": "#FFD700", "橘": "#FF8800", "亮黄": "#FFFF00", "浅绿": "#90EE90",
}
_COLOR = re.compile(r"(" + "|".join(sorted(_COLORS, key=len, reverse=True)) + r")(?:色)?(?:的)?")
_HEX = re.compile(r"#[0-9a-f]{6}(?![0-9a-f])")
_WEIGHT = re.compile(r"(加粗|粗体|变粗|粗|加细|变细|细体|细|常规|正常粗细)(?:一?点)?")
_DIGITS = "零一二三四五六七八九"
_NUM = r"(?:\d+|[零〇一二两三四五六七八九十百千]{1,8})"
_SIZE = re.compile(rf"({_NUM})(?:号字?|磅|(?:个)?像素|px)?")
_DELTA = re.compile(
    r"(放大|缩小|加大|增大|增高|增加|减小|降低|减去|大|小)"
    rf"(?:(?P<n>{_NUM})(?:个)?(?P<unit>字号|号|档|级|像素|px)|一点点|一点儿?|点儿?|一些|一下|多一点)?"
)
_MOVE = re.compile(
    rf"(?:(?:移动?|挪动?|放|拖动?)(?:到|去|在|至|回|往)?)?(?:屏幕的?)?"
    rf"(?:[左右][上下]角|中间|中央|居中|(?:往|向)?[左右上下](?:边|面|侧|方)?"
    rf"(?:再)?(?:挪动?|移动?|拖动?)?(?:一下|一点点|一点儿?|点|一些|多一点|一大点|{_NUM}(?:个)?(?:像素|px)?)?)"
)
_EDGE = re.compile(r"(?:移动?|挪动?|放|拖动?|靠)(?:到|去|在|至|回|往)?(?:屏幕的?)?([上下左右顶底])(?:边|面|侧|方|部|端|边缘)")
_EDGES = {"上": "top", "顶": "top", "下": "bottom", "底": "bottom", "左": "center_left", "右": "center_right"}

# Both the exact parser and the optional semantic fallback see the whole utterance.
# Never extract a style fragment from an instruction to type, quote, or edit an app.
_EXCLUDE = re.compile(
    r"""[?'"“”‘’「」{}<>\[\]=\x60\n\r]|别|不|没|禁止|取消|停止|算了|无需"""
    r"|怎么|如何|为什么|什么|哪[个样里]|多少|是否|可以吗|能否|能不能|可不可以|会不会|有没有|好不好|行不行|请问|[吗呢么]"
    r"|如果|假设|比如|举例|我说|复述|解释一下|教我|告诉我|写|打字|听写|粘贴|代码|命令|发送|提交|点击|删除|复制|打开|执行"
    r"|文档|文件|编辑器|浏览器|网页|页面|记事本|幻灯片|表格|微信|搜索框|地址栏|外部|应用|系统|软件|窗口|网站"
    r"|word|excel|powerpoint|ppt|wps|vscode|chrome|edge|pdf|gemini|chatgpt|codex|windows|css|html|qq"
)


def style_request(text: str) -> str:
    """Normalize a polite, directly addressed request only after wake or explicit input."""
    text = re.sub(r"^(?:你)?(?:能不能|可不可以|能否|能|可以)(?=帮我|给我|把|让|将)", "", text)
    return re.sub(r"^((?:你的?)?(?:字号|字体|字|文字))能不能(?=调|放|缩|大|小|改|变)", r"\1", text)


def _clean(text: str) -> str:
    if not isinstance(text, str) or not text or len(text) > 160:
        return ""
    s = unicodedata.normalize("NFKC", text).casefold()
    if "\n" in s or "\r" in s:
        return ""
    s = re.sub(r"[\s,。!、;]+", "", s).rstrip("啊吧呀")
    if _AVOID.fullmatch(s):
        return s
    # Constrain ASR homophones to the corresponding style slots. Never rewrite
    # general dictation or "蚊子" outside an explicit request to change font size.
    s = re.sub(r"^蚊子(?=太[大小]了?(?:请)?(?:帮我|给我)?调[大小])", "文字", s)
    s = re.sub(r"(?<=色)[带盖](?=一号)", "大", s)
    s = re.sub(r"^在(?=[大小]一?点$)", "再", s)
    s = re.sub(r"悬浮输入调(?=文字|字体|字号)", "悬浮输入条", s)
    s = re.sub(r"^四号(?=调[大小][一二两三四五]号$)", "字号", s)
    s = re.sub(r"(?<=回答框的)自(?=加粗$)", "字", s)
    s = re.sub(r"(?:放大|缩小|增大|减小)(?:到|至)(?=[0-9零一二三四五六七八九十])", "调到", s)
    s = re.sub(r"^((?:请|麻烦|帮我|给我)*)(调大|放大|调小|缩小|加粗)(一?点|一下)?(字体|字号|文字|字)$",
               r"\1\4\2\3", s)
    if (len(s) <= 1 or re.fullmatch(_NUM, s) or _EXCLUDE.search(s)
            or "输入" in re.sub(_BAR, "", s) or contains_sensitive(_HEX.sub("", s))):
        return ""
    return s


def _number(token: str) -> int:
    if token.isdecimal():
        return int(token)
    token = token.replace("两", "二").replace("〇", "零")
    if all(c in _DIGITS for c in token):
        return int("".join(str(_DIGITS.index(c)) for c in token))
    digit = "[一二三四五六七八九]"
    match = re.fullmatch(rf"(?:({digit})千)?(?:零?({digit})百)?(?:零?({digit}?)十)?零?({digit})?", token)
    if not match:
        return 0
    thousands, hundreds, tens, ones = match.groups()
    return sum(_DIGITS.index(c) * unit for c, unit in zip(
        (thousands, hundreds, "一" if tens == "" else tens, ones), (1000, 100, 10, 1)) if c)


def _motion(token: str) -> dict:
    # Lazy import so the router can also use this module.
    from .skydive_router import card_motion
    number = re.search(rf"({_NUM})(?=(?:个)?(?:像素|px)?$)", token)
    if number:
        pixels = _number(number[0])
        if not 1 <= pixels <= 2000:
            return {}
        token = token[:number.start()] + str(pixels) + token[number.end():]
    token = token.replace("挪动", "挪").replace("拖动", "拖")
    return card_motion("回答框" + token) or {}


def _declaration(s: str) -> tuple[str, object, int]:
    """Consume one value. Unknown fragments invalidate the entire instruction."""
    if m := _RESET.match(s):
        return "reset", True, m.end()
    if m := _COLOR.match(s):
        return "text_color", _COLORS[m[1]], m.end()
    if m := _HEX.match(s):
        return "text_color", m[0].upper(), m.end()
    if m := _WEIGHT.match(s):
        return "bold", m[1] in {"加粗", "粗体", "变粗", "粗"}, m.end()
    if m := _DELTA.match(s):
        steps = _number(m["n"]) if m["n"] else 1
        scale = 1 if m["unit"] in {"px", "像素"} else 2
        sign = -1 if m[1] in {"缩小", "减小", "降低", "减去", "小"} else 1
        if 1 <= steps * scale <= 24:
            return "font_delta", sign * steps * scale, m.end()
    if m := _SIZE.match(s):
        size = _number(m[1])
        if 12 <= size <= 36:
            return "font_size", size, m.end()
    if m := _EDGE.match(s):
        return "motion", {"direction": _EDGES[m[1]], "pixels": 0}, m.end()
    if m := _MOVE.match(s):
        if motion := _motion(m[0]):
            return "motion", motion, m.end()
    return "", None, 0


def parse_card_style(text: str, *, followup: bool = False) -> dict:
    """Produce only bounded style declarations. Existing motion-only commands stay in the router."""
    from .skydive_router import card_motion
    s = _clean(text)
    if not s or card_motion(text, followup=followup):
        return {}
    if _AVOID.fullmatch(s):
        return {"motion": {"direction": "avoid", "pixels": 0}}
    changes = {}
    target = ""
    anchored = followup
    requested = False
    while s:
        if lead := _LEAD.match(s):
            requested |= lead[0] in {"请", "请你", "帮我", "给我", "你帮我", "把", "将", "再", "继续"}
            s = s[lead.end():]
        elif obj := _OBJECT.match(s):
            named = "input_bar" if obj["bar"] else "card" if obj["card"] else ""
            if named and target and named != target:
                return {}
            target = named or target
            anchored = True
            s = s[obj.end():]
        elif anchored and (prop := _PROPERTY.match(s)):
            s = s[prop.end():]
        elif complaint := _COMPLAINT.match(s):
            s = s[complaint.end():]
            if not s and anchored and not changes and re.search("[大小]", complaint[0]):
                changes["font_delta"] = 2 if "小" in complaint[0] else -2
                break
        elif verb := _SET.match(s):
            requested = True
            s = s[verb.end():]
        else:
            key, value, consumed = _declaration(s)
            if not key or key in changes or (not anchored and key != "reset"):
                return {}
            if key == "reset" and not anchored and not re.search("样式|外观|字体|字号", s[:consumed]):
                return {}
            if key == "text_color" and not requested and not changes and not followup:
                return {}
            changes[key] = value
            anchored = True
            s = s[consumed:]
            continue
        if not s:  # A trailing conjunction, object or verb is not a complete instruction.
            return {}
    if "font_size" in changes and "font_delta" in changes:
        return {}
    if target == "input_bar":
        changes["target"] = target
    return changes


def style_intent(text: str, *, followup: bool = False) -> bool:
    """Conservative gate for unfamiliar wording, never an instruction to execute."""
    from .skydive_router import card_motion
    s = _clean(text)
    if not s or card_motion(text, followup=followup):
        return False
    if parse_card_style(text, followup=followup):
        return True
    if contains_sensitive(text):
        return False
    while lead := _LEAD.match(s):
        s = s[lead.end():]
    if followup and re.fullmatch(r"(?:它|这个框|这段字|这个)[^0-9#]{0,12}(?:省眼睛|护眼|好读|舒服|易读|醒目|清晰)(?:一?点|一些)?", s):
        return True
    obj = _OBJECT.match(s)
    if not obj and re.match(r"^(?:[这那]个|你的)?[\u4e00-\u9fa5]{1,4}色的?(?:字|文字|字体)", s):
        return True
    if not obj and not (followup and re.match(r"^(?:改|调|换|变|设|颜色|样式|加粗|亮|暗|大|小|挪|移|放到|向|往)", s)):
        return False
    if obj and re.search("省眼睛|护眼|夜间阅读|夜间模式|深色模式|更好读|易读|舒服一点", s):
        return True
    # Let the model interpret an unfamiliar visual description attached to
    # an explicit display target. Only the bounded property schema can run.
    if obj and (obj["card"] or obj["bar"]) and re.search(
            "配色|色调|视觉|亮度|对比度|阅读|看起来|看着|读起来|看得|字号|字色|字形|字体|布局|位置|遮挡|挡住|挡视线|风格|样式|外观|挤在|占地方|靠边", s[obj.end():]):
        return True
    return bool(re.search(r"改|调|换|变|设置|恢复|重置|还原|放大|缩小|加粗|增大|减小|挪|移|明显|醒目|清晰|清楚|大一?点|小一?点", s)
                and re.search(r"字|样式|外观|大小|颜色|色|粗|细|亮|暗|醒目|清晰|字号|像素|大|小|位置|[上下左右](?:角|边|面)?", s))


def reading_adjustment(text: str, *, has_card: bool) -> dict:
    """An addressed request for easier reading can use one reversible size step."""
    s = _clean(text)
    while lead := _LEAD.match(s):
        s = s[lead.end():]
    obj = _OBJECT.match(s)
    if obj:
        s = s[obj.end():]
    elif has_card and s.startswith("它"):
        s = s[1:]
    else:
        return {}
    if verb := _SET.match(s):
        s = s[verb.end():]
    if not _READABILITY.fullmatch(s):
        return {}
    if "显眼" in s or "醒目" in s:
        return {"font_delta": 2, "bold": True}
    return {"font_delta": 2}
