"""Preserve a verified answer in K=2 for tightly scoped current questions.

Call after ordinary visibility, temporal and scope selection. Return input objects
only. Existing conflict expansion, budget checks and delivery checks stay in charge.
"""
from datetime import timedelta
from operator import attrgetter, itemgetter
import re
import time

from .memory_clock import safe_parse_dt
from .memory_fusion_math import _FIELDS, _FIELDS_ALIAS, _OVERLAPPING, _coherent, _slot, _FIELD_OP
from .privacy import sanitize_for_agent_boundary

_QUERY_PREFIX = re.compile(r"(?:(?:请问|请|帮我|查查|查询|告诉我|我想知道|关于)\s*){0,3}[《「“]?")
_CLAIM_PREFIX = re.compile(r"(?:我(?:一直)?(?:喜欢|偏好|习惯))?[《「“]?")
_LINK = re.compile(r"[》」”]?(?:项目|工程|系统|模块)?(?:默认|正式约定|已确认|当前)?的?")
_QUESTION = re.compile(
    r"(?:(?:的|具体|通常|常规|默认|正式|固定|约定|确认|已经|设置|采用|使用|选择|"
    r"选定|统一|到底|应该|设为|是|为|用|选|[，,])\s*){0,6}"
    r"(?:什么|多少|哪一种|(?:如何|怎么)(?:设置|选|选择|配置|设定))"
    r"[？?。]?")
_VALUE = re.compile(
    r"^[，,\s]*(?:默认|常规设置|已经|约定|通常|正式|确定|已|统一){0,3}"
    r"(?:使用|采用|固定为|统一为|设置为|设为|选定|定为|用|为|是|选)([\w+.\- /]{1,24})")
_DOUBT = re.compile(r"不|未|无效|仅|只|例外|过期|旧|修改|另|后来|改|变|撤|暂|试|待|换|废|如果|"
                    r"每|之前|条件|之后|但|曾|截止|假设|建议|准备|拟|说过|考虑|版本|分支|"
                    r"可能|应该|似乎|据说|大概|听说|好像|或|计划|假如|传闻|询问|吗|么|未定|作废|"
                    r"同事|客户|朋友|助手|别人|测试|演示|样例|示例|示意|选项|备选|取决于|"
                    r"\b(?:old|except|not|only|trial|until|if|version)\b", re.I)
_ECHO = re.compile(r"[？?。，,\s]*(?:(?:我|我们)?(?:还在|正在|还得|尚未|还没|需要|先|也想|没有)"
                   r"(?:核实|查|查到|查一下|核对|问|问人|确认|知道|确定|看看))?[。？?！!\s]*")
_CALENDAR = re.compile(r"每|年|月|季|周|日|学期|春|夏|秋|冬|下回|星期|礼拜|定期|持续|长期|续期|"
                       r"轮流|周期|循环|天[后内]|截止|重复|\d{1,4}[-:/]\d")
_DRAFT = re.compile(r"拟定|初步|打算|暂定|待定|考虑|准备|计划|候选")


def _get(o, key):
    return o.get(key) if isinstance(o, dict) else getattr(o, key, None)


def _original(o):
    get = o.get if isinstance(o, dict) else lambda key: getattr(o, key, None)
    body = get("verbatim_quote")
    c = get("curation")
    if (not isinstance(body, str) or not body or len(body) > 180 or body != get("summary")
            or get("status") != "active" or c or isinstance(c, dict) or get("curated")
            or not get("source_agent") or get("speaker") not in ("user", "assistant")
            or get("valid_to") or get("pinned") or get("supersedes_id") or get("pending_before_revision")):
        return ""
    return body


def _confirmed(o):
    c = _get(o, "confidence")
    return (_get(o, "speaker") == "user" and _get(o, "curation_status") == "user_confirmed"
            and _get(o, "category") in ("项目约定", "项目决策", "长期偏好")
            and _get(o, "kind") in ("fact", "decision", "preference", "rule")
            and _get(o, "modality") in ("actual", "current")
            and (c is None or isinstance(c, (int, float)) and not isinstance(c, bool) and 0.75 <= c <= 1))


