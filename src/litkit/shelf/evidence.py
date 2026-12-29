"""Resolve Litkit settings for a portable paper export."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..config import LitkitConfig
from .paper_notes import paper_evidence
from .store import get_shelf_dir


def export_evidence(
    target: str | Path, *, shelf_dir: Path | None = None, config: LitkitConfig | None = None
) -> dict[str, Any]:
    return paper_evidence(target, get_shelf_dir(shelf_dir, config=config))
