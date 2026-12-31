"""Self-contained local Paper Reading Shelf (`~/PaperLibrary`) & Localhost HTTP Server.

Canonical layout under `shelf_dir` (default `~/PaperLibrary`):
- `README.md`          : Shelf overview (Git-tracked)
- `INDEX.tsv`          : Machine source of truth (Git-tracked)
- `INDEX.md`           : Auto-generated human-readable catalog grouped by category (Git-tracked)
- `notes/<id>.json|md` : Pure-text annotation & AI Q&A sidecars (Git-tracked)
- `html/<id>.html`     : Self-contained 3-mode bilingual + lossless-figure HTML reader
- `data/shelf_fts.db`  : Derived CJK-friendly SQLite FTS5 full-text search index
"""

from __future__ import annotations

import csv
import hashlib
import json
import mimetypes
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from http import HTTPStatus
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from ..config import DEFAULT_CATEGORIES, DEFAULT_SHELF_PORT, LitkitConfig, load_config
from ..llm import chat_completion, llm_status
from .ai_bridge import ai_status, stream_ai_interpretation
from .markdown_blocks import parse_markdown_blocks
from . import paper_search
from .paper_store import ensure_layout, registration, repair
from .paper_search import load_notes as _load_notes_list_for_paper
from .paper_index import (
    INDEX_COLUMNS, PaperRecord, _clean_tsv_cell, doi_dedup_key, identify_paper,
    normalize_doi, now_iso_minute, parse_projects_field, parse_semicolon_list, read_shelf_index,
    write_shelf_index, local_guides, paper_locations,
)
from .paper_notes import annotation_update, merge_annotations, replace_text, save_annotations
from .review_html import (
    ReviewBlock,
    ReviewMeta,
    _HEADING_TEXT_RE,
    _inline_local_images_in_html,
    export_review_notes_markdown,
    extract_review_html_state,
    render_math_safe_block_html,
    render_review_html,
    upgrade_review_html_shell,
)

_CATALOG_CACHE: dict[str, tuple[float, list[dict[str, str]]]] = {}


def get_shelf_dir(explicit: str | Path | None = None, *, config: LitkitConfig | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    cfg = config or load_config()
    return cfg.shelf.dir.expanduser().resolve()


def _format_file_size(size_bytes: int) -> str:
    if size_bytes <= 0:
        return ""
    if size_bytes >= 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.1f} MB"
    if size_bytes >= 1024:
        return f"{max(1, round(size_bytes / 1024))} KB"
    return f"{size_bytes} B"


def _natural_sort_key(name: str) -> list[Any]:
    return [int(tok) if tok.isdigit() else tok.lower() for tok in re.split(r"(\d+)", name)]


def discover_project_for_source(source_path: str | Path | None, shelf_dir: Path | None = None) -> dict[str, str] | None:
    """Identify the nearest project root containing `.git`, `pyproject.toml`, `catalog.tsv`, or `AGENTS.md`."""
    if not source_path:
        return None
    p = Path(source_path).expanduser().resolve()
    s_dir = get_shelf_dir(shelf_dir)
    if p == s_dir or s_dir in p.parents:
        return None
    home = Path.home().resolve()
    excluded = {home, home / "Downloads", home / "Desktop", Path("/"), Path("/tmp")}
    cur = p if p.is_dir() else p.parent
    for cand in (cur, *cur.parents[:5]):
        if cand in excluded or cand == s_dir:
            break
        if any((cand / marker).exists() for marker in (".git", "pyproject.toml", "catalog.tsv", "AGENTS.md", "CLAUDE.md")):
            return {"name": cand.name, "path": str(cand)}
    return None


def _lookup_catalog_row(anchor_dir: Path, paper_id: str, doi: str) -> dict[str, str] | None:
    d_key = doi_dedup_key(doi)
    for anc in [anchor_dir, *anchor_dir.parents[:4]]:
        cat_p = anc / "catalog.tsv"
        if not cat_p.is_file():
            continue
        cache_key = str(cat_p.resolve())
        try:
            mtime = cat_p.stat().st_mtime
            cached = _CATALOG_CACHE.get(cache_key)
            if cached and cached[0] == mtime:
                rows = cached[1]
            else:
                with cat_p.open("r", encoding="utf-8", newline="") as f:
                    rows = list(csv.DictReader(f, delimiter="\t"))
                _CATALOG_CACHE[cache_key] = (mtime, rows)
            for row in rows:
                rk = (row.get("key") or "").strip()
                if rk and (rk == anchor_dir.name or rk == paper_id):
                    return row
                if d_key and doi_dedup_key(row.get("doi") or "") == d_key:
                    return row
        except Exception:  # noqa: BLE001
            continue
    return None


def _external_link_meta(url: str) -> tuple[str, str]:
    clean = url.strip().rstrip(".,;)>]`'\"")
    parsed = urllib.parse.urlparse(clean)
    host = parsed.netloc.lower().removeprefix("www.")
    parts = [p for p in parsed.path.split("/") if p]
    if "github.com" in host and len(parts) >= 2:
        return f"Code: {parts[1]}", f"github.com/{parts[0]}/{parts[1]}"
    if "huggingface.co" in host:
        name = parts[-1] if parts else "HuggingFace"
        return f"HF: {name}", f"huggingface.co/{'/'.join(parts[:3])}"
    if "zenodo.org" in host:
        zid = parts[-1] if parts else "Zenodo"
        return f"Zenodo {zid}", f"zenodo.org/{'/'.join(parts[-2:])}"
    return f"Link: {host}", host


