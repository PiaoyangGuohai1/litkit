"""Multi-source discovery: Europe PMC, Semantic Scholar, PubMed elink citations, NIH iCite, Unpaywall, RIS/BibTeX export, and Zotero manifest collection."""

from __future__ import annotations

import json
import os
import re
import unicodedata
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..config import load_config
from . import http, openalex, pubmed

EPMC_SEARCH = f"{http.EPMC_XML}/search"
S2_SEARCH = "https://api.semanticscholar.org/graph/v1/paper/search"
S2_FIELDS = "paperId,title,year,venue,authors,externalIds,citationCount,isOpenAccess,openAccessPdf"
ICITE = "https://icite.od.nih.gov/api/pubs"
UNPAYWALL = "https://api.unpaywall.org/v2"
MAX_IDS = 20
MAX_CITE = 100
MAX_COLLECT = 50
MANIFEST_SCHEMA = "litkit.zotero-manifest.v1"
CITE_LINKNAMES = {
    "refs": "pubmed_pubmed_refs",
    "citedby": "pubmed_pubmed_citedin",
    "similar": "pubmed_pubmed",
}
COLLECT_SOURCES = ("pubmed", "openalex", "europepmc")


def _fail(
    database: str,
    params: dict[str, Any],
    code: str,
    message: str,
    source: str | None = None,
    pagination: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return http.make_result(
        status="error",
        error=http.make_error(code, message),
        source_url=source,
        query_parameters=params,
        pagination=pagination,
        database=database,
    )


def _http_error(status: int, err: str) -> tuple[str, str]:
    if status == 429:
        return "RATE_LIMITED", f"{err} (rate limited; retry later)"
    return ("HTTP_ERROR" if status else "NETWORK_ERROR"), err


def _get_json(url: str) -> tuple[Any, tuple[str, str] | None]:
    status, body, err = http.http_get(url)
    if err:
        return None, _http_error(status, err)
    try:
        return json.loads(body), None
    except json.JSONDecodeError:
        return None, ("INVALID_RESPONSE", "response was not JSON")


def _check_query(query: str | None, page_size: int, database: str) -> dict[str, Any] | None:
    params = {"query": query, "page_size": page_size}
    if not query or not str(query).strip():
        return _fail(database, params, "INVALID_ARGUMENT", "query is required")
    if page_size < 1 or page_size > http.MAX_PAGE_SIZE:
        return _fail(database, params, "INVALID_ARGUMENT", f"page_size must be 1-{http.MAX_PAGE_SIZE}")
    return None


def _year(value: Any) -> int | None:
    match = re.search(r"(19|20)\d{2}", str(value or ""))
    return int(match.group(0)) if match else None


def _bool_yn(value: Any) -> bool | None:
    if value in ("Y", "y", True):
        return True
    if value in ("N", "n", False):
        return False
    return None


# ---------- Europe PMC ----------

def _epmc_record(item: dict[str, Any]) -> dict[str, Any]:
    pmcid = http.normalize_pmcid(item.get("pmcid"))
    has_pdf = _bool_yn(item.get("hasPDF"))
    authors = [a.strip() for a in str(item.get("authorString") or "").rstrip(".").split(",") if a.strip()]
    return {
        "title": (item.get("title") or "").rstrip(".") or None,
        "identifiers": {
            "pmid": item.get("pmid") or None,
            "pmcid": pmcid,
            "doi": http.clean_doi(item.get("doi")),
            "epmc_id": f"{item.get('source')}:{item.get('id')}" if item.get("id") else None,
        },
        "authors": authors[:8],
        "year": _year(item.get("pubYear")),
        "journal": item.get("journalTitle") or None,
        "source": item.get("source") or None,
        "is_open_access": _bool_yn(item.get("isOpenAccess")),
        "has_pdf": has_pdf,
        "cited_by_count": item.get("citedByCount"),
        "pdf_url": f"https://europepmc.org/articles/{pmcid}?pdf=render" if pmcid and has_pdf else None,
    }


def europepmc_search(query: str | None = None, *, page_size: int = 10) -> dict[str, Any]:
    database = "Europe PMC"
    bad = _check_query(query, page_size, database)
    if bad:
        return bad
    params = {"query": query, "page_size": page_size}
    qs = {"query": str(query).strip(), "resultType": "lite", "pageSize": page_size, "format": "json"}
    parsed, err = _get_json(f"{EPMC_SEARCH}?{urllib.parse.urlencode(qs)}")
    if err:
        return _fail(database, params, *err, source=EPMC_SEARCH)
    items = [x for x in ((parsed.get("resultList") or {}).get("result") or []) if isinstance(x, dict)]
    total = int(parsed.get("hitCount") or 0)
    pagination = {"total": total, "page_size": page_size, "has_more": total > len(items)}
    if not items:
        return http.make_result(
            status="empty",
            source_url=EPMC_SEARCH,
            query_parameters=params,
            pagination=pagination,
            database=database,
        )
    return http.make_result(
        status="ok",
        records=[_epmc_record(x) for x in items],
        source_url=EPMC_SEARCH,
        query_parameters=params,
        pagination=pagination,
        database=database,
    )


# ---------- Semantic Scholar ----------

def _s2_record(item: dict[str, Any]) -> dict[str, Any]:
    ext = item.get("externalIds") if isinstance(item.get("externalIds"), dict) else {}
    pdf = item.get("openAccessPdf") if isinstance(item.get("openAccessPdf"), dict) else {}
    pmcid = ext.get("PubMedCentral")
    return {
        "title": item.get("title") or None,
        "identifiers": {
            "s2_paper_id": item.get("paperId"),
            "doi": http.clean_doi(ext.get("DOI")),
            "pmid": str(ext["PubMed"]) if ext.get("PubMed") else None,
            "pmcid": http.normalize_pmcid(str(pmcid)) if pmcid else None,
            "arxiv": ext.get("ArXiv"),
        },
        "authors": [
            a.get("name")
            for a in (item.get("authors") or [])[:8]
            if isinstance(a, dict) and a.get("name")
        ],
        "year": item.get("year"),
        "journal": item.get("venue") or None,
        "citation_count": item.get("citationCount"),
        "is_open_access": item.get("isOpenAccess"),
        "pdf_url": pdf.get("url") or None,
    }


def semantic_scholar_search(query: str | None = None, *, page_size: int = 10) -> dict[str, Any]:
    database = "Semantic Scholar"
    bad = _check_query(query, page_size, database)
    if bad:
        return bad
    params = {"query": query, "page_size": page_size}
    qs = {"query": str(query).strip(), "limit": page_size, "fields": S2_FIELDS}
    parsed, err = _get_json(f"{S2_SEARCH}?{urllib.parse.urlencode(qs)}")
    if err:
        return _fail(database, params, *err, source=S2_SEARCH)
    items = [x for x in (parsed.get("data") or []) if isinstance(x, dict)]
    total = int(parsed.get("total") or 0)
    pagination = {"total": total, "page_size": page_size, "has_more": total > len(items)}
    if not items:
        return http.make_result(
            status="empty",
            source_url=S2_SEARCH,
            query_parameters=params,
            pagination=pagination,
            database=database,
        )
    return http.make_result(
        status="ok",
        records=[_s2_record(x) for x in items],
        source_url=S2_SEARCH,
        query_parameters=params,
        pagination=pagination,
        database=database,
    )


# ---------- PubMed elink: refs / citedby / similar ----------

def _esummary(pmids: list[str]) -> tuple[dict[str, Any], tuple[str, str] | None]:
    status, body, err = http.eutils_get("esummary", {"db": "pubmed", "id": ",".join(pmids), "retmode": "json"})
    if err:
        return {}, _http_error(status, err)
    try:
        return (json.loads(body).get("result") or {}), None
    except json.JSONDecodeError:
        return {}, ("INVALID_RESPONSE", "esummary did not return JSON")


def _summary_record(pmid: str, raw: dict[str, Any]) -> dict[str, Any]:
    ids = pubmed.article_ids(raw)
    return {
        "pmid": pmid,
        "title": raw.get("title") or None,
        "doi": ids.get("doi") or None,
        "pmcid": http.normalize_pmcid(ids.get("pmc") or ids.get("pmcid")),
        "journal": raw.get("source") or None,
        "pubdate": raw.get("pubdate") or None,
    }


def cite(pmid: str | None, *, kind: str = "refs", limit: int = 20) -> dict[str, Any]:
    database = "PubMed elink"
    params = {"id": pmid, "kind": kind, "limit": limit}
    if not pmid or not http.PMID_RE.match(str(pmid).strip()):
        return _fail(database, params, "INVALID_ARGUMENT", "id must be a PMID")
    if kind not in CITE_LINKNAMES:
        return _fail(database, params, "INVALID_ARGUMENT", f"kind must be one of {sorted(CITE_LINKNAMES)}")
    if limit < 1 or limit > MAX_CITE:
        return _fail(database, params, "INVALID_ARGUMENT", f"limit must be 1-{MAX_CITE}")
    pmid = str(pmid).strip()
    linkname = CITE_LINKNAMES[kind]
    source = f"{http.EUTILS}/elink.fcgi"
    status, body, err = http.eutils_get(
        "elink",
        {"dbfrom": "pubmed", "db": "pubmed", "id": pmid, "linkname": linkname, "retmode": "json"},
    )
    if err:
        return _fail(database, params, *_http_error(status, err), source=source)
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return _fail(database, params, "INVALID_RESPONSE", "elink did not return JSON", source=source)
    linked: list[str] = []
    for linkset in payload.get("linksets") or []:
        for db in linkset.get("linksetdbs") or []:
            if db.get("linkname") != linkname:
                continue
            for link in db.get("links") or []:
                value = str(link.get("id") if isinstance(link, dict) else link)
                if value != pmid and value not in linked:
                    linked.append(value)
    total = len(linked)
    linked = linked[:limit]
    pagination = {"total": total, "page_size": limit, "has_more": total > len(linked)}
    if not linked:
        return http.make_result(
            status="empty",
            source_url=source,
            query_parameters=params,
            pagination=pagination,
            database=database,
        )
    summary, err2 = _esummary(linked)
    if err2:
        return _fail(database, params, *err2, source=f"{http.EUTILS}/esummary.fcgi", pagination=pagination)
    records = [_summary_record(x, summary.get(x) or {}) for x in linked]
    return http.make_result(
        status="ok",
        records=records,
        source_url=source,
        query_parameters=params,
        pagination=pagination,
        database=database,
    )


# ---------- iCite ----------

def icite(pmids: list[str]) -> dict[str, Any]:
    database = "iCite"
    params = {"ids": pmids}
    clean = [str(x).strip() for x in pmids or []]
    if not clean:
        return _fail(database, params, "INVALID_ARGUMENT", "ids is required")
    if len(clean) > MAX_IDS:
        return _fail(database, params, "INVALID_ARGUMENT", f"at most {MAX_IDS} ids")
    bad = [x for x in clean if not http.PMID_RE.match(x)]
    if bad:
        return _fail(database, params, "INVALID_ARGUMENT", f"not PMIDs: {', '.join(bad)}")
    url = f"{ICITE}?{urllib.parse.urlencode({'pmids': ','.join(clean)})}"
    parsed, err = _get_json(url)
    if err:
        return _fail(database, params, *err, source=ICITE)
    rows = parsed.get("data") if isinstance(parsed, dict) else parsed
    by_pmid = {str(r.get("pmid")): r for r in rows or [] if isinstance(r, dict)}
    records = []
    for pmid in clean:
        row = by_pmid.get(pmid)
        if not row:
            records.append({"pmid": pmid, "status": "not_found"})
            continue
        records.append(
            {
                "pmid": pmid,
                "status": "found",
                "title": row.get("title"),
                "year": row.get("year"),
                "journal": row.get("journal"),
                "doi": row.get("doi") or None,
                "citation_count": row.get("citation_count"),
                "relative_citation_ratio": row.get("relative_citation_ratio"),
                "nih_percentile": row.get("nih_percentile"),
                "citations_per_year": row.get("citations_per_year"),
                "expected_citations_per_year": row.get("expected_citations_per_year"),
                "field_citation_rate": row.get("field_citation_rate"),
                "is_research_article": row.get("is_research_article"),
            }
        )
    status = "ok" if any(r["status"] == "found" for r in records) else "empty"
    return http.make_result(
        status=status,
        records=records,
        source_url=ICITE,
        query_parameters=params,
        database=database,
    )


# ---------- Unpaywall ----------

def unpaywall_email() -> str | None:
    """Resolve optional Unpaywall contact email from UNPAYWALL_EMAIL or config.toml (empty by default)."""
    cfg = load_config()
    val = cfg.search.unpaywall_email.strip()
    return val or None


def _unpaywall_lookup(doi: str, email: str) -> tuple[dict[str, Any] | None, tuple[str, str] | None, int]:
    url = f"{UNPAYWALL}/{urllib.parse.quote(doi, safe='/')}?{urllib.parse.urlencode({'email': email})}"
    status, body, err = http.http_get(url)
    if status == 404:
        return None, None, status
    if err:
        return None, _http_error(status, err), status
    try:
        return json.loads(body), None, status
    except json.JSONDecodeError:
        return None, ("INVALID_RESPONSE", "Unpaywall did not return JSON"), status


def _oa_location(loc: Any) -> dict[str, Any] | None:
    if not isinstance(loc, dict):
        return None
    return {
        k: loc.get(k)
        for k in (
            "url",
            "url_for_pdf",
            "url_for_landing_page",
            "host_type",
            "version",
            "license",
            "repository_institution",
        )
    }


def unpaywall(dois: list[str]) -> dict[str, Any]:
    """Look up Unpaywall OA locations for DOIs (requires UNPAYWALL_EMAIL or [search] unpaywall_email)."""
    database = "Unpaywall"
    params = {"ids": dois}
    email = unpaywall_email()
    if not email:
        return _fail(
            database,
            params,
            "MISSING_EMAIL",
            "set UNPAYWALL_EMAIL or [search] unpaywall_email in ~/.config/litkit/config.toml",
        )
    if not dois:
        return _fail(database, params, "INVALID_ARGUMENT", "ids is required")
    if len(dois) > MAX_IDS:
        return _fail(database, params, "INVALID_ARGUMENT", f"at most {MAX_IDS} ids")
    records = []
    for raw in dois:
        doi = http.clean_doi(raw)
        if not doi:
            records.append(
                {"id": raw, "status": "error", "error": http.make_error("INVALID_ARGUMENT", "not a DOI")}
            )
            continue
        data, err, _ = _unpaywall_lookup(doi, email)
        if err:
            records.append({"id": raw, "doi": doi, "status": "error", "error": http.make_error(*err)})
            continue
        if data is None:
            records.append({"id": raw, "doi": doi, "status": "not_found"})
            continue
        locations = [x for x in (_oa_location(loc) for loc in data.get("oa_locations") or []) if x]
        records.append(
            {
                "id": raw,
                "doi": doi,
                "status": "found",
                "title": data.get("title"),
                "year": data.get("year"),
                "journal": data.get("journal_name"),
                "is_oa": data.get("is_oa"),
                "oa_status": data.get("oa_status"),
                "best_oa_location": _oa_location(data.get("best_oa_location")),
                "oa_locations": locations,
            }
        )
    if any(r["status"] == "found" for r in records):
        status = "ok"
    elif all(r["status"] == "error" for r in records):
        first = records[0]["error"]
        return _fail(database, params, first["code"], first["message"], source=UNPAYWALL) | {"records": records}
    else:
        status = "empty"
    return http.make_result(
        status=status,
        records=records,
        source_url=UNPAYWALL,
        query_parameters=params,
        database=database,
    )


# ---------- export: RIS / BibTeX ----------

LATEX_CHARS = {
    "ä": r'{\"a}', "ö": r'{\"o}', "ü": r'{\"u}', "Ä": r'{\"A}', "Ö": r'{\"O}', "Ü": r'{\"U}',
    "ë": r'{\"e}', "ï": r'{\"i}', "ÿ": r'{\"y}', "á": r"{\'a}", "é": r"{\'e}", "í": r"{\'i}",
    "ó": r"{\'o}", "ú": r"{\'u}", "ý": r"{\'y}", "Á": r"{\'A}", "É": r"{\'E}", "Í": r"{\'I}",
    "Ó": r"{\'O}", "Ú": r"{\'U}", "ć": r"{\'c}", "ń": r"{\'n}", "ś": r"{\'s}", "ź": r"{\'z}",
    "à": r"{\`a}", "è": r"{\`e}", "ì": r"{\`i}", "ò": r"{\`o}", "ù": r"{\`u}", "À": r"{\`A}",
    "È": r"{\`E}", "â": r"{\^a}", "ê": r"{\^e}", "î": r"{\^i}", "ô": r"{\^o}", "û": r"{\^u}",
    "ã": r"{\~a}", "õ": r"{\~o}", "ñ": r"{\~n}", "Ñ": r"{\~N}", "ç": r"{\c c}", "Ç": r"{\c C}",
    "ş": r"{\c s}", "č": r"{\v c}", "š": r"{\v s}", "ž": r"{\v z}", "ř": r"{\v r}", "ě": r"{\v e}",
    "Č": r"{\v C}", "Š": r"{\v S}", "Ž": r"{\v Z}", "ğ": r"{\u g}", "ő": r"{\H o}", "ű": r"{\H u}",
    "ø": r"{\o}", "Ø": r"{\O}", "æ": r"{\ae}", "Æ": r"{\AE}", "å": r"{\aa}", "Å": r"{\AA}",
    "ß": r"{\ss}", "ł": r"{\l}", "Ł": r"{\L}", "œ": r"{\oe}", "ı": r"{\i}",
}
LATEX_SPECIAL = {
    "\\": r"\textbackslash{}", "&": r"\&", "%": r"\%", "$": r"\$", "#": r"\#", "_": r"\_",
    "{": r"\{", "}": r"\}", "~": r"\textasciitilde{}", "^": r"\textasciicircum{}",
}


def latex_escape(text: str) -> str:
    return "".join(
        LATEX_SPECIAL.get(ch) or LATEX_CHARS.get(ch) or ch
        for ch in unicodedata.normalize("NFC", text or "")
    )


def _strip_tags(text: str | None) -> str:
    return re.sub(r"<[^>]+>", "", text or "").strip()


def _ascii_key(text: str) -> str:
    folded = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^A-Za-z0-9]", "", folded)


