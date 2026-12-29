"""Discover and optionally download public Springer/Nature, Elsevier OA (10.1016/), and linked Zenodo supplements."""

from __future__ import annotations

import csv
import http.client
import io
import json
import os
import re
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from html.parser import HTMLParser
from pathlib import Path

try:
    from . import client, downloader
    from .access import _doi
except ImportError:
    import importlib.util

    import client
    from access import _doi

    # File-based callers can supply a client without adding this directory to sys.path.
    _spec = importlib.util.spec_from_file_location(f"{__name__}_downloader", Path(__file__).with_name("downloader.py"))
    downloader = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(downloader)

HOSTS = {
    "www.nature.com",
    "nature.com",
    "idp.nature.com",
    "link.springer.com",
    "link.springernature.com",
    "www.springer.com",
    "media.springernature.com",
    "static-content.springer.com",
    "static-content.springer-cdn.com",
    "zenodo.org",
    "api.crossref.org",
    "ars.els-cdn.com",
}
NATURE_HOSTS = {"www.nature.com", "nature.com"}
NATURE_IDP = "idp.nature.com"
SPRINGER_IDP = "idp.springer.com"
SPRINGER_HOSTS = {"link.springer.com", "link.springernature.com"}
SUPPLEMENT_HOSTS = {
    "media.springernature.com",
    "static-content.springer.com",
    "static-content.springer-cdn.com",
}
ELSEVIER_CDN = "ars.els-cdn.com"
CROSSREF_API = "https://api.crossref.org/works/"
ELSEVIER_EXTS = ("pdf", "xlsx", "zip", "csv", "tsv")
MAX_ELSEVIER_MMC = 12
MAX_BYTES = 128 * 1024 * 1024
ZENODO = re.compile(r"(?:10\.5281/zenodo\.|zenodo\.org/records?/)(\d+)(?:$|[/?#])", re.I)
HANDSHAKE_CODE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
SPRINGER_DOI = re.compile(r"10\.1007/[a-z0-9._();+-]+")
ELSEVIER_DOI = re.compile(r"10\.1016/[a-z0-9._();+-]+")
ELSEVIER_PII = re.compile(r"\b(S[0-9A-Z]{13,20})\b", re.I)


def _safe_url(url: str) -> bool:
    parsed = urllib.parse.urlsplit(url)
    return (
        parsed.scheme == "https"
        and parsed.hostname in HOSTS
        and not parsed.username
        and not parsed.password
        and parsed.port in (None, 443)
    )


def _is_nature_main_pdf(url: str) -> bool:
    parsed = urllib.parse.urlsplit(url)
    path = urllib.parse.unquote(parsed.path)
    article = path[len("/articles/") : -len(".pdf")] if path.startswith("/articles/") and path.endswith(".pdf") else ""
    return bool(
        _safe_url(url)
        and parsed.hostname in NATURE_HOSTS
        and not parsed.query
        and not parsed.fragment
        and path == path.lower()
        and article
        and "/" not in article
    )


def _fixed_query(url: str, host: str, paths: set[str]) -> tuple[str, list[tuple[str, str]]] | None:
    parsed = urllib.parse.urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname != host
        or parsed.username
        or parsed.password
        or parsed.port is not None
        or parsed.fragment
        or parsed.path not in paths
    ):
        return None
    try:
        pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return None
    if any(not key or key != key.strip() or value != value.strip() for key, value in pairs):
        return None
    if len(pairs) != len({key for key, _ in pairs}):
        return None
    return parsed.path, pairs


def _idp_query(url: str) -> tuple[str, list[tuple[str, str]]] | None:
    return _fixed_query(url, NATURE_IDP, {"/authorize", "/transit"})


def _springer_doi_in(path: str, prefix: str, suffix: str = "") -> bool:
    if not path.startswith(prefix) or (suffix and not path.endswith(suffix)):
        return False
    end = -len(suffix) if suffix else None
    return SPRINGER_DOI.fullmatch(path[len(prefix) : end]) is not None


