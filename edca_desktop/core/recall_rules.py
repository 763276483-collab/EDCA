"""Visibility, evidence and presentation rules shared by indexed and scan retrieval.

No new authorization is granted here. In particular an incomplete connected
component is a reason to withhold a claim, never to select the visible side.
"""
from __future__ import annotations

import re
import unicodedata
from datetime import timezone, timedelta
from typing import FrozenSet, NamedTuple

from .memory_scope import build_scope_features
from .memory_boundary import exclusive_request, project_boundary as exact_project_boundary
from .memory_context import spoken_question
from .memory_time import RevisionPlan, resolve_revisions
from . import memory_claims
from .memory_lineage import link_ids
from .memory_clock import checked_as_of, iso_lte, safe_parse_dt

_ZONE = timezone(timedelta(hours=8))
_TIME = re.compile(
    r"之前|此前|原来|以前|原先|过去|历史|当时|上次|上回|那次|当年|次数|几次|多少次|哪次|"
    r"重复|分别|各自|记录过|提过|说过|提到过|每次|哪天|日期|什么时候|哪个会话|来源|原文|"
    r"证据|哪条|时间线|更改|纠正|修订|撤销|版本对比|逐条|对比|昨天|今天|明天|截至|\d{1,4}[年月日]|"
    r"\b(?:history|historical|earlier|previously|before|when|times|count|sources?|as of)\b", re.I)
_PERSONAL = re.compile(
    r"我(?:们)?(?:的|上次|之前|以前|说过|确定|决定|要求|选了|定了|偏好|喜欢)|"
    r"约定|已确认|偏好|回忆|你还记得|你记得|本地记忆|个人记忆|记忆库|"
    r"\b(?:my|mine|our|ours|we agreed|personal)\b", re.I)
_EVENT = re.compile(
    r"打卡|签到|第[一二三四五六七八九十\d]+次|今天|昨天|刚刚|本次|这次|刚才|上周|本周|"
    r"\b(?:today|yesterday|just now|this week)\b", re.I)


COMPARE_RE = re.compile(r"版本对比|对比版本|历史版本|历次修订|修订历史|变更历史|前后变化|新旧(?:版本|对比)|"
                         r"(?:之前|原来|此前|以前|原先|过去)[和与跟、到](?:现在|当前)|"
                         r"\b(?:version history|compare versions|then and now)\b", re.I)
ASKING_PRIOR_RE = re.compile(r"(?:之前|原来|此前|以前|原先|改之前)|" + COMPARE_RE.pattern, re.I)


def project_boundary(query):
    return exact_project_boundary(query) or spoken_question(query)


def allows_public(query):
    return not (exclusive_request(query) or _PERSONAL.search(query) or _TIME.search(query))


def current_lookup(query, recent_history, temporal):
    return (not recent_history and not temporal.explicit_as_of and temporal.mode == "current"
            and temporal.effective_date == temporal.knowledge_cutoff and not _TIME.search(query))


def norm_tag(tag):
    return unicodedata.normalize("NFKC", tag).strip().casefold() if isinstance(tag, str) else ""



def checked_focus(tags) -> FrozenSet[str]:
    if tags is None:
        return frozenset()
    if not isinstance(tags, (list, tuple)) or not 1 <= len(tags) <= 8:
        raise ValueError("请提供 1 到 8 个完整的项目名、关键词或实体名")
    values = set()
    for tag in tags:
        if (not isinstance(tag, str) or not 1 <= len(tag) <= 96
                or any(ord(c) < 32 or ord(c) == 127 for c in tag)):
            raise ValueError("范围标签无效")
        key = norm_tag(tag)
        if not key or len(key) > 96:
            raise ValueError("范围标签无效")
        values.add(key)
    return frozenset(values)


def tag_set(keywords, entities):
    return frozenset(v for items in (keywords, entities) for s in items if (v := norm_tag(s)))


def scope_of(m):
    return build_scope_features(**{k: m.get(k) for k in (
        "summary", "entities", "keywords", "category", "curation_status", "speaker",
        "status", "modality", "space_id", "recorded_at")})


