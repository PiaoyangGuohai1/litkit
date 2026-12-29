"""Portable PubMed, Europe PMC and OpenAlex client.

Search uses NCBI E-utilities esearch + esummary + elink (batch PMC map).
OA full text tries the PMC AWS article-dataset XML first, then PMC efetch, then Europe PMC fullTextXML.
OA PDFs use the PMC Article Dataset on AWS.
OpenAlex keyword search is a separate one-page works query and does not download.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# File-based clients load this module alone. Keep the portable queries inline.
EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
OPENALEX = "https://api.openalex.org"
MAX_PAGE_SIZE = 50
PMID_RE = re.compile(r"^\d{1,12}$")
SEARCH_ABSTRACT_CAP = 500
OPENALEX_SNIPPET_CAP = 300
SOURCES = ("pubmed", "openalex")
SEARCH_TOOL = {
    "name": "litkit_search",
    "description": "Search PubMed or OpenAlex and return one page in the database's original order.",
    "inputSchema": {
        "type": "object",
        "additionalProperties": False,
        "required": ["query"],
        "properties": {
            "query": {"type": "string", "minLength": 1, "maxLength": 512},
            "source": {"type": "string", "enum": list(SOURCES), "default": "pubmed"},
            "limit": {"type": "integer", "minimum": 1, "maximum": MAX_PAGE_SIZE, "default": 10},
        },
    },
    "annotations": {"readOnlyHint": True, "openWorldHint": True},
}


def make_error(code: str, message: str) -> dict[str, str]:
    return {"code": code, "message": message}


def query_page(arguments: dict, *, pubmed, openalex, before_lookup=None) -> dict:
    """Validate the shared CLI/MCP read-only request before dispatch."""
    if not isinstance(arguments, dict) or arguments.keys() - SEARCH_TOOL["inputSchema"]["properties"].keys():
        raise ValueError("Expected query, optional source and limit")
    query = arguments.get("query")
    limit = arguments.get("limit", 10)
    source = arguments.get("source", "pubmed")
    if not isinstance(query, str) or not query.strip() or len(query) > 512:
        raise ValueError("query must contain 1-512 characters and cannot be blank")
    if type(limit) is not int or not 1 <= limit <= MAX_PAGE_SIZE:
        raise ValueError(f"limit must be an integer from 1 to {MAX_PAGE_SIZE}")
    if source not in SOURCES:
        raise ValueError("source must be pubmed or openalex")
    lookup = pubmed if source == "pubmed" else openalex
    if before_lookup:
        before_lookup()
    try:
        return lookup(query, page_size=limit)
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
        return {"status": "error", "error": make_error("INVALID_RESPONSE", "Invalid search response")}
    except OSError:
        return {"status": "error", "error": _request_error(0)}


def query_stdin(stream, source: str, *, pubmed, openalex) -> tuple[dict, int]:
    """The subcommand selects the database. Never accept a second route from stdin."""
    try:
        raw = stream.read(8193)
        if len(raw) > 8192:
            raise ValueError("Request too large")
        body = json.loads(raw)
        if not isinstance(body, dict) or "source" in body:
            raise ValueError("Expected query and optional limit")
        data = query_page({**body, "source": source}, pubmed=pubmed, openalex=openalex)
    except (ValueError, RecursionError):
        error = make_error("INVALID_ARGUMENT", "Expected JSON with query and optional integer limit")
        return {"status": "error", "error": error}, 2
    return data, int(data.get("status") == "error")


def _request_error(status: int) -> dict[str, str]:
    # Error bodies can echo a request URL and its credentials.
    if status:
        return make_error("HTTP_ERROR", f"HTTP {status}")
    return make_error("NETWORK_ERROR", "Network request failed")


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _text_of(el: ET.Element | None) -> str:
    if el is None:
        return ""
    return " ".join("".join(el.itertext()).split())


def article_ids(raw: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in raw.get("articleids") or []:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("idtype") or "").lower()
        value = str(item.get("value") or "").strip()
        if kind and value:
            out[kind] = value
    return out


def elink_pmc_map(payload: dict[str, Any]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for linkset in payload.get("linksets") or []:
        ids = [str(x) for x in (linkset.get("ids") or [])]
        pmc_ids: list[str] = []
        for db in linkset.get("linksetdbs") or []:
            name = str(db.get("linkname") or "")
            if name and name != "pubmed_pmc":
                continue
            for link in db.get("links") or []:
                if isinstance(link, dict):
                    pmc_ids.append(str(link.get("id") or ""))
                else:
                    pmc_ids.append(str(link))
        if len(ids) == 1 and pmc_ids:
            mapping[ids[0]] = f"PMC{pmc_ids[0].removeprefix('PMC')}"
        elif len(ids) == len(pmc_ids):
            for pmid, pmc in zip(ids, pmc_ids, strict=False):
                mapping[pmid] = f"PMC{str(pmc).removeprefix('PMC')}"
    return mapping


def _pubmed_abstracts(ids: list[str], eutils) -> dict[str, str]:
    status, body, err = eutils(
        "efetch",
        {"db": "pubmed", "id": ",".join(ids), "rettype": "abstract", "retmode": "xml"},
    )
    if err or not body.strip().startswith("<"):
        return {}
    try:
        root = ET.fromstring(body.strip())
    except ET.ParseError:
        return {}
    out: dict[str, str] = {}
    for article in root.iter():
        if _local(article.tag) not in {"PubmedArticle", "PubmedBookArticle"}:
            continue
        pmid = ""
        bits: list[str] = []
        for el in article.iter():
            name = _local(el.tag)
            if name == "PMID" and not pmid:
                pmid = (el.text or "").strip()
            elif name == "AbstractText":
                text = _text_of(el)
                if text:
                    bits.append(text)
        if pmid and bits:
            out[pmid] = " ".join(bits)[:SEARCH_ABSTRACT_CAP]
    return out


def pubmed_page(query: str | None, page_size: int, *, eutils, normalize_pmcid, result) -> dict[str, Any]:
    """Search PubMed via NCBI E-utilities (esearch + esummary + elink PMC map + abstracts)."""
    params = {"query": query, "page_size": page_size}
    if not query or not str(query).strip():
        return result(
            status="error",
            error=make_error("INVALID_ARGUMENT", "query is required"),
            query_parameters=params,
        )
    if type(page_size) is not int or not 1 <= page_size <= MAX_PAGE_SIZE:
        return result(
            status="error",
            error=make_error("INVALID_ARGUMENT", f"page_size must be 1-{MAX_PAGE_SIZE}"),
            query_parameters=params,
        )
    term = str(query).strip()
    status, body, err = eutils(
        "esearch",
        {"db": "pubmed", "term": term, "retmode": "json", "retmax": page_size},
    )
    source = f"{EUTILS}/esearch.fcgi"
    if err:
        return result(
            status="error",
            error=_request_error(status),
            source_url=source,
            query_parameters=params,
        )
    try:
        page = json.loads(body)["esearchresult"]
        ids = page["idlist"]
        total = int(page["count"])
        if not isinstance(ids, list) or not all(PMID_RE.fullmatch(str(i)) for i in ids) or total < len(ids):
            raise ValueError
        ids = [str(i) for i in ids]
    except (KeyError, TypeError, ValueError, OverflowError):
        return result(
            status="error",
            error=make_error("INVALID_RESPONSE", "Invalid PubMed search page"),
            source_url=source,
            query_parameters=params,
        )
    pagination = {"total": total, "page_size": page_size, "has_more": total > len(ids)}
    if not ids:
        return result(
            status="empty",
            source_url=source,
            query_parameters=params,
            pagination=pagination,
        )
    status, summary_body, err = eutils(
        "esummary",
        {"db": "pubmed", "id": ",".join(ids), "retmode": "json"},
    )
    if err:
        return result(
            status="error",
            error=_request_error(status),
            source_url=f"{EUTILS}/esummary.fcgi",
            query_parameters=params,
            pagination=pagination,
        )
    try:
        summary_result = json.loads(summary_body)["result"]
        if not all(isinstance(summary_result[i], dict) for i in ids):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        return result(
            status="error",
            error=make_error("INVALID_RESPONSE", "Invalid PubMed summary"),
            source_url=f"{EUTILS}/esummary.fcgi",
            query_parameters=params,
            pagination=pagination,
        )
    _, elink_body, elink_err = eutils(
        "elink",
        {
            "dbfrom": "pubmed",
            "db": "pmc",
            "id": ",".join(ids),
            "retmode": "json",
            "linkname": "pubmed_pmc",
        },
    )
    pmc_map: dict[str, str] = {}
    if not elink_err:
        try:
            pmc_map = elink_pmc_map(json.loads(elink_body))
        except (AttributeError, TypeError, ValueError):
            pmc_map = {}
    abstracts = _pubmed_abstracts(ids, eutils)
    records: list[dict[str, Any]] = []
    for pmid in ids:
        raw = summary_result.get(pmid) or {}
        ids_map = article_ids(raw)
        pmcid = normalize_pmcid(ids_map.get("pmc") or ids_map.get("pmcid")) or pmc_map.get(pmid)
        doi = ids_map.get("doi") or None
        records.append(
            {
                "pmid": pmid,
                "pmcid": pmcid,
                "doi": doi,
                "title": raw.get("title") or None,
                "journal": raw.get("source") or None,
                "pubdate": raw.get("pubdate") or None,
                "abstract": abstracts.get(pmid),
                "oa_xml_candidate": bool(pmcid),
            }
        )
    return result(
        status="ok",
        records=records,
        source_url=source,
        query_parameters=params,
        pagination=pagination,
    )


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
    return token if PMID_RE.match(token) else None


def extract_pmcid(work: dict[str, Any]) -> str | None:
    ids = work.get("ids")
    token = openalex_id(ids.get("pmcid")) if isinstance(ids, dict) else None
    match = re.fullmatch(r"(?:PMC)?(\d+)", token or "", re.I)
    return f"PMC{match[1]}" if match else None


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
    identifiers = {
        "openalex_id": openalex_id(ids_map.get("openalex") or work.get("id")),
        "doi": bare_doi(ids_map.get("doi") or work.get("doi")),
        "pmid": pmid_digits(ids_map.get("pmid")),
    }
    pmcid = extract_pmcid(work)
    if pmcid:
        identifiers["pmcid"] = pmcid
    return {
        "title": title or None,
        "identifiers": identifiers,
        "year": work.get("publication_year"),
        "journal": source.get("display_name") or None,
        "type": work.get("type"),
        "is_oa": oa.get("is_oa"),
        "oa_status": oa.get("oa_status"),
        "snippet": snippet_from_inverted_index(work.get("abstract_inverted_index")),
        "pdf_url": best.get("pdf_url") or None,
    }


def openalex_page(query: str | None, page_size: int, *, get, auth, result) -> dict[str, Any]:
    """Search OpenAlex works by keyword (one page; no downloads)."""
    params = {"query": query, "page_size": page_size}
    source = f"{OPENALEX}/works"
    if not query or not str(query).strip():
        return result(
            status="error",
            error=make_error("INVALID_ARGUMENT", "query is required"),
            query_parameters=params,
            database="OpenAlex",
        )
    if type(page_size) is not int or not 1 <= page_size <= MAX_PAGE_SIZE:
        return result(
            status="error",
            error=make_error("INVALID_ARGUMENT", f"page_size must be 1-{MAX_PAGE_SIZE}"),
            query_parameters=params,
            database="OpenAlex",
        )
    term = str(query).strip()
    qs: dict[str, Any] = {"search": term, "per-page": page_size, "page": 1, **auth()}
    status, body, err = get(f"{source}?{urllib.parse.urlencode(qs)}")
    if err:
        return result(
            status="error",
            error=_request_error(status),
            source_url=source,
            query_parameters=params,
            database="OpenAlex",
        )
    try:
        parsed = json.loads(body)
        results = parsed["results"]
        if not isinstance(results, list) or not all(isinstance(item, dict) for item in results):
            raise ValueError
        meta = parsed.get("meta") or {}
        total = int(meta.get("count", len(results)))
        if total < len(results):
            raise ValueError
    except (KeyError, TypeError, ValueError, OverflowError, AttributeError):
        return result(
            status="error",
            error=make_error("INVALID_RESPONSE", "Invalid OpenAlex search page"),
            source_url=source,
            query_parameters=params,
            database="OpenAlex",
        )
    pagination = {"total": total, "page_size": page_size, "has_more": total > len(results)}
    if not results:
        return result(
            status="empty",
            source_url=source,
            query_parameters=params,
            pagination=pagination,
            database="OpenAlex",
        )
    return result(
        status="ok",
        records=[_openalex_search_record(item) for item in results],
        source_url=source,
        query_parameters=params,
        pagination=pagination,
        database="OpenAlex",
    )


# Public entry points and private names used by existing discovery and fetch clients.
_error = make_error
_article_ids = article_ids
_elink_pmc_map = elink_pmc_map
_openalex_id = openalex_id
_bare_doi = bare_doi
_pmid_digits = pmid_digits
_snippet_from_inverted_index = snippet_from_inverted_index


def search(query: str | None = None, *, page_size: int = 10) -> dict[str, Any]:
    return pubmed_page(query, page_size, eutils=_eutils, normalize_pmcid=_normalize_pmcid, result=_result)


def openalex_search(query: str | None = None, *, page_size: int = 10) -> dict[str, Any]:
    return openalex_page(query, page_size, get=_http_get, auth=_oa_params, result=_result)


EPMC_XML = "https://www.ebi.ac.uk/europepmc/webservices/rest"
PMC_AWS = "https://pmc-oa-opendata.s3.amazonaws.com"
SOURCE_PAGE = "https://pubmed.ncbi.nlm.nih.gov/"
USER_AGENT = "litkit"
MAX_FETCH = 5
ABSTRACT_CAP = 2000
BODY_PREVIEW_CAP = 4000
OPENALEX_CONTENT = "https://content.openalex.org"
DOWNLOAD_TIMEOUT = 120.0  # 单次读写的最长等待；Nature 主文 10–24 MB，代理约 100 KB/s 要几分钟，按间隔算不会被掐断
PROXY_FIRST = ("arxiv.org", "ebi.ac.uk")  # 这些域名先走代理（直连易超时），其余先直连
_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_DEFAULT = urllib.request.build_opener()  # 读 *_proxy 环境变量
_ORIGINAL_URLOPEN = urllib.request.urlopen
PMCID_RE = re.compile(r"^(?:PMC)?(\d+)$", re.I)

_last_ncbi_request = 0.0


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _result(
    *,
    status: str,
    records: list[dict[str, Any]] | None = None,
    error: dict[str, str] | None = None,
    source_url: str | None = None,
    query_parameters: dict[str, Any] | None = None,
    pagination: dict[str, Any] | None = None,
    database: str = "PubMed/Europe PMC",
) -> dict[str, Any]:
    return {
        "status": status,
        "database": database,
        "records": records or [],
        "source_url": source_url,
        "utc_query_time": _utc_now(),
        "version": None,
        "query_parameters": query_parameters or {},
        "pagination": pagination
        or {"total": None, "page_size": None, "has_more": False},
        "error": error,
    }


def _throttle() -> None:
    global _last_ncbi_request
    gap = 0.34 if not os.environ.get("NCBI_API_KEY") else 0.11
    wait = gap - (time.monotonic() - _last_ncbi_request)
    if wait > 0:
        time.sleep(wait)
    _last_ncbi_request = time.monotonic()


RETRY_AFTER_MAX = 30.0  # seconds; a 429 asking for longer is reported, not waited out


def summarize_http_error(status: int, reason: str | None, body: str | bytes = "") -> str:
    """Format an HTTP error cleanly without leaking raw HTML/Cloudflare challenge markup."""
    if isinstance(body, bytes):
        text = body[:4096].decode("utf-8", errors="replace")
    else:
        text = body[:4096]
    stripped = text.strip()
    low = stripped.lower()
    is_html = (
        low.startswith(("<!doctype html", "<html", "<!--"))
        or "<html" in low[:512]
        or "<head>" in low[:512]
    )
    if is_html:
        if any(
            tok in low
            for tok in ("just a moment", "cloudflare", "captcha", "verify you are human", "attention required", "challenge")
        ):
            return f"HTTP {status} (bot/Cloudflare challenge)"
        if any(tok in low for tok in ("sign in", "log in", "purchase access", "institutional access")):
            return f"HTTP {status} (login/paywall)"
        title_match = re.search(r"<title[^>]*>(.*?)</title>", stripped, re.I | re.S)
        if title_match:
            title = " ".join(title_match.group(1).split())[:120]
            if title:
                return f"HTTP {status}: {title}"
        return f"HTTP {status}: {reason or 'HTML error response'}"
    compact = " ".join(stripped.split())[:240]
    if compact:
        return f"HTTP {status}: {compact}"
    return f"HTTP {status}: {reason or 'error'}"


def _retry_after(headers: Any, detail: str) -> float | None:
    """Seconds a 429 asks to wait: the Retry-After header, else OpenAlex's retryAfter in the body, else 10."""
    raw = headers.get("Retry-After") if headers is not None else None
    found = re.search(r'"retryAfter"\s*:\s*(\d+(?:\.\d+)?)', detail or "")
    for value in (raw, found.group(1) if found else None):
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            continue
        return seconds if 0 <= seconds <= RETRY_AFTER_MAX else None
    return 10.0


