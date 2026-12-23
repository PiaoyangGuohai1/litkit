"""Self-contained scholarly HTML reader with 3-mode EN/ZH/Side switching, KaTeX math,
Zotero 4-color highlights, cross-column bilingual alignment, figure box annotations,
Word-style aligned margin notes, and OpenAI-compatible streaming AI Q&A.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import mimetypes
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from ..config import LitkitConfig, load_config
from ..translate.blocks import Block as TransBlock
from ..translate.blocks import needs_translation
from ..translate.translator import translate_blocks
from .ai_bridge import ai_status, stream_ai_interpretation
from .markdown_blocks import MarkdownBlock, parse_markdown_blocks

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
_IMG_SRC_RE = re.compile(r'(<img\b[^>]*?\bsrc=")([^"]+)(")', re.I)
_HEADING_TEXT_RE = re.compile(r"^#{1,6}\s+(.*?)(?:\s+#+)?\s*$")
_HEADING_STRIP_RE = re.compile(r"^#{1,6}\s+")
_FENCE_STRIP_RE = re.compile(r"^\s*(?:`{3,}|~{3,})[^\n]*\n?|\n?\s*(?:`{3,}|~{3,})\s*$")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_LATIN_WORD_RE = re.compile(r"[A-Za-z]{2,}")

_CODE_SPAN_RE = re.compile(r"(`+)([^\n]*?)\1")
_DISPLAY_MATH_RE = re.compile(r"\$\$([\s\S]+?)\$\$|\\\[([\s\S]+?)\\\]")
_INLINE_MATH_RE = re.compile(r"(?<!\\)\$(?!\s)([^$\n]+?)(?<!\s)(?<!\\)\$|\\\(([^\n]+?)\\\)")
_MD_IMG_RE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)(?:\s+\"([^\"]*)\")?\)")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)\s]+)(?:\s+\"([^\"]*)\")?\)")
_BOLD_RE = re.compile(r"\*\*([^*]+)\*\*|__([^_]+)__")
_ITALIC_RE = re.compile(r"(?<!\*)\*([^*\n]+)\*(?!\*)")
_STRIKE_RE = re.compile(r"~~([^~\n]+)~~")

READER_UI_VERSION = "litkit-1"
_UI_MARK_RE = re.compile(r'<meta\s+name="(?:litkit|docrev)-ui"\s+content="([^"]*)"', re.I)
_ROWS_MARKED_RE = re.compile(r"<!--(?:litkit|docrev):rows-->\n?([\s\S]*?)\n?<!--/(?:litkit|docrev):rows-->")
_RUNTIME_CLASS_RE = re.compile(r'(<(?:section|div) class=")([^"]*)(")')
_RUNTIME_CLASS_TOKENS = {"hidden", "pulse", "page-start", "drawing"}

_SVG_ATTRS = (
    'viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" '
    'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"'
)
_ICON_FRAME = (
    f'<svg class="ic" {_SVG_ATTRS}><path d="M4.5 8.5v-2a2 2 0 0 1 2-2h2M15.5 4.5h2a2 2 0 0 1 2 2v2'
    'M19.5 15.5v2a2 2 0 0 1-2 2h-2M8.5 19.5h-2a2 2 0 0 1-2-2v-2"/></svg>'
)
_ICON_SPARK = (
    f'<svg class="ic" {_SVG_ATTRS}><path d="M11 4.5l1.55 4.45L17 10.5l-4.45 1.55L11 16.5l-1.55-4.45L5 10.5l4.45-1.55z"/>'
    '<path d="M18 14.5l.7 1.8 1.8.7-1.8.7-.7 1.8-.7-1.8-1.8-.7 1.8-.7z"/></svg>'
)


def _get_katex_head_bundle() -> str:
    """Load local KaTeX if `LITKIT_KATEX_DIR` is provided; otherwise use jsDelivr CDN with raw-LaTeX offline fallback."""
    katex_env = os.environ.get("LITKIT_KATEX_DIR", "").strip()
    if katex_env:
        kdir = Path(katex_env).expanduser()
        css_p = kdir / "katex.min.css"
        js_p = kdir / "katex.min.js"
        if css_p.is_file() and js_p.is_file():
            css = css_p.read_text(encoding="utf-8")
            fonts_dir = kdir / "fonts"

            def replace_font_url(m: re.Match[str]) -> str:
                fname = m.group(1)
                local_f = fonts_dir / fname
                if fname.endswith(".woff2") and local_f.is_file():
                    b64 = base64.b64encode(local_f.read_bytes()).decode("ascii")
                    return f"url(data:font/woff2;base64,{b64})"
                return f"url(https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/fonts/{fname})"

            css = re.sub(r"url\(fonts/([^)]+)\)", replace_font_url, css)
            js = js_p.read_text(encoding="utf-8").replace("</script>", "<\\/script>")
            return f'<style id="katex-inline-css">{css}</style>\n<script id="katex-inline-js">{js}</script>'

    return (
        '<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/katex.min.css">\n'
        '<script src="https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/katex.min.js"></script>'
    )


def _safe_href(url: str) -> str:
    u = url.strip()
    if u.lower().startswith(("javascript:", "vbscript:")):
        return "#"
    return html.escape(u, quote=True)


def render_math_safe_inline(text: str, *, extra_stashes: list[str] | None = None) -> str:
    """Render inline Markdown while protecting code spans, `$$...$$`, and `$...$`."""
    placeholders: list[str] = list(extra_stashes) if extra_stashes is not None else []

    def stash(frag: str) -> str:
        key = f"\x00PH{len(placeholders)}\x00"
        placeholders.append(frag)
        return key

    work = _CODE_SPAN_RE.sub(lambda m: stash(f"<code>{html.escape(m.group(2), quote=False)}</code>"), text)

    def stash_disp_math(m: re.Match[str]) -> str:
        tex = (m.group(1) if m.group(1) is not None else m.group(2)).strip()
        esc_attr = html.escape(tex, quote=True)
        esc_body = html.escape(tex, quote=False)
        return stash(f'<div class="math-tex math-display" data-display="1" data-tex="{esc_attr}">$${esc_body}$$</div>')

    def stash_inline_math(m: re.Match[str]) -> str:
        tex = (m.group(1) if m.group(1) is not None else m.group(2)).strip()
        if re.match(r"^\d[\d,.]*\s+(?:and|or|to|per)\b", tex):
            return m.group(0)
        esc_attr = html.escape(tex, quote=True)
        esc_body = html.escape(tex, quote=False)
        return stash(f'<span class="math-tex math-inline" data-display="0" data-tex="{esc_attr}">${esc_body}$</span>')

    work = _DISPLAY_MATH_RE.sub(stash_disp_math, work)
    work = _INLINE_MATH_RE.sub(stash_inline_math, work)
    work = re.sub(
        r'<img\b[^>]*?\bsrc=["\']([^"\']+)["\'][^>]*/?>',
        lambda m: stash(
            f'<img src="{_safe_href(html.unescape(m.group(1)))}" '
            'style="max-width:100%;height:auto;border-radius:6px;display:block;margin:8px auto;">'
        ),
        work,
        flags=re.I,
    )

    escaped = html.escape(work, quote=False)
    escaped = _MD_IMG_RE.sub(
        lambda m: stash(f'<img src="{_safe_href(html.unescape(m.group(2)))}" alt="{html.escape(m.group(1), quote=True)}">'),
        escaped,
    )
    escaped = _MD_LINK_RE.sub(
        lambda m: stash(f'<a href="{_safe_href(html.unescape(m.group(2)))}" target="_blank" rel="noopener">{m.group(1)}</a>'),
        escaped,
    )
    escaped = _BOLD_RE.sub(lambda m: f"<strong>{m.group(1) or m.group(2)}</strong>", escaped)
    escaped = _STRIKE_RE.sub(lambda m: f"<del>{m.group(1)}</del>", escaped)
    escaped = _ITALIC_RE.sub(lambda m: f"<em>{m.group(1)}</em>", escaped)

    for _ in range(2):
        if "\x00PH" not in escaped:
            break
        for idx, frag in enumerate(placeholders):
            escaped = escaped.replace(f"\x00PH{idx}\x00", frag)
    return escaped


def _render_math_safe_table(raw: str) -> str:
    stashes: list[str] = []

    def put(m: re.Match[str]) -> str:
        k = f"\x00TBL{len(stashes)}\x00"
        stashes.append(m.group(0))
        return k

    protected = _CODE_SPAN_RE.sub(put, raw)
    protected = _INLINE_MATH_RE.sub(put, protected)

    def restore(cell: str) -> str:
        for i, val in enumerate(stashes):
            cell = cell.replace(f"\x00TBL{i}\x00", val)
        return cell

    lines = [ln.strip() for ln in protected.strip().splitlines() if ln.strip()]
    if len(lines) < 2:
        return f"<p>{render_math_safe_inline(raw)}</p>"

    def split_row(line: str) -> list[str]:
        s = line.strip()
        if s.startswith("|"):
            s = s[1:]
        if s.endswith("|"):
            s = s[:-1]
        return [restore(c.strip()) for c in re.split(r"(?<!\\)\|", s)]

    headers = split_row(lines[0])
    body_rows = [split_row(ln) for ln in lines[2:]]
    parts = ['<div class="table-wrap"><table><thead><tr>']
    for h in headers:
        parts.append(f"<th>{render_math_safe_inline(h)}</th>")
    parts.append("</tr></thead><tbody>")
    for row in body_rows:
        parts.append("<tr>")
        for cell in row:
            parts.append(f"<td>{render_math_safe_inline(cell)}</td>")
        parts.append("</tr>")
    parts.append("</tbody></table></div>")
    return "".join(parts)


def _render_math_safe_list(raw: str) -> str:
    lines = raw.splitlines()
    ordered = bool(re.match(r"^\s*\d+[.)]\s+", lines[0]))
    tag = "ol" if ordered else "ul"
    items: list[str] = []
    cur: list[str] = []
    item_re = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.*)$")
    for line in lines:
        m = item_re.match(line)
        if m:
            if cur:
                items.append("\n".join(cur))
            cur = [m.group(1)]
        elif line.strip():
            cur.append(line.strip())
    if cur:
        items.append("\n".join(cur))
    li_html = "".join(f"<li>{render_math_safe_paragraph_inner(it)}</li>" for it in items)
    return f"<{tag}>{li_html}</{tag}>"


def render_math_safe_paragraph_inner(raw: str) -> str:
    stashes: list[str] = []

    def stash_disp(m: re.Match[str]) -> str:
        tex = (m.group(1) if m.group(1) is not None else m.group(2)).strip()
        esc_attr = html.escape(tex, quote=True)
        esc_body = html.escape(tex, quote=False)
        key = f"\x00PH{len(stashes)}\x00"
        stashes.append(f'<div class="math-tex math-display" data-display="1" data-tex="{esc_attr}">$${esc_body}$$</div>')
        return key

    pre = _DISPLAY_MATH_RE.sub(stash_disp, raw.strip())
    rendered_lines = [render_math_safe_inline(ln, extra_stashes=stashes) for ln in pre.splitlines()]
    joined = "<br>".join(rendered_lines)
    joined = re.sub(r'(?:<br>\s*)+(<div class="math-tex math-display")', r"\1", joined)
    joined = re.sub(r"(</div>)(?:\s*<br>)+", r"\1", joined)
    return joined


def render_math_safe_block_html(kind: str, text: str, *, level: int = 0, lang: str = "", anchor: str = "") -> str:
    if kind == "heading":
        lvl = max(1, min(6, level or 2))
        body = _HEADING_STRIP_RE.sub("", text.strip())
        id_attr = f' id="{html.escape(anchor, quote=True)}"' if anchor else ""
        return f"<h{lvl}{id_attr}>{render_math_safe_inline(body)}</h{lvl}>"
    if kind == "code":
        inner = _FENCE_STRIP_RE.sub("", text)
        lang_label = html.escape(lang or "text")
        return f'<div class="code-box"><div class="code-head"><span>{lang_label}</span></div><pre><code>{html.escape(inner)}</code></pre></div>'
    if kind == "math":
        tex = re.sub(r"^\s*\$\$|\$\$\s*$", "", text.strip()).strip()
        esc_attr = html.escape(tex, quote=True)
        esc_body = html.escape(tex, quote=False)
        return f'<div class="math-tex math-display" data-display="1" data-tex="{esc_attr}">$${esc_body}$$</div>'
    if kind == "frontmatter":
        return f'<details class="meta-box"><summary>YAML Metadata</summary><pre><code>{html.escape(text)}</code></pre></details>'
    if kind == "hr":
        return "<hr>"
    if kind == "html":
        if re.search(r'<img\b[^>]*?\bsrc=', text, re.I):
            return f'<div class="md-fig-block">{render_math_safe_inline(text)}</div>'
        plain = re.sub(r"<[^>]+>", " ", text).strip()
        return f'<div class="html-note">{html.escape(plain)}</div>' if plain else ""
    if kind == "table":
        return _render_math_safe_table(text)
    if kind == "blockquote":
        cleaned = "\n".join(re.sub(r"^\s*>\s?", "", ln) for ln in text.splitlines())
        return f"<blockquote>{render_math_safe_paragraph_inner(cleaned)}</blockquote>"
    if kind == "list":
        return _render_math_safe_list(text)
    return f"<p>{render_math_safe_paragraph_inner(text)}</p>"


def render_figure_toolbar_html(label: str, detail: str = "") -> str:
    det = f'<span class="fig-dim">{html.escape(detail)}</span>' if detail else ""
    return (
        '<div class="fig-toolbar">'
        f'<span class="fig-label"><strong>{html.escape(label)}</strong>{det}</span>'
        '<span class="fig-actions">'
        '<button type="button" class="fig-btn fig-draw-btn" onclick="toggleFigDraw(this)" '
        f'title="Drag on figure to draw an annotation box">{_ICON_FRAME}<span class="lbl">Box Note</span></button>'
        '<button type="button" class="fig-btn fig-ai-btn" onclick="askAiWholeFigure(this)" '
        f'title="Ask configured AI assistant about this figure">{_ICON_SPARK}<span class="lbl">Ask AI</span></button>'
        "</span></div>"
    )


@dataclass
class ReviewBlock:
    index: int
    kind: str
    en_html: str
    zh_html: str = ""
    raw: str = ""
    zh_raw: str = ""
    level: int = 0
    anchor: str = ""
    section_title: str = ""
    page: int = 0
    figure_id: str = ""


@dataclass
class ReviewMeta:
    schema: str = "litkit-review-v1"
    paper_id: str = ""
    title: str = "Document Reader"
    subtitle: str = ""
    source_path: str = ""
    source_format: str = "markdown"
    source_sha256: str = ""
    has_bilingual: bool = False
    default_mode: str = "en"
    stats_summary: str = ""
    ai_conversation_id: str = ""
    doc_role: str = ""
    guide_id: str = ""
    generated_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    )


def _safe_json_for_script(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2).replace("</", "<\\/")


def _inline_local_images_in_html(fragment: str, base_dir: Path | None) -> str:
    if not base_dir or "<img" not in fragment:
        return fragment

    def repl(m: re.Match[str]) -> str:
        prefix, src, suffix = m.group(1), html.unescape(m.group(2)), m.group(3)
        if src.startswith(("http://", "https://", "data:", "blob:", "#")):
            return m.group(0)
        cand = (
            (base_dir / src.removeprefix("file://")).resolve()
            if not src.startswith("file://")
            else Path(src.removeprefix("file://"))
        )
        if not cand.is_file() or cand.stat().st_size > 25 * 1024 * 1024:
            return m.group(0)
        mime, _ = mimetypes.guess_type(cand.name)
        mime = mime or "image/png"
        b64 = base64.b64encode(cand.read_bytes()).decode("ascii")
        return f"{prefix}data:{mime};base64,{b64}{suffix}"

    return _IMG_SRC_RE.sub(repl, fragment)


def is_predominantly_chinese(text: str) -> bool:
    cjk = len(_CJK_RE.findall(text))
    latin = len(_LATIN_WORD_RE.findall(text))
    return cjk >= 12 and cjk >= latin * 0.45


def is_review_html(text: str) -> bool:
    return bool(_META_SCRIPT_RE.search(text) and _ANN_SCRIPT_RE.search(text))


def extract_review_html_state(html_text: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    meta: dict[str, Any] = {}
    anns: list[dict[str, Any]] = []
    mm = _META_SCRIPT_RE.search(html_text)
    if mm:
        try:
            meta = json.loads(mm.group(2))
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
    payload = _safe_json_for_script(annotations)
    if not _ANN_SCRIPT_RE.search(html_text):
        raise ValueError("Not a litkit review HTML file (missing annotations script block).")
    out = _ANN_SCRIPT_RE.sub(lambda m: f"{m.group(1)}\n{payload}\n{m.group(3)}", html_text, count=1)
    if ai_conversation_id and _META_SCRIPT_RE.search(out):
        meta, _ = extract_review_html_state(out)
        if meta.get("ai_conversation_id") != ai_conversation_id:
            meta["ai_conversation_id"] = ai_conversation_id
            meta_payload = _safe_json_for_script(meta)
            out = _META_SCRIPT_RE.sub(lambda m: f"{m.group(1)}\n{meta_payload}\n{m.group(3)}", out, count=1)
    return out


def export_review_notes_markdown(meta: dict[str, Any], raw_anns: list[dict[str, Any]]) -> str:
    """Export all highlights, figure boxes, margin comments, and AI Q&A threads to clean Markdown."""
    color_labels = {
        "yellow": "Yellow / Key",
        "green": "Green / Method",
        "red": "Red / Question",
        "blue": "Blue / Idea",
    }
    title = meta.get("title") or "Reading Notes"
    src = meta.get("source_path") or ""
    lines = [f"# {title} — Highlights & Notes", ""]
    if src:
        lines.append(f"- **Source**: `{src}`")
    lines.append(f"- **Total annotations**: {len(raw_anns)}")
    lines.append("")

    for idx, a in enumerate(raw_anns, start=1):
        c_lbl = color_labels.get(str(a.get("color", "yellow")), "Yellow / Key")
        b_idx = a.get("block_index", 0)
        page = a.get("page")
        loc = f"b{b_idx}" + (f" · p.{page}" if page else "")
        lines.append(f"## #{idx} [{c_lbl}] ({loc})")
        quote = str(a.get("quote") or "").strip()
        rect = a.get("rect")
        if rect and isinstance(rect, dict):
            lines.append(
                f"- **Figure box**: `x={float(rect.get('x', 0)):.1%}, y={float(rect.get('y', 0)):.1%}, "
                f"w={float(rect.get('w', 0)):.1%}, h={float(rect.get('h', 0)):.1%}`"
            )
        if quote:
            lines.append(f"> {quote.replace(chr(10), ' ')}")
        peer_quote = str(a.get("peer_quote") or "").strip()
        if peer_quote and peer_quote != quote:
            lines.append(f"> <-> {peer_quote.replace(chr(10), ' ')}")
        note = str(a.get("note") or "").strip()
        if note:
            lines.append("")
            lines.append(note)
        ai_thread = a.get("ai_thread") or []
        if isinstance(ai_thread, list) and ai_thread:
            lines.append("")
            lines.append("### AI Q&A")
            for turn in ai_thread:
                if isinstance(turn, dict):
                    q_t = str(turn.get("q") or "").strip()
                    a_t = str(turn.get("a") or "").strip()
                    if q_t:
                        lines.append(f"- **Q**: {q_t}")
                    if a_t:
                        lines.append(f"- **A**: {a_t}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _translate_md_blocks(
    md_blocks: list[MarkdownBlock],
    *,
    translate_live: bool = False,
    workers: int | None = None,
    model: str | None = None,
    config: LitkitConfig | None = None,
) -> tuple[dict[int, str], str]:
    t_blocks: list[TransBlock] = []
    for b in md_blocks:
        trans = b.kind not in {"frontmatter", "code", "math", "hr", "html"} and needs_translation(b.raw)
        t_blocks.append(
            TransBlock(
                index=b.index,
                kind=b.kind,
                text=b.raw,
                translatable=trans,
                level=b.level,
                lang=b.lang,
                anchor=b.anchor,
            )
        )
    translations, stats = translate_blocks(
        t_blocks,
        config=config,
        model=model,
        workers=workers,
        offline=not translate_live,
    )
    summary = f"{len(md_blocks)} blocks"
    if stats.translatable_blocks:
        summary += f" · {len(translations)}/{stats.translatable_blocks} translated"
    return translations, summary


def build_markdown_review_html(
    md_path: Path,
    *,
    out_path: Path | None = None,
    translate: bool | None = None,
    workers: int | None = None,
    model: str | None = None,
    default_mode: str | None = None,
    config: LitkitConfig | None = None,
) -> Path:
    md_path = md_path.expanduser().resolve()
    raw_md = md_path.read_text(encoding="utf-8")
    sha = hashlib.sha256(raw_md.encode("utf-8")).hexdigest()
    md_blocks = parse_markdown_blocks(raw_md)
    base_dir = md_path.parent

    target_html = (out_path or md_path.with_name(f"{md_path.stem}.review.html")).expanduser().resolve()
    existing_anns: list[dict[str, Any]] = []
    existing_conv_id = ""
    if target_html.is_file():
        try:
            old_meta, existing_anns = extract_review_html_state(target_html.read_text(encoding="utf-8"))
            existing_conv_id = str(old_meta.get("ai_conversation_id") or "")
        except Exception:  # noqa: BLE001
            existing_anns = []

    is_zh_doc = is_predominantly_chinese(raw_md)
    zh_map: dict[int, str] = {}
    stats_summary = f"{len(md_blocks)} blocks"
    if not is_zh_doc and translate is not False:
        zh_map, stats_summary = _translate_md_blocks(
            md_blocks,
            translate_live=bool(translate),
            workers=workers,
            model=model,
            config=config,
        )

    has_bilingual = bool(zh_map)
    if default_mode is None:
        default_mode = "side" if has_bilingual else "en"

    title = md_path.name
    for b in md_blocks:
        if b.kind == "heading" and b.level == 1:
            m = _HEADING_TEXT_RE.match(b.raw.strip())
            if m:
                title = m.group(1).strip()
                break

    r_blocks: list[ReviewBlock] = []
    for b in md_blocks:
        en_h = _inline_local_images_in_html(
            render_math_safe_block_html(b.kind, b.raw, level=b.level, lang=b.lang, anchor=b.anchor),
            base_dir,
        )
        zh_raw = zh_map.get(b.index, "")
        zh_h = (
            _inline_local_images_in_html(
                render_math_safe_block_html(b.kind, zh_raw, level=b.level, lang=b.lang),
                base_dir,
            )
            if zh_raw
            else ""
        )
        r_blocks.append(
            ReviewBlock(
                index=b.index,
                kind=b.kind,
                en_html=en_h,
                zh_html=zh_h,
                raw=b.raw,
                zh_raw=zh_raw,
                level=b.level,
                anchor=b.anchor,
                section_title=b.section_title,
            )
        )

    meta = ReviewMeta(
        title=title,
        subtitle=str(md_path),
        source_path=str(md_path),
        source_format="markdown",
        source_sha256=sha,
        has_bilingual=has_bilingual,
        default_mode=default_mode,
        stats_summary=stats_summary,
        ai_conversation_id=existing_conv_id,
    )
    html_out = render_review_html(r_blocks, meta, annotations=existing_anns)
    target_html.parent.mkdir(parents=True, exist_ok=True)
    target_html.write_text(html_out, encoding="utf-8")
    return target_html


def _mode_buttons_html(has_bilingual: bool, source_format: str) -> str:
    if has_bilingual:
        return (
            '<div class="seg" role="group" aria-label="Reading mode">'
            '<button type="button" data-set-mode="en" onclick="setMode(\'en\')" title="English (key 1)">EN</button>'
            '<button type="button" data-set-mode="zh" onclick="setMode(\'zh\')" title="Chinese (key 2)">ZH</button>'
            '<button type="button" data-set-mode="side" onclick="setMode(\'side\')" title="Side-by-side (key 3)">Side</button>'
            "</div>"
        )
    lbl = "Markdown" if source_format == "markdown" else "Original"
    return f'<span class="seg-solo">{lbl}</span>'


def _fill_review_template(
    meta_dict: dict[str, Any],
    rows_html: str,
    anns: list[dict[str, Any]],
    toc: list[dict[str, Any]],
) -> str:
    has_bi = bool(meta_dict.get("has_bilingual"))
    mode = str(meta_dict.get("default_mode") or "")
    if mode not in {"en", "zh", "side"}:
        mode = "side" if has_bi else "en"
    rendered = _HTML_TEMPLATE.format(
        lang="en",
        mode=mode,
        has_bilingual="true" if has_bi else "false",
        title_escaped=html.escape(str(meta_dict.get("title") or "")),
        subtitle_escaped=html.escape(str(meta_dict.get("subtitle") or "")),
        stats_escaped=html.escape(str(meta_dict.get("stats_summary") or "")),
        mode_buttons_html=_mode_buttons_html(has_bi, str(meta_dict.get("source_format") or "markdown")),
        doc_rows_html=rows_html,
        meta_json=_safe_json_for_script(meta_dict),
        ann_json=_safe_json_for_script(anns),
        toc_json=_safe_json_for_script(toc),
    )
    return rendered.replace("<!--__KATEX_HEAD_BUNDLE__-->", _get_katex_head_bundle(), 1)


def render_review_html(
    blocks: list[ReviewBlock],
    meta: ReviewMeta,
    *,
    annotations: list[dict[str, Any]] | None = None,
) -> str:
    anns = annotations or []
    toc: list[dict[str, Any]] = []
    rows_html: list[str] = []

    for b in blocks:
        if b.kind == "heading":
            en_plain = re.sub(r"<[^>]+>", "", b.en_html).strip()
            zh_plain = re.sub(r"<[^>]+>", "", b.zh_html).strip() if b.zh_html else ""
            toc.append(
                {
                    "anchor": b.anchor or f"blk-{b.index}",
                    "level": max(1, min(4, b.level or 2)),
                    "en": en_plain,
                    "zh": zh_plain or en_plain,
                    "page": b.page,
                }
            )

        page_badge = f'<span class="page-pill" title="PDF page">p.{b.page}</span>' if b.page else ""
        search_text = html.escape(
            (b.raw + " " + (b.zh_raw or re.sub(r"<[^>]+>", " ", b.zh_html))).lower()[:1200],
            quote=True,
        )
        row_id = f'id="{html.escape(b.anchor, quote=True)}"' if b.anchor else f'id="blk-{b.index}"'

        if b.kind == "figure":
            rows_html.append(
                f'<section class="row row-shared row-figure" {row_id} data-idx="{b.index}" data-kind="figure" '
                f'data-page="{b.page}" data-q="{search_text}">'
                f'<div class="blk-gutter"><span class="blk-num">b{b.index}</span>{page_badge}</div>'
                f'<div class="col-fig-wrap">{b.en_html}</div>'
                "</section>"
            )
        elif b.kind in {"frontmatter", "code", "hr", "formula"} or not meta.has_bilingual or not b.zh_html:
            rows_html.append(
                f'<section class="row row-shared" {row_id} data-idx="{b.index}" data-kind="{b.kind}" '
                f'data-page="{b.page}" data-q="{search_text}">'
                f'<div class="blk-gutter"><span class="blk-num">b{b.index}</span>{page_badge}</div>'
                f'<div class="col col-en" data-col="en">{b.en_html}</div>'
                "</section>"
            )
        else:
            rows_html.append(
                f'<section class="row row-pair" {row_id} data-idx="{b.index}" data-kind="{b.kind}" '
                f'data-page="{b.page}" data-q="{search_text}">'
                f'<div class="blk-gutter"><span class="blk-num">b{b.index}</span>{page_badge}</div>'
                f'<div class="col col-en" data-col="en">{b.en_html}</div>'
                f'<div class="col col-zh" data-col="zh">{b.zh_html}</div>'
                "</section>"
            )

    return _fill_review_template(asdict(meta), "\n".join(rows_html), anns, toc)


def _strip_runtime_classes(rows_html: str) -> str:
    def repl(m: re.Match[str]) -> str:
        toks = [t for t in m.group(2).split() if t not in _RUNTIME_CLASS_TOKENS]
        return f"{m.group(1)}{' '.join(toks)}{m.group(3)}"

    return _RUNTIME_CLASS_RE.sub(repl, rows_html)


def _extract_doc_rows_html(html_text: str) -> str | None:
    m = _ROWS_MARKED_RE.search(html_text)
    if m:
        return m.group(1)
    start = html_text.find('id="docBody">')
    if start < 0:
        return None
    start += len('id="docBody">')
    end = html_text.find('<aside class="margin-pane"', start)
    if end < 0:
        return None
    seg = re.sub(r"\s*</div>\s*</article>\s*</main>\s*$", "", html_text[start:end])
    return seg.strip("\n")


def upgrade_review_html_shell(html_text: str) -> str:
    m = _UI_MARK_RE.search(html_text[:6000])
    if m and m.group(1) == READER_UI_VERSION:
        return html_text
    if not is_review_html(html_text):
        return html_text
    rows = _extract_doc_rows_html(html_text)
    if rows is None:
        return html_text
    meta, anns = extract_review_html_state(html_text)
    toc: list[dict[str, Any]] = []
    tm = _TOC_SCRIPT_RE.search(html_text)
    if tm:
        try:
            parsed = json.loads(tm.group(2))
            toc = parsed if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            toc = []
    return _fill_review_template(meta, _strip_runtime_classes(rows), anns, toc)


def ensure_background_review_server(html_path: Path, *, idle_timeout_sec: int = 1800) -> str:
    """Start a lightweight background localhost server for a standalone HTML file."""
    html_path = html_path.expanduser().resolve()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "from pathlib import Path; "
                "from litkit.shelf.review_html import serve_review_html; "
                f"serve_review_html(Path({str(html_path)!r}), port={port}, open_browser=False, "
                f"idle_timeout_sec={idle_timeout_sec}, quiet=True)"
            ),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )
    base_url = f"http://127.0.0.1:{port}"
    page_url = f"{base_url}/{urllib.request.pathname2url(html_path.name)}"
    for _ in range(25):
        time.sleep(0.06)
        try:
            with urllib.request.urlopen(f"{base_url}/api/ping", timeout=0.3) as r:
                if r.status == 200:
                    break
        except Exception:  # noqa: BLE001
            continue
    return page_url


def serve_review_html(
    html_path: Path,
    *,
    port: int = 0,
    open_browser: bool = True,
    idle_timeout_sec: int = 1800,
    quiet: bool = False,
    config: LitkitConfig | None = None,
) -> int:
    html_path = html_path.expanduser().resolve()
    cfg = config or load_config()
    last_activity = [time.time()]
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, data: dict[str, Any]) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            last_activity[0] = time.time()
            path = urllib.request.url2pathname(self.path.split("?", 1)[0])
            if path in {"/", "/index.html", f"/{html_path.name}"}:
                raw = upgrade_review_html_shell(html_path.read_text(encoding="utf-8")).encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)
                return
            if path == "/api/ping":
                st = ai_status(cfg)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "mode": "standalone",
                        "html_path": str(html_path),
                        "ai_available": st["available"],
                        "ai_mode": st["mode"],
                        "ai_model": st["model"],
                    },
                )
                return
            self.send_error(HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            last_activity[0] = time.time()
            path = self.path.split("?", 1)[0]
            length = int(self.headers.get("Content-Length", "0") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")

            if path == "/api/save":
                anns = body.get("annotations")
                if not isinstance(anns, list):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "annotations must be list"})
                    return
                with lock:
                    cur = html_path.read_text(encoding="utf-8")
                    updated = update_review_html_annotations(cur, anns)
                    html_path.write_text(updated, encoding="utf-8")
                self._send_json(HTTPStatus.OK, {"ok": True, "saved": len(anns), "path": str(html_path)})
                return

            if path == "/api/ai-ask":
                question = str(body.get("question") or "").strip()
                if not question:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "question required"})
                    return
                with lock:
                    cur_meta, cur_anns = extract_review_html_state(html_path.read_text(encoding="utf-8"))
                anchor = body.get("anchor") or {}
                model = str(body.get("model") or "").strip() or None

                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    for evt in stream_ai_interpretation(
                        question=question,
                        meta=cur_meta,
                        anchor=anchor,
                        existing_annotations=cur_anns,
                        config=cfg,
                        model=model,
                    ):
                        last_activity[0] = time.time()
                        payload = ("data: " + json.dumps(evt, ensure_ascii=False) + "\n\n").encode("utf-8")
                        self.wfile.write(payload)
                        self.wfile.flush()
                except BrokenPipeError:
                    pass
                return

            self.send_error(HTTPStatus.NOT_FOUND)

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    actual_port = server.server_address[1]
    url = f"http://127.0.0.1:{actual_port}/{urllib.request.pathname2url(html_path.name)}"

    def watchdog() -> None:
        while True:
            time.sleep(15)
            if idle_timeout_sec > 0 and (time.time() - last_activity[0]) > idle_timeout_sec:
                server.shutdown()
                return

    threading.Thread(target=watchdog, daemon=True).start()
    if not quiet:
        print(f"litkit reader ready: {url}")
    if open_browser:
        if sys.platform == "darwin":
            subprocess.run(["open", url], check=False)
        else:
            webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


_HTML_TEMPLATE = r"""<!doctype html>
<html lang="{lang}" data-mode="{mode}" data-bilingual="{has_bilingual}">
<head>
<meta charset="utf-8">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect x='3' y='3' width='26' height='26' rx='7' fill='%231E3A5F'/%3E%3Cpath d='M10 9.5h8.5a3.5 3.5 0 0 1 3.5 3.5v9.5H13.5A3.5 3.5 0 0 1 10 19z' fill='none' stroke='%23F4F2EC' stroke-width='2' stroke-linejoin='round'/%3E%3Cpath d='M14 14h4.5M14 17.5h3' stroke='%23F4F2EC' stroke-width='1.8' stroke-linecap='round'/%3E%3C/svg%3E">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="litkit-ui" content="litkit-1">
<title>{title_escaped} · litkit Reader</title>
<script>
(function () {{
  try {{
    var t = localStorage.getItem('litkit_theme');
    if (!t && window.matchMedia && matchMedia('(prefers-color-scheme: dark)').matches) t = 'dark';
    if (t) document.documentElement.setAttribute('data-theme', t);
  }} catch (e) {{}}
}})();
</script>
<!--__KATEX_HEAD_BUNDLE__-->
<style>
:root {{
  color-scheme: light;
  --canvas: #F4F2EC; --canvas-2: #ECE9E2; --paper: #FCFBF8; --raised: #FFFFFF;
  --line: rgba(28, 25, 23, .09); --line-2: rgba(28, 25, 23, .16);
  --ink: #1C1B19; --ink-2: #57534E; --ink-3: #6F695F; --ink-4: #A39D93; --en-ink: #282623;
  --accent: #1E3A5F; --accent-hover: #162D4B; --accent-ink: #FFFFFF;
  --accent-soft: rgba(30, 58, 95, .075); --accent-line: rgba(30, 58, 95, .34);
  --ok: #3E7B57; --warn: #A4701B; --danger: #B0432F;
  --hover: rgba(28, 25, 23, .05); --press: rgba(28, 25, 23, .085);
  --selection: rgba(30, 58, 95, .17); --ai-wash: rgba(30, 58, 95, .045); --code-bg: #F1EEE7;
  --shadow-1: 0 1px 2px rgba(28, 25, 23, .06);
  --shadow-2: 0 2px 4px rgba(28, 25, 23, .04), 0 12px 28px -12px rgba(28, 25, 23, .24);
  --shadow-3: 0 4px 10px rgba(28, 25, 23, .06), 0 24px 56px -18px rgba(28, 25, 23, .3);
  --sheet-shadow: 0 1px 2px rgba(28, 25, 23, .04), 0 22px 44px -30px rgba(28, 25, 23, .24);
  --hl-yellow: rgba(240, 192, 60, .40);  --dot-yellow: #D4A22A;
  --hl-green:  rgba(116, 174, 108, .32); --dot-green:  #5B9757;
  --hl-red:    rgba(220, 110, 92, .28);  --dot-red:    #C65E4A;
  --hl-blue:   rgba(96, 146, 208, .28);  --dot-blue:   #4A7FBE;
  --hl-mirror: rgba(30, 58, 95, .135);
  --serif: "Source Serif 4", "Iowan Old Style", Georgia, "Noto Serif", "PingFang SC", serif;
  --sans: -apple-system, BlinkMacSystemFont, "PingFang SC", "Segoe UI", Roboto, sans-serif;
  --mono: ui-monospace, "SF Mono", Menlo, Consolas, monospace;
  --ease: cubic-bezier(.2, .8, .2, 1);
  --top-h: 46px; --toc-w: 244px; --margin-w: 316px; --sheet-w: 820px; --sheet-pad: 52px 60px 92px 64px;
}}
html[data-mode="side"] {{ --sheet-w: 1320px; --sheet-pad: 42px 38px 88px 54px; }}
[data-theme="dark"] {{
  color-scheme: dark;
  --canvas: #111214; --canvas-2: #0B0C0E; --paper: #17191C; --raised: #1E2125;
  --line: rgba(230, 227, 220, .085); --line-2: rgba(230, 227, 220, .15);
  --ink: #E6E3DC; --ink-2: #B3AEA4; --ink-3: #8E897F; --ink-4: #5F5B55; --en-ink: #DCD8D0;
  --accent: #A3BEDF; --accent-hover: #BBD0EA; --accent-ink: #0F1720;
  --accent-soft: rgba(163, 190, 223, .11); --accent-line: rgba(163, 190, 223, .4);
  --ok: #82B793; --warn: #D7A64E; --danger: #E28C79;
  --hover: rgba(230, 227, 220, .06); --press: rgba(230, 227, 220, .1);
  --selection: rgba(163, 190, 223, .26); --ai-wash: rgba(163, 190, 223, .06); --code-bg: #121417;
  --sheet-shadow: 0 0 0 1px rgba(230, 227, 220, .05);
  --hl-yellow: rgba(214, 168, 50, .34); --dot-yellow: #D6AE45;
  --hl-green: rgba(110, 168, 104, .30); --dot-green: #79B274;
  --hl-red: rgba(214, 106, 88, .32); --dot-red: #DB7966;
  --hl-blue: rgba(96, 146, 208, .34); --dot-blue: #79A6DB;
  --hl-mirror: rgba(163, 190, 223, .20);
}}
::highlight(hl-yellow) {{ background-color: var(--hl-yellow); color: inherit; }}
::highlight(hl-green)  {{ background-color: var(--hl-green); color: inherit; }}
::highlight(hl-red)    {{ background-color: var(--hl-red); color: inherit; }}
::highlight(hl-blue)   {{ background-color: var(--hl-blue); color: inherit; }}
::highlight(hl-active) {{ text-decoration: underline 2px var(--accent); text-underline-offset: 2px; }}
::highlight(hl-mirror) {{ background-color: var(--hl-mirror); color: inherit; text-decoration: underline 1.5px dashed var(--accent-line); }}
*, *::before, *::after {{ box-sizing: border-box; }}
[hidden] {{ display: none !important; }}
body {{ margin: 0; background: var(--canvas); color: var(--ink); font: 14px/1.6 var(--sans); -webkit-font-smoothing: antialiased; }}
::selection {{ background: var(--selection); }}
button, input, select, textarea {{ font: inherit; color: inherit; }}
.ic {{ width: 16px; height: 16px; flex: none; fill: none; stroke: currentColor; stroke-width: 1.5; stroke-linecap: round; stroke-linejoin: round; }}
.ic-sm {{ width: 14px; height: 14px; }}
.icon-btn {{ display: inline-flex; align-items: center; justify-content: center; gap: 6px; height: 30px; min-width: 30px; padding: 0 7px; border: 0; border-radius: 7px; background: transparent; color: var(--ink-2); font-size: 13px; cursor: pointer; text-decoration: none; }}
.icon-btn:hover {{ background: var(--hover); color: var(--ink); }}
.btn-primary {{ display: inline-flex; align-items: center; gap: 6px; height: 30px; padding: 0 12px; border: 0; border-radius: 7px; background: var(--accent); color: var(--accent-ink); font-size: 13px; font-weight: 500; cursor: pointer; text-decoration: none; }}
.btn-primary:hover {{ background: var(--accent-hover); }}
.btn-text {{ height: 30px; padding: 0 10px; border: 0; border-radius: 7px; background: transparent; color: var(--ink-2); font-size: 13px; cursor: pointer; }}
.btn-text:hover {{ background: var(--hover); color: var(--ink); }}
.topbar {{
  position: sticky; top: 0; z-index: 60; height: var(--top-h);
  display: grid; grid-template-columns: minmax(0, 1fr) auto minmax(0, 1fr); align-items: center; column-gap: 12px;
  padding: 0 10px; border-bottom: 1px solid var(--line);
  background: color-mix(in srgb, var(--canvas) 88%, transparent); backdrop-filter: blur(12px);
}}
.tb-left, .tb-right {{ display: flex; align-items: center; gap: 4px; min-width: 0; }}
.tb-right {{ justify-content: flex-end; }}
.tb-sep {{ width: 1px; height: 18px; margin: 0 4px; background: var(--line-2); }}
.tb-title {{ overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 13px; color: var(--ink-2); }}
.seg {{ display: inline-flex; align-items: center; gap: 2px; padding: 2px; border-radius: 9px; background: var(--canvas-2); box-shadow: inset 0 0 0 1px var(--line); }}
.seg button {{ height: 26px; padding: 0 12px; border: 0; border-radius: 7px; background: transparent; color: var(--ink-2); font-size: 12.5px; cursor: pointer; }}
.seg button.active {{ background: var(--raised); color: var(--ink); font-weight: 600; box-shadow: var(--shadow-1); }}
.seg-solo {{ font-size: 12.5px; color: var(--ink-3); }}
.tb-search {{ position: relative; display: flex; align-items: center; width: 190px; height: 30px; border-radius: 8px; background: var(--hover); }}
.tb-search input {{ width: 100%; height: 100%; padding: 0 32px 0 28px; border: 0; background: transparent; outline: none; font-size: 13px; }}
.tb-search > .ic {{ position: absolute; left: 8px; color: var(--ink-3); pointer-events: none; }}
.tb-search .q-count {{ position: absolute; right: 8px; font-size: 11px; color: var(--ink-3); }}
.save-dot {{ width: 7px; height: 7px; border-radius: 50%; background: var(--ink-4); }}
.save-btn[data-state="saved"] .save-dot {{ background: var(--ok); }}
.save-btn[data-state="saving"] .save-dot, .save-btn[data-state="dirty"] .save-dot {{ background: var(--warn); }}
.save-btn[data-state="error"] .save-dot {{ background: var(--danger); }}
.workspace {{ display: grid; grid-template-columns: var(--toc-w) minmax(0, 1fr) var(--margin-w); align-items: start; min-height: calc(100vh - var(--top-h)); }}
body.hide-toc .workspace {{ grid-template-columns: 0 minmax(0, 1fr) var(--margin-w); }}
body.hide-toc .toc-pane {{ display: none; }}
.toc-pane {{ position: sticky; top: var(--top-h); height: calc(100vh - var(--top-h)); overflow-y: auto; padding: 24px 10px 48px 14px; }}
.pane-label {{ display: flex; justify-content: space-between; padding: 0 8px; margin-bottom: 6px; font-size: 12px; font-weight: 600; color: var(--ink-3); }}
.toc-link {{ display: flex; gap: 8px; padding: 4px 8px; border-radius: 6px; color: var(--ink-2); text-decoration: none; font-size: 12.5px; line-height: 1.45; }}
.toc-link:hover {{ background: var(--hover); color: var(--ink); }}
.toc-l3 {{ padding-left: 20px; }} .toc-l4 {{ padding-left: 30px; }}
.doc-stage {{ min-width: 0; padding: 24px 20px 30vh; }}
.doc-sheet {{ max-width: var(--sheet-w); margin: 0 auto; padding: var(--sheet-pad); background: var(--paper); border-radius: 12px; box-shadow: var(--sheet-shadow); }}
.doc-head {{ margin: 0 0 32px; }}
.doc-title {{ margin: 0; font-family: var(--serif); font-size: 28px; line-height: 1.25; font-weight: 600; }}
.doc-title-zh {{ margin: 8px 0 0; font-size: 16px; color: var(--ink-2); }}
.doc-byline {{ margin-top: 12px; font-size: 13px; color: var(--ink-2); }}
.doc-meta {{ display: flex; flex-wrap: wrap; gap: 6px 14px; margin-top: 8px; font-size: 12px; color: var(--ink-3); }}
.shelf-card {{ display: none; margin-top: 18px; padding-top: 14px; border-top: 1px solid var(--line); }}
.shelf-card.show {{ display: block; }}
.sc-top {{ display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }}
.sc-cat {{ font-size: 12.5px; font-weight: 600; color: var(--accent); }}
.sc-tags {{ display: flex; flex-wrap: wrap; gap: 8px; font-size: 12px; color: var(--ink-3); }}
.sc-text {{ margin: 8px 0 0; font-size: 14px; line-height: 1.7; }}
.row {{ position: relative; margin: 0 0 14px; }}
.row.hidden {{ display: none !important; }}
.blk-gutter {{ position: absolute; left: -48px; top: 4px; width: 38px; display: flex; flex-direction: column; align-items: flex-end; user-select: none; pointer-events: none; }}
.blk-num, .page-pill {{ font: 10.5px/1.4 var(--mono); color: var(--ink-4); opacity: 0; }}
.row:hover .blk-num, .row:hover .page-pill, .row.page-start .page-pill {{ opacity: 1; }}
.row-pair {{ display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); column-gap: 36px; }}
.row-pair > .col-en {{ position: relative; }}
.row-pair > .col-en::after {{ content: ""; position: absolute; top: 3px; bottom: 3px; right: -18px; width: 1px; background: var(--line); }}
html[data-mode="en"] .row-pair, html[data-mode="zh"] .row-pair {{ grid-template-columns: minmax(0, 1fr); }}
html[data-mode="en"] .row-pair > .col-en::after {{ display: none; }}
html[data-mode="en"] .col-zh {{ display: none !important; }}
html[data-mode="zh"] .row-pair .col-en {{ display: none !important; }}
.col {{ min-width: 0; }}
.col-en {{ font-family: var(--serif); font-size: 16.5px; line-height: 1.66; color: var(--en-ink); }}
.col-zh {{ font-family: var(--sans); font-size: 15px; line-height: 1.85; color: var(--ink); }}
.doc-body p {{ margin: 0 0 .5em; }}
.doc-body h1, .doc-body h2, .doc-body h3, .doc-body h4 {{ margin: 0 0 .4em; line-height: 1.32; font-weight: 600; }}
.doc-body code {{ font: .86em/1.4 var(--mono); padding: .1em .35em; border-radius: 4px; background: var(--code-bg); }}
.doc-body pre {{ margin: 0; padding: 10px 14px; overflow-x: auto; font: 13px/1.55 var(--mono); background: var(--code-bg); border-radius: 8px; }}
.doc-body blockquote {{ margin: .2em 0; padding-left: 14px; border-left: 2px solid var(--line-2); color: var(--ink-2); }}
.table-wrap {{ overflow-x: auto; }}
.doc-body table {{ width: 100%; border-collapse: collapse; font-size: 13.5px; }}
.doc-body th, .doc-body td {{ padding: 7px 10px 7px 0; border-bottom: 1px solid var(--line); text-align: left; }}
.math-display {{ margin: .6em 0; overflow-x: auto; text-align: center; }}
.eq-img {{ display: inline-block; vertical-align: -0.24em; max-width: 100%; height: auto; mix-blend-mode: multiply; }}
[data-theme="dark"] .eq-img {{ filter: invert(1) brightness(.9); mix-blend-mode: screen; }}
.row-figure {{ margin: 26px 0 30px; }}
.paper-figure {{ margin: 0; }}
.fig-toolbar {{ display: flex; align-items: center; justify-content: space-between; margin: 0 0 10px; font-size: 12.5px; color: var(--ink-3); }}
.fig-label strong {{ color: var(--ink); margin-right: 8px; }}
.fig-actions {{ display: inline-flex; gap: 4px; }}
.fig-btn {{ display: inline-flex; align-items: center; gap: 5px; height: 28px; padding: 0 9px; border: 0; border-radius: 7px; background: transparent; color: var(--ink-2); font-size: 12.5px; cursor: pointer; }}
.fig-btn:hover, .fig-btn.on {{ background: var(--accent-soft); color: var(--accent); }}
.fig-stage {{ position: relative; display: block; width: fit-content; max-width: 100%; margin: 0 auto; user-select: none; cursor: zoom-in; }}
.fig-stage img, .fig-stage svg {{ display: block; max-width: 100%; height: auto; border-radius: 4px; background: #fff; box-shadow: 0 0 0 1px var(--line); }}
.fig-stage.drawing {{ cursor: crosshair; }}
.fig-box {{ --c: var(--dot-yellow); position: absolute; border: 1.5px solid var(--c); border-radius: 3px; background: color-mix(in srgb, var(--c) 14%, transparent); cursor: pointer; }}
.fig-box[data-color="green"] {{ --c: var(--dot-green); }} .fig-box[data-color="red"] {{ --c: var(--dot-red); }} .fig-box[data-color="blue"] {{ --c: var(--dot-blue); }}
.fig-box-tag {{ position: absolute; top: -19px; left: -1px; padding: 0 5px; border-radius: 3px; background: var(--c); color: #fff; font: 600 10px/16px var(--sans); }}
.fig-captions {{ display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); column-gap: 36px; margin-top: 12px; }}
.fig-captions.single-cap, html[data-mode="en"] .fig-captions, html[data-mode="zh"] .fig-captions {{ grid-template-columns: minmax(0, 1fr); }}
html[data-mode="en"] .fig-caption-zh {{ display: none !important; }}
html[data-mode="zh"] .fig-captions.has-zh .fig-caption {{ display: none !important; }}
.fig-caption {{ font: 13.5px/1.6 var(--serif); color: var(--ink-2); }}
.fig-caption-zh {{ font: 13px/1.75 var(--sans); color: var(--ink-2); }}
.margin-pane {{ position: relative; min-width: 0; padding: 24px 16px 30vh 6px; }}
.margin-head {{ display: flex; align-items: center; gap: 8px; margin: 0 0 10px 2px; font-size: 12px; font-weight: 600; color: var(--ink-3); }}
.margin-empty {{ padding: 4px; font-size: 12.5px; color: var(--ink-3); line-height: 1.65; }}
.margin-track {{ position: relative; width: 100%; min-height: 360px; }}
.m-card {{
  --c: var(--dot-yellow); --hl: var(--hl-yellow);
  position: absolute; left: 0; right: 0; padding: 9px 11px; border-radius: 10px; background: var(--raised);
  box-shadow: 0 0 0 1px var(--line), var(--shadow-1); font-size: 13px; line-height: 1.55;
}}
.m-card[data-color="green"] {{ --c: var(--dot-green); --hl: var(--hl-green); }}
.m-card[data-color="red"] {{ --c: var(--dot-red); --hl: var(--hl-red); }}
.m-card[data-color="blue"] {{ --c: var(--dot-blue); --hl: var(--hl-blue); }}
.m-card.active {{ z-index: 20; transform: translateX(-5px); box-shadow: 0 0 0 1px var(--accent-line), var(--shadow-2); }}
.m-head {{ display: flex; align-items: center; gap: 6px; margin-bottom: 4px; font-size: 11.5px; color: var(--ink-3); }}
.m-dots {{ display: inline-flex; gap: 2px; }}
.m-dot {{ --c: var(--dot-yellow); width: 14px; height: 14px; border: 0; border-radius: 50%; background: transparent; cursor: pointer; display: grid; place-items: center; padding: 0; }}
.m-dot::before {{ content: ""; width: 8px; height: 8px; border-radius: 50%; background: var(--c); }}
.m-dot[data-c="green"] {{ --c: var(--dot-green); }} .m-dot[data-c="red"] {{ --c: var(--dot-red); }} .m-dot[data-c="blue"] {{ --c: var(--dot-blue); }}
.m-acts {{ display: flex; margin-left: auto; gap: 2px; }}
.m-act {{ border: 0; background: transparent; color: var(--ink-3); border-radius: 5px; padding: 2px 5px; cursor: pointer; font-size: 11.5px; display: inline-flex; align-items: center; gap: 3px; }}
.m-act:hover {{ background: var(--hover); color: var(--ink); }}
.m-quote {{ margin: 0 0 6px; font-size: 12.5px; color: var(--ink-2); }}
.m-quote mark {{ background: var(--hl); color: inherit; padding: 1px 2px; border-radius: 2px; }}
.m-input {{ width: 100%; min-height: 26px; padding: 3px 5px; border: 0; border-radius: 6px; background: transparent; resize: none; font-size: 13px; }}
.m-input:focus {{ outline: none; background: var(--canvas); box-shadow: inset 0 0 0 1px var(--accent-line); }}
.sel-pop {{
  position: fixed; top: 0; left: 0; z-index: 90; display: inline-flex; align-items: center; gap: 2px; height: 36px; padding: 0 6px;
  border-radius: 999px; background: rgba(30, 29, 27, .88); color: #F2EFE9; box-shadow: var(--shadow-2);
  opacity: 0; visibility: hidden; pointer-events: none; transition: opacity .14s;
}}
.sel-pop.open {{ opacity: 1; visibility: visible; pointer-events: auto; }}
.swatch {{ width: 26px; height: 26px; border: 0; border-radius: 50%; background: transparent; cursor: pointer; display: grid; place-items: center; }}
.swatch::before {{ content: ""; width: 13px; height: 13px; border-radius: 50%; background: var(--c); }}
.pop-btn {{ height: 26px; padding: 0 10px; border: 0; border-radius: 999px; background: transparent; color: inherit; font-size: 12.5px; cursor: pointer; }}
.pop-btn:hover {{ background: rgba(255, 255, 255, .14); }}
.ai-float {{
  position: fixed; right: 20px; bottom: 20px; z-index: 88; display: flex; flex-direction: column;
  width: min(400px, calc(100vw - 24px)); max-height: calc(100vh - 70px); border-radius: 12px;
  background: var(--raised); box-shadow: var(--shadow-3), 0 0 0 1px var(--line-2); overflow: hidden;
}}
.afp-head {{ display: flex; align-items: center; gap: 8px; height: 38px; padding: 0 10px 0 13px; border-bottom: 1px solid var(--line); background: var(--canvas); cursor: grab; }}
.afp-stream {{ flex: 1; min-height: 90px; max-height: 50vh; overflow-y: auto; padding: 12px; font-size: 13px; }}
.afp-foot {{ padding: 8px 10px; border-top: 1px solid var(--line); display: flex; gap: 6px; }}
.afp-foot textarea {{ flex: 1; min-height: 34px; max-height: 110px; padding: 6px 8px; border-radius: 7px; border: 1px solid var(--line-2); background: var(--paper); resize: none; }}
.ai-turn {{ margin-bottom: 10px; }}
.ai-q {{ font-weight: 600; font-size: 12.5px; margin-bottom: 4px; color: var(--accent); }}
.ai-ans {{ padding: 8px 10px; border-radius: 8px; background: var(--ai-wash); font-size: 13px; line-height: 1.65; }}
.lightbox {{ position: fixed; inset: 0; z-index: 100; display: grid; place-items: center; background: rgba(17, 18, 20, .84); opacity: 0; visibility: hidden; transition: opacity .15s; }}
.lightbox.open {{ opacity: 1; visibility: visible; }}
.lightbox-inner {{ max-width: 94vw; max-height: 90vh; overflow: auto; padding: 14px; border-radius: 10px; background: #fff; }}
.toast {{ position: fixed; left: 50%; bottom: 26px; z-index: 110; padding: 8px 14px; border-radius: 9px; background: rgba(30, 29, 27, .92); color: #F2EFE9; font-size: 13px; opacity: 0; visibility: hidden; transform: translateX(-50%); transition: opacity .18s; }}
.toast.show {{ opacity: 1; visibility: visible; }}
@media (max-width: 900px) {{ .workspace {{ grid-template-columns: 0 minmax(0, 1fr) 0; }} .toc-pane, .margin-pane {{ display: none; }} }}
</style>
</head>
<body>
<header class="topbar" id="topbar">
  <div class="tb-left">
    <a class="icon-btn" id="shelfLink" href="/" title="Back to Paper Shelf" hidden>&larr; Shelf</a>
    <button class="icon-btn" type="button" onclick="toggleToc()" title="Toggle outline (T)">Outline</button>
    <span class="tb-sep"></span>
    <span class="tb-title" id="tbTitle">{title_escaped}</span>
  </div>
  <div class="tb-center">{mode_buttons_html}</div>
  <div class="tb-right">
    <label class="tb-search">
      <input id="q" type="search" placeholder="Search..." oninput="filterRows(this.value)">
      <span class="q-count" id="qCount"></span>
    </label>
    <button class="icon-btn" type="button" onclick="openAiPanel('__doc__', true)" title="AI Assistant">AI</button>
    <button class="icon-btn" type="button" onclick="addDocMemo()" title="Add document note">+ Note</button>
    <button class="icon-btn" type="button" onclick="exportNotesMd()" title="Export notes to Markdown">Export</button>
    <button class="icon-btn save-btn" type="button" id="saveBtn" data-state="idle" onclick="saveToHtmlFile()" title="Save (Ctrl/Cmd+S)"><span class="save-dot"></span><span id="saveStatus">Ready</span></button>
    <button class="icon-btn" type="button" onclick="toggleTheme()" title="Toggle theme (D)">Theme</button>
  </div>
</header>

<div class="workspace">
  <aside class="toc-pane" id="tocPane">
    <div class="pane-label"><span>Outline</span><span id="tocCount"></span></div>
    <nav id="toc"></nav>
  </aside>
  <main class="doc-stage">
    <article class="doc-sheet" id="docSheet">
      <header class="doc-head">
        <h1 class="doc-title">{title_escaped}</h1>
        <p class="doc-title-zh" id="docTitleZh" hidden></p>
        <div class="doc-byline" id="docByline" hidden></div>
        <div class="doc-meta"><span id="docSrc">{subtitle_escaped}</span><span>{stats_escaped}</span></div>
        <div class="shelf-card" id="shelfCardBar"></div>
      </header>
      <div class="doc-body" id="docBody">
<!--litkit:rows-->
{doc_rows_html}
<!--/litkit:rows-->
      </div>
    </article>
  </main>
  <aside class="margin-pane">
    <div class="margin-head"><span>Annotations</span><span id="annCount">0</span></div>
    <div class="margin-empty" id="marginEmpty">Select any text to highlight in 4 colors, attach margin comments, box figures, or ask your configured AI backend.</div>
    <div class="margin-track" id="marginTrack"></div>
  </aside>
</div>

<div class="sel-pop" id="selPop" onmousedown="event.preventDefault()">
  <button class="swatch" type="button" style="--c: var(--dot-yellow)" title="Yellow (Key)" onclick="commitSelection('yellow', false, false)"></button>
  <button class="swatch" type="button" style="--c: var(--dot-green)" title="Green (Method)" onclick="commitSelection('green', false, false)"></button>
  <button class="swatch" type="button" style="--c: var(--dot-red)" title="Red (Question)" onclick="commitSelection('red', false, false)"></button>
  <button class="swatch" type="button" style="--c: var(--dot-blue)" title="Blue (Idea)" onclick="commitSelection('blue', false, false)"></button>
  <button class="pop-btn" type="button" onclick="commitSelection('yellow', true, false)">Note</button>
  <button class="pop-btn" type="button" onclick="commitSelection('blue', false, true)">Ask AI</button>
</div>

<aside class="ai-float" id="aiFloatPanel" hidden>
  <div class="afp-head" id="afpHead">
    <strong id="afpTitle">AI Assistant</strong>
    <span id="afpStatus" style="font-size:11.5px;color:var(--ink-3);margin-left:auto;"></span>
    <button class="icon-btn" type="button" onclick="closeAiPanel()" aria-label="Close">&times;</button>
  </div>
  <div class="afp-stream" id="afpStream"></div>
  <div class="afp-foot">
    <textarea id="afpInput" rows="1" placeholder="Ask about this excerpt or document (Enter to send)"
      onkeydown="if(event.key==='Enter' && !event.shiftKey){{event.preventDefault();submitAiQuestion();}}"></textarea>
    <button class="btn-primary" type="button" onclick="submitAiQuestion()">Send</button>
  </div>
</aside>

<div class="lightbox" id="lightbox" onclick="closeLightbox()">
  <div class="lightbox-inner" id="lightboxInner" onclick="event.stopPropagation()"></div>
</div>
<div class="toast" id="toast"></div>

<script id="litkit-meta" type="application/json">
{meta_json}
</script>
<script id="litkit-annotations" type="application/json">
{ann_json}
</script>
<script id="litkit-toc" type="application/json">
{toc_json}
</script>

<script>
const META = JSON.parse(document.getElementById('litkit-meta').textContent || '{{}}');
const TOC_ITEMS = JSON.parse(document.getElementById('litkit-toc').textContent || '[]');
const STORAGE_KEY = 'litkit_v1_' + (META.source_sha256 || META.title || location.pathname).slice(0, 24);
const COLORS = ['yellow', 'green', 'red', 'blue'];
let annotations = JSON.parse(document.getElementById('litkit-annotations').textContent || '[]');
let activeId = null;
let aiPanelTargetId = '__doc__';
let pendingSel = null;
let pendingRange = null;
let liveServerOnline = false;
let aiAvailable = false;
let aiModeLabel = 'offline';
let resolvedRanges = new Map();
let resolvedPeerRanges = new Map();

const $ = (id) => document.getElementById(id);
function uid() {{ return 'n' + Date.now().toString(36) + Math.random().toString(36).slice(2, 6); }}
function esc(s) {{ return String(s || '').replace(/[&<>"]/g, c => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}}[c])); }}
function toast(msg) {{ const t = $('toast'); t.textContent = msg; t.classList.add('show'); clearTimeout(t._tm); t._tm = setTimeout(() => t.classList.remove('show'), 2600); }}
function setSaveState(state, lbl) {{ const b = $('saveBtn'); b.dataset.state = state; $('saveStatus').textContent = lbl || state; }}
function setMode(m) {{
  if (!['en', 'zh', 'side'].includes(m)) m = 'en';
  document.documentElement.setAttribute('data-mode', m);
  document.querySelectorAll('[data-set-mode]').forEach(b => b.classList.toggle('active', b.dataset.setMode === m));
  try {{ localStorage.setItem('litkit_mode_' + STORAGE_KEY, m); }} catch (e) {{}}
  renderToc();
  requestAnimationFrame(() => {{ applyHighlights(); layoutCards(); }});
}}
function toggleTheme() {{
  const cur = document.documentElement.getAttribute('data-theme');
  const nxt = cur === 'dark' ? 'light' : 'dark';
  document.documentElement.setAttribute('data-theme', nxt);
  try {{ localStorage.setItem('litkit_theme', nxt); }} catch (e) {{}}
}}
function toggleToc() {{ document.body.classList.toggle('hide-toc'); setTimeout(layoutCards, 30); }}
function renderMathNodes(root) {{
  if (!window.katex || !root) return;
  root.querySelectorAll('.math-tex').forEach(el => {{
    const tex = el.dataset.tex || el.textContent.replace(/^\$\$?|\$\$?$/g, '');
    if (!tex) return;
    try {{ el.innerHTML = window.katex.renderToString(tex, {{ displayMode: el.dataset.display === '1', throwOnError: false }}); }} catch (e) {{}}
  }});
}}
function renderToc() {{
  const nav = $('toc');
  if (!TOC_ITEMS.length) {{ nav.innerHTML = '<div style="color:var(--ink-3);font-size:12px;">No headings</div>'; return; }}
  $('tocCount').textContent = String(TOC_ITEMS.length);
  const mode = document.documentElement.getAttribute('data-mode');
  nav.innerHTML = TOC_ITEMS.map(it => `<a class="toc-link toc-l${{it.level}}" href="#${{esc(it.anchor)}}">${{esc(mode === 'en' ? (it.en || it.zh) : (it.zh || it.en))}}</a>`).join('');
}}
function getTextOffset(container, targetNode, targetOffset) {{
  const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT);
  let total = 0, node;
  while ((node = walker.nextNode())) {{ if (node === targetNode) return total + targetOffset; total += node.nodeValue.length; }}
  return -1;
}}
function buildRange(container, start, end) {{
  const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT);
  let pos = 0, node, sNode = null, sOff = 0, eNode = null, eOff = 0;
  while ((node = walker.nextNode())) {{
    const len = node.nodeValue.length;
    if (!sNode && start <= pos + len) {{ sNode = node; sOff = Math.max(0, start - pos); }}
    if (!eNode && end <= pos + len) {{ eNode = node; eOff = Math.max(0, end - pos); break; }}
    pos += len;
  }}
  if (!sNode || !eNode) return null;
  const r = document.createRange(); r.setStart(sNode, sOff); r.setEnd(eNode, eOff); return r;
}}
function resolveSpan(col, quote, startOffset, endOffset) {{
  if (!col || !quote) return null;
  const full = col.textContent || '';
  if (typeof startOffset === 'number' && typeof endOffset === 'number' && full.slice(startOffset, endOffset) === quote) {{
    return buildRange(col, startOffset, endOffset);
  }}
  const idx = full.indexOf(quote);
  return idx >= 0 ? buildRange(col, idx, idx + quote.length) : null;
}}
function applyHighlights() {{
  resolvedRanges.clear();
  resolvedPeerRanges.clear();
  const buckets = {{ yellow: [], green: [], red: [], blue: [], active: [] }};
  for (const ann of annotations) {{
    if (ann.rect || ann.scope === 'document') continue;
    const row = document.querySelector(`.row[data-idx="${{ann.block_index}}"]`);
    if (!row) continue;
    const col = row.querySelector(`[data-col="${{ann.col || 'en'}}"]`) || row.querySelector('[data-col]');
    const r = resolveSpan(col, ann.quote, ann.start_offset, ann.end_offset);
    if (r) {{
      resolvedRanges.set(ann.id, r);
      const c = COLORS.includes(ann.color) ? ann.color : 'yellow';
      buckets[c].push(r);
      if (ann.id === activeId) buckets.active.push(r);
    }}
  }}
  if (window.CSS && CSS.highlights) {{
    for (const c of COLORS) {{
      if (buckets[c].length) CSS.highlights.set('hl-' + c, new Highlight(...buckets[c]));
      else CSS.highlights.delete('hl-' + c);
    }}
    if (buckets.active.length) CSS.highlights.set('hl-active', new Highlight(...buckets.active));
    else CSS.highlights.delete('hl-active');
  }}
  renderFigureBoxes();
}}
function hideSelPop() {{ $('selPop').classList.remove('open'); pendingSel = null; pendingRange = null; }}
document.addEventListener('mouseup', (e) => {{
  if ($('selPop').contains(e.target)) return;
  setTimeout(() => {{
    const sel = window.getSelection();
    if (!sel || sel.isCollapsed || !sel.rangeCount) {{ hideSelPop(); return; }}
    const range = sel.getRangeAt(0);
    const quote = sel.toString().trim();
    if (!quote) {{ hideSelPop(); return; }}
    const startEl = range.startContainer.nodeType === 1 ? range.startContainer : range.startContainer.parentElement;
    const colEl = startEl && startEl.closest('#docBody [data-col]');
    if (!colEl) {{ hideSelPop(); return; }}
    const rowEl = colEl.closest('.row[data-idx]');
    if (!rowEl) return;
    const sOff = getTextOffset(colEl, range.startContainer, range.startOffset);
    const eOff = getTextOffset(colEl, range.endContainer, range.endOffset);
    pendingSel = {{
      block_index: Number(rowEl.dataset.idx),
      page: Number(rowEl.dataset.page || 0),
      col: colEl.dataset.col || 'en',
      quote,
      start_offset: Math.max(0, sOff),
      end_offset: Math.max(0, eOff),
    }};
    pendingRange = range.cloneRange();
    const rect = pendingRange.getBoundingClientRect();
    const pop = $('selPop');
    pop.classList.add('open');
    pop.style.left = Math.max(12, Math.min(window.innerWidth - 280, rect.left + rect.width / 2 - 120)) + 'px';
    pop.style.top = Math.max(52, rect.top - 44) + 'px';
  }}, 10);
}});
function commitSelection(color, focusNote, openAi) {{
  if (!pendingSel) return;
  const id = uid();
  annotations.push({{ id, ...pendingSel, color, note: '', ai_thread: [], created_at: new Date().toISOString() }});
  window.getSelection().removeAllRanges();
  hideSelPop();
  activeId = id;
  onAnnotationsChanged(focusNote ? id : null);
  if (openAi) openAiPanel(id, true);
}}
function addDocMemo() {{
  const id = uid();
  annotations.push({{ id, block_index: 0, page: 0, col: 'en', color: 'yellow', scope: 'document', quote: '[Document Note]', note: '', ai_thread: [], created_at: new Date().toISOString() }});
  activeId = id;
  onAnnotationsChanged(id);
}}
function openLightbox(stage) {{
  if (stage.classList.contains('drawing')) return;
  const media = stage.querySelector('img, svg');
  if (!media) return;
  const inner = $('lightboxInner'); inner.innerHTML = ''; inner.appendChild(media.cloneNode(true));
  $('lightbox').classList.add('open');
}}
function closeLightbox() {{ $('lightbox').classList.remove('open'); }}
function toggleFigDraw(btn) {{
  const stage = btn.closest('.paper-figure')?.querySelector('.fig-stage');
  if (!stage) return;
  const on = stage.classList.toggle('drawing');
  btn.classList.toggle('on', on);
}}
function askAiWholeFigure(btn) {{
  const fig = btn.closest('.paper-figure');
  const rowEl = btn.closest('.row[data-idx]');
  const id = uid();
  annotations.push({{ id, block_index: Number(rowEl?.dataset.idx || 0), page: Number(rowEl?.dataset.page || 0), col: 'figure', color: 'blue', quote: fig?.dataset.figLabel || 'Figure', rect: {{ x: 0, y: 0, w: 1, h: 1 }}, note: '', ai_thread: [], created_at: new Date().toISOString() }});
  activeId = id;
  onAnnotationsChanged(null);
  openAiPanel(id, true);
}}
function renderFigureBoxes() {{
  document.querySelectorAll('.fig-box:not(.ghost)').forEach(el => el.remove());
  annotations.forEach((ann, i) => {{
    if (!ann.rect || (ann.rect.w >= 0.999 && ann.rect.h >= 0.999)) return;
    const stage = document.querySelector(`.row[data-idx="${{ann.block_index}}"] .fig-stage`);
    if (!stage) return;
    const box = document.createElement('div');
    box.className = 'fig-box'; box.dataset.color = ann.color || 'yellow';
    box.style.left = (ann.rect.x * 100) + '%'; box.style.top = (ann.rect.y * 100) + '%';
    box.style.width = (ann.rect.w * 100) + '%'; box.style.height = (ann.rect.h * 100) + '%';
    box.innerHTML = `<span class="fig-box-tag">${{i + 1}}</span>`;
    stage.appendChild(box);
  }});
}}
let drawState = null;
function initFigureInteractions() {{
  document.querySelectorAll('.fig-stage').forEach(stage => {{
    stage.addEventListener('click', (e) => {{ if (!e.target.closest('.fig-box') && !stage.classList.contains('drawing')) openLightbox(stage); }});
    stage.addEventListener('mousedown', (e) => {{
      if (!stage.classList.contains('drawing') || e.button !== 0) return;
      e.preventDefault();
      const r = stage.getBoundingClientRect();
      const ghost = document.createElement('div'); ghost.className = 'fig-box ghost'; stage.appendChild(ghost);
      drawState = {{ stage, rect: r, x: (e.clientX - r.left) / r.width, y: (e.clientY - r.top) / r.height, ghost }};
    }});
  }});
  window.addEventListener('mousemove', (e) => {{
    if (!drawState) return;
    const r = drawState.rect;
    const cx = Math.max(0, Math.min(1, (e.clientX - r.left) / r.width));
    const cy = Math.max(0, Math.min(1, (e.clientY - r.top) / r.height));
    drawState.ghost.style.left = (Math.min(drawState.x, cx) * 100) + '%';
    drawState.ghost.style.top = (Math.min(drawState.y, cy) * 100) + '%';
    drawState.ghost.style.width = (Math.abs(cx - drawState.x) * 100) + '%';
    drawState.ghost.style.height = (Math.abs(cy - drawState.y) * 100) + '%';
  }});
  window.addEventListener('mouseup', (e) => {{
    if (!drawState) return;
    const r = drawState.rect;
    const cx = Math.max(0, Math.min(1, (e.clientX - r.left) / r.width));
    const cy = Math.max(0, Math.min(1, (e.clientY - r.top) / r.height));
    const b = {{ x: Math.min(drawState.x, cx), y: Math.min(drawState.y, cy), w: Math.abs(cx - drawState.x), h: Math.abs(cy - drawState.y) }};
    const stage = drawState.stage;
    drawState.ghost.remove(); drawState = null; stage.classList.remove('drawing');
    if (b.w < 0.02 || b.h < 0.02) return;
    const rowEl = stage.closest('.row[data-idx]');
    const id = uid();
    annotations.push({{ id, block_index: Number(rowEl?.dataset.idx || 0), page: Number(rowEl?.dataset.page || 0), col: 'figure', color: 'red', quote: stage.closest('.paper-figure')?.dataset.figLabel || 'Figure Box', rect: b, note: '', ai_thread: [], created_at: new Date().toISOString() }});
    activeId = id;
    onAnnotationsChanged(id);
  }});
}}
function renderMarginCards(focusId) {{
  const track = $('marginTrack');
  $('marginEmpty').style.display = annotations.length ? 'none' : '';
  track.innerHTML = annotations.map((ann, idx) => {{
    const c = COLORS.includes(ann.color) ? ann.color : 'yellow';
    const dots = COLORS.map(cl => `<button type="button" class="m-dot" data-c="${{cl}}" onclick="setAnnColor('${{ann.id}}','${{cl}}');event.stopPropagation();"></button>`).join('');
    return `<div class="m-card${{ann.id === activeId ? ' active' : ''}}" id="card-${{ann.id}}" data-id="${{ann.id}}" data-color="${{c}}" onclick="focusAnnotation('${{ann.id}}')">
      <div class="m-head"><span class="m-dots">${{dots}}</span><span>#${{idx + 1}} · b${{ann.block_index}}</span>
        <span class="m-acts">
          <button type="button" class="m-act" onclick="openAiPanel('${{ann.id}}', true);event.stopPropagation();">AI</button>
          <button type="button" class="m-act" onclick="deleteAnn('${{ann.id}}');event.stopPropagation();">&times;</button>
        </span>
      </div>
      <div class="m-quote"><mark>${{esc((ann.quote || '').slice(0, 200))}}</mark></div>
      <textarea class="m-input" id="inp-${{ann.id}}" rows="1" placeholder="Write a note..." onclick="event.stopPropagation()" oninput="updateAnnNote('${{ann.id}}', this.value, this)">${{esc(ann.note || '')}}</textarea>
    </div>`;
  }}).join('');
  $('annCount').textContent = String(annotations.length);
  layoutCards();
  if (focusId) $('inp-' + focusId)?.focus();
}}
function layoutCards() {{
  const track = $('marginTrack');
  const cards = Array.from(track.querySelectorAll('.m-card'));
  const trackRect = track.getBoundingClientRect();
  const items = cards.map(card => {{
    const ann = annotations.find(a => a.id === card.dataset.id);
    const row = ann && document.querySelector(`.row[data-idx="${{ann.block_index}}"]`);
    const desired = row ? Math.max(0, row.getBoundingClientRect().top - trackRect.top) : 0;
    return {{ card, desired }};
  }}).sort((a, b) => a.desired - b.desired);
  let y = 0;
  for (const it of items) {{
    const top = Math.max(it.desired, y);
    it.card.style.top = Math.round(top) + 'px';
    y = top + it.card.offsetHeight + 10;
  }}
  track.style.minHeight = Math.round(y + 40) + 'px';
}}
function focusAnnotation(id) {{
  activeId = id;
  document.querySelectorAll('.m-card').forEach(c => c.classList.toggle('active', c.dataset.id === id));
  const ann = annotations.find(a => a.id === id);
  if (ann) document.querySelector(`.row[data-idx="${{ann.block_index}}"]`)?.scrollIntoView({{ behavior: 'smooth', block: 'center' }});
  applyHighlights();
}}
function setAnnColor(id, color) {{ const a = annotations.find(x => x.id === id); if (a) {{ a.color = color; onAnnotationsChanged(null); }} }}
function updateAnnNote(id, val, ta) {{ const a = annotations.find(x => x.id === id); if (a) {{ a.note = val; ta.style.height = 'auto'; ta.style.height = Math.max(26, ta.scrollHeight) + 'px'; layoutCards(); persistDraftAndAutoSave(); }} }}
function deleteAnn(id) {{ annotations = annotations.filter(a => a.id !== id); onAnnotationsChanged(null); }}
function onAnnotationsChanged(focusId) {{ applyHighlights(); renderMarginCards(focusId); persistDraftAndAutoSave(); }}
function openAiPanel(targetId, focus) {{
  aiPanelTargetId = targetId || '__doc__';
  $('aiFloatPanel').hidden = false;
  $('afpStatus').textContent = liveServerOnline ? (aiAvailable ? aiModeLabel : 'LLM unconfigured') : 'offline';
  renderAiStream();
  if (focus) setTimeout(() => $('afpInput')?.focus(), 20);
}}
function closeAiPanel() {{ $('aiFloatPanel').hidden = true; }}
function renderAiStream() {{
  const ann = aiPanelTargetId !== '__doc__' ? annotations.find(a => a.id === aiPanelTargetId) : annotations.find(a => a.scope === 'document');
  const turns = (ann && ann.ai_thread) || [];
  if (!turns.length) {{
    $('afpStream').innerHTML = '<div style="color:var(--ink-3);font-size:12.5px;">Ask a question about the selected passage or full paper. Configure <code>OPENAI_BASE_URL</code>, <code>OPENAI_API_KEY</code>, and <code>OPENAI_MODEL</code> in <code>~/.config/litkit/config.toml</code> to enable streaming answers.</div>';
    return;
  }}
  $('afpStream').innerHTML = turns.map(t => `<div class="ai-turn"><div class="ai-q">Q: ${{esc(t.q)}}</div><div class="ai-ans">${{esc(t.a).replace(/\n/g, '<br>')}}</div></div>`).join('');
  $('afpStream').scrollTop = $('afpStream').scrollHeight;
}}
async function submitAiQuestion() {{
  const inp = $('afpInput');
  const q = (inp.value || '').trim();
  if (!q) return;
  inp.value = '';
  let ann = aiPanelTargetId !== '__doc__' ? annotations.find(a => a.id === aiPanelTargetId) : annotations.find(a => a.scope === 'document');
  if (!ann) {{
    ann = {{ id: uid(), block_index: 0, page: 0, col: 'en', color: 'blue', scope: 'document', quote: '[Document Q&A]', note: '', ai_thread: [], created_at: new Date().toISOString() }};
    annotations.push(ann);
    aiPanelTargetId = ann.id;
  }}
  const turn = {{ q, a: '' }};
  ann.ai_thread = ann.ai_thread || [];
  ann.ai_thread.push(turn);
  renderAiStream();
  if (!liveServerOnline) {{
    turn.a = 'Open via `litkit shelf` to connect to your configured LLM backend.';
    renderAiStream();
    return;
  }}
  const row = document.querySelector(`.row[data-idx="${{ann.block_index}}"]`);
  try {{
    const resp = await fetch('/api/ai-ask', {{
      method: 'POST', headers: {{ 'Content-Type': 'application/json' }},
      body: JSON.stringify({{ paper_id: META.paper_id || '', question: q, anchor: {{ block_index: ann.block_index, page: ann.page || 0, quote: ann.quote || '', rect: ann.rect || null, block_en: row?.querySelector('[data-col="en"]')?.innerText || '', block_zh: row?.querySelector('[data-col="zh"]')?.innerText || '' }} }}),
    }});
    const reader = resp.body.getReader();
    const dec = new TextDecoder();
    let buf = '';
    while (true) {{
      const {{ value, done }} = await reader.read();
      if (done) break;
      buf += dec.decode(value, {{ stream: true }});
      const parts = buf.split('\n\n'); buf = parts.pop() || '';
      for (const p of parts) {{
        const ln = p.trim();
        if (!ln.startsWith('data:')) continue;
        const evt = JSON.parse(ln.slice(5).trim());
        if (evt.type === 'delta') turn.a += evt.text;
        else if (evt.type === 'done' && evt.text && !turn.a) turn.a = evt.text;
        else if (evt.type === 'error') turn.a += '\nError: ' + evt.error;
        renderAiStream();
      }}
    }}
  }} catch (err) {{ turn.a += '\nRequest failed: ' + err; renderAiStream(); }}
  persistDraftAndAutoSave();
}}
let saveTimer = null;
function syncScriptTags() {{ $('litkit-annotations').textContent = '\n' + JSON.stringify(annotations, null, 2) + '\n'; }}
function persistDraftAndAutoSave() {{
  syncScriptTags();
  try {{ localStorage.setItem(STORAGE_KEY, JSON.stringify(annotations)); }} catch (e) {{}}
  if (liveServerOnline) {{
    setSaveState('saving', 'Saving...');
    clearTimeout(saveTimer);
    saveTimer = setTimeout(async () => {{
      try {{
        const r = await fetch('/api/save', {{ method: 'POST', headers: {{ 'Content-Type': 'application/json' }}, body: JSON.stringify({{ paper_id: META.paper_id || '', annotations }}) }});
        if (r.ok) {{ setSaveState('saved', 'Saved'); return; }}
      }} catch (e) {{}}
      setSaveState('error', 'Save failed');
    }}, 220);
  }} else {{ setSaveState('dirty', 'Unsaved'); }}
}}
async function saveToHtmlFile() {{
  if (liveServerOnline) {{ persistDraftAndAutoSave(); return; }}
  syncScriptTags();
  const blob = new Blob(['<!doctype html>\n' + document.documentElement.outerHTML], {{ type: 'text/html;charset=utf-8' }});
  const a = document.createElement('a'); a.href = URL.createObjectURL(blob); a.download = (META.paper_id || 'paper') + '.html'; a.click();
  setSaveState('saved', 'Downloaded');
}}
function exportNotesMd() {{
  const lines = [`# ${{META.title || 'Notes'}} — Highlights & Notes`, ''];
  annotations.forEach((a, i) => {{
    lines.push(`## #${{i + 1}} [${{a.color || 'yellow'}}] (b${{a.block_index}})`);
    if (a.quote) lines.push(`> ${{a.quote.replace(/\n/g, ' ')}}`);
    if (a.note) lines.push('', a.note);
    lines.push('');
  }});
  const blob = new Blob([lines.join('\n')], {{ type: 'text/markdown;charset=utf-8' }});
  const a = document.createElement('a'); a.href = URL.createObjectURL(blob); a.download = (META.paper_id || 'notes') + '.notes.md'; a.click();
  toast('Exported notes Markdown');
}}
function filterRows(q) {{
  const needle = (q || '').trim().toLowerCase();
  let n = 0;
  document.querySelectorAll('#docBody .row').forEach(r => {{
    const hit = !needle || (r.dataset.q || '').includes(needle);
    r.classList.toggle('hidden', !hit);
    if (needle && hit) n++;
  }});
  $('qCount').textContent = needle ? String(n) : '';
  layoutCards();
}}
document.addEventListener('keydown', (e) => {{
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 's') {{ e.preventDefault(); saveToHtmlFile(); return; }}
  if (['INPUT', 'TEXTAREA', 'SELECT'].includes((e.target || {{}}).tagName)) return;
  if (e.key === '1' && META.has_bilingual) setMode('en');
  else if (e.key === '2' && META.has_bilingual) setMode('zh');
  else if (e.key === '3' && META.has_bilingual) setMode('side');
  else if (e.key === 'd' || e.key === 'D') toggleTheme();
  else if (e.key === 't' || e.key === 'T') toggleToc();
}});
(async function init() {{
  renderMathNodes($('docBody'));
  if (META.paper_id) $('shelfLink').hidden = false;
  if (location.protocol.startsWith('http')) {{
    try {{
      const qs = META.paper_id ? ('?paper_id=' + encodeURIComponent(META.paper_id)) : '';
      const r = await fetch('/api/ping' + qs);
      if (r.ok) {{
        const info = await r.json();
        liveServerOnline = true;
        aiAvailable = !!info.ai_available;
        aiModeLabel = info.ai_model ? `${{info.ai_mode}} (${{info.ai_model}})` : (info.ai_mode || 'offline');
        if (info.mode === 'shelf') {{ $('shelfLink').href = info.shelf_url || '/'; $('shelfLink').hidden = false; }}
        if (info.paper_record) {{
          const pr = info.paper_record;
          if (pr.title_zh && pr.title_zh !== META.title) {{ $('docTitleZh').textContent = pr.title_zh; $('docTitleZh').hidden = false; }}
          const by = [pr.authors, pr.year, pr.venue, pr.doi ? ('doi:' + pr.doi) : ''].filter(Boolean).join(' · ');
          if (by) {{ $('docByline').textContent = by; $('docByline').hidden = false; }}
          const bar = $('shelfCardBar');
          bar.classList.add('show');
          bar.innerHTML = `<div class="sc-top"><span class="sc-cat">${{esc(pr.category || 'General')}}</span><span class="sc-tags">${{esc(pr.tags || '')}}</span></div>` +
            (pr.one_liner ? `<p class="sc-text">${{esc(pr.one_liner)}}</p>` : '') +
            (pr.remark ? `<p class="sc-text" style="color:var(--ink-2);">${{esc(pr.remark)}}</p>` : '');
        }}
      }}
    }} catch (e) {{}}
  }}
  setMode(document.documentElement.getAttribute('data-mode'));
  initFigureInteractions();
  applyHighlights();
  renderMarginCards(null);
  setSaveState(liveServerOnline ? 'saved' : 'idle', liveServerOnline ? 'Connected' : 'Standalone');
}})();
</script>
</body>
</html>
"""
