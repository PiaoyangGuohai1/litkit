"""Structure-preserving Markdown block parser for incremental bilingual translation."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

_TAG_RE = re.compile(r'<b\s+id="(\d+)"\s*>(.*?)</b>', re.S)
_FENCE_RE = re.compile(r"^(\s*)(`{3,}|~{3,})(.*)$")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)(?:\s+#+)?\s*$")
_HR_RE = re.compile(r"^\s*(?:[-*_]\s*){3,}$")
_LIST_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$")
_HTML_OPEN_RE = re.compile(r"^\s*(?:<!--|</?[A-Za-z][A-Za-z0-9-]*(?:\s|>|$))")
_BADGE_LINE_RE = re.compile(
    r"^\s*(?:\[!\[[^\]]*\]\([^)]+\)\]\([^)]+\)|!\[[^\]]*\]\([^)]+\)|<img\b[^>]*>|<a\b[^>]*>\s*<img\b[^>]*>\s*</a>)\s*$"
)
_URL_ONLY_RE = re.compile(r"^\s*<?https?://\S+>?\s*$")
_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")
_LATIN_WORD_RE = re.compile(r"[A-Za-z]{2,}")
_INLINE_CODE_RE = re.compile(r"`[^`]+`")
_LINK_URL_RE = re.compile(r"\]\([^)]+\)")


@dataclass(frozen=True)
class Block:
    index: int
    kind: str  # frontmatter | code | html | hr | heading | table | blockquote | list | paragraph
    text: str
    translatable: bool
    level: int = 0
    lang: str = ""
    anchor: str = ""


def slugify(text: str, seen: dict[str, int]) -> str:
    clean = re.sub(r"[`*_~\[\]()]", "", text).strip().lower()
    base = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", clean).strip("-") or "section"
    n = seen.get(base, 0)
    seen[base] = n + 1
    return base if n == 0 else f"{base}-{n}"


def needs_translation(text: str) -> bool:
    """Return True when block contains meaningful non-Chinese prose worth translating."""
    stripped = text.strip()
    if not stripped:
        return False
    lines = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
    if all(_BADGE_LINE_RE.match(ln) or _URL_ONLY_RE.match(ln) for ln in lines):
        return False
    prose = _INLINE_CODE_RE.sub(" ", _LINK_URL_RE.sub("]", stripped))
    latin_words = _LATIN_WORD_RE.findall(prose)
    if not latin_words:
        return False
    cjk_chars = len(_CJK_RE.findall(prose))
    if cjk_chars >= 6 and (cjk_chars / max(1, cjk_chars + len(latin_words) * 2)) >= 0.45:
        return False
    return True


def parse_blocks(markdown: str) -> list[Block]:
    """Split Markdown into ordered semantic blocks preserving code, frontmatter, and layout."""
    lines = markdown.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    blocks: list[Block] = []
    anchors: dict[str, int] = {}
    i = 0
    n = len(lines)

    if n >= 3 and lines[0].strip() == "---":
        end = next((j for j in range(1, n) if lines[j].strip() in {"---", "..."}), None)
        if end is not None:
            raw = "\n".join(lines[: end + 1])
            blocks.append(Block(len(blocks), "frontmatter", raw, translatable=False))
            i = end + 1

    while i < n:
        line = lines[i]
        if not line.strip():
            i += 1
            continue

        fm = _FENCE_RE.match(line)
        if fm:
            fence_char = fm.group(2)[0]
            fence_len = len(fm.group(2))
            lang = fm.group(3).strip().split()[0] if fm.group(3).strip() else ""
            buf = [line]
            i += 1
            close_re = re.compile(rf"^\s*{re.escape(fence_char)}{{{fence_len},}}\s*$")
            while i < n:
                buf.append(lines[i])
                if close_re.match(lines[i]):
                    i += 1
                    break
                i += 1
            blocks.append(Block(len(blocks), "code", "\n".join(buf), translatable=False, lang=lang))
            continue

        hm = _HEADING_RE.match(line)
        if hm:
            level = len(hm.group(1))
            title = hm.group(2).strip()
            blocks.append(
                Block(
                    len(blocks),
                    "heading",
                    line.rstrip(),
                    translatable=needs_translation(title),
                    level=level,
                    anchor=slugify(title, anchors),
                )
            )
            i += 1
            continue

        if _HR_RE.match(line):
            blocks.append(Block(len(blocks), "hr", line.strip(), translatable=False))
            i += 1
            continue

        if _HTML_OPEN_RE.match(line):
            buf = [line]
            if line.lstrip().startswith("<!--"):
                i += 1
                while i < n and "-->" not in buf[-1]:
                    buf.append(lines[i])
                    i += 1
            else:
                i += 1
                while i < n and lines[i].strip() and not _HEADING_RE.match(lines[i]) and not _FENCE_RE.match(lines[i]):
                    buf.append(lines[i])
                    i += 1
            raw = "\n".join(buf)
            blocks.append(Block(len(blocks), "html", raw, translatable=False))
            continue

        if "|" in line and i + 1 < n and _TABLE_SEP_RE.match(lines[i + 1]):
            buf = [line, lines[i + 1]]
            i += 2
            while i < n and lines[i].strip() and "|" in lines[i]:
                buf.append(lines[i])
                i += 1
            raw = "\n".join(buf)
            blocks.append(Block(len(blocks), "table", raw, translatable=needs_translation(raw)))
            continue

        if line.lstrip().startswith(">"):
            buf = [line]
            i += 1
            while i < n and lines[i].lstrip().startswith(">"):
                buf.append(lines[i])
                i += 1
            raw = "\n".join(buf)
            blocks.append(Block(len(blocks), "blockquote", raw, translatable=needs_translation(raw)))
            continue

        if _LIST_RE.match(line):
            buf = [line]
            i += 1
            while i < n:
                nxt = lines[i]
                if not nxt.strip():
                    if i + 1 < n and (_LIST_RE.match(lines[i + 1]) or lines[i + 1].startswith("  ")):
                        buf.append(nxt)
                        i += 1
                        continue
                    break
                if _FENCE_RE.match(nxt) or _HEADING_RE.match(nxt):
                    break
                if _LIST_RE.match(nxt) or nxt.startswith("  ") or nxt.startswith("\t"):
                    buf.append(nxt)
                    i += 1
                else:
                    break
            raw = "\n".join(buf).rstrip()
            blocks.append(Block(len(blocks), "list", raw, translatable=needs_translation(raw)))
            continue

        buf = [line]
        i += 1
        while i < n:
            nxt = lines[i]
            if not nxt.strip():
                break
            if len(buf) == 1 and re.fullmatch(r"\s*={3,}\s*", nxt):
                title = buf[0].strip()
                blocks.append(
                    Block(
                        len(blocks),
                        "heading",
                        f"# {title}",
                        translatable=needs_translation(title),
                        level=1,
                        anchor=slugify(title, anchors),
                    )
                )
                buf = []
                i += 1
                break
            if len(buf) == 1 and re.fullmatch(r"\s*-{3,}\s*", nxt):
                title = buf[0].strip()
                blocks.append(
                    Block(
                        len(blocks),
                        "heading",
                        f"## {title}",
                        translatable=needs_translation(title),
                        level=2,
                        anchor=slugify(title, anchors),
                    )
                )
                buf = []
                i += 1
                break
            if (
                _FENCE_RE.match(nxt)
                or _HEADING_RE.match(nxt)
                or _LIST_RE.match(nxt)
                or nxt.lstrip().startswith(">")
                or _HTML_OPEN_RE.match(nxt)
            ):
                break
            if "|" in nxt and i + 1 < n and _TABLE_SEP_RE.match(lines[i + 1]):
                break
            buf.append(nxt)
            i += 1
        if buf:
            raw = "\n".join(buf)
            blocks.append(Block(len(blocks), "paragraph", raw, translatable=needs_translation(raw)))

    return blocks


def block_hash(block: Block) -> str:
    return hashlib.sha256(f"{block.kind}\0{block.text.strip()}".encode("utf-8")).hexdigest()


def _make_batches(blocks: list[Block], max_chars: int = 2400, max_items: int = 10) -> list[list[Block]]:
    batches: list[list[Block]] = []
    cur: list[Block] = []
    cur_chars = 0
    for blk in blocks:
        blen = len(blk.text)
        if cur and (cur_chars + blen > max_chars or len(cur) >= max_items):
            batches.append(cur)
            cur = []
            cur_chars = 0
        cur.append(blk)
        cur_chars += blen
    if cur:
        batches.append(cur)
    return batches


def _format_batch(batch: list[Block]) -> str:
    return "\n\n".join(f'<b id="{blk.index}">\n{blk.text}\n</b>' for blk in batch)


def _parse_batch_response(raw: str) -> dict[int, str]:
    out: dict[int, str] = {}
    for match in _TAG_RE.finditer(raw):
        out[int(match.group(1))] = match.group(2).strip()
    return out
