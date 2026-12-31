"""Litkit stdio MCP server. The full profile advertises seven tools:
1. litkit_search
2. litkit_fetch
3. litkit_to_md
4. litkit_ingest
5. litkit_shelf_search
6. litkit_read_notes
7. litkit_ablesci_queue  (intentionally create/status-only; never approves or spends credits)
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, BinaryIO

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from litkit import __version__, mcp_legacy
from litkit.config import load_config
from litkit.fetch import ablesci, access, epmc_supplements, supplements
from litkit.parse import MissingPdfDependencyError, convert_pdf_to_md, convert_xml_file
from litkit.pipeline import ingest_target
from litkit.search import discover, openalex, pubmed
from litkit.search.queries import SEARCH_TOOL, query_page
from litkit.shelf.evidence import export_evidence
from litkit.shelf.paper_notes import read_evidence
from litkit.shelf.store import export_notes_for_target, list_shelf_papers

PROTOCOL_VERSION = "2024-11-05"
PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", PROTOCOL_VERSION)

TOOLS: list[dict[str, Any]] = [
    {
        "name": "litkit_search",
        "description": "Search academic literature across PubMed, OpenAlex, Europe PMC, Semantic Scholar, citation links, or NIH iCite.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "enum": ["pubmed", "openalex", "europepmc", "semantic_scholar", "cite", "icite"],
                    "default": "pubmed",
                    "description": "Database or endpoint to query.",
                },
                "query": {"type": "string", "description": "Search query string (for search sources)."},
                "identifier": {"type": "string", "description": "PMID for cite or comma-separated PMIDs for icite."},
                "kind": {"type": "string", "enum": ["refs", "cited-by"], "default": "refs"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 10},
            },
        },
    },
    {
        "name": "litkit_fetch",
        "description": "Retrieve open-access PMC XML, OA PDF, legal access links, or supplementary files for DOI/PMID/PMCID.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["pubmed", "oa", "access", "supplements", "epmc_supplement"],
                    "default": "oa",
                },
                "ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of DOIs, PMIDs, or PMCIDs.",
                },
                "outdir": {"type": "string", "description": "Directory for downloaded files."},
                "download": {"type": "boolean", "default": False},
            },
            "required": ["ids"],
        },
    },
    {
        "name": "litkit_to_md",
        "description": "Convert a local PDF (requires [pdf] extras) or JATS XML file into clean Markdown.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path to a local .pdf or .xml file."},
                "out": {"type": "string", "description": "Optional output Markdown path."},
            },
            "required": ["path"],
        },
    },
    {
        "name": "litkit_ingest",
        "description": "Run the end-to-end single-paper pipeline (fetch -> md -> html -> shelf) with stage stop controls.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Local PDF/XML/MD path or DOI/PMID/PMCID/arXiv ID."},
                "outdir": {"type": "string"},
                "until": {"type": "string", "enum": ["fetch", "md", "html", "shelf"], "default": "shelf"},
                "translate": {"type": "boolean", "default": False},
                "add_to_shelf": {"type": "boolean", "default": True},
                "shelf_dir": {"type": "string"},
                "remark": {"type": "string", "default": ""},
                "category": {"type": "string", "default": ""},
                "tags": {"type": "string", "default": ""},
            },
            "required": ["target"],
        },
    },
    {
        "name": "litkit_shelf_search",
        "description": "Search or list papers in the local Paper Reading Shelf via SQLite FTS5 across metadata, tags, one-liner, and notes.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "default": ""},
                "category": {"type": "string", "default": ""},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 20},
                "shelf_dir": {"type": "string"},
            },
        },
    },
    {
        "name": "litkit_read_notes",
        "description": "Export highlights, figure boxes, margin comments, and AI Q&A threads from a shelf paper ID or HTML file.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Shelf paper_id or local path to paper HTML."},
                "format": {
                    "type": "string", "enum": ["markdown", "evidence-v1"], "default": "markdown",
                    "description": "Use evidence-v1 for portable notes with paper identity and locators, excluding AI threads.",
                },
                "shelf_dir": {"type": "string"},
            },
            "required": ["target"],
        },
    },
    {
        "name": "litkit_ablesci_queue",
        "description": (
            "Create or inspect a pending Ablesci fallback queue JSON. Intentionally read/queue-only: "
            "cannot approve, submit, or spend credits without explicit human CLI approval."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["create", "status"], "default": "status"},
                "queue_path": {"type": "string", "description": "Existing ablesci-queue.json path (for status)."},
                "dois": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "DOIs to enqueue (for create).",
                },
                "outdir": {"type": "string", "description": "Directory where ablesci-queue.json will be written."},
                "point": {"type": "integer", "minimum": 1, "default": 10},
            },
        },
    },
]


PROFILES = {"full": TOOLS, "legacy": mcp_legacy.TOOLS, "search": [SEARCH_TOOL]}
EXPORTED_NOTES = {
    "name": "litkit_read_notes",
    "description": "Read the selected paper's exported annotations, DOI and source locations. No arguments.",
    "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
}


class _UnknownToolError(KeyError):
    """Distinguish unknown tool names from failures inside a known tool."""


def call_tool(name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """Execute a full-profile action or a supported alias."""
    args = arguments or {}
    if name in mcp_legacy.NAMES:
        return mcp_legacy.call(name, args)

    if name == "litkit_search":
        source = str(args.get("source") or "pubmed").strip().lower()
        query = str(args.get("query") or "").strip()
        ident = str(args.get("identifier") or "").strip()
        limit = int(args.get("limit", 10))
        if source == "pubmed":
            return pubmed.search(query, page_size=limit)
        if source == "openalex":
            return openalex.openalex_search(query, page_size=limit)
        if source == "europepmc":
            return discover.europepmc_search(query, page_size=limit)
        if source == "semantic_scholar":
            return discover.semantic_scholar_search(query, page_size=limit)
        if source == "cite":
            return discover.cite(ident or query, kind=str(args.get("kind") or "refs"), limit=limit)
        if source == "icite":
            pmids = [x.strip() for x in (ident or query).replace(" ", ",").split(",") if x.strip()]
            return discover.icite(pmids)
        return {"ok": False, "error": f"Unknown search source: {source}"}

    if name == "litkit_fetch":
        mode = str(args.get("mode") or "oa").strip().lower()
        raw_ids = args.get("ids")
        if not isinstance(raw_ids, list):
            return {"ok": False, "error": "ids must be a non-empty list"}
        ids = [str(x).strip() for x in raw_ids if str(x).strip()]
        outdir = args.get("outdir")
        download = bool(args.get("download", False))
        if not ids:
            return {"ok": False, "error": "ids must be a non-empty list"}
        if mode == "pubmed":
            return pubmed.fetch(ids, outdir=outdir, download_pdf=download)
        if mode == "oa":
            return openalex.oa_fetch(ids, outdir=outdir, download_pdf=download)
        if mode == "access":
            return access.discover_access(ids, outdir=outdir, download_pdf=download)
        if mode == "supplements":
            return supplements.discover_supplements(ids[0], outdir=outdir, download=download)
        if mode == "epmc_supplement":
            if not outdir:
                return {"ok": False, "error": "outdir is required for epmc_supplement"}
            return epmc_supplements.epmc_supplement(ids[0], outdir=outdir, download=download)
        return {"ok": False, "error": f"Unknown fetch mode: {mode}"}

    if name == "litkit_to_md":
        path_str = str(args.get("path") or "").strip()
        if not path_str:
            return {"ok": False, "error": "path is required"}
        p = Path(path_str).expanduser()
        out = args.get("out")
        if p.suffix.lower() in {".xml", ".nxml"}:
            return convert_xml_file(p, out_path=out)
        try:
            return convert_pdf_to_md(p, out_path=out)
        except MissingPdfDependencyError as exc:
            return {"status": "error", "error": {"code": "MISSING_PDF_EXTRA", "message": str(exc)}}

    if name == "litkit_ingest":
        target = str(args.get("target") or "").strip()
        if not target:
            return {"ok": False, "error": "target is required"}
        try:
            return ingest_target(
                target,
                outdir=args.get("outdir"),
                until=str(args.get("until") or "shelf"),
                translate_live=bool(args.get("translate", False)),
                no_translate=not bool(args.get("translate", False)),
                no_shelf=not bool(args.get("add_to_shelf", True)),
                shelf_dir=args.get("shelf_dir"),
                remark=str(args.get("remark") or ""),
                category=str(args.get("category") or ""),
                tags=str(args.get("tags") or ""),
                open_browser=False,
            )
        except MissingPdfDependencyError as exc:
            return {"ok": False, "error": str(exc)}

    if name == "litkit_shelf_search":
        cfg = load_config(shelf_dir=args.get("shelf_dir"))
        papers = list_shelf_papers(
            query=str(args.get("query") or ""),
            category=str(args.get("category") or ""),
            limit=int(args.get("limit") or 20),
            shelf_dir=cfg.shelf.dir,
            config=cfg,
        )
        return {"ok": True, "shelf_dir": str(cfg.shelf.dir), "total": len(papers), "papers": papers}

    if name == "litkit_read_notes":
        target = str(args.get("target") or "").strip()
        if not target:
            return {"ok": False, "error": "target is required"}
        cfg = load_config(shelf_dir=args.get("shelf_dir"))
        fmt = args.get("format", "markdown")
        if fmt == "evidence-v1":
            return export_evidence(target, shelf_dir=cfg.shelf.dir, config=cfg)
        if fmt != "markdown":
            return {"ok": False, "error": "Unsupported notes format"}
        return export_notes_for_target(target, shelf_dir=cfg.shelf.dir, config=cfg)

    if name == "litkit_ablesci_queue":
        action = str(args.get("action") or "status").strip().lower()
        if action == "status":
            qp = str(args.get("queue_path") or "").strip()
            if not qp:
                return {"ok": True, "auth": ablesci.auth_status()}
            return ablesci.queue_status(qp)
        if action == "create":
            dois = [str(d).strip() for d in (args.get("dois") or []) if str(d).strip()]
            outdir = str(args.get("outdir") or "").strip()
            if not dois or not outdir:
                return {"ok": False, "error": "dois and outdir are required for action='create'"}
            return ablesci.create_queue([{"doi": d} for d in dois], outdir=outdir, point=int(args.get("point") or 10))
        return {
            "ok": False,
            "error": (
                f"Unsupported action {action!r}. MCP tool is strictly create/status-only; "
                "run `litkit ablesci approve` and `litkit ablesci execute` from CLI after explicit human approval."
            ),
        }

    raise _UnknownToolError(f"Unknown tool: {name}")


def _tool_failed(name: str, args: dict[str, Any], result: dict[str, Any]) -> bool:
    if result.get("ok") is False or result.get("status") in {"error", "no_body"}:
        return True
    # Discovery can succeed even when every requested download failed. Keep
    # empty searches and batches with usable files as successful results.
    if name == "litkit_fetch" and args.get("download"):
        records = result.get("records", [])
        return bool(records) and all(
            (record.get("pdf_status") in {"error", "not_available"} and not record.get("has_body"))
            or record.get("download_status") in {"failed", "blocked"}
            for record in records
        )
    return False


def handle_rpc_request(
    msg: dict[str, Any], *, profile: str = "full", before_lookup: Callable[[], None] | None = None,
    notes: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Process one JSON-RPC 2.0 MCP message and return a response dict (or None for notifications)."""
    if not isinstance(msg, dict) or not isinstance(msg.get("method"), str):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}}
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params", {})

    if req_id is None:
        return None

    def ok(result: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def err(code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    if not isinstance(params, dict):
        return err(-32602, "Expected an object for params")
    if profile not in PROFILES:
        return err(-32602, "Unknown MCP profile")
    if method == "initialize":
        protocol = params.get("protocolVersion", PROTOCOL_VERSION)
        return ok(
            {
                "protocolVersion": protocol if protocol in PROTOCOLS else PROTOCOLS[0],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "literature" if profile == "legacy" else "litkit", "version": __version__},
            }
        )
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": [EXPORTED_NOTES] if notes is not None else PROFILES[profile]})
    if method == "tools/call":
        tname = str(params.get("name") or "")
        targs = params.get("arguments", {})
        if not isinstance(targs, dict):
            return err(-32602, "Expected an object for arguments")
        if notes is not None:
            if tname != EXPORTED_NOTES["name"] or targs:
                return err(-32602, "Only the selected notes export is available")
            return ok({"content": [{"type": "text", "text": json.dumps(notes, ensure_ascii=False)}],
                       "structuredContent": notes, "isError": False})
        if profile == "search" and tname != SEARCH_TOOL["name"]:
            return err(-32602, "Tool unavailable in search profile")
        if profile == "legacy" and tname not in mcp_legacy.NAMES:
            return ok({"content": [{"type": "text", "text": "Unknown literature tool"}], "isError": True})
        try:
            if profile == "search":
                res = query_page(
                    targs, pubmed=pubmed.search, openalex=openalex.openalex_search,
                    before_lookup=before_lookup,
                )
            else:
                if before_lookup and (tname in mcp_legacy.NAMES or tname in {"litkit_search", "litkit_fetch"}):
                    before_lookup()
                res = call_tool(tname, targs)
        except _UnknownToolError as exc:
            return err(-32602, str(exc))
        except Exception as exc:  # noqa: BLE001
            if profile == "search" and isinstance(exc, ValueError):
                return err(-32602, str(exc))
            message = "Search failed" if profile == "search" else "Literature tool failed"
            return ok(
                {
                    "content": [{"type": "text", "text": json.dumps({"ok": False, "error": message}, ensure_ascii=False)}],
                    "isError": True,
                }
            )
        return ok(
            {
                "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}],
                "isError": _tool_failed(tname, targs, res),
            }
        )
    return err(-32601, f"Method not found: {method}")


def handle(message: dict[str, Any], *, profile: str = "legacy") -> dict[str, Any] | None:
    """Keep the original Python entry point for literature_* clients."""
    return handle_rpc_request(message, profile=profile)


def _read_message(stream: BinaryIO) -> tuple[dict[str, Any] | None, str]:
    """Read either `Content-Length:` framed MCP JSON-RPC or newline-delimited JSONL."""
    while True:
        first = stream.readline()
        if not first:
            return None, "eof"
        if first.strip():
            break

    if first.lstrip().startswith(b"{"):
        return json.loads(first.decode("utf-8")), "jsonl"

    headers: dict[str, str] = {}
    line = first
    while line and line.strip():
        decoded = line.decode("ascii", errors="replace").strip()
        if ":" in decoded:
            k, v = decoded.split(":", 1)
            headers[k.strip().lower()] = v.strip()
        line = stream.readline()
    length = int(headers.get("content-length") or "0")
    if length <= 0:
        return None, "eof"
    body = stream.read(length)
    return json.loads(body.decode("utf-8")), "content-length"


def _write_message(stream: BinaryIO, payload: dict[str, Any], framing: str) -> None:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if framing == "jsonl":
        stream.write(raw + b"\n")
    else:
        header = f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii")
        stream.write(header + raw)
    stream.flush()


def serve_mcp_stdio(
    in_stream: BinaryIO | None = None,
    out_stream: BinaryIO | None = None,
    *,
    profile: str = "full",
    notes_file: Path | None = None,
    before_lookup: Callable[[], None] | None = None,
) -> int:
    try:
        notes = read_evidence(notes_file.expanduser()) if notes_file is not None else None
    except (ValueError, RecursionError):
        print("Expected a valid litkit.notes/v1 export (regular file, up to 8 MiB)", file=sys.stderr)
        return 2
    instream = in_stream or sys.stdin.buffer
    outstream = out_stream or sys.stdout.buffer
    while True:
        try:
            msg, framing = _read_message(instream)
        except Exception as exc:  # noqa: BLE001
            _write_message(
                outstream,
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}},
                "jsonl",
            )
            continue
        if msg is None:
            break
        resp = handle_rpc_request(msg, profile=profile, before_lookup=before_lookup, notes=notes)
        if resp is not None:
            _write_message(outstream, resp, framing)
    return 0


def server_arguments(parser: argparse.ArgumentParser) -> None:
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--profile", choices=tuple(PROFILES), default="full")
    scope.add_argument("--notes-file", type=Path, help="Expose only one litkit.notes/v1 export, loaded at startup")


def main(argv: list[str] | None = None, *, before_lookup: Callable[[], None] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="litkit-mcp")
    server_arguments(parser)
    args = parser.parse_args(argv)
    return serve_mcp_stdio(profile=args.profile, notes_file=args.notes_file, before_lookup=before_lookup)


if __name__ == "__main__":
    # Legacy clients execute the file directly. Module and console commands share the full profile.
    scoped = any(arg.split("=", 1)[0] in {"--profile", "--notes-file"} for arg in sys.argv[1:])
    defaults = ["--profile", "legacy"] if __spec__ is None and not scoped else []
    raise SystemExit(main([*defaults, *sys.argv[1:]]))
