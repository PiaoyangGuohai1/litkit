"""Shared stdlib HTTP client, NCBI throttling, redaction, and structured envelope helpers."""

from __future__ import annotations

import http.client
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .. import __version__
from ..config import LitkitConfig, load_config

EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
EPMC_XML = "https://www.ebi.ac.uk/europepmc/webservices/rest"
PMC_AWS = "https://pmc-oa-opendata.s3.amazonaws.com"
OPENALEX = "https://api.openalex.org"
OPENALEX_CONTENT = "https://content.openalex.org"
CROSSREF = "https://api.crossref.org/works"

USER_AGENT = f"litkit/{__version__} (+https://github.com/PiaoyangGuohai1/litkit)"
MAX_PAGE_SIZE = 50
MAX_FETCH = 5
DOWNLOAD_TIMEOUT = 120.0
RETRY_AFTER_MAX = 30.0

PMID_RE = re.compile(r"^\d{1,12}$")
PMCID_RE = re.compile(r"^(?:PMC)?(\d+)$", re.I)
DOI_RE = re.compile(r"^10\.\d{4,9}/\S+$", re.I)
OPENALEX_WORK_RE = re.compile(r"^(https://openalex\.org/)?W\d+$", re.I)

_ORIGINAL_URLOPEN = urllib.request.urlopen
_last_ncbi_request = 0.0


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def make_error(code: str, message: str) -> dict[str, str]:
    return {"code": code, "message": message}


def make_result(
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
        "utc_query_time": utc_now(),
        "version": __version__,
        "query_parameters": query_parameters or {},
        "pagination": pagination
        or {"total": None, "page_size": None, "has_more": False},
        "error": error,
    }


def redact_url(url: str) -> str:
    """Strip sensitive query tokens (`api_key`, `token`) before logging or saving manifests."""
    return re.sub(r"([?&](?:api_key|token)=)[^&]+", r"\1***", url, flags=re.I)


def normalize_pmcid(value: str | None) -> str | None:
    if not value:
        return None
    match = PMCID_RE.match(value.strip())
    if not match:
        return None
    return f"PMC{match.group(1)}"


def pmcid_numeric(pmcid: str) -> str:
    match = PMCID_RE.match(pmcid)
    if match is None:
        raise ValueError(f"invalid pmcid: {pmcid}")
    return match.group(1)


def clean_doi(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    doi = value.strip()
    for prefix in ("https://doi.org/", "http://doi.org/", "https://dx.doi.org/", "doi:"):
        if doi.lower().startswith(prefix):
            doi = doi[len(prefix) :]
            break
    return doi if DOI_RE.match(doi) else None


def id_hint(identifier: object) -> str:
    if OPENALEX_WORK_RE.match(str(identifier).strip()):
        return " (OpenAlex work ID: pass the DOI or PMID from identifiers instead)"
    return ""


def _build_opener(config: LitkitConfig | None = None) -> urllib.request.OpenerDirector:
    cfg = config or load_config()
    if cfg.network.proxy:
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": cfg.network.proxy, "https": cfg.network.proxy})
        )
    # Respects standard HTTP_PROXY / HTTPS_PROXY environment variables automatically
    return urllib.request.build_opener()


def _throttle_ncbi(config: LitkitConfig | None = None) -> None:
    global _last_ncbi_request
    cfg = config or load_config()
    has_key = bool(cfg.search.ncbi_api_key or os.environ.get("NCBI_API_KEY"))
    gap = 0.11 if has_key else 0.34
    wait = gap - (time.monotonic() - _last_ncbi_request)
    if wait > 0:
        time.sleep(wait)
    _last_ncbi_request = time.monotonic()


def _retry_after(headers: Any, detail: str) -> float | None:
    raw = headers.get("Retry-After") if headers is not None else None
    found = re.search(r'"retryAfter"\s*:\s*(\d+(?:\.\d+)?)', detail or "")
    for value in (raw, found.group(1) if found else None):
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            continue
        return seconds if 0 <= seconds <= RETRY_AFTER_MAX else None
    return 10.0


