"""Academic PDF / Markdown -> self-contained 3-mode (EN/ZH/Side) lossless-figure HTML reader & shelf ingester."""

from __future__ import annotations

import base64
import csv
import hashlib
import html
import json
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..config import LitkitConfig, load_config
from ..shelf.review_html import (
    ReviewBlock,
    ReviewMeta,
    _inline_local_images_in_html,
    extract_review_html_state,
    render_figure_toolbar_html,
    render_math_safe_block_html,
    render_math_safe_paragraph_inner,
    render_review_html,
)
from ..shelf.store import (
    get_shelf_dir,
    load_existing_shelf_annotations,
    normalize_doi,
    register_ingested_paper,
    resolve_shelf_identity,
)
from ..translate.blocks import Block as TransBlock
from ..translate.blocks import parse_blocks
from ..translate.translator import translate_blocks
from . import require_pymupdf
from .jats_to_md import read_draft_metadata
from .pdf_to_md import convert_pdf_to_md

_FIG_CAPTION_RE = re.compile(
    r"(?im)^\s*\**\s*(Supplementary\s+Figure|Supplementary\s+Fig\.?|Extended\s+Data\s+Figure|Extended\s+Data\s+Fig\.?|Figure|Fig\.?)\s*(S?\d{1,3})\s*(?:[.:|–—-]|\s+[A-Z])"
)
_ZW_RE = re.compile(r"[\u200b-\u200d\ufeff]+")
_TERMINAL_SENT_RE = re.compile(r'(?:[.?!:;][\"\'\)\]\u201d\u2019]*(?:\^?[\d,–—-]+|\[\d+\])?|[。！？；：][\”\’\）\】]*)$')
_NON_PROSE_HEAD_RE = re.compile(
    r"(?i)^(?:#|\**(?:Supplementary\s+|Extended\s+Data\s+)?(?:Figure|Fig\.?|Table)\s*S?\d|"
    r"(?:bioRxiv|medRxiv)\s+preprint\b|Correspondence\s+to\b|"
    r"\d{1,2}\s+(?:Department|Institute|School|Center|Centre|University|Division|Faculty|Laboratory|Hospital)\b)"
)
_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_DOI_REGEX = re.compile(r"\b(10\.\d{4,9}/[-._;()/:A-Za-z0-9]+)")
_ARXIV_REGEX = re.compile(r"\barXiv:\s*(\d{4}\.\d{4,5})(?:v\d+)?\b", re.I)
_KNOWN_VENUES = [
    ("Nature Cell Biology", "Nat. Cell Biol."),
    ("Nature Biotechnology", "Nat. Biotech."),
    ("Nature Methods", "Nat. Methods"),
    ("Nature Genetics", "Nat. Genet."),
    ("Nature Communications", "Nat. Commun."),
    ("Cell Stem Cell", "Cell Stem Cell"),
    ("Science Advances", "Sci. Adv."),
    ("bioRxiv", "bioRxiv"),
    ("medRxiv", "medRxiv"),
    ("arXiv", "arXiv"),
    ("Nature", "Nature"),
    ("Science", "Science"),
    ("Cell", "Cell"),
]


@dataclass
class ExtractedFigure:
    fig_key: str
    label: str
    page: int
    data_uri: str
    extract_mode: str
    size_desc: str
    byte_len: int
    width: int = 0
    height: int = 0


def _join_bilingual_fragments(parts: list[str], *, is_zh: bool = False) -> str:
    out = ""
    for raw in parts:
        seg = raw.strip()
        if not seg:
            continue
        if not out:
            out = seg
            continue
        if not is_zh and re.search(r"[A-Za-z]-$", out) and re.match(r"^[a-z]", seg):
            out = out[:-1] + seg
        elif is_zh:
            need_space = bool(re.search(r"[A-Za-z0-9$]$", out) and re.match(r"^[A-Za-z0-9$]", seg))
            out = f"{out} {seg}" if need_space else f"{out}{seg}"
        else:
            out = f"{out} {seg}"
    return out


def _should_stitch_paragraphs(prev_text: str, next_text: str) -> bool:
    a = _ZW_RE.sub("", prev_text).strip()
    b = _ZW_RE.sub("", next_text).strip()
    if len(a) < 45 or not b:
        return False
    if "\n" in a and all(len(ln.strip()) < 90 for ln in a.splitlines()):
        return False
    if _NON_PROSE_HEAD_RE.match(a) or _NON_PROSE_HEAD_RE.match(b) or _FIG_CAPTION_RE.match(b):
        return False
    if _TERMINAL_SENT_RE.search(a):
        return False
    return True


