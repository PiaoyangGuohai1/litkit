"""Initialize an empty project literature library (`catalog.tsv`, `search/`, `papers/`, `.gitignore`)."""

from __future__ import annotations

from pathlib import Path

from . import catalog

QUERIES_HEADER = ["qid", "domain", "topic", "priority", "sort", "n", "from_year", "anchor", "query"]
SEEDS_HEADER = ["id", "domain", "topic", "priority", "key", "note"]
GITIGNORE = [
    "# litkit project literature library: large binaries & caches stay out of git",
    "{lib}/cache/",
    "{lib}/catalog.lock",
    "{lib}/papers/*/paper.pdf",
    "{lib}/papers/*/fulltext.xml",
    "{lib}/papers/*/supp/",
    "{lib}/papers/*/bundle/",
    "{lib}/papers/*/figures/*.png",
    "{lib}/papers/*/figures/*.jpg",
]
SEARCH_README = """# search/

- `queries.tsv`: one OpenAlex query per line (`qid`, `domain`, `topic`, `priority` A/B/C, `sort` relevance|cited, `n`, `from_year`, `anchor` regex, `query`).
- `seeds.tsv`: required seed papers (`id`: DOI, `arXiv:ID`, or `title:Title`; optional fixed `key`).

Workflow:
```sh
litkit lib seed && litkit lib harvest && litkit lib screen && litkit lib fetch --priority A
```
"""


def init(lit: Path) -> dict[str, object]:
    created: list[str] = []
    lit.mkdir(parents=True, exist_ok=True)
    if not (lit / "catalog.tsv").exists():
        catalog.write([], lit / "catalog.tsv")
        created.append("catalog.tsv")
    (lit / "search").mkdir(exist_ok=True)
    (lit / "papers").mkdir(exist_ok=True)
    for name, header in (("queries.tsv", QUERIES_HEADER), ("seeds.tsv", SEEDS_HEADER)):
        p = lit / "search" / name
        if not p.exists():
            p.write_text("\t".join(header) + "\n", encoding="utf-8")
            created.append(f"search/{name}")
    if not (lit / "search" / "README.md").exists():
        (lit / "search" / "README.md").write_text(SEARCH_README, encoding="utf-8")
        created.append("search/README.md")
    gi = lit.parent / ".gitignore"
    have = gi.read_text(encoding="utf-8").splitlines() if gi.exists() else []
    rel = lit.name
    want = [line.format(lib=rel) for line in GITIGNORE]
    missing = [line for line in want if line not in have]
    if [m for m in missing if not m.startswith("#")]:
        with gi.open("a", encoding="utf-8") as fh:
            fh.write(("\n" if have and have[-1] else "") + "\n".join(missing) + "\n")
        created.append(f"../.gitignore (+{len(missing)})")
    return {"library": str(lit), "created": created}
