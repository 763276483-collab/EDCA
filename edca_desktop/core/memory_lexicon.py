"""Exact lexical scoring over immutable, space-local posting lists.

The input documents and queries are sets. For a term t add one to each
document in P(t). The resulting integer equals len(query & d_terms).
Scoring, visibility and threshold decisions stay with the retriever.
"""
from __future__ import annotations

import os
from types import MappingProxyType

BLOCK_SIZE = 128
# Limit extra memory per space. The existing frozen sets always cover the
# unindexed suffix. Keys are references to terms already owned by each entry.
_MAX_BLOCKS = 256
_MAX_COST = 12 << 20


def build_lexicon(entries, by_id, previous):
    if os.environ.get("EDCA_ENABLE_LEXICAL_BLOCKS", "1").strip().lower() in ("0", "false", "no", "off"):
        return None, (), 0
    if len(entries) < BLOCK_SIZE:
        return (), (-1,) * len(entries), 0
    blocks, slots = [], [-1] * len(entries)
    cost = 0
    for block in (getattr(previous, "lex_blocks", None) or ()):
        ids, postings = block
        # An incremental rebuild may reorder rows. Reuse only when the same
        # documents still share the immutable token sets by identity.
        if not all(mid in by_id and
                   entries[by_id[mid]].d_terms is previous.entries[previous.entry_index_by_id[mid]].d_terms
                   for mid in ids):
            continue
        offset = len(blocks) * BLOCK_SIZE
        for j, mid in enumerate(ids):
            slots[by_id[mid]] = offset + j
        blocks.append(block)
        cost += 4_096 + 96 * len(postings) + sum(len(entries[by_id[mid]].d_terms) for mid in ids)

    loose = [i for i, pos in enumerate(slots) if pos < 0]
    for start in range(0, len(loose) - BLOCK_SIZE + 1, BLOCK_SIZE):
        if cost >= _MAX_COST or len(blocks) >= _MAX_BLOCKS:
            break
        part = loose[start:start + BLOCK_SIZE]
        size = sum(len(entries[row].d_terms) for row in part)
        if size > 131_072:
            continue
        bucket = {}
        for j, row in enumerate(part):
            for token in entries[row].d_terms:
                posting = bucket.get(token)
                if posting is None:
                    posting = bucket[token] = bytearray()
                posting.append(j)
        extra = 4_096 + 96 * len(bucket) + size
        if cost + extra > _MAX_COST:
            break
        cost += extra
        offset = len(blocks) * BLOCK_SIZE
        for j, row in enumerate(part):
            slots[row] = offset + j
        ids = tuple(entries[row].memory_id for row in part)
        blocks.append((ids, MappingProxyType({t:bytes(v) for t,v in bucket.items()})))
    return tuple(blocks), tuple(slots), cost


def score_visible(snapshot, visible, terms, out):
    """Write only authorized visible positions. No approximations or truncation."""
    if not visible or not terms:
        return
    entries = snapshot.entries
    n = len(terms)
    blocks = snapshot.lex_blocks
    # Interned token sets may cover almost the entire visible slice.
    # Reuse only exact identity. At most one block of exceptions is tried
    # before the normal path overwrites the whole visible slice.
    if blocks is not None and len(visible) >= 2 * BLOCK_SIZE and isinstance(visible, (tuple, list)):
        mid = len(visible) // 2
        common = entries[visible[mid][0]].d_terms
        if entries[visible[mid - 1][0]].d_terms is common:
            value = len(terms & common) / n
            misses = 0
            for row, position in visible:
                words = entries[row].d_terms
                if words is not common:
                    misses += 1
                    if misses > BLOCK_SIZE:
                        break
                out[position] = value if words is common else len(terms & words) / n
            else:
                return
    # For sparse filters and unusually long queries the direct intersection
    # is cheaper than traversing the entire term-by-block Cartesian product.
    if not blocks or len(visible) * 3 < len(entries) or n > 128:
        for row, position in visible:
            out[position] = len(terms & entries[row].d_terms) / n
        return
    counts = [0] * (len(blocks) * BLOCK_SIZE)
    offset = 0
    for _, postings in blocks:
        for term in terms:
            for j in postings.get(term, ()):
                counts[offset + j] += 1
        offset += BLOCK_SIZE
    slots = snapshot.lex_slots
    for row, position in visible:
        idx = slots[row]
        out[position] = (counts[idx] if idx >= 0 else len(terms & entries[row].d_terms)) / n
