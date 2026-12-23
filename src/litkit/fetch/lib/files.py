"""File layer for project literature libraries (`papers/<key>/paper.pdf`, `fulltext.xml`, `draft.md`, `supp/`)."""

from __future__ import annotations

import csv
import json
import re
import subprocess
import tempfile
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from ...search import http, openalex as oa_client, pubmed
from .. import supplements
from . import catalog, salvage
from .catalog import LIT, Row

PAPERS = LIT / "papers"
RESOURCES = LIT / "resources.tsv"
MANUAL = LIT / "manual_download.tsv"
SUPP_INDEX = LIT / "supplements.tsv"
SUPP_DOI_PREFIXES = ("10.1038/", "10.1007/", "10.1186/", "10.1016/", "10.5281/zenodo.")
SUPP_MAX_BYTES = 200 * 1024 * 1024
MIN_TEXT = 200


def pdir(key: str) -> Path:
    return PAPERS / key


def pdf_of(key: str) -> Path:
    return PAPERS / key / "paper.pdf"


def md_of(key: str) -> Path:
    return PAPERS / key / "draft.md"


def xml_of(key: str) -> Path:
    return PAPERS / key / "fulltext.xml"


def _nonempty(d: Path) -> bool:
    return d.is_dir() and any(d.iterdir())


def pdf_complete(data: bytes) -> bool:
    return data.startswith(b"%PDF-") and b"%%EOF" in data[-2048:]


def pdf_has_text(path: Path) -> bool:
    try:
        out = subprocess.run(["pdftotext", "-l", "2", str(path), "-"], capture_output=True, text=True, timeout=60)
        if len("".join(out.stdout.split())) >= MIN_TEXT:
            return True
        imgs = subprocess.run(["pdfimages", "-l", "2", "-list", str(path)], capture_output=True, text=True, timeout=60)
        return len(imgs.stdout.strip().splitlines()) > 2
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return True


def _first_pages_text(path: Path) -> str:
    try:
        return subprocess.run(["pdftotext", "-l", "2", str(path), "-"], capture_output=True, text=True, timeout=60).stdout
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return ""


def _first_page_text(path: Path) -> str:
    try:
        return subprocess.run(["pdftotext", "-l", "1", str(path), "-"], capture_output=True, text=True, timeout=60).stdout
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return ""


def _save_pdf(data: bytes, dest: Path, title: str = "", author: str = "") -> str:
    tmp = dest.with_suffix(".part")
    tmp.write_bytes(data)
    if not pdf_has_text(tmp):
        tmp.unlink()
        return "no_text"
    if title and not salvage.title_match(title, _first_pages_text(tmp)):
        tmp.unlink()
        return "title_mismatch"
    if author and not salvage.author_on_page(author, _first_page_text(tmp)):
        tmp.unlink()
        return "author_mismatch"
    tmp.replace(dest)
    return "ok"


def _fetch_one(r: Row) -> str:
    dest = pdf_of(r["key"])
    dest.parent.mkdir(parents=True, exist_ok=True)
    status = "no_id"
    ident = r["doi"] or r["pmid"]
    if ident:
        with tempfile.TemporaryDirectory() as tmp:
            try:
                res = oa_client.oa_fetch([ident], outdir=tmp, download_pdf=True)
            except Exception as exc:  # noqa: BLE001
                return f"error:{type(exc).__name__}"
            rec = (res.get("records") or [{}])[0]
            path = rec.get("pdf_path")
            if path and Path(path).exists():
                status = _save_pdf(Path(path).read_bytes(), dest)
                if status == "ok":
                    return f"ok:{rec.get('pdf_via') or ''}"
            else:
                status = str(rec.get("pdf_error") or rec.get("pdf_status") or res.get("status") or "not_available")
    direct = []
    if r["arxiv"]:
        direct.append(f"https://arxiv.org/pdf/{r['arxiv']}")
    if r["doi"].startswith(("10.1101/", "10.64898/")):
        direct.append(f"https://www.biorxiv.org/content/{r['doi']}v1.full.pdf")
        direct.append(f"https://www.biorxiv.org/content/{r['doi']}.full.pdf")
    for url in direct:
        data = salvage.download(url)
        if data is not None:
            s2 = _save_pdf(data, dest)
            if s2 == "ok":
                return "ok:direct"
            status = s2
    for channel, url, preprint in salvage.candidates(r):
        data = salvage.download(url)
        if data is None:
            continue
        s3 = _save_pdf(data, dest, title=r["title"], author=r["first_author"])
        if s3 == "ok":
            return f"ok:{channel}" + (":preprint" if preprint else "")
        status = s3
    return status


