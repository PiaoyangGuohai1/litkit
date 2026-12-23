"""Patch missing ToUnicode mappings on TeX CMEX large math symbol fonts in PyMuPDF documents."""

from __future__ import annotations

import re
from typing import Any

GLYPHS = {
    "parenleft": "(", "parenright": ")", "bracketleft": "[", "bracketright": "]",
    "floorleft": "⌊", "floorright": "⌋", "ceilingleft": "⌈", "ceilingright": "⌉",
    "braceleft": "{", "braceright": "}", "angbracketleft": "⟨", "angbracketright": "⟩",
    "slash": "/", "backslash": "\\", "bar": "|", "vextendsingle": "|", "vextenddouble": "‖",
    "parenlefttp": "⎛", "parenleftex": "⎜", "parenleftbt": "⎝",
    "parenrighttp": "⎞", "parenrightex": "⎟", "parenrightbt": "⎠",
    "bracketlefttp": "⎡", "bracketleftex": "⎢", "bracketleftbt": "⎣",
    "bracketrighttp": "⎤", "bracketrightex": "⎥", "bracketrightbt": "⎦",
    "bracelefttp": "⎧", "braceleftmid": "⎨", "braceleftbt": "⎩",
    "bracerighttp": "⎫", "bracerightmid": "⎬", "bracerightbt": "⎭", "braceex": "⎪",
    "arrowvertex": "⏐", "arrowbt": "↓", "arrowtp": "↑", "arrowdbltp": "⇑", "arrowdblbt": "⇓", "arrowdblvertex": "‖",
    "bracehtipdownleft": "╭", "bracehtipdownright": "╮", "bracehtipupleft": "╰", "bracehtipupright": "╯",
    "radical": "√", "radicalbt": "⎷", "radicalvertex": "│", "radicaltp": "┌",
    "summation": "∑", "product": "∏", "coproduct": "∐", "integral": "∫", "contintegral": "∮",
    "union": "⋃", "intersection": "⋂", "unionmulti": "⨄", "unionsq": "⨆",
    "logicaland": "⋀", "logicalor": "⋁", "circledot": "⨀", "circleplus": "⨁", "circlemultiply": "⨂",
    "hatwide": "ˆ", "hatwider": "ˆ", "hatwidest": "ˆ", "tildewide": "˜", "tildewider": "˜", "tildewidest": "˜",
}
SUFFIX = re.compile(r"(?:big|Big|bigg|Bigg|text|display)$")

OMX = (
    "parenleftbig parenrightbig bracketleftbig bracketrightbig floorleftbig floorrightbig ceilingleftbig ceilingrightbig "
    "braceleftbig bracerightbig angbracketleftbig angbracketrightbig vextendsingle vextenddouble slashbig backslashbig "
    "parenleftBig parenrightBig parenleftbigg parenrightbigg bracketleftbigg bracketrightbigg floorleftbigg floorrightbigg "
    "ceilingleftbigg ceilingrightbigg braceleftbigg bracerightbigg angbracketleftbigg angbracketrightbigg slashbigg backslashbigg "
    "parenleftBigg parenrightBigg bracketleftBigg bracketrightBigg floorleftBigg floorrightBigg ceilingleftBigg ceilingrightBigg "
    "braceleftBigg bracerightBigg angbracketleftBigg angbracketrightBigg slashBigg backslashBigg slashBig backslashBig "
    "parenlefttp parenrighttp bracketlefttp bracketrighttp bracketleftbt bracketrightbt bracketleftex bracketrightex "
    "bracelefttp bracerighttp braceleftbt bracerightbt braceleftmid bracerightmid braceex arrowvertex "
    "parenleftbt parenrightbt parenleftex parenrightex angbracketleftBig angbracketrightBig unionsqtext unionsqdisplay "
    "contintegraltext contintegraldisplay circledottext circledotdisplay circleplustext circleplusdisplay circlemultiplytext circlemultiplydisplay "
    "summationtext producttext integraltext uniontext intersectiontext unionmultitext logicalandtext logicalortext "
    "summationdisplay productdisplay integraldisplay uniondisplay intersectiondisplay unionmultidisplay logicalanddisplay logicalordisplay "
    "coproducttext coproductdisplay hatwide hatwider hatwidest tildewide tildewider tildewidest "
    "bracketleftBig bracketrightBig floorleftBig floorrightBig ceilingleftBig ceilingrightBig braceleftBig bracerightBig "
    "radicalbig radicalBig radicalbigg radicalBigg radicalbt radicalvertex radicaltp arrowdblvertex "
    "arrowtp arrowbt bracehtipdownleft bracehtipdownright bracehtipupleft bracehtipupright arrowdbltp arrowdblbt"
).split()