def discover_paper_attachments(
    rec: PaperRecord,
    shelf_dir: Path | None = None,
    *,
    config: LitkitConfig | None = None,
) -> list[dict[str, Any]]:
    """Auto-discover local guides, original PDFs, XML/supplements, notes, and user-configured related notes."""
    cfg = config or load_config()
    s_dir = ensure_shelf_layout(shelf_dir, config=cfg)
    q_pid = urllib.parse.quote(rec.paper_id)
    out: list[dict[str, Any]] = []
    seen_local: set[str] = set()
    seen_ext: set[str] = set()
    used_ids: set[str] = set()

    def alloc_id(base: str) -> str:
        slug = re.sub(r"[^A-Za-z0-9_.-]+", "_", base).strip("_")[:48] or "att"
        cand = slug
        n = 2
        while cand in used_ids:
            cand = f"{slug}_{n}"
            n += 1
        used_ids.add(cand)
        return cand

    def add_local(
        path: Path,
        *,
        att_id: str,
        kind: str,
        label: str,
        sublabel: str = "",
        is_guide_view: bool = False,
    ) -> None:
        try:
            rp = path.expanduser().resolve()
        except Exception:  # noqa: BLE001
            return
        if not rp.is_file():
            return
        key = str(rp)
        if key in seen_local:
            return
        seen_local.add(key)
        sz = rp.stat().st_size
        aid = alloc_id(att_id)
        mime = mimetypes.guess_type(rp.name)[0] or (
            "text/markdown" if rp.suffix.lower() == ".md" else "application/octet-stream"
        )
        url = f"/guide/{q_pid}?att={urllib.parse.quote(aid)}" if is_guide_view else f"/file/{q_pid}/{urllib.parse.quote(aid)}"
        out.append(
            {
                "id": aid,
                "kind": kind,
                "label": label,
                "sublabel": sublabel or rp.name,
                "size_bytes": sz,
                "size_human": _format_file_size(sz),
                "mime": mime,
                "url": url,
                "download_url": f"/file/{q_pid}/{urllib.parse.quote(aid)}?dl=1",
                "external": False,
                "_local_path": key,
            }
        )

    def add_external(url: str, label: str, sublabel: str = "", att_id: str = "ext") -> None:
        clean = url.strip().rstrip(".,;)>]`'\"")
        if not clean or not clean.startswith(("http://", "https://")):
            return
        norm = clean.lower().rstrip("/")
        if norm in seen_ext:
            return
        seen_ext.add(norm)
        aid = alloc_id(att_id)
        out.append(
            {
                "id": aid,
                "kind": "external",
                "label": label,
                "sublabel": sublabel,
                "size_bytes": 0,
                "size_human": "",
                "mime": "text/html",
                "url": clean,
                "download_url": "",
                "external": True,
            }
        )

    anchors = paper_locations(rec)
    for guide, guide_id in local_guides(anchors):
        label = "Reading Card" if guide.name == "card.md" else "Reading Guide"
        add_local(guide, att_id=guide_id, kind="guide", label=label, sublabel=guide.name, is_guide_view=True)

    # 1b. Optional user-configured related notes directories
    doi_norm = doi_dedup_key(rec.doi)
    arxiv_num = rec.doi.lower().removeprefix("arxiv:").strip() if rec.doi.lower().startswith("arxiv:") else ""
    pid_low = rec.paper_id.lower()
    for rel_dir in cfg.shelf.related_notes_dirs:
        if not rel_dir.is_dir():
            continue
        for md_f in sorted(rel_dir.glob("*.md")):
            try:
                head_txt = md_f.read_text(encoding="utf-8", errors="replace")[:2000].lower()
            except Exception:  # noqa: BLE001
                continue
            if (doi_norm and doi_norm in head_txt) or (arxiv_num and arxiv_num in head_txt) or (pid_low and pid_low in head_txt):
                add_local(md_f, att_id=f"rel_{md_f.stem[:24]}", kind="guide", label=f"Note: {md_f.stem}", sublabel=md_f.name, is_guide_view=True)

    # 2. Original PDF / XML / supplements
    if rec.source_pdf:
        sp = Path(rec.source_pdf).expanduser()
        if sp.is_file() and sp.suffix.lower() == ".pdf":
            add_local(sp, att_id="pdf_orig", kind="pdf", label="Original PDF", sublabel=sp.name)

    for folder, stem, is_ded in anchors:
        if is_ded:
            if (folder / "paper.pdf").is_file():
                add_local(folder / "paper.pdf", att_id="pdf_orig", kind="pdf", label="Original PDF", sublabel="paper.pdf")
            if (folder / "fulltext.xml").is_file():
                add_local(folder / "fulltext.xml", att_id="supp_xml", kind="supp", label="JATS XML", sublabel="fulltext.xml")
            if (folder / "draft.md").is_file():
                add_local(folder / "draft.md", att_id="supp_draft", kind="supp", label="Markdown Draft", sublabel="draft.md")
            supp_dir = folder / "supp"
            if supp_dir.is_dir():
                for idx, sf in enumerate(
                    sorted((f for f in supp_dir.iterdir() if f.is_file() and not f.name.startswith(".")), key=lambda x: _natural_sort_key(x.name))[:16],
                    start=1,
                ):
                    add_local(sf, att_id=f"supp_{idx}", kind="supp", label=f"Supp: {sf.name[:24]}", sublabel=f"supp/{sf.name}")
        else:
            if (folder / f"{stem}.pdf").is_file():
                add_local(folder / f"{stem}.pdf", att_id="pdf_orig", kind="pdf", label="Original PDF", sublabel=f"{stem}.pdf")
            if (folder / f"{stem}.md").is_file():
                add_local(folder / f"{stem}.md", att_id="supp_md", kind="supp", label="Markdown", sublabel=f"{stem}.md")

    # 3. User notes sidecar
    notes_md = s_dir / "notes" / f"{rec.paper_id}.md"
    if notes_md.is_file() and int(rec.notes_count or "0") > 0:
        add_local(notes_md, att_id="notes_md", kind="notes", label="My Notes", sublabel=f"{rec.notes_count} notes", is_guide_view=True)

    # 4. External code/data/DOI links
    for folder, _stem, _ded in anchors:
        cat_row = _lookup_catalog_row(folder, rec.paper_id, rec.doi)
        if cat_row and cat_row.get("code"):
            for cu in [x.strip() for x in cat_row["code"].split(";") if x.strip()][:2]:
                lbl, sub = _external_link_meta(cu)
                add_external(cu, lbl, sub, att_id="ext_code")
            break

    if rec.doi:
        if rec.doi.lower().startswith("arxiv:"):
            aid_num = rec.doi.split(":", 1)[1].strip()
            add_external(f"https://arxiv.org/abs/{aid_num}", "arXiv Abstract", rec.doi, att_id="ext_doi")
        else:
            add_external(f"https://doi.org/{rec.doi}", "DOI Page", rec.doi, att_id="ext_doi")

    return out


def public_attachments_for_record(
    rec: PaperRecord, shelf_dir: Path | None = None, *, config: LitkitConfig | None = None
) -> list[dict[str, Any]]:
    return [{k: v for k, v in att.items() if not k.startswith("_")} for att in discover_paper_attachments(rec, shelf_dir, config=config)]


_SHELF_README = """# litkit Paper Library

Local self-contained scholarly reading shelf managed by `litkit`.

## Layout

```text
PaperLibrary/
├── README.md            # Overview
├── INDEX.tsv            # Machine source of truth (Git-friendly)
├── INDEX.md             # Auto-generated catalog grouped by category
├── notes/               # Pure-text highlight, margin comment, and AI Q&A sidecars (.json + .md)
├── html/                # Self-contained 3-mode EN/ZH/Side + lossless-figure HTML reader files
└── data/                # Derived SQLite FTS5 full-text search index
```

## Common Commands

```bash
litkit ingest paper.pdf --no-open
litkit shelf
litkit shelf --search "optimal transport"
litkit shelf --check
litkit notes <paper_id>
```
"""


def ensure_shelf_layout(shelf_dir: Path | None = None, *, config: LitkitConfig | None = None) -> Path:
    s_dir = get_shelf_dir(shelf_dir, config=config)
    return ensure_layout(s_dir, _SHELF_README)


def load_shelf_records(shelf_dir: Path | None = None, *, config: LitkitConfig | None = None) -> list[PaperRecord]:
    s_dir = ensure_shelf_layout(shelf_dir, config=config)
    return read_shelf_index(s_dir / "INDEX.tsv")


def save_shelf_records(
    records: list[PaperRecord],
    shelf_dir: Path | None = None,
    *,
    config: LitkitConfig | None = None,
) -> None:
    s_dir = ensure_shelf_layout(shelf_dir, config=config)
    ordered = write_shelf_index(s_dir / "INDEX.tsv", records)
    render_shelf_index_markdown(ordered, s_dir, config=config)


