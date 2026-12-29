"""Stage 2: Multi-channel full-text & supplement fetching, cascading downloader, project library (`lib`), and two-layer Ablesci fallback."""

from __future__ import annotations

import sys

from .. import ablesci, access, downloader, epmc_supplements, supplements
from ..search.openalex import oa_fetch
from ..search.pubmed import fetch
from ..ablesci import (
    AblesciRunner,
    AgentBrowserRunner,
    CommandRunner,
    CookieRunner,
    UnconfiguredRunner,
    accept_queue,
    approve_queue,
    auth_status,
    collect_uploaded,
    create_queue,
    execute_queue,
    is_preprint_doi,
    load_queue,
    normalize_doi,
    parse_queue_input,
    queue_status,
    select_runner,
)
from ..access import discover_access
from .batch_pipeline import parse_pipeline_inputs, run_pipeline
from ..downloader import download_file, find_aria2c, find_cloudget, validate_pdf
from ..epmc_supplements import epmc_supplement
from ..supplements import discover_supplements

__all__ = [
    "AblesciRunner",
    "AgentBrowserRunner",
    "CommandRunner",
    "CookieRunner",
    "UnconfiguredRunner",
    "accept_queue",
    "approve_queue",
    "auth_status",
    "collect_uploaded",
    "create_queue",
    "discover_access",
    "discover_supplements",
    "download_file",
    "epmc_supplement",
    "execute_queue",
    "fetch",
    "find_aria2c",
    "find_cloudget",
    "is_preprint_doi",
    "load_queue",
    "normalize_doi",
    "oa_fetch",
    "parse_pipeline_inputs",
    "parse_queue_input",
    "queue_status",
    "run_pipeline",
    "select_runner",
    "validate_pdf",
]

# Preserve module identity for programs using the former nested import paths.
for module in (ablesci, access, downloader, epmc_supplements, supplements):
    sys.modules[f"{__name__}.{module.__name__.split('.')[-1]}"] = module
