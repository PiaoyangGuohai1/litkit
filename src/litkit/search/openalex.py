"""OpenAlex keyword search and OA PDF locate/download."""

from __future__ import annotations

import json
import os
import re
import urllib.parse
from pathlib import Path
from typing import Any

from . import http

OPENALEX_SNIPPET_CAP = 300


def _oa_lookup_key(identifier: str) -> str | None:
    value = identifier.strip()
    for prefix in ("https://doi.org/", "http://doi.org/", "doi:"):
        if value.lower().startswith(prefix):
            value = value[len(prefix) :]
            break
    if http.DOI_RE.match(value):
        return f"doi:{value}"
    if http.PMID_RE.match(value):
        return f"pmid:{value}"
    return None


def pmc_s3_pdf_url(pmcid: str) -> str | None:
    """Resolve latest main PDF URL in the PMC Open Access S3 bucket."""
    pid = http.normalize_pmcid(pmcid)
    if not pid:
        return None
    prefix = urllib.parse.quote(f"{pid}.", safe="")
    _, body, err = http.http_get(
        f"{http.PMC_AWS}/?list-type=2&prefix={prefix}&max-keys=1000",
        timeout=45.0,
    )
    if err:
        return None
    keys = re.findall(rf"<Key>({re.escape(pid)}\.(\d+)/{re.escape(pid)}\.\2\.pdf)</Key>", body)
    if not keys:
        return None
    return f"{http.PMC_AWS}/{max(keys, key=lambda k: int(k[1]))[0]}"


