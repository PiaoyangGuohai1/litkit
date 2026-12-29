"""文件层：下载 OA PDF、转草稿 md、从 md 抽代码 / 数据链接、按磁盘实况回写总表。

每篇一个文件夹 literature/papers/<key>/：paper.pdf、draft.md、supp/、bundle/、figures/、card.md。
"""

from __future__ import annotations

import csv
import json
import re
import subprocess
import sys
import tempfile
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from .. import client
from . import catalog, salvage
from .catalog import LIT, Row

PAPERS = LIT / "papers"


def pdir(key: str) -> Path:
    return PAPERS / key


def pdf_of(key: str) -> Path:
    return PAPERS / key / "paper.pdf"


def md_of(key: str) -> Path:
    return PAPERS / key / "draft.md"


def _nonempty(d: Path) -> bool:
    return d.is_dir() and any(d.iterdir())


RESOURCES = LIT / "resources.tsv"


def pdf_complete(data: bytes) -> bool:
    """%PDF- 开头，且最后 2 KB 里有 %%EOF。断流截断的文件过不了。"""
    return data.startswith(b"%PDF-") and b"%%EOF" in data[-2048:]


MIN_TEXT = 200  # 前两页至少这么多字符才算有文字层


def pdf_has_text(path: Path) -> bool:
    """检查前两页能否抽出文字，排除头尾齐全但内容流损坏的 PDF。

    没文字层但页面是图片的（扫描版老文献）放行，交给 pdf_to_md 的 OCR。没装 poppler 时不拦。
    """
    try:
        out = subprocess.run(["pdftotext", "-l", "2", str(path), "-"], capture_output=True, text=True, timeout=60)
        if len("".join(out.stdout.split())) >= MIN_TEXT:
            return True
        # 保留只有整页图片的扫描件供 OCR 处理。
        imgs = subprocess.run(["pdfimages", "-l", "2", "-list", str(path)], capture_output=True, text=True, timeout=60)
        return len(imgs.stdout.strip().splitlines()) > 2  # 前两行是表头
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return True


def _first_pages_text(path: Path) -> str:
    try:
        out = subprocess.run(["pdftotext", "-l", "2", str(path), "-"], capture_output=True, text=True, timeout=60)
        return out.stdout
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return ""


def _first_page_text(path: Path) -> str:
    try:
        return subprocess.run(["pdftotext", "-l", "1", str(path), "-"], capture_output=True, text=True, timeout=60).stdout
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return ""


def _save_pdf(data: bytes, dest: Path, title: str = "", author: str = "") -> str:
    """补救渠道下的再核两次，否则当作别的论文丢掉：前两页要含题名一半以上的实词（title）；
    第一页要有第一作者的姓（author，见 salvage.author_on_page）。"""
    tmp = dest.with_suffix(".part")
    tmp.write_bytes(data)
    if not pdf_has_text(tmp):
        tmp.unlink()
        return "no_text"
    if title and not salvage.title_match(title, _first_pages_text(tmp)):
        tmp.unlink()
        return "title_mismatch"
    if author and not salvage.author_on_page(author, _first_page_text(tmp)):
        tmp.unlink()
        return "author_mismatch"
    tmp.replace(dest)
    return "ok"


