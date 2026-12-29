"""`litkit lib init`：在一个项目里建空文献库。"""

from __future__ import annotations

from pathlib import Path

from . import catalog

QUERIES_HEADER = ["qid", "domain", "topic", "priority", "sort", "n", "from_year", "anchor", "query"]
SEEDS_HEADER = ["id", "domain", "topic", "priority", "key", "note"]
GITIGNORE = [
    "# litkit 文献库：原文、补充、阅读包、图片截图、检索缓存不进 git",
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

- `queries.tsv`：检索式，一行一条。列：`qid`（唯一，前缀可用于 `harvest --only`）、`domain`（bio ml math physics astro geo
  materials chem）、`topic`（自拟标签）、`priority`（A 核心 / B 相关 / C 参考）、`sort`（relevance、recent 或 cited）、`n`（取几条）、
  `from_year`（可空）、`anchor`（初筛正则，题名 + 摘要要命中；可空）、`query`（OpenAlex 题名摘要检索式，支持 AND OR 引号）。
- `seeds.tsv`：必收文献。`id` 写 DOI、`arXiv:ID` 或 `title:题名`；`key` 可空（空就自动生成，生成后不改）。

然后：`litkit lib seed && litkit lib harvest && litkit lib screen && litkit lib fetch --priority A`。
"""


def init(lit: Path) -> dict[str, object]:
    """建 catalog.tsv、search/queries.tsv、search/seeds.tsv、papers/；项目根（lit 的上一级）的 .gitignore 补规则。已有的不动。"""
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
    return {"library": str(lit), "created": created,
            "agents_md_line": f"- 文献检索、下载、文献库用 `litkit`（库在 `{rel}/`，`litkit lib …`）。"}