def _client_config(config=None):
    # A file-loaded or sandboxed client has no package or personal settings.
    if config is not None or __package__ != "litkit":
        return config
    from .config import load_config

    return load_config()


def proxy_handlers(config=None) -> list:
    config = _client_config(config)
    proxy = config.network.proxy if config else os.environ.get("LITKIT_PROXY")
    return [urllib.request.ProxyHandler({"http": proxy, "https": proxy})] if proxy else []


def _opener(route, handlers):
    if route == "direct":
        return _DIRECT
    return urllib.request.build_opener(*handlers) if handlers else _DEFAULT


def _http_get(url: str, timeout: float | None = None, *, config=None) -> tuple[int, str, str | None]:
    """Retry a rate limit once. Honor an explicit proxy without an unsolicited direct request."""
    cfg = _client_config(config)
    if timeout is None:
        timeout = cfg.network.timeout_seconds if cfg else 30.0
    handlers = proxy_handlers(cfg)
    routes = ["proxy"] if handlers else _routes(url)
    if urllib.request.urlopen is not _ORIGINAL_URLOPEN:
        routes = ["custom"]
    last_err: tuple[int, str, str | None] = (0, "", "unreachable")
    for r_idx, route in enumerate(routes):
        per_timeout = min(timeout, 20.0) if r_idx == 0 and len(routes) > 1 else timeout
        opener_call = urllib.request.urlopen if route == "custom" else _opener(route, handlers).open
        for attempt in (1, 2):
            if "eutils.ncbi.nlm.nih.gov" in url:
                _throttle()
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
            try:
                with opener_call(req, timeout=per_timeout) as resp:
                    body = resp.read().decode("utf-8", errors="replace")
                    return int(resp.status), body, None
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")[:300]
                wait = _retry_after(exc.headers, detail) if exc.code == 429 and attempt == 1 else None
                if wait is not None:
                    time.sleep(wait)
                    continue
                return int(exc.code), "", summarize_http_error(exc.code, exc.reason, detail)
            except urllib.error.URLError as exc:
                last_err = (0, "", f"network error: {exc.reason}")
                break
            except TimeoutError:
                last_err = (0, "", "request timed out")
                break
            except (ConnectionError, OSError) as exc:
                last_err = (0, "", f"network error: {type(exc).__name__}: {exc}")
                break
    return last_err