def _fetch_one(r: Row) -> str:
    """先 core 的 oa_fetch（PMC 开放数据桶 → OpenAlex 自存 PDF → OA 位置，按域名选出口），再 arXiv ID、bioRxiv DOI
    直链，最后 salvage.py 的补救渠道。都要过文字层检查；补救渠道下的还要核题名。放进 papers/<key>/。"""
    dest = pdf_of(r["key"])
    dest.parent.mkdir(parents=True, exist_ok=True)
    status = "no_id"
    ident = r["doi"] or r["pmid"]
    if ident:
        with tempfile.TemporaryDirectory() as tmp:
            try:
                res = client.oa_fetch([ident], outdir=tmp, download_pdf=True)
            except Exception as exc:  # noqa: BLE001  一篇出错不拖垮整批
                return f"error:{type(exc).__name__}"
            rec = (res.get("records") or [{}])[0]
            path = rec.get("pdf_path")
            if path and Path(path).exists():
                status = _save_pdf(Path(path).read_bytes(), dest)
                if status == "ok":
                    return f"ok:{rec.get('pdf_via') or ''}"
            else:
                status = str(rec.get("pdf_error") or rec.get("pdf_status") or res.get("status") or "not_available")
    direct = []
    if r["arxiv"]:
        direct.append(f"https://arxiv.org/pdf/{r['arxiv']}")
    if r["doi"].startswith(("10.1101/", "10.64898/")):
        direct.append(f"https://www.biorxiv.org/content/{r['doi']}v1.full.pdf")
        direct.append(f"https://www.biorxiv.org/content/{r['doi']}.full.pdf")
    for url in direct:
        data = salvage.download(url)  # 按主机限速：bioRxiv 连续请求会 429
        if data is not None:
            s2 = _save_pdf(data, dest)
            if s2 == "ok":
                return "ok:direct"
            status = s2
    # 补救渠道（salvage.py 的顺序）；预印本在状态里标出来，免得当正式版引用页码、图号
    for channel, url, preprint in salvage.candidates(r):
        data = salvage.download(url)
        if data is None:
            continue
        s3 = _save_pdf(data, dest, title=r["title"], author=r["first_author"])
        if s3 == "ok":
            return f"ok:{channel}" + (":preprint" if preprint else "")
        status = s3
    return status


def read_keys(path: str | None) -> set[str] | None:
    """--keys 文件：每行一个 key，# 后是注释。给了就只处理这些，不看优先级和初筛。"""
    if not path:
        return None
    text = Path(path).read_text(encoding="utf-8")
    return {line.split("#", 1)[0].strip() for line in text.splitlines()} - {""}


def fetch(priority: str = "A", domain: str = "", limit: int | None = None, retry: bool = False,
          workers: int = 4, keys: set[str] | None = None) -> dict[str, int]:
    """limit 缺省：给了 keys 就全处理，否则 50 篇。截断了就在结果里写 remaining（还剩几篇没处理），不悄悄丢。"""
    if limit is None and keys is None:
        limit = 50
    rows = catalog.read()
    stats: dict[str, int] = {}
    if keys is not None:
        unknown = keys - {r["key"] for r in rows}
        if unknown:
            raise SystemExit(f"总表里没有这些 key：{sorted(unknown)[:10]}")
        todo = [r for r in rows if r["key"] in keys and not pdf_of(r["key"]).exists()
                and (retry or not r["fetch_status"])]
    else:
        todo = [r for r in rows if r["priority"] in priority and (not domain or r["domain"] == domain)
                and r["screen"] in ("", "auto_pass", "keep")
                and not pdf_of(r['key']).exists() and (retry or not r["fetch_status"])]
    todo.sort(key=lambda r: (xml_of(r["key"]).exists(), r["qids"].split(";")[0] != "seed", -int(r["cited_by"] or 0)))  # 无全文XML优先，再按种子与引用
    batch = todo if limit is None else todo[:limit]
    with ThreadPoolExecutor(max_workers=workers) as pool:  # 只有主线程写总表
        futures = {pool.submit(_fetch_one, r): r for r in batch}
        for fut in as_completed(futures):
            r = futures[fut]
            try:
                status = fut.result()
            except Exception as exc:  # noqa: BLE001
                status = f"error:{type(exc).__name__}"
            r["fetch_status"] = status
            head = status.split(":")[0]
            stats[head] = stats.get(head, 0) + 1
            catalog.write(rows)  # 每篇落盘，中断不丢
    sync(rows)
    if len(todo) > len(batch):
        stats["remaining"] = len(todo) - len(batch)  # 被 --limit 截掉的，下次再跑会接着下
    return stats


