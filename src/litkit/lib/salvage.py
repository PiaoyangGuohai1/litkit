"""oa-fetch 拿不到 PDF 时的补救渠道。

顺序（第一个下到合格 PDF 的就停）：bioRxiv 新前缀直链 → Europe PMC 按 DOI 查 → Unpaywall url_for_pdf →
Semantic Scholar openAccessPdf / externalIds.ArXiv → bioRxiv 找正式版对应的预印本 → arXiv 题名检索 →
落地页里的 citation_pdf_url。

每个候选带 preprint 标记：s2_arxiv、biorxiv_preprint、arxiv_title 拿到的是预印本，不是正式版，页码图号可能不同。
"""

from __future__ import annotations

import json
import re
import threading
import time
import unicodedata
import urllib.parse
from typing import Any

from .. import access, client, discover
from .catalog import Row

Candidate = tuple[str, str, bool]  # (渠道, PDF 地址, 是否预印本)

# 各主机两次请求的最小间隔（秒）。bioRxiv 连续请求很快 429；arXiv API 要求 3 s；S2 无 key 时约 1 次/秒
MIN_GAP = {"www.biorxiv.org": 3.0, "api.biorxiv.org": 1.0, "export.arxiv.org": 3.0, "arxiv.org": 1.0,
           "api.semanticscholar.org": 1.1, "api.unpaywall.org": 0.2, "www.ebi.ac.uk": 0.2}
_lock = threading.Lock()
_last: dict[str, float] = {}

_WORD = re.compile(r"[a-z0-9]+")
_STOP = {"a", "an", "the", "of", "for", "in", "on", "and", "to", "with", "by", "from", "via", "using", "at", "into"}


def polite(host: str) -> None:
    gap = MIN_GAP.get(host, 0.0)
    if not gap:
        return
    with _lock:  # 多线程共用：按主机排队，保证两次请求的开始时间至少相隔 gap
        wait = _last.get(host, 0.0) + gap - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last[host] = time.monotonic()


_polite = polite


def _get(url: str) -> tuple[int, str]:
    _polite(urllib.parse.urlparse(url).hostname or "")
    status, body, err = client._http_get(url, timeout=45.0)
    return (status, body) if not err else (status, "")


def _json(url: str) -> Any:
    status, body = _get(url)
    if status != 200 or not body:
        return None
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        return None


def _words(text: str) -> set[str]:
    return set(_WORD.findall(text.lower())) - _STOP


def _jaccard(a: str, b: str) -> float:
    wa, wb = _words(a), _words(b)
    return len(wa & wb) / len(wa | wb) if wa | wb else 0.0


def _fold(text: str) -> str:
    """小写、去掉重音（Šimić → simic），给姓名比对用。"""
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()


def surname(first_author: str) -> str:
    """总表 first_author 的姓：'Last, First' 取逗号前，否则取最后一个词。"""
    name = first_author.split(",")[0] if "," in first_author else (first_author.split() or [""])[-1]
    return _fold(name).strip(" .")


def author_on_page(first_author: str, text: str) -> bool:
    """只在第一页核对第一作者的姓，避免匹配到参考文献。
    没有文字层（扫描版）或总表没有作者时不拦。"""
    name = surname(first_author)
    if not text.strip() or len(name) < 2:
        return True
    return re.search(rf"(?<![a-z]){re.escape(name)}(?![a-z])", _fold(text)) is not None


def title_match(title: str, text: str, need: float = 0.5) -> bool:
    """下到的 PDF 前两页要包含题名一半以上的实词，防止渠道给的是别的论文。没有文字层（扫描版）不拦。"""
    words = _words(title)
    if not text.strip() or not words:
        return True
    return len(words & _words(text)) / len(words) >= need


def _biorxiv_pdf(doi: str) -> str:
    return f"https://www.biorxiv.org/content/{doi}v1.full.pdf"


def _europepmc(doi: str) -> list[str]:
    q = urllib.parse.quote(f'DOI:"{doi}"')
    data = _json(f"https://www.ebi.ac.uk/europepmc/webservices/rest/search?format=json&resultType=core&query={q}")
    out: list[str] = []
    for rec in ((data or {}).get("resultList") or {}).get("result") or []:
        for ft in ((rec.get("fullTextUrlList") or {}).get("fullTextUrl")) or []:
            url = ft.get("url") or ""
            if (ft.get("documentStyle") == "pdf" and ft.get("availabilityCode") in ("OA", "F")
                    and "pdf=render" not in url and "ptpmcrender" not in url):
                out.append(url)
    return out


def _unpaywall(doi: str) -> tuple[list[str], list[str]]:
    email = discover.unpaywall_email()
    if not email:
        return [], []
    data = _json(f"https://api.unpaywall.org/v2/{urllib.parse.quote(doi)}?email={urllib.parse.quote(email)}")
    pdfs, pages = [], []
    for loc in (data or {}).get("oa_locations") or []:
        if loc.get("url_for_pdf"):
            pdfs.append(loc["url_for_pdf"])
        elif loc.get("url_for_landing_page"):
            pages.append(loc["url_for_landing_page"])
    return pdfs, pages