def _routes(url: str) -> list[str]:
    """Honor a configured proxy first for queries and use a second route on transport failure."""
    host = urllib.parse.urlparse(url).hostname or ""
    if host in ("eutils.ncbi.nlm.nih.gov", "api.openalex.org") and (
        os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    ):
        return ["proxy", "direct"]
    proxy_first = any(host == h or host.endswith("." + h) for h in PROXY_FIRST)
    return ["proxy", "direct"] if proxy_first else ["direct", "proxy"]


def _redact(url: str) -> str:
    """Mask query credentials in logs and manifests."""
    return re.sub(r"([?&](?:api_key|token)=)[^&]+", r"\1***", url, flags=re.I)


def _http_get_bytes(
    url: str, timeout: float | None = None, route: str | None = None, *,
    config=None, accept: str = "application/pdf",
) -> tuple[int, bytes, str | None, str | None]:
    """下载二进制。route=None 按环境变量（有代理走代理），"direct" 强制直连，"proxy" 同 None。
    超时是单次读写的间隔（不是总时长），大文件慢慢下不会被掐断；断流（IncompleteRead）、
    实收字节少于 Content-Length 都返回 truncated 错误，不抛异常。"""
    cfg = _client_config(config)
    if timeout is None:
        timeout = cfg.network.download_timeout_seconds if cfg else DOWNLOAD_TIMEOUT
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": accept})
    opener = _opener(route, proxy_handlers(cfg))
    try:
        with opener.open(req, timeout=timeout) as resp:
            expected = resp.headers.get("Content-Length")
            data = resp.read()
            if expected and expected.isdigit() and int(expected) != len(data):
                return int(resp.status), b"", resp.headers.get_content_type(), f"truncated: {len(data)} of {expected} bytes"
            return int(resp.status), data, resp.headers.get_content_type(), None
    except http.client.IncompleteRead as exc:
        return 0, b"", None, f"truncated: {len(exc.partial)} bytes then connection closed"
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        return (
            int(exc.code),
            b"",
            exc.headers.get_content_type(),
            summarize_http_error(exc.code, exc.reason, detail),
        )
    except urllib.error.URLError as exc:
        return 0, b"", None, f"network error: {exc.reason}"
    except TimeoutError:
        return 0, b"", None, "request timed out"
    except (ConnectionError, OSError) as exc:
        return 0, b"", None, f"network error: {type(exc).__name__}: {exc}"


