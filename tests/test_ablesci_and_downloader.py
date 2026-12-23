"""Offline tests for two-layer Ablesci authorization gates and cascading downloader."""

from __future__ import annotations

import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pymupdf

from litkit.config import load_config, update_ablesci_config, write_starter_config
from litkit.fetch import ablesci, downloader


def _make_valid_pdf_bytes(title: str = "Optimal Transport Trajectory Benchmark") -> bytes:
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 90), title, fontsize=16)
    page.insert_text((72, 130), "This synthetic PDF verifies integrity checks and title matching.", fontsize=11)
    data = doc.tobytes()
    doc.close()
    return data


def test_ablesci_two_layer_gates_and_pdf_verification(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.toml"
    write_starter_config(cfg_path, home=tmp_path)
    cfg_disabled = load_config(config_path=cfg_path, env={}, home=tmp_path)
    assert cfg_disabled.ablesci.enabled is False

    q_res = ablesci.create_queue(
        [{"doi": "10.1038/s41586-025-00001-1", "title": "Optimal Transport Trajectory Benchmark"}],
        outdir=str(tmp_path / "q"),
    )
    queue_path = q_res["queue_path"]
    assert Path(queue_path).is_file()

    class FakeBatchRunner:
        poll_seconds = 1
        max_wait_seconds = 1

        def __init__(self, payload: bytes):
            self.payload = payload
            self.submitted = 0
            self.accepted_ids: list[str] = []

        def submit_batch(self, items: list[dict[str, Any]], *, on_update=None) -> None:
            for idx, it in enumerate(items, start=1):
                self.submitted += 1
                it["assist_id"] = f"A{idx:03d}"
                it["outcome"] = "posted"
                if on_update:
                    on_update(it)

        def list_uploaded(self) -> list[dict[str, str]]:
            return [{"assist_id": "A001", "file_id": "F001"}]

        def download_file_by_id(self, file_id: str, output_path: str) -> dict[str, Any]:
            dest = Path(output_path)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(self.payload)
            return {"outcome": "downloaded", "file_path": str(dest), "via": "mock"}

        def accept_batch(self, assist_ids: list[str]) -> dict[str, Any]:
            self.accepted_ids.extend(assist_ids)
            return {"ok": True, "accepted_ids": list(assist_ids)}

    # Gate 1: Ablesci disabled by default -> blocks execution EVEN before approval
    r_valid = FakeBatchRunner(_make_valid_pdf_bytes())
    res_l1 = ablesci.execute_queue(queue_path, outdir=str(tmp_path / "out1"), runner=r_valid, config=cfg_disabled)
    assert res_l1["status"] == "error"
    assert res_l1["error"]["code"] == "ABLESCI_NOT_ENABLED"
    assert r_valid.submitted == 0

    # Enable Layer 1
    _, cfg_enabled = update_ablesci_config(config_path=cfg_path, enabled=True, accept_terms=True)

    # Gate 2: Queue not yet approved -> blocks execution
    res_l2 = ablesci.execute_queue(queue_path, outdir=str(tmp_path / "out2"), runner=r_valid, config=cfg_enabled)
    assert res_l2["status"] == "error"
    assert res_l2["error"]["code"] == "APPROVAL_REQUIRED"
    assert r_valid.submitted == 0

    # Approve queue (Layer 2)
    ap = ablesci.approve_queue(queue_path, approved_by="tester", note="approved for unit test")
    assert ap["status"] == "ok"

    # Both layers satisfied + valid PDF -> downloads, verifies, and allows accept
    res_ok = ablesci.execute_queue(
        queue_path,
        outdir=str(tmp_path / "out3"),
        runner=r_valid,
        accept=True,
        config=cfg_enabled,
    )
    assert res_ok["status"] == "ok"
    assert r_valid.submitted == 1
    assert r_valid.accepted_ids == ["A001"]
    assert res_ok["records"][0]["validated"] is True
    assert res_ok["records"][0]["accepted"] is True

    # Invalid/truncated PDF MUST NOT be accepted
    q2 = ablesci.create_queue(
        [{"doi": "10.1038/s41586-025-00002-2", "title": "Broken Payload Paper"}],
        outdir=str(tmp_path / "q2"),
    )["queue_path"]
    ablesci.approve_queue(q2, approved_by="tester")
    r_bad = FakeBatchRunner(b"<html>not a pdf</html>")
    res_bad = ablesci.execute_queue(
        q2,
        outdir=str(tmp_path / "out_bad"),
        runner=r_bad,
        accept=True,
        config=cfg_enabled,
    )
    assert res_bad["records"][0]["validated"] is False
    assert r_bad.accepted_ids == []

    # Status check includes both layers cleanly
    st = ablesci.queue_status(queue_path, config=cfg_enabled)
    assert st["status"] == "ok"
    assert st["layer1_ablesci_enabled"] is True
    assert st["layer2_approval"]["status"] == "approved"


def test_downloader_cascade_urllib_fallback_and_validation(tmp_path: Path, monkeypatch) -> None:
    pdf_bytes = _make_valid_pdf_bytes("Cascading Downloader Test Paper")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path == "/paper.pdf":
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Length", str(len(pdf_bytes)))
                self.end_headers()
                self.wfile.write(pdf_bytes)
            else:
                self.send_error(HTTPStatus.NOT_FOUND)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # Force fallback past cloudget and aria2c so stdlib urllib streaming path is tested end-to-end
        monkeypatch.setattr(downloader, "find_cloudget", lambda: None)
        monkeypatch.setattr(downloader, "find_aria2c", lambda: None)
        dest = tmp_path / "downloaded.pdf"
        res = downloader.download_file(
            f"http://127.0.0.1:{port}/paper.pdf",
            str(dest),
            prefer_cloudget=True,
            prefer_aria2c=True,
            allow_http=True,
        )
        assert res["ok"] is True
        assert res["via"] == "urllib"
        assert res["size_bytes"] == len(pdf_bytes)

        chk = downloader.validate_pdf(str(dest), expected_title="Cascading Downloader Test Paper")
        assert chk["valid"] is True
        assert chk["pages"] == 1
        assert chk["title_match"] is True

        # Truncated file fails validation
        bad = tmp_path / "trunc.pdf"
        bad.write_bytes(b"%PDF-1.7\ntruncated without eof")
        assert downloader.validate_pdf(str(bad))["valid"] is False
    finally:
        server.shutdown()
        server.server_close()
