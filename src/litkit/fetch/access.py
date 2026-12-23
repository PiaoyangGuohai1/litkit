"""Article-level public access discovery (Crossref + OpenAlex landing/PDF candidates; never bypasses publisher controls)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import urllib.parse
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from ..search import http

ALLOWED_SOURCES = ("crossref", "openalex")


class PublisherPageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.pdf_urls: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "meta" and (values.get("name") or "").lower() == "citation_pdf_url":
            content = values.get("content")
            if content:
                self.pdf_urls.append(content)
        if tag == "a":
            href = values.get("href")
            if href and ".pdf" in href.lower():
                self.pdf_urls.append(href)


def _doi(value: str) -> str | None:
    return http.clean_doi(value)


def _pmid(value: str) -> str | None:
    token = value.strip()
    return token if http.PMID_RE.match(token) else None


def _url_list(values: list[Any]) -> list[str]:
    return list(
        dict.fromkeys(
            str(value)
            for value in values
            if isinstance(value, str) and value.startswith(("http://", "https://"))
        )
    )


def _openalex(identifier: str) -> tuple[dict[str, Any] | None, str | None]:
    key = f"doi:{_doi(identifier)}" if _doi(identifier) else f"pmid:{_pmid(identifier)}"
    url = f"{http.OPENALEX}/works/{urllib.parse.quote(key, safe=':')}"
    query = urllib.parse.urlencode(http.openalex_params())
    if query:
        url = f"{url}?{query}"
    status, body, error = http.http_get(url, timeout=45.0)
    if error:
        return None, "not_found" if status == 404 else error
    try:
        work = json.loads(body)
    except json.JSONDecodeError:
        return None, "OpenAlex did not return JSON"
    return work if isinstance(work, dict) else None, None


def _crossref(doi: str) -> tuple[dict[str, Any] | None, str | None]:
    url = f"{http.CROSSREF}/{urllib.parse.quote(doi, safe='')}"
    status, body, error = http.http_get(url, timeout=45.0)
    if error:
        return None, "not_found" if status == 404 else error
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return None, "Crossref did not return JSON"
    message = payload.get("message")
    return message if isinstance(message, dict) else None, None


def _publisher_links(crossref: dict[str, Any]) -> list[str]:
    links: list[str] = []
    for link in crossref.get("link") or []:
        if not isinstance(link, dict):
            continue
        url = link.get("URL")
        if not isinstance(url, str):
            continue
        match = re.search(r"PII:([A-Z0-9()_-]+)", url, re.I)
        if match:
            pii = match.group(1)
            links.extend(
                [
                    f"https://www.sciencedirect.com/science/article/pii/{pii}",
                    f"https://www.cell.com/cell/fulltext/{pii}",
                ]
            )
    return _url_list(links)


def _classify_http(status: int, content_type: str | None, body: bytes, error: str | None) -> str:
    if status in {401, 403, 429}:
        return "forbidden_or_challenge"
    if error and status == 0:
        return "network_error"
    if body.startswith(b"%PDF"):
        return "pdf"
    text = body[:4096].decode("utf-8", errors="ignore").lower()
    if any(token in text for token in ("captcha", "cloudflare", "challenge", "verify you are human")):
        return "challenge"
    if any(token in text for token in ("sign in", "login", "purchase access", "institutional access")):
        return "login_or_paywall"
    if content_type == "application/pdf":
        return "invalid_pdf"
    return "html_or_unknown"


def _download(url: str, outdir: str, stem: str) -> dict[str, Any]:
    try:
        status, body, content_type, error = http.http_get_bytes(url)
    except (OSError, ValueError) as exc:
        status, body, content_type, error = 0, b"", None, str(exc)
    classification = _classify_http(status, content_type, body, error)
    blocked = classification in {"forbidden_or_challenge", "challenge", "login_or_paywall"}
    result: dict[str, Any] = {
        "selected_url": url,
        "download_status": "blocked" if blocked else "failed",
        "http_status": status or None,
        "content_type": content_type,
        "saved_path": None,
        "sha256": None,
        "reason": error or classification,
        "evidence": classification,
    }
    if classification != "pdf":
        return result
    path = Path(outdir) / f"access_{re.sub(r'[^A-Za-z0-9._-]+', '_', stem)}.pdf"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".litkit-", dir=path.parent) as stage_dir:
            staged = Path(stage_dir) / "payload"
            staged.write_bytes(body)
            os.link(staged, path)
    except OSError as exc:
        result["reason"] = f"save_failed: {exc}"
        return result
    result.update(
        download_status="downloaded",
        saved_path=str(path),
        sha256=hashlib.sha256(body).hexdigest(),
        reason=None,
    )
    return result


def _publisher_page_candidates(url: str) -> tuple[list[str], str | None]:
    status, body, error = http.http_get(url, timeout=10.0)
    classification = _classify_http(status, None, body.encode("utf-8"), error)
    if classification in {"forbidden_or_challenge", "challenge", "login_or_paywall"}:
        return [], classification
    if error or status < 200 or status >= 300:
        return [], error or f"HTTP {status}"
    parser = PublisherPageParser()
    parser.feed(body)
    return _url_list([urllib.parse.urljoin(url, candidate) for candidate in parser.pdf_urls]), None


def discover_access(
    ids: list[str],
    *,
    outdir: str | None = None,
    download_pdf: bool = False,
    sources: list[str] | None = None,
) -> dict[str, Any]:
    """Discover article-level public routes; never bypasses publisher controls or CAPTCHAs."""
    selected_sources = sources or list(ALLOWED_SOURCES)
    params = {"ids": ids, "outdir": outdir, "download_pdf": download_pdf, "sources": selected_sources}
    if not ids or len(ids) > http.MAX_FETCH:
        return http.make_result(
            status="error",
            error=http.make_error("INVALID_ARGUMENT", "ids is required and at most 5 ids are allowed"),
            query_parameters=params,
            database="Article access",
        )
    if download_pdf and not outdir:
        return http.make_result(
            status="error",
            error=http.make_error("INVALID_ARGUMENT", "outdir is required when download_pdf is true"),
            query_parameters=params,
            database="Article access",
        )
    if any(source not in ALLOWED_SOURCES for source in selected_sources):
        return http.make_result(
            status="error",
            error=http.make_error("INVALID_ARGUMENT", "sources must be crossref and/or openalex"),
            query_parameters=params,
            database="Article access",
        )
    records: list[dict[str, Any]] = []
    for raw in ids:
        token = str(raw).strip()
        doi = _doi(token)
        pmid = _pmid(token)
        if not doi and not pmid:
            return http.make_result(
                status="error",
                error=http.make_error("INVALID_ARGUMENT", f"not a DOI or PMID: {raw}{http.id_hint(raw)}"),
                query_parameters=params,
                database="Article access",
            )
        crossref: dict[str, Any] = {}
        openalex: dict[str, Any] = {}
        reasons: list[str] = []
        candidate_urls: list[str] = []
        landing_urls: list[str] = []
        if doi and "crossref" in selected_sources:
            crossref_result, error = _crossref(doi)
            crossref = crossref_result or {}
            if error:
                reasons.append(f"crossref:{error}")
            if crossref:
                landing_urls.extend(_publisher_links(crossref))
                for link in crossref.get("link") or []:
                    if not isinstance(link, dict):
                        continue
                    url = link.get("URL")
                    if not isinstance(url, str):
                        continue
                    if (
                        str(link.get("content-type") or "").lower() == "application/pdf"
                        or str(link.get("type") or "").lower() == "full-text"
                    ):
                        candidate_urls.append(url)
                    else:
                        landing_urls.append(url)
        if "openalex" in selected_sources:
            openalex_result, error = _openalex(token)
            openalex = openalex_result or {}
            if error:
                reasons.append(f"openalex:{error}")
            if openalex:
                oa = openalex.get("best_oa_location") or {}
                locations = openalex.get("locations") or []
                for location in [oa, *locations]:
                    if isinstance(location, dict):
                        pdf_url = location.get("pdf_url")
                        landing_url = location.get("landing_page_url")
                        if isinstance(pdf_url, str):
                            candidate_urls.append(pdf_url)
                        if isinstance(landing_url, str):
                            landing_urls.append(landing_url)
        candidate_urls = _url_list(candidate_urls)
        landing_urls = _url_list(landing_urls)
        page_reasons: list[str] = []
        publisher_candidates: list[str] = []
        if not candidate_urls:
            seen_hosts: set[str] = set()
            for landing_url in landing_urls:
                host = urllib.parse.urlsplit(landing_url).netloc.lower()
                if host in seen_hosts:
                    continue
                seen_hosts.add(host)
                found, page_reason = _publisher_page_candidates(landing_url)
                publisher_candidates.extend(found)
                if page_reason:
                    page_reasons.append(f"publisher_page:{page_reason}")
        candidate_urls = _url_list([*candidate_urls, *publisher_candidates])
        journal_oa = (openalex.get("open_access") or {}).get("oa_status") if openalex else None
        if candidate_urls:
            article_access = "public_pdf"
            access_state = "candidate_pdf"
            route = "publisher_pdf" if publisher_candidates else "repository_pdf"
        elif page_reasons:
            article_access, access_state, route = "possibly_open", "manual_worklist", "publisher_page"
        elif landing_urls:
            article_access, access_state, route = "public_landing_page", "landing_page_only", "publisher_page"
        else:
            article_access, access_state, route = "none", "not_found", None
        record: dict[str, Any] = {
            "id": token,
            "doi": doi,
            "pmid": pmid,
            "title": (openalex or {}).get("title") or (crossref.get("title") or [None])[0],
            "journal_oa_status": journal_oa,
            "article_access": article_access,
            "access_state": access_state,
            "access_route": route,
            "candidate_urls": candidate_urls,
            "landing_page_urls": landing_urls,
            "selected_url": None,
            "download_status": "not_requested" if not download_pdf else "not_attempted",
            "saved_path": None,
            "sha256": None,
            "http_status": None,
            "content_type": None,
            "reason": (
                "; ".join([*reasons, *page_reasons])
                if reasons or page_reasons
                else ("no_public_route" if not candidate_urls and not landing_urls else None)
            ),
            "evidence": {
                "sources": selected_sources,
                "crossref_links": bool(crossref),
                "openalex_locations": bool(openalex.get("locations") if openalex else False),
            },
        }
        if download_pdf and candidate_urls:
            attempts: list[dict[str, Any]] = []
            download: dict[str, Any] = {}
            for candidate in candidate_urls:
                try:
                    download = _download(candidate, outdir or "", doi or pmid or token)
                except (OSError, ValueError) as exc:
                    download = {
                        "selected_url": candidate,
                        "download_status": "failed",
                        "http_status": None,
                        "content_type": None,
                        "saved_path": None,
                        "sha256": None,
                        "reason": str(exc),
                        "evidence": "download_exception",
                    }
                attempts.append({"url": candidate, "status": download["download_status"], "reason": download["reason"]})
                if download["download_status"] == "downloaded":
                    record.update(download)
                    record["access_state"] = "downloaded"
                    break
            else:
                record.update(download)
                record["access_state"] = (
                    "manual_worklist" if any(a["status"] == "blocked" for a in attempts) else "download_failed"
                )
                record["reason"] = "; ".join(f"{a['url']}: {a['reason']}" for a in attempts)
            record["download_attempts"] = attempts
        records.append(record)
    for record in records:
        http.append_manifest(outdir, {"channel": "literature_access_discover", **record})
    status = (
        "ok"
        if any(record["access_state"] in {"candidate_pdf", "landing_page_only", "downloaded"} for record in records)
        else "empty"
    )
    return http.make_result(
        status=status,
        records=records,
        source_url="https://api.crossref.org/works + https://api.openalex.org/works",
        query_parameters=params,
        database="Article access",
    )
