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
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from ..config import DEFAULT_CATEGORIES, DEFAULT_SHELF_PORT, LitkitConfig, load_config
from ..llm import chat_completion, llm_status
from .ai_bridge import ai_status, stream_ai_interpretation
from .markdown_blocks import parse_markdown_blocks
from .review_html import (
    ReviewBlock,
    ReviewMeta,
    _HEADING_TEXT_RE,
    _inline_local_images_in_html,
    export_review_notes_markdown,
    extract_review_html_state,
    render_math_safe_block_html,
    render_review_html,
    update_review_html_annotations,
    upgrade_review_html_shell,
)

INDEX_COLUMNS = [
    "paper_id",
    "title",
    "title_zh",
    "authors",
    "year",
    "venue",
    "doi",
    "category",
    "tags",
    "one_liner",
    "remark",
    "status",
    "has_bilingual",
    "figures_count",
    "notes_count",
    "projects",
    "symlinks",
    "source_pdf",
    "added_at",
    "updated_at",
]

_CJK_CHAR_RE = re.compile(r"([\u4e00-\u9fff])")
_DOI_CLEAN_RE = re.compile(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", re.I)
_BIORXIV_VER_RE = re.compile(r"(10\.(?:1101|64898)/[0-9.]+)v\d+$", re.I)
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_CATALOG_CACHE: dict[str, tuple[float, list[dict[str, str]]]] = {}


def now_iso_minute() -> str:
    return datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")


def today_str() -> str:
    return datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d")


def get_shelf_dir(explicit: str | Path | None = None, *, config: LitkitConfig | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    cfg = config or load_config()
    return cfg.shelf.dir.expanduser().resolve()


def _clean_tsv_cell(val: Any) -> str:
    if val is None:
        return ""
    return re.sub(r"[\t\r\n]+", " ", str(val)).strip()


def normalize_doi(raw: str) -> str:
    s = _clean_tsv_cell(raw)
    if not s:
        return ""
    return _DOI_CLEAN_RE.sub("", s).strip().rstrip(".,;)")


def doi_dedup_key(raw: str) -> str:
    d = normalize_doi(raw).lower()
    if not d:
        return ""
    m = _BIORXIV_VER_RE.match(d)
    return m.group(1) if m else d


def sanitize_paper_id(raw: str) -> str:
    cleaned = _SAFE_ID_RE.sub("_", raw.strip()).strip("_.")
    return cleaned[:120] or f"Paper_{int(time.time())}"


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


@dataclass
class PaperRecord:
    paper_id: str
    title: str = ""
    title_zh: str = ""
    authors: str = ""
    year: str = ""
    venue: str = ""
    doi: str = ""
    category: str = "General"
    tags: str = ""
    one_liner: str = ""
    remark: str = ""
    status: str = "unread"  # unread | reading | annotated | starred
    has_bilingual: str = "0"
    figures_count: str = "0"
    notes_count: str = "0"
    projects: str = ""
    symlinks: str = ""
    source_pdf: str = ""
    added_at: str = field(default_factory=today_str)
    updated_at: str = field(default_factory=now_iso_minute)

    def to_tsv_row(self) -> dict[str, str]:
        d = asdict(self)
        return {col: _clean_tsv_cell(d.get(col, "")) for col in INDEX_COLUMNS}

    @classmethod
    def from_tsv_row(cls, row: dict[str, str]) -> "PaperRecord":
        kwargs = {col: _clean_tsv_cell(row.get(col, "")) for col in INDEX_COLUMNS}
        if not kwargs.get("category"):
            kwargs["category"] = "General"
        if not kwargs.get("status"):
            kwargs["status"] = "annotated" if int(kwargs.get("notes_count") or "0") > 0 else "unread"
        return cls(**kwargs)


def parse_projects_field(raw: str) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for part in (raw or "").split(";"):
        part = part.strip()
        if not part:
            continue
        if ":" in part:
            name, path = part.split(":", 1)
        else:
            p = Path(part)
            name, path = p.name, str(p)
        name, path = name.strip(), path.strip()
        if path and path not in seen:
            seen.add(path)
            out.append({"name": name or Path(path).name, "path": path})
    return out


def format_projects_field(items: list[dict[str, str]]) -> str:
    seen: set[str] = set()
    parts: list[str] = []
    for it in items:
        path = str(it.get("path") or "").strip()
        if not path or path in seen:
            continue
        seen.add(path)
        name = str(it.get("name") or Path(path).name).strip()
        parts.append(f"{name}:{path}")
    return ";".join(parts)


def parse_semicolon_list(raw: str) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for p in (raw or "").split(";"):
        s = p.strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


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

    dedicated_names = {"paper.pdf", "paper.html", "draft.md", "fulltext.xml"}
    anchors: list[tuple[Path, str, bool]] = []
    seen_anchors: set[tuple[str, str]] = set()
    raw_paths: list[Path] = []
    if rec.source_pdf:
        raw_paths.append(Path(rec.source_pdf).expanduser())
    for s in parse_semicolon_list(rec.symlinks):
        raw_paths.append(Path(s).expanduser())

    for p in raw_paths:
        folder = p.parent
        if not folder.is_dir():
            continue
        is_ded = p.name in dedicated_names
        stem = p.name[:-12] if p.name.endswith(".review.html") else p.stem
        sig = (str(folder.resolve()), "" if is_ded else stem)
        if sig not in seen_anchors:
            seen_anchors.add(sig)
            anchors.append((folder.resolve(), stem, is_ded))

    # 1. Sibling guides
    for folder, stem, is_ded in anchors:
        if is_ded:
            for gname, glabel in (("card.md", "Reading Card"), ("GUIDE.md", "Reading Guide"), ("guide.md", "Reading Guide")):
                if (folder / gname).is_file():
                    add_local(folder / gname, att_id="guide_card", kind="guide", label=glabel, sublabel=gname, is_guide_view=True)
        else:
            for suffix in (".card.md", "_GUIDE.md", ".notes.md"):
                cand = folder / f"{stem}{suffix}"
                if cand.is_file():
                    add_local(cand, att_id="guide_card", kind="guide", label="Reading Guide", sublabel=cand.name, is_guide_view=True)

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
    s_dir.mkdir(parents=True, exist_ok=True)
    (s_dir / "html").mkdir(exist_ok=True)
    (s_dir / "notes").mkdir(exist_ok=True)
    (s_dir / "data").mkdir(exist_ok=True)

    readme_p = s_dir / "README.md"
    if not readme_p.is_file():
        readme_p.write_text(_SHELF_README, encoding="utf-8")

    idx_p = s_dir / "INDEX.tsv"
    if not idx_p.is_file():
        with idx_p.open("w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=INDEX_COLUMNS, delimiter="\t", lineterminator="\n")
            writer.writeheader()
    return s_dir


def load_shelf_records(shelf_dir: Path | None = None, *, config: LitkitConfig | None = None) -> list[PaperRecord]:
    s_dir = ensure_shelf_layout(shelf_dir, config=config)
    idx_p = s_dir / "INDEX.tsv"
    records: list[PaperRecord] = []
    with idx_p.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f, delimiter="\t")
        for row in reader:
            pid = _clean_tsv_cell(row.get("paper_id", ""))
            if not pid:
                continue
            records.append(PaperRecord.from_tsv_row(row))
    return records


def save_shelf_records(
    records: list[PaperRecord],
    shelf_dir: Path | None = None,
    *,
    config: LitkitConfig | None = None,
) -> None:
    s_dir = ensure_shelf_layout(shelf_dir, config=config)
    idx_p = s_dir / "INDEX.tsv"
    tmp_p = s_dir / ".INDEX.tsv.tmp"
    sorted_recs = sorted(
        records,
        key=lambda r: (0 if r.status == "starred" else 1, r.updated_at or "", r.paper_id),
    )
    starred = [r for r in sorted_recs if r.status == "starred"][::-1]
    others = [r for r in sorted_recs if r.status != "starred"][::-1]
    ordered = starred + others

    with tmp_p.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=INDEX_COLUMNS, delimiter="\t", lineterminator="\n")
        writer.writeheader()
        for rec in ordered:
            writer.writerow(rec.to_tsv_row())
    tmp_p.replace(idx_p)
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
    out_p.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return out_p


# --- CJK-Friendly SQLite FTS5 Search Engine ---


def _cjk_segment_for_fts(text: str) -> str:
    return _CJK_CHAR_RE.sub(r" \1 ", text) if text else ""


def _build_fts_match_expr(query: str) -> str:
    tokens: list[str] = []
    for chunk in query.strip().split():
        for part in re.findall(r"[\u4e00-\u9fff]+|[A-Za-z0-9_.-]+", chunk):
            if _CJK_CHAR_RE.search(part):
                tokens.append(f'"{" ".join(list(part))}"')
            else:
                clean = part.strip("._-")
                if clean:
                    tokens.append(f'"{clean}"*')
    return " AND ".join(tokens)


def get_fts_db_path(shelf_dir: Path | None = None, *, config: LitkitConfig | None = None) -> Path:
    return ensure_shelf_layout(shelf_dir, config=config) / "data" / "shelf_fts.db"


def _load_notes_list_for_paper(paper_id: str, shelf_dir: Path) -> list[dict[str, Any]]:
    sidecar = shelf_dir / "notes" / f"{paper_id}.json"
    if sidecar.is_file():
        try:
            data = json.loads(sidecar.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("annotations"), list):
                return data["annotations"]
            if isinstance(data, list):
                return data
        except Exception:  # noqa: BLE001
            pass
    html_p = shelf_dir / "html" / f"{paper_id}.html"
    if html_p.is_file():
        try:
            _, anns = extract_review_html_state(html_p.read_text(encoding="utf-8"))
            return anns
        except Exception:  # noqa: BLE001
            pass
    return []


def _flatten_annotations_for_fts(anns: list[dict[str, Any]]) -> str:
    chunks: list[str] = []
    for a in anns:
        for k in ("quote", "note"):
            v = str(a.get(k) or "").strip()
            if v:
                chunks.append(v)
        for turn in a.get("ai_thread") or []:
            if isinstance(turn, dict):
                for tk in ("q", "a"):
                    tv = str(turn.get(tk) or "").strip()
                    if tv:
                        chunks.append(tv)
    return "\n".join(chunks)


def rebuild_fts_index(
    records: list[PaperRecord] | None = None,
    shelf_dir: Path | None = None,
    *,
    config: LitkitConfig | None = None,
) -> None:
    cfg = config or load_config()
    s_dir = ensure_shelf_layout(shelf_dir, config=cfg)
    recs = records if records is not None else load_shelf_records(s_dir, config=cfg)
    db_p = get_fts_db_path(s_dir, config=cfg)
    conn = sqlite3.connect(str(db_p))
    try:
        conn.execute("DROP TABLE IF EXISTS papers_fts")
        conn.execute(
            """
            CREATE VIRTUAL TABLE papers_fts USING fts5(
                paper_id UNINDEXED,
                title_seg,
                meta_seg,
                summary_seg,
                notes_seg,
                notes_raw UNINDEXED,
                tokenize = 'unicode61'
            )
            """
        )
        rows = []
        for r in recs:
            anns = _load_notes_list_for_paper(r.paper_id, s_dir)
            notes_raw = _flatten_annotations_for_fts(anns)
            projs_names = " ".join(p["name"] for p in parse_projects_field(r.projects))
            rows.append(
                (
                    r.paper_id,
                    _cjk_segment_for_fts(f"{r.title} {r.title_zh} {r.paper_id}"),
                    _cjk_segment_for_fts(f"{r.authors} {r.year} {r.venue} {r.doi} {r.category} {r.tags} {projs_names}"),
                    _cjk_segment_for_fts(f"{r.one_liner} {r.remark}"),
                    _cjk_segment_for_fts(notes_raw),
                    notes_raw,
                )
            )
        conn.executemany(
            "INSERT INTO papers_fts (paper_id, title_seg, meta_seg, summary_seg, notes_seg, notes_raw) VALUES (?, ?, ?, ?, ?, ?)",
            rows,
        )
        conn.commit()
    finally:
        conn.close()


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
    if not db_p.is_file():
        rebuild_fts_index(shelf_dir=s_dir, config=cfg)
    expr = _build_fts_match_expr(query)
    if not expr:
        return {}

    needle_parts = [p.lower() for p in re.findall(r"[\u4e00-\u9fff]+|[A-Za-z0-9_.-]+", query)]
    hits: dict[str, str] = {}
    conn = sqlite3.connect(str(db_p))
    try:
        cur = conn.execute(
            """
            SELECT paper_id, notes_raw, bm25(papers_fts, 0.0, 5.0, 3.0, 4.0, 2.5) AS score
            FROM papers_fts
            WHERE papers_fts MATCH ?
            ORDER BY score
            """,
            (expr,),
        )
        for pid, notes_raw, _score in cur.fetchall():
            snippet = ""
            if notes_raw:
                low_notes = notes_raw.lower()
                for np in needle_parts:
                    pos = low_notes.find(np)
                    if pos != -1:
                        start = max(0, pos - 36)
                        end = min(len(notes_raw), pos + len(np) + 64)
                        snippet = (
                            ("..." if start > 0 else "")
                            + notes_raw[start:end].replace("\n", " ").strip()
                            + ("..." if end < len(notes_raw) else "")
                        )
                        break
            hits[str(pid)] = snippet
    except sqlite3.OperationalError:
        rebuild_fts_index(shelf_dir=s_dir, config=cfg)
    finally:
        conn.close()
    return hits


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
    html_p = s_dir / "html" / f"{paper_id}.html"
    json_p = s_dir / "notes" / f"{paper_id}.json"
    md_p = s_dir / "notes" / f"{paper_id}.md"

    meta: dict[str, Any] = {"title": paper_id}
    if html_p.is_file():
        cur_html = html_p.read_text(encoding="utf-8")
        meta, _ = extract_review_html_state(cur_html)
        if write_html:
            updated_html = update_review_html_annotations(cur_html, annotations, ai_conversation_id=ai_conversation_id)
            html_p.write_text(updated_html, encoding="utf-8")

    ts = now_iso_minute()
    if annotations:
        payload = {
            "paper_id": paper_id,
            "title": meta.get("title") or paper_id,
            "updated_at": ts,
            "ai_conversation_id": ai_conversation_id or meta.get("ai_conversation_id") or "",
            "annotations": annotations,
        }
        json_p.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        md_p.write_text(export_review_notes_markdown(meta, annotations), encoding="utf-8")
    else:
        if json_p.is_file():
            json_p.unlink()
        if md_p.is_file():
            md_p.unlink()

    records = load_shelf_records(s_dir, config=cfg)
    found = False
    for rec in records:
        if rec.paper_id == paper_id:
            rec.notes_count = str(len(annotations))
            rec.updated_at = ts
            if len(annotations) > 0 and rec.status == "unread":
                rec.status = "annotated"
            elif len(annotations) == 0 and rec.status == "annotated":
                rec.status = "reading"
            found = True
            break
    if found:
        save_shelf_records(records, s_dir, config=cfg)
        rebuild_fts_index(records, s_dir, config=cfg)

    return {"ok": True, "paper_id": paper_id, "saved": len(annotations), "html_path": str(html_p)}


def load_existing_shelf_annotations(
    paper_id: str,
    *,
    shelf_dir: Path | None = None,
    legacy_html_paths: list[Path] | None = None,
    config: LitkitConfig | None = None,
) -> tuple[list[dict[str, Any]], str]:
    s_dir = ensure_shelf_layout(shelf_dir, config=config)
    merged: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_sigs: set[tuple[Any, ...]] = set()
    conv_id = ""

    def absorb(anns: list[dict[str, Any]], cid: str = "") -> None:
        nonlocal conv_id
        if cid and not conv_id:
            conv_id = cid
        for a in anns:
            if not isinstance(a, dict):
                continue
            aid = str(a.get("id") or "")
            sig = (a.get("block_index"), a.get("quote"), a.get("note"), json.dumps(a.get("rect") or {}, sort_keys=True))
            if (aid and aid in seen_ids) or sig in seen_sigs:
                continue
            if aid:
                seen_ids.add(aid)
            seen_sigs.add(sig)
            merged.append(a)

    json_p = s_dir / "notes" / f"{paper_id}.json"
    if json_p.is_file():
        try:
            data = json.loads(json_p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                absorb(data.get("annotations") or [], str(data.get("ai_conversation_id") or ""))
        except Exception:  # noqa: BLE001
            pass

    shelf_html = s_dir / "html" / f"{paper_id}.html"
    if shelf_html.is_file():
        try:
            m, anns = extract_review_html_state(shelf_html.read_text(encoding="utf-8"))
            absorb(anns, str(m.get("ai_conversation_id") or ""))
        except Exception:  # noqa: BLE001
            pass

    for lp in legacy_html_paths or []:
        if lp and lp.exists() and not lp.is_symlink() and lp.is_file():
            try:
                m, anns = extract_review_html_state(lp.read_text(encoding="utf-8"))
                absorb(anns, str(m.get("ai_conversation_id") or ""))
            except Exception:  # noqa: BLE001
                pass

    return merged, conv_id


def resolve_shelf_identity(
    *,
    preferred_id: str = "",
    doi: str = "",
    title: str = "",
    first_author: str = "",
    year: str = "",
    venue: str = "",
    shelf_dir: Path | None = None,
    config: LitkitConfig | None = None,
) -> tuple[str, PaperRecord | None]:
    records = load_shelf_records(shelf_dir, config=config)
    d_key = doi_dedup_key(doi)
    if d_key:
        for r in records:
            if doi_dedup_key(r.doi) == d_key:
                return r.paper_id, r

    if preferred_id:
        clean_pref = sanitize_paper_id(preferred_id)
        for r in records:
            if r.paper_id.lower() == clean_pref.lower():
                return r.paper_id, r
        return clean_pref, None

    surname = "Paper"
    if first_author:
        parts = [x for x in re.split(r"[\s,;]+", first_author.strip()) if x]
        if parts:
            surname = re.sub(r"[^A-Za-z0-9]", "", parts[-1]) or "Paper"
    yr = re.sub(r"[^0-9]", "", year)[:4] or today_str()[:4]
    words = [
        w.capitalize()
        for w in re.findall(r"[A-Za-z0-9]{3,}", title)
        if w.lower() not in {"the", "and", "for", "with", "from", "into", "using", "via", "through"}
    ]
    short_title = "".join(words[:3])[:32] or "Study"
    ven_short = "".join(w.capitalize() for w in re.findall(r"[A-Za-z0-9]+", venue))[:14]
    cand = "_".join(x for x in (surname, yr, short_title, ven_short) if x)
    clean_cand = sanitize_paper_id(cand)
    for r in records:
        if r.paper_id.lower() == clean_cand.lower():
            return r.paper_id, r
    return clean_cand, None


def create_project_symlink(shelf_html_path: Path, link_path: Path) -> Path:
    shelf_html_path = shelf_html_path.expanduser().resolve()
    link_path = link_path.expanduser()
    if link_path.parent.exists():
        if link_path.is_symlink() or link_path.exists():
            if link_path.resolve() == shelf_html_path and link_path.is_symlink():
                return link_path
            link_path.unlink()
        link_path.symlink_to(shelf_html_path)
    return link_path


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
) -> PaperRecord:
    cfg = config or load_config()
    s_dir = ensure_shelf_layout(shelf_dir, config=cfg)
    records = load_shelf_records(s_dir, config=cfg)
    existing = next((r for r in records if r.paper_id == paper_id), None)

    heur = infer_heuristic_metadata(
        title=title,
        title_zh=title_zh,
        abstract_en=abstract_en,
        abstract_zh=abstract_zh,
        topics=topics,
        categories=cfg.shelf.categories,
    )

    need_ai = use_ai_meta and not one_liner and not (existing and existing.one_liner)
    ai_meta = (
        generate_ai_card_metadata(
            title=title,
            abstract_en=abstract_en,
            abstract_zh=abstract_zh,
            venue=venue,
            year=year,
            config=cfg,
        )
        if need_ai
        else None
    )

    def pick(explicit_val: str, existing_val: str, ai_key: str, heur_key: str) -> str:
        if explicit_val:
            return explicit_val
        if existing_val:
            return existing_val
        if ai_meta and ai_meta.get(ai_key):
            return ai_meta[ai_key]
        return heur.get(heur_key, "")

    default_cat = "General" if "General" in cfg.shelf.categories else cfg.shelf.categories[-1]
    final_title_zh = pick(title_zh, existing.title_zh if existing else "", "title_zh", "title_zh")
    final_cat = pick(
        category,
        existing.category if existing and existing.category != default_cat else "",
        "category",
        "category",
    ) or default_cat
    final_tags = pick(tags, existing.tags if existing else "", "tags", "tags")
    final_one_liner = pick(one_liner, existing.one_liner if existing else "", "one_liner", "one_liner")
    final_remark = remark or (existing.remark if existing else "")

    proj_items = parse_projects_field(existing.projects if existing else "")
    cur_proj = discover_project_for_source(source_pdf, s_dir)
    if cur_proj:
        proj_items = [cur_proj] + [p for p in proj_items if p["path"] != cur_proj["path"]]

    shelf_html_p = s_dir / "html" / f"{paper_id}.html"
    symlinks_list = parse_semicolon_list(existing.symlinks if existing else "")
    if symlink_path is not None and symlink_path.expanduser() != shelf_html_p:
        created_link = create_project_symlink(shelf_html_p, symlink_path)
        l_str = str(created_link)
        symlinks_list = [l_str] + [s for s in symlinks_list if s != l_str]
    symlinks_list = [s for s in symlinks_list if Path(s).is_symlink()]

    anns = annotations or []
    notes_cnt = len(anns)
    prev_status = existing.status if existing else "unread"
    final_status = "annotated" if (prev_status == "unread" and notes_cnt > 0) else prev_status

    ts = now_iso_minute()
    rec = PaperRecord(
        paper_id=paper_id,
        title=title or (existing.title if existing else paper_id),
        title_zh=final_title_zh,
        authors=authors or (existing.authors if existing else ""),
        year=str(year or (existing.year if existing else "")),
        venue=venue or (existing.venue if existing else ""),
        doi=normalize_doi(doi) or (existing.doi if existing else ""),
        category=final_cat,
        tags=final_tags,
        one_liner=final_one_liner,
        remark=final_remark,
        status=final_status,
        has_bilingual="1" if has_bilingual else (existing.has_bilingual if existing else "0"),
        figures_count=str(figures_count if figures_count else (existing.figures_count if existing else 0)),
        notes_count=str(notes_cnt),
        projects=format_projects_field(proj_items),
        symlinks=";".join(symlinks_list),
        source_pdf=str(Path(source_pdf).expanduser().resolve())
        if source_pdf
        else (existing.source_pdf if existing else ""),
        added_at=existing.added_at if existing and existing.added_at else today_str(),
        updated_at=ts,
    )

    if existing is not None:
        records = [rec if r.paper_id == paper_id else r for r in records]
    else:
        records.append(rec)

    save_shelf_records(records, s_dir, config=cfg)
    sync_paper_annotations(
        paper_id,
        anns,
        ai_conversation_id=ai_conversation_id or None,
        shelf_dir=s_dir,
        write_html=False,
        config=cfg,
    )
    rebuild_fts_index(records, s_dir, config=cfg)
    return rec


def check_and_repair_shelf(shelf_dir: Path | None = None, *, config: LitkitConfig | None = None) -> dict[str, Any]:
    cfg = config or load_config()
    s_dir = ensure_shelf_layout(shelf_dir, config=cfg)
    records = load_shelf_records(s_dir, config=cfg)
    missing_html: list[str] = []
    pruned_symlinks: list[str] = []
    repaired_notes = 0

    for rec in records:
        hp = s_dir / "html" / f"{rec.paper_id}.html"
        if not hp.is_file():
            missing_html.append(rec.paper_id)
        else:
            anns, cid = load_existing_shelf_annotations(rec.paper_id, shelf_dir=s_dir, config=cfg)
            if str(len(anns)) != rec.notes_count:
                rec.notes_count = str(len(anns))
                repaired_notes += 1
            json_p = s_dir / "notes" / f"{rec.paper_id}.json"
            if anns and not json_p.is_file():
                sync_paper_annotations(rec.paper_id, anns, ai_conversation_id=cid or None, shelf_dir=s_dir, write_html=False, config=cfg)
                repaired_notes += 1

        valid_links: list[str] = []
        for s in parse_semicolon_list(rec.symlinks):
            lp = Path(s)
            if lp.is_symlink() and lp.exists() and hp.is_file() and lp.resolve() == hp.resolve():
                valid_links.append(s)
            else:
                pruned_symlinks.append(s)
        rec.symlinks = ";".join(valid_links)

    save_shelf_records(records, s_dir, config=cfg)
    rebuild_fts_index(records, s_dir, config=cfg)
    return {
        "ok": len(missing_html) == 0,
        "shelf_dir": str(s_dir),
        "papers_count": len(records),
        "missing_html": missing_html,
        "pruned_symlinks": pruned_symlinks,
        "repaired_notes": repaired_notes,
    }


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
    if cand_path.is_file() and cand_path.suffix.lower() in {".html", ".htm"}:
        meta, anns = extract_review_html_state(cand_path.read_text(encoding="utf-8", errors="replace"))
        md = export_review_notes_markdown(meta, anns)
        return {
            "ok": True,
            "target": str(cand_path.resolve()),
            "paper_id": str(meta.get("paper_id") or ""),
            "title": str(meta.get("title") or cand_path.stem),
            "notes_count": len(anns),
            "annotations": anns,
            "markdown": md,
        }

    s_dir = ensure_shelf_layout(shelf_dir, config=cfg)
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


def ensure_shelf_server(
    *,
    shelf_dir: Path | None = None,
    port: int | None = None,
    config: LitkitConfig | None = None,
) -> str:
    cfg = config or load_config()
    s_dir = ensure_shelf_layout(shelf_dir, config=cfg)
    eff_port = int(port if port is not None else cfg.shelf.port or DEFAULT_SHELF_PORT)
    base_url = f"http://127.0.0.1:{eff_port}"
    try:
        with urllib.request.urlopen(f"{base_url}/api/ping", timeout=0.5) as r:
            data = json.loads(r.read().decode("utf-8"))
            if data.get("ok") and data.get("mode") == "shelf":
                return base_url
    except Exception:  # noqa: BLE001
        pass

    bind_port = eff_port
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        if sock.connect_ex(("127.0.0.1", bind_port)) == 0:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s2:
                s2.bind(("127.0.0.1", 0))
                bind_port = s2.getsockname()[1]

    env = os.environ.copy()
    env["LITKIT_SHELF_DIR"] = str(s_dir)
    subprocess.Popen(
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
    )
    actual_url = f"http://127.0.0.1:{bind_port}"
    for _ in range(30):
        time.sleep(0.06)
        try:
            with urllib.request.urlopen(f"{actual_url}/api/ping", timeout=0.35) as r:
                if r.status == 200:
                    return actual_url
        except Exception:  # noqa: BLE001
            continue
    return actual_url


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
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "paper_id": pid, "annotations": _load_notes_list_for_paper(pid, s_dir)},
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
                with lock:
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
                with lock:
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