def project_filter(boundary, authorized):
    """One request, no global corpus or cross-session text cache.

    A tag can qualify a row for consideration, never overrule a contradiction
    in its actual delivered text. Only authorized project space names may be
    used to recognize an unquoted competing subject.
    """
    from functools import lru_cache
    from .memory_quote_guard import quote_veto
    marked = boundary.matching_spaces(authorized)
    names = frozenset(
        norm_tag(s.get("name")) for s in authorized.values()
        if s.get("kind") == "project" and not s.get("excluded") and isinstance(s.get("name"), str)
    )

    @lru_cache(maxsize=64)
    def clean(text):
        return not quote_veto(boundary, text, "", False, known_projects=names)

    def accepts(features, tags, source):
        if not boundary.accepts(features, tags, marked):
            return False
        if isinstance(source, dict):
            c = source.get("curation")
            text = source.get("summary") if isinstance(c, dict) else source.get("verbatim_quote")
            topic = c.get("topic") if isinstance(c, dict) else None
        else:
            text = source.summary if source.curated else source.verbatim_quote
            topic = source.curation_topic if source.curated else None
        return bool(isinstance(text, str) and text.strip() and clean(text)
                    and (not topic or (isinstance(topic, str) and clean(topic))))

    return accepts


class Overlay(NamedTuple):
    sources: tuple
    auto: bool
    collapse: bool


def overlay_info(kind, curation):
    if kind != "fused":
        return None
    meta = curation.get("fusion") if isinstance(curation, dict) else None
    sources = link_ids(meta)
    if not sources:
        # Legacy records have no verifiable multi-source lineage.
        return Overlay((), False, False)
    auto = meta.get("auto_eligible") is True and meta.get("state") in ("equivalent", "complementary")
    return Overlay(sources, auto, auto and meta.get("strategy") == "supersede_sources")


_REQUEST_ORIGINAL = re.compile(r"原文|原话|逐条|哪几条|哪几次|几次|多少次|出处|引用来源|原始记录|"
                                r"\b(?:sources?|original|verbatim|chronology|occurrences?)\b", re.I)


def overlay_exclusions(records, query, auto, temporal, plan, focus, pinned=(), compatible=None):
    """Apply the user's reversible collapse only where the summary itself is
    visible. An earlier view, explicit source request or stricter label filter
    must not be left empty by an invisible overlay.
    """
    hidden = set()
    original = _REQUEST_ORIGINAL.search(query) and "融合" not in query
    for mid, overlay, recorded, start, tags in records:
        if not overlay:
            continue
        if (not overlay.sources or (auto and not overlay.auto) or original or (focus and not focus.issubset(tags))
                or (compatible is not None and (mid not in compatible or
                    any(source not in compatible for source in overlay.sources)))
                or mid in plan.hidden or any(s in plan.hidden or s in plan.conflicts for s in overlay.sources)):
            hidden.add(mid)
            continue
        try:
            if (not iso_lte(recorded, temporal.knowledge_cutoff)
                    or not iso_lte(start, temporal.effective_date)):
                hidden.add(mid)
                continue
        except (TypeError, ValueError, OverflowError):
            hidden.add(mid)
            continue
        if overlay.collapse and not _TIME.search(query):
            hidden.update(mid for mid in overlay.sources if mid not in pinned)
    return hidden


def fold_lineage(rows, peers):
    """Keep the best ranked representative of overlapping evidence in K2/3.
    Do not refill a duplicate slot with a lower-ranked unrelated result.
    """
    if not any(r.get("_overlay") for r in rows) or any(peers.get(r["memory_id"]) for r in rows):
        return rows
    # A pin is a deliberate request to keep a particular occurrence visible.
    for row in rows:
        src = row.get("_origin")
        if (src.get("pinned") if isinstance(src, dict) else getattr(src, "pinned", False)):
            return rows
    seen, kept = set(), []
    for row in rows:
        overlay = row.get("_overlay")
        ids = overlay.sources if overlay and overlay.sources else (row["memory_id"],)
        if seen.isdisjoint(ids):
            kept.append(row)
            seen.update(ids)
    return kept


