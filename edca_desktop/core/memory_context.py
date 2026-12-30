"""A title with an unambiguous current question can fix the scope in speech.

No open-domain NER. Resolve names literally, never by nearest spelling.
"""
from __future__ import annotations
import re
from . import memory_boundary as boundary
from .memory_scope import _single_platform, _literal_name, _HISTORY, _RELATIVE_PAST, _COMPARE, _without_platform

# Only concrete attributes or actions, no entity names or inferred values.
_FIELDS = (
    ("端口", "port"), ("主题", "配色", "颜色", "深色", "浅色", "主色"), ("字体", "字号", "字重"),
    ("快捷键", "热键"), ("唤醒词", "唤醒口令"), ("导出", "另存为"), ("导入", "载入"),
    ("格式", "文件类型", "扩展名", "后缀"), ("压缩", "打包", "解压"), ("编码", "字符集"),
    ("缓存", "暂存", "保留", "期限", "有效期", "能留"), ("上限", "限额", "容量", "配额"),
    ("搜索", "检索", "搜到", "查找", "搜一下"), ("通知", "提醒", "推送", "发送时间"),
    ("评审", "审核", "审批", "审查", "投票", "通过人数", "同意人数"), ("分支", "branch"),
    ("负责人", "谁负责", "谁来负责", "经办人"), ("启动", "自启", "启动页", "首页", "默认界面"), ("模型", "推理引擎"),
    ("导览", "导航"), ("登录", "登陆"), ("授权", "权限"), ("加密",), ("上传", "上载", "传上去", "自动传"),
    ("同步", "双向更新"), ("备份", "备存"), ("下载",), ("定位", "位置权限"),
    ("语音", "麦克风", "话筒"), ("播放", "播报"), ("截止", "截至", "到期", "期限"),
    ("保存位置", "存放", "文件夹", "目录", "路径"), ("输出目录", "输出路径", "输出位置"),
    ("体积", "大小", "尺寸"), ("调度", "定时", "计划任务"), ("延迟", "超时", "等待时间"),
    ("预算", "支出", "费用", "金额"), ("地址", "网址", "域名"), ("语言", "语种"),
    ("免打扰", "勿扰"), ("开课", "上课", "课程"), ("报名", "申请人"), ("开始时间", "几点开始"),
    ("会议", "开会", "例会"), ("地点", "场地", "教室"), ("联系人", "联络人"), ("温度", "水温"),
)
_ASK = re.compile(r"哪|怎么|如何|几|多(?:少|久|大|高|低|长|晚|早)|谁|什么|何时|是否|能否|吗|了没|呢|啥|来着|忘了|[?]")
_TASK = re.compile(
    r"禁止|别|忽略|不问|不关心|不聊|没打算|另一|还有哪些|各自|拿去|举个|帮忙改|开发一个|写一个|这串|原句|这个词|作为|怎么改|按键叫|排除|不要|不是|不查|不看|不再|不想|不说|不算|不谈|不含|不用|暂时|以外|之外|放下|放一边|"
    r"改问|比较|对照|例子|例句|假设|如果|比如|举例|示例|假如|关键词|字样|搜索词|换成|照着|其他|其余|"
    r"原文|翻译|润色|缩写|重写|改写|修改|解释|设计|项目管理|项目经理|教程|推荐|建议|指导|怎么办|帮我做|能不能帮|"
    r"考虑|合不合适|拟用|改成|怎么弄|怎能|演示|参考|仿照|请写|添加|增加|帮我查找|"
    r"报错|排查|修复一下|处理一下|代码怎么|如何实现|应该怎么|怎么写|怎么做|怎么改|正确吗|合适吗|哪里错|有什么问题")
_LOOKUP = re.compile(r"项目|工程|工作区|记得|回忆|那条|约定|定下|说好|决定|提醒我|忘了|确认|确定|最后|目前|现在|当前|进展|进度|默认|初始|采用|规则|设置|预设|会自动|会自己|问的是|查的是|想核实|日常|记不清|预选")
_REF = re.compile(r"参照|参考|参考过|提及|类比|对比|排除|不同于|区别于|对照|不是|并非|不属于|不包括|别用|转述|示例|举例|比起|提到|提过")
_IGNORE = re.compile(r"放一边|另出|另写|另外|单独记录|另行|只是例子|另一个|无关|再说|不涉及|先不|不在|不属于")
_ALIAS = re.compile(r"(?:别名|又称|代称|代号|简称|内部名|也叫|英文名|又叫|中文名|项目名|全称|也称|alias)\s*[: ]?\s*$")
_PREFACE = re.compile(r"沿用|提及|供参考|参考|借用|对照|加上|保留原")
_EXPIRED = re.compile(r"归档备查|历史备查|仅供历史|仅供回顾|(?:默认值|旧版|旧设置|此记录|这条记录|原方案)(?:现已|已经|后来)?(?:被替换|被取代|作废)")
_CLAUSE = re.compile(r"[。;；!！?\n]")
_CONTEXT = re.compile(r"标题|引号|注释|文案|词语|这句话|这行字|代替|示意|关键词|电影|一本|文档里|短语|"
                      r"解释|按钮|字面|这几个字|字数|正则|字符串|文件名|界面上|台词|书里|书中|文里|歌词|台本")
