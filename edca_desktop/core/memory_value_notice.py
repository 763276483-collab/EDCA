"""Read-only advice for an already-authorized and fully visible pair.

Call only AFTER normal packing and delivery verification, or for a pair
already displayed in a current, authorized local preview. The return value
is an optional separate top-level field. No changes to lines, references,
scores, conflict flags, delivery records or budgets. No extra source text
is loaded from SQLite. Errors and busy connections simply omit the hint.
"""
from __future__ import annotations
import json
import re
import sqlite3
import time
from .memory_clock import safe_parse_dt

MESSAGE = "候选有不同取值，请核对适用范围。"
_NOT_CURRENT = re.compile(
    r"以前|之前|原先|原来|早先|曾经|曾用|旧|过去|后来|那时|当时|当初|当年|上次|上回|"
    r"回顾|变更|修改|修订|历史|沿革|前后|时序|时间线|几次|哪次|分别|逐条|哪条|哪天|"
    r"对比|比较|原文|来源|证据|截至|当日|昨|明天|今后|以后|将来|计划|假设|如果|假如|"
    r"版本|分支|各自|切换|某个|其余|不同|测试|环境|预发|内测|灰度|备份|备用|演示|"
    r"海外|租户|副本|分区|开发服|体验服|正式服|多端|两端|多个|多少个|哪些|的时候|"
    r"\d{1,4}[年月日时号]|\b(?:if|then|before|previous|prior|was|were|when|history|"
    r"as of|timeline|compare|staging|branch|dev|prod|beta|test)\b", re.I)
_DEVICE = re.compile(r"手机端|桌面端|平板端|网页端|安卓端|Windows端|iOS端")
_EXTRA_DEVICE = re.compile(
    r"移动|手机|桌面|电脑|安卓|平板|网页|机器|设备|主机|服务端|客户端|Windows|iOS|macOS|"
    r"Linux|Android|iPhone|iPad|PC端|Web端|H5端", re.I)
_UNCLEAR = re.compile(r"某|另|这个|那个|其他|同名|多个|全部|所有|哪个|当前|举例|假|若|听说|"
                      r"提议|计划|建议|打算|准备|想|拟|暂|待|撤|示例|不|未|没|和|与|或|分别")
_STATEMENT = re.compile(
    r"(?:(?:更正一下|更正|纠正)[，：])?"
    r"(?P<project>(?:[\u4e00-\u9fff]{2,12}|[A-Za-z][A-Za-z0-9]{1,16})项目)"
    r"(?:的?(?P<device>"+_DEVICE.pattern+r"))?的"
    r"(?P<field>默认端口|端口|默认字号|默认窗口宽度|默认窗口高度|默认音量|默认透明度)"
    r"(?:[从由](?P<old>0|[1-9][0-9]{0,4})(?P<unit0>px|pt|%)?)?"
    r"(?P<op>设置为|设为|固定为|改为|改成|调整为|是)"
    r"(?P<number>0|[1-9][0-9]{0,4})(?P<unit>px|pt|%)?。?")
_TAG = re.compile(r"(?:[\u4e00-\u9fff]{0,6}(?:配置|设置|参数|约定|决策)|默认值|固定值)")
_CORE = ("项目约定","项目决策")


def _statement(s):
    if not isinstance(s,str) or not 8 <= len(s) <= 112:
        return None
    m=_STATEMENT.fullmatch(s)
    if not m:
        return None
    project,device,field=m['project'],m['device'] or '',m['field']
    if _UNCLEAR.search(project) or _NOT_CURRENT.search(project) or _EXTRA_DEVICE.search(project):
        return None
    n,unit=int(m['number']),m['unit'] or ''
    if field.endswith('端口'):
        if unit or not 1<=n<=65535:return None
    elif field.endswith(('音量','透明度')):
        if unit!='%' or n>100:return None
    elif field=='默认字号':
        if n<1 or unit not in ('px','pt'):return None
    elif n<1 or unit!='px':
        return None
    old=None
    if m['old'] is not None:
        if m['op'] not in ('改为','改成','调整为') or (m['unit0'] or '')!=unit:return None
        old=int(m['old'])
        if old==n:return None
    return (project,device,field,unit),n,old


# Require an explicit, single-subject current lookup. In particular reject
# suffix matches inside a longer title, and unknown text between the subject
# and field (branch names, device aliases, dates, deployment environments).
_PREFIX = re.compile(r"麻烦|劳驾|请问|请|帮我|给我|告诉|查找|查询|回忆|确认|提醒|看|想|问|查|找|说|"
                     r"我|一下|一下子|你|还|记得|知道|就|那个|关于|现在|目前|当前|的|[“《「『\s，、]")
_MIDDLE = re.compile(r"的|现在|当前|目前|来说|[”》」』\s，、]")
_TAIL = re.compile(r"多少|几|哪个|什么|啥|哪|个|号|值|设置|设定|配置|设|配|怎么|"
                   r"现在|当前|目前|最后|确定|用|选|是|为|成|给我|告诉我|数|了|的|呢|吗|来着|[?？。\s，、]")