def _anchors(o, query):
    labels = [v for v in (_get(o, "keywords") or ()) if isinstance(v, str) and 2 <= len(v) <= 48 and v in query]
    return {(s, f) for s in (_get(o, "entities") or ()) if isinstance(s, str) and 2 <= len(s) <= 48 and s in query
            for f in labels if f not in s and s not in f}


def _tail(text, s, f, lead):
    if text.count(s) != 1 or text.count(f) != 1 or text.index(s) >= text.index(f):
        return ""
    prefix, rest = text.split(s)
    if f not in rest:  # overlapping subject / field
        return ""
    link, tail = rest.split(f)
    return tail if lead.fullmatch(prefix) and _LINK.fullmatch(link) else ""


_VALUE_TOKEN = re.compile(r"(?:[A-Za-z0-9][A-Za-z0-9+#._-]{0,23}|[\u4e00-\u9fff]{1,4})")
_QUALIFIED = re.compile(
    r"临|限|候选|参考|除|日|月|年|期限|每|给|供|或|与|可|另|原先|测试|草稿|待定|过渡|本次|本地|"
    r"访客|对方|别人|外包|同事|员工|其他|建议|预留|有效|期满|没|取消|推测|估计|大约|否决|猜|尚|难说|"
    r"不详|未知|以后|下次|确认中|未定|停用中|待|搁置|商议|拟|如何|什么|测试中|疑似|考虑|或许|还在|也许|"
    r"再议|弃用|舍弃|放弃|暂停|商量|作罢|另议|"
    r"^(?:tbd|todo|pending|unknown|temp|candidate|draft|trial|old|tba|maybe|wip|obsolete|"
    r"invalid|cancelled|rejected|deprecated|unset)(?:$|[._-])", re.I)


# A reference or operational state does not supply a literal metric or format.
_POINTER = re.compile(r"^(?:参?见|看|同|参照|照|按)(?:上|下|原|前|文|附件|说明|图|表|惯例)")
_STATUS = re.compile(r"已?(?:[启禁停]用|开启|关闭|关停|[上下][线架])")
_SCOPE = re.compile(r"(?:[全各多单双跨两]端|全平台|全局)(?:通用|共用|一致)?")
_SETTING = re.compile(r"(?:开关|权限|状态|控制|模式|策略|规则|范围|方案|参数)$")
_IDENTITY = re.compile(r"(?:名称|标识|代号|名)$")


def _assignment(head, s, f):
    value = _VALUE.fullmatch(_tail(head, s, f, _CLAIM_PREFIX))
    if not value or not _VALUE_TOKEN.fullmatch(value[1]):
        return False
    v = value[1]
    if _POINTER.search(v) or _DOUBT.search(v) or _QUALIFIED.search(v):
        return False
    # A state or platform scope may answer a settings question but
    # does not establish an identifier. "Legacy" can be a name or mode.
    if _STATUS.fullmatch(v) or _SCOPE.fullmatch(v):
        return bool(_SETTING.search(f))
    if v.lower() == "legacy":
        return bool(_SETTING.search(f) or _IDENTITY.search(f))
    return True


# A competing setting need not repeat both names in the original fragment.
_RETRACT = re.compile(
    r"撤回|撤销|作废|废除|废止|废弃|弃用|失效|停用|禁用|取消|更正|纠正|订正|修正|推翻|作罢|"
    r"不用|不再|不要再|改[为成用回选到]|换[为成用到]|变更[为成到]|调(?:整)?[为成到]|替换[为成]")
_CHANGE = re.compile(_RETRACT.pattern + r"|变更|替代|替换")
_VALUE_LINE = re.compile(r"[,，:：=是为用选]\s*[\w+#.\-]{1,24}[。！!]?\s*$")


def _unscoped_edit(body, summary, fields):
    """A revocation may omit the field. Use this only to veto promotion."""
    for text in (body, summary if body != summary else ""):
        if not text or not _RETRACT.search(text):
            continue
        # An exact setting of another known field is separable. Do not infer
        # the field of a bare cancellation, a new value or a compound edit.
        slot = _slot(text.removesuffix("。"))
        if not slot or slot[2] != "change" or _RETRACT.search(slot[0]) or _RETRACT.search(slot[3]):
            return True
        field = _FIELDS_ALIAS.get(slot[1], slot[1])
        if field in fields or any(field in group and not group.isdisjoint(fields) for group in _OVERLAPPING):
            return True
    return False