def read_keys(path: str | None) -> set[str] | None:
    if not path:
        return None
    text = Path(path).read_text(encoding="utf-8")
    return {line.split("#", 1)[0].strip() for line in text.splitlines()} - {""}


def fetch(
    priority: str = "A",
    domain: str = "",
    limit: int | None = None,
    retry: bool = False,
    workers: int = 4,
    keys: set[str] | None = None,
) -> dict[str, int]:
    if limit is None and keys is None:
        limit = 50
    rows = catalog.read()
    stats: dict[str, int] = {}
    if keys is not None:
        unknown = keys - {r["key"] for r in rows}
        if unknown:
            raise SystemExit(f"Unknown keys in catalog: {sorted(unknown)[:10]}")
        todo = [
            r
            for r in rows
            if r["key"] in keys and not pdf_of(r["key"]).exists() and (retry or not r["fetch_status"])
        ]
    else:
        todo = [
            r
            for r in rows
            if r["priority"] in priority
            and (not domain or r["domain"] == domain)
            and r["screen"] in ("", "auto_pass", "keep")
            and not pdf_of(r["key"]).exists()
            and (retry or not r["fetch_status"])
        ]
    todo.sort(key=lambda r: (xml_of(r["key"]).exists(), r["qids"].split(";")[0] != "seed", -int(r["cited_by"] or 0)))
    batch = todo if limit is None else todo[:limit]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_fetch_one, r): r for r in batch}
        for fut in as_completed(futures):
            r = futures[fut]
            try:
                status = fut.result()
            except Exception as exc:  # noqa: BLE001
                status = f"error:{type(exc).__name__}"
            r["fetch_status"] = status
            head = status.split(":")[0]
            stats[head] = stats.get(head, 0) + 1
            catalog.write(rows)
    sync(rows)
    if len(todo) > len(batch):
        stats["remaining"] = len(todo) - len(batch)
    return stats


PATTERNS = {
    "github": r"https?://(?:www\.)?github\.com/[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+",
    "gitlab": r"https?://(?:www\.)?gitlab\.com/[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+",
    "zenodo": r"(?:10\.5281/zenodo\.\d+|zenodo\.org/records?/\d+)",
    "figshare": r"(?:10\.6084/m9\.figshare\.\d+|figshare\.com/[^\s)\]]+)",
    "geo": r"\bGSE\d{4,7}\b",
    "sra": r"\b(?:SRP|PRJNA)\d{5,9}\b",
    "arrayexpress": r"\bE-MTAB-\d{3,6}\b",
    "pypi": r"pypi\.org/project/[A-Za-z0-9_.\-]+",
}


def resources() -> int:
    out: list[list[str]] = []
    for md in sorted(PAPERS.glob("*/draft.md")):
        text = md.read_text(encoding="utf-8", errors="ignore")
        seen = set()
        for kind, pat in PATTERNS.items():
            for m in re.finditer(pat, text):
                val = m.group(0).rstrip(".,;)")
                if (kind, val.lower()) in seen:
                    continue
                seen.add((kind, val.lower()))
                ctx = re.sub(r"\s+", " ", text[max(0, m.start() - 80) : m.end() + 40])
                out.append([md.parent.name, kind, val, ctx, "draft_md"])
    with RESOURCES.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh, delimiter="\t", lineterminator="\n")
        w.writerow(["key", "kind", "value", "context", "source"])
        w.writerows(out)
    sync()
    return len(out)


def sync(rows: list[Row] | None = None) -> None:
    rows = rows if rows is not None else catalog.read()
    res: dict[str, dict[str, set[str]]] = {}
    if RESOURCES.exists():
        with RESOURCES.open(newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh, delimiter="\t"):
                slot = "code" if r["kind"] in ("github", "gitlab", "pypi") else "data"
                res.setdefault(r["key"], {"code": set(), "data": set()})[slot].add(r["value"])
    for r in rows:
        k = r["key"]
        d = pdir(k)
        r["pdf"] = "y" if pdf_of(k).exists() else ""
        r["md"] = "y" if md_of(k).exists() else ""
        r["xml"] = "y" if xml_of(k).exists() else ""
        r["bundle"] = "y" if _nonempty(d / "bundle") else ""
        r["supp"] = "y" if _nonempty(d / "supp") else ""
        idx = d / "figures" / "index.tsv"
        r["figures"] = "y" if idx.exists() and idx.stat().st_size > 0 else ""
        if k in res:
            r["code"] = ";".join(sorted(res[k]["code"])[:3])
            r["data"] = ";".join(sorted(res[k]["data"])[:5])
        if r["pdf"] and r["fetch_status"] in ("", "no_candidate"):
            r["fetch_status"] = "ok"
    catalog.write(rows)