def _current_question(query,scope):
    project,device,field,_=scope
    if (not isinstance(query,str) or len(query)>180 or _NOT_CURRENT.search(query)
            or query.count('项目')!=1 or project not in query):
        return False
    before,after=query.split(project,1)
    key=field.removeprefix('默认')
    if _PREFIX.sub('',before) or after.count(key)!=1:return False
    middle,tail=after.split(key)
    if device:middle=middle.replace(device,'',1)
    if key!=field:middle=middle.replace('默认','',1)
    return not _MIDDLE.sub('',middle) and not _TAIL.sub('',tail)


def _pair(items,query,preview):
    if not isinstance(items,(list,tuple)) or len(items)!=2 or not all(isinstance(v,dict) for v in items):
        return None
    if items[0].get('memory_id')==items[1].get('memory_id') or items[0].get('space_id')!=items[1].get('space_id'):
        return None
    parsed=[]
    for i in items:
        if (not i.get('memory_id') or not i.get('space_id') or i.get('reference_only') or i.get('has_unresolved_conflict')
                or i.get('previous_version') or i.get('pending_before_revision') or i.get('status')!='active'
                or i.get('modality')!='actual' or i.get('kind') not in ('fact','decision','fused')):
            return None
        fused=i.get('kind')=='fused'
        if (i.get('speaker')!=('assistant' if fused else 'user') or not i.get('source_agent')
                or fused!=(i.get('source_agent')=='edca_fusion') or i.get('conflict_peer_ids')):
            return None
        s=i.get('summary')
        p=_statement(s)
        if not p:
            return None
        if not preview:
            excerpt=i.get('excerpt','')
            if not isinstance(excerpt,str) or s not in i.get('line','') or not excerpt.endswith(s):
                return None
            if not fused and excerpt!=s:return None
        parsed.append(p)
    (scope,v,w),(other,ov,ow)=parsed
    if (scope!=other or v==ov or (w is not None and w!=ov) or (ow is not None and ow!=v)
            or (w is not None and ow is not None)):
        return None
    if (query or not preview) and not _current_question(query,scope):return None
    return scope


# For a verified equivalent overlay, every linked original must still be a
# live member of that exact reviewed claim. No body of a withheld record
# is returned to this function. Custom summaries never qualify.
_GROUP = """
SELECT l.source_id FROM memories f
JOIN memory_fusion_links l ON l.derived_id=f.memory_id AND l.space_id=f.space_id AND l.stale=0
JOIN memory_claim_members c ON c.derived_id=l.derived_id AND c.source_id=l.source_id
 AND c.space_id=f.space_id AND c.accepted_at=f.recorded_at
WHERE f.memory_id=? AND f.space_id=? AND f.owner_id='local_user'
 AND f.status='active' AND f.kind='fused' AND f.speaker='assistant' AND f.source_agent='edca_fusion'
 AND f.recorded_at=f.effective_at AND f.recorded_at=? AND f.summary=? AND f.deleted_at IS NULL
 AND f.valid_to IS NULL AND f.supersedes_id IS NULL AND f.source_message_id IS NULL
 AND NOT EXISTS(SELECT 1 FROM curation_sources b WHERE b.memory_id=f.memory_id)
 AND NOT EXISTS(SELECT 1 FROM memory_mirror_quarantine q WHERE q.memory_id=f.memory_id)
 AND (SELECT count(*) FROM memory_fusion_links k WHERE k.derived_id=f.memory_id)=?
LIMIT 33
"""
# Reject selected excerpts, auxiliary messages, different identities and
# incomplete origin metadata. Comparison is confined to the selected pair.
_ATOMS = """
SELECT m.category,m.keywords_json,m.entities_json,m.source_agent,t.connection_id,m.recorded_at,
       m.curation_status,m.source_message_id
FROM memories m
JOIN spaces p ON p.space_id=m.space_id AND p.excluded=0
LEFT JOIN messages t ON t.message_id=m.source_message_id AND t.space_id=m.space_id AND t.owner_id=m.owner_id
 AND t.session_id=m.session_id AND t.turn_key=m.turn_key AND t.recorded_at=m.recorded_at
 AND t.role='user' AND t.deleted_at IS NULL AND t.tombstoned_no_regen=0
 AND t.connection_id=? AND t.identity_conflict=0 AND t.weak_identity=0 AND t.source_channel='mcp' AND t.text=m.verbatim_quote
LEFT JOIN sessions s ON s.session_id=t.session_id AND s.connection_id=t.connection_id AND s.space_id=m.space_id
 AND s.owner_id=m.owner_id AND s.agent_type=m.source_agent AND s.excluded=0 AND s.deleted_at IS NULL
WHERE m.space_id=? AND m.memory_id IN ({ids}) AND m.owner_id='local_user' AND m.summary=?
 AND m.status='active' AND m.deleted_at IS NULL AND m.kind IN ('fact','decision') AND m.modality='actual'
 AND m.speaker='user' AND m.verbatim_quote=m.summary AND m.span_start=0 AND m.span_end=length(m.verbatim_quote)
 AND m.valid_to IS NULL AND m.supersedes_id IS NULL AND m.recorded_at=m.effective_at AND m.curation_json IS NULL
 AND m.curation_status IN ('llm_curated','user_confirmed') AND (m.confidence IS NULL OR m.confidence=1)
 AND ((m.source_message_id IS NULL AND m.source_agent='manual' AND m.session_id IS NULL AND m.curation_status='user_confirmed')
      OR (m.source_message_id IS NOT NULL AND s.internal_session_id IS NOT NULL
          AND EXISTS(SELECT 1 FROM connections k WHERE k.connection_id=t.connection_id AND k.agent_type=m.source_agent)))
 AND NOT EXISTS(SELECT 1 FROM curation_sources e WHERE e.memory_id=m.memory_id)
 AND NOT EXISTS(SELECT 1 FROM memory_mirror_quarantine q WHERE q.memory_id=m.memory_id)
"""


