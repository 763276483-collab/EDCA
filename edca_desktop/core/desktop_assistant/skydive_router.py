"""Deterministic local Chinese/English voice command router for EDCA Skydive.

Rules enforced from EDCA-Skydive.md:
- Immediate stop phrases ("停", "停下", "停止", "别动", "取消", "stop") have highest priority.
- Verbatim dictation guard: everything after "输入"/"打字"/"写上" is literal text;
  words like "删除" or "发送" inside dictated body are NEVER parsed as commands.
- Explicit cursor move ("把鼠标移到...") NEVER clicks.
- "只讲别点" / explanation queries NEVER emit mouse or keyboard input.
- Risky actions ("发送", "提交", "删除", "付款", "转账") always require local confirmation.
- Simple commands run 100% locally with zero cloud calls.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .skydive_browser import parse_site_command
from .skydive_note import parse_screen_note, screen_note_prefix


# ---------------------------------------------------------------------------
# SayHand phrases.rs parity (commit 7e628357a21cf06a6713ba03131ba428dfce9b7b)
# ---------------------------------------------------------------------------

def _clean_alnum(s: str) -> str:
    return "".join(ch.lower() for ch in (s or "") if ch.isalnum())


def is_stop_phrase(utterance: str) -> bool:
    c = _clean_alnum(utterance)
    c = c.rstrip("吧啊了")
    return c in {
        "停", "停停", "停下", "停下来", "停止", "停一下", "别动", "取消",
        "快停", "住手", "先停", "先停一下", "停止操作", "停止执行",
        "stop", "stopit", "stopthat", "stopnow", "pleasestop", "stopplease",
        "stopstop", "cancel", "cancelthat",
    }


def ends_in_stop(utterance: str) -> bool:
    text = (utterance or "").strip()
    if not text:
        return False
    parts = [p.strip() for p in re.split(r"[。！？.!?，,\n]+", text) if p.strip()]
    return bool(parts) and is_stop_phrase(parts[-1])


def is_confirm_phrase(utterance: str) -> bool:
    c = _clean_alnum(utterance)
    for pref in ("yes", "ok"):
        if c.startswith(pref):
            c = c[len(pref):]
            break
    if c in {"confirm", "confirmed", "iconfirm", "confirmit"}:
        return True
    c = _clean_alnum(utterance).lstrip("嗯好对我是的")
    if c.startswith("确认"):
        rem = c[2:]
        return rem in {
            "", "确认", "吧", "了", "好了", "可以", "没问题",
            "发送", "发吧", "发", "删除", "删吧", "提交", "执行", "操作",
        }
    return False


def is_refusal_phrase(utterance: str) -> bool:
    c = _clean_alnum(utterance)
    if any(p in c for p in ("不确认", "别", "不要", "不用", "取消", "算了", "不行", "先不", "不发", "不删", "停")):
        return True
    words = [_clean_alnum(w) for w in (utterance or "").split()]
    return any(w in {"no", "nope", "not", "dont", "cancel", "stop"} for w in words)


def is_finished_phrase(utterance: str) -> bool:
    c = _clean_alnum(utterance)
    return c in {
        "好了", "可以了", "行了", "就这样", "就这样吧", "没事了", "谢谢",
        "好了谢谢", "可以了谢谢", "搞定",
        "thanks", "thankyou", "okthanks", "okthankyou", "thatsall", "thatsit",
    }


# ---------------------------------------------------------------------------
# Parsed intent data model
# ---------------------------------------------------------------------------

@dataclass
class ParsedCommand:
    kind: str  # stop | move_cursor | click | click_and_type | type_text | scroll | shortcut | explain_only | question | replace_last | select_candidate | risky_action | confirm | refuse | finished | nl_action | chat
    raw_text: str
    literal_text: str = ""
    target_hint: str = ""
    direction: str = ""  # left/right/top/bottom, top_left etc., center, or scroll up/down
    role_hint: str = ""  # search | edit | button | link | ""
    screens: float = 1.0
    steps: int = 0
    stop_after: bool = False
    no_input: bool = False
    no_enter: bool = True
    candidate_index: Optional[int] = None
    old_fragment: str = ""
    new_fragment: str = ""
    risk_type: str = ""  # send | submit | delete | payment | ""
    requires_local_confirm: bool = False
    shortcut: str = ""
    meta: Dict[str, Any] = field(default_factory=dict)
    site: str = ""
    site_query: str = ""


_CN_NUM = {
    "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10, "半": 0.5,
}


def _parse_number(token: str, default: float = 1.0) -> float:
    t = (token or "").strip()
    if not t:
        return default
    if t in _CN_NUM:
        return float(_CN_NUM[t])
    try:
        return float(t)
    except ValueError:
        return default


def _extract_direction(s: str) -> str:
    for location, zone in _CLICK_ZONES.items():
        if location in s:
            return zone
    if any(k in s for k in ("右边", "右侧", "右面", "往右", "向右")):
        return "right"
    if any(k in s for k in ("左边", "左侧", "左面", "往左", "向左")):
        return "left"
    if any(k in s for k in ("上面", "上方", "顶部", "上部")):
        return "top"
    if any(k in s for k in ("下面", "下方", "底部", "下部")):
        return "bottom"
    return ""


def _extract_role(s: str) -> str:
    if any(k in s for k in ("搜索框", "搜索栏", "查找框", "search")):
        return "search"
    if any(k in s for k in ("输入框", "文本框", "编辑框", "输入区", "便笺", "记事本")):
        return "edit"
    if any(k in s for k in ("按钮", "按键", "开关", "button")):
        return "button"
    if any(k in s for k in ("链接", "超链接", "link")):
        return "link"
    return ""


# Normalize only the command prefix, never the dictated body.
_REQUEST_PREFIX = re.compile(
    r"^(?:请(?!问)你?|麻烦你?|你(?=\s*(?:帮我|帮忙|给我)\s*(?:点|按一下|按下|单击|往|向)))?"
    r"\s*(?:帮我|帮忙|给我)?\s*"
)
# In "点击输入框", 输入框 is the target, not an instruction to type "框".
_TYPE_VERB = r"(?:输入(?!框|栏|区|法)|打字|写入|写上|填入)"
_TARGET_DICTATION_RE = re.compile(
    r"^(?:先)?(?:在|到|往|给|向)(?P<target>[^，,、。；;]{1,48}?)(?:里|里面|中|内|上)?\s*[，,、]?\s*"
    rf"(?:点一下|点击一下|点击|选中)?\s*(?:然后|再)?(?:{_TYPE_VERB}|写下)\s*[：:]?\s*(?P<text>.+)$"
)
_DICTATION_CLICK_RE = re.compile(
    r"^(?:先)?(?:点一下|单击一下|单击|点击一下|点击)(?P<target>[^，,、。；;]{0,24}?)\s*[，,、。]?\s*"
    rf"(?:然后|再)?{_TYPE_VERB}\s*[：:]?\s*(?P<text>.+)$"
)
_DICTATION_ONLY_RE = re.compile(rf"^{_TYPE_VERB}\s*[：:]?\s*(?P<text>.+)$")
_TRAILING_NO_SUBMIT_RE = re.compile(
    r"[，,、；;。\s]+(?:先别搜索|别搜索|不要搜索|先不搜索|暂不搜索|先别回车|别回车|不要回车|不按回车|先别发送|别发送|不要发送|先别提交|别提交|不要提交)[。！？!?]*$"
)
_BROWSER_RE = re.compile(
    r"(?:打开|点开|开启|启动|开一下|打开一下|开一个|打开一个)\s*"
    r"(?:(默认|系统默认|电脑上的)?浏览器|(谷歌浏览器|chrome|edge|微软edge|火狐|firefox)(?:浏览器)?)"
    r"(?:窗口)?[吧。！!]*", re.I,
)
_MOVE_RE = re.compile(r"^(?:把|将)?(?:鼠标指针|鼠标|指针|光标)?(?:移动?到|挪到|放到|指到|移至)\s*(.+)$")
_SCROLL_RE = re.compile(
    r"^(?:稍微)?(?:向|往)?(?P<dir>下|上)(?:面|方)?(?:滚动?|滑动?|翻动?)"
    r"(?P<num>[一二两三四五六七八九十半]|\d{1,2}(?:\.\d{1,2})?)?(?P<unit>屏|页|下|行|次|点点?|点儿)?$"
)
_EXPLAIN_RE = re.compile(r"只讲别点|是干什么的|有什么用|做什么用|干嘛的|什么功能|解释一下|介绍一下")
_CONTROL_NAME_RE = re.compile(r"(?:搜索框|搜索栏|查找框|输入框|文本框|编辑框|输入区|按钮|按键|开关|链接)$")
_SCREEN_CONTEXT_RE = re.compile(r"这页|这个页面|当前页|这(?:个)?网页|当前窗口|屏幕上|当前画面|这块屏幕|当前屏幕")
_PAGE_QUESTION_RE = re.compile(
    r"(?:总结|概括|介绍|分析|看看|看一下|看下|读一下|描述|解读)(?:一下)?(?:这页|(?:我(?:的)?|当前的?|这个|这)(?:页面|网页|屏幕|窗口|画面))"
    r"|(?:看看|看一下|看下|读一下|描述|总结)(?:屏幕|页面|窗口|画面)(?:内容|[。！!？?]|$)"
    r"|这页(?:主要内容|里有什么)|这里写了什么|页面里有什么|能看到(?:我的?)?屏幕|what is on this page|summarize this page",
    re.I,
)
_REPLACE_FULL_RE = re.compile(
    r"^(?:把)?(?:刚才|刚刚|上一句|那句|刚才那句)(?:那句|的话|里的|中的)?(?P<old>[^改换变]+?)?(?:改|换)(?:成|为)\s*[：:]?\s*(?P<new>.+)$"
)
_SELECT_NUM_RE = re.compile(
    r"^(?:选|选择|点|点击|就选|第)\s*(?P<num>[一二三四五六七八九十\d]+)\s*(?:个|号)?$"
)
_CLICK_RE = re.compile(r"^(点一下|单击一下|单击|点击一下|点击|点开|打开|按一下|按下|点)\s*(.*)$")
_CLICK_ZONES = {
    "左上角": "top_left", "右上角": "top_right", "左下角": "bottom_left", "右下角": "bottom_right",
    "左上方": "top_left", "右上方": "top_right", "左下方": "bottom_left", "右下方": "bottom_right",
    "正中间": "center", "中间": "center", "中央": "center",
}
_SPATIAL_PREFIX = re.compile(
    r"^(?:(?:浏览器|屏幕|窗口|网页|页面|界面|桌面)(?:的)?(?=左|右|上|下|顶|底|中|正)|"
    r"[左右][上下][角方]|[左右][边侧面]|[上下][面方部]|顶部|底部|正?中间|中央|[这那]一?个|的)+"
)
_UI_LABEL = re.compile(
    r"设置|偏好设置|选项|菜单|开始|更多|登录|登陆|注册|首页|主页|个人中心|搜索|查找|"
    r"帮助|通知|消息|返回|上一页|下一页|刷新|收藏夹|工具栏|地址栏|b站|哔站|哔哩哔哩|bilibili", re.I,
)
_UNSAFE_TARGET = re.compile(
    r"关闭|关掉|退出|注销|删除|移除|卸载|清空|格式化|发送|发布|提交|购买|支付|付款|转账|下单|"
    r"确定|确认|授权|同意|允许|接受|安装|运行|下载|上传|重启|关机|恢复出厂|重置|清除|密码|验证码|"
    r"^(?:×|✕|✖|x)$|\b(?:close|exit|delete|remove|submit|send|pay|confirm|accept|allow|install|cancel|ok)\b", re.I,
)
_REPORTED_CLICK = re.compile(
    r"的话|的意思|意思是|表示|指的是|说的是|这个词|这句话|刚才|其实|好像|据说|别人|"
    r"就会|就能|就可以|就行|之后|以后|时会|时候|才能|需要|应该|结果|发现|"
    r"不要|不用|别再|不行|没有|没用|没反应|还是|要不要|能否|可以不|对不对|"
    r"然后|接着|顺便|同时|(?:再|后|还要|和)(?:点|打|按|关|输|拷贝|复制|粘贴|滚|滑|翻|移)|[？?]"
    r"|为啥|是不是|有问题|怎么办|能不能|可不可以|行不行|以前"
)
_POINTED_CLICK = re.compile(
    r"(?:我(?:的)?)?(?:鼠标(?:指针)?|光标|指针)(?:现在|当前|正)?(?:所?指(?:向|着)?的|所在的?|停留的|停的|悬停的)"
    r"(?:这|那)?(?:个)?(?:地方|位置|地方的按钮|按钮|控件|链接|这里|那里)"
)
_VAGUE_CLICK = re.compile(r"(?:我|你|他|她|它|这|那|这里|那里|这儿|那儿|这个|那个|一下|东西|地方|按钮|位置|一个|一下子|随便|任意)")
_CASUAL_CLICK = re.compile(
    r"^(?:心|子|菜|餐|外卖|奶茶|咖啡|饮料|点?头|量|率|击率|击量|开了|了|一下子|过|个|一(?:个|份|杯|些|点))"
    r"|^(?:名|评|赞|歌|燃|亮|播)$"
    r"|好吃|好喝|吃饭|今天|明天|刚刚|可以|的话|时候|应该|不是|好不好|已经|就好|我说|你说|说了|"
    r"要不|想要|试试|看看|不要|需要|再说|帮我|给我|点击|点一下|按一下|输入密码|[了啊呀嘛哦啦呢吗的]$"
)


def _pointer_label(target: str) -> str:
    target = re.sub(r"\s+", "", target).strip('“”「」"')
    target = _SPATIAL_PREFIX.sub("", target)
    return _CONTROL_NAME_RE.sub("", target).strip('“”「」"').lower()


def _exact_only(target: str) -> bool:
    return not (_CONTROL_NAME_RE.search(target) or _UI_LABEL.fullmatch(_pointer_label(target))
                or target in _CLICK_ZONES)


def direct_click_target(target: str) -> bool:
    """Unaddressed speech must identify a control or a bounded screen region."""
    target = re.sub(r"\s+", "", target)
    if (not target or len(target) > 40 or _UNSAFE_TARGET.search(target)
            or _REPORTED_CLICK.search(target) or _risk_type(target) or _MULTI_ACTION_RE.search(target)
            or _PURE_QUESTION_CUE_RE.search(target) or _NO_ACTION_RE.search(target)):
        return False
    if _POINTED_CLICK.fullmatch(target) or target in _CLICK_ZONES:
        return True
    label = _pointer_label(target)
    if _CONTROL_NAME_RE.search(target):
        return bool(label or _extract_direction(target) or _extract_role(target) in ("search", "edit"))
    if _UI_LABEL.fullmatch(label):
        return True
    # Unlisted short labels must be verified verbatim on this page.
    return bool(re.fullmatch(r"[\w·+-]{1,16}", label) and not label.isdecimal()
                and not _VAGUE_CLICK.fullmatch(label) and not _CASUAL_CLICK.search(label))
_SHORTCUT_MAP: List[Tuple[re.Pattern[str], str, str]] = [
    (re.compile(r"^(?:(?:全选|选择全部|全部选中|选中全部|选中所有)(?:文字|文本|内容)?|把全部(?:文字|文本|内容)选中|select\s+all)$", re.I), "ctrl+a", "全选"),
    (re.compile(r"^(?:(?:复制|拷贝)(?:一下|选中(?:的)?(?:文字|内容|文本))?|copy)$", re.I), "ctrl+c", "复制"),
    (re.compile(r"^(?:(?:撤销|撤回)(?:一下|上一步)?|undo)$", re.I), "ctrl+z", "撤销"),
    (re.compile(r"^(?:重做(?:一下)?|恢复上一步|redo)$", re.I), "ctrl+y", "重做"),
    (re.compile(r"^(?:粘贴(?:一下)?|粘一下|paste)$", re.I), "ctrl+v", "粘贴"),
    (re.compile(r"^(?:退格|删掉一个字|删除一个字|backspace)$", re.I), "backspace", "退格"),
]
# Only explicit commands can request planning. "几点" and "讲一点" are conversation.
_NL_ACTION_CUE_RE = re.compile(
    r"^(?:先|在(?:当前|这个)(?:窗口|页面|网页)(?:中|里)?(?:帮我)?)?"
    r"(?:点一下|点开|点击|单击|打开|关闭|切换|勾选|取消勾选|选择|选中|定位|找一下|找到|填写|填入|写进|输入到|挪到|移到|滑到|滚到|翻到|展开|收起|清空|搜索一下|全选|复制|粘贴|撤销|重做|(?:往|向)?[上下](?:滚|滑|翻))"
    r"|^(?:把|将|鼠标|指针|光标).+(?:点击|点开|移动?到|移至|挪到|放到|切换|选中|填写|输入到|写进|复制到|粘贴到)"
)
_MARK_TEXT = re.compile(
    r"圈(?:出|起来|出来|一下|一圈|给我)|画(?:个|一个)?圈|标(?:记|示|注|出)(?:一下|出来)?|"
    r"(?:用|让)(?:你的|独立的|虚拟的)?(?:指针|光标|鼠标)(?:给我)?(?:指|标)|"
    r"(?:指一下|指出|指给我看|指一指|高亮)(?:这|那|本|当前|原文|第|图|表|公式|摘要|结论|论文)"
)
_PAPER_TOPIC = re.compile(
    r"(?:这|那|本|当前|上面|下面|屏幕上|文中|原文|左边|右边|第[一二三四五六七八九十0-9]+)"
    r"(?:一|个|篇|条|里的|中的|一篇|页|的|段)?(?:论文|文章|原文|文献|公式|表格|图|段|一句|句话|一节|定理|实验|结论|推导|曲线|符号|张图|个式子|篇里|数据)|"
    r"(?:论文|文献|原文|文中|文章)(?:里|上|中|的)|(?:图|表|式|公式|方程|定理|figure|equation|table|fig\.?)"
    r"\s*[（(]?\s*[一二三四五六七八九十0-9]+|(?:当前页|这一页|这页).*(?:公式|曲线|论文|图表|哪一段|原文)", re.I
)
_READ_CUE = re.compile(r"解释|讲解|讲讲|说[了的]|说明|什么|啥|意思|如何|怎么|分析|翻译|含义|表示|代表|总结|推导|依据|证明|哪|找出|找一下|指的|读一下|看懂|没懂|不懂|能看出|讲了|看看|看一下|看下|看一眼|看不明白|读不懂")
_ON_DISPLAY = re.compile(
    r"(?:电脑|屏幕|显示屏|画面|界面|页面|网页|窗口|桌面|gemini|浏览器|屏慕|平幕|萤幕)(?:的)?(?:上|中|里|内|显示|出现)"
    r"|(?:我(?:的)?|这个|当前|现在的?)(?:电脑)?(?:屏幕|显示屏|画面|界面|页面|网页|窗口|桌面)"
    r"|(?:你|帮我|给我)?(?:看一?下|看看|看一眼|读一下|看得见|看见|看到|截一?张|截一下|截个)(?:我(?:的)?|这个|现在的?|当前的?)?(?:电脑)?(?:界面|屏幕|桌面|显示屏|画面|窗口|页面|网页)", re.I)
_READ_OBJECT = re.compile(r"公式|公示|算式|式子|方程|方框|方块|正方形|小方格|符号|下标|上标|分母|分子|单位|图表|曲线|图像|插图|报错|错误提示|这行|这段|这句话|这个词|这张图|这张图片|这个字")
_DISPLAY_CUE = re.compile(r"看看|看一?下|看一眼|看到|能看见|看得见|读一下|看清|显示的?是|讲了|内容|写的?是|这是什么|有什么|有啥|解释|总结|翻译|分析|描述|解读|截一?张|截一下|截个|帮我看|你看")
_NO_SCREEN = re.compile(
    r"(?:不要|不许|无需|不准|不用|不必|不想|不能|不允许|别|禁止|拒绝|勿|不)(?:再|去|给我|帮我|让你|让他|让它|把|将|用|随便|自动|直接|你|你来){0,4}"
    r"(?:看|读|截|拍|识别|获取|上传|传给|发给|外发|发送|分享|访问|抓取|捕获|采集|调用|圈|标|画|.{0,10}(?:屏幕|画面|窗口|页面|界面).{0,6}(?:发|传|截|给))"
    r"|不希望.{0,8}(?:看屏|截图|上传)|只(?:用|根据|靠|看)(?:我说的|文字|文本)|不要发")
_META_SCREEN = re.compile(r"(?:怎么|如何|怎样)(?:才能|可以|能|让你|让它|让他|给你|去|在电脑上|在手机上|用电脑){0,3}(?:截屏|截图|录屏|截取屏幕|截一?张|分享屏幕|开启看屏|设置看屏)|(?:如果|假如|比如|假设|当我说|我刚才问|我刚才说|有人问|他说|她说).{0,32}(?:屏幕|画面|电脑|界面|公式)|(?:不|没)想让你看")
_CLEAR_READING = re.compile(r"^(?:清除|清掉|去掉|隐藏|取消|收起|关掉)(?:刚才的|这个|所有)?(?:论文)?(?:圈注|标注|标记|圈圈|红圈|高亮|讲解|指示圈)$")

# The reference itself establishes what to inspect. A missing demonstrative or
# homophone in the target noun must not turn a pointing request into text chat.
_POINTER_REF = re.compile(
    r"(?:鼠标(?:指针|箭头|光标)?|光标|指针)(?:现在|当前|刚刚|目前|正在|在|的|所|这里|这边|那边|就|正|给你|处于){0,5}"
    r"(?:指(?:的|向|着|到|了|哪|这|那|住|在|给)|所指|停(?:在|着|的|留)|悬停|放(?:在|着|的|到)|所在|位置|这里|那里|这儿|那儿|下面|下方|旁边|附近|处的|划过|移到的)"
    r"|(?:我(?:现在|刚才|正|在|用|的|拿|将|把){0,5})(?:鼠标|光标|指针)(?:的)?(?:指|只|纸|置|放|停|所在|在这|在那)"
    r"|(?:鼠标|光标|指针)在(?:的|哪|这|那|什么位置)|(?:我用)?鼠标(?:点的|选中的|划的|指$)")
_POINT_READ = re.compile(r"意思|啥|什么|哪个|哪儿|告诉|解释|讲|看看|看一下|看下|看一眼|读|分析|翻译|辨认|识别|圈|标出|指给|含义|代表|表示|这是什么|说说|帮我看|写的|看见|能看到|看得到|对不对|怎么理解|为啥|为什么|看懂|看不懂|如何理解")
_NO_POINT = re.compile(r"(?:别|不要|不用|无需|不必|禁止|不许|不参考|忽略|无视|不要参考|不看|不准)(?:再|去|管|看|参考|识别|获取|用|按|根据|跟着|跟随|读取|我|的|现在|当前|这个|那个){0,7}(?:鼠标|光标|指针)")
_POINTER_ACTION = re.compile(r"^(?:请问|我想知道)?(?:如何|怎么|怎样)(?:设置|更改|改变|修改|移动|让|把|显示|隐藏|获取|知道)|^(?:把|将)?(?:鼠标|光标|指针)?(?:移动?到|挪到|拖动?|点一下|单击|双击|点击|打开|输入|复制|按下)|(?:鼠标|光标|指针)(?:指针)?(?:为什么|怎么)(?:变|不动|动不了|消失|没了)")
_FORCE_SCREEN = re.compile(r"^(?:你|你先|请你?|能不能|麻烦你|帮我|给我|再|先|直接|现在){0,5}(?:看屏(?:幕)?|看一下屏幕|看下屏幕|看一眼屏幕|读屏|截屏看看|截图看看|结合(?:当前|现在的|我的)?屏幕)(?!功能|设置|权限|模式|软件|幕共享|快捷键|怎么开|怎么用|为什么要)")
_RETRY_SCREEN = re.compile(r"^(?:请|你|给我|帮我|重新|再){0,4}(?:看屏(?:幕)?|看一下屏幕|截图)(?:后|再|重新|再重新)?(?:重答|回答一下|回答|解释)(?:刚才(?:那个|的)?问题|上一句|刚才那句)?$")


def _pointed_question(text: str) -> bool:
    if _NO_POINT.search(text) or _POINTER_ACTION.search(text):
        return False
    # Questions about changing a cursor icon are ordinary assistance.
    if re.search(r"(?:鼠标|光标|指针)(?:指针)?(?:样式|形状|速度|设置|颜色|图标)|鼠标指针(?:是|有)",text):
        return False
    return bool(_POINTER_REF.search(text) and (_READ_OBJECT.search(text) or _POINT_READ.search(text)
                or re.search(r"指(?:向|着|的|到).{0,16}(?:吗|呢|吧|这个|那个|这里|那里)$", text)))

_CARD_PLACE = {"左上角": "top_left", "右上角": "top_right", "左下角": "bottom_left",
               "右下角": "bottom_right", "中间": "center", "中央": "center", "居中": "center"}
_CARD_NOUN = re.compile(r"^(?:把|将)?(?:你(?:的)?|刚才的)?(?:这个|那个|这张|那张)?(?:文字框|文本框|回答框|回复框|回答卡片?|回复卡片?|解释卡片?|文字卡片?|批注(?:框)?|卡片|讲解框|对话框)")


def card_motion(text: str, *, followup: bool = False) -> Optional[dict]:
    """Only an EDCA overlay can be moved. A short direction requires a live card."""
    s = re.sub(r"[\s，,。！!、]", "", _REQUEST_PREFIX.sub("", text, count=1))
    noun = _CARD_NOUN.match(s)
    if noun:
        s = s[noun.end():]
    elif not followup or not re.match(r"^(?:再|继续|往|向|挪|移|把它|把它再|放到)", s):
        return None
    s = re.sub(r"^(?:把它)?(?:给我|帮我)?(?:再|继续)?", "", s).rstrip("吧啊")
    place = re.fullmatch(r"(?:(?:挪|移|拖|移动|放)(?:到|去|在|至|回|往))?(?:屏幕(?:的)?)?(左上角|右上角|左下角|右下角|中间|中央|居中)", s)
    if place:
        return {"direction": _CARD_PLACE[place[1]], "pixels": 0}
    rel = re.fullmatch(r"(?:(?:移动?|挪|拖)(?:到|去)?)?(?:往|向)?([左右上下])(?:边|面|方|侧)?(?:再)?(?:挪动?|移动?|拖动?)?(一下|一点点|一点儿?|点|一些|多一点|一大点|[0-9]{1,4}(?:个)?(?:像素|px)?)?", s)
    if not rel or not re.search(r"往|向|移|挪|拖|点|些|像素", s):
        return None
    amount = rel[2] or ""
    number = re.match(r"\d+", amount)
    step = min(2000, max(1, int(number[0]))) if number else (
        32 if amount == "一点点" else 200 if amount in ("多一点", "一大点") else 80)
    return {"direction": dict(左="left", 右="right", 上="up", 下="down")[rel[1]], "pixels": step}


def _is_paper_question(text: str) -> bool:
    if re.search(r"不要(?:再)?(?:圈|标|画|看|读)|别(?:圈|标|看|读)|不用(?:圈|标|看|读)|禁止|不许|无需|不要截图|不要发", text):
        return False
    if _MARK_TEXT.search(text):
        # Keep software/how-to questions out of the screen-reading pipeline.
        return not re.match(r"^(?:怎么|怎样|如何|教我|什么是|我想学|如果)", text)
    if not _READ_CUE.search(text):
        return False
    if _PAPER_TOPIC.search(text):
        return True
    return bool(_READ_OBJECT.search(text) and (_ON_DISPLAY.search(text) or re.search(
        r"(?:这|那|上面|下面|右边|左边|旁边|这里|那里)(?:一?个|里的|上面|边的|个小|个白色的|个黑色的|个空心的|的)?"
        r"(?:公式|算式|式子|方框|小?方块|正方形|小方格|符号|单位|下标|上标|分母|分子|报错|错误提示)", text)))


_PURE_QUESTION_CUE_RE = re.compile(
    r"[？?]|[吗呢么][。！!]*$|怎么|如何|为什么|什么|哪(?:里|个|些)|是否|能否|能不能|可不可以|会不会|是不是|有没有|好不好|行不行|几点|啥|干嘛"
    r"|^(?:解释|分析|总结|写一段|介绍一下|问一下|请问|如果|假如|能帮我|可以帮我)"
)


_TASKBAR_AREA = re.compile(
    r"任务[栏拦兰蓝]|系统托盘|通知区域|taskbar"
    r"|(?:屏幕|屏慕|显示屏|桌面|画面)的?[最正]?(?:下[边面方端侧]|底[部边下]|左下角|右下角)"
    r"|(?:下[边面方]|底[部下]|左下角|右下角|桌面上?)(?:的|这|那|一|个|排|几个|小){0,6}图标", re.I)
_LOOK_AT = re.compile(
    r"^(?:请你?|麻烦你?|帮我|给我|你|先|再|现在|那|能否|是否可以|能|可以){0,5}(?:看|识别|辨认|圈出|指出|标出)"
    r"|你(?:能|有没有|能否|可以)?看(?:见|到|清|得见|得到)")
_TASKBAR_GENERAL = re.compile(
    r"如果|假设|假如|比如|当我说|有人说|[他她]说|我刚才问|我刚才说|这句话|这个词|举例|教程|昨天|以前|上次|当时"
    r"|我喜欢|我希望|你看过|快捷键|(?:然后|接着|并且?|帮我|给我|请你?)(?:再)?(?:点|打开|关闭|启动|切换|输入)"
    r"|(?:怎么|怎样|如何|哪里|哪儿|能否|是否可以).{0,16}(?:设置|修改|隐藏|显示|固定|取消|添加|移除|移动|调整|恢复|更改|打开|点击|关闭)"
    r"|(?:什么是|介绍一下|解释一下)(?:windows|电脑|系统)?(?:任务栏|系统托盘|通知区域)(?:的功能)?[吗呢]?$"
    r"|(?:任务栏|系统托盘|通知区域|桌面图标)(?:是什么|有啥用|有什么作用|有什么用|有哪些功能|有什么功能|的作用|是什么意思|怎么用|的英文)[吗呢]?$", re.I)


def taskbar_question(text: str) -> bool:
    """A request to inspect the current system bar or screen edge, never to act."""
    s = re.sub(r"[\s，,。！？?!、…]+", "", text)
    if not _TASKBAR_AREA.search(s):
        return False
    s = _REQUEST_PREFIX.sub("", s, count=1).replace("能不能", "能否").replace("可不可以", "是否可以")
    # A correction may quote an earlier request to open an app. Its present
    # location is evidence to inspect, never permission to repeat that action.
    s = re.sub(r"^(?:不对|不是|听错了)(?=我(?:说的|问的|是说|的意思))", "", s)
    if (_NO_SCREEN.search(s) or _META_SCREEN.search(s) or _NO_ACTION_RE.search(s)
            or _TASKBAR_GENERAL.search(s) or _NL_ACTION_CUE_RE.search(s)
            or re.search(r"^(?:先|再|直接|请你?|你)?(?:把|将|点|按|输入|写入|写上|打字|双击|启动|切到|拖动)", s)):
        return False
    return bool(_LOOK_AT.search(s)
                or re.search(r"有什么|有啥|有哪|有没有|有几个|哪些|哪个|哪一个|是不是|是什么|是啥|什么意思|在哪|哪里|"
                             r"开着什么|打开了什么|显示什么|图标.{0,12}代表|吗$|呢$|"
                             r"^(?:我(?:刚才)?说的是|我的意思是|我是说|我问的是|它就在|它已经在)", s))


def current_scene_question(text: str) -> bool:
    """Only for addressed questions with user-enabled screen context."""
    s = re.sub(r"[\s，,。！？?!、]+", "", text)
    if taskbar_question(text):
        return True
    if _NO_SCREEN.search(s) or _META_SCREEN.search(s) or _NO_ACTION_RE.search(s):
        return False
    return bool(re.search(
        r"(?:这|那)(?:个|里|儿|块|一块|一行|一段|边|张|一页|一步|一栏|一项|上面|玩意儿?|东西)?"
        r"(?:是啥|是什么|啥意思|什么意思|是什么意思|怎么看|怎么弄|怎么操作|看不懂|讲的|对吗|写了什么|说了什么)"
        r"|(?:看看|看下|看一下|解释下|解释一下|讲一下|分析一下|读一下|翻译一下)(?:现在的)?(?:这个|这里|这边|这块|这一行|这段|这一页|这个东西|这些)$"
        r"|(?:这|那)(?:一个|个|条|行|里的|边的|上面的|下面的|边这个|个小)?(?:公示|式子|等式|符号|单位|小方框|方块|方格|公式|函数|分式|图标|弹窗|报错|选项|提示|按钮|代码).{0,25}(?:解释|什么意思|是啥|是什么|怎么理解|怎么用|干嘛|为什么|含义|指的|怎么读)", s))

_REFUSE_ACTION_RE = re.compile(
    r"^(?:先|暂时|暂)?(?:不要|别|不许|不准|禁止|勿|不用|无需|不必|不)(?:再|去|帮我)?"
    r"(?:点|操作|执行|动|打开|开|关|滚|翻|滑|上滑|下滑|往|向|选|移|按|输入|打字|复制|粘贴|发|提交|删|付款|支付|确认|看屏|截图)"
    r"|^(?:取消(?:本次|当前|这次|这个)?(?:操作|动作|指令|任务|执行)|算了|不确认)$"
)
_NO_ACTION_RE = re.compile(
    r"不要|请勿|禁止|不许|不准|不可|不能|不想|无需|不用|不必|别(?:再|去|帮|往|向|点|动|开|关|滚|翻|滑|选|输入|复制|删除|发送|提交|付款|执行)"
    r"|^(?:暂时|先|暂)?(?:不|别|勿)"
)
_MULTI_ACTION_RE = re.compile(
    r"[，,、。；;\n]|然后|接着|之后|接下来|同时|并|和另|以及|(?:再|后)(?:点|打开|关|往|向|选|复制|粘贴|输入|按|滚|滑|翻|移动)"
)

_RISKY_KEYWORDS: List[Tuple[str, Tuple[str, ...]]] = [
    ("payment", ("付款", "支付", "转账", "结账", "下单", "购买", "确认支付", "checkout", "pay")),
    ("delete", ("删除", "删掉", "清空", "移除", "卸载", "格式化", "delete", "remove")),
    ("submit", ("提交", "确认提交", "发布", "submit")),
    ("send", ("发送", "发出去", "发邮件", "发消息", "send")),
]

_TURNAROUND_CUES = (
    "不对", "不是", "错了", "算了", "等等", "等一下", "等下", "先别", "别点", "别动",
    "停一下", "停下", "取消", "不要", "说错",
)


def is_turnaround_phrase(utterance: str) -> bool:
    s = (utterance or "").strip()
    if not s:
        return False
    return any(cue in s for cue in _TURNAROUND_CUES)


def extract_partial_target_hint(partial_text: str) -> Optional[Dict[str, str]]:
    """Safe pre-speech hint extraction: ONLY identifies a potential target to pre-highlight/hover.

    NEVER proposes clicking, typing, or submitting while speech is incomplete!
    """
    s = (partial_text or "").strip()
    if len(s) < 3 or is_stop_phrase(s) or is_turnaround_phrase(s):
        return None
    role = _extract_role(s)
    direction = _extract_direction(s)
    if not role:
        return None
    return {
        "target_hint": s,
        "role_hint": role,
        "direction": direction,
    }


def _clean_dictation_literal(raw_text: str, *, allow_strip_no_submit: bool) -> str:
    lit = (raw_text or "").strip()
    if allow_strip_no_submit:
        lit = _TRAILING_NO_SUBMIT_RE.sub("", lit).strip()
    # Strip symmetric Chinese/English quotes ONLY if the entire literal was quoted
    if len(lit) >= 2 and ((lit[0] == "“" and lit[-1] == "”") or (lit[0] == '"' and lit[-1] == '"') or (lit[0] == "「" and lit[-1] == "」")):
        lit = lit[1:-1]
    return lit.rstrip("。")


def _strip_trailing_punct(text: str) -> str:
    return text.strip().rstrip("。！？!?；;，,")


def _risk_type(command: str) -> str:
    low = command.lower()
    return next((kind for kind, words in _RISKY_KEYWORDS if any(w in low for w in words)), "")


def _explain_control(raw: str, clean: str) -> ParsedCommand:
    return ParsedCommand(
        kind="explain_only", raw_text=raw, target_hint=clean,
        direction=_extract_direction(clean), role_hint=_extract_role(clean) or "button",
        no_input=True,
    )


def parse_voice_command(utterance: str, *, has_candidates: bool = False, has_pending_confirm: bool = False) -> ParsedCommand:
    """Deterministically route a Chinese/English spoken utterance to a structured local command."""
    raw = (utterance or "").strip()
    if not raw:
        return ParsedCommand(kind="chat", raw_text="")

    # Priority 0: Pure stop command ALWAYS wins immediately!
    if is_stop_phrase(raw):
        return ParsedCommand(kind="stop", raw_text=raw, no_input=True)

    # Pending local confirmation voice refusal (NOTE: voice confirmation alone never bypasses
    # local UI confirmation for risky actions, but voice refusal cancels immediately).
    if has_pending_confirm and is_refusal_phrase(raw):
        return ParsedCommand(kind="refuse", raw_text=raw, no_input=True)

    # Exact standalone phrases only. Dictated text and compound requests must
    # never trigger these shortcuts. Continuous speech still needs a wake word.
    phrase = _clean_alnum(raw)
    if phrase in {"口令帮助", "口令大全", "查看口令", "你能做什么", "你会什么", "ai助手帮助", "skydive帮助", "skydivehelp"}:
        return ParsedCommand(kind="help", raw_text=raw, no_input=True)
    if phrase in {"ai助手状态", "查看ai助手状态", "skydive状态", "助手状态", "查看助手状态", "查看收音状态", "你在收音吗", "你在看屏吗"}:
        return ParsedCommand(kind="status", raw_text=raw, no_input=True)

    command = _REQUEST_PREFIX.sub("", raw, count=1)
    clean = _strip_trailing_punct(command)
    motion = card_motion(command)
    if motion:
        return ParsedCommand(kind="move_card", raw_text=raw, no_input=True, meta=motion)

    # Exact site requests are independent of the foreground application.
    # A search for an input-related term must never become local dictation.
    site_request = parse_site_command(raw)
    if site_request is not None:
        site, query = site_request
        return ParsedCommand(kind="open_browser", raw_text=raw, site=site, site_query=query)

    # A screen note is never typed into a focused application.
    note = parse_screen_note(command)
    if note or screen_note_prefix(command):
        return ParsedCommand(kind="screen_note", raw_text=raw, meta=note or {}, no_input=True)

    # Dictation protects its entire body, including stop/risk phrases and questions.
    # Scope any safety checks to the target portion, not the requested literal.
    m = _TARGET_DICTATION_RE.match(command) or _DICTATION_CLICK_RE.match(command) or _DICTATION_ONLY_RE.match(command)
    if m:
        target = (m.groupdict().get("target") or "").strip()
        body = m.group("text")
        if (_NO_ACTION_RE.search(target) or _PURE_QUESTION_CUE_RE.search(target)
                or _MULTI_ACTION_RE.search(target) or _risk_type(target)
                or (not command[:m.start("text")].rstrip().endswith((":", "："))
                    and re.match(r"^(?:什么|啥|怎么|如何|会不会|能不能|是否|哪个|[？?])", body))):
            return ParsedCommand(kind="chat", raw_text=raw, no_input=True)
        if target in ("这里", "它"):
            target = ""
        lit = _clean_dictation_literal(body, allow_strip_no_submit=bool(target))
        if lit:
            return ParsedCommand(
                kind="type_text" if m.re is _DICTATION_ONLY_RE else "click_and_type",
                raw_text=raw,
                literal_text=lit,
                target_hint=target,
                direction=_extract_direction(target),
                role_hint=_extract_role(target) or ("edit" if m.re is _TARGET_DICTATION_RE else ""),
                no_enter=True,
            )

    # Only a complete, single scroll command can include a trailing "，停".
    # A question mark must never be stripped into a valid command.
    stop_after = ends_in_stop(raw)
    if stop_after:
        clean = re.split(r"[。！!，,\n]", command, maxsplit=1)[0].strip()
        if not _SCROLL_RE.fullmatch(clean) or not is_stop_phrase(command[len(clean):]):
            return ParsedCommand(kind="stop", raw_text=raw, no_input=True)

    # Generic conversation does not authorize observing or sharing the foreground.
    # An explicit control explanation may observe the requested target but never acts.
    # ASR may put spaces or pauses inside 屏幕, 公式, 这个, etc. Normalize
    # only for visual intent; keep the user's exact message for the model.
    spoken = re.sub(r"[\s，,、。！？?!…]+", "", clean)
    if _CLEAR_READING.fullmatch(spoken) or re.fullmatch(r"(清除|去掉|清掉|收起|隐藏)(屏幕)?批注", spoken):
        return ParsedCommand(kind="clear_reading", raw_text=raw, no_input=True)
    check = spoken.replace("能不能", "能否").replace("可不可以", "是否可以")
    if _NO_SCREEN.search(check) or _META_SCREEN.search(check):
        if not _REFUSE_ACTION_RE.search(clean) or _PURE_QUESTION_CUE_RE.search(command):
            return ParsedCommand(kind="chat", raw_text=raw, no_input=True)
        return ParsedCommand(kind="refuse", raw_text=raw, no_input=True)
    if _pointed_question(spoken):
        return ParsedCommand(kind="paper_read", raw_text=raw, no_input=True, meta={"pointed": True})
    if taskbar_question(command):
        return ParsedCommand(kind="paper_read", raw_text=raw, no_input=True, meta={"taskbar": True})
    if re.fullmatch(r"(?:你|请你?|帮我|给我|再)?(?:看一?下|看看|看一眼|辨认一下|识别一下)"
                    r"(?:(?:屏幕|电脑|桌面)上?)?(?:的|这|那|些|一|个|排|几个|小){0,6}图标", spoken):
        return ParsedCommand(kind="paper_read", raw_text=raw, no_input=True)
    if _RETRY_SCREEN.fullmatch(spoken):
        return ParsedCommand(kind="paper_read", raw_text=raw, no_input=True, meta={"retry_screen": True})
    if _FORCE_SCREEN.search(spoken) and not _PAGE_QUESTION_RE.search(command):
        return ParsedCommand(kind="paper_read", raw_text=raw, no_input=True, meta={"explicit_screen": True})
    if _is_paper_question(spoken) and not re.match(r"^(?:取消|不要|不想|别|不用|不必|无需|禁止)", spoken):
        return ParsedCommand(kind="paper_read", raw_text=raw, no_input=True)
    if "只讲别点" in command:
        return _explain_control(raw, clean)
    question = _PURE_QUESTION_CUE_RE.search(command)
    if not question and _REFUSE_ACTION_RE.search(clean):
        return ParsedCommand(kind="refuse", raw_text=raw, no_input=True)
    if _NO_ACTION_RE.search(command) and not (_ON_DISPLAY.search(check) and not _NO_ACTION_RE.search(check)):
        return ParsedCommand(kind="chat", raw_text=raw, no_input=True)
    if (_PAGE_QUESTION_RE.search(command) or (question and _SCREEN_CONTEXT_RE.search(spoken))
            or re.search(r"^(?:你|先|你先)?(?:帮我|给我)?(?:截个?[屏图]|截一?张(?:屏幕|屏|图|截图))(?:给我)?(?:看看|看一下|看下|分析|解释|讲解|读|识别|$)", spoken)
            or re.search(r"(?:屏幕|电脑|画面|界面|窗口|页面|看看|看一?下).{0,16}(?:新出现|刚刚?弹出|刚才弹出|刚出来|新弹出|刚刚?出现|哪里变了|有变化|什么变化)", spoken)
            or (_ON_DISPLAY.search(spoken) and (_DISPLAY_CUE.search(spoken)
                or re.search(r"什么意思|啥意思|是什么|为什么会|什么问题|哪一个|哪个是|是啥|有什么|有什么用|哪里有|在哪里", spoken)))):
        return ParsedCommand(kind="question", raw_text=raw, no_input=True, meta={"scope": "current_page"})
    if (_EXPLAIN_RE.search(command) and _extract_role(command)
            and any(word in command for word in ("这个", "那个", "左边", "右边", "上面", "下面"))):
        return _explain_control(raw, clean)
    if question:
        return ParsedCommand(kind="chat", raw_text=raw, no_input=True)

    browser = _BROWSER_RE.fullmatch(clean)
    if browser and not command.endswith(("?", "？")):
        label = (browser[2] or "").lower()
        target = {"谷歌浏览器": "chrome", "微软edge": "edge", "火狐": "firefox"}.get(label, label)
        return ParsedCommand(kind="open_browser", raw_text=raw, meta={"browser": target})

    for pat, sc_keys, sc_lbl in _SHORTCUT_MAP:
        if pat.fullmatch(clean):
            return ParsedCommand(kind="shortcut", raw_text=raw, shortcut=sc_keys, meta={"label": sc_lbl})

    if has_candidates:
        m_sel = _SELECT_NUM_RE.fullmatch(clean)
        if m_sel:
            idx = int(_parse_number(m_sel.group("num"), 0))
            if idx >= 1:
                return ParsedCommand(kind="select_candidate", raw_text=raw, candidate_index=idx)

    m_rep = _REPLACE_FULL_RE.fullmatch(clean)
    if m_rep:
        return ParsedCommand(
            kind="replace_last", raw_text=raw,
            old_fragment=(m_rep.group("old") or "").strip().strip("的里中"),
            new_fragment=m_rep.group("new").strip(),
        )

    # Local ASR can insert blanks within Chinese verbs and UI labels. Never
    # apply this normalization to the body of dictation or to multi-step text.
    action = re.sub(r"(?<=[一-鿿])\s+(?=[一-鿿])", "", clean)
    m_scr = _SCROLL_RE.fullmatch(action)
    if m_scr:
        num = _parse_number(m_scr.group("num") or "", 1.0)
        # A screen/page is six wheel notches. "一点" and "一下" are one notch.
        unit = m_scr.group("unit") or "屏"
        steps = int(round(num * 6 if unit in ("屏", "页") else num))
        if not 1 <= steps <= 60:
            return ParsedCommand(kind="chat", raw_text=raw, no_input=True)
        return ParsedCommand(
            kind="scroll", raw_text=raw,
            direction="down" if m_scr.group("dir") == "下" else "up",
            steps=steps, screens=steps / 6.0, stop_after=stop_after,
        )

    single = not _MULTI_ACTION_RE.search(clean)
    m_mv = _MOVE_RE.fullmatch(clean)
    if m_mv and single:
        target = m_mv.group(1).strip()
        return ParsedCommand(
            kind="move_cursor", raw_text=raw, target_hint=target,
            direction=_extract_direction(target), role_hint=_extract_role(target),
        )

    risk_type = _risk_type(command)
    if risk_type:
        return ParsedCommand(
            kind="risky_action", raw_text=raw, target_hint=clean,
            direction=_extract_direction(clean), role_hint=_extract_role(clean) or "button",
            risk_type=risk_type, requires_local_confirm=True,
        )

    m_clk = _CLICK_RE.fullmatch(action)
    if m_clk and single:
        verb, target = m_clk.group(1), m_clk.group(2).strip()
        # Paraformer may decode 右边 as 右干 in this specific click target.
        if target == "右干的搜索框":
            target = "右边的搜索框"
        if _REPORTED_CLICK.search(target):
            return ParsedCommand(kind="chat", raw_text=raw, no_input=True)
        if target.endswith("吧") and direct_click_target(target[:-1]):
            target = target[:-1]
        if target and _UNSAFE_TARGET.search(re.sub(r"\s+", "", target)):
            return ParsedCommand(kind="risky_action", raw_text=raw, target_hint=target,
                                 risk_type="high_risk", requires_local_confirm=True)
        if target in ("这里", "那里", "这个", "那个", "这儿", "那儿"):
            return ParsedCommand(kind="chat", raw_text=raw, no_input=True)
        role = _extract_role(target)
        # "打开" is only a click when the user names a UI control, never an app.
        # A bare "点" prefix also occurs in ordinary speech ("点心", "点子").
        if (verb not in ("打开", "点开", "点", "按一下", "按下") or _CONTROL_NAME_RE.search(target)
                or (verb not in ("打开", "按一下", "按下") and direct_click_target(target))
                or (verb in ("按一下", "按下") and _UI_LABEL.fullmatch(_pointer_label(target)))):
            meta = {}
            if target in _CLICK_ZONES:
                meta["position_only"] = True
            elif target and _exact_only(target):
                meta["exact_only"] = True
                if _POINTED_CLICK.fullmatch(target):
                    meta["pointed_click"] = True
            return ParsedCommand(
                kind="click", raw_text=raw, target_hint=target,
                direction=_extract_direction(target), role_hint=role,
                meta=meta,
            )

    if is_finished_phrase(raw):
        return ParsedCommand(kind="finished", raw_text=raw, no_input=True)

    if _NL_ACTION_CUE_RE.search(clean):
        return ParsedCommand(
            kind="nl_action", raw_text=raw, target_hint=clean,
            direction=_extract_direction(clean), role_hint=_extract_role(clean),
        )
    return ParsedCommand(kind="chat", raw_text=raw, no_input=True)


# ---------------------------------------------------------------------------
# Smart single-turn utterance replacement helper ("把刚才那句改成四点")
# ---------------------------------------------------------------------------

_TIME_POINT_RE = re.compile(r"([零一二两三四五六七八九十\d]{1,2}点(?:半|[零一二三四五六七八九十\d]{1,2}分?)?)")


def compute_corrected_utterance(previous_text: str, old_fragment: str, new_fragment: str) -> Tuple[str, bool]:
    """Compute replacement text for the previous turn's utterance.

    Returns (new_full_text, matched_cleanly).
    Examples:
      ("明天下午三点开会", "", "四点") -> ("明天下午四点开会", True)
      ("明天下午三点开会", "三点", "四点") -> ("明天下午四点开会", True)
      ("明天下午三点开会", "", "后天上午开会") -> ("后天上午开会", True)
    """
    prev = previous_text or ""
    new_f = (new_fragment or "").strip()
    old_f = (old_fragment or "").strip()
    if not prev or not new_f:
        return (prev, False)

    if old_f and old_f in prev:
        return (prev.replace(old_f, new_f, 1), True)

    # Time-point substitution heuristic: "把刚才那句改成四点" against "明天下午三点开会"
    if _TIME_POINT_RE.fullmatch(new_f):
        m = _TIME_POINT_RE.search(prev)
        if m:
            return (prev[: m.start()] + new_f + prev[m.end() :], True)

    # Day / weekday substitution heuristic: "明天" -> "后天"
    if new_f in ("今天", "明天", "后天", "大后天", "上午", "下午", "晚上"):
        for group in (("今天", "明天", "后天", "大后天"), ("上午", "下午", "晚上")):
            if new_f in group:
                for token in group:
                    if token in prev:
                        return (prev.replace(token, new_f, 1), True)

    # Otherwise treat new_fragment as a direct replacement of the entire previous utterance
    return (new_f, True)


# ---------------------------------------------------------------------------
# Local UIA control spatial & semantic matching + disambiguation
# ---------------------------------------------------------------------------

def _in_region(ctrl: dict, wr: Optional[dict], direction: str) -> bool:
    if not direction:
        return True
    from .skydive_planner import screen_rect_bounds

    window = screen_rect_bounds(wr)
    rect = screen_rect_bounds(ctrl.get("rect"))
    if not window or not rect:
        return False
    x = ((rect[0] + rect[2]) / 2 - window[0]) / (window[2] - window[0])
    y = ((rect[1] + rect[3]) / 2 - window[1]) / (window[3] - window[1])
    if not (0 <= x < 1 and 0 <= y < 1):
        return False
    if direction == "center":
        return 1 / 3 <= x <= 2 / 3 and 1 / 3 <= y <= 2 / 3
    sides = {"left": x <= 0.5, "right": x >= 0.5, "top": y <= 0.5, "bottom": y >= 0.5}
    return all(sides.get(part, False) for part in direction.split("_"))


def _direct_control_match(controls: List[dict], target: str, direction: str, role: str,
                          window: Optional[dict]) -> Dict[str, Any]:
    """Do not substitute a similarly named button or guess colors from geometry."""
    label = _pointer_label(target)
    aliases = (("b站", "哔站", "哔哩哔哩", "bilibili"), ("登录", "登陆"))
    labels = next((names for names in aliases if label in names), (label,))
    color = re.fullmatch(r"([红橙黄绿青蓝紫黑白灰粉]色)的?", label)
    exact_only = _exact_only(target)
    candidates, exact = [], []
    for ctrl in controls:
        name = re.sub(r"\s+", "", str(ctrl.get("name") or "")).lower()
        kind = str(ctrl.get("role") or "").lower()
        if (ctrl.get("is_password") or ctrl.get("is_sensitive") or ctrl.get("is_offscreen")
                or not ctrl.get("is_visible", True) or ctrl.get("risk_level") in ("blocked", "confirm_required")
                or _UNSAFE_TARGET.search(name) or _risk_type(name) or not _in_region(ctrl, window, direction)):
            continue
        if role == "search":
            if kind != "search" and not (kind in ("edit", "textbox", "combobox")
                                         and re.search("搜索|查找|search|地址", name)):
                continue
        elif role == "edit":
            if kind not in ("edit", "textbox", "combobox", "search"):
                continue
        elif role == "link":
            if kind != "link":
                continue
        elif kind not in ("button", "menuitem", "link", "tab", "checkbox"):
            continue
        if label:
            # A target such as “蓝色的按钮” needs positive color evidence.
            if color:
                if color[1] not in name and ctrl.get("color") != color[1]:
                    continue
            elif exact_only and name not in labels:
                continue
            elif not any(token in name for token in labels):
                continue
            elif name in labels or _CONTROL_NAME_RE.sub("", name) in labels:
                exact.append(ctrl)
        candidates.append(ctrl)
    choices = exact or candidates
    # A corner alone is not consent to click e.g. a window's close button.
    if len(choices) == 1 and target not in _CLICK_ZONES:
        return {"matched": choices[0], "ambiguous": False, "candidates": choices}
    if choices:
        return {"matched": None, "ambiguous": True, "candidates": choices[:6]}
    return {"matched": None, "ambiguous": False, "candidates": [], "needs_visual": True}


def match_controls(
    controls: List[Dict[str, Any]],
    *,
    target_hint: str = "",
    direction: str = "",
    role_hint: str = "",
    window_rect: Optional[Dict[str, int]] = None,
    cursor_pos: Optional[Tuple[int, int]] = None,
    editable_only: bool = False,
) -> Dict[str, Any]:
    """Match observed local UIA controls deterministically.

    Returns:
      {
        "matched": Optional[dict],
        "ambiguous": bool,
        "candidates": List[dict],  # top ranked candidates for numbering if ambiguous
      }
    """
    usable = [c for c in controls if c.get("is_enabled", True)]
    if not editable_only and direct_click_target(target_hint):
        return _direct_control_match(usable, target_hint, direction or _extract_direction(target_hint),
                                     role_hint or _extract_role(target_hint), window_rect)
    if editable_only:
        strict_edits = [c for c in usable if str(c.get("role") or "").lower() in ("search", "edit", "textbox", "combobox")]
        if role_hint == "search":
            search_only = [
                c for c in strict_edits
                if str(c.get("role") or "").lower() == "search"
                or "搜索" in str(c.get("name") or "").lower()
                or "search" in str(c.get("name") or "").lower()
                or "查找" in str(c.get("name") or "").lower()
            ]
            if search_only:
                usable = search_only
            elif strict_edits:
                usable = strict_edits
            else:
                usable = [
                    c for c in usable
                    if str(c.get("role") or "").lower() == "document"
                    and "richedit" in str(c.get("class_name") or "").lower()
                ]
        elif strict_edits:
            usable = strict_edits
        else:
            # Fallback to document ONLY when it's a RichEdit / standalone document editor (e.g. Win11 Notepad)
            usable = [
                c for c in usable
                if str(c.get("role") or "").lower() == "document"
            ]
    if not usable:
        return {"matched": None, "ambiguous": False, "candidates": [], "needs_visual": True}

    wr = window_rect or {"left": 0, "top": 0, "right": 1920, "bottom": 1080}
    w_mid_x = (wr["left"] + wr["right"]) / 2.0
    w_mid_y = (wr["top"] + wr["bottom"]) / 2.0

    # Extract clean label tokens from target_hint (strip spatial/filler words)
    stripped_hint = target_hint or ""
    for stop_w in (
        "把", "鼠标", "移到", "移动到", "左边", "右边", "左侧", "右侧", "上面", "下面",
        "那个", "这个", "一下", "只讲别点", "别点", "是干什么的", "有什么用", "的",
        "搜索框", "搜索栏", "查找框", "输入框", "文本框", "编辑框", "按钮", "链接", "里", "里面", "中",
    ):
        stripped_hint = stripped_hint.replace(stop_w, "")
    stripped_hint = stripped_hint.strip().lower()

    scored: List[Tuple[float, Dict[str, Any]]] = []
    for ctrl in usable:
        rect = ctrl.get("rect") or {"left": 0, "top": 0, "right": 0, "bottom": 0}
        cx = (rect["left"] + rect["right"]) / 2.0
        cy = (rect["top"] + rect["bottom"]) / 2.0
        name = str(ctrl.get("name") or "").lower()
        role = str(ctrl.get("role") or "").lower()

        score = 0.0
        # Role alignment
        if role_hint:
            if role == role_hint:
                score += 45.0
            elif role_hint == "search" and role in ("edit", "textbox", "combobox"):
                score += 22.0
            elif role_hint == "edit" and role in ("search", "textbox", "combobox"):
                score += 32.0
            elif role_hint == "edit" and role == "document":
                score += 18.0 if "richedit" in str(ctrl.get("class_name") or "").lower() else 6.0
            elif role_hint == "button" and role in ("link", "menuitem", "tab"):
                score += 15.0
            else:
                score -= 10.0

        # Name match
        if stripped_hint:
            if stripped_hint == name:
                score += 70.0
            elif stripped_hint in name:
                score += 45.0
            elif any(ch in name for ch in stripped_hint if len(stripped_hint) >= 2):
                score += 12.0

        if "搜索" in target_hint and ("搜索" in name or "search" in name or role == "search"):
            score += 40.0

        # Spatial direction preference
        if direction == "right":
            score += 25.0 if cx >= w_mid_x else -15.0
            score += (cx - wr["left"]) / max(1.0, (wr["right"] - wr["left"])) * 8.0
        elif direction == "left":
            score += 25.0 if cx <= w_mid_x else -15.0
            score += (wr["right"] - cx) / max(1.0, (wr["right"] - wr["left"])) * 8.0
        elif direction == "top":
            score += 25.0 if cy <= w_mid_y else -15.0
        elif direction == "bottom":
            score += 25.0 if cy >= w_mid_y else -15.0

        # Proximity to pointer when user says "这个按钮" / "这个"
        if cursor_pos and ("这个" in target_hint or "这里" in target_hint):
            dist = math.hypot(cx - cursor_pos[0], cy - cursor_pos[1])
            score += max(0.0, 60.0 - dist / 12.0)

        scored.append((score, ctrl))

    scored.sort(key=lambda it: it[0], reverse=True)
    top_score, top_ctrl = scored[0]
    if top_score <= 0.0:
        return {"matched": None, "ambiguous": False, "candidates": [], "needs_visual": True}

    # A named button/link needs actual label evidence. A single unrelated
    # button can otherwise win on its role alone, e.g. 设置按钮 -> 重置.
    if role_hint in ("button", "link") and _CONTROL_NAME_RE.search(target_hint):
        label = _CONTROL_NAME_RE.sub("", target_hint)
        label = re.sub(r"^(?:(?:左边|右边|左侧|右侧|上面|下面|上方|下方|顶部|底部)的?|这个|那个)+", "", label)
        label = label.strip(' “”「」"').lower()
        if label and label not in str(top_ctrl.get("name") or "").lower():
            return {"matched": None, "ambiguous": False, "candidates": [], "needs_visual": True}

    # Two controls can have the same exact label. Let the user choose.
    if len(scored) >= 2 and (top_score - scored[1][0]) < 8.0:
        close = [c for sc, c in scored[:6] if top_score - sc < 12.0]
        if len(close) >= 2:
            return {"matched": None, "ambiguous": True, "candidates": close}

    return {"matched": top_ctrl, "ambiguous": False, "candidates": [c for _, c in scored[:6]]}
