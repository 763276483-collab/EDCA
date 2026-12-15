"""Chinese + alphanumeric tokenizer & span utilities per EDCA v0.8 Section 4.1."""

from __future__ import annotations

import re
import unicodedata
from typing import Iterable, List, Optional, Set, Tuple

_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_TOKEN_RE = re.compile(r"[a-z0-9]+(?:[._-][a-z0-9]+)*")
_WHITESPACE_RE = re.compile(r"\s+")

_STOP_SINGLE_CJK = frozenset("的了呢吗吧呀啊哦嗯把被让给在和与及就都也又很更最这那")
NEGATION_TOKENS = frozenset({"不", "没", "没有", "无", "未", "非", "并非", "别", "不要", "不是", "没走", "未写"})


def normalize_for_matching(text: str) -> str:
    norm = unicodedata.normalize("NFKC", text)
    norm = norm.lower()
    norm = _WHITESPACE_RE.sub(" ", norm).strip()
    return norm


def tokenize_terms(
    text: str,
    exact_entities: Optional[Iterable[str]] = None,
) -> Set[str]:
    norm = normalize_for_matching(text)
    if not norm:
        return set()

    terms: Set[str] = set()

    for m in _ASCII_TOKEN_RE.finditer(norm):
        tok = m.group(0)
        if tok:
            terms.add(tok)
            u_match = re.match(r"^(\d+(?:\.\d+)?)([a-z]+)$", tok)
            if u_match:
                terms.add(u_match.group(1))
                terms.add(u_match.group(2))

    for m in _CJK_RUN_RE.finditer(norm):
        seg = m.group(0)
        n = len(seg)
        if n == 1:
            if seg not in _STOP_SINGLE_CJK or seg in NEGATION_TOKENS:
                terms.add(seg)
        else:
            for i in range(n - 1):
                terms.add(seg[i : i + 2])
            # Skip-aspect bigram across Chinese aspect particles 了/过/着
            for i in range(1, n - 1):
                if seg[i] in ("了", "过", "着"):
                    terms.add(seg[i - 1] + seg[i + 1])
            for ch in seg:
                if ch in NEGATION_TOKENS:
                    terms.add(ch)

    if exact_entities:
        for ent in exact_entities:
            e_norm = normalize_for_matching(ent)
            if e_norm:
                terms.add(e_norm)

    return terms


def lexical_coverage(query_terms: Set[str], doc_terms: Set[str]) -> float:
    if not query_terms or not doc_terms:
        return 0.0
    return len(query_terms & doc_terms) / len(query_terms)


def split_sentences_with_spans(text: str) -> List[Tuple[str, int, int]]:
    spans: List[Tuple[str, int, int]] = []
    n = len(text)
    if n == 0:
        return spans

    start = 0
    in_quote = False
    open_quotes = {"\u201c", "\u300c", "\u300e", '"'}
    close_quotes = {"\u201d", "\u300d", "\u300f", '"'}
    enders = {"\u3002", "\uff01", "\uff1f", "!", "?", "\n"}

    i = 0
    while i < n:
        ch = text[i]
        if ch in open_quotes and not in_quote:
            in_quote = True
        elif ch in close_quotes and in_quote:
            in_quote = False
            if i + 1 < n and text[i + 1] in enders:
                i += 1
                end = i + 1
                seg = text[start:end]
                if seg.strip():
                    ltrim = len(seg) - len(seg.lstrip())
                    rtrim = len(seg) - len(seg.rstrip())
                    spans.append((seg.strip(), start + ltrim, end - rtrim))
                start = end
        elif ch in enders and not in_quote:
            end = i + 1
            if end < n and text[end] in close_quotes:
                end += 1
                i += 1
            seg = text[start:end]
            if seg.strip():
                ltrim = len(seg) - len(seg.lstrip())
                rtrim = len(seg) - len(seg.rstrip())
                spans.append((seg.strip(), start + ltrim, end - rtrim))
            start = end
        i += 1

    if start < n:
        seg = text[start:n]
        if seg.strip():
            ltrim = len(seg) - len(seg.lstrip())
            rtrim = len(seg) - len(seg.rstrip())
            spans.append((seg.strip(), start + ltrim, n - rtrim))

    return spans
