"""Pure-stdlib JATS XML -> structured Markdown converter (PMC / Europe PMC)."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from datetime import date
from pathlib import Path
from typing import Any

ENGINE = "litkit jats_to_md (JATS XML)"
MIN_BODY_CHARS = 200
FLOAT_TAGS = {"fig", "table-wrap", "boxed-text"}


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _attr_href(el: ET.Element) -> str:
    for k, v in el.attrib.items():
        if k == "href" or k.endswith("}href"):
            return v.strip()
    return ""


def _clean_ws(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def _split_pad(s: str) -> tuple[str, str, str]:
    m = re.match(r"^(\s*)(.*?)(\s*)$", s, re.S)
    return (m.group(1), m.group(2), m.group(3)) if m else ("", s, "")


def _inline(el: ET.Element, floats: list[ET.Element] | None = None) -> str:
    parts: list[str] = [el.text or ""]
    for child in el:
        tag = _local(child.tag)
        if tag in FLOAT_TAGS and floats is not None:
            floats.append(child)
            parts.append(child.tail or "")
            continue
        inner = _inline(child, floats)
        if tag in {"italic", "i"} and inner.strip():
            lead, core, trail = _split_pad(inner)
            parts.append(f"{lead}*{core}*{trail}")
        elif tag in {"bold", "b"} and inner.strip():
            lead, core, trail = _split_pad(inner)
            parts.append(f"{lead}**{core}**{trail}")
        elif tag == "sup" and inner.strip():
            parts.append(f"^{inner.strip()}^")
        elif tag == "sub" and inner.strip():
            parts.append(f"~{inner.strip()}~")
        elif tag in {"ext-link", "uri"}:
            href = _attr_href(child) or inner.strip()
            disp = inner.strip()
            if href and disp and href != disp:
                parts.append(f"[{disp}]({href})")
            elif href:
                parts.append(href)
            else:
                parts.append(disp)
        else:
            parts.append(inner)
        parts.append(child.tail or "")
    return "".join(parts)


def _find_one(root: ET.Element, name: str) -> ET.Element | None:
    for el in root.iter():
        if _local(el.tag) == name:
            return el
    return None


def _direct_children(el: ET.Element, name: str) -> list[ET.Element]:
    return [c for c in el if _local(c.tag) == name]


def _render_fig(fig: ET.Element) -> str:
    lbl = _find_one(fig, "label")
    label = _clean_ws(_inline(lbl)) if lbl is not None else ""
    cap = _find_one(fig, "caption")
    title = ""
    paras: list[str] = []
    if cap is not None:
        for c in cap:
            t = _local(c.tag)
            if t == "title":
                title = _clean_ws(_inline(c))
            elif t == "p":
                txt = _clean_ws(_inline(c))
                if txt:
                    paras.append(txt)
    head = ": ".join(x for x in (label, title) if x)
    body = " ".join(paras)
    if head and body:
        return f"> **{head}** {body}"
    if head:
        return f"> **{head}**"
    return f"> {body}" if body else ""


def _render_table(tw: ET.Element) -> str:
    lbl = _find_one(tw, "label")
    label = _clean_ws(_inline(lbl)) if lbl is not None else ""
    cap = _find_one(tw, "caption")
    t_el = _find_one(cap, "title") if cap is not None else None
    title = _clean_ws(_inline(t_el)) if t_el is not None else ""
    out: list[str] = []
    head = ": ".join(x for x in (label, title) if x)
    if head:
        out.append(f"**{head}**")
    table = _find_one(tw, "table")
    if table is not None:
        rows: list[list[str]] = []
        for tr in table.iter():
            if _local(tr.tag) != "tr":
                continue
            cells = [_clean_ws(_inline(td)).replace("|", "\\|") for td in tr if _local(td.tag) in {"th", "td"}]
            if cells:
                rows.append(cells)
        if rows:
            ncol = max(len(r) for r in rows)
            norm = [r + [""] * (ncol - len(r)) for r in rows]
            out.append("| " + " | ".join(norm[0]) + " |")
            out.append("| " + " | ".join(["---"] * ncol) + " |")
            for r in norm[1:]:
                out.append("| " + " | ".join(r) + " |")
    if cap is not None:
        notes = [_clean_ws(_inline(p)) for p in _direct_children(cap, "p") if _clean_ws(_inline(p))]
        if notes:
            out.append(" ".join(notes))
    return "\n".join(out)


def _render_list(lst: ET.Element) -> str:
    ordered = (lst.get("list-type") or "").lower() in {"order", "ordered", "number"}
    items: list[str] = []
    for idx, li in enumerate(_direct_children(lst, "list-item"), 1):
        txt = _clean_ws(_inline(li))
        if txt:
            items.append((f"{idx}. " if ordered else "- ") + txt)
    return "\n".join(items)


def _render_blocks(parent: ET.Element, level: int, sections_counter: list[int]) -> list[str]:
    blocks: list[str] = []
    for child in parent:
        tag = _local(child.tag)
        if tag == "title":
            continue
        if tag == "sec":
            sections_counter[0] += 1
            t_el = child[0] if len(child) and _local(child[0].tag) == "title" else None
            heading = _clean_ws(_inline(t_el)) if t_el is not None else ""
            if heading:
                blocks.append(f"{'#' * min(level, 6)} {heading}")
            blocks.extend(_render_blocks(child, level + 1, sections_counter))
        elif tag == "p":
            floats: list[ET.Element] = []
            txt = _clean_ws(_inline(child, floats))
            if txt:
                blocks.append(txt)
            for fl in floats:
                ft = _local(fl.tag)
                rendered = (
                    _render_fig(fl)
                    if ft == "fig"
                    else (_render_table(fl) if ft == "table-wrap" else _clean_ws(_inline(fl)))
                )
                if rendered:
                    blocks.append(rendered)
        elif tag == "fig":
            if r := _render_fig(child):
                blocks.append(r)
        elif tag == "table-wrap":
            if r := _render_table(child):
                blocks.append(r)
        elif tag == "list":
            if r := _render_list(child):
                blocks.append(r)
        elif tag in {"disp-quote", "boxed-text", "supplementary-material", "ack", "notes"}:
            t_el = child[0] if len(child) and _local(child[0].tag) == "title" else None
            if t_el is not None and _clean_ws(_inline(t_el)):
                blocks.append(f"{'#' * min(level, 6)} {_clean_ws(_inline(t_el))}")
            sub = _render_blocks(child, level + 1, sections_counter)
            if sub:
                blocks.extend(sub)
            else:
                txt = _clean_ws(_inline(child))
                if txt:
                    blocks.append(txt)
        elif tag == "disp-formula":
            txt = _clean_ws(_inline(child))
            if txt:
                blocks.append(txt)
    return blocks


def _render_refs(ref_list: ET.Element) -> list[str]:
    out: list[str] = []
    for idx, ref in enumerate(_direct_children(ref_list, "ref"), 1):
        authors: list[str] = []
        for nm in ref.iter():
            if _local(nm.tag) == "name":
                sn = _clean_ws("".join((c.text or "") for c in nm if _local(c.tag) == "surname"))
                gn = _clean_ws("".join((c.text or "") for c in nm if _local(c.tag) == "given-names"))
                if sn:
                    authors.append(f"{sn} {gn}".strip())
        au_str = ", ".join(authors[:4]) + (", et al." if len(authors) > 4 else "")
        at_el = _find_one(ref, "article-title")
        src_el = _find_one(ref, "source")
        yr_el = _find_one(ref, "year")
        at = _clean_ws(_inline(at_el)) if at_el is not None else ""
        src = _clean_ws(_inline(src_el)) if src_el is not None else ""
        yr = _clean_ws(_inline(yr_el)) if yr_el is not None else ""
        doi = ""
        pmid = ""
        for pid in ref.iter():
            if _local(pid.tag) == "pub-id":
                kind = (pid.get("pub-id-type") or "").lower()
                if kind == "doi" and (pid.text or "").strip():
                    doi = (pid.text or "").strip()
                elif kind == "pmid" and (pid.text or "").strip():
                    pmid = (pid.text or "").strip()
        bits = [b for b in (au_str, at, f"*{src}*" if src else "", yr) if b]
        if doi:
            bits.append(f"doi:{doi}")
        elif pmid:
            bits.append(f"PMID:{pmid}")
        line = ". ".join(bits) if bits else _clean_ws(_inline(ref))
        if line:
            out.append(f"{idx}. {line}")
    return out


def _back_wrap(child: ET.Element) -> ET.Element:
    w = ET.Element("wrap")
    w.append(child)
    return w


def convert_xml_text(xml_text: str, source_label: str = "fulltext.xml") -> tuple[str | None, dict[str, Any]]:
    stripped = xml_text.strip()
    if not stripped.startswith("<"):
        return None, {"status": "error", "error": {"message": "not XML"}}
    try:
        root = ET.fromstring(stripped)
    except ET.ParseError as exc:
        return None, {"status": "error", "error": {"message": f"XML parse error: {exc}"}}

    article = _find_one(root, "article")
    if article is None:
        article = root
    body = next((el for el in article if _local(el.tag) == "body"), None)
    if body is None:
        return None, {"status": "no_body"}

    sections_counter = [0]
    body_blocks = _render_blocks(body, 2, sections_counter)
    body_chars = sum(len(b) for b in body_blocks)
    if body_chars < MIN_BODY_CHARS:
        return None, {"status": "no_body"}

    # A sub-article (e.g. peer review) has its own front matter and DOI.
    front = next((el for el in article if _local(el.tag) in {"front", "article-meta"}), None)
    title_el = _find_one(front, "article-title") if front is not None else None
    title = _clean_ws(_inline(title_el)) if title_el is not None else ""
    journal_el = _find_one(front, "journal-title") if front is not None else None
    journal = _clean_ws(_inline(journal_el)) if journal_el is not None else ""

    ids: dict[str, str] = {}
    year = ""
    if front is not None:
        article_meta = next((el for el in front if _local(el.tag) == "article-meta"), front)
        for el in _direct_children(article_meta, "article-id"):
            k = (el.get("pub-id-type") or "").lower()
            v = (el.text or "").strip()
            if k and v and k not in ids:
                ids[k] = v

        for pd in front.iter():
            if _local(pd.tag) == "pub-date":
                y_el = _find_one(pd, "year")
                if y_el is not None and (y_el.text or "").strip():
                    year = (y_el.text or "").strip()
                    break

    authors: list[str] = []
    if front is not None:
        for contrib in front.iter():
            if _local(contrib.tag) == "contrib" and (contrib.get("contrib-type") or "author") == "author":
                nm = _find_one(contrib, "name")
                if nm is not None:
                    sn = _clean_ws("".join((c.text or "") for c in nm if _local(c.tag) == "surname"))
                    gn = _clean_ws("".join((c.text or "") for c in nm if _local(c.tag) == "given-names"))
                    if sn:
                        authors.append(f"{gn} {sn}".strip())

    meta_bits = []
    if journal:
        meta_bits.append(f"**Journal**: {journal}")
    if year:
        meta_bits.append(f"**Year**: {year}")
    if ids.get("doi"):
        meta_bits.append(f"**DOI**: {ids['doi']}")
    pmcid = ids.get("pmcid") or ids.get("pmc") or ""
    if pmcid:
        if not pmcid.upper().startswith("PMC") and pmcid.isdigit():
            pmcid = f"PMC{pmcid}"
        meta_bits.append(f"**PMCID**: {pmcid}")
    if ids.get("pmid"):
        meta_bits.append(f"**PMID**: {ids['pmid']}")
    meta_bits.append("**Source**: JATS XML")

    display_title = title or Path(source_label).stem or "Untitled"
    out: list[str] = [
        f"<!-- {ENGINE}; source={source_label}; date={date.today().isoformat()} -->",
        f"# {display_title}",
        "",
    ]
    au_line = ", ".join(authors[:12]) + (", et al." if len(authors) > 12 else "")
    if authors:
        out += [f"**Authors**: {au_line}", ""]
    out += ["> " + " | ".join(meta_bits), ""]

    if front is not None:
        abs_paras: list[str] = []
        for ab in front.iter():
            if _local(ab.tag) == "abstract" and (ab.get("abstract-type") or "") not in {"web-summary", "teaser"}:
                sub = _render_blocks(ab, 3, [0])
                if sub:
                    abs_paras.extend(sub)
                elif txt := _clean_ws(_inline(ab)):
                    abs_paras.append(txt)
        if abs_paras:
            out += ["## Abstract", "", "\n\n".join(abs_paras), ""]

    out.append("\n\n".join(body_blocks))
    out.append("")

    back = _find_one(root, "back")
    if back is not None:
        back_blocks: list[str] = []
        for child in back:
            if _local(child.tag) == "ref-list":
                continue
            back_blocks.extend(_render_blocks(_back_wrap(child), 2, sections_counter))
        if back_blocks:
            out.append("\n\n".join(back_blocks))
            out.append("")
        rl = _find_one(back, "ref-list")
        if rl is not None:
            refs = _render_refs(rl)
            if refs:
                out += ["## References", "", "\n".join(refs), ""]

    md_text = "\n".join(out).strip() + "\n"
    return md_text, {
        "status": "ok",
        "metadata": {
            "title": title,
            "first_author": authors[0] if authors else "",
            "authors": au_line,
            "year": year,
            "venue": journal,
            "doi": ids.get("doi", ""),
        },
        "chars": len(md_text),
        "sections": max(1, sections_counter[0]),
        "replacement_chars": md_text.count("\ufffd"),
        "draft": True,
        "engine": ENGINE,
    }


def read_draft_metadata(md_text: str) -> dict[str, str]:
    """Recover the header of a previously converted JATS draft without scanning its body."""
    if not md_text.startswith(f"<!-- {ENGINE};"):
        return {}
    header, marker, _ = md_text.partition("**Source**: JATS XML")
    if not marker:
        return {}
    fields = dict(re.findall(r"\*\*(Authors|Journal|Year|DOI)\*\*: ([^|\n]+)", header))
    authors = fields.get("Authors", "").strip()
    title = re.search(r"^# (.+)$", header, re.M)
    return {
        "title": title.group(1).strip() if title else "",
        "authors": authors,
        "first_author": authors.partition(",")[0],
        "year": fields.get("Year", "").strip(),
        "venue": fields.get("Journal", "").strip(),
        "doi": fields.get("DOI", "").strip(),
    }


def convert_file(xml_path: str | Path, out_path: str | Path | None = None) -> dict[str, Any]:
    xp = Path(xml_path).expanduser().resolve()
    if not xp.is_file():
        return {"status": "error", "error": {"message": f"missing XML: {xp}"}}
    op = Path(out_path).expanduser().resolve() if out_path else xp.with_suffix(".md")
    xml_text = xp.read_text(encoding="utf-8", errors="replace")
    md_text, info = convert_xml_text(xml_text, source_label=xp.name)
    if md_text is None:
        return info
    op.parent.mkdir(parents=True, exist_ok=True)
    op.write_text(md_text, encoding="utf-8")
    return {**info, "md_path": str(op)}
