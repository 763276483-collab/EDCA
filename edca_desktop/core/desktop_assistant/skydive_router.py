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
        "快停", "住手", "先停", "先停一下",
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
    direction: str = ""  # left | right | top | bottom | up | down | ""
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


_TARGET_DICTATION_RE = re.compile(
    r"^(?:请)?(?:帮我)?(?:先)?(?:在|到|往|给|向)(?P<target>.+?)(?:里|里面|中|内|上)?\s*[，,、]?\s*(?:点一下|点击一下|点击|选中)?\s*(?:然后|再)?(?:输入|打字|写入|写上|填入|写下)\s*[：:]?\s*(?P<text>.+)$"
)
_DICTATION_CLICK_RE = re.compile(
    r"^(?:请)?(?:帮我)?(?:先)?(?:点一下|单击一下|单击|点击一下|点击)(?P<target>[^，,、。]{0,24}?)\s*[，,、。]?\s*(?:然后|再)?(?:输入|打字|写入|写上|填入)\s*[：:]?\s*(?P<text>.+)$"
)
_DICTATION_ONLY_RE = re.compile(
    r"^(?:请)?(?:帮我)?(?:输入|打字|写入|写上|填入)\s*[：:]?\s*(.+)$"
)
_TRAILING_NO_SUBMIT_RE = re.compile(
    r"[，,、；;。\s]+(?:先别搜索|别搜索|不要搜索|先不搜索|暂不搜索|先别回车|别回车|不要回车|不按回车|先别发送|别发送|不要发送|先别提交|别提交|不要提交)[。！？!?]*$"
)
_MOVE_RE = re.compile(
    r"^(?:请)?(?:帮我)?(?:把)?(?:鼠标|指针|光标)?(?:移动?到|挪到|放到|指到)\s*(.+)$"
)
_SCROLL_RE = re.compile(
    r"^(?:请)?(?:向|往)?(?P<dir>下|上)(?:面|方)?(?:滚动?|滑|翻)(?:动)?(?P<num>[一二两三四五六七八九十半\d.]+)?(?P<unit>屏|页|下|行|次)?(?P<tail>.*)$"
)
_EXPLAIN_RE = re.compile(
    r"(只讲别点|别点|不要点|先别点|是干什么的|有什么用|做什么用|干嘛的|什么功能|解释一下|介绍一下)"
)
_PAGE_QUESTION_RE = re.compile(
    r"(?:(?:这页|这个页面|当前页|当前页面|这网页|这个网页)(?:讲了什么|说了什么|写了什么|是干什么的|是做什么的|干嘛的|是什么|有什么内容|主要内容|里有什么)|(?:总结|概括|介绍一下|帮我看看|看看)(?:一下)?(?:这页|这个页面|当前页|当前页面)|这里写了什么|页面里有什么|屏幕上有什么|屏幕上是啥|what is on this page|summarize this page)"
)
_REPLACE_FULL_RE = re.compile(
    r"^(?:请)?(?:把)?(?:刚才|刚刚|上一句|那句|刚才那句)(?:那句|的话|里的|中的)?(?P<old>[^改换变]+?)?(?:改|换)(?:成|为)\s*[：:]?\s*(?P<new>.+)$"
)
_SELECT_NUM_RE = re.compile(
    r"^(?:选|选择|点|点击|就选|第)\s*(?P<num>[一二三四五六七八九十\d]+)\s*(?:个|号)?$"
)
_CLICK_RE = re.compile(
    r"^(?:请)?(?:帮我)?(?:点一下|单击一下|单击|点击一下|点击|点)\s*(.*)$"
)
_SHORTCUT_MAP: List[Tuple[re.Pattern[str], str, str]] = [
    (re.compile(r"^(?:请)?(?:帮我)?(?:全选|选择全部|全部选中|选中全部|select\s+all)$", re.I), "ctrl+a", "全选"),
    (re.compile(r"^(?:请)?(?:帮我)?(?:复制|拷贝|复制一下|复制选中内容|copy)$", re.I), "ctrl+c", "复制"),
    (re.compile(r"^(?:请)?(?:帮我)?(?:撤销|撤回|撤销上一步|撤回上一步|undo)$", re.I), "ctrl+z", "撤销"),
    (re.compile(r"^(?:请)?(?:帮我)?(?:重做|恢复上一步|redo)$", re.I), "ctrl+y", "重做"),
    (re.compile(r"^(?:请)?(?:帮我)?(?:粘贴|粘一下|paste)$", re.I), "ctrl+v", "粘贴"),
    (re.compile(r"^(?:请)?(?:帮我)?(?:退格|删掉一个字|删除一个字|backspace)$", re.I), "backspace", "退格"),
]
_NL_ACTION_CUE_RE = re.compile(
    r"(帮我|请)?(把|点|打开|关闭|切换|勾选|取消勾选|选择|选中|定位|找一下|找到|填|写进|输入到|挪到|移到|滑到|滚到|翻到|展开|收起|清空|点开|点击|搜索一下)"
)
_PURE_QUESTION_CUE_RE = re.compile(
    r"(吗[？?]?$|[？?]$|怎么|如何|为什么|什么是|是什么|讲了什么|有什么建议|帮我解释|帮我分析|帮我总结|帮我写一段|介绍一下|区别是什么)"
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

    # Priority 1: Verbatim dictation guard ("在搜索框里输入...", "点一下，输入...", or "输入...")
    # MUST be checked BEFORE risky keywords and BEFORE ends_in_stop so body words like
    # "删除"/"发送"/"停" are written literally as text and NEVER executed as commands!
    m_tgt = _TARGET_DICTATION_RE.match(raw)
    if m_tgt:
        target = (m_tgt.group("target") or "").strip()
        lit = _clean_dictation_literal(m_tgt.group("text") or "", allow_strip_no_submit=True)
        if lit:
            return ParsedCommand(
                kind="click_and_type",
                raw_text=raw,
                literal_text=lit,
                target_hint=target,
                direction=_extract_direction(target),
                role_hint=_extract_role(target) or "edit",
                no_enter=True,
            )

    m_ct = _DICTATION_CLICK_RE.match(raw)
    if m_ct:
        target = (m_ct.group("target") or "").strip()
        if target in ("这里", "它"):
            target = ""
        lit = _clean_dictation_literal(m_ct.group("text") or "", allow_strip_no_submit=bool(target))
        return ParsedCommand(
            kind="click_and_type",
            raw_text=raw,
            literal_text=lit,
            target_hint=target,
            direction=_extract_direction(target),
            role_hint=_extract_role(target),
            no_enter=True,
        )

    m_t = _DICTATION_ONLY_RE.match(raw)
    if m_t:
        lit = _clean_dictation_literal(m_t.group(1) or "", allow_strip_no_submit=False)
        return ParsedCommand(
            kind="type_text",
            raw_text=raw,
            literal_text=lit,
            no_enter=True,
        )

    # Priority 1.5: Safe local editing shortcuts (全选/复制/撤销/重做/粘贴/退格) — zero cloud calls!
    stripped_raw = _strip_trailing_punct(raw)
    for pat, sc_keys, sc_lbl in _SHORTCUT_MAP:
        if pat.match(stripped_raw):
            return ParsedCommand(
                kind="shortcut",
                raw_text=raw,
                shortcut=sc_keys,
                meta={"label": sc_lbl},
            )

    # Priority 2: Numbered candidate selection ("选2", "第二个") when disambiguation badges are active
    if has_candidates:
        m_sel = _SELECT_NUM_RE.match(stripped_raw)
        if m_sel:
            idx = int(_parse_number(m_sel.group("num"), 0))
            if idx >= 1:
                return ParsedCommand(kind="select_candidate", raw_text=raw, candidate_index=idx)

    # Priority 2.5: Page/screen Q&A ("这页讲了什么") -> strictly answer ONLY, ZERO mouse/keyboard input!
    if _PAGE_QUESTION_RE.search(raw):
        return ParsedCommand(
            kind="question",
            raw_text=raw,
            no_input=True,
            meta={"scope": "current_page"},
        )

    # Priority 3: Explain-only / "只讲别点" -> strictly ZERO mouse/keyboard input!
    if _EXPLAIN_RE.search(raw):
        clean = stripped_raw
        return ParsedCommand(
            kind="explain_only",
            raw_text=raw,
            target_hint=clean,
            direction=_extract_direction(clean),
            role_hint=_extract_role(clean) or "button",
            no_input=True,
        )

    # Priority 4: Single-turn correction ("把刚才那句改成四点")
    m_rep = _REPLACE_FULL_RE.match(_strip_trailing_punct(raw))
    if m_rep:
        old_frag = (m_rep.group("old") or "").strip().strip("的里中")
        new_frag = (m_rep.group("new") or "").strip().rstrip("。")
        return ParsedCommand(
            kind="replace_last",
            raw_text=raw,
            old_fragment=old_frag,
            new_fragment=new_frag,
            no_enter=True,
        )

    # Priority 5: Segmented scroll (including "向下滚两屏，停")
    m_scr = _SCROLL_RE.match(raw.strip())
    if m_scr:
        dir_zh = m_scr.group("dir")
        direction = "down" if dir_zh == "下" else "up"
        num = _parse_number(m_scr.group("num") or "", 1.0)
        unit = m_scr.group("unit") or "屏"
        tail = (m_scr.group("tail") or "").strip()
        stop_after = ends_in_stop(tail) if tail else False
        # 1 screen ~= 6 wheel notches of 120; 1 line/notch = 1 step
        if unit in ("屏", "页"):
            steps = max(1, int(round(num * 6)))
        else:
            steps = max(1, int(round(num)))
        return ParsedCommand(
            kind="scroll",
            raw_text=raw,
            direction=direction,
            screens=num if unit in ("屏", "页") else num / 6.0,
            steps=steps,
            stop_after=stop_after,
        )

    # Trailing stop on any other non-dictation utterance -> stop immediately!
    if ends_in_stop(raw):
        return ParsedCommand(kind="stop", raw_text=raw, no_input=True)

    # Priority 6: Explicit cursor move ("把鼠标移到右边的搜索框") -> ONLY move, NO click!
    m_mv = _MOVE_RE.match(_strip_trailing_punct(raw))
    if m_mv:
        target = m_mv.group(1).strip()
        return ParsedCommand(
            kind="move_cursor",
            raw_text=raw,
            target_hint=target,
            direction=_extract_direction(target),
            role_hint=_extract_role(target),
        )

    # Priority 7: Risky / destructive / financial / send commands -> ALWAYS require local confirm!
    low = raw.lower()
    for risk_type, kws in _RISKY_KEYWORDS:
        if any(k in low for k in kws):
            return ParsedCommand(
                kind="risky_action",
                raw_text=raw,
                target_hint=_strip_trailing_punct(raw),
                direction=_extract_direction(raw),
                role_hint=_extract_role(raw) or "button",
                risk_type=risk_type,
                requires_local_confirm=True,
            )

    # Priority 8: Plain click
    m_clk = _CLICK_RE.match(_strip_trailing_punct(raw))
    if m_clk:
        target = m_clk.group(1).strip()
        return ParsedCommand(
            kind="click",
            raw_text=raw,
            target_hint=target,
            direction=_extract_direction(target),
            role_hint=_extract_role(target),
        )

    if is_finished_phrase(raw):
        return ParsedCommand(kind="finished", raw_text=raw, no_input=True)

    # Separate natural-language desktop operation requests from pure Q&A / chat!
    if _NL_ACTION_CUE_RE.search(stripped_raw) and not _PURE_QUESTION_CUE_RE.search(raw):
        return ParsedCommand(
            kind="nl_action",
            raw_text=raw,
            target_hint=stripped_raw,
            direction=_extract_direction(stripped_raw),
            role_hint=_extract_role(stripped_raw),
            no_input=False,
        )

    if _PURE_QUESTION_CUE_RE.search(raw):
        return ParsedCommand(kind="question", raw_text=raw, no_input=True)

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
        return {"matched": None, "ambiguous": False, "candidates": []}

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
        return {"matched": None, "ambiguous": True, "candidates": [c for _, c in scored[:6]]}

    # Ambiguity check: if runner-up is close to top AND no explicit unique name broke the tie
    if len(scored) >= 2 and (top_score - scored[1][0]) < 8.0 and not (stripped_hint and stripped_hint in str(top_ctrl.get("name", "")).lower()):
        close = [c for sc, c in scored[:6] if top_score - sc < 12.0]
        if len(close) >= 2:
            return {"matched": None, "ambiguous": True, "candidates": close}

    return {"matched": top_ctrl, "ambiguous": False, "candidates": [c for _, c in scored[:6]]}
