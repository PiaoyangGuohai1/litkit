"""Compatibility and permission boundaries of the search-only CLI and MCP entry points."""
import io
import json
import sys

import pytest

from litkit import client
from litkit.cli import main
from litkit.mcp_server import handle_rpc_request, serve_mcp_stdio
from litkit.search import http, openalex, pubmed


def rpc(method, **params):
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}


@pytest.mark.parametrize(("command", "source", "module", "function"), [
    ("search", "pubmed", pubmed, "search"),
    ("openalex-search", "openalex", openalex, "openalex_search"),
])
def test_query_entrypoints(command, source, module, function, monkeypatch, capsys):
    query = 'β cell "marker"\n[Title]'
    result = {"status": "ok", "records": [{"title": "b"}, {"title": "a"}], "pagination": {"total": 20}}
    calls = []

    def search(term, *, page_size):
        calls.append((term, page_size))
        return result

    monkeypatch.setattr(module, function, search)
    body = {"query": query, "limit": 2}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(body)))
    for args in [[query, "--max", "2"], ["--query", query, "--page-size", "2"], ["--json-stdin"]]:
        assert main([command, *args]) == 0
        assert json.loads(capsys.readouterr().out) == result
    req = rpc("tools/call", name="litkit_search", arguments={"source": source, **body})
    response = handle_rpc_request(req, profile="search")["result"]
    assert not response["isError"] and json.loads(response["content"][0]["text"]) == result
    assert calls == [(query, 2)] * 4


@pytest.mark.parametrize("body", [
    "not-json", "null", "[]", "{}", '{"query": " "}', '{"query":1}', '{"query":"x","limit":true}',
    '{"query":"x","limit":0}', '{"query":"x","limit":51}', '{"query":"x","outdir":"private-marker"}',
    '{"query":"x","source":"openalex"}', json.dumps({"query": "x" * 513}),
])
def test_query_rejects_invalid_stdin_before_http(body, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO(body))
    monkeypatch.setattr(client, "_http_get", lambda *a, **kw: pytest.fail("unexpected HTTP"))
    assert main(["search", "--json-stdin"]) == 2
    out = capsys.readouterr()
    assert json.loads(out.out)["error"]["code"] == "INVALID_ARGUMENT"
    assert "private-marker" not in out.out + out.err


def test_search_profile_stdio(monkeypatch):
    monkeypatch.setattr(client, "_http_get", lambda *a, **kw: pytest.fail("unexpected HTTP"))
    monkeypatch.setattr(pubmed, "search", lambda *a, **kw: {"status": "empty", "records": []})
    for protocol in ["2024-11-05", "2025-11-25"]:
        messages = [
            rpc("initialize", protocolVersion=protocol),
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            rpc("tools/list"),
            rpc("tools/call", name="litkit_search", arguments={"query": "test"}),
            rpc("tools/call", name="litkit_fetch", arguments={"ids": ["PMID1"]}),
            rpc("tools/call", name="litkit_search", arguments={"query": "test", "source": "cite"}),
            rpc("tools/call", name="litkit_search", arguments={"query": "test", "limit": True}),
            rpc("tools/call", name="litkit_search", arguments={"query": "test", "download": True}),
            rpc("tools/call", name="litkit_search", arguments=[]),
            rpc("tools/call", name="litkit_search"),
            rpc("ping"),
        ]
        output = io.BytesIO()
        requests = io.BytesIO(b"".join(json.dumps(m).encode() + b"\n" for m in messages))
        assert serve_mcp_stdio(requests, output, profile="search") == 0
        replies = [json.loads(line) for line in output.getvalue().splitlines()]
        assert replies[0]["result"]["protocolVersion"] == protocol
        tool, = replies[1]["result"]["tools"]
        assert tool["name"] == "litkit_search"
        assert tool["inputSchema"]["properties"]["source"]["enum"] == ["pubmed", "openalex"]
        assert replies[2]["result"]["isError"] is False
        assert len(replies) == len(messages) - 1
        assert all(r["error"]["code"] == -32602 for r in replies[3:-1])
        assert replies[-1]["result"] == {}


