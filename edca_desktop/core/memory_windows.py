"""Exact, lazy sentence retrieval bound to one authorized space snapshot.

For each matching term, a bit in its postings denotes a sentence. Bit-sliced
addition computes the intersection cardinality for every sentence in parallel.
Discarding zeroes from the most-significant plane down retains the maximum;
the least set bit breaks ties in original order. This is the same argmax as
lexical_coverage because its denominator depends only on the question.
"""
from __future__ import annotations

import os
import sys
import threading
from collections import OrderedDict
from typing import NamedTuple

from edca.tokenizer import split_sentences_with_spans, tokenize_terms
from edca_m13.packer import extract_safe_window
from .privacy import sanitize_for_agent_boundary

_MAX_SENTENCES = 768
_MAX_TEXT = 48000
_LIMIT = 4 * 1024 * 1024


class WindowIndex(NamedTuple):
    text: str
    spans: tuple
    masks: dict
    cost: int


def best_sentence(masks, query_terms, n):
    planes = []
    for term in query_terms:
        carry = masks.get(term, 0)
        i = 0
        while carry:
            if i == len(planes):
                planes.append(carry)
                break
            old = planes[i]
            planes[i] = old ^ carry
            carry &= old
            i += 1
    if not planes:
        return 0
    winners = (1 << n) - 1
    for plane in reversed(planes):
        preferred = winners & plane
        if preferred:
            winners = preferred
    return (winners & -winners).bit_length() - 1


def prepare(text):
    cost = 384 + sys.getsizeof(text)
    if len(text) <= 220 or len(text) > _MAX_TEXT:
        return WindowIndex(text, (), {}, cost)
    sentences = split_sentences_with_spans(text)
    if not sentences or len(sentences) > _MAX_SENTENCES:
        return WindowIndex(text, (), {}, cost)
    spans = tuple((a, b) for _, a, b in sentences)
    masks = {}
    if len(spans) > 1:
        for i, (seg, _, _) in enumerate(sentences):
            bit = 1 << i
            for term in tokenize_terms(seg):
                masks[term] = masks.get(term, 0) | bit
    # Conservative charge, including string keys, int postings and tuples.
    cost += 148 * len(spans) + sys.getsizeof(masks)
    cost += sum(sys.getsizeof(k) + sys.getsizeof(v) + 16 for k, v in masks.items())
    return WindowIndex(text, spans, masks, cost)


def excerpt(index, query, query_terms, limit=220):
    text, spans, masks, _ = index
    if len(text) <= limit:
        return text
    if not spans:
        return extract_safe_window(text, query, max_chars=limit)[0]
    lo = hi = best_sentence(masks, query_terms, len(spans))
    while True:
        a, b = spans[lo][0], spans[hi][1]
        if hi + 1 < len(spans) and spans[hi + 1][1] - a <= limit:
            hi += 1
        elif lo and b - spans[lo - 1][0] <= limit:
            lo -= 1
        else:
            return text[a:min(b, a + limit)]


class WindowCache:
    """Small LRU. No queries, scores, mutable rows, or user IDs in global state.

    The owner is a single immutable snapshot. There is no disk persistence or
    cache transfer across a revision, space, DB switch or rollback. Long text
    is sanitized before indexing; full authorization is still checked on return.
    """
    def __init__(self, limit=_LIMIT):
        self.limit = max(0, int(limit)) if os.environ.get("EDCA_ENABLE_WINDOW_CACHE", "1") != "0" else 0
        self.cost = self.hits = self.misses = 0
        self._entries = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key, body, conflict):
        with self._lock:
            hit = self._entries.get(key)
            if hit is not None:
                self.hits += 1
                self._entries.move_to_end(key)
                return hit
            self.misses += 1
        clean = sanitize_for_agent_boundary(body)
        if conflict and not clean.startswith("[冲突待确认]"):
            clean = "[冲突待确认] " + clean
        index = prepare(clean)
        if index.cost > self.limit:
            return index
        with self._lock:
            # Concurrent builders use the same immutable entry and label.
            if key in self._entries:
                return self._entries[key]
            while self._entries and self.cost + index.cost > self.limit:
                self.cost -= self._entries.popitem(last=False)[1].cost
            self._entries[key] = index
            self.cost += index.cost
        return index


def windowed_rows(ranked, query, limit=220):
    """Reuse the frozen packer's formatter, per-request IDs and prefix budget.

    Excerpt coordinates are intentionally private to this call. Neither the
    derived candidates nor a reference to their snapshot leaves the service.
    """
    query_terms = None
    prepared = []
    for row in ranked:
        body = row["body"]
        conflict = bool(row.get("conflict_peer_ids"))
        cache = row.get("_text_cache")
        if not cache or not cache.limit:
            body = sanitize_for_agent_boundary(body)
            if conflict and not body.startswith("[冲突待确认]"):
                body = "[冲突待确认] " + body
        else:
            key = (row["memory_id"], row["status"], bool(row.get("previous_version")), conflict)
            index = cache.get(key, body, conflict)
            if query_terms is None and len(index.text) > limit:
                query_terms = tokenize_terms(query)
            body = excerpt(index, query, query_terms, limit)
        prepared.append({"source_turn_id": row["source_turn_id"], "actor": row["actor"],
                         "recorded_at": row["recorded_at"], "body": body})
    return prepared
