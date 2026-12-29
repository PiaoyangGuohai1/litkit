"""OpenAlex works helper for project library harvesting & seeding with local disk cache."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import tempfile
import time
import urllib.error
import urllib.parse
from typing import Any

from ..search import http
from .catalog import LIT, Row

Work = dict[str, Any]

API = f"{http.OPENALEX}/works"
CACHE = LIT / "cache" / "openalex"
SELECT = (
    "id,doi,title,display_name,publication_year,type,authorships,primary_location,"
    "best_oa_location,open_access,cited_by_count,ids,abstract_inverted_index,locations"
)
_last = [0.0]


def _get(params: dict[str, Any], refresh: bool = False) -> Work:
    params = {**params, "select": SELECT}
    raw = urllib.parse.urlencode(sorted(params.items()))
    CACHE.mkdir(parents=True, exist_ok=True)
    cpath = CACHE / (hashlib.sha1(raw.encode()).hexdigest()[:16] + ".json")
    if cpath.exists() and not refresh:
        return json.loads(cpath.read_text(encoding="utf-8"))
    oa_extra = http.openalex_params()
    extra_qs = urllib.parse.urlencode(oa_extra)
    url = f"{API}?{raw}" + (f"&{extra_qs}" if extra_qs else "")
    for attempt in range(5):
        wait = 0.25 - (time.time() - _last[0])
        if wait > 0:
            time.sleep(wait)
        _last[0] = time.time()
        status, body, err = http.http_get(url, timeout=30.0)
        if status == 200 and not err and body:
            break
        # http_get handles Retry-After and the bounded 429 retry.
        if attempt == 4 or status not in (0, 500, 502, 503, 504):
            if status >= 400:
                raise urllib.error.HTTPError(API, status, "OpenAlex request failed", {}, None)
            raise RuntimeError("OpenAlex request failed")
        time.sleep(1.5 * (2**attempt))
    data = json.loads(body)
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise ValueError("Invalid OpenAlex works response")
    if not all(isinstance(work, dict) for work in data["results"]):
        raise ValueError("Invalid OpenAlex work")
    meta = data.get("meta", {})
    if not isinstance(meta, dict) or type(meta.get("count", 0)) is not int:
        raise ValueError("Invalid OpenAlex count")
    tmp = tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=CACHE, delete=False)
    pending = Path(tmp.name)
    try:
        with tmp:
            tmp.write(body)
        pending.replace(cpath)
    finally:
        pending.unlink(missing_ok=True)
    return data


def search_with_total(
    query: str, n: int, sort: str = "relevance", from_year: str = "", *, refresh: bool = False
) -> tuple[list[Work], int]:
    flt = f"title_and_abstract.search:{query},type:article|preprint|review"
    if from_year:
        flt += f",from_publication_date:{from_year}-01-01"
    params: dict[str, Any] = {"filter": flt, "per-page": min(n, 200)}
    if sort == "cited":
        params["sort"] = "cited_by_count:desc"
    elif sort == "recent":
        params["sort"] = "publication_date:desc"
    data = _get(params, refresh=refresh)
    return data.get("results", [])[:n], int((data.get("meta") or {}).get("count") or 0)


def search(query: str, n: int, sort: str = "relevance", from_year: str = "") -> list[Work]:
    return search_with_total(query, n, sort, from_year)[0]


def by_doi(doi: str) -> Work | None:
    res = _get({"filter": f"doi:{doi}", "per-page": 1}).get("results", [])
    return res[0] if res else None


def by_title(title: str) -> list[Work]:
    return _get({"filter": f"title.search:{title.replace(',', ' ')}", "per-page": 5}).get("results", [])


def abstract(work: Work) -> str:
    idx = work.get("abstract_inverted_index") or {}
    pos = sorted((p, w) for w, ps in idx.items() for p in ps)
    return " ".join(w for _, w in pos)


def _strip(url: str | None, prefix: str) -> str:
    return (url or "").replace(prefix, "") if url else ""


def to_row(work: Work) -> Row:
    ids = work.get("ids") or {}
    auth = [a.get("author", {}).get("display_name", "") for a in work.get("authorships") or []]
    src = (work.get("primary_location") or {}).get("source") or {}
    oa = work.get("best_oa_location") or {}
    arxiv = ""
    for loc in work.get("locations") or []:
        u = loc.get("landing_page_url") or ""
        if "arxiv.org/abs/" in u:
            tail = u.split("arxiv.org/abs/")[1]
            arxiv = tail.split("v")[0] if tail[:4].isdigit() else ""
            break
    doi = _strip(work.get("doi"), "https://doi.org/")
    if not arxiv and doi.lower().startswith("10.48550/arxiv."):
        arxiv = doi.split("arxiv.", 1)[1] if "arxiv." in doi else doi[len("10.48550/arXiv.") :]
    authors = "; ".join(auth[:3]) + ("; et al." if len(auth) > 3 else "")
    return {
        "title": (work.get("display_name") or work.get("title") or "").strip(),
        "first_author": auth[0] if auth else "",
        "authors": authors,
        "year": str(work.get("publication_year") or ""),
        "venue": src.get("display_name") or "",
        "type": work.get("type") or "",
        "doi": doi,
        "arxiv": arxiv,
        "pmid": _strip(ids.get("pmid"), "https://pubmed.ncbi.nlm.nih.gov/"),
        "pmcid": _strip(ids.get("pmcid"), "https://www.ncbi.nlm.nih.gov/pmc/articles/").strip("/"),
        "openalex": _strip(work.get("id"), "https://openalex.org/"),
        "cited_by": str(work.get("cited_by_count") or 0),
        "oa_status": (work.get("open_access") or {}).get("oa_status") or "",
        "oa_pdf_url": oa.get("pdf_url") or "",
    }