def _split_pubmed_author(name: str) -> dict[str, str]:
    parts = name.split()
    if len(parts) >= 2 and parts[-1].isupper() and len(parts[-1]) <= 4:
        return {"family": " ".join(parts[:-1]), "given": parts[-1]}
    return {"family": name, "given": ""}


def _split_display_name(name: str) -> dict[str, str]:
    parts = name.split()
    if len(parts) >= 2:
        return {"family": parts[-1], "given": " ".join(parts[:-1])}
    return {"family": name, "given": ""}


def _meta_from_pubmed(pmid: str, raw: dict[str, Any]) -> dict[str, Any]:
    ids = pubmed.article_ids(raw)
    authors = [
        _split_pubmed_author(a["name"])
        for a in raw.get("authors") or []
        if isinstance(a, dict) and a.get("name") and a.get("authtype", "Author") == "Author"
    ]
    return {
        "type": "article",
        "title": _strip_tags(raw.get("title")).rstrip(".") or None,
        "authors": authors,
        "journal": raw.get("fulljournalname") or raw.get("source") or None,
        "journal_abbrev": raw.get("source") or None,
        "year": _year(raw.get("pubdate") or raw.get("sortpubdate")),
        "volume": raw.get("volume") or None,
        "issue": raw.get("issue") or None,
        "pages": raw.get("pages") or None,
        "issn": raw.get("issn") or raw.get("essn") or None,
        "doi": ids.get("doi") or None,
        "pmid": pmid,
        "pmcid": http.normalize_pmcid(ids.get("pmc") or ids.get("pmcid")),
        "abstract": None,
    }


