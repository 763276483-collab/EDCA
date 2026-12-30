"""Conservative reranking of an already authorized memory pack (K <= 3).

Exact subject and platform evidence can isolate a scope. An active confirmed
rule or the newest progress report gets priority only for the matching intent
and topic. Neither popularity, age alone nor conversation history selects a
scope. This module never reads storage or alters the candidates' raw scores.
"""
from __future__ import annotations

import heapq
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, List, NamedTuple, Optional, Sequence


_PHONE, _DESKTOP, _TABLET = 1, 2, 4
_ANDROID, _IOS, _WINDOWS, _MAC = 1, 2, 4, 8
# Device tokens start with one of a small set of letters. Keep the cheap
# literal scan separate from the boundary checks applied only to a hit.
_BITS = {
    "手机": (_PHONE, 0), "移动端": (_PHONE, 0), "移动版": (_PHONE, 0),
    "mobile": (_PHONE, 0), "phone": (_PHONE, 0), "iphone": (_PHONE, _IOS),
    "苹果手机": (_PHONE, _IOS), "平板": (_TABLET, 0), "tablet": (_TABLET, 0),
    "ipad": (_TABLET, _IOS), "安卓": (0, _ANDROID), "android": (0, _ANDROID), "ios": (0, _IOS),
    "电脑": (_DESKTOP, 0), "桌面": (_DESKTOP, 0), "台式机": (_DESKTOP, 0),
    "笔记本电脑": (_DESKTOP, 0), "laptop": (_DESKTOP, 0),
    "desktop": (_DESKTOP, 0), "pc": (_DESKTOP, 0), "windows": (_DESKTOP, _WINDOWS),
    "mac": (_DESKTOP, _MAC), "macos": (_DESKTOP, _MAC), "macbook": (_DESKTOP, _MAC),
}
_DEVICE = re.compile("|".join(sorted(_BITS, key=len, reverse=True)))
_WIDE = re.compile("[０-９Ａ-Ｚａ-ｚ]")
_LABEL = re.compile(r"^(?:项目|工程|工作区|project\b)[:： ]*|(?:项目|工程|工作区)$")
_CODE = re.compile(r"(?::[\\/]|\\\\)[^\s，。；]*|\x60[^\x60]*\x60")
_TITLE = re.compile(r"[《「“『\"]([^》」”』\"\r\n]{2,60})[》」”』\"]")
_ID = re.compile(r"[\w.+\- ]{2,60}")
_NOT_NAMES = frozenset((
    "设置 主题 系统 默认 界面 配置 设备 应用 软件 程序 项目 工程 版本 工作区 我的 我们 这个 哪个 当前 现在 最近 "
    "最新 之前 以前 缓存 电脑 桌面 手机 移动 平板 安卓 字体 字号 文件 数据 记忆 用户 内容 需求 进度 进展 "
    "how what where when which why is on in the for project app version my our"
).split())
_EMPTY = frozenset()
_UNDATED = float("-inf")
_TZ = timezone(timedelta(hours=8))

_HISTORY = re.compile(
    r"历史|原文|出处|来源|原先|当时|以前|原来|曾经|过去|上次|之前(?!定下|定的|约定|说好|选定)|(?:改动|修改|变更|更新)前|记录过|时间线|回顾|最早|最初|"
    r"(?:上(?:一|个)?|前一)(?:版|周|个月|月|年)|去年|前年|起初|第一次|\d{4}[./-]\d{1,2}|先后|重复|几次|逐条|追溯|为何|为什么|复盘|撤销|取消|更正|修订|(?<!\d)\d+\s*[年日月]|"
    r"\b(?:history|before|prior|previous(?:ly)?|earlier|last time|timeline|as of|sources?)\b")
_RELATIVE_PAST = re.compile(
    r"(?<![\d一二两三四五六七八九十百千万几数半])[\d一二两三四五六七八九十百千万几数半]+"
    r"(?:\s*个)?\s*(?:分钟|小时|天|日|周|星期|季度|月|年)\s*(?:以|之)?前|"
    r"(?<![a-z0-9_])(?:seconds?|minutes?|hours?|days?|weeks?|months?|years?)\s+ago(?![a-z0-9_])")
