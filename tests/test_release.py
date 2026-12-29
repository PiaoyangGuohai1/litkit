"""Exercise the installed command surface with no site packages or user settings."""
import json
import os
import subprocess
import sys
import urllib.request
from email.message import Message
from pathlib import Path

import pytest

import litkit


def invoke(tmp_path, *arguments, messages=()):
    program = """
import runpy, sys
sys.path.insert(0, sys.argv.pop(1))
runpy.run_module('litkit', run_name='__main__')
"""
    return subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", program,
         str(Path(litkit.__file__).resolve().parents[1]), *arguments],
        input="".join(json.dumps(row) + "\n" for row in messages),
        env={"HOME": str(tmp_path)}, cwd=tmp_path, text=True,
        capture_output=True, check=True, timeout=10,
    ).stdout


def test_same_command_handles_shelf_and_project_library(tmp_path):
    info = json.loads(invoke(tmp_path, "describe", "--json"))
    assert info["build_id"] == f"litkit-{litkit.__version__}"
    assert {"ingest", "shelf", "lib.harvest.refresh", "mcp.search"} <= set(info["capabilities"])
    assert "pdf" in info["missing"]
    assert "ingest" in invoke(tmp_path, "ingest", "--help")
    assert "shelf" in invoke(tmp_path, "shelf", "--help")
    assert "migrate" in invoke(tmp_path, "lib", "--help")
    assert "zenodo" in invoke(tmp_path, "supplement-discover", "--help")
    assert not list(tmp_path.iterdir())


def test_legacy_library_and_package_imports_share_state(tmp_path, monkeypatch):
    from litkit import access
    from litkit.fetch import access as nested_access
    from litkit.fetch.lib import paths
    from litkit.fetch.lib.files import pdir
    from litkit.lib import catalog, files

    assert access is nested_access
    monkeypatch.chdir(tmp_path)
    old_root = catalog.LIT
    try:
        paths.configure(tmp_path)
        assert catalog.CATALOG == tmp_path / "catalog.tsv"
        assert pdir("paper") == files.pdir("paper") == tmp_path / "papers/paper"
    finally:
        paths.configure(old_root)
    # The shared launcher can run with neither site packages nor a source checkout on sys.path.
    (tmp_path / "litkit.py").write_text("raise RuntimeError('unrelated local file')")
    reply = files._lit_cli("supplement-discover", "--id", "invalid")
    assert reply["error"]["code"] == "INVALID_ARGUMENT"


def test_search_transport_accepts_explicit_config(tmp_path, monkeypatch):
    from litkit.config import load_config
    from litkit.search import http

    cfg = load_config(home=tmp_path, env={
        "OPENALEX_API_KEY": "fixture", "NCBI_EMAIL": "example@example.org",
        "LITKIT_PROXY": "http://127.0.0.1:12345", "LITKIT_TIMEOUT": "8",
    })
    assert http.openalex_params(config=cfg)["api_key"] == "fixture"
    assert http.ncbi_params({}, config=cfg)["email"] == "example@example.org"

    class Response:
        status = 200
        headers = Message()

        def read(self):
            return b"ok"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    calls = []

    class Opener:
        def open(self, request, timeout):
            calls.append((request.get_header("Accept"), timeout))
            return Response()

    def build(*handlers):
        assert handlers[0].proxies["https"] == cfg.network.proxy
        return Opener()

    monkeypatch.setattr(urllib.request, "build_opener", build)
    assert http.http_get("https://example.org", config=cfg) == (200, "ok", None)
    assert http.http_get_bytes("https://example.org", config=cfg, accept="text/plain")[1] == b"ok"
    assert calls == [("*/*", 8), ("text/plain", cfg.network.download_timeout_seconds)]


@pytest.mark.parametrize("command", ["to-md", "mcp"])
def test_pdf_stdout_contains_only_machine_output(tmp_path, command):
    import pymupdf

    paper = tmp_path / "paper.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((50, 80), "A local PDF for the literature tools")
        doc.save(paper)

    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "litkit_to_md", "arguments": {"path": str(paper)}}}
    args = ["mcp"] if command == "mcp" else ["to-md", str(paper), "--json"]
    process = subprocess.run(
        [sys.executable, "-B", "-m", "litkit", *args],
        input=json.dumps(request) + "\n", text=True, capture_output=True, check=True, timeout=15,
        cwd=Path(litkit.__file__).resolve().parents[1],
        env={"HOME": str(tmp_path), "PATH": os.defpath, "PYMUPDF_SUGGEST_LAYOUT_ANALYZER": "1"},
    )
    response = json.loads(process.stdout)
    if command == "mcp":
        assert not response["result"]["isError"]
        response = json.loads(response["result"]["content"][0]["text"])
    assert response["status"] == "ok" and response["pages"] == 1


@pytest.mark.parametrize("profile, count, first", [
    ("full", 7, "litkit_search"),
    ("legacy", 12, "literature_search"),
    ("search", 1, "litkit_search"),
])
def test_one_mcp_with_explicit_scope(tmp_path, profile, count, first):
    calls = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
         "params": {"name": "literature_fetch", "arguments": {"ids": []}}},
    ]
    flags = [] if profile == "full" else ["--profile", profile]
    lines = invoke(tmp_path, "mcp", *flags, messages=calls).splitlines()
    init, listed, call = map(json.loads, lines)
    assert init["result"]["serverInfo"]["version"] == litkit.__version__
    names = [tool["name"] for tool in listed["result"]["tools"]]
    assert len(set(names)) == count and names[0] == first
    if profile == "search":
        assert call["error"]["code"] == -32602
    else:
        payload = json.loads(call["result"]["content"][0]["text"])
        assert call["result"]["isError"] and payload["error"]["code"] == "INVALID_ARGUMENT"
    assert not list(tmp_path.iterdir())
