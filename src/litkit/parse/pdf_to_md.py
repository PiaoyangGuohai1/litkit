"""Native PyMuPDF PDF -> clean Markdown converter (optional `[pdf]` extra)."""

from __future__ import annotations

import re
import statistics
from datetime import date
from pathlib import Path
from typing import Any

from . import require_pymupdf
from .reading_order import order_items
from .tex_unicode import fix_tex_fonts

ENGINE = "litkit pymupdf-native"
_NUMBER_RE = re.compile(r"\d{1,4}")
_LIGATURES = str.maketrans(
    {"ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl", "ﬃ": "ffi", "ﬄ": "ffl", "ﬅ": "st", "ﬆ": "st"}
)
_FULL_PAGE_SCAN_RATIO = 0.85


def _page_lines(page: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for block_idx, block in enumerate(page.get_text("dict").get("blocks", [])):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            spans = [s for s in line.get("spans", []) if s.get("text")]
            raw = "".join(str(s["text"]) for s in spans)
            if raw.strip():
                out.append(
                    {
                        "bbox": list(line["bbox"]),
                        "spans": spans,
                        "raw": raw,
                        "block": block_idx,
                    }
                )
    return out


def _line_number_indices(lines: list[dict[str, Any]]) -> set[int]:
    """Identify margin line-number columns (>=5 aligned pure-integer narrow lines increasing by +1)."""
    cand = sorted(
        (
            i
            for i, ln in enumerate(lines)
            if _NUMBER_RE.fullmatch(ln["raw"].strip()) and (ln["bbox"][2] - ln["bbox"][0]) < 30
        ),
        key=lambda i: lines[i]["bbox"][2],
    )
    columns: list[list[int]] = []
    for i in cand:
        if columns and lines[i]["bbox"][2] - lines[columns[-1][-1]]["bbox"][2] <= 3:
            columns[-1].append(i)
        else:
            columns.append([i])
    drop: set[int] = set()
    for col in columns:
        if len(col) < 5:
            continue
        col.sort(key=lambda i: lines[i]["bbox"][1])
        vals = [int(lines[i]["raw"].strip()) for i in col]
        steps = [b - a for a, b in zip(vals, vals[1:])]
        if steps and sum(1 for s in steps if s == 1) >= 0.8 * len(steps):
            drop.update(col)
    return drop


def _line_text(spans: list[dict[str, Any]]) -> str:
    weight: dict[float, int] = {}
    for s in spans:
        sz = round(float(s.get("size") or 10.0), 1)
        weight[sz] = weight.get(sz, 0) + len(str(s.get("text") or "").strip())
    base = max(weight, key=lambda k: weight[k]) if weight else 10.0
    ref = next(
        (s for s in spans if round(float(s.get("size") or 10.0), 1) == base and str(s.get("text") or "").strip()),
        spans[0],
    )
    base_y = float(ref.get("origin", (0.0, 0.0))[1])
    out: list[str] = []
    prev_sup = False
    for s in spans:
        text = str(s.get("text") or "")
        size = float(s.get("size") or base)
        flags = int(s.get("flags") or 0)
        origin_y = float(s.get("origin", (0.0, base_y))[1])
        sup = bool(text.strip()) and (
            bool(flags & 1) or (size < base * 0.85 and origin_y < base_y - base * 0.15)
        )
        if sup:
            core = text.strip()
            text = (
                (" " if text[0].isspace() else "")
                + ("" if prev_sup else "^")
                + core
                + (" " if text[-1].isspace() else "")
            )
        out.append(text)
        if text.strip():
            prev_sup = bool(sup)
    return re.sub(r"\s+", " ", "".join(out).translate(_LIGATURES)).strip()


def _join_lines(texts: list[str]) -> str:
    out = ""
    for t in texts:
        if not t:
            continue
        if not out:
            out = t
        elif re.search(r"[a-z]-$", out) and re.match(r"^[a-z]", t):
            out = out[:-1] + t
        elif out.endswith("-") and re.match(r"^[a-z]", t):
            out += t
        else:
            out += " " + t
    return out


def _render_table_markdown(rows: list[list[Any]]) -> str:
    cleaned_rows: list[list[str]] = []
    for row in rows:
        cells = [re.sub(r"\s+", " ", str(c or "")).strip().replace("|", "\\|") for c in row]
        if any(cells):
            cleaned_rows.append(cells)
    if len(cleaned_rows) < 2:
        return ""
    ncol = max(len(r) for r in cleaned_rows)
    if ncol < 2:
        return ""
    norm = [r + [""] * (ncol - len(r)) for r in cleaned_rows]
    lines = [
        "| " + " | ".join(norm[0]) + " |",
        "| " + " | ".join(["---"] * ncol) + " |",
    ]
    for r in norm[1:]:
        lines.append("| " + " | ".join(r) + " |")
    return "\n".join(lines)


def _norm_header_footer(text: str) -> str:
    return re.sub(r"\d+", "#", re.sub(r"\s+", " ", text.strip())).lower()


def _is_full_page_scan(page: Any, pymupdf: Any) -> bool:
    area = page.rect.get_area()
    if area <= 0:
        return False
    img_area = sum((pymupdf.Rect(i["bbox"]) & page.rect).get_area() for i in page.get_image_info())
    return img_area >= area * _FULL_PAGE_SCAN_RATIO


def convert_pdf_to_md(
    pdf_path: str | Path,
    *,
    out_path: str | Path | None = None,
) -> dict[str, Any]:
    """Convert a local PDF into clean reading-order Markdown using PyMuPDF."""
    pymupdf = require_pymupdf()
    src = Path(pdf_path).expanduser().resolve()
    if not src.is_file():
        return {"status": "error", "error": {"message": f"PDF file not found: {src}"}}
    target = Path(out_path).expanduser().resolve() if out_path else src.with_suffix(".md")

    doc = pymupdf.open(src)
    try:
        tex_fixes = fix_tex_fonts(doc)
        # First pass: estimate document body font size & collect candidate running headers/footers
        font_sizes: list[float] = []
        page_lines_all: list[list[dict[str, Any]]] = []
        margin_counts: dict[str, int] = {}

        for pno in range(len(doc)):
            page = doc[pno]
            H = float(page.rect.height) or 1.0
            lines = _page_lines(page)
            page_lines_all.append(lines)
            seen_margin_this_page: set[str] = set()
            for ln in lines:
                for sp in ln["spans"]:
                    txt = str(sp.get("text") or "").strip()
                    if len(txt) >= 3:
                        font_sizes.append(round(float(sp.get("size") or 10.0), 1))
                y0, y1 = float(ln["bbox"][1]), float(ln["bbox"][3])
                if y1 < H * 0.11 or y0 > H * 0.90:
                    key = _norm_header_footer(ln["raw"])
                    if key and len(key) <= 120:
                        seen_margin_this_page.add(key)
            for k in seen_margin_this_page:
                margin_counts[k] = margin_counts.get(k, 0) + 1

        body_size = statistics.median(font_sizes) if font_sizes else 10.0
        repeating_margins = {k for k, cnt in margin_counts.items() if cnt >= 3}

        md_blocks: list[str] = [
            f"<!-- {ENGINE}; source={src.name}; date={date.today().isoformat()} -->"
        ]
        line_numbers_dropped = 0
        tables_extracted = 0
        scan_pages: list[int] = []

        for pno in range(len(doc)):
            page = doc[pno]
            W, H = float(page.rect.width), float(page.rect.height)
            lines = page_lines_all[pno]
            drop = _line_number_indices(lines)
            line_numbers_dropped += len(drop)

            # Extract structured tables if present
            table_items: list[dict[str, Any]] = []
            table_rects: list[Any] = []
            try:
                found_tables = page.find_tables()
                for tidx, tbl in enumerate(getattr(found_tables, "tables", [])):
                    rows = tbl.extract()
                    t_md = _render_table_markdown(rows)
                    if t_md:
                        tr = pymupdf.Rect(tbl.bbox)
                        table_rects.append(tr)
                        table_items.append(
                            {
                                "id": f"p{pno + 1}-t{tidx}",
                                "kind": "table",
                                "bbox": [tr.x0, tr.y0, tr.x1, tr.y1],
                                "markdown": t_md,
                            }
                        )
                        tables_extracted += 1
            except Exception:  # noqa: BLE001
                pass

            # Group non-dropped, non-header/footer, non-table lines back into blocks
            by_block: dict[int, list[dict[str, Any]]] = {}
            for idx, ln in enumerate(lines):
                if idx in drop:
                    continue
                y0, y1 = float(ln["bbox"][1]), float(ln["bbox"][3])
                if (y1 < H * 0.11 or y0 > H * 0.90) and _norm_header_footer(ln["raw"]) in repeating_margins:
                    continue
                cx = (ln["bbox"][0] + ln["bbox"][2]) / 2.0
                cy = (ln["bbox"][1] + ln["bbox"][3]) / 2.0
                if any(r.x0 <= cx <= r.x1 and r.y0 <= cy <= r.y1 for r in table_rects):
                    continue
                by_block.setdefault(int(ln.get("block", idx)), []).append(ln)

            page_items: list[dict[str, Any]] = list(table_items)
            for b_idx, blines in by_block.items():
                ordered = sorted(blines, key=lambda l: (round(l["bbox"][1] / 2.0), l["bbox"][0]))
                text = _join_lines([_line_text(l["spans"]) for l in ordered])
                if not text:
                    continue
                bbox = [
                    min(l["bbox"][0] for l in ordered),
                    min(l["bbox"][1] for l in ordered),
                    max(l["bbox"][2] for l in ordered),
                    max(l["bbox"][3] for l in ordered),
                ]
                blk_sizes = [
                    float(sp.get("size") or body_size)
                    for l in ordered
                    for sp in l["spans"]
                    if str(sp.get("text") or "").strip()
                ]
                avg_sz = statistics.median(blk_sizes) if blk_sizes else body_size
                is_bold = all(
                    bool(int(sp.get("flags") or 0) & 16)
                    for l in ordered
                    for sp in l["spans"]
                    if str(sp.get("text") or "").strip()
                )
                md_str = text
                if len(text) <= 220 and not text.endswith((".", ";")):
                    if avg_sz >= body_size * 1.40 and pno == 0:
                        md_str = f"# {text}"
                    elif avg_sz >= body_size * 1.18:
                        md_str = f"## {text}"
                    elif is_bold and len(ordered) == 1 and len(text) <= 90 and avg_sz >= body_size * 0.98:
                        md_str = f"## {text}"
                page_items.append(
                    {
                        "id": f"p{pno + 1}-b{b_idx}",
                        "kind": "text",
                        "bbox": bbox,
                        "markdown": md_str,
                    }
                )

            if not page_items and _is_full_page_scan(page, pymupdf):
                scan_pages.append(pno + 1)
                md_blocks.append(f"<!-- Page {pno + 1}: image-only or scanned page without embedded text layer -->")
                continue

            ordered_items = order_items(page_items, W, H)
            for it in ordered_items:
                md_blocks.append(str(it["markdown"]))

        md_text = "\n\n".join(b for b in md_blocks if b.strip()).strip() + "\n"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(md_text, encoding="utf-8")
        return {
            "status": "ok",
            "md_path": str(target),
            "chars": len(md_text),
            "pages": len(doc),
            "tables": tables_extracted,
            "line_numbers_dropped": line_numbers_dropped,
            "tex_fonts_fixed": tex_fixes.get("fonts", 0),
            "scan_pages": scan_pages,
            "replacement_chars": md_text.count("\ufffd"),
            "engine": ENGINE,
        }
    finally:
        doc.close()