def _is_springer_handshake_origin(url: str) -> bool:
    parsed = urllib.parse.urlsplit(url)
    if not (_safe_url(url) and parsed.hostname == "link.springer.com" and not parsed.query and not parsed.fragment):
        return False
    path = urllib.parse.unquote(parsed.path)
    if path != path.lower():
        return False
    if path.startswith("/article/") and not path.endswith(".pdf") and _springer_doi_in(path, "/article/"):
        return True
    return _springer_doi_in(path, "/content/pdf/", ".pdf")


def _springer_authorize(url: str, origin: str) -> bool:
    found = _fixed_query(url, SPRINGER_IDP, {"/authorize"})
    if not found:
        return False
    path, pairs = found
    return path == "/authorize" and pairs == [
        ("response_type", "cookie"),
        ("client_id", "springerlink"),
        ("redirect_uri", origin),
    ]


def _cookie_handshake(url: str, origin: str, step: str) -> bool:
    if not _is_nature_main_pdf(origin):
        return False
    found = _idp_query(url)
    if not found:
        return False
    path, pairs = found
    if step == "authorize":
        return (
            pairs == [("response_type", "cookie"), ("client_id", "grover"), ("redirect_uri", origin)]
            and path == "/authorize"
        )
    return (
        step == "transit"
        and path == "/transit"
        and len(pairs) == 2
        and pairs[0] == ("redirect_uri", origin)
        and pairs[1][0] == "code"
        and HANDSHAKE_CODE.fullmatch(pairs[1][1]) is not None
    )


class _Redirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, validator=None, origin=None):
        super().__init__()
        self.validator = validator
        self.origin = origin if _is_nature_main_pdf(origin or "") else None
        self.springer_origin = origin if _is_springer_handshake_origin(origin or "") else None
        self.authorize_url = None
        self.transit_done = False
        self.springer_authorize_url = None
        self.springer_returned = False

    def _allowed(self, url: str) -> bool:
        return _safe_url(url) and (not self.validator or self.validator(url))

    def _springer_return_ok(self, url: str) -> bool:
        return url == self.springer_origin and _safe_url(url) and (not self.validator or self.validator(url))

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        current = getattr(req, "full_url", "")
        if self.springer_origin:
            if (
                not self.springer_authorize_url
                and current == self.springer_origin
                and _springer_authorize(newurl, self.springer_origin)
            ):
                redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
                if redirected is not None:
                    self.springer_authorize_url = redirected.full_url
                return redirected
            if (
                self.springer_authorize_url
                and not self.springer_returned
                and current == self.springer_authorize_url
                and self._springer_return_ok(newurl)
            ):
                redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
                if redirected is not None:
                    self.springer_returned = True
                return redirected
            raise ValueError("redirect outside material source")
        if self._allowed(newurl):
            return super().redirect_request(req, fp, code, msg, headers, newurl)
        if (
            self.origin
            and not self.authorize_url
            and current == self.origin
            and _cookie_handshake(newurl, self.origin, "authorize")
        ):
            redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
            if redirected is not None:
                self.authorize_url = redirected.full_url
            return redirected
        if (
            self.authorize_url
            and not self.transit_done
            and current == self.authorize_url
            and _cookie_handshake(newurl, self.origin, "transit")
        ):
            redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
            if redirected is not None:
                self.transit_done = True
            return redirected
        raise ValueError("redirect outside material source")


