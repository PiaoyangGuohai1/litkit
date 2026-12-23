"""Audited Europe PMC supplementary bundle discovery and retrieval."""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
import re
import socket
import stat
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
import zipfile
import zlib
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from ..search import http as search_http
from . import downloader

BASE = "https://www.ebi.ac.uk/europepmc/webservices/rest"
MAX_BYTES = 128 * 1024 * 1024
MAX_UNCOMPRESSED = 512 * 1024 * 1024
METADATA_LIMIT = 8 * 1024 * 1024
DEFAULT_TIMEOUT = 120.0
PMCID = re.compile(r"PMC[1-9][0-9]*")
_DOWNLOAD_SEMAPHORE = threading.BoundedSemaphore(2)


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _source_url(url: str) -> bool:
    parsed = urllib.parse.urlsplit(url)
    return (
        parsed.scheme == "https"
        and parsed.hostname == "www.ebi.ac.uk"
        and parsed.port in (None, 443)
        and not parsed.username
        and not parsed.password
        and not parsed.fragment
        and parsed.path.startswith("/europepmc/webservices/rest/")
    )


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("Europe PMC redirect requires explicit review")


def _http(url: str, limit: int, timeout: float = DEFAULT_TIMEOUT) -> dict:
    if not _source_url(url):
        raise ValueError("URL outside Europe PMC REST source")
    request = urllib.request.Request(url, headers={"User-Agent": search_http.USER_AGENT, "Accept": "*/*"})
    opener = urllib.request.build_opener(_NoRedirect())
    try:
        response = opener.open(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        response = exc
    with response:
        final_url = response.geturl()
        if final_url != url or not _source_url(final_url):
            raise ValueError("final URL outside Europe PMC REST source")
        declared = response.headers.get("Content-Length")
        if declared is not None and int(declared) > limit:
            raise ValueError("response exceeds size limit")
        read_error = None
        try:
            body = response.read(limit + 1)
        except http.client.IncompleteRead as exc:
            body = exc.partial
            read_error = f"incomplete HTTP read: received {len(body)} bytes, {exc.expected} more expected"
        if len(body) > limit:
            raise ValueError("response exceeds size limit")
        return {
            "status": response.status,
            "content_type": response.headers.get("Content-Type", ""),
            "declared_bytes": int(declared) if declared is not None else None,
            "body": body,
            "final_url": final_url,
            "read_error": read_error,
            "transport": "urllib",
        }


def _accel_fetch(url: str, limit: int, *, timeout: float, connections: int) -> dict:
    if not _source_url(url):
        raise ValueError("URL outside Europe PMC REST source")
    with tempfile.TemporaryDirectory(prefix=".epmc-dl-") as tmpdir:
        staged = Path(tmpdir) / "bundle.bin"
        res = downloader.download_file(
            url,
            staged,
            headers={"User-Agent": search_http.USER_AGENT},
            connections=connections,
            timeout=timeout,
            max_bytes=limit,
            prefer_cloudget=True,
            prefer_aria2c=True,
            fallback_urllib=False,
        )
        if not res.get("ok"):
            raise TimeoutError(res.get("error") or "accelerated download failed")
        body = staged.read_bytes()
        return {
            "status": 200,
            "content_type": res.get("content_type") or "",
            "declared_bytes": None,
            "body": body,
            "final_url": url,
            "read_error": None,
            "transport": res.get("via") or "accelerated",
        }


def _zip_members(body: bytes) -> list[dict]:
    if not body.startswith(b"PK\x03\x04"):
        raise ValueError("ZIP signature missing")
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        infos = archive.infolist()
        if not infos:
            raise ValueError("empty ZIP directory")
        names: set[str] = set()
        total = 0
        members = []
        for info in infos:
            name = info.filename
            parts = PurePosixPath(name).parts
            if (
                not name
                or name.startswith("/")
                or "\\" in name
                or "\x00" in name
                or ".." in parts
                or not parts
                or ":" in parts[0]
                or stat.S_ISLNK(info.external_attr >> 16)
            ):
                raise ValueError("unsafe ZIP member path")
            if name in names:
                raise ValueError("duplicate ZIP member")
            names.add(name)
            total += info.file_size
            if total > MAX_UNCOMPRESSED:
                raise ValueError("ZIP uncompressed size exceeds limit")
            members.append({"name": name, "size_bytes": info.file_size})
        bad = archive.testzip()
        if bad is not None:
            raise ValueError(f"ZIP CRC failed: {bad}")
        return members


def _classify(body: bytes, content_type: str, declared_bytes: int | None) -> tuple[str, str, str | None, list[dict]]:
    if declared_bytes is not None and len(body) != declared_bytes:
        return "truncated", "failed", f"incomplete HTTP body: received {len(body)} of {declared_bytes} bytes", []
    if not body:
        return "empty", "failed", "empty response", []
    prefix = body.lstrip()[:100].lower()
    if prefix.startswith((b"<!doctype html", b"<html")) or "html" in content_type.lower():
        return "html_response", "failed", "HTML or access page, not an attachment", []
    if body.startswith(b"PK"):
        try:
            return "zip", "valid", None, _zip_members(body)
        except (ValueError, zipfile.BadZipFile, RuntimeError, OSError, EOFError, zlib.error) as exc:
            return "invalid_zip", "failed", str(exc), []
    if prefix.startswith(b"<") or "xml" in content_type.lower():
        try:
            root = ET.fromstring(body)
        except ET.ParseError:
            return "invalid_xml", "failed", "malformed XML response", []
        if root.tag.rsplit("}", 1)[-1].lower() == "errorbean":
            detail = " ".join(" ".join(root.itertext()).split())[:500]
            return "epmc_error_xml", "failed", detail or "Europe PMC errorBean", []
        return "xml_response", "failed", "XML response, not an attachment", []
    return "unknown_response", "failed", "unrecognized response type", []


def _transient(exc: Exception) -> bool:
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    return isinstance(
        reason,
        (TimeoutError, socket.timeout, ConnectionResetError, ConnectionAbortedError, BrokenPipeError),
    )


def _raw_path(outdir: Path, pmcid: str, attempt: int, body: bytes) -> Path:
    parent = outdir / "epmc" / pmcid
    parent.mkdir(parents=True, exist_ok=True)
    folder = parent / f"attempt-{attempt:02d}-{uuid.uuid4().hex}"
    folder.mkdir(mode=0o700)
    path = folder / "response.response"
    with path.open("xb") as handle:
        handle.write(body)
    return path


def _metadata(body: bytes, pmcid: str) -> tuple[str, str | None, dict | None]:
    try:
        data = json.loads(body)
        results = data["resultList"]["result"]
        if not isinstance(results, list):
            raise ValueError("result is not a list")
        matches = [item for item in results if isinstance(item, dict) and item.get("pmcid") == pmcid]
        if not matches:
            return "no_match", None, None
        item = matches[0]
        has_supp = item.get("hasSuppl")
        availability = "reported" if has_supp == "Y" else "not_reported" if has_supp == "N" else "unknown"
        return (
            "valid",
            None,
            {
                "pmcid": pmcid,
                "pmid": item.get("id"),
                "doi": item.get("doi"),
                "is_open_access": item.get("isOpenAccess"),
                "has_supplement_flag": has_supp,
                "availability": availability,
                "file_names_verified": False,
            },
        )
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        return "invalid", "invalid Europe PMC metadata JSON", None


def epmc_supplement(
    pmcid: str,
    *,
    outdir: str,
    download: bool = False,
    authorization_ref: str | None = None,
    retries: int = 1,
    backoff_seconds: float = 1.0,
    timeout: float = DEFAULT_TIMEOUT,
    use_cloudget: bool = False,
    connections: int = 8,
) -> dict:
    """Discover Europe PMC supplement metadata or fetch one bounded, auditable ZIP bundle."""
    params = {
        "pmcid": pmcid,
        "outdir": outdir,
        "download": download,
        "authorization_ref": authorization_ref,
        "retries": retries,
        "backoff_seconds": backoff_seconds,
        "timeout": timeout,
        "use_cloudget": use_cloudget,
    }
    if (
        not PMCID.fullmatch(pmcid)
        or not outdir
        or not 0 <= retries <= 3
        or not 0 <= backoff_seconds <= 30
        or not 5 <= timeout <= 600
        or not 1 <= connections <= 16
        or (download and not (authorization_ref or "").strip())
    ):
        return search_http.make_result(
            status="error",
            error=search_http.make_error(
                "INVALID_ARGUMENT",
                "PMCID, outdir and bounded retry/timeout settings required; download also requires authorization_ref",
            ),
            query_parameters=params,
            database="Europe PMC",
        )
    directory = Path(outdir).resolve()
    if not download:
        query = urllib.parse.urlencode({"query": pmcid, "format": "json", "resultType": "core", "pageSize": 1})
        url = f"{BASE}/search?{query}"
    else:
        url = f"{BASE}/{pmcid}/supplementaryFiles?inlineImages=no"
    records = []
    metadata = None
    for number in range(1, retries + 2):
        record = {
            "channel": "literature_epmc_supplement",
            "mode": "download" if download else "discover",
            "pmcid": pmcid,
            "source_url": url,
            "requested_at": _utc(),
            "attempt_number": number,
            "attempt_id": uuid.uuid4().hex,
            "authorization_ref": authorization_ref if download else None,
            "http_status": None,
            "content_type": None,
            "declared_bytes": None,
            "size_bytes": None,
            "sha256": None,
            "raw_path": None,
            "validated_path": None,
            "detected_type": None,
            "validation_status": "failed",
            "failure_reason": None,
            "retryable": False,
            "evidence_use_status": "not_assessed",
            "transport": None,
            "members": [],
        }
        try:
            limit = MAX_BYTES if download else METADATA_LIMIT
            has_accel = bool(downloader.find_cloudget() or downloader.find_aria2c())
            if download and use_cloudget and has_accel:
                with _DOWNLOAD_SEMAPHORE:
                    response = _accel_fetch(url, limit, timeout=timeout, connections=connections)
            elif download:
                with _DOWNLOAD_SEMAPHORE:
                    response = _http(url, limit) if timeout == DEFAULT_TIMEOUT else _http(url, limit, timeout)
            else:
                response = _http(url, limit) if timeout == DEFAULT_TIMEOUT else _http(url, limit, timeout)
            body = response["body"]
            record.update(
                http_status=response["status"],
                content_type=response["content_type"],
                declared_bytes=response["declared_bytes"],
                size_bytes=len(body),
                sha256=hashlib.sha256(body).hexdigest(),
                final_url=response["final_url"],
                transport=response.get("transport", "urllib"),
            )
            raw = _raw_path(directory, pmcid, number, body)
            record["raw_path"] = str(raw)
            if response.get("read_error"):
                record.update(
                    detected_type="truncated",
                    validation_status="failed",
                    failure_reason=response["read_error"],
                )
            elif download:
                detected, valid, failure, members = _classify(
                    body, response["content_type"], response["declared_bytes"]
                )
                record.update(
                    detected_type=detected,
                    validation_status=valid,
                    failure_reason=failure,
                    members=members,
                )
                if response["status"] != 200:
                    record["validation_status"] = "failed"
                    record["failure_reason"] = f"HTTP {response['status']}: {failure or 'request rejected'}"
                elif valid == "valid":
                    validated = raw.with_name("attachment.zip")
                    os.link(raw, validated)
                    record["validated_path"] = str(validated)
            else:
                state, failure, metadata = (
                    _metadata(body, pmcid)
                    if response["status"] == 200
                    else ("failed", f"HTTP {response['status']}", None)
                )
                record.update(
                    detected_type="json_metadata" if state in {"valid", "no_match"} else "invalid_json",
                    validation_status=state,
                    failure_reason=failure,
                )
            record["retryable"] = (
                response["status"] == 429
                or 500 <= response["status"] <= 599
                or bool(response.get("read_error") and response["status"] not in {403, 404})
            )
        except (OSError, ValueError, urllib.error.URLError) as exc:
            record.update(detected_type="transport_error", failure_reason=str(exc), retryable=_transient(exc))
        records.append(record)
        try:
            search_http.append_manifest(str(directory), record)
        except OSError as exc:
            return search_http.make_result(
                status="error",
                records=records,
                source_url=url,
                error=search_http.make_error("MANIFEST_FAILED", str(exc)),
                query_parameters=params,
                database="Europe PMC",
            )
        if not record["retryable"] or number > retries:
            break
        time.sleep(backoff_seconds * (2 ** (number - 1)))
    last = records[-1]
    if download:
        status = "ok" if last["validation_status"] == "valid" else "error"
    else:
        status = (
            "ok"
            if last["validation_status"] == "valid"
            else "empty" if last["validation_status"] == "no_match" else "error"
        )
    result = search_http.make_result(
        status=status,
        records=records,
        source_url=url,
        error=(
            search_http.make_error("MATERIAL_UNAVAILABLE", last["failure_reason"] or "response did not validate")
            if status == "error"
            else None
        ),
        query_parameters=params,
        database="Europe PMC",
    )
    if not download:
        result["discovery"] = metadata
        result["discovery_limit"] = "metadata flag only; no attachment names or contents verified"
    return result
