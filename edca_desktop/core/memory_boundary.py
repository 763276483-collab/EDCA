"""Conservative project isolation for automatic delivery only.

The parser recognizes complete, marked subjects, not an arbitrary substring
before 项目. A prefix, subject and remaining request must each be explainable.
This predicate is not authorization. Apply it only to already visible rows.
"""
from __future__ import annotations

import re
import unicodedata
from typing import NamedTuple, Optional

from .memory_scope import (
    ScopeFeatures, _ANDROID, _DESKTOP, _IOS, _PHONE, _TABLET,
    _DEVICE, _contains, _devices, _name, _physical, _single_platform, _without_platform,
)


def _norm(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


_MARK = r"(?:项目|工作区|工程)"
_OTHER = re.compile(_MARK)
_PAIRS = {"《":"》", "“":"”", "「":"」", "『":"』", "【":"】", '"':'"'}
_QUOTES = "".join(_PAIRS) + "".join(_PAIRS.values())
_TITLE = re.compile(rf"([{''.join(_PAIRS)}])([^{_QUOTES}\n]{{2,48}})([{''.join(_PAIRS.values())}])")
_NAME = re.compile(r"[a-z0-9\u3400-\u9fff][a-z0-9\u3400-\u9fff.+_ -]{0,46}[a-z0-9\u3400-\u9fff]")
_SUFFIX = re.compile(r"\s*(?:这(?:一)?个|这项)?\s*" + _MARK)
_LABEL = re.compile(r"(?:这(?:一)?个|这项)?\s*" + _MARK + r"\s*[:#]?\s*$")
_FIELD = re.compile(_MARK + r"(?:\s*[:#]\s*|名称(?:是|为)|\s+)")
_NAMED = re.compile(r"(?:名叫|名为|名称为)\s*([a-zA-Z0-9\u3400-\u9fff.+_ -]{2,48}?)\s*的\s*" + _MARK)
_MEMORY = re.compile(r"记得|回忆|提醒我|约定|定下|说好|敲定|选定|我(?:们)?的偏好")
_CODE = re.compile(r"(?<![a-z0-9_.+-])([a-z][a-z0-9_.-]{1,31})(?=\s*(?:这个|这一个|这项)?" + _MARK + r")", re.I)
_GENERIC = frozenset("这个 那个 哪个 我的 我们 当前 之前 以前 原来 其他 其它 一些 几个 默认 项目 工作区 工程 配置 设置 功能 计划 经理 负责人 版本 进度 进展 任务 项目经理 app api sdk ide ui web pc".split())


def _words(text):
    words = sorted(set(text.split()), key=lambda x: (-len(x), x))
    return re.compile("|".join(re.escape(x) for x in words))


_LIMIT_WORDS = ("只查 仅查 只看 仅看 只回忆 仅回忆 只查询 仅查询 只查看 仅查看 "
                "只检索 仅检索 只搜索 仅搜索 只用 仅用 仅限 只限 只想查 只想看 只说 仅说 "
                "只想知道 仅想知道 只想问 只想了解 只告诉我 只提醒我 只根据 仅根据 只从 仅从")
_MEMORY_SOURCE = ("从 本地记忆 个人记忆 长期记忆 我的记忆 记忆库 记忆里 记忆中 里 中 找 翻查 提取")
_EXCLUSIVE = _words(_LIMIT_WORDS)


_NO_PUBLIC = (
    r"(?:(?:请|先)?(?:不要|不需要|不用|不许|不得|不|别|禁止|无需|拒绝|避免|勿)"
    r"(?:(?:查|查询|用|使用|参考|引用|检索|搜索|混入|引入|结合|查看|加上|纳入|采纳|依据|带|接入|去)?"
    r"(?:任何)?(?:外部|外面|网上|公共|公开|外网|网络|其他来源|第三方|互联网)(?:的)?"
    r"(?:资料|数据|来源|信息|记忆|经验|建议|内容|知识库|知识|查|找)?"
    r"|(?:联网|上网)(?:查|找|查找|查询|搜索|检索)?)"
    r"|(?:只|仅)(?:能)?(?:用|看|查|检索|使用|参考|引用)(?:本地|个人|自己|我的)(?:记录|记忆|数据|资料|内容))")
_LOCAL_ONLY = re.compile(_NO_PUBLIC + r"|\b(?:local only|no external (?:data|sources?)|no web)\b", re.I)
_TRAILING_LOCAL = re.compile(r"[,;。?!]\s*" + _NO_PUBLIC + r"$")


def exclusive_request(text):
    return bool(_EXCLUSIVE.search(text) or _LOCAL_ONLY.search(text))


_INTRO = _words(
    _LIMIT_WORDS + " " + _MEMORY_SOURCE + " 请 请问 麻烦 麻烦你 能不能 能否 能 可以 帮忙 帮我 给我 替我 我想 我们想 想 知道 想问 问问 了解 "
    "我说的是 我指的是 回忆 问 看 看看 查看 查询 查 查查 记得 还记得 你记得 说说 告诉我 讲讲 提醒我 介绍 确认 说明 "
    "整理 梳理 总结 列出 问下 一下 关于 针对 在 我的 我们 我们的 现在 目前 当前 最近 最新")
_TOPIC = _words(
    "约定 决定 偏好 规则 要求 限制 设定 选项 配置 设置 默认值 方案 规范 参数 工作流 使用方式 "
    "进度 进展 状态 完成 发布 交付 迭代 更新 版本 计划 安排 待办 里程碑 下一步 "
    "界面 背景 主题 配色 颜色 字体 字号 样式 快捷键 端口 路径 目录 位置 权限 开关 "
    "功能 同步 通知 启动 备份 频率 存储 导出 导入 主色调 语言 数据库 名称 帐号 账号 授权 登录 负责人")
_REQUEST = _words(
    "我 我们 我的 我们的 我想 想 知道 了解 记得 提醒我 告诉我 看看 一下 当前 现在 目前 最近 最新 "
    "具体 相关 使用 采用 用 确认 决定 已经 已 需要 要 固定 默认 定 定下 选定 说好 定的 定成 选的 选 过 里 中 内 关于 "
    "哪些 哪个 多少 怎么样 什么 怎么 如何 是否 哪一种 哪种 为什么 怎么办 在哪 哪 里 上 是 的 还有 有 "
    "能 能否 可以 还 到 了 呢 吗 吧 被 正在 支持 允许 开启 启用 禁用 关闭 打开 调整 改成 更改为 换成 分配 谁 多久 一次 对 在 了没有 "
    "不支持 不允许 不需要 不能用 未启用 不启用 禁止 不要打开 不要开启")


def _positive(text, topic=False):
    pos, found = 0, False
    while pos < len(text):
        if text[pos] in " ,:":
            pos += 1
            continue
        word = _TOPIC.match(text, pos) if topic else None
        if word:
            found = True
        else:
            word = (_REQUEST if topic else _INTRO).match(text, pos)
        if not word:
            return False
        pos = word.end()
    return found or not topic


def _explicit_field(text):
    """A possessive inside a name can also start the question. Never guess."""
    options = []
    for i, char in enumerate(text[:49]):
        if i < 2 or char not in "的 ,:":
            continue
        token, tail = text[:i], text[i:]
        if not _NAME.fullmatch(token.casefold()) or _OTHER.search(token):
            continue
        if _positive(_without_platform(tail.casefold()), topic=True):
            options.append((token, tail))
        if char != "的":
            break
    return options[0] if len(options) == 1 else None


def _subject(q):
    if any(ch in q for ch in _QUOTES):
        title = _TITLE.search(q)
        if not title or _PAIRS[title[1]] != title[3]:
            return None
        left, right = q[:title.start()], q[title.end():]
        if any(ch in left + right for ch in _QUOTES):
            return None
        front, tail = _LABEL.search(left), _SUFFIX.match(right)
        if bool(front) == bool(tail):
            return None
        return left[:front.start()] if front else left, title[2].strip(), right[tail.end():] if tail else right
    named = _NAMED.search(q)
    if named:
        return q[:named.start()], named[1].strip(), q[named.end():]
    field = _FIELD.search(q)
    if field:
        result = _explicit_field(q[field.end():])
        if result:
            return q[:field.start()], *result
        return None
    token = _CODE.search(q)
    if token:
        raw = token[1]
        # A run of unmarked Han characters may be a role, a domain, an
        # instruction, or a project. An identifier has visible boundaries.
        if not _MEMORY.search(q):
            return None
        tail = _SUFFIX.match(q, token.end())
        if tail:
            return q[:token.start()], raw, q[tail.end():]
    return None


def _consistent(d, s):
    if d & (d-1) or s & (s-1):
        return False
    if d and s:
        return bool(d & (_PHONE | _TABLET) if s & (_ANDROID | _IOS) else d & _DESKTOP)
    return True


_DATE = re.compile(
    r"^(?:记录于|日期[:：])?\s*[\[【(（]?(?:\d{4}[年./-])?\d{1,2}[月./-]\d{1,2}日?"
    r"(?:[ t]\d{1,2}:\d\d(?::\d\d(?:\.\d+)?)?(?:z|[+-]\d\d:\d\d)?)?[\]】)）:：，, ]*")
_LEAD = _words(
    "请 名称为 名称是 用户的 用户本人 用户 当前 关于 针对 目前 我的 我们的 我们 这个 该 为 在 对 把 给 将 已确认 确认 使用 开发 维护 "
    "项目 工程 工作区 项目约定 项目决策 项目进展 明确 要求 现在 已 已经 完成 决定")
_NARRATIVE = _words(
    "用户 用户本人 我 我们 对 给 在 为 把 将 让 关于 针对 目前 当前 正在 最近 刚 刚刚 近期 "
    "这次 这一次 本次 上次 今天 昨天 本周 这周 上周 本月 上月 上个月 先前 此前 之前 随后 已 已经 "
    "曾 尚未 还没 未 没有 建议 不建议 要求 明确 决定 确定 确认 计划 希望 准备 承诺 主张 "
    "保留 修改 新增 建立 创建 检查 发布 维护 验证 完成 调整 处理 修复 更新 禁止 不要 改动 动 使用")
_VERB = re.compile(r"(?:把|在|将|关于|针对|给|为|对|让|确定|确认|决定|希望|完成|调整|修改|检查|验证|修复|发布|更新|维护|启用|停用|改动|动|使用)$")
_RIGHT = re.compile(
    r"(?:[ :;!?。()，。：；]|的|在|已|用|里|内|保持|开发|要求|暂时|项目|工程|工作区|默认|目前|现在|当前|最新|最近|仍|版本|本次|"
    r"要|应|暂|需|支持|使用|保留|决定|主题|进度|计划|设置|配置|约定|采用|完成|确认|开启|关闭|启用|"
    r"禁用|禁止|改为|不支持|不允许|不需要|不再|不要|未启用|中|将|于|是|也|尚未|已经)")
_SELF = re.compile(r"(?:本|该|这个|当前)" + _MARK)
_WRAPPER = re.compile(r"^[\[【]?(?:项目约定|项目决策|项目进展|融合摘要[,，]非逐字引用)[\]】,，:： ]+")


_SPARSE = _words(
    "本项目 该项目 这个项目 当前 用户 我 我们 本人 团队 本次 现在 目前 已经 已确认 默认 确认 服务端口 "
    "要求 需要 允许 决定 禁止 不再 先 保持 保留 使用 开启 停用 关闭 定时 自动 选择 采用")
_STAMP = re.compile(
    r"^(?:(?:当|上|本|近)(?:周|月|年|季度)|(?:今|昨)(?:日|天)|近[期日]|最近|本次|"
    r"最新(?:进展|记录)|记录|备注|上次|当时|此前)[ ,:，：]+")
_ASSIGN = re.compile(
    r"(?:设为|定为|置为|显示为|默认为|更改为|改为|选为|命名为|采用|选择|使用|"
    r"等于|换成|改成|设置成|设成|=|为)$")
_PROPERTY = re.compile(
    r"^[》”」』】\" ]*(?:项目|工程|工作区|的)(?:里|中|内|上)?[，,：: 的上]*$")
_COMPONENT = re.compile(r"(?:功能|模块|面板|组件|按钮|插件|应用|选项|界面|菜单|入口)")
_DIRECT_ACTION = re.compile(r"(?:更新|调整|启用|关闭|禁用|打开|新增|支持|完成|修复)$")


def _part(body, index, alias, n):
    left, tail = body[:index].rstrip(), body[index + len(alias):].lstrip()
    quoted = left and tail and _PAIRS.get(left[-1]) == tail[0]
    context = left[:-1].rstrip() if quoted else left
    right = tail[1:].lstrip() if quoted else tail
    if _SUFFIX.match(right):
        return False
    if _ASSIGN.search(context):
        return True
    if n not in context:
        return False
    link = context.rsplit(n, 1)[1]
    if _DIRECT_ACTION.search(link.rstrip("了 ")):
        return True
    if not quoted and _positive(alias, topic=True):
        # A labelled preference or control can be the property of the subject.
        return not _OTHER.search(_SELF.sub("", right))
    plain = _without_platform(link)
    direct = _PROPERTY.fullmatch(plain) or (plain != link and not plain.strip("》”」』】\" 的上"))
    return bool(direct and (not quoted or _COMPONENT.match(right)))


def _competing(f, n):
    """Every mention of a second entity must be explainable as a component."""
    for alias in f.names:
        if not alias or alias == n:
            continue
        body = f.body.replace(n, " ") if alias in n else f.body
        if not _contains(body, alias):
            continue
        if n in alias:
            return True
        pos = body.find(alias)
        while pos >= 0:
            if not _part(body, pos, alias, n):
                return True
            pos = body.find(alias, pos + len(alias))
    return False


def _intro(text, corroborated):
    if not text:
        return True
    text = _STAMP.sub("", _WRAPPER.sub("", _DATE.sub("", text.strip())))
    pos = 0
    narrative = corroborated and _VERB.search(text.rstrip(" ,:，："))
    while pos < len(text):
        if text[pos] in " ,:，：":
            pos += 1
            continue
        word = _LEAD.match(text, pos) or (narrative and _NARRATIVE.match(text, pos))
        if not word:
            return False
        pos = word.end()
    return True


_CLAUSE = re.compile(r"[，,;；。！？]")
_ADJUNCT = re.compile(r"(?:后|时|期间|以来|结束|之前|之后|完成|完毕)$")
_TRANSFER = re.compile(r"例如|参考|链接|模板|抄(?:录|送)|借鉴|类似|引用|样例|迁移|导入|来源|来自|模仿|移植|其他|另一个")


def _introduced(left, labeled, titled):
    if _intro(left, labeled or titled):
        return True
    if not (labeled or titled):
        return False
    # In a prose record the lead may contain a time adjunct before the
    # main clause. Never discard another named project or source attribution.
    parts = _CLAUSE.split(left)
    if len(parts) < 2:
        return False
    prefix = " ".join(parts[:-1]).strip()
    if (_OTHER.search(prefix) or _TITLE.search(prefix) or _TRANSFER.search(prefix)
            or not _ADJUNCT.search(prefix)):
        return False
    return _intro(parts[-1], True)


_SOURCE_ONLY = re.compile(
    r"占位|代称|举例|示例|例子|收件|抄送|接收方|通知对象|仅供|仅为|"
    r"(?:用(?:来|于)|作为|复制了?|是)(?:举例|对照|演示|参考|范例|样例|编号|署名|素材来源)|"
    r"(?:属于|归|由|给)(?:前者|后者|对方|他方)|"
    r"(?:负责|只|仅)(?:通知|转达|转交|传达|提供素材)|另有独立|实际采用")
_ROLE = _words(
    "请 用户 我 我的 我们 本人 当前 之前 原来 目前 最近 本次 已 已经 当时 需要 要求 开始 允许 "
    "默认 相关 还 新 新版 旧 原先 最新 最终 之前 原有 以前 常用 选择 在 里 内 上 中 了 决定 确定 "
    "确认 完成 希望 设定 直接 重新 再次 原本 本来 特意 总是 继续 计划 调整 采用 保留 保持 修改 更改 更新 指定 要求 使用 采用 支持 不再 自己 一样 相同 和 未 不 不用 不使用 不允许 向 一直 不要 也 在此 同样 "
    "启动 关闭 启用 开启 禁止 改为 变更 允许 可以 由 给 对 于 将 为 是 给出 有 该 本 这个 项目 工程 工作区 的")


_POSSESSIVE = re.compile(r"的\s*(?=" + _TOPIC.pattern + "|" + _DEVICE.pattern + ")")


def _role_prefix(text, known):
    if not text:
        return True
    # A preceding feature may be an explicitly labelled component.
    if any(text == w or text.startswith(w) and _COMPONENT.match(text[len(w):]) for w in known):
        return True
    text = _without_platform(text)
    pos = 0
    while pos < len(text):
        if text[pos] in " ,:，：":
            pos += 1
            continue
        token = _ROLE.match(text, pos) or _TOPIC.match(text, pos) or _SPARSE.match(text, pos)
        if not token:
            return False
        pos = token.end()
    return True


def _unresolved_owner(tail, known=(), sparse=False):
    """Check subsequent subjects even when an exact-looking tag is stale."""
    if _SOURCE_ONLY.search(tail):
        return True
    for i, clause in enumerate(_CLAUSE.split(tail)):
        text = clause.strip(" ,:，：")
        if not text:
            continue
        if (i or sparse) and _DEVICE.search(text):
            # A new owner before a device mention can silently change the
            # meaning of the second clause, even without project metadata.
            first = next(_devices(text), None)
            if first and not _role_prefix(text[:first[0]].rstrip(), known):
                return True
        # One prefix test is enough. Every earlier possessive is a prefix
        # of the last one. Avoid rescanning long, repeated clauses.
        if "的" not in text:
            continue
        marker = max(_POSSESSIVE.finditer(text), key=lambda m: m.start(), default=None)
        if marker and marker.start() and not _role_prefix(
                text[:marker.start()].strip(" ,:，："), known):
            return True
    return False


def _subject_end(tail):
    if tail.startswith((".", "_", "+", "-")):
        return False
    if not tail or (_DEVICE.match(tail) and next(_devices(tail), (None,))[0] == 0):
        return True
    token = _RIGHT.match(tail) or _TOPIC.match(tail)
    if not token:
        return False
    rest = tail[token.end():]
    if rest and token[0] in ("设置", "计划", "配置", "主题", "默认"):
        return bool(_RIGHT.match(rest) or _TOPIC.match(rest) or _REQUEST.match(rest))
    return True


def _stated(body, name, corroborated, known=()):
    pos = body.find(name)
    if pos < 0:
        return False
    left, right = body[:pos], body[pos + len(name):]
    paired = bool(left and right and _PAIRS.get(left[-1]) == right[0])
    if paired:
        left, right = left[:-1], right[1:]
    mark = _SUFFIX.match(right)
    if not _introduced(left, corroborated, paired and bool(mark)):
        return False
    if mark:
        right = right[mark.end():]
    if not paired and not _subject_end(right.lstrip()):
        return False
    # A second marked subject vetoes the row before more expensive checks.
    if _OTHER.search(_SELF.sub("", right)):
        return False
    if any(t[2].strip() != name and (t[1] == "《" or _SUFFIX.match(right[t.end():]))
           for t in _TITLE.finditer(right)):
        return False
    return not _unresolved_owner(right, known)


# For explicitly named projects, a project match alone cannot explain a
# question about a particular property (port, theme, progress, ...). Use
# only well-defined terms. Leave general questions to ordinary ranking.
_FACETS = (
    ("端口", "端口号", "port"), ("主题", "配色", "主色调", "深色模式", "暗色模式"),
    ("字号", "字体大小"), ("快捷键", "热键"), ("路径", "目录"),
    ("负责人", "由谁负责"), ("权限", "授权"), ("进度", "进展", "里程碑", "已完成", "已发布", "交付"),
    ("开关", "启用", "开启", "关闭", "禁用"), ("备份", "备份频率"),
    ("通知", "提醒"), ("登录", "登陆"), ("语言", "语种"))


class ProjectBoundary(NamedTuple):
    name: str
    device: int
    system: int
    facets: tuple = ()

    def matching_spaces(self, spaces) -> frozenset:
        n = self.name
        labels = (n, n + "项目", n + " 项目", "项目:" + n, "项目: " + n, "《" + n + "》")
        return frozenset(sid for sid, sp in spaces.items() if sp.get("kind") == "project"
                         and isinstance(sp.get("name"), str) and _norm(sp["name"]) in labels)

    def accepts(self, f: ScopeFeatures, tags: frozenset, named_spaces=()) -> bool:
        if not f or not self.name:
            return False
        n = self.name
        stated = n in f.body
        if not stated and n not in f.names and f.space not in named_spaces:
            return False
        if f.projects and (n not in f.projects or len(f.projects) != 1):
            return False
        if stated:
            # Entity processing can strip a genuine platform-like suffix.
            # Restore corroboration only with the exact original tag.
            labeled = n in f.projects or (n in tags and (n in f.names or _name(n) in f.names))
            if not _stated(f.body, n, labeled, f.names):
                return False
        else:
            # A keyword alone can describe an example, sender or recipient.
            explicit = n in f.projects or (n in f.names and len(f.names) == 1 and n in tags)
            if not explicit and f.space not in named_spaces:
                return False
            if _OTHER.search(_SELF.sub("", f.body)):
                return False
            if any(t[1] == "《" or not _ASSIGN.search(f.body[:t.start()].rstrip())
                   for t in _TITLE.finditer(f.body)):
                return False
            head = _WRAPPER.sub("", _DATE.sub("", f.body.strip()))
            if _unresolved_owner(head, sparse=True):
                return False
            if _SELF.match(head):
                if f.space not in named_spaces:
                    return False
            elif not (_SPARSE.match(head) or _TOPIC.match(head)):
                return False
        if self.facets:
            hay = f.body.replace(n, " ") + " " + f.tags.replace(n, " ")
            if not any((f.progress and "进展" in group) or any(term in hay for term in group)
                       for group in self.facets):
                return False
        return not _competing(f, n) and self._platform_matches(f)

    def _platform_matches(self, f):
        if self.device or self.system:
            d, s = _physical(f.body.replace(self.name, " "))
            dt, st = _physical(f.tags.replace(self.name, " "))
            d, s = d | dt, s | st
            if not _consistent(d, s) or (self.system and self.system != s):
                return False
            if not d:
                return self.device == (_PHONE | _TABLET) and s == self.system
            if self.device and not self.device & d:
                return False
        return True


_DESCRIPTIVE = _words(
    "当前 目前 现在 最近 最新 本次 本周 当日 今天 用户 本人 默认 未命名 未设置 项目 负责人 "
    "设置 进度 进展 状态 计划 配置 目标 功能 测试 示例 标题 名称 新建 所有 全部")


_AMBIGUOUS_NAME = re.compile(
    r"^(?:假如|假设|如果|若|除|请|不|别|无关|之前|过去|截至|历史|以前|原先|原来|上次|先前|前[年天周月])|"
    r"对比|对照|比较|切换|换到|切到|改问|忽略|排除|另[一外]|其他|还是|以及|和|与|或|跟")


def _descriptive(name):
    if _AMBIGUOUS_NAME.search(name) or re.fullmatch(r"([a-z])\1{2,}", name):
        return True
    text = _without_platform(name).strip()
    pos = 0
    while pos < len(text):
        word = _DESCRIPTIVE.match(text, pos)
        if not word:
            return False
        pos = word.end()
    return True


def project_boundary(query: str) -> Optional[ProjectBoundary]:
    """A single complete project name and a closed positive request."""
    if (not isinstance(query, str) or len(query) > 200 or not _OTHER.search(query)
            or any(x in query for x in ("\r", "\n", "\x60", "\\", "://"))):
        return None
    q = " ".join(unicodedata.normalize("NFKC", query).split()).strip(" ,:。?!")
    q = _TRAILING_LOCAL.sub("", q).rstrip(" ,:。?!")
    if not q or len(q) > 200:
        return None
    parsed = _subject(q)
    if not parsed:
        return None
    prefix, name, rest = parsed
    name, rest = name.casefold(), rest.casefold()
    if (not _NAME.fullmatch(name) or not any(c.isalpha() for c in name) or name in _GENERIC or
            ((_OTHER.search(name) or _descriptive(name)) and not any(ch in q for ch in _QUOTES)) or
            not _positive(prefix.casefold()) or not _positive(_without_platform(rest), topic=True)):
        return None
    units = _single_platform(rest)
    if units is None:
        return None
    facets = tuple(group for group in _FACETS if any(term in rest for term in group))
    return ProjectBoundary(name, *units, facets)
