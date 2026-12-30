"""Conservative, read-only evidence checks for EDCA's memory workbench.

Retrieval relevance, claim identity and source support are different quantities.
In particular, shared tags, semantic similarity and repeated imports never prove
that a claim is true. A caller must supply *only* authorized, current records
and the set of unresolved conflict members. Repeat the checks on a fresh,
locked snapshot before committing a user-confirmed fusion.

No model, database access, persistent caches, or text-derived identifiers.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Any, Iterable, Optional, Sequence

from .semantic import is_noise_tag
from .memory_coverage import MAX_SOURCES as _MAX_SOURCES, pooled_layer

_TZ = timezone(timedelta(hours=8))
_MAX_STATEMENT = 240
_MAX_BUCKETS = 8192
_MAX_CHECKS = 64
_PROVENANCE = ("source_message_id", "origin_id", "session_id")
_FUSION_PREFIX = ("【融合】", "【融合摘要，非逐字引用】")
_STABLE = ("fact", "preference", "decision")
_STATIC_RELATION = re.compile(r"包含|具备|支持|负责|属于|允许|禁止|启用|禁用|保留|使用|采用|偏好|喜欢|习惯|名为|默认")
_RELATIVE = re.compile(
    r"本次|这次|今天|今日|刚才|今早|刚刚|昨天|昨日|明天|本周|上周|下周|这周|"
    r"下次|上次|暂定|[?？]|吗[。.]?$|\b(?:today|yesterday|tomorrow)\b", re.I,
)
_DEICTIC = re.compile(
    r"这个|那个|这台|那台|这里|那里|当前|它的|他的|她的|该(?:项目|程序|工具|设备)|"
    r"[那这本此该另](?:一|两|些|两种|[一二三四五六七八九十0-9]+)?(?:轮|批|套|组|份|项|款|部|种|版|次|条|台|笔|局|页|段|场|单|一步|张|边|件|个|工程|项目|环境|电脑|手机|公司|系统|机器|团队|用户|客户|设备|阶段|周期|季度|学期|方案|配置|计划|规定|任务|要求|策略|模块|文档|人选)|"
    r"它|[他她]们|[上下前后](?:一)?(?:次|轮|批|版|阶段|期|季度|学期|年|月|周|季|个季度)|前者|后者|上面|下面|如上|同上|上述|前文|所述|"
    r"\b(?:this|that|here|there|it)\b", re.I,
)
_EVENT = re.compile(
    r"(?:打卡|签到|记录于|考勤|完成了|发生|进度|本次|这次|今天|今日|刚才|今早|刚刚|"
    r"现在|前天|后天|大后天|后日|前日|次日|后续|隔日|当日|当晚|今晚|今夜|明晚|明早|明年|前年|后年|下个月|上个月|试行期|试用期|来年|[上下]半年|这月|今年|当年|当前|刚才|稍后|接下来|届时|临近|"
    r"昨天|昨日|明天|本周|上周|下周|这周|周[一二三四五六日天]|下次|上次|第[一二三四五六七八九十\d]+次|"
    r"原先|之前|以前|当时|已经|已于|自从|从前|目前|最近|暂时|临时|将来|曾经|(?<!为)了(?!解)|"
    r"改成|改为|改用|切换|调整为|更新|取消|替代|代替|废弃|失效|撤销|不再|更正|修订|"
    r"如果|除非|只有|仅当|假如|计划|预计|建议|应该|可能|拟定|暂定|考虑|以为|"
    r"曾用|刚刚|今年|去年|本月|下月|后来|现已|不再|迁移|从.{1,60}到|由.{1,60}变为|若|当.{1,60}时|"
    r"\d{1,2}[:：]\d{2}|上午|中午|下午|晚上|每周|每天|工作日|周末|星期|昨晚|截止日期|有效期|"
    r"是否|能否|吗[。.]?$|[?？]|[0-9]{1,4}[年月日号时]|[0-9]{1,4}[-/][0-9]{1,2}[-/]\d+|"
    r"\b(?:today|yesterday|tomorrow|previously|once|maybe|propose[sd]?|if|unless|until)\b)",
    re.I,
)
_FIELDS = tuple(sorted({
    "字号", "字体", "主题", "图标", "语言", "配色", "背景", "快捷键", "唤醒词", "缓存目录",
    "存档目录", "输出目录", "导出格式", "编码", "字体大小", "行距", "端口", "路径", "图像格式",
    "采样率", "超时时间", "缓存上限", "同步间隔", "阈值", "亮度", "透明度", "窗口宽度",
    "窗口高度", "音量", "负责人", "模型", "模式", "环境", "版本", "预算", "温度", "地址",
    "工作时段", "提醒时间", "截止日期", "开放时间", "开始时间", "结束时间", "有效期", "时间范围",
}, key=lambda name: (-len(name), name)))
_ASSIGN = re.compile(
    r"^(.{1,80}?)(设置为|设定为|设置成|设定成|设为|设成|改为|改成|调整为|"
    r"固定在|固定为|使用|采用|选择|负责|为|是|[=：:])(.{1,90})$"
)
_SET = frozenset(("设置为", "设定为", "设置成", "设定成", "设为", "设成"))
_CHANGE = frozenset(("改为", "改成", "调整为"))
_FIXED = frozenset(("固定在", "固定为"))
_FRAME = re.compile(
    r"^(?:(?P<project>项目(?:约定|决策|设置))[：:]|(?P<team>我们|团队)(?:决定|约定)(?:把|将))\s*"
)
_FIELDS_ALIAS = {"字体大小": "字号"}
# Near-synonyms do not prove equivalence or distinctness. A paraphrase such as
# "theme" -> "palette" must not create a second claim budget.
_OVERLAPPING = (
    {"主题", "配色", "背景", "模式"}, {"图像格式", "导出格式"},
    {"缓存目录", "存档目录", "输出目录", "路径", "地址"},
    {"环境", "模式"}, {"字体", "字号"}, {"模型", "版本"}, {"地址", "端口"}, {"工作时段", "开放时间", "时间范围"},
)
_FIELD_SUFFIX = re.compile(r"的?(" + "|".join(_FIELDS) + r")$")
_FIELD_OP = re.compile(
    r"(" + "|".join(_FIELDS) + r")[ \t]*(统一)?(设置为|设定为|设置成|设定成|设为|设成|改为|改成|"
    r"调整为|固定在|固定为|使用|采用|选择|为|是|[=：:])"
)
_SPLIT = re.compile(r"[，。；;！!\n\r、]|(?<!\d),|,(?!\d)")
_NEGATOR = re.compile(
    r"禁止|严禁|不得|不应|不许|不准|不允许|不用|不再|不要|不会|不能|不可|无需|不必|别|勿|未|不|没|\bnot +",
    re.I,
)
_ANTONYMS = (
    (("启用", "开启", "打开", "允许", "必须", "同意"),
     ("禁用", "关闭", "停用", "禁止", "拒绝", "不允许", "严禁", "不得")),
    (("使用", "继续使用", "采用"), ("不用", "不再用", "不使用", "不再使用")),
    (("需要",), ("不需要", "不要", "无需")),
    (("保留", "保存"), ("移除", "删除")),
    (("深色", "暗色"), ("浅色", "亮色")),
    (("横屏",), ("竖屏",)), (("同步",), ("异步",)),
    (("只读",), ("读写",)), (("公开",), ("私密",)),
    (("enable", "enabled"), ("disable", "disabled")),
    (("allow", "allowed"), ("forbid", "forbidden", "deny", "denied")),
)
_POLARITY = {word: (index, side) for index, pair in enumerate(_ANTONYMS)
             for side, words in enumerate(pair) for word in words}
_ACTION = re.compile("|".join(sorted(_POLARITY, key=len, reverse=True)), re.ASCII | re.I)
_DIRECTION = re.compile(
    r"^(.{0,64}?)(?:从|由)(.{1,48}?)(?:改为|改成|变为|变成|升级到|迁移到|切换到|转到|到|至)(.{1,64})$"
)
_MEASURE = re.compile(r"^(.+?)([+-]?\d+(?:\.\d+)?\s*(?:[A-Za-z%]+|秒|元|分|小时|分钟)?)$")
_CONDITION = re.compile(r"^(?:若|当(?!前)|如果|除非|仅在|只[在有]|假如|只要|在.+时)")
_TIME_SCOPE = re.compile(
    r"^(?:(?:每|上|下|本)?(?:周|星期)[一二三四五六日天]|今天|昨天|明天|工作日|周末|每天|"
    r"\d{1,2}:\d{2}(?:\s*[-~至到]\s*\d{1,2}:\d{2})?)$"
)
_WHEN = re.compile(r"^((?:当|在).{1,50}?时|(?:若|如果|只有).{1,50}?[则才])(.+)$")
_AMBIGUOUS = frozenset(("项目", "默认", "设备", "系统", "当前", "这个", "那个", "该项目",
                        "这里", "客户端", "本项目", "它", "本机", "程序", "此项目"))
_BOUNDARIES = ("project_id", "project", "device_id", "device", "subject_id", "subject",
               "conditions", "condition", "environment")
_DEVICE = re.compile(r"手机版?|移动端|安卓|平板|桌面(?:端|版)?|电脑(?:端|版)?|网页端|"
                     r"测试环境|开发环境|生产环境|离线|在线|Android|iOS|Windows|macOS|Linux|\bPC\b", re.I)
_BLOCKS = {
    "selection": "请选取 2 至 32 条不同的来源。",
    "space": "请在同一已授权空间内选取全部来源。",
    "inactive": "有来源已删除、已修订或不可用，请刷新后重新选择。",
    "time": "有来源尚未生效、已经过期或时间无效，请核对日期。",
    "derived": "融合结果不能再当作新来源，请选择其原始记录。",
    "conflict": "存在待确认的冲突，请先核对原文。",
    "contradiction": "检测到同一事项的不同取值或相反要求，请先核对原文。",
    "empty": "有来源缺少可读内容，请核对原文。",
    "restricted": "有来源已被排除或不可访问，请重新选择。",
}
_REASONS = {
    "identical": "各条记忆表达同一事实，重复转述只折算一次。",
    "complementary": "同一对象的不同设置可以分项整理，原始记录全部保留。",
    "context": "适用对象、设备或条件不完全一致，只能分项汇总。",
    "review": "尚不能确认同一事实，只能保留来源并分项汇总。",
    "occurrence": "涉及不同时间、事件或修订，请分别保留原始记录。",
    "attribution": "有来源未明确归于用户，汇总时请分清陈述者。",
    "replay": "原文、摘要和时间一致，可能是重复收录。请核对来源，保留原文。",
}


def _clock(value):
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and len(value) <= 64:
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    try:
        return parsed.astimezone(_TZ) if parsed.tzinfo else parsed.replace(tzinfo=_TZ)
    except (OverflowError, ValueError):
        return None


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _norm(text):
    # No case folding, word deletion, unit changes or punctuation removal within
    # a statement. For example, MB and Mb and C++ and C must remain distinct.
    value = _text(text)
    if value.endswith("。") and not value.endswith("。。"):
        value = value[:-1].rstrip()
    return value


def _tags(row, key):
    values = row.get(key) or ()
    if not isinstance(values, (list, tuple, set, frozenset)):
        return frozenset()
    return frozenset(t.strip() for t in values if isinstance(t, str)
                     and 1 < len(t.strip()) <= 100 and not is_noise_tag(t))


def _slot(text):
    """Parse a narrow class of single-subject, single-field assignments.

    Never infer an object merely from its tags. Condition words remain part of
    the object. A null result deliberately causes abstention on paraphrases.
    """
    if not text or len(text) > 176:
        return None
    match = _FIELD_OP.search(text)
    if not match or _SPLIT.search(text):
        return None
    field, uniform, op = match.groups()
    anchor, value = text[:match.start()].strip(), text[match.end():].strip()
    if (not value or len(value) > 90 or (uniform and op not in _FIXED)
            or _FIELD_OP.search(value)):
        return None
    if anchor.endswith("的"):
        anchor = anchor[:-1].strip()
    if len(anchor) < 2 or anchor in _AMBIGUOUS:
        return None
    family = "set" if op in _SET else "change" if op in _CHANGE else op
    if op in _FIXED:
        family = "fixed_all" if uniform else "fixed"
    elif op in ("为", "是"):
        family = "is"
    return anchor, field, family, value


def _named_slot(slot, row):
    if slot is None:
        return None
    subject, field, op, value = slot
    names = row.get("entities")
    # An accusative marker is optional only with the complete declared name.
    # E.g. "把 X 的端口设为…" and "X 端口设为…" share X, not a substring of X.
    if (op == "set" and subject.startswith(("把", "将"))
            and isinstance(names, (tuple, list, set, frozenset))
            and subject not in names and subject[1:].strip() in names):
        subject = subject[1:].strip()
    return subject, _FIELDS_ALIAS.get(field, field), op, value


def safe_duplicate_input(old_text, new_text, *, same_origin=False):
    """Second guard only after existing identity, authorization and retry checks.

    The caller must verify the message IDs before passing same_origin=True.
    A similar turn key or time is insufficient. This comparison never infers
    equivalence from embeddings, a shared topic, or a bag of normalized words.
    """
    a, b = _norm(old_text), _norm(new_text)
    if not a or not b:
        return False
    if a == b:
        return True
    if max(len(a), len(b)) > 176 or context_dependent(a) or context_dependent(b):
        return False
    left, right = _FRAME.match(a), _FRAME.match(b)
    # A project record and an explicit collective decision can be two frames
    # of the same scoped assignment. Do not elide arbitrary actors or intent.
    framed = left and right and left.lastgroup != right.lastgroup
    if same_origin is True or framed:
        a, b = _FRAME.sub("", a), _FRAME.sub("", b)
    slot = _slot(a)
    return bool(slot and slot[2] in ("set", "fixed", "fixed_all") and slot == _slot(b)
                and (not framed or (len(slot[0]) >= 4 and not _DEICTIC.search(slot[0]))))


def _target(lhs):
    suffix = _FIELD_SUFFIX.search(lhs)
    if not suffix:
        return lhs
    return lhs[:suffix.start()].rstrip() + _FIELDS_ALIAS.get(suffix[1], suffix[1])


def _assertions(row):
    """Bound each value or polarity to its original subject and condition."""
    bindings = defaultdict(set)
    for raw in {_norm(row.get("verbatim_quote")), _norm(row.get("summary"))}:
        condition = ""
        for part in _SPLIT.split(raw):
            text = part.strip()
            if not text or len(text) > 176:
                continue
            if _TIME_SCOPE.match(text):
                condition = text
                continue
            if _CONDITION.match(text):
                conditional = _WHEN.match(text)
                if not conditional:
                    condition = text
                    continue
                condition, text = (s.strip() for s in conditional.groups())
            # Test direct negation of the same proposition, not a change in
            # global sentiment. A negative on one object cannot flip another.
            bindings[(condition, "statement", text)].add(True)
            for neg in _NEGATOR.finditer(text):
                ends = (neg.end(), neg.start()+1) if neg.group()[0] == "不" else (neg.end(),)
                for end in ends:
                    literal = (text[:neg.start()] + text[end:]).strip()
                    if len(literal) >= 2:
                        bindings[(condition, "statement", literal)].add(False)
            for action in _ACTION.finditer(text):
                head, tail = text[:action.start()].strip(), text[action.end():].strip()
                if head or tail:
                    family, value = _POLARITY[action.group().lower()]
                    bindings[(condition, "action", head, family, tail)].add(value)
            if "从" in text or "由" in text:
                match = _DIRECTION.match(text)
                if match:
                    who, old, new = (s.strip() for s in match.groups())
                    who = _target(who)
                    bindings[(condition, "transition", who)].add((old, new))
                    if who.endswith(_FIELDS):
                        bindings[(condition, "value", who)].add(new)
                    continue
            slot = _named_slot(_slot(text), row)
            if slot:
                who, field, _, value = slot
                bindings[(condition, "value", who + field)].add(value)
                continue
            match = _ASSIGN.match(text)
            if match:
                lhs, op, value = (s.strip() for s in match.groups())
                if (op in _SET or op in _CHANGE or op in _FIXED or op in ("负责", "=")
                        or lhs.endswith(_FIELDS)):
                    bindings[(condition, "value", _target(lhs))].add(value)
            elif any(c.isdigit() for c in text):
                measure = _MEASURE.match(text)
                if measure and measure[1].rstrip().endswith(_FIELDS):
                    bindings[(condition, "value", _target(measure[1].rstrip()))].add(measure[2])
    return bindings


def _derived(row):
    curation = row.get("curation")
    return (row.get("kind") == "fused" or row.get("source_agent") == "edca_fusion"
            or bool(row.get("is_fused") or row.get("fusion") or row.get("fusion_source_ids"))
            or (isinstance(curation, Mapping) and "fusion" in curation)
            or _text(row.get("summary")).startswith(_FUSION_PREFIX)
            or _text(row.get("verbatim_quote")).startswith(_FUSION_PREFIX))


def _restricted(row):
    return bool(row.get("excluded") or row.get("space_excluded") or row.get("session_excluded")
                or row.get("private_mode") or row.get("is_private") or row.get("private")
                or row.get("tombstoned_no_regen") or row.get("source_deleted_at")
                or ("authorized" in row and row.get("authorized") != 1))


def _metadata_complete(row):
    # A missing tag is fine. Malformed evidence metadata must not enable
    # replacement. The UI can still show a review with originals preserved.
    if (not _text(row.get("owner_id")) or not _text(row.get("source_agent"))
            or not isinstance(row.get("category", ""), str)
            or row.get("pinned", False) not in (False, True)):
        return False
    importance = row.get("importance")
    if importance is not None and (type(importance) not in (float, int) or not 0 <= importance <= 1):
        return False
    for key in ("source_message_id", "session_id", "origin_id", "turn_key"):
        if row.get(key) is not None and not isinstance(row[key], str):
            return False
    for key in ("keywords", "entities"):
        labels = row.get(key)
        if labels is not None and (not isinstance(labels, (tuple, list, set, frozenset))
                                   or any(not isinstance(t, str) for t in labels)):
            return False
    return True


def _blocked(code):
    return {
        "state": "blocked", "allowed": False, "can_supersede": False,
        "reason": _BLOCKS[code], "reason_code": code, "labels": ["暂停融合"],
        "source_count": 0, "evidence_groups": 0, "claim_count": 0, "effective_support": 0.0, "support_floor": 0.0,
        "source_weights": [], "source_groups": [], "source_claims": [],
        "shared_terms": [], "proposed_summary": "",
    }


def _quality(row):
    # An explicit policy cap, not a calibrated probability. Inferred user
    # statements have half a unit at most. Importance and pinning give no votes.
    if row.get("speaker") != "user":
        return 0.0
    confidence = row.get("confidence")
    if confidence is None:
        confidence = 1.0
    if (isinstance(confidence, bool) or not isinstance(confidence, (int, float))
            or not 0 < confidence <= 1 or not math.isfinite(confidence)):
        return 0.0
    cap = 1.0 if row.get("curation_status") == "user_confirmed" else 0.5
    return cap * confidence


def _numbers(keys):
    classes = {}
    return [classes.setdefault(key, len(classes) + 1) for key in keys]


def _unattributed(row):
    return not any(_text(row.get(field)) for field in _PROVENANCE)


def _origins(rows):
    """Conservatively join correlated *provenance*, never semantic claims."""
    parents = list(range(len(rows)))

    def root(i):
        while parents[i] != i:
            parents[i] = parents[parents[i]]
            i = parents[i]
        return i

    known = {}
    for i, row in enumerate(rows):
        aliases = [(field, _text(row.get(field))) for field in _PROVENANCE if _text(row.get(field))]
        if not aliases:
            aliases = [("unknown", "")]
        elif _text(row.get("turn_key")):
            aliases.append(("turn_key", _text(row["turn_key"])))
        for key in aliases:
            first = known.setdefault(key, i)
            parents[root(i)] = root(first)
    return _numbers(root(i) for i in range(len(rows)))


def _layer(claims, origins, active, unknown=None, overlap=None):
    carried = defaultdict(set)
    carriers = defaultdict(lambda: defaultdict(list))
    for i in active:
        origin = overlap if origins[i] == unknown else origins[i]
        carried[origin].add(claims[i])
        carriers[claims[i]][origin].append(i)
    allocation = [0.0] * len(claims)
    for group in carriers.values():
        degree = max(len(carried[source]) for source in group)
        share = 1 / (degree * len(group))
        for copies in group.values():
            for i in copies:
                allocation[i] = share / len(copies)
    return allocation


def _coverage(rows, claims, *, replay=False):
    """A fractional packing of sources and facts with nested quality cutoffs.

    For each reliability level t, keep carriers of quality >= t. A distinct
    claim c receives 1 / max_{s carrying c} d_s(t), where d_s is the number
    of distinct active claims at origin s. Split this mass equally over its
    contributing origins, then equally over copies at the same origin.
    Integrate exactly by sweeping the finite set of observed quality levels.

    Each claim receives at most its strongest evidence. Each origin contributes
    at most its own quality ceiling. Identical copies cannot increase either
    budget, even across agents. Unknown provenance shares one pool. At each
    level, allow the pool to overlap any observed origin and take the lowest
    coverage. Average tied allocations so source ordering has no influence.

    Group numbers and individual weights describe that pooled estimate.
    support_floor additionally allows a different origin per unknown row.
    Neither quantity is a probability or a claim about truth.
    """
    origins = [1] * len(rows) if replay else _origins(rows)
    unknown = next((origin for row, origin in zip(rows, origins) if _unattributed(row)), None)
    qualities = [_quality(row) for row in rows]
    weights = [0.0] * len(rows)
    last = floor = 0.0
    for threshold in sorted(set(qualities) - {0.0}):
        active = [i for i, quality in enumerate(qualities) if quality >= threshold]
        groups = {origins[i] for i in active}
        if unknown in groups and len(groups) > 1:
            layer, bound = pooled_layer(claims, origins, active, unknown)
        else:
            layer = _layer(claims, origins, active)
            bound = math.fsum(layer)
        floor += (threshold - last) * bound
        for i in active:
            weights[i] += (threshold - last) * layer[i]
        last = threshold
    return {
        "source_count": len(rows), "source_weights": [round(w, 12) for w in weights],
        "source_groups": origins, "source_claims": claims,
        "evidence_groups": len(set(origins)), "claim_count": len(set(claims)),
        "effective_support": round(math.fsum(weights), 12),
        "support_floor": round(min(floor, math.fsum(weights)), 12),
    }


def _contexts(rows, texts, summaries, entities, keywords):
    result = []
    for row, text, summary, names, tags in zip(rows, texts, summaries, entities, keywords):
        # A stale device tag cannot mask direct opposite statements about
        # the same explicit device in the originals.
        devices = frozenset(_DEVICE.findall(text + " " + summary))
        if not devices:
            devices = frozenset(_DEVICE.findall(" ".join(names | tags)))
        result.append((devices, tuple(row.get(field) for field in _BOUNDARIES)))
    return result


def _mixed_values(rows, contexts):
    # Check each scope. A third record cannot hide an existing disagreement.
    # Optional context metadata can contain dicts, so avoid hashing it.
    known, unclear = {}, False
    for row, context in zip(rows, contexts):
        group = contexts.index(context)
        for key, values in _assertions(row).items():
            if len(values) > 1:
                # A chronology or a long quotation can contain several values
                # on its own. It cannot be used as proof for any suggestion.
                text = _norm(row.get("verbatim_quote"))
                if len(text) > _MAX_STATEMENT or _EVENT.search(text):
                    unclear = True
                    continue
                return True, False
            if known.setdefault((group, key), values) != values:
                return True, False
    return False, unclear


def _close_dates(values):
    if None in values:
        return False
    start, end = min(values), max(values)
    return start.date() == end.date() and end - start <= timedelta(hours=1)


def _same(rows, fields):
    return all(m.get(key) == rows[0].get(key) for m in rows[1:] for key in fields)


def _coherent(rows, slots, entities):
    if not all(slots) or any(s[0] != slots[0][0] for s in slots):
        return False
    anchor = slots[0][0]
    common = frozenset.intersection(*entities)
    # Never infer the object from shared tags. An explicit named subject also
    # works without tags. Different unexplained identifiers force review.
    if not (any(t in anchor for t in common)
            or (not any(entities) and len(anchor) >= 4 and not anchor.startswith(("这个", "那个")))):
        return False
    for key in ("entities", "keywords"):
        remainder = []
        for row, (_, field, _, value) in zip(rows, slots):
            names = row.get(key) or ()
            if not isinstance(names, (list, tuple, set, frozenset)):
                return False
            remainder.append({t.strip() for t in names if isinstance(t, str)
                              and _FIELDS_ALIAS.get(t.strip(), t.strip()) != field
                              and t.strip() != value})
        if any(names != remainder[0] for names in remainder[1:]):
            return False
    return True


def mixed_actions(text):
    """Opposite actions within one sentence need their own explicit subjects."""
    seen = {}
    for word in _ACTION.finditer(text):
        family, value = _POLARITY[word.group().lower()]
        if seen.setdefault(family, value) != value:
            return True
    return False


_NON_ASSERTION = re.compile(
    r"请问|问一下|能不能|可不可以|要不要|可否|是不是|有没有|行不行|对不对|好不好|可好|"
    r"(?:对吧|行吗|可以吗|是吧|呢|么|吧)[。.!！]?$|假定|打算|提议|我准备|我想把|我希望|仅供讨论|或许|暂且|试设|压测时|演练时|试验期间|测试期间|"
    r"拟(?:定|用|设置|采用)|(?:别人|有人|朋友|同事)(?:说|觉得|认为)|听说|据说|举例|示例|反例|假设|"
    r"撤回|被否决|作废|搁置|这条规定无效|我反对|我拒绝|不(?:予)?同意|没同意|调试期间|试用期间|演示机|"
    r"\b(?:is it|should we|can we|would you|are you|for example|suppose|hypothetical)\b", re.I)


def context_dependent(text):
    """A relative referent may change even within a single import batch."""
    return bool(_DEICTIC.search(text) or _EVENT.search(text) or _NON_ASSERTION.search(text))


def _classify(rows, texts, summaries, entities, recorded, effective):
    first = rows[0]
    unresolved = [1] * len(rows)
    review = "review", "review", False, unresolved
    if any(m.get("speaker") != "user" for m in rows):
        return "review", "attribution", False, unresolved
    if (None in effective or None in recorded or any(
            m.get("valid_to") or m.get("supersedes_id") is not None or m.get("previous_version")
            or m.get("modality") not in ("actual", "current") for m in rows)):
        return "review", "occurrence", False, unresolved
    if (not all(_metadata_complete(m) and _quality(m) > 0
                and _text(m.get("verbatim_quote")) and not m.get("curation")
                for m in rows)
            or not all(6 <= len(t) <= _MAX_STATEMENT and 1 <= len(s) <= _MAX_STATEMENT
                       and "[已脱敏:" not in t + s for t, s in zip(texts, summaries))):
        return review

    same_metadata = _same(rows, ("kind", "category", "modality", "keywords", "entities"))
    identical = same_metadata and _same(rows, ("verbatim_quote", "summary", "pinned", "importance",
                                              "confidence", "curation_status"))
    event = (any(v.date() != effective[0].date() for v in effective)
             or any(m.get("kind") not in _STABLE or m.get("category") in ("项目进展", "重要经历", "学习目标")
                    or context_dependent(t) or context_dependent(s)
                    or _SPLIT.search(t) or _SPLIT.search(s) or mixed_actions(t) or mixed_actions(s)
                    or re.search(r"但(?:是)?|不过|然而|同时又|反之|要么|否则|与其|并且|而且|而非", t + " " + s)
                    for m, t, s in zip(rows, texts, summaries)))
    if not event:
        slots = [_named_slot(_slot(t), row) for t, row in zip(texts, rows)]
        anchored = _coherent(rows, slots, entities)
        aligned = all(t == s or (slot and slot == _named_slot(_slot(s), row))
                      for t, s, slot, row in zip(texts, summaries, slots, rows))
        preference = (first.get("category") == "长期偏好" and
                      texts[0].startswith(("我喜欢", "我更喜欢", "我习惯", "我偏好", "我偏爱")))
        explicit = (preference or (_STATIC_RELATION.search(texts[0])
                                   and any(term in texts[0] for term in entities[0])))
        if (aligned and same_metadata and
                ((explicit and len(set(texts)) == 1) or (anchored and len(set(slots)) == 1))):
            replaceable = bool(
                identical and not first.get("pinned") and (anchored or preference)
                and _same(rows, ("source_agent",))
                and all(m.get("curation_status") == "user_confirmed" and _quality(m) == 1 for m in rows)
                and _close_dates(recorded) and _close_dates(effective)
            )
            return "equivalent", "identical", replaceable, unresolved
        if aligned and anchored and _same(rows, ("kind", "category", "modality")):
            fields = {t[1] for t in slots}
            if (len(set(slots)) == len(fields) > 1
                    and all(len(fields & group) <= 1 for group in _OVERLAPPING)):
                return "complementary", "complementary", False, _numbers(slots)

    # Distinct captures of a possible event are review material only. Require
    # equal full originals, metadata and both timestamps, never just a summary.
    if (identical and first.get("kind") in _STABLE + ("experience", "event")
            and len(set(recorded)) == len(set(effective)) == 1
            and all(_text(m.get("source_message_id")) and _text(m.get("source_agent")) for m in rows)
            and not _RELATIVE.search(texts[0]) and not _RELATIVE.search(summaries[0])):
        return "review", "replay", False, unresolved
    if event:
        return "review", "occurrence", False, unresolved
    return review


def assess_fusion(
    rows: Sequence[Mapping[str, Any]], *, target_space: Optional[str] = None,
    conflict_ids: Iterable[str] = (), now=None,
):
    """Assess one explicitly selected group without changing any records.

    'allowed' permits keeping sources with explicit manual confirmation only.
    'can_supersede' adds stricter redundancy checks; the caller must still
    require an explicit replacement request and revalidate all source versions.
    Identical timestamped captures can be suggested for source review only.
    """
    if not isinstance(rows, (list, tuple)) or not 2 <= len(rows) <= _MAX_SOURCES:
        return _blocked("selection")
    if any(not isinstance(m, Mapping) for m in rows):
        return _blocked("selection")
    ids = [_text(m.get("memory_id")) for m in rows]
    if not all(ids) or len(set(ids)) != len(ids):
        return _blocked("selection")
    space = rows[0].get("space_id")
    if (not _text(space) or (target_space is not None and target_space != space)
            or any(m.get("space_id") != space or m.get("owner_id") != rows[0].get("owner_id")
                   for m in rows[1:])):
        return _blocked("space")
    if any(_restricted(m) for m in rows):
        return _blocked("restricted")
    if any(_derived(m) for m in rows):
        return _blocked("derived")
    conflicts = (conflict_ids,) if isinstance(conflict_ids, str) else conflict_ids
    if (not set(ids).isdisjoint(conflicts) or any(
            m.get("status") == "pending_confirm" or m.get("has_unresolved_conflict")
            or m.get("unresolved_conflict_ids") or m.get("conflict_peer_ids") for m in rows)):
        return _blocked("conflict")
    if any(m.get("deleted_at") is not None or m.get("status") != "active"
           or m.get("supersedes_id") in ids for m in rows):
        return _blocked("inactive")
    current = datetime.now(_TZ) if now is None else _clock(now)
    if current is None:
        return _blocked("time")
    recorded = [_clock(m.get("recorded_at")) for m in rows]
    effective = [_clock(m.get("effective_at")) for m in rows]
    for m, recorded_at, effective_at in zip(rows, recorded, effective):
        end = _clock(m.get("valid_to"))
        if ((m.get("valid_to") is not None and (end is None or end <= current))
                or (m.get("recorded_at") is not None and (recorded_at is None or recorded_at > current))
                or (m.get("effective_at") is not None and (effective_at is None or effective_at > current))):
            return _blocked("time")
    quotes = [_norm(m.get("verbatim_quote")) for m in rows]
    summaries = [_norm(m.get("summary")) for m in rows]
    texts = [q or s for q, s in zip(quotes, summaries)]
    if not all(texts):
        return _blocked("empty")
    keywords = [_tags(m, "keywords") for m in rows]
    entities = [_tags(m, "entities") for m in rows]
    shared = sorted(frozenset.intersection(*(k | e for k, e in zip(keywords, entities))))
    contexts = _contexts(rows, texts, summaries, entities, keywords)
    conflict, unclear = _mixed_values(rows, contexts)
    if conflict:
        return _blocked("contradiction")

    # Require a single consistent subject across the complete selection.
    # Connected components of pair similarities can have conflicting ends.
    if unclear:
        state, reason, can_supersede, claims = "review", "review", False, [1] * len(rows)
    elif any(c != contexts[0] for c in contexts[1:]):
        state, reason, can_supersede, claims = "review", "context", False, [1] * len(rows)
    else:
        state, reason, can_supersede, claims = _classify(
            rows, texts, summaries, entities, recorded, effective
        )

    # Unresolved groups have one shared budget until claims are established.
    coverage = _coverage(rows, claims, replay=reason == "replay")
    labels = [{"equivalent": "同一事实", "complementary": "互补事项",
               "review": "逐条核对"}[state]]
    if any(_unattributed(m) for m in rows):
        labels.append("出处不完整")
    elif coverage["evidence_groups"] < len(rows):
        labels.append("来源重叠")
    if reason == "replay":
        labels.append("同文复核")
    if state != "review" and coverage["claim_count"] < len(rows):
        labels.append("重复不加权")
    if any(m.get("curation_status") != "user_confirmed" for m in rows):
        labels.append("含未确认材料")
    if not can_supersede:
        labels.append("保留原文")
    proposed = ""
    if state != "review" or reason == "replay":
        best = {}
        for m, claim in zip(rows, claims):
            if claim not in best or _quality(m) > _quality(best[claim]):
                best[claim] = m
        proposed = (_text(best[1]["summary"]) if len(best) == 1
                    else "。".join(_norm(m["summary"]) for m in best.values()) + "。")
    return {
        **coverage, "state": state, "allowed": True, "can_supersede": can_supersede,
        "reason": _REASONS[reason], "reason_code": reason,
        "labels": labels, "shared_terms": shared[:5], "proposed_summary": proposed,
    }


def same_claim(a, b, *, now=None, conflict_ids=()):
    """Strong statement equivalence, independent of authorization to supersede."""
    return assess_fusion([a, b], now=now, conflict_ids=conflict_ids)["state"] == "equivalent"


def suggest_fusions(rows, *, conflict_ids=(), limit=6, now=None):
    """Produce review suggestions, not writes. O(N) scan and bounded work.

    Group by exact statement or identical explicit assignment subject. Common
    tags never enumerate candidate pairs. Skip crowded or contradictory buckets
    as a whole, and permit no single source to bridge two different groups.
    """
    if type(limit) is not int or limit <= 0:
        return []
    blocked = {conflict_ids} if isinstance(conflict_ids, str) else set(conflict_ids)
    current = datetime.now(_TZ) if now is None else _clock(now)
    if current is None:
        return []
    # Private text lives only for the duration of this scan. Frequently
    # repeated captures should not be parsed once per collector or import.
    @lru_cache(maxsize=2048)
    def signature(raw):
        text = _norm(raw)
        slot = _slot(text)
        return (True, slot[0], slot) if slot else (False, text, None)

    buckets = {}
    for row in rows:
        if not isinstance(row, dict) and not isinstance(row, Mapping):
            continue
        raw = row.get("verbatim_quote")
        if (not isinstance(raw, str) or not 6 <= len(raw) <= _MAX_STATEMENT
                or row.get("status") not in ("active", "pending_confirm")
                or row.get("speaker") != "user" or not row.get("summary")
                or row.get("deleted_at") is not None or _restricted(row)):
            continue
        space = row.get("space_id")
        if not isinstance(space, str) or not space.strip():
            continue
        typed, subject, slot = signature(raw)
        if typed and subject.startswith(("把", "将")):
            subject = _named_slot(slot, row)[0]
        key = (space, typed, subject)
        group = buckets.get(key)
        if (group is None and len(buckets) >= _MAX_BUCKETS) or (group and len(group) >= 5):
            continue
        if _derived(row):
            continue
        if group is None:
            group = buckets[key] = []
        group.append(row)
    signature.cache_clear()

    proposals, used = [], set()
    checked = 0
    for pos, (key, group) in enumerate(buckets.items()):
        if len(group) < 2 or len(group) > 4:
            continue
        assessment = assess_fusion(group, conflict_ids=blocked, now=current)
        checked += 1
        if ((assessment["state"] in ("equivalent", "complementary") or assessment["reason_code"] == "replay")
                and all(m["memory_id"] not in used for m in group)):
            used.update(m["memory_id"] for m in group)
            terms = assessment["shared_terms"]
            topic = key[2] if key[1] else (terms[0] if terms else "相同记忆")
            proposals.append({
                "id": "sug_%d_%d" % (pos, len(group)), "topic": topic,
                "space_id": key[0], "reason": assessment["reason"],
                "shared_terms": terms, "memory_ids": [m["memory_id"] for m in group],
                "proposed_summary": assessment["proposed_summary"], "assessment": assessment,
            })
        if checked >= _MAX_CHECKS:
            break
    rank = {"equivalent": 0, "complementary": 1, "review": 2}
    proposals.sort(key=lambda item: (rank[item["assessment"]["state"]],
                                      -len(item["memory_ids"]), -item["assessment"]["support_floor"]))
    return proposals[:min(limit, 16)]