_ORIGINAL_HTTP_GET_BYTES = _http_get_bytes


def _pdf_complete(data: bytes) -> bool:
    """%PDF 开头，且最后 2 KB 里有 %%EOF：下载截断的文件过不了。"""
    return data.startswith(b"%PDF") and b"%%EOF" in data[-2048:]


def _download_pdf(url: str, *, config=None) -> tuple[bytes | None, list[dict[str, Any]]]:
    """按 _routes 试两条出口，拿到完整 PDF 就停。只有网络层失败（连不上、超时、断流）才换出口；
    服务器明确回了 4xx / HTML 的，换出口也一样，不再试。返回 (PDF 或 None, 逐次尝试记录)。"""
    attempts: list[dict[str, Any]] = []
    # 调用方换掉 _http_get_bytes 时，按原签名调一次，让调用方选择出口。
    if _http_get_bytes is not _ORIGINAL_HTTP_GET_BYTES:
        routes = [None]
    else:
        routes = ["proxy"] if proxy_handlers(config) else _routes(url)
    for route in routes:
        options = {"route": route} if route else {}
        if config and route:
            options["config"] = config
        status, data, content_type, err = _http_get_bytes(url, **options)
        if not err and not data.startswith(b"%PDF"):
            err = f"HTTP {status}: not a PDF ({content_type})"
        elif not err and not _pdf_complete(data):
            err = "truncated: no %%EOF at end of file"
        attempts.append({"url": _redact(url), "route": route, "http_status": status, "error": err})
        if not err:
            return data, attempts
        # 只有传输错误和限速响应会尝试备用出口。
        if status and status != 429 and not err.startswith("truncated"):
            break
    return None, attempts


def _ncbi_params(extra: dict[str, Any], *, config=None) -> dict[str, Any]:
    params: dict[str, Any] = {"tool": "litkit", **extra}
    cfg = _client_config(config)
    settings = cfg.search if cfg else None
    email = settings.ncbi_email if settings else os.environ.get("NCBI_EMAIL")
    key = settings.ncbi_api_key if settings else os.environ.get("NCBI_API_KEY")
    if email:
        params["email"] = email
    if key:
        params["api_key"] = key
    return params


