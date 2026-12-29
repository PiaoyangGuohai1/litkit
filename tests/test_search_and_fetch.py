"""Offline mocked tests for Stage 1 (search/export/collect) and Stage 2 (fetch/supplements/lib)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from litkit import client
from litkit.cli import main
from litkit.fetch import access, epmc_supplements, supplements
from litkit.fetch.lib import catalog as lib_catalog
from litkit.fetch.lib import cli as lib_cli
from litkit.search import discover, http, openalex, pubmed


def test_existing_harvest_refresh_and_categories(tmp_path, monkeypatch, capsys):
    from litkit.fetch.lib import openalex as library

    command = ["lib", "--lib", str(tmp_path)]
    assert main([*command, "init"]) == 0
    (tmp_path / "search/queries.tsv").write_text(
        "qid\tdomain\ttopic\tpriority\tsort\tn\tfrom_year\tanchor\tquery\n"
        "weekly\tcustom\tevaluation\tA\trecent\t20\t2026\ttest\ttest\n",
        encoding="utf-8",
    )
    calls = []

    def get(url, **kwargs):
        calls.append(url)
        if len(calls) == 2:
            return 429, "", "request with api_key=private-marker was rate limited"
        return 200, json.dumps({"meta": {"count": 1}, "results": [
            {"id": "https://openalex.org/W123", "display_name": "Example evaluation"},
        ]}), None

    monkeypatch.setattr(http, "http_get", get)
    monkeypatch.setattr(http, "openalex_params", lambda: {"api_key": "private-marker"})
    monkeypatch.setattr(library.time, "sleep", lambda _: None)
    harvest = [*command, "harvest"]
    assert main(harvest) == main(harvest) == 0
    assert len(calls) == 1 and "sort=publication_date%3Adesc" in calls[0]
    cache, = library.CACHE.glob("*.json")
    old = cache.read_bytes()
    assert main([*harvest, "--refresh"]) == 1
    assert len(calls) == 2 and cache.read_bytes() == old
    assert main(harvest) == 0 and len(calls) == 2
    assert main([*harvest, "--refresh"]) == 0 and len(calls) == 3
    assert main([*command, "render"]) == 0
    index = (tmp_path / "INDEX.md").read_text()
    assert "| custom | 1 |" in index and index.count("Example evaluation") == 1
    log = (tmp_path / "search/search_log.tsv").read_text()
    assert "error:" in log and "private-marker" not in log + capsys.readouterr().out


def test_distinct_build_identity(tmp_path, monkeypatch, capsys):
    import litkit

    monkeypatch.setenv("HOME", str(tmp_path))
    assert main(["describe", "--json"]) == 0
    info = json.loads(capsys.readouterr().out)
    assert info["package"] == "litkit" and info["version"] == litkit.__version__ != "0.1.0"
    assert info["build_id"] and info["build_id"] != info["version"]
    assert "lib.harvest.refresh" in info["capabilities"]
    assert str(tmp_path) not in json.dumps(info)
    assert main(["doctor", "--json"]) == 0
    doctor = json.loads(capsys.readouterr().out)
    assert all(doctor[key] == info[key] for key in ("package", "version", "build_id", "capabilities", "missing"))
    assert ("pdf" in info["missing"]) != doctor["checks"]["pdf_extras"]["ready"]


def test_top_level_lib_help_and_directory_precedence(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("LITKIT_LIB", raising=False)
    with pytest.raises(SystemExit) as help_exit:
        main(["lib", "--help"])
    assert help_exit.value.code == 0
    help_text = capsys.readouterr().out
    assert "--lib" in help_text and "harvest" in help_text and "stats" in help_text

    assert main(["lib", "init"]) == 0
    assert (tmp_path / "literature/catalog.tsv").is_file()
    monkeypatch.setenv("LITKIT_LIB", "env-lib")
    assert main(["lib", "init"]) == 0
    assert (tmp_path / "env-lib/catalog.tsv").is_file()
    explicit = ["lib", "--lib", "explicit lib"]
    assert main([*explicit, "init"]) == 0
    catalog = tmp_path / "explicit lib/catalog.tsv"
    assert catalog.is_file()
    lib_catalog.write([{"key": "demo", "domain": "example", "priority": "A", "year": "2024"}], catalog)
    assert main([*explicit, "stats"]) == 0
    assert "| example | 1 |" in capsys.readouterr().out
    assert main(["lib", "stats"]) == 0
    assert "| example |" not in capsys.readouterr().out


def test_pmc_summary_uses_article_doi_instead_of_peer_review() -> None:
    xml = """<article><front><article-meta>
        <article-id pub-id-type="doi">10.1000/paper</article-id>
        </article-meta></front><sub-article article-type="peer-review"><front-stub>
        <article-id pub-id-type="doi">10.1000/paper.r004</article-id>
        </front-stub></sub-article></article>"""
    assert pubmed.parse_jats_summary(xml)["doi"] == "10.1000/paper"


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

    monkeypatch.setattr(client, "_http_get", fake_http_get)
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

    monkeypatch.setattr(client, "_http_get", fake_http_get)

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

    monkeypatch.setattr(client, "_http_get", fake_http_get)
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


def test_http_error_summary_strips_cloudflare_html() -> None:
    cf_html = (
        "<!DOCTYPE html><html lang='en-US'><head><title>Just a moment...</title>"
        "</head><body>Enable JavaScript and cookies to continue</body></html>"
    )
    assert http.summarize_http_error(403, "Forbidden", cf_html) == "HTTP 403 (bot/Cloudflare challenge)"
    paywall_html = "<html><head><title>Sign in</title></head><body>Please sign in or purchase access</body></html>"
    assert http.summarize_http_error(401, "Unauthorized", paywall_html) == "HTTP 401 (login/paywall)"
    plain = http.summarize_http_error(404, "Not Found", '{"error": "missing"}')
    assert plain == 'HTTP 404: {"error": "missing"}'
    assert "<!doctype" not in http.summarize_http_error(502, "Bad Gateway", "<!DOCTYPE html><html><head><title>502 Gateway</title></head></html>").lower()


def test_supplements_springer_static_content_and_zenodo_concept_doi(monkeypatch) -> None:
    nature_html = (
        '<html><head>'
        '<meta name="citation_doi" content="10.1038/s41586-021-03819-2">'
        '<meta name="citation_pdf_url" content="https://www.nature.com/articles/s41586-021-03819-2.pdf">'
        '</head><body>'
        '<a href="https://static-content.springer.com/esm/art%3A10.1038%2Fs41586-021-03819-2/MediaObjects/41586_2021_3819_MOESM1_ESM.pdf">Supplementary Information</a>'
        '<a href="https://static-content.springer.com/esm/art%3A10.1038%2Fs41586-021-03819-2/MediaObjects/41586_2021_3819_MOESM3_ESM.mp4">Supplementary Video 1</a>'
        '<a href="https://doi.org/10.5281/zenodo.3509134">Zenodo Archive</a>'
        '</body></html>'
    ).encode("utf-8")
    zenodo_payload = json.dumps(
        {
            "doi": "10.5281/zenodo.24692789",
            "conceptdoi": "10.5281/zenodo.3509134",
            "metadata": {"title": "Example Dataset"},
            "files": [
                {
                    "key": "dataset/table.h5ad",
                    "size": 1234,
                    "links": {"self": "https://zenodo.org/api/records/24692789/files/dataset/table.h5ad/content"},
                }
            ],
        }
    ).encode("utf-8")

    def fake_get(url: str, limit: int = supplements.MAX_BYTES, *, validator=None) -> tuple[bytes, str]:
        if url == "https://www.nature.com/articles/s41586-021-03819-2":
            return nature_html, "text/html"
        if url == "https://zenodo.org/api/records/3509134":
            return zenodo_payload, "application/json"
        raise AssertionError(f"Unexpected supplements URL: {url}")

    monkeypatch.setattr(supplements, "_get", fake_get)
    res = supplements.discover_supplements("10.1038/s41586-021-03819-2")
    assert res["status"] == "ok"
    assert res["error"] is None
    urls = [r["source_url"] for r in res["records"]]
    assert any("static-content.springer.com" in u and "MOESM1_ESM.pdf" in u for u in urls)
    assert any("static-content.springer.com" in u and "MOESM3_ESM.mp4" in u for u in urls)
    assert any("zenodo.org/api/records/24692789/files/dataset/table.h5ad/content" in u for u in urls)

    # Direct concept DOI lookup also succeeds
    zres = supplements.discover_supplements("10.5281/zenodo.3509134")
    assert zres["status"] == "ok"
    assert zres["records"][0]["resource_doi"] == "10.5281/zenodo.24692789"

    # Scientific media/data suffixes pass validation when non-empty and non-HTML
    supplements._validate(b"\x00\x00\x00\x18ftypmp42", "video.mp4", "video/mp4")
    supplements._validate(b"\x89HDF\r\n\x1a\n", "data.h5ad", "application/octet-stream")


def test_access_and_openalex_prioritize_pmc_s3_and_propagate_pmcid(monkeypatch) -> None:
    def fake_http_get(url: str, timeout=None, **kwargs) -> tuple[int, str, str | None]:
        if "api.crossref.org" in url:
            return 200, json.dumps({"message": {"title": ["BioLLM"], "link": []}}), None
        if "api.openalex.org/works/doi:" in url:
            return (
                200,
                json.dumps(
                    {
                        "id": "https://openalex.org/W999",
                        "title": "BioLLM",
                        "ids": {
                            "doi": "https://doi.org/10.1016/j.patter.2025.101326",
                            "pmid": "https://pubmed.ncbi.nlm.nih.gov/40000001",
                            "pmcid": "https://pmc.ncbi.nlm.nih.gov/articles/PMC12345678",
                        },
                        "open_access": {"is_oa": True, "oa_status": "gold"},
                        "best_oa_location": {"pdf_url": "https://www.biorxiv.org/example.full.pdf"},
                        "locations": [],
                    }
                ),
                None,
            )
        if "pmc-oa-opendata.s3.amazonaws.com" in url:
            return (
                200,
                "<ListBucketResult><Contents><Key>PMC12345678.1/PMC12345678.1.pdf</Key></Contents></ListBucketResult>",
                None,
            )
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(client, "_http_get", fake_http_get)

    oaf = openalex.oa_fetch(["10.1016/j.patter.2025.101326"], download_pdf=False)
    assert oaf["records"][0]["pmcid"] == "PMC12345678"
    assert openalex.extract_pmcid({"ids": {"pmcid": "https://pmc.ncbi.nlm.nih.gov/articles/PMC12345678/"}}) == "PMC12345678"

    acc = access.discover_access(["10.1016/j.patter.2025.101326"])
    assert acc["status"] == "ok"
    rec = acc["records"][0]
    assert rec["pmcid"] == "PMC12345678"
    assert rec["candidate_urls"][0] == "https://pmc-oa-opendata.s3.amazonaws.com/PMC12345678.1/PMC12345678.1.pdf"


def test_pipeline_doi_xml_first_and_cli_flags(tmp_path: Path, monkeypatch) -> None:
    from litkit import cli
    from litkit.fetch import batch_pipeline

    parser = cli.build_parser()
    parsed = parser.parse_args(
        [
            "pipeline",
            "10.1038/s41586-021-03819-2",
            "--outdir",
            str(tmp_path),
            "--download-supplements",
            "--authorization-ref",
            "audit-001",
            "--timeout",
            "240",
            "--no-cloudget",
        ]
    )
    assert parsed.authorization_ref == "audit-001"
    assert parsed.timeout == 240.0
    assert parsed.no_cloudget is True

    parsed_epmc = parser.parse_args(
        [
            "epmc-supplement",
            "PMC1234567",
            "--outdir",
            str(tmp_path),
            "--download",
            "--authorization-ref",
            "audit-002",
            "--timeout",
            "300",
            "--use-cloudget",
        ]
    )
    assert parsed_epmc.timeout == 300.0
    assert parsed_epmc.use_cloudget is True

    xml_file = tmp_path / "xml" / "PMC8371605.xml"
    xml_file.parent.mkdir(parents=True, exist_ok=True)
    xml_file.write_text("<article><body>" + ("x" * 300) + "</body></article>", encoding="utf-8")

    monkeypatch.setattr(
        openalex,
        "resolve_work_ids",
        lambda dois: {
            "10.1038/s41586-021-03819-2": {
                "doi": "10.1038/s41586-021-03819-2",
                "pmid": "34265844",
                "pmcid": "PMC8371605",
                "title": "AlphaFold",
                "year": 2021,
            }
        },
    )
    monkeypatch.setattr(
        pubmed,
        "fetch",
        lambda ids, outdir=None, download_pdf=False: {
            "status": "ok",
            "records": [
                {
                    "pmid": "34265844",
                    "pmcid": "PMC8371605",
                    "doi": "10.1038/s41586-021-03819-2",
                    "title": "AlphaFold",
                    "has_body": True,
                    "via": "pmc_s3",
                    "xml_path": str(xml_file),
                }
            ],
        },
    )
    monkeypatch.setattr(
        supplements,
        "discover_supplements",
        lambda doi, outdir=None, download=False, use_cloudget=False: {
            "status": "error",
            "records": [],
            "error": {"code": "MATERIALS_INCOMPLETE", "message": "mocked supplement failure"},
        },
    )

    entries = batch_pipeline.parse_pipeline_inputs(["10.1038/s41586-021-03819-2"])
    res = batch_pipeline.run_pipeline(
        entries,
        outdir=str(tmp_path),
        xml_first=True,
        always_pdf=False,
        with_supplements=True,
        download_supplements=True,
    )
    assert res["counts"]["xml"] == 1
    assert res["records"][0]["fulltext_via"] == "xml:pmc_s3"
    assert res["records"][0]["supplement_status"] == "error"
    assert any("mocked supplement failure" in e for e in res["records"][0]["errors"])


def test_library_export_and_attachment_budget(tmp_path, monkeypatch, capsys):
    from litkit.fetch.lib import files

    library = tmp_path / "custom"
    command = ["lib", "--lib", str(library)]
    assert main([*command, "init"]) == 0
    capsys.readouterr()
    row = {"key": "demo", "domain": "cs", "year": "2024", "priority": "A", "xml": "y", "doi": "10.5281/zenodo.123"}
    lib_catalog.write([row], library / "catalog.tsv")
    assert main([*command, "worklist"]) == 0
    assert Path(json.loads(capsys.readouterr().out)["file"]) == library / "manual_download.tsv"
    assert main([*command, "render"]) == 0
    index = (library / "INDEX.md").read_text()
    assert "| cs | 1 | 0 | 0 | 0 | 1 | 0 |" in index and "| xml |" in index
    capsys.readouterr()
    size = files.SUPP_MAX_BYTES + 1

    def discover(*args, **kwargs):
        assert "--download" not in args
        return {"status": "ok", "records": [{"expected_bytes": size, "size_bytes": None}]}

    monkeypatch.setattr(files, "_lit_cli", discover)
    assert main([*command, "supp", "demo", "--download"]) == 0
    assert json.loads(capsys.readouterr().out) == {"too_large_pick_files": 1}
    assert str(size) in (library / "supplements.tsv").read_text()


def test_public_transport_masks_query_credentials():
    url = "https://example.org?a=1&Token=fixture&API_KEY=fixture"
    assert http.redact_url(url) == "https://example.org?a=1&Token=***&API_KEY=***"