def _meta_from_openalex(work: dict[str, Any]) -> dict[str, Any]:
    biblio = work.get("biblio") if isinstance(work.get("biblio"), dict) else {}
    primary = work.get("primary_location") if isinstance(work.get("primary_location"), dict) else {}
    source = primary.get("source") if isinstance(primary.get("source"), dict) else {}
    ids = work.get("ids") if isinstance(work.get("ids"), dict) else {}
    first, last = biblio.get("first_page"), biblio.get("last_page")
    pages = f"{first}-{last}" if first and last and first != last else first
    authors = []
    for item in work.get("authorships") or []:
        author = item.get("author") if isinstance(item, dict) else None
        name = (author or {}).get("display_name") or (item or {}).get("raw_author_name")
        if name:
            authors.append(_split_display_name(name))
    return {
        "type": "article",
        "title": _strip_tags(work.get("title") or work.get("display_name")) or None,
        "authors": authors,
        "journal": source.get("display_name") or None,
        "journal_abbrev": None,
        "year": work.get("publication_year"),
        "volume": biblio.get("volume") or None,
        "issue": biblio.get("issue") or None,
        "pages": pages or None,
        "issn": source.get("issn_l") or None,
        "doi": http.clean_doi(ids.get("doi") or work.get("doi")),
        "pmid": openalex.pmid_digits(ids.get("pmid")),
        "pmcid": http.normalize_pmcid(openalex.openalex_id(ids.get("pmcid"))),
        "abstract": None,
    }