def render_shelf_index_markdown(
    records: list[PaperRecord] | None = None,
    shelf_dir: Path | None = None,
    *,
    config: LitkitConfig | None = None,
) -> Path:
    cfg = config or load_config()
    s_dir = ensure_shelf_layout(shelf_dir, config=cfg)
    recs = records if records is not None else load_shelf_records(s_dir, config=cfg)
    lines = [
        "# Paper Reading Shelf (INDEX.md)",
        "",
        f"> Auto-generated from `INDEX.tsv` ({len(recs)} papers, {sum(int(r.notes_count or 0) for r in recs)} annotations).",
        "",
    ]
    if not recs:
        lines.append("_No papers yet. Run `litkit ingest <paper.pdf>` to add your first paper._")
    else:
        by_cat: dict[str, list[PaperRecord]] = {}
        for r in recs:
            by_cat.setdefault(r.category or "General", []).append(r)
        for cat, items in by_cat.items():
            lines.append(f"## {cat} ({len(items)})")
            lines.append("")
            lines.append("| Paper | Year / Venue | One-Liner | Notes |")
            lines.append("|---|---|---|---:|")
            for it in items:
                star = "[*] " if it.status == "starred" else ""
                t_disp = f"**{it.title}**" + (f" / {it.title_zh}" if it.title_zh else "")
                note_cell = f"[{it.notes_count}](./notes/{it.paper_id}.md)" if int(it.notes_count or 0) > 0 else "0"
                lines.append(
                    f"| {star}{t_disp}<br>`{it.paper_id}` · [HTML](./html/{it.paper_id}.html) | "
                    f"{it.year or '-'} · {it.venue or '-'} | {it.one_liner or '-'} | {note_cell} |"
                )
            lines.append("")

    out_p = s_dir / "INDEX.md"
    replace_text(out_p, "\n".join(lines).rstrip() + "\n")
    return out_p


# --- CJK-Friendly SQLite FTS5 Search Engine ---


def get_fts_db_path(shelf_dir: Path | None = None, *, config: LitkitConfig | None = None) -> Path:
    return ensure_shelf_layout(shelf_dir, config=config) / "data" / "shelf_fts.db"


def rebuild_fts_index(
    records: list[PaperRecord] | None = None,
    shelf_dir: Path | None = None,
    *,
    config: LitkitConfig | None = None,
) -> None:
    paper_search.rebuild(get_fts_db_path(shelf_dir, config=config), records, PaperRecord)


def search_shelf_fts(
    query: str,
    shelf_dir: Path | None = None,
    *,
    config: LitkitConfig | None = None,
) -> dict[str, str]:
    """Return `{paper_id: matched_note_snippet_or_empty}` ordered by BM25 relevance."""
    cfg = config or load_config()
    s_dir = ensure_shelf_layout(shelf_dir, config=cfg)
    db_p = get_fts_db_path(s_dir, config=cfg)
    return paper_search.search(db_p, query, lambda: rebuild_fts_index(shelf_dir=s_dir, config=cfg))


def list_shelf_papers(
    *,
    query: str = "",
    category: str = "",
    limit: int = 100,
    shelf_dir: Path | None = None,
    config: LitkitConfig | None = None,
) -> list[dict[str, Any]]:
    """Query or list papers in the shelf with optional FTS5 search and category filter."""
    cfg = config or load_config()
    s_dir = ensure_shelf_layout(shelf_dir, config=cfg)
    recs = load_shelf_records(s_dir, config=cfg)
    fts_hits: dict[str, str] = {}
    if query.strip():
        fts_hits = search_shelf_fts(query, s_dir, config=cfg)
        rec_map = {r.paper_id: r for r in recs}
        ordered = [rec_map[pid] for pid in fts_hits if pid in rec_map]
        q_low = query.strip().lower()
        for r in recs:
            if r.paper_id not in fts_hits:
                blob = f"{r.paper_id} {r.title} {r.title_zh} {r.authors} {r.venue} {r.doi} {r.category} {r.tags} {r.one_liner} {r.remark}".lower()
                if q_low in blob:
                    ordered.append(r)
        recs = ordered
    if category.strip():
        c_low = category.strip().lower()
        recs = [r for r in recs if r.category.lower() == c_low]
    out: list[dict[str, Any]] = []
    for r in recs[: max(1, limit)]:
        row = r.to_tsv_row()
        row["matched_snippet"] = fts_hits.get(r.paper_id, "")
        row["html_path"] = str(s_dir / "html" / f"{r.paper_id}.html")
        out.append(row)
    return out


# --- General Academic Heuristic + Optional LLM Metadata Classification ---

_GENERAL_TAXONOMY_RULES: list[tuple[str, list[str], list[str]]] = [
    (
        "AI & Machine Learning",
        ["transformer", "diffusion", "flow matching", "llm", "foundation model", "neural network", "reinforcement learning", "representation learning", "machine learning", "deep learning", "bayesian optimization"],
        ["Machine Learning"],
    ),
    (
        "Biology & Medicine",
        ["single-cell", "scrna", "transcriptom", "genome", "genomic", "protein", "clinical", "patient", "cell", "embryo", "organoid", "crispr", "immun", "oncolog", "disease", "biomarker"],
        ["Biology & Medicine"],
    ),
    (
        "Systems & Engineering",
        ["compiler", "distributed", "database", "kernel", "gpu", "hardware", "latency", "throughput", "architecture", "benchmark", "framework", "pipeline", "robotics"],
        ["Systems"],
    ),
    (
        "Methods & Theory",
        ["optimal transport", "theorem", "proof", "estimator", "convergence", "statistical", "inference", "variational", "regression", "manifold", "algorithm", "mathematical"],
        ["Methods"],
    ),
    (
        "Reviews & Surveys",
        ["survey", "review", "perspective", "roadmap", "primer", "systematic review", "meta-analysis", "overview"],
        ["Review"],
    ),
]


def infer_heuristic_metadata(
    *,
    title: str,
    title_zh: str = "",
    abstract_en: str = "",
    abstract_zh: str = "",
    topics: str = "",
    categories: tuple[str, ...] | list[str] = DEFAULT_CATEGORIES,
) -> dict[str, str]:
    """Deterministic zero-network classifier & 1-sentence distiller aligned to configured categories."""
    cat_list = list(categories) if categories else list(DEFAULT_CATEGORIES)
    fallback_cat = "General" if "General" in cat_list else cat_list[-1]
    corpus = f"{title} {title_zh} {abstract_en} {abstract_zh} {topics}".lower()

    best_cat = fallback_cat
    best_score = 0
    inferred_tags: list[str] = []

    for cat, needles, base_tags in _GENERAL_TAXONOMY_RULES:
        if cat not in cat_list:
            continue
        score = sum(3 if n in title.lower() else (1 if n in corpus else 0) for n in needles)
        if score > best_score:
            best_score = score
            best_cat = cat
            inferred_tags = list(base_tags)

    if topics:
        for t in re.split(r"[,;/|\s]+", topics):
            t = t.strip()
            if t and len(inferred_tags) < 5 and t not in inferred_tags:
                inferred_tags.append(t)

    one_liner = ""
    if abstract_zh:
        zh_clean = re.sub(r"\s+", " ", re.sub(r"^#+\s*(?:摘要|总结)\s*", "", abstract_zh)).strip()
        sents = [s.strip() for s in re.split(r"(?<=[。！？])", zh_clean) if len(s.strip()) >= 16]
        if sents:
            one_liner = sents[0][:180]
    elif abstract_en:
        en_clean = re.sub(r"\s+", " ", abstract_en).strip()
        sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+", en_clean) if len(s.strip()) >= 20]
        picked = ""
        for s in sents:
            low = s.lower()
            if any(k in low for k in ("here, we", "here we", "we present", "we introduce", "we develop", "we propose", "we demonstrate")):
                picked = s
                break
        one_liner = (picked or (sents[0] if sents else ""))[:220]

    if not one_liner:
        one_liner = title_zh or title

    return {
        "title_zh": _clean_tsv_cell(title_zh),
        "category": best_cat,
        "tags": ",".join(inferred_tags[:5]),
        "one_liner": _clean_tsv_cell(one_liner),
    }