REASONS = {
    "not_available": "No open-access PDF found (may require subscription)",
    "no_candidate": "No candidate PDF URL available",
    "http_error": "Remote host rejected or timed out",
    "not_pdf": "Response was HTML (login/challenge page), not a PDF",
    "truncated": "Downloaded PDF was truncated",
    "title_mismatch": "Candidate PDF title did not match catalog title",
    "no_text": "PDF has neither text layer nor scanned page images",
}


def worklist() -> int:
    rows = [r for r in catalog.read() if r["fetch_status"] and not pdf_of(r["key"]).exists()]
    rows.sort(
        key=lambda r: (
            bool(r["xml"] or xml_of(r["key"]).exists()),
            catalog.PRIORITY_ORDER.get(r["priority"], 9),
            -int(r["cited_by"] or 0),
        )
    )
    with MANUAL.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh, delimiter="\t", lineterminator="\n")
        w.writerow(
            [
                "key", "priority", "domain", "year", "cited_by", "title", "open_url", "doi",
                "pmcid", "arxiv", "oa_status", "reason", "fetch_status", "save_to",
            ]
        )
        for r in rows:
            head = r["fetch_status"].split("|")[0].split(":")[0]
            has_xml = bool(r["xml"] or xml_of(r["key"]).exists())
            reason = REASONS.get(head, head)
            if has_xml:
                reason = f"[has fulltext XML] {reason}"
            url = (
                f"https://arxiv.org/abs/{r['arxiv']}"
                if r["arxiv"]
                else (
                    f"https://pmc.ncbi.nlm.nih.gov/articles/PMC{r['pmcid'].removeprefix('PMC')}/"
                    if r["pmcid"]
                    else f"https://doi.org/{r['doi']}" if r["doi"] else ""
                )
            )
            w.writerow(
                [
                    r["key"], r["priority"], r["domain"], r["year"], r["cited_by"], r["title"], url,
                    r["doi"], r["pmcid"], r["arxiv"], r["oa_status"], reason, r["fetch_status"],
                    f"literature/papers/{r['key']}/paper.pdf",
                ]
            )
    return len(rows)


def _xml_miss_file() -> Path:
    return LIT / "cache" / "xml_unavailable.txt"


def _load_xml_missed() -> set[str]:
    p = _xml_miss_file()
    return {x.strip() for x in p.read_text(encoding="utf-8").splitlines() if x.strip()} if p.is_file() else set()


def _save_xml_missed(missed: set[str]) -> None:
    p = _xml_miss_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(sorted(missed)) + ("\n" if missed else ""), encoding="utf-8")


def _epmc_resolve_xml(doi: str) -> tuple[str | None, str | None, str]:
    q = urllib.parse.quote(f'DOI:"{doi}"')
    status_code, raw, err = http.http_get(
        f"{http.EPMC_XML}/search?format=json&resultType=core&query={q}", timeout=30.0
    )
    if err or status_code != 200 or not raw:
        return None, None, "transient_epmc_err"
    try:
        hits = ((json.loads(raw).get("resultList") or {}).get("result")) or []
    except json.JSONDecodeError:
        return None, None, "transient_epmc_err"
    if not hits:
        return None, None, "not_in_epmc"
    rec = hits[0]
    pmcid = http.normalize_pmcid(rec.get("pmcid"))
    if pmcid:
        xml_text, via, ferr, _ = pubmed.fetch_xml_for_pmcid(pmcid)
        if xml_text and "<body" in xml_text:
            return xml_text, pmcid, f"ok:{via}"
        return None, pmcid, "transient_err" if ferr and "no JATS body" not in ferr else "locked"
    if rec.get("source") == "PPR" and rec.get("inEPMC") == "Y" and rec.get("id"):
        salvage.polite("www.ebi.ac.uk")
        xs, xbody, xerr = http.http_get(f"{http.EPMC_XML}/{rec['id']}/fullTextXML", timeout=45.0)
        if not xerr and xs == 200 and "<body" in xbody:
            return xbody, None, "ok:epmc_ppr"
        if xerr:
            return None, None, "transient_epmc_err"
    return None, None, "not_in_epmc"