def revision_plan(groups, temporal, compare, include_superseded, *, db=None, spaces=(), deadline=None):
    """Unite disjoint space plans using memory_id (a database PRIMARY KEY)."""
    plans = []
    for i, rows in enumerate(groups):
        claims = memory_claims.claims(db, spaces[i], deadline=deadline) if db is not None else ()
        plans.append(memory_claims.resolve(rows, claims, knowledge_cutoff=temporal.knowledge_cutoff,
                                           effective_date=temporal.effective_date, compare=compare,
                                           include_superseded=include_superseded))
    if len(plans) == 1:
        return plans[0]
    return RevisionPlan(
        *(frozenset().union(*(getattr(p, k) for p in plans))
          for k in ("hidden", "restored", "historical")),
        conflicts={mid: peers for p in plans for mid, peers in p.conflicts.items()},
        suppressed_previous=frozenset().union(*(p.suppressed_previous for p in plans)),
    )


def presented_version(mid, body, status, has_prev, curated, plan, prior_pending=False):
    """Summarize the valid state at the requested point, never later events."""
    if mid in plan.historical or (status == "superseded" and mid not in plan.restored):
        return "[旧计划/已被修订] " + body, "superseded"
    if has_prev and not curated:
        body = "[当前有效/已修订] " + body
    if mid in plan.restored:
        return body, "pending_confirm" if prior_pending else "active"
    return body, status


def label_record(line, meta, raw):
    """Keep provenance and explicit modality even for a late matching window.

    The packer infers these from a short excerpt. An explicit field on the
    stored record is stronger, e.g. a calendar item with no future tense.
    """
    actor, overlay = meta["actor"], meta.get("_overlay")
    modality = meta.get("modality")
    status = meta.get("status")
    pending = (status == "pending_confirm" or meta.get("_prior_pending"))
    historical = status == "superseded" and not raw.startswith("[旧计划/已被修订]")
    if overlay:
        label = "融合摘要" if overlay.sources else "旧版融合"
    elif pending:
        label = "待核"
    elif actor not in ("user", "assistant"):
        label = "工具" if actor == "tool" else "来源未知"
    elif meta.get("curated"):
        # Curated excerpts contain a topic and edited summary, not a quote.
        label = "助手摘要" if actor == "assistant" else "用户摘要"
    else:
        label = ""
    if not overlay and (modality in ("planned", "speculated", "historical") or meta.get("kind") == "plan"):
        marker = {"historical": "历史", "speculated": "推测"}.get(modality, "计划")
        if label:
            label += "·" + marker
        else:
            label = ("助手" if actor == "assistant" else "用户") + marker
    if historical:
        label = (label or ("助手" if actor == "assistant" else "用户")) + "·旧版"
    if not label:
        return line
    return re.sub(r"^(\[[^|]+\|)[^|]+", lambda m: m[1] + label, line, count=1)


def known_peers(peers, at, lookup):
    """Only remove demonstrably later records. An unavailable node (e.g.
    excluded session) must still prevent an incomplete one-sided conclusion.
    """
    return [mid for mid in peers if (stamp := lookup(mid)) is None or stamp <= at]


def merge_peers(db_peers, revision_peers):
    if not revision_peers:
        return list(db_peers)
    return sorted(set(db_peers).union(revision_peers))


class Components(NamedTuple):
    extra: tuple = ()
    groups: tuple = ()
    incomplete: bool = False


def snapshot_fence(snapshots):
    return {s.space_id: (s.db_instance_id, s.db_generation, s.space_generation, s.data_version, None)
            for s in snapshots}


def scan_fence(db, spaces, deadline):
    if not hasattr(db, "index_state_token"):
        return {}
    fence = {}
    for space in spaces:
        t = db.index_state_token(space, deadline=deadline)
        fence[space] = (t["db_instance_id"], t["db_generation"], t["space_generation"],
                        t["data_version"], t["total_changes"] if t["total_changes_mismatch"] else None)
    return fence


