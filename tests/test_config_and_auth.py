"""Offline tests for 4-layer config, `init`, `doctor`, and Layer 1 `auth ablesci`."""

from __future__ import annotations

import json
import os
from pathlib import Path

from litkit import cli
from litkit.config import load_config, run_doctor, update_ablesci_config, write_starter_config


def test_config_four_layer_precedence(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        '[shelf]\ndir = "~/FromToml"\nport = 19100\n\n'
        '[search]\nunpaywall_email = "toml@example.org"\n\n'
        '[llm]\nbase_url = "https://toml.example/v1"\nmodel = "toml-model"\n\n'
        '[ablesci]\nenabled = true\nrunner = "cookie"\n',
        encoding="utf-8",
    )

    # Layer 3 (TOML) overrides defaults
    c1 = load_config(config_path=cfg_file, env={}, home=tmp_path)
    assert c1.shelf.dir == tmp_path / "FromToml"
    assert c1.shelf.port == 19100
    assert c1.search.unpaywall_email == "toml@example.org"
    assert c1.llm.base_url == "https://toml.example/v1"
    assert c1.ablesci.enabled is True
    assert c1.ablesci.runner == "cookie"

    # Layer 2 (env) overrides TOML
    env = {
        "LITKIT_SHELF_DIR": str(tmp_path / "FromEnv"),
        "OPENAI_MODEL": "env-model",
        "UNPAYWALL_EMAIL": "env@example.org",
        "LITKIT_ABLESCI_ENABLED": "false",
    }
    c2 = load_config(config_path=cfg_file, env=env, home=tmp_path)
    assert c2.shelf.dir == tmp_path / "FromEnv"
    assert c2.llm.model == "env-model"
    assert c2.search.unpaywall_email == "env@example.org"
    assert c2.ablesci.enabled is False

    # Layer 1 (explicit CLI arg) overrides env
    c3 = load_config(config_path=cfg_file, env=env, home=tmp_path, shelf_dir=tmp_path / "FromCLI", shelf_port=19999)
    assert c3.shelf.dir == tmp_path / "FromCLI"
    assert c3.shelf.port == 19999


def test_init_and_doctor_cli(tmp_path: Path, monkeypatch, capsys) -> None:
    cfg_path = tmp_path / ".config" / "litkit" / "config.toml"
    shelf_dir = tmp_path / "MyShelf"
    monkeypatch.setenv("LITKIT_CONFIG", str(cfg_path))
    monkeypatch.setenv("LITKIT_SHELF_DIR", str(shelf_dir))

    rc = cli.main(["init", "--shelf-dir", str(shelf_dir), "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["created"] is True
    assert out["ablesci_enabled"] is False
    assert cfg_path.is_file()
    assert (cfg_path.stat().st_mode & 0o777) == 0o600
    assert (shelf_dir / "INDEX.tsv").is_file()

    rc2 = cli.main(["doctor", "--json"])
    assert rc2 == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["ok"] is True
    assert doc["checks"]["config"]["exists"] is True
    assert doc["checks"]["ablesci"]["enabled"] is False
    assert doc["checks"]["shelf"]["index_tsv_exists"] is True


def test_auth_ablesci_never_stores_cookie(tmp_path: Path, monkeypatch, capsys) -> None:
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv("LITKIT_CONFIG", str(cfg_path))
    monkeypatch.setenv("ABLESCI_COOKIE", "sessionid=SUPER_SECRET_COOKIE_12345")

    write_starter_config(cfg_path, home=tmp_path)
    assert cli.main(["auth", "ablesci", "--enable", "--accept-terms", "--runner", "cookie", "--json"]) == 0
    res = json.loads(capsys.readouterr().out)
    assert res["enabled"] is True
    assert res["runner"] == "cookie"
    assert res["cookie_env_present"] is True
    assert res["terms_accepted_at"]

    raw_toml = cfg_path.read_text(encoding="utf-8")
    assert "SUPER_SECRET_COOKIE_12345" not in raw_toml
    assert "enabled = true" in raw_toml
    assert (cfg_path.stat().st_mode & 0o777) == 0o600

    # Disable cleanly
    _, updated = update_ablesci_config(config_path=cfg_path, enabled=False)
    assert updated.ablesci.enabled is False

    # Doctor reports cookie_env_set without exposing value
    doc = run_doctor(config_path=cfg_path, env=os.environ)
    assert "SUPER_SECRET_COOKIE_12345" not in json.dumps(doc)


def test_pdf_install_hint_uses_github_direct_reference(tmp_path: Path, monkeypatch) -> None:
    import importlib.util
    import pytest
    from litkit.parse import MissingPdfDependencyError, require_pymupdf

    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None if name in {"pymupdf", "PIL"} else object())
    doc = run_doctor(config_path=tmp_path / "missing.toml", env={}, home=tmp_path)
    hint = doc["checks"]["pdf_extras"]["install_hint"]
    assert hint == 'uv tool install "litkit[pdf] @ git+https://github.com/PiaoyangGuohai1/litkit"'

    real_import = __import__

    def fake_import(name, *args, **kwargs):
        if name == "pymupdf":
            raise ImportError("simulated missing pymupdf")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", fake_import)
    with pytest.raises(MissingPdfDependencyError) as exc_info:
        require_pymupdf()
    assert "litkit[pdf] @ git+https://github.com/PiaoyangGuohai1/litkit" in str(exc_info.value)
