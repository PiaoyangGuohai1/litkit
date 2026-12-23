"""PubMed search and PMC / Europe PMC open-access JATS XML & AWS PDF retrieval."""

from __future__ import annotations

import hashlib
import json
import re
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from . import http

ABSTRACT_CAP = 2000
SEARCH_ABSTRACT_CAP = 500
BODY_PREVIEW_CAP = 4000


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _text_of(el: ET.Element | None) -> str:
    if el is None:
        return ""
    return " ".join("".join(el.itertext()).split())


def _find_all(root: ET.Element, name: str) -> list[ET.Element]:
    return [el for el in root.iter() if _local(el.tag) == name]


def _find_one(root: ET.Element, name: str) -> ET.Element | None:
    for el in root.iter():
        if _local(el.tag) == name:
            return el
    return None


def parse_jats_summary(xml_text: str) -> dict[str, Any] | None:
    stripped = xml_text.strip()
    if not stripped.startswith("<"):
        return None
    try:
        root = ET.fromstring(stripped)
    except ET.ParseError:
        return None
    title = _text_of(_find_one(root, "article-title"))
    abstracts = [_text_of(el) for el in _find_all(root, "abstract") if _text_of(el)]
    abstract = abstracts[0][:ABSTRACT_CAP] if abstracts else ""
    pmid = None
    doi = None
    pmcid = None
    for el in _find_all(root, "article-id"):
        kind = (el.get("pub-id-type") or "").lower()
        value = (el.text or "").strip()
        if kind == "pmid":
            pmid = value
        elif kind == "doi":
            doi = value
        elif kind in {"pmc", "pmcid"}:
            pmcid = http.normalize_pmcid(value)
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