def fence_matches(db, fence, items):
    """Under db._lock, after rechecking grants. Detect a new sibling or edge
    even when none of the previously selected rows themselves have changed.
    A tracked delivery is not a memory write and must not invalidate snapshots.
    """
    if not fence:
        return True
    dv = int(db.conn.execute("PRAGMA data_version").fetchone()[0])
    changes = db.conn.total_changes
    unsynced = changes if changes != db._expected_total_changes else None
    for space, (instance, gen, sgen, old_dv, raw) in fence.items():
        if (instance, gen, old_dv, raw) != (db._db_instance_id, db._memory_generation, dv, unsynced):
            return False
        live_generation = db._space_generations.get(space, 0)
        if sgen == live_generation:
            continue
        # Unrelated writes should not starve readers. A precise change log
        # plus a live check for newly attached descendants/peers is sufficient.
        changed = db.get_dirty_memory_ids_since(space, sgen, live_generation)
        selected = {i["memory_id"] for i in items if i["space_id"] == space}
        if changed is None or not selected.isdisjoint(changed):
            return False
        if not selected or not changed:
            continue
        ph = ",".join("?" for _ in changed)
        linked = db.conn.execute(
            f"SELECT 1 FROM memories WHERE memory_id IN ({ph}) AND supersedes_id IS NOT NULL LIMIT 1",
            changed).fetchone()
        if linked:
            return False
        # Do not infer an absent edge from the status label alone.
        peers = db.get_space_unresolved_conflict_map(space)
        if any(peers.get(m) for m in selected) or any(i.get("conflict_peer_ids") for i in items):
            return False
    return True


def _family_rows(db, space, selected):
    """Fetch only reachable family members, including siblings sharing a
    now absent parent. A UNION visit set terminates cycles. Neither an absent
    parent ID nor an out-of-space link lets a body cross the SQL boundary.
    """
    ph = ",".join("?" for _ in selected)
    return db.conn.execute(
        "WITH RECURSIVE family(mid) AS ("
        f"SELECT memory_id FROM memories WHERE space_id=? AND memory_id IN ({ph}) "
        "UNION SELECT m.supersedes_id FROM family f JOIN memories m ON m.memory_id=f.mid "
        "WHERE m.space_id=? AND m.deleted_at IS NULL AND m.supersedes_id IS NOT NULL "
        "AND m.memory_id NOT IN (SELECT memory_id FROM edca_withheld_memories) "
        "UNION SELECT m.memory_id FROM family f JOIN memories m ON m.supersedes_id=f.mid "
        "WHERE m.space_id=? AND m.deleted_at IS NULL AND m.supersedes_id IS NOT NULL "
        "AND m.memory_id NOT IN (SELECT memory_id FROM edca_withheld_memories)) "
        "SELECT memory_id,space_id,status,modality,recorded_at,effective_at,valid_to,supersedes_id "
        "FROM memories WHERE memory_id IN (SELECT mid FROM family) AND space_id=? "
        "AND deleted_at IS NULL AND memory_id NOT IN (SELECT memory_id FROM edca_withheld_memories)",
        (space, *selected, space, space, space))


