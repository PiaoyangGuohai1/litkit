"""HTTP and metadata helpers shared with the file-loadable client."""

from ..config import load_config as load_config
from ..client import (
    DOI_RE, DOWNLOAD_TIMEOUT, EPMC_XML, EUTILS, MAX_FETCH, MAX_PAGE_SIZE, OPENALEX,
    OPENALEX_CONTENT, OPENALEX_WORK_RE, PMC_AWS, PMCID_RE, PMID_RE, USER_AGENT,
    _append_manifest as append_manifest,
    _download_pdf as download_pdf_bytes,
    _eutils as eutils_get,
    _http_get as http_get,
    _http_get_bytes as http_get_bytes,
    _id_hint as id_hint,
    _ncbi_params as ncbi_params,
    _normalize_pmcid as normalize_pmcid,
    _oa_params as openalex_params,
    _pdf_complete as pdf_complete,
    _pmcid_numeric as pmcid_numeric,
    _redact as redact_url,
    _resolve_outdir as resolve_outdir,
    _result as make_result,
    _utc_now as utc_now,
    clean_doi, make_error, proxy_handlers, summarize_http_error,
)

CROSSREF = "https://api.crossref.org/works"
