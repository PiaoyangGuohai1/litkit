#!/usr/bin/env python3
"""Scan the distributable Litkit package to verify zero personal identifiers, private paths, or leaked credentials."""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path

_GUARD_KEY = b"litkit-oss-sanitize-guard-v1"

# Keyed BLAKE2s-96 digests of lowercased forbidden substrings, grouped by length
# so the guard script itself contains zero plaintext personal identifiers.
_FORBIDDEN_CJK_DIGESTS_BY_LEN: dict[int, frozenset[str]] = {
    6: frozenset({"35ad1368074fb94aeb357149"}),
}
_CJK_WINDOW_LENS: tuple[int, ...] = tuple(sorted(_FORBIDDEN_CJK_DIGESTS_BY_LEN))

_FORBIDDEN_ASCII_DIGESTS_BY_LEN: dict[int, frozenset[str]] = {
    6: frozenset({"88c58c9279b13cbc0f95f0bb"}),
    9: frozenset({"a5e6944e705696a2f05dcb98"}),
    11: frozenset({"5e28b5bf538cec9601fc8d72", "11baf4fdd3dc91acad8252d2"}),
    12: frozenset({"076e15c087cfbdc17ffba8bd", "0de61bdc0f14e0862bdff96d"}),
    14: frozenset({"2bf643c9b0868afad9b935fb", "e8637c0f88834b4eb3b5d352"}),
    17: frozenset({"bd5d5f79d868a7af6455baca"}),
}
_ASCII_WINDOW_LENS: tuple[int, ...] = tuple(sorted(_FORBIDDEN_ASCII_DIGESTS_BY_LEN))

# Regional mirror digest forbidden in code/skills/tests/pyproject.toml (allowed only in ZH docs).
_MIRROR_DIGEST_LEN = 13
_MIRROR_DIGEST = "4be98171ccef14dfaca2aafb"

_ALLOWED_DOC_USERS = frozenset(
    {"alice", "bob", "user", "username", "yourname", "you", "runner", "example"}
)
_USER_HOME_PATH_RE = re.compile(r"/(?:Users|home)/([A-Za-z0-9._-]+)(?:/|\b)")
_PRIVATE_KEY_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")

_SECRET_RE = re.compile(
    r"(?:gh[pousr]_|github_pat_|sk-|AKIA|AIza)[a-zA-Z0-9_-]{16,}"
    r"|(?i:\b(?:api[_-]?key|access_token|password|secret)\s*[:=]\s*['\"]?[\w+/.-]{16,})"
)
_IGNORED_DIR_NAMES = frozenset(
    {".git", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "dist", "build"}
)
_IGNORED_FILE_NAMES = frozenset({".DS_Store"})


def _digest_window(text_lower: str) -> str:
    return hashlib.blake2s(text_lower.encode("utf-8"), key=_GUARD_KEY, digest_size=12).hexdigest()


def iter_repo_files(root: Path) -> list[Path]:
    resolved_root = root.resolve()
    if (resolved_root / ".git").exists():
        names = subprocess.check_output(
            ["git", "-C", str(resolved_root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            timeout=15,
        )
        return [resolved_root / os.fsdecode(name) for name in names.split(b"\0") if name]

    walked: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(resolved_root):
        dirnames[:] = [d for d in sorted(dirnames) if d not in _IGNORED_DIR_NAMES and not d.endswith(".egg-info")]
        for fname in sorted(filenames):
            if fname in _IGNORED_FILE_NAMES or fname.endswith((".pyc", ".pyo")):
                continue
            fpath = Path(dirpath) / fname
            if fpath.is_file():
                walked.append(fpath)
    return walked


def scan_line(line: str, *, rel_name: str = "") -> list[str]:
    findings: list[str] = []
    low = line.lower()
    n = len(low)
    strict_mirror_scope = rel_name == "pyproject.toml" or rel_name.startswith(("src/", "skills/", "tests/"))

    for idx, ch in enumerate(low):
        code = ord(ch)
        if code >= 0x4E00:
            for clen in _CJK_WINDOW_LENS:
                if idx + clen <= n and _digest_window(low[idx : idx + clen]) in _FORBIDDEN_CJK_DIGESTS_BY_LEN[clen]:
                    findings.append(f"forbidden personal CJK token (len={clen}) at col {idx + 1}")
        elif ("a" <= ch <= "z") or ("0" <= ch <= "9"):
            for wlen in _ASCII_WINDOW_LENS:
                if idx + wlen <= n and _digest_window(low[idx : idx + wlen]) in _FORBIDDEN_ASCII_DIGESTS_BY_LEN[wlen]:
                    findings.append(f"forbidden personal ASCII token (len={wlen}) at col {idx + 1}")
            if strict_mirror_scope and idx + _MIRROR_DIGEST_LEN <= n:
                if _digest_window(low[idx : idx + _MIRROR_DIGEST_LEN]) == _MIRROR_DIGEST:
                    findings.append(f"forbidden regional mirror reference in {rel_name} at col {idx + 1}")

    for m in _USER_HOME_PATH_RE.finditer(line):
        uname = m.group(1)
        if uname.lower() not in _ALLOWED_DOC_USERS:
            findings.append("hardcoded user home path")

    if _SECRET_RE.search(line):
        findings.append("possible embedded credential")
    if _PRIVATE_KEY_RE.search(line):
        findings.append("PEM private key header detected")

    return findings


def scan_repository(root: Path) -> tuple[int, list[str]]:
    files = iter_repo_files(root)
    violations: list[str] = []
    for fpath in files:
        rel_str = str(fpath.relative_to(root.resolve()))
        if fpath.is_symlink() or not fpath.is_file() or fpath.name.endswith(".env"):
            violations.append(f"{rel_str}: unexpected link or environment file")
            continue
        raw = fpath.read_bytes()
        if b"\x00" in raw:
            violations.append(f"{rel_str}: unexpected binary file")
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            violations.append(f"{rel_str}: unexpected binary file")
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                continue
            for reason in scan_line(line, rel_name=rel_str):
                violations.append(f"{rel_str}:{lineno}: {reason}")
    return len(files), violations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify zero personal identifiers or leaked secrets.")
    root = Path(__file__).resolve().parents[1]
    parser.add_argument("--root", default=root / "litkit" if (root / "scripts/public-files.txt").exists() else root)
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    count, violations = scan_repository(root)
    if not count:
        parser.error("No files to scan")
    if violations:
        sys.stderr.write(f"FAILED: {len(violations)} violation(s) across {count} files:\n")
        for v in violations:
            sys.stderr.write(f"  - {v}\n")
        return 1
    sys.stdout.write(f"OK: scanned {count} files in {root.name} — 0 sanitization violations.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