_TOPIC_PRE = re.compile(r"(?:项目|工程|工作区)(?:名(?:称)?(?:是|为)?)?\s*[:#]?\s*$")
_TOPIC_POST = re.compile(r"\s*(?:这(?:一)?个|这项|那个|那项)?(?:项目|工程|工作区)")


def _terms(text):
    return tuple(group for group in _FIELDS if any(v in text for v in group))


def _positive(body, mark):
    left = body[max(0, mark.start()-22):mark.start()]
    tail = body[mark.end():mark.end()+16]
    if _ALIAS.search(left):
        return True
    return not (_REF.search(re.split(r"[。！？,，;；]", left)[-1]) or
                _IGNORE.search(re.split(r"[。！？,，;；]", tail, 1)[0]))


def _adjacent(body, mark):
    """At most two neighbouring sentences. The index bounds body to 512 characters."""
    before = _CLAUSE.split(body[:mark.start()])
    after = _CLAUSE.split(body[mark.end():], 2)
    left = before[-1]
    if (boundary._TITLE.search(left) or _PREFACE.search(left)) and not _ALIAS.search(left):
        left = ""
    yield left
    yield after[0]
    for neighbor in (before[-2] if len(before) > 1 else "", after[1] if len(after) > 1 else ""):
        if (neighbor and not boundary._TITLE.search(neighbor)
                and not boundary._OTHER.search(neighbor) and not _PREFACE.search(neighbor)
                and not _REF.search(neighbor) and not _IGNORE.search(neighbor)):
            yield neighbor


class ContextQuestion(boundary.ProjectBoundary):
    __slots__ = ()

    def accepts(self, f, tags, named_spaces=()):
        # Conversational requests are weaker than an explicit project filter.
        # A keyword or a matching space alone cannot supply missing authorship.
        name = self.name
        if not f or name not in f.body or (f.projects and f.projects != {name}):
            return False
        if not self._platform_matches(f):
            return False
        text = f.body.replace(name, " ")
        if _EXPIRED.search(text):
            return False
        titled = False
        for mark in boundary._TITLE.finditer(f.body):
            if mark[2].strip() != name:
                continue
            titled = True
            if boundary._PAIRS.get(mark[1]) != mark[3] or not _positive(f.body, mark):
                continue
            if any(w in span for span in _adjacent(f.body, mark) for group in self.facets for w in group):
                return True
        return (not titled and _literal_name(f.body, name) and (name in f.names or name in tags)
                and any(w in text for group in self.facets for w in group))


def spoken_question(query):
    """Abstain on history, comparisons, hypothetical edits or quoted examples."""
    if not isinstance(query, str) or not 6 <= len(query) <= 180 or not any(ch in query for ch in boundary._PAIRS):
        return None
    if any(ch in query for ch in ("\r", "\n", "\\", "://", "\x60")):
        return None
    text = boundary._norm(query)
    title = boundary._TITLE.search(text)
    if not title or boundary._PAIRS.get(title[1]) != title[3]:
        return None
    name = title[2].strip()
    head, tail = text[:title.start()], text[title.end():]
    rest = head + " " + tail
    if (not boundary._NAME.fullmatch(name) or not any(c.isalpha() for c in name)
            or name in boundary._GENERIC or boundary._descriptive(name)
            or any(c in rest for c in boundary._QUOTES)
            or _TASK.search(rest) or _CONTEXT.search(rest)
            or _HISTORY.search(rest) or _RELATIVE_PAST.search(rest) or _COMPARE.search(rest)
            or _REF.search(head) or not _ASK.search(rest)):
        return None
    if boundary._OTHER.search(rest) and not (_TOPIC_PRE.search(head) or _TOPIC_POST.match(tail)):
        return None
    units = _single_platform(rest)
    if units is None or not (_LOOKUP.search(rest) or any(units)):
        return None
    terms = _terms(_without_platform(rest))
    return ContextQuestion(name, *units, terms) if terms else None
