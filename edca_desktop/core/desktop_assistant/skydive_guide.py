"""Side-effect-free, first-turn command preview and local help for Skydive."""
from __future__ import annotations

from typing import Any, Dict

from .models import AssistantConfig
from .skydive_app_speech import parse_app_request
from .skydive_listening import direct_local_command, is_filler, local_answer, split_wake
from .skydive_router import current_scene_question, parse_voice_command
from .skydive_style import parse_card_style, style_intent, style_request


# Only static descriptions may be returned. No dictation, app names, target
# labels, URLs, user prompts or serialized action payloads cross this boundary.
ROUTES = {
    "stop": ("停止当前操作", "停止动作并暂停自动看屏。收音模式保持不变。"),
    "refuse": ("取消", "取消当前请求，不会点击确认。"),
    "finished": ("结束", "收起当前提示，返回待命。"),
    "wake": ("唤醒助手", "免按键时可以在 6 秒内说出下一句。"),
    "filler": ("日常语气词", "语音模式通常会忽略这句话。"),
    "help": ("口令帮助", "用悬浮卡片展示常用说法和当前按键。"),
    "status": ("助手状态", "在本机查看语音、自动看屏和控制范围。"),
    "local_answer": ("本机速答", "时间、日期和简单四则运算由本机直接回答。"),
    "move_cursor": ("移动鼠标", "只移动到目标，不点击。需要能定位到可用控件。"),
    "click": ("点击控件", "检查窗口权限和目标。重名时需要再选，敏感操作需确认或会被拦截。"),
    "click_and_type": ("定位并填写", "检查已授权的输入框，再填写文字，不自动按回车。"),
    "type_text": ("听写文字", "把后面的内容当作原文写进已授权的输入框，不自动提交。"),
    "scroll": ("滚动页面", "在允许操作的前台窗口内滚动。"),
    "shortcut": ("键盘快捷键", "仅向已授权并通过检查的窗口发送快捷键。"),
    "replace_last": ("更正刚才的输入", "只在上次输入的原文和目标仍匹配时替换。"),
    "select_candidate": ("选择编号", "仅当屏幕上已有候选编号时有效。"),
    "explain_only": ("解释控件", "读取允许查看的控件并解释用途，不会点击。"),
    "risky_action": ("需本机确认", "可能涉及提交、发送、删除等操作。须在本机确认，也可能被拦截。"),
    "open_browser": ("打开浏览器", "会尝试打开浏览器或站点。搜索内容可能发送给目标站点。"),
    "activate_app": ("切换应用", "尝试切换到指定应用，需要开启前台控制。"),
    "app_status": ("查询应用状态", "仅查询是否有可用窗口，不会切换应用。"),
    "clear_reading": ("清除标注", "清除屏幕标记，不修改原文。"),
    "screen_note": ("屏幕批注", "在当前画面上显示批注，不会写入应用。"),
    "move_card": ("移动回答框", "移动当前的悬浮回答框，不会操作下面的窗口。"),
    "overlay_style": ("调整悬浮样式", "在本机调整悬浮文字或位置，并记住适用的样式。"),
    "plan_style": ("理解样式需求", "复杂样式可能需要模型协助，执行前会检查范围。"),
    "question": ("当前页面问答", "根据看屏权限读取页面。控件文字或截图可能交给当前模型。"),
    "paper_read": ("看屏与标注", "根据阅读权限定位画面中的内容，不会点击或修改原文。"),
    "nl_action": ("多步任务", "可能由模型规划步骤。每一步仍需检查窗口、目标和权限。"),
    "chat": ("普通问答", "没有匹配到本地操作。问题可能发给当前模型，不自动附带画面。"),
}
_ACTS = {"click", "click_and_type", "type_text", "shortcut", "scroll", "activate_app",
         "replace_last", "risky_action", "open_browser"}


