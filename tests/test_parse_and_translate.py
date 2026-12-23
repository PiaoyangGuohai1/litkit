"""Offline tests for Stage 3 (PDF->MD, JATS XML->MD, PDF->HTML) and Stage 4 (incremental SQLite translate)."""

from __future__ import annotations

import io
import json
import re
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pymupdf
from PIL import Image

from litkit.config import load_config
from litkit.parse import build_paper_html, convert_pdf_to_md, convert_xml_file
from litkit.shelf.review_html import extract_review_html_state
from litkit.translate import TranslationCache, parse_blocks, sync_markdown_pair, translate_blocks


def _create_synthetic_paper_pdf(pdf_path: Path) -> Path:
    img_buf = io.BytesIO()
    img = Image.new("RGB", (240, 180), color=(30, 90, 140))
    img.save(img_buf, format="PNG")
    img_bytes = img_buf.getvalue()

    doc = pymupdf.open()
    p1 = doc.new_page(width=595, height=842)
    p1.insert_text((72, 80), "Scalable Optimal Transport for Cellular Dynamics", fontsize=18)
    p1.insert_text((72, 115), "Abstract", fontsize=13)
    p1.insert_text(
        (72, 138),
        "Here we introduce a scalable optimal transport framework for modeling single-cell trajectories across time.",
        fontsize=10.5,
    )
    p1.insert_text((72, 172), "Introduction", fontsize=13)
    p1.insert_text(
        (72, 195),
        "Understanding cell state transitions requires accurate coupling between longitudinal measurements.",
        fontsize=10.5,
    )

    p2 = doc.new_page(width=595, height=842)
    p2.insert_image(pymupdf.Rect(72, 72, 312, 252), stream=img_bytes)
    p2.insert_text((72, 275), "Figure 1. Overview of the coupled trajectory transport model.", fontsize=10.5)
    p2.insert_text((72, 315), "Results", fontsize=13)
    p2.insert_text(
        (72, 338),
        "Our method improves Wasserstein distance accuracy by 28% on benchmark datasets.",
        fontsize=10.5,
    )
    doc.save(pdf_path)
    doc.close()
    return pdf_path


def test_pdf_to_md_and_to_html_synthetic(tmp_path: Path) -> None:
    pdf_p = _create_synthetic_paper_pdf(tmp_path / "sample.pdf")
    md_out = tmp_path / "sample.md"
    res = convert_pdf_to_md(pdf_p, out_path=md_out)
    assert res["status"] == "ok"
    assert res["pages"] == 2
    assert md_out.is_file()
    md_text = md_out.read_text(encoding="utf-8")
    assert "# Scalable Optimal Transport for Cellular Dynamics" in md_text
    assert "Wasserstein distance" in md_text

    html_out = tmp_path / "sample.html"
    hres = build_paper_html(pdf_p, md_path=md_out, out_path=html_out, en_only=True)
    assert hres["status"] == "ok"
    assert hres["figures_total"] >= 1
    assert html_out.is_file()
    html_text = html_out.read_text(encoding="utf-8")
    assert "data:image/png;base64," in html_text
    meta, anns = extract_review_html_state(html_text)
    assert "Scalable Optimal Transport" in meta["title"]
    assert anns == []


def test_jats_xml_to_md(tmp_path: Path) -> None:
    xml_sample = """<?xml version="1.0" encoding="UTF-8"?>
    <article>
      <front>
        <journal-meta><journal-title-group><journal-title>Nature Methods</journal-title></journal-title-group></journal-meta>
        <article-meta>
          <article-id pub-id-type="doi">10.1038/s41592-026-00001-0</article-id>
          <article-id pub-id-type="pmc">PMC7654321</article-id>
          <title-group><article-title>JATS Full-Text Parsing Test</article-title></title-group>
          <contrib-group><contrib contrib-type="author"><name><surname>Ada</surname><given-names>Lovelace</given-names></name></contrib></contrib-group>
          <pub-date><year>2026</year></pub-date>
          <abstract><p>Structured JATS XML provides clean semantic sections and references without OCR artifacts.</p></abstract>
        </article-meta>
      </front>
      <body>
        <sec><title>Introduction</title><p>We evaluate deterministic JATS XML conversion across biomedical open-access papers with rich formatting like <italic>in vivo</italic> and 10<sup>6</sup> cells per sample to ensure high fidelity.</p></sec>
        <sec><title>Methods</title><p>All parsing uses Python standard library ElementTree only and preserves tables, figure captions, hyperlinks, and numbered references reproducibly across platforms.</p></sec>
      </body>
      <back>
        <ref-list><ref><article-title>Foundations</article-title><source>Nature</source><year>2020</year></ref></ref-list>
      </back>
    </article>"""
    xml_p = tmp_path / "fulltext.xml"
    xml_p.write_text(xml_sample, encoding="utf-8")
    out_md = tmp_path / "draft.md"
    res = convert_xml_file(xml_p, out_md)
    assert res["status"] == "ok"
    assert res["sections"] >= 2
    txt = out_md.read_text(encoding="utf-8")
    assert "# JATS Full-Text Parsing Test" in txt
    assert "*in vivo*" in txt
    assert "10^6^" in txt
    assert "## References" in txt


