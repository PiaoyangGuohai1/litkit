"""文献总表 literature/catalog.tsv 的读写、合并和命名。只用标准库。"""

from __future__ import annotations

import contextlib
import csv
import fcntl
import re
import sys
import unicodedata
from pathlib import Path

Row = dict[str, str]

# 文献库根目录（里面有 catalog.tsv、search/、papers/）。由 cli 按 --lib / $LITKIT_LIB / 当前目录向上找定下来，
# 再用 paths.configure() 一次性改写各模块的路径常量。这里的默认值只在没配置时兜底。
LIT = Path.cwd() / "literature"
CATALOG = LIT / "catalog.tsv"

COLUMNS = [
    "key", "title", "first_author", "authors", "year", "venue", "type",
    "doi", "arxiv", "pmid", "pmcid", "openalex",
    "domain", "topics", "priority", "screen", "cited_by", "oa_status", "oa_pdf_url",
    "pdf", "xml", "md", "bundle", "supp", "figures", "code", "data",
    "fetch_status", "qids", "added", "note",
]
PRIORITY_ORDER = {"A": 0, "B": 1, "C": 2}

# 期刊简称；没有的取期刊名首字母缩写，见 venue_abbr()
VENUE_ABBR = {
    "nature": "Nature", "science": "Science", "cell": "Cell",
    "nature biotechnology": "NatBiotech", "nature methods": "NatMethods",
    "nature communications": "NatCommun", "nature genetics": "NatGenet",
    "nature machine intelligence": "NatMachIntell", "nature physics": "NatPhys",
    "nature computational science": "NatComputSci", "nature reviews genetics": "NatRevGenet",
    "nature cell biology": "NatCellBiol", "nature astronomy": "NatAstron",
    "cell systems": "CellSyst", "cell reports": "CellRep", "molecular cell": "MolCell",
    "cell stem cell": "CellStemCell", "developmental cell": "DevCell",
    "genome biology": "GenomeBiol", "genome research": "GenomeRes",
    "bioinformatics": "Bioinformatics", "nucleic acids research": "NAR",
    "briefings in bioinformatics": "BriefBioinform",
    "plos computational biology": "PLoSCompBiol", "molecular systems biology": "MolSystBiol",
    "proceedings of the national academy of sciences": "PNAS",
    "science advances": "SciAdv", "elife": "eLife", "development": "Development",
    "communications biology": "CommsBio", "physical review letters": "PRL",
    "physical review e": "PRE", "physical review x": "PRX", "reviews of modern physics": "RMP",
    "journal of computational physics": "JCompPhys", "journal of fluid mechanics": "JFM",
    "the astrophysical journal": "ApJ", "astronomy and astrophysics": "AandA",
    "monthly notices of the royal astronomical society": "MNRAS",
    "journal of chemical physics": "JChemPhys", "the journal of chemical physics": "JChemPhys",
    "journal of chemical theory and computation": "JCTC",
    "biorxiv": "bioRxiv", "arxiv": "arXiv", "arxiv (cornell university)": "arXiv",
    "medrxiv": "medRxiv", "research square": "ResearchSquare", "pubmed": "PubMed",
    "cell reports methods": "CellRepMethods", "cell genomics": "CellGenom",
    "nature reviews physics": "NatRevPhys", "physical review research": "PRResearch",
    "neural information processing systems": "NeurIPS",
    "international conference on machine learning": "ICML",
    "international conference on learning representations": "ICLR",
}
STOP = {"a", "an", "the", "of", "for", "in", "on", "and", "to", "with", "by", "from",
        "via", "using", "at", "into", "is", "are", "towards", "toward", "single", "cell", "cells"}