def _normalize_fig_id(prefix: str, num: str) -> tuple[str, str]:
    p_low = prefix.lower()
    n_clean = num.upper()
    if "supplementary" in p_low or n_clean.startswith("S"):
        digits = n_clean.lstrip("S")
        return f"supp-fig-{digits}", f"Supplementary Figure {digits}"
    if "extended" in p_low:
        digits = n_clean.lstrip("S")
        return f"ext-fig-{digits}", f"Extended Data Figure {digits}"
    return f"fig-{n_clean}", f"Figure {n_clean}"


def _extract_lossless_bitmap_uri(
    pymupdf: Any,
    doc: Any,
    xref: int,
    *,
    fallback_page: int | None = None,
    fallback_bbox: Any = None,
) -> tuple[str, int, int, int]:
    info: dict[str, Any] | None = None
    if xref > 0:
        try:
            info = doc.extract_image(xref)
        except Exception:  # noqa: BLE001
            info = None
    if info:
        ext = (info.get("ext") or "").lower()
        smask = int(info.get("smask") or 0)
        cs_name = str(info.get("cs-name") or "").upper()
        raw = info.get("image") or b""
        w, h = int(info.get("width") or 0), int(info.get("height") or 0)
        if raw and smask == 0 and ext in {"png", "jpeg", "jpg", "webp"} and "CMYK" not in cs_name:
            mime = "image/jpeg" if ext in {"jpg", "jpeg"} else f"image/{ext}"
            b64 = base64.b64encode(raw).decode("ascii")
            return f"data:{mime};base64,{b64}", w, h, len(raw)

    if xref > 0:
        try:
            pix = pymupdf.Pixmap(doc, xref)
            smask = int(info.get("smask") or 0) if info else 0
            if smask > 0:
                try:
                    mask_pix = pymupdf.Pixmap(doc, smask)
                    pix = pymupdf.Pixmap(pix, mask_pix)
                except Exception:  # noqa: BLE001
                    pass
            if pix.colorspace and pix.colorspace.n > 3 and not pix.alpha:
                pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
            png_bytes = pix.tobytes("png")
            b64 = base64.b64encode(png_bytes).decode("ascii")
            return f"data:image/png;base64,{b64}", pix.width, pix.height, len(png_bytes)
        except Exception:  # noqa: BLE001
            pass

    if fallback_page is not None and fallback_bbox is not None:
        try:
            clip = fallback_bbox & doc[fallback_page].rect
            if not clip.is_empty and clip.width >= 2 and clip.height >= 2:
                pix = doc[fallback_page].get_pixmap(clip=clip, dpi=300, alpha=False)
                png_bytes = pix.tobytes("png")
                b64 = base64.b64encode(png_bytes).decode("ascii")
                return f"data:image/png;base64,{b64}", pix.width, pix.height, len(png_bytes)
        except Exception:  # noqa: BLE001
            pass
    return "", 0, 0, 0


def _export_clipped_vector_or_hires(
    pymupdf: Any,
    doc: Any,
    pno: int,
    bbox: Any,
    *,
    max_svg_bytes: int = 1_100_000,
) -> tuple[str, str, str, int, int, int]:
    page = doc[pno]
    pad = 4.0
    clip = pymupdf.Rect(
        max(0.0, bbox.x0 - pad),
        max(0.0, bbox.y0 - pad),
        min(page.rect.width, bbox.x1 + pad),
        min(page.rect.height, bbox.y1 + pad),
    )
    tmp = pymupdf.open()
    try:
        tp = tmp.new_page(width=max(10.0, clip.width), height=max(10.0, clip.height))
        tp.show_pdf_page(tp.rect, doc, pno, clip=clip)
        svg_str = tp.get_svg_image(text_as_path=False)
    finally:
        tmp.close()

    svg_bytes = svg_str.encode("utf-8")
    if len(svg_bytes) <= max_svg_bytes:
        b64 = base64.b64encode(svg_bytes).decode("ascii")
        cw, ch = int(round(clip.width)), int(round(clip.height))
        return (
            f"data:image/svg+xml;base64,{b64}",
            "vector-svg",
            f"Vector SVG ({cw}x{ch} pt)",
            len(svg_bytes),
            cw * 2,
            ch * 2,
        )

    pix = page.get_pixmap(clip=clip, dpi=300, alpha=False)
    png_bytes = pix.tobytes("png")
    b64 = base64.b64encode(png_bytes).decode("ascii")
    return (
        f"data:image/png;base64,{b64}",
        "300dpi-crop",
        f"{pix.width}x{pix.height} px (300 DPI)",
        len(png_bytes),
        pix.width,
        pix.height,
    )


def _rect_overlaps_any(r: Any, others: list[Any], min_cover: float = 0.25) -> bool:
    r_area = max(1.0, r.get_area())
    for o in others:
        inter = (r & o).get_area()
        if inter / r_area >= min_cover or inter / max(1.0, o.get_area()) >= min_cover:
            return True
    return False


