"""Choose a single image for a user-initiated screen question. No video loop."""
from __future__ import annotations

import hashlib
import io
import math
import re
import time
from dataclasses import dataclass

from .skydive_planner import screen_rect_bounds


_TILE = 80
_NEW = re.compile(r"刚(?:才|刚)?(?:新)?(?:出现|出来|弹出|多出|跳出|显示)|新(?:出现|弹出|出来|多出|跳出)|新增的|刚才变了的")
_COMPARE = re.compile(r"和刚才|对比|比较|之前|原来|什么变化|有变化|哪里变|有什么变|有什么不同|区别|变化了")
_WIDE = re.compile(r"全屏|整(?:个|张|页|篇)|全(?:部|文|页)|上下文|结合全文|总结|概括|其他|其余|左右两|所有|一共有|分别|对照")


@dataclass(frozen=True)
class FrameIndex:
    """No previous pixels, user text, or window titles are retained."""
    identity: bytes
    at: float
    tiles: tuple


def _context(box, w, h):
    x, y, r, b = box
    width = min(w, max(560, int(w * .46), r - x + max(144, w // 6)))
    height = min(h, max(380, int(h * .42), b - y + max(220, h // 3)))
    if width * height >= w * h * .82:
        return None
    l = max(0, min(w - width, (x + r - width) // 2))
    t = max(0, min(h - height, (y + b - height) // 2))
    return (l, t, l + width, t + height)


def select_view(png, area, question, target, identity, previous, *, pointer=None):
    """Coordinates sent to the model are relative to the selected image only.

    Each CLI thread starts fresh. Never substitute a patch for the wider view
    solely on the basis that some pixels moved elsewhere on screen.
    """
    from PIL import Image
    l, t, r, b = screen_rect_bounds(area)
    with Image.open(io.BytesIO(png)) as im:
        w, h = im.size
        if not 0 < max(w, h) <= 2560:
            raise ValueError("bad viewport")
        image = im.convert("RGB")
    key = hashlib.blake2s(repr((identity, l, t, r, b, w, h)).encode()).digest()
    boxes = [(x, y, min(x + _TILE, w), min(y + _TILE, h))
             for y in range(0, h, _TILE) for x in range(0, w, _TILE)]
    tiles = tuple(hashlib.blake2s(image.crop(box).tobytes(), digest_size=16).digest() for box in boxes)
    idx = FrameIndex(key, time.monotonic(), tiles)
    same = (previous and previous.identity == key and len(previous.tiles) == len(tiles)
            and 0 <= idx.at - previous.at < 45)
    q = re.sub(r"\s+", "", question)
    focus = None
    mode = "screen"
    if pointer is not None and not _WIDE.search(q):
        x = int((pointer[0]-l) * w / (r-l))
        y = int((pointer[1]-t) * h / (b-t))
        # Keep a wide strip around a pointed equation, including definitions
        # above and below. The pointer may be near the edge of an equation.
        focus = _context((x-w//4, y-h//8, x+w//4, y+h//8), w, h)
        mode = "pointer"
    elif same and (_NEW.search(q) or _COMPARE.search(q)):
        changed = [box for box, a, old in zip(boxes, tiles, previous.tiles) if a != old]
        if not changed:
            return None, area, idx, "unchanged"
        if _NEW.search(q) and not _COMPARE.search(q) and not _WIDE.search(q):
            x, y, x2, y2 = zip(*changed)
            box = min(x), min(y), max(x2), max(y2)
            # Avoid chasing a blinking caret or cutting across distant changes.
            if 2 <= len(changed) and (box[2]-box[0]) * (box[3]-box[1]) <= .35 * w * h:
                focus = _context(box, w, h)
                mode = "changed"
    if target and not focus and not _WIDE.search(q) and not _COMPARE.search(q):
        x, y, x2, y2 = screen_rect_bounds(target)
        sx, sy = w / (r - l), h / (b - t)
        focus = _context((int((x-l)*sx), int((y-t)*sy), math.ceil((x2-l)*sx), math.ceil((y2-t)*sy)), w, h)
        mode = "target"
    if not focus:
        return png, area, idx, "screen"
    x, y, x2, y2 = focus
    crop = dict(left=l+round((r-l)*x/w), top=t+round((b-t)*y/h),
                right=l+round((r-l)*x2/w), bottom=t+round((b-t)*y2/h))
    out = io.BytesIO()
    image.crop(focus).save(out, "PNG", compress_level=2)
    return out.getvalue(), crop, idx, mode
