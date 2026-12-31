"""Portable paper identity and the shared INDEX.tsv file format."""

from __future__ import annotations

import csv
import re
import time
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any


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

_DOI_CLEAN_RE = re.compile(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", re.I)
_BIORXIV_VER_RE = re.compile(r"(10\.(?:1101|64898)/[0-9.]+)v\d+$", re.I)
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def now_iso_minute() -> str:
    return datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")


def today_str() -> str:
    return datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d")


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
            kwargs["category"] = cls.category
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


def paper_locations(record: PaperRecord) -> list[tuple[Path, str, bool]]:
    """Resolve the source and project folders, keeping a stem in multi-paper folders."""
    locations = []
    seen = set()
    for raw in [record.source_pdf, *parse_semicolon_list(record.symlinks)]:
        if not raw:
            continue
        path = Path(raw).expanduser()
        if not path.parent.is_dir():
            continue
        folder = path.parent.resolve()
        dedicated = path.name in {
            "paper.pdf", "paper.html", "draft.md", "draft.review.html",
            "fulltext.xml", "fulltext.nxml", "fulltext.md", "fulltext.review.html",
        }
        stem = path.name.removesuffix(".review.html") if path.name.endswith(".review.html") else path.stem
        key = (folder, "" if dedicated else stem)
        if key not in seen:
            locations.append((folder, stem, dedicated))
            seen.add(key)
    return locations


def local_guides(locations: list[tuple[Path, str, bool]]) -> Iterator[tuple[Path, str]]:
    """Use paper-specific guides only. Project-wide links belong to the reader UI."""
    for folder, stem, dedicated in locations:
        if dedicated:
            names = ["card.md", "GUIDE.md", "guide.md", "导读.md", "解读.md",
                     "bundle/reading_guide.md", "bundle/README.md"]
        else:
            names = [stem + suffix for suffix in (".card.md", "_GUIDE.md", "_CN.md", ".notes.md")]
        for name in names:
            path = folder / name
            if path.is_file() and path.resolve().is_relative_to(folder):
                yield path, "guide_bundle" if name.startswith("bundle/") else "guide_card"


def read_shelf_index(idx_p: Path, *, record_type: type[PaperRecord] = PaperRecord) -> list[PaperRecord]:
    records: list[PaperRecord] = []
    with idx_p.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f, delimiter="\t")
        for row in reader:
            pid = _clean_tsv_cell(row.get("paper_id", ""))
            if not pid:
                continue
            records.append(record_type.from_tsv_row(row))
    return records


def write_shelf_index(idx_p: Path, records: list[PaperRecord]) -> list[PaperRecord]:
    """Write a complete index in one replacement, with starred and recent items first."""
    by_time = sorted(records, key=lambda r: (r.updated_at or "", r.paper_id), reverse=True)
    ordered = sorted(by_time, key=lambda r: r.status != "starred")
    with NamedTemporaryFile("w", dir=idx_p.parent, encoding="utf-8", newline="", delete_on_close=False) as tmp:
        writer = csv.DictWriter(tmp, fieldnames=INDEX_COLUMNS, delimiter="\t", lineterminator="\n")
        writer.writeheader()
        writer.writerows(rec.to_tsv_row() for rec in ordered)
        tmp.close()
        Path(tmp.name).replace(idx_p)
    return ordered


def identify_paper(
    records: list[PaperRecord],
    *,
    preferred_id: str = "",
    source_path: Path | None = None,
    doi: str = "",
    title: str = "",
    first_author: str = "",
    year: str = "",
    venue: str = "",
) -> tuple[str, PaperRecord | None]:
    d_key = doi_dedup_key(doi)
    if d_key:
        for r in records:
            if doi_dedup_key(r.doi) == d_key:
                return r.paper_id, r

    if preferred_id:
        clean_pref = sanitize_paper_id(preferred_id)
        for r in records:
            if r.paper_id.lower() == clean_pref.lower():
                if d_key and r.doi:
                    break  # The DOI differs. Generate a separate ID below.
                return r.paper_id, r
        else:
            return clean_pref, None

    # Older JATS imports had no DOI and a generic ID. Reuse the annotated
    # record only for the same source and title, never for a title match alone.
    if source_path and title:
        for r in records:
            if (not d_key or not r.doi) and r.source_pdf == str(source_path) and r.title == title:
                return r.paper_id, r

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
    base_id = sanitize_paper_id(cand)
    candidate = base_id
    by_id = {r.paper_id.lower() for r in records}
    suffix = 1
    while candidate.lower() in by_id:
        suffix += 1
        candidate = f"{base_id}_{suffix}"
    return candidate, None