def extract_paper_figures(pdf_path: Path) -> list[ExtractedFigure]:
    """Extract embedded figures losslessly (original bitmap XObjects or clipped vector SVGs)."""
    pymupdf = require_pymupdf()
    doc = pymupdf.open(pdf_path)
    figures: list[ExtractedFigure] = []
    seen_fig_keys: set[str] = set()

    try:
        for pno in range(len(doc)):
            page = doc[pno]
            W, H = page.rect.width, page.rect.height
            page_area = max(1.0, W * H)

            page_captions: list[tuple[float, str, str]] = []
            for b in page.get_text("blocks"):
                b_txt = (b[4] or "").strip()
                for m in _FIG_CAPTION_RE.finditer(b_txt):
                    fk, fl = _normalize_fig_id(m.group(1), m.group(2))
                    page_captions.append((float(b[1]), fk, fl))
            page_captions.sort(key=lambda x: x[0])

            raw_imgs = page.get_image_info(xrefs=True)
            big_imgs: list[dict[str, Any]] = []
            seen_xref_pos: set[tuple[int, int, int]] = set()
            for im in raw_imgs:
                xref = int(im.get("xref") or 0)
                bx = pymupdf.Rect(im["bbox"]) & page.rect
                if bx.is_empty or bx.width < 85 or bx.height < 60:
                    continue
                if int(im.get("width") or 0) < 160 or int(im.get("height") or 0) < 110:
                    continue
                if bx.get_area() >= 0.88 * page_area and len(page.get_text("text").strip()) < 80:
                    continue
                dedup_k = (xref, int(round(bx.x0 / 4)), int(round(bx.y0 / 4)))
                if dedup_k in seen_xref_pos:
                    continue
                seen_xref_pos.add(dedup_k)
                big_imgs.append({**im, "rect": bx})

            drawings = page.get_drawings()
            total_vec_items = sum(len(d.get("items") or ()) for d in drawings)
            table_rects: list[Any] = []
            if total_vec_items >= 6:
                try:
                    for t in page.find_tables().tables:
                        table_rects.append(pymupdf.Rect(t.bbox))
                except Exception:  # noqa: BLE001
                    table_rects = []

            vec_clusters: list[Any] = []
            if total_vec_items >= 10:
                for cr in page.cluster_drawings():
                    cr = cr & page.rect
                    if cr.width < 90 or cr.height < 65 or cr.get_area() >= 0.86 * page_area:
                        continue
                    if _rect_overlaps_any(cr, table_rects, 0.45):
                        continue
                    inside_items = sum(
                        len(d.get("items") or ())
                        for d in drawings
                        if not (pymupdf.Rect(d["rect"]) & cr).is_empty
                    )
                    if inside_items >= 10:
                        vec_clusters.append(cr)

            if not big_imgs and not vec_clusters:
                continue

            def match_caption(fig_rect: Any, idx_on_page: int) -> tuple[str, str]:
                best: tuple[float, str, str] | None = None
                for cy, fk, fl in page_captions:
                    if fk in seen_fig_keys:
                        continue
                    dist = (cy - fig_rect.y1) if cy >= fig_rect.y0 - 20 else abs(cy - fig_rect.y0) + 200
                    if best is None or dist < best[0]:
                        best = (dist, fk, fl)
                if best is not None:
                    seen_fig_keys.add(best[1])
                    return best[1], best[2]
                fk = f"page-{pno + 1}-fig-{idx_on_page + 1}"
                seen_fig_keys.add(fk)
                return fk, f"Figure (p.{pno + 1})"

            if len(big_imgs) == 1 and not vec_clusters:
                im = big_imgs[0]
                fk, fl = match_caption(im["rect"], 0)
                uri, pw, ph, nbytes = _extract_lossless_bitmap_uri(
                    pymupdf, doc, int(im["xref"]), fallback_page=pno, fallback_bbox=im["rect"]
                )
                if uri:
                    figures.append(
                        ExtractedFigure(
                            fig_key=fk,
                            label=fl,
                            page=pno + 1,
                            data_uri=uri,
                            extract_mode="original-bitmap",
                            size_desc=f"{pw}x{ph} px",
                            byte_len=nbytes,
                            width=pw,
                            height=ph,
                        )
                    )
                continue

            candidate_rects = [im["rect"] for im in big_imgs] + vec_clusters
            merged: list[Any] = []
            for r in sorted(candidate_rects, key=lambda x: (x.y0, x.x0)):
                placed = False
                for idx_m, mr in enumerate(merged):
                    expanded = pymupdf.Rect(mr.x0 - 24, mr.y0 - 24, mr.x1 + 24, mr.y1 + 24)
                    if not (expanded & r).is_empty or len(page_captions) <= 1:
                        merged[idx_m] = mr | r
                        placed = True
                        break
                if not placed:
                    merged.append(r)

            for idx_m, mr in enumerate(merged):
                if not big_imgs and not page_captions:
                    continue
                fk, fl = match_caption(mr, idx_m)
                matching_bm = [im for im in big_imgs if (im["rect"] & mr).get_area() >= 0.9 * mr.get_area()]
                has_vec = any(not (vc & mr).is_empty for vc in vec_clusters)
                if len(matching_bm) == 1 and not has_vec:
                    uri, pw, ph, nbytes = _extract_lossless_bitmap_uri(pymupdf, doc, int(matching_bm[0]["xref"]))
                    if uri:
                        figures.append(
                            ExtractedFigure(
                                fig_key=fk,
                                label=fl,
                                page=pno + 1,
                                data_uri=uri,
                                extract_mode="original-bitmap",
                                size_desc=f"{pw}x{ph} px",
                                byte_len=nbytes,
                                width=pw,
                                height=ph,
                            )
                        )
                else:
                    uri, mode, desc, nbytes, pw, ph = _export_clipped_vector_or_hires(pymupdf, doc, pno, mr)
                    figures.append(
                        ExtractedFigure(
                            fig_key=fk,
                            label=fl,
                            page=pno + 1,
                            data_uri=uri,
                            extract_mode=mode,
                            size_desc=desc,
                            byte_len=nbytes,
                            width=pw,
                            height=ph,
                        )
                    )
    finally:
        doc.close()

    return figures