def _other_claim(o, body, s, f):
    body = body if isinstance(body, str) else ""
    summary = _get(o, "summary")
    summary = summary if isinstance(summary, str) and summary != body else ""
    names = _get(o, "entities") or ()
    named = s in body or s in summary
    alt = s[:-2] if s.endswith("项目") and len(s) >= 4 else s + "项目"
    if not named and s not in names:
        labels = _get(o, "keywords") or ()
        if s not in labels and alt not in labels and alt not in names and alt not in body and alt not in summary:
            return False
    stated = f in body or f in summary
    if not stated and f not in (_get(o, "keywords") or ()):
        return _unscoped_edit(body, summary, (_FIELDS_ALIAS.get(f, f),))
    if (named and stated) or len(body) > 180 or len(summary) > 180:
        return True
    if not named and stated and any(
            isinstance(e, str) and 2 <= len(e) <= 48 and e not in (s, alt) and
            (_tail(body, e, f, _CLAIM_PREFIX) or _tail(summary, e, f, _CLAIM_PREFIX)) for e in names):
        return False
    confirmed = _get(o, "speaker") == "user" and _get(o, "curation_status") == "user_confirmed"
    if (named or stated or confirmed) and (_CHANGE.search(body) or _CHANGE.search(summary)):
        return True
    if confirmed and not (named or stated):  # project and field supplied only by metadata
        return bool(_VALUE.fullmatch(body.removesuffix("。")) or _VALUE.fullmatch(summary.removesuffix("。")))
    return bool(confirmed and (_VALUE_LINE.search(body) or _VALUE_LINE.search(summary)))


# Use the same fields and non-independent pairs as the fusion assessor.
_FIELD = r"(" + "|".join(_FIELDS) + ")"
_PROJECT = r"([\w.\-]{2,32})项目"
_PAIR_REQUEST = re.compile(
    r"(?:请问|请|帮我查一下|告诉我)?(?:" +
    _PROJECT + r"(?:的|[,，:：])?" + _FIELD +
    r"(?:和|与|及|以及|、|(?:怎么|如何)(?:设置?|配置)[?？])" + _FIELD +
    r"(?:各?(?:是多少|是什么|(?:怎么|如何)(?:设置?|配置))|呢|[,，]?两项都要)?|" +
    _FIELD + r"(?:先)?(?:告诉我|说一下)[,，]再(?:把|说)?" +
    _PROJECT + r"的?" + _FIELD + r"(?:也)?(?:补上|说一下|告诉我))"
    r"[。?？]?")