def _semantic_scholar(doi: str) -> tuple[str, str]:
    data = _json(f"https://api.semanticscholar.org/graph/v1/paper/DOI:{urllib.parse.quote(doi)}"
                 "?fields=externalIds,openAccessPdf") or {}
    arxiv = ((data.get("externalIds") or {}).get("ArXiv")) or ""
    oa = ((data.get("openAccessPdf") or {}).get("url")) or ""
    # S2 有时把 https://doi.org/... 落地页放进 openAccessPdf.url，直接当 PDF 下必报 not a PDF
    if re.match(r"^https?://(?:dx\.)?doi\.org/", oa, re.I):
        oa = ""
    return arxiv, oa


def _biorxiv_preprints(doi: str) -> list[str]:
    data = _json(f"https://api.biorxiv.org/pubs/biorxiv/{urllib.parse.quote(doi)}") or {}
    return [c["preprint_doi"] for c in data.get("collection") or [] if c.get("preprint_doi")]


def _arxiv_by_title(title: str, first_author: str = "", year: str = "") -> list[str]:
    """题名相近还不够：第一作者的姓要在条目作者里，首次提交年份要在 [year - 3, year + 2] 内（预印本一般早于正式版）。
    总表没有作者或年份时只按题名，和以前一样。"""
    q = urllib.parse.quote(f'ti:"{title}"')
    status, body = _get(f"http://export.arxiv.org/api/query?search_query={q}&max_results=3")
    if status != 200:
        return []
    out = []
    for entry in re.findall(r"<entry>(.*?)</entry>", body, re.S):
        m_id = re.search(r"<id>https?://arxiv\.org/abs/([^<]+?)(v\d+)?</id>", entry)
        m_t = re.search(r"<title>(.*?)</title>", entry, re.S)
        if not (m_id and m_t and _jaccard(title, re.sub(r"\s+", " ", m_t.group(1))) >= 0.7):
            continue
        names = [_fold(n) for n in re.findall(r"<name>(.*?)</name>", entry, re.S)]
        if first_author and names and not any(author_on_page(first_author, n) for n in names):
            continue
        m_y = re.search(r"<published>(\d{4})", entry)
        if year.isdigit() and m_y and not int(year) - 3 <= int(m_y.group(1)) <= int(year) + 2:
            continue
        out.append(m_id.group(1))
    return out


def _landing_pdfs(page_url: str, doi: str = "") -> list[str]:
    """指定 DOI 时只接收元数据与之匹配的落地页。"""
    status, body = _get(page_url)
    if status != 200 or not body:
        return []
    if doi:
        page_dois = re.findall(r'<meta[^>]+name=["\'](?:citation_doi|dc\.identifier|prism\.doi)["\'][^>]+content=["\']'
                               r'(?:doi:|https?://(?:dx\.)?doi\.org/)?([^"\']+)', body, re.I)
        if doi.lower() not in {d.strip().lower() for d in page_dois}:
            return []
    parser = access._PublisherPageParser()
    parser.feed(body)
    metas = re.findall(r'<meta[^>]+name=["\']citation_pdf_url["\'][^>]+content=["\']([^"\']+)', body, re.I)
    return list(dict.fromkeys(metas + [urllib.parse.urljoin(page_url, u) for u in parser.pdf_urls]))[:3]


def candidates(r: Row) -> list[Candidate]:
    """按实测顺序列出补救候选。每个渠道出错都只是少给候选，不抛异常。"""
    doi = r["doi"].strip()
    out: list[Candidate] = []
    if doi.startswith("10.64898/"):  # bioRxiv 2026 起的新 DOI 前缀；10.1101/ 的直链在 files._fetch_one 里
        out.append(("biorxiv_newprefix", _biorxiv_pdf(doi), False))
    pages: list[str] = []
    if doi:
        out += [("europepmc_lookup", u, False) for u in _europepmc(doi)]
        pdfs, pages = _unpaywall(doi)
        out += [("unpaywall", u, False) for u in pdfs]
        arxiv, oa = _semantic_scholar(doi)
        if oa:
            out.append(("s2_openaccess", oa, False))
        if arxiv:
            out.append(("s2_arxiv", f"https://arxiv.org/pdf/{arxiv}", True))
        if not doi.startswith(("10.1101/", "10.64898/", "10.48550/")):
            out += [("biorxiv_preprint", _biorxiv_pdf(p), True) for p in _biorxiv_preprints(doi)]
    if r["title"] and not r["arxiv"]:
        out += [("arxiv_title", f"https://arxiv.org/pdf/{a}", True)
                for a in _arxiv_by_title(r["title"], r["first_author"], r["year"])]
    for page in pages:
        out += [("landing_meta", u, False) for u in _landing_pdfs(page, doi)]
    seen: set[str] = set()
    return [c for c in out if not (c[1] in seen or seen.add(c[1]))]


def download(url: str) -> bytes | None:
    """按主机限速后交给 client._download_pdf（按域名选出口、只收完整 PDF）；429 等 20 秒再试一次。"""
    for attempt in range(2):
        _polite(urllib.parse.urlparse(url).hostname or "")
        data, tried = client._download_pdf(url)
        if data is not None:
            return data
        if attempt == 0 and any(t.get("http_status") == 429 for t in tried):
            time.sleep(20)
            continue
        return None
    return None