def _render_figure_card_html(fig: ExtractedFigure, en_caption_html_inner: str, zh_caption_md: str) -> str:
    has_zh = bool(zh_caption_md.strip())
    zh_cap_html = (
        f'<div class="fig-caption-zh" data-col="zh"><p>{render_math_safe_paragraph_inner(zh_caption_md)}</p></div>'
        if has_zh
        else ""
    )
    cap_cls = "fig-captions has-zh" if has_zh else "fig-captions single-cap"
    detail_txt = f"{fig.size_desc} · p.{fig.page}"
    dim_attrs = f' width="{fig.width}" height="{fig.height}"' if (fig.width and fig.height) else ""
    return (
        f'<figure class="paper-figure" data-fig-id="{html.escape(fig.fig_key, quote=True)}" '
        f'data-fig-label="{html.escape(fig.label, quote=True)}">'
        f"{render_figure_toolbar_html(fig.label, detail_txt)}"
        f'<div class="fig-stage" title="Click to zoom"><img src="{fig.data_uri}" alt="{html.escape(fig.label, quote=True)}"{dim_attrs} decoding="async"></div>'
        f'<div class="{cap_cls}">'
        f'<figcaption class="fig-caption" data-col="en">{en_caption_html_inner}</figcaption>'
        f"{zh_cap_html}"
        "</div></figure>"
    )


def _ensure_draft_markdown(source_path: Path, explicit_md: Path | None = None) -> tuple[str, Path | None]:
    if explicit_md and explicit_md.is_file():
        return explicit_md.read_text(encoding="utf-8"), explicit_md
    if source_path.is_file() and source_path.suffix.lower() in {".md", ".markdown"}:
        return source_path.read_text(encoding="utf-8"), source_path
    sibling_draft = source_path.with_name("draft.md")
    if sibling_draft.is_file():
        return sibling_draft.read_text(encoding="utf-8"), sibling_draft
    with tempfile.TemporaryDirectory(prefix="litkit-html-md-") as td:
        out_md = Path(td) / "draft.md"
        res = convert_pdf_to_md(source_path, out_path=out_md)
        if res.get("status") == "error" or not out_md.is_file():
            raise RuntimeError(f"PDF text extraction failed: {res.get('error')}")
        return out_md.read_text(encoding="utf-8"), None


