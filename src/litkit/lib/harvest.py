"""Harvest OpenAlex queries, resolve seeds, and screen papers by anchor regex & abstract consistency."""

from __future__ import annotations

import csv
import datetime as dt
import difflib
import json
import re
from pathlib import Path

from . import catalog, openalex
from .catalog import LIT, Row

SEARCH = LIT / "search"
ABSTRACTS = LIT / "abstracts.jsonl"
LOG = SEARCH / "search_log.tsv"
UNRESOLVED = SEARCH / "unresolved.tsv"


def _tsv(path: Path) -> list[Row]:
    with path.open(newline="", encoding="utf-8") as fh:
        return [{k: (v or "").strip() for k, v in r.items() if k} for r in csv.DictReader(fh, delimiter="\t")]


def _append_tsv(path: Path, header: list[str], row: list[str]) -> None:
    if path.exists():
        with path.open(newline="", encoding="utf-8") as fh:
            reader = list(csv.reader(fh, delimiter="\t"))
        if reader and reader[0] != header:
            old_header = reader[0]
            upgraded = [header]
            for old_row in reader[1:]:
                rec = dict(zip(old_header, old_row))
                upgraded.append([rec.get(col, "") for col in header])
            with path.open("w", newline="", encoding="utf-8") as fh:
                csv.writer(fh, delimiter="\t", lineterminator="\n").writerows(upgraded)
    new = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh, delimiter="\t", lineterminator="\n")
        if new:
            w.writerow(header)
        w.writerow(row)


def _load_abstracts() -> dict[str, str]:
    if not ABSTRACTS.exists():
        return {}
    out = {}
    for line in ABSTRACTS.read_text(encoding="utf-8").splitlines():
        if line.strip():
            d = json.loads(line)
            out[d["openalex"]] = d["abstract"]
    return out


def _save_abstracts(abs_: dict[str, str]) -> None:
    with ABSTRACTS.open("w", encoding="utf-8") as fh:
        for oid in sorted(abs_):
            fh.write(json.dumps({"openalex": oid, "abstract": abs_[oid]}, ensure_ascii=False) + "\n")


def _add(rows: list[Row], abs_: dict[str, str], work: openalex.Work, meta: Row) -> bool:
    row = openalex.to_row(work)
    if not row["title"]:
        return False
    row.update(
        domain=meta["domain"],
        topics=meta["topic"],
        priority=meta["priority"],
        qids=meta.get("qid", ""),
        added=dt.date.today().isoformat(),
        key=meta.get("key", ""),
    )
    text = openalex.abstract(work)
    if text and row["openalex"]:
        abs_.setdefault(row["openalex"], text)
    _, added = catalog.merge(rows, row)
    return added


def harvest(only: str = "", *, refresh: bool = False) -> dict[str, int]:
    rows, abs_ = catalog.read(), _load_abstracts()
    stats = {}
    for q in _tsv(SEARCH / "queries.tsv"):
        if only and not q["qid"].startswith(only):
            continue
        try:
            works, pool_total = openalex.search_with_total(
                q["query"], int(q["n"]), q["sort"], q.get("from_year", ""), refresh=refresh
            )
            status, pool_str = "ok", str(pool_total)
        except Exception as exc:  # noqa: BLE001
            # The original exception may include a URL with credentials.
            works, status, pool_str = [], f"error:{type(exc).__name__}", ""
        new = sum(_add(rows, abs_, w, q) for w in works)
        stats[q["qid"]] = new if status == "ok" else -1
        _append_tsv(
            LOG,
            ["date", "qid", "source", "query", "pool_total", "returned", "new", "status"],
            [dt.date.today().isoformat(), q["qid"], "openalex", q["query"], pool_str, str(len(works)), str(new), status],
        )
        catalog.write(rows)
    catalog.write(rows)
    _save_abstracts(abs_)
    return stats


def _best_title_match(title: str, works: list[openalex.Work]) -> openalex.Work | None:
    target = catalog.norm_title(title)
    scored = [
        (difflib.SequenceMatcher(None, target, catalog.norm_title(w.get("display_name") or "")).ratio(), w)
        for w in works
    ]
    scored.sort(key=lambda s: (-s[0], -(s[1].get("cited_by_count") or 0)))
    return scored[0][1] if scored and scored[0][0] >= 0.9 else None


def seed() -> dict[str, int]:
    rows, abs_ = catalog.read(), _load_abstracts()
    ok = miss = 0
    unresolved = []
    for s in _tsv(SEARCH / "seeds.tsv"):
        ident = s["id"]
        if ident.startswith("title:"):
            work = _best_title_match(ident[6:], openalex.by_title(ident[6:]))
        elif ident.lower().startswith("arxiv:"):
            work = openalex.by_doi(f"10.48550/arXiv.{ident.split(':', 1)[1]}")
        else:
            work = openalex.by_doi(ident)
        if work is None:
            miss += 1
            unresolved.append([ident, s.get("note", "")])
            continue
        _add(rows, abs_, work, {**s, "qid": "seed"})
        if s.get("key"):
            row = next(r for r in rows if r["openalex"] == (work.get("id") or "").rsplit("/", 1)[-1])
            row["key"] = s["key"]
        ok += 1
    with UNRESOLVED.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh, delimiter="\t", lineterminator="\n")
        w.writerow(["id", "note"])
        w.writerows(unresolved)
    catalog.write(rows)
    _save_abstracts(abs_)
    return {"resolved": ok, "unresolved": miss}


_WORD = re.compile(r"[a-z][a-z0-9\-]{3,}")
_STOP = {
    "with", "from", "that", "this", "their", "using", "based", "into", "between", "through", "analysis",
    "study", "model", "models", "data", "new", "approach", "method", "methods", "role", "toward", "towards",
}


def abstract_mismatch(title: str, abstract: str) -> bool:
    if not abstract or not title:
        return False
    tw = set(_WORD.findall(title.lower())) - _STOP
    return bool(tw) and not (tw & set(_WORD.findall(abstract.lower())))


def screen() -> dict[str, int]:
    anchors = {q["qid"]: q.get("anchor", "") for q in _tsv(SEARCH / "queries.tsv")}
    rows, abs_ = catalog.read(), _load_abstracts()
    stats: dict[str, int] = {}
    for r in rows:
        if r["screen"] in ("keep", "drop"):
            stats[r["screen"]] = stats.get(r["screen"], 0) + 1
            continue
        abstract = abs_.get(r["openalex"], "")
        if abstract_mismatch(r["title"], abstract):
            r["screen"] = "mismatch"
            stats["mismatch"] = stats.get("mismatch", 0) + 1
            continue
        text = r["title"] + " " + abstract
        qids = [q for q in r["qids"].split(";") if q]
        ok = any(q == "seed" or not anchors.get(q) or re.search(anchors[q], text, re.I) for q in qids)
        r["screen"] = "auto_pass" if ok else "auto_fail"
        stats[r["screen"]] = stats.get(r["screen"], 0) + 1
    catalog.write(rows)
    return stats