_NEGATIVE_CLAUSE = re.compile(r"别|勿|禁止|没|未|不要|不想|不建议|不希望|不打算|不愿|不需要|\b(?:never|not)\b")
_AMBIGUOUS = re.compile(
    r"(?:这|那|本|该|当前|上一个|刚才|先前)(?:个|款|一款|一个)?(?:项目|产品|程序|软件|应用|工程|系统|版本)|"
    r"^(?:它的|那个|这个)|\b(?:this|that|the current) project\b")
_COMPARE = re.compile(r"区别|差异|相比|比较|对比|对照|分别|两(?:端|边|个项目)|和|与|以及|、|\b(?:and|compare|vs|versus|differences?)\b")
_SWITCH = re.compile(r"切(?:换)?(?:回|到)|换到|回到|说回|要的是|改问|换个项目|我(?:问|指|想问)的?是|只(?:说|看|查|问|谈)|"
                     r"\b(?:switch to|only for|instead ask)\b")
_POSITIVE = re.compile(r"^\s*(?:而?是|我指|我(?:要|想)?问|请查|要的是)\s*")
_PROJECT = re.compile(r"项目|工程|工作区|\bproject\b")
_POST_SCOPE = re.compile(r"(?:指的是|说的是|\b(?:for|of)\b)\s*([^,;。?]{2,72})[。?]?$")
_NEGATED = re.compile(r"不要|不想|不用查|别(?:查|看|问|说|谈|聊|管|提)|排除|并非|不(?:是|谈|看|问|查|说|聊)|\b(?:not|excluding)\b")
_PREFIX = re.compile(
    r"^(?:[\s,:]*(?:请问|请|帮我|帮忙|麻烦|查(?:一?下|查)?|看(?:一?下|看)?|回忆(?:一下)?|"
    r"(?:能|可以)?说说|想(?:知道|问|了解)|我想(?:知道|问|了解)|还记得|你记得|记得|我对|关于|针对|问的是|说的是|"
    r"之前(?:定下的|定的是)|目前|现在|最近|最新|我的|我们(?:目前|现在)?在|我们|项目|工作区|工程|"
    r"(?:what is|tell me|show me|for|project)\b))+")
_SEPARATOR = re.compile(r"项目|工作区|工程|[的在|#:,。;()？?/]|最新|最近|现在|当前|目前|默认|是否")
_CURRENT = re.compile(r"最新|最近|刚刚|最后|刚才|当前|目前|现在|今天|\b(?:latest|most recent|current)\b")
_WORK = re.compile(r"进度|进展|状态|做到|完成|发布|更新(?=[了过吗完\s,。.?!]|$)|交付|改动|\b(?:progress|status|release|update)\b")
_DECISION = re.compile(r"约定|决定|定下|定的|确认|偏好|默认|长期|习惯|喜欢|选定|敲定|说好|"
                       r"\b(?:agreed|decided|confirmed|preference|default|prefer)\b")
_REVISED = re.compile(r"取消|改为|停用|推翻|废止|不再|更正|撤回|改用|撤销|\b(?:replaced|cancelled|revoked)\b")
_FILLER = re.compile(
    r"现在|当前|目前|之前|最近|最新|今天|刚才|最后|一次|什么|怎么|多少|如何|哪些|哪个|哪里|哪种|"
    r"是否|可以|应该|需要|为什么|记得|回忆|帮我|请问|告诉我|确认|约定|偏好|决定|长期|说好|选定|敲定|"
    r"默认|使用|用的|定下|定的是|我的|我们|项目|进展|进度|情况|完成|交付|状态|设置|具体|改动|更新|发布|做到|设成|"
    r"尤其是|是啥|哪一种|怎样|再说|查找|看看|查查|关于|查一下|找一下|刚刚|这次|用户偏好|做了|"
    r"[\s,:。;、的了吗呢？?]+|\b(?:what|is|the|my|our|which|for|on|in|a|we|did|"
    r"please|default|agreed|confirmed|decided|preference|project|latest|progress|status|update)\b")
_WORDS = re.compile(r"[\u4e00-\u9fff]{2,}|[a-z][a-z0-9_+-]+|\d+(?:\.\d+)*")


class ScopeFeatures(NamedTuple):
    space: str
    names: frozenset
    projects: frozenset
    body: str
    tags: str
    confirmed: bool
    progress: bool
    recorded: float


class ScopeDecision(NamedTuple):
    top: List[Any]
    reason: str


