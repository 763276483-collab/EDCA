"""Find an unambiguous heading or numbered equation using on-device OCR."""
from __future__ import annotations

import base64
import io
import re
import unicodedata

from .skydive_dialogue import contains_sensitive
from .skydive_planner import screen_rect_bounds
from .skydive_reading import local_reading_rect

# A small bilingual glossary, not a fuzzy match over paragraphs.
_HEADINGS = {
    "摘要": ("abstract",), "引言": ("introduction",), "结论": ("conclusion", "conclusions"),
    "讨论": ("discussion",), "参考文献": ("references",), "附录": ("appendix",),
    "研究方法": ("methods", "methodology"), "实验结果": ("experimentalresults", "results"),
    "损失函数": ("lossfunction", "loss"), "加权损失函数": ("weightedloss", "weightedlossfunction"),
    "目标函数": ("objective", "objectivefunction"), "均方误差": ("meansquarederror", "mse"),
    "交叉熵": ("crossentropy", "crossentropyloss"), "线性回归": ("linearregression",),
    "注意力机制": ("attention", "selfattention"), "标准差": ("standarddeviation",),
}
_NUMBER = re.compile(r"(?:公式|方程|式)\s*\(?\s*([0-9]{1,3}|[一二三四五六七八九十])(?:\s*\))?|第([一二三四五六七八九十0-9])个(?:公式|方程)")
_EQUATION = re.compile(r"^\(([0-9]{1,3})\)$")


def _norm(text):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(text))).lower()


def _equation_strip(cap, area, number):
    """Recover printed symbols OCR omitted. Only accept an isolated, centered line
    sharing a baseline with a right-margin equation number. No file writes."""
    from PIL import Image
    left, top, right, bottom = area
    l, t, r, b = number
    if l < left + 0.70 * (right - left) or b - t < 6 or b - t > 0.08 * (bottom - top):
        return None
    raw = cap.get("image_bmp_base64") or cap.get("image_png_base64")
    if not raw:
        return None
    try:
        with Image.open(io.BytesIO(base64.b64decode(raw, validate=True))) as pic:
            w, h = pic.size
            if w > 2560 or h > 2560:
                return None
            sx, sy = w / (right - left), h / (bottom - top)
            unit = max(6, int((b - t) * sy))
            cy = int(((t + b) / 2 - top) * sy)
            x2 = int((l - left) * sx) - max(3, unit // 4)
            y1, y2 = max(0, cy - 2 * unit), min(h, cy + 2 * unit)
            if x2 <= 0 or y2 - y1 < 2 * unit:
                return None
            strip = pic.crop((0, y1, x2, y2)).convert("L")
            # Abstain on an inverse/complex background or a non-isolated line.
            if sum(strip.histogram()[230:]) < 0.74 * strip.width * strip.height:
                return None
            ink = strip.point([255 if x < 160 else 0 for x in range(256)])
            bounds = ink.getbbox()
            if not bounds:
                return None
            x0, y0, xe, ye = bounds
            if (y0 < 2 or ye >= strip.height - 2 or ye - y0 > 2.6 * unit or x0 < 0.09 * w
                    or xe - x0 < unit * 2 or xe >= x2 - 2 or not (y0 <= cy - y1 < ye)):
                return None
            return dict(left=left + int(x0 / sx), top=min(t, top + int((y1 + y0) / sy)),
                        right=r, bottom=min(bottom, max(b, top + int((y1 + ye) / sy + 1))))
    except (ValueError, OSError, TypeError, Image.DecompressionBombError):
        return None


def local_paper_match(question, cap, rect):
    lines = cap.get("reading_lines")
    area = screen_rect_bounds(rect)
    if not area or not isinstance(lines, list) or contains_sensitive(question):
        return None
    rows = []
    for item in lines[:160]:
        if not isinstance(item, dict):
            continue
        bounds = screen_rect_bounds(item.get("rect"))
        text = str(item.get("text") or "").strip()
        if (not text or not bounds or contains_sensitive(text) or bounds[0] < area[0] or bounds[1] < area[1]
                or bounds[2] > area[2] or bounds[3] > area[3]):
            continue
        rows.append((_norm(text), bounds, item))
    q = _norm(question)
    ids = [a or b for a, b in _NUMBER.findall(q)]
    if len(ids) > 1:
        return None
    keywords = [key for key in _HEADINGS if key in q]
    keywords = [k for k in keywords if not any(k in other and k != other for other in keywords)]
    if len(keywords) > 1:
        return None
    header = None
    if keywords:
        key = keywords[0]
        names = (*_HEADINGS[key], key)
        matches = [row for row in rows if re.sub(r"^\d+(?:\.\d+)*[.、]?", "", row[0]) in names]
        if len(matches) == 1:
            header = matches[0]
    equations = [(m[1], bounds) for text, bounds, _ in rows if (m := _EQUATION.fullmatch(text))]
    if ids:
        code = ids[0]
        code = str("〇一二三四五六七八九十".index(code)) if not code.isdigit() else code
        eq = [bounds for n, bounds in equations if n == code]
        return _equation_strip(cap, area, eq[0]) if len(eq) == 1 else None
    if header and re.search("函数|公式|方程|等式", q):
        y = header[1][3]
        last = min([b[1] for t, b, _ in rows if b[1] > y and re.match(r"^\d+[a-z\u4e00-\u9fff]", t)]
                   + [y + int(0.28 * (area[3] - area[1]))])
        choices = [bounds for _, bounds in equations if y < bounds[1] < last]
        if len(choices) == 1:
            return _equation_strip(cap, area, choices[0])
        return None
    if header and re.search("标题|圈出|标出|圈一下|标一下", q) and not re.search("公式|图表|段落|结论中|原句", q):
        return dict(header[2]["rect"])
    return local_reading_rect(question, {"window_rect": rect, "controls": [
        {"role": "text", "rect": row["rect"], "name": row["text"]} for _, _, row in rows
    ]})