def extract_pdf_biblio_info(pdf_path: Path, md_text: str = "", paper_key: str = "") -> dict[str, str]:
    """Extract bibliographic metadata from enclosing `catalog.tsv` (if any), PDF metadata, and Markdown."""
    pdf_path = pdf_path.expanduser().resolve()
    info: dict[str, str] = {
        "preferred_id": paper_key.strip(),
        "title": "",
        "first_author": "",
        "authors": "",
        "year": "",
        "venue": "",
        "doi": "",
        "topics": "",
        "abstract_en": "",
        "catalog_note": "",
    }

    inferred_key = paper_key.strip() or (pdf_path.parent.name if pdf_path.name in {"paper.pdf", "draft.md"} else "")
    cand_libs = [p for p in pdf_path.parents[:4] if (p / "catalog.tsv").is_file()]
    if cand_libs and inferred_key:
        cat_tsv = cand_libs[0] / "catalog.tsv"
        try:
            with cat_tsv.open("r", encoding="utf-8", newline="") as f:
                for row in csv.DictReader(f, delimiter="\t"):
                    if (row.get("key") or "").strip() == inferred_key:
                        info["preferred_id"] = inferred_key
                        info["title"] = (row.get("title") or "").strip()
                        fa = (row.get("first_author") or "").strip()
                        raw_authors = [
                            a.strip()
                            for a in (row.get("authors") or "").split(";")
                            if a.strip() and a.strip().lower() != "et al."
                        ]
                        info["first_author"] = fa or (raw_authors[0] if raw_authors else "")
                        info["authors"] = (
                            f"{raw_authors[0]} et al."
                            if len(raw_authors) > 2
                            else (" & ".join(raw_authors) if raw_authors else fa)
                        )
                        info["year"] = (row.get("year") or "").strip()
                        info["venue"] = (row.get("venue") or "").strip()
                        doi_val = normalize_doi(row.get("doi") or "")
                        arxiv_val = (row.get("arxiv") or "").strip()
                        info["doi"] = doi_val or (f"arXiv:{arxiv_val}" if arxiv_val else "")
                        info["topics"] = (row.get("topics") or row.get("domain") or "").strip()
                        info["catalog_note"] = (row.get("note") or "").strip()
                        break
        except Exception:  # noqa: BLE001
            pass

    if pdf_path.is_file() and pdf_path.suffix.lower() == ".pdf":
        try:
            pymupdf = require_pymupdf()
            doc = pymupdf.open(pdf_path)
            meta = doc.metadata or {}
            p1_text = doc[0].get_text("text") if len(doc) >= 1 else ""
            p2_text = doc[1].get_text("text") if len(doc) >= 2 else ""
            head_text = f"{p1_text}\n{p2_text}"

            if not info["doi"]:
                m_doi = _DOI_REGEX.search(head_text)
                if m_doi:
                    info["doi"] = normalize_doi(m_doi.group(1))
                else:
                    m_ax = _ARXIV_REGEX.search(head_text)
                    if m_ax:
                        info["doi"] = f"arXiv:{m_ax.group(1)}"

            if not info["title"] and len(doc) >= 1:
                spans: list[tuple[float, float, str]] = []
                for blk in doc[0].get_text("dict").get("blocks", []):
                    if blk.get("type") != 0:
                        continue
                    for ln in blk.get("lines", []):
                        y0 = float(ln["bbox"][1])
                        if y0 > doc[0].rect.height * 0.55:
                            continue
                        for sp in ln.get("spans", []):
                            txt = str(sp.get("text") or "").strip()
                            sz = float(sp.get("size") or 0)
                            if len(txt) >= 4 and sz >= 11.5:
                                spans.append((sz, y0, txt))
                if spans:
                    best_size = max(s[0] for s in spans)
                    cand_title = " ".join(s[2] for s in spans if abs(s[0] - best_size) <= 0.6).strip()
                    if len(cand_title) >= 10:
                        info["title"] = re.sub(r"\s+", " ", cand_title)
                if not info["title"]:
                    m_t = str(meta.get("title") or "").strip()
                    if len(m_t) >= 8 and not m_t.lower().endswith((".pdf", ".dvi", ".tex", "untitled")):
                        info["title"] = m_t

            if not info["authors"]:
                m_a = str(meta.get("author") or "").strip()
                if m_a and len(m_a) < 120:
                    first_a = re.split(r"[;,]", m_a)[0].strip()
                    info["first_author"] = info["first_author"] or first_a
                    info["authors"] = f"{first_a} et al." if (";" in m_a or "," in m_a) else first_a

            if not info["venue"]:
                for needle, short_v in _KNOWN_VENUES:
                    if re.search(r"\b" + re.escape(needle) + r"\b", head_text, re.I):
                        info["venue"] = short_v
                        break

            if not info["year"]:
                m_yr = re.search(r"\b(20[12]\d)\b", head_text)
                if m_yr:
                    info["year"] = m_yr.group(1)
            doc.close()
        except Exception:  # noqa: BLE001
            pass

    if not info["preferred_id"] and pdf_path.name in {"paper.pdf", "draft.md"}:
        info["preferred_id"] = pdf_path.parent.name

    if not info["abstract_en"] and md_text:
        clean_md = re.sub(r"<!--[\s\S]*?-->", "", md_text)
        m_abs = re.search(r"(?is)(?:^|\n)#+\s*(?:Abstract|Summary)\s*\n+([\s\S]{60,2400}?)(?:\n#+\s|\Z)", clean_md)
        if m_abs:
            info["abstract_en"] = m_abs.group(1).strip()
        else:
            paras = [
                p.strip()
                for p in clean_md.split("\n\n")
                if len(p.strip()) >= 80 and not p.lstrip().startswith(("#", "!", "|", "<"))
            ]
            if paras:
                info["abstract_en"] = paras[0][:2000]

    return info