def _norm(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def _devices(text):
    for m in _DEVICE.finditer(text):
        token = m[0]
        start, end = m.span()
        if token.isascii():
            if (start and text[start-1].isascii() and text[start-1].isalnum()
                    and not text.startswith(("端", "版"), end)):
                continue
            if end < len(text) and text[end].isascii() and text[end].isalpha():
                continue
        elif token == "手机" and text.startswith("号", end):
            continue
        elif token == "桌面":
            if text[max(0, start-2):start] in ("手机", "安卓", "平板"):
                continue
            if end < len(text) and not text.startswith(("端", "版", "软件", "客户端", "程序", "应用", "的", " ", "，", ","), end):
                continue
        if text.startswith(("端", "版"), end):
            end += 1
        yield start, end, _BITS[token]


def _physical(text):
    """Keep explicit devices distinct from an OS's compatible form factors."""
    device = system = 0
    for _, _, (d, s) in _devices(text):
        device |= d
        system |= s
    return device, system


def _platform(text):
    device, system = _physical(text)
    if not device and system & (_ANDROID | _IOS):
        device = _PHONE | _TABLET
    return device, system


def _single_platform(text):
    device, system = _physical(text)
    if (system & (system - 1) or device & (device - 1) or
            (device == _DESKTOP and system & (_ANDROID | _IOS))):
        return None
    if not device and system & (_ANDROID | _IOS):
        device = _PHONE | _TABLET
    return device, system


def _without_platform(text, sep=" "):
    pieces = []
    pos = 0
    for start, end, _ in _devices(text):
        pieces.append(text[pos:start])
        pos = end
    pieces.append(text[pos:])
    return sep.join(pieces)


def _name(raw):
    value = raw.strip(" .-_（）()「」《》“”\"")
    if _DEVICE.search(value):
        # Strip a trailing platform qualifier only. A word beginning with a
        # device token (e.g. a phone-banking product) is a different name.
        for start, end, _ in reversed(list(_devices(value))):
            if end == len(value):
                value = value[:start].rstrip(" .-_（）()")
    if value.endswith(("项目", "工程", "工作区")) or value.startswith(("项目", "工程", "工作区", "project")):
        value = _LABEL.sub("", value).strip()
    if not (2 <= len(value) <= 60) or value in _NOT_NAMES or value.isnumeric():
        return ""
    if not value.isalnum() and not _ID.fullmatch(value):
        return ""
    return value


def _stamp(value):
    try:
        t = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return (t if t.tzinfo else t.replace(tzinfo=_TZ)).timestamp()
    except (ValueError, TypeError, AttributeError, OSError, OverflowError):
        return _UNDATED


def build_scope_features(*, summary="", entities=(), keywords=(), category="", curation_status="",
                         speaker="", status="", modality="", space_id="", recorded_at="") -> ScopeFeatures:
    """Only user-confirmed active long-term statements can receive a confirmation tie-break."""
    labels = [summary[:512] if isinstance(summary, str) else ""]
    if isinstance(entities, (list, tuple)):
        labels.extend(s for s in entities[:16] if isinstance(s, str) and len(s) <= 64)
    stop = len(labels)
    if isinstance(keywords, (list, tuple)):
        labels.extend(s for s in keywords[:8] if isinstance(s, str) and len(s) <= 64)
    body = labels[0].casefold()
    tags = " ".join(labels[1:]).casefold()
    wide = _WIDE.search(body) or _WIDE.search(tags)
    if wide:
        body = unicodedata.normalize("NFKC", body)
        tags = unicodedata.normalize("NFKC", tags)
    anchors, projects = set(), set()
    for i, s in enumerate(labels[1:], 1):
        project = s.endswith(("项目", "工作区", "工程")) or s.startswith(("项目:", "项目：", "工程:", "工作区:"))
        if i < stop or project or s.endswith(("端", "版")):
            name = _name(_norm(s) if wide else s.casefold())
            if name:
                anchors.add(name)
                if project:
                    projects.add(name)
    for s in _TITLE.findall(labels[0][:96]):
        anchors.add(_name(_norm(s) if wide else s.casefold()))
    anchors.discard("")
    if "\\" in body or ":/" in body or "\x60" in body:
        body = _CODE.sub(" ", body)
    if "\\" in tags or ":/" in tags or "\x60" in tags:
        tags = _CODE.sub(" ", tags)
    active = speaker == "user" and status == "active" and modality in ("actual", "current")
    confirmed = active and curation_status == "user_confirmed" and category in ("项目约定", "项目决策", "长期偏好", "个人信息")
    progress = active and category == "项目进展"
    return ScopeFeatures(
        space_id, frozenset(anchors) if anchors else _EMPTY, frozenset(projects) if projects else _EMPTY,
        body, tags, confirmed, progress, _stamp(recorded_at) if confirmed or progress else _UNDATED,
    )


def _correct(head, tail):
    """Carry only an explicit subject in this sentence across a device correction."""
    head = head.strip(" ,;。")
    tail = tail.strip(" ,:")
    if head and _DEVICE.match(tail):
        if _NEGATED.search(head) or _COMPARE.search(head):
            return ""
        return _without_platform(head, ",") + "," + tail
    return tail


def _focus(query):
    """Resolve the last positive scope before interpreting lookup intent."""
    trailing = _POST_SCOPE.search(query)
    if trailing:
        start = query[:trailing.start()]
        if start and not (_NEGATED.search(start) or _DEVICE.search(start) or _TITLE.search(start)):
            query = trailing[1] + ", " + start
    switches = list(_SWITCH.finditer(query))
    if switches:
        switch = switches[-1]
        head = query[:switch.start()]
        # Do not interpret a denied switch as a positive one. A previous
        # clause ending in punctuation does not negate the next clause.
        if _NEGATIVE_CLAUSE.search(re.split(r"[,;。?!]", head)[-1]):
            return ""
        if re.search(r"(?:不|不要|别|不是|不许|\bnot)(?:再|去|再去)?\s*$", head):
            return ""
        query = _correct(head, query[switch.end():])
    negative = _NEGATED.search(query)
    if negative:
        head, tail = query[:negative.start()], query[negative.end():]
        parts = re.split(r"[,;。]", tail, maxsplit=1)
        if len(parts) == 2 and _POSITIVE.match(parts[1]):
            query = _correct(head, _POSITIVE.sub("", parts[1]))
        elif head.rstrip().endswith((",", ";", "。")):
            query = head.rstrip(" ,;。")
        elif not head or _DEVICE.search(tail) or _TITLE.search(tail):
            return ""
    return query


def _topics(text, subject):
    """Require whole query terms; one shared character pair is weak evidence."""
    text = _without_platform(text)
    text = re.sub(r"(?<= )(?:上|里)(?=[^下限])", " ", text)
    if subject:
        text = text.replace(subject, " ")
    terms = set()
    for word in _WORDS.findall(_FILLER.sub(" ", text)):
        if not word.isascii():
            word = word.strip("是把按用要在与有给对请再问哪种吗来查")
        if len(word) >= 2 or word.isnumeric():
            terms.add(word)
    return frozenset(terms)


def _contains(text, term):
    if not term.isascii():
        return term in text
    start = text.find(term)
    while start >= 0:
        end = start + len(term)
        if not (start and text[start-1].isascii() and text[start-1].isalnum()):
            if end == len(text) or not (text[end].isascii() and text[end].isalnum()):
                return True
        start = text.find(term, start + 1)
    return False


def _literal_name(body, subject):
    """A missing label can be corroborated by a full name in a subject slot.

    No substring match of a shorter entity inside a longer title. A literal
    heading, named project or direct platform qualifier supplies boundaries.
    """
    pos = body.find(subject)
    if pos < 0:
        return False
    if pos and not (body[pos-1] in "《「“『\" 在给把是:：，,。；;" or body[:pos].endswith(("项目", "工程", "工作区", "关于"))):
        return False
    end = pos + len(subject)
    tail = body[end:].lstrip()
    return (not tail or tail[0] in "》」”』\"的在:：，,。；;(（"
            or tail.startswith(("项目", "工程", "工作区")) or bool(_DEVICE.match(tail)))


def _sparse_confirmation(f, subject):
    """Keep a user-confirmed rule with unambiguous structured labels alone."""
    if not f.confirmed or subject not in f.names or subject in f.body:
        return False
    if any(_literal_name(f.body, name) for name in f.names if name != subject):
        return False
    platform = _DEVICE.search(f.body)
    return not (_TITLE.search(f.body) or (platform and platform.start()) or "项目" in f.body)


def _row_platform(f, system):
    """Use labels only to fill in missing information, never to reverse the text."""
    d, s = _physical(f.body)
    if not d or (system and not s):
        tag_device, tag_system = _platform(f.tags)
        if not d and s & (_ANDROID | _IOS):
            # A bare Android/iOS mention means either. A compatible explicit
            # device label can narrow the result, never expand or reverse it.
            d = _PHONE | _TABLET
            if (not tag_system or tag_system == s) and tag_device in (_PHONE, _TABLET):
                d = tag_device
        elif not d or d & tag_device:
            d, s = d or tag_device, s or tag_system
    return d, s


def _priority(matches, recent, decision):
    """Priority within one compatible cohort. A signal of revision can veto it."""
    if recent:
        latest = max((f.recorded for _, f in matches if f.progress), default=_UNDATED)
        if latest != _UNDATED:
            return {id(t) for t, f in matches if f.progress and f.recorded == latest}, "latest_progress"
    elif decision:
        revisions = [f.recorded for _, f in matches if f.progress and _REVISED.search(f.body)]
        last = max(revisions, default=None)
        if _UNDATED not in revisions:
            confirmed = {id(t) for t, f in matches if f.confirmed and (last is None or last < f.recorded)}
            if confirmed:
                return confirmed, "user_confirmed"
    return _EMPTY, "scope"


def rerank_scope(query: str, candidates: Sequence[Any], baseline_top: Sequence[Any], *,
                 features: Callable[[Any], ScopeFeatures], score: Callable[[Any], float],
                 recent_history: Sequence[str] = (),
                 conflicted: Optional[Callable[[Any], bool]] = None,
                 tie_key: Optional[Callable[[Any], Any]] = None) -> ScopeDecision:
    """Select original objects only. Caller enforces visibility and conflict expansion.

    Let E(r) be the requested topics matched by row r and B the union over the
    baseline pack. A replacement must be in scope and satisfy B ⊆ E(r), with
    positive topical evidence if the query names a topic. This gives missing
    evidence a veto even when the rival is newer or user-confirmed.

    The caller can use recent history in baseline scoring. It must not silently
    choose a project here when the current question leaves the subject open.
    """
    original = list(baseline_top)
    keep = ScopeDecision(original, "unchanged")
    if not original or len(original) > 3 or not isinstance(query, str) or len(query) > 512:
        return keep
    q = _norm(query)
    if not q or len(q) > 512 or _HISTORY.search(q) or _RELATIVE_PAST.search(q) or _CODE.search(q):
        return keep
    intent = _focus(q)
    focus = _PREFIX.sub("", intent).strip(" ,:")
    if not focus or _AMBIGUOUS.search(intent) or _COMPARE.search(focus):
        return ScopeDecision(original, "ambiguous")
    requested_platform = _single_platform(focus)
    if requested_platform is None:
        return keep
    device, system = requested_platform
    titles = _TITLE.findall(focus)
    if len(titles) > 1:
        return keep
    head = _SEPARATOR.split(_without_platform(focus, "#"), 1)[0].strip()
    subject = _name(titles[0] if titles else head)
    if not subject and (not device or head or titles):
        return keep
    topics = _topics(focus, subject)
    project = bool(subject and _PROJECT.search(intent))
    recent = bool(subject and _CURRENT.search(intent) and _WORK.search(intent))
    decision = bool(subject and _DECISION.search(intent) and not _WORK.search(intent))
    literal_allowed = bool(device or project or titles)
    if not topics and not recent:
        return keep
    old = [features(item) for item in original]
    if not all(isinstance(f, ScopeFeatures) for f in old):
        return keep
    if conflicted and any(conflicted(t) for t in original):
        return ScopeDecision(original, "conflict")
    space = old[0].space
    if any(f.space != space for f in old):
        return ScopeDecision(original, "ambiguous")

    # A repeated summary can occur many times before fusion. Keep this tiny
    # lookup local to one already-filtered request; no cross-request text cache.
    platforms = {}

    def platform(f):
        key = f.body, f.tags
        value = platforms.get(key)
        if value is None:
            value = _row_platform(f, system)
            if len(platforms) < 64:
                platforms[key] = value
        return value

    def competing_name(f):
        return (subject and subject in f.names and len(f.names) > 1 and
                any(n != subject and n not in topics and (n.startswith(subject) or subject not in f.body)
                    and _literal_name(f.body, n) for n in f.names)
                and not _literal_name(f.body, subject))

    def on_scope(f):
        if subject and subject not in f.names and not (literal_allowed and _literal_name(f.body, subject)):
            return False
        if competing_name(f) or (project and f.projects and subject not in f.projects):
            return False
        d, s = platform(f)
        return not ((device and d and not device & d) or (system and s and not system & s))

    def evidence(f):
        return frozenset(term for term in topics if _contains(f.body, term) or _contains(f.tags, term))

    # Preserve a compatible pack whose leading result already has topical
    # evidence unless the user asked for a specific role.
    old_terms = [evidence(f) for f in old]
    compatible = (not topics or bool(old_terms[0])) and all(on_scope(f) for f in old)
    if compatible and not (recent or decision):
        return keep
    incumbent = frozenset().union(*old_terms)
    required = incumbent or topics
    single = next(iter(required)) if len(required) == 1 else None
    # A device alone cannot choose among distinct projects. Require shared
    # labels independent of the requested topic, even in a single space.
    if not subject:
        labels = frozenset.intersection(*(f.names - topics for f in old))
        if not labels or not incumbent:
            return keep

    direct, indirect = [], []
    for item in candidates:
        f = features(item)
        if not f:
            continue
        labeled = subject in f.names
        if subject and not labeled and (not literal_allowed or subject not in f.body):
            continue
        if f.space != space and (labeled or not subject or _literal_name(f.body, subject)):
            return ScopeDecision(original, "ambiguous")
        if project and f.projects and subject not in f.projects:
            continue
        if single:
            if not (_contains(f.body, single) or _contains(f.tags, single)):
                continue
        elif required and not required <= evidence(f):
            continue
        # Agreement between the entity annotation and the body counts
        # regardless of where in the sentence the name occurs. Without a
        # label, still require an explicit subject slot.
        stated = not subject or (labeled and _contains(f.body, subject)) or _literal_name(f.body, subject)
        if not (labeled or stated) or competing_name(f):
            continue
        if not subject and not labels.intersection(f.names):
            return ScopeDecision(original, "ambiguous")
        d, s = platform(f)
        if (device and not device & d) or (system and not system & s):
            continue
        bucket = direct if stated or _sparse_confirmation(f, subject) else indirect
        bucket.append((item, f, d, s))

    context = common_device = common_system = None
    matches = []
    for item, f, d, s in direct or indirect:
        if f.projects:
            context = f.projects if context is None else context & f.projects
            if not context:
                return ScopeDecision(original, "ambiguous")
        if d:
            common_device = d if common_device is None else d & common_device
        if s:
            common_system = s if common_system is None else s & common_system
        matches.append((item, f))
    if not matches:
        return keep
    # Distinct platforms retain their score order. Authority or recency
    # cannot settle which platform the user meant.
    priority, reason = _EMPTY, "scope"
    if common_device != 0 and common_system != 0:
        priority, reason = _priority(matches, recent, decision)
    if compatible and (not priority or id(original[0]) in priority):
        return keep
    order = {id(t): i for i, t in enumerate(original)}

    def key(pair):
        item, f = pair
        uid = id(item)
        return (uid not in priority, -score(item), order.get(uid, len(order)), f.recorded,
                tie_key(item) if tie_key else ())

    new = [item for item, _ in heapq.nsmallest(len(original), matches, key=key)]
    if new[0] is not original[0] and (old_terms[0] or not topics) and on_scope(old[0]):
        # An already relevant answer cannot lose authority, freshness or
        # textual corroboration solely to a high lexical match or stray tag.
        source, target = old[0], features(new[0])
        d, s = platform(source)
        if (not device or device & d) and (not system or system & s):
            if recent and source.progress and (not target.progress or target.recorded < source.recorded):
                return keep
            if decision and source.confirmed and not target.confirmed:
                return keep
        if (subject and _contains(source.body, subject) and not _contains(target.body, subject)
                and not _sparse_confirmation(target, subject)):
            return keep
    if compatible:
        new = [new[0]] + [t for t in original if t is not new[0]][:len(original) - 1]
    if all(a is b for a, b in zip(original, new)) and len(new) == len(original):
        return keep
    if conflicted and any(conflicted(t) for t in new):
        return ScopeDecision(original, "conflict")
    return ScopeDecision(new, reason)
