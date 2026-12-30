"""Semantic Memory Validation, Tag Hygiene, and Fallback Entity Helpers for EDCA Desktop v0.9.

Separates low-level lexical Bigram retrieval (tokenizer.py) from user-facing
semantic tags, entities, categories, and curation provenance.
"""

from __future__ import annotations

from functools import lru_cache
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .privacy import redact_sensitive_text


RECOMMENDED_CATEGORIES: Tuple[str, ...] = (
    "个人信息",
    "长期偏好",
    "项目约定",
    "项目决策",
    "项目进展",
    "项目经验",
    "重要经历",
    "人际关系",
    "学习目标",
    "其他事实",
)

CURATION_STATUS_LABELS: Dict[str, str] = {
    "llm_curated": "已由大模型整理",
    "local_auto": "本地自动提取",
    "pending_semantic": "待语义整理",
    "user_confirmed": "用户手动确认",
}

VALID_CURATION_STATUSES = frozenset(CURATION_STATUS_LABELS.keys())

# High-frequency Chinese/English function words & mechanical 2-char bigram fragments
# that must NEVER appear as semantic keywords or starfield associative links.
STOPWORD_TAGS = frozenset({
    "不", "不是", "你来", "值不", "不值", "判断", "在是", "算了", "先用", "这个", "那个",
    "已经", "时候", "一段", "时间", "可以", "就是", "因为", "所以", "如果", "但是", "然后",
    "没有", "一下", "一些", "什么", "怎么", "为什么", "我们", "你们", "他们", "自己", "现在",
    "以后", "之前", "之后", "这里", "那里", "非常", "比较", "应该", "需要", "觉得", "感觉",
    "其实", "可能", "或者", "以及", "关于", "进行", "通过", "使用", "还是", "只是", "不过",
    "而且", "并且", "同时", "虽然", "的话", "东西", "事情", "问题", "情况", "方式", "方面",
    "结果", "地方", "开始", "继续", "最后", "第一", "第二", "目前", "暂时", "大概", "左右",
    "一点", "有点", "真的", "确实", "当然", "不会", "不能", "不要", "不想", "不知道", "好的",
    "好的吧", "行吧", "嗯", "哦", "啊", "吧", "呢", "吗", "了", "的", "地", "得", "和", "与",
    "把", "被", "让", "给", "对", "在", "从", "向", "到", "为", "是", "有", "也", "都", "就",
    "还", "再", "又", "很", "更", "最", "太", "挺", "好", "多", "少", "大", "小", "我", "你",
    "他", "她", "它", "咱们", "大家", "今天", "明天", "昨天", "刚才", "刚刚", "总是", "一直",
    "the", "and", "for", "that", "this", "with", "from", "have", "been", "will", "not", "but",
    "are", "was", "were", "you", "your", "they", "them", "its", "can", "just", "very", "also",
})

_PURE_QUESTION_RE = re.compile(
    r"^\s*(?:"
    r"(?:请问|问一下|帮我查|查一下|看看)?[^。！!；;]{0,80}"
    r"(?:吗|呢|么|什么|怎么|为何|为什么|哪里|哪个|多少|几[个点天楼元岁]|要不要|能不能|是不是|值不值|可不可以|有没有|该不该|行不行|好不好|是否)"
    r"[^。！!；;]{0,40}[？?]"
    r"|"
    r"(?:what|why|how|when|where|who|which|should|could|would|can|do|does|did|is|are)\b[^.!?;]{1,120}\?"
    r")\s*$",
    re.IGNORECASE,
)
_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_LATIN_TECH_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9._+-]{1,28}(?:\s+(?:v?\d+(?:\.\d+)*|[A-Z][A-Za-z0-9._+-]{0,20})){0,2}\b")
_QUOTED_NAME_RE = re.compile(r"(?:叫作|叫做|取名为|命名为|名为|称为|项目叫|代号为|代号叫)\s*[「『“\"《]?([\u4e00-\u9fffA-Za-z0-9._-]{2,18})[」』”\"》]?")
_BOOK_OR_QUOTE_RE = re.compile(r"[《「『“]([\u4e00-\u9fffA-Za-z0-9._\-\s]{2,24})[》」』”]")
_DRIVE_OR_UNIT_RE = re.compile(r"\b([A-Za-z]\s*盘|\d+(?:\.\d+)?\s*(?:GB|TB|MB|ms|分钟|小时|元|度))\b")

_NEGATION_RE = re.compile(r"(不再|不用|改用|改为|放弃|取消|暂缓|推迟|拒绝|禁止|不要|并非|不是|纠正|更正|推翻|撤回|不打算|不引入|保留)")


def curation_status_label(status: str) -> str:
    return CURATION_STATUS_LABELS.get(status, CURATION_STATUS_LABELS["pending_semantic"])


def is_noise_tag(tag: str) -> bool:
    t = tag.strip()
    if not t:
        return True
    low = t.lower()
    if low in STOPWORD_TAGS or t in STOPWORD_TAGS:
        return True
    if t.startswith("[已脱敏:"):
        return True
    # Single CJK char or pure punctuation/digits are not semantic keywords
    if len(t) == 1:
        return True
    if re.fullmatch(r"[\W_\d]+", t):
        return True
    return False


def sanitize_semantic_tags(
    tags: Iterable[str],
    *,
    max_count: int = 8,
    max_len: int = 40,
    drop_noise: bool = True,
) -> List[str]:
    out: List[str] = []
    seen = set()
    for raw in tags:
        if not isinstance(raw, str):
            continue
        cleaned = re.sub(r"\s+", " ", raw).strip(" \t\r\n,，;；。.、#")
        if not cleaned or len(cleaned) > max_len:
            continue
        cleaned, hits = redact_sensitive_text(cleaned)
        if hits or "[已脱敏:" in cleaned:
            continue
        if drop_noise and is_noise_tag(cleaned):
            continue
        key = cleaned.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(cleaned)
        if len(out) >= max_count:
            break
    return out


