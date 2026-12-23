"""Offline tests for Stage 5 (Shelf/FTS5/HTTP/Notes), `ingest --until`, and Lean 7-Tool MCP server."""

from __future__ import annotations

import io
import json
import threading
import urllib.request
from pathlib import Path
from typing import Any

import pymupdf

from litkit.config import load_config
from litkit.fetch import batch_pipeline
from litkit.mcp_server import TOOLS, call_tool, handle_rpc_request, serve_mcp_stdio
from litkit.pipeline import ingest_target
from litkit.shelf.store import (
    check_and_repair_shelf,
    create_shelf_http_server,
    export_notes_for_target,
    search_shelf_fts,
    sync_paper_annotations,
)


def _make_pdf(path: Path, title: str, body: str) -> Path:
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 80), title, fontsize=17)
    page.insert_text((72, 130), body, fontsize=11)
    doc.save(path)
    doc.close()
    return path


def test_ingest_until_modes_and_shelf_http_and_notes(tmp_path: Path) -> None:
    shelf_dir = tmp_path / "PaperLibrary"
    cfg = load_config(env={"LITKIT_SHELF_DIR": str(shelf_dir)}, home=tmp_path)
    pdf_p = _make_pdf(
        tmp_path / "demo.pdf",
        "Variational Flow Matching for Scientific Discovery",
        "We present a variational flow matching estimator for inverse experimental design and biological benchmarks.",
    )

    # 1. `--until md` stops after Markdown (does not create shelf HTML)
    r_md = ingest_target(pdf_p, outdir=tmp_path / "step_md", until="md", no_translate=True, config=cfg)
    assert r_md["ok"] is True
    assert r_md["until"] == "md"
    assert Path(r_md["md_path"]).is_file()
    assert not (shelf_dir / "INDEX.tsv").exists()

    # 2. `--until html` writes standalone HTML without touching shelf
    r_html = ingest_target(pdf_p, outdir=tmp_path / "step_html", until="html", no_translate=True, config=cfg)
    assert r_html["ok"] is True
    assert Path(r_html["html_path"]).is_file()
    assert not (shelf_dir / "INDEX.tsv").exists()

    # 3. `--until shelf` ingests into local shelf + FTS5 + notes + HTTP server
    r_shelf = ingest_target(
        pdf_p,
        outdir=tmp_path / "step_shelf",
        until="shelf",
        no_translate=True,
        remark="Important baseline 流匹配方法",
        open_browser=False,
        config=cfg,
    )
    assert r_shelf["ok"] is True
    pid = r_shelf["paper_id"]
    assert Path(r_shelf["html_path"]).is_file()
    assert (shelf_dir / "INDEX.tsv").is_file()
    assert (shelf_dir / "INDEX.md").is_file()

    # FTS5 search matches both English and CJK terms
    assert pid in search_shelf_fts("variational flow", shelf_dir=shelf_dir, config=cfg)
    assert pid in search_shelf_fts("流匹配", shelf_dir=shelf_dir, config=cfg)

    # Save annotations & export notes via both paper_id and HTML path
    sample_anns = [
        {
            "id": "n1",
            "block_index": 1,
            "page": 1,
            "color": "yellow",
            "quote": "variational flow matching estimator",
            "note": "Check convergence rate under noisy gradients",
            "ai_thread": [{"q": "Why variational?", "a": "Enables amortized posterior inference."}],
        }
    ]
    sync_paper_annotations(pid, sample_anns, shelf_dir=shelf_dir, config=cfg)
    notes_by_id = export_notes_for_target(pid, shelf_dir=shelf_dir, config=cfg)
    assert notes_by_id["ok"] is True
    assert notes_by_id["notes_count"] == 1
    assert "Check convergence rate" in notes_by_id["markdown"]
    assert "amortized posterior inference" in notes_by_id["markdown"]

    notes_by_html = export_notes_for_target(r_shelf["html_path"], shelf_dir=shelf_dir, config=cfg)
    assert notes_by_html["ok"] is True
    assert notes_by_html["notes_count"] == 1

    # FTS5 now matches annotation text too!
    hits = search_shelf_fts("amortized posterior", shelf_dir=shelf_dir, config=cfg)
    assert pid in hits

    # Live localhost HTTP shelf server check
    server = create_shelf_http_server(shelf_dir=shelf_dir, port=0, config=cfg)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping?paper_id={pid}", timeout=2) as resp:
            ping = json.loads(resp.read().decode("utf-8"))
            assert ping["ok"] is True
            assert ping["mode"] == "shelf"
            assert ping["paper_record"]["paper_id"] == pid

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/papers?q=variational", timeout=2) as resp:
            papers = json.loads(resp.read().decode("utf-8"))
            assert papers["total"] == 1

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/paper/{pid}", timeout=2) as resp:
            body = resp.read().decode("utf-8")
            assert "Variational Flow Matching" in body

        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/paper/update",
            data=json.dumps({"paper_id": pid, "status": "starred", "tags": "flow,ot"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=2) as resp:
            upd = json.loads(resp.read().decode("utf-8"))
            assert upd["ok"] is True
            assert upd["paper"]["status"] == "starred"
    finally:
        server.shutdown()
        server.server_close()

    chk = check_and_repair_shelf(shelf_dir=shelf_dir, config=cfg)
    assert chk["ok"] is True
    assert chk["papers_count"] == 1


def test_ingest_unresolved_remote_doi_only_queues_ablesci(tmp_path: Path, monkeypatch) -> None:
    def fake_run_pipeline(entries, *, outdir, **kwargs):
        q_file = Path(outdir) / "ablesci" / "ablesci-queue.json"
        q_file.parent.mkdir(parents=True, exist_ok=True)
        q_file.write_text(json.dumps({"approval": {"status": "pending"}, "records": entries}), encoding="utf-8")
        return {
            "status": "ok",
            "queue_path": str(q_file),
            "records": [{**entries[0], "fulltext_status": "pending"}],
            "next_steps": ["litkit ablesci approve ..."],
        }

    monkeypatch.setattr(batch_pipeline, "run_pipeline", fake_run_pipeline)
    res = ingest_target("10.1038/s41586-025-99999-9", outdir=tmp_path / "remote", open_browser=False)
    assert res["ok"] is False
    assert res["status"] == "needs_manual_or_ablesci"
    assert Path(res["queue_file"]).is_file()


def test_mcp_server_seven_tools_and_stdio_handshake(tmp_path: Path) -> None:
    expected_tools = [
        "litkit_search",
        "litkit_fetch",
        "litkit_to_md",
        "litkit_ingest",
        "litkit_shelf_search",
        "litkit_read_notes",
        "litkit_ablesci_queue",
    ]
    assert [t["name"] for t in TOOLS] == expected_tools

    # JSON-RPC initialize + tools/list over Content-Length framing
    req1 = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}).encode("utf-8")
    req2 = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}).encode("utf-8")
    in_buf = io.BytesIO(
        f"Content-Length: {len(req1)}\r\n\r\n".encode("ascii")
        + req1
        + f"Content-Length: {len(req2)}\r\n\r\n".encode("ascii")
        + req2
    )
    out_buf = io.BytesIO()
    assert serve_mcp_stdio(in_buf, out_buf) == 0

    raw_out = out_buf.getvalue().decode("utf-8")
    assert '"name": "litkit"' in raw_out
    for tname in expected_tools:
        assert tname in raw_out

    # Test real tool calls via MCP: to_md, ingest, shelf_search, read_notes, ablesci_queue (read/queue-only)
    shelf_dir = tmp_path / "mcp_shelf"
    pdf_p = _make_pdf(tmp_path / "mcp_demo.pdf", "MCP Paper Demo", "Testing end-to-end MCP tool calls cleanly.")

    md_call = call_tool("litkit_to_md", {"path": str(pdf_p), "out": str(tmp_path / "mcp_demo.md")})
    assert md_call["status"] == "ok"

    ing_call = call_tool(
        "litkit_ingest",
        {"target": str(pdf_p), "outdir": str(tmp_path / "mcp_out"), "until": "shelf", "shelf_dir": str(shelf_dir)},
    )
    assert ing_call["ok"] is True
    pid = ing_call["paper_id"]

    srch_call = call_tool("litkit_shelf_search", {"query": "MCP Paper", "shelf_dir": str(shelf_dir)})
    assert srch_call["ok"] is True
    assert srch_call["total"] == 1

    notes_call = call_tool("litkit_read_notes", {"target": pid, "shelf_dir": str(shelf_dir)})
    assert notes_call["ok"] is True

    # Ablesci MCP tool can create & inspect queue, but MUST reject approve/execute!
    q_create = call_tool(
        "litkit_ablesci_queue",
        {"action": "create", "dois": ["10.1038/s41586-025-12345-6"], "outdir": str(tmp_path / "mcp_q")},
    )
    assert q_create["status"] == "ok"
    q_stat = call_tool("litkit_ablesci_queue", {"action": "status", "queue_path": q_create["queue_path"]})
    assert q_stat["status"] == "ok"
    q_blocked = call_tool("litkit_ablesci_queue", {"action": "execute", "queue_path": q_create["queue_path"]})
    assert q_blocked["ok"] is False

    # JSON-RPC tools/call wrapper
    rpc_resp = handle_rpc_request(
        {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "litkit_shelf_search", "arguments": {"shelf_dir": str(shelf_dir)}}}
    )
    assert rpc_resp is not None
    assert rpc_resp["result"]["isError"] is False