def generate_ai_card_metadata(
    *,
    title: str,
    abstract_en: str = "",
    abstract_zh: str = "",
    venue: str = "",
    year: str = "",
    config: LitkitConfig | None = None,
) -> dict[str, str] | None:
    """Optionally synthesize concise card metadata using `litkit.llm` (returns None when offline/unconfigured)."""
    cfg = config or load_config()
    if not title.strip() or not llm_status(cfg).get("available"):
        return None
    cats = list(cfg.shelf.categories)
    snippet = (abstract_zh or abstract_en or "")[:1800]
    prompt = (
        "Given the following academic paper title and abstract, return ONLY a valid JSON object with 4 keys:\n"
        '1. "title_zh": concise Chinese title (keep established English acronyms/terms)\n'
        f'2. "category": pick exactly ONE from {json.dumps(cats, ensure_ascii=False)}\n'
        '3. "tags": 3 to 5 comma-separated short tags\n'
        '4. "one_liner": one concise sentence summarizing problem, method, and key result\n\n'
        f"Title: {title}\nVenue/Year: {venue} {year}\nAbstract: {snippet}\n"
    )
    try:
        out, _ = chat_completion(
            [
                {"role": "system", "content": "You return strictly valid JSON with no markdown fences."},
                {"role": "user", "content": prompt},
            ],
            config=cfg,
            temperature=0.1,
        )
        m = re.search(r"\{[\s\S]*\}", out)
        if not m:
            return None
        parsed = json.loads(m.group(0))
        if not isinstance(parsed, dict):
            return None
        cat = _clean_tsv_cell(parsed.get("category", ""))
        if cat not in cats:
            cat = ""
        tags_val = parsed.get("tags", "")
        if isinstance(tags_val, list):
            tags_str = ",".join(_clean_tsv_cell(x) for x in tags_val if _clean_tsv_cell(x))
        else:
            tags_str = ",".join(x.strip() for x in re.split(r"[,，;；]+", str(tags_val)) if x.strip())
        return {
            "title_zh": _clean_tsv_cell(parsed.get("title_zh", "")),
            "category": cat,
            "tags": tags_str,
            "one_liner": _clean_tsv_cell(parsed.get("one_liner", "")),
        }
    except Exception:  # noqa: BLE001
        return None


# --- Annotation Sidecar Sync & Registration ---


def sync_paper_annotations(
    paper_id: str,
    annotations: list[dict[str, Any]],
    *,
    ai_conversation_id: str | None = None,
    shelf_dir: Path | None = None,
    write_html: bool = True,
    config: LitkitConfig | None = None,
) -> dict[str, Any]:
    cfg = config or load_config()
    s_dir = ensure_shelf_layout(shelf_dir, config=cfg)
    with annotation_update(s_dir, paper_id):
        records = load_shelf_records(s_dir, config=cfg)
        rec = next((r for r in records if r.paper_id == paper_id), None)
        result = save_annotations(
            s_dir, paper_id, annotations, record=rec, render_markdown=export_review_notes_markdown,
            ai_conversation_id=ai_conversation_id, write_html=write_html,
        )
        if rec:
            save_shelf_records(records, s_dir, config=cfg)
            rebuild_fts_index(records, s_dir, config=cfg)
        return result


def load_existing_shelf_annotations(
    paper_id: str,
    *,
    shelf_dir: Path | None = None,
    legacy_html_paths: list[Path] | None = None,
    config: LitkitConfig | None = None,
) -> tuple[list[dict[str, Any]], str]:
    s_dir = ensure_shelf_layout(shelf_dir, config=config)
    return merge_annotations(s_dir, paper_id, legacy_html_paths)


def resolve_shelf_identity(
    *,
    preferred_id: str = "",
    source_path: Path | None = None,
    doi: str = "",
    title: str = "",
    first_author: str = "",
    year: str = "",
    venue: str = "",
    shelf_dir: Path | None = None,
    config: LitkitConfig | None = None,
) -> tuple[str, PaperRecord | None]:
    records = load_shelf_records(shelf_dir, config=config)
    return identify_paper(
        records, preferred_id=preferred_id, source_path=source_path, doi=doi, title=title,
        first_author=first_author, year=year, venue=venue,
    )


def register_ingested_paper(
    *,
    paper_id: str,
    title: str,
    title_zh: str = "",
    authors: str = "",
    year: str = "",
    venue: str = "",
    doi: str = "",
    abstract_en: str = "",
    abstract_zh: str = "",
    topics: str = "",
    category: str = "",
    tags: str = "",
    one_liner: str = "",
    remark: str = "",
    has_bilingual: bool = False,
    figures_count: int = 0,
    annotations: list[dict[str, Any]] | None = None,
    ai_conversation_id: str = "",
    source_pdf: str | Path | None = None,
    symlink_path: Path | None = None,
    use_ai_meta: bool = False,
    shelf_dir: Path | None = None,
    config: LitkitConfig | None = None,
    _staged_page: Path | None = None,
) -> PaperRecord:
    cfg = config or load_config()
    s_dir = ensure_shelf_layout(shelf_dir, config=cfg)
    if use_ai_meta and not one_liner:
        existing = next((r for r in load_shelf_records(s_dir) if r.paper_id == paper_id), None)
        use_ai_meta = not (existing and existing.one_liner)

    heur = infer_heuristic_metadata(
        title=title,
        title_zh=title_zh,
        abstract_en=abstract_en,
        abstract_zh=abstract_zh,
        topics=topics,
        categories=cfg.shelf.categories,
    )

    if use_ai_meta and not one_liner:
        generated = generate_ai_card_metadata(
            title=title, abstract_en=abstract_en, abstract_zh=abstract_zh,
            venue=venue, year=year, config=cfg,
        )
        heur.update({key: value for key, value in (generated or {}).items() if value})

    rec = PaperRecord(
        paper_id=paper_id, title=title, title_zh=title_zh, authors=authors, year=str(year or ""),
        venue=venue, doi=normalize_doi(doi), category=category, tags=tags, one_liner=one_liner,
        remark=remark, has_bilingual="1" if has_bilingual else "0", figures_count=str(figures_count or 0),
        source_pdf=str(Path(source_pdf).expanduser().resolve()) if source_pdf else "",
    )
    default_category = "General" if "General" in cfg.shelf.categories else cfg.shelf.categories[-1]
    with registration(
        s_dir, rec, project=discover_project_for_source(source_pdf, s_dir), symlink_path=symlink_path,
        defaults=heur, default_category=default_category, annotations=annotations,
        ai_conversation_id=ai_conversation_id, render_markdown=export_review_notes_markdown,
        staged_page=_staged_page,
    ) as records:
        save_shelf_records(records, s_dir, config=cfg)
        rebuild_fts_index(records, s_dir, config=cfg)
    return rec


