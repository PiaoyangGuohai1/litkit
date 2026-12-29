"""Cascading silent downloader (`cloudget` -> `aria2c` -> stdlib `urllib`) and strict PDF validator."""

from __future__ import annotations

import hashlib
import http.client
import os
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

if __package__:
    from .client import proxy_handlers
    from .config import LitkitConfig, load_config

USER_AGENT = "litkit"
DEFAULT_TIMEOUT = 180.0
DEFAULT_MAX_BYTES = 128 * 1024 * 1024
DEFAULT_CONNECTIONS = 8

_WORD_RE = re.compile(r"[a-z0-9]+")
_STOP_WORDS = {
    "a", "an", "the", "of", "for", "in", "on", "and", "to", "with",
    "by", "from", "via", "using", "at", "into", "is", "are", "as", "that",
}


def redact_url(url: str) -> str:
    """Redact sensitive query parameters (api_key, token) before writing logs or manifests."""
    return re.sub(r"([?&](?:api_key|token)=)[^&]+", r"\1***", url, flags=re.I)


def find_cloudget() -> str | None:
    """Locate the optional `cloudget` CLI if installed."""
    env_bin = os.environ.get("CLOUDGET_BIN")
    if env_bin and Path(env_bin).is_file() and os.access(env_bin, os.X_OK):
        return env_bin
    found = shutil.which("cloudget")
    if found:
        return found
    local = Path.home() / ".local" / "bin" / "cloudget"
    if local.is_file() and os.access(local, os.X_OK):
        return str(local)
    return None


def find_aria2c() -> str | None:
    """Locate the optional `aria2c` CLI if installed."""
    env_bin = os.environ.get("ARIA2C_BIN")
    if env_bin and Path(env_bin).is_file() and os.access(env_bin, os.X_OK):
        return env_bin
    return shutil.which("aria2c")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("HTTP redirect blocked")


def _download_with_cloudget(
    cloudget_bin: str,
    url: str,
    staged: Path,
    *,
    headers: dict[str, str] | None,
    connections: int,
    timeout: float,
    max_bytes: int,
) -> tuple[bool, str | None]:
    cmd = [cloudget_bin, "url", url, str(staged), "-x", str(max(1, min(connections, 16)))]
    for key, value in (headers or {}).items():
        if key.lower() == "user-agent":
            cmd.extend(["-A", value])
        else:
            cmd.extend(["-H", f"{key}: {value}"])
    try:
        proc = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            timeout=max(timeout, 30.0),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"cloudget error: {exc}"
    aria_ctrl = Path(f"{staged}.aria2")
    if proc.returncode != 0:
        detail = (proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}")[-400:]
        return False, redact_url(f"cloudget failed: {detail}")
    if aria_ctrl.exists():
        return False, "cloudget left incomplete .aria2 control file"
    if not staged.is_file():
        return False, "cloudget produced no output file"
    size = staged.stat().st_size
    if size <= 0:
        return False, "cloudget downloaded empty file"
    if size > max_bytes:
        return False, f"file exceeds size limit ({size} > {max_bytes})"
    return True, None


def _download_with_aria2c(
    aria2c_bin: str,
    url: str,
    staged: Path,
    *,
    headers: dict[str, str] | None,
    connections: int,
    timeout: float,
    max_bytes: int,
) -> tuple[bool, str | None]:
    conns = str(max(1, min(connections, 16)))
    cmd = [
        aria2c_bin,
        "--allow-overwrite=true",
        "--auto-file-renaming=false",
        "--console-log-level=error",
        "--summary-interval=0",
        "-x",
        conns,
        "-s",
        conns,
        "-d",
        str(staged.parent),
        "-o",
        staged.name,
    ]
    for key, value in (headers or {}).items():
        if key.lower() == "user-agent":
            cmd.extend(["--user-agent", value])
        else:
            cmd.extend(["--header", f"{key}: {value}"])
    cmd.append(url)
    try:
        proc = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            timeout=max(timeout, 30.0),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"aria2c error: {exc}"
    aria_ctrl = Path(f"{staged}.aria2")
    if proc.returncode != 0:
        detail = (proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}")[-400:]
        return False, redact_url(f"aria2c failed: {detail}")
    if aria_ctrl.exists():
        return False, "aria2c left incomplete .aria2 control file"
    if not staged.is_file():
        return False, "aria2c produced no output file"
    size = staged.stat().st_size
    if size <= 0:
        return False, "aria2c downloaded empty file"
    if size > max_bytes:
        return False, f"file exceeds size limit ({size} > {max_bytes})"
    return True, None


