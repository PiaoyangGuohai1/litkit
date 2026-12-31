"""4-layer configuration, starter config init, diagnostics (`doctor`), and Ablesci opt-in settings.

Precedence (highest to lowest):
1. Explicit CLI / caller arguments
2. Environment variables (`LITKIT_*`, `OPENAI_*`, `UNPAYWALL_EMAIL`, `NCBI_*`, `OPENALEX_*`, `HTTP_PROXY`/`HTTPS_PROXY`)
3. User config file (`~/.config/litkit/config.toml`, mode `0600`)
4. Generic built-in defaults (zero hardcoded personal paths or endpoints)
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from . import __version__

DEFAULT_SHELF_PORT = 18900
DEFAULT_CATEGORIES: tuple[str, ...] = (
    "Methods & Theory",
    "Systems & Engineering",
    "AI & Machine Learning",
    "Biology & Medicine",
    "Reviews & Surveys",
    "General",
)
DEFAULT_TIMEOUT_SECONDS = 30.0
DEFAULT_DOWNLOAD_TIMEOUT_SECONDS = 120.0
DEFAULT_LLM_TIMEOUT_SECONDS = 60.0
DEFAULT_TRANSLATE_WORKERS = 4
DEFAULT_ABLESCI_SESSION = "litkit-ablesci"
PDF_INSTALL_HINT = 'In the Litkit source directory run uv tool install --editable ".[pdf]" --python 3.12'


def default_config_path(home: Path | None = None) -> Path:
    base = home if home is not None else Path.home()
    return base / ".config" / "litkit" / "config.toml"


def default_shelf_dir(home: Path | None = None) -> Path:
    base = home if home is not None else Path.home()
    return base / "PaperLibrary"


def default_translate_cache_path(home: Path | None = None) -> Path:
    base = home if home is not None else Path.home()
    return base / ".cache" / "litkit" / "translate.sqlite"


def _parse_bool(val: Any, default: bool) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        tok = val.strip().lower()
        if tok in {"1", "true", "yes", "on"}:
            return True
        if tok in {"0", "false", "no", "off"}:
            return False
    return default


def _parse_int(val: Any, default: int, *, minimum: int = 1) -> int:
    if val is None or isinstance(val, bool):
        return default
    try:
        parsed = int(val)
        return parsed if parsed >= minimum else default
    except (TypeError, ValueError):
        return default


def _parse_float(val: Any, default: float, *, minimum: float = 0.1) -> float:
    if val is None or isinstance(val, bool):
        return default
    try:
        parsed = float(val)
        return parsed if parsed >= minimum else default
    except (TypeError, ValueError):
        return default


def _parse_str_list(val: Any, default: tuple[str, ...]) -> tuple[str, ...]:
    if isinstance(val, (list, tuple)):
        items = [str(x).strip() for x in val if str(x).strip()]
        return tuple(items) if items else default
    if isinstance(val, str) and val.strip():
        items = [x.strip() for x in val.split(",") if x.strip()]
        return tuple(items) if items else default
    return default


@dataclass(frozen=True)
class ShelfConfig:
    dir: Path
    port: int = DEFAULT_SHELF_PORT
    categories: tuple[str, ...] = DEFAULT_CATEGORIES
    related_notes_dirs: tuple[Path, ...] = ()


@dataclass(frozen=True)
class SearchConfig:
    unpaywall_email: str = ""
    ncbi_email: str = ""
    ncbi_api_key: str = ""
    openalex_api_key: str = ""
    openalex_mailto: str = ""


@dataclass(frozen=True)
class NetworkConfig:
    proxy: str = ""
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    download_timeout_seconds: float = DEFAULT_DOWNLOAD_TIMEOUT_SECONDS


@dataclass(frozen=True)
class LLMConfig:
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    cli_engine: str = ""
    timeout_seconds: float = DEFAULT_LLM_TIMEOUT_SECONDS


@dataclass(frozen=True)
class TranslateConfig:
    cache_path: Path = field(default_factory=default_translate_cache_path)
    workers: int = DEFAULT_TRANSLATE_WORKERS


@dataclass(frozen=True)
class AblesciConfig:
    enabled: bool = False
    runner: str = "auto"  # auto | cookie | browser
    terms_accepted_at: str = ""
    browser_session: str = DEFAULT_ABLESCI_SESSION


@dataclass(frozen=True)
class LitkitConfig:
    config_path: Path
    shelf: ShelfConfig
    search: SearchConfig
    network: NetworkConfig
    llm: LLMConfig
    translate: TranslateConfig
    ablesci: AblesciConfig
    home_dir: Path = field(default_factory=Path.home)

    def to_safe_dict(self) -> dict[str, Any]:
        """Return a redacted summary safe for CLI/MCP JSON output (never includes secrets)."""
        return {
            "config_path": str(self.config_path),
            "config_exists": self.config_path.is_file(),
            "shelf": {
                "dir": str(self.shelf.dir),
                "port": self.shelf.port,
                "categories": list(self.shelf.categories),
                "related_notes_dirs": [str(p) for p in self.shelf.related_notes_dirs],
            },
            "search": {
                "unpaywall_email_set": bool(self.search.unpaywall_email),
                "ncbi_email_set": bool(self.search.ncbi_email),
                "ncbi_api_key_set": bool(self.search.ncbi_api_key),
                "openalex_api_key_set": bool(self.search.openalex_api_key),
                "openalex_mailto_set": bool(self.search.openalex_mailto),
            },
            "network": {
                "proxy_configured": bool(self.network.proxy),
                "timeout_seconds": self.network.timeout_seconds,
                "download_timeout_seconds": self.network.download_timeout_seconds,
            },
            "llm": {
                "base_url": self.llm.base_url,
                "model": self.llm.model,
                "api_key_set": bool(self.llm.api_key),
                "cli_engine": self.llm.cli_engine,
                "timeout_seconds": self.llm.timeout_seconds,
            },
            "translate": {
                "cache_path": str(self.translate.cache_path),
                "workers": self.translate.workers,
            },
            "ablesci": {
                "enabled": self.ablesci.enabled,
                "runner": self.ablesci.runner,
                "terms_accepted_at": self.ablesci.terms_accepted_at,
                "browser_session": self.ablesci.browser_session,
            },
        }


def _read_raw_toml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def _expand_path(raw: str | Path, base_home: Path) -> Path:
    s = str(raw)
    if s == "~":
        return base_home
    if s.startswith("~/"):
        return base_home / s[2:]
    return Path(s).expanduser()


def _resolve_config_path(
    config_path: str | Path | None,
    env_map: Mapping[str, str],
    base_home: Path,
) -> Path:
    if config_path is not None:
        return _expand_path(config_path, base_home)
    if env_map.get("LITKIT_CONFIG", "").strip():
        return _expand_path(os.path.expandvars(env_map["LITKIT_CONFIG"].strip()), base_home)
    return default_config_path(base_home)


def load_config(
    *,
    config_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    shelf_dir: str | Path | None = None,
    shelf_port: int | None = None,
) -> LitkitConfig:
    """Resolve effective configuration across all 4 layers."""
    env_map = os.environ if env is None else env
    base_home = (home if home is not None else Path.home()).expanduser()
    eff_cfg_path = _resolve_config_path(config_path, env_map, base_home)

    data = _read_raw_toml(eff_cfg_path)
    shelf_tbl = data.get("shelf") if isinstance(data.get("shelf"), dict) else {}
    search_tbl = data.get("search") if isinstance(data.get("search"), dict) else {}
    net_tbl = data.get("network") if isinstance(data.get("network"), dict) else {}
    llm_tbl = data.get("llm") if isinstance(data.get("llm"), dict) else {}
    trans_tbl = data.get("translate") if isinstance(data.get("translate"), dict) else {}
    ab_tbl = data.get("ablesci") if isinstance(data.get("ablesci"), dict) else {}

    # Shelf
    raw_shelf_dir: str | Path = shelf_tbl.get("dir") or default_shelf_dir(base_home)
    if env_map.get("PAPER_LIBRARY_DIR", "").strip():
        raw_shelf_dir = os.path.expandvars(env_map["PAPER_LIBRARY_DIR"].strip())
    if env_map.get("LITKIT_SHELF_DIR", "").strip():
        raw_shelf_dir = os.path.expandvars(env_map["LITKIT_SHELF_DIR"].strip())
    if shelf_dir is not None:
        raw_shelf_dir = shelf_dir
    raw_shelf_port = _parse_int(shelf_tbl.get("port"), DEFAULT_SHELF_PORT, minimum=0)
    if env_map.get("LITKIT_SHELF_PORT", "").strip():
        raw_shelf_port = _parse_int(env_map["LITKIT_SHELF_PORT"], raw_shelf_port, minimum=0)
    if shelf_port is not None:
        raw_shelf_port = _parse_int(shelf_port, raw_shelf_port, minimum=0)
    categories = _parse_str_list(shelf_tbl.get("categories"), DEFAULT_CATEGORIES)
    raw_rel = shelf_tbl.get("related_notes_dirs") or []
    rel_dirs = tuple(
        Path(os.path.expandvars(str(p).strip())).expanduser()
        for p in (raw_rel if isinstance(raw_rel, list) else [])
        if str(p).strip()
    )

    # Search
    unpaywall_email = str(search_tbl.get("unpaywall_email") or "").strip()
    if "UNPAYWALL_EMAIL" in env_map:
        unpaywall_email = env_map["UNPAYWALL_EMAIL"].strip()
    ncbi_email = str(search_tbl.get("ncbi_email") or "").strip()
    if env_map.get("NCBI_EMAIL", "").strip():
        ncbi_email = env_map["NCBI_EMAIL"].strip()
    ncbi_api_key = str(search_tbl.get("ncbi_api_key") or "").strip()
    if env_map.get("NCBI_API_KEY", "").strip():
        ncbi_api_key = env_map["NCBI_API_KEY"].strip()
    openalex_api_key = str(search_tbl.get("openalex_api_key") or "").strip()
    if env_map.get("OPENALEX_API_KEY", "").strip():
        openalex_api_key = env_map["OPENALEX_API_KEY"].strip()
    openalex_mailto = str(search_tbl.get("openalex_mailto") or "").strip()
    if env_map.get("OPENALEX_MAILTO", "").strip():
        openalex_mailto = env_map["OPENALEX_MAILTO"].strip()

    # Network
    proxy = str(net_tbl.get("proxy") or "").strip()
    if env_map.get("LITKIT_PROXY", "").strip():
        proxy = env_map["LITKIT_PROXY"].strip()
    timeout_sec = _parse_float(net_tbl.get("timeout_seconds"), DEFAULT_TIMEOUT_SECONDS)
    if env_map.get("LITKIT_TIMEOUT", "").strip():
        timeout_sec = _parse_float(env_map["LITKIT_TIMEOUT"], timeout_sec)
    dl_timeout_sec = _parse_float(net_tbl.get("download_timeout_seconds"), DEFAULT_DOWNLOAD_TIMEOUT_SECONDS)

    # LLM (OpenAI-compatible primary + optional CLI engine)
    llm_base = str(llm_tbl.get("base_url") or "").strip()
    for k in ("OPENAI_BASE_URL", "LITKIT_LLM_BASE_URL"):
        if env_map.get(k, "").strip():
            llm_base = env_map[k].strip()
    llm_key = str(llm_tbl.get("api_key") or "").strip()
    for k in ("OPENAI_API_KEY", "LITKIT_LLM_API_KEY"):
        if env_map.get(k, "").strip():
            llm_key = env_map[k].strip()
    llm_model = str(llm_tbl.get("model") or "").strip()
    for k in ("OPENAI_MODEL", "LITKIT_LLM_MODEL"):
        if env_map.get(k, "").strip():
            llm_model = env_map[k].strip()
    llm_cli = str(llm_tbl.get("cli_engine") or "").strip()
    if env_map.get("LITKIT_LLM_CLI_ENGINE", "").strip():
        llm_cli = env_map["LITKIT_LLM_CLI_ENGINE"].strip()
    llm_timeout = _parse_float(llm_tbl.get("timeout_seconds"), DEFAULT_LLM_TIMEOUT_SECONDS)

    # Translate
    raw_cache: str | Path = trans_tbl.get("cache_path") or default_translate_cache_path(base_home)
    if env_map.get("LITKIT_TRANSLATE_CACHE", "").strip():
        raw_cache = os.path.expandvars(env_map["LITKIT_TRANSLATE_CACHE"].strip())
    trans_workers = _parse_int(trans_tbl.get("workers"), DEFAULT_TRANSLATE_WORKERS)

    # Ablesci (Layer 1 opt-in; never reads cookie from config.toml)
    ab_enabled = _parse_bool(ab_tbl.get("enabled"), False)
    if env_map.get("LITKIT_ABLESCI_ENABLED", "").strip():
        ab_enabled = _parse_bool(env_map["LITKIT_ABLESCI_ENABLED"], ab_enabled)
    ab_runner = str(ab_tbl.get("runner") or "auto").strip().lower()
    if env_map.get("LITKIT_ABLESCI_RUNNER", "").strip():
        ab_runner = env_map["LITKIT_ABLESCI_RUNNER"].strip().lower()
    if ab_runner not in {"auto", "cookie", "browser"}:
        ab_runner = "auto"
    ab_terms = str(ab_tbl.get("terms_accepted_at") or "").strip()
    ab_session = str(ab_tbl.get("browser_session") or DEFAULT_ABLESCI_SESSION).strip() or DEFAULT_ABLESCI_SESSION

    return LitkitConfig(
        config_path=eff_cfg_path,
        shelf=ShelfConfig(
            dir=_expand_path(raw_shelf_dir, base_home),
            port=raw_shelf_port,
            categories=categories,
            related_notes_dirs=rel_dirs,
        ),
        search=SearchConfig(
            unpaywall_email=unpaywall_email,
            ncbi_email=ncbi_email,
            ncbi_api_key=ncbi_api_key,
            openalex_api_key=openalex_api_key,
            openalex_mailto=openalex_mailto,
        ),
        network=NetworkConfig(
            proxy=proxy,
            timeout_seconds=timeout_sec,
            download_timeout_seconds=dl_timeout_sec,
        ),
        llm=LLMConfig(
            base_url=llm_base,
            api_key=llm_key,
            model=llm_model,
            cli_engine=llm_cli,
            timeout_seconds=llm_timeout,
        ),
        translate=TranslateConfig(
            cache_path=_expand_path(raw_cache, base_home),
            workers=trans_workers,
        ),
        ablesci=AblesciConfig(
            enabled=ab_enabled,
            runner=ab_runner,
            terms_accepted_at=ab_terms,
            browser_session=ab_session,
        ),
        home_dir=base_home,
    )


def _toml_str(val: str) -> str:
    return json.dumps(val, ensure_ascii=False)


def _toml_str_list(items: list[str] | tuple[str, ...]) -> str:
    if not items:
        return "[]"
    lines = ["["]
    for it in items:
        lines.append(f"  {_toml_str(it)},")
    lines.append("]")
    return "\n".join(lines)


def render_config_toml(
    *,
    shelf_dir: str = "~/PaperLibrary",
    shelf_port: int = DEFAULT_SHELF_PORT,
    categories: tuple[str, ...] | list[str] = DEFAULT_CATEGORIES,
    related_notes_dirs: tuple[str, ...] | list[str] = (),
    unpaywall_email: str = "",
    ncbi_email: str = "",
    openalex_mailto: str = "",
    proxy: str = "",
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    download_timeout_seconds: float = DEFAULT_DOWNLOAD_TIMEOUT_SECONDS,
    llm_base_url: str = "",
    llm_model: str = "",
    llm_api_key: str = "",
    llm_cli_engine: str = "",
    llm_timeout_seconds: float = DEFAULT_LLM_TIMEOUT_SECONDS,
    translate_cache_path: str = "~/.cache/litkit/translate.sqlite",
    translate_workers: int = DEFAULT_TRANSLATE_WORKERS,
    ablesci_enabled: bool = False,
    ablesci_runner: str = "auto",
    ablesci_terms_accepted_at: str = "",
    ablesci_browser_session: str = DEFAULT_ABLESCI_SESSION,
) -> str:
    """Render a clean, valid TOML config file (never writes ABLESCI_COOKIE)."""
    lines = [
        "# litkit configuration (~/.config/litkit/config.toml)",
        "# Precedence: CLI flags > environment variables > config.toml > defaults.",
        "",
        "[shelf]",
        f"dir = {_toml_str(shelf_dir)}",
        f"port = {int(shelf_port)}",
        f"categories = {_toml_str_list(list(categories))}",
        f"related_notes_dirs = {_toml_str_list(list(related_notes_dirs))}",
        "",
        "[search]",
        f"unpaywall_email = {_toml_str(unpaywall_email)}",
        f"ncbi_email = {_toml_str(ncbi_email)}",
        f"openalex_mailto = {_toml_str(openalex_mailto)}",
        "",
        "[network]",
        f"proxy = {_toml_str(proxy)}",
        f"timeout_seconds = {float(timeout_seconds)}",
        f"download_timeout_seconds = {float(download_timeout_seconds)}",
        "",
        "[llm]",
        f"base_url = {_toml_str(llm_base_url)}",
        f"model = {_toml_str(llm_model)}",
    ]
    if llm_api_key:
        lines.append(f"api_key = {_toml_str(llm_api_key)}")
    else:
        lines.append('# Prefer setting OPENAI_API_KEY in environment instead of saving keys here.')
        lines.append('api_key = ""')
    lines.extend(
        [
            f"cli_engine = {_toml_str(llm_cli_engine)}",
            f"timeout_seconds = {float(llm_timeout_seconds)}",
            "",
            "[translate]",
            f"cache_path = {_toml_str(translate_cache_path)}",
            f"workers = {int(translate_workers)}",
            "",
            "[ablesci]",
            "# Layer 1 opt-in (disabled by default). Never store ABLESCI_COOKIE here.",
            f"enabled = {'true' if ablesci_enabled else 'false'}",
            f"runner = {_toml_str(ablesci_runner)}",
            f"terms_accepted_at = {_toml_str(ablesci_terms_accepted_at)}",
            f"browser_session = {_toml_str(ablesci_browser_session)}",
            "",
        ]
    )
    return "\n".join(lines)


def _atomic_write_0600(target: Path, content: str) -> Path:
    target = target.expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.parent / f".{target.name}.tmp"
    tmp_path.write_text(content, encoding="utf-8")
    try:
        os.chmod(tmp_path, 0o600)
    except OSError:
        pass
    tmp_path.replace(target)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    return target


def write_starter_config(
    config_path: Path | None = None,
    *,
    shelf_dir: str | Path | None = None,
    overwrite: bool = False,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[Path, bool]:
    """Create starter `config.toml` (0600). Returns `(path, created_or_updated)`."""
    env_map = os.environ if env is None else env
    base_home = (home if home is not None else Path.home()).expanduser()
    target = _resolve_config_path(config_path, env_map, base_home)
    if target.exists() and not overwrite:
        return target, False
    shelf_display = str(shelf_dir) if shelf_dir is not None else str(default_shelf_dir(base_home))
    cache_display = str(default_translate_cache_path(base_home))
    content = render_config_toml(
        shelf_dir=shelf_display,
        translate_cache_path=cache_display,
    )
    _atomic_write_0600(target, content)
    return target, True


def update_ablesci_config(
    *,
    config_path: Path | None = None,
    enabled: bool | None = None,
    runner: str | None = None,
    accept_terms: bool = False,
    browser_session: str | None = None,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[Path, LitkitConfig]:
    """Update only non-secret `[ablesci]` fields in `config.toml` (0600), preserving all other settings."""
    env_map = os.environ if env is None else env
    base_home = (home if home is not None else Path.home()).expanduser()
    resolved_cfg_path = _resolve_config_path(config_path, env_map, base_home)
    cfg = load_config(config_path=resolved_cfg_path, home=base_home, env={})  # read file + defaults only
    raw = _read_raw_toml(cfg.config_path)
    shelf_tbl = raw.get("shelf") if isinstance(raw.get("shelf"), dict) else {}
    search_tbl = raw.get("search") if isinstance(raw.get("search"), dict) else {}
    net_tbl = raw.get("network") if isinstance(raw.get("network"), dict) else {}
    llm_tbl = raw.get("llm") if isinstance(raw.get("llm"), dict) else {}
    trans_tbl = raw.get("translate") if isinstance(raw.get("translate"), dict) else {}
    ab_tbl = raw.get("ablesci") if isinstance(raw.get("ablesci"), dict) else {}

    eff_enabled = cfg.ablesci.enabled if enabled is None else bool(enabled)
    eff_runner = cfg.ablesci.runner if runner is None else runner.strip().lower()
    if eff_runner not in {"auto", "cookie", "browser"}:
        raise ValueError(f"runner must be one of auto, cookie, browser (got {runner!r})")
    eff_terms = str(ab_tbl.get("terms_accepted_at") or cfg.ablesci.terms_accepted_at)
    if accept_terms:
        eff_terms = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    eff_session = (
        browser_session.strip()
        if isinstance(browser_session, str) and browser_session.strip()
        else cfg.ablesci.browser_session
    )

    content = render_config_toml(
        shelf_dir=str(shelf_tbl.get("dir") or cfg.shelf.dir),
        shelf_port=int(shelf_tbl.get("port") or cfg.shelf.port),
        categories=list(_parse_str_list(shelf_tbl.get("categories"), cfg.shelf.categories)),
        related_notes_dirs=[str(x) for x in (shelf_tbl.get("related_notes_dirs") or [])],
        unpaywall_email=str(search_tbl.get("unpaywall_email") or ""),
        ncbi_email=str(search_tbl.get("ncbi_email") or ""),
        openalex_mailto=str(search_tbl.get("openalex_mailto") or ""),
        proxy=str(net_tbl.get("proxy") or ""),
        timeout_seconds=float(net_tbl.get("timeout_seconds") or cfg.network.timeout_seconds),
        download_timeout_seconds=float(
            net_tbl.get("download_timeout_seconds") or cfg.network.download_timeout_seconds
        ),
        llm_base_url=str(llm_tbl.get("base_url") or ""),
        llm_model=str(llm_tbl.get("model") or ""),
        llm_api_key=str(llm_tbl.get("api_key") or ""),
        llm_cli_engine=str(llm_tbl.get("cli_engine") or ""),
        llm_timeout_seconds=float(llm_tbl.get("timeout_seconds") or cfg.llm.timeout_seconds),
        translate_cache_path=str(trans_tbl.get("cache_path") or cfg.translate.cache_path),
        translate_workers=int(trans_tbl.get("workers") or cfg.translate.workers),
        ablesci_enabled=eff_enabled,
        ablesci_runner=eff_runner,
        ablesci_terms_accepted_at=eff_terms,
        ablesci_browser_session=eff_session,
    )
    _atomic_write_0600(cfg.config_path, content)
    updated = load_config(config_path=cfg.config_path, home=home, env=env)
    return cfg.config_path, updated


def describe() -> dict[str, Any]:
    """Report the installed release without reading credentials or user configuration."""
    missing = [name for name in ("pymupdf", "PIL") if importlib.util.find_spec(name) is None]
    return {
        "package": "litkit",
        "version": __version__,
        "build_id": f"litkit-{__version__}",
        "capabilities": [
            "search", "openalex-search", "lib.harvest.refresh", "fetch", "pipeline",
            "ingest", "shelf", "translate", "litkit.notes/v1", "mcp", "mcp.search", "mcp.legacy", "mcp.notes-file",
        ],
        "missing": {"pdf": missing} if missing else {},
    }


def run_doctor(
    *,
    config_path: str | Path | None = None,
    shelf_dir: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    """Run comprehensive environment, dependency, config, and shelf diagnostics."""
    env_map = os.environ if env is None else env
    cfg = load_config(config_path=config_path, shelf_dir=shelf_dir, env=env_map, home=home)

    release = describe()
    missing_pdf = release["missing"].get("pdf", [])
    pymupdf_ok = "pymupdf" not in missing_pdf
    pillow_ok = "PIL" not in missing_pdf

    cfg_mode = None
    if cfg.config_path.is_file():
        try:
            cfg_mode = oct(cfg.config_path.stat().st_mode & 0o777)
        except OSError:
            cfg_mode = None

    shelf_exists = cfg.shelf.dir.is_dir()
    shelf_writable = False
    if shelf_exists:
        shelf_writable = os.access(cfg.shelf.dir, os.W_OK)
    else:
        parent = cfg.shelf.dir.parent
        shelf_writable = parent.exists() and os.access(parent, os.W_OK)

    llm_http_ready = bool(cfg.llm.base_url and cfg.llm.model)
    cli_engine_path = shutil.which(cfg.llm.cli_engine) if cfg.llm.cli_engine else None
    cookie_set = bool(env_map.get("ABLESCI_COOKIE", "").strip())

    proxy_active = bool(
        cfg.network.proxy
        or env_map.get("HTTPS_PROXY")
        or env_map.get("https_proxy")
        or env_map.get("HTTP_PROXY")
        or env_map.get("http_proxy")
    )

    checks = {
        "python": {
            "version": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
            "ok": sys.version_info >= (3, 12),
        },
        "config": {
            "path": str(cfg.config_path),
            "exists": cfg.config_path.is_file(),
            "mode": cfg_mode,
        },
        "pdf_extras": {
            "pymupdf": pymupdf_ok,
            "pillow": pillow_ok,
            "ready": pymupdf_ok and pillow_ok,
            "install_hint": "" if pymupdf_ok and pillow_ok else PDF_INSTALL_HINT,
        },
        "downloaders": {
            "cloudget": bool(shutil.which("cloudget")),
            "aria2c": bool(shutil.which("aria2c")),
            "urllib_fallback": True,
        },
        "pdf_cli_helpers": {
            "pdfinfo": bool(shutil.which("pdfinfo")),
            "pdftotext": bool(shutil.which("pdftotext")),
        },
        "shelf": {
            "dir": str(cfg.shelf.dir),
            "exists": shelf_exists,
            "writable": shelf_writable,
            "index_tsv_exists": (cfg.shelf.dir / "INDEX.tsv").is_file(),
            "port": cfg.shelf.port,
        },
        "llm": {
            "http_configured": llm_http_ready,
            "base_url": cfg.llm.base_url,
            "model": cfg.llm.model,
            "api_key_set": bool(cfg.llm.api_key),
            "cli_engine": cfg.llm.cli_engine,
            "cli_engine_found": bool(cli_engine_path),
            "mode": (
                "openai-compatible"
                if llm_http_ready
                else ("local-cli" if cli_engine_path else "offline")
            ),
        },
        "search": {
            "unpaywall_email_set": bool(cfg.search.unpaywall_email),
            "ncbi_api_key_set": bool(cfg.search.ncbi_api_key),
            "openalex_api_key_set": bool(cfg.search.openalex_api_key),
        },
        "network": {
            "proxy_active": proxy_active,
        },
        "ablesci": {
            "enabled": cfg.ablesci.enabled,
            "runner": cfg.ablesci.runner,
            "terms_accepted": bool(cfg.ablesci.terms_accepted_at),
            "cookie_env_set": cookie_set,
            "agent_browser_found": bool(shutil.which("agent-browser")),
        },
    }

    return {
        "ok": bool(checks["python"]["ok"]),
        **release,
        "checks": checks,
    }