def ascii_fold(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()


def norm_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", ascii_fold(title or "").lower()).strip()


def venue_abbr(venue: str, typ: str = "") -> str:
    low = (venue or "").strip().lower()
    low = re.sub(r"\s*\(.*?\)\s*", " ", low).strip()  # 'bioRxiv (Cold Spring Harbor Laboratory)'
    for cand in (low, low.removeprefix("the ")):
        if cand in VENUE_ABBR:
            return VENUE_ABBR[cand]
    for pre in ("biorxiv", "arxiv", "medrxiv", "research square", "ssrn", "chemrxiv"):
        if low.startswith(pre):
            return {"research square": "ResearchSquare", "ssrn": "SSRN", "chemrxiv": "ChemRxiv"}.get(pre, VENUE_ABBR.get(pre, pre))
    words: list[str] = [w for w in re.findall(r"[A-Za-z]+", ascii_fold(low)) if w not in STOP]
    if not words:
        return "Preprint" if typ == "preprint" else "NA"
    return "".join(w[:4].capitalize() for w in words[:3])


PARTICLES = {"la", "le", "de", "di", "da", "del", "van", "von", "der", "den", "du", "dos", "das"}


def surname(display_name: str) -> str:
    """末词为姓；带 la / van 等前缀的连上（La Manno → LaManno），连字符各段首字母大写。"""
    parts = re.findall(r"[A-Za-z][A-Za-z'\-]*", ascii_fold(display_name or ""))
    if not parts:
        return "Anon"
    name = [parts[-1]]
    for p in reversed(parts[:-1]):
        if p.lower() in PARTICLES:
            name.insert(0, p)
        else:
            break
    joined = "".join(seg.capitalize() for n in name for seg in n.split("-"))
    return re.sub(r"[^A-Za-z]", "", joined)


def short_title(title: str) -> str:
    """书名号前的方法名（如 'CellRank: ...' → CellRank），否则取 3 个实词。"""
    t = ascii_fold(title or "")
    head = re.split(r"[:：]", t, maxsplit=1)[0].strip()
    if ":" in t and 1 <= len(head.split()) <= 2 and len(head) <= 20:
        return re.sub(r"[^A-Za-z0-9\-]", "", head.replace(" ", "-")) or "Untitled"
    words: list[str] = [w for w in re.findall(r"[A-Za-z0-9]+", t) if w.lower() not in STOP]
    return "".join(w[:1].upper() + w[1:] for w in words[:3]) or "Untitled"


def make_key(row: Row, taken: set[str]) -> str:
    base = "_".join([surname(row.get("first_author", "")), str(row.get("year") or "NA"),
                     short_title(row.get("title", "")), venue_abbr(row.get("venue", ""), row.get("type", ""))])
    key, i = base, 0
    while key in taken:
        i += 1
        key = f"{base}{chr(ord('a') + i)}"
    return key


@contextlib.contextmanager
def locked(wait: bool = True):
    """写操作持有排他锁，防止并发覆盖。wait=False 时拿不到锁就退出。
    flock 随进程退出自动释放，崩溃不会留死锁。"""
    lock = CATALOG.with_name("catalog.lock")
    with lock.open("a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if not wait:
                raise SystemExit(f"另一个 litkit 进程正在改 {CATALOG}，等它结束再跑")
            print(f"另一个 litkit 进程正在改 {CATALOG.name}，等它结束…", file=sys.stderr, flush=True)
            fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def read(path: Path | None = None) -> list[Row]:
    path = path or CATALOG
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as fh:
        return [{c: r.get(c) or "" for c in COLUMNS} for r in csv.DictReader(fh, delimiter="\t")]


def write(rows: list[Row], path: Path | None = None) -> None:
    path = path or CATALOG
    rows = sorted(rows, key=lambda r: (PRIORITY_ORDER.get(r["priority"], 9), r["domain"],
                                       -int(r["year"] or 0), r["key"]))
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, COLUMNS, delimiter="\t", lineterminator="\n", extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({c: str(r.get(c, "")).replace("\t", " ").replace("\n", " ") for c in COLUMNS})
    tmp.replace(path)


def union(a: str, b: str) -> str:
    items = [x for x in (a.split(";") + b.split(";")) if x]
    return ";".join(dict.fromkeys(items))


def merge(rows: list[Row], new: Row) -> tuple[list[Row], bool]:
    """按 openalex / doi / 规范化标题去重。已有的 key 永不改。返回 (rows, 是否新增)。"""
    nt = norm_title(new["title"])
    for r in rows:
        same = ((new["openalex"] and r["openalex"] == new["openalex"])
                or (new["doi"] and r["doi"].lower() == new["doi"].lower())
                or (len(nt) > 25 and norm_title(r["title"]) == nt))
        if not same:
            continue
        for f in ("topics", "qids"):
            r[f] = union(r[f], new[f])
        if PRIORITY_ORDER.get(new["priority"], 9) < PRIORITY_ORDER.get(r["priority"], 9):
            r["priority"], r["domain"] = new["priority"], new["domain"]
        # 预印本和正式版合并时，题录换成正式版，key 不动
        if r["type"] == "preprint" and new["type"] not in ("preprint", ""):
            for f in ("venue", "type", "doi", "year", "openalex", "pmid", "pmcid"):
                r[f] = new[f] or r[f]
        for f in COLUMNS:
            if not r[f] and new.get(f):
                r[f] = new[f]
        r["cited_by"] = str(max(int(r["cited_by"] or 0), int(new["cited_by"] or 0)))
        return rows, False
    row = {c: new.get(c, "") for c in COLUMNS}
    row["key"] = new.get("key") or make_key(row, {r["key"] for r in rows})
    rows.append(row)
    return rows, True