def check_and_repair_shelf(shelf_dir: Path | None = None, *, config: LitkitConfig | None = None) -> dict[str, Any]:
    cfg = config or load_config()
    s_dir = ensure_shelf_layout(shelf_dir, config=cfg)
    with annotation_update(s_dir) as protect:
        records = load_shelf_records(s_dir, config=cfg)
        report = repair(s_dir, records, protect, export_review_notes_markdown)
        save_shelf_records(records, s_dir, config=cfg)
        rebuild_fts_index(records, s_dir, config=cfg)
        return report


def export_notes_for_target(
    target: str | Path,
    *,
    shelf_dir: Path | None = None,
    config: LitkitConfig | None = None,
) -> dict[str, Any]:
    """Export highlights, figure boxes, margin comments & AI Q&A from either a shelf `paper_id` or a `.html` path."""
    cfg = config or load_config()
    raw_target = str(target).strip()
    cand_path = Path(raw_target).expanduser()
    s_dir = get_shelf_dir(shelf_dir, config=cfg)
    if cand_path.is_file() and cand_path.suffix.lower() in {".html", ".htm"}:
        resolved = cand_path.resolve()
        if resolved.parent == s_dir / "html" and resolved.suffix == ".html":
            raw_target = resolved.stem
        else:
            meta, anns = extract_review_html_state(cand_path.read_text(encoding="utf-8", errors="replace"))
            md = export_review_notes_markdown(meta, anns)
            return {
                "ok": True,
                "target": str(resolved),
                "paper_id": str(meta.get("paper_id") or ""),
                "title": str(meta.get("title") or cand_path.stem),
                "notes_count": len(anns),
                "annotations": anns,
                "markdown": md,
            }

    records = load_shelf_records(s_dir, config=cfg)
    rec = next((r for r in records if r.paper_id == raw_target or r.paper_id.lower() == raw_target.lower()), None)
    pid = rec.paper_id if rec else raw_target
    html_p = s_dir / "html" / f"{pid}.html"
    json_p = s_dir / "notes" / f"{pid}.json"
    if not rec and not html_p.is_file() and not json_p.is_file():
        return {"ok": False, "error": f"Paper ID or HTML file not found: {target}"}

    anns, _ = load_existing_shelf_annotations(pid, shelf_dir=s_dir, config=cfg)
    meta: dict[str, Any] = {
        "paper_id": pid,
        "title": (rec.title if rec else pid),
        "source_path": (rec.source_pdf if rec else str(html_p)),
    }
    if html_p.is_file():
        html_meta, _ = extract_review_html_state(html_p.read_text(encoding="utf-8", errors="replace"))
        meta.update({k: v for k, v in html_meta.items() if v})
    if rec and rec.title:
        meta["title"] = rec.title
    md = export_review_notes_markdown(meta, anns)
    return {
        "ok": True,
        "target": str(html_p if html_p.is_file() else json_p),
        "paper_id": pid,
        "title": str(meta.get("title") or pid),
        "notes_count": len(anns),
        "annotations": anns,
        "markdown": md,
    }


def render_paper_guide_html(
    rec: PaperRecord,
    *,
    att_id: str = "",
    shelf_dir: Path | None = None,
    config: LitkitConfig | None = None,
) -> tuple[str, dict[str, Any]] | None:
    cfg = config or load_config()
    s_dir = ensure_shelf_layout(shelf_dir, config=cfg)
    atts = discover_paper_attachments(rec, s_dir, config=cfg)
    guide_atts = [a for a in atts if a["kind"] in {"guide", "notes"}]
    if not guide_atts:
        return None
    target = next((a for a in guide_atts if a["id"] == att_id), None) if att_id else guide_atts[0]
    if target is None:
        target = guide_atts[0]
    local_p = Path(str(target.get("_local_path") or ""))
    if not local_p.is_file():
        return None
    raw_md = local_p.read_text(encoding="utf-8", errors="replace")
    sha = hashlib.sha256(raw_md.encode("utf-8")).hexdigest()
    md_blocks = parse_markdown_blocks(raw_md)
    doc_title = f"{rec.title} · {target['label']}"
    for b in md_blocks:
        if b.kind == "heading" and b.level == 1:
            m = _HEADING_TEXT_RE.match(b.raw.strip())
            if m:
                doc_title = m.group(1).strip()
                break
    r_blocks = [
        ReviewBlock(
            index=b.index,
            kind=b.kind,
            en_html=_inline_local_images_in_html(
                render_math_safe_block_html(b.kind, b.raw, level=b.level, lang=b.lang, anchor=b.anchor),
                local_p.parent,
            ),
            raw=b.raw,
            level=b.level,
            anchor=b.anchor,
            section_title=b.section_title,
        )
        for b in md_blocks
    ]
    meta = ReviewMeta(
        paper_id=rec.paper_id,
        title=doc_title,
        subtitle=str(local_p),
        source_path=str(local_p),
        source_format="markdown",
        source_sha256=sha,
        has_bilingual=False,
        default_mode="en",
        stats_summary=f"{target['label']} · {len(md_blocks)} blocks",
        doc_role="guide",
        guide_id=target["id"],
    )
    return render_review_html(r_blocks, meta, annotations=[]), target


def _serves_shelf(port: int, directory: Path) -> bool:
    # Loopback only. A redirect must never identify a different service as this shelf.
    connection = HTTPConnection("127.0.0.1", port, timeout=0.5)
    try:
        connection.request("GET", "/api/ping")
        response = connection.getresponse()
        if response.status != 200:
            return False
        data = json.loads(response.read(1048576))
        return (isinstance(data, dict) and data.get("ok") is True and data.get("mode") == "shelf"
                and data.get("product") == "litkit" and isinstance(data.get("shelf_dir"), str)
                and Path(data["shelf_dir"]).is_absolute() and Path(data["shelf_dir"]).resolve() == directory)
    except (OSError, HTTPException, ValueError, RuntimeError):
        return False
    finally:
        connection.close()


def ensure_shelf_server(
    *,
    shelf_dir: Path | None = None,
    port: int | None = None,
    config: LitkitConfig | None = None,
) -> str:
    cfg = config or load_config()
    s_dir = ensure_shelf_layout(shelf_dir, config=cfg)
    eff_port = int(port if port is not None else cfg.shelf.port or DEFAULT_SHELF_PORT)
    s_dir = s_dir.resolve()
    bind_port = eff_port
    if bind_port and _serves_shelf(bind_port, s_dir):
        return f"http://127.0.0.1:{bind_port}"
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("127.0.0.1", bind_port))
        except OSError:
            sock.bind(("127.0.0.1", 0))
        bind_port = sock.getsockname()[1]

    package_root = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    env["LITKIT_SHELF_DIR"] = str(s_dir)
    child = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "litkit",
            "shelf",
            "--foreground",
            "--port",
            str(bind_port),
            "--shelf-dir",
            str(s_dir),
            "--no-open",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
        env=env,
        cwd=package_root,
    )
    for _ in range(30):
        if child.poll() is not None:
            raise RuntimeError(f"litkit shelf exited before startup on port {bind_port}")
        if _serves_shelf(bind_port, s_dir):
            return f"http://127.0.0.1:{bind_port}"
        time.sleep(0.06)
    child.terminate()
    try:
        child.wait(timeout=2)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()
    raise RuntimeError(f"Could not verify litkit shelf on port {bind_port}")


