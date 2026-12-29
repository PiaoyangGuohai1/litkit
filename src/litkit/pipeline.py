"""Thin end-to-end single-paper ingest glue: target -> fetch -> parse -> translate -> shelf.

Every individual stage remains independently callable; `ingest_target` chains only up to `--until`.
Ablesci is NEVER auto-executed here: unresolved non-preprint DOIs only emit a pending queue file.
"""

from __future__ import annotations

import re
import subprocess
import sys
import urllib.parse
import webbrowser
from pathlib import Path
from typing import Any

from .config import LitkitConfig, load_config
from .fetch import batch_pipeline
from .fetch.batch_pipeline import parse_pipeline_inputs, run_pipeline
from .parse import (
    build_and_ingest_paper_html,
    build_paper_html,
    convert_pdf_to_md,
    convert_xml_file,
)
from .shelf.store import ensure_shelf_server

VALID_UNTIL = ("fetch", "md", "html", "shelf")


def _safe_slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text.strip()).strip("_.")[:80] or "paper"


def ingest_target(
    target: str | Path,
    *,
    outdir: str | Path | None = None,
    until: str = "shelf",
    translate_live: bool = False,
    no_translate: bool = False,
    no_shelf: bool = False,
    shelf_dir: str | Path | None = None,
    remark: str = "",
    category: str = "",
    tags: str = "",
    one_liner: str = "",
    paper_id: str = "",
    open_browser: bool = False,
    config: LitkitConfig | None = None,
) -> dict[str, Any]:
    """Chain fetch -> parse -> translate -> shelf for a local PDF/XML/MD or remote DOI/PMID/PMCID/arXiv."""
    if until not in VALID_UNTIL:
        raise ValueError(f"--until must be one of {', '.join(VALID_UNTIL)} (got {until!r})")

    cfg = config or load_config(shelf_dir=shelf_dir)
    raw_target = str(target).strip()
    local_path = Path(raw_target).expanduser()
    is_local = local_path.is_file()

    pdf_path: Path | None = None
    xml_path: Path | None = None
    md_path: Path | None = None
    stages: list[str] = []
    fetch_info: dict[str, Any] = {}

    if is_local:
        resolved = local_path.resolve()
        ext = resolved.suffix.lower()
        work_dir = Path(outdir).expanduser().resolve() if outdir else resolved.parent
        work_dir.mkdir(parents=True, exist_ok=True)
        if ext == ".pdf":
            pdf_path = resolved
        elif ext in {".xml", ".nxml"}:
            xml_path = resolved
        elif ext in {".md", ".markdown"}:
            md_path = resolved
        else:
            return {
                "ok": False,
                "error": f"Unsupported local file extension: {ext} (expected .pdf, .xml, or .md)",
            }
        fetch_info = {"source": "local", "path": str(resolved)}
        if until == "fetch":
            return {
                "ok": True,
                "until": until,
                "stages": ["local"],
                "fetch": fetch_info,
                "path": str(resolved),
            }
    else:
        entries = batch_pipeline.parse_pipeline_inputs([raw_target])
        if not entries or not any(entries[0].get(k) for k in ("doi", "pmid", "pmcid", "arxiv")):
            return {
                "ok": False,
                "error": f"Could not resolve target as local file or DOI/PMID/PMCID/arXiv: {raw_target}",
            }
        slug = _safe_slug(raw_target)
        work_dir = Path(outdir).expanduser().resolve() if outdir else (Path.cwd() / "litkit_ingest" / slug)
        work_dir.mkdir(parents=True, exist_ok=True)
        stages.append("fetch")

        summary = batch_pipeline.run_pipeline(
            entries,
            outdir=str(work_dir),
            xml_first=True,
            always_pdf=False,
        )
        fetch_info = summary
        rec = (summary.get("records") or [{}])[0]
        ft_path_str = rec.get("fulltext_path")
        if rec.get("fulltext_status") == "ok" and ft_path_str:
            ft_path = Path(ft_path_str)
            if ft_path.suffix.lower() in {".xml", ".nxml"}:
                xml_path = ft_path
            else:
                pdf_path = ft_path
        elif summary.get("queue_path"):
            return {
                "ok": False,
                "status": "needs_manual_or_ablesci",
                "target": raw_target,
                "doi": rec.get("doi"),
                "stages": stages,
                "queue_file": summary["queue_path"],
                "next_steps": summary.get("next_steps", []),
                "message": (
                    "Open-access PDF/XML was not available automatically. "
                    "A pending Ablesci fallback queue was written (no credits spent)."
                ),
            }
        else:
            return {
                "ok": False,
                "status": "fetch_failed",
                "target": raw_target,
                "stages": stages,
                "fetch": summary,
            }

        if until == "fetch":
            return {
                "ok": True,
                "until": "fetch",
                "stages": stages,
                "pdf_path": str(pdf_path) if pdf_path else None,
                "xml_path": str(xml_path) if xml_path else None,
                "fetch": fetch_info,
            }

    # Stage 3a: Parse to Markdown
    parse_info: dict[str, Any] = {}
    if md_path is None:
        stages.append("md")
        if xml_path is not None:
            target_md = work_dir / (f"{xml_path.stem}.md" if is_local else "draft.md")
            parse_info = convert_xml_file(xml_path, target_md)
            if parse_info.get("status") != "ok":
                return {"ok": False, "stages": stages, "parse": parse_info, "error": "JATS XML conversion failed"}
            md_path = Path(parse_info["md_path"])
        elif pdf_path is not None:
            target_md = work_dir / (f"{pdf_path.stem}.md" if is_local and pdf_path.name != "paper.pdf" else "draft.md")
            parse_info = convert_pdf_to_md(pdf_path, out_path=target_md)
            if parse_info.get("status") != "ok":
                return {"ok": False, "stages": stages, "parse": parse_info, "error": "PDF to Markdown failed"}
            md_path = Path(parse_info["md_path"])

    if until == "md":
        return {
            "ok": True,
            "until": "md",
            "stages": stages,
            "md_path": str(md_path) if md_path else None,
            "pdf_path": str(pdf_path) if pdf_path else None,
            "xml_path": str(xml_path) if xml_path else None,
            "parse": parse_info,
        }

    # Stage 3b + Stage 4 + Stage 5: HTML (+ optional translate + optional shelf)
    source_for_html = pdf_path or md_path
    assert source_for_html is not None
    en_only = bool(no_translate)
    do_translate = bool(translate_live and not no_translate)
    if do_translate:
        stages.append("translate")

    if until == "html" or no_shelf:
        stages.append("html")
        out_html = work_dir / (f"{source_for_html.stem}.html" if source_for_html.name != "paper.pdf" else "paper.html")
        html_res = build_paper_html(
            source_for_html,
            md_path=md_path,
            out_path=out_html,
            paper_id=paper_id,
            en_only=en_only,
            translate_live=do_translate,
            config=cfg,
        )
        clean_html = {k: v for k, v in html_res.items() if k not in {"md_text", "annotations"}}
        return {
            "ok": True,
            "until": "html",
            "stages": stages,
            "md_path": str(md_path) if md_path else None,
            "html_path": clean_html["html_path"],
            "html": clean_html,
        }

    stages.extend(["html", "shelf"])
    shelf_res = build_and_ingest_paper_html(
        source_for_html,
        paper_key=paper_id,
        md_path=md_path,
        metadata=parse_info.get("metadata"),
        shelf_dir=cfg.shelf.dir,
        en_only=en_only,
        translate_live=do_translate,
        category=category,
        tags=tags,
        one_liner=one_liner,
        remark=remark,
        config=cfg,
    )
    live_url: str | None = None
    if open_browser:
        base_url = ensure_shelf_server(shelf_dir=cfg.shelf.dir, port=cfg.shelf.port, config=cfg)
        live_url = f"{base_url}/paper/{urllib.parse.quote(shelf_res['paper_id'])}"
        if sys.platform == "darwin":
            subprocess.run(["open", live_url], check=False)
        else:
            webbrowser.open(live_url)

    return {
        "ok": True,
        "until": "shelf",
        "stages": stages,
        "paper_id": shelf_res["paper_id"],
        "md_path": str(md_path) if md_path else None,
        "html_path": shelf_res["html_path"],
        "shelf_dir": shelf_res["shelf_dir"],
        "category": shelf_res["category"],
        "tags": shelf_res["tags"],
        "one_liner": shelf_res["one_liner"],
        "url": live_url,
        "result": shelf_res,
    }