def validate_structured_memory_payload(args: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Strictly validate MCP edca_save_memory / API structured memory fields.

    Returns (normalized_dict, error_message). All new fields are optional for
    backward compatibility with legacy clients.
    """
    if not isinstance(args, dict):
        return (None, "invalid_arguments_object")

    text = args.get("text")
    if not isinstance(text, str) or not text.strip():
        return (None, "text must be a non-empty string")
    text = text.strip()
    if len(text) > 2000:
        return (None, "text exceeds max length of 2000 characters")

    # Reject pure interrogative questions with no declarative facts
    if _PURE_QUESTION_RE.match(text):
        return (None, "interrogative_question_not_allowed_as_fact")

    space_id = args.get("space_id")
    if space_id is not None:
        if not isinstance(space_id, str) or not space_id.strip() or len(space_id.strip()) > 64:
            return (None, "space_id must be a non-empty string (<= 64 chars)")
        space_id = space_id.strip()

    turn_key = args.get("turn_key")
    if turn_key is not None:
        if not isinstance(turn_key, str) or not turn_key.strip() or len(turn_key.strip()) > 128:
            return (None, "turn_key must be a non-empty string (<= 128 chars)")
        turn_key = turn_key.strip()

    operation_id = args.get("operation_id")
    if operation_id is not None:
        if not isinstance(operation_id, str) or not operation_id.strip() or len(operation_id.strip()) > 128:
            return (None, "operation_id must be a non-empty string (<= 128 chars)")
        operation_id = operation_id.strip()

    keywords_provided = "keywords" in args and args["keywords"] is not None
    keywords: Optional[List[str]] = None
    if keywords_provided:
        raw_kw = args["keywords"]
        if not isinstance(raw_kw, list):
            return (None, "keywords must be an array of strings")
        if len(raw_kw) > 8:
            return (None, "keywords accepts at most 8 semantic tags")
        for item in raw_kw:
            if not isinstance(item, str) or not item.strip():
                return (None, "each keyword must be a non-empty string")
            if len(item.strip()) > 40:
                return (None, "each keyword must be <= 40 characters")
        keywords = sanitize_semantic_tags(raw_kw, max_count=8, max_len=40, drop_noise=True)

    entities_provided = "entities" in args and args["entities"] is not None
    entities: Optional[List[str]] = None
    if entities_provided:
        raw_ent = args["entities"]
        if not isinstance(raw_ent, list):
            return (None, "entities must be an array of strings")
        if len(raw_ent) > 16:
            return (None, "entities accepts at most 16 items")
        for item in raw_ent:
            if not isinstance(item, str) or not item.strip():
                return (None, "each entity must be a non-empty string")
            if len(item.strip()) > 60:
                return (None, "each entity must be <= 60 characters")
        entities = sanitize_semantic_tags(raw_ent, max_count=16, max_len=60, drop_noise=True)

    category: Optional[str] = None
    if "category" in args and args["category"] is not None:
        raw_cat = args["category"]
        if not isinstance(raw_cat, str) or not raw_cat.strip():
            return (None, "category must be a non-empty string")
        if len(raw_cat.strip()) > 40:
            return (None, "category must be <= 40 characters")
        category = raw_cat.strip()

    importance: Optional[float] = None
    if "importance" in args and args["importance"] is not None:
        raw_imp = args["importance"]
        if isinstance(raw_imp, bool) or not isinstance(raw_imp, (int, float)):
            return (None, "importance must be a number between 0 and 1")
        if not (0.0 <= float(raw_imp) <= 1.0):
            return (None, "importance must be between 0 and 1")
        importance = round(float(raw_imp), 4)

    confidence: Optional[float] = None
    if "confidence" in args and args["confidence"] is not None:
        raw_conf = args["confidence"]
        if isinstance(raw_conf, bool) or not isinstance(raw_conf, (int, float)):
            return (None, "confidence must be a number between 0 and 1")
        if not (0.0 <= float(raw_conf) <= 1.0):
            return (None, "confidence must be between 0 and 1")
        confidence = round(float(raw_conf), 4)

    has_structured = any(
        x is not None for x in (keywords, entities, category, importance, confidence)
    )

    return (
        {
            "text": text,
            "space_id": space_id,
            "turn_key": turn_key,
            "operation_id": operation_id,
            "keywords": keywords,
            "entities": entities,
            "category": category,
            "importance": importance,
            "confidence": confidence,
            "has_structured": has_structured,
        },
        None,
    )


def extract_local_fallback_entities_and_tags(
    text: str,
    uie_entities: Optional[Sequence[Dict[str, Any]]] = None,
) -> Tuple[List[str], List[str], str]:
    """Extract clean, high-precision entities & tags WITHOUT Bigram character slicing.

    Returns (keywords, entities, curation_status):
      - Uses UIE-nano entities when available -> curation_status = 'local_auto'
      - Otherwise extracts only explicit named/quoted/tech identifiers (0..5 items)
        and marks curation_status = 'pending_semantic' so the UI clearly signals
        the memory awaits LLM semantic curation.
    """
    redacted, _ = redact_sensitive_text(text)
    entities_raw: List[str] = []
    used_uie = False

    if uie_entities:
        for ent in uie_entities:
            et = str(ent.get("text", "")).strip()
            if et and not is_noise_tag(et):
                entities_raw.append(et)
                used_uie = True

    for pat in (_QUOTED_NAME_RE, _BOOK_OR_QUOTE_RE, _LATIN_TECH_RE, _DRIVE_OR_UNIT_RE):
        for m in pat.finditer(redacted):
            val = m.group(1) if m.lastindex else m.group(0)
            val = re.sub(r"\s+", " ", val).strip()
            if val and not is_noise_tag(val):
                entities_raw.append(val)

    clean_entities = sanitize_semantic_tags(entities_raw, max_count=8, max_len=40, drop_noise=True)
    # Only expose clean extracted entities as fallback keywords (never Bigram slices!)
    clean_keywords = clean_entities[:5]
    status = "local_auto" if used_uie else "pending_semantic"
    return (clean_keywords, clean_entities, status)


def infer_category_from_kind(kind: str, text: str = "") -> str:
    k = (kind or "").lower()
    if k == "decision" or re.search(r"(决定|选用|改为|暂缓|推迟|放弃|取名|叫作|命名为)", text):
        return "项目决策"
    if k == "plan" or re.search(r"(第一版|计划|打算|先做|约定|规范|要求|目录)", text):
        return "项目约定"
    if k == "preference" or re.search(r"(偏好|习惯|喜欢|不喜欢|水温|风格)", text):
        return "长期偏好"
    if k == "experience" or re.search(r"(花了|实付|去了|买了|手冲|餐厅)", text):
        return "重要经历"
    if re.search(r"(完成|上线|已实现|进度|里程碑|通过测试)", text):
        return "项目进展"
    return "其他事实"


def has_negation_or_reversal(text: str) -> bool:
    return bool(_NEGATION_RE.search(text or ""))


def token_overlap_ratio(a: str, b: str) -> float:
    """Fast character-bigram Dice similarity for internal deduplication/coordination only."""
    def _grams(s: str) -> set[str]:
        clean = re.sub(r"\s+", "", s.lower())
        if len(clean) < 2:
            return {clean} if clean else set()
        return {clean[i:i + 2] for i in range(len(clean) - 1)}

    ga, gb = _grams(a), _grams(b)
    if not ga or not gb:
        return 0.0
    return (2.0 * len(ga & gb)) / (len(ga) + len(gb))


_MERGE_CLAUSE_SPLIT_RE = re.compile(
    r"\r?\n+|"
    r"[，,；;。！!？?]+|"
    r"(?:同时|并且|而且|但是|然而|不过|以及|然后|另外)|"
    r"(?<=[\u4e00-\u9fffA-Za-z0-9])并(?=(?:不再|不|停用|禁用|关闭|取消|禁止|放弃|删除|移除|暂停|启用|开启|打开|允许|保留|采用|使用|拒绝|同意))|"
    r"[ \t\f\v]+(?:and|while|whereas)[ \t\f\v]+",
    re.IGNORECASE,
)
_MERGE_FRAME_PREFIX_RE = re.compile(
    r"^(?:(?:咱们|我们|我|用户|团队|项目|大家|系统)[ \t\f\v]*)?"
    r"(?:正式|已|已经|统一|全部|决定|约定|确认|计划|规则|记录|优先|暂时|先)[:：]?[ \t\f\v]*"
)
_MERGE_FILLER_RE = re.compile(
    r"(?:统统|统一|默认|固定|目前|现在|暂时|先做|先|设置为|设置|设定为|设定|设为|设成|放到|放至|保持|维持|继续|仍然|处于|作为|使用|用于|用(?!户)|为|是|在|于|把|将|都|也|了|的|[ \t\f\v]+)+"
)
_MERGE_PUNCT_STRIP_RE = re.compile(r"[:：=、/()（）\[\]【】\"'“”‘’\x01\x02]")
_MERGE_DIRECTION_PAIR_RE = re.compile(
    r"(?:从|由|自).+?(?:改为|改成|切换为|切换成|调整为|调整成|换成|换为|迁移到|迁移至|升级到|升级至|降级到|降级至|替换为|替换成|变为|变成|转到|转至|到|至)"
)
_MERGE_DIRECTION_WORD_RE = re.compile(
    r"(?:改为|改成|切换为|切换成|切换|调整为|调整成|换成|换为|迁移到|迁移至|升级到|升级至|降级到|降级至|替换为|替换成|变为|变成|转到|转至|从|由|自|到|至)"
)
_MERGE_VER_RE = re.compile(r"\bv?(\d+(?:\.\d+)+)\b|\bv(\d+)\b", re.IGNORECASE)
_MERGE_ISO_DATE_RE = re.compile(r"\b(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?\b")
_MERGE_MD_DATE_RE = re.compile(r"(?<!\d)(\d{1,2})月(\d{1,2})[日号]?")
_MERGE_TIME_RE = re.compile(r"\b(\d{1,2}):(\d{2})\b|(\d{1,2})点(?:(\d{1,2})分?)?")
_MERGE_REL_DAY_RE = re.compile(r"(大后天|后天|明天|今天|昨天|前天|本周|上周|下周|这个月|上个月|下个月)")
_MERGE_WEEKDAY_RE = re.compile(r"(?:每周|星期|周)([一二三四五六日天])")
_MERGE_UNIT_NUM_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(TB|GB|MB|KB|ms|分钟|小时|s|Hz|kHz|元|度|磅|公斤|kg|g|cm|mm|m|天|周|个月|年|倍|%|次|个|台|人)",
    re.IGNORECASE,
)
_MERGE_DRIVE_RE = re.compile(r"(?<![A-Za-z])([A-Za-z])\s*盘")
_MERGE_BARE_NUM_RE = re.compile(r"(?<![A-Za-z0-9_.])(\d+(?:\.\d+)?)(?![A-Za-z0-9_.])")
_MERGE_STRONG_ID_RE = re.compile(
    r"\b(?=[A-Za-z0-9._:/-]{2,}\b)(?:[A-Za-z0-9]*[_\-/][A-Za-z0-9._:/-]+|[A-Z]{2,}[A-Z0-9]*|[A-Za-z]+\d+[A-Za-z0-9]*|\d+[A-Za-z]+[A-Za-z0-9]*)\b"
)
_MERGE_ASCII_WORD_RE = re.compile(r"\b[a-z][a-z0-9]{1,24}\b")
_MERGE_IGNORE_ASCII = frozenset({
    "the", "and", "for", "that", "this", "with", "from", "have", "been", "will",
    "not", "but", "are", "was", "were", "you", "your", "they", "them", "its",
    "can", "just", "very", "also", "api", "ok", "id", "vs", "to", "in", "on", "of",
})
_MERGE_NEG_ACTION_RE = re.compile(
    r"(?:不再(?:使用|用|启用|采用|开启|保留|支持|允许)?|"
    r"不(?:使用|用|启用|采用|开启|打开|保留|支持|允许|接受|建议|进行|执行|做|写|读|存|部署|发布|上线|回滚)|"
    r"未(?:启用|采用|开启|允许|进行|执行|部署|发布)|"
    r"勿(?:使用|用|启用|采用|开启|打开|保留|进行|执行)|"
    r"停用|禁用|关闭|取消|拒绝|禁止|放弃|撤回|否决|驳回|删除|移除|暂停|暂缓|推迟|下线|回滚|停止|并非|不是)"
)
_MERGE_POS_ACTION_RE = re.compile(r"(?:启用|开启|打开|允许|保留|采用|使用|支持|接受|同意|通过|上线|恢复)")
_MERGE_ANTONYM_PAIRS: Tuple[Tuple[Tuple[str, ...], Tuple[str, ...]], ...] = (
    (("深色", "暗色"), ("浅色", "亮色")),
    (("横屏",), ("竖屏",)),
    (("串行",), ("并行",)),
    (("同步",), ("异步",)),
    (("升序",), ("降序",)),
    (("只读",), ("读写",)),
    (("公开",), ("私密",)),
)
_CN_DIGIT = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_WEEKDAY_MAP = {"一": "wk1", "二": "wk2", "三": "wk3", "四": "wk4", "五": "wk5", "六": "wk6", "日": "wk7", "天": "wk7"}
_MERGE_CN_NUM_UNIT_RE = re.compile(
    r"(?:第([一二三四五六七八九十两\d]+)(版|阶段|轮|批|排|楼|次|步))|"
    r"(?:方案([一二三四五六七八九十两\d]+))|"
    r"(?:([一二三四五六七八九十百千两]+)(元|度|磅|公斤|秒|分钟|小时|天|周|个月|年|号|版|万|亿|个|台))"
)
_SIZE_MULT = {"kb": 1.0, "mb": 1024.0, "gb": 1024.0 * 1024.0, "tb": 1024.0 * 1024.0 * 1024.0}
_TIME_MULT = {"ms": 1.0, "s": 1000.0, "分钟": 60000.0, "小时": 3600000.0}


def _cn_to_int(s: str) -> Optional[int]:
    if s.isdigit():
        return int(s)
    total = 0
    cur = 0
    unit_map = {"十": 10, "百": 100, "千": 1000}
    for ch in s:
        if ch in _CN_DIGIT:
            cur = _CN_DIGIT[ch]
        elif ch in unit_map:
            total += (cur if cur else 1) * unit_map[ch]
            cur = 0
        else:
            return None
    return total + cur


def _norm_num_str(val: str) -> str:
    try:
        f = float(val)
        return str(int(f)) if f.is_integer() else f"{f:g}"
    except Exception:
        return val


def _strip_clause_framing(clause: str) -> str:
    s = clause.strip()
    for _ in range(4):
        nxt = _MERGE_FRAME_PREFIX_RE.sub("", s, count=1).strip()
        if nxt == s:
            break
        s = nxt
    return s


def _mask_span(buf: List[str], start: int, end: int) -> None:
    for i in range(start, end):
        buf[i] = " "


def _clean_merge_segment(seg: str) -> str:
    s = _MERGE_PUNCT_STRIP_RE.sub("", _MERGE_FILLER_RE.sub("", seg)).strip()
    return s


def _strip_subject_actor_prefix(s: str) -> str:
    """Strip benign leading actor pronouns (用户/我们/我/团队) ONLY for equivalence/conflict comparison."""
    return re.sub(r"^(?:咱们|我们|用户|团队|项目|大家|系统|我)(?=.{2,})", "", (s or "").strip())


def _extract_clause_signature(raw_clause: str) -> Optional[Dict[str, Any]]:
    """Parse one clause into an order-preserving conservative signature.

    All structured spans (versions, dates, times, unit-normalized quantities,
    drives, Chinese numerals, identifiers, ASCII words, bare numbers, polarity
    actions, and symmetric antonym attributes) are replaced in one non-overlapping
    pass with placeholder tokens while preserving their exact source positions.
    Directional/change words are retained outside `_MERGE_FILLER_RE`.
    High-risk clauses (multiple values, multiple actions, mixed polarity,
    multiple attributes, positional `"分别"`, or directional change patterns)
    require exact `ordered_skeleton` equality and fail closed when uncertain.
    """
    collapsed = re.sub(r"[ \t\f\v]+", " ", (raw_clause or "").strip())
    cleaned = _strip_clause_framing(collapsed)
    if not cleaned:
        return None
    low = cleaned.lower()
    buf = list(low)
    orig_buf = list(cleaned) if len(cleaned) == len(low) else list(low)
    vals: List[Tuple[str, str]] = []
    tokens: List[Tuple[int, int, str]] = []

    def _take(start: int, end: int, tok: str, also_orig: bool = False) -> None:
        tokens.append((start, end, tok))
        _mask_span(buf, start, end)
        if also_orig:
            _mask_span(orig_buf, start, end)

    # 1. Versions
    for m in _MERGE_VER_RE.finditer("".join(buf)):
        v = m.group(1) or m.group(2)
        if v:
            vals.append(("ver", v))
            _take(m.start(), m.end(), f"\x01ver:{v}\x02")
    # 2. ISO dates & month-day dates
    for m in _MERGE_ISO_DATE_RE.finditer("".join(buf)):
        dv = f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
        vals.append(("date", dv))
        _take(m.start(), m.end(), f"\x01date:{dv}\x02")
    for m in _MERGE_MD_DATE_RE.finditer("".join(buf)):
        dv = f"{int(m.group(1)):02d}-{int(m.group(2)):02d}"
        vals.append(("date", dv))
        _take(m.start(), m.end(), f"\x01date:{dv}\x02")
    # 3. Times
    for m in _MERGE_TIME_RE.finditer("".join(buf)):
        hh = int(m.group(1) or m.group(3))
        mm = int(m.group(2) or m.group(4) or 0)
        if 0 <= hh <= 24 and 0 <= mm < 60:
            tv = f"{hh:02d}:{mm:02d}"
            vals.append(("time", tv))
            _take(m.start(), m.end(), f"\x01time:{tv}\x02")
    # 4. Unit-bearing quantities (normalized to base unit for size & duration)
    for m in _MERGE_UNIT_NUM_RE.finditer("".join(buf)):
        val_f = float(m.group(1))
        unit = m.group(2).lower()
        if unit in _SIZE_MULT:
            k, nv = "size_kb", _norm_num_str(str(val_f * _SIZE_MULT[unit]))
        elif unit in _TIME_MULT:
            k, nv = "dur_ms", _norm_num_str(str(val_f * _TIME_MULT[unit]))
        else:
            k, nv = unit, _norm_num_str(m.group(1))
        vals.append((k, nv))
        _take(m.start(), m.end(), f"\x01{k}:{nv}\x02")
    # 5. Drive letters (sync masked positions to original-case slice first)
    cur_low = "".join(buf)
    for i, ch in enumerate(cur_low):
        if ch == " " and orig_buf[i] != " ":
            orig_buf[i] = " "
    for m in _MERGE_DRIVE_RE.finditer(cur_low):
        dv = m.group(1).lower()
        vals.append(("drive", dv))
        _take(m.start(), m.end(), f"\x01drive:{dv}\x02", also_orig=True)
    # 6. Chinese numerals with unit/classifier
    for m in _MERGE_CN_NUM_UNIT_RE.finditer("".join(buf)):
        if m.group(1) is not None:
            iv = _cn_to_int(m.group(1))
            if iv is not None:
                k, nv = f"ord_{m.group(2)}", str(iv)
                vals.append((k, nv))
                _take(m.start(), m.end(), f"\x01{k}:{nv}\x02", also_orig=True)
        elif m.group(3) is not None:
            iv = _cn_to_int(m.group(3))
            if iv is not None:
                k, nv = "ord_方案", str(iv)
                vals.append((k, nv))
                _take(m.start(), m.end(), f"\x01{k}:{nv}\x02", also_orig=True)
        elif m.group(4) is not None:
            iv = _cn_to_int(m.group(4))
            if iv is not None:
                k, nv = f"cn_{m.group(5)}", str(iv)
                vals.append((k, nv))
                _take(m.start(), m.end(), f"\x01{k}:{nv}\x02", also_orig=True)
    # 7. Relative days & weekdays
    for m in _MERGE_REL_DAY_RE.finditer("".join(buf)):
        rv = m.group(1)
        vals.append(("rel_day", rv))
        _take(m.start(), m.end(), f"\x01rel_day:{rv}\x02", also_orig=True)
    for m in _MERGE_WEEKDAY_RE.finditer("".join(buf)):
        wk = _CN_WEEKDAY_MAP.get(m.group(1))
        if wk:
            vals.append(("weekday", wk))
            _take(m.start(), m.end(), f"\x01weekday:{wk}\x02", also_orig=True)
    # 8. Strong identifiers (unmasked original case), ASCII words & bare numbers
    for m in _MERGE_STRONG_ID_RE.finditer("".join(orig_buf)):
        iv = m.group(0).lower()
        vals.append(("id", iv))
        _take(m.start(), m.end(), f"\x01id:{iv}\x02", also_orig=True)
    for m in _MERGE_ASCII_WORD_RE.finditer("".join(buf)):
        w = m.group(0)
        if w not in _MERGE_IGNORE_ASCII:
            vals.append(("word", w))
            _take(m.start(), m.end(), f"\x01word:{w}\x02")
        else:
            _mask_span(buf, m.start(), m.end())
    for m in _MERGE_BARE_NUM_RE.finditer("".join(buf)):
        nv = _norm_num_str(m.group(1))
        vals.append(("num", nv))
        _take(m.start(), m.end(), f"\x01num:{nv}\x02")

    # 9. Local polarity & explicit action verbs (mask neg BEFORE pos so "不启用" != "启用")
    neg_hits = 0
    pos_hits = 0
    for m in _MERGE_NEG_ACTION_RE.finditer("".join(buf)):
        neg_hits += 1
        _take(m.start(), m.end(), "\x01NEG\x02")
    for m in _MERGE_POS_ACTION_RE.finditer("".join(buf)):
        pos_hits += 1
        _take(m.start(), m.end(), "\x01POS\x02")
    is_action = (neg_hits + pos_hits) > 0
    if neg_hits > 0 and pos_hits > 0:
        pol = "mixed"
    elif neg_hits > 0:
        pol = "neg"
    else:
        pol = "pos"

    # 10. Symmetric directive attributes bound in-place (preserves order & handles multiple hits)
    attrs: List[Tuple[int, str]] = []
    for p_idx, (side_a, side_b) in enumerate(_MERGE_ANTONYM_PAIRS):
        txt_now = "".join(buf)
        pair_words: Dict[str, str] = {}
        for w in side_a:
            pair_words[w] = "a"
        for w in side_b:
            pair_words[w] = "b"
        if not any(w in txt_now for w in pair_words):
            continue
        pat = re.compile("|".join(re.escape(w) for w in sorted(pair_words, key=len, reverse=True)))
        for m in pat.finditer(txt_now):
            side = pair_words[m.group(0)]
            attrs.append((p_idx, side))
            _take(m.start(), m.end(), f"\x01ATTR{p_idx}:{side}\x02")

    has_direction_pair = bool(_MERGE_DIRECTION_PAIR_RE.search(cleaned))
    has_direction_word = bool(_MERGE_DIRECTION_WORD_RE.search(cleaned))
    has_positional_multi = ("分别" in cleaned) and (len(vals) >= 2)

    if not vals and not is_action and not attrs and not has_direction_pair:
        return None

    # Splice cleaned raw text segments and ordered placeholder tokens without letting
    # filler stripping cross placeholder boundaries.
    tokens.sort(key=lambda it: it[0])
    raw_parts: List[str] = []
    skel_parts: List[str] = []
    pos = 0
    for start, end, tok in tokens:
        seg = _clean_merge_segment("".join(buf[pos:start]))
        raw_parts.append(seg)
        if seg:
            skel_parts.append(seg)
        skel_parts.append(tok)
        pos = end
    tail_seg = _clean_merge_segment("".join(buf[pos:]))
    raw_parts.append(tail_seg)
    if tail_seg:
        skel_parts.append(tail_seg)

    residual = "".join(raw_parts)
    ordered_skeleton = "".join(skel_parts)
    is_high_risk = (
        len(vals) >= 2
        or (neg_hits + pos_hits) >= 2
        or len(attrs) >= 2
        or pol == "mixed"
        or has_direction_pair
        or (has_direction_word and bool(vals or is_action or attrs))
        or has_positional_multi
    )

    return {
        "ordered_skeleton": ordered_skeleton,
        "residual": residual,
        "pol": pol,
        "attrs": tuple(sorted(attrs)),
        "vals": tuple(sorted(vals)),
        "is_action": is_action,
        "is_high_risk": is_high_risk,
    }


@lru_cache(maxsize=256)
def _extract_merge_clauses(text: str) -> Tuple[Dict[str, Any], ...]:
    raw = (text or "").strip()
    if not raw:
        return ()
    out: List[Dict[str, Any]] = []
    for piece in _MERGE_CLAUSE_SPLIT_RE.split(raw):
        sig = _extract_clause_signature(piece)
        if sig is not None:
            out.append(sig)
        else:
            norm_p = _clean_merge_segment(_normalize_exact_fact_text(piece).lower())
            if norm_p:
                out.append({
                    "ordered_skeleton": norm_p,
                    "residual": norm_p,
                    "pol": "none",
                    "attrs": (),
                    "vals": (),
                    "is_action": False,
                    "is_high_risk": True,
                })
    return tuple(out)


def compute_content_hash(text: str) -> str:
    """Deterministic SHA-256 fingerprint of redacted text preserving word order and negation."""
    import hashlib
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _normalize_exact_fact_text(text: str) -> str:
    """Strip outer whitespace, framing prefix, and trailing sentence punctuation only."""
    collapsed = re.sub(r"[ \t\f\v]+", " ", (text or "").strip())
    stripped = _strip_clause_framing(collapsed)
    return stripped.rstrip("。！？!?；;., ").strip()


def _split_conflict_tokens(text: str) -> List[str]:
    """Extract content-bearing token units (CJK 2-grams, ASCII/digits) after framing strip."""
    norm = _normalize_exact_fact_text(text).lower()
    norm = re.sub(r"(?:改为|改成|切换为|切换成|调整为|调整成|负责|设为|设成|设置|使用|用于|把|将|从|由|自|到|至|的|了|是|为|在|于|和|与|或|并|也|都|统一|全部|决定|约定|确认|计划|规则)", " ", norm)
    tokens: List[str] = []
    for chunk in re.split(r"[\s,，。；;！!？?:：/()（）\[\]【】\"'“”‘’]+", norm):
        c = chunk.strip()
        if not c:
            continue
        if len(c) <= 2 or re.fullmatch(r"[a-z0-9._-]+", c):
            tokens.append(c)
        else:
            for i in range(len(c) - 1):
                tokens.append(c[i:i + 2])
    return tokens


def _has_same_bag_different_order(text_a: str, text_b: str) -> bool:
    """Detect swapped compound assignments where identical tokens appear in different positions."""
    def _pieces(t: str) -> List[str]:
        s = _normalize_exact_fact_text(t)
        parts = [p.strip() for p in re.split(r"[\r\n,，。；;！!？?\s]+", s) if p.strip()]
        return parts

    pa = _pieces(text_a)
    pb = _pieces(text_b)
    if len(pa) < 2 or len(pb) < 2:
        return False
    # Exact multiset reorder of simple punctuation-free pieces is only possible if
    # the pieces themselves are identical; otherwise compare sub-word character multisets.
    from collections import Counter as _Counter
    if _Counter(pa) == _Counter(pb):
        return False
    # Strip framing and punctuation: if the exact same character multiset appears in a
    # different order (e.g. swapped subjects/assignments across spaces), it is a conflict.
    sa = re.sub(r"[\s,，。；;！!？?:：]+", "", _normalize_exact_fact_text(text_a))
    sb = re.sub(r"[\s,，。；;！!？?:：]+", "", _normalize_exact_fact_text(text_b))
    if sa and sb and sa != sb and _Counter(sa) == _Counter(sb):
        return True
    return False


_EQUIV_VERB_NORM_PATTERNS: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"写入"), "写"),
    (re.compile(r"读取"), "读"),
    (re.compile(r"存储|存放"), "存"),
    (re.compile(r"启动"), "启"),
    (re.compile(r"停止"), "停"),
)
_EQUIV_COND_GUARD_RE = re.compile(r"(?:仅|只|除非|如果|若|否则|除了|不|未|勿|禁止|拒绝|取消|暂缓|推迟|从|由|自|到|至|\d)")
_EXCLUSIVE_SLOT_RE = re.compile(r"(?:设置为|设定为|设为|设成|改为|改成|切换为|切换成|调整为|调整成|换成|换为|负责|担任|主管|上限|下限|端口|温度|预算|路径|目录|地址|版本)")
_MODIFIER_PREFIX_WORDS = ("外置", "外部", "内置", "内部", "旧版", "新版", "当前", "默认", "临时")


def _canon_equiv_residual(res: str) -> str:
    s = (res or "").strip()
    for pat, repl in _EQUIV_VERB_NORM_PATTERNS:
        s = pat.sub(repl, s)
    # Strip trailing particle "了" and standalone transition "改为/改成" ONLY when no 'from/to' pair exists
    s = s.rstrip("了")
    return s


def _clauses_equiv_paraphrase(sa: Dict[str, Any], sb: Dict[str, Any]) -> bool:
    """Conservative domain-agnostic single-clause equivalence check.

    Requires identical polarity, values, attributes, action flag, zero directional
    from->to pairs, and either identical normalized residuals or a clean core-object
    containment with at most a short benign modifier prefix.
    """
    if sa["pol"] != sb["pol"] or sa["attrs"] != sb["attrs"] or sa["vals"] != sb["vals"] or sa["is_action"] != sb["is_action"]:
        return False
    # Strip leading actor pronoun ONLY from residual/skeleton comparison if safe
    ra = _strip_subject_actor_prefix(_canon_equiv_residual(sa["residual"]))
    rb = _strip_subject_actor_prefix(_canon_equiv_residual(sb["residual"]))
    if ra == rb:
        return True
    # Allow stripping a transition word (改为/改成/设为) only if neither clause has values/from-to/negation
    if not sa["vals"] and sa["pol"] in ("pos", "none") and "从" not in ra and "从" not in rb and "到" not in ra and "到" not in rb:
        ra_s = re.sub(r"(?:改为|改成|改|设为|设成|变为|变成)", "", ra)
        rb_s = re.sub(r"(?:改为|改成|改|设为|设成|变为|变成)", "", rb)
        if ra_s and ra_s == rb_s:
            return True
    # Core object containment for identical-polarity clauses without extra conditions/digits
    if sa["pol"] in ("neg", "pos") and not sa["vals"] and not sa["attrs"] and ra and rb:
        short, long = (ra, rb) if len(ra) <= len(rb) else (rb, ra)
        if len(short) >= 4 and long.endswith(short):
            prefix = long[: len(long) - len(short)]
            if len(prefix) <= 3 and not _EQUIV_COND_GUARD_RE.search(prefix) and prefix in _MODIFIER_PREFIX_WORDS:
                return True
    return False


def _has_exclusive_value_slot_conflict(a: str, b: str) -> bool:
    """Detect conflicting mutually-exclusive slot assignments on the same subject.

    Handles both single-slot changes (e.g. port 3000 vs 8000) and compound space-separated
    decisions where one slot changed (e.g. '甲仓改为冷藏 乙仓改为常温' vs '甲仓改为冷冻 乙仓改为常温').
    """
    def _extract_slots(text: str) -> Dict[str, str]:
        slots: Dict[str, str] = {}
        norm = _normalize_exact_fact_text(text)
        # Split on punctuation, newlines, OR whitespace when whitespace separates independent clauses
        parts = [p.strip() for p in re.split(r"[\r\n,，。；;！!？?\s]+", norm) if p.strip()]
        for p in parts:
            m = re.match(
                r"^(.{1,12}?)(?:设置为|设定为|改为|改成|切换为|切换成|调整为|调整成|设为|设成|换成|换为|负责|担任|主管|为|是)(.{1,16})$",
                p,
            )
            if not m:
                continue
            subj = re.sub(r"^(?:把|将|统一|全部|默认)", "", m.group(1)).strip()
            val = m.group(2).strip()
            if subj and val and subj not in ("项目", "系统", "我们", "咱们"):
                slots[subj] = val
        return slots

    sa = _extract_slots(a)
    sb = _extract_slots(b)
    if not sa or not sb:
        return False
    for subj in set(sa) & set(sb):
        va, vb = sa[subj], sb[subj]
        if va != vb:
            return True
    return False


def has_merge_semantic_conflict(text_a: str, text_b: str) -> bool:
    """Conservatively detect whether two statements are NOT proven semantically equivalent.

    Fail-closed merge guard: returns False ONLY when equivalence is positively proven:
      1. Exact normalized equality (after framing prefix & trailing punctuation strip), OR
      2. Exact order-preserving structured clause-signature multiset match, OR
      3. Conservative clause-by-clause paraphrase match with identical clause count,
         polarity, values, attributes, and action flags.
    """
    raw_a = (text_a or "").strip()
    raw_b = (text_b or "").strip()
    if raw_a == raw_b:
        return False

    ca = _extract_merge_clauses(raw_a)
    cb = _extract_merge_clauses(raw_b)

    if not ca and not cb:
        return _normalize_exact_fact_text(raw_a).lower() != _normalize_exact_fact_text(raw_b).lower()
    if len(ca) != len(cb):
        return True

    # Global value multiset equality catches any add/drop/replacement in O(K log K).
    from collections import Counter as _Counter
    va = _Counter(v for c in ca for v in c["vals"])
    vb = _Counter(v for c in cb for v in c["vals"])
    if va != vb:
        return True

    # Primary exact order-preserving clause-binding multiset match
    skels_a = sorted(c["ordered_skeleton"] for c in ca)
    skels_b = sorted(c["ordered_skeleton"] for c in cb)
    if skels_a == skels_b:
        return False

    # High-risk multi-value / directional / mixed-polarity clauses fail closed unless exact ordered skeletons match
    def _is_true_high_risk(c: Dict[str, Any]) -> bool:
        if not c["is_high_risk"]:
            return False
        # Plain value-free, attr-free, non-directional single-phrase clause (pol='none')
        # can participate in conservative 1-to-1 paraphrase check below.
        if c["pol"] == "none" and not c["vals"] and not c["attrs"] and not c["is_action"] and "从" not in c["residual"] and "到" not in c["residual"] and "分别" not in c["residual"]:
            return False
        return True

    if any(_is_true_high_risk(c) for c in ca) or any(_is_true_high_risk(c) for c in cb):
        return True

    # Single-clause or parallel multi-clause conservative paraphrase match (same clause count,
    # no high-risk clauses, identical polarity/values/attrs/action flags).
    if len(ca) == 1:
        sa, sb = ca[0], cb[0]
        if _clauses_equiv_paraphrase(sa, sb):
            return False
        return True

    # Multi-clause parallel check (all pairs must match cleanly under some order, greedy 1-to-1)
    if len(ca) <= 4:
        used_b: set[int] = set()
        for sa in ca:
            matched_idx = None
            for j, sb in enumerate(cb):
                if j in used_b:
                    continue
                if sa["ordered_skeleton"] == sb["ordered_skeleton"] or _clauses_equiv_paraphrase(sa, sb):
                    matched_idx = j
                    break
            if matched_idx is None:
                return True
            used_b.add(matched_idx)
        return False

    return True


def can_prove_merge_equivalence(text_a: str, text_b: str) -> bool:
    """Return True iff text_a and text_b are positively proven to assert the same fact(s)."""
    return not has_merge_semantic_conflict(text_a, text_b)


_SUBJECT_SPLIT_RE = re.compile(
    r"(?:设置为|设定为|改为|改成|切换为|切换成|调整为|调整成|设为|设成|负责|替换为|替换成|迁移到|迁移至|升级到|升级至|降级到|降级至|用于|使用|用|为|是|=|:|：)"
)
_UNIT_VAL_TOKEN_RE = re.compile(
    r"^\d+(?:\.\d+)?(?:tb|gb|mb|kb|ms|hz|khz|kg|cm|mm|s|g|m|v)?$",
    re.IGNORECASE,
)


@lru_cache(maxsize=256)
def _extract_subject_identifiers(text: str) -> frozenset[str]:
    """Extract non-unit identifier tokens appearing in the subject clause (before assignment verb)."""
    norm = _normalize_exact_fact_text(text)
    if not norm:
        return frozenset()
    parts = _SUBJECT_SPLIT_RE.split(norm, maxsplit=1)
    if len(parts) < 2:
        return frozenset()
    subj = parts[0].strip()
    if not subj:
        return frozenset()
    ids: set[str] = set()
    for m in re.finditer(r"[A-Za-z][A-Za-z0-9_.:-]*\d+[A-Za-z0-9_.:-]*|\b[A-Za-z]{2,}\d*\b|\b\d+[A-Za-z]+\b", subj):
        tok = m.group(0).lower()
        if tok in _MERGE_IGNORE_ASCII or _UNIT_VAL_TOKEN_RE.fullmatch(tok):
            continue
        ids.add(tok)
    return frozenset(ids)


def assess_memory_relation(
    text_a: str,
    entities_a: Optional[Sequence[str]],
    text_b: str,
    entities_b: Optional[Sequence[str]],
    *,
    keywords_a: Optional[Sequence[str]] = None,
    keywords_b: Optional[Sequence[str]] = None,
) -> Tuple[str, str]:
    """Classify first. Explicitly distinct settings may veto a conflict, never prove identity."""
    relation, reason = _assess_statements(
        text_a, entities_a, text_b, entities_b, keywords_a=keywords_a, keywords_b=keywords_b)
    if relation == "conflict":
        from .memory_relation_guard import disjoint_scope_reason
        scope = disjoint_scope_reason(
            text_a, entities_a, text_b, entities_b,
            keywords_a=keywords_a, keywords_b=keywords_b, reason=reason)
        if scope == "distinct_explicit_projects":
            return "unrelated", scope
        if scope == "separate_explicit_clients":
            return "complement", scope
    return relation, reason


def _assess_statements(
    text_a: str,
    entities_a: Optional[Sequence[str]],
    text_b: str,
    entities_b: Optional[Sequence[str]],
    *,
    keywords_a: Optional[Sequence[str]] = None,
    keywords_b: Optional[Sequence[str]] = None,
) -> Tuple[str, str]:
    """Classify the relationship between two statements into 4+1 principled relations.

    Returns (relation, reason) where relation is one of:
      - 'equivalent': positively proven same fact(s); safe to merge evidence & tags
      - 'conflict':   concrete contradiction on same object/condition (swapped bindings,
                      mutually exclusive slot assignment, changed structured value,
                      opposite polarity, or antonym attribute); keep both pending_confirm
      - 'complement': compatible non-overlapping facts/tasks on same topic/time; keep both active
      - 'uncertain':  neither proven equivalent nor proven contradictory; keep both active
      - 'unrelated':  distinct subjects or insufficient topic overlap; keep both active
    """
    a = (text_a or "").strip()
    b = (text_b or "").strip()
    if not a or not b:
        return ("unrelated", "empty_text")

    if can_prove_merge_equivalence(a, b):
        return ("equivalent", "proven_equivalent")

    # 1. Exact character/token multiset permutation (swapped assignments / reversed direction)
    if _has_same_bag_different_order(a, b):
        return ("conflict", "swapped_binding_or_order")

    # Fast subject-identifier guard: distinct named subjects (e.g. service S0 vs S1,
    # module W0 vs W1) are separate facts, NOT a conflict, even with identical templates.
    sids_a = _extract_subject_identifiers(a)
    sids_b = _extract_subject_identifiers(b)
    if sids_a and sids_b and not (sids_a & sids_b):
        from .memory_shared_subject import shared_subject_conflict
        if shared_subject_conflict(
                a, entities_a, b, entities_b, keywords_a=keywords_a, keywords_b=keywords_b,
                reason="distinct_subject_identifiers"):
            return ("conflict", "shared_exclusive_setting")
        return ("unrelated", "distinct_subject_identifiers")

    # 2. Mutually exclusive subject-slot assignment (e.g., 甲仓改为冷藏 vs 甲仓改为冷冻;
    #    服务端口设为 3000 vs 服务端口设为 8000; 甲组负责采购 vs 甲组负责验收)
    if _has_exclusive_value_slot_conflict(a, b):
        return ("conflict", "mutually_exclusive_assignment")

    # 3. Structured clause contradiction check (same subject residual with opposite
    #    polarity, antonym attribute, reversed values, or changed structured value)
    ca = _extract_merge_clauses(a)
    cb = _extract_merge_clauses(b)
    from collections import Counter as _Counter
    if ca and cb:
        va = _Counter(v for c in ca for v in c["vals"])
        vb = _Counter(v for c in cb for v in c["vals"])
        # Same global values in different order on same subject (e.g. 3000->8999 vs 8999->3000).
        # Requires >= 2 values AND identical normalized subject residual so two distinct
        # environments sharing one port (e.g. 生产环境 8800 vs 测试环境 8800) never false-conflict!
        if va and va == vb and sum(va.values()) >= 2:
            res_a = _strip_subject_actor_prefix("".join(c["residual"] for c in ca))
            res_b = _strip_subject_actor_prefix("".join(c["residual"] for c in cb))
            if res_a and res_b and res_a == res_b:
                return ("conflict", "reversed_or_swapped_values")
        for sa in ca:
            ra = _strip_subject_actor_prefix(sa["residual"])
            for sb in cb:
                rb = _strip_subject_actor_prefix(sb["residual"])
                if not ra or not rb:
                    continue
                same_subj = (ra == rb) or (min(len(ra), len(rb)) >= 2 and (ra in rb or rb in ra))
                if not same_subj:
                    continue
                # Opposite polarity on same object (e.g., 开启 vs 关闭, 不再使用 vs 继续使用)
                if sa["pol"] != sb["pol"] and sa["pol"] in ("pos", "neg") and sb["pol"] in ("pos", "neg"):
                    return ("conflict", "opposite_polarity")
                # Antonym attribute flip on same object (e.g., 深色 vs 浅色, 同步 vs 异步)
                if sa["attrs"] and sb["attrs"] and sa["attrs"] != sb["attrs"]:
                    pa_keys = {k for k, _ in sa["attrs"]}
                    pb_keys = {k for k, _ in sb["attrs"]}
                    if pa_keys & pb_keys:
                        return ("conflict", "antonym_attribute_conflict")
                # Conflicting numeric/unit/version/date value on same exclusive subject
                if sa["vals"] and sb["vals"] and sa["vals"] != sb["vals"]:
                    ka = {k for k, _ in sa["vals"]}
                    kb = {k for k, _ in sb["vals"]}
                    if ka & kb:
                        # Different weekday tasks (e.g. 周三代码评审 vs 周三性能测试) share ONLY weekday/rel_day
                        # and do NOT have conflicting numeric/unit values — treat as complement!
                        if (ka & kb) - {"weekday", "rel_day"}:
                            return ("conflict", "conflicting_value_same_subject")

    # 4. Distinguish complement (same topic/time, different non-exclusive action) vs uncertain vs unrelated
    #    High bigram overlap ALONE never marks conflict!
    ta = set(_split_conflict_tokens(a))
    tb = set(_split_conflict_tokens(b))
    dice = (2.0 * len(ta & tb)) / (len(ta) + len(tb)) if (ta and tb) else 0.0
    ea = {str(e).lower() for e in (entities_a or []) if isinstance(e, str) and not is_noise_tag(e)}
    eb = {str(e).lower() for e in (entities_b or []) if isinstance(e, str) and not is_noise_tag(e)}
    if dice >= 0.40 or (ea & eb):
        # Same polarity, no exclusive slot conflict, no value/antonym contradiction -> compatible complement or uncertain
        has_excl = bool(_EXCLUSIVE_SLOT_RE.search(a)) and bool(_EXCLUSIVE_SLOT_RE.search(b))
        if not has_excl:
            return ("complement", "compatible_same_topic")
        return ("uncertain", "unproven_equivalence_no_contradiction")

    return ("unrelated", "distinct_subjects")


def detect_duplicate_or_conflict(
    summary: str,
    entities: Sequence[str],
    keywords: Sequence[str],
    existing_memories: Sequence[Dict[str, Any]],
    exclude_memory_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Compare a candidate memory against existing memories to flag duplicate or conflict."""
    ent_set = {e.lower() for e in entities if not is_noise_tag(e)}
    kw_set = {k.lower() for k in keywords if not is_noise_tag(k)}
    cand_neg = has_negation_or_reversal(summary)
    duplicates: List[Dict[str, Any]] = []
    conflicts: List[Dict[str, Any]] = []

    for m in existing_memories:
        mid = m.get("memory_id")
        if mid == exclude_memory_id or m.get("status") in ("deleted", "superseded"):
            continue
        other_text = f"{m.get('summary', '')} {m.get('verbatim_quote', '')}"
        sim = token_overlap_ratio(summary, m.get("summary", "") or m.get("verbatim_quote", ""))
        other_ents = {str(e).lower() for e in (m.get("entities") or []) if not is_noise_tag(str(e))}
        other_kws = {str(k).lower() for k in (m.get("keywords") or []) if not is_noise_tag(str(k))}
        shared_ents = sorted(ent_set & other_ents)
        shared_kws = sorted(kw_set & other_kws)

        if sim >= 0.72:
            duplicates.append({
                "memory_id": mid,
                "summary": m.get("summary", ""),
                "similarity": round(sim, 3),
            })
        elif (shared_ents or len(shared_kws) >= 2) and (cand_neg != has_negation_or_reversal(other_text) or sim >= 0.35):
            if cand_neg or has_negation_or_reversal(other_text):
                conflicts.append({
                    "memory_id": mid,
                    "summary": m.get("summary", ""),
                    "shared_entities": shared_ents,
                    "shared_keywords": shared_kws,
                    "reason": "检测到同主题下的否定/变更或决策调整，建议核对是否修订旧记忆。",
                })

    return {"duplicates": duplicates[:3], "conflicts": conflicts[:3]}