def _download_with_urllib(
    url: str,
    staged: Path,
    *,
    headers: dict[str, str] | None,
    timeout: float,
    max_bytes: int,
    allow_redirects: bool,
    config: LitkitConfig | None = None,
) -> tuple[bool, int | None, str, int | None, str | None]:
    req_headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    handlers = proxy_handlers(config or load_config()) if __package__ else []
    if not __package__ and config and config.network.proxy:
        handlers.append(urllib.request.ProxyHandler({"http": config.network.proxy, "https": config.network.proxy}))
    if not allow_redirects:
        handlers.append(_NoRedirect())
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = int(resp.status)
            ctype = resp.headers.get("Content-Type", "")
            declared_raw = resp.headers.get("Content-Length")
            declared = int(declared_raw) if declared_raw and declared_raw.isdigit() else None
            if declared is not None and declared > max_bytes:
                return False, status, ctype, declared, f"response exceeds size limit ({declared} > {max_bytes})"
            total = 0
            try:
                with staged.open("wb") as fh:
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > max_bytes:
                            return False, status, ctype, declared, f"response exceeds size limit ({total} > {max_bytes})"
                        fh.write(chunk)
            except http.client.IncompleteRead as exc:
                return False, status, ctype, declared, f"incomplete HTTP read: {total + len(exc.partial)} bytes"
            if status != 200:
                return False, status, ctype, declared, f"HTTP {status}"
            if declared is not None and total != declared:
                return False, status, ctype, declared, f"truncated: received {total} of {declared} bytes"
            if total <= 0:
                return False, status, ctype, declared, "empty response"
            return True, status, ctype, declared, None
    except urllib.error.HTTPError as exc:
        return (
            False,
            int(exc.code),
            exc.headers.get("Content-Type", "") if exc.headers else "",
            None,
            f"HTTP {exc.code}: {exc.reason}",
        )
    except (urllib.error.URLError, ValueError, TimeoutError, OSError) as exc:
        return False, None, "", None, redact_url(str(exc))


def download_file(
    url: str,
    dest: Path | str,
    *,
    headers: dict[str, str] | None = None,
    connections: int = DEFAULT_CONNECTIONS,
    timeout: float = DEFAULT_TIMEOUT,
    max_bytes: int = DEFAULT_MAX_BYTES,
    prefer_cloudget: bool = True,
    prefer_aria2c: bool = True,
    fallback_urllib: bool = True,
    allow_redirects: bool = True,
    no_overwrite: bool = False,
    allow_http: bool = False,
    config: LitkitConfig | None = None,
) -> dict[str, Any]:
    """Cascade silently through `cloudget` -> `aria2c` -> stdlib `urllib` streaming downloader."""
    parsed = urllib.parse.urlsplit(url)
    allowed_schemes = ("https", "http") if allow_http else ("https",)
    if parsed.scheme not in allowed_schemes or not parsed.hostname:
        return {"ok": False, "via": None, "error": "only https URLs are supported"}
    target = Path(dest)
    target.parent.mkdir(parents=True, exist_ok=True)
    if no_overwrite and target.exists():
        return {"ok": False, "via": None, "error": f"target already exists: {target}"}

    def _finalize(staged_file: Path, via: str, http_status: int | None = 200, ctype: str = "", declared: int | None = None) -> dict[str, Any]:
        size = staged_file.stat().st_size
        sha256 = _sha256_file(staged_file)
        if no_overwrite:
            os.link(staged_file, target)
        else:
            os.replace(staged_file, target)
        return {
            "ok": True,
            "via": via,
            "path": str(target),
            "size_bytes": size,
            "sha256": sha256,
            "http_status": http_status,
            "content_type": ctype,
            "declared_bytes": declared,
            "error": None,
        }

    errors: list[str] = []
    with tempfile.TemporaryDirectory(prefix=".litkit-dl-", dir=target.parent) as stage_dir:
        staged = Path(stage_dir) / (target.name or "payload")

        # 1. cloudget (if installed)
        cg_bin = find_cloudget() if prefer_cloudget else None
        if cg_bin and allow_redirects:
            ok, err = _download_with_cloudget(
                cg_bin,
                url,
                staged,
                headers=headers,
                connections=connections,
                timeout=timeout,
                max_bytes=max_bytes,
            )
            if ok:
                return _finalize(staged, "cloudget")
            errors.append(err or "cloudget failed")
            staged.unlink(missing_ok=True)

        # 2. aria2c (if installed)
        a2_bin = find_aria2c() if prefer_aria2c else None
        if a2_bin and allow_redirects:
            ok, err = _download_with_aria2c(
                a2_bin,
                url,
                staged,
                headers=headers,
                connections=connections,
                timeout=timeout,
                max_bytes=max_bytes,
            )
            if ok:
                return _finalize(staged, "aria2c")
            errors.append(err or "aria2c failed")
            staged.unlink(missing_ok=True)

        if not fallback_urllib:
            return {"ok": False, "via": "cloudget" if cg_bin else ("aria2c" if a2_bin else None), "error": "; ".join(errors) or "no downloader available"}

        # 3. Built-in stdlib urllib streaming fallback
        ok, status, ctype, declared, err = _download_with_urllib(
            url,
            staged,
            headers=headers,
            timeout=timeout,
            max_bytes=max_bytes,
            allow_redirects=allow_redirects,
            config=config,
        )
        if not ok:
            if err:
                errors.append(f"urllib: {err}" if errors else err)
            return {
                "ok": False,
                "via": "urllib",
                "http_status": status,
                "content_type": ctype,
                "declared_bytes": declared,
                "error": "; ".join(errors),
            }
        return _finalize(staged, "urllib", http_status=status, ctype=ctype, declared=declared)


