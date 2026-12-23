"""Byte-preserving Markdown semantic block parser and clean HTML renderer."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass

_FENCE_RE = re.compile(r"^(\s*)(`{3,}|~{3,})(.*)$")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)(?:\s+#+)?\s*$")
_HR_RE = re.compile(r"^\s*(?:[-*_]\s*){3,}$")
_LIST_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$")
_HTML_OPEN_RE = re.compile(r"^\s*(?:<!--|</?[A-Za-z][A-Za-z0-9-]*(?:\s|>|$))")
_BLOCK_NOTE_RE = re.compile(r"^\s*\{>>([\s\S]*?)<<\}\s*$")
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
_MATH_BLOCK_RE = re.compile(r"^\s*\$\$")


@dataclass(frozen=True)
class MarkdownBlock:
    index: int
    kind: str
    start: int
    end: int
    raw: str
    level: int = 0
    lang: str = ""
    anchor: str = ""
    section_index: int = 0
    section_title: str = ""


def slugify(text: str, seen: dict[str, int]) -> str:
    clean = re.sub(r"[`*_~\[\]()]", "", text).strip().lower()
    base = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", clean).strip("-") or "section"
    n = seen.get(base, 0)
    seen[base] = n + 1
    return base if n == 0 else f"{base}-{n}"


def _split_lines_with_offsets(text: str) -> list[tuple[str, str, int, int]]:
    out: list[tuple[str, str, int, int]] = []
    pos = 0
    for raw_line in text.splitlines(keepends=True):
        start = pos
        pos += len(raw_line)
        if raw_line.endswith("\r\n"):
            body, eol = raw_line[:-2], "\r\n"
        elif raw_line.endswith("\n") or raw_line.endswith("\r"):
            body, eol = raw_line[:-1], raw_line[-1:]
        else:
            body, eol = raw_line, ""
        out.append((body, eol, start, pos))
    return out


def parse_markdown_blocks(markdown: str) -> list[MarkdownBlock]:
    """Split Markdown into ordered semantic blocks while preserving exact char offsets `[start, end)`."""
    if not markdown:
        return []

    bom_len = 1 if markdown.startswith("\ufeff") else 0
    line_records = _split_lines_with_offsets(markdown[bom_len:])
    if bom_len:
        line_records = [(b, e, s + bom_len, t + bom_len) for (b, e, s, t) in line_records]

    n = len(line_records)
    blocks: list[MarkdownBlock] = []
    anchors: dict[str, int] = {}
    cur_section_idx = 0
    cur_section_title = ""
    i = 0

    def emit(
        kind: str,
        first_line: int,
        last_line_inclusive: int,
        *,
        level: int = 0,
        lang: str = "",
        anchor: str = "",
    ) -> None:
        nonlocal cur_section_idx, cur_section_title
        start = line_records[first_line][2]
        last_body, _, last_s, _ = line_records[last_line_inclusive]
        end = last_s + len(last_body)
        raw = markdown[start:end]
        idx = len(blocks)
        if kind == "heading":
            cur_section_idx = idx
            hm = _HEADING_RE.match(line_records[first_line][0])
            cur_section_title = hm.group(2).strip() if hm else line_records[first_line][0].strip()
        blocks.append(
            MarkdownBlock(
                index=idx,
                kind=kind,
                start=start,
                end=end,
                raw=raw,
                level=level,
                lang=lang,
                anchor=anchor,
                section_index=cur_section_idx,
                section_title=cur_section_title,
            )
        )

    if n >= 3 and line_records[0][0].strip() == "---":
        end_idx = next((j for j in range(1, n) if line_records[j][0].strip() in {"---", "..."}), None)
        if end_idx is not None:
            emit("frontmatter", 0, end_idx)
            i = end_idx + 1

    while i < n:
        line = line_records[i][0]
        if not line.strip():
            i += 1
            continue

        fm = _FENCE_RE.match(line)
        if fm:
            fence_char = fm.group(2)[0]
            fence_len = len(fm.group(2))
            lang = fm.group(3).strip().split()[0] if fm.group(3).strip() else ""
            close_re = re.compile(rf"^\s*{re.escape(fence_char)}{{{fence_len},}}\s*$")
            j = i + 1
            while j < n:
                if close_re.match(line_records[j][0]):
                    j += 1
                    break
                j += 1
            emit("code", i, j - 1, lang=lang)
            i = j
            continue

        if _MATH_BLOCK_RE.match(line):
            if line.strip() != "$$" and line.rstrip().endswith("$$") and len(line.strip()) > 4:
                emit("math", i, i)
                i += 1
                continue
            j = i + 1
            while j < n:
                if line_records[j][0].rstrip().endswith("$$"):
                    j += 1
                    break
                j += 1
            emit("math", i, j - 1)
            i = j
            continue

        if line.lstrip().startswith("{>>"):
            j = i
            while j < n:
                if "<<}" in line_records[j][0]:
                    cand_start = line_records[i][2]
                    cand_end = line_records[j][2] + len(line_records[j][0])
                    if _BLOCK_NOTE_RE.match(markdown[cand_start:cand_end]):
                        emit("note_block", i, j)
                        i = j + 1
                        break
                if j > i and not line_records[j][0].strip():
                    break
                j += 1
            if i > j:
                continue

        hm = _HEADING_RE.match(line)
        if hm:
            lvl = len(hm.group(1))
            title = hm.group(2).strip()
            emit("heading", i, i, level=lvl, anchor=slugify(title, anchors))
            i += 1
            continue

        if _HR_RE.match(line):
            emit("hr", i, i)
            i += 1
            continue

        if _HTML_OPEN_RE.match(line):
            j = i
            if line.lstrip().startswith("<!--"):
                while j < n:
                    if "-->" in line_records[j][0]:
                        j += 1
                        break
                    j += 1
            else:
                j += 1
                while (
                    j < n
                    and line_records[j][0].strip()
                    and not _HEADING_RE.match(line_records[j][0])
                    and not _FENCE_RE.match(line_records[j][0])
                ):
                    j += 1
            emit("html", i, min(j - 1, n - 1))
            i = j
            continue

        if "|" in line and i + 1 < n and _TABLE_SEP_RE.match(line_records[i + 1][0]):
            j = i + 2
            while j < n and line_records[j][0].strip() and "|" in line_records[j][0]:
                j += 1
            emit("table", i, j - 1)
            i = j
            continue

        if line.lstrip().startswith(">"):
            j = i + 1
            while j < n and line_records[j][0].lstrip().startswith(">"):
                j += 1
            emit("blockquote", i, j - 1)
            i = j
            continue

        if _LIST_RE.match(line):
            j = i + 1
            last_nonblank = i
            while j < n:
                nxt = line_records[j][0]
                if not nxt.strip():
                    if j + 1 < n and (
                        _LIST_RE.match(line_records[j + 1][0])
                        or line_records[j + 1][0].startswith("  ")
                        or line_records[j + 1][0].startswith("\t")
                    ):
                        j += 1
                        continue
                    break
                if _FENCE_RE.match(nxt) or _HEADING_RE.match(nxt) or nxt.lstrip().startswith("{>>"):
                    break
                if _LIST_RE.match(nxt) or nxt.startswith("  ") or nxt.startswith("\t"):
                    last_nonblank = j
                    j += 1
                else:
                    break
            emit("list", i, last_nonblank)
            i = last_nonblank + 1
            continue

        j = i + 1
        setext_level = 0
        while j < n:
            nxt = line_records[j][0]
            if not nxt.strip():
                break
            if j == i + 1 and re.fullmatch(r"\s*={3,}\s*", nxt):
                setext_level = 1
                j += 1
                break
            if j == i + 1 and re.fullmatch(r"\s*-{3,}\s*", nxt):
                setext_level = 2
                j += 1
                break
            if (
                _FENCE_RE.match(nxt)
                or _HEADING_RE.match(nxt)
                or _LIST_RE.match(nxt)
                or nxt.lstrip().startswith(">")
                or _HTML_OPEN_RE.match(nxt)
                or nxt.lstrip().startswith("{>>")
            ):
                break
            if "|" in nxt and j + 1 < n and _TABLE_SEP_RE.match(line_records[j + 1][0]):
                break
            j += 1

        if setext_level:
            title = line_records[i][0].strip()
            emit("heading", i, j - 1, level=setext_level, anchor=slugify(title, anchors))
        else:
            emit("paragraph", i, j - 1)
        i = j

    return blocks


def _safe_href(url: str, image_map: dict[str, str] | None = None) -> str:
    u = url.strip()
    if image_map and u in image_map:
        return image_map[u]
    low = u.lower()
    if low.startswith(("javascript:", "vbscript:")):
        return "#"
    if low.startswith("data:image/"):
        return html.escape(u, quote=True)
    if low.startswith("data:"):
        return "#"
    return html.escape(u, quote=True)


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
