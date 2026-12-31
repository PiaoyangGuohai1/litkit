"""Commit paper metadata, a rendered page and project links as one shelf update."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from .paper_index import (
    PaperRecord, doi_dedup_key, format_projects_field, parse_projects_field,
    parse_semicolon_list, read_shelf_index, write_shelf_index,
)
from .paper_notes import _check_paper, _paths, _shelf_lock, annotation_update, merge_annotations, save_annotations
from .review_state import extract_review_html_state


def ensure_layout(directory: Path, readme: str) -> Path:
    for name in ("html", "notes", "data"):
        (directory / name).mkdir(parents=True, exist_ok=True)
    info, index = directory / "README.md", directory / "INDEX.tsv"
    if not info.is_file() or not index.is_file():
        with _shelf_lock(directory, fcntl.LOCK_EX):
            if not info.is_file():
                info.write_text(readme, encoding="utf-8")
            if not index.is_file():
                write_shelf_index(index, [])
    return directory


@contextmanager
def _project_link(html: Path, link: Path | None, paper: PaperRecord):
    if not link or not link.parent.is_dir() or link == html:
        yield
        return
    links = [str(link), *parse_semicolon_list(paper.symlinks)]
    paper.symlinks = ";".join(dict.fromkeys(links))
    if link.is_symlink() and link.resolve() == html:
        yield
        return
    if link.exists() and not link.is_symlink():
        if not link.is_file():
            raise ValueError("Expected a project review page")
        meta, _ = extract_review_html_state(link.read_text(encoding="utf-8"), strict=True)
        _check_paper(meta, paper.paper_id, paper.doi)
        if not (meta.get("paper_id") or (meta.get("doi") and paper.doi)
                or (paper.source_pdf and meta.get("source_path") == paper.source_pdf)):
            raise ValueError("Unidentified project review page")

    with TemporaryDirectory(dir=link.parent, prefix=".paper-") as temp:
        previous = Path(temp) / "previous"
        pending = Path(temp) / "pending"
        if link.is_symlink():
            previous.symlink_to(os.readlink(link))
        elif link.exists():
            os.link(link, previous)
        pending.symlink_to(html)
        pending.replace(link)
        try:
            yield
        except BaseException:
            if previous.is_symlink() or previous.exists():
                previous.replace(link)
            else:
                link.unlink(missing_ok=True)
            raise


def _merge_record(paper: PaperRecord, records: list[PaperRecord], project, defaults, default_category) -> None:
    key = doi_dedup_key(paper.doi)
    existing = None
    for old in records:
        if old.paper_id.casefold() == paper.paper_id.casefold():
            if existing or old.paper_id != paper.paper_id:
                raise ValueError("Expected a unique paper ID")
            if key and old.doi and key != doi_dedup_key(old.doi):
                raise ValueError("Paper ID already has a different DOI")
            existing = old
        elif key and doi_dedup_key(old.doi) == key:
            raise ValueError("DOI already registered under another paper ID")
    if existing:
        for field in ("title", "title_zh", "authors", "year", "venue", "doi", "tags", "one_liner", "remark", "source_pdf"):
            if not getattr(paper, field):
                setattr(paper, field, getattr(existing, field))
        if not paper.category and existing.category != default_category:
            paper.category = existing.category
        if paper.has_bilingual == "0":
            paper.has_bilingual = existing.has_bilingual
        if paper.figures_count == "0":
            paper.figures_count = existing.figures_count
        paper.added_at = existing.added_at or paper.added_at
        paper.status = existing.status
        paper.projects = existing.projects
        paper.symlinks = ";".join(s for s in parse_semicolon_list(existing.symlinks) if Path(s).is_symlink())
        records.remove(existing)
    paper.title = paper.title or paper.paper_id
    for field in ("title_zh", "category", "tags", "one_liner"):
        if not getattr(paper, field):
            setattr(paper, field, defaults.get(field) or "")
    paper.category = paper.category or default_category
    if project:
        paper.projects = format_projects_field([project, *parse_projects_field(paper.projects)])
    records.append(paper)


@contextmanager
def registration(
    directory: Path, paper: PaperRecord, *, project, symlink_path: Path | None,
    defaults, default_category: str, annotations: list[dict] | None,
    ai_conversation_id: str, render_markdown, staged_page: Path | None = None,
):
    """Refresh the index inside the update lock, after slow parsing and translation."""
    link = symlink_path.expanduser() if symlink_path else None
    html = directory / "html" / f"{paper.paper_id}.html"
    with annotation_update(directory, paper.paper_id):
        records = read_shelf_index(directory / "INDEX.tsv", record_type=type(paper))
        _merge_record(paper, records, project, defaults, default_category)
        if annotations is None or staged_page:
            saved, conversation = merge_annotations(directory, paper.paper_id, [link] if link else [], doi=paper.doi)
            if staged_page and (saved != annotations or conversation != ai_conversation_id):
                raise ValueError("Annotations changed during ingestion. Retry with the latest notes.")
            annotations = saved
            ai_conversation_id = ai_conversation_id or conversation
        if staged_page:
            staged_page.replace(html)
        save_annotations(
            directory, paper.paper_id, annotations, record=paper, render_markdown=render_markdown,
            ai_conversation_id=ai_conversation_id or None, write_html=not staged_page,
        )
        with _project_link(html, link, paper):
            yield records


def repair(directory: Path, records: list[PaperRecord], protect, render_markdown) -> dict:
    """Repair missing sidecars in one batch. The caller publishes the indexes once."""
    missing = []
    pruned = []
    repaired = 0
    for paper in records:
        html, notes, markdown = _paths(directory, paper.paper_id)
        if not html.is_file():
            missing.append(paper.paper_id)
        else:
            rows, conversation = merge_annotations(directory, paper.paper_id, doi=paper.doi)
            if str(len(rows)) != paper.notes_count:
                paper.notes_count = str(len(rows))
                repaired += 1
            if rows and not notes.is_file():
                protect(notes, markdown)
                save_annotations(
                    directory, paper.paper_id, rows, record=paper, render_markdown=render_markdown,
                    ai_conversation_id=conversation or None, write_html=False,
                )
                repaired += 1
        valid = []
        for path in parse_semicolon_list(paper.symlinks):
            link = Path(path)
            if link.is_symlink() and html.is_file() and link.resolve() == html.resolve():
                valid.append(path)
            else:
                pruned.append(path)
        paper.symlinks = ";".join(valid)
    return {
        "ok": not missing, "shelf_dir": str(directory), "papers_count": len(records),
        "missing_html": missing, "pruned_symlinks": pruned, "repaired_notes": repaired,
    }
