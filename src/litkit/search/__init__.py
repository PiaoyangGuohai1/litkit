"""Stage 1: Multi-source literature search, citation graphs, iCite, Unpaywall, BibTeX/RIS export, and Zotero manifest collection."""

from __future__ import annotations

import sys

from .. import discover
from ..discover import (
    COLLECT_SOURCES,
    cite,
    collect,
    europepmc_search,
    export,
    icite,
    latex_escape,
    manifest_markdown,
    semantic_scholar_search,
    to_bibtex,
    to_ris,
    unpaywall,
)
from .openalex import oa_fetch, openalex_search
from .pubmed import fetch, search

__all__ = [
    "COLLECT_SOURCES",
    "cite",
    "collect",
    "europepmc_search",
    "export",
    "fetch",
    "icite",
    "latex_escape",
    "manifest_markdown",
    "oa_fetch",
    "openalex_search",
    "search",
    "semantic_scholar_search",
    "to_bibtex",
    "to_ris",
    "unpaywall",
]

sys.modules[f"{__name__}.discover"] = discover