def _content_words(text: str) -> set[str]:
    return {w for w in _WORD_RE.findall(text.lower()) if len(w) >= 3 and w not in _STOP_WORDS}


def title_matches_text(expected_title: str, extracted_text: str) -> bool | None:
    """Return True/False when extracted text is dense enough to check, or None for scans."""
    expected = _content_words(expected_title)
    if not expected:
        return None
    compact = "".join(extracted_text.split())
    if len(compact) < 40:
        return None
    actual = _content_words(extracted_text)
    overlap = len(expected & actual) / len(expected)
    return overlap >= 0.5


def _probe_pdf_pages_and_text(target: Path, *, want_text: bool) -> tuple[int | None, str | None]:
    """Extract page count and optional pages 1-2 text via PyMuPDF (if installed) or poppler CLI."""
    try:
        import pymupdf  # type: ignore[import-not-found]

        doc = pymupdf.open(target)
        try:
            pages = len(doc)
            text = None
            if want_text:
                chunks = [doc[i].get_text("text") for i in range(min(2, pages))]
                text = "\n".join(chunks)
            return pages, text
        finally:
            doc.close()
    except Exception:  # noqa: BLE001
        pass

    pages = None
    text = None
    pdfinfo_bin = shutil.which("pdfinfo")
    if pdfinfo_bin:
        try:
            proc = subprocess.run([pdfinfo_bin, str(target)], check=False, capture_output=True, text=True, timeout=30)
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    if line.startswith("Pages:"):
                        raw = line.split(":", 1)[1].strip()
                        if raw.isdigit():
                            pages = int(raw)
                        break
        except (OSError, subprocess.TimeoutExpired):
            pass

    if want_text:
        pdftotext_bin = shutil.which("pdftotext")
        if pdftotext_bin:
            try:
                proc = subprocess.run(
                    [pdftotext_bin, "-f", "1", "-l", "2", str(target), "-"],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                if proc.returncode == 0:
                    text = proc.stdout
            except (OSError, subprocess.TimeoutExpired):
                pass
    return pages, text


def validate_pdf(
    path: Path | str,
    *,
    expected_title: str | None = None,
    min_pages: int = 1,
) -> dict[str, Any]:
    """Validate `%PDF-` header, `%%EOF` trailer, optional page count, and optional page 1-2 title match."""
    target = Path(path)
    if not target.is_file():
        return {"valid": False, "reason": "file_missing", "size_bytes": 0, "pages": None, "title_match": None, "sha256": None}
    size = target.stat().st_size
    if size < 8:
        return {"valid": False, "reason": "too_small", "size_bytes": size, "pages": None, "title_match": None, "sha256": None}
    with target.open("rb") as fh:
        head = fh.read(16)
        fh.seek(max(0, size - 4096))
        tail = fh.read(4096)
    if not head.startswith(b"%PDF-"):
        return {"valid": False, "reason": "not_a_pdf", "size_bytes": size, "pages": None, "title_match": None, "sha256": None}
    if b"%%EOF" not in tail:
        return {"valid": False, "reason": "truncated_pdf", "size_bytes": size, "pages": None, "title_match": None, "sha256": None}

    pages, extracted_text = _probe_pdf_pages_and_text(target, want_text=bool(expected_title))
    if pages is not None and pages < min_pages:
        return {
            "valid": False,
            "reason": f"too_few_pages:{pages}",
            "size_bytes": size,
            "pages": pages,
            "title_match": None,
            "sha256": None,
        }

    title_match: bool | None = None
    if expected_title and extracted_text is not None:
        title_match = title_matches_text(expected_title, extracted_text)
    if title_match is False:
        return {
            "valid": False,
            "reason": "title_mismatch",
            "size_bytes": size,
            "pages": pages,
            "title_match": False,
            "sha256": _sha256_file(target),
        }
    return {
        "valid": True,
        "reason": None,
        "size_bytes": size,
        "pages": pages,
        "title_match": title_match,
        "sha256": _sha256_file(target),
    }
