"""Two-layer authorized Ablesci fallback queue (`ablesci.com`).

Layer 1 (Account Opt-in): disabled by default (`[ablesci] enabled = false` in `~/.config/litkit/config.toml`).
  Users opt in explicitly via `litkit auth ablesci --enable --accept-terms` (or `--enable-ablesci` flag).
  Supports (a) browser session mode (`agent-browser`, credentials never stored by litkit) or
  (b) `ABLESCI_COOKIE` env var mode (compatible with Keychain / 1Password / pass; NEVER saved to config/logs/queue JSON).

Layer 2 (Per-Batch Approval Gate): `fetch` / `pipeline` / `ablesci queue` ONLY generate `ablesci-queue.json`.
  `ablesci execute` refuses to run unless BOTH Layer 1 is enabled AND the queue was explicitly approved via
  `litkit ablesci approve --queue <file> --approved-by <name>`.
"""

from __future__ import annotations

import csv
import hashlib
import html as html_lib
import json
import os
import random
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol, TypedDict

from ..config import LitkitConfig, load_config
from . import downloader

DOI_RE = re.compile(r"^10\.\d{4,9}/\S+$", re.I)
PREPRINT_DOI_RE = re.compile(
    r"^(?:10\.64898/\S+|10\.1101/(?:\d{4}\.\d{2}\.\d{2}\.\d+|\d{5,9})(?:v\d+)?|10\.48550/arxiv\.\S+|10\.21203/rs\.\S+|10\.26434/chemrxiv\S*)$",
    re.I,
)
QUEUE_VERSION = 1
BASE_URL = "https://www.ablesci.com"
FILEHUB_HOST_RE = re.compile(r"^filehub[a-z0-9-]*\.ablesci\.com$", re.I)
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)


class RunnerResult(TypedDict, total=False):
    outcome: str
    failure_reason: str | None
    file_path: str | None
    assist_id: str | None
    file_id: str | None
    via: str | None
    message: str