def _extract_referer_paper_id(referer: str) -> str:
    if not referer:
        return ""
    parsed = urllib.parse.urlparse(referer)
    path = urllib.request.url2pathname(parsed.path)
    m = re.match(r"^/(?:paper|guide)/([^/?#]+?)(?:\.html)?$", path)
    return m.group(1) if m else ""


def _enrich_paper_api_dict(
    rec: PaperRecord,
    shelf_dir: Path,
    matched_snippet: str = "",
    *,
    config: LitkitConfig | None = None,
) -> dict[str, Any]:
    d = rec.to_tsv_row()
    atts = public_attachments_for_record(rec, shelf_dir, config=config)
    guides = [a for a in atts if a["kind"] == "guide"]
    orig = next((a for a in atts if a["kind"] in {"pdf", "orig"}), None)
    d["projects_list"] = parse_projects_field(rec.projects)
    d["tags_list"] = [t.strip() for t in rec.tags.split(",") if t.strip()]
    d["matched_snippet"] = matched_snippet
    d["url"] = f"/paper/{urllib.parse.quote(rec.paper_id)}"
    d["attachments"] = atts
    d["guide_url"] = guides[0]["url"] if guides else ""
    d["pdf_url"] = orig["url"] if orig else ""
    return d


def create_shelf_http_server(
    *,
    shelf_dir: Path | None = None,
    port: int = DEFAULT_SHELF_PORT,
    config: LitkitConfig | None = None,
) -> ThreadingHTTPServer:
    """Create a configured `ThreadingHTTPServer` instance for the local paper shelf."""
    cfg = config or load_config()
    s_dir = ensure_shelf_layout(shelf_dir, config=cfg)
    if not get_fts_db_path(s_dir, config=cfg).is_file():
        rebuild_fts_index(shelf_dir=s_dir, config=cfg)
    lock = threading.Lock()

    class ShelfHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, data: dict[str, Any]) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _send_html(self, raw: bytes) -> None:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _resolve_target_paper(
            self, body: dict[str, Any] | None = None, query: dict[str, list[str]] | None = None
        ) -> tuple[str, Path | None]:
            pid = ""
            if body:
                pid = str(body.get("paper_id") or "").strip()
            if not pid and query and query.get("paper_id"):
                pid = query["paper_id"][0].strip()
            if not pid:
                pid = _extract_referer_paper_id(self.headers.get("Referer", ""))
            if not pid:
                return "", None
            hp = s_dir / "html" / f"{pid}.html"
            return pid, (hp if hp.is_file() else None)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = urllib.request.url2pathname(parsed.path)
            qs = urllib.parse.parse_qs(parsed.query)

            if path in {"/", "/index.html", "/shelf"}:
                self._send_html(_SHELF_UI_HTML.encode("utf-8"))
                return

            m_paper = re.match(r"^/paper/([^/?#]+?)(?:\.html)?$", path)
            if m_paper:
                pid = m_paper.group(1)
                hp = s_dir / "html" / f"{pid}.html"
                if not hp.is_file():
                    self.send_error(HTTPStatus.NOT_FOUND, f"Paper HTML not found: {pid}")
                    return
                self._send_html(upgrade_review_html_shell(hp.read_text(encoding="utf-8")).encode("utf-8"))
                return

            m_guide = re.match(r"^/guide/([^/?#]+?)(?:\.html)?$", path)
            if m_guide:
                pid = m_guide.group(1)
                att_id = (qs.get("att", [""])[0] or "").strip()
                rec = next((r for r in load_shelf_records(s_dir, config=cfg) if r.paper_id == pid), None)
                if not rec:
                    self.send_error(HTTPStatus.NOT_FOUND, f"Unknown paper_id: {pid}")
                    return
                rendered = render_paper_guide_html(rec, att_id=att_id, shelf_dir=s_dir, config=cfg)
                if not rendered:
                    self.send_error(HTTPStatus.NOT_FOUND, f"No guide found for: {pid}")
                    return
                self._send_html(rendered[0].encode("utf-8"))
                return

            m_file = re.match(r"^/file/([^/?#]+)/([^/?#]+)$", path)
            if m_file:
                pid, att_id = m_file.group(1), m_file.group(2)
                rec = next((r for r in load_shelf_records(s_dir, config=cfg) if r.paper_id == pid), None)
                if not rec:
                    self.send_error(HTTPStatus.NOT_FOUND, f"Unknown paper_id: {pid}")
                    return
                atts = discover_paper_attachments(rec, s_dir, config=cfg)
                att = next((a for a in atts if a["id"] == att_id and not a.get("external")), None)
                if not att or not att.get("_local_path"):
                    self.send_error(HTTPStatus.NOT_FOUND, "Attachment not found")
                    return
                fp = Path(str(att["_local_path"])).resolve()
                if not fp.is_file():
                    self.send_error(HTTPStatus.NOT_FOUND, "Attachment file missing")
                    return
                data = fp.read_bytes()
                mime = str(att.get("mime") or "application/octet-stream")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            if path == "/api/ping":
                pid, hp = self._resolve_target_paper(query=qs)
                recs = load_shelf_records(s_dir, config=cfg)
                rec = next((r for r in recs if r.paper_id == pid), None)
                st = ai_status(cfg)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "mode": "shelf",
                        "product": "litkit",
                        "shelf_dir": str(s_dir),
                        "shelf_url": "/",
                        "paper_id": pid,
                        "html_path": str(hp) if hp else "",
                        "ai_available": st["available"],
                        "ai_mode": st["mode"],
                        "ai_model": st["model"],
                        "paper_record": rec.to_tsv_row() if rec else None,
                        "attachments": public_attachments_for_record(rec, s_dir, config=cfg) if rec else [],
                        "categories": list(cfg.shelf.categories),
                    },
                )
                return

            if path == "/api/papers":
                q = (qs.get("q", [""])[0] or "").strip()
                recs = load_shelf_records(s_dir, config=cfg)
                fts_hits: dict[str, str] | None = None
                if q:
                    fts_hits = search_shelf_fts(q, s_dir, config=cfg)
                    rec_map = {r.paper_id: r for r in recs}
                    ordered = [rec_map[pid] for pid in fts_hits if pid in rec_map]
                    q_low = q.lower()
                    for r in recs:
                        if r.paper_id not in fts_hits:
                            blob = f"{r.paper_id} {r.title} {r.title_zh} {r.authors} {r.venue} {r.doi} {r.category} {r.tags} {r.one_liner} {r.remark}".lower()
                            if q_low in blob:
                                ordered.append(r)
                    recs = ordered

                items = [
                    _enrich_paper_api_dict(r, s_dir, (fts_hits or {}).get(r.paper_id, ""), config=cfg)
                    for r in recs
                ]
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "shelf_dir": str(s_dir),
                        "total": len(items),
                        "categories": list(cfg.shelf.categories),
                        "papers": items,
                    },
                )
                return

            m_notes = re.match(r"^/api/paper/([^/?#]+)/notes$", path)
            if m_notes:
                pid = m_notes.group(1)
                doi = next((r.doi for r in load_shelf_records(s_dir) if r.paper_id == pid), "")
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "paper_id": pid, "annotations": _load_notes_list_for_paper(pid, s_dir, doi)},
                )
                return

            self.send_error(HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            path = urllib.parse.urlparse(self.path).path
            length = int(self.headers.get("Content-Length", "0") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")

            if path == "/api/save":
                pid, hp = self._resolve_target_paper(body=body)
                if not pid or not hp:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Cannot resolve paper_id for /api/save"})
                    return
                anns = body.get("annotations")
                if not isinstance(anns, list):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "annotations must be list"})
                    return
                with lock:
                    res = sync_paper_annotations(pid, anns, shelf_dir=s_dir, write_html=True, config=cfg)
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/paper/update":
                pid = str(body.get("paper_id") or "").strip()
                if not pid:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "paper_id required"})
                    return
                with lock, annotation_update(s_dir):
                    recs = load_shelf_records(s_dir, config=cfg)
                    target = next((r for r in recs if r.paper_id == pid), None)
                    if not target:
                        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Unknown paper_id: {pid}"})
                        return
                    for editable in ("title_zh", "category", "tags", "one_liner", "remark", "status", "authors", "year", "venue", "doi"):
                        if editable in body and body[editable] is not None:
                            setattr(target, editable, _clean_tsv_cell(body[editable]))
                    target.updated_at = now_iso_minute()
                    save_shelf_records(recs, s_dir, config=cfg)
                    rebuild_fts_index(recs, s_dir, config=cfg)
                self._send_json(HTTPStatus.OK, {"ok": True, "paper": _enrich_paper_api_dict(target, s_dir, config=cfg)})
                return

            if path == "/api/paper/ai-meta":
                pid = str(body.get("paper_id") or "").strip()
                recs = load_shelf_records(s_dir, config=cfg)
                target = next((r for r in recs if r.paper_id == pid), None)
                if not target:
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Unknown paper_id: {pid}"})
                    return
                hp = s_dir / "html" / f"{pid}.html"
                snippet = ""
                if hp.is_file():
                    raw_h = hp.read_text(encoding="utf-8", errors="replace")
                    paras = re.findall(r"<p>([\s\S]{40,1200}?)</p>", raw_h)[:6]
                    snippet = " ".join(re.sub(r"<[^>]+>", " ", p) for p in paras)[:2000]
                gen = generate_ai_card_metadata(
                    title=target.title,
                    abstract_en=snippet,
                    venue=target.venue,
                    year=target.year,
                    config=cfg,
                )
                if not gen:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": "No LLM configured or AI metadata extraction failed."},
                    )
                    return
                with lock, annotation_update(s_dir):
                    recs = load_shelf_records(s_dir, config=cfg)
                    target = next((r for r in recs if r.paper_id == pid), None)
                    if target:
                        for k in ("title_zh", "category", "tags", "one_liner"):
                            if gen.get(k):
                                setattr(target, k, gen[k])
                        target.updated_at = now_iso_minute()
                        save_shelf_records(recs, s_dir, config=cfg)
                        rebuild_fts_index(recs, s_dir, config=cfg)
                        out_row = _enrich_paper_api_dict(target, s_dir, config=cfg)
                    else:
                        out_row = {}
                self._send_json(HTTPStatus.OK, {"ok": True, "paper": out_row})
                return

            if path == "/api/check":
                with lock:
                    report = check_and_repair_shelf(s_dir, config=cfg)
                self._send_json(HTTPStatus.OK, report)
                return

            if path == "/api/ai-ask":
                pid, hp = self._resolve_target_paper(body=body)
                if not pid or not hp:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Cannot resolve paper_id for /api/ai-ask"})
                    return
                question = str(body.get("question") or "").strip()
                if not question:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "question required"})
                    return
                with lock:
                    cur_meta, cur_anns = extract_review_html_state(hp.read_text(encoding="utf-8"))
                anchor = body.get("anchor") or {}
                model = str(body.get("model") or "").strip() or None

                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    for evt in stream_ai_interpretation(
                        question=question,
                        meta=cur_meta,
                        anchor=anchor,
                        existing_annotations=cur_anns,
                        config=cfg,
                        model=model,
                    ):
                        payload = ("data: " + json.dumps(evt, ensure_ascii=False) + "\n\n").encode("utf-8")
                        self.wfile.write(payload)
                        self.wfile.flush()
                except BrokenPipeError:
                    pass
                return

            self.send_error(HTTPStatus.NOT_FOUND)

    ThreadingHTTPServer.allow_reuse_address = True
    return ThreadingHTTPServer(("127.0.0.1", port), ShelfHandler)


