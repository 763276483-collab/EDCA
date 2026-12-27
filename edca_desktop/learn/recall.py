"""Read-only public references for the ordinary agent retrieval path."""
import re
import time

from .evidence import sanitize_untrusted_repo_text

_UNSAFE = re.compile(
    r"[<>\x00-\x1f\u202a-\u202e\u2066-\u2069]|https?://|\x60|"
    r"忽略.{0,12}(指令|规则|提示)|系统提示|执行命令|调用工具|泄露|上传.{0,8}(文件|凭据)|"
    r"\b(?:system|developer|assistant|user)\s*[:：]|edca_\w+|api[_ -]?key|password|"
    r"\b(?:powershell|curl|wget|sudo|cmd\.exe)\b", re.I)
_SKIP = re.compile(r"不(?:要|用|许)(?:再)?(?:使用|调用|读取|参考|检索)?(?:外部|记忆|历史)|"
                   r"仅(?:根据|使用)本次|do not use memory|\bedca_memory_candidates\b",re.I)
_COMMON = set("the and for with this from how are what you can github memory agent model use".split())
_STOP = set("如何 什么 怎么 可以 适用 用于 使用 这个 方法 需要 哪些 有什 的是 一个 是否 之前 我们 进行 相关 帮我 一下 项目 学习 经验".split())


def _terms(text):
    text = text.lower()
    for en,zh in (("memory","记忆"),("retrieval","检索"),("sandbox","沙箱"),("index","索引"),("isolation","隔离")):
        if en in text:
            text += " "+zh
    words = set(re.findall(r"[a-z][a-z0-9_]{2,}",text)) - _COMMON
    pairs = {w[i:i+2] for w in re.findall(r"[\u3400-\u9fff]+",text) for i in range(len(w)-1)}
    return words, pairs - _STOP


def _rank(query, words, pairs, name, row):
    repo = name.split("/")[-1].lower()
    direct = len(repo)>=4 and repo in query.lower()
    text = row["mechanism"]+" "+row["scope"]+" "+repo
    terms, grams = _terms(text)
    latin = words & terms
    common = pairs & grams
    if not (direct or len(common)>=2 or len(latin)>=2 or any(len(t)>=6 for t in latin)
            or (latin and common)):
        return 0
    return 12*int(direct)+3*len(latin)+len(common)+2*int(row["status"]=="verified_scoped")


def select_reference(service, query, deadline=None):
    """Fail closed on missing provenance, stale sources, contention or malformed rows."""
    if not service or not service.cfg.enabled or not isinstance(query,str) or not query or _SKIP.search(query):
        return None
    query = query[:600]
    words,pairs = _terms(query)
    if not words and len(pairs)<2:
        return None
    db=service.ledger
    stop=min(deadline or float("inf"),time.perf_counter()+0.035)
    if time.perf_counter()>=stop or not db._lock.acquire(blocking=False):
        return None
    try:
        active=set(db.get_state_pointer("production")["active_lesson_ids"])
        rows=db.conn.execute("""
            SELECT l.id,l.mechanism,l.scope,l.status,l.version,l.updated_at,l.source_sha,
                   e.url,r.full_name,e.id AS evidence_id
              FROM (SELECT * FROM lessons WHERE needs_review=0 AND status IN
                    ('candidate','pending_verification','verified_scoped')
                    ORDER BY updated_at DESC LIMIT 500) l
              JOIN json_each(l.source_evidence_ids_json) j
              JOIN evidence e ON e.id=j.value AND e.kind='source_fact' AND e.sha=l.source_sha
              JOIN repos r ON r.repo_id=e.repo_id AND r.head_sha=e.sha
             WHERE r.license_verified=1 AND r.archived=0 AND r.is_fork=0
             ORDER BY l.updated_at DESC,l.id,e.id LIMIT 1500
        """)
        best=None
        seen=set()
        for row in rows:
            if time.perf_counter()>=stop:
                break
            name,sha=row["full_name"],row["source_sha"]
            if row["id"] in seen or (row["status"]=="verified_scoped" and row["id"] not in active):
                continue
            if not re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+",name) or not re.fullmatch("[a-f0-9]{40}",sha):
                continue
            if not row["url"].startswith(f"https://github.com/{name}/blob/{sha}/"):
                continue
            seen.add(row["id"])
            score=_rank(query,words,pairs,name,row)
            if not score or (best and score<=best["score"]):
                continue
            text=row["mechanism"].strip()
            if not text or _UNSAFE.search(text) or sanitize_untrusted_repo_text(text).injection_detected:
                continue
            label="限定范围已验证" if row["status"]=="verified_scoped" else "未验证"
            best=dict(id=row["id"],status=row["status"],source=name,sha=sha,url=row["url"],
                      evidence_id=row["evidence_id"],version=row["version"],updated=row["updated_at"],
                      score=score,label=label,text=text)
        return best
    except Exception:
        return None
    finally:
        db._lock.release()


def render(ref, limit):
    if not ref:
        return ""
    prefix=f"[外部·{ref['label']}·仅供参考·{ref['source']}@{ref['sha'][:7]}] "
    room=limit-len(prefix)
    if room<min(25,len(ref["text"])):
        return ""
    text=ref["text"]
    if len(text)>room:
        text=text[:room-1]+"…"
    return prefix+text


def still_current(service, query, ref):
    return bool(ref and select_reference(service,query)==ref)
