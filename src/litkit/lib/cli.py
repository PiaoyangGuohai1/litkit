"""litkit lib：管理一个文献库（总表、检索式、一篇一个文件夹）。库的位置见 paths.find()。"""

from __future__ import annotations

import argparse
import collections
import contextlib
import json

from . import catalog, files, harvest, paths
from .init import init as init_library

DOMAIN_NAMES = {"bio": "生信 / 生物", "ml": "机器学习", "math": "数学", "physics": "物理",
                "astro": "天文", "geo": "气象 / 海洋 / 地学", "materials": "材料", "chem": "化学",
                "cs": "计算机科学与系统", "general": "综合"}


def domains(rows: list[catalog.Row]) -> list[str]:
    custom = {row["domain"] for row in rows if row["domain"]} - DOMAIN_NAMES.keys()
    return [*DOMAIN_NAMES, *sorted(custom)]


def render() -> str:
    """生成 literature/INDEX.md：按领域、优先级分组的浏览视图。总表本身是 catalog.tsv。"""
    rows = catalog.read()
    lines = ["# 文献浏览视图", "",
             "由 `litkit lib render` 从 [catalog.tsv](catalog.tsv) 生成，不要手改。",
             "pdf、xml、md 列的 y 表示文件存在。code 列的仓库链接从草稿抽取，有待核对。", ""]
    lines += [stats_md(rows), ""]
    for dom in domains(rows):
        sub = [r for r in rows if r["domain"] == dom]
        if not sub:
            continue
        heading = f"{DOMAIN_NAMES[dom]}（{dom}，{len(sub)} 篇）" if dom in DOMAIN_NAMES else f"{dom}（{len(sub)} 篇）"
        lines += [f"## {heading}", ""]
        for pri in "ABC":
            part = [r for r in sub if r["priority"] == pri]
            if not part:
                continue
            lines += [f"### 优先级 {pri}（{len(part)}）", "",
                      "| key | 年 | 题目 | 主题 | 引用 | pdf | xml | md | code |", "|---|---|---|---|---|---|---|---|---|"]
            for r in sorted(part, key=lambda r: (-int(r["cited_by"] or 0))):
                link = f"[{r['key']}](papers/{r['key']}/draft.md)" if r["md"] else r["key"]
                code = " ".join(f"<{c}>" for c in r["code"].split(";") if c)
                title = r["title"].replace("|", "/")
                lines.append(f"| {link} | {r['year']} | {title} | {r['topics'].replace(';', ', ')} "
                             f"| {r['cited_by']} | {r['pdf']} | {r['xml']} | {r['md']} | {code} |")
            lines.append("")
    text = "\n".join(lines)
    (catalog.LIT / "INDEX.md").write_text(text, encoding="utf-8")
    return text


def stats_md(rows: list[catalog.Row]) -> str:
    c = collections.Counter((r["domain"], r["priority"]) for r in rows)
    out = ["| 领域 | A | B | C | 有 pdf | 有 xml | 有 md |", "|---|---|---|---|---|---|---|"]
    for dom in domains(rows):
        sub = [r for r in rows if r["domain"] == dom]
        if sub:
            out.append(f"| {dom} | {c[(dom, 'A')]} | {c[(dom, 'B')]} | {c[(dom, 'C')]} "
                       f"| {sum(1 for r in sub if r['pdf'])} | {sum(1 for r in sub if r['xml'])} | {sum(1 for r in sub if r['md'])} |")
    out.append(f"| **合计** | | | | {sum(1 for r in rows if r['pdf'])} / {len(rows)} "
               f"| {sum(1 for r in rows if r['xml'])} | {sum(1 for r in rows if r['md'])} |")
    return "\n".join(out)


