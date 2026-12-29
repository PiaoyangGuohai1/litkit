"""Unified `litkit` CLI entrypoint covering all 5 modular stages, `ingest`, `auth`, `doctor`, and `mcp`."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import urllib.parse
import webbrowser
from pathlib import Path
from typing import Any

if not __package__:
    # Older scripts launch this file directly.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from litkit import __version__
from litkit.config import describe, load_config, run_doctor, update_ablesci_config, write_starter_config
from litkit.fetch import (
    ablesci as ablesci_mod,
    access,
    batch_pipeline,
    epmc_supplements,
    supplements,
)
from litkit.lib import cli as lib_cli
from litkit.mcp_server import PROFILES, serve_mcp_stdio
from litkit.parse import (
    MissingPdfDependencyError,
    build_and_ingest_paper_html,
    build_paper_html,
    convert_pdf_to_md,
    convert_xml_file,
)
from litkit.pipeline import VALID_UNTIL, ingest_target
from litkit.search import discover, openalex, pubmed
from litkit.search.queries import query_stdin
from litkit.shelf.evidence import export_evidence
from litkit.shelf.paper_notes import write_evidence
from litkit.shelf.store import (
    check_and_repair_shelf,
    ensure_shelf_layout,
    ensure_shelf_server,
    export_notes_for_target,
    list_shelf_papers,
    serve_paper_shelf,
)
from litkit.translate.translator import translate_markdown_file


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _result(data: dict[str, Any]) -> int:
    _print_json(data)
    return 0 if data.get("status") in ("ok", "empty") else 2


def _fetch(args: argparse.Namespace) -> int:
    options = {"outdir": args.outdir, "download_pdf": args.pdf}
    if args.cmd == "fetch":
        result = pubmed.fetch(args.ids, **options)
        field, expected = "has_body", True
    elif args.cmd == "oa-fetch":
        result = openalex.oa_fetch(args.ids, **options)
        field, expected = "pdf_status", "downloaded"
    else:
        result = access.discover_access(args.ids, sources=args.source, **options)
        field, expected = "download_status", "downloaded"
    if args.fallback_queue_dir:
        unresolved = [item for item in result.get("records", []) if item.get(field) != expected]
        result["fallback_queue"] = ablesci_mod.create_queue(unresolved, outdir=args.fallback_queue_dir)
    return _result(result)


def _cmd_init(args: argparse.Namespace) -> int:
    cfg_path, created = write_starter_config(
        shelf_dir=args.shelf_dir,
        overwrite=args.force,
    )
    cfg = load_config(config_path=cfg_path, shelf_dir=args.shelf_dir)
    shelf_dir = ensure_shelf_layout(cfg.shelf.dir, config=cfg)
    payload = {
        "ok": True,
        "config_path": str(cfg_path),
        "created": created,
        "shelf_dir": str(shelf_dir),
        "ablesci_enabled": cfg.ablesci.enabled,
    }
    if args.json:
        _print_json(payload)
    else:
        verb = "Created" if created else "Kept existing"
        print(f"{verb} config: {cfg_path} (mode 0600)")
        print(f"Shelf ready: {shelf_dir}")
        print("Next: run `litkit doctor` to verify environment and optional [pdf] extras.")
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    report = run_doctor(shelf_dir=args.shelf_dir)
    if args.json:
        _print_json(report)
        return 0 if report["ok"] else 1
    checks = report["checks"]
    print(f"litkit {report['version']} doctor")
    print(f"  Python:        {checks['python']['version']} ({'ok' if checks['python']['ok'] else 'need >=3.12'})")
    print(f"  Config:        {checks['config']['path']} ({'exists' if checks['config']['exists'] else 'not initialized'})")
    pdf = checks["pdf_extras"]
    print(f"  PDF extras:    {'ready' if pdf['ready'] else 'missing -> ' + pdf['install_hint']}")
    dl = checks["downloaders"]
    print(f"  Downloaders:   cloudget={dl['cloudget']} aria2c={dl['aria2c']} urllib=True")
    sh = checks["shelf"]
    print(f"  Shelf:         {sh['dir']} (exists={sh['exists']}, writable={sh['writable']})")
    llm = checks["llm"]
    print(f"  LLM backend:   {llm['mode']}" + (f" ({llm['model']})" if llm["model"] else ""))
    ab = checks["ablesci"]
    print(
        f"  Ablesci (L1):  enabled={ab['enabled']} runner={ab['runner']} "
        f"cookie_env={ab['cookie_env_set']} agent_browser={ab['agent_browser_found']}"
    )
    return 0 if report["ok"] else 1


def _cmd_auth_ablesci(args: argparse.Namespace) -> int:
    if args.enable and args.disable:
        print("Cannot pass both --enable and --disable.", file=sys.stderr)
        return 2

    if not any([args.enable, args.disable, args.runner, args.accept_terms, args.session]) or args.status:
        st = ablesci_mod.auth_status()
        if args.json:
            _print_json(st)
        else:
            print("Ablesci Layer 1 Authorization Status")
            print(f"  enabled:           {st['enabled']}")
            print(f"  runner:            {st['runner']}")
            print(f"  terms_accepted_at: {st['terms_accepted_at'] or '(not yet accepted)'}")
            print(f"  ABLESCI_COOKIE:    {'set in env' if st['cookie_env_present'] else 'not set'}")
            print(f"  agent-browser:     {'installed' if st['agent_browser_available'] else 'not found'}")
            print("  Account URL:       https://www.ablesci.com")
            print(
                "  Auth modes:        (1) Browser session (interactive login; no password stored) "
                "or (2) ABLESCI_COOKIE env var (never written to config/logs/queue JSON)."
            )
            print("  Enable command:    litkit auth ablesci --enable --accept-terms --runner auto")
        return 0

    enabled_val = True if args.enable else (False if args.disable else None)
    cfg_path, updated_cfg = update_ablesci_config(
        enabled=enabled_val,
        runner=args.runner,
        accept_terms=bool(args.accept_terms or args.enable),
        browser_session=args.session,
    )
    st = ablesci_mod.auth_status(config=updated_cfg)
    if args.json:
        _print_json({"ok": True, "config_path": str(cfg_path), **st})
    else:
        print(f"Updated Ablesci Layer 1 config in {cfg_path} (mode 0600; no credentials stored):")
        print(f"  enabled={st['enabled']} runner={st['runner']} terms_accepted_at={st['terms_accepted_at'] or '-'}")
        print(
            "Note: Layer 2 per-batch approval (`litkit ablesci approve --queue ... --approved-by <name>`) "
            "is still required before executing any credit-spending request."
        )
    return 0


def _cmd_ablesci(args: argparse.Namespace) -> int:
    sub = args.ablesci_cmd
    if sub == "queue":
        records: list[dict[str, Any]] = []
        if args.input:
            records.extend(ablesci_mod.parse_queue_input(args.input))
        for raw_doi in args.dois or []:
            records.append({"doi": raw_doi})
        if not records:
            print("Provide at least one DOI or --input file.", file=sys.stderr)
            return 2
        res = ablesci_mod.create_queue(records, outdir=args.outdir, point=args.point)
        _print_json(res)
        return 0
    if sub == "approve":
        res = ablesci_mod.approve_queue(args.queue, approved_by=args.approved_by, note=args.note)
        _print_json(res)
        return 0 if res.get("status") == "ok" else 1
    if sub == "status":
        res = ablesci_mod.queue_status(args.queue)
        _print_json(res)
        return 0 if res.get("status") == "ok" else 1
    if sub == "execute":
        cfg = load_config()
        runner_choice = args.runner or cfg.ablesci.runner or "auto"
        if runner_choice == "command" and not args.browser_command:
            return _result({"status": "error", "error": {"code": "INVALID_ARGUMENT", "message": "--command is required"}})
        runner = ablesci_mod.select_runner(
            runner_choice,
            browser_command=args.browser_command,
            session=args.session or cfg.ablesci.browser_session,
            profile=args.profile,
            channel=args.channel,
            file_server=args.file_server,
            connections=args.connections,
            poll_seconds=args.poll_seconds,
            max_wait_seconds=args.max_wait_seconds,
            use_cloudget=not args.no_cloudget,
        )
        res = ablesci_mod.execute_queue(
            args.queue,
            outdir=args.outdir,
            runner=runner,
            accept=args.accept,
            wait=not args.no_wait,
            poll_seconds=args.poll_seconds,
            max_wait_seconds=args.max_wait_seconds,
            config=cfg,
            enable_ablesci=args.enable_ablesci,
        )
        _print_json(res)
        return 0 if res.get("status") == "ok" else 1
    if sub == "collect":
        cfg = load_config()
        runner = ablesci_mod.select_runner(
            args.runner or cfg.ablesci.runner or "auto",
            session=args.session or cfg.ablesci.browser_session,
            profile=args.profile,
            channel=args.channel,
            file_server=args.file_server,
            connections=args.connections,
            use_cloudget=not args.no_cloudget,
        )
        res = ablesci_mod.collect_uploaded(
            outdir=args.outdir,
            runner=runner,
            queue_path=args.queue,
            accept=args.accept,
            config=cfg,
            enable_ablesci=args.enable_ablesci,
        )
        _print_json(res)
        return 0 if res.get("status") == "ok" else 1
    if sub == "accept":
        cfg = load_config()
        runner = ablesci_mod.select_runner(
            args.runner or cfg.ablesci.runner or "auto",
            session=args.session or cfg.ablesci.browser_session,
            profile=args.profile,
        )
        res = ablesci_mod.accept_queue(
            args.queue,
            runner=runner,
            config=cfg,
            enable_ablesci=args.enable_ablesci,
        )
        _print_json(res)
        return 0 if res.get("status") == "ok" else 1
    return 2


def _cmd_to_html(args: argparse.Namespace) -> int:
    cfg = load_config(shelf_dir=args.shelf_dir)
    src = Path(args.input).expanduser().resolve()
    if not src.is_file():
        print(f"Input file not found: {src}", file=sys.stderr)
        return 2
    use_shelf = (not args.no_shelf) and (args.out is None)
    if use_shelf:
        res = build_and_ingest_paper_html(
            src,
            md_path=Path(args.md) if args.md else None,
            shelf_dir=cfg.shelf.dir,
            en_only=args.en_only,
            translate_live=args.zh,
            category=args.category,
            tags=args.tags,
            remark=args.remark,
            config=cfg,
        )
        live_url = None
        if not args.no_open:
            base = ensure_shelf_server(shelf_dir=cfg.shelf.dir, port=cfg.shelf.port, config=cfg)
            live_url = f"{base}/paper/{urllib.parse.quote(res['paper_id'])}"
            if sys.platform == "darwin":
                subprocess.run(["open", live_url], check=False)
            else:
                webbrowser.open(live_url)
        out_payload = {**res, "url": live_url}
        if args.json:
            _print_json(out_payload)
        else:
            print(f"Added to shelf: {res['paper_id']} -> {res['html_path']}")
            if live_url:
                print(f"Open: {live_url}")
        return 0

    out_p = Path(args.out).expanduser().resolve() if args.out else src.with_suffix(".html")
    res = build_paper_html(
        src,
        md_path=Path(args.md) if args.md else None,
        out_path=out_p,
        en_only=args.en_only,
        translate_live=args.zh,
        config=cfg,
    )
    clean_res = {k: v for k, v in res.items() if k not in {"md_text", "annotations"}}
    if args.json:
        _print_json(clean_res)
    else:
        print(f"Wrote HTML: {clean_res['html_path']} ({clean_res['blocks']} blocks)")
    return 0


def _cmd_shelf(args: argparse.Namespace) -> int:
    cfg = load_config(shelf_dir=args.shelf_dir, shelf_port=args.port)
    s_dir = ensure_shelf_layout(cfg.shelf.dir, config=cfg)
    if args.check:
        report = check_and_repair_shelf(s_dir, config=cfg)
        if args.json:
            _print_json(report)
        else:
            print(
                f"Shelf check ({report['shelf_dir']}): {report['papers_count']} papers, "
                f"missing_html={len(report['missing_html'])}, pruned_symlinks={len(report['pruned_symlinks'])}"
            )
        return 0 if report["ok"] else 1

    if args.list or args.search is not None:
        papers = list_shelf_papers(query=args.search or "", shelf_dir=s_dir, config=cfg)
        if args.json:
            _print_json({"ok": True, "shelf_dir": str(s_dir), "total": len(papers), "papers": papers})
        else:
            if not papers:
                print(f"No papers found in {s_dir}.")
            for p in papers:
                print(f"- {p['paper_id']} | {p['year'] or '-'} | {p['category']} | {p['title']}")
                if p.get("matched_snippet"):
                    print(f"    match: {p['matched_snippet']}")
        return 0

    if args.foreground:
        return serve_paper_shelf(shelf_dir=s_dir, port=cfg.shelf.port, open_browser=not args.no_open, config=cfg)

    url = ensure_shelf_server(shelf_dir=s_dir, port=cfg.shelf.port, config=cfg)
    if not args.no_open:
        if sys.platform == "darwin":
            subprocess.run(["open", url], check=False)
        else:
            webbrowser.open(url)
    if args.json:
        _print_json({"ok": True, "url": url, "shelf_dir": str(s_dir)})
    else:
        print(f"Paper shelf running at {url} ({s_dir})")
    return 0


def _cmd_notes(args: argparse.Namespace) -> int:
    cfg = load_config(shelf_dir=args.shelf_dir)
    if args.format == "evidence-v1" or (args.format is None and args.out and args.out.lower().endswith(".json")):
        evidence = export_evidence(args.target, shelf_dir=cfg.shelf.dir, config=cfg)
        if args.out:
            write_evidence(evidence, args.target, cfg.shelf.dir, args.out)
        if args.json or not args.out:
            _print_json(evidence)
        return 0
    res = export_notes_for_target(args.target, shelf_dir=cfg.shelf.dir, config=cfg)
    if not res.get("ok"):
        print(res.get("error", "Notes not found"), file=sys.stderr)
        return 1
    if args.out:
        out_p = Path(args.out).expanduser().resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(res["markdown"], encoding="utf-8")
        if args.json:
            _print_json({**res, "out_path": str(out_p)})
        else:
            print(f"Exported {res['notes_count']} notes -> {out_p}")
        return 0
    if args.json:
        _print_json(res)
    else:
        print(res["markdown"], end="")
    return 0


def _identifiers(parser: argparse.ArgumentParser, name: str = "ids", *, single: bool = False) -> None:
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(name, nargs="?" if single else "*", default=argparse.SUPPRESS)
    if single:
        group.add_argument("--id", dest=name, default=argparse.SUPPRESS)
        if name == "pmcid":
            group.add_argument("--pmcid", dest=name, default=argparse.SUPPRESS)
    else:
        group.add_argument("--id", dest=name, action="extend", nargs="+", default=argparse.SUPPRESS)


def _terms(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("query", nargs="*", default=argparse.SUPPRESS)
    group.add_argument("--query", dest="query", nargs=1, default=argparse.SUPPRESS)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="litkit",
        description="Modular scientific literature toolkit: search, fetch, parse, translate, local shelf & MCP.",
    )
    p.add_argument("--version", action="version", version=f"litkit {__version__}")
    sub = p.add_subparsers(dest="cmd")

    # Setup & Diagnostics
    info = sub.add_parser("describe", help="Show installed release and capabilities without reading settings")
    info.add_argument("--json", action="store_true")
    p_init = sub.add_parser("init", help="Initialize ~/.config/litkit/config.toml (0600) and local shelf")
    p_init.add_argument("--shelf-dir", default=None, help="Paper library directory (default: ~/PaperLibrary)")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing config.toml")
    p_init.add_argument("--json", action="store_true")

    p_doc = sub.add_parser("doctor", help="Check Python, optional [pdf] extras, downloaders, LLM, and Ablesci status")
    p_doc.add_argument("--shelf-dir", default=None)
    p_doc.add_argument("--json", action="store_true")

    p_auth = sub.add_parser("auth", help="Manage optional provider authorization (e.g., ablesci)")
    auth_sub = p_auth.add_subparsers(dest="auth_provider")
    p_auth_ab = auth_sub.add_parser("ablesci", help="Configure Layer 1 Ablesci opt-in settings (never stores cookies)")
    p_auth_ab.add_argument("--enable", action="store_true", help="Enable Ablesci fallback (Layer 1 opt-in)")
    p_auth_ab.add_argument("--disable", action="store_true", help="Disable Ablesci fallback")
    p_auth_ab.add_argument("--runner", choices=["auto", "cookie", "browser"], default=None)
    p_auth_ab.add_argument("--accept-terms", action="store_true", help="Acknowledge using your own Ablesci account")
    p_auth_ab.add_argument("--session", default=None, help="Browser session name for agent-browser runner")
    p_auth_ab.add_argument("--status", action="store_true", help="Show current Layer 1 status")
    p_auth_ab.add_argument("--json", action="store_true")

    # Stage 1: Search & Metadata
    for command, source in (("search", "pubmed"), ("openalex-search", "openalex")):
        search = sub.add_parser(command, help=f"Search {source}")
        search.set_defaults(source=source)
        search.add_argument("terms", nargs="*")
        search.add_argument("--query")
        search.add_argument("--max", "-n", "--page-size", type=int)
        search.add_argument("--json-stdin", action="store_true", help="Read query and optional limit from JSON")

    p_epmc = sub.add_parser("europepmc-search", help="Search Europe PMC")
    _terms(p_epmc)
    p_epmc.add_argument("--max", "-n", "--page-size", type=int, default=10)

    p_s2 = sub.add_parser("semantic-scholar-search", help="Search Semantic Scholar")
    _terms(p_s2)
    p_s2.add_argument("--max", "-n", "--page-size", type=int, default=10)

    p_cite = sub.add_parser("cite", help="Fetch PubMed references or citing papers")
    _identifiers(p_cite, "pmid", single=True)
    p_cite.add_argument("--kind", choices=["refs", "cited-by", "citedby", "similar"], default="refs")
    p_cite.add_argument("--limit", type=int, default=20)

    p_icite = sub.add_parser("icite", help="Fetch NIH iCite citation metrics")
    _identifiers(p_icite, "pmids")

    p_upw = sub.add_parser("unpaywall", help="Query Unpaywall OA status by DOI (requires UNPAYWALL_EMAIL)")
    _identifiers(p_upw, "dois")

    p_exp = sub.add_parser("export", help="Export RIS or BibTeX citations")
    export_ids = p_exp.add_mutually_exclusive_group(required=True)
    export_ids.add_argument("ids", nargs="*", default=argparse.SUPPRESS)
    export_ids.add_argument("--id", dest="legacy_ids", action="extend", nargs="+")
    p_exp.add_argument("--format", "-f", choices=["ris", "bibtex"])
    p_exp.add_argument("--raw", action="store_true", help="Print only the reference text with --id")
    p_exp.add_argument("--out", "-o", default=None)

    p_col = sub.add_parser("collect", help="Multi-source search -> Zotero-compatible manifest v1")
    _terms(p_col)
    p_col.add_argument("--limit", type=int, default=10)
    sources = p_col.add_mutually_exclusive_group()
    sources.add_argument("--sources", default="pubmed,openalex,europepmc")
    sources.add_argument("--source", action="append", choices=discover.COLLECT_SOURCES)
    p_col.add_argument("--max-fulltext", type=int, default=10)
    p_col.add_argument("--year-from", type=int, default=None)
    p_col.add_argument("--year-to", type=int, default=None)
    p_col.add_argument("--no-fulltext", action="store_true")
    p_col.add_argument("--out", "-o", default=None)
    p_col.add_argument("--markdown", default=None)

    # Stage 2: Fetch, Batch Pipeline, Lib & Ablesci
    p_fetch = sub.add_parser("fetch", help="Fetch PubMed metadata, PMC JATS XML, and optional OA PDF")
    _identifiers(p_fetch)
    p_fetch.add_argument("--outdir", "-o", default=None)
    p_fetch.add_argument("--pdf", "--download-pdf", action="store_true")

    p_oaf = sub.add_parser("oa-fetch", help="Fetch OpenAlex metadata and OA PDF")
    _identifiers(p_oaf)
    p_oaf.add_argument("--outdir", "-o", default=None)
    p_oaf.add_argument("--pdf", "--download-pdf", action="store_true")

    p_acc = sub.add_parser("access-discover", help="Discover legal open-access PDF/landing links (Crossref + OpenAlex)")
    _identifiers(p_acc)
    p_acc.add_argument("--outdir", "-o", default=None)
    p_acc.add_argument("--pdf", "--download-pdf", action="store_true")
    p_acc.add_argument("--source", action="append", choices=access.ALLOWED_SOURCES)
    for request in (p_fetch, p_oaf, p_acc):
        request.add_argument("--fallback-queue-dir", help="Queue unresolved articles for manual approval")

    p_sup = sub.add_parser("supplement-discover", help="Discover/download Springer/Nature, Elsevier OA, or Zenodo supplements")
    _identifiers(p_sup, "identifier", single=True)
    p_sup.add_argument("--outdir", "-o", default=None)
    p_sup.add_argument("--download", action="store_true")
    p_sup.add_argument("--zenodo-doi", action="append", dest="zenodo_dois")
    p_sup.add_argument("--zenodo-file", action="append", dest="zenodo_files")
    acceleration = p_sup.add_mutually_exclusive_group()
    acceleration.add_argument("--cloudget", action="store_true", default=True)
    acceleration.add_argument("--no-cloudget", action="store_false", dest="cloudget")

    p_esup = sub.add_parser("epmc-supplement", help="Audited Europe PMC supplementary ZIP retrieval")
    _identifiers(p_esup, "pmcid", single=True)
    p_esup.add_argument("--outdir", "-o", required=True)
    p_esup.add_argument("--download", action="store_true")
    p_esup.add_argument("--authorization-ref", default=None)
    p_esup.add_argument("--timeout", type=float, default=epmc_supplements.DEFAULT_TIMEOUT)
    p_esup.add_argument("--retries", type=int, default=1)
    p_esup.add_argument("--backoff-seconds", type=float, default=1)
    p_esup.add_argument("--use-cloudget", "--cloudget", action="store_true", help="Accelerate ZIP download via cloudget/aria2c if installed")

    p_pipe = sub.add_parser("pipeline", help="Multi-channel batch fetch pipeline (XML -> OA PDF -> pending Ablesci queue)")
    inputs = p_pipe.add_mutually_exclusive_group()
    inputs.add_argument("ids", nargs="*", default=argparse.SUPPRESS)
    inputs.add_argument("--id", dest="ids", action="extend", nargs="+")
    p_pipe.add_argument("--input", "-i", default=None)
    p_pipe.add_argument("--outdir", "-o", required=True)
    p_pipe.add_argument("--always-pdf", action="store_true")
    p_pipe.add_argument("--no-xml", action="store_true")
    p_pipe.add_argument("--supplements", "--with-supplements", action="store_true")
    p_pipe.add_argument("--download-supplements", action="store_true")
    p_pipe.add_argument("--authorization-ref", default=None, help="Audit reference required for downloading EPMC supplementary ZIPs")
    p_pipe.add_argument("--timeout", type=float, default=epmc_supplements.DEFAULT_TIMEOUT)
    p_pipe.add_argument("--no-cloudget", action="store_true")

    lib_cli.configure_parser(sub.add_parser("lib", help="Project literature library manager (catalog.tsv)"))

    # `litkit ablesci ...`
    p_ab = sub.add_parser("ablesci", help="Two-layer authorized Ablesci fallback workflow")
    ab_sub = p_ab.add_subparsers(dest="ablesci_cmd")

    p_ab_q = ab_sub.add_parser("queue", help="Create a pending-approval Ablesci queue JSON (no credits spent)")
    p_ab_q.add_argument("dois", nargs="*")
    p_ab_q.add_argument("--input", "-i", default=None)
    p_ab_q.add_argument("--outdir", "-o", required=True)
    p_ab_q.add_argument("--point", type=int, default=10)

    p_ab_ap = ab_sub.add_parser("approve", help="Layer 2: record explicit human approval on a queue JSON")
    p_ab_ap.add_argument("--queue", "-q", required=True)
    p_ab_ap.add_argument("--approved-by", required=True)
    p_ab_ap.add_argument("--note", default=None)

    p_ab_st = ab_sub.add_parser("status", help="Inspect queue & Layer 1/2 approval status")
    p_ab_st.add_argument("--queue", "-q", required=True)

    p_ab_ex = ab_sub.add_parser("execute", help="Execute an approved queue (enforces Layer 1 + Layer 2 gates)")
    p_ab_ex.add_argument("--queue", "-q", required=True)
    p_ab_ex.add_argument("--outdir", "-o", required=True)
    p_ab_ex.add_argument("--runner", default=None, help="auto | cookie | browser | command")
    p_ab_ex.add_argument("--browser-command", "--command", default=None)
    p_ab_ex.add_argument("--session", default=None)
    p_ab_ex.add_argument("--accept", action="store_true")
    p_ab_ex.add_argument("--no-wait", action="store_true")
    p_ab_ex.add_argument("--poll-seconds", type=int, default=15)
    p_ab_ex.add_argument("--max-wait-seconds", type=int, default=300)
    p_ab_ex.add_argument("--no-cloudget", action="store_true")
    p_ab_ex.add_argument("--enable-ablesci", action="store_true", help="Explicit one-off Layer 1 opt-in override")

    p_ab_co = ab_sub.add_parser("collect", help="Download uploaded PDFs from Ablesci (enforces Layer 1)")
    p_ab_co.add_argument("--outdir", "-o", required=True)
    p_ab_co.add_argument("--queue", "-q", default=None)
    p_ab_co.add_argument("--runner", default=None)
    p_ab_co.add_argument("--session", default=None)
    p_ab_co.add_argument("--accept", action="store_true")
    p_ab_co.add_argument("--no-cloudget", action="store_true")
    p_ab_co.add_argument("--enable-ablesci", action="store_true")

    p_ab_ac = ab_sub.add_parser("accept", help="Accept verified PDFs in Ablesci (enforces Layer 1)")
    p_ab_ac.add_argument("--queue", "-q", required=True)
    p_ab_ac.add_argument("--runner", default=None)
    p_ab_ac.add_argument("--session", default=None)
    p_ab_ac.add_argument("--enable-ablesci", action="store_true")
    for action in (p_ab_ex, p_ab_co, p_ab_ac):
        action.add_argument("--profile")
    for action in (p_ab_ex, p_ab_co):
        action.add_argument("--channel", choices=["normal", "highspeed"], default="normal")
        action.add_argument("--file-server", default="2")
        action.add_argument("--connections", type=int, default=8)

    # Stage 3: Parse
    p_tomd = sub.add_parser("to-md", help="Convert a local PDF to clean Markdown (requires [pdf])")
    p_tomd.add_argument("pdf")
    p_tomd.add_argument("-o", "--out", default=None)
    p_tomd.add_argument("--json", action="store_true")

    p_xmd = sub.add_parser("xml-to-md", help="Convert a JATS XML file to clean Markdown (stdlib only)")
    p_xmd.add_argument("xml")
    p_xmd.add_argument("-o", "--out", default=None)
    p_xmd.add_argument("--json", action="store_true")

    p_tohtml = sub.add_parser("to-html", help="Convert PDF or Markdown to interactive 3-mode HTML reader")
    p_tohtml.add_argument("input")
    p_tohtml.add_argument("--md", default=None)
    p_tohtml.add_argument("--out", "-o", default=None)
    p_tohtml.add_argument("--zh", action="store_true", help="Translate missing blocks live via configured LLM")
    p_tohtml.add_argument("--en-only", action="store_true", help="Skip Chinese translation column")
    p_tohtml.add_argument("--no-shelf", action="store_true", help="Write standalone HTML without adding to shelf")
    p_tohtml.add_argument("--shelf-dir", default=None)
    p_tohtml.add_argument("--category", default="")
    p_tohtml.add_argument("--tags", default="")
    p_tohtml.add_argument("--remark", default="")
    p_tohtml.add_argument("--no-open", action="store_true")
    p_tohtml.add_argument("--json", action="store_true")

    # Stage 4: Translate
    p_tr = sub.add_parser("translate", help="Incremental block-level EN<->ZH Markdown translation with SQLite cache")
    p_tr.add_argument("file")
    p_tr.add_argument("--suffix", default=".zh.md")
    p_tr.add_argument("--out", "-o", default=None)
    p_tr.add_argument("--from", dest="direction", choices=["auto", "en", "zh"], default="auto")
    p_tr.add_argument("--offline", action="store_true", help="Cache-only mode (no HTTP LLM calls)")
    p_tr.add_argument("--force", action="store_true")
    p_tr.add_argument("--model", default=None)
    p_tr.add_argument("--json", action="store_true")

    # Stage 5: Shelf & Notes
    p_sh = sub.add_parser("shelf", help="Manage or serve the local Paper Reading Shelf")
    p_sh.add_argument("--check", action="store_true", help="Verify HTML/notes/symlinks and rebuild FTS5 index")
    p_sh.add_argument("--list", action="store_true", help="List papers in the shelf")
    p_sh.add_argument("--search", default=None, help="Full-text search shelf via SQLite FTS5")
    p_sh.add_argument("--port", type=int, default=None)
    p_sh.add_argument("--foreground", action="store_true")
    p_sh.add_argument("--no-open", action="store_true")
    p_sh.add_argument("--shelf-dir", default=None)
    p_sh.add_argument("--json", action="store_true")

    p_notes = sub.add_parser("notes", help="Export highlights, figure boxes, and comments to Markdown or portable JSON")
    p_notes.add_argument("target", help="Shelf paper_id or path to a paper HTML file")
    p_notes.add_argument("--format", choices=["markdown", "evidence-v1"], help="Markdown by default, portable evidence for .json output")
    p_notes.add_argument("--out", "-o", default=None)
    p_notes.add_argument("--shelf-dir", default=None)
    p_notes.add_argument("--json", action="store_true")

    # End-to-End Chained Pipeline
    p_ing = sub.add_parser("ingest", help="Chain fetch -> parse -> translate -> shelf for a DOI/PMID/PMCID/arXiv or local file")
    p_ing.add_argument("target")
    p_ing.add_argument("--outdir", "-o", default=None)
    p_ing.add_argument("--until", choices=list(VALID_UNTIL), default="shelf")
    p_ing.add_argument("--zh", action="store_true", help="Enable live bilingual translation via configured LLM")
    p_ing.add_argument("--no-translate", action="store_true", help="Keep original language only")
    p_ing.add_argument("--no-shelf", action="store_true", help="Do not register in local Paper Reading Shelf")
    p_ing.add_argument("--shelf-dir", default=None)
    p_ing.add_argument("--category", default="")
    p_ing.add_argument("--tags", default="")
    p_ing.add_argument("--remark", default="")
    p_ing.add_argument("--no-open", action="store_true")
    p_ing.add_argument("--json", action="store_true")

    # Lean 7-Tool MCP Server
    server = sub.add_parser("mcp", help="Run the stdio JSON-RPC MCP server")
    server.add_argument("--profile", choices=tuple(PROFILES), default="full")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in {"ablesci-queue", "ablesci-approve", "ablesci-execute", "ablesci-collect", "ablesci-accept"}:
        argv[:1] = argv[0].split("-", 1)
    args = parser.parse_args(argv)
    if not args.cmd:
        parser.print_help()
        return 0

    try:
        if args.cmd == "describe":
            info = describe()
            if args.json:
                _print_json(info)
            else:
                print(info["build_id"], ", ".join(info["capabilities"]))
            return 0
        if args.cmd == "init":
            return _cmd_init(args)
        if args.cmd == "doctor":
            return _cmd_doctor(args)
        if args.cmd == "auth":
            if args.auth_provider == "ablesci":
                return _cmd_auth_ablesci(args)
            print("Usage: litkit auth ablesci [--enable|--disable|--runner auto|cookie|browser|--status]", file=sys.stderr)
            return 2
        if args.cmd in ("search", "openalex-search"):
            if args.json_stdin:
                if args.terms or args.query is not None or args.max is not None:
                    parser.error("--json-stdin takes all arguments from stdin")
                data, code = query_stdin(sys.stdin, args.source, pubmed=pubmed.search, openalex=openalex.openalex_search)
                _print_json(data)
                return code
            if bool(args.terms) == (args.query is not None):
                parser.error("Use either positional terms or --query")
            lookup = pubmed.search if args.source == "pubmed" else openalex.openalex_search
            data = lookup(args.query or " ".join(args.terms), page_size=10 if args.max is None else args.max)
            _print_json(data)
            return 2 if args.query is not None and data.get("status") == "error" else 0
        if args.cmd == "europepmc-search":
            return _result(discover.europepmc_search(" ".join(args.query), page_size=args.max))
        if args.cmd == "semantic-scholar-search":
            return _result(discover.semantic_scholar_search(" ".join(args.query), page_size=args.max))
        if args.cmd == "cite":
            return _result(discover.cite(args.pmid, kind=args.kind.replace("-", ""), limit=args.limit))
        if args.cmd == "icite":
            return _result(discover.icite(args.pmids))
        if args.cmd == "unpaywall":
            return _result(discover.unpaywall(args.dois))
        if args.cmd == "export":
            fmt = args.format or ("ris" if args.legacy_ids else "bibtex")
            res = discover.export(args.legacy_ids or args.ids, fmt=fmt)
            content = res.get("content", "")
            if args.out:
                Path(args.out).write_text(content, encoding="utf-8")
            elif args.legacy_ids and not args.raw:
                _print_json(res)
            else:
                print(content, end="")
            return 0 if res.get("status") == "ok" else 1
        if args.cmd == "collect":
            sources = args.source or [s.strip() for s in args.sources.split(",") if s.strip()]
            res = discover.collect(
                " ".join(args.query),
                limit=args.limit,
                sources=sources,
                year_from=args.year_from,
                year_to=args.year_to,
                fulltext=not args.no_fulltext,
                max_fulltext=args.max_fulltext,
                out=args.out,
                markdown=args.markdown,
            )
            _print_json(res)
            return 0 if res.get("status") == "ok" else 1
        if args.cmd in {"fetch", "oa-fetch", "access-discover"}:
            return _fetch(args)
        if args.cmd == "supplement-discover":
            return _result(supplements.discover_supplements(
                args.identifier,
                outdir=args.outdir,
                download=args.download,
                zenodo_dois=args.zenodo_dois,
                zenodo_files=args.zenodo_files,
                use_cloudget=args.cloudget,
            ))
        if args.cmd == "epmc-supplement":
            return _result(epmc_supplements.epmc_supplement(
                args.pmcid,
                outdir=args.outdir,
                download=args.download,
                authorization_ref=args.authorization_ref,
                retries=args.retries,
                backoff_seconds=args.backoff_seconds,
                timeout=args.timeout,
                use_cloudget=args.use_cloudget,
            ))
        if args.cmd == "pipeline":
            entries = batch_pipeline.parse_pipeline_inputs(args.ids, input_path=args.input)
            if not entries:
                return _result({
                    "status": "error",
                    "error": {"code": "INVALID_ARGUMENT", "message": "Provide an identifier or --input."},
                })
            res = batch_pipeline.run_pipeline(
                entries,
                outdir=args.outdir,
                xml_first=not args.no_xml,
                always_pdf=args.always_pdf,
                with_supplements=args.supplements or args.download_supplements,
                download_supplements=args.download_supplements,
                authorization_ref=args.authorization_ref,
                use_cloudget=not args.no_cloudget,
                timeout=args.timeout,
            )
            return _result(res)
        if args.cmd == "lib":
            return lib_cli.run(args)
        if args.cmd == "ablesci":
            return _cmd_ablesci(args)
        if args.cmd == "to-md":
            res = convert_pdf_to_md(args.pdf, out_path=args.out)
            if args.json:
                _print_json(res)
            elif res.get("status") == "ok":
                print(f"Wrote Markdown: {res['md_path']} ({res['pages']} pages, {res['chars']} chars)")
            else:
                print(res.get("error", {}).get("message", "Conversion failed"), file=sys.stderr)
            return 0 if res.get("status") == "ok" else 1
        if args.cmd == "xml-to-md":
            res = convert_xml_file(args.xml, out_path=args.out)
            if args.json:
                _print_json(res)
            elif res.get("status") == "ok":
                print(f"Wrote Markdown: {res['md_path']} ({res['sections']} sections, {res['chars']} chars)")
            else:
                print(res.get("error", {}).get("message", f"XML conversion status: {res.get('status')}"), file=sys.stderr)
            return 0 if res.get("status") == "ok" else 2
        if args.cmd == "to-html":
            return _cmd_to_html(args)
        if args.cmd == "translate":
            res = translate_markdown_file(
                args.file,
                out=args.out,
                suffix=args.suffix,
                direction=args.direction,
                model=args.model,
                offline=args.offline,
                force=args.force,
            )
            if args.json:
                _print_json(res)
            else:
                print(
                    f"Translated ({res['direction']}): {res['en_path']} <-> {res['zh_path']} "
                    f"(kept={res['kept_blocks']}, updated={res['updated_blocks']}, inserted={res['inserted_blocks']})"
                )
            return 0
        if args.cmd == "shelf":
            return _cmd_shelf(args)
        if args.cmd == "notes":
            return _cmd_notes(args)
        if args.cmd == "ingest":
            res = ingest_target(
                args.target,
                outdir=args.outdir,
                until=args.until,
                translate_live=args.zh,
                no_translate=args.no_translate,
                no_shelf=args.no_shelf,
                shelf_dir=args.shelf_dir,
                category=args.category,
                tags=args.tags,
                remark=args.remark,
                open_browser=not args.no_open,
            )
            if args.json:
                _print_json(res)
            elif res.get("ok"):
                print(f"Ingest complete (until={res.get('until')}, stages={','.join(res.get('stages', []))})")
                for k in ("paper_id", "md_path", "html_path", "shelf_dir", "url"):
                    if res.get(k):
                        print(f"  {k}: {res[k]}")
            else:
                print(res.get("message") or res.get("error") or "Ingest did not complete", file=sys.stderr)
                if res.get("queue_file"):
                    print(f"  queue_file: {res['queue_file']}", file=sys.stderr)
            return 0 if res.get("ok") else 1
        if args.cmd == "mcp":
            return serve_mcp_stdio(profile=args.profile)
    except MissingPdfDependencyError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
