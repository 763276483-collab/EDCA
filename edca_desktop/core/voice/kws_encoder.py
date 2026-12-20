"""Custom wake-word encoder & validator for sherpa-onnx bilingual zh-en KWS model.

Matches the exact token format of `sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20`:
- Chinese: pypinyin INITIALS + tone-marked FINALS_TONE (e.g. "见面会" -> "j iàn m iàn h uì")
- English: ARPAbet phoneme lookup via `en.phone` (e.g. "LIGHT UP" -> "L AY1 T AH1 P")
Every emitted token is verified against `tokens.txt`. If any word or character cannot
be encoded cleanly, validation returns `{ok: False, reason: ..., unsupported: [...]}`
so the caller preserves the previous wake word setting.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

_APP_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_KWS_MODEL_DIR = _APP_ROOT / "models" / "voice" / "sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20"

# Cache loaded vocab/dict per model directory
_CACHE: Dict[str, Tuple[Set[str], Dict[str, List[str]]]] = {}

_TONE_FINAL_FIXES: List[Tuple[str, str]] = [
    ("v", "ü"),
    ("iou", "iu"),
    ("iōu", "iū"),
    ("ióu", "iú"),
    ("iǒu", "iǔ"),
    ("iòu", "iù"),
    ("uei", "ui"),
    ("uēi", "uī"),
    ("uéi", "uí"),
    ("uěi", "uǐ"),
    ("uèi", "uì"),
    ("uen", "un"),
    ("uēn", "ūn"),
    ("uén", "ún"),
    ("uěn", "ǔn"),
    ("uèn", "ùn"),
]


def discover_kws_model_dir(override: str = "") -> Optional[Path]:
    candidates = []
    if override and override.strip():
        candidates.append(Path(override.strip()).expanduser())
    candidates.append(DEFAULT_KWS_MODEL_DIR)
    voice_root = _APP_ROOT / "models" / "voice"
    if voice_root.exists():
        for p in sorted(voice_root.iterdir()):
            if p.is_dir() and "kws" in p.name.lower():
                candidates.append(p)
    for c in candidates:
        if c.exists() and (c / "tokens.txt").exists():
            return c.resolve()
    return None


def _load_model_assets(model_dir: Path) -> Tuple[Set[str], Dict[str, List[str]]]:
    key = str(model_dir.resolve())
    if key in _CACHE:
        return _CACHE[key]
    tokens: Set[str] = set()
    tokens_path = model_dir / "tokens.txt"
    for line in tokens_path.read_text(encoding="utf-8").splitlines():
        parts = line.strip().split()
        if parts:
            tokens.add(parts[0])
    en_dict: Dict[str, List[str]] = {}
    en_phone_path = model_dir / "en.phone"
    if en_phone_path.exists():
        for line in en_phone_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            parts = line.strip().split()
            if len(parts) >= 2:
                word = parts[0].upper()
                if word not in en_dict:
                    en_dict[word] = parts[1:]
    _CACHE[key] = (tokens, en_dict)
    return (tokens, en_dict)


def _normalize_zh_final(final: str, tokens: Set[str]) -> str:
    if final in tokens:
        return final
    # Try common pypinyin -> wenetspeech/sherpa mappings
    out = final
    for src, dst in _TONE_FINAL_FIXES:
        out = out.replace(src, dst)
    if out in tokens:
        return out
    # Handle ju/qu/xu/yu -> ü vs u
    if out.startswith("u"):
        alt = "ü" + out[1:]
        if alt in tokens:
            return alt
    return out


def _is_cjk(ch: str) -> bool:
    code = ord(ch)
    return (0x4E00 <= code <= 0x9FFF) or (0x3400 <= code <= 0x4DBF)


def _encode_chinese_chunk(chunk: str, tokens: Set[str]) -> Tuple[List[str], List[str]]:
    from pypinyin import Style, pinyin

    inits = pinyin(chunk, style=Style.INITIALS, strict=False, errors="ignore")
    finals = pinyin(chunk, style=Style.FINALS_TONE, strict=False, errors="ignore")
    emitted: List[str] = []
    unsupported: List[str] = []

    for idx, ch in enumerate(chunk):
        ini = (inits[idx][0] if idx < len(inits) and inits[idx] else "").strip().lower()
        fin = (finals[idx][0] if idx < len(finals) and finals[idx] else "").strip().lower()
        # Handle j/q/x + u* written as ü* when strict
        if ini in ("j", "q", "x") and fin.startswith("ü"):
            alt_u = "u" + fin[1:]
            if alt_u in tokens:
                fin = alt_u
        fin_norm = _normalize_zh_final(fin, tokens)

        char_tokens: List[str] = []
        if ini:
            if ini in tokens:
                char_tokens.append(ini)
            else:
                unsupported.append(f"{ch}(声母:{ini})")
                continue
        if fin_norm:
            if fin_norm in tokens:
                char_tokens.append(fin_norm)
            else:
                # Fallback: strip tone mark only if base syllable exists?
                # Better to report unsupported accurately for KWS tone-marked models.
                unsupported.append(f"{ch}(韵母:{fin})")
                continue
        if not char_tokens:
            unsupported.append(f"{ch}(无拼音映射)")
            continue
        emitted.extend(char_tokens)
    return (emitted, unsupported)


def encode_wake_word(
    wake_word: str,
    model_dir: Optional[str | Path] = None,
    keywords_score: float = 1.5,
    keywords_threshold: float = 0.25,
) -> Dict[str, Any]:
    """Validate and encode a user-defined wake word into sherpa-onnx keyword format."""
    raw = (wake_word or "").strip()
    if not raw:
        return {
            "ok": False,
            "reason": "唤醒词不能为空。首次开启语音唤醒前，请先输入你喜欢的唤醒词。",
            "unsupported": [],
        }
    if len(raw) < 2:
        return {
            "ok": False,
            "reason": "唤醒词过短（至少 2 个字符），容易频繁误唤醒。",
            "unsupported": [],
        }
    if len(raw) > 24:
        return {
            "ok": False,
            "reason": "唤醒词过长（最多 24 个字符）。",
            "unsupported": [],
        }
    if re.search(r"[@:\r\n\t]", raw):
        return {
            "ok": False,
            "reason": "唤醒词不能包含 @、: 或换行符。",
            "unsupported": [],
        }

    mdir = Path(model_dir) if model_dir else discover_kws_model_dir()
    if not mdir or not (mdir / "tokens.txt").exists():
        return {
            "ok": False,
            "reason": "未找到本地 KWS 唤醒模型（tokens.txt），请先确认 models/voice/ 下已部署模型。",
            "unsupported": [],
        }

    tokens, en_dict = _load_model_assets(mdir)
    # Segment into CJK runs, English words, and unsupported symbols
    parts = re.findall(r"[\u4e00-\u9fff\u3400-\u4dbf]+|[A-Za-z][A-Za-z'’-]*|[0-9]+|[^\s]", raw)
    if not parts:
        return {"ok": False, "reason": "未识别到可编码的中文或英文字符。", "unsupported": [raw]}

    emitted: List[str] = []
    unsupported: List[str] = []
    for part in parts:
        if all(_is_cjk(c) for c in part):
            toks, bad = _encode_chinese_chunk(part, tokens)
            emitted.extend(toks)
            unsupported.extend(bad)
        elif re.fullmatch(r"[A-Za-z][A-Za-z'’-]*", part):
            up = part.upper().replace("’", "'")
            if up in en_dict:
                phones = en_dict[up]
                bad_p = [p for p in phones if p not in tokens]
                if bad_p:
                    unsupported.append(f"{part}(音素不受支持:{','.join(bad_p)})")
                else:
                    emitted.extend(phones)
            else:
                unsupported.append(f"{part}(不在英文发音词典 en.phone 中)")
        elif part.isdigit():
            # Digits can be read as Chinese characters? Explicit hint is clearer and safer.
            unsupported.append(f"{part}(请改用中文数字或英文单词)")
        elif part in (",", "，", ".", "。", "!", "！", "?", "？", "-", "_"):
            continue
        else:
            unsupported.append(f"{part}(不支持的符号)")

    if unsupported:
        return {
            "ok": False,
            "reason": f"当前唤醒模型不支持以下内容：{'、'.join(unsupported)}。已保留原唤醒词设置。",
            "unsupported": unsupported,
        }
    if not emitted:
        return {
            "ok": False,
            "reason": "未能生成有效的音素/拼音序列。已保留原唤醒词设置。",
            "unsupported": [],
        }

    # Warning for short 2-syllable wake words (prone to false wakes)
    warnings: List[str] = []
    zh_count = sum(1 for ch in raw if _is_cjk(ch))
    if zh_count == 2 and len(parts) == 1:
        warnings.append("两字唤醒词较短，建议在安静环境测试或调高阈值以降低误唤醒。")

    label = re.sub(r"\s+", "_", raw.strip())
    keyword_line = f"{' '.join(emitted)} @{label}"
    if keywords_score is not None and keywords_threshold is not None:
        keyword_line_scored = f"{' '.join(emitted)} :{keywords_score:.2f} #{keywords_threshold:.2f} @{label}"
    else:
        keyword_line_scored = keyword_line

    return {
        "ok": True,
        "wake_word": raw,
        "label": label,
        "tokens": emitted,
        "keyword_line": keyword_line,
        "keyword_line_scored": keyword_line_scored,
        "model_dir": str(mdir),
        "warnings": warnings,
        "unsupported": [],
    }