def configure_parser(p: argparse.ArgumentParser) -> None:
    p.add_argument("--lib", help="文献库目录（含 catalog.tsv）；默认 $LITKIT_LIB 或从当前目录往上找")
    sub = p.add_subparsers(dest="lib_cmd", required=True)
    h = sub.add_parser("harvest", help="按 search/queries.tsv 检索 OpenAlex 并合并进总表")
    h.add_argument("--only", default="", help="只跑 qid 以此开头的检索式")
    h.add_argument("--refresh", action="store_true", help="联网刷新检索缓存，有失败的检索式时返回非零状态")
    sub.add_parser("init", help="在当前目录建空文献库 ./literature（或 --lib DIR）：总表、检索式、种子模板，补 .gitignore")
    sub.add_parser("seed", help="解析 search/seeds.tsv 里的必收文献")
    sub.add_parser("screen", help="按检索式的 anchor 正则初筛，写 screen 列")
    f = sub.add_parser("fetch", help="下载 OA PDF 到 papers/<key>/paper.pdf")
    f.add_argument("--priority", default="A", help="如 A 或 AB")
    f.add_argument("--domain", default="")
    f.add_argument("--limit", type=int, default=None, help="最多处理几篇；缺省 50，给了 --keys 时缺省不限")
    f.add_argument("--retry", action="store_true", help="重试之前失败的")
    f.add_argument("--workers", type=int, default=4, help="并发下载数")
    f.add_argument("--keys", help="只下这个文件里列的 key（每行一个，# 注释）；不看优先级和初筛")
    x = sub.add_parser("xml", help="取 PMC / Author Manuscript / Europe PMC PPR 全文 XML 到 papers/<key>/fulltext.xml")
    x.add_argument("--priority", default="A")
    x.add_argument("--limit", type=int, default=200)
    x.add_argument("--retry", action="store_true", help="重试之前确认无全文 XML 的条目")
    x.add_argument("--workers", type=int, default=4, help="并发数")
    x.add_argument("--keys", help="只取这个文件里列的 key")
    sp = sub.add_parser("supp", help="补充材料和源数据：默认只发现，写 supplements.tsv；--download 只下点名的 key")
    sp.add_argument("keys", nargs="*")
    sp.add_argument("--priority", default="A")
    sp.add_argument("--download", action="store_true")
    sub.add_parser("resources", help="从 papers/*/draft.md 抽代码 / 数据链接到 resources.tsv")
    sub.add_parser("sync", help="按磁盘实况重算文件列")
    sub.add_parser("worklist", help="下载失败的写 manual_download.tsv，供人工下载")
    sub.add_parser("render", help="生成 INDEX.md")
    sub.add_parser("stats", help="打印统计")
    m = sub.add_parser("migrate", help="旧布局（pdf/ md/ supp/ bundles/ figures/）搬进 papers/<key>/，幂等")
    m.add_argument("--dry-run", action="store_true")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="litkit lib", description=__doc__)
    configure_parser(parser)
    code = run(parser.parse_args(argv))
    if code:
        raise SystemExit(code)
    return 0


def run(a: argparse.Namespace) -> int:
    lit = paths.find(a.lib)
    if a.lib_cmd == "init":
        print(json.dumps(init_library(lit), ensure_ascii=False, indent=1))
        return 0
    if not (lit / "catalog.tsv").exists():  # 不在库里就停，免得在随便哪个目录建出 literature/
        raise SystemExit(f"这里不是文献库（{lit} 里没有 catalog.tsv）。到库目录里运行，或 --lib DIR，或先 litkit lib init")
    paths.configure(lit)
    # 会改 catalog.tsv 的命令串行跑；只读的（resources、worklist、render、stats）不拿锁
    writes = a.lib_cmd in {"harvest", "seed", "screen", "fetch", "xml", "supp", "sync", "migrate"}
    with catalog.locked() if writes else contextlib.nullcontext():
        return _run(a)


def _run(a: argparse.Namespace) -> int:
    if a.lib_cmd == "harvest":
        res = harvest.harvest(a.only, refresh=a.refresh)
    elif a.lib_cmd == "seed":
        res = harvest.seed()
    elif a.lib_cmd == "screen":
        res = harvest.screen()
    elif a.lib_cmd == "fetch":
        res = files.fetch(a.priority, a.domain, a.limit, a.retry, a.workers, files.read_keys(a.keys))
    elif a.lib_cmd == "xml":
        res = files.fetch_xml(a.priority, a.limit, files.read_keys(a.keys), a.retry, a.workers)
    elif a.lib_cmd == "supp":
        res = files.supp(a.keys, a.priority, a.download)
    elif a.lib_cmd == "resources":
        res = {"links": files.resources()}
    elif a.lib_cmd == "worklist":
        res = {"manual": files.worklist(), "file": str(files.MANUAL)}
    elif a.lib_cmd == "sync":
        files.sync()
        res = {"ok": True}
    elif a.lib_cmd == "render":
        render()
        res = {"ok": True}
    elif a.lib_cmd == "migrate":
        res = files.migrate(a.dry_run)
    else:
        print(stats_md(catalog.read()))
        return 0
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 1 if a.lib_cmd == "harvest" and -1 in res.values() else 0


if __name__ == "__main__":
    main()