def final_versions_ok(db, selected, space, query, now, items=()):
    """Check the live time slice, not only the already selected row hashes.

    A new sibling may make a branch disputed without changing its texts.
    A scheduled revision can take effect without a single database write.
    The normal flat case is a bounded check and an indexed child probe.
    """
    if not selected:
        return True
    from .memory_clock import resolve_temporal_perspective
    try:
        temporal = resolve_temporal_perspective(query or "", now)
    except (ValueError, TypeError, OverflowError):
        return False
    before = bool(ASKING_PRIOR_RE.search(query or ""))
    compare = bool(COMPARE_RE.search(query or "")) or (
        before and temporal.mode == "current" and not temporal.parsed_date)
    for row in selected.values():
        if not iso_lte(row["recorded_at"], temporal.knowledge_cutoff):
            return False
        if not before and temporal.mode == "current" and row["modality"] == "historical":
            return False
    marks = ",".join("?" for _ in selected)
    if any(row["supersedes_id"] or row["valid_to"] or row["status"] == "superseded"
           for row in selected.values()) or db.conn.execute(
               f"SELECT 1 FROM memories WHERE space_id=? AND supersedes_id IN ({marks}) "
               "AND deleted_at IS NULL LIMIT 1", (space, *selected)).fetchone() or db.conn.execute(
               f"SELECT 1 FROM memory_claim_members WHERE space_id=? AND source_id IN ({marks}) LIMIT 1",
               (space, *selected)).fetchone():
        result = memory_claims.family_plan(db, space, selected, knowledge_cutoff=temporal.knowledge_cutoff,
                                           effective_date=temporal.effective_date, compare=compare)
    else:
        result = resolve_revisions(selected.values(), knowledge_cutoff=temporal.knowledge_cutoff,
                                   effective_date=temporal.effective_date, compare=compare)
    if any(mid in result.hidden or mid in result.conflicts for mid in selected):
        return False
    for item in items:
        mid = item.get("memory_id")
        if mid not in selected:
            return False
        if item.get("status") and ((item["status"] == "superseded") != (mid in result.historical)):
            return False
        previous = item.get("previous_version")
        if previous is None:
            continue
        if mid in result.suppressed_previous or not selected[mid]["supersedes_id"]:
            return False
        row = db.conn.execute(
            "SELECT memory_id,summary,verbatim_quote,recorded_at,effective_at,valid_to "
            "FROM memories WHERE memory_id=? AND space_id=? AND deleted_at IS NULL "
            "AND status IN ('active','superseded') AND kind<>'fused' AND pending_before_revision=0 "
            "AND space_id IN (SELECT space_id FROM spaces WHERE excluded=0) "
            "AND memory_id NOT IN (SELECT memory_id FROM edca_withheld_memories)",
            (selected[mid]["supersedes_id"], space)).fetchone()
        if row is None or dict(row) != previous or not iso_lte(row["recorded_at"], temporal.knowledge_cutoff):
            return False
    return True


def verify_restorations(db, spaces, restored, cutoff, effective):
    """Rare path only. Re-derive past validity directly from live metadata.
    No caller-supplied set may make a superseded memory current by itself.
    """
    if not restored:
        return True
    checked = set()
    for space in spaces:
        checked.update(memory_claims.family_plan(db, space, restored, knowledge_cutoff=cutoff,
                                                 effective_date=effective).restored)
    return set(restored).issubset(checked)


def complete_groups(seeds, adjacency, visible, *, cap=32) -> Components:
    """BFS on direct edges. 'A-B-C' denotes one review group, not A-C conflict."""
    expanded, seen, groups = [], set(), []
    selected = set(seeds)
    for mid in seeds:
        if mid in seen or not adjacency.get(mid):
            continue
        queue = [mid]
        seen.add(mid)
        if len(seen) > cap:
            return Components(incomplete=True)
        for here in queue:
            for peer in adjacency.get(here, ()):
                if peer in seen:
                    continue
                if peer not in visible or len(seen) >= cap or here not in adjacency.get(peer, ()):
                    return Components(incomplete=True)
                seen.add(peer)
                queue.append(peer)
                if peer not in selected:
                    expanded.append(peer)
        groups.append(tuple(queue))
    return Components(tuple(expanded), tuple(groups))


def fragment_relationships(db, memory, now):
    """Current dispute group for an explicit ID read, without inventing edges.

    A fragment is not an automatic claim about a query time. Include only
    direct alternatives' bodies, with graph references to indirect neighbors.
    A missing, excluded or oversized group must not yield a one-sided report.
    The caller holds db._lock and verifies the committed read generation.
    """
    space, seed = memory["space_id"], memory["memory_id"]
    graph = db.get_space_unresolved_conflict_map(space)
    pending, visited = [seed], set()
    while pending:
        plan = memory_claims.family_plan(db, space, pending, knowledge_cutoff=now,
                                         effective_date=now, compare=True)
        visited.update(pending)
        if seed in plan.historical and memory.get("status") == "active":
            memory["copy_status"] = "superseded"
        elif seed in plan.hidden and memory.get("status") == "active" and db.conn.execute(
                "SELECT 1 FROM memory_claim_members WHERE source_id=?", (seed,)).fetchone():
            memory["copy_status"] = "pending_confirm"
        for mid, peers in plan.conflicts.items():
            graph[mid] = merge_peers(graph.get(mid, ()), peers)
        component = complete_groups([seed], graph, graph)
        if component.incomplete:
            return None
        if not component.extra:
            return {}, []
        pending = [mid for mid in component.extra if mid not in visited]
    group = component.groups[0]
    rows = db.get_memories_by_ids(component.extra, include_vectors=False, include_deliveries=False)
    from .memory_lineage import shareable
    if (len(rows) != len(component.extra) or any(
            r.get("space_id") != space or r.get("status") in ("deleted", "superseded")
            or not shareable(r) for r in rows)):
        return None
    edges = [[a, b] for a in group for b in graph.get(a, ()) if a < b and b in group]
    detail = {"memory_ids": list(group), "edges": edges}
    return detail, [r for r in rows if r["memory_id"] in graph[seed]]


