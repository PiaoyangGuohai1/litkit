"""OpenAlex search, full texts and batch DOI resolution."""

from __future__ import annotations

import json
import urllib.parse
from typing import Any

from ..client import (
    _pmc_s3_pdf_url as pmc_s3_pdf_url,
    bare_doi, extract_pmcid, oa_fetch, openalex_id, openalex_page, openalex_search,
    pmid_digits, snippet_from_inverted_index,
)
from . import http


def resolve_work_ids(dois: list[str]) -> dict[str, dict[str, Any]]:
    """Batch-resolve DOIs to {lower_doi: {pmid, pmcid, title, year}} via one OpenAlex filter call."""
    cleaned: list[str] = []
    for raw in dois:
        doi = http.clean_doi(raw)
        if doi and not doi.lower().startswith("10.48550/arxiv."):
            cleaned.append(doi)
    cleaned = list(dict.fromkeys(cleaned))
    if not cleaned:
        return {}
    mapping: dict[str, dict[str, Any]] = {}
    for start in range(0, len(cleaned), 25):
        batch = cleaned[start : start + 25]
        doi_filter = "|".join(f"https://doi.org/{d}" for d in batch)
        qs = {
            "filter": f"doi:{doi_filter}",
            "select": "doi,ids,title,publication_year",
            "per-page": len(batch),
            **http.openalex_params(),
        }
        status, body, err = http.http_get(f"{http.OPENALEX}/works?{urllib.parse.urlencode(qs)}", timeout=30.0)
        if err or status != 200:
            continue
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            continue
        for work in parsed.get("results") or []:
            if not isinstance(work, dict):
                continue
            ids_map = work.get("ids") if isinstance(work.get("ids"), dict) else {}
            doi = bare_doi(ids_map.get("doi") or work.get("doi"))
            if not doi:
                continue
            mapping[doi.lower()] = {
                "doi": doi,
                "pmid": pmid_digits(ids_map.get("pmid")),
                "pmcid": extract_pmcid(work),
                "title": work.get("title"),
                "year": work.get("publication_year"),
            }
    return mapping
