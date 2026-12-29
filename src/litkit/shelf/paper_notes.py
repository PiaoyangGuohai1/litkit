"""Merge shelf notes, persist reader edits, and export one paper without personal metadata."""

from __future__ import annotations

import fcntl
import json
import os
import re
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Any
from uuid import uuid4

from .paper_index import PaperRecord, doi_dedup_key, normalize_doi, now_iso_minute, read_shelf_index
from .review_state import extract_review_html_state, update_review_html_annotations


def _check_paper(meta: dict, paper_id: str, doi: str = "") -> None:
    if meta.get("paper_id") and meta["paper_id"] != paper_id:
        raise ValueError("Notes belong to a different paper")
    if doi and meta.get("doi") and doi_dedup_key(meta["doi"]) != doi_dedup_key(doi):
        raise ValueError("Notes declare a different paper DOI")


def _sidecar(path: Path, paper_id: str, doi: str = "") -> tuple[dict, list]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, list):
        return {}, data
    if not isinstance(data, dict) or not isinstance(data.get("annotations"), list):
        raise ValueError("Invalid annotation sidecar")
    _check_paper(data, paper_id, doi)
    return data, data["annotations"]


def _paths(directory: Path, paper_id: str) -> tuple[Path, Path, Path]:
    if not paper_id or paper_id in {".", ".."} or Path(paper_id).name != paper_id:
        raise ValueError("Invalid paper ID")
    html = directory / "html" / f"{paper_id}.html"
    notes = directory / "notes" / f"{paper_id}.json"
    return html, notes, notes.with_suffix(".md")


@contextmanager
def _shelf_lock(directory: Path, lock: int):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, lock)
        yield
    finally:
        os.close(fd)


@contextmanager
def annotation_update(directory: Path, paper_id: str):
    """Serialize both readers' saves and roll back replaced files on a failed edit."""
    paths = (*_paths(directory, paper_id), directory / "INDEX.tsv", directory / "INDEX.md")
    with _shelf_lock(directory, fcntl.LOCK_EX):
        # All five files are replaced, never edited in place. A hard link keeps
        # the old inode without copying or hashing large self-contained pages.
        with TemporaryDirectory(dir=directory, prefix=".notes-") as temp:
            copies = {path: Path(temp) / str(i) for i, path in enumerate(paths)}
            for path, saved in copies.items():
                if path.is_symlink() or (path.exists() and not path.is_file()):
                    raise ValueError("Expected regular shelf files")
                if path.is_file():
                    os.link(path, saved)
            try:
                yield
            except BaseException:
                for path, saved in copies.items():
                    if saved.exists():
                        os.replace(saved, path)
                    else:
                        path.unlink(missing_ok=True)
                raise