def _fetch_xml_one(r: Row) -> tuple[str, str | None]:
    dest = xml_of(r["key"])
    pmcid = http.normalize_pmcid(r["pmcid"])
    backfilled: str | None = None
    if not pmcid and r["pmid"]:
        _, resolved, rerr = pubmed.resolve_pmcid(r["pmid"])
        if resolved:
            pmcid = backfilled = resolved
        elif rerr:
            return "transient_elink_err", None
        elif not r["doi"].startswith(("10.1101/", "10.64898/")):
            return "no_pmc", None
    if pmcid:
        xml_text, via, ferr, _ = pubmed.fetch_xml_for_pmcid(pmcid)
        if xml_text and "<body" in xml_text:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(xml_text, encoding="utf-8")
            return f"ok:{via or 'pmc'}", backfilled
        if ferr and "no JATS body" not in ferr:
            return "transient_err", backfilled
        return "locked", backfilled
    if r["doi"]:
        salvage.polite("www.ebi.ac.uk")
        xml_text, ep_pmcid, st = _epmc_resolve_xml(r["doi"])
        if xml_text:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(xml_text, encoding="utf-8")
        return st, ep_pmcid
    return "no_id", None


def fetch_xml(
    priority: str = "A",
    limit: int = 200,
    keys: set[str] | None = None,
    retry: bool = False,
    workers: int = 4,
) -> dict[str, int]:
    rows = catalog.read()
    missed = set() if retry else _load_xml_missed()
    new_missed = set(missed)

    def _eligible(r: Row) -> bool:
        if xml_of(r["key"]).exists() or r["key"] in missed:
            return False
        if keys is not None:
            return r["key"] in keys and bool(r["pmcid"] or r["pmid"] or r["doi"])
        if r["priority"] not in priority or r["screen"] not in ("", "auto_pass", "keep"):
            return False
        return bool(r["pmcid"] or r["pmid"] or r["doi"].startswith(("10.1101/", "10.64898/")))

    todo = [r for r in rows if _eligible(r)]
    todo.sort(key=lambda r: (r["qids"].split(";")[0] != "seed", -int(r["cited_by"] or 0)))
    batch = todo if keys is not None and limit == 200 else todo[:limit]
    stats: dict[str, int] = {}
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {pool.submit(_fetch_xml_one, r): r for r in batch}
        for fut in as_completed(futures):
            r = futures[fut]
            try:
                status, backfilled = fut.result()
            except Exception as exc:  # noqa: BLE001
                status, backfilled = f"error:{type(exc).__name__}", None
            if backfilled and not r["pmcid"]:
                r["pmcid"] = backfilled
            if status in {"locked", "not_in_epmc", "no_pmc", "no_id"}:
                new_missed.add(r["key"])
            stats[status] = stats.get(status, 0) + 1
    if new_missed != missed:
        _save_xml_missed(new_missed)
    sync(rows)
    if len(todo) > len(batch):
        stats["remaining"] = len(todo) - len(batch)
    return stats


def supp(keys: list[str] | None = None, priority: str = "A", download: bool = False) -> dict[str, int]:
    rows = catalog.read()
    if keys:
        todo = [r for r in rows if r["key"] in set(keys)]
    else:
        todo = [
            r
            for r in rows
            if r["priority"] in priority
            and r["doi"].startswith(SUPP_DOI_PREFIXES)
            and r["screen"] in ("", "auto_pass", "keep")
        ]
    old = []
    if SUPP_INDEX.exists():
        with SUPP_INDEX.open(newline="", encoding="utf-8") as fh:
            old = [x for x in csv.DictReader(fh, delimiter="\t") if x["key"] not in {r["key"] for r in todo}]
    found: list[dict[str, str]] = []
    stats: dict[str, int] = {}
    for r in todo:
        res = supplements.discover_supplements(r["doi"])
        recs = res.get("records") or []
        total = sum(int(x.get("expected_bytes") or x.get("size_bytes") or 0) for x in recs)
        for x in recs:
            found.append(
                {
                    "key": r["key"],
                    "kind": x.get("artifact_kind") or "",
                    "label": x.get("label") or "",
                    "resource_doi": x.get("resource_doi") or "",
                    "url": x.get("source_url") or "",
                    "size_bytes": str(x.get("expected_bytes") or x.get("size_bytes") or ""),
                    "status": "listed",
                }
            )
        status = res.get("status", "error") if recs else "none_found"
        if download and recs and keys:
            if total > SUPP_MAX_BYTES:
                status = "too_large_pick_files"
            else:
                dest = pdir(r["key"]) / "supp"
                dl = supplements.discover_supplements(r["doi"], outdir=str(dest), download=True)
                status = "downloaded" if dl.get("status") == "ok" else f"download_{dl.get('status')}"
                for x in found:
                    if x["key"] == r["key"]:
                        x["status"] = status
        stats[status] = stats.get(status, 0) + 1
    cols = ["key", "kind", "label", "resource_doi", "url", "size_bytes", "status"]
    with SUPP_INDEX.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, cols, delimiter="\t", lineterminator="\n", extrasaction="ignore")
        w.writeheader()
        w.writerows(old + found)
    sync()
    return stats