def test_incremental_translate_with_mock_openai_http_server(tmp_path: Path) -> None:
    call_count = {"n": 0}

    class MockLLMHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            call_count["n"] += 1
            length = int(self.headers.get("Content-Length", "0") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            user_msg = body["messages"][-1]["content"]
            if '<b id="' in user_msg:
                blocks = re.findall(r'<b id="(\d+)">\s*(.*?)\s*</b>', user_msg, re.S)
                reply = "\n\n".join(f'<b id="{bid}">[ZH] {txt}</b>' for bid, txt in blocks)
            else:
                m = re.search(r"<updated_source>\s*(.*?)\s*</updated_source>", user_msg, re.S)
                inner = m.group(1) if m else user_msg
                reply = f"<result>[ZH-EDIT] {inner}</result>"
            resp = {"choices": [{"message": {"content": reply}}]}
            raw = json.dumps(resp).encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), MockLLMHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        cache_db = tmp_path / "translate.sqlite"
        cfg = load_config(
            env={
                "OPENAI_BASE_URL": f"http://127.0.0.1:{port}/v1",
                "OPENAI_API_KEY": "test-key",
                "OPENAI_MODEL": "mock-gpt",
                "LITKIT_TRANSLATE_CACHE": str(cache_db),
            },
            home=tmp_path,
        )

        # 1. Batch translate + SQLite cache hit verification
        blocks = parse_blocks("# Title\n\nFirst paragraph in English.\n\n```python\nx = 1\n```\n")
        tr1, st1 = translate_blocks(blocks, config=cfg)
        assert st1.translated_live == 2
        assert call_count["n"] == 1
        assert tr1[0].startswith("[ZH]")

        tr2, st2 = translate_blocks(blocks, config=cfg)
        assert st2.cache_hits == 2
        assert st2.translated_live == 0
        assert call_count["n"] == 1  # Zero extra HTTP calls on cache hit!

        # 2. Incremental pair sync: editing one paragraph updates only that block
        en_p = tmp_path / "doc.md"
        zh_p = tmp_path / "doc.zh.md"
        en_p.write_text("# Heading\n\nParagraph one stays identical.\n\nParagraph two original.\n", encoding="utf-8")
        cache = TranslationCache(cache_db)
        try:
            s1 = sync_markdown_pair(en_p, zh_p, config=cfg, cache=cache)
            assert s1.direction == "en2zh"
            assert zh_p.is_file()

            en_p.write_text("# Heading\n\nParagraph one stays identical.\n\nParagraph two revised.\n", encoding="utf-8")
            s2 = sync_markdown_pair(en_p, zh_p, config=cfg, cache=cache)
            assert s2.direction == "en2zh"
            assert s2.kept_blocks == 2
            assert s2.updated_blocks == 1
            assert "[ZH-EDIT] Paragraph two revised." in zh_p.read_text(encoding="utf-8")
        finally:
            cache.close()

        # 3. Graceful offline fallback when no LLM is configured
        cfg_offline = load_config(env={"LITKIT_TRANSLATE_CACHE": str(tmp_path / "empty.sqlite")}, home=tmp_path)
        tr_off, st_off = translate_blocks(blocks, config=cfg_offline)
        assert tr_off == {}
        assert st_off.offline_fallback is True
    finally:
        server.shutdown()
        server.server_close()