def _eutils(
    script: str, extra: dict[str, Any], timeout: float = 30.0, *, config=None,
) -> tuple[int, str, str | None]:
    query = urllib.parse.urlencode(_ncbi_params(extra, config=config), doseq=True)
    url = f"{EUTILS}/{script}.fcgi?{query}"
    if config is not None:
        return _http_get(url, timeout=timeout, config=config)
    return _http_get(url, timeout=timeout)


def _find_all(root: ET.Element, name: str) -> list[ET.Element]:
    return [el for el in root.iter() if _local(el.tag) == name]


def _find_one(root: ET.Element, name: str) -> ET.Element | None:
    for el in root.iter():
        if _local(el.tag) == name:
            return el
    return None


def _normalize_pmcid(value: str | None) -> str | None:
    if not value:
        return None
    match = PMCID_RE.match(value.strip())
    if not match:
        return None
    return f"PMC{match.group(1)}"


def _pmcid_numeric(pmcid: str) -> str:
    match = PMCID_RE.match(pmcid)
    if match is None:
        raise ValueError(f"invalid pmcid: {pmcid}")
    return match.group(1)


def _parse_jats(xml_text: str) -> dict[str, Any] | None:
    stripped = xml_text.strip()
    if not stripped.startswith("<"):
        return None
    try:
        root = ET.fromstring(stripped)
    except ET.ParseError:
        return None
    # Peer reviews and references carry their own identifiers outside the article front.
    front = next((child for child in root if _local(child.tag) == "front"), None)
    if front is None:
        front = root
    title = _text_of(_find_one(front, "article-title"))
    abstracts = [_text_of(el) for el in _find_all(front, "abstract") if _text_of(el)]
    abstract = abstracts[0][:ABSTRACT_CAP] if abstracts else ""
    pmid = None
    doi = None
    pmcid = None
    for el in _find_all(front, "article-id"):
        kind = (el.get("pub-id-type") or "").lower()
        value = (el.text or "").strip()
        if kind == "pmid":
            pmid = value
        elif kind == "doi":
            doi = value
        elif kind in {"pmc", "pmcid"}:
            pmcid = _normalize_pmcid(value)
    body = _find_one(root, "body")
    sections: list[dict[str, Any]] = []
    body_bits: list[str] = []
    if body is not None:
        for sec in body:
            if _local(sec.tag) != "sec":
                text = _text_of(sec)
                if text:
                    body_bits.append(text)
                continue
            heading = _text_of(_find_one(sec, "title")) or "section"
            text = _text_of(sec)
            sections.append({"title": heading, "chars": len(text)})
            if text:
                body_bits.append(text)
    body_text = "\n\n".join(body_bits)
    has_body = len(body_text) >= 200
    return {
        "title": title or None,
        "pmid": pmid,
        "doi": doi,
        "pmcid": pmcid,
        "abstract": abstract or None,
        "has_body": has_body,
        "sections": sections,
        "body_preview": body_text[:BODY_PREVIEW_CAP] if has_body else None,
        "xml_chars": len(xml_text),
        "xml_md5": hashlib.md5(xml_text.encode("utf-8")).hexdigest(),
    }


def _resolve_outdir(explicit: str | None) -> str | None:
    if explicit:
        return explicit
    env = os.environ.get("LITKIT_OUTDIR") or os.environ.get("LITERATURE_OUTDIR")
    return env or None


def _write_xml(outdir: str | None, pmcid: str, xml_text: str) -> str | None:
    if not outdir:
        return None
    path = Path(outdir)
    path.mkdir(parents=True, exist_ok=True)
    dest = path / f"{pmcid}.xml"
    dest.write_text(xml_text, encoding="utf-8")
    return str(dest)


def _write_pdf(outdir: str, pmcid: str, pdf_bytes: bytes) -> str:
    path = Path(outdir)
    path.mkdir(parents=True, exist_ok=True)
    dest = path / f"{pmcid}.pdf"
    dest.write_bytes(pdf_bytes)
    return str(dest)


def _append_manifest(outdir: str | None, entry: dict[str, Any]) -> str | None:
    """每次抓取往 outdir/manifest.jsonl 追加一行，供事实包来源行与门禁消费。"""
    if not outdir:
        return None
    path = Path(outdir)
    path.mkdir(parents=True, exist_ok=True)
    dest = path / "manifest.jsonl"
    line = json.dumps({"utc": _utc_now(), **entry}, ensure_ascii=False)
    with dest.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")
    return str(dest)


def _fetch_pdf(pmcid: str) -> tuple[bytes | None, str | None, int | None, str | None]:
    prefix = urllib.parse.quote(f"{pmcid}.", safe="")
    status, body, err = _http_get(f"{PMC_AWS}/?list-type=2&prefix={prefix}", timeout=45.0)
    if err:
        return None, None, None, err
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return None, None, None, "PMC AWS file listing was not XML"

    pdf_keys = [
        (el.text or "").strip()
        for el in root.iter()
        if _local(el.tag) == "Key" and (el.text or "").strip().lower().endswith(".pdf")
    ]
    if not pdf_keys:
        return None, None, None, "no PMC AWS PDF is available for this article"

    def version(key: str) -> int:
        match = re.match(rf"{re.escape(pmcid)}\.(\d+)/", key)
        return int(match.group(1)) if match else 10**9

    key = sorted(pdf_keys, key=version)[0]
    match = re.match(rf"{re.escape(pmcid)}\.(\d+)/", key)
    if match is None:
        return None, None, None, "PMC AWS PDF key has an unexpected format"
    pdf_version = int(match.group(1))
    pdf_url = f"{PMC_AWS}/{urllib.parse.quote(key, safe='/')}"
    pdf_status, pdf_bytes, content_type, pdf_err = _http_get_bytes(pdf_url)
    if pdf_err:
        return None, pdf_url, pdf_version, pdf_err
    if pdf_status != 200 or content_type not in {
        "application/pdf",
        "application/octet-stream",
        "binary/octet-stream",
    }:
        return None, pdf_url, pdf_version, "PMC AWS response was not a PDF"
    if not pdf_bytes.startswith(b"%PDF"):
        return None, pdf_url, pdf_version, "PMC AWS response was not a PDF"
    return pdf_bytes, pdf_url, pdf_version, None