def _meta_from_crossref(msg: dict[str, Any]) -> dict[str, Any]:
    def first(key: str) -> str | None:
        value = msg.get(key)
        return (value[0] if isinstance(value, list) and value else value) or None

    parts = ((msg.get("issued") or {}).get("date-parts") or [[None]])[0]
    authors = [
        {"family": a.get("family") or a.get("name") or "", "given": a.get("given") or ""}
        for a in msg.get("author") or []
        if isinstance(a, dict)
    ]
    return {
        "type": "article",
        "title": _strip_tags(first("title")) or None,
        "authors": [a for a in authors if a["family"]],
        "journal": first("container-title"),
        "journal_abbrev": first("short-container-title"),
        "year": parts[0] if parts else None,
        "volume": msg.get("volume") or None,
        "issue": msg.get("issue") or None,
        "pages": msg.get("page") or None,
        "issn": first("ISSN"),
        "doi": http.clean_doi(msg.get("DOI")),
        "pmid": None,
        "pmcid": None,
        "abstract": None,
    }


def _export_meta(ids: list[str]) -> list[dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    pmids = [x for x in ids if http.PMID_RE.match(x)]
    if pmids:
        summary, err = _esummary(pmids)
        for pmid in pmids:
            raw = summary.get(pmid)
            if err:
                out[pmid] = {"id": pmid, "status": "error", "error": http.make_error(*err)}
            elif not isinstance(raw, dict) or raw.get("error") or not raw.get("title"):
                out[pmid] = {"id": pmid, "status": "not_found"}
            else:
                out[pmid] = {
                    "id": pmid,
                    "status": "found",
                    "metadata_source": "PubMed esummary",
                    "meta": _meta_from_pubmed(pmid, raw),
                }
    for raw_id in ids:
        if raw_id in out:
            continue
        doi = http.clean_doi(raw_id)
        if not doi:
            out[raw_id] = {
                "id": raw_id,
                "status": "error",
                "error": http.make_error("INVALID_ARGUMENT", "not a PMID or DOI"),
            }
            continue
        qs = urllib.parse.urlencode(http.openalex_params())
        work, _ = _get_json(
            f"{http.OPENALEX}/works/doi:{urllib.parse.quote(doi, safe='/')}" + (f"?{qs}" if qs else "")
        )
        if isinstance(work, dict) and work.get("id"):
            out[raw_id] = {
                "id": raw_id,
                "status": "found",
                "metadata_source": "OpenAlex",
                "meta": _meta_from_openalex(work),
            }
            continue
        mailto = os.environ.get("NCBI_EMAIL") or unpaywall_email()
        cq = f"?{urllib.parse.urlencode({'mailto': mailto})}" if mailto else ""
        msg, err2 = _get_json(f"{http.CROSSREF}/{urllib.parse.quote(doi, safe='/')}{cq}")
        message = msg.get("message") if isinstance(msg, dict) else None
        if isinstance(message, dict) and message.get("DOI"):
            out[raw_id] = {
                "id": raw_id,
                "status": "found",
                "metadata_source": "Crossref",
                "meta": _meta_from_crossref(message),
            }
        elif err2 and not err2[1].startswith("HTTP 404"):
            out[raw_id] = {"id": raw_id, "status": "error", "error": http.make_error(*err2)}
        else:
            out[raw_id] = {"id": raw_id, "status": "not_found"}
    return [out[x] for x in ids]


def _cite_key(meta: dict[str, Any], used: set[str]) -> str:
    family = meta["authors"][0]["family"] if meta.get("authors") else "Anon"
    base = (_ascii_key(family) or "Anon") + str(meta.get("year") or "")
    key, n = base, 0
    while key in used:
        key = base + "abcdefghijklmnopqrstuvwxyz"[n % 26] + ("" if n < 26 else str(n // 26))
        n += 1
    used.add(key)
    return key


def to_ris(meta: dict[str, Any]) -> str:
    lines = ["TY  - JOUR"]

    def add(tag: str, value: Any) -> None:
        if value not in (None, ""):
            lines.append(f"{tag}  - {value}")

    add("TI", meta.get("title"))
    for a in meta.get("authors") or []:
        add("AU", f"{a['family']}, {a['given']}".rstrip(", "))
    add("T2", meta.get("journal"))
    add("J2", meta.get("journal_abbrev"))
    add("PY", meta.get("year"))
    add("VL", meta.get("volume"))
    add("IS", meta.get("issue"))
    pages = str(meta.get("pages") or "")
    if pages:
        start, _, end = pages.partition("-")
        add("SP", start.strip())
        add("EP", end.strip())
    add("SN", meta.get("issn"))
    add("DO", meta.get("doi"))
    if meta.get("pmid"):
        add("AN", meta["pmid"])
        add("UR", f"https://pubmed.ncbi.nlm.nih.gov/{meta['pmid']}/")
    elif meta.get("doi"):
        add("UR", f"https://doi.org/{meta['doi']}")
    if meta.get("pmcid"):
        add("C2", meta["pmcid"])
    add("AB", meta.get("abstract"))
    lines.append("ER  - ")
    return "\n".join(lines) + "\n"


def to_bibtex(meta: dict[str, Any], key: str) -> str:
    fields: list[tuple[str, str]] = []

    def add(name: str, value: Any, escape: bool = True) -> None:
        if value not in (None, ""):
            fields.append((name, latex_escape(str(value)) if escape else str(value)))

    add("title", meta.get("title"))
    authors = [f"{a['family']}, {a['given']}".rstrip(", ") for a in meta.get("authors") or []]
    add("author", " and ".join(latex_escape(a) for a in authors), escape=False)
    add("journal", meta.get("journal"))
    add("year", meta.get("year"))
    add("volume", meta.get("volume"))
    add("number", meta.get("issue"))
    pages = str(meta.get("pages") or "")
    add("pages", re.sub(r"\s*-+\s*", "--", pages) if pages else None)
    add("issn", meta.get("issn"))
    add("doi", meta.get("doi"), escape=False)
    add("pmid", meta.get("pmid"), escape=False)
    add("pmcid", meta.get("pmcid"), escape=False)
    if meta.get("doi"):
        add("url", f"https://doi.org/{meta['doi']}", escape=False)
    body = ",\n".join(f"  {name} = {{{value}}}" for name, value in fields)
    return f"@article{{{key},\n{body}\n}}\n"


def export(ids: list[str], *, fmt: str = "ris") -> dict[str, Any]:
    database = "PubMed/OpenAlex/Crossref"
    params = {"ids": ids, "format": fmt}
    clean = [str(x).strip() for x in ids or [] if str(x).strip()]
    if not clean:
        return _fail(database, params, "INVALID_ARGUMENT", "ids is required")
    if len(clean) > MAX_IDS:
        return _fail(database, params, "INVALID_ARGUMENT", f"at most {MAX_IDS} ids")
    if fmt not in ("ris", "bibtex"):
        return _fail(database, params, "INVALID_ARGUMENT", "format must be ris or bibtex")
    rows = _export_meta(clean)
    used: set[str] = set()
    chunks = []
    records = []
    for row in rows:
        record = {k: v for k, v in row.items() if k != "meta"}
        meta = row.get("meta")
        if meta:
            if fmt == "bibtex":
                record["cite_key"] = _cite_key(meta, used)
                chunks.append(to_bibtex(meta, record["cite_key"]))
            else:
                chunks.append(to_ris(meta))
            record["title"] = meta.get("title")
        records.append(record)
    if not chunks:
        if all(r["status"] == "error" for r in records):
            first = records[0]["error"]
            result = _fail(database, params, first["code"], first["message"])
            result["records"] = records
            return result
        return http.make_result(status="empty", records=records, query_parameters=params, database=database)
    result = http.make_result(status="ok", records=records, query_parameters=params, database=database)
    result["format"] = fmt
    result["content"] = "\n".join(chunks)
    return result


# ---------- collect: multi-source search -> dedupe -> PDF links -> Zotero manifest ----------

def _norm_title(title: str | None) -> str:
    text = unicodedata.normalize("NFKD", _strip_tags(title)).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "", text)


def _from_pubmed(r: dict[str, Any]) -> dict[str, Any]:
    return {
        "title": r.get("title"),
        "year": _year(r.get("pubdate")),
        "journal": r.get("journal"),
        "authors": [],
        "abstract": r.get("abstract"),
        "pmid": r.get("pmid"),
        "doi": http.clean_doi(r.get("doi")),
        "pmcid": r.get("pmcid"),
        "is_oa": None,
        "oa_status": None,
        "pdf_url": None,
    }


def _from_openalex(r: dict[str, Any]) -> dict[str, Any]:
    ids = r.get("identifiers") or {}
    return {
        "title": r.get("title"),
        "year": r.get("year"),
        "journal": r.get("journal"),
        "authors": [],
        "abstract": r.get("snippet"),
        "pmid": ids.get("pmid"),
        "doi": http.clean_doi(ids.get("doi")),
        "pmcid": None,
        "is_oa": r.get("is_oa"),
        "oa_status": r.get("oa_status"),
        "pdf_url": r.get("pdf_url"),
        "article_type": r.get("type"),
    }


def _from_epmc(r: dict[str, Any]) -> dict[str, Any]:
    ids = r.get("identifiers") or {}
    return {
        "title": r.get("title"),
        "year": r.get("year"),
        "journal": r.get("journal"),
        "authors": r.get("authors") or [],
        "abstract": None,
        "pmid": ids.get("pmid"),
        "doi": ids.get("doi"),
        "pmcid": ids.get("pmcid"),
        "is_oa": r.get("is_open_access"),
        "oa_status": None,
        "pdf_url": r.get("pdf_url"),
        "epmc_has_pdf": r.get("has_pdf"),
    }


def _run_source(name: str, query: str, size: int, year_from: int | None, year_to: int | None) -> dict[str, Any]:
    if name == "pubmed":
        q = query
        if year_from or year_to:
            q = f'({query}) AND ("{year_from or 1800}"[dp] : "{year_to or 3000}"[dp])'
        return pubmed.search(q, page_size=size)
    if name == "openalex":
        return openalex.openalex_search(query, page_size=size)
    q = query
    if year_from or year_to:
        q = f"({query}) AND PUB_YEAR:[{year_from or 1800} TO {year_to or 3000}]"
    return europepmc_search(q, page_size=size)


def _merge(hits: list[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    index: dict[str, dict[str, Any]] = {}
    for source, hit in hits:
        keys = []
        if hit.get("doi"):
            keys.append("doi:" + hit["doi"].lower())
        if hit.get("pmid"):
            keys.append("pmid:" + str(hit["pmid"]))
        title_key = _norm_title(hit.get("title"))
        if len(title_key) >= 20:
            keys.append("title:" + title_key)
        found = next((index[k] for k in keys if k in index), None)
        if found is None:
            found = {**hit, "sources": [source], "pdf_urls": []}
            merged.append(found)
        else:
            for k, v in hit.items():
                if found.get(k) in (None, "", []) and v not in (None, "", []):
                    found[k] = v
            if source not in found["sources"]:
                found["sources"].append(source)
        if hit.get("pdf_url"):
            found["pdf_urls"].append((source, hit["pdf_url"]))
        for k in keys:
            index.setdefault(k, found)
        for k in (
            ("doi:" + found["doi"].lower()) if found.get("doi") else None,
            ("pmid:" + str(found["pmid"])) if found.get("pmid") else None,
        ):
            if k:
                index.setdefault(k, found)
    return merged


def _epmc_lookup(hit: dict[str, Any]) -> tuple[dict[str, Any] | None, tuple[str, str] | None]:
    if hit.get("pmcid"):
        q = f"PMCID:{hit['pmcid']}"
    elif hit.get("pmid"):
        q = f"EXT_ID:{hit['pmid']} AND SRC:MED"
    else:
        q = f'DOI:"{hit["doi"]}"'
    result = europepmc_search(q, page_size=1)
    if result["status"] == "error":
        return None, (result["error"]["code"], result["error"]["message"])
    return (result["records"][0] if result["records"] else None), None


def _openalex_lookup(hit: dict[str, Any]) -> tuple[list[str], tuple[str, str] | None]:
    key = f"doi:{hit['doi']}" if hit.get("doi") else f"pmid:{hit['pmid']}"
    qs = urllib.parse.urlencode(http.openalex_params())
    work, err = _get_json(f"{http.OPENALEX}/works/{urllib.parse.quote(key, safe=':/')}" + (f"?{qs}" if qs else ""))
    if err:
        return [], (None if err[1].startswith("HTTP 404") else err)
    urls = []
    best = work.get("best_oa_location") if isinstance(work.get("best_oa_location"), dict) else {}
    for loc in [best, *(work.get("oa_locations") or [])]:
        if isinstance(loc, dict) and loc.get("pdf_url") and loc["pdf_url"] not in urls:
            urls.append(loc["pdf_url"])
    return urls, None


def _pdf_links(hit: dict[str, Any], lookup: bool) -> dict[str, Any]:
    links: list[dict[str, Any]] = []
    tried: list[str] = []
    errors: list[dict[str, str]] = []

    def add(source: str, url: str | None, access: str = "open_access_candidate") -> None:
        if url and all(link["url"] != url for link in links):
            links.append({"source": source, "url": http.redact_url(url), "type": "pdf", "access": access})

    for source, url in hit.get("pdf_urls") or (
        [(hit["sources"][0], hit["pdf_url"])] if hit.get("pdf_url") else []
    ):
        add(source, url)
    if links:
        tried.append("article_metadata")
    if not lookup:
        if links:
            return {
                "status": "links_found",
                "note": "Article metadata exposed a direct PDF link.",
                "links": links,
                "sources_tried": tried,
            }
        return {"status": "skipped", "note": "Fulltext/PDF link discovery was skipped.", "links": [], "sources_tried": []}
    if not any(hit.get(k) for k in ("pmid", "doi", "pmcid")):
        return {
            "status": "skipped",
            "note": "No PMID, PMCID, or DOI available for PDF lookup.",
            "links": links,
            "sources_tried": tried,
        }
    if (hit.get("doi") or hit.get("pmid")) and "openalex" not in hit["sources"][:1]:
        tried.append("openalex")
        urls, err = _openalex_lookup(hit)
        for url in urls:
            add("openalex", url)
        if err:
            errors.append({"source": "openalex", **http.make_error(*err)})
    if "europepmc" not in hit["sources"]:
        tried.append("europepmc")
        rec, err = _epmc_lookup(hit)
        if err:
            errors.append({"source": "europepmc", **http.make_error(*err)})
        elif rec:
            hit["pmcid"] = hit.get("pmcid") or rec["identifiers"]["pmcid"]
            add("europepmc", rec.get("pdf_url"), "open_access")
    email = unpaywall_email()
    if email and hit.get("doi"):
        tried.append("unpaywall")
        data, err, _ = _unpaywall_lookup(hit["doi"], email)
        if err:
            errors.append({"source": "unpaywall", **http.make_error(*err)})
        elif data:
            for loc in [data.get("best_oa_location"), *(data.get("oa_locations") or [])]:
                if isinstance(loc, dict):
                    add("unpaywall", loc.get("url_for_pdf"))
    out: dict[str, Any] = {"links": links, "sources_tried": tried}
    if errors:
        out["errors"] = errors
    if links:
        out.update(status="links_found", note=f"Found {len(links)} PDF candidate link(s).")
    elif errors and len(errors) >= len([t for t in tried if t != "article_metadata"]):
        out.update(status="failed", note="Every PDF lookup failed.")
    else:
        out.update(status="no_links", note="No PDF links were found.")
    return out


def _zotero_import_command(ids: dict[str, Any]) -> list[str]:
    if ids.get("pmid"):
        return ["zotero-cli", "import", "pmid", str(ids["pmid"])]
    if ids.get("doi"):
        return ["zotero-cli", "import", "doi", str(ids["doi"])]
    return []


def _candidate(hit: dict[str, Any], rank: int, pdf: dict[str, Any]) -> dict[str, Any]:
    ids = {"pmid": hit.get("pmid") or None, "doi": hit.get("doi") or None, "pmcid": hit.get("pmcid") or None}
    pmid, doi, pmcid = ids["pmid"], ids["doi"], ids["pmcid"]
    candidate = {
        "id": str(pmid or doi or pmcid or f"candidate-{rank}"),
        "rank": rank,
        "title": hit.get("title") or f"Untitled candidate {rank}",
        "year": hit.get("year"),
        "journal": hit.get("journal"),
        "authors": hit.get("authors") or [],
        "abstract": hit.get("abstract"),
        "source": hit["sources"][0],
        "sources": hit["sources"],
        "article_type": hit.get("article_type"),
        "identifiers": ids,
        "open_access": {
            "is_oa": bool(hit.get("is_oa")) or bool(pdf["links"]),
            "status": hit.get("oa_status") or ("open_access_candidate" if pdf["links"] else "unknown"),
            "best_link": pdf["links"][0]["url"] if pdf["links"] else None,
            "links": [link["url"] for link in pdf["links"]],
        },
        "urls": {
            "pubmed": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/" if pmid else None,
            "doi": f"https://doi.org/{doi}" if doi else None,
            "pmc": f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/" if pmcid else None,
            "pdf": pdf["links"][0]["url"] if pdf["links"] else None,
        },
        "pdf": pdf,
    }
    candidate["zotero"] = {
        "lookup_query": doi or pmid or candidate["title"],
        "import_command": _zotero_import_command(ids),
        "find_pdf_command": ["zotero-cli", "item", "find-pdf", "<ITEM_KEY>"],
        "attach_command_template": ["zotero-cli", "item", "attach", "<ITEM_KEY>", "<DOWNLOADED_PDF_PATH>"],
    }
    return candidate


def _zotero_plan_row(candidate: dict[str, Any]) -> dict[str, Any]:
    steps = []
    command = candidate["zotero"]["import_command"]
    if command:
        steps.append(
            {
                "action": "zotero_import",
                "command": command,
                "rationale": "Import only after candidate review approval.",
            }
        )
        steps.append(
            {
                "action": "zotero_find_pdf_after_import",
                "command": ["zotero-cli", "item", "find-pdf", "<ITEM_KEY_FROM_IMPORT>"],
                "rationale": "Try Zotero native PDF acquisition first.",
            }
        )
    else:
        steps.append(
            {
                "action": "manual_metadata_review",
                "command": [],
                "rationale": "No PMID or DOI is available for safe Zotero import.",
            }
        )
    if candidate["pdf"]["links"]:
        steps.append(
            {
                "action": "oa_pdf_fallback",
                "command": [],
                "rationale": "If Zotero cannot find a PDF, use one of the recorded OA links and attach the downloaded file.",
                "links": candidate["pdf"]["links"],
                "attach_command_template": candidate["zotero"]["attach_command_template"],
            }
        )
    return {
        "candidate_id": candidate["id"],
        "title": candidate["title"],
        "identifiers": candidate["identifiers"],
        "status": "review_required" if command else "manual_metadata_review",
        "proposed_steps": steps,
    }


def manifest_markdown(manifest: dict[str, Any]) -> str:
    lines = [
        "# Zotero-Friendly Literature Manifest",
        "",
        f"Generated: {manifest['generated_at']}",
        "",
        f"Query: {manifest['query']}",
        "",
        "## Workflow",
        "",
        "- Candidate review first.",
        "- Zotero Find Available PDF first; OA fallback second.",
        "- This command does not write to Zotero.",
        "",
        "## Candidates",
        "",
    ]
    if not manifest["candidates"]:
        lines.append("No candidates were collected.")
    for c in manifest["candidates"]:
        ids = c["identifiers"]
        pdf = c["pdf"]
        lines += [
            f"### {c['rank']}. {c['title']}",
            "",
            f"- PMID: {ids.get('pmid') or 'none'}",
            f"- DOI: {ids.get('doi') or 'none'}",
            f"- PMCID: {ids.get('pmcid') or 'none'}",
            f"- Journal/year: {c.get('journal') or 'unknown'} / {c.get('year') or 'unknown'}",
            f"- Sources: {', '.join(c['sources'])}",
            f"- PDF/OA status: {pdf.get('status', 'not_checked')}",
        ]
        lines += [f"  - {link['source']}: {link['url']}" for link in pdf.get("links", [])]
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def collect(
    query: str | None,
    *,
    limit: int = 10,
    sources: list[str] | None = None,
    year_from: int | None = None,
    year_to: int | None = None,
    fulltext: bool = True,
    max_fulltext: int = 10,
    out: str | None = None,
    markdown: str | None = None,
) -> dict[str, Any]:
    """Multi-source search (PubMed + OpenAlex + Europe PMC) -> dedupe -> PDF links -> Zotero manifest."""
    database = "PubMed/OpenAlex/Europe PMC"
    chosen = list(sources or COLLECT_SOURCES)
    params = {
        "query": query,
        "limit": limit,
        "sources": chosen,
        "year_from": year_from,
        "year_to": year_to,
        "fulltext": fulltext,
        "max_fulltext": max_fulltext,
        "out": out,
        "markdown": markdown,
    }
    if not query or not str(query).strip():
        return _fail(database, params, "INVALID_ARGUMENT", "query is required")
    if limit < 1 or limit > MAX_COLLECT:
        return _fail(database, params, "INVALID_ARGUMENT", f"limit must be 1-{MAX_COLLECT}")
    unknown = [s for s in chosen if s not in COLLECT_SOURCES]
    if unknown:
        return _fail(database, params, "INVALID_ARGUMENT", f"unknown sources: {', '.join(unknown)}")
    if max_fulltext < 0:
        return _fail(database, params, "INVALID_ARGUMENT", "max_fulltext must be >= 0")
    query = str(query).strip()
    size = min(limit, http.MAX_PAGE_SIZE)
    convert = {"pubmed": _from_pubmed, "openalex": _from_openalex, "europepmc": _from_epmc}
    per_source: dict[str, list[dict[str, Any]]] = {}
    source_counts: dict[str, dict[str, Any]] = {}
    for name in chosen:
        result = _run_source(name, query, size, year_from, year_to)
        per_source[name] = [convert[name](r) for r in result.get("records") or []]
        source_counts[name] = {
            "status": result["status"],
            "returned": len(per_source[name]),
            "total_available": (result.get("pagination") or {}).get("total"),
            "error": result.get("error"),
        }
    if all(c["status"] == "error" for c in source_counts.values()):
        first = next(iter(source_counts.values()))["error"]
        result = _fail(database, params, first["code"], f"every source failed: {first['message']}")
        result["source_counts"] = source_counts
        return result
    hits: list[tuple[str, dict[str, Any]]] = []
    for i in range(size):
        for name in chosen:
            if i < len(per_source[name]):
                hits.append((name, per_source[name][i]))
    merged = _merge(hits)
    if year_from or year_to:
        merged = [
            h
            for h in merged
            if h.get("year") is None or ((year_from or 0) <= int(h["year"]) <= (year_to or 9999))
        ]
    ranked = merged[:limit]
    cap = max(0, min(max_fulltext, len(ranked))) if fulltext else 0
    candidates = [_candidate(hit, rank, _pdf_links(hit, rank <= cap)) for rank, hit in enumerate(ranked, start=1)]
    manifest = {
        "schema_version": MANIFEST_SCHEMA,
        "command": "collect",
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "query": query,
        "workflow": {
            "writes_zotero": False,
            "default": "candidate_review_first",
            "pdf_strategy": "zotero_find_available_pdf_first_then_oa_fallback",
        },
        "search": {
            "dispatch_sources": chosen,
            "year_from": year_from,
            "year_to": year_to,
            "fulltext_lookup": fulltext,
            "max_fulltext": cap,
            "unpaywall": bool(unpaywall_email()),
            "unique_results": len(merged),
            "source_counts": source_counts,
        },
        "candidates": candidates,
        "zotero_import_plan": [_zotero_plan_row(c) for c in candidates],
    }
    paths: dict[str, str] = {}
    if out:
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        paths["manifest_path"] = str(Path(out).resolve())
    if markdown:
        Path(markdown).parent.mkdir(parents=True, exist_ok=True)
        Path(markdown).write_text(manifest_markdown(manifest), encoding="utf-8")
        paths["markdown_path"] = str(Path(markdown).resolve())
    pagination = {"total": len(merged), "page_size": limit, "has_more": len(merged) > len(ranked)}
    summary = [
        {
            "rank": c["rank"],
            "id": c["id"],
            "title": c["title"],
            "year": c["year"],
            "identifiers": c["identifiers"],
            "sources": c["sources"],
            "pdf_status": c["pdf"]["status"],
            "pdf_links": [link["url"] for link in c["pdf"]["links"]],
        }
        for c in candidates
    ]
    result = http.make_result(
        status="ok" if candidates else "empty",
        records=summary,
        query_parameters=params,
        pagination=pagination,
        database=database,
    )
    result.update(paths)
    result["source_counts"] = source_counts
    if not out:
        result["manifest"] = manifest
    return result