def _reference_stamp(meta):
    # Display only fixed labels and a parsed record date. No snippets, tags
    # or arbitrary stored enum values are allowed in a blocked result.
    label = {"user": "用户", "assistant": "助手", "tool": "工具"}.get(meta.get("actor"), "来源未知")
    qualifier = {"planned": "计划", "historical": "历史", "speculated": "推测"}.get(meta.get("modality"))
    if qualifier or meta.get("kind") == "plan":
        label += "·" + (qualifier or "计划")
    when = safe_parse_dt(meta.get("recorded_at"))
    try:
        day = when.astimezone(_ZONE).date().isoformat() if when else "日期未知"
    except (ValueError, OverflowError):
        day = "日期未知"
    return day + " " + label


def conflict_notice(groups, ids, budget, rows=None):
    """Give all sides identical detail or fall back to local aliases only."""
    aliases = {mid: f"c{i}" for i, mid in enumerate(ids, 1)}
    names = " / ".join("、".join(aliases[m] for m in group) for group in groups)
    options = []
    if names:
        if rows and all(m in rows for m in ids):
            detail = " / ".join("、".join(f"{aliases[m]} {_reference_stamp(rows[m])}" for m in group)
                                for group in groups)
            options.append(f"[冲突待确认] 仅列引用、记录日与来源。{detail}。正文超出预算，请核对同组各条，勿按日期裁决。")
        options.append(f"[冲突待确认] {names}。内容超出预算，请分组核对引用，暂勿采信单条。")
    options.extend(("[冲突待确认] 存在未解决冲突且超出预算，请通过引用核对双方。",
                    "[冲突待确认] 超预算，请按引用核对双方", "[冲突待确认，请查引用]", "[冲突待确认]"))
    return next((s for s in options if len(s) <= budget), options[-1][:max(budget, 0)])


def same_occurrence(a, b):
    """Exact read-time fold. Do not infer a vote or mutate stored originals."""
    if (a["actor"] != "user" or b["actor"] != "user" or a["curated"] or b["curated"]
            or a["previous_version"] or b["previous_version"] or a["body"] != b["body"]
            or a["space_id"] != b["space_id"] or a["summary"] != b["summary"]
            or a["source_agent"] != b["source_agent"] or len(a["body"]) < 12
            or _EVENT.search(a["body"])):
        return False
    from .memory_fusion_math import context_dependent
    if context_dependent(a["body"]) or context_dependent(a["summary"]):
        return False
    x, y = a.get("_origin"), b.get("_origin")
    if x is None or y is None:
        return False
    getx = x.get if isinstance(x, dict) else lambda k: getattr(x, k, None)
    gety = y.get if isinstance(y, dict) else lambda k: getattr(y, k, None)
    if (getx("status") != "active" or getx("modality") not in ("actual", "current")
            or getx("kind") in ("fused", "fusion", "event") or getx("pinned")
            or any(f(k) for f in (getx, gety) for k in ("fusion", "supersedes_id", "valid_to"))
            or any(getx(k) != gety(k) for k in ("kind", "modality", "verbatim_quote", "status",
                "category", "keywords", "entities", "pinned", "importance", "confidence", "curation_status"))):
        return False
    try:
        for key in ("recorded_at", "effective_at"):
            t1, t2 = (safe_parse_dt(f(key)) for f in (getx, gety))
            if not t1 or not t2:
                return False
            if t1.astimezone(_ZONE).date() != t2.astimezone(_ZONE).date() or abs((t1 - t2).total_seconds()) > 3600:
                return False
    except (ValueError, TypeError, AttributeError, OverflowError):
        return False
    return True
