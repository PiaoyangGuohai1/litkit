"""定位文献库根目录，并把各模块的路径常量指过去。"""

from __future__ import annotations

import os
from pathlib import Path

from . import catalog, files, harvest, openalex

MARKER = "catalog.tsv"


def find(explicit: str | None = None) -> Path:
    """--lib > $LITKIT_LIB > 从当前目录往上找含 catalog.tsv 的目录（或其下的 literature/）。找不到就用 ./literature。"""
    if explicit:
        return Path(explicit).expanduser().resolve()
    if env := os.environ.get("LITKIT_LIB"):
        return Path(env).expanduser().resolve()
    here = Path.cwd().resolve()
    for d in (here, *here.parents):
        if (d / MARKER).exists():
            return d
        if (d / "literature" / MARKER).exists():
            return d / "literature"
    return here / "literature"


def configure(lit: Path) -> Path:
    catalog.LIT, catalog.CATALOG = lit, lit / "catalog.tsv"
    harvest.SEARCH = lit / "search"
    harvest.ABSTRACTS = lit / "abstracts.jsonl"
    harvest.LOG = harvest.SEARCH / "search_log.tsv"
    harvest.UNRESOLVED = harvest.SEARCH / "unresolved.tsv"
    openalex.CACHE = lit / "cache" / "openalex"
    files.LIT, files.PAPERS = lit, lit / "papers"
    files.RESOURCES = lit / "resources.tsv"
    files.MANUAL = lit / "manual_download.tsv"
    files.SUPP_INDEX = lit / "supplements.tsv"
    return lit