def build_paper_html(
    pdf_path: Path,
    *,
    md_path: Path | None = None,
    out_path: Path | None = None,
    paper_id: str = "",
    title: str | None = None,
    doi: str = "",
    en_only: bool = False,
    translate_live: bool = False,
    workers: int | None = None,
    model: str | None = None,
    extra_annotations: list[dict[str, Any]] | None = None,
    extra_conv_id: str = "",
    config: LitkitConfig | None = None,
) -> dict[str, Any]:
    """Build self-contained 3-mode + lossless-figure + Zotero/Word annotation HTML for a PDF or Markdown paper."""
    cfg = config or load_config()
    pdf_path = Path(pdf_path).expanduser().resolve()
    md_text, used_md_path = _ensure_draft_markdown(pdf_path, md_path)
    target_html = (out_path or pdf_path.with_name("paper.html")).expanduser().resolve()

    existing_anns: list[dict[str, Any]] = list(extra_annotations or [])
    existing_conv_id = extra_conv_id
    if not existing_anns and target_html.is_file():
        try:
            old_meta, existing_anns = extract_review_html_state(target_html.read_text(encoding="utf-8"))
            existing_conv_id = existing_conv_id or str(old_meta.get("ai_conversation_id") or "")
        except Exception:  # noqa: BLE001
            existing_anns = []

    dz_blocks: list[TransBlock] = parse_blocks(md_text)
    zh_map: dict[int, str] = {}
    if not en_only:
        try:
            zh_map, _stats = translate_blocks(
                dz_blocks,
                config=cfg,
                model=model,
                workers=workers,
                offline=not translate_live,
            )
        except Exception:  # noqa: BLE001
            zh_map = {}

    has_pdf = pdf_path.is_file() and pdf_path.suffix.lower() == ".pdf"
    figures = extract_paper_figures(pdf_path) if has_pdf else []
    fig_by_key: dict[str, ExtractedFigure] = {f.fig_key: f for f in figures}
    placed_fig_keys: set[str] = set()
    md_base_dir = (used_md_path or pdf_path).parent

    if title is None and has_pdf:
        title = extract_pdf_biblio_info(pdf_path, md_text, paper_id)["title"]
    title_zh = ""
    for b in dz_blocks[:5]:
        if b.kind == "heading":
            title = title or re.sub(r"^#{1,6}\s+", "", b.text).strip()
            if zh_map.get(b.index):
                title_zh = re.sub(r"^#{1,6}\s+", "", zh_map[b.index]).strip()
            break
    if not title:
        title = pdf_path.parent.name if pdf_path.name in {"paper.pdf", "draft.md"} else pdf_path.stem

    abstract_zh = ""
    for i, b in enumerate(dz_blocks[:30]):
        low_t = re.sub(r"^#+\s*", "", b.text.lower()).strip()
        if b.kind == "heading" and low_t in {"abstract", "summary"}:
            zh_parts = [zh_map.get(nb.index, "") for nb in dz_blocks[i + 1 : i + 5] if nb.kind == "paragraph" and zh_map.get(nb.index)]
            if zh_parts:
                abstract_zh = " ".join(zh_parts).strip()
                break

    # Stitch page-broken paragraphs while keeping cached translations aligned
    grouped_blocks: list[tuple[TransBlock, str]] = []
    i_blk = 0
    while i_blk < len(dz_blocks):
        cur_b = dz_blocks[i_blk]
        if cur_b.kind == "paragraph":
            en_parts = [cur_b.text]
            zh_parts = [zh_map.get(cur_b.index, "")] if zh_map.get(cur_b.index) else []
            while i_blk + 1 < len(dz_blocks) and dz_blocks[i_blk + 1].kind == "paragraph":
                nxt_b = dz_blocks[i_blk + 1]
                if not _should_stitch_paragraphs(en_parts[-1], nxt_b.text):
                    break
                en_parts.append(nxt_b.text)
                if zh_map.get(nxt_b.index):
                    zh_parts.append(zh_map[nxt_b.index])
                i_blk += 1
            if len(en_parts) > 1:
                merged_en = _join_bilingual_fragments(en_parts, is_zh=False)
                merged_zh = _join_bilingual_fragments(zh_parts, is_zh=True) if zh_parts else ""
                synth_b = TransBlock(
                    index=cur_b.index,
                    kind="paragraph",
                    text=merged_en,
                    translatable=cur_b.translatable,
                    level=cur_b.level,
                    lang=cur_b.lang,
                    anchor=cur_b.anchor,
                )
                grouped_blocks.append((synth_b, merged_zh))
            else:
                grouped_blocks.append((cur_b, zh_map.get(cur_b.index, "")))
        else:
            grouped_blocks.append((cur_b, zh_map.get(cur_b.index, "")))
        i_blk += 1

    review_blocks: list[ReviewBlock] = []
    next_idx = 0
    for b, zh_full in grouped_blocks:
        if b.kind == "html" and b.text.lstrip().startswith("<!--"):
            continue
        matches = list(_FIG_CAPTION_RE.finditer(b.text))
        matched_figs = []
        for m in matches:
            fk, _ = _normalize_fig_id(m.group(1), m.group(2))
            if fk in fig_by_key and fk not in placed_fig_keys:
                matched_figs.append(fig_by_key[fk])

        if matched_figs:
            for idx_f, fig in enumerate(matched_figs):
                placed_fig_keys.add(fig.fig_key)
                en_c = b.text if idx_f == 0 else fig.label
                zh_c = zh_full if idx_f == 0 else ""
                en_cap_inner = f"<p>{render_math_safe_paragraph_inner(en_c)}</p>"
                review_blocks.append(
                    ReviewBlock(
                        index=next_idx,
                        kind="figure",
                        en_html=_render_figure_card_html(fig, en_cap_inner, zh_c),
                        zh_html=zh_c,
                        raw=en_c,
                        zh_raw=zh_c,
                        page=fig.page,
                        anchor=fig.fig_key,
                        figure_id=fig.fig_key,
                    )
                )
                next_idx += 1
            continue

        en_h = _inline_local_images_in_html(
            render_math_safe_block_html(b.kind, b.text, level=b.level, lang=b.lang, anchor=b.anchor),
            md_base_dir,
        )
        zh_h = (
            _inline_local_images_in_html(
                render_math_safe_block_html(b.kind, zh_full, level=b.level, lang=b.lang),
                md_base_dir,
            )
            if zh_full
            else ""
        )
        review_blocks.append(
            ReviewBlock(
                index=next_idx,
                kind=b.kind,
                en_html=en_h,
                zh_html=zh_h,
                raw=b.text,
                zh_raw=zh_full,
                level=b.level,
                anchor=b.anchor,
            )
        )
        next_idx += 1

    for fig in figures:
        if fig.fig_key not in placed_fig_keys:
            review_blocks.append(
                ReviewBlock(
                    index=next_idx,
                    kind="figure",
                    en_html=_render_figure_card_html(fig, f"<p><strong>{html.escape(fig.label)}</strong> (p.{fig.page})</p>", ""),
                    raw=fig.label,
                    page=fig.page,
                    anchor=fig.fig_key,
                    figure_id=fig.fig_key,
                )
            )
            next_idx += 1

    has_bilingual = bool(zh_map)
    orig_bm_count = sum(1 for f in figures if f.extract_mode == "original-bitmap")
    vec_svg_count = sum(1 for f in figures if f.extract_mode == "vector-svg")
    summary = (
        f"{len(review_blocks)} blocks · {len(figures)} figures"
        + (f" · {len(zh_map)} bilingual blocks" if has_bilingual else " · original language")
    )
    sha_src = (used_md_path.read_bytes() if used_md_path else md_text.encode("utf-8"))[:200_000]
    src_display = pdf_path if has_pdf else (used_md_path or pdf_path)

    meta = ReviewMeta(
        paper_id=paper_id,
        title=title,
        doi=normalize_doi(doi),
        subtitle=str(src_display),
        source_path=str(src_display),
        source_format="pdf" if has_pdf else "markdown",
        source_sha256=hashlib.sha256(sha_src).hexdigest(),
        has_bilingual=has_bilingual,
        default_mode="side" if has_bilingual else "en",
        stats_summary=summary,
        ai_conversation_id=existing_conv_id,
    )
    html_str = render_review_html(review_blocks, meta, annotations=existing_anns)
    target_html.parent.mkdir(parents=True, exist_ok=True)
    target_html.write_text(html_str, encoding="utf-8")

    return {
        "status": "ok",
        "paper_id": paper_id,
        "title": title,
        "title_zh": title_zh,
        "abstract_zh": abstract_zh,
        "md_text": md_text,
        "annotations": existing_anns,
        "ai_conversation_id": existing_conv_id,
        "html_path": str(target_html),
        "blocks": len(review_blocks),
        "figures_total": len(figures),
        "figures_original_bitmap": orig_bm_count,
        "figures_vector_svg": vec_svg_count,
        "bilingual_blocks": len(zh_map),
        "has_bilingual": has_bilingual,
    }