def _pdf_status(
    download_pdf: bool,
    pdf_path: str | None,
    pdf_err: str | None,
) -> str:
    if not download_pdf:
        return "not_requested"
    if pdf_path:
        return "downloaded"
    if pdf_err == "no PMC AWS PDF is available for this article":
        return "not_available"
    return "error"


def _s3_list_versions(pmcid: str) -> list[int]:
    prefix = urllib.parse.quote(f"{pmcid}.", safe=".")
    status, body, err = _http_get(
        f"{PMC_AWS}/?list-type=2&prefix={prefix}&delimiter=/",
        timeout=45.0,
    )
    if err or status != 200 or not body.strip().startswith("<"):
        return []
    try:
        root = ET.fromstring(body.strip())
    except ET.ParseError:
        return []
    versions: list[int] = []
    pattern = re.compile(rf"{re.escape(pmcid)}\.(\d+)/")
    for common in root.iter():
        if _local(common.tag) != "CommonPrefixes":
            continue
        for child in common:
            if _local(child.tag) != "Prefix":
                continue
            match = pattern.fullmatch((child.text or "").strip())
            if match:
                versions.append(int(match.group(1)))
    return versions


def _s3_metadata(pmcid: str, version: int) -> dict[str, Any] | None:
    status, body, err = _http_get(
        f"{PMC_AWS}/metadata/{pmcid}.{version}.json",
        timeout=45.0,
    )
    if err or status != 200 or not body.strip():
        return None
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    return {
        "is_manuscript": parsed.get("is_manuscript"),
        "is_pmc_openaccess": parsed.get("is_pmc_openaccess"),
        "license": parsed.get("license"),
    }


def _fetch_s3_xml(pmcid: str) -> tuple[str | None, dict[str, Any] | None]:
    versions = _s3_list_versions(pmcid)
    if not versions:
        return None, None
    version = max(versions)
    meta = _s3_metadata(pmcid, version)
    status, body, err = _http_get(
        f"{PMC_AWS}/{pmcid}.{version}/{pmcid}.{version}.xml",
        timeout=45.0,
    )
    if err or status != 200 or not body.strip().startswith("<"):
        return None, None
    parsed = _parse_jats(body)
    if not parsed or not parsed["has_body"]:
        return None, None
    return body, meta


def _s3_record_fields(s3meta: dict[str, Any] | None) -> dict[str, Any]:
    meta = s3meta or {}
    return {
        "is_manuscript": meta.get("is_manuscript"),
        "is_pmc_openaccess": meta.get("is_pmc_openaccess"),
        "license": meta.get("license"),
    }


def _fetch_xml(
    pmcid: str,
) -> tuple[str | None, str | None, str | None, dict[str, Any] | None]:
    xml_text, s3meta = _fetch_s3_xml(pmcid)
    if xml_text:
        return xml_text, "pmc_s3", None, s3meta
    numeric = _pmcid_numeric(pmcid)
    status, body, err = _eutils(
        "efetch",
        {"db": "pmc", "id": numeric, "rettype": "xml"},
        timeout=45.0,
    )
    if not err and body.strip().startswith("<"):
        parsed = _parse_jats(body)
        if parsed and parsed["has_body"]:
            return body, "pmc", None, None
        epmc_status, epmc_body, epmc_err = _http_get(
            f"{EPMC_XML}/{pmcid}/fullTextXML",
            timeout=45.0,
        )
        if not epmc_err and epmc_body.strip().startswith("<"):
            epmc_parsed = _parse_jats(epmc_body)
            if epmc_parsed and epmc_parsed["has_body"]:
                return epmc_body, "europepmc", None, None
        if parsed:
            return body, "pmc", None, None
        if epmc_err:
            return None, None, epmc_err, None
        return None, None, "no JATS body from PMC or Europe PMC", None
    if err:
        epmc_status, epmc_body, epmc_err = _http_get(
            f"{EPMC_XML}/{pmcid}/fullTextXML",
            timeout=45.0,
        )
        if not epmc_err and epmc_body.strip().startswith("<"):
            return epmc_body, "europepmc", None, None
        return None, None, err, None
    return None, None, "PMC efetch did not return XML", None


def _resolve_pmcid(identifier: str) -> tuple[str | None, str | None, str | None]:
    value = identifier.strip()
    if value.upper().startswith("PMC"):
        pmcid = _normalize_pmcid(value)
        if pmcid:
            return None, pmcid, None
        return None, None, f"not a PMID or PMCID: {identifier}{_id_hint(identifier)}"
    if not PMID_RE.match(value):
        return None, None, f"not a PMID or PMCID: {identifier}{_id_hint(identifier)}"
    status, body, err = _eutils(
        "elink",
        {
            "dbfrom": "pubmed",
            "db": "pmc",
            "id": value,
            "retmode": "json",
            "linkname": "pubmed_pmc",
        },
    )
    if err:
        return value, None, err
    try:
        mapping = _elink_pmc_map(json.loads(body))
    except json.JSONDecodeError:
        return value, None, "elink did not return JSON"
    return value, mapping.get(value), None


