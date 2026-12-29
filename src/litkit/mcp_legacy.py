"""Argument adapters for clients registered with the original literature_* names."""

from __future__ import annotations

from typing import Any

from . import access, discover
from .search import openalex, pubmed

TOOLS = [
    {
        "name": "literature_search",
        "description": (
            "Search PubMed. Returns PMID, title, short abstract, DOI, PMCID if any. "
            "oa_xml_candidate true means a PMC record exists, not that body XML is open. "
            "One page, max 50. Does not download PDF."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "PubMed query, e.g. Nodamura virus",
                },
                "page_size": {
                    "type": "integer",
                    "default": 10,
                    "minimum": 1,
                    "maximum": 50,
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "literature_fetch",
        "description": (
            "Fetch open-access JATS/XML for 1–5 PMID or PMCID. "
            "Tries NCBI PMC efetch, then Europe PMC fullTextXML. "
            "Returns abstract, section titles, a short body preview; not the full XML. "
            "Writes XML to LITERATURE_OUTDIR or outdir. "
            "Set download_pdf true to write an available PMC Open Access PDF to outdir. "
            "Publisher-locked XML or unavailable PDF is reported per record, not as a tool crash."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "maxItems": 5,
                    "description": "PMID or PMCID, e.g. 15163762 or PMC416532",
                },
                "outdir": {
                    "type": "string",
                    "description": "Directory to write XML and, when requested, PDF files.",
                },
                "download_pdf": {
                    "type": "boolean",
                    "default": False,
                    "description": "Download an available PMC Open Access PDF to outdir.",
                },
            },
            "required": ["ids"],
        },
    },
    {
        "name": "literature_oa_fetch",
        "description": (
            "OpenAlex second channel for 1–5 DOI or PMID. Returns OA status and "
            "downloadable PDF locations; set download_pdf true to write an OA PDF "
            "to outdir. Does not parse PDF. Unreachable locations are reported "
            "per record (download_failed), not as a tool crash. "
            "Use when PMC XML is publisher-locked."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "maxItems": 5,
                    "description": "DOI or PMID, e.g. 10.1128/JVI.03032-13 or 15163762",
                },
                "outdir": {
                    "type": "string",
                    "description": "Directory to write OA PDF files.",
                },
                "download_pdf": {
                    "type": "boolean",
                    "default": False,
                    "description": "Download an available OA PDF to outdir.",
                },
            },
            "required": ["ids"],
        },
    },
    {
        "name": "literature_openalex_search",
        "description": (
            "Search OpenAlex works by keyword. Returns title, identifiers "
            "(openalex_id, doi, pmid), year, journal, type, OA flags, a short snippet, "
            "and pdf_url for display only. One page, max 50. "
            "Order is OpenAlex relevance; do not rank against local or PubMed hits. "
            "Does not download PDF or write a manifest."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "OpenAlex search query, e.g. Nodamura virus",
                },
                "page_size": {
                    "type": "integer",
                    "default": 10,
                    "minimum": 1,
                    "maximum": 50,
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "literature_access_discover",
        "description": "Discover article-level public landing pages and PDF candidates for 1–5 DOI or PMID identifiers. Uses Crossref links and OpenAlex locations only; optional downloads require outdir and accept only validated %PDF files. Publisher pages are not equivalent to a downloadable PDF; no login, CAPTCHA, Cloudflare, or access-control bypass.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ids": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 5},
                "outdir": {"type": "string"},
                "download_pdf": {"type": "boolean", "default": False},
                "sources": {"type": "array", "items": {"type": "string", "enum": ["crossref", "openalex"]}},
            },
            "required": ["ids"],
        },
    },
]


def _ids(args: dict[str, Any], key: str = "ids") -> list[str]:
    v = args.get(key)
    return [v] if isinstance(v, str) else list(v or [])


def _str(desc: str) -> dict[str, Any]:
    return {"type": "string", "description": desc}


def _int(default: int, maximum: int) -> dict[str, Any]:
    return {"type": "integer", "default": default, "minimum": 1, "maximum": maximum}


def _ids_schema(desc: str) -> dict[str, Any]:
    return {"type": "array", "items": {"type": "string"}, "description": desc}


