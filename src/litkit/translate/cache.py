"""Thread-safe SQLite translation and sync snapshot cache."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from ..config import LitkitConfig, load_config


class TranslationCache:
    """Thread-safe SQLite cache keyed by SHA-256 of (kind, source text)."""

    def __init__(self, path: Path | str | None = None, *, config: LitkitConfig | None = None):
        if path is None:
            cfg = config or load_config()
            resolved = cfg.translate.cache_path
        else:
            resolved = Path(path).expanduser()
        self.path = resolved
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS translations (
                hash TEXT PRIMARY KEY,
                zh TEXT NOT NULL,
                model TEXT NOT NULL,
                updated_at REAL NOT NULL
            )"""
        )
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS sync_snapshots (
                en_path TEXT PRIMARY KEY,
                zh_path TEXT NOT NULL,
                en_sha TEXT NOT NULL,
                zh_sha TEXT NOT NULL,
                pairs_json TEXT NOT NULL,
                updated_at REAL NOT NULL
            )"""
        )
        self._conn.commit()

    def get_snapshot(self, en_path: Path) -> dict[str, Any] | None:
        key = str(en_path.resolve())
        with self._lock:
            row = self._conn.execute(
                "SELECT zh_path, en_sha, zh_sha, pairs_json, updated_at FROM sync_snapshots WHERE en_path = ?",
                (key,),
            ).fetchone()
        if not row:
            return None
        return {
            "en_path": key,
            "zh_path": row[0],
            "en_sha": row[1],
            "zh_sha": row[2],
            "pairs": json.loads(row[3]),
            "updated_at": row[4],
        }

    def put_snapshot(
        self,
        en_path: Path,
        zh_path: Path,
        en_sha: str,
        zh_sha: str,
        pairs: list[list[str]],
    ) -> None:
        now = time.time()
        with self._lock:
            self._conn.execute(
                """INSERT OR REPLACE INTO sync_snapshots
                   (en_path, zh_path, en_sha, zh_sha, pairs_json, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    str(en_path.resolve()),
                    str(zh_path.resolve()),
                    en_sha,
                    zh_sha,
                    json.dumps(pairs, ensure_ascii=False),
                    now,
                ),
            )
            self._conn.commit()

    def get_many(self, hashes: list[str]) -> dict[str, tuple[str, str]]:
        if not hashes:
            return {}
        with self._lock:
            placeholders = ",".join("?" for _ in hashes)
            rows = self._conn.execute(
                f"SELECT hash, zh, model FROM translations WHERE hash IN ({placeholders})",
                hashes,
            ).fetchall()
        return {h: (zh, model) for h, zh, model in rows}

    def put_many(self, items: list[tuple[str, str, str]]) -> None:
        if not items:
            return
        now = time.time()
        with self._lock:
            self._conn.executemany(
                "INSERT OR REPLACE INTO translations (hash, zh, model, updated_at) VALUES (?, ?, ?, ?)",
                [(h, zh, model, now) for h, zh, model in items],
            )
            self._conn.commit()

    def clear(self) -> int:
        with self._lock:
            cur = self._conn.execute("DELETE FROM translations")
            self._conn.commit()
            return cur.rowcount

    def close(self) -> None:
        with self._lock:
            self._conn.close()