def fetch(
    ids: list[str], *, outdir: str | None = None, download_pdf: bool = False
) -> dict[str, Any]:
    outdir = _resolve_outdir(outdir)
    params = {"ids": ids, "outdir": outdir, "download_pdf": download_pdf}
    if not ids:
        return _result(
            status="error",
            error=_error("INVALID_ARGUMENT", "ids is required"),
            query_parameters=params,
        )
    if len(ids) > MAX_FETCH:
        return _result(
            status="error",
            error=_error("INVALID_ARGUMENT", f"at most {MAX_FETCH} ids"),
            query_parameters=params,
        )
    if download_pdf and not outdir:
        return _result(
            status="error",
            error=_error("INVALID_ARGUMENT", "outdir is required when download_pdf is true"),
            query_parameters=params,
        )
    records: list[dict[str, Any]] = []
    fatal: dict[str, str] | None = None
    for raw_id in ids:
        pmid, pmcid, resolve_err = _resolve_pmcid(str(raw_id))
        if resolve_err and not pmcid and not PMID_RE.match(str(raw_id).strip()):
            return _result(
                status="error",
                error=_error("INVALID_ARGUMENT", resolve_err),
                query_parameters=params,
            )
        if not pmcid:
            records.append(
                {
                    "pmid": pmid or str(raw_id).strip(),
                    "pmcid": None,
                    "doi": None,
                    "title": None,
                    "has_body": False,
                    "via": None,
                    "reason": "no_pmc",
                    "abstract": None,
                    "sections": [],
                    "body_preview": None,
                    "xml_chars": 0,
                    "xml_md5": None,
                    "saved_path": None,
                    "pdf_requested": download_pdf,
                    "pdf_status": "not_requested" if not download_pdf else "not_available",
                    "pdf_path": None,
                    "pdf_url": None,
                    "pdf_version": None,
                    **_s3_record_fields(None),
                }
            )
            continue
        pdf_bytes: bytes | None = None
        pdf_url: str | None = None
        pdf_version: int | None = None
        pdf_err: str | None = None
        if download_pdf:
            pdf_bytes, pdf_url, pdf_version, pdf_err = _fetch_pdf(pmcid)
        xml_text, via, fetch_err, s3meta = _fetch_xml(pmcid)
        if fetch_err and not xml_text:
            fatal = _error("HTTP_ERROR" if "HTTP" in fetch_err else "NETWORK_ERROR", fetch_err)
            pdf_path = _write_pdf(outdir, pmcid, pdf_bytes) if pdf_bytes and outdir else None
            records.append(
                {
                    "pmid": pmid,
                    "pmcid": pmcid,
                    "doi": None,
                    "title": None,
                    "has_body": False,
                    "via": None,
                    "reason": "fetch_failed",
                    "abstract": None,
                    "sections": [],
                    "body_preview": None,
                    "xml_chars": 0,
                    "xml_md5": None,
                    "saved_path": None,
                    "error": fatal,
                    "pdf_requested": download_pdf,
                    "pdf_status": _pdf_status(download_pdf, pdf_path, pdf_err),
                    "pdf_path": pdf_path,
                    "pdf_url": pdf_url,
                    "pdf_version": pdf_version,
                    "pdf_error": pdf_err,
                    **_s3_record_fields(None),
                }
            )
            continue
        parsed = _parse_jats(xml_text or "") or {}
        has_body = bool(parsed.get("has_body"))
        saved = _write_xml(outdir, pmcid, xml_text or "") if xml_text else None
        pdf_path = _write_pdf(outdir, pmcid, pdf_bytes) if pdf_bytes and outdir else None
        records.append(
            {
                "pmid": parsed.get("pmid") or pmid,
                "pmcid": parsed.get("pmcid") or pmcid,
                "doi": parsed.get("doi"),
                "title": parsed.get("title"),
                "has_body": has_body,
                "via": via,
                "reason": None if has_body else "publisher_locked_xml",
                "abstract": parsed.get("abstract"),
                "sections": parsed.get("sections") or [],
                "body_preview": parsed.get("body_preview"),
                "xml_chars": parsed.get("xml_chars") or 0,
                "xml_md5": parsed.get("xml_md5"),
                "saved_path": saved,
                "pdf_requested": download_pdf,
                "pdf_status": _pdf_status(download_pdf, pdf_path, pdf_err),
                "pdf_path": pdf_path,
                "pdf_url": pdf_url,
                "pdf_version": pdf_version,
                "pdf_error": pdf_err,
                **_s3_record_fields(s3meta if via == "pmc_s3" else None),
            }
        )
    if any(rec.get("has_body") or rec.get("pdf_status") == "downloaded" for rec in records):
        status = "ok"
        error = None
    elif any(rec.get("reason") == "fetch_failed" for rec in records) and not any(
        rec.get("reason") in {"no_pmc", "publisher_locked_xml"} for rec in records
    ):
        status = "error"
        error = fatal or _error("HTTP_ERROR", "fetch failed")
    else:
        status = "empty"
        error = None
    for rec in records:
        _append_manifest(
            outdir,
            {
                "channel": "literature_fetch",
                "pmid": rec.get("pmid"),
                "pmcid": rec.get("pmcid"),
                "doi": rec.get("doi"),
                "has_body": rec.get("has_body"),
                "reason": rec.get("reason"),
                "via": rec.get("via"),
                "is_manuscript": rec.get("is_manuscript"),
                "license": rec.get("license"),
                "saved_path": rec.get("saved_path"),
                "pdf_status": rec.get("pdf_status"),
                "pdf_path": rec.get("pdf_path"),
            },
        )
    return _result(
        status=status,
        records=records,
        source_url=f"{EUTILS}/efetch.fcgi",
        query_parameters=params,
        error=error,
    )


# --- OpenAlex：OA 定位与 OA PDF 下载（fetch 之外的第二渠道） ---

DOI_RE = re.compile(r"^10\.\d{4,9}/\S+$", re.I)
OPENALEX_WORK_RE = re.compile(r"^(https://openalex\.org/)?W\d+$", re.I)


def _id_hint(identifier: object) -> str:
    """Suggest a supported identifier for OpenAlex work IDs."""
    if OPENALEX_WORK_RE.match(str(identifier).strip()):
        return " (an OpenAlex work id: pass the doi or pmid from the search result's identifiers)"
    return ""


def _oa_params(*, config=None) -> dict[str, str]:
    params: dict[str, str] = {}
    cfg = _client_config(config)
    settings = cfg.search if cfg else None
    if settings:
        key = settings.openalex_api_key
        mailto = settings.openalex_mailto or settings.ncbi_email
    else:
        key = os.environ.get("OPENALEX_API_KEY")
        mailto = os.environ.get("OPENALEX_MAILTO") or os.environ.get("NCBI_EMAIL")
    if key:
        params["api_key"] = key
    if mailto:
        params["mailto"] = mailto
    return params


