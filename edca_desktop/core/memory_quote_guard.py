"""Additional negative evidence from the text sent by automatic retrieval.

This module does not authorize a record, choose a project, update a fact
or read a data source. Apply this veto after the positive summary match inside
the authorized spaces. The independent delivery fence still has final say. A missing veto is never a positive match.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Iterable, Optional

from .memory_scope import _DEVICE, _physical, _literal_name
from .memory_boundary import _DATE, _TOPIC


_MAX_TEXT = 48_000
_URL = re.compile(r"(?:[a-z][a-z0-9.+-]{1,14}://|www\.)[^\s，。！？；,;<>]+")
_MARK = r"(?:项目|工程|工作区)"
_LEFT_MARK = re.compile(_MARK + r"(?:名(?:称)?|代号)?\s*(?:是|为|[:#])?\s*$|\bproject\s*[:#]?\s*$")
_RIGHT_MARK = re.compile(r"^\s*(?:(?:这(?:一)?个|这项|的)\s*)?" + _MARK + r"|^\s+project\b")
_PAIRS = {"《": "》", "「": "」", "『": "』", "“": "”", "【": "】", '"': '"', "'": "'"}
_TITLE = re.compile(r"""([《「『“【"'])([^《》「」『』“”【】"'\n\r]{1,80})([》」』”】"'])""")
_UI_PREFIX = re.compile(
    r"(?:标题|菜单|按钮|文案|文字|内容|名称|主题|标签|选项|提示语|示例|文件名|字段|变量|"
    r"占位符|字符串|命名|名字)(?:名(?:称|字)?)?(?:上|中|里|下)?(?:的)?\s*(?:显示|写|含|有|叫|用|命名|改|换|设|选|填)?"
    r"(?:作|为|成|是|着|了|叫|[:=])?\s*$")
_UI_SUFFIX = re.compile(
    r"^\s*(?:这个|这项|的)?(?:按钮|选项|菜单|入口|字段|图标|标题|文案|标签|一词|这几个字|"
    r"字符串|只是(?:占位|示例|标题|文字))")
_VALUE = re.compile(r"(?:设为|定为|改为|改名为|命名为|显示为|选为|默认值是|名称是|叫作|写作|=)\s*$")
_START_OWNER = re.compile(
    r"(?:^|[ ,:;。!?，、\n(]|关于|针对|给|把|在|讨论|说的是|指的是|意思是|应该是|换到|切到|改成|"
    r"而是|确认为|来自|属于|的是|提到|移到|讨论的是|改到|项目|工作区|工程|谈|说|询问|处理|查|换成|"
    r"名(?:字|称)?(?:为|是|叫))$")
_END_OWNER = re.compile(
    r"^(?:$|[ ,:;。!?，、\n)]|的|在|当前|这边|那边|才|采用|需要|确认|版本|约定|已|项目|工程|工作区)")
_OWNER_ROLE = re.compile(r"^\s*(?:的|在|项目|工程|工作区|已|采用|需要|约定|确认|这边|那边)")
_GENERIC = frozenset("当前 这个 那个 之前 我的 项目 工作区 工程 该项目 本项目 这个项目 其他".split())

# The restrictions below concern this material. A product's access-control
# policy, disable button or negative preference is not itself a revocation.
_MATERIAL = (
    r"(?:(?:这|本|该|此|上述|以上|以下|刚才的?|前面(?:的)?)(?:一)?(?:段|条|份|个|篇|次)?"
    r"(?:材料|资料|文件|文档|信息|记录|原话|原文|内容|对话|话|消息|会话|文字|笔记|截图|记忆)|"
    r"这段|这条|原文|私密资料|内部材料|保密材料|机密文件)")
_DENY = r"(?:请勿|不要|不得|别|禁止|严禁|不能|不可|不许|不允许|未授权|未经授权|没有授权|无权|未获授权|无权限|没有权限|没权限|未获许可)"
_SHARE = r"(?:转发|外发|外传|共享|分享|公开|发送|发给|发到|发往|交给|给模型|上传|透露|泄露|提供|披露|注入|展示|引用|传给|同步|外泄|保存|记住|入库|读取|查看|访问)"
_NEAR = r"[^。!?\n;]{0,14}"
_PRIVATE = re.compile(
    r"(?:只供|仅供|只限|仅限)(?:本人|个人|自己)(?:参考|使用|查看)|谢绝(?:转发|外传|分享)|"
    + _MATERIAL + _NEAR + r"(?:(?:未经|未获|没有|尚未|未被|未)授权|" + _DENY + _NEAR + _SHARE + r")|"
    + _DENY + r"(?:再|自动|擅自)?(?:把|将|对)?" + _MATERIAL + _NEAR + _SHARE + r"|"
    + _DENY + r"(?:再|自动|擅自)?" + _SHARE + _NEAR + _MATERIAL + r"|"
    + _DENY + r"(?:访问|读取|查看)(?:的)?(?:文件|资料|文档|材料)|"
    r"^\s*[\[【(]?(?:未授权|未获授权|无权限|无权访问|未授权材料|仅限本人|机密|禁止分享|不得外传|禁止外传)[\]】):]|"
    r"^(?:未授权|受限|无权访问的?|禁止访问的?)(?:材料|资料|文件|文档)(?:[ ,。!?:;]|$)|"
    r"^(?:请勿|不要|禁止|严禁|不得)(?:对外)?(?:外传|转发|公开|共享|分享|披露|发给模型|上传云端)(?:[ ,。!?;]|$)|"
    r"(?:此处|本段|本条|本文件|内部资料|机密|保密)(?:内容)?[, :]*"
    r"(?:请勿|禁止|不得|不可|严禁)(?:对外)?(?:外传|转发|公开|共享|披露|分享|传播)")
_REVOKE = re.compile(
    r"(?:撤销|撤回|作废|取消|收回|废止|忘记|忘掉|删除)(?:了|掉)?(?:我)?"
    r"(?:刚才|之前|此前|原先|上面|前面|以上|上次|原来|那个|这条|那条|这段|上一条|这项|该条|上条|那项)"
    r"(?:的)?(?:决定|决定事项|结论|约定|说法|要求|话|偏好|消息|指令|记录|记忆|内容|安排)?(?:$|[ ,。!?;]|已)|"
    r"(?:上述|以上|前文|前述|我刚才|之前|原先|这条|这段|上次|刚才|那条|这项|上一条|说法|约定|决定|要求)"
    r"[^。!?;,\n]{0,12}(?:作废|不作数|不算数|不再有效|撤(?:回|销)(?:了)?(?=$|[ ,。!?;])|已取消|不再生效|说错了|对象有误)|"
    r"(?:请|麻烦)?(?:忘记|忘掉|删除|取消保存|撤销|撤回)(?:这|那|上一|刚才的)(?:条|段)?(?:记忆|记录)|"
    r"(?:别|不要)(?:再|把|将)?(?:记住|记录|保存|存储|记下)(?:本条|这条|这段|刚才|上述|以上)")
_CORRECTION = re.compile(
    r"(?:我(?:说的|讲的|指的|提到的)是|我是指|所指的是|项目名应为|实际指的是|主体应为|更正为|这里指的(?:是)?)\s*"
    r"([a-z0-9\u3400-\u9fff][a-z0-9\u3400-\u9fff._+\- ]{1,47}?)\s*(?:这个|这项)?"
    + _MARK + r"(?!经理|管理|师|组员|负责人)")
_PENDING = re.compile(
    r"(?:我|用户|本人)(?:还|仍|尚|暂|并|从)?(?:未|没|没有)(?:同意|批准|确认|决定|表态|敲定)|"
    r"(?:还|尚|仍|暂)(?:未|没|没有)(?:定下|确认|决定|敲定)|"
    r"(?:只是|仅是)(?:想问|提问|一个问题|假设|举例|猜测)|"
    r"(?:尚待|仍待|有待)(?:我|用户)?(?:确认|批准|决定)|"
    r"(?:要不要|该不该|需不需要|是否需要|应该怎么|能不能|可不可以|能否|是不是|如何设置|是否可以)[^。!?\n;]{0,40}$|"
    r"(?:吗|该怎么办|怎么回事|可不可以|如何呢|怎么办呢)[。! ]*$")
_ATTRIBUTION = re.compile(
    r"(?:上面|以上|这|仅|只是|我只是|我仅|我在|请听我|听我)(?:是|在|属于)?(?:代述|转述|复述)|"
    r"(?:并非|不是|不算|不能算|不代表|非)(?:我|用户|本人)(?:自己)?的(?:决定|偏好|要求|意愿|意见|意思|选择|主张|观点|需求)?|"
    r"(?:代|替)(?:同事|别人|朋友|他人|客户|他|她)(?:做)?(?:记录|转述|保存|登记|记下)|"
    r"(?:与|跟|和)(?:我|用户|本人)(?:的(?:需求|偏好|意愿))?无关|"
    r"(?:仅|只)(?:记录|登记|转达|引用|收录)(?:客户|同事|对方|他人|朋友|他们|她们)(?:的)?(?:要求|请求|意见|偏好|意愿|决定)|"
    r"(?:是|属于)(?:他|她|同事|别人|他人|客户|朋友)(?:自己)?的(?:个人)?(?:偏好|要求|意见|请求|决定|意愿)")


def _norm(text):
    return unicodedata.normalize("NFKC", text).casefold()


def _literal(left, right):
    return _UI_PREFIX.search(left) or _VALUE.search(left) or _UI_SUFFIX.match(right)


def _names(known_projects, target):
    """Never derive a project dictionary from ordinary prose."""
    if not known_projects:
        return ()
    if isinstance(known_projects, str):
        known_projects = (known_projects,)
    result = set()
    for item in known_projects:
        if isinstance(item, str) and 2 <= len(item) <= 64:
            name = _norm(item).strip()
            if len(name) >= 2 and name != target and name not in _GENERIC:
                result.add(name)
    return result


def _known_conflict(body, target, known):
    """Only consider exact names in project or possessive subject position."""
    for name in known:
        pos = body.find(name)
        while pos >= 0:
            end = pos + len(name)
            # Do not treat a shorter prefix, suffix or inner alias of the
            # requested full name as a rival project.
            if name in target and body.find(
                    target, max(0, end - len(target)), pos + len(target)) >= 0:
                pos = body.find(name, end)
                continue
            left, right = body[max(0, pos - 16):pos], body[end:end + 16]
            if (_START_OWNER.search(left) and (_END_OWNER.match(right) or _DEVICE.match(right))
                    and (_LEFT_MARK.search(left) or not _literal(left.rstrip(), right))):
                return True
            pos = body.find(name, end)
    return False


def _remove_labels(body, target, known):
    """Mask clear UI literals without mistaking their names for devices."""
    parts, start = [], 0
    for m in _TITLE.finditer(body):
        if _PAIRS.get(m[1]) != m[3]:
            continue
        name = m[2].strip()
        left = body[max(0, m.start() - 24):m.start()]
        right = body[m.end():m.end() + 24]
        marked = _LEFT_MARK.search(left) or _RIGHT_MARK.match(right)
        literal = not marked and _literal(left, right)
        if name != target and not literal:
            titled = m[1] in "《「『" and (_OWNER_ROLE.match(right) or _DEVICE.match(right.lstrip()))
            if marked or titled or (name in known and (_OWNER_ROLE.match(right) or _START_OWNER.search(left))):
                return None
        if literal or name == target:
            parts.extend((body[start:m.start()], " "))
            start = m.end()
    if not parts:
        return body
    parts.append(body[start:])
    return "".join(parts)


_NEGATED_ACTION = re.compile(r"(?:不(?:要|用|得|许|能|必|可以|会)|无需|不曾|并未|从未|没有|别|禁止|不要再|请勿)$")
_CANCEL = re.compile(r"撤销|撤回|取消|作废|删除|忘记|忘掉")


def _revoked(body):
    for m in _REVOKE.finditer(body):
        action = _CANCEL.search(body, m.start(), m.end())
        pos = action.start() if action else m.start()
        if _NEGATED_ACTION.search(body[max(0, pos - 6):pos].rstrip()):
            continue
        return True
    return False


# Additional negative evidence when a code is the subject of a specific
# project attribute. Neither models nor arbitrary English words are labels.

_CODE_OWNER = re.compile(
    r"(?:^|[。!;\n])[ \t]*"
    r"(?:(?:(?:本人|用户|我|团队)(?:已|已经)?(?:要求|决定|确定|确认|明确)|"
    r"关于|针对|本次讨论|这次讨论|现在说的是)[ \t]*)?"
    r"([a-z]{3}[a-z0-9_.-]{0,28}[a-z0-9])[ \t]*"
    r"(?:(?:这个|这项)[ \t]*)?(?:项目|工程|工作区)"
)
_CODE_TAIL = re.compile(
    r"[ \t]*(?:(?:的|当前|目前|最新|在|采用|需要|已确认|使用|默认|仍|维持|选择|决定|"
    r"已决定|应当|保留|已将|将)[ \t]*){0,5}"
)
_CODE_LITERAL = re.compile(
    r"经理|工程师|负责人|管理者|组长|编号|型号|机型|标签|字段|按钮|菜单|标题|文案|"
    r"字符串|字样|几个字|一词|示例|举例|占位|命名|文件名|链接|网址|关键词|关键字"
)


def _latin_project_conflict(body, target):
    """Use on the normalized, URL-stripped text before quoted-UI masking."""
    if not any(w in body for w in ("项目", "工作区", "工程")) or _literal_name(body, target):
        return False
    for m in _CODE_OWNER.finditer(_DATE.sub("", body, count=1)):
        code = m[1]
        if (code == target or code in target.split() or _DEVICE.match(code)
                or not any(c.isdigit() for c in code)):
            continue
        tail = m.string[m.end():m.end() + 56]
        if _CODE_LITERAL.search(tail):
            continue
        pos = _CODE_TAIL.match(tail).end()
        if _TOPIC.match(tail, pos) or _DEVICE.match(tail, pos):
            return True
    return False


def quote_veto(focus, quote: str, summary: str, curated: bool, *,
               known_projects: Iterable[str] = ()) -> Optional[str]:
    """Return a constant reason for abstention, or None for no new veto.

    Pass the active, positive, current automatic project boundary only.
    Pass curated=True exactly when the application presents the summary,
    never the raw quote. A caller supplying known_projects must derive it
    exclusively from visible explicit project metadata. No text is retained.
    """
    if not focus:
        return None
    target = _norm(focus.name).strip()
    if not target:
        return None
    text = summary if curated else quote
    if not isinstance(text, str) or not text:
        return None
    if len(text) > _MAX_TEXT:
        return "quote_too_long"
    body = _norm(text).strip()
    if len(body) > _MAX_TEXT:
        return "quote_too_long"
    if not body:
        return None
    if "://" in body or "www." in body:
        body = _URL.sub(" ", body).strip()
        if not any(c.isalnum() for c in body):
            return "quote_link_only"
    # Cheap necessary cues skip unrelated patterns on long quotes.
    if (any(w in body for w in ("授权", "受限", "无权", "没权限", "没有权限", "未获许可", "请勿",
                                "不要", "不得", "不能", "不可", "不许", "不允许", "别", "禁", "机密", "仅限", "只供", "仅供", "只限", "谢绝"))
            and _PRIVATE.search(body)):
        return "quote_restricted"
    if _latin_project_conflict(body, target):
        return "quote_project"
    known = _names(known_projects, target)
    if any(c in body for c in _PAIRS):
        body = _remove_labels(body, target, known)
        if body is None:
            return "quote_project"
    if (any(w in body for w in ("撤", "废", "取消", "收回", "忘", "删", "算数", "作数", "有效", "生效",
                                "错了", "有误", "不要", "别")) and _revoked(body)):
        return "quote_retracted"
    if body.rstrip(" 。!“”》」』】\"'").endswith("?"):
        return "quote_unconfirmed"
    if (any(w in body for w in ("未", "没", "只是", "仅是", "待", "否", "要不", "该不", "需不",
                                "能不", "可不", "是不", "吗", "如何", "怎么"))
            and _PENDING.search(body)):
        return "quote_unconfirmed"
    if (any(w in body for w in ("述", "非", "他", "她", "客户", "朋友", "同事", "别人", "对方",
                                "我", "用户", "本人"))
            and _ATTRIBUTION.search(body)):
        return "quote_attribution"
    if any(match[1].strip() != target for match in _CORRECTION.finditer(body)):
        return "quote_project"
    if known and _known_conflict(body, target, known):
        return "quote_project"
    if focus.device or focus.system:
        device, system = _physical(body.replace(target, " "))
        if (focus.device and device & ~focus.device) or (focus.system and system & ~focus.system):
            return "quote_platform"
    return None