class AblesciRunner(Protocol):
    def fetch(
        self,
        *,
        doi: str,
        assist_id: str | None,
        output_path: str,
        title: str | None = None,
        journal: str | None = None,
    ) -> RunnerResult: ...


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def normalize_doi(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    doi = value.strip()
    for prefix in ("https://doi.org/", "http://doi.org/", "doi:"):
        if doi.lower().startswith(prefix):
            doi = doi[len(prefix) :]
            break
    return doi if DOI_RE.fullmatch(doi) else None


def is_preprint_doi(value: Any) -> bool:
    doi = normalize_doi(value)
    return bool(doi and PREPRINT_DOI_RE.fullmatch(doi))


def auth_status(*, config: LitkitConfig | None = None) -> dict[str, Any]:
    """Return Layer 1 Ablesci onboarding & runtime availability status (never exposes cookie value)."""
    cfg = config or load_config()
    cookie_present = bool(os.environ.get("ABLESCI_COOKIE", "").strip())
    agent_browser_bin = shutil.which("agent-browser")
    cloudget_bin = downloader.find_cloudget()
    aria2c_bin = downloader.find_aria2c()
    return {
        "status": "ok",
        "enabled": cfg.ablesci.enabled,
        "runner": cfg.ablesci.runner,
        "terms_accepted": bool(cfg.ablesci.terms_accepted_at),
        "terms_accepted_at": cfg.ablesci.terms_accepted_at,
        "browser_session": cfg.ablesci.browser_session,
        "config_path": str(cfg.config_path),
        "cookie_env_present": cookie_present,
        "agent_browser_available": bool(agent_browser_bin),
        "downloader_cascade": [
            name
            for name, avail in (
                ("cloudget", bool(cloudget_bin)),
                ("aria2c", bool(aria2c_bin)),
                ("urllib", True),
            )
            if avail
        ],
        "onboarding": {
            "site": BASE_URL,
            "browser_mode": (
                f"Log in once via your browser / `agent-browser --session {cfg.ablesci.browser_session} open {BASE_URL}/site/login` "
                "(litkit never stores your password or cookies)."
            ),
            "cookie_mode": (
                "Export `ABLESCI_COOKIE` from your password manager (Keychain / 1Password / pass) "
                "at execution time; litkit never writes it to config.toml, logs, or queue JSON."
            ),
            "enable_command": "litkit auth ablesci --enable --accept-terms --runner auto",
        },
    }


def _write_queue(path: Path, queue: dict[str, Any]) -> None:
    path.write_text(json.dumps(queue, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _queue_path(outdir: str) -> Path:
    path = Path(outdir)
    path.mkdir(parents=True, exist_ok=True)
    return path / "ablesci-queue.json"


def load_queue(queue_path: str) -> dict[str, Any]:
    path = Path(queue_path)
    try:
        queue = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read queue: {exc}") from exc
    if not isinstance(queue, dict) or queue.get("schema_version") != QUEUE_VERSION:
        raise ValueError("unsupported or malformed Ablesci queue")
    if not isinstance(queue.get("items"), list) or not isinstance(queue.get("approval"), dict):
        raise ValueError("queue must contain items and approval")
    return queue


def parse_queue_input(input_path: str) -> list[dict[str, Any]]:
    """Parse JSON, JSONL, TSV/CSV (with doi column), or plain text (one DOI per line)."""
    path = Path(input_path)
    raw = path.read_text(encoding="utf-8")
    stripped = raw.lstrip()
    if not stripped:
        return []
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = [json.loads(line) for line in raw.splitlines() if line.strip()]
        if isinstance(parsed, dict):
            return list(parsed.get("records") or parsed.get("items") or [])
        if isinstance(parsed, list):
            return [x if isinstance(x, dict) else {"doi": str(x)} for x in parsed]
        return []
    if path.suffix.lower() in {".tsv", ".csv"}:
        delimiter = "\t" if path.suffix.lower() == ".tsv" else ","
        with path.open(newline="", encoding="utf-8") as fh:
            reader = csv.DictReader(fh, delimiter=delimiter)
            if reader.fieldnames and any(f.lower() == "doi" for f in reader.fieldnames):
                rows = []
                for row in reader:
                    lowered = {k.lower(): v for k, v in row.items() if k}
                    rows.append(
                        {
                            "doi": lowered.get("doi"),
                            "pmid": lowered.get("pmid"),
                            "pmcid": lowered.get("pmcid"),
                            "title": lowered.get("title"),
                            "journal": lowered.get("journal"),
                            "year": lowered.get("year"),
                            "reason": lowered.get("reason") or lowered.get("fetch_status"),
                        }
                    )
                return rows
    records: list[dict[str, Any]] = []
    for line in raw.splitlines():
        token = line.split("#", 1)[0].strip()
        if token:
            records.append({"doi": token})
    return records


def create_queue(records: list[dict[str, Any]], *, outdir: str, point: int = 10) -> dict[str, Any]:
    """Create a pending-approval `ablesci-queue.json`; NEVER posts or spends credits."""
    items: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    seen: set[str] = set()
    for record in records:
        doi = normalize_doi(record.get("doi"))
        if not doi:
            skipped.append({"reason": "missing_or_invalid_doi", "record": record})
            continue
        if is_preprint_doi(doi):
            skipped.append({"reason": "preprint_not_for_ablesci", "doi": doi, "record": record})
            continue
        if doi.lower() in seen:
            continue
        seen.add(doi.lower())
        items.append(
            {
                "item_id": f"item-{len(items) + 1:04d}",
                "doi": doi,
                "pmid": record.get("pmid"),
                "pmcid": record.get("pmcid"),
                "title": record.get("title"),
                "journal": record.get("journal"),
                "year": record.get("year") or record.get("pubdate"),
                "point": int(record.get("point") or point),
                "failure_reason": record.get("reason") or record.get("pdf_error"),
                "failure_code": (record.get("error") or {}).get("code")
                if isinstance(record.get("error"), dict)
                else None,
                "failure_message": (record.get("error") or {}).get("message")
                if isinstance(record.get("error"), dict)
                else None,
                "assist_id": record.get("assist_id"),
                "file_id": None,
                "file_path": None,
                "sha256": None,
                "pdf_pages": None,
                "title_match": None,
                "validated": False,
                "accepted": False,
                "outcome": "queued",
            }
        )
    queue = {
        "schema_version": QUEUE_VERSION,
        "queue_id": f"queue-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}",
        "created_utc": _utc_now(),
        "status": "pending_approval" if items else "empty",
        "items": items,
        "skipped": skipped,
        "approval": {"status": "pending", "approved_by": None, "approved_utc": None, "note": None},
    }
    path = _queue_path(outdir)
    _write_queue(path, queue)
    return {"status": "ok" if items else "empty", "queue_path": str(path), "queue": queue}


def approve_queue(queue_path: str, *, approved_by: str, note: str | None = None) -> dict[str, Any]:
    """Layer 2 per-batch approval gate: mark a pending queue as approved without posting."""
    if not approved_by.strip():
        return {"status": "error", "error": {"code": "INVALID_ARGUMENT", "message": "approved_by is required"}}
    try:
        queue = load_queue(queue_path)
    except ValueError as exc:
        return {"status": "error", "error": {"code": "INVALID_ARGUMENT", "message": str(exc)}}
    if queue.get("status") != "pending_approval" or not queue["items"]:
        return {"status": "error", "error": {"code": "INVALID_STATE", "message": "queue is not pending approval"}}
    queue["status"] = "approved"
    queue["approval"] = {
        "status": "approved",
        "approved_by": approved_by.strip(),
        "approved_utc": _utc_now(),
        "note": note,
    }
    for item in queue["items"]:
        if item.get("outcome") == "queued":
            item["outcome"] = "approved"
    _write_queue(Path(queue_path), queue)
    return {"status": "ok", "queue_path": queue_path, "queue": queue}


def queue_status(queue_path: str, *, config: LitkitConfig | None = None) -> dict[str, Any]:
    """Inspect a queue file and report item outcome counts plus Layer 1 / Layer 2 gate status."""
    cfg = config or load_config()
    try:
        queue = load_queue(queue_path)
    except ValueError as exc:
        return {"status": "error", "error": {"code": "INVALID_ARGUMENT", "message": str(exc)}}
    outcomes: dict[str, int] = {}
    total_points = 0
    for it in queue["items"]:
        oc = str(it.get("outcome") or "unknown")
        outcomes[oc] = outcomes.get(oc, 0) + 1
        total_points += int(it.get("point") or 0)
    return {
        "status": "ok",
        "queue_path": str(Path(queue_path).resolve()),
        "queue_id": queue.get("queue_id"),
        "queue_status": queue.get("status"),
        "layer1_ablesci_enabled": cfg.ablesci.enabled,
        "layer2_approval": queue.get("approval"),
        "total_items": len(queue["items"]),
        "skipped_count": len(queue.get("skipped") or []),
        "estimated_points": total_points,
        "outcomes": outcomes,
        "items": queue["items"],
    }


# ---------------------------------------------------------------------------
# Pure HTML / API parsers
# ---------------------------------------------------------------------------

def parse_csrf(html_text: str) -> tuple[str, str]:
    param = "_csrf"
    token = ""
    for tag in re.findall(r"<meta\b[^>]*>", html_text, re.I):
        name_m = re.search(r'\bname\s*=\s*["\']([^"\']+)["\']', tag, re.I)
        cont_m = re.search(r'\bcontent\s*=\s*["\']([^"\']+)["\']', tag, re.I)
        if not name_m or not cont_m:
            continue
        name = name_m.group(1).strip().lower()
        if name == "csrf-param":
            param = cont_m.group(1).strip()
        elif name == "csrf-token":
            token = cont_m.group(1).strip()
    return param, token


def extract_assist_id_from_msg(msg: str) -> str | None:
    match = re.search(r"/assist/detail\?id=([A-Za-z0-9]+)", msg or "")
    return match.group(1) if match else None


def parse_detail_file_id(html_text: str) -> str | None:
    match = re.search(r"/assist/download\?id=([A-Za-z0-9]+)", html_text or "")
    return match.group(1) if match else None


def parse_uploaded_rows(html_text: str) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    for tr in re.findall(r"<tr\b[^>]*>.*?</tr>", html_text, re.S | re.I):
        detail_m = re.search(
            r'<a\b[^>]*href=["\'][^"\']*/assist/detail\?id=([A-Za-z0-9]+)["\'][^>]*>(.*?)</a>',
            tr,
            re.S | re.I,
        )
        dl_m = re.search(
            r'<a\b[^>]*href=["\'][^"\']*/assist/download\?id=([A-Za-z0-9]+)["\'][^>]*>(.*?)</a>',
            tr,
            re.S | re.I,
        )
        if not detail_m or not dl_m:
            continue
        assist_id = detail_m.group(1)
        if assist_id in seen:
            continue
        seen.add(assist_id)
        title = html_lib.unescape(re.sub(r"<[^>]+>", "", detail_m.group(2))).strip()
        filename = html_lib.unescape(re.sub(r"<[^>]+>", "", dl_m.group(2))).strip()
        rows.append(
            {
                "assist_id": assist_id,
                "file_id": dl_m.group(1),
                "title": " ".join(title.split()),
                "filename": " ".join(filename.split()),
            }
        )
    return rows


def has_next_uploaded_page(html_text: str, current_page: int) -> bool:
    return f"page={current_page + 1}" in html_text


def resolve_signed_download_url(payload: dict[str, Any]) -> tuple[str | None, str | None]:
    if not isinstance(payload, dict) or payload.get("code") != 0:
        msg = payload.get("msg") if isinstance(payload, dict) else "invalid response"
        return None, str(msg or "token request rejected")
    data = payload.get("data")
    if not isinstance(data, dict):
        return None, "missing token data"
    host = str(data.get("host") or "").strip()
    token = str(data.get("token") or "").strip()
    if not host or not token:
        return None, "missing download host or token"
    parsed = urllib.parse.urlsplit(host)
    if parsed.scheme != "https" or not parsed.hostname or not FILEHUB_HOST_RE.fullmatch(parsed.hostname):
        return None, f"unexpected download host: {parsed.hostname}"
    sep = "&" if parsed.query else "?"
    return f"{host}{sep}token={urllib.parse.quote(token, safe='')}", None


# ---------------------------------------------------------------------------
# Runners
# ---------------------------------------------------------------------------

class UnconfiguredRunner:
    def fetch(
        self,
        *,
        doi: str,
        assist_id: str | None,
        output_path: str,
        title: str | None = None,
        journal: str | None = None,
    ) -> RunnerResult:
        return {"outcome": "blocked", "failure_reason": "browser_runner_unconfigured", "file_path": None}


class CommandRunner:
    def __init__(self, command: str):
        self.command = command

    def fetch(
        self,
        *,
        doi: str,
        assist_id: str | None,
        output_path: str,
        title: str | None = None,
        journal: str | None = None,
    ) -> RunnerResult:
        result = subprocess.run(
            [self.command, "--doi", doi, "--assist-id", assist_id or "", "--output", output_path],
            check=False,
            capture_output=True,
            text=True,
        )
        if result.returncode:
            return {"outcome": "failed", "failure_reason": "browser_command_failed", "message": result.stderr[-500:]}
        return {"outcome": "downloaded", "file_path": output_path}


class CookieRunner:
    """Headless Ablesci runner using ABLESCI_COOKIE from environment (never persisted) + cascading silent download."""

    def __init__(
        self,
        *,
        cookie: str | None = None,
        channel: str = "normal",
        file_server: str = "2",
        use_cloudget: bool = True,
        connections: int = 8,
        poll_seconds: int = 15,
        max_wait_seconds: int = 300,
        timeout: float = 180.0,
    ):
        self.cookie = (cookie if cookie is not None else os.environ.get("ABLESCI_COOKIE", "")).strip()
        self.channel = channel
        self.file_server = str(file_server)
        self.use_cloudget = use_cloudget
        self.connections = connections
        self.poll_seconds = poll_seconds
        self.max_wait_seconds = max_wait_seconds
        self.timeout = timeout
        self._csrf_param = "_csrf"
        self._csrf_token = ""

    def _headers(self, *, referer: str, ajax: bool = False) -> dict[str, str]:
        if not self.cookie:
            raise RuntimeError("ABLESCI_COOKIE is not configured")
        headers = {
            "User-Agent": USER_AGENT,
            "Cookie": self.cookie,
            "Referer": referer,
            "Accept": "application/json, text/html, */*",
        }
        if ajax:
            headers["X-Requested-With"] = "XMLHttpRequest"
            headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
            if self._csrf_token:
                headers["X-CSRF-Token"] = self._csrf_token
        return headers

    def _http_get(self, path: str, *, referer: str = f"{BASE_URL}/my/assist-my") -> tuple[str, str]:
        url = path if path.startswith("https://") else f"{BASE_URL}{path}"
        req = urllib.request.Request(url, headers=self._headers(referer=referer))
        with urllib.request.urlopen(req, timeout=30) as resp:
            final_url = resp.geturl()
            body = resp.read().decode("utf-8", errors="replace")
        if "/site/login" in final_url or "用户登录" in body[:4000]:
            raise RuntimeError("ABLESCI_COOKIE expired or not logged in")
        param, token = parse_csrf(body)
        if token:
            self._csrf_param, self._csrf_token = param, token
        return final_url, body

    def _ensure_csrf(self) -> None:
        if not self._csrf_token:
            self._http_get("/my/assist-my?status=uploaded")
        if not self._csrf_token:
            raise RuntimeError("CSRF token not found; check ABLESCI_COOKIE")

    def _http_post_json(
        self,
        path: str,
        data: list[tuple[str, str]] | dict[str, str],
        *,
        referer: str,
    ) -> dict[str, Any]:
        self._ensure_csrf()
        pairs = list(data.items()) if isinstance(data, dict) else list(data)
        if not any(k == self._csrf_param for k, _ in pairs):
            pairs.append((self._csrf_param, self._csrf_token))
        encoded = urllib.parse.urlencode(pairs).encode("utf-8")
        url = path if path.startswith("https://") else f"{BASE_URL}{path}"
        req = urllib.request.Request(
            url, data=encoded, method="POST", headers=self._headers(referer=referer, ajax=True)
        )
        with urllib.request.urlopen(req, timeout=45) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw)

    def submit_one(self, doi: str, *, point: int = 10, lookup_timeout: int = 120) -> dict[str, Any]:
        self._ensure_csrf()
        nonce = f"{int(time.time() * 1000)}{random.random():.6f}"
        referer = f"{BASE_URL}/assist/create-batch"
        res = self._http_post_json(
            f"/assist/create-batch?r={nonce}",
            {"doi": doi, "point": str(point), "r": nonce},
            referer=referer,
        )
        if res.get("code") == 0 and not res.get("job_uuid"):
            aid = extract_assist_id_from_msg(str(res.get("msg") or "")) or (res.get("data") or {}).get("id")
            return {"ok": bool(aid), "assist_id": aid, "message": str(res.get("msg") or "")}
        if res.get("code") != 0 or not res.get("job_uuid"):
            return {"ok": False, "assist_id": None, "message": str(res.get("msg") or "create-batch failed")}

        job_uuid = str(res["job_uuid"])
        deadline = time.monotonic() + lookup_timeout
        while time.monotonic() < deadline:
            time.sleep(2.5)
            n2 = f"{int(time.time() * 1000)}{random.random():.6f}"
            st = self._http_post_json(
                f"/assist/paper-lookup-status?r={n2}",
                {"job_uuid": job_uuid, "r": n2},
                referer=referer,
            )
            status = st.get("status")
            if status == "succeeded" and st.get("code") == 0:
                n3 = f"{int(time.time() * 1000)}{random.random():.6f}"
                fin = self._http_post_json(
                    f"/assist/create-batch-finalize?r={n3}",
                    {"job_uuid": job_uuid, "point": str(point), "r": n3},
                    referer=referer,
                )
                if fin.get("code") == 0:
                    aid = extract_assist_id_from_msg(str(fin.get("msg") or "")) or (fin.get("data") or {}).get("id")
                    return {"ok": bool(aid), "assist_id": aid, "message": str(fin.get("msg") or "")}
                return {"ok": False, "assist_id": None, "message": str(fin.get("msg") or "finalize failed")}
            if status in {"failed", "timeout", "not_found"} or st.get("code") == 1:
                return {"ok": False, "assist_id": None, "message": str(st.get("msg") or f"lookup {status}")}
        return {"ok": False, "assist_id": None, "message": "paper lookup timed out"}

    def submit_batch(self, items: list[dict[str, Any]], *, on_update=None) -> list[dict[str, Any]]:
        results = []
        for item in items:
            if item.get("assist_id"):
                continue
            try:
                res = self.submit_one(item["doi"], point=int(item.get("point") or 10))
            except (OSError, RuntimeError, ValueError, urllib.error.URLError, json.JSONDecodeError) as exc:
                res = {"ok": False, "assist_id": None, "message": str(exc)}
            if res.get("assist_id"):
                item["assist_id"] = res["assist_id"]
                item["outcome"] = "posted"
                item["failure_reason"] = None
            else:
                item["outcome"] = "failed"
                item["failure_reason"] = "auth_required" if "COOKIE" in str(res.get("message", "")) else "submit_failed"
                item["failure_message"] = str(res.get("message") or "")[:400]
            if on_update:
                on_update(item)
            results.append(res)
            if item.get("failure_reason") == "auth_required":
                break
        return results

    def list_uploaded(self, *, max_pages: int = 5) -> list[dict[str, str]]:
        all_rows: list[dict[str, str]] = []
        seen: set[str] = set()
        for page in range(1, max_pages + 1):
            path = "/my/assist-my?status=uploaded" if page == 1 else f"/my/assist-my?status=uploaded&page={page}"
            _, html_text = self._http_get(path)
            rows = parse_uploaded_rows(html_text)
            for row in rows:
                if row["assist_id"] not in seen:
                    seen.add(row["assist_id"])
                    all_rows.append(row)
            if not rows or not has_next_uploaded_page(html_text, page):
                break
        return all_rows

    def check_detail(self, assist_id: str) -> str | None:
        _, html_text = self._http_get(f"/assist/detail?id={urllib.parse.quote(assist_id)}")
        return parse_detail_file_id(html_text)

    def request_download_url(self, file_id: str) -> tuple[str | None, str | None]:
        highspeed = "1" if self.channel == "highspeed" else "0"
        payload = self._http_post_json(
            "/file/request-download-token",
            {
                "type": "assistFile",
                "id": file_id,
                "channel": self.channel,
                "highspeed": highspeed,
                "fallback": "0",
                "file_server": self.file_server,
                "remove_sensitive": "1",
            },
            referer=f"{BASE_URL}/my/assist-my?status=uploaded",
        )
        return resolve_signed_download_url(payload)

    def download_file_by_id(self, file_id: str, output_path: str) -> RunnerResult:
        signed_url, err = self.request_download_url(file_id)
        if not signed_url:
            return {"outcome": "failed", "failure_reason": "token_request_failed", "message": err or ""}
        dl = downloader.download_file(
            signed_url,
            output_path,
            headers={"Referer": f"{BASE_URL}/", "User-Agent": USER_AGENT},
            connections=self.connections,
            timeout=self.timeout,
            prefer_cloudget=self.use_cloudget,
            prefer_aria2c=self.use_cloudget,
        )
        if not dl.get("ok"):
            return {"outcome": "failed", "failure_reason": "download_failed", "message": str(dl.get("error") or "")}
        return {"outcome": "downloaded", "file_path": str(output_path), "file_id": file_id, "via": dl.get("via")}

    def accept_batch(self, assist_ids: list[str]) -> dict[str, Any]:
        if not assist_ids:
            return {"ok": True, "accepted_ids": [], "message": "nothing to accept"}
        pairs = [("id[]", aid) for aid in assist_ids]
        res = self._http_post_json(
            "/my/assist-accept-batch",
            pairs,
            referer=f"{BASE_URL}/my/assist-my?status=uploaded",
        )
        ok = isinstance(res, dict) and res.get("code") == 0
        return {"ok": ok, "accepted_ids": assist_ids if ok else [], "message": str((res or {}).get("msg") or "")}

    def fetch(
        self,
        *,
        doi: str,
        assist_id: str | None,
        output_path: str,
        title: str | None = None,
        journal: str | None = None,
    ) -> RunnerResult:
        try:
            aid = assist_id
            if not aid:
                sub = self.submit_one(doi)
                if not sub.get("ok") or not sub.get("assist_id"):
                    return {"outcome": "failed", "failure_reason": "submit_failed", "message": str(sub.get("message") or "")}
                aid = sub["assist_id"]
            deadline = time.monotonic() + self.max_wait_seconds
            file_id = None
            while True:
                file_id = self.check_detail(aid)
                if file_id or time.monotonic() >= deadline:
                    break
                time.sleep(self.poll_seconds)
            if not file_id:
                return {"outcome": "failed", "failure_reason": "upload_timeout", "assist_id": aid}
            dl = self.download_file_by_id(file_id, output_path)
            dl["assist_id"] = aid
            return dl
        except (OSError, RuntimeError, ValueError, urllib.error.URLError, json.JSONDecodeError) as exc:
            return {"outcome": "failed", "failure_reason": "cookie_runner_error", "message": str(exc)}


class AgentBrowserRunner:
    """Browser-session runner: uses user's own logged-in browser session only for CSRF API calls; files download via cascading downloader."""

    def __init__(
        self,
        *,
        session: str | None = None,
        profile: str | None = None,
        poll_seconds: int = 15,
        max_wait_seconds: int = 300,
        channel: str = "normal",
        file_server: str = "2",
        use_cloudget: bool = True,
        connections: int = 8,
        timeout: float = 180.0,
    ):
        self.binary = shutil.which("agent-browser")
        self.session = session or os.environ.get("ABLESCI_BROWSER_SESSION", "litkit-ablesci")
        self.profile = profile or os.environ.get("ABLESCI_BROWSER_PROFILE")
        self.poll_seconds = poll_seconds
        self.max_wait_seconds = max_wait_seconds
        self.channel = channel
        self.file_server = str(file_server)
        self.use_cloudget = use_cloudget
        self.connections = connections
        self.timeout = timeout

    def _run(self, *args: str, timeout: int = 120) -> str:
        if not self.binary:
            raise RuntimeError("agent-browser is not installed")
        command = [self.binary, "--session", self.session, "--restore"]
        if self.profile:
            command.extend(["--profile", self.profile])
        command.extend(args)
        result = subprocess.run(command, check=False, capture_output=True, text=True, timeout=timeout)
        if result.returncode:
            raise RuntimeError(result.stderr.strip()[-500:] or result.stdout.strip()[-500:] or "agent-browser failed")
        return result.stdout

    def _eval(self, expression: str) -> str:
        return self._run("eval", expression)

    def _eval_json(self, expression: str) -> Any:
        raw = self._eval(expression).strip()
        last = raw.splitlines()[-1] if raw else ""
        value = json.loads(last)
        if isinstance(value, str) and value.startswith(("{", "[")):
            try:
                return json.loads(value)
            except json.JSONDecodeError:
                return value
        return value

    def _find_download_url(self) -> str | None:
        raw = self._eval("Array.from(document.querySelectorAll('a')).map(a=>a.href).find(h=>h.includes('/assist/download'))||''")
        match = re.search(r"https?://[^\s\"']+/assist/download\?id=([A-Za-z0-9]+)", raw)
        return match.group(0) if match else None

    def _ensure_ablesci_page(self, path: str = "/my/assist-my?status=uploaded") -> None:
        out = self._run("open", f"{BASE_URL}{path}")
        if "/site/login" in out:
            raise RuntimeError("ablesci session not logged in (redirected to /site/login)")

    def request_download_url(self, file_id: str) -> tuple[str | None, str | None]:
        highspeed = "1" if self.channel == "highspeed" else "0"
        js = (
            "(async()=>{const b=new URLSearchParams({"
            f"type:'assistFile',id:{json.dumps(file_id)},channel:{json.dumps(self.channel)},"
            f"highspeed:{json.dumps(highspeed)},fallback:'0',file_server:{json.dumps(self.file_server)},remove_sensitive:'1'"
            "});const r=await window.AbleCsrf.fetch('/file/request-download-token',{"
            "method:'POST',credentials:'same-origin',"
            "headers:{'Content-Type':'application/x-www-form-urlencoded; charset=UTF-8'},body:b.toString()});"
            "return JSON.stringify(await r.json());})()"
        )
        payload = self._eval_json(js)
        return resolve_signed_download_url(payload)

    def download_file_by_id(self, file_id: str, output_path: str) -> RunnerResult:
        signed_url, err = self.request_download_url(file_id)
        if not signed_url:
            return {"outcome": "failed", "failure_reason": "token_request_failed", "message": err or ""}
        dl = downloader.download_file(
            signed_url,
            output_path,
            headers={"Referer": f"{BASE_URL}/", "User-Agent": USER_AGENT},
            connections=self.connections,
            timeout=self.timeout,
            prefer_cloudget=self.use_cloudget,
            prefer_aria2c=self.use_cloudget,
        )
        if not dl.get("ok"):
            return {"outcome": "failed", "failure_reason": "download_failed", "message": str(dl.get("error") or "")}
        return {"outcome": "downloaded", "file_path": str(output_path), "file_id": file_id, "via": dl.get("via")}

    def list_uploaded(self, *, max_pages: int = 5) -> list[dict[str, str]]:
        self._ensure_ablesci_page("/my/assist-my?status=uploaded")
        all_rows: list[dict[str, str]] = []
        seen: set[str] = set()
        for page in range(1, max_pages + 1):
            if page > 1:
                self._ensure_ablesci_page(f"/my/assist-my?status=uploaded&page={page}")
            rows = self._eval_json(
                "JSON.stringify([...document.querySelectorAll('table tbody tr')].map(r=>{"
                "const d=r.querySelector('a[href*=\"/assist/detail\"]'),dl=r.querySelector('a[href*=\"/assist/download\"]');"
                "if(!d||!dl)return null;"
                "return {assist_id:new URL(d.href).searchParams.get('id'),file_id:new URL(dl.href).searchParams.get('id'),"
                "title:d.textContent.trim(),filename:dl.textContent.trim()};"
                "}).filter(Boolean))"
            )
            if not isinstance(rows, list) or not rows:
                break
            for row in rows:
                aid = row.get("assist_id")
                if aid and aid not in seen:
                    seen.add(aid)
                    all_rows.append(row)
            has_next = self._eval_json(f"Boolean(document.querySelector('a[href*=\"page={page + 1}\"]'))")
            if not has_next:
                break
        return all_rows

    def check_detail(self, assist_id: str) -> str | None:
        self._ensure_ablesci_page(f"/assist/detail?id={urllib.parse.quote(assist_id)}")
        url = self._find_download_url()
        if not url:
            return None
        match = re.search(r"[?&]id=([A-Za-z0-9]+)", url)
        return match.group(1) if match else None

    def submit_batch(self, items: list[dict[str, Any]], *, on_update=None) -> list[dict[str, Any]]:
        self._ensure_ablesci_page("/assist/create-batch")
        results = []
        for item in items:
            if item.get("assist_id"):
                continue
            doi = item["doi"]
            point = int(item.get("point") or 10)
            js = (
                "(async()=>{"
                f"const doi={json.dumps(doi)},point={json.dumps(str(point))};"
                "const post=async(u,d)=>{const r=await window.AbleCsrf.fetch(u,{method:'POST',credentials:'same-origin',"
                "headers:{'Content-Type':'application/x-www-form-urlencoded; charset=UTF-8'},body:new URLSearchParams(d).toString()});"
                "return await r.json();};"
                "const n=()=>String(Date.now())+Math.random();"
                "const r1=await post('/assist/create-batch?r='+n(),{doi,point,r:n()});"
                "if(r1.code===0&&!r1.job_uuid)return JSON.stringify(r1);"
                "if(r1.code!==0||!r1.job_uuid)return JSON.stringify(r1);"
                "for(let i=0;i<40;i++){await new Promise(s=>setTimeout(s,2500));"
                "const st=await post('/assist/paper-lookup-status?r='+n(),{job_uuid:r1.job_uuid,r:n()});"
                "if(st.status==='succeeded'&&st.code===0){"
                "const fin=await post('/assist/create-batch-finalize?r='+n(),{job_uuid:r1.job_uuid,point,r:n()});"
                "return JSON.stringify(fin);}"
                "if(st.status==='failed'||st.status==='timeout'||st.status==='not_found'||st.code===1)return JSON.stringify(st);}"
                "return JSON.stringify({code:1,msg:'lookup timeout'});})()"
            )
            try:
                res = self._eval_json(js)
                aid = (
                    extract_assist_id_from_msg(str((res or {}).get("msg") or ""))
                    if isinstance(res, dict) and res.get("code") == 0
                    else None
                )
            except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
                res = {"code": 1, "msg": str(exc)}
                aid = None
            if aid:
                item["assist_id"] = aid
                item["outcome"] = "posted"
                item["failure_reason"] = None
            else:
                item["outcome"] = "failed"
                item["failure_reason"] = "submit_failed"
                item["failure_message"] = str((res or {}).get("msg") or "")[:400]
            if on_update:
                on_update(item)
            results.append({"ok": bool(aid), "assist_id": aid, "message": str((res or {}).get("msg") or "")})
        return results

    def accept_batch(self, assist_ids: list[str]) -> dict[str, Any]:
        if not assist_ids:
            return {"ok": True, "accepted_ids": [], "message": "nothing to accept"}
        self._ensure_ablesci_page("/my/assist-my?status=uploaded")
        js = (
            "(async()=>{"
            f"const ids={json.dumps(assist_ids)};"
            "const b=new URLSearchParams();ids.forEach(x=>b.append('id[]',x));"
            "const r=await window.AbleCsrf.fetch('/my/assist-accept-batch',{"
            "method:'POST',credentials:'same-origin',"
            "headers:{'Content-Type':'application/x-www-form-urlencoded; charset=UTF-8'},body:b.toString()});"
            "return JSON.stringify(await r.json());})()"
        )
        res = self._eval_json(js)
        ok = isinstance(res, dict) and res.get("code") == 0
        return {"ok": ok, "accepted_ids": assist_ids if ok else [], "message": str((res or {}).get("msg") or "")}

    def fetch(
        self,
        *,
        doi: str,
        assist_id: str | None,
        output_path: str,
        title: str | None = None,
        journal: str | None = None,
    ) -> RunnerResult:
        try:
            if not self.binary:
                raise RuntimeError("agent-browser is not installed")
            if assist_id:
                file_id = self.check_detail(assist_id)
                if not file_id:
                    return {"outcome": "skipped", "failure_reason": "already_posted", "assist_id": assist_id}
                dl = self.download_file_by_id(file_id, output_path)
                dl["assist_id"] = assist_id
                return dl
            item = {"doi": doi, "point": 10, "assist_id": None}
            sub = self.submit_batch([item])[0]
            if not sub.get("ok") or not sub.get("assist_id"):
                return {"outcome": "failed", "failure_reason": "submit_failed", "message": str(sub.get("message") or "")}
            aid = sub["assist_id"]
            deadline = time.monotonic() + self.max_wait_seconds
            file_id = None
            while True:
                file_id = self.check_detail(aid)
                if file_id or time.monotonic() >= deadline:
                    break
                time.sleep(self.poll_seconds)
            if not file_id:
                return {"outcome": "failed", "failure_reason": "upload_timeout", "assist_id": aid}
            dl = self.download_file_by_id(file_id, output_path)
            dl["assist_id"] = aid
            return dl
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
            return {"outcome": "failed", "failure_reason": "browser_runner_error", "message": str(exc)}


def select_runner(
    name: str = "auto",
    *,
    browser_command: str | None = None,
    session: str | None = None,
    profile: str | None = None,
    poll_seconds: int = 15,
    max_wait_seconds: int = 300,
    channel: str = "normal",
    file_server: str = "2",
    use_cloudget: bool = True,
    connections: int = 8,
    cookie: str | None = None,
) -> AblesciRunner:
    """Choose runner: 'auto' uses CookieRunner when ABLESCI_COOKIE is set, else AgentBrowserRunner."""
    effective_cookie = (cookie if cookie is not None else os.environ.get("ABLESCI_COOKIE", "")).strip()
    if name == "auto":
        name = "cookie" if effective_cookie else "browser"
    if name == "cookie":
        return CookieRunner(
            cookie=effective_cookie,
            channel=channel,
            file_server=file_server,
            use_cloudget=use_cloudget,
            connections=connections,
            poll_seconds=poll_seconds,
            max_wait_seconds=max_wait_seconds,
        )
    if name in {"browser", "agent-browser"}:
        return AgentBrowserRunner(
            session=session,
            profile=profile,
            poll_seconds=poll_seconds,
            max_wait_seconds=max_wait_seconds,
            channel=channel,
            file_server=file_server,
            use_cloudget=use_cloudget,
            connections=connections,
        )
    if name == "command":
        if not browser_command:
            raise ValueError("--command is required for command runner")
        return CommandRunner(browser_command)
    return UnconfiguredRunner()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _item_output_path(destination: Path, item: dict[str, Any]) -> Path:
    stem = str(item.get("pmid") or "").strip() or re.sub(r"[^A-Za-z0-9._-]+", "_", item["doi"])
    return destination / f"{stem}.pdf"


def _verify_and_record_pdf(item: dict[str, Any], path: Path) -> None:
    check = downloader.validate_pdf(path, expected_title=item.get("title"))
    if check["valid"]:
        item["outcome"] = "downloaded"
        item["failure_reason"] = None
        item["file_path"] = str(path)
        item["sha256"] = check["sha256"]
        item["pdf_pages"] = check["pages"]
        item["title_match"] = check["title_match"]
        item["validated"] = True
    else:
        item["outcome"] = "failed"
        item["failure_reason"] = check["reason"] or "not_a_pdf"
        item["file_path"] = None
        item["sha256"] = None
        item["pdf_pages"] = check["pages"]
        item["title_match"] = check["title_match"]
        item["validated"] = False


def execute_queue(
    queue_path: str,
    *,
    outdir: str,
    runner: AblesciRunner,
    accept: bool = False,
    wait: bool = True,
    poll_seconds: int | None = None,
    max_wait_seconds: int | None = None,
    config: LitkitConfig | None = None,
    enable_ablesci: bool = False,
) -> dict[str, Any]:
    """Execute an Ablesci queue ONLY after BOTH Layer 1 (opt-in enabled) AND Layer 2 (batch approval)."""
    cfg = config or load_config()
    if not cfg.ablesci.enabled and not enable_ablesci:
        return {
            "status": "error",
            "error": {
                "code": "ABLESCI_NOT_ENABLED",
                "message": (
                    "Layer 1 authorization required: Ablesci is disabled by default. "
                    "Run `litkit auth ablesci --enable --accept-terms` or pass `--enable-ablesci`."
                ),
            },
        }
    try:
        queue = load_queue(queue_path)
    except ValueError as exc:
        return {"status": "error", "error": {"code": "INVALID_ARGUMENT", "message": str(exc)}}
    if queue.get("status") not in {"approved", "completed"} or queue.get("approval", {}).get("status") != "approved":
        return {
            "status": "error",
            "error": {
                "code": "APPROVAL_REQUIRED",
                "message": (
                    "Layer 2 authorization required: queue must be explicitly approved via "
                    "`litkit ablesci approve --queue <path> --approved-by <name>`."
                ),
            },
        }
    destination = Path(outdir)
    destination.mkdir(parents=True, exist_ok=True)
    qpath = Path(queue_path)

    is_batch_runner = all(
        hasattr(runner, attr) for attr in ("submit_batch", "list_uploaded", "download_file_by_id", "accept_batch")
    )
    if is_batch_runner:
        to_submit = [
            it
            for it in queue["items"]
            if it.get("outcome") in {"approved", "queued"} and not it.get("assist_id")
        ]
        if to_submit:
            runner.submit_batch(to_submit, on_update=lambda _it: _write_queue(qpath, queue))  # type: ignore[attr-defined]

        pending = [
            it
            for it in queue["items"]
            if it.get("assist_id") and it.get("outcome") != "downloaded"
        ]
        poll_gap = poll_seconds if poll_seconds is not None else getattr(runner, "poll_seconds", 15)
        max_wait = max_wait_seconds if max_wait_seconds is not None else getattr(runner, "max_wait_seconds", 300)
        deadline = time.monotonic() + (max_wait if wait else 0)

        while pending:
            try:
                uploaded = {row["assist_id"]: row for row in runner.list_uploaded()}  # type: ignore[attr-defined]
            except (OSError, RuntimeError, ValueError, urllib.error.URLError) as exc:
                for it in pending:
                    it["failure_reason"] = "list_uploaded_failed"
                    it["failure_message"] = str(exc)[:400]
                _write_queue(qpath, queue)
                break

            still_pending = []
            for it in pending:
                aid = it["assist_id"]
                row = uploaded.get(aid)
                file_id = row["file_id"] if row else None
                if not file_id and hasattr(runner, "check_detail") and not wait:
                    try:
                        file_id = runner.check_detail(aid)  # type: ignore[attr-defined]
                    except Exception:  # noqa: BLE001
                        file_id = None
                if not file_id:
                    still_pending.append(it)
                    continue
                out_path = _item_output_path(destination, it)
                dl = runner.download_file_by_id(file_id, str(out_path))  # type: ignore[attr-defined]
                it["file_id"] = file_id
                it["executed_utc"] = _utc_now()
                if dl.get("outcome") == "downloaded" and dl.get("file_path"):
                    _verify_and_record_pdf(it, Path(dl["file_path"]))
                    it["download_via"] = dl.get("via")
                else:
                    it["outcome"] = "failed"
                    it["failure_reason"] = dl.get("failure_reason") or "download_failed"
                    it["failure_message"] = str(dl.get("message") or "")[:400]
                _write_queue(qpath, queue)

            pending = still_pending
            if not pending or time.monotonic() >= deadline:
                break
            time.sleep(min(poll_gap, max(0.5, deadline - time.monotonic())))

        for it in pending:
            if it.get("outcome") in {"posted", "approved", "queued"}:
                it["outcome"] = "waiting_upload"
                it["failure_reason"] = "upload_pending"
                it["executed_utc"] = _utc_now()

        accept_report = None
        if accept:
            ready_ids = [
                it["assist_id"]
                for it in queue["items"]
                if it.get("assist_id")
                and it.get("outcome") == "downloaded"
                and it.get("validated") is True
                and not it.get("accepted")
            ]
            if ready_ids:
                accept_report = runner.accept_batch(ready_ids)  # type: ignore[attr-defined]
                if accept_report.get("ok"):
                    accepted_set = set(accept_report.get("accepted_ids") or [])
                    for it in queue["items"]:
                        if it.get("assist_id") in accepted_set:
                            it["accepted"] = True
                            it["accepted_utc"] = _utc_now()

        queue["status"] = "completed"
        _write_queue(qpath, queue)
        result: dict[str, Any] = {
            "status": "ok",
            "queue_path": queue_path,
            "records": [it.copy() for it in queue["items"]],
            "queue": queue,
        }
        if accept_report is not None:
            result["accept"] = accept_report
        return result

    # Legacy single-item runner path (UnconfiguredRunner, CommandRunner, custom test runners)
    records: list[dict[str, Any]] = []
    for item in queue["items"]:
        if item.get("outcome") not in {"approved", "queued"}:
            continue
        if item.get("assist_id"):
            item["outcome"] = "skipped"
            item["failure_reason"] = "already_posted"
            item["executed_utc"] = _utc_now()
            records.append(item.copy())
            continue
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", item["doi"])
        output_path = destination / f"{safe}.pdf"
        try:
            result = runner.fetch(
                doi=item["doi"],
                assist_id=item.get("assist_id"),
                output_path=str(output_path),
                title=item.get("title"),
                journal=item.get("journal"),
            )
        except Exception as exc:  # noqa: BLE001
            result = {"outcome": "failed", "failure_reason": "browser_runner_exception", "message": str(exc)}
        item["outcome"] = result.get("outcome", "failed")
        item["failure_reason"] = result.get("failure_reason")
        item["file_path"] = result.get("file_path")
        if result.get("assist_id"):
            item["assist_id"] = result["assist_id"]
        if item["outcome"] == "downloaded" and item["file_path"]:
            _verify_and_record_pdf(item, Path(item["file_path"]))
        item["executed_utc"] = _utc_now()
        records.append(item.copy())
    queue["status"] = "completed"
    _write_queue(qpath, queue)
    return {"status": "ok", "queue_path": queue_path, "records": records, "queue": queue}


def collect_uploaded(
    *,
    outdir: str,
    runner: Any,
    queue_path: str | None = None,
    accept: bool = False,
    config: LitkitConfig | None = None,
    enable_ablesci: bool = False,
) -> dict[str, Any]:
    """Silently download currently uploaded Ablesci files without posting anything new."""
    cfg = config or load_config()
    if not cfg.ablesci.enabled and not enable_ablesci:
        return {
            "status": "error",
            "error": {
                "code": "ABLESCI_NOT_ENABLED",
                "message": "Ablesci is disabled by default. Run `litkit auth ablesci --enable --accept-terms`.",
            },
        }
    if not all(hasattr(runner, attr) for attr in ("list_uploaded", "download_file_by_id", "accept_batch")):
        return {
            "status": "error",
            "error": {"code": "INVALID_ARGUMENT", "message": "runner does not support collect_uploaded"},
        }
    destination = Path(outdir)
    destination.mkdir(parents=True, exist_ok=True)
    queue = load_queue(queue_path) if queue_path else None
    by_assist = {it["assist_id"]: it for it in queue["items"] if it.get("assist_id")} if queue else {}

    try:
        uploaded = runner.list_uploaded()
    except (OSError, RuntimeError, ValueError, urllib.error.URLError) as exc:
        return {"status": "error", "error": {"code": "COLLECT_FAILED", "message": str(exc)}}

    records: list[dict[str, Any]] = []
    verified_ids: list[str] = []
    for row in uploaded:
        aid = row["assist_id"]
        if queue and aid not in by_assist:
            continue
        item = by_assist.get(aid) or {
            "assist_id": aid,
            "doi": aid,
            "title": row.get("title"),
            "pmid": None,
        }
        out_path = _item_output_path(destination, item)
        dl = runner.download_file_by_id(row["file_id"], str(out_path))
        item["file_id"] = row["file_id"]
        item["executed_utc"] = _utc_now()
        if dl.get("outcome") == "downloaded" and dl.get("file_path"):
            _verify_and_record_pdf(item, Path(dl["file_path"]))
            item["download_via"] = dl.get("via")
            if item.get("validated") is True:
                verified_ids.append(aid)
        else:
            item["outcome"] = "failed"
            item["failure_reason"] = dl.get("failure_reason") or "download_failed"
            item["failure_message"] = str(dl.get("message") or "")[:400]
        records.append(item.copy())
        if queue and queue_path:
            _write_queue(Path(queue_path), queue)

    accept_report = None
    if accept and verified_ids:
        accept_report = runner.accept_batch(verified_ids)
        if accept_report.get("ok") and queue and queue_path:
            accepted_set = set(accept_report.get("accepted_ids") or [])
            for it in queue["items"]:
                if it.get("assist_id") in accepted_set:
                    it["accepted"] = True
                    it["accepted_utc"] = _utc_now()
            _write_queue(Path(queue_path), queue)

    res: dict[str, Any] = {"status": "ok" if records else "empty", "records": records}
    if accept_report is not None:
        res["accept"] = accept_report
    return res


def accept_queue(
    queue_path: str,
    *,
    runner: Any,
    config: LitkitConfig | None = None,
    enable_ablesci: bool = False,
) -> dict[str, Any]:
    """Batch-accept ONLY items in queue that passed local PDF verification."""
    cfg = config or load_config()
    if not cfg.ablesci.enabled and not enable_ablesci:
        return {
            "status": "error",
            "error": {
                "code": "ABLESCI_NOT_ENABLED",
                "message": "Ablesci is disabled by default. Run `litkit auth ablesci --enable --accept-terms`.",
            },
        }
    if not hasattr(runner, "accept_batch"):
        return {
            "status": "error",
            "error": {"code": "INVALID_ARGUMENT", "message": "runner does not support accept_batch"},
        }
    try:
        queue = load_queue(queue_path)
    except ValueError as exc:
        return {"status": "error", "error": {"code": "INVALID_ARGUMENT", "message": str(exc)}}
    ready_ids = [
        it["assist_id"]
        for it in queue["items"]
        if it.get("assist_id")
        and it.get("outcome") == "downloaded"
        and it.get("validated") is True
        and not it.get("accepted")
    ]
    if not ready_ids:
        return {"status": "empty", "queue_path": queue_path, "accepted_ids": [], "message": "no verified unaccepted items"}
    report = runner.accept_batch(ready_ids)
    if report.get("ok"):
        accepted_set = set(report.get("accepted_ids") or [])
        for it in queue["items"]:
            if it.get("assist_id") in accepted_set:
                it["accepted"] = True
                it["accepted_utc"] = _utc_now()
        _write_queue(Path(queue_path), queue)
    return {"status": "ok" if report.get("ok") else "error", "queue_path": queue_path, **report}