def preview_command(text: Any, cfg: AssistantConfig) -> Dict[str, Any]:
    """Use the same deterministic parsers as a standalone, explicit command.

    Never construct a session, observe the foreground, check a CLI, infer a
    prior turn, produce an executable plan or modify pending authorizations.
    """
    if not isinstance(text, str) or not text.strip() or len(text) > 320:
        return {"ok": False, "error": "invalid_preview_text"}
    addressed, phrase = split_wake(text, cfg.wake_word)
    parsed = parse_voice_command(phrase, has_candidates=True)
    kind = parsed.kind
    if not phrase:
        kind = "wake"
    elif is_filler(phrase):
        kind = "filler"
    elif cfg.foreground_control and kind in ("chat", "question", "paper_read", "click", "nl_action"):
        app = parse_app_request(phrase)
        if app:
            kind = "app_status" if app["query"] else "activate_app"
    if kind == "chat" and cfg.screen_on_request and current_scene_question(phrase):
        kind = "paper_read"
    if (kind in ("chat", "nl_action", "question", "paper_read", "move_card", "screen_note")
            and not parsed.meta.get("pointed") and not parsed.meta.get("retry_screen")
            and not (kind == "screen_note" and parsed.meta.get("text"))):
        style = style_request(phrase)
        if parse_card_style(style):
            kind = "overlay_style"
        elif style_intent(style):
            kind = "plan_style"
    if kind == "chat" and local_answer(phrase):
        kind = "local_answer"
    title, detail = ROUTES[kind]
    if kind == "scroll":
        title = ("向下" if parsed.direction == "down" else "向上") + f"滚动 {parsed.steps} 格"
    if kind in ("paper_read", "question"):
        if cfg.external_vision and cfg.screen_on_request:
            detail = "实际使用时可能向视觉模型发送前台窗口所在显示器的整屏截图。"
        elif cfg.external_vision:
            detail = "实际使用时仅可在已授权窗口读取内容，可能向模型发送窗口截图。"
        elif kind == "paper_read" or cfg.model_provider == "local_rules":
            detail = "外部视觉未启用，只能尝试读取已授权窗口的可访问文字。"
    if cfg.model_provider == "local_rules" and kind in ("chat", "nl_action", "plan_style"):
        detail = "没有匹配到确定的本地口令。当前仅使用本地规则，可尝试换个说法。"
    blocked = cfg.continuous_watch and kind in _ACTS
    if blocked:
        detail = "已开启「仅指示与移动」，实际执行时会拦截这条操作。"
    direct = (kind in ("activate_app", "wake", "filler")
              or (kind == "overlay_style" and bool(parse_card_style(phrase)))
              or (kind == parsed.kind and direct_local_command(parsed, candidates=False, pending=False)))
    return {"ok": True, "preview_only": True, "kind": kind, "title": title, "detail": detail,
            "needs_wake": not (addressed or direct), "blocked": blocked,
            "confirmation": bool(parsed.requires_local_confirm and kind == parsed.kind)}


def local_guide(kind: str, live: Dict[str, Any], *, wake: str, hotkey: str, stop: str,
                foreground: bool, movement_only: bool, on_request: bool, speech_retry: str = "") -> str:
    key = {"right_ctrl": "右 Ctrl", "ctrl+alt": "Ctrl+Alt"}.get(hotkey, hotkey)
    if kind == "help" and speech_retry in ("page", "pointer"):
        phrase = "总结当前页面" if speech_retry == "page" else "解释一下我鼠标指向的内容"
        cue = f"{wake}，" if live["continuous_voice"] else ""
        return ("没听清要看的位置，这句话没有触发看屏。\n"
                f"请再说一次「{cue}{phrase}」。\n"
                f"也可以按住 {key} 说，或在输入条中打字。")
    if not live["mic_enabled"]:
        mode = "仅文字 · 在悬浮输入条中按 Enter 提交"
    elif live["continuous_voice"]:
        mode = f"免按键 · 可先说「嘿，{wake}」，等提示后再问"
    else:
        mode = f"按住 {key} 说话，松开处理"
    if kind == "help":
        lines = [mode, "移动鼠标到搜索框", "把回答框移到右下角", "把字体改成黄色",
                 "查看助手状态 · 查看收音和看屏范围"]
        if not movement_only:
            lines[1:1] = ["向下滚一页", "输入：明天下午三点开会"]
    else:
        mic = ("正在收音" if live["stream_active"] else
               "设备异常" if live["mic_issue"] else "当前未收音")
        auto = ("未开启" if not live["screen_context"] else
                "已暂停" if live["screen_context_state"] in ("paused", "idle") else "已开启")
        scope = "仅指示与移动" if movement_only else "前台鼠标控制" if foreground else "键鼠仅限已授权应用"
        lines = [mode, f"麦克风 · {mic}", f"自动看屏 · {auto}",
                 "提问时整屏截图 · " + ("允许" if on_request else "关闭"), f"操作范围 · {scope}"]
    return "\n".join(lines + [f"{stop} 停止操作，关闭 Skydive 结束收音"])
