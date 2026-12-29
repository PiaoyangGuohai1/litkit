"""Offline tests for Stage 5 (Shelf/FTS5/HTTP/Notes), `ingest --until`, and Lean 7-Tool MCP server."""

from __future__ import annotations

import io
import json
import sys
import threading
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

import pymupdf
import pytest

from litkit.cli import main
from litkit.config import load_config
from litkit.fetch import batch_pipeline
from litkit.mcp_server import TOOLS, call_tool, handle_rpc_request, serve_mcp_stdio
from litkit.pipeline import ingest_target
from litkit.shelf.review_html import extract_review_html_state
from litkit.shelf.store import (
    check_and_repair_shelf,
    create_shelf_http_server,
    export_notes_for_target,
    list_shelf_papers,
    search_shelf_fts,
    sync_paper_annotations,
)


def test_shelf_identity(tmp_path, monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    from litkit.shelf import store as shelf

    directory = shelf.ensure_shelf_layout(tmp_path / "shelf")
    identity = {"ok": True, "mode": "shelf", "product": "litkit", "shelf_dir": str(directory)}

    class Ping(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(identity).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Ping) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        port = server.server_port
        try:
            alias = tmp_path / "alias"
            alias.symlink_to(directory, target_is_directory=True)
            url = shelf.ensure_shelf_server(shelf_dir=alias, port=port)
            assert url == f"http://127.0.0.1:{port}"
            with monkeypatch.context() as patch:
                launches = []

                class Exited:
                    def poll(self):
                        return 1

                def launch(argv, **kwargs):
                    launches.append(argv)
                    return Exited()

                patch.setattr(shelf.subprocess, "Popen", launch)
                for product, folder in [("docrev", directory), (None, directory), ("litkit", tmp_path / "other")]:
                    identity.update(product=product, shelf_dir=str(folder))
                    with pytest.raises(RuntimeError, match="shelf"):
                        shelf.ensure_shelf_server(shelf_dir=directory, port=port)
                    argv = launches[-1]
                    assert int(argv[argv.index("--port") + 1]) != port
                    assert Path(argv[argv.index("--shelf-dir") + 1]) == directory.resolve()
        finally:
            server.shutdown()
            thread.join(timeout=2)


def test_jats_shelf_metadata_and_legacy_annotations(tmp_path: Path) -> None:
    shelf = tmp_path / "shelf"
    title = "A Study of Offline Catalogs"
    xml = tmp_path / "sample.xml"
    xml.write_text(f"""<article xmlns="urn:example:jats"><front>
        <journal-meta><journal-title>Test Journal</journal-title></journal-meta>
        <article-meta><article-id pub-id-type="doi">10.1000/catalog</article-id>
        <title-group><article-title>{title}</article-title></title-group>
        <contrib-group><contrib><name><surname>Tester</surname><given-names>Ada</given-names></name></contrib>
        <contrib><name><surname>Roe</surname><given-names>Sam</given-names></name></contrib></contrib-group>
        <pub-date><year>2021</year></pub-date></article-meta></front>
        <body><p>{'Results for a local sample. ' * 10}</p></body></article>""", encoding="utf-8")

    # Older builds indexed only the title and used the generated Markdown as source.
    md = xml.with_suffix(".md")
    md.write_text(f"# {title}\n", encoding="utf-8")
    pid = "Paper_2025_Study"
    ingest_target(md, paper_id=pid, shelf_dir=shelf)
    anns = [{"id": "a1", "block_index": 1, "quote": "local sample", "note": "Keep me"}]
    sync_paper_annotations(pid, anns, ai_conversation_id="thread", shelf_dir=shelf)
    result = ingest_target(xml, shelf_dir=shelf)
    assert result["paper_id"] == pid and result["result"]["title"] == title
    assert result["result"]["ai_conversation_id"] == "thread"
    paper, = list_shelf_papers(shelf_dir=shelf)
    assert paper["authors"] == "Ada Tester, Sam Roe"
    assert paper["year"] == "2021" and paper["doi"] == "10.1000/catalog"
    assert paper["venue"] == "Test Journal"
    assert pid in search_shelf_fts("Tester 2021", shelf_dir=shelf)
    assert export_notes_for_target(pid, shelf_dir=shelf)["annotations"] == anns
    assert ingest_target(md, shelf_dir=shelf)["paper_id"] == pid

    # A second paper can generate exactly the same author/year/title slug.
    other_shelf = tmp_path / "another-shelf"
    draft = ingest_target(md, shelf_dir=other_shelf)
    assert draft["result"]["doi"] == "10.1000/catalog"
    other = tmp_path / "other.xml"
    other.write_text(xml.read_text(encoding="utf-8").replace("10.1000/catalog", "10.1000/other"), encoding="utf-8")
    assert ingest_target(other, shelf_dir=other_shelf)["paper_id"] != draft["paper_id"]
    assert {r["doi"] for r in list_shelf_papers(shelf_dir=other_shelf)} == {"10.1000/catalog", "10.1000/other"}

    xml.write_text(xml.read_text(encoding="utf-8").replace(f"<article-title>{title}</article-title>", ""), encoding="utf-8")
    assert ingest_target(xml, shelf_dir=shelf)["result"]["title"] == title


def test_jats_missing_metadata_never_uses_a_reference_or_another_papers_notes(tmp_path: Path) -> None:
    shelf = tmp_path / "shelf"
    xml = tmp_path / "unknown.xml"
    xml.write_text(f"""<article><body><p>{'Text of the paper. ' * 14}</p></body>
        <back><ref-list><ref><article-title>Cited title</article-title></ref></ref-list></back>
        </article>""", encoding="utf-8")
    first = ingest_target(xml, shelf_dir=shelf)
    assert first["result"]["title"] == "unknown"
    assert not any(first["result"][key] for key in ("year", "authors", "doi"))
    sync_paper_annotations(first["paper_id"], [{"id": "a", "note": "First paper"}], shelf_dir=shelf)
    other = tmp_path / "another.xml"
    other.write_text(xml.read_text(encoding="utf-8"), encoding="utf-8")
    second = ingest_target(other, shelf_dir=shelf)
    assert second["paper_id"] != first["paper_id"]
    assert export_notes_for_target(second["paper_id"], shelf_dir=shelf)["notes_count"] == 0
    assert "First paper" in export_notes_for_target(first["paper_id"], shelf_dir=shelf)["markdown"]


def test_evidence_export_v1_round_trip(tmp_path, capsys):
    shelf = tmp_path / "shelf"
    title = "An Offline Study"
    xml = tmp_path / "study.xml"
    xml.write_text(f"""<article><front><article-meta>
        <article-id pub-id-type="doi">https://doi.org/10.1000/study</article-id>
        <title-group><article-title>{title}</article-title></title-group></article-meta></front>
        <body><p>{'Three records survived. ' * 12}</p></body>
        <sub-article><front><article-meta><article-id pub-id-type="doi">10.1000/attachment</article-id>
        </article-meta></front></sub-article></article>""", encoding="utf-8")
    pid = ingest_target(xml, shelf_dir=shelf)["paper_id"]
    note = {"id": "note_a", "block_index": 1, "page": 2, "quote": "Three records survived.",
            "note": "核对" * 143, "rect": {"x": 0, "y": 0.5, "w": 0.8, "h": 0.1}}
    private = dict(note, ai_thread=[{"q": "private question"}], source_path=str(xml))
    sync_paper_annotations(pid, [private], ai_conversation_id="private-thread", shelf_dir=shelf)
    assert ingest_target(xml, shelf_dir=shelf)["paper_id"] == pid
    other = tmp_path / "other.xml"
    other.write_text(xml.read_text().replace("10.1000/study", "10.1000/other"))
    other_id = ingest_target(other, shelf_dir=shelf)["paper_id"]
    assert other_id != pid
    sync_paper_annotations(other_id, [{"id": "b", "note": "unselected"}], shelf_dir=shelf)
    bare = tmp_path / "unidentified.xml"
    bare.write_text(xml.read_text().replace("https://doi.org/10.1000/study", ""))
    bare_id = ingest_target(bare, shelf_dir=shelf)["paper_id"]
    assert bare_id not in {pid, other_id}
    assert ingest_target(bare, shelf_dir=shelf)["paper_id"] == bare_id
    unknown = call_tool("litkit_read_notes", {"target": bare_id, "shelf_dir": str(shelf), "format": "evidence-v1"})
    assert unknown["doi"] is None and not unknown["annotations"]

    output = tmp_path / "out" / "notes.json"
    assert main(["notes", pid, "--shelf-dir", str(shelf), "--format", "evidence-v1", "--json", "--out", str(output)]) == 0
    cli = json.loads(capsys.readouterr().out)
    assert cli == json.loads(output.read_text())
    notes = ["notes", pid, "--shelf-dir", str(shelf)]
    assert main(notes) == 0
    markdown = capsys.readouterr().out
    assert title in markdown and markdown.startswith("#")
    assert main([*notes, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["markdown"] == markdown
    assert main([*notes, "--out", str(output)]) == 0
    assert json.loads(output.read_text())["format"] == "litkit.notes/v1"
    portable_html = tmp_path / "export.html"
    portable_html.write_text((shelf / "html" / f"{pid}.html").read_text())
    args = {"target": pid, "shelf_dir": str(shelf), "format": "evidence-v1"}
    response = handle_rpc_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                   "params": {"name": "litkit_read_notes", "arguments": args}})["result"]
    assert not response["isError"]
    mcp = json.loads(response["content"][0]["text"])
    html = call_tool("litkit_read_notes", dict(args, target=str(portable_html), shelf_dir=str(tmp_path / "empty")))
    assert cli["export_id"] and mcp["export_id"] and cli["export_id"] != mcp["export_id"]
    for payload in (cli, mcp, html):
        assert datetime.fromisoformat(payload.pop("exported_at")).utcoffset().total_seconds() == 0
        payload.pop("export_id")
        assert payload == {"format": "litkit.notes/v1", "paper_id": pid, "doi": "10.1000/study",
                           "title": title, "annotations": [note]}
    old = call_tool("litkit_read_notes", {"target": pid, "shelf_dir": str(shelf)})
    assert old["ok"] and old["annotations"] == [private] and "markdown" in old
    assert call_tool("litkit_read_notes", dict(args, format="unknown"))["ok"] is False


def test_evidence_export_no_doi_empty_and_legacy_notes(tmp_path):
    shelf = tmp_path / "shelf"
    xml = tmp_path / "bare.xml"
    xml.write_text(f"""<article><body><p>{'Unidentified article text. ' * 10}</p></body>
        <back><ref-list><ref><pub-id pub-id-type="doi">10.1000/cited</pub-id></ref></ref-list></back>
        <sub-article><front><article-meta><article-id pub-id-type="doi">10.1000/review</article-id>
        </article-meta></front></sub-article></article>""")
    pid = ingest_target(xml, shelf_dir=shelf)["paper_id"]
    args = {"target": pid, "shelf_dir": str(shelf), "format": "evidence-v1"}
    empty = call_tool("litkit_read_notes", args)
    assert empty["doi"] is None and empty["annotations"] == []
    notes = [{"id": 0, "note": "Same text"}, {"id": "next", "note": "Same text"}]
    sync_paper_annotations(pid, notes, shelf_dir=shelf)
    assert call_tool("litkit_read_notes", args)["annotations"] == notes
    assert ingest_target(xml, shelf_dir=shelf)["paper_id"] == pid
    (shelf / "notes" / f"{pid}.json").unlink()
    assert call_tool("litkit_read_notes", args)["annotations"] == notes


def test_evidence_export_rejects_ambiguous_or_private_records(tmp_path, capsys):
    shelf = tmp_path / "shelf"
    md = tmp_path / "paper.md"
    md.write_text("# Sample\n\nFindings.\n")
    pid = ingest_target(md, shelf_dir=shelf)["paper_id"]
    target = tmp_path / "out.json"
    for annotations in ([{"id": "a", "note": "one"}, {"id": "a", "note": "two"}],
                        [{"id": "a", "note": "/Users/alice/private/secret.txt"}],
                        [{"id": "a", "note": {"private": True}}], [{"note": "missing id"}]):
        sync_paper_annotations(pid, annotations, shelf_dir=shelf)
        assert main(["notes", pid, "--format", "evidence-v1", "--shelf-dir", str(shelf), "--out", str(target)]) == 1
        report = capsys.readouterr()
        assert not report.out and report.err and "private" not in report.err
        assert not target.exists()


def test_evidence_export_preserves_public_links_and_protects_original(tmp_path, capsys):
    shelf = tmp_path / "shelf"
    md = tmp_path / "paper.md"
    md.write_text("# Sample\n\nFindings.\n")
    pid = ingest_target(md, shelf_dir=shelf)["paper_id"]
    note = {"id": "a", "note": "https://doi.org/10.1000/sample"}
    sync_paper_annotations(pid, [note], shelf_dir=shelf)
    source = shelf / "notes" / f"{pid}.json"
    original = source.read_bytes()
    args = ["notes", pid, "--format", "evidence-v1", "--shelf-dir", str(shelf)]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["annotations"] == [note]
    assert main([*args, "--out", str(source)]) == 1
    assert source.read_bytes() == original
    source.write_text(json.dumps(dict(json.loads(original), paper_id="other")))
    assert main(args) == 1


def test_pdf_title_and_notes_for_new_and_legacy_html(tmp_path: Path) -> None:
    shelf = tmp_path / "shelf"
    title = "An Embedded PDF Title"
    pdf = tmp_path / "sample.pdf"
    with pymupdf.open() as doc:
        doc.set_metadata({"title": title})
        doc.new_page().insert_text((72, 100), "Text without a Markdown heading.", fontsize=10)
        doc.save(pdf)
    res = ingest_target(pdf, shelf_dir=shelf)
    assert res["result"]["title"] == title
    html = Path(res["html_path"])
    original = html.read_text(encoding="utf-8")
    assert extract_review_html_state(original)[0]["title"] == title
    pid = res["paper_id"]
    html.write_text(original.replace(f'"title": "{title}"', '"title": "sample"'), encoding="utf-8")
    sync_paper_annotations(pid, [{"id": "a", "note": "preserved"}], shelf_dir=shelf)
    for target in (pid, html, pdf.with_suffix(".review.html")):
        notes = export_notes_for_target(target, shelf_dir=shelf)
        assert notes["title"] == title and notes["markdown"].startswith(f"# {title} —")
        assert "preserved" in notes["markdown"]
    assert (shelf / "notes" / f"{pid}.md").read_text(encoding="utf-8").startswith(f"# {title} —")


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
            assert ping["product"] == "litkit"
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


@pytest.mark.parametrize(("name", "arguments", "reason"), [
    ("litkit_search", {"source": "invalid"}, "Unknown search source"),
    ("litkit_search", {"query": ""}, "INVALID_ARGUMENT"),
    ("litkit_fetch", {"ids": []}, "non-empty list"),
    ("litkit_fetch", {"ids": "1234"}, "non-empty list"),
    ("litkit_fetch", {"ids": ["10.1000/demo"], "download": True}, "INVALID_ARGUMENT"),
    ("litkit_fetch", {"mode": "epmc_supplement", "ids": ["PMC1"]}, "outdir"),
    ("litkit_ablesci_queue", {"action": "approve"}, "create/status-only"),
    ("litkit_ablesci_queue", {"action": "execute"}, "create/status-only"),
    ("litkit_to_md", {"path": "paper.pdf"}, "MISSING_PDF_EXTRA"),
    ("litkit_to_md", {"path": "empty.xml"}, "no_body"),
])
def test_mcp_structured_failures(name, arguments, reason, tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(sys.modules, "pymupdf", None)
    (tmp_path / "empty.xml").write_text("<article/>", encoding="utf-8")
    params = {"name": name, "arguments": arguments}
    response = handle_rpc_request({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": params})
    result = response["result"]
    assert result["isError"] is True
    assert reason in result["content"][0]["text"]


def test_mcp_empty_search_and_unknown_tool(monkeypatch) -> None:
    msg = {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "unknown"}}
    assert handle_rpc_request(msg)["error"]["code"] == -32602
    empty = {"status": "empty", "records": [], "error": None}
    monkeypatch.setattr("litkit.search.pubmed.search", lambda *args, **kwargs: empty)
    msg["params"] = {"name": "litkit_search", "arguments": {"query": "absent"}}
    result = handle_rpc_request(msg)["result"]
    assert result["isError"] is False
    assert json.loads(result["content"][0]["text"]) == empty

    def broken_response(*args, **kwargs):
        raise KeyError("missing upstream field")

    monkeypatch.setattr("litkit.search.pubmed.search", broken_response)
    assert handle_rpc_request(msg)["result"]["isError"] is True


def test_mcp_requested_download_failed_or_partial(monkeypatch) -> None:
    records = [{"pdf_status": "not_available", "pdf_error": "download failed"}]
    payload = {"status": "ok", "records": records}
    monkeypatch.setattr("litkit.search.openalex.oa_fetch", lambda *args, **kwargs: payload)
    args = {"ids": ["10.1000/demo"], "download": True, "outdir": "papers"}
    params = {"name": "litkit_fetch", "arguments": args}
    msg = {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": params}
    assert handle_rpc_request(msg)["result"]["isError"] is True
    records.append({"pdf_status": "downloaded"})
    result = handle_rpc_request(msg)["result"]
    assert result["isError"] is False
    assert json.loads(result["content"][0]["text"]) == payload

    args["mode"] = "access"
    blocked = {"status": "empty", "records": [{"download_status": "blocked", "access_state": "manual_worklist"}]}
    monkeypatch.setattr("litkit.fetch.access.discover_access", lambda *args, **kwargs: blocked)
    assert handle_rpc_request(msg)["result"]["isError"] is True