def clean_doi(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    doi = value.strip()
    for prefix in ("https://doi.org/", "http://doi.org/", "https://dx.doi.org/", "doi:"):
        if doi.lower().startswith(prefix):
            doi = doi[len(prefix) :]
            break
    return doi if DOI_RE.match(doi) else None


def _oa_lookup_key(identifier: str) -> str | None:
    value = identifier.strip()
    if value.lower().startswith("https://doi.org/"):
        value = value[16:]
    if value.lower().startswith("doi:"):
        value = value[4:]
    if DOI_RE.match(value):
        return f"doi:{value}"
    if PMID_RE.match(value):
        return f"pmid:{value}"
    return None


def _pmc_s3_pdf_url(pmcid: str) -> str | None:
    """PMC 开放数据桶里主文 PDF 的地址（PMC<id>.<版本>/PMC<id>.<版本>.pdf），取最新版本；没有返回 None。
    同目录下的补充材料由附件命令处理。"""
    pid = _normalize_pmcid(pmcid)
    if not pid:
        return None
    prefix = urllib.parse.quote(f"{pid}.", safe="")
    _status, body, err = _http_get(f"{PMC_AWS}/?list-type=2&prefix={prefix}&max-keys=1000", timeout=45.0)
    if err:
        return None
    keys = re.findall(rf"<Key>({re.escape(pid)}\.(\d+)/{re.escape(pid)}\.\2\.pdf)</Key>", body)
    if not keys:
        return None
    return f"{PMC_AWS}/{max(keys, key=lambda k: int(k[1]))[0]}"


def _oa_candidates(work: dict[str, Any], best: str | None, locations: list[str]) -> list[tuple[str, str]]:
    """[(渠道, 地址)]，按先后：PMC 开放数据桶 → OpenAlex 自存的 PDF → OA 位置（best 在前）。"""
    out: list[tuple[str, str]] = []
    pmcid = extract_pmcid(work)
    if pmcid and (s3 := _pmc_s3_pdf_url(pmcid)):
        out.append(("pmc_s3", s3))
    key = _oa_params().get("api_key")
    wid = str(work.get("id") or "").rstrip("/").rsplit("/", 1)[-1]
    if key and wid and (work.get("has_content") or {}).get("pdf"):
        out.append(("openalex_content", f"{OPENALEX_CONTENT}/works/{wid}.pdf?api_key={urllib.parse.quote(key)}"))
    out += [("openalex_location", u) for u in ([best] if best else []) + locations]
    seen: set[str] = set()
    return [(c, u) for c, u in out if not (u in seen or seen.add(u))]


def _oa_pdf_name(record_id: str, doi: str | None) -> str:
    base = doi or record_id
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("_")
    return f"oa_{safe}.pdf"


def oa_fetch(
    ids: list[str], *, outdir: str | None = None, download_pdf: bool = False
) -> dict[str, Any]:
    """按 DOI/PMID 查 OpenAlex：OA 状态、可下载 PDF 位置；可选下载 OA PDF 到 outdir。

    定位 PMC 锁 XML 时的第二渠道。不解析 PDF；不绕过出版商反爬——
    位置不可达就如实报 download_failed。
    """
    outdir = _resolve_outdir(outdir)
    params = {"ids": ids, "outdir": outdir, "download_pdf": download_pdf}
    if not ids:
        return _result(
            status="error",
            error=_error("INVALID_ARGUMENT", "ids is required"),
            query_parameters=params,
        )
    if len(ids) > MAX_FETCH:
        return _result(
            status="error",
            error=_error("INVALID_ARGUMENT", f"at most {MAX_FETCH} ids"),
            query_parameters=params,
        )
    if download_pdf and not outdir:
        return _result(
            status="error",
            error=_error("INVALID_ARGUMENT", "outdir is required when download_pdf is true"),
            query_parameters=params,
        )
    records: list[dict[str, Any]] = []
    for raw_id in ids:
        lookup = _oa_lookup_key(str(raw_id))
        if not lookup:
            return _result(
                status="error",
                error=_error("INVALID_ARGUMENT", f"not a DOI or PMID: {raw_id}{_id_hint(raw_id)}"),
                query_parameters=params,
            )
        url = f"{OPENALEX}/works/{urllib.parse.quote(lookup, safe=':')}"
        query = urllib.parse.urlencode(_oa_params())
        if query:
            url = f"{url}?{query}"
        http_status, body, err = _http_get(url, timeout=45.0)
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
                    "error": _error("HTTP_ERROR", err),
                    "pdf_status": "not_requested" if not download_pdf else "error",
                    "pdf_path": None,
                }
            )
            continue
        try:
            work = json.loads(body)
        except json.JSONDecodeError:
            return _result(
                status="error",
                error=_error("INVALID_RESPONSE", "OpenAlex did not return JSON"),
                source_url=url,
                query_parameters=params,
            )
        oa = work.get("open_access") or {}
        ids_map = work.get("ids") or {}
        doi = (ids_map.get("doi") or "").removeprefix("https://doi.org/") or None
        pmid_url = ids_map.get("pmid") or ""
        pmid = pmid_url.rstrip("/").rsplit("/", 1)[-1] or None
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
            # 先试 PMC 开放数据桶和 OpenAlex 自存的 PDF，再试 OA 位置。
            # 每个地址按域名选出口；只存完整的 PDF（%PDF 开头、末尾有 %%EOF、字节数对得上 Content-Length）
            for channel, candidate in _oa_candidates(work, best, pdf_locations):
                pdf_bytes, tried = _download_pdf(candidate)
                attempts += [{"channel": channel, **t} for t in tried]
                if pdf_bytes is None:
                    pdf_err = tried[-1]["error"] if tried else "download_failed"
                    continue
                pdf_path = str(Path(outdir) / _oa_pdf_name(str(raw_id), doi))
                Path(outdir).mkdir(parents=True, exist_ok=True)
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
                "pmcid": extract_pmcid(work),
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
        _append_manifest(
            outdir,
            {
                "channel": "openalex",
                "pmid": rec.get("pmid"),
                "pmcid": rec.get("pmcid"),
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
        status = "ok"
        error = None
    elif any(rec.get("reason") == "fetch_failed" for rec in records):
        status = "error"
        error = _error("HTTP_ERROR", "OpenAlex fetch failed")
    elif all(rec.get("reason") == "not_found" for rec in records):
        status = "empty"
        error = None
    else:
        status = "ok"
        error = None
    return _result(
        status=status,
        records=records,
        source_url=f"{OPENALEX}/works",
        query_parameters=params,
        error=error,
    )