PATTERNS = {
    "github": r"https?://(?:www\.)?github\.com/[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+",
    "gitlab": r"https?://(?:www\.)?gitlab\.com/[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+",
    "zenodo": r"(?:10\.5281/zenodo\.\d+|zenodo\.org/records?/\d+)",
    "figshare": r"(?:10\.6084/m9\.figshare\.\d+|figshare\.com/[^\s)\]]+)",
    "geo": r"\bGSE\d{4,7}\b",
    "sra": r"\b(?:SRP|PRJNA)\d{5,9}\b",
    "arrayexpress": r"\bE-MTAB-\d{3,6}\b",
    "cngb": r"\b(?:CNP|STDS)\d{7}\b",
    "gsa": r"\b(?:CRA|HRA)\d{6}\b",
    "pypi": r"pypi\.org/project/[A-Za-z0-9_.\-]+",
}


def resources() -> int:
    """从草稿 md 抽链接。草稿表格会错位，结果只作线索，用前回原文核。"""
    out: list[list[str]] = []
    for md in sorted(PAPERS.glob("*/draft.md")):
        text = md.read_text(encoding="utf-8", errors="ignore")
        seen = set()
        for kind, pat in PATTERNS.items():
            for m in re.finditer(pat, text):
                val = m.group(0).rstrip(".,;)")
                if (kind, val.lower()) in seen:
                    continue
                seen.add((kind, val.lower()))
                ctx = re.sub(r"\s+", " ", text[max(0, m.start() - 80): m.end() + 40])
                out.append([md.parent.name, kind, val, ctx, "draft_md"])
    with RESOURCES.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh, delimiter="\t", lineterminator="\n")
        w.writerow(["key", "kind", "value", "context", "source"])
        w.writerows(out)
    sync()
    return len(out)


def sync(rows: list[Row] | None = None) -> None:
    """pdf / md / bundle / supp / code / data 列按磁盘和 resources.tsv 重算。"""
    rows = rows if rows is not None else catalog.read()
    res: dict[str, dict[str, set[str]]] = {}
    if RESOURCES.exists():
        with RESOURCES.open(newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh, delimiter="\t"):
                slot = "code" if r["kind"] in ("github", "gitlab", "pypi") else "data"
                res.setdefault(r["key"], {"code": set(), "data": set()})[slot].add(r["value"])
    for r in rows:
        k = r["key"]
        d = pdir(k)
        r["pdf"] = "y" if pdf_of(k).exists() else ""
        r["md"] = "y" if md_of(k).exists() else ""
        r["xml"] = "y" if xml_of(k).exists() else ""
        r["bundle"] = "y" if _nonempty(d / "bundle") else ""
        r["supp"] = "y" if _nonempty(d / "supp") else ""
        idx = d / "figures" / "index.tsv"  # 图片描述由另一条流程写，约定以 index.tsv 非空为准
        r["figures"] = "y" if idx.exists() and idx.stat().st_size > 0 else ""
        if k in res:
            r["code"] = ";".join(sorted(res[k]["code"])[:3])
            r["data"] = ";".join(sorted(res[k]["data"])[:5])
        if r["pdf"] and r["fetch_status"] in ("", "no_candidate"):
            r["fetch_status"] = "ok"
    catalog.write(rows)


def migrate(dry_run: bool = False) -> dict[str, int]:
    """旧布局（pdf/<key>.pdf、md/<key>.md、supp/<key>/、bundles/<key>/、figures/<key>/）搬进 papers/<key>/。

    幂等：目标已存在就跳过并计 conflict，不覆盖；旧目录搬空了才删。
    """
    moves = [(LIT / "pdf", "*.pdf", "paper.pdf"), (LIT / "md", "*.md", "draft.md"),
             (LIT / "supp", "*", "supp"), (LIT / "bundles", "*", "bundle"), (LIT / "figures", "*", "figures")]
    stats = {"moved": 0, "conflict": 0}
    for old, pattern, target in moves:
        if not old.is_dir():
            continue
        for src in sorted(old.glob(pattern)):
            if src.name.startswith("."):
                continue
            key = src.stem if src.is_file() else src.name
            dest = pdir(key) / target
            if dest.exists():
                stats["conflict"] += 1
                continue
            if not dry_run:
                dest.parent.mkdir(parents=True, exist_ok=True)
                src.rename(dest)
            stats["moved"] += 1
        if not dry_run:
            for junk in old.glob(".DS_Store"):
                junk.unlink()
            if not any(old.iterdir()):
                old.rmdir()
    if not dry_run:
        sync()
    return stats