def _verified(conn,items,scope,now,connection_id):
    project,device,field,_=scope
    essential={project,field}
    if device:essential.add(device)
    space=items[0]['space_id']
    seen,origins,profiles=set(),set(),set()
    for item in items:
        declared=safe_parse_dt(item['recorded_at'])
        if not declared or declared>now:return False
        overlay=item.get('kind')=='fused'
        if overlay:
            n=item.get('source_count') or len((item.get('fusion') or {}).get('source_ids',()))
            if type(n)!=int or not 2<=n<=32:return False
            ids=tuple(m[0] for m in conn.execute(_GROUP,(
                item['memory_id'],space,item['recorded_at'],item['summary'],n)))
            if len(ids)!=n:return False
        else:
            ids=(item['memory_id'],)
        if seen.intersection(ids):return False
        seen.update(ids)
        rows=conn.execute(_ATOMS.format(ids=','.join('?'*len(ids))),(connection_id,space,*ids,item['summary'])).fetchall()
        if len(rows)!=len(ids):return False
        for category,raw_kw,raw_ent,agent,source,when,curation,msg in rows:
            recorded=safe_parse_dt(when)
            if (not recorded or recorded>declared or (not overlay and recorded!=declared)
                    or (overlay and curation!='user_confirmed') or category not in _CORE
                    or (not overlay and agent!=item['source_agent'])
                    or json.loads(raw_ent)!=[project] or (msg and (not source or source!=connection_id))):
                return False
            if msg:
                if msg in origins:return False
                origins.add(msg)
            tags=json.loads(raw_kw)
            if not isinstance(tags,list) or len(tags)>8 or not all(isinstance(t,str) for t in tags):return False
            terms=frozenset(tags)
            if (not essential.issubset(terms) or len(tags)!=len(terms)
                    or any(not _TAG.fullmatch(t) or _UNCLEAR.search(t) or _NOT_CURRENT.search(t)
                           or _EXTRA_DEVICE.search(t) for t in terms-essential)):
                return False
            profiles.add((category,agent,source,terms))
    return len(profiles)==1


def candidate_value_notice(db,items,*,ordinary,now,query,connection_id,has_conflict=False,
                           budget_blocked=False,deadline=None,preview=False):
    """A fixed separate field for the approved visible pair, never a conflict.

    Only a current explicitly scoped query qualifies. Use preview=True only
    after a local UI has actually shown both complete approved summaries.
    A linked source needs its own live connection grant even for a preview.
    """
    if ordinary is not True or has_conflict or budget_blocked:return {}
    try:
        scope=_pair(items,query,preview)
        if not scope or not hasattr(db,'conn'):return {}
        stamp=safe_parse_dt(now)
        if not stamp or (deadline is not None and time.perf_counter()>=deadline):return {}
        if not db._lock.acquire(False):return {}
        try:
            c=db.conn
            if c.in_transaction:return {}
            version=c.execute('PRAGMA data_version').fetchone()[0]
            changes=c.total_changes
            flags=dict(c.execute("SELECT key,value_json FROM settings WHERE key IN ('private_mode','paused_manual','paused_until')"))
            if (json.loads(flags.get('private_mode','true')) is not False
                    or json.loads(flags.get('paused_manual','true')) is not False
                    or json.loads(flags.get('paused_until','true')) is not None):return {}
            if connection_id is not None:
                row=c.execute("SELECT allowed_spaces_json,perms_json FROM connections WHERE connection_id=? "
                    "AND authorized=1 AND status NOT IN ('paused','disconnected')",(connection_id,)).fetchone()
                if not row:return {}
                authorized,grants=json.loads(row[0]),json.loads(row[1])
                if (not isinstance(authorized,list) or items[0]['space_id'] not in authorized
                        or not isinstance(grants,dict) or grants.get('allow_read',True) is not True
                        or grants.get('save_user',True) is not True):return {}
            if not _verified(c,items,scope,stamp,connection_id):return {}
            if (c.in_transaction or changes!=c.total_changes or c.execute('PRAGMA data_version').fetchone()[0]!=version
                    or (deadline is not None and time.perf_counter()>=deadline)):return {}
        finally:
            db._lock.release()
        return {'candidate_value_notice':MESSAGE}
    except (sqlite3.Error,ValueError,TypeError,KeyError,IndexError,AttributeError,OverflowError):
        return {}