# Read-only metadata queries.
DISCOVER_TOOLS: dict[str, tuple[str, dict[str, Any], list[str], Any]] = {
    "literature_europepmc_search": (
        "Search Europe PMC. Returns title, PMID, PMCID, DOI, year, journal, isOpenAccess, hasPDF. No download.",
        {"query": _str("Europe PMC query"), "page_size": _int(10, 50)}, ["query"],
        lambda a: discover.europepmc_search(a.get("query"), page_size=int(a.get("page_size") or 10))),
    "literature_semantic_scholar_search": (
        "Search Semantic Scholar papers. Often rate-limited (429) from this network; returns RATE_LIMITED then.",
        {"query": _str("search query"), "page_size": _int(10, 50)}, ["query"],
        lambda a: discover.semantic_scholar_search(a.get("query"), page_size=int(a.get("page_size") or 10))),
    "literature_cite": (
        "PubMed links for one PMID: kind=refs (its references), citedby (papers citing it), similar. Returns PMIDs + titles.",
        {"pmid": _str("PMID"), "kind": {"type": "string", "enum": ["refs", "citedby", "similar"], "default": "refs"},
         "limit": _int(20, 200)}, ["pmid"],
        lambda a: discover.cite(a.get("pmid"), kind=a.get("kind") or "refs", limit=int(a.get("limit") or 20))),
    "literature_icite": (
        "NIH iCite metrics for PMIDs: relative citation ratio, citation count, NIH percentile, year.",
        {"pmids": _ids_schema("PMIDs")}, ["pmids"],
        lambda a: discover.icite(_ids(a, "pmids"))),
    "literature_unpaywall": (
        "Unpaywall OA locations for DOIs (needs UNPAYWALL_EMAIL in the server's environment). No download.",
        {"dois": _ids_schema("DOIs")}, ["dois"],
        lambda a: discover.unpaywall(_ids(a, "dois"))),
    "literature_export": (
        "Citation export for PMIDs or DOIs as RIS or BibTeX text.",
        {"ids": _ids_schema("PMIDs or DOIs"), "format": {"type": "string", "enum": ["ris", "bibtex"], "default": "ris"}},
        ["ids"],
        lambda a: discover.export(_ids(a), fmt=a.get("format") or "ris")),
    "literature_collect": (
        "Multi-source search (PubMed + OpenAlex + Europe PMC), dedupe, top N, PDF link status for the first "
        "max_fulltext; returns a Zotero import manifest (litkit.zotero-manifest.v1). Never writes to Zotero.",
        {"query": _str("search query"), "limit": _int(10, 100), "max_fulltext": _int(10, 100),
         "year_from": {"type": "integer"}, "year_to": {"type": "integer"}}, ["query"],
        lambda a: discover.collect(a.get("query"), limit=int(a.get("limit") or 10),
                                    max_fulltext=int(a.get("max_fulltext") or 10),
                                    year_from=a.get("year_from"), year_to=a.get("year_to"))),
}
TOOLS += [{"name": n, "description": d, "inputSchema": {"type": "object", "properties": props, "required": req}}
          for n, (d, props, req, _fn) in DISCOVER_TOOLS.items()]


NAMES = frozenset(tool["name"] for tool in TOOLS)


def call(name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name in DISCOVER_TOOLS:
        return DISCOVER_TOOLS[name][3](args)
    if name in {"literature_search", "literature_openalex_search"}:
        lookup = pubmed.search if name == "literature_search" else openalex.openalex_search
        return lookup(args.get("query"), page_size=int(args.get("page_size") or 10))
    kwargs = {"outdir": args.get("outdir"), "download_pdf": args.get("download_pdf", False)}
    if not isinstance(kwargs["download_pdf"], bool):
        raise ValueError("download_pdf must be a boolean")
    if name == "literature_access_discover":
        return access.discover_access(_ids(args), sources=args.get("sources"), **kwargs)
    if name == "literature_fetch":
        return pubmed.fetch(_ids(args), **kwargs)
    if name == "literature_oa_fetch":
        return openalex.oa_fetch(_ids(args), **kwargs)
    raise ValueError("Unknown literature tool")
