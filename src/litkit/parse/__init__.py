"""Stage 3: PDF & JATS XML parsing to clean Markdown and interactive bilingual HTML.

JATS XML parsing (`xml-to-md`) is pure Python stdlib.
PDF parsing (`to-md`, `to-html`) uses optional `[pdf]` extras (`pymupdf`, `pillow`).
"""

from __future__ import annotations

from typing import Any


class MissingPdfDependencyError(RuntimeError):
    """Raised when a PDF-only command is invoked without `[pdf]` extras installed."""


def require_pymupdf() -> Any:
    """Import and return `pymupdf`, or raise an actionable install error."""
    try:
        import pymupdf  # type: ignore[import-not-found]
    except ImportError as exc:
        raise MissingPdfDependencyError(
            "PyMuPDF is required for PDF parsing. Install PDF extras: "
            'uv tool install "litkit[pdf] @ git+https://github.com/PiaoyangGuohai1/litkit"'
        ) from exc
    return pymupdf


from .jats_to_md import convert_file as convert_xml_file  # noqa: E402
from .jats_to_md import convert_xml_text  # noqa: E402
from .pdf_to_html import (  # noqa: E402
    build_and_ingest_paper_html,
    build_paper_html,
    extract_paper_figures,
    extract_pdf_biblio_info,
)
from .pdf_to_md import convert_pdf_to_md  # noqa: E402

__all__ = [
    "MissingPdfDependencyError",
    "build_and_ingest_paper_html",
    "build_paper_html",
    "convert_pdf_to_md",
    "convert_xml_file",
    "convert_xml_text",
    "extract_paper_figures",
    "extract_pdf_biblio_info",
    "require_pymupdf",
]