def _oa_candidates(work: dict[str, Any], best: str | None, locations: list[str]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    pmcid = ((work.get("ids") or {}).get("pmcid") or "").rstrip("/").rsplit("/", 1)[-1]
    if pmcid and (s3 := pmc_s3_pdf_url(pmcid)):
        out.append(("pmc_s3", s3))
    key = os.environ.get("OPENALEX_API_KEY") or http.openalex_params().get("api_key")
    wid = str(work.get("id") or "").rstrip("/").rsplit("/", 1)[-1]
    if key and wid and (work.get("has_content") or {}).get("pdf"):
        out.append(("openalex_content", f"{http.OPENALEX_CONTENT}/works/{wid}.pdf?api_key={urllib.parse.quote(key)}"))
    out += [("openalex_location", u) for u in ([best] if best else []) + locations]
    seen: set[str] = set()
    return [(c, u) for c, u in out if not (u in seen or seen.add(u))]


def _oa_pdf_name(record_id: str, doi: str | None) -> str:
    base = doi or record_id
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("_")
    return f"oa_{safe}.pdf"


def openalex_id(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    token = value.strip().rstrip("/").rsplit("/", 1)[-1]
    return token or None


def bare_doi(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    doi = value.strip().removeprefix("https://doi.org/").removeprefix("http://doi.org/")
    return doi or None


def pmid_digits(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    token = value.strip().rstrip("/").rsplit("/", 1)[-1]
    return token if http.PMID_RE.match(token) else None


def snippet_from_inverted_index(index: Any) -> str | None:
    if not isinstance(index, dict) or not index:
        return None
    placed: dict[int, str] = {}
    for word, positions in index.items():
        if not isinstance(positions, list):
            continue
        for pos in positions:
            if isinstance(pos, int) and pos >= 0 and pos not in placed:
                placed[pos] = str(word)
    if not placed:
        return None
    text = " ".join(" ".join(placed[i] for i in sorted(placed)).split())
    if not text:
        return None
    return text if len(text) <= OPENALEX_SNIPPET_CAP else text[:OPENALEX_SNIPPET_CAP].rstrip()


def _openalex_search_record(work: dict[str, Any]) -> dict[str, Any]:
    ids_map = work.get("ids") if isinstance(work.get("ids"), dict) else {}
    oa = work.get("open_access") if isinstance(work.get("open_access"), dict) else {}
    primary = work.get("primary_location") if isinstance(work.get("primary_location"), dict) else {}
    source = primary.get("source") if isinstance(primary.get("source"), dict) else {}
    best = work.get("best_oa_location") if isinstance(work.get("best_oa_location"), dict) else {}
    title = work.get("title") or work.get("display_name")
    return {
        "title": title or None,
        "identifiers": {
            "openalex_id": openalex_id(ids_map.get("openalex") or work.get("id")),
            "doi": bare_doi(ids_map.get("doi") or work.get("doi")),
            "pmid": pmid_digits(ids_map.get("pmid")),
        },
        "year": work.get("publication_year"),
        "journal": source.get("display_name") or None,
        "type": work.get("type"),
        "is_oa": oa.get("is_oa"),
        "oa_status": oa.get("oa_status"),
        "snippet": snippet_from_inverted_index(work.get("abstract_inverted_index")),
        "pdf_url": best.get("pdf_url") or None,
    }


def openalex_search(query: str | None = None, *, page_size: int = 10) -> dict[str, Any]:
    """Search OpenAlex works by keyword (one page; no downloads)."""
    params = {"query": query, "page_size": page_size}
    source = f"{http.OPENALEX}/works"
    if not query or not str(query).strip():
        return http.make_result(
            status="error",
            error=http.make_error("INVALID_ARGUMENT", "query is required"),
            query_parameters=params,
            database="OpenAlex",
        )
    if page_size < 1 or page_size > http.MAX_PAGE_SIZE:
        return http.make_result(
            status="error",
            error=http.make_error("INVALID_ARGUMENT", f"page_size must be 1-{http.MAX_PAGE_SIZE}"),
            query_parameters=params,
            database="OpenAlex",
        )
    term = str(query).strip()
    qs: dict[str, Any] = {"search": term, "per-page": page_size, "page": 1, **http.openalex_params()}
    status, body, err = http.http_get(f"{source}?{urllib.parse.urlencode(qs)}")
    if err:
        return http.make_result(
            status="error",
            error=http.make_error("HTTP_ERROR" if status else "NETWORK_ERROR", err),
            source_url=source,
            query_parameters=params,
            database="OpenAlex",
        )
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        return http.make_result(
            status="error",
            error=http.make_error("INVALID_RESPONSE", "OpenAlex did not return JSON"),
            source_url=source,
            query_parameters=params,
            database="OpenAlex",
        )
    results = [item for item in (parsed.get("results") or []) if isinstance(item, dict)]
    meta = parsed.get("meta") if isinstance(parsed.get("meta"), dict) else {}
    raw_total = meta.get("count")
    try:
        total = int(raw_total) if raw_total is not None else len(results)
    except (TypeError, ValueError):
        total = len(results)
    pagination = {"total": total, "page_size": page_size, "has_more": total > len(results)}
    if not results:
        return http.make_result(
            status="empty",
            source_url=source,
            query_parameters=params,
            pagination=pagination,
            database="OpenAlex",
        )
    return http.make_result(
        status="ok",
        records=[_openalex_search_record(item) for item in results],
        source_url=source,
        query_parameters=params,
        pagination=pagination,
        database="OpenAlex",
    )


def oa_fetch(
    ids: list[str],
    *,
    outdir: str | None = None,
    download_pdf: bool = False,
) -> dict[str, Any]:
    """Locate OpenAlex OA locations by DOI/PMID and optionally download verified OA PDFs."""
    outdir = http.resolve_outdir(outdir)
    params = {"ids": ids, "outdir": outdir, "download_pdf": download_pdf}
    if not ids:
        return http.make_result(
            status="error",
            error=http.make_error("INVALID_ARGUMENT", "ids is required"),
            query_parameters=params,
        )
    if len(ids) > http.MAX_FETCH:
        return http.make_result(
            status="error",
            error=http.make_error("INVALID_ARGUMENT", f"at most {http.MAX_FETCH} ids"),
            query_parameters=params,
        )
    if download_pdf and not outdir:
        return http.make_result(
            status="error",
            error=http.make_error("INVALID_ARGUMENT", "outdir is required when download_pdf is true"),
            query_parameters=params,
        )
    records: list[dict[str, Any]] = []
    for raw_id in ids:
        lookup = _oa_lookup_key(str(raw_id))
        if not lookup:
            return http.make_result(
                status="error",
                error=http.make_error("INVALID_ARGUMENT", f"not a DOI or PMID: {raw_id}{http.id_hint(raw_id)}"),
                query_parameters=params,
            )
        url = f"{http.OPENALEX}/works/{urllib.parse.quote(lookup, safe=':')}"
        query = urllib.parse.urlencode(http.openalex_params())
        if query:
            url = f"{url}?{query}"
        http_status, body, err = http.http_get(url, timeout=45.0)
        if err:
            reason = "not_found" if http_status == 404 else "fetch_failed"
            records.append(
                {
                    "id": str(raw_id),
                    "doi": None,
                    "pmid": None,
                    "title": None,
                    "is_oa": None,
                    "oa_status": None,
                    "pdf_url": None,
                    "pdf_locations": [],
                    "landing_page": None,
                    "reason": reason,
                    "error": http.make_error("HTTP_ERROR", err),
                    "pdf_status": "not_requested" if not download_pdf else "error",
                    "pdf_path": None,
                }
            )
            continue
        try:
            work = json.loads(body)
        except json.JSONDecodeError:
            return http.make_result(
                status="error",
                error=http.make_error("INVALID_RESPONSE", "OpenAlex did not return JSON"),
                source_url=url,
                query_parameters=params,
            )
        oa = work.get("open_access") or {}
        ids_map = work.get("ids") or {}
        doi = bare_doi(ids_map.get("doi") or work.get("doi"))
        pmid = pmid_digits(ids_map.get("pmid"))
        locations = work.get("locations") or []
        pdf_locations = [
            loc.get("pdf_url")
            for loc in locations
            if isinstance(loc, dict) and loc.get("pdf_url")
        ]
        best = (work.get("best_oa_location") or {}).get("pdf_url")
        if best and best in pdf_locations:
            pdf_locations.remove(best)
        candidates = ([best] if best else []) + pdf_locations
        best_landing = (work.get("best_oa_location") or {}).get("landing_page_url")
        pdf_path = None
        pdf_err = None
        pdf_via = None
        attempts: list[dict[str, Any]] = []
        if download_pdf:
            for channel, candidate in _oa_candidates(work, best, pdf_locations):
                pdf_bytes, tried = http.download_pdf_bytes(candidate)
                attempts += [{"channel": channel, **t} for t in tried]
                if pdf_bytes is None:
                    pdf_err = tried[-1]["error"] if tried else "download_failed"
                    continue
                pdf_path = str(Path(outdir) / _oa_pdf_name(str(raw_id), doi))  # type: ignore[arg-type]
                Path(outdir).mkdir(parents=True, exist_ok=True)  # type: ignore[arg-type]
                Path(pdf_path).write_bytes(pdf_bytes)
                pdf_err, pdf_via = None, channel
                break
            if pdf_path is None and pdf_err is None:
                pdf_err = "no_pdf_location"
        records.append(
            {
                "id": str(raw_id),
                "doi": doi,
                "pmid": pmid,
                "title": work.get("title"),
                "is_oa": oa.get("is_oa"),
                "oa_status": oa.get("oa_status"),
                "pdf_url": best,
                "pdf_locations": candidates,
                "landing_page": best_landing,
                "reason": None,
                "pdf_status": (
                    "not_requested"
                    if not download_pdf
                    else ("downloaded" if pdf_path else "not_available")
                ),
                "pdf_path": pdf_path,
                **({"pdf_via": pdf_via, "pdf_attempts": attempts} if download_pdf else {}),
                **({"pdf_error": pdf_err} if download_pdf and pdf_err else {}),
            }
        )
    for rec in records:
        http.append_manifest(
            outdir,
            {
                "channel": "openalex",
                "pmid": rec.get("pmid"),
                "pmcid": None,
                "doi": rec.get("doi"),
                "has_body": None,
                "reason": rec.get("reason"),
                "via": "openalex",
                "oa_status": rec.get("oa_status"),
                "saved_path": None,
                "pdf_status": rec.get("pdf_status"),
                "pdf_path": rec.get("pdf_path"),
            },
        )
    if any(rec.get("pdf_status") == "downloaded" for rec in records):
        status, error = "ok", None
    elif any(rec.get("reason") == "fetch_failed" for rec in records):
        status, error = "error", http.make_error("HTTP_ERROR", "OpenAlex fetch failed")
    elif all(rec.get("reason") == "not_found" for rec in records):
        status, error = "empty", None
    else:
        status, error = "ok", None
    return http.make_result(
        status=status,
        records=records,
        source_url=f"{http.OPENALEX}/works",
        query_parameters=params,
        error=error,
    )
