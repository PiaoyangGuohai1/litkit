"""Column-aware reading order and draft Markdown markup helpers (stdlib only)."""

from __future__ import annotations

import re
from typing import Any


def _column(item: dict[str, Any], width: float, height: float) -> str:
    """Classify block into left column (L), right column (R), or full-width (F)."""
    x0, y0, x1, y1 = item["bbox"]
    if y1 < height * 0.09 or y0 > height * 0.93 or x1 - x0 > width * 0.6:
        return "F"
    if x1 < width * 0.56:
        return "L"
    if x0 > width * 0.44:
        return "R"
    return "F"


def order_items(items: list[dict[str, Any]], width: float, height: float) -> list[dict[str, Any]]:
    """Order two-column page items left-column-first within each band split by full-width items."""
    try:
        cols = [_column(i, width, height) for i in items]
    except (KeyError, TypeError, ValueError):
        return items
    weighty = [len(str(i.get("markdown", ""))) >= 40 for i in items]
    if sum(1 for c, w in zip(cols, weighty) if c == "L" and w) < 2 or sum(
        1 for c, w in zip(cols, weighty) if c == "R" and w
    ) < 2:
        return items
    ranked = sorted(range(len(items)), key=lambda n: (items[n]["bbox"][1], n))
    out: list[dict[str, Any]] = []
    left: list[int] = []
    right: list[int] = []

    def flush() -> None:
        out.extend(items[n] for n in left + right)
        left.clear()
        right.clear()

    for n in ranked:
        if cols[n] == "F":
            flush()
            out.append(items[n])
        elif cols[n] == "L":
            left.append(n)
        else:
            right.append(n)
    flush()
    return out


_SUP_RE = re.compile(r"<sup>\s*(.*?)\s*</sup>", re.I | re.S)
_SUB_RE = re.compile(r"<sub>\s*(.*?)\s*</sub>", re.I | re.S)
_BR_RE = re.compile(r"<br\s*/?>", re.I)


def plain_markup(text: str) -> str:
    """Normalize simple HTML superscript/subscript/break tags into grep-friendly Markdown."""
    text = _SUP_RE.sub(lambda m: f"^{m.group(1)}" if m.group(1) else "", text)
    text = _SUB_RE.sub(lambda m: m.group(1), text)
    return _BR_RE.sub(" ", text)