def http_get(
    url: str,
    timeout: float | None = None,
    *,
    config: LitkitConfig | None = None,
) -> tuple[int, str, str | None]:
    """Perform an HTTP GET with one automatic 429 retry and standard proxy support."""
    cfg = config or load_config()
    eff_timeout = float(timeout if timeout is not None else cfg.network.timeout_seconds)
    use_mock_urlopen = urllib.request.urlopen is not _ORIGINAL_URLOPEN
    opener = None if use_mock_urlopen else _build_opener(cfg)

    for attempt in (1, 2):
        if "eutils.ncbi.nlm.nih.gov" in url:
            _throttle_ncbi(cfg)
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
        call = urllib.request.urlopen if use_mock_urlopen else opener.open  # type: ignore[union-attr]
        try:
            with call(req, timeout=eff_timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace")
                return int(resp.status), body, None
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            wait = _retry_after(exc.headers, detail) if exc.code == 429 and attempt == 1 else None
            if wait is not None:
                time.sleep(wait)
                continue
            return int(exc.code), "", f"HTTP {exc.code}: {detail or exc.reason}"
        except urllib.error.URLError as exc:
            return 0, "", f"network error: {exc.reason}"
        except TimeoutError:
            return 0, "", "request timed out"
        except (ConnectionError, OSError) as exc:
            return 0, "", f"network error: {type(exc).__name__}: {exc}"
    return 0, "", "unreachable"


def http_get_bytes(
    url: str,
    timeout: float | None = None,
    *,
    config: LitkitConfig | None = None,
    accept: str = "application/pdf",
) -> tuple[int, bytes, str | None, str | None]:
    """Download raw bytes with Content-Length truncation checks and standard proxy support."""
    cfg = config or load_config()
    eff_timeout = float(timeout if timeout is not None else cfg.network.download_timeout_seconds)
    req = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": accept},
    )
    use_mock_urlopen = urllib.request.urlopen is not _ORIGINAL_URLOPEN
    opener = None if use_mock_urlopen else _build_opener(cfg)
    call = urllib.request.urlopen if use_mock_urlopen else opener.open  # type: ignore[union-attr]
    try:
        with call(req, timeout=eff_timeout) as resp:
            expected = resp.headers.get("Content-Length")
            data = resp.read()
            if expected and expected.isdigit() and int(expected) != len(data):
                return (
                    int(resp.status),
                    b"",
                    resp.headers.get_content_type(),
                    f"truncated: {len(data)} of {expected} bytes",
                )
            return int(resp.status), data, resp.headers.get_content_type(), None
    except http.client.IncompleteRead as exc:
        return 0, b"", None, f"truncated: {len(exc.partial)} bytes then connection closed"
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        return (
            int(exc.code),
            b"",
            exc.headers.get_content_type(),
            f"HTTP {exc.code}: {detail or exc.reason}",
        )
    except urllib.error.URLError as exc:
        return 0, b"", None, f"network error: {exc.reason}"
    except TimeoutError:
        return 0, b"", None, "request timed out"
    except (ConnectionError, OSError) as exc:
        return 0, b"", None, f"network error: {type(exc).__name__}: {exc}"


def pdf_complete(data: bytes) -> bool:
    """Verify PDF header (`%PDF`) and trailer (`%%EOF`) in final 2 KB."""
    return data.startswith(b"%PDF") and b"%%EOF" in data[-2048:]


def download_pdf_bytes(
    url: str,
    *,
    config: LitkitConfig | None = None,
) -> tuple[bytes | None, list[dict[str, Any]]]:
    """Download a PDF URL and verify header + trailer integrity."""
    status, data, content_type, err = http_get_bytes(url, config=config)
    if not err and not data.startswith(b"%PDF"):
        err = f"HTTP {status}: not a PDF ({content_type})"
    elif not err and not pdf_complete(data):
        err = "truncated: no %%EOF at end of file"
    attempts = [{"url": redact_url(url), "http_status": status, "error": err}]
    if not err:
        return data, attempts
    return None, attempts


def ncbi_params(extra: dict[str, Any], *, config: LitkitConfig | None = None) -> dict[str, Any]:
    cfg = config or load_config()
    params: dict[str, Any] = {"tool": "litkit", **extra}
    email = cfg.search.ncbi_email or os.environ.get("NCBI_EMAIL", "").strip()
    key = cfg.search.ncbi_api_key or os.environ.get("NCBI_API_KEY", "").strip()
    if email:
        params["email"] = email
    if key:
        params["api_key"] = key
    return params


def eutils_get(
    script: str,
    extra: dict[str, Any],
    timeout: float = 30.0,
    *,
    config: LitkitConfig | None = None,
) -> tuple[int, str, str | None]:
    query = urllib.parse.urlencode(ncbi_params(extra, config=config), doseq=True)
    return http_get(f"{EUTILS}/{script}.fcgi?{query}", timeout=timeout, config=config)


def openalex_params(*, config: LitkitConfig | None = None) -> dict[str, str]:
    cfg = config or load_config()
    params: dict[str, str] = {}
    key = cfg.search.openalex_api_key or os.environ.get("OPENALEX_API_KEY", "").strip()
    mailto = (
        cfg.search.openalex_mailto
        or cfg.search.ncbi_email
        or os.environ.get("OPENALEX_MAILTO", "").strip()
        or os.environ.get("NCBI_EMAIL", "").strip()
    )
    if key:
        params["api_key"] = key
    if mailto:
        params["mailto"] = mailto
    return params


def resolve_outdir(explicit: str | None) -> str | None:
    if explicit:
        return explicit
    return os.environ.get("LITKIT_OUTDIR") or os.environ.get("LITERATURE_OUTDIR") or None


def append_manifest(outdir: str | None, entry: dict[str, Any]) -> str | None:
    if not outdir:
        return None
    path = Path(outdir)
    path.mkdir(parents=True, exist_ok=True)
    dest = path / "manifest.jsonl"
    line = json.dumps({"utc": utc_now(), **entry}, ensure_ascii=False)
    with dest.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")
    return str(dest)