def _get(url: str, limit: int = MAX_BYTES, *, validator=None) -> tuple[bytes, str]:
    if not _safe_url(url) or (validator and not validator(url)):
        raise ValueError("URL outside material source")
    request = urllib.request.Request(url, headers={"User-Agent": client.USER_AGENT, "Accept": "*/*"})
    handlers: list[object] = [*client.proxy_handlers(), _Redirect(validator, url)]
    if _is_nature_main_pdf(url) or _is_springer_handshake_origin(url):
        handlers.append(urllib.request.HTTPCookieProcessor())
    with urllib.request.build_opener(*handlers).open(request, timeout=60) as response:
        final_url = response.geturl() if hasattr(response, "geturl") else url
        if _is_springer_handshake_origin(url) and final_url != url:
            raise ValueError("final URL outside material source")
        if not _safe_url(final_url) or (validator and not validator(final_url)):
            raise ValueError("final URL outside material source")
        if response.status != 200:
            raise ValueError(f"HTTP {response.status}")
        if int(response.headers.get("Content-Length", "0")) > limit:
            raise ValueError("file exceeds size limit")
        body = response.read(limit + 1)
        if len(body) > limit:
            raise ValueError("file exceeds size limit")
        length = response.headers.get("Content-Length")
        if length is not None and len(body) != int(length):
            raise ValueError(f"incomplete HTTP body: received {len(body)} of {length} bytes")
        return body, response.headers.get_content_type()


def _head(url: str, timeout: float = 15.0) -> tuple[int, str, int | None]:
    parsed = urllib.parse.urlsplit(url)
    if not _safe_url(url) or parsed.hostname != ELSEVIER_CDN:
        raise ValueError("HEAD probe outside Elsevier OA CDN")
    request = urllib.request.Request(
        url, method="HEAD", headers={"User-Agent": client.USER_AGENT, "Accept": "*/*"}
    )
    opener = urllib.request.build_opener(
        *client.proxy_handlers(),
        _Redirect(lambda u: urllib.parse.urlsplit(u).hostname == ELSEVIER_CDN, url),
    )
    try:
        with opener.open(request, timeout=timeout) as response:
            length_raw = response.headers.get("Content-Length")
            length = int(length_raw) if length_raw and length_raw.isdigit() else None
            return int(response.status), response.headers.get_content_type(), length
    except urllib.error.HTTPError as exc:
        return int(exc.code), "", None


def _material_url(
    url: str,
    doi: str,
    kind: str,
    resource_doi: str | None = None,
    filename: str | None = None,
    elsevier_pii: str | None = None,
) -> bool:
    if not _safe_url(url):
        return False
    parsed = urllib.parse.urlsplit(url)
    path = urllib.parse.unquote(parsed.path)
    lower_path = path.lower()
    if elsevier_pii:
        if parsed.hostname != ELSEVIER_CDN or parsed.query or parsed.fragment:
            return False
        pattern = rf"/content/image/1-s2\.0-{re.escape(elsevier_pii.upper())}-mmc\d+\.(?:pdf|xlsx|zip|csv|tsv)"
        return re.fullmatch(pattern, path, re.I) is not None
    if resource_doi:
        record_id = resource_doi.rsplit(".", 1)[-1]
        prefix = f"/api/records/{record_id}/files/"
        if parsed.hostname != "zenodo.org" or not path.startswith(prefix) or not path.endswith("/content"):
            return False
        return path[len(prefix) : -len("/content")] == filename
    if kind == "main_article":
        if doi.startswith("10.1038/"):
            return parsed.hostname in NATURE_HOSTS and lower_path == f"/articles/{doi.split('/', 1)[1]}.pdf"
        return parsed.hostname in SPRINGER_HOSTS and lower_path == f"/content/pdf/{doi}.pdf"
    return (
        parsed.hostname in SUPPLEMENT_HOSTS
        and f"art:{doi}/mediaobjects/" in lower_path
        and "moesm" in lower_path.rsplit("/", 1)[-1]
    )


class _Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.doi = ""
        self.pdf = ""
        self.links: list[tuple[str, str]] = []
        self.href: str | None = None
        self.label: list[str] = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "meta":
            name = (attrs.get("name") or "").lower()
            if name == "citation_doi":
                self.doi = attrs.get("content") or ""
            elif name == "citation_pdf_url":
                self.pdf = attrs.get("content") or ""
        if tag == "a":
            self.href = attrs.get("href")
            self.label = []

    def handle_data(self, data):
        if self.href is not None:
            self.label.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.href is not None:
            self.links.append((self.href, " ".join(" ".join(self.label).split())))
            self.href = None