def build_and_ingest_paper_html(
    pdf_path: Path,
    *,
    paper_key: str = "",
    md_path: Path | None = None,
    metadata: dict[str, str] | None = None,
    local_link_path: Path | None = None,
    shelf_dir: Path | None = None,
    en_only: bool = False,
    translate_live: bool = False,
    workers: int | None = None,
    model: str | None = None,
    category: str = "",
    tags: str = "",
    one_liner: str = "",
    remark: str = "",
    use_ai_meta: bool = False,
    config: LitkitConfig | None = None,
) -> dict[str, Any]:
    """Build paper HTML into `<shelf_dir>/html/<paper_id>.html`, register metadata, and create local symlink."""
    cfg = config or load_config()
    pdf_path = Path(pdf_path).expanduser().resolve()
    s_dir = get_shelf_dir(shelf_dir, config=cfg)
    md_text, used_md_path = _ensure_draft_markdown(pdf_path, md_path)
    bib = extract_pdf_biblio_info(pdf_path, md_text=md_text, paper_key=paper_key)
    if metadata is None and pdf_path.suffix.lower() in {".md", ".markdown"}:
        metadata = read_draft_metadata(md_text)
    if metadata:
        for key in ("title", "authors", "first_author", "year", "venue", "doi"):
            bib[key] = bib[key] or metadata.get(key, "")

    # Fallback titles distinguish sources when generating an ID, but must not
    # replace an existing bibliographic title when the new file lacks one.
    identity_title = bib["title"]
    if not identity_title:
        heading = re.search(r"^# (.+)$", md_text, re.M)
        identity_title = heading.group(1).strip() if heading else pdf_path.stem

    canonical_id, existing = resolve_shelf_identity(
        preferred_id=bib["preferred_id"],
        source_path=pdf_path,
        doi=bib["doi"],
        title=identity_title,
        first_author=bib["first_author"],
        year=bib["year"],
        venue=bib["venue"],
        shelf_dir=s_dir,
        config=cfg,
    )
    shelf_html_p = s_dir / "html" / f"{canonical_id}.html"
    link_p = local_link_path or (
        pdf_path.with_name("paper.html") if pdf_path.name == "paper.pdf" else pdf_path.with_suffix(".review.html")
    )

    merged_anns, merged_cid = load_existing_shelf_annotations(
        canonical_id,
        shelf_dir=s_dir,
        legacy_html_paths=[link_p],
        config=cfg,
    )

    with tempfile.TemporaryDirectory(dir=s_dir, prefix=".ingest-") as temp:
        staged_page = Path(temp) / shelf_html_p.name
        res = build_paper_html(
            pdf_path,
            md_path=used_md_path or md_path,
            out_path=staged_page,
            paper_id=canonical_id,
            title=bib["title"] or (existing.title if existing else ""),
            doi=bib["doi"] or (existing.doi if existing else ""),
            en_only=en_only,
            translate_live=translate_live,
            workers=workers,
            model=model,
            extra_annotations=merged_anns,
            extra_conv_id=merged_cid,
            config=cfg,
        )

        rec = register_ingested_paper(
            paper_id=canonical_id,
            title=res["title"],
            title_zh=res.get("title_zh", ""),
            authors=bib["authors"],
            year=bib["year"],
            venue=bib["venue"],
            doi=bib["doi"],
            abstract_en=bib["abstract_en"],
            abstract_zh=res.get("abstract_zh", ""),
            topics=bib["topics"],
            category=category,
            tags=tags,
            one_liner=one_liner,
            remark=remark or bib["catalog_note"],
            has_bilingual=bool(res["has_bilingual"]),
            figures_count=int(res["figures_total"]),
            annotations=merged_anns,
            ai_conversation_id=merged_cid,
            source_pdf=pdf_path,
            symlink_path=link_p,
            use_ai_meta=use_ai_meta,
            _staged_page=staged_page,
            shelf_dir=s_dir,
            config=cfg,
        )

    clean_res = {k: v for k, v in res.items() if k not in {"md_text", "annotations"}}
    clean_res["paper_id"] = rec.paper_id
    clean_res["title"] = rec.title
    clean_res["authors"] = rec.authors
    clean_res["year"] = rec.year
    clean_res["venue"] = rec.venue
    clean_res["doi"] = rec.doi
    clean_res["shelf_dir"] = str(s_dir)
    clean_res["html_path"] = str(shelf_html_p)
    clean_res["symlink_path"] = str(link_p) if link_p.is_symlink() else ""
    clean_res["category"] = rec.category
    clean_res["tags"] = rec.tags
    clean_res["one_liner"] = rec.one_liner
    clean_res["remark"] = rec.remark
    return clean_res
