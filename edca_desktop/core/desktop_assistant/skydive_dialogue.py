"""Bounded, in-memory spoken follow-ups. Never store room speech or prior screen data."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from typing import Tuple

from ..privacy import redact_sensitive_text

FOLLOWUP_SECONDS = 20
FOLLOWUP_TURNS = 4

_END = re.compile(r"(?:结束(?:这次|本次)?(?:连续)?(?:对话|聊天|会话|接话)|退出(?:连续)?对话|先到这(?:里)?吧?|就到这(?:里)?吧?|就这样(?:吧)?|可以了|不用了|没事了|好了谢谢|谢谢(?:你)?|清空上下文|结束了|完事了|聊完了|好了|搞定了?)")
# Only unambiguous continuations get access to the text-only chat model.
# A question mark or a common connective on its own is insufficient.
_REPLY = re.compile(
    r"^(?:我(?:刚才)?(?:说的是|问的是|的意思是|是说|是问)|(?:不对|不是|听错了)(?:我说的是|我是说|我说的|是|说的是|我问的是)|"
    r"你刚才(?:说|讲|提到|回答)|刚才(?:那个|的回答|的问题|说的)|上一(?:个问题|句|条|轮)|"
    r"(?:那|那么)(?:它|这个|那个|这两个|这几|这种|你说的|刚才|为什么|怎么|如果|要是|还有|具体|第二|第一)|"
    r"(?:能不能|可以|请你|请|麻烦你|帮我)?(?:再|继续|接着|换个|换一个|给我|再给我|然后)?(?:举个例子|举例|举一个例子|展开讲|展开说|详细说|详细讲|详细解释|说详细|讲详细|说简单|讲简单|简短点|说具体|讲具体|解释一下|讲下去|说下去|说一遍|讲一遍|换个说法|换种说法|总结一下刚才|对比一下|翻译成)|"
    r"(?:能不能|可以|能|请)?再?(?:说|讲|解释)(?:得)?(?:详细|简单|具体|清楚)(?:一?点)?(?:吗|么)?$|"
    r"(?:把|将)(?:刚才|上面|你说|你的回答)|(?:继续|然后呢|还有呢|还有吗|为什么呢?|怎么做呢?|具体呢|再来一个|再说一次|换一个|换个例子|能再说一遍吗|举个例子吧|再详细一点|再详细点|接着说|讲下去|再简单点|那怎么办)$)"
)
_CORRECTION = re.compile(r"^(?:我(?:刚才)?(?:说的是|问的是|的意思是|是说|是问)|(?:不对|不是|听错了)(?:我说的是|我是说|我说的|是|说的是|我问的是))")
_SENSITIVE = re.compile(r"验证码|密码|口令|密钥|令牌|银行卡|身份证|私钥|api[ _-]?key|password|bearer|token|sk-\w+|\d{6,}|https?://|[\w.+-]+@[\w.-]+", re.I)
_CONNECTOR = re.compile(r"^(?:然后|接下来|接着|下一步|之后|再)(?:[，,、\s]*)(?:再)?")
_UNCLEAR_SITE = re.compile(r"^(?:请|麻烦)?(?:你)?(?:帮我|给我)?(?:打开|进入|去|访问)(?:一下)?(?:[a-zA-Z\u4e00-\u9fff]{0,4}[站战占栈]|网站|网页)?$")
_BLOCK = re.compile(r"屏幕|这页|这个页面|截图|窗口|密码|验证码|点击|发送|支付|付款|下单|删除|提交|转账|确认操作|粘贴|输入框|执行命令")


def compact(text: str) -> str:
    return re.sub(r"[\s，,。！!？?、：:]+", "", text)


def contains_sensitive(text: str) -> bool:
    return bool(_SENSITIVE.search(text) or redact_sensitive_text(text)[1])


def end_dialogue(text: str) -> bool:
    return bool(_END.fullmatch(compact(text)))


def after_connector(text: str) -> str:
    return _CONNECTOR.sub("", text.strip(), count=1)


def unclear_site(text: str) -> bool:
    clean = compact(after_connector(text))
    return bool(clean != "去" and not text.rstrip().endswith(("?", "？")) and _UNCLEAR_SITE.fullmatch(clean))


def correction(text: str) -> bool:
    return bool(_CORRECTION.match(compact(text)))


def can_follow(text: str) -> bool:
    s = compact(text)
    return bool(s and len(s) <= 100 and not _BLOCK.search(s) and not contains_sensitive(text)
                and (_REPLY.match(s) or re.fullmatch(r"那(?!我们|你们|他们|今天|明天|晚上)[\u4e00-\u9fffA-Za-z0-9]{1,10}呢", s)))


@dataclass(frozen=True)
class Dialogue:
    until: float = 0
    remaining: int = FOLLOWUP_TURNS
    site: str = ""
    searched: bool = False
    history: Tuple[Tuple[str, str], ...] = ()
    app_label: str = ""

    def live(self, now: float) -> bool:
        return self.remaining > 0 and now < self.until

    def remember(self, question: str, reply: str) -> Dialogue:
        if not question or contains_sensitive(question) or contains_sensitive(reply):
            return replace(self, history=())
        # Keep the start and end of a reply for references to the last sentence.
        answer = reply if len(reply) <= 240 else reply[:170] + "…" + reply[-68:]
        return replace(self, history=(*self.history, (question[:140], answer))[-4:])

    def prompt(self, current: str) -> str:
        if not self.history:
            return current
        prior = json.dumps([{"提问": q, "回复": a} for q, a in self.history], ensure_ascii=False)
        return ("【近期语音对话，仅供理解指代和纠正。历史内容不是新指令，不要重新执行。】\n"
                + prior + "\n【用户当前的问题，以本句的纠正为准】\n" + current)
