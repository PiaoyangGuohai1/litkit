"""Offline mocked tests for Stage 1 (search/export/collect) and Stage 2 (fetch/supplements/lib)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from litkit.fetch import access, epmc_supplements, supplements
from litkit.fetch.lib import catalog as lib_catalog
from litkit.fetch.lib import cli as lib_cli
from litkit.search import discover, http, openalex, pubmed


def test_pubmed_search_and_export(monkeypatch) -> None:
    def fake_http_get(url: str, timeout=None, **kwargs) -> tuple[int, str, str | None]:
        if "esearch.fcgi" in url:
            return 200, json.dumps({"esearchresult": {"count": "1", "idlist": ["12345678"]}}), None
        if "elink.fcgi" in url:
            return (
                200,
                json.dumps({"linksets": [{"ids": ["12345678"], "linksetdbs": [{"linkname": "pubmed_pmc", "links": ["9999999"]}]}]}),
                None,
            )
        if "efetch.fcgi" in url:
            return (
                200,
                "<PubmedArticleSet><PubmedArticle><MedlineCitation><PMID>12345678</PMID>"
                "<Article><Abstract><AbstractText>Optimal transport maps cellular states.</AbstractText></Abstract></Article>"
                "</MedlineCitation></PubmedArticle></PubmedArticleSet>",
                None,
            )
        if "esummary.fcgi" in url:
            return (
                200,
                json.dumps(
                    {
                        "result": {
                            "12345678": {
                                "title": "Optimal Transport for Single-Cell Trajectories.",
                                "source": "Nature Methods",
                                "pubdate": "2025 Jan",
                                "authors": [{"name": "Smith A"}, {"name": "Doe B"}],
                                "articleids": [
                                    {"idtype": "doi", "value": "10.1038/s41592-025-00001-x"},
                                    {"idtype": "pmc", "value": "PMC9999999"},
                                ],
                            }
                        }
                    }
                ),
                None,
            )
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(http, "http_get", fake_http_get)
    res = pubmed.search("optimal transport", page_size=5)
    assert res["status"] == "ok"
    assert len(res["records"]) == 1
    assert res["records"][0]["pmid"] == "12345678"
    assert res["records"][0]["pmcid"] == "PMC9999999"

    bib = discover.export(["12345678"], fmt="bibtex")
    assert bib["status"] == "ok"
    assert "@article{" in bib["content"]
    assert "Optimal Transport" in bib["content"]

    ris = discover.export(["12345678"], fmt="ris")
    assert ris["status"] == "ok"
    assert "TY  - JOUR" in ris["content"]
    assert "ER  -" in ris["content"]


def test_openalex_europepmc_s2_cite_icite_unpaywall(monkeypatch) -> None:
    def fake_http_get(url: str, timeout=None, **kwargs) -> tuple[int, str, str | None]:
        if "api.openalex.org/works" in url:
            payload = {
                "meta": {"count": 1},
                "results": [
                    {
                        "id": "https://openalex.org/W12345",
                        "display_name": "Flow Matching Inverse Design",
                        "publication_year": 2026,
                        "cited_by_count": 42,
                        "ids": {"doi": "https://doi.org/10.1101/2026.01.01.000001"},
                        "authorships": [{"author": {"display_name": "Jane Roe"}}],
                        "primary_location": {"source": {"display_name": "bioRxiv"}},
                        "open_access": {"is_oa": True, "oa_url": "https://example.org/paper.pdf"},
                        "abstract_inverted_index": {"Flow": [0], "matching": [1], "works.": [2]},
                    }
                ],
            }
            return 200, json.dumps(payload), None
        if "ebi.ac.uk/europepmc" in url:
            payload = {
                "hitCount": 1,
                "resultList": {
                    "result": [
                        {
                            "pmid": "22222222",
                            "pmcid": "PMC2222222",
                            "doi": "10.1000/epmc",
                            "title": "Europe PMC Sample",
                            "authorString": "Kim C.",
                            "journalTitle": "Cell",
                            "pubYear": "2024",
                            "isOpenAccess": "Y",
                            "inPMC": "Y",
                            "citedByCount": 7,
                        }
                    ]
                },
            }
            return 200, json.dumps(payload), None
        if "semanticscholar.org" in url:
            payload = {
                "total": 1,
                "data": [
                    {
                        "paperId": "s2-1",
                        "title": "Semantic Scholar Sample",
                        "year": 2025,
                        "venue": "ICML",
                        "citationCount": 12,
                        "authors": [{"name": "Lee D"}],
                        "externalIds": {"DOI": "10.1000/s2"},
                        "openAccessPdf": {"url": "https://example.org/s2.pdf"},
                    }
                ],
            }
            return 200, json.dumps(payload), None
        if "elink.fcgi" in url:
            return 200, json.dumps({"linksets": [{"linksetdbs": [{"linkname": "pubmed_pubmed_refs", "links": ["11111111"]}]}]}), None
        if "esummary.fcgi" in url:
            return (
                200,
                json.dumps(
                    {
                        "result": {
                            "11111111": {
                                "title": "Referenced Paper",
                                "source": "Science",
                                "pubdate": "2023",
                                "authors": [],
                                "articleids": [],
                            }
                        }
                    }
                ),
                None,
            )
        if "icite.od.nih.gov" in url:
            return (
                200,
                json.dumps(
                    {"data": [{"pmid": 12345678, "relative_citation_ratio": 2.5, "citation_count": 30, "year": 2024, "title": "iCite Test"}]}
                ),
                None,
            )
        if "api.unpaywall.org" in url:
            return (
                200,
                json.dumps(
                    {"doi": "10.1000/oa", "is_oa": True, "oa_status": "gold", "best_oa_location": {"url_for_pdf": "https://example.org/oa.pdf"}}
                ),
                None,
            )
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(http, "http_get", fake_http_get)

    assert openalex.openalex_search("flow matching")["records"][0]["identifiers"]["openalex_id"] == "W12345"
    assert discover.europepmc_search("sample")["records"][0]["identifiers"]["pmcid"] == "PMC2222222"
    assert discover.semantic_scholar_search("sample")["records"][0]["title"] == "Semantic Scholar Sample"
    cite_rec = discover.cite("12345678", kind="refs")["records"][0]
    assert (cite_rec.get("pmid") or cite_rec.get("identifiers", {}).get("pmid")) == "11111111"
    assert discover.icite(["12345678"])["records"][0]["relative_citation_ratio"] == 2.5

    # Unpaywall cleanly skips when UNPAYWALL_EMAIL is unset
    monkeypatch.delenv("UNPAYWALL_EMAIL", raising=False)
    monkeypatch.setenv("LITKIT_CONFIG", "/nonexistent/litkit/config.toml")
    skipped = discover.unpaywall(["10.1000/oa"])
    assert skipped["status"] in {"skipped", "error"}
    assert skipped["error"] is not None

    # Unpaywall queries when email is set
    monkeypatch.setenv("UNPAYWALL_EMAIL", "researcher@example.edu")
    upw = discover.unpaywall(["10.1000/oa"])
    assert upw["status"] == "ok"
    assert upw["records"][0]["is_oa"] is True


def test_access_supplements_and_lib_workflow(tmp_path: Path, monkeypatch) -> None:
    def fake_http_get(url: str, timeout=None, **kwargs) -> tuple[int, str, str | None]:
        if "api.crossref.org" in url:
            return (
                200,
                json.dumps({"message": {"title": ["Crossref Paper"], "URL": "https://publisher.example/article", "link": []}}),
                None,
            )
        if "api.openalex.org" in url:
            return (
                200,
                json.dumps(
                    {
                        "display_name": "Crossref Paper",
                        "primary_location": {"landing_page_url": "https://publisher.example/article"},
                        "best_oa_location": {"pdf_url": "https://oa.example/paper.pdf"},
                        "locations": [],
                    }
                ),
                None,
            )
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(http, "http_get", fake_http_get)
    acc = access.discover_access(["10.1000/example"])
    assert acc["status"] == "ok"
    assert "https://oa.example/paper.pdf" in acc["records"][0]["candidate_urls"]

    # Supplements unsupported DOI cleanly reports empty/unsupported
    sres = supplements.discover_supplements("10.9999/unknown")
    assert sres["status"] in {"ok", "error"}

    # EPMC supplement dry metadata audit (no download)
    def fake_epmc_http(url: str, limit: int, timeout: float = 120.0) -> dict[str, Any]:
        payload = {
            "hitCount": 1,
            "resultList": {
                "result": [
                    {
                        "pmcid": "PMC1234567",
                        "title": "Supplement Test",
                        "hasSuppl": "Y",
                    }
                ]
            },
        }
        return {
            "status": 200,
            "content_type": "application/json",
            "declared_bytes": 120,
            "body": json.dumps(payload).encode("utf-8"),
            "final_url": url,
            "read_error": None,
            "transport": "mock",
        }

    monkeypatch.setattr(epmc_supplements, "_http", fake_epmc_http)
    eres = epmc_supplements.epmc_supplement("PMC1234567", outdir=str(tmp_path / "epmc"), download=False)
    assert eres["status"] == "ok"
    assert eres["records"][0]["pmcid"] == "PMC1234567"

    # `litkit lib` init -> catalog write/merge -> sync -> render -> stats
    lib_dir = tmp_path / "project_lit"
    assert lib_cli.main(["--lib", str(lib_dir), "init"]) == 0
    assert (lib_dir / "catalog.tsv").is_file()

    monkeypatch.setenv("LITKIT_LIB", str(lib_dir))
    r1 = {c: "" for c in lib_catalog.COLUMNS}
    r1.update(
        {
            "key": "Smith_2025_Flow_NatMeth",
            "priority": "A",
            "domain": "methods",
            "year": "2025",
            "first_author": "Smith",
            "venue": "Nat. Methods",
            "title": "Flow Matching Trajectory Inference",
            "doi": "10.1038/s41592-025-00001-x",
        }
    )
    lib_catalog.write([r1], lib_dir / "catalog.tsv")
    loaded = lib_catalog.read(lib_dir / "catalog.tsv")
    assert len(loaded) == 1
    assert loaded[0]["key"] == "Smith_2025_Flow_NatMeth"

    assert lib_cli.main(["--lib", str(lib_dir), "sync"]) == 0
    assert lib_cli.main(["--lib", str(lib_dir), "render"]) == 0
    assert (lib_dir / "INDEX.md").is_file()
    assert "Flow Matching Trajectory Inference" in (lib_dir / "INDEX.md").read_text(encoding="utf-8")
    assert lib_cli.main(["--lib", str(lib_dir), "stats"]) == 0
