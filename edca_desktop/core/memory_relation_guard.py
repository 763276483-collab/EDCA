"""One-way narrow exception for explicit, locally scoped conflicting statements.

Only consult after the existing relation classifier reports a contradiction.
Returns a short reason or the empty string. Does not establish equivalence.
Normalized text and label sets are local temporaries, never cached.
"""
from __future__ import annotations

import re
import unicodedata
from typing import NamedTuple

_REASONS = frozenset(('mutually_exclusive_assignment','opposite_polarity',
                    'antonym_attribute_conflict','conflicting_value_same_subject'))
_MARK = r'(?:项目|工程|工作区)'
_MARKED = re.compile(_MARK)
_QUOTES = {'《':'》','“':'”','「':'」','『':'』','【':'】','[':']','"':'"'}
_NAME = re.compile(r'[a-z0-9\u3400-\u9fff][a-z0-9\u3400-\u9fff_. -]{0,32}[a-z0-9\u3400-\u9fff]')
_GENERIC = re.compile(
    r'^(?:不|非|并非|否|无需|跳过|忽略|绕开|避开|除|别|勿|切勿|禁止|过去|以后|现有|最近|上期|下期|'
    r'昨天|今天|前次|后续|前者|后者|旧称|旧名|原名|正在|刚才|之前|身边|同个|另个|代号|名称|甲方|乙方)|'
    r'启用|停用|禁用|打开|关闭|允许|采用|停止|删除|更正|否定|撤回|放弃|恢复|切换|迁移|'
    r'(?<=[a-z0-9\u3400-\u9fff])(?:和|及|与|或|联合)(?=[a-z0-9\u3400-\u9fff])|'
    r'版$|[一二三四五六七八九十0-9]+期$|本次|该|此|这|那|当前|现在|原来|之前|上一个|另一个|其他|其余|我|你|他|全局|所有|各个|共同|统一|默认|'
    r'临时|新旧|旧版|新版|相同|同一|主要|通用|核心|内部|外部|第[一二三四五六七八九十\d]|'
    r'手机|移动端|平板|电脑|桌面|安卓|客户端|服务端|版本|设置|配置|程序|系统|项目|工程|工作区|'
    r'^(?:约定|决策|进展|进度|经验|规定|规则|配置|服务|开发|测试|正式|生产|应用|软件|准备|学习|课堂|预算|计划|主题|通知|时间|活动|产品|'
    r'app|pc|api|sdk|platform|project|default|test|beta|mobile|desktop|ios|mac|android|windows)$')

# Distinct client variants can overlap. The four mobile bits are phone or
# tablet crossed with Android or iOS. Desktops add Windows, macOS and Linux.
_ANY = 127
_DEVICE_LABEL = {}
for _mask, _names in (
        (3, "手机 phone"), (12, "平板 tablet"), (15, "移动 mobile"),
        (1, "安卓手机 android手机"), (4, "安卓平板 android平板"), (8, "苹果平板 ios平板"),
        (5, "安卓 android"), (10, "ios"), (2, "iphone 苹果手机 ios手机"), (8, "ipad"),
        (112, "桌面 电脑 pc desktop"), (16, "windows"), (32, "mac macos"), (64, "linux")):
    _DEVICE_LABEL.update(dict.fromkeys(_names.split(), _mask))
_CLIENT = {w + suffix: mask for w, mask in _DEVICE_LABEL.items() for suffix in ("版", "端")}
_DEVICE_LABEL.update(_CLIENT)
_DEVICE_PART = re.compile(r"[,;:、/|+&\s]+|以及|或|与|和")
_DEVICE_WORD = re.compile("|".join(sorted(_CLIENT, key=len, reverse=True)))

_FIELD = re.compile(
    r'(?:(?:本地|自动|默认|启动时|每周|每月|主要|本次|本期|第[一二三四五六七八九十\d]{1,3}期|'
    r'(?:每|本|下)?(?:周|星期)[一二三四五六日天]){0,3})'
    r'(?P<field>(?:监听|服务)?端口|主题|配色|启动页配色|字体|字号|显示模式|夜间模式|'
    r'(?:消息|桌面|推送)?通知(?:开关)?|开机自启|备份|索引|(?:离线|图片)?缓存(?:大小|上限)?|'
    r'同步间隔|超时时间|导出格式|界面语言|横竖屏|音量|快捷键|启动页|登录提醒|'
    r'语音输入|语音唤醒|语音播报|悬浮窗|侧边栏|屏幕标注|菜单栏|字幕|分屏|工具栏|'
    r'(?:活动|课程|培训|采购)?预算|(?:活动|课程|培训)?负责人|'
    r'(?:培训|课程|活动|报名)?人数|(?:活动|课程|培训)?名额|'
    r'(?:排练|会议|开课|报名|开始|结束|截止|练习|开放)时间|课程时长|课时上限|练习次数|'
    r'(?:会议|活动|培训|上课)地点|(?:报名|签到|课程|会议)提醒|报名入口)')