MANUAL = LIT / "manual_download.tsv"
REASONS = {  # fetch_status 开头 → 给人看的原因和建议
    "not_available": "没找到开放获取 PDF（可能要订阅）",
    "no_candidate": "没有可试的 PDF 地址",
    "oa_fetch_crash": "下载中途断流",
    "oa_fetch_bad_json": "下载工具出错",
    "http_error": "网站拒绝或超时",
    "not_pdf": "拿到的是网页（登录 / 验证页），不是 PDF",
    "truncated": "PDF 不完整（被截断）",
    "slow": "线路太慢被放弃",
    "ok": "记录为成功但文件不在，重下",
    "title_mismatch": "渠道给的 PDF 题名对不上（多半是别的论文），换个来源下",
    "no_text": "PDF 既没文字层也没页面图片（多半是出版商给的空壳），换个来源下",
}


def worklist() -> int:
    """下载失败、要人工补的写 manual_download.tsv：缺全文（既无 PDF 也无 XML）排前面，已有全文 XML 的标明供按需补图。"""
    rows = [r for r in catalog.read() if r["fetch_status"] and not pdf_of(r["key"]).exists()]
    rows.sort(key=lambda r: (bool(r["xml"] or xml_of(r["key"]).exists()),
                             catalog.PRIORITY_ORDER.get(r["priority"], 9),
                             -int(r["cited_by"] or 0)))
    with MANUAL.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh, delimiter="\t", lineterminator="\n")
        w.writerow(["key", "priority", "domain", "year", "cited_by", "title", "open_url", "doi", "pmcid", "arxiv",
                    "oa_status", "reason", "fetch_status", "save_to"])
        for r in rows:
            head = r["fetch_status"].split("|")[0].split(":")[0]
            has_xml = bool(r["xml"] or xml_of(r["key"]).exists())
            reason = REASONS.get(head, head)
            if has_xml:
                reason = f"[已有全文XML] {reason}"
            url = (f"https://arxiv.org/abs/{r['arxiv']}" if r["arxiv"]
                   else f"https://pmc.ncbi.nlm.nih.gov/articles/PMC{r['pmcid'].removeprefix('PMC')}/" if r["pmcid"]
                   else f"https://doi.org/{r['doi']}" if r["doi"] else "")
            w.writerow([r["key"], r["priority"], r["domain"], r["year"], r["cited_by"], r["title"], url, r["doi"],
                        r["pmcid"], r["arxiv"], r["oa_status"], reason, r["fetch_status"],
                        f"literature/papers/{r['key']}/paper.pdf"])
    return len(rows)


def xml_of(key: str) -> Path:
    return PAPERS / key / "fulltext.xml"


def _xml_miss_file() -> Path:
    return LIT / "cache" / "xml_unavailable.txt"


def _load_xml_missed() -> set[str]:
    p = _xml_miss_file()
    return {x.strip() for x in p.read_text(encoding="utf-8").splitlines() if x.strip()} if p.is_file() else set()


def _save_xml_missed(missed: set[str]) -> None:
    p = _xml_miss_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(sorted(missed)) + ("\n" if missed else ""), encoding="utf-8")


def _lit_cli(*args: str, timeout: int = 600) -> dict:
    """调 core 的 CLI（子进程，崩了不拖垮批处理），返回它的 JSON。"""
    cli = Path(__file__).resolve().parents[1] / "cli.py"
    out = subprocess.run([sys.executable, "-IB", str(cli), *args], capture_output=True, text=True, timeout=timeout)
    try:
        return json.loads(out.stdout)
    except json.JSONDecodeError:
        last = (out.stderr.strip().splitlines() or ["?"])[-1]
        return {"status": "error", "error": {"code": "crash", "message": last[:200]}}


