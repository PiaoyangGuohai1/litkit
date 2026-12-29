"""Multi-channel batch fetch pipeline (PMC XML -> OA PDF -> access-discover -> optional supplements -> pending Ablesci queue)."""

from __future__ import annotations

import csv
import json
import re
from pathlib import Path
from typing import Any

from ..search import http, openalex, pubmed
from . import ablesci, access, downloader, epmc_supplements, supplements

PMCID_RE = re.compile(r"^PMC\d+$", re.I)
PMID_RE = re.compile(r"^\d{1,12}$")
ARXIV_RE = re.compile(r"^(?:arxiv:)?(\d{4}\.\d{4,5}(?:v\d+)?)$", re.I)


def _classify_id(raw: str) -> dict[str, Any]:
    token = raw.strip()
    m_ax = ARXIV_RE.fullmatch(token)
    if m_ax:
        ax_id = m_ax.group(1)
        return {"input_id": token, "doi": f"10.48550/arXiv.{ax_id}", "pmid": None, "pmcid": None, "arxiv": ax_id}
    doi = ablesci.normalize_doi(token)
    if doi:
        return {"input_id": token, "doi": doi, "pmid": None, "pmcid": None, "arxiv": None}
    if PMCID_RE.fullmatch(token):
        return {"input_id": token, "doi": None, "pmid": None, "pmcid": token.upper(), "arxiv": None}
    if PMID_RE.fullmatch(token):
        return {"input_id": token, "doi": None, "pmid": token, "pmcid": None, "arxiv": None}
    return {"input_id": token, "doi": None, "pmid": None, "pmcid": None, "arxiv": None}


def parse_pipeline_inputs(ids: list[str] | None = None, input_path: str | None = None) -> list[dict[str, Any]]:
    raw_entries: list[dict[str, Any]] = []
    for raw in ids or []:
        if raw.strip():
            raw_entries.append(_classify_id(raw))
    if input_path:
        path = Path(input_path)
        text = path.read_text(encoding="utf-8")
        stripped = text.lstrip()
        if stripped.startswith("{") or stripped.startswith("["):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                parsed = [json.loads(line) for line in text.splitlines() if line.strip()]
            items = parsed.get("records") or parsed.get("items") or [] if isinstance(parsed, dict) else parsed
            for it in items:
                if isinstance(it, dict):
                    raw_entries.append(
                        {
                            "input_id": str(it.get("doi") or it.get("pmcid") or it.get("pmid") or ""),
                            "doi": ablesci.normalize_doi(it.get("doi")),
                            "pmid": str(it["pmid"]).strip() if it.get("pmid") else None,
                            "pmcid": str(it["pmcid"]).strip().upper() if it.get("pmcid") else None,
                            "arxiv": str(it["arxiv"]).strip() if it.get("arxiv") else None,
                            "title": it.get("title"),
                            "journal": it.get("journal"),
                            "year": it.get("year") or it.get("pubdate"),
                        }
                    )
                elif isinstance(it, str) and it.strip():
                    raw_entries.append(_classify_id(it))
        elif path.suffix.lower() in {".tsv", ".csv"}:
            delim = "\t" if path.suffix.lower() == ".tsv" else ","
            with path.open(newline="", encoding="utf-8") as fh:
                reader = csv.DictReader(fh, delimiter=delim)
                for row in reader:
                    low = {k.lower(): (v or "").strip() for k, v in row.items() if k}
                    doi = ablesci.normalize_doi(low.get("doi"))
                    pmid = low.get("pmid") or None
                    pmcid = (low.get("pmcid") or "").upper() or None
                    if not (doi or pmid or pmcid):
                        ident = low.get("id") or ""
                        if ident:
                            raw_entries.append(_classify_id(ident))
                        continue
                    raw_entries.append(
                        {
                            "input_id": doi or pmcid or pmid or "",
                            "doi": doi,
                            "pmid": pmid,
                            "pmcid": pmcid,
                            "arxiv": low.get("arxiv") or None,
                            "title": low.get("title") or None,
                            "journal": low.get("journal") or None,
                            "year": low.get("year") or None,
                        }
                    )
        else:
            for line in text.splitlines():
                token = line.split("#", 1)[0].strip()
                if token:
                    raw_entries.append(_classify_id(token))

    deduped: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in raw_entries:
        key = (
            (entry.get("doi") or "").lower()
            or (entry.get("pmcid") or "").upper()
            or (entry.get("pmid") or "")
            or entry.get("input_id", "")
        )
        if not key or key in seen:
            continue
        seen.add(key)
        entry.setdefault("title", None)
        entry.setdefault("journal", None)
        entry.setdefault("year", None)
        entry.setdefault("arxiv", None)
        entry["fulltext_status"] = "pending"
        entry["fulltext_via"] = None
        entry["fulltext_path"] = None
        entry["supplement_status"] = "not_requested"
        entry["supplement_paths"] = []
        entry["errors"] = []
        deduped.append(entry)
    return deduped