_SET = re.compile(r'(?:设置为|设定为|改为|改成|切换为|切换成|调整为|调整成|设为|设成|换成|换为|为|是|=|:)')
_ACTION = re.compile(r'(?:(?:启动时|默认|自动|本地)){0,2}(?:开启|打开|关闭|启用|禁用|停用|不再启用|不启用|不使用|使用|保留|禁止|允许)')
_SIMPLE = re.compile(
    r'(?:\d{1,9}(?:\.\d{1,4})?\s*(?:kb|mb|gb|tb|ms|s|秒|分钟|小时|天|周|元|人|名|次|个|台|点|%|课时)?|'
    r'\d{1,2}:\d\d|[a-z][a-z0-9_.+-]{0,17}|'
    r'开启|启用|打开|关闭|停用|禁用|允许|禁止|只读|读写|深色|浅色|暗色|亮色|横屏|竖屏|串行|并行|同步|异步|公开|私密)')
_DANGER = re.compile(
    r'共享|共同|公用|共用|通用|全局|全体|统一|所有|共通|双方|两边|两端|各端|全端|跨端|多端|同步至|同一|其他|'
    r'跨设备|全设备|多设备|跨平台|全平台|多平台|互通|联动|帐号|账号|账户|主机|副机|设备编号|设备id|设备名|终端编号|同机|'
    r'你|我|他们|公司|组织|集团|团队|公共|系统|后台|服务器|网关|'
    r'沿用|原名|旧名|曾用|别名|又称|更名|改名|简称|其实|指的是|但是|不过|而非|不是|'
    r'仅限|例外|除外|除非|不属于|不涉及|无关|排除|若|如果|当且仅当|[?？]')
_FRAME = frozenset(('决定','约定','项目约定','已确认','当前约定','本项目约定','本项目设置','配置如下'))
_TITLE = re.compile(r'^(?:项目约定|项目决策|项目设置)[:]\s*')
_HEAD = re.compile(r'^([^,;:。\n]{2,52})[,;:]\s*(.+)$',re.S)
_FIELD_LABEL = re.compile(r'^'+_MARK+r'(?:名称(?:为|是)|[:#])\s*([^,;:。\n]{2,40})[,;:]\s*(.+)$',re.S)
_HEAD_DEVICE = re.compile(r'^(.+?'+_MARK+r')(?:的)?\s*([a-z\u3400-\u9fff]{2,12})$')

_EVENT_FIELD = re.compile(r'预算|负责人|人数|名额|课时|课程|报名|培训|会议|练习|排练|地点|签到|开放时间|活动|开课')
_SEP = re.compile(r'[，,；;：:]')
_ALIAS = re.compile(
    r'又称|又名|别称|别名|简称|代称|曾称|原名|曾用|原称|旧名|旧称|新名|更名|改名|也叫|'
    r'也称|俗称|合并|重命名|共用|共享|同一|又叫|即是|原项目|对应关系|alias|a\.k\.a|formerly')
_NEUTRAL = frozenset('项目 配置 默认配置 界面设置 主题 规则 项目约定 项目决策 项目进展 项目设置 项目规则 进展 进度 设置 名额 计划 日程 时间 约定 任务 开关 开启 关闭 活动 通知 备份'.split())


class _Scope(NamedTuple):
    project: str
    client: int
    fields: tuple
    labels: set
    other_names: set
    owner: str


def _norm(text):
    return re.sub(r"[ \t]+", " ", unicodedata.normalize("NFKC", text).casefold().strip())


def _unquote(text):
    if len(text) >= 2 and _QUOTES.get(text[0]) == text[-1]:
        return text[1:-1].strip(), True
    return text, False


def _key(text):
    return re.sub(r"[ _.-]+", "", text)


def _label(text):
    text, _ = _unquote(text)
    marked = bool(_MARKED.search(text))
    text = re.sub(r"^" + _MARK + r"[:# ]*|" + _MARK + r"$", "", text).strip()
    text, _ = _unquote(text)
    if _NAME.fullmatch(text) and not _GENERIC.search(text):
        return _key(text), marked
    return "", False


def _labels(entities, keywords):
    names, marked, raw = set(), set(), set()
    allowed = _ANY
    for tags in (entities, keywords):
        if tags is None:
            continue
        if not isinstance(tags, (tuple, list)) or len(tags) > 32:
            return None
        for value in tags:
            if not isinstance(value, str) or len(value) > 72:
                return None
            item = _norm(value)
            if _ALIAS.search(item) or _DANGER.search(item):
                return None
            raw.add(_key(item))
            # Labels can veto contradictory scope, never prove separation alone.
            for part in _DEVICE_PART.split(item):
                allowed &= _DEVICE_LABEL.get(part, _ANY)
            for hit in _DEVICE_WORD.finditer(item):
                allowed &= _CLIENT[hit[0]]
            name, explicit = _label(item)
            if name:
                names.add(name)
                if explicit:
                    marked.add(name)
    if not allowed or len(marked) > 1:
        return None
    return names, marked, raw, allowed