def _pair(query, candidates, top, origin, score, lexical, conflicted, budget, deadline):
    """Recover source rows only when a real lineage fold loses a requested field."""
    request = _PAIR_REQUEST.fullmatch(query)
    if not request or query.count("项目") != 1:
        return top
    s, a, b, left, project, right = request.groups()
    s = s or project
    fields = (a or left, b or right)
    names = {s, s + "项目"}
    canonical = {_FIELDS_ALIAS.get(f, f) for f in fields}
    if len(canonical) != 2 or any(canonical <= others for others in _OVERLAPPING):
        return top

    def overlay(item, row):
        return item.get("_overlay") if isinstance(item, dict) else getattr(row, "overlay", None)

    lineage = []
    for item in top:
        row = origin(item)
        view = overlay(item, row)
        if (conflicted(item) or _get(row, "pinned") or _get(row, "status") != "active"
                or (view and (not view.auto or view.collapse))):
            return top
        lineage.append(set(view.sources if view else (_get(row, "memory_id"),)))
    if lineage[0].isdisjoint(lineage[1]):
        return top
    # An already sufficient first result remains untouched, including any
    # evidence the broader caller might have chosen to retain.
    first = origin(top[0])
    covered = {m[1] for m in _FIELD_OP.finditer(_get(first, "summary") or "")}
    if len(covered.intersection(fields)) != 1:
        return top
    # An alias, overlapping field, second value or ambiguous mention can veto
    # but cannot supply a missing field. Never look beyond the permitted rows.
    nearby = set(canonical)
    for group in _OVERLAPPING:
        if canonical & group:
            nearby.update(group)
    nearby.update(k for k, f in _FIELDS_ALIAS.items() if f in nearby)
    basis = lineage[0] | lineage[1]
    space = _get(first, "space_id")
    get = itemgetter if isinstance(first, dict) else attrgetter
    read = get("space_id", "memory_id", "keywords", "entities", "verbatim_quote", "summary")
    mention = re.compile("|".join(sorted(nearby))).search
    slots, winners, metadata, claims = {}, {}, [], []
    for i, item in enumerate(candidates):
        if deadline and not i % 128 and time.perf_counter() >= deadline - .008:
            return top
        row = origin(item)
        try:
            where, mid, labels, entities, text, summary = read(row)
        except (KeyError, AttributeError, TypeError):
            return top
        if where != space or not isinstance(text, str) or not isinstance(summary, str):
            return top
        labels, entities = labels or (), entities or ()
        declared = not names.isdisjoint(entities) or not names.isdisjoint(labels)
        if mid not in basis and not declared and s not in text and s not in summary:
            continue
        if conflicted(item) or _get(row, "pinned"):
            return top
        view = overlay(item, row)
        if view:
            if not view.auto or view.collapse:
                return top
            continue
        if (mid not in basis and nearby.isdisjoint(labels) and not mention(text)
                and (text == summary or not mention(summary))):
            if _unscoped_edit(text, summary, nearby):
                return top
            continue
        if not declared or not _original(row) or not _confirmed(row) or _get(row, "confidence") not in (None, 1):
            return top
        slot = _slot(text.removesuffix("。"))
        if not slot or slot[0] not in names or slot[1] not in labels:
            return top
        f = slot[1]
        metadata.append({"keywords": labels, "entities": entities})
        claims.append(slot)
        if mid in basis:
            slots[mid] = f
        if f not in fields:
            if f in nearby or any(k in labels or k in text for k in fields):
                return top
            continue
        if (f in winners or not .20 <= lexical(item) <= 1 or not .20 <= score(item) <= 1
                or not _assignment(text.removesuffix("。"), s, f)):
            return top
        winners[f] = item
    if (len(winners) != 2 or set(slots) != basis
            or any(len({slots[mid] for mid in ids}) != len(ids) for ids in lineage)
            # Keep the same explicit subject and platform/branch labels as preview.
            or not _coherent(metadata, claims, [frozenset(m["entities"]) for m in metadata])):
        return top
    pair = [winners[f] for f in fields]
    ids = {_get(origin(t), "memory_id") for t in pair}
    if ids <= lineage[0] or ids.isdisjoint(lineage[0]):
        return top
    words = [_original(origin(t)) for t in pair]
    if sum(map(len, words)) + 49 > budget or any(sanitize_for_agent_boundary(w) != w for w in words):
        return top
    return pair