def _epmc_resolve_xml(doi: str) -> tuple[str | None, str | None, str]:
    """按 DOI 查 Europe PMC：返回 (xml_text, backfilled_pmcid, status)。支持 PPR* 预印本全文 XML 与新入库 PMCID。"""
    q = urllib.parse.quote(f'DOI:"{doi}"')
    status_code, raw, err = client._http_get(
        f"{client.EPMC_XML}/search?format=json&resultType=core&query={q}", timeout=30.0
    )
    if err or status_code != 200 or not raw:
        return None, None, "transient_epmc_err"
    try:
        hits = ((json.loads(raw).get("resultList") or {}).get("result")) or []
    except json.JSONDecodeError:
        return None, None, "transient_epmc_err"
    if not hits:
        return None, None, "not_in_epmc"
    rec = hits[0]
    pmcid = client._normalize_pmcid(rec.get("pmcid"))
    if pmcid:
        xml_text, via, ferr, _ = client._fetch_xml(pmcid)
        if xml_text and "<body" in xml_text:
            return xml_text, pmcid, f"ok:{via}"
        return None, pmcid, "transient_err" if ferr and "no JATS body" not in ferr else "locked"
    if rec.get("source") == "PPR" and rec.get("inEPMC") == "Y" and rec.get("id"):
        salvage._polite("www.ebi.ac.uk")
        xs, xbody, xerr = client._http_get(f"{client.EPMC_XML}/{rec['id']}/fullTextXML", timeout=45.0)
        if not xerr and xs == 200 and "<body" in xbody:
            return xbody, None, "ok:epmc_ppr"
        if xerr:
            return None, None, "transient_epmc_err"
    return None, None, "not_in_epmc"


def _fetch_xml_one(r: Row) -> tuple[str, str | None]:
    """单篇取全文 JATS XML，返回 (status, backfilled_pmcid)。优先进程内调 client._fetch_xml，避免起 200 次子进程。"""
    dest = xml_of(r["key"])
    pmcid = client._normalize_pmcid(r["pmcid"])
    backfilled: str | None = None
    if not pmcid and r["pmid"]:
        _, resolved, rerr = client._resolve_pmcid(r["pmid"])
        if resolved:
            pmcid = backfilled = resolved
        elif rerr:
            return "transient_elink_err", None
        elif not r["doi"].startswith(("10.1101/", "10.64898/")):
            return "no_pmc", None
    if pmcid:
        xml_text, via, ferr, _ = client._fetch_xml(pmcid)
        if xml_text and "<body" in xml_text:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(xml_text, encoding="utf-8")
            return f"ok:{via or 'pmc'}", backfilled
        if ferr and "no JATS body" not in ferr:
            return "transient_err", backfilled
        return "locked", backfilled
    if r["doi"]:
        salvage._polite("www.ebi.ac.uk")
        xml_text, ep_pmcid, st = _epmc_resolve_xml(r["doi"])
        if xml_text:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(xml_text, encoding="utf-8")
        return st, ep_pmcid
    return "no_id", None


