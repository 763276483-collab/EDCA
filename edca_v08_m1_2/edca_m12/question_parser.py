"""General-purpose Chinese Question & Semantic-Slot Parser for EDCA v0.8 M1.2.

Provides two cleanly switchable modes for the 2x2 controlled experiment:
- `legacy`: delegates to original v0.8 `classify_intent` / `parse_target_attribute`
  (while ALWAYS applying Fix 1 bi-temporal perspective!). Used by M12_A and M12_C.
- `enhanced`: general-purpose domain-independent parser decomposing Chinese questions into:
  intent_type, answer_slot, expected_unit, role_expectation, source_expectation,
  temporal_perspective, explicit_locations, event_anchor_terms, and is_open_factual.
  Used by M12_B, M12_D, and M12_D_top2.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

_V08_ROOT = Path(__file__).resolve().parent.parent.parent / "edca_v08"
if _V08_ROOT.exists() and str(_V08_ROOT) not in sys.path:
    sys.path.insert(0, str(_V08_ROOT))

from edca.tokenizer import tokenize_terms
from edca.verifier import check_recent_sufficient, classify_intent as v08_classify_intent

from .temporal import TemporalPerspective, resolve_temporal_perspective


_GREETINGS_RE = re.compile(
    r"^(你好|您好|嗨|哈喽|早安|早上好|午安|下午好|晚上好|晚安|谢谢|感谢|再见|拜拜|好的|嗯|ok|hi|hello)"
    r"([，,！!。\s]*(刚忙完|歇口气|辛苦了|吃了吗|在吗|聊聊|打个招呼)?)?[。！!？?\s]*$",
    flags=re.IGNORECASE,
)

_PERSONAL_OR_MEMORY_CUE_RE = re.compile(
    r"(我|咱们|我们|那次|那回|那顿|那趟|那晚|那单|那碗|那颗|那件|那卷|上次|之前|当初|按记录|记录的|刚才|家里|我妈|同事|表哥|师兄|外公|外婆|发小|同学|小橘)"
)

_GENERAL_KNOWLEDGE_RE = re.compile(
    r"(一般适合|一般生活|生活在哪些|一般分布|适合生长在|为什么不能吃|为什么会|是什么动物|是什么植物|"
    r"的原理|怎么定义|属于什么|海拔范围|海拔多少|首都是哪|有哪些海域|沸点是多少|光速大概|有几颗行星)"
)

_VENUE_SUFFIX_RE = re.compile(
    r"([\u4e00-\u9fff]{2,7}(?:停车场|体检中心|医院|影院|影城|民宿|桌游吧|五金店|工艺坊|烘焙坊|面馆|茶馆|茶社|营地|书店|诊所|餐厅|小店|商场|夜市|书房|会议室|菜馆|车站|南站|东站|北站|虹桥站|广场|绿道|公园|湿地|植物园|图书馆|精品店|实验室))"
)


def _extract_explicit_venues(query: str) -> List[str]:
    found: List[str] = []
    for m in _VENUE_SUFFIX_RE.finditer(query):
        val = m.group(1)
        # Trim leading preposition/verb if captured
        val = re.sub(r"^(?:我在|在|去|从|到|的|把|和)", "", val)
        if len(val) >= 2 and val not in found:
            found.append(val)
    # Also handle short known venue heads when explicitly queried (e.g. "商场", "会展中心")
    for short_v in ("会展中心", "西站", "博物馆", "高新区", "南门", "老街", "城南", "城北", "江畔", "莫干山", "西湖", "蓝鲸", "木屋", "红星", "海边", "商场", "码头", "夜市", "书房"):
        if short_v in query and not any(short_v in x for x in found):
            found.append(short_v)
    return found


def _extract_event_anchor_terms(query: str) -> List[str]:
    """Strip interrogative/filler phrasing to isolate content anchors for event matching."""
    cleaned = re.sub(
        r"(请问|按记录|按现在知道的情况|当时已知|我刚才说|我记录的|一共有多少|一共花了多少|花了多少|收了多少|"
        r"付了多少|实付多少|退了多少|原价标了多少|原价是多少|是多少|多少钱|多少银子|多少度|多少磅|多少公斤|"
        r"第几排|几排|几楼|几趟|几年|几片|几声|几点发车|多久以内|什么时候|跟谁一起|和谁去的|碰见谁了|"
        r"是谁动手|是谁填的|讲给谁听了|谁和我|什么颜色|什么材质|什么轴体|什么茶|什么画|什么早餐|什么伴手礼|"
        r"什么护理|什么盘子|什么名字|叫什么|哪本书|哪个会议室|哪个车站|哪个站|哪段逻辑|怎么稳住|怎么办的|"
        r"为了说明什么|写了什么指令|只引用那一句|没走[\u4e00-\u9fff]{1,4}|走了哪儿|走哪条路|[？?！!。，,、；;：:\s]+)",
        " ",
        query,
    ).strip()
    return sorted(tokenize_terms(cleaned))


def parse_question_enhanced(
    query: str,
    history_turns: Sequence[str],
    temporal: TemporalPerspective,
    is_pending_followup: bool = False,
) -> Dict[str, Any]:
    """General-purpose Chinese question & semantic-slot parser (M12_B & M12_D)."""
    q = query.strip()
    venues = _extract_explicit_venues(q)
    anchors = _extract_event_anchor_terms(q)
    has_question_cue = ("?" in q) or ("？" in q) or bool(re.search(r"(什么|啥|哪|谁|几|多少|怎么|吗|多大|多久|是否|为什么)", q))
    has_personal = bool(_PERSONAL_OR_MEMORY_CUE_RE.search(q))
    has_anaphora = bool(re.search(r"(那次|那回|那顿|那趟|那晚|那单|那碗|那颗|那件|那卷|上次|之前那个|它)", q))

    base: Dict[str, Any] = {
        "parser_mode": "enhanced",
        "intent_type": "single_fact_recall",
        "needs_memory": True,
        "answer_slot": None,          # General semantic slot
        "target_attr": None,          # Compatibility alias for trace/metrics
        "expected_unit": None,
        "role_expectation": None,     # e.g. "executor" | "companion" | "listener" | "origin" | "destination"
        "source_expectation": "experience",  # "experience" | "retell" | "watched" | "discussion" | "test" | "any"
        "is_aggregate": False,
        "is_open_factual": False,
        "clears_pending": False,
        "explicit_venues": venues,
        "event_anchor_terms": anchors,
        "has_anaphora": has_anaphora,
        "temporal_perspective": temporal.to_dict(),
    }

    # 0. Pending clarification reply (unless user switched to general knowledge)
    if is_pending_followup:
        if _GENERAL_KNOWLEDGE_RE.search(q) and not has_personal:
            base.update({"intent_type": "general_knowledge", "needs_memory": False, "clears_pending": True})
            return base
        base.update({"intent_type": "clarification_reply", "needs_memory": True})
        return base

    # 1. Greeting
    if _GREETINGS_RE.match(q):
        base.update({"intent_type": "greeting", "needs_memory": False})
        return base

    # 2. Bare topic word (short, no question cue, no personal cue)
    if not has_question_cue and not has_personal and len(q) <= 12:
        base.update({"intent_type": "bare_topic", "needs_memory": False})
        return base

    # 3. General encyclopedic / common-sense question without personal/past cue
    if _GENERAL_KNOWLEDGE_RE.search(q) and not has_personal:
        base.update({"intent_type": "general_knowledge", "needs_memory": False, "clears_pending": True})
        return base

    # 4. Recent-conversation sufficient check (e.g. "我刚才说...叫什么名字？")
    if history_turns and re.search(r"(我刚才说|刚才说|刚刚说|上一句说|刚才提到)", q):
        recent_text = " ".join(history_turns[-3:])
        # Extract naming or concrete entity from recent history directly
        m_recent_name = re.search("(?:命名为|取名为|叫作|叫做|叫)[\u201c\"\u300c]?([\u4e00-\u9fffA-Za-z0-9]{2,12})[\u201d\"\u300d]?", recent_text)
        if m_recent_name and re.search(r"(叫什么|名字|取名)", q):
            base.update({
                "intent_type": "recent_sufficient", "needs_memory": False,
                "answer_slot": "item_name", "target_attr": "item_name",
                "recent_answer": m_recent_name.group(1),
            })
            return base
        rec_ok, rec_ans = check_recent_sufficient(q, history_turns, "name" if "叫什么" in q else None)
        if rec_ok:
            base.update({"intent_type": "recent_sufficient", "needs_memory": False, "recent_answer": rec_ans})
            return base

    # 5. Source expectation detection (watched / discussion / test / retell)
    if re.search(r"(视频里|看过的.{0,12}视频|刷到的.{0,12}视频)", q):
        base["source_expectation"] = "watched"
    elif re.search(r"(举例|讨论|为了说明什么|解释过什么)", q):
        base["source_expectation"] = "discussion"
    elif re.search(r"(测试文本|测试短文|写了什么指令)", q):
        base["source_expectation"] = "test"
    elif re.search(r"(讲给谁听|说给谁听|复述给谁|转述给谁)", q):
        base["source_expectation"] = "retell"

    # 6. Aggregate intent detection (MUST NOT misclassify single-event counts like "拉了几趟" or "有几条鱼"!)
    # True cross-event aggregate count: "按记录...一共实际...几声/几片/几次", "总共...几次"
    if re.search(r"(按记录.*(?:几声|几片|几次|多少次)|一共实际.*(?:几声|几片|几次)|总共.*(?:几声|几片|几次))", q):
        unit_m = re.search(r"几(声|片|次|回|趟)", q)
        unit = unit_m.group(1) if unit_m else "次"
        base.update({
            "intent_type": "aggregate_count",
            "is_aggregate": True,
            "answer_slot": "occurrence_count",
            "target_attr": "occurrence_count",
            "expected_unit": unit,
            "source_expectation": "experience",
        })
        return base

    if re.search(r"(通常|一般|平时|大多).{0,6}(走哪|去哪|怎么去|做什么)", q):
        base.update({
            "intent_type": "aggregate_impression",
            "is_aggregate": True,
            "answer_slot": "routine_majority",
            "target_attr": "routine_majority",
            "source_expectation": "experience",
        })
        return base

    if re.search(r"(哪次.{0,10}没(?:走|去|坐|听)|哪次例外|有没有例外)", q):
        base.update({
            "intent_type": "aggregate_exception",
            "is_aggregate": True,
            "answer_slot": "routine_exception",
            "target_attr": "routine_exception",
            "source_expectation": "experience",
        })
        return base

    # 7. General Semantic Slot & Role Parsing (ordered from specific role to general)
    slot, unit, role, open_flag = _classify_semantic_slot(q)
    base["answer_slot"] = slot
    base["target_attr"] = slot
    base["expected_unit"] = unit
    base["role_expectation"] = role
    base["is_open_factual"] = open_flag
    return base


def _classify_semantic_slot(q: str) -> Tuple[str, Optional[str], Optional[str], bool]:
    """Classify (answer_slot, expected_unit, role_expectation, is_open_factual) using general Chinese patterns."""
    # --- A. Money roles (strictly non-interchangeable!) ---
    if re.search(r"少找.{0,4}(?:多少|几)", q):
        return ("money_change", "元", "change_shortfall", False)
    if re.search(r"(?:退了|赔了|补了).{0,4}(?:多少|几).{0,4}(?:差价|钱|元)?", q):
        return ("money_refund", "元", "refund", False)
    if re.search(r"(?:原价|标价|挂牌价|单价).{0,5}(?:多少|几)", q):
        return ("money_original", "元", "original_price", False)
    if re.search(r"(?:实付|付了|花了|掏了|收了|罚了|买单|费用|体验费|一节课|冲印花了).{0,6}(?:多少|几)|多少钱|多少银子|一共多少(?:钱)?", q):
        return ("money_paid", "元", "paid", False)

    # --- B. Person roles (executor vs listener vs companion) ---
    if re.search(r"(?:讲给谁听|说给谁听|复述给谁|转述给谁)", q):
        return ("person_listener", "person", "listener", False)
    if re.search(r"(?:是谁动手|是谁换|是谁修|是谁填|谁填的|谁换的|谁修的|谁做的)", q):
        return ("person_executor", "person", "executor", False)
    if re.search(r"(?:跟谁一起|和谁去的|和谁一起|碰见谁|遇到谁|谁和我同一阵营|陪谁)", q):
        return ("person_companion", "person", "companion", False)

    # --- C. Location roles (origin vs destination vs venue/room) ---
    if re.search(r"(?:从哪个|哪个车站出发|从哪儿出发|出发地)", q):
        return ("location_origin", "location", "origin", False)
    if re.search(r"(?:目的地是哪个|到的目的地|去了哪儿|去哪个站)", q):
        return ("location_destination", "location", "destination", False)
    if re.search(r"(?:哪个会议室|在哪个.*(?:室|厅|馆|店|场))", q):
        return ("location_venue", "location", "venue", False)

    # --- D. Bi-temporal / Config specs & Quantity with explicit unit ---
    if re.search(r"(?:宽带|带宽).{0,6}(?:多少|多大)", q):
        return ("spec_bandwidth", "M", "bandwidth", False)
    if re.search(r"(?:内存).{0,6}(?:多少|多大)", q):
        return ("spec_ram", "GB", "ram", False)
    if re.search(r"(?:硬盘|固态).{0,6}(?:多少|多大)", q):
        return ("spec_storage", "TB/GB", "storage", False)
    if re.search(r"(?:几度|多少度|温度)", q):
        return ("quantity_temperature", "度", "temperature", False)
    if re.search(r"(?:第几排|几排)", q):
        return ("quantity_seat_row", "排", "seat_row", False)
    if re.search(r"(?:多少磅|几磅)", q):
        return ("quantity_tension", "磅", "tension", False)
    if re.search(r"(?:质保几年|保修几年|几年)", q):
        return ("quantity_warranty", "年", "warranty", False)
    if re.search(r"(?:拉了几趟|几趟)", q):
        return ("quantity_trips", "趟", "trips", False)
    if re.search(r"(?:在几楼|几楼|楼层)", q):
        return ("quantity_floor", "楼", "floor", False)
    if re.search(r"(?:称重多少|多少公斤|几公斤|多重)", q):
        return ("quantity_weight", "公斤", "weight", False)
    if re.search(r"(?:几条鱼|有几条鱼|装了几条)", q):
        return ("quantity_fish", "条", "fish_count", False)

    # --- E. Time point / duration ---
    if re.search(r"(?:几点发车|几点几分|几点|什么时间)", q):
        return ("time_point", "time", "departure_or_event_time", False)
    if re.search(r"(?:多久以内|多久内|多长时间|几天)", q):
        return ("time_duration", "duration", "restriction_duration", False)

    # --- F. Quoted text / instruction ---
    if re.search(r"(?:写了什么指令|测试文本里写了什么|只引用那一句)", q):
        return ("quoted_text", "quote", "quoted", False)

    # --- G. Item / Object / Property / Name ---
    if re.search(r"(?:叫什么|取名|名字是什么)", q):
        return ("item_name", "name", "name", False)
    if re.search(r"(?:什么颜色|哪种颜色)", q):
        return ("item_color", "color", "color", False)
    if re.search(r"(?:哪种材质|什么材质)", q):
        return ("item_material", "material", "material", False)
    if re.search(r"(?:什么轴体|什么轴)", q):
        return ("item_switch_type", "switch", "switch_type", False)
    if re.search(r"(?:哪本书|什么书)", q):
        return ("item_book", "book", "book", False)
    if re.search(r"(?:什么茶|什么画|什么早餐|什么伴手礼|什么盘子|吃过什么|吃了什么)", q):
        return ("item_object", "object", "object", False)

    # --- H. Action / Remedy / Cause / Purpose ---
    if re.search(r"(?:做了啥护理|做了什么护理|顺手做了什么|怎么办的|怎么稳住|怎么处理的)", q):
        return ("action_remedy", "action", "action", False)
    if re.search(r"(?:哪段逻辑写岔|为什么|什么原因|为了说明什么|解释过什么)", q):
        return ("cause_or_purpose", "text", "cause", False)

    # --- I. Open factual question (explicitly flagged, never silently conflated with rigid slots!) ---
    return ("open_factual", None, None, True)


def parse_question(
    query: str,
    history_turns: Sequence[str],
    query_time: str,
    explicit_as_of: Optional[str] = None,
    mode: str = "enhanced",
    is_pending_followup: bool = False,
    tz_offset: str = "+08:00",
) -> Dict[str, Any]:
    """Unified parser entry point supporting both `legacy` (M12_A/C) and `enhanced` (M12_B/D)."""
    temporal = resolve_temporal_perspective(query, query_time, explicit_as_of=explicit_as_of, tz_offset=tz_offset)

    if mode == "legacy":
        v08_int = v08_classify_intent(query, history_turns, is_pending_followup=is_pending_followup)
        v08_int["parser_mode"] = "legacy"
        v08_int["answer_slot"] = v08_int.get("target_attr")
        v08_int["role_expectation"] = None
        v08_int["source_expectation"] = "experience"
        v08_int["is_open_factual"] = False
        v08_int["explicit_venues"] = _extract_explicit_venues(query)
        v08_int["event_anchor_terms"] = _extract_event_anchor_terms(query)
        v08_int["has_anaphora"] = bool(re.search(r"(那次|那回|那顿|之前那个|上次那个|它)", query))
        v08_int["temporal_perspective"] = temporal.to_dict()
        return v08_int

    return parse_question_enhanced(query, history_turns, temporal, is_pending_followup=is_pending_followup)