def _kind(label: str) -> str:
    text = label.lower().replace("-", " ")
    for words, kind in [
        ("reporting summary", "reporting_summary"),
        ("peer review", "peer_review"),
        ("source data", "source_data"),
        ("supplementary information", "supplementary_information"),
    ]:
        if words in text:
            return kind
    return "supplementary_material"


_ALLOWED_SCIENTIFIC_SUFFIXES = frozenset(
    {
        ".txt",
        ".md",
        ".xml",
        ".json",
        ".tar",
        ".gz",
        ".tgz",
        ".h5",
        ".h5ad",
        ".rds",
        ".rdata",
        ".parquet",
        ".doc",
        ".docx",
        ".xls",
        ".ppt",
        ".pptx",
        ".mp4",
        ".mov",
        ".avi",
        ".png",
        ".jpg",
        ".jpeg",
        ".tif",
        ".tiff",
        ".svg",
        ".py",
        ".r",
        ".sh",
    }
)


def _validate(body: bytes, name: str, content_type: str) -> None:
    if not body or "html" in content_type.lower() or body.lstrip()[:50].lower().startswith((b"<!doctype html", b"<html")):
        raise ValueError("empty file or HTML response")
    suffix = Path(name).suffix.lower()
    if suffix == ".pdf":
        if not body.startswith(b"%PDF-") or b"%%EOF" not in body[-4096:]:
            raise ValueError("invalid or truncated PDF")
    elif suffix in {".zip", ".xlsx", ".docx", ".pptx"}:
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            names = archive.namelist()
            if not names or (suffix == ".xlsx" and "[Content_Types].xml" not in names):
                raise ValueError("invalid ZIP/OOXML archive")
    elif suffix in {".csv", ".tsv"}:
        text = body.decode("utf-8-sig")
        rows = csv.reader(io.StringIO(text), delimiter="\t" if suffix == ".tsv" else ",")
        if not any(rows) or "\x00" in text:
            raise ValueError("invalid UTF-8 table")
    elif suffix in {".gz", ".tgz"}:
        if not body.startswith(b"\x1f\x8b"):
            raise ValueError("invalid gzip header")
    elif suffix == ".json":
        json.loads(body.decode("utf-8-sig"))
    elif suffix in _ALLOWED_SCIENTIFIC_SUFFIXES:
        return
    else:
        raise ValueError(f"unsupported file type: {suffix}")


def _resolve_zenodo_record(resource_doi: str) -> tuple[str, str, dict]:
    """Fetch a Zenodo record accepting both versioned DOIs and concept DOIs."""
    api = f"https://zenodo.org/api/records/{resource_doi.rsplit('.', 1)[1]}"
    body, _ = _get(api, 8 * 1024 * 1024)
    data = json.loads(body)
    if not isinstance(data, dict) or not isinstance(data.get("files"), list):
        raise ValueError("Zenodo response lacks a files list")
    metadata = data.get("metadata") or {}
    if not isinstance(metadata, dict):
        raise ValueError("invalid Zenodo metadata")
    actual_doi = str(data.get("doi", "")).lower()
    concept_doi = str(data.get("conceptdoi", "")).lower()
    accepted = {d for d in (actual_doi, concept_doi) if d}
    if resource_doi.lower() not in accepted:
        raise ValueError("Zenodo DOI mismatch")
    resolved_doi = actual_doi or resource_doi.lower()
    resolved_api = f"https://zenodo.org/api/records/{resolved_doi.rsplit('.', 1)[1]}"
    return resolved_doi, resolved_api, data


def _extract_elsevier_pii(message: dict) -> str | None:
    for item in message.get("alternative-id") or []:
        if isinstance(item, str):
            match = ELSEVIER_PII.search(item.strip())
            if match:
                return match.group(1).upper()
    for link in message.get("link") or []:
        if isinstance(link, dict) and isinstance(link.get("URL"), str):
            match = re.search(r"PII:(S[0-9A-Z]{13,20})", link["URL"], re.I)
            if match:
                return match.group(1).upper()
    return None


