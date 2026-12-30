"""Local speech admission. This module never touches a model, the display or the network."""
from __future__ import annotations

import re
from datetime import datetime
from typing import Optional, Tuple

from .models import normalize_wake_word
from .skydive_router import ParsedCommand, direct_click_target, parse_voice_command

WAKE_SECONDS = 6.0
_FILLER = re.compile(
    r"(?:[嗯唔啊哦噢呃额诶哎唉哼哈嘿喂]|"
    r"那个|这个|就是|然后|好的?|好吧|行吧|对的?|是的?|没事了?|谢谢你?|收到|ok|okay|uh|um)+",
    re.I,
)
_DIRECT = frozenset({
    "move_cursor", "click", "click_and_type", "type_text", "scroll", "shortcut",
    "replace_last", "select_candidate", "explain_only", "stop", "refuse", "open_browser", "clear_reading", "move_card",
})


def split_wake(text: str, wake_word: str) -> Tuple[bool, str]:
    # Only accept an address at the beginning. Never rewrite literal dictation.
    prefix = r"^[\s，,、。！!]*(?:嘿|嗨|喂|你好)?[\s，,、。！!]*"
    valid = normalize_wake_word(wake_word)
    if not valid:
        return False, text.strip()
    word = r"\s*".join(re.escape(ch) for ch in valid)
    # English wake words must not match the start of a longer word (sky/skydive).
    # Keep allowing an unspaced Chinese question after the wake word.
    boundary = r"(?![A-Za-z0-9])" if valid[-1].isascii() else ""
    match = re.match(prefix + word + boundary + r"[\s，,、。！!：:？?]*", text, re.I)
    if match:
        return True, text[match.end():].strip()
    return False, text.strip()


def is_filler(text: str) -> bool:
    compact = "".join(c for c in text if c.isalnum())
    return not compact or bool(_FILLER.fullmatch(compact))


def recover_spoken_command(text: str, *, explicit: bool) -> Optional[ParsedCommand]:
    """Recover a small set of observed ASR errors, only after normal wake checks.

    Whole-utterance matches only. Never correct a wake word, embedded dictation,
    negatives, confirmations or action targets. An unclear screen reference can
    request a clearer utterance locally, never permission to acquire an image.
    """
    if len(text) > 48:
        return None
    phrase = text.strip().rstrip("。！!").strip()
    if re.fullmatch(r"(?:向|往)[上下]滚动?一夜", phrase):
        return parse_voice_command(phrase[:-1] + "页")
    if not explicit:
        return None
    if phrase in ("住手状态", "查看住手状态"):
        return ParsedCommand(kind="status", raw_text=text, no_input=True)
    phrase = phrase.rstrip("？?")
    if re.fullmatch(r"这也(?:主要)?讲了什么", phrase):
        hint = "page"
    elif re.fullmatch(r"(?:请|帮我)?(?:解释(?:一下)?|看看)我(?:的)?"
                      r"(?:(?:数|属)标指|鼠标值)的(?:地方|是什么)", phrase):
        hint = "pointer"
    else:
        return None
    return ParsedCommand(kind="help", raw_text=text, no_input=True, meta={"speech_retry": hint})


def direct_local_command(cmd: ParsedCommand, *, candidates: bool, pending: bool) -> bool:
    if cmd.kind not in _DIRECT:
        return False
    if cmd.kind == "select_candidate":
        return candidates
    if cmd.kind == "refuse":
        return pending
    if cmd.kind == "click":
        return direct_click_target(cmd.target_hint)
    if cmd.kind == "click_and_type":
        # Clicking a named button then entering text is a multi-step task.
        return not cmd.target_hint or cmd.role_hint in ("search", "edit")
    if cmd.kind == "move_cursor":
        return bool(cmd.target_hint.strip())
    return True


_NUM = r"(?:[0-9]{1,6}|[零〇一二两三四五六七八九]?十[一二三四五六七八九]?|[零〇一二两三四五六七八九])"
_CALC = re.compile(
    rf"(?:帮我算一下|算一下|请问)?({_NUM})(加上?|减去?|乘以?|除以|[+\-×÷*/])({_NUM})"
    r"(?:(?:等于|是)?(?:几|多少)|等于|=)?"
)


def _number(s: str) -> int:
    if s.isdecimal():
        return int(s)
    s = s.replace("两", "二").replace("〇", "零")
    if "十" in s:
        left, right = s.split("十")
        return 10 * (_number(left) if left else 1) + (_number(right) if right else 0)
    return "零一二三四五六七八九".index(s)


def local_answer(text: str) -> Optional[str]:
    """Small, exact, self-contained requests. Do not evaluate arbitrary expressions."""
    clean = re.sub(r"\s+", "", text).rstrip("？?。！!")
    if clean in ("现在几点", "现在几点了", "现在是几点", "现在时间", "报时"):
        return datetime.now().strftime("现在是 %H:%M。")
    if clean in ("今天几号", "今天是几号", "今天星期几", "今天是星期几"):
        now = datetime.now()
        return f"今天是 {now.month} 月 {now.day} 日，星期{'一二三四五六日'[now.weekday()]}。"
    m = _CALC.fullmatch(clean)
    if not m:
        return None
    a, op, b = _number(m[1]), m[2][0], _number(m[3])
    if op in "加+":
        return f"{a} + {b} = {a + b}"
    if op in "减-":
        return f"{a} − {b} = {a - b}"
    if op in "乘×*":
        return f"{a} × {b} = {a * b}"
    if not b:
        return "除数不能为零。"
    from fractions import Fraction
    return f"{a} ÷ {b} = {Fraction(a, b)}"