def test_failed_lookup_cannot_echo_private_details(monkeypatch, capsys):
    monkeypatch.setattr(client, "_http_get", lambda *a, **kw: (503, "", "HTTP 503: private-marker"))
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"query":"test"}'))
    assert main(["search", "--json-stdin"]) == 1
    result = capsys.readouterr()
    assert "private-marker" not in result.out + result.err
    assert json.loads(result.out)["error"] == {"code": "HTTP_ERROR", "message": "HTTP 503"}
    req = rpc("tools/call", name="litkit_search", arguments={"query": "test"})
    response = handle_rpc_request(req, profile="search")["result"]
    assert response["isError"] and "private-marker" not in json.dumps(response)


@pytest.mark.parametrize(("command", "response"), [
    ("search", {"error": "upstream changed"}),
    ("search", {"esearchresult": {"count": "3", "idlist": "bad"}}),
    ("openalex-search", {"error": "upstream changed"}),
    ("openalex-search", {"results": ["bad"]}),
])
def test_malformed_response_is_not_an_empty_page(command, response, monkeypatch, capsys):
    monkeypatch.setattr(client, "_http_get", lambda *a, **kw: (200, json.dumps(response), None))
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"query":"test"}'))
    assert main([command, "--json-stdin"]) == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "INVALID_RESPONSE"


def test_private_exception_and_oversize_input_are_contained(monkeypatch, capsys):
    def malformed(*args, **kwargs):
        raise ValueError("private-marker")

    monkeypatch.setattr(pubmed, "search", malformed)
    request = rpc("tools/call", name="litkit_search", arguments={"query": "test"})
    response = handle_rpc_request(request, profile="search")
    assert "private-marker" not in json.dumps(response)
    assert response["result"]["isError"]
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"query":"test"}' + ' ' * 8200 + '[]'))
    assert main(["search", "--json-stdin"]) == 2
    assert "private-marker" not in capsys.readouterr().out


def test_legacy_ids_flags_and_export_formats(monkeypatch, capsys):
    def record(ids, **kwargs):
        return {"status": "ok", "ids": ids, "options": kwargs, "content": kwargs.get("fmt")}

    monkeypatch.setattr(pubmed, "fetch", record)
    monkeypatch.setattr("litkit.search.discover.export", record)
    monkeypatch.setattr("litkit.search.discover.cite", record)
    assert main(["fetch", "--id", "101", "102", "--id", "103", "--download-pdf", "--outdir", "papers"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["ids"] == ["101", "102", "103"] and data["options"]["download_pdf"]
    assert main(["export", "--id", "101"]) == 0
    assert json.loads(capsys.readouterr().out)["content"] == "ris"
    assert main(["export", "101"]) == 0
    assert capsys.readouterr().out.strip() == "bibtex"
    assert main(["cite", "--id", "101", "--kind", "citedby"]) == 0
    assert json.loads(capsys.readouterr().out)["options"]["kind"] == "citedby"
    with pytest.raises(SystemExit):
        main(["fetch", "A", "--id", "B"])


def test_legacy_discovery_arguments(monkeypatch, capsys):
    def record(query, **kwargs):
        return {"status": "ok", "query": query, "options": kwargs}

    monkeypatch.setattr("litkit.search.discover.europepmc_search", record)
    monkeypatch.setattr("litkit.search.discover.collect", record)
    assert main(["europepmc-search", "--query", "one two", "--page-size", "2"]) == 0
    assert json.loads(capsys.readouterr().out)["options"]["page_size"] == 2
    assert main(["collect", "--query", "one two", "--source", "openalex", "--max-fulltext", "1"]) == 0
    opts = json.loads(capsys.readouterr().out)["options"]
    assert opts["sources"] == ["openalex"] and opts["max_fulltext"] == 1
