"""Semantic Memory Validation, Tag Hygiene, and Fallback Entity Helpers for EDCA Desktop v0.9.

Separates low-level lexical Bigram retrieval (tokenizer.py) from user-facing
semantic tags, entities, categories, and curation provenance.
"""

from __future__ import annotations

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
