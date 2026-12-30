"""Conservative second-slot suppression for automatic, present-tense BGE recall.

Opt-in only. On a sealed evaluation a weak second was sometimes essential.
Only shrink an unchanged top two. No first-place changes, rescoring, new
candidates or corpus-wide thresholds. Manual search remains exhaustive.
"""
from __future__ import annotations

import math
import re

from .memory_context import _TASK
from .memory_scope import _COMPARE, _HISTORY, _RELATIVE_PAST, _norm

_BROAD = re.compile(
    r"各|两个|两种|双方|两项|第二|一起|同时|综合|都|所有|列出|还有|除了|顺便|配合|加上|顺序|步骤|"
    r"什么.*什么|哪些|回顾|怎么做|推荐|思路|帮我写|建议|介绍|一共|一并|或者|还是|也想|另外|再说|"
    r"并且|前后|;|；|原文|原始|全部|逐一|逐条|几次|一般|假设|如果|通用|举例|换成|别查|哪几|合并|"
    r"总结|一个个|梳理|帮忙|后面|先.*再|对照|忘掉|别提|不查|涉及|翻译|改写|换种|关于.{1,12}的事|"
    r"分别|第[一二两三四五六七八九\d]+(?:项|条|个)|清单|汇总|两边|一边|[+\n\r]"
)


def eligible(query, model):
    # Thresholds were tested with this specific local encoder only.
    return (model.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].casefold() == "bge-small-zh-v1.5"
            and 4 <= len(query) <= 80 and re.search(r"[\u3400-\u9fff]", query) is not None
            and query.count("？") + query.count("?") <= 1 and not _TASK.search(query)
            and not _COMPARE.search(query) and not _BROAD.search(query)
            and not _HISTORY.search(query) and not _RELATIVE_PAST.search(query))


def _get(source, field):
    return source.get(field) if isinstance(source, dict) else getattr(source, field, None)


def _labels(source, key):
    return {_norm(v) for v in (_get(source, key) or ())
            if isinstance(v, str) and 2 <= len(v.strip()) <= 48}


def weak_second(query, pair, sixth, peers):
    """Require the first gap to dominate the entire next four gaps.

    S1 - S2 >= S2 - S6 tests local isolation without treating the semantic
    score as a probability. Both score channels must support a single answer.
    """
    if len(pair) != 2 or sixth is None or pair[0]["space_id"] != pair[1]["space_id"]:
        return False
    first, second = pair
    for r in pair:
        if (r["actor"] != "user" or r["status"] != "active" or r["modality"] not in ("actual", "current")
                or r["kind"] in ("plan", "event", "fused") or r.get("_overlay") or r.get("_prior_pending")
                or r.get("previous_version") or peers.get(r["memory_id"]) or r.get("_category") == "项目经验"):
            return False
        source = r.get("_origin")
        if not source or any(_get(source, k) for k in ("pinned", "supersedes_id", "valid_to")):
            return False
    values = [first["raw_score"], second["raw_score"], sixth, first["semantic_score"],
              second["semantic_score"], first["lexical_score"], second["lexical_score"]]
    if not all(isinstance(v, (float, int)) and math.isfinite(v) and 0 <= v <= 1 for v in values):
        return False
    # Equal fixed point comparisons for the SQL and cached float paths.
    a, b, tail, sa, sb, la, lb = (round(10000 * v) for v in values)
    if (b < tail or a - b < max(550, b - tail) or sa < 6500 or sa - sb < 400
            or sb > 8200 or lb > 5000 or lb - la > 500):
        return False
    # A score gap alone cannot distinguish a weak complement from a
    # distraction. Require *different* named entities, and keep any item
    # carrying an independent or shared explicit topic.
    text = _norm(query)
    x, y = first["_origin"], second["_origin"]
    left, right = _labels(x, "entities"), _labels(y, "entities")
    if not left or not right:
        return False
    if any(a in b or b in a for a in left for b in right):
        return False
    if any(word in text for word in right | _labels(y, "keywords")):
        return False
    if any(len(key) >= 3 for key in set(second.get("match_clues", ())) - set(first.get("match_clues", ()))):
        return False
    return True
