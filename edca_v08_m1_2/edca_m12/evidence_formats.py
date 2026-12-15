"""Evidence pack serialization formats (5_field vs compact vs minimal_3_field) and
Section 5 low-cost 1/2/3-candidate input size estimator (chars, NOT billed tokens)."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence


def format_evidence_line(item: Dict[str, Any], fmt: str = "5_field") -> Dict[str, Any]:
    ref = item["ref_id"]
    src_type = item.get("source_category", "experience")
    t_str = (item.get("event_at") or item.get("recorded_at") or "")[:10]
    attr = item.get("supported_attribute", "fact")
    excerpt = item["excerpt"]

    if fmt == "minimal_3_field":
        prefix = f"[{ref}|{t_str}] " if t_str else f"[{ref}] "
    elif fmt == "compact":
        prefix = f"[{ref}|{src_type[:3]}|{t_str}] " if t_str else f"[{ref}] "
    else:  # 5_field default
        prefix = f"[{ref}|{src_type}|{t_str}|{attr}] "

    line = prefix + excerpt
    return {
        "line": line,
        "body_chars": len(excerpt),
        "meta_chars": len(prefix),
        "total_chars": len(line),
    }


def measure_payload_char_breakdown(
    evidence_items: Sequence[Dict[str, Any]],
    clarification: Optional[Dict[str, Any]],
    status_hint: Optional[str],
    fmt: str = "5_field",
) -> Dict[str, Any]:
    lines: List[str] = []
    body_chars = 0
    meta_chars = 0
    for it in evidence_items:
        br = format_evidence_line(it, fmt=fmt)
        lines.append(br["line"])
        body_chars += br["body_chars"]
        meta_chars += br["meta_chars"]
    meta_chars += max(0, len(lines) - 1)
    evidence_total = body_chars + meta_chars

    clarify_text = clarification.get("prompt", "") if isinstance(clarification, dict) else ""
    clarify_chars = len(clarify_text)
    status_chars = len(status_hint or "")

    return {
        "format": fmt,
        "evidence_body_chars": body_chars,
        "evidence_meta_chars": meta_chars,
        "evidence_total_chars": evidence_total,
        "clarify_chars": clarify_chars,
        "status_hint_chars": status_chars,
        "total_outgoing_chars": evidence_total + clarify_chars + status_chars,
        "serialized_text": "\n".join(lines),
    }


def estimate_top_k_candidate_pack(
    candidates: Sequence[Dict[str, Any]],
    k: int = 3,
) -> Dict[str, Any]:
    """Review Section 5 low-cost control estimator:
    Formats top-k visible candidates as `[C1|YYYY-MM-DD] raw_text` for local size estimation ONLY.
    Explicitly does NOT convert chars into billed API token cost!
    """
    lines: List[str] = []
    body_chars = 0
    meta_chars = 0
    for idx, c in enumerate(candidates[:k], start=1):
        dt = (c.get("recorded_at") or "")[:10]
        body = c.get("body", "")
        prefix = f"[C{idx}|{dt}] " if dt else f"[C{idx}] "
        lines.append(prefix + body)
        body_chars += len(body)
        meta_chars += len(prefix)
    meta_chars += max(0, len(lines) - 1)
    return {
        "k": min(k, len(candidates)),
        "body_chars": body_chars,
        "meta_chars": meta_chars,
        "total_chars": body_chars + meta_chars,
        "unit": "chars_local_estimate_only",
        "serialized_preview": "\n".join(lines),
    }
