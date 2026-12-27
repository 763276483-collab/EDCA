"""Scoped Verified-Lesson Selector, Bounded <=256-Char Evidence Packer & Legacy LR Seam.

Guarantees:
- Production retrieval ONLY reads `verified_scoped` lessons matching the requested scope
  (never leaks `candidate`, `pending_verification`, `revoked`, or `expired` lessons).
- Preserves empty-candidate capability: returns empty list & empty pack when nothing matches.
- Enforces strict `<= 256` Unicode character evidence pack budget with separate `evidence_ids`.
- Cache invalidates instantaneously whenever `ledger.get_invalidation_generation()` bumps
  (e.g., on lesson revocation or status change), and remains valid across process restarts.
- Prevents double-injection when a lesson is already present in upstream Harness² library.
- Provides an explicit read-only `LRGateAdapter` seam documenting the legacy v0.7 9-parameter
  LR head (`D:\\EDCA_Memory\\weights\\head_M9_LR8_g192_seed7.npz`), without modifying or
  fabricating weights in EDCA Desktop v0.9.
"""

from __future__ import annotations

import re
import threading
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .ledger import LearnLedger

_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]{1,2}")


def _tokenize(text: str) -> Set[str]:
    low = (text or "").lower()
    raw = _TOKEN_RE.findall(low)
    out: Set[str] = set()
    for t in raw:
        if len(t) == 2 and all("\u4e00" <= c <= "\u9fff" for c in t):
            out.add(t)
            out.add(t[0])
            out.add(t[1])
        else:
            out.add(t)
    return out


class LRGateAdapter:
    """Optional read-only adapter seam for legacy 9-parameter Logistic Regression gate.

    In EDCA Desktop v0.9, production retrieval uses M1.3 K2 hybrid ranking + common trigger
    without loading the legacy v0.7 9-param LR head. This adapter checks whether an explicit
    legacy weights file was configured; when absent, it transparently reports `absent_v09_gap`
    and never fabricates online LR scores.
    """

    def __init__(self, weights_path: str = "") -> None:
        self.weights_path = (weights_path or "").strip()
        self.available = False
        self.param_count: Optional[int] = None
        self.status_reason = "absent_v09_gap_uses_m13_k2_hybrid"
        if self.weights_path:
            p = Path(self.weights_path)
            if p.is_file() and p.suffix == ".npz":
                self.available = True
                self.param_count = 9
                self.status_reason = "legacy_npz_detected_readonly_unmodified"
            else:
                self.status_reason = f"configured_path_missing:{self.weights_path}"

    def info(self) -> Dict[str, Any]:
        return {
            "available": self.available,
            "param_count": self.param_count,
            "weights_path": self.weights_path,
            "status_reason": self.status_reason,
            "weights_frozen": True,
        }


def build_bounded_evidence_pack(
    items: Sequence[Dict[str, Any]],
    *,
    budget_chars: int = 256,
) -> Tuple[str, List[str]]:
    """Pack lesson/evidence snippets strictly within `budget_chars` Unicode characters.

    Returns `(packed_text, included_ids)`. Always enforces `len(packed_text) <= budget_chars`.
    """
    cap = max(32, min(256, int(budget_chars)))
    lines: List[str] = []
    ids: List[str] = []
    used = 0

    for item in items:
        item_id = str(item.get("id") or "").strip()
        if not item_id:
            continue
        text = str(item.get("suggestion") or item.get("mechanism") or item.get("claim") or "").strip()
        text = re.sub(r"\s+", " ", text)
        # Neutralize record boundary spoofing
        text = re.sub(r"\[(r\d+\|)", r"［\1", text)
        if not text:
            continue

        prefix = f"[{item_id}] "
        sep = 1 if lines else 0
        rem = cap - used - sep - len(prefix)
        if rem < 12:
            break
        snippet = text if len(text) <= rem else (text[: rem - 1].rstrip() + "…")
        line = prefix + snippet
        if used + sep + len(line) > cap:
            break
        lines.append(line)
        ids.append(item_id)
        used += sep + len(line)

    packed = "\n".join(lines)
    assert len(packed) <= cap, f"packed evidence exceeded cap ({len(packed)} > {cap})"
    return (packed, ids)


