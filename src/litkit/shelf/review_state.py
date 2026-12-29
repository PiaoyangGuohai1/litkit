"""Read and update embedded annotations without changing the surrounding reader."""

from __future__ import annotations

import json
import re
from typing import Any

_META_SCRIPT_RE = re.compile(
    r'(<script\s+id="(?:litkit|docrev)-meta"\s+type="application/json">)([\s\S]*?)(</script>)',
    re.I,
)
_ANN_SCRIPT_RE = re.compile(
    r'(<script\s+id="(?:litkit|docrev)-annotations"\s+type="application/json">)([\s\S]*?)(</script>)',
    re.I,
)
_TOC_SCRIPT_RE = re.compile(
    r'(<script\s+id="(?:litkit|docrev)-toc"\s+type="application/json">)([\s\S]*?)(</script>)',
    re.I,
)
_UI_MARK_RE = re.compile(r'<meta\s+name="(?:litkit|docrev)-ui"\s+content="([^"]*)"', re.I)
_ROWS_MARKED_RE = re.compile(r"<!--(?:litkit|docrev):rows-->\n?([\s\S]*?)\n?<!--/(?:litkit|docrev):rows-->")


def _safe_json_for_script(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2).replace("</", "<\\/")


def is_review_html(text: str) -> bool:
    try:
        extract_review_html_state(text, strict=True)
    except ValueError:
        return False
    return True


def extract_review_html_state(html_text: str, *, strict: bool = False) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if strict:
        metadata = list(_META_SCRIPT_RE.finditer(html_text))
        annotations = list(_ANN_SCRIPT_RE.finditer(html_text))
        if len(metadata) != 1 or len(annotations) != 1:
            raise ValueError("Expected one paper and one annotation list")
        if ("litkit-meta" in metadata[0][1].lower()) != ("litkit-annotations" in annotations[0][1].lower()):
            raise ValueError("Mismatched paper and annotation tags")
        meta = json.loads(metadata[0][2])
        rows = json.loads(annotations[0][2])
        if not isinstance(meta, dict) or not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError("Invalid paper metadata or annotations")
        return meta, rows

    meta: dict[str, Any] = {}
    anns: list[dict[str, Any]] = []
    mm = _META_SCRIPT_RE.search(html_text)
    if mm:
        try:
            parsed = json.loads(mm.group(2))
            if isinstance(parsed, dict):
                meta = parsed
        except json.JSONDecodeError:
            meta = {}
    am = _ANN_SCRIPT_RE.search(html_text)
    if am:
        try:
            parsed = json.loads(am.group(2))
            if isinstance(parsed, list):
                anns = [x for x in parsed if isinstance(x, dict)]
        except json.JSONDecodeError:
            anns = []
    return meta, anns


def update_review_html_annotations(
    html_text: str,
    annotations: list[dict[str, Any]],
    *,
    ai_conversation_id: str | None = None,
) -> str:
    meta, _ = extract_review_html_state(html_text, strict=True)
    payload = _safe_json_for_script(annotations)
    out = _ANN_SCRIPT_RE.sub(lambda m: f"{m.group(1)}\n{payload}\n{m.group(3)}", html_text, count=1)
    if ai_conversation_id and meta.get("ai_conversation_id") != ai_conversation_id:
        meta["ai_conversation_id"] = ai_conversation_id
        meta_payload = _safe_json_for_script(meta)
        out = _META_SCRIPT_RE.sub(lambda m: f"{m.group(1)}\n{meta_payload}\n{m.group(3)}", out, count=1)
    return out