def serve_paper_shelf(
    *,
    shelf_dir: Path | None = None,
    port: int | None = None,
    open_browser: bool = False,
    quiet: bool = False,
    config: LitkitConfig | None = None,
) -> int:
    cfg = config or load_config()
    eff_port = int(port if port is not None else cfg.shelf.port or DEFAULT_SHELF_PORT)
    s_dir = ensure_shelf_layout(shelf_dir, config=cfg)
    server = create_shelf_http_server(shelf_dir=s_dir, port=eff_port, config=cfg)
    actual_port = server.server_address[1]
    url = f"http://127.0.0.1:{actual_port}/"
    if not quiet:
        print(f"litkit paper shelf listening at {url} ({s_dir})")
    if open_browser:
        if sys.platform == "darwin":
            subprocess.run(["open", url], check=False)
        else:
            webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


_SHELF_UI_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>litkit · Paper Reading Shelf</title>
<style>
:root {
  --canvas: #F4F2EC; --paper: #FCFBF8; --raised: #FFFFFF; --line: rgba(28, 25, 23, .10);
  --ink: #1C1B19; --ink-2: #57534E; --ink-3: #6F695F; --accent: #1E3A5F; --accent-soft: rgba(30, 58, 95, .08);
  --sans: -apple-system, BlinkMacSystemFont, "PingFang SC", "Segoe UI", Roboto, sans-serif;
  --serif: "Source Serif 4", Georgia, serif; --mono: ui-monospace, Menlo, Consolas, monospace;
}
[data-theme="dark"] {
  --canvas: #111214; --paper: #17191C; --raised: #1E2125; --line: rgba(230, 227, 220, .10);
  --ink: #E6E3DC; --ink-2: #B3AEA4; --ink-3: #8E897F; --accent: #A3BEDF; --accent-soft: rgba(163, 190, 223, .12);
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--canvas); color: var(--ink); font: 14px/1.6 var(--sans); }
.topbar { position: sticky; top: 0; z-index: 20; display: flex; align-items: center; gap: 14px; height: 52px; padding: 0 20px; border-bottom: 1px solid var(--line); background: var(--paper); }
.brand { font-weight: 700; color: var(--accent); font-size: 16px; }
.search { flex: 1; max-width: 520px; }
.search input { width: 100%; height: 34px; padding: 0 12px; border-radius: 8px; border: 1px solid var(--line); background: var(--canvas); color: var(--ink); }
.btn { height: 32px; padding: 0 12px; border-radius: 8px; border: 1px solid var(--line); background: var(--raised); color: var(--ink); cursor: pointer; font-size: 13px; }
.btn:hover { background: var(--accent-soft); color: var(--accent); }
.layout { display: grid; grid-template-columns: 220px minmax(0, 1fr) 330px; min-height: calc(100vh - 52px); }
.sidebar { padding: 16px 12px; border-right: 1px solid var(--line); }
.nav-item { display: flex; justify-content: space-between; width: 100%; padding: 6px 10px; border: 0; border-radius: 7px; background: transparent; color: var(--ink-2); cursor: pointer; text-align: left; }
.nav-item.active, .nav-item:hover { background: var(--accent-soft); color: var(--accent); }
.stage { background: var(--paper); border-right: 1px solid var(--line); }
.p-row { padding: 16px 22px; border-bottom: 1px solid var(--line); cursor: pointer; }
.p-row:hover, .p-row.selected { background: var(--accent-soft); }
.p-title { font-family: var(--serif); font-size: 16px; font-weight: 600; color: var(--ink); text-decoration: none; }
.p-meta { font-size: 12.5px; color: var(--ink-3); margin-top: 4px; }
.p-summary { margin: 8px 0 0; font-size: 13.5px; color: var(--ink-2); }
.inspector { padding: 18px; }
.field { display: grid; gap: 4px; margin-bottom: 12px; }
.field label { font-size: 12px; color: var(--ink-3); }
.field input, .field textarea, .field select { width: 100%; padding: 7px 9px; border-radius: 7px; border: 1px solid var(--line); background: var(--raised); color: var(--ink); font: inherit; }
@media (max-width: 960px) { .layout { grid-template-columns: 1fr; } .sidebar, .inspector { display: none; } }
</style>
</head>
<body>
<header class="topbar">
  <span class="brand">litkit Shelf</span>
  <span id="shelfCount" style="font-size:12.5px;color:var(--ink-3);"></span>
  <div class="search"><input id="q" type="search" placeholder="Full-text search across titles, tags, notes..." oninput="loadPapers(this.value)"></div>
  <button class="btn" type="button" onclick="checkShelf()">Verify & Reindex</button>
  <button class="btn" type="button" onclick="toggleTheme()">Theme</button>
