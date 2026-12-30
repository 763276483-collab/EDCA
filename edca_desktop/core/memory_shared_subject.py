"""One shared setting can contradict another despite different document or service IDs.

Inspect only the distinct_subject_identifiers early exit. A whole-record
conflict is inappropriate when the text also contains a second local fact.
"""
from __future__ import annotations

import re

from .memory_relation_guard import _GENERIC, _unquote

_BREAK = re.compile(r"[,，。；;：:\n]")
_JOIN = re.compile(r"[0-9.] +[0-9.]|[A-Za-z] +[A-Za-z0-9]|[\u3400-\u9fff] +[\u3400-\u9fff]")
_REF = re.compile(
    r"(?P<role>(?:来源)?记录|工单|模块|组件|服务|节点)(?:编号|号)?#?"
    r"(?P<id>(?P<family>(?:[a-zA-Z]|SVC|MOD|REF|JOB)[-_]?)[0-9]{1,3})")
_NEUTRAL = frozenset("设置 默认设置 规则 约定 配置 参数 项目约定 项目决策 项目进展 共享配置 全局配置".split())
_ORG = r"(?:(?:全公司|全校|全集团|公司|集团|学校|组织)的?(?:统一|共用|共享|公用)|(?:所有|全部)项目的?(?:共用|共享|公用))"
_PROJECT = r"(?P<name>.{1,28})?项目(?P<scope>所有模块共用|统一|全局|共享|共用|公用)"
_RESOURCE = r"后台|网关|总网关|登录网关|认证网关|数据库|门户|报名系统|排课系统|课程平台|服务平台|通知服务|资料库"
_OWNER = re.compile(r"(?:(?P<org>" + _ORG + r")|" + _PROJECT + r")(?:的?(?P<resource>" + _RESOURCE + r"))?")

_PORTS = frozenset(("端口", "监听端口", "服务端口"))
_UNITS = {
    "总预算": ("元",), "预算": ("元",), "活动预算": ("元",),
    "名额": ("人",), "报名名额": ("人",), "培训名额": ("人",), "活动名额": ("人",),
    "缓存上限": ("KB", "MB", "GB", "TB"), "超时时间": ("ms", "秒", "分钟"),
    "课时上限": ("小时", "分钟"), "课程时长": ("小时", "分钟"),
}
_ENUM = {
    "主题": {"浅色": 0, "亮色": 0, "深色": 1, "暗色": 1},
    "访问模式": {"只读": 0, "读写": 1},
    "导出格式": {x: x for x in ("csv", "pdf", "xlsx", "png", "json", "svg")},
}
_ENUM["配色"] = _ENUM["默认主题"] = _ENUM["主题"]
_FIELDS = sorted(_PORTS | _UNITS.keys() | _ENUM.keys(), key=lambda w: (-len(w), w))
_SET = re.compile(r"(" + "|".join(_FIELDS) + r")(设置为|设定为|设为|设成|调整为|改为|改成|是|为|=)(.{1,18})")
_TOGGLE = re.compile(r"(开启|启用|打开|关闭|停用|禁用)(自动备份|备份|消息通知|报名提醒|通知)")


def _title(raw):
    name, quoted = _unquote(raw)
    if (quoted and re.fullmatch(r"[a-zA-Z]{2,26}|[\u3400-\u9fff]{2,12}", name)
            and not _GENERIC.search(name.lower())):
        return name
    return ""


def _setting(text):
    toggle = _TOGGLE.fullmatch(text)
    if toggle:
        return (toggle[2], "toggle", ""), toggle[1] in ("开启", "启用", "打开")
    m = _SET.fullmatch(text)
    if not m:
        return None
    field, op, raw = m.groups()
    if field in _PORTS:
        if re.fullmatch(r"[0-9]{1,5}", raw) and 1 <= int(raw) <= 65535:
            return (field, op, ""), int(raw)
    elif field in _UNITS:
        n = re.fullmatch(r"([0-9]{1,10})(?:\.([0-9]{1,3}))?([^0-9]+)", raw)
        if n and n[3] in _UNITS[field] and (n[3] != "人" or not n[2]):
            # Exact decimal equality. Never infer a conflict across units.
            return (field, op, n[3]), (int(n[1]), (n[2] or "").rstrip("0"))
    else:
        value = _ENUM[field].get(raw.lower())
        if value is not None:
            return (field, op, ""), value
    return None


def _witness(text, entities, keywords):
    if (not isinstance(text, str) or len(text) > 320
            or not any(x in text for x in ("共用", "共享", "统一", "全局", "公用"))):
        return None
    text = text.replace("\t", " ").replace("\r\n", "\n").strip(" \n")
    if _JOIN.search(text):
        return None
    parts = _BREAK.split(text.removesuffix("。").replace(" ", ""))
    if len(parts) not in (2, 3):
        return None
    ref = _REF.fullmatch(parts[-2])
    owner = _OWNER.match(parts[-1])
    if not ref or not owner or not (owner["resource"] or owner["scope"] == "全局"):
        return None
    assignment = _setting(parts[-1][owner.end():].removeprefix("的"))
    if not assignment:
        return None
    key, value = assignment
    title = ""
    labels = {ref[0], ref["id"], key[0], owner[0], owner["resource"], owner["org"]}
    if len(parts) == 3:
        heading = re.fullmatch(r"(?:(.+)项目|项目(.+))", parts[0])
        title = heading and _title(heading[1] or heading[2])
        if not title:
            return None
        labels.add(parts[0])
    if not owner["org"]:
        name = owner["name"] or ""
        if not name and owner["scope"] != "全局":
            return None
        project = title if name in ("", "本", "该", title) else _title(name)
        if not project or (title and title != project):
            return None
        title = project
    if title:
        labels.update((title, title + "项目"))
    # Labels can veto a scope. They cannot manufacture a shared subject.
    labels.update(_NEUTRAL)
    for tags in (entities, keywords):
        if tags is None:
            continue
        if not isinstance(tags, (list, tuple)) or len(tags) > 32:
            return None
        if any(not isinstance(t, str) or len(t) > 72 or t.strip() not in labels for t in tags):
            return None
    return (title, ref["role"], ref["family"], owner["org"], owner["scope"], owner["resource"], key), value


def shared_subject_conflict(text_a, entities_a, text_b, entities_b, *,
                            keywords_a=None, keywords_b=None, reason=""):
    """Require two complete matching scope and field keys but different canonical values."""
    if reason != "distinct_subject_identifiers":
        return False
    a = _witness(text_a, entities_a, keywords_a)
    b = a and _witness(text_b, entities_b, keywords_b)
    return bool(b and a[0] == b[0] and a[1] != b[1])