def to_unicode(name: str) -> str | None:
    if name in GLYPHS:
        return GLYPHS[name]
    return GLYPHS.get(SUFFIX.sub("", name))


def _differences(doc: Any, xref: int) -> dict[int, str]:
    kind, value = doc.xref_get_key(xref, "Encoding")
    if kind == "xref":
        kind, value = doc.xref_get_key(int(value.split()[0]), "Differences")
    elif kind == "dict":
        match = re.search(r"/Differences\s*(\[.*?\])", value, re.S)
        kind, value = ("array", match.group(1)) if match else ("null", "")
    if kind != "array":
        return {}
    out: dict[int, str] = {}
    code = 0
    for token in re.findall(r"/[^\s/\[\]]+|\d+", value):
        if token.startswith("/"):
            out[code] = token[1:]
            code += 1
        else:
            code = int(token)
    return out


def _builtin(doc: Any, xref: int) -> dict[int, str]:
    try:
        buffer = doc.extract_font(xref)[3]
    except Exception:  # noqa: BLE001
        return {}
    return {
        int(code): name.decode("latin-1")
        for code, name in re.findall(rb"dup (\d+) /(\S+) put", buffer or b"")
    }


def _existing_map(doc: Any, xref: int) -> dict[int, str]:
    kind, value = doc.xref_get_key(xref, "ToUnicode")
    if kind != "xref":
        return {}
    text = doc.xref_stream(int(value.split()[0])).decode("latin-1")
    out: dict[int, str] = {}
    for block in re.findall(r"beginbfchar(.*?)endbfchar", text, re.S):
        for code, uni in re.findall(r"<([0-9A-Fa-f]{2})>\s*<([0-9A-Fa-f]+)>", block):
            out[int(code, 16)] = bytes.fromhex(uni).decode("utf-16-be", "replace")
    for block in re.findall(r"beginbfrange(.*?)endbfrange", text, re.S):
        for lo, hi, start in re.findall(
            r"<([0-9A-Fa-f]{2})>\s*<([0-9A-Fa-f]{2})>\s*<([0-9A-Fa-f]{4})>", block
        ):
            for offset, code in enumerate(range(int(lo, 16), int(hi, 16) + 1)):
                out[code] = chr(int(start, 16) + offset)
    return out


def _broken(char: str) -> bool:
    return all(0xE000 <= ord(c) <= 0xF8FF or c == "\ufffd" for c in char)


def _cmap(mapping: dict[int, str]) -> bytes:
    rows = sorted(mapping.items())
    chunks = []
    for start in range(0, len(rows), 100):
        part = rows[start : start + 100]
        lines = "\n".join(f"<{code:02X}> <{u.encode('utf-16-be').hex().upper()}>" for code, u in part)
        chunks.append(f"{len(part)} beginbfchar\n{lines}\nendbfchar")
    return (
        "/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n"
        "/CMapName /TeX-OMX-UCS def\n/CMapType 2 def\n"
        "1 begincodespacerange\n<00> <FF>\nendcodespacerange\n"
        + "\n".join(chunks)
        + "\nendcmap\nCMapName currentdict /CMap defineresource pop\nend\nend\n"
    ).encode("ascii")


def fix_tex_fonts(doc: Any) -> dict[str, int]:
    """Patch CMEX Type1 fonts inside a PyMuPDF document in place."""
    seen: set[int] = set()
    fonts = 0
    codes = 0
    for page in doc:
        for xref, _ext, kind, base, *_ in page.get_fonts(full=True):
            if xref in seen or kind != "Type1" or not re.search(r"(?:^|\+)CMEX\d+$", base):
                continue
            seen.add(xref)
            names = {code: name for code, name in enumerate(OMX)}
            names.update(_builtin(doc, xref))
            names.update(_differences(doc, xref))
            current = _existing_map(doc, xref)
            merged = {code: u for code, u in current.items() if not _broken(u)}
            added = 0
            for code, name in names.items():
                if code in merged:
                    continue
                uni = to_unicode(name)
                if uni:
                    merged[code] = uni
                    added += 1
            if not added:
                continue
            stream = doc.get_new_xref()
            doc.update_object(stream, "<<>>")
            doc.update_stream(stream, _cmap(merged))
            doc.xref_set_key(xref, "ToUnicode", f"{stream} 0 R")
            fonts += 1
            codes += added
    return {"fonts": fonts, "codes": codes}