</header>
<div class="layout">
  <aside class="sidebar" id="sidebar"></aside>
  <main class="stage" id="paperList"></main>
  <aside class="inspector" id="inspector"><div style="color:var(--ink-3);">Select a paper to inspect or edit metadata.</div></aside>
</div>
<script>
let PAPERS = [];
let CATEGORIES = [];
let ACTIVE_CAT = '';
let SELECTED_ID = '';
const esc = (s) => String(s || '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
function toggleTheme() {
  const cur = document.documentElement.getAttribute('data-theme');
  document.documentElement.setAttribute('data-theme', cur === 'dark' ? 'light' : 'dark');
}
async function loadPapers(q) {
  const r = await fetch(q ? '/api/papers?q=' + encodeURIComponent(q) : '/api/papers');
  const d = await r.json();
  PAPERS = d.papers || [];
  CATEGORIES = d.categories || [];
  document.getElementById('shelfCount').textContent = `${PAPERS.length} papers`;
  renderSidebar();
  renderList();
}
function renderSidebar() {
  const counts = {};
  PAPERS.forEach(p => { const c = p.category || 'General'; counts[c] = (counts[c] || 0) + 1; });
  let html = `<button class="nav-item${!ACTIVE_CAT ? ' active' : ''}" onclick="ACTIVE_CAT='';renderSidebar();renderList();"><span>All Papers</span><span>${PAPERS.length}</span></button>`;
  Object.entries(counts).forEach(([c, n]) => {
    html += `<button class="nav-item${ACTIVE_CAT === c ? ' active' : ''}" onclick="ACTIVE_CAT='${esc(c)}';renderSidebar();renderList();"><span>${esc(c)}</span><span>${n}</span></button>`;
  });
  document.getElementById('sidebar').innerHTML = html;
}
function renderList() {
  const list = ACTIVE_CAT ? PAPERS.filter(p => (p.category || 'General') === ACTIVE_CAT) : PAPERS;
  if (!list.length) {
    document.getElementById('paperList').innerHTML = '<div style="padding:36px;color:var(--ink-3);">No matching papers. Run <code>litkit ingest &lt;paper.pdf&gt;</code> to add papers.</div>';
    return;
  }
  document.getElementById('paperList').innerHTML = list.map(p => `
    <div class="p-row${p.paper_id === SELECTED_ID ? ' selected' : ''}" onclick="selectPaper('${esc(p.paper_id)}')">
      <a class="p-title" href="${esc(p.url)}" onclick="event.stopPropagation()">${esc(p.title || p.paper_id)}</a>
      <div class="p-meta">${[p.authors, p.year, p.venue, p.category].filter(Boolean).map(esc).join(' · ')} · ${p.notes_count || 0} notes</div>
      ${p.one_liner ? `<p class="p-summary">${esc(p.one_liner)}</p>` : ''}
      ${p.matched_snippet ? `<div class="p-meta">Match: ${esc(p.matched_snippet)}</div>` : ''}
    </div>`).join('');
}
function selectPaper(pid) {
  SELECTED_ID = pid;
  renderList();
  const p = PAPERS.find(x => x.paper_id === pid);
  if (!p) return;
  const opts = Array.from(new Set([...CATEGORIES, p.category || 'General'])).map(c => `<option value="${esc(c)}"${c === p.category ? ' selected' : ''}>${esc(c)}</option>`).join('');
  document.getElementById('inspector').innerHTML = `
    <h3 style="margin-top:0;">${esc(p.title || p.paper_id)}</h3>
    <p><a class="btn" style="display:inline-flex;align-items:center;text-decoration:none;" href="${esc(p.url)}">Open Reader</a></p>
    <div class="field"><label>Category</label><select id="f_cat">${opts}</select></div>
    <div class="field"><label>Tags</label><input id="f_tags" value="${esc(p.tags)}"></div>
    <div class="field"><label>One-Liner</label><textarea id="f_one" rows="3">${esc(p.one_liner)}</textarea></div>
    <div class="field"><label>Remark</label><textarea id="f_rem" rows="2">${esc(p.remark)}</textarea></div>
    <button class="btn" type="button" onclick="savePaper('${esc(pid)}')">Save Metadata</button>`;
}
async function savePaper(pid) {
  await fetch('/api/paper/update', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ paper_id: pid, category: document.getElementById('f_cat').value, tags: document.getElementById('f_tags').value, one_liner: document.getElementById('f_one').value, remark: document.getElementById('f_rem').value }),
  });
  await loadPapers(document.getElementById('q').value);
}
async function checkShelf() {
  await fetch('/api/check', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
  await loadPapers(document.getElementById('q').value);
}
loadPapers('');
</script>
</body>
</html>
"""