def merge_annotations(
    directory: Path, paper_id: str, legacy_html_paths: list[Path] | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Prefer the sidecar for repeated IDs. Older ID-less notes are matched by location and text."""
    html, notes, _ = _paths(directory, paper_id)
    merged: list[dict[str, Any]] = []
    seen_ids = set()
    seen_locations = set()
    conversation = ""

    def absorb(meta: dict, rows: list) -> None:
        nonlocal conversation
        conversation = conversation or str(meta.get("ai_conversation_id") or "")
        for row in rows:
            if not isinstance(row, dict):
                continue
            key = str(row["id"]) if row.get("id") is not None else ""
            location = json.dumps(
                [row.get(k) for k in ("page", "block_index", "col", "scope", "quote", "note", "rect")],
                sort_keys=True,
            )
            if (key and key in seen_ids) or (not key and location in seen_locations):
                continue
            if key:
                seen_ids.add(key)
            seen_locations.add(location)
            merged.append(row)

    current = None
    doi = ""
    if html.is_file():
        current = extract_review_html_state(html.read_text(encoding="utf-8"), strict=True)
        _check_paper(current[0], paper_id)
        doi = current[0].get("doi", "")
    if notes.is_file():
        sidecar, saved = _sidecar(notes, paper_id, doi)
        absorb(sidecar, saved)
        doi = doi or sidecar.get("doi", "")
    if current is not None:
        absorb(*current)
    for legacy in legacy_html_paths or []:
        if not legacy or legacy.is_symlink() or not legacy.is_file():
            continue
        try:
            meta, rows = extract_review_html_state(legacy.read_text(encoding="utf-8"), strict=True)
            _check_paper(meta, paper_id, doi)
        except (OSError, ValueError):
            continue
        absorb(meta, rows)
    return merged, conversation


def replace_text(path: Path, text: str) -> None:
    with NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete_on_close=False) as tmp:
        tmp.write(text)
        tmp.close()
        Path(tmp.name).replace(path)


def save_annotations(
    directory: Path,
    paper_id: str,
    annotations: list[dict],
    *,
    record: PaperRecord | None,
    render_markdown,
    ai_conversation_id: str | None,
    write_html: bool,
) -> dict[str, Any]:
    """Validate the existing paper and render all outputs before replacing any file."""
    html, notes, markdown = _paths(directory, paper_id)
    doi = record.doi if record else ""
    meta: dict[str, Any] = {"title": paper_id}
    updated = None
    if html.is_file():
        original = html.read_text(encoding="utf-8")
        meta, _ = extract_review_html_state(original, strict=True)
        _check_paper(meta, paper_id, doi)
        if write_html:
            updated = update_review_html_annotations(original, annotations, ai_conversation_id=ai_conversation_id)
    if notes.is_file():
        _sidecar(notes, paper_id, doi or meta.get("doi", ""))
    if record and record.title:
        meta["title"] = record.title
    timestamp = now_iso_minute()
    if annotations:
        payload = {
            "paper_id": paper_id,
            "title": meta.get("title") or paper_id,
            "doi": doi or meta.get("doi") or "",
            "updated_at": timestamp,
            "ai_conversation_id": ai_conversation_id or meta.get("ai_conversation_id") or "",
            "annotations": annotations,
        }
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        digest = render_markdown(meta, annotations)
        replace_text(notes, text)
        replace_text(markdown, digest)
    else:
        notes.unlink(missing_ok=True)
        markdown.unlink(missing_ok=True)
    if updated is not None:
        replace_text(html, updated)
    if record:
        record.notes_count = str(len(annotations))
        record.updated_at = timestamp
        if annotations and record.status == "unread":
            record.status = "annotated"
        elif not annotations and record.status == "annotated":
            record.status = "reading"
    return {"ok": True, "paper_id": paper_id, "saved": len(annotations), "html_path": str(html)}


def _paper_notes(target: str | Path, directory: Path) -> tuple[dict, list]:
    path = Path(target).expanduser()
    index = directory / "INDEX.tsv"
    page = path.resolve() if path.suffix.lower() in {".html", ".htm"} and path.is_file() else None
    if page and (page.parent != directory.resolve() / "html" or page.suffix != ".html" or not index.is_file()):
        # A copy can have the same ID as a different paper on this shelf.
        return extract_review_html_state(page.read_text(encoding="utf-8"), strict=True)
    if not index.is_file():
        raise ValueError("Expected a shelf paper ID or a review HTML file")
    with _shelf_lock(directory, fcntl.LOCK_SH):
        return _indexed_notes(directory, page.stem if page else str(target).strip(), page)


def _indexed_notes(directory: Path, key: str, page: Path | None) -> tuple[dict, list]:
    paper_id = key.casefold()
    records = read_shelf_index(directory / "INDEX.tsv")
    matches = [r for r in records if r.paper_id.casefold() == paper_id]
    if len(matches) != 1 or not re.fullmatch(r"[A-Za-z0-9_.-]+", matches[0].paper_id):
        raise ValueError("Expected a unique shelf paper ID or a review HTML file")
    paper = matches[0]
    # Read the saved list before the legacy reader merges/deduplicates notes from multiple files.
    html, sidecar, _ = _paths(directory, paper.paper_id)
    if page and page != html.resolve():
        raise ValueError("Selected HTML is not the registered paper")
    doi = paper.doi
    has_html = html.is_file()
    if has_html:
        meta, rows = extract_review_html_state(html.read_text(encoding="utf-8"), strict=True)
        _check_paper(meta, paper.paper_id, doi)
        doi = doi or meta.get("doi", "")
    if not page and sidecar.is_file():
        meta, rows = _sidecar(sidecar, paper.paper_id, doi)
    elif not has_html:
        raise ValueError("Missing shelf paper and notes")
    return {"paper_id": paper.paper_id, "title": paper.title, "doi": doi or meta.get("doi")}, rows


_LOCAL_PATH = re.compile(
    r"file://|(?<!\w)[a-z]:[\\/]|\\\\[^\\]+\\|(?<![\w/])/[^/\s]+/|/(?:Users|home|private|tmp)/|[\ud800-\udfff]",
    re.I,
)


def _text(value: Any) -> str:
    if not isinstance(value, str) or _LOCAL_PATH.search(value):
        raise ValueError("Expected text without local paths in evidence")
    return value


def _annotations(rows: list) -> list[dict]:
    if not isinstance(rows, list):
        raise ValueError("Expected an annotation list")
    result = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or not row.keys() & {"quote", "note", "rect"}:
            raise ValueError("Invalid annotation")
        identifier = row.get("id")
        if type(identifier) is int and 0 <= identifier < 2**63:
            key = str(identifier)
        else:
            key = _text(identifier)
        if not re.fullmatch(r"[\w.:-]{1,256}", key) or key in seen:
            raise ValueError("Invalid or duplicate annotation ID")
        seen.add(key)
        item = {"id": identifier}
        for field in ("note", "quote", "kind", "color", "col", "scope"):
            if field in row:
                item[field] = _text(row[field])
        for field in ("page", "block_index"):
            if row.get(field) is not None:
                if type(row[field]) is not int or not 0 <= row[field] < 2**31:
                    raise ValueError("Invalid annotation position")
                item[field] = row[field]
        rect = row.get("rect")
        if rect is not None:
            if not isinstance(rect, dict) or not all(
                type(rect.get(k)) in (int, float) and 0 <= rect[k] <= 1 for k in ("x", "y", "w", "h")
            ):
                raise ValueError("Invalid annotation rectangle")
            item["rect"] = {k: rect[k] for k in ("x", "y", "w", "h")}
        result.append(item)
    return result


def paper_evidence(target: str | Path, directory: Path) -> dict[str, Any]:
    """Return complete notes and locators without shelf paths, AI threads, or source files."""
    meta, rows = _paper_notes(target, directory)
    paper_id = _text(meta.get("paper_id"))
    if not re.fullmatch(r"[\w.:-]{1,256}", paper_id):
        raise ValueError("Missing or invalid paper ID")
    doi = normalize_doi(_text(meta.get("doi") or ""))
    return {
        "format": "litkit.notes/v1",
        "export_id": uuid4().hex,
        "paper_id": paper_id,
        "doi": doi if re.fullmatch(r"10\.\d{4,9}/\S+", doi) else None,
        "title": _text(meta.get("title", "")),
        "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "annotations": _annotations(rows),
    }


def write_evidence(evidence: dict, target: str | Path, directory: Path, output: str | Path) -> None:
    path = Path(output).expanduser()
    shelf = directory.resolve()
    if path.resolve() in {Path(target).expanduser().resolve(), shelf / "INDEX.tsv"} or (
        path.parent.resolve() in {shelf / "notes", shelf / "html"}
    ):
        raise ValueError("Choose an export file separate from the source and shelf records")
    path.parent.mkdir(parents=True, exist_ok=True)
    replace_text(path, json.dumps(evidence, ensure_ascii=False, indent=2) + "\n")
