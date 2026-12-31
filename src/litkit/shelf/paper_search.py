"""The two shelf readers share one derived SQLite index."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import closing
import fcntl
from pathlib import Path
import re
import sqlite3
from typing import Any

from .paper_index import PaperRecord, local_guides, paper_locations, parse_projects_field, read_shelf_index
from .paper_notes import _check_paper, _paths, _shelf_lock, _sidecar
from .review_state import extract_review_html_state


_CJK = re.compile(r"([\u4e00-\u9fff])")
_PARTS = re.compile(r"[\u4e00-\u9fff]+|[A-Za-z0-9_.-]+")
_INDEX_VERSION = 1  # Older readers indexed different text in the same file.


def load_notes(paper_id: str, directory: Path, doi: str = "") -> list[dict[str, Any]]:
    """Skip unreadable or mismatched notes without dropping the paper from search."""
    try:
        html, sidecar, _ = _paths(directory, paper_id)
        if sidecar.is_file():
            _, rows = _sidecar(sidecar, paper_id, doi)
        elif html.is_file():
            meta, rows = extract_review_html_state(html.read_text(encoding="utf-8"), strict=True)
            _check_paper(meta, paper_id, doi)
        else:
            return []
    except (OSError, ValueError):
        return []
    return [note for note in rows if isinstance(note, dict)]


def _note_text(record: PaperRecord, directory: Path) -> str:
    chunks = []
    for note in load_notes(record.paper_id, directory, record.doi):
        chunks.extend([note.get("quote"), note.get("note")])
        thread = note.get("ai_thread")
        if isinstance(thread, list):
            for turn in thread:
                if isinstance(turn, dict):
                    chunks.extend([turn.get("q"), turn.get("a")])
    for path, _ in local_guides(paper_locations(record)):
        try:
            with path.open(encoding="utf-8", errors="replace") as guide:
                text = guide.read(20_000)
        except OSError:
            continue
        if text.strip():
            chunks.append(text)
            break
    return "\n".join(str(part).strip() for part in chunks if part)


def _index_row(record: PaperRecord, directory: Path) -> tuple[str, ...]:
    projects = " ".join(p["name"] for p in parse_projects_field(record.projects))
    notes = _note_text(record, directory)
    fields = (
        f"{record.title} {record.title_zh} {record.paper_id}",
        f"{record.authors} {record.year} {record.venue} {record.doi} {record.category} {record.tags} {projects}",
        f"{record.one_liner} {record.remark}",
        notes,
    )
    return (record.paper_id, *(_CJK.sub(r" \1 ", field) for field in fields), notes)


def rebuild(db: Path, records: list[PaperRecord] | None, record_type: type[PaperRecord]) -> None:
    directory = db.parent.parent
    if records is None:
        # A reader opening a missing or old cache must not publish a stale pre-edit index.
        with _shelf_lock(directory, fcntl.LOCK_EX):
            current = read_shelf_index(directory / "INDEX.tsv", record_type=record_type)
            _write_index(db, current)
    else:
        _write_index(db, records)


def _write_index(db: Path, records: list[PaperRecord]) -> None:
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DROP TABLE IF EXISTS papers_fts")
        conn.execute("""
            CREATE VIRTUAL TABLE papers_fts USING fts5(
                paper_id UNINDEXED, title_seg, meta_seg, summary_seg, notes_seg, notes_raw UNINDEXED
            )
        """)
        conn.executemany("INSERT INTO papers_fts VALUES (?, ?, ?, ?, ?, ?)",
                         (_index_row(record, db.parent.parent) for record in records))
        conn.execute(f"PRAGMA user_version = {_INDEX_VERSION}")


def _snippet(notes: str, parts: list[str], ellipsis: str) -> str:
    lower = notes.lower()
    for part in parts:
        pos = lower.find(part.lower())
        if pos != -1:
            start = max(0, pos - 36)
            end = min(len(notes), pos + len(part) + 64)
            excerpt = notes[start:end].replace("\n", " ").strip()
            return (ellipsis if start else "") + excerpt + (ellipsis if end < len(notes) else "")
    return ""


def search(db: Path, query: str, refresh: Callable[[], None], *, ellipsis: str = "...") -> dict[str, str]:
    parts = [part.strip("._-") for part in _PARTS.findall(query) if part.strip("._-")]
    if not parts:
        return {}
    tokens = [f'"{" ".join(part)}"' if _CJK.search(part) else f'"{part}"*' for part in parts]
    with closing(sqlite3.connect(db)) as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version != _INDEX_VERSION or not conn.execute("PRAGMA table_info(papers_fts)").fetchone():
            refresh()
        hits = conn.execute("""
            SELECT paper_id, notes_raw FROM papers_fts
            WHERE papers_fts MATCH ?
            ORDER BY bm25(papers_fts, 0.0, 5.0, 3.0, 4.0, 2.5), paper_id
        """, (" AND ".join(tokens),))
        return {key: _snippet(notes, parts, ellipsis) for key, notes in hits}