def _pubmed_abstracts(ids: list[str]) -> dict[str, str]:
    status, body, err = http.eutils_get(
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


def search(query: str | None = None, *, page_size: int = 10) -> dict[str, Any]:
    """Search PubMed via NCBI E-utilities (esearch + esummary + elink PMC map + abstracts)."""
    params = {"query": query, "page_size": page_size}
    if not query or not str(query).strip():
        return http.make_result(
            status="error",
            error=http.make_error("INVALID_ARGUMENT", "query is required"),
            query_parameters=params,
        )
    if page_size < 1 or page_size > http.MAX_PAGE_SIZE:
        return http.make_result(
            status="error",
            error=http.make_error("INVALID_ARGUMENT", f"page_size must be 1-{http.MAX_PAGE_SIZE}"),
            query_parameters=params,
        )
    term = str(query).strip()
    status, body, err = http.eutils_get(
        "esearch",
        {"db": "pubmed", "term": term, "retmode": "json", "retmax": page_size},
    )
    source = f"{http.EUTILS}/esearch.fcgi"
    if err:
        return http.make_result(
            status="error",
            error=http.make_error("HTTP_ERROR" if status else "NETWORK_ERROR", err),
            source_url=source,
            query_parameters=params,
        )
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        return http.make_result(
            status="error",
            error=http.make_error("INVALID_RESPONSE", "esearch did not return JSON"),
            source_url=source,
            query_parameters=params,
        )
    result = parsed.get("esearchresult") or {}
    ids = [str(x) for x in (result.get("idlist") or [])]
    total = int(result.get("count") or 0)
    pagination = {"total": total, "page_size": page_size, "has_more": total > len(ids)}
    if not ids:
        return http.make_result(
            status="empty",
            source_url=source,
            query_parameters=params,
            pagination=pagination,
        )
    status, summary_body, err = http.eutils_get(
        "esummary",
        {"db": "pubmed", "id": ",".join(ids), "retmode": "json"},
    )
    if err:
        return http.make_result(
            status="error",
            error=http.make_error("HTTP_ERROR" if status else "NETWORK_ERROR", err),
            source_url=f"{http.EUTILS}/esummary.fcgi",
            query_parameters=params,
            pagination=pagination,
        )
    try:
        summary = json.loads(summary_body)
    except json.JSONDecodeError:
        return http.make_result(
            status="error",
            error=http.make_error("INVALID_RESPONSE", "esummary did not return JSON"),
            source_url=f"{http.EUTILS}/esummary.fcgi",
            query_parameters=params,
            pagination=pagination,
        )
    summary_result = summary.get("result") or {}
    _, elink_body, elink_err = http.eutils_get(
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
        except json.JSONDecodeError:
            pmc_map = {}
    abstracts = _pubmed_abstracts(ids)
    records: list[dict[str, Any]] = []
    for pmid in ids:
        raw = summary_result.get(pmid) or {}
        ids_map = article_ids(raw)
        pmcid = http.normalize_pmcid(ids_map.get("pmc") or ids_map.get("pmcid")) or pmc_map.get(pmid)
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
    return http.make_result(
        status="ok",
        records=records,
        source_url=source,
        query_parameters=params,
        pagination=pagination,
    )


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


def fetch_pmc_aws_pdf(pmcid: str) -> tuple[bytes | None, str | None, int | None, str | None]:
    prefix = urllib.parse.quote(f"{pmcid}.", safe="")
    _, body, err = http.http_get(f"{http.PMC_AWS}/?list-type=2&prefix={prefix}", timeout=45.0)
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

    def _ver(key: str) -> int:
        match = re.match(rf"{re.escape(pmcid)}\.(\d+)/", key)
        return int(match.group(1)) if match else 10**9

    key = sorted(pdf_keys, key=_ver)[0]
    match = re.match(rf"{re.escape(pmcid)}\.(\d+)/", key)
    if match is None:
        return None, None, None, "PMC AWS PDF key has an unexpected format"
    pdf_version = int(match.group(1))
    pdf_url = f"{http.PMC_AWS}/{urllib.parse.quote(key, safe='/')}"
    pdf_status, pdf_bytes, content_type, pdf_err = http.http_get_bytes(pdf_url)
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


def _pdf_status(download_pdf: bool, pdf_path: str | None, pdf_err: str | None) -> str:
    if not download_pdf:
        return "not_requested"
    if pdf_path:
        return "downloaded"
    if pdf_err == "no PMC AWS PDF is available for this article":
        return "not_available"
    return "error"


def _s3_list_versions(pmcid: str) -> list[int]:
    prefix = urllib.parse.quote(f"{pmcid}.", safe=".")
    status, body, err = http.http_get(
        f"{http.PMC_AWS}/?list-type=2&prefix={prefix}&delimiter=/",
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
    status, body, err = http.http_get(
        f"{http.PMC_AWS}/metadata/{pmcid}.{version}.json",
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
    status, body, err = http.http_get(
        f"{http.PMC_AWS}/{pmcid}.{version}/{pmcid}.{version}.xml",
        timeout=45.0,
    )
    if err or status != 200 or not body.strip().startswith("<"):
        return None, None
    parsed = parse_jats_summary(body)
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


def fetch_xml_for_pmcid(
    pmcid: str,
) -> tuple[str | None, str | None, str | None, dict[str, Any] | None]:
    xml_text, s3meta = _fetch_s3_xml(pmcid)
    if xml_text:
        return xml_text, "pmc_s3", None, s3meta
    numeric = http.pmcid_numeric(pmcid)
    _, body, err = http.eutils_get(
        "efetch",
        {"db": "pmc", "id": numeric, "rettype": "xml"},
        timeout=45.0,
    )
    if not err and body.strip().startswith("<"):
        parsed = parse_jats_summary(body)
        if parsed and parsed["has_body"]:
            return body, "pmc", None, None
        _, epmc_body, epmc_err = http.http_get(
            f"{http.EPMC_XML}/{pmcid}/fullTextXML",
            timeout=45.0,
        )
        if not epmc_err and epmc_body.strip().startswith("<"):
            epmc_parsed = parse_jats_summary(epmc_body)
            if epmc_parsed and epmc_parsed["has_body"]:
                return epmc_body, "europepmc", None, None
        if parsed:
            return body, "pmc", None, None
        if epmc_err:
            return None, None, epmc_err, None
        return None, None, "no JATS body from PMC or Europe PMC", None
    if err:
        _, epmc_body, epmc_err = http.http_get(
            f"{http.EPMC_XML}/{pmcid}/fullTextXML",
            timeout=45.0,
        )
        if not epmc_err and epmc_body.strip().startswith("<"):
            return epmc_body, "europepmc", None, None
        return None, None, err, None
    return None, None, "PMC efetch did not return XML", None


def resolve_pmcid(identifier: str) -> tuple[str | None, str | None, str | None]:
    value = identifier.strip()
    if value.upper().startswith("PMC"):
        pmcid = http.normalize_pmcid(value)
        if pmcid:
            return None, pmcid, None
        return None, None, f"not a PMID or PMCID: {identifier}{http.id_hint(identifier)}"
    if not http.PMID_RE.match(value):
        return None, None, f"not a PMID or PMCID: {identifier}{http.id_hint(identifier)}"
    _, body, err = http.eutils_get(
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
        mapping = elink_pmc_map(json.loads(body))
    except json.JSONDecodeError:
        return value, None, "elink did not return JSON"
    return value, mapping.get(value), None


def fetch(
    ids: list[str],
    *,
    outdir: str | None = None,
    download_pdf: bool = False,
) -> dict[str, Any]:
    """Fetch open-access JATS XML (and optional PMC AWS PDF) for 1-5 PMIDs or PMCIDs."""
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
    fatal: dict[str, str] | None = None
    for raw_id in ids:
        pmid, pmcid, resolve_err = resolve_pmcid(str(raw_id))
        if resolve_err and not pmcid and not http.PMID_RE.match(str(raw_id).strip()):
            return http.make_result(
                status="error",
                error=http.make_error("INVALID_ARGUMENT", resolve_err),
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
                    "xml_path": None,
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
            pdf_bytes, pdf_url, pdf_version, pdf_err = fetch_pmc_aws_pdf(pmcid)
        xml_text, via, fetch_err, s3meta = fetch_xml_for_pmcid(pmcid)
        if fetch_err and not xml_text:
            fatal = http.make_error("HTTP_ERROR" if "HTTP" in fetch_err else "NETWORK_ERROR", fetch_err)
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
                    "xml_path": None,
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
        parsed = parse_jats_summary(xml_text or "") or {}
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
                "xml_path": saved,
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
        error = fatal or http.make_error("HTTP_ERROR", "fetch failed")
    else:
        status = "empty"
        error = None
    for rec in records:
        http.append_manifest(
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
    return http.make_result(
        status=status,
        records=records,
        source_url=f"{http.EUTILS}/efetch.fcgi",
        query_parameters=params,
        error=error,
    )
