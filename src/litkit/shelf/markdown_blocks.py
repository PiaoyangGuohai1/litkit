"""Render semantic Markdown blocks as reader HTML."""

from __future__ import annotations

import html
import re

from .markdown_layout import (
    MarkdownBlock, parse_markdown_blocks, slugify, _HEADING_RE, _safe_href,
)

_ALERT_RE = re.compile(r"^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*$", re.I)

_CODE_SPAN_RE = re.compile(r"(`+)([\s\S]*?)\1")
_INLINE_MATH_RE = re.compile(
    r"(?<!\\)\$\$[^$\n]+\$\$|(?<!\\)\$(?!\s)([^$\n]+?)(?<!\s)(?<!\\)\$|\\\(([\s\S]*?)\\\)"
)
_IMG_RE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)(?:\s+\"([^\"]*)\")?\)")
_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)\s]+)(?:\s+\"([^\"]*)\")?\)")
_BOLD_RE = re.compile(r"\*\*([^*]+)\*\*|__([^_]+)__")
_ITALIC_RE = re.compile(r"(?<!\*)\*([^*\n]+)\*(?!\*)")
_STRIKE_RE = re.compile(r"~~([^~\n]+)~~")


def render_inline_md(text: str, *, image_map: dict[str, str] | None = None) -> str:
    placeholders: list[str] = []

    def stash(fragment: str) -> str:
        key = f"\x00PH{len(placeholders)}\x00"
        placeholders.append(fragment)
        return key

    work = _CODE_SPAN_RE.sub(lambda m: stash(f"<code>{html.escape(m.group(2), quote=False)}</code>"), text)
    work = _INLINE_MATH_RE.sub(
        lambda m: stash(f'<code class="math-inline">{html.escape(m.group(0), quote=False)}</code>'),
        work,
    )
    escaped = html.escape(work, quote=False)
    escaped = _IMG_RE.sub(
        lambda m: stash(f'<img src="{_safe_href(m.group(2), image_map)}" alt="{html.escape(m.group(1), quote=True)}">'),
        escaped,
    )
    escaped = _LINK_RE.sub(
        lambda m: stash(f'<a href="{_safe_href(m.group(2))}" target="_blank" rel="noopener">{m.group(1)}</a>'),
        escaped,
    )
    escaped = _BOLD_RE.sub(lambda m: f"<strong>{m.group(1) or m.group(2)}</strong>", escaped)
    escaped = _STRIKE_RE.sub(lambda m: f"<del>{m.group(1)}</del>", escaped)
    escaped = _ITALIC_RE.sub(lambda m: f"<em>{m.group(1)}</em>", escaped)

    for idx, frag in enumerate(placeholders):
        escaped = escaped.replace(f"\x00PH{idx}\x00", frag)
    return escaped


def render_markdown_block_html(blk: MarkdownBlock, *, image_map: dict[str, str] | None = None) -> str:
    raw = blk.raw
    if blk.kind == "frontmatter":
        return f'<details class="meta-box"><summary>YAML Frontmatter</summary><pre><code>{html.escape(raw)}</code></pre></details>'
    if blk.kind == "code":
        lines = raw.splitlines()
        inner = "\n".join(lines[1:-1]) if len(lines) >= 2 else raw
        lang_label = html.escape(blk.lang or "text")
        return f'<div class="code-box"><div class="code-head"><span>{lang_label}</span></div><pre><code>{html.escape(inner)}</code></pre></div>'
    if blk.kind == "math":
        return f'<pre class="math-box"><code>{html.escape(raw)}</code></pre>'
    if blk.kind == "heading":
        lvl = max(1, min(6, blk.level or 2))
        hm = _HEADING_RE.match(raw.splitlines()[0])
        title_txt = hm.group(2).strip() if hm else raw.splitlines()[0].strip()
        id_attr = f' id="{html.escape(blk.anchor, quote=True)}"' if blk.anchor else ""
        return f"<h{lvl}{id_attr}>{render_inline_md(title_txt, image_map=image_map)}</h{lvl}>"
    if blk.kind == "hr":
        return "<hr>"
    if blk.kind == "blockquote":
        cleaned = [re.sub(r"^\s*>\s?", "", ln) for ln in raw.splitlines()]
        if cleaned and _ALERT_RE.match(cleaned[0].strip()):
            am = _ALERT_RE.match(cleaned[0].strip())
            assert am is not None
            rest = "<br>".join(render_inline_md(ln, image_map=image_map) for ln in cleaned[1:] if ln.strip())
            return f'<blockquote class="gh-alert"><strong>{am.group(1).upper()}</strong><br>{rest}</blockquote>'
        return f"<blockquote>{'<br>'.join(render_inline_md(ln, image_map=image_map) for ln in cleaned)}</blockquote>"
    return f"<p>{'<br>'.join(render_inline_md(ln, image_map=image_map) for ln in raw.splitlines())}</p>"