def _chunks(items: list[Any], size: int = 5) -> list[list[Any]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def _merge_meta(entry: dict[str, Any], rec: dict[str, Any]) -> None:
    if not entry.get("doi") and rec.get("doi"):
        entry["doi"] = ablesci.normalize_doi(rec.get("doi"))
    if not entry.get("pmid") and rec.get("pmid"):
        entry["pmid"] = str(rec["pmid"])
    if not entry.get("pmcid") and rec.get("pmcid"):
        entry["pmcid"] = str(rec["pmcid"]).upper()
    if not entry.get("title") and rec.get("title"):
        entry["title"] = rec["title"]
    if not entry.get("journal") and rec.get("journal"):
        entry["journal"] = rec["journal"]
    if not entry.get("year") and (rec.get("year") or rec.get("pubdate")):
        entry["year"] = str(rec.get("year") or rec.get("pubdate"))


def _record_supplement_result(
    entry: dict[str, Any],
    sres: dict[str, Any],
    *,
    label: str | None = None,
) -> list[str]:
    status = sres.get("status", "error")
    entry["supplement_status"] = f"{status}:{label}" if label else status
    if status == "error" and sres.get("error"):
        entry["errors"].append(f"supplements:{sres['error'].get('message') or 'failed'}")
    return [r["saved_path"] for r in sres.get("records") or [] if r.get("saved_path")]


def _fetch_entry_supplements(
    entry: dict[str, Any],
    *,
    supp_dir: Path,
    download_supplements: bool,
    authorization_ref: str | None,
    use_cloudget: bool,
    timeout: float,
) -> None:
    doi = (entry.get("doi") or "").lower()
    pmcid = entry.get("pmcid")

    if doi.startswith(("10.1038/", "10.1007/", "10.5281/zenodo.")):
        sres = supplements.discover_supplements(
            doi, outdir=str(supp_dir), download=download_supplements, use_cloudget=use_cloudget
        )
        entry["supplement_paths"] = _record_supplement_result(entry, sres)
        return

    if pmcid:
        if not (download_supplements and not (authorization_ref or "").strip()):
            eres = epmc_supplements.epmc_supplement(
                pmcid,
                outdir=str(supp_dir / pmcid),
                download=download_supplements,
                authorization_ref=authorization_ref,
                retries=2,
                timeout=timeout,
                use_cloudget=use_cloudget,
            )
            last = (eres.get("records") or [{}])[-1]
            if eres.get("status") == "ok":
                entry["supplement_status"] = "ok:epmc"
                entry["supplement_paths"] = [last["validated_path"]] if last.get("validated_path") else []
                return
            if not doi.startswith("10.1016/"):
                detail = (
                    (eres.get("error") or {}).get("message")
                    or last.get("failure_reason")
                    or last.get("detected_type")
                    or "epmc_failed"
                )
                entry["supplement_status"] = f"error:{last.get('detected_type') or 'epmc_failed'}"
                entry["errors"].append(f"supplements:{detail}")
                entry["supplement_paths"] = []
                return
        elif not doi.startswith("10.1016/"):
            entry["supplement_status"] = "error:authorization_ref_required"
            entry["errors"].append("supplements:EPMC supplement download requires --authorization-ref")
            entry["supplement_paths"] = []
            return

    if doi.startswith("10.1016/"):
        sres = supplements.discover_supplements(
            doi, outdir=str(supp_dir), download=download_supplements, use_cloudget=use_cloudget
        )
        entry["supplement_paths"] = _record_supplement_result(entry, sres, label="elsevier_oa")
        return

    entry["supplement_status"] = "no_supported_channel"
    entry["supplement_paths"] = []


def _write_worklist(path: Path, entries: list[dict[str, Any]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh, delimiter="\t", lineterminator="\n")
        writer.writerow(["input_id", "pmid", "pmcid", "doi", "year", "journal", "title", "reason"])
        for entry in entries:
            writer.writerow(
                [
                    entry.get("input_id") or "",
                    entry.get("pmid") or "",
                    entry.get("pmcid") or "",
                    entry.get("doi") or "",
                    entry.get("year") or "",
                    entry.get("journal") or "",
                    entry.get("title") or "",
                    "; ".join(entry.get("errors") or []) or "unresolved",
                ]
            )


def run_pipeline(
    entries: list[dict[str, Any]],
    *,
    outdir: str,
    xml_first: bool = True,
    always_pdf: bool = False,
    with_supplements: bool = False,
    download_supplements: bool = False,
    authorization_ref: str | None = None,
    use_cloudget: bool = True,
    timeout: float = epmc_supplements.DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Run XML -> OA PDF -> arXiv direct -> access-discover -> supplements -> pending Ablesci queue + manual worklist."""
    if not entries:
        return http.make_result(status="empty", records=[], database="litkit pipeline")

    root = Path(outdir).resolve()
    xml_dir = root / "xml"
    pdf_dir = root / "pdf"
    access_dir = root / "access"
    supp_dir = root / "supplements"
    ablesci_dir = root / "ablesci"
    root.mkdir(parents=True, exist_ok=True)

    # 1. PMC XML (batch-resolve DOI -> PMCID/PMID first when xml_first is enabled)
    if xml_first:
        doi_only = [
            e for e in entries if e.get("doi") and not e.get("pmcid") and not e.get("pmid") and not e.get("arxiv")
        ]
        if doi_only:
            resolved_ids = openalex.resolve_work_ids([str(e["doi"]) for e in doi_only])
            for entry in doi_only:
                meta = resolved_ids.get(str(entry["doi"]).lower())
                if meta:
                    _merge_meta(entry, meta)

        xml_targets = [e for e in entries if e.get("pmcid") or e.get("pmid")]
        for chunk in _chunks(xml_targets, 5):
            req_ids = [e.get("pmcid") or e["pmid"] for e in chunk]
            res = pubmed.fetch(req_ids, outdir=str(xml_dir))
            recs = res.get("records") or []
            for entry, rec in zip(chunk, recs):
                _merge_meta(entry, rec)
                xml_path = rec.get("xml_path") or rec.get("saved_path")
                if rec.get("has_body") and xml_path and Path(xml_path).is_file():
                    entry["fulltext_status"] = "ok"
                    entry["fulltext_via"] = f"xml:{rec.get('via') or 'pmc'}"
                    entry["fulltext_path"] = xml_path
                elif rec.get("reason"):
                    entry["errors"].append(f"xml:{rec['reason']}")

    # 2. OA PDF via OpenAlex / PMC AWS
    oa_targets = [
        e
        for e in entries
        if (always_pdf or e["fulltext_status"] != "ok") and (e.get("doi") or e.get("pmid"))
    ]
    for chunk in _chunks(oa_targets, 5):
        req_ids = [e.get("doi") or e["pmid"] for e in chunk]
        res = openalex.oa_fetch(req_ids, outdir=str(pdf_dir), download_pdf=True)
        recs = res.get("records") or []
        for entry, rec in zip(chunk, recs):
            _merge_meta(entry, rec)
            pdf_path = rec.get("pdf_path")
            if rec.get("pdf_status") == "downloaded" and pdf_path:
                check = downloader.validate_pdf(Path(pdf_path), expected_title=entry.get("title"))
                if check["valid"]:
                    if entry["fulltext_status"] != "ok":
                        entry["fulltext_status"] = "ok"
                        entry["fulltext_via"] = f"oa_fetch:{rec.get('pdf_via') or 'oa'}"
                        entry["fulltext_path"] = pdf_path
                    else:
                        entry["pdf_path"] = pdf_path
                else:
                    entry["errors"].append(f"oa_fetch:{check['reason']}")
            else:
                reason = rec.get("pdf_error") or rec.get("pdf_status") or "no_pdf"
                entry["errors"].append(f"oa_fetch:{reason}")

    # 2b. Direct arXiv PDF if entry carries an arXiv ID and still unresolved
    for entry in entries:
        if entry["fulltext_status"] == "ok" or not entry.get("arxiv"):
            continue
        ax_id = entry["arxiv"]
        dest = pdf_dir / f"arxiv_{re.sub(r'[^A-Za-z0-9._-]+', '_', ax_id)}.pdf"
        dl = downloader.download_file(
            f"https://arxiv.org/pdf/{ax_id}.pdf",
            dest,
            prefer_cloudget=use_cloudget,
            prefer_aria2c=use_cloudget,
        )
        if dl.get("ok"):
            check = downloader.validate_pdf(dest, expected_title=entry.get("title"))
            if check["valid"]:
                entry["fulltext_status"] = "ok"
                entry["fulltext_via"] = f"arxiv:{dl.get('via')}"
                entry["fulltext_path"] = str(dest)
            else:
                dest.unlink(missing_ok=True)
                entry["errors"].append(f"arxiv:{check['reason']}")
        else:
            entry["errors"].append(f"arxiv:{dl.get('error') or 'download_failed'}")

    # 3. Article-level public access discovery
    access_targets = [
        e for e in entries if e["fulltext_status"] != "ok" and (e.get("doi") or e.get("pmid"))
    ]
    for chunk in _chunks(access_targets, 5):
        req_ids = [e.get("doi") or e["pmid"] for e in chunk]
        res = access.discover_access(req_ids, outdir=str(access_dir), download_pdf=True)
        recs = res.get("records") or []
        for entry, rec in zip(chunk, recs):
            _merge_meta(entry, rec)
            saved = rec.get("saved_path")
            if rec.get("download_status") == "downloaded" and saved:
                check = downloader.validate_pdf(Path(saved), expected_title=entry.get("title"))
                if check["valid"]:
                    entry["fulltext_status"] = "ok"
                    entry["fulltext_via"] = "access_discover"
                    entry["fulltext_path"] = saved
                else:
                    entry["errors"].append(f"access_discover:{check['reason']}")
            else:
                entry["errors"].append(f"access_discover:{rec.get('reason') or rec.get('access_state') or 'none'}")

    # 4. Optional supplements
    if with_supplements:
        for entry in entries:
            _fetch_entry_supplements(
                entry,
                supp_dir=supp_dir,
                download_supplements=download_supplements,
                authorization_ref=authorization_ref,
                use_cloudget=use_cloudget,
                timeout=timeout,
            )

    # 5. Route unresolved paywalled DOIs into pending-approval Ablesci queue (NEVER auto-executes)
    unresolved = [e for e in entries if e["fulltext_status"] != "ok"]
    with_doi = [
        {
            "doi": e["doi"],
            "pmid": e.get("pmid"),
            "pmcid": e.get("pmcid"),
            "title": e.get("title"),
            "journal": e.get("journal"),
            "year": e.get("year"),
            "reason": "; ".join(e["errors"]),
        }
        for e in unresolved
        if e.get("doi") and not ablesci.is_preprint_doi(e["doi"])
    ]
    without_doi = [e for e in unresolved if not e.get("doi") or ablesci.is_preprint_doi(e["doi"])]

    queue_info = ablesci.create_queue(with_doi, outdir=str(ablesci_dir)) if with_doi else None
    worklist_path = root / "manual_worklist.tsv"
    if without_doi:
        _write_worklist(worklist_path, without_doi)

    counts = {
        "total": len(entries),
        "resolved": sum(1 for e in entries if e["fulltext_status"] == "ok"),
        "xml": sum(1 for e in entries if (e.get("fulltext_via") or "").startswith("xml:")),
        "oa_pdf": sum(1 for e in entries if (e.get("fulltext_via") or "").startswith(("oa_fetch:", "arxiv:"))),
        "access_discover": sum(1 for e in entries if e.get("fulltext_via") == "access_discover"),
        "ablesci_queued": len(with_doi),
        "manual_worklist": len(without_doi),
    }
    summary = {
        "status": "ok",
        "database": "litkit pipeline",
        "counts": counts,
        "queue_path": queue_info["queue_path"] if queue_info else None,
        "worklist_path": str(worklist_path) if without_doi else None,
        "records": entries,
        "next_steps": (
            [
                f"Review queue and confirm with user: {queue_info['queue_path']}",
                "Enable Ablesci once if needed: litkit auth ablesci --enable --accept-terms",
                f"litkit ablesci approve --queue {queue_info['queue_path']} --approved-by <name>",
                f"litkit ablesci execute --queue {queue_info['queue_path']} --outdir {ablesci_dir / 'files'} --runner auto",
            ]
            if queue_info
            else []
        ),
    }
    summary_path = root / "pipeline-summary.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary["summary_path"] = str(summary_path)
    return summary