class VerifiedLessonSelector:
    """Scoped cross-agent retrieval over verified lessons with atomic revocation invalidation."""

    def __init__(
        self,
        ledger: LearnLedger,
        *,
        bge_holder: Any = None,
        lr_weights_path: str = "",
        budget_chars: int = 256,
    ) -> None:
        self.ledger = ledger
        self.bge_holder = bge_holder
        self.lr_adapter = LRGateAdapter(lr_weights_path)
        self.budget_chars = max(64, min(256, int(budget_chars)))
        self._lock = threading.Lock()
        self._cache_gen: int = -1
        self._cache: Dict[Tuple[str, str, str, bool], Dict[str, Any]] = {}

    def invalidate_cache(self) -> None:
        with self._lock:
            self._cache.clear()
            self._cache_gen = -1

    def retrieve(
        self,
        *,
        query: str,
        scope: str,
        branch: str = "production",
        already_injected_ids: Optional[Sequence[str]] = None,
        max_k: int = 2,
        budget_chars: Optional[int] = None,
        min_score: float = 0.12,
    ) -> Dict[str, Any]:
        """Retrieve scoped lessons.

        - `branch == "production"`: ONLY `verified_scoped` lessons that are ALSO listed in the
          current `production` state pointer (`active_lesson_ids`) can ever be returned!
        - `branch == "experiment"`: May read `verified_scoped`, `pending_verification`, or
          `candidate` lessons strictly inside an isolated experiment run.
        - `already_injected_ids`: Lesson IDs already present in upstream Harness² library are
          excluded so the same lesson is never double-injected.
        - Returns empty list & empty pack when no lesson passes scope + relevance gate.
        """
        eff_budget = max(64, min(256, int(budget_chars or self.budget_chars)))
        cur_gen = self.ledger.get_invalidation_generation()
        skip_ids = {str(x).strip() for x in (already_injected_ids or []) if str(x).strip()}
        cache_key = (
            query.strip().lower(),
            scope.strip().lower(),
            f"{branch}:{eff_budget}:{max_k}:{','.join(sorted(skip_ids))}",
            bool(self.bge_holder and getattr(self.bge_holder, "status", "") == "ready"),
        )

        with self._lock:
            if self._cache_gen != cur_gen:
                self._cache.clear()
                self._cache_gen = cur_gen
            elif cache_key in self._cache:
                return dict(self._cache[cache_key])

        if branch == "production":
            ptr = self.ledger.get_state_pointer("production")
            active_set = set(ptr.get("active_lesson_ids") or [])
            candidates = [
                les
                for les in self.ledger.list_lessons(status="verified_scoped", scope=scope, limit=100)
                if les["id"] in active_set
            ]
        else:
            candidates = [
                les
                for les in self.ledger.list_lessons(scope=scope, limit=100)
                if les["status"] in ("verified_scoped", "pending_verification", "candidate")
            ]

        q_tokens = _tokenize(query)
        scored: List[Tuple[float, Dict[str, Any]]] = []

        # Optional frozen BGE cosine similarity when BGE is already loaded
        bge_scores: Dict[str, float] = {}
        bge_used = False
        if (
            candidates
            and self.bge_holder is not None
            and getattr(self.bge_holder, "status", "") == "ready"
            and getattr(self.bge_holder, "adapter", None) is not None
        ):
            try:
                adapter = self.bge_holder.adapter
                q_vec = adapter.encode_queries([query])[0]
                doc_texts = [
                    f"{c.get('cue', '')} {c.get('mechanism', '')} {c.get('suggestion', '')}"
                    for c in candidates
                ]
                d_vecs = adapter.encode_passages(doc_texts)
                for c, dv in zip(candidates, d_vecs):
                    dot = sum(float(a) * float(b) for a, b in zip(q_vec, dv))
                    bge_scores[c["id"]] = max(0.0, dot)
                bge_used = True
            except Exception:
                bge_used = False

        for les in candidates:
            lid = les["id"]
            if lid in skip_ids:
                continue
            doc_str = f"{les.get('scope', '')} {les.get('cue', '')} {les.get('mechanism', '')} {les.get('suggestion', '')}"
            d_tokens = _tokenize(doc_str)
            lex = (len(q_tokens & d_tokens) / max(1, len(q_tokens))) if q_tokens else 0.0
            if bge_used and lid in bge_scores:
                score = 0.65 * bge_scores[lid] + 0.35 * lex
            else:
                score = lex
            if score >= min_score:
                scored.append((round(score, 4), les))

        scored.sort(key=lambda x: (-x[0], x[1]["id"]))
        top_items = [x[1] for x in scored[: max(1, int(max_k))]]
        top_scores = {x[1]["id"]: x[0] for x in scored[: max(1, int(max_k))]}

        if not top_items:
            result = {
                "status": "empty",
                "branch": branch,
                "scope": scope,
                "invalidation_generation": cur_gen,
                "retrieval_mode": "hybrid_bge_lexical" if bge_used else "lexical_only",
                "lr_adapter": self.lr_adapter.info(),
                "lessons": [],
                "lesson_ids": [],
                "evidence_ids": [],
                "evidence_pack": "",
                "pack_chars": 0,
            }
        else:
            pack_text, packed_lesson_ids = build_bounded_evidence_pack(top_items, budget_chars=eff_budget)
            packed_set = set(packed_lesson_ids)
            final_lessons = [
                {**it, "match_score": top_scores.get(it["id"], 0.0)}
                for it in top_items
                if it["id"] in packed_set
            ]
            ev_ids: List[str] = []
            for it in final_lessons:
                for eid in it.get("source_evidence_ids") or []:
                    if eid not in ev_ids:
                        ev_ids.append(eid)
            result = {
                "status": "matched",
                "branch": branch,
                "scope": scope,
                "invalidation_generation": cur_gen,
                "retrieval_mode": "hybrid_bge_lexical" if bge_used else "lexical_only",
                "lr_adapter": self.lr_adapter.info(),
                "lessons": final_lessons,
                "lesson_ids": packed_lesson_ids,
                "evidence_ids": ev_ids,
                "evidence_pack": pack_text,
                "pack_chars": len(pack_text),
            }

        with self._lock:
            self._cache[cache_key] = dict(result)
        return result