def _has_open_cc_license(message: dict) -> bool:
    for entry in message.get("license") or []:
        if isinstance(entry, dict):
            url = str(entry.get("URL") or "").lower()
            if "creativecommons.org/licenses/" in url:
                return True
    return False


def _download_material_bytes(url: str, *, validator, use_accelerator: bool) -> tuple[bytes, str]:
    parsed = urllib.parse.urlsplit(url)
    has_accel = bool(downloader.find_cloudget() or downloader.find_aria2c())
    can_accel = (
        use_accelerator
        and has_accel
        and parsed.hostname in {ELSEVIER_CDN, "zenodo.org", *SUPPLEMENT_HOSTS}
        and validator(url)
    )
    if can_accel:
        with tempfile.TemporaryDirectory(prefix=".supp-dl-") as tmpdir:
            staged = Path(tmpdir) / "payload"
            res = downloader.download_file(
                url,
                staged,
                headers={"User-Agent": client.USER_AGENT},
                prefer_cloudget=True,
                prefer_aria2c=True,
                fallback_urllib=False,
                max_bytes=MAX_BYTES,
            )
            if res.get("ok"):
                return staged.read_bytes(), res.get("content_type") or ""
    return _get(url, validator=validator)


def discover_supplements(
    identifier: str,
    *,
    outdir: str | None = None,
    download: bool = False,
    zenodo_dois: list[str] | None = None,
    zenodo_files: list[str] | None = None,
    use_cloudget: bool = False,
) -> dict:
    """Return supplementary material records; downloads require explicit opt-in."""
    params = {
        "id": identifier,
        "outdir": outdir,
        "download": download,
        "zenodo_dois": zenodo_dois,
        "zenodo_files": zenodo_files,
        "use_cloudget": use_cloudget,
    }
    records: list[dict] = []
    errors: list[str] = []
    doi = (_doi(identifier) or "").lower()
    direct_zenodo = re.fullmatch(r"10\.5281/zenodo\.(\d+)", doi)
    is_elsevier = ELSEVIER_DOI.fullmatch(doi) is not None
    if not (is_elsevier or re.fullmatch(r"10\.(?:1038|1007)/[a-z0-9._();+-]+|10\.5281/zenodo\.\d+", doi)):
        return client._result(
            status="error",
            error=client._error(
                "INVALID_ARGUMENT",
                "supported inputs are Springer/Nature, Elsevier OA (10.1016/), or Zenodo DOIs",
            ),
            query_parameters=params,
        )
    selected = {(_doi(value) or "").lower() for value in (zenodo_dois or [])}
    if any(not re.fullmatch(r"10\.5281/zenodo\.\d+", value) for value in selected) or (download and not outdir):
        return client._result(
            status="error",
            error=client._error(
                "INVALID_ARGUMENT",
                "download requires outdir; Zenodo filters must be Zenodo DOIs",
            ),
            query_parameters=params,
        )
    directory = None
    if outdir:
        parsed = urllib.parse.urlsplit(outdir)
        if parsed.scheme == "file" and parsed.netloc in {"", "localhost"} and not parsed.query and not parsed.fragment:
            directory = Path(urllib.parse.unquote(parsed.path))
        elif not parsed.scheme:
            directory = Path(outdir)
        else:
            return client._result(
                status="error",
                error=client._error("INVALID_ARGUMENT", "outdir must be a local path or local file URI"),
                query_parameters=params,
            )
        directory = directory.resolve()
    elsevier_pii: str | None = None
    if is_elsevier:
        page_url = CROSSREF_API + urllib.parse.quote(doi, safe="/")
    elif direct_zenodo:
        page_url = f"https://zenodo.org/api/records/{direct_zenodo[1]}"
    elif doi.startswith("10.1038/"):
        page_url = f"https://www.nature.com/articles/{doi.split('/', 1)[1]}"
    else:
        page_url = f"https://link.springer.com/article/{doi}"
    related: dict[str, str] = {doi: page_url} if direct_zenodo else {}

    def add(url, label, kind, source, resource_doi=None, size=None, pii=None):
        name = label if resource_doi else urllib.parse.unquote(urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1])
        if not _material_url(url, doi, kind, resource_doi, name, elsevier_pii=pii):
            errors.append(f"material URL does not match its DOI or filename: {url}")
            return False
        if any(record["source_url"] == url for record in records):
            return True
        records.append(
            {
                "doi": doi,
                "resource_doi": resource_doi,
                "artifact_kind": kind,
                "label": label,
                "filename": name,
                "source_page": source,
                "source_url": url,
                "expected_bytes": size,
                "download_status": "not_requested",
                "saved_path": None,
                "content_type": None,
                "size_bytes": None,
                "error": None,
            }
        )
        return True

    try:
        if is_elsevier:
            body, _ = _get(page_url, 8 * 1024 * 1024)
            data = json.loads(body)
            message = data.get("message") if isinstance(data, dict) else None
            if not isinstance(message, dict) or str(message.get("DOI", "")).lower() != doi:
                raise ValueError("Crossref DOI missing or mismatched")
            if not _has_open_cc_license(message):
                raise ValueError("Elsevier article has no Creative Commons OA license in Crossref")
            elsevier_pii = _extract_elsevier_pii(message)
            if not elsevier_pii:
                raise ValueError("Elsevier PII not found in Crossref metadata")
            consecutive_misses = 0
            for idx in range(1, MAX_ELSEVIER_MMC + 1):
                hit = False
                for ext in ELSEVIER_EXTS:
                    cand = f"https://{ELSEVIER_CDN}/content/image/1-s2.0-{elsevier_pii}-mmc{idx}.{ext}"
                    status, ctype, size = _head(cand)
                    if status == 200 and "html" not in (ctype or "").lower():
                        kind = "supplementary_information" if ext == "pdf" else "supplementary_material"
                        add(cand, f"Elsevier OA mmc{idx}.{ext}", kind, page_url, size=size, pii=elsevier_pii)
                        hit = True
                        break
                if hit:
                    consecutive_misses = 0
                else:
                    consecutive_misses += 1
                    if consecutive_misses >= 2:
                        break
        elif not direct_zenodo:
            body, _ = _get(page_url, 8 * 1024 * 1024)
            page = _Page()
            page.feed(body.decode("utf-8"))
            if (_doi(page.doi) or "").lower() != doi:
                raise ValueError("publisher page DOI missing or mismatched")
            if page.pdf:
                add(urllib.parse.urljoin(page_url, page.pdf), "Main article", "main_article", page_url)
            for href, label in page.links:
                url = urllib.parse.urljoin(page_url, href)
                decoded = urllib.parse.unquote(url).lower()
                if "moesm" in decoded and "mediaobjects/" in decoded and doi in decoded:
                    add(url, label, _kind(label), page_url)
                match = ZENODO.search(url)
                if match and urllib.parse.urlsplit(url).hostname in {"doi.org", "zenodo.org"}:
                    related[f"10.5281/zenodo.{match[1]}"] = page_url
        for missing in selected - related.keys():
            errors.append(f"requested Zenodo DOI is not linked by this article: {missing}")
        if zenodo_files and not related:
            errors.append("requested Zenodo files cannot be checked: no linked Zenodo record")
        found_files: set[str] = set()
        for resource_doi in related:
            if selected and resource_doi not in selected:
                continue
            api = f"https://zenodo.org/api/records/{resource_doi.rsplit('.', 1)[1]}"
            try:
                resolved_doi, resolved_api, data = _resolve_zenodo_record(resource_doi)
                metadata = data.get("metadata") or {}
                title = str(metadata.get("title", ""))
                for item in data["files"]:
                    if (
                        not isinstance(item, dict)
                        or not isinstance(item.get("key"), str)
                        or not isinstance(item.get("links"), dict)
                        or not isinstance(item["links"].get("self"), str)
                    ):
                        raise ValueError("invalid Zenodo file entry")
                    name = item["key"]
                    if zenodo_files and name not in zenodo_files:
                        continue
                    kind = "source_data" if "source data" in (title + " " + name).lower() else "associated_data"
                    if add(item["links"]["self"], name, kind, resolved_api, resolved_doi, item.get("size")):
                        found_files.add(name)
            except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException) as exc:
                errors.append(f"{api}: {exc}")
        if zenodo_files and set(zenodo_files) - found_files:
            errors.append(f"requested Zenodo files not found: {sorted(set(zenodo_files) - found_files)}")
    except (OSError, ValueError, http.client.HTTPException, json.JSONDecodeError) as exc:
        errors.append(f"{page_url}: {exc}")

    for index, record in enumerate(records, 1):
        if download:
            try:
                if record["expected_bytes"] is not None and (
                    not isinstance(record["expected_bytes"], int) or not 0 < record["expected_bytes"] <= MAX_BYTES
                ):
                    raise ValueError("invalid or oversized declared file size")

                def _val(url: str, rec: dict = record) -> bool:
                    return _material_url(
                        url,
                        doi,
                        rec["artifact_kind"],
                        rec["resource_doi"],
                        rec["filename"],
                        elsevier_pii=elsevier_pii,
                    )

                body, content_type = _download_material_bytes(
                    record["source_url"], validator=_val, use_accelerator=use_cloudget
                )
                _validate(body, record["filename"], content_type)
                if record["expected_bytes"] is not None and len(body) != record["expected_bytes"]:
                    raise ValueError("size differs from declared metadata")
                stem = re.sub(r"[^a-zA-Z0-9._-]", "_", doi)
                name = re.sub(r"[^a-zA-Z0-9._-]", "_", record["filename"])
                target = directory / stem / f"{index:03d}-{name}"  # type: ignore[operator]
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.parent.resolve() != directory / stem:  # type: ignore[operator]
                    raise ValueError("output directory escapes destination")
                with tempfile.TemporaryDirectory(prefix=".litkit-", dir=target.parent) as stage_dir:
                    staged = Path(stage_dir) / "payload"
                    with staged.open("xb") as handle:
                        handle.write(body)
                    os.link(staged, target)
                record.update(
                    download_status="downloaded",
                    saved_path=str(target),
                    content_type=content_type,
                    size_bytes=len(body),
                )
            except (OSError, ValueError, zipfile.BadZipFile, http.client.HTTPException) as exc:
                record.update(download_status="failed", error=str(exc))
                errors.append(f"{record['source_url']}: {exc}")
        if directory:
            try:
                client._append_manifest(str(directory), {"channel": "literature_supplement_discover", **record})
            except OSError as exc:
                errors.append(f"manifest: {exc}")
                break
    database = "Elsevier OA (Crossref + ars.els-cdn.com)" if is_elsevier else "Springer/Nature + Zenodo"
    result = client._result(
        status="error" if errors else ("ok" if records else "empty"),
        records=records,
        error=client._error("MATERIALS_INCOMPLETE", "; ".join(errors)) if errors else None,
        source_url=page_url,
        query_parameters=params,
        database=database,
    )
    result["related_zenodo_dois"] = list(related)
    if elsevier_pii:
        result["elsevier_pii"] = elsevier_pii
    result["discovery_scope"] = (
        "main_article_only"
        if records and all(record["artifact_kind"] == "main_article" for record in records)
        else "materials_found" if records else "no_materials_found"
    )
    result["gaps"] = (
        ["publisher page yielded no supplementary links or linked Zenodo files"]
        if result["discovery_scope"] == "main_article_only"
        else []
    )
    return result
