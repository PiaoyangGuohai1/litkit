"""Context-aware streaming AI interpretation bridge backed by `litkit.llm`."""

from __future__ import annotations

from typing import Any, Iterator

from ..config import LitkitConfig, load_config
from ..llm import llm_status, stream_chat_completion

_SYSTEM_PROMPT = """You are a rigorous academic paper reading assistant inside a local scholarly reader.
Answer the user's question directly and concisely, grounded in the provided excerpt, equation, or figure context.
- Preserve exact mathematical notation ($...$ / $$...$$), variable names, and key terminology.
- Distinguish clearly between what is stated in the paper excerpt and broader methodological critique.
- Reply in the same language as the user's question (Chinese or English)."""


def ai_status(config: LitkitConfig | None = None) -> dict[str, Any]:
    """Return non-secret status of the configured LLM backend."""
    return llm_status(config)


def build_interpretation_messages(
    *,
    question: str,
    meta: dict[str, Any],
    anchor: dict[str, Any] | None = None,
    existing_annotations: list[dict[str, Any]] | None = None,
) -> list[dict[str, str]]:
    """Build grounded system + user messages for inline text/figure Q&A."""
    anchor = anchor or {}
    title = str(meta.get("title") or "Untitled document").strip()
    parts = [f"Document title: {title}"]

    block_idx = anchor.get("block_index")
    page = anchor.get("page")
    if block_idx is not None:
        loc = f"Block b{block_idx}" + (f", page {page}" if page else "")
        parts.append(f"Anchor location: {loc}")

    quote = str(anchor.get("quote") or "").strip()
    if quote:
        parts.append(f"Selected excerpt:\n> {quote[:1600]}")

    rect = anchor.get("rect")
    if isinstance(rect, dict):
        parts.append(
            f"Figure region: x={float(rect.get('x', 0)):.1%}, y={float(rect.get('y', 0)):.1%}, "
            f"w={float(rect.get('w', 1)):.1%}, h={float(rect.get('h', 1)):.1%}"
        )

    block_en = str(anchor.get("block_en") or "").strip()
    if block_en:
        parts.append(f"Surrounding English context:\n{block_en[:3200]}")

    block_zh = str(anchor.get("block_zh") or "").strip()
    if block_zh:
        parts.append(f"Surrounding Chinese translation:\n{block_zh[:3200]}")

    if existing_annotations:
        notes_preview: list[str] = []
        for ann in existing_annotations[-6:]:
            note_txt = str(ann.get("note") or "").strip()
            if note_txt:
                notes_preview.append(f"- [b{ann.get('block_index', 0)}] {note_txt[:220]}")
        if notes_preview:
            parts.append("Recent reader notes:\n" + "\n".join(notes_preview))

    parts.append(f"Reader question:\n{question.strip()}")
    return [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": "\n\n".join(parts)},
    ]


def stream_ai_interpretation(
    *,
    question: str,
    meta: dict[str, Any],
    anchor: dict[str, Any] | None = None,
    existing_annotations: list[dict[str, Any]] | None = None,
    config: LitkitConfig | None = None,
    model: str | None = None,
) -> Iterator[dict[str, Any]]:
    """Stream SSE-friendly interpretation events from `litkit.llm`."""
    cfg = config or load_config()
    messages = build_interpretation_messages(
        question=question,
        meta=meta,
        anchor=anchor,
        existing_annotations=existing_annotations,
    )
    yield from stream_chat_completion(messages, config=cfg, model=model or None)