def _local_fields(body):
    """Every clause needs a local interpretation. An unrelated suffix may
    itself mention a shared resource or give the true contradictory claim.
    """
    if _DANGER.search(body):
        return ()
    parts = re.split(r"[,;。\n]+", body.strip(" ,;。!."))
    if not 1 <= len(parts) <= 5:
        return ()
    fields = []
    for part in parts:
        s = part.strip()
        if s in _FRAME:
            continue
        s = re.sub(r"^(?:并且|同时|另外)?(?:本项目|该项目|本端|本客户端)?的?", "", s).replace(" ", "")
        action = _ACTION.match(s)
        if action:
            field = _FIELD.fullmatch(s[action.end():])
            if not field:
                return ()
        else:
            field = _FIELD.match(s)
            op = field and _SET.match(s, field.end())
            if not op:
                return ()
            v = s[op.end():]
            named = field["field"].endswith(("负责人", "地点"))
            if not _SIMPLE.fullmatch(v) and not (named and re.fullmatch(r"[\u3400-\u9fff]{2,5}", v)):
                return ()
        fields.append(field["field"])
    return tuple(fields)


def _specific(term):
    return term not in _NEUTRAL and term not in _DEVICE_LABEL and not _FIELD.fullmatch(term)


def _parse(text, entities, keywords):
    body = _TITLE.sub("", _norm(text), count=1)
    field = _FIELD_LABEL.match(body)
    hit = field or _HEAD.match(body)
    labels = hit and _labels(entities, keywords)
    if not labels:
        return None
    names, marked, raw, allowed = labels
    head, body = hit[1].strip(), hit[2].strip()
    project, client = "", 0
    if not field and head in _CLIENT:
        client = _CLIENT[head]
    else:
        combo = _HEAD_DEVICE.fullmatch(head)
        if combo and combo[2] in _CLIENT:
            head, client = combo[1], _CLIENT[combo[2]]
        if not field:
            head = re.sub(r"^(?:关于|针对|在)", "", head)
            head = re.sub(r"(" + _MARK + r")(?:里|中|内)$", r"\1", head)
        tagged = bool(field or _MARKED.search(head))
        head = re.sub(r"^" + _MARK + r"\s*|(?:这个)?" + _MARK + r"$", "", head).strip()
        name, quoted = _unquote(head)
        if (not _NAME.fullmatch(name) or _GENERIC.search(name) or name.isnumeric()
                or _DANGER.search(name)):
            return None
        project = _key(name)
        if not tagged:
            if project not in marked:
                return None
        elif not (field or quoted or project in names):
            return None
        if marked - {project} or (project not in names and any(map(_specific, names))):
            return None
        next_head = _HEAD.match(body)
        if next_head and next_head[1].strip() in _CLIENT:
            if client:
                return None
            client, body = _CLIENT[next_head[1].strip()], next_head[2].strip()
    if client and not (client & allowed):
        return None
    fields = _local_fields(body)
    if not fields:
        return None
    owner = project or next(iter(marked), "")
    other = {w for w in names | raw if _specific(w) and not (owner and _label(w)[0] == owner)}
    return _Scope(project, client, fields, raw, other, owner)


def _possible_alias(x, y):
    if x in y or y in x or x.isascii() != y.isascii():
        return True
    if x.isascii() and min(len(x), len(y)) <= 2:
        return True
    if len(x) == len(y) and sum(a != b for a, b in zip(x, y)) <= 1:
        return True
    return sorted(x) == sorted(y) or (len(x) >= 4 and x[:4] == y[:4])


def disjoint_scope_reason(text_a, entities_a, text_b, entities_b, *,
                          keywords_a=None, keywords_b=None, reason=""):
    """Return a narrow exception to an existing conflict, or defer unchanged."""
    if reason not in _REASONS:
        return ""
    if any(not isinstance(t, str) or len(t) > 640 or not _SEP.search(t) for t in (text_a, text_b)):
        return ""
    a = _parse(text_a, entities_a, keywords_a)
    b = a and _parse(text_b, entities_b, keywords_b)
    if not b or len(a.fields) != len(b.fields) or a.other_names & b.other_names:
        return ""
    if not all(x.endswith(y) or y.endswith(x) for x, y in zip(a.fields, b.fields)):
        return ""
    x, y = a.project, b.project
    if x and y and x != y:
        if _possible_alias(x, y) or any(x in t for t in b.labels) or any(y in t for t in a.labels):
            return ""
        return "distinct_explicit_projects"
    if x == y and a.owner == b.owner and a.client and b.client and not (a.client & b.client):
        if not any(_EVENT_FIELD.search(w) for w in a.fields + b.fields):
            return "separate_explicit_clients"
    return ""