def fetch_xml(priority: str = "A", limit: int = 200, keys: set[str] | None = None,
              retry: bool = False, workers: int = 4) -> dict[str, int]:
    """取 PMC / NIH Author Manuscript / Europe PMC PPR 全文 XML，存 papers/<key>/fulltext.xml。

    原工具规定：有 XML 就不拿 PDF 代替；XML 正文比 PDF 草稿干净。已确认锁全文或不在库里的记入
    cache/xml_unavailable.txt，避免每次重跑白刷上百个旧锁库条目（--retry 可重刷）。
    """
    rows = catalog.read()
    missed = set() if retry else _load_xml_missed()
    new_missed = set(missed)

    def _eligible(r: Row) -> bool:
        if xml_of(r["key"]).exists() or r["key"] in missed:
            return False
        if keys is not None:
            return r["key"] in keys and bool(r["pmcid"] or r["pmid"] or r["doi"])
        if r["priority"] not in priority or r["screen"] not in ("", "auto_pass", "keep"):
            return False
        return bool(r["pmcid"] or r["pmid"] or r["doi"].startswith(("10.1101/", "10.64898/")))

    todo = [r for r in rows if _eligible(r)]
    todo.sort(key=lambda r: (r["qids"].split(";")[0] != "seed", -int(r["cited_by"] or 0)))
    batch = todo if keys is not None and limit == 200 else todo[:limit]
    stats: dict[str, int] = {}
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {pool.submit(_fetch_xml_one, r): r for r in batch}
        for fut in as_completed(futures):
            r = futures[fut]
            try:
                status, backfilled = fut.result()
            except Exception as exc:  # noqa: BLE001
                status, backfilled = f"error:{type(exc).__name__}", None
            if backfilled and not r["pmcid"]:
                r["pmcid"] = backfilled
            if status in {"locked", "not_in_epmc", "no_pmc", "no_id"}:
                new_missed.add(r["key"])
            stats[status] = stats.get(status, 0) + 1
    if new_missed != missed:
        _save_xml_missed(new_missed)
    sync(rows)
    if len(todo) > len(batch):
        stats["remaining"] = len(todo) - len(batch)
    return stats


SUPP_INDEX = LIT / "supplements.tsv"
SUPP_DOI_PREFIXES = ("10.1038/", "10.1007/", "10.1186/", "10.1016/", "10.5281/zenodo.")
SUPP_MAX_BYTES = 200 * 1024 * 1024


def supp(keys: list[str] | None = None, priority: str = "A", download: bool = False) -> dict[str, int]:
    """补充材料和源数据（core supplement-discover）。

    默认只发现，清单写 literature/supplements.tsv（进 git）。--download 只对点名的 key 下载到 papers/<key>/supp/；
    合计超过 200 MB 的（多半是 Zenodo 原始数据）不下，留给人决定挑哪个文件。
    """
    rows = catalog.read()
    if keys:
        todo = [r for r in rows if r["key"] in set(keys)]
    else:
        todo = [r for r in rows if r["priority"] in priority and r["doi"].startswith(SUPP_DOI_PREFIXES)
                and r["screen"] in ("", "auto_pass", "keep")]
    old = []
    if SUPP_INDEX.exists():
        with SUPP_INDEX.open(newline="", encoding="utf-8") as fh:
            old = [x for x in csv.DictReader(fh, delimiter="\t") if x["key"] not in {r["key"] for r in todo}]
    found: list[dict[str, str]] = []
    stats: dict[str, int] = {}
    for r in todo:
        res = _lit_cli("supplement-discover", "--id", r["doi"])
        recs = res.get("records") or []
        total = 0
        for x in recs:
            size = x.get("expected_bytes") or x.get("size_bytes")
            total += int(size or 0)
            found.append({"key": r["key"], "kind": x.get("artifact_kind") or "", "label": x.get("label") or "",
                          "resource_doi": x.get("resource_doi") or "", "url": x.get("source_url") or "",
                          "size_bytes": str(size or ""), "status": "listed"})
        status = res.get("status", "error") if recs else "none_found"
        if download and recs and keys:
            if total > SUPP_MAX_BYTES:
                status = "too_large_pick_files"
            else:
                dest = pdir(r["key"]) / "supp"
                dl = _lit_cli("supplement-discover", "--id", r["doi"], "--outdir", str(dest), "--download", timeout=1800)
                status = "downloaded" if dl.get("status") == "ok" else f"download_{dl.get('status')}"
                for x in found:
                    if x["key"] == r["key"]:
                        x["status"] = status
        stats[status] = stats.get(status, 0) + 1
    cols = ["key", "kind", "label", "resource_doi", "url", "size_bytes", "status"]
    with SUPP_INDEX.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, cols, delimiter="\t", lineterminator="\n", extrasaction="ignore")
        w.writeheader()
        w.writerows(old + found)
    sync()
    return stats
