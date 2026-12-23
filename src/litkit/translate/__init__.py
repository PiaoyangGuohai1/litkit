"""Stage 4: Block-level incremental bilingual EN<->ZH translation with SQLite caching."""

from __future__ import annotations

from .blocks import Block, needs_translation, parse_blocks, slugify
from .cache import TranslationCache
from .translator import (
    SyncResult,
    TranslateStats,
    block_hash,
    has_cjk,
    resolve_md_pair,
    sha256_text,
    sync_markdown_pair,
    translate_blocks,
    translate_markdown_file,
    translate_surgical,
)

__all__ = [
    "Block",
    "SyncResult",
    "TranslateStats",
    "TranslationCache",
    "block_hash",
    "has_cjk",
    "needs_translation",
    "parse_blocks",
    "resolve_md_pair",
    "sha256_text",
    "slugify",
    "sync_markdown_pair",
    "translate_blocks",
    "translate_markdown_file",
    "translate_surgical",
]