def reserve_current_answer(query, candidates, top, *, ordinary, now, origin, score, lexical, conflicted,
                           scope_reason, budget_chars, deadline=None, allow_pair=False):
    """No generic age discount. Calendar time only qualifies unresolved drafts."""
    if (not ordinary or len(top) != 2 or scope_reason not in ("unchanged", "user_confirmed", "ambiguous")
            or len(query) > 120 or not isinstance(budget_chars, int) or budget_chars < 64):
        return top
    a, b = map(origin, top)
    if allow_pair and "项目" in query and (_get(a, "kind") == "fused" or _get(b, "kind") == "fused"):
        return _pair(query, candidates, top, origin, score, lexical, conflicted, budget_chars, deadline)
    if scope_reason == "ambiguous":
        return top
    if _get(a, "curation_status") == "user_confirmed":
        return top
    if _get(a, "modality") != "planned" and not (_get(a, "verbatim_quote") or "").startswith(query.rstrip("？?。 ")):
        return top
    if any(conflicted(i) for i in top) or not _original(a) or not _original(b):
        return top
    pairs = _anchors(a, query) & _anchors(b, query)
    if len(pairs) != 1:
        return top
    s, f = next(iter(pairs))
    request = _QUESTION.fullmatch(_tail(query, s, f, _QUERY_PREFIX))
    if not request or _get(a, "space_id") != _get(b, "space_id"):
        return top
    text, other = _original(a), _original(b)
    plans, after = [], None
    t = safe_parse_dt(now)
    head = query.rstrip("？?。 ")
    for item in top:
        o = origin(item)
        raw = _original(o)
        if _get(o, "curation_status") == "user_confirmed":
            return top
        if _get(o, "modality") == "planned" and _get(o, "kind") == "plan":
            r, e = (safe_parse_dt(_get(o, k)) for k in ("recorded_at", "effective_at"))
            if (not t or not r or not e or t - max(r, e) < timedelta(days=120)
                    or not _tail(raw, s, f, _QUERY_PREFIX) or _CALENDAR.search(raw) or not _DRAFT.search(raw)):
                return top
            after = max(after or r, r, e)
            plans.append(item)
        elif not (_get(o, "kind") in ("fact", "decision") and _get(o, "modality") in ("actual", "current")
                  and raw.startswith(head) and _ECHO.fullmatch(raw[len(head):])):
            return top
    if len(plans) == 2 and (text != other or _get(a, "speaker") != _get(b, "speaker")):
        return top
    winner, best, earliest = None, None, None
    space = _get(a, "space_id")
    indexed = not isinstance(a, dict)
    # The two bodies have already been parsed. Each occurrence still
    # needs its own safety, speaker, conflict and timeline checks.
    draft = origin(plans[0]) if plans else None
    draft_text = _get(draft, "verbatim_quote")
    draft_speaker = _get(draft, "speaker")
    last_time, last_date = None, None
    winning_text = None
    for i, item in enumerate(candidates):
        if deadline and not i % 256 and time.perf_counter() >= deadline - .008:
            return top
        o = origin(item)
        if (o.space_id if indexed else o["space_id"]) != space:
            return top
        body = o.verbatim_quote if indexed else o["verbatim_quote"]
        if body == text or body == other:
            if conflicted(item) or not _original(o) or _get(o, "curation_status") == "user_confirmed":
                return top
            mode = _get(o, "modality")
            if body == draft_text:
                if mode != "planned" or _get(o, "kind") != "plan" or _get(o, "speaker") != draft_speaker:
                    return top
                raw_r, raw_e = _get(o, "recorded_at"), _get(o, "effective_at")
                r = getattr(o, "recorded_at_dt", None) or safe_parse_dt(raw_r)
                if raw_r == raw_e:
                    e = r
                elif raw_e == last_time:
                    e = last_date
                else:
                    last_time, last_date = raw_e, safe_parse_dt(raw_e)
                    e = last_date
                if not r or not e:
                    return top
                after = max(after, r, e)
            elif mode not in ("actual", "current") or _get(o, "kind") not in ("fact", "decision"):
                return top
            continue
        if not isinstance(body, str) or s not in body or f not in body:
            if _other_claim(o, body, s, f):
                return top
            continue
        if conflicted(item) or not _original(o) or not _confirmed(o):
            return top
        # The anchor pair was already checked against this exact query.
        # A duplicate still needs both labels; it does not supply a vote.
        entities, labels = _get(o, "entities"), _get(o, "keywords")
        if (not isinstance(entities, (list, tuple)) or not isinstance(labels, (list, tuple))
                or s not in entities or f not in labels):
            return top
        if winning_text is None:
            if not _assignment(body[:-1] if body.endswith("。") else body, s, f):
                return top
            winning_text = body
        elif body != winning_text:
            return top
        if after:
            raw_r, raw_e = _get(o, "recorded_at"), _get(o, "effective_at")
            r = getattr(o, "recorded_at_dt", None) or safe_parse_dt(raw_r)
            e = r if raw_r == raw_e else safe_parse_dt(raw_e)
            if not r or not e:
                return top
            earliest = min(earliest or r, r, e)
        rank = (-score(item), _get(o, "recorded_at") or "", _get(o, "memory_id"))
        if winner is None or rank < best:
            winner, best = item, rank
    if after and (not earliest or earliest <= after or t - after < timedelta(days=120)):
        return top
    if winner is None or score(winner) < .30 or lexical(winner) < .30:
        return top
    result = [winner, plans[0] if plans else top[0]]
    words = [_original(origin(item)) for item in result]
    if sum(map(len, words)) + 49 > budget_chars or any(sanitize_for_agent_boundary(w) != w for w in words):
        return top
    return result
