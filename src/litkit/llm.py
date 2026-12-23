"""Unified LLM client for litkit: OpenAI-compatible HTTP primary + optional local CLI hook + offline fallback."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import urllib.error
import urllib.request
from typing import Any, Iterator

from .config import LitkitConfig, load_config


def _normalize_chat_endpoint(base_url: str) -> str:
    base = base_url.strip().rstrip("/")
    if not base:
        return ""
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1"):
        return f"{base}/chat/completions"
    return f"{base}/v1/chat/completions"


def _build_opener(cfg: LitkitConfig) -> urllib.request.OpenerDirector:
    if cfg.network.proxy:
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": cfg.network.proxy, "https": cfg.network.proxy})
        )
    return urllib.request.build_opener()


def llm_status(config: LitkitConfig | None = None) -> dict[str, Any]:
    """Inspect whether an OpenAI-compatible HTTP backend or optional local CLI hook is configured."""
    cfg = config or load_config()
    http_ready = bool(cfg.llm.base_url and cfg.llm.model)
    cli_bin = shutil.which(cfg.llm.cli_engine) if cfg.llm.cli_engine else None
    return {
        "available": bool(http_ready or cli_bin),
        "http_configured": http_ready,
        "base_url": cfg.llm.base_url,
        "model": cfg.llm.model,
        "api_key_set": bool(cfg.llm.api_key),
        "cli_engine": cfg.llm.cli_engine,
        "cli_available": bool(cli_bin),
        "mode": "openai-compatible" if http_ready else ("cli" if cli_bin else "offline"),
    }


def _invoke_cli_engine(
    cli_engine: str,
    messages: list[dict[str, str]],
    *,
    model: str = "",
    timeout: float = 60.0,
) -> tuple[str, str]:
    """Optional local CLI agent hook (only used when explicitly enabled via `[llm] cli_engine`)."""
    bin_path = shutil.which(cli_engine) or (cli_engine if os.path.isfile(cli_engine) and os.access(cli_engine, os.X_OK) else None)
    if not bin_path:
        raise RuntimeError(f"Configured local CLI engine not found: {cli_engine}")

    parts = []
    for msg in messages:
        role = str(msg.get("role") or "user").upper()
        content = str(msg.get("content") or "").strip()
        if content:
            parts.append(f"[{role}]\n{content}")
    prompt = "\n\n".join(parts)

    base_name = os.path.basename(bin_path).lower()
    if base_name == "claude":
        cmd = [bin_path, "-p", prompt]
        if model:
            cmd.extend(["--model", model])
    elif base_name == "codex":
        cmd = [bin_path, "exec", prompt]
        if model:
            cmd.extend(["-m", model])
    elif base_name == "agy":
        cmd = [bin_path, "--mode", "plan", "--effort", "low", "-p", prompt]
        if model:
            cmd.extend(["--model", model])
    else:
        cmd = [bin_path, "-p", prompt]

    proc = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=max(10.0, timeout),
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[-300:]
        raise RuntimeError(f"CLI engine '{cli_engine}' failed: {err}")
    out = (proc.stdout or "").strip()
    if not out:
        raise RuntimeError(f"CLI engine '{cli_engine}' returned empty output")
    return out, f"cli:{base_name}"


def chat_completion(
    messages: list[dict[str, str]],
    *,
    config: LitkitConfig | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    model: str | None = None,
    models: list[str] | None = None,
    temperature: float = 0.1,
    max_tokens: int | None = None,
    timeout: float | None = None,
) -> tuple[str, str]:
    """Run a chat completion via OpenAI-compatible HTTP API, falling back to optional CLI hook if configured."""
    cfg = config or load_config()
    eff_base = (base_url if base_url is not None else cfg.llm.base_url).strip()
    eff_key = (api_key if api_key is not None else cfg.llm.api_key).strip()
    eff_timeout = float(timeout if timeout is not None else cfg.llm.timeout_seconds)

    candidate_models: list[str] = []
    if models:
        candidate_models.extend([m.strip() for m in models if m and m.strip()])
    if model and model.strip() and model.strip() not in candidate_models:
        candidate_models.insert(0, model.strip())
    if not candidate_models and cfg.llm.model:
        candidate_models.append(cfg.llm.model)

    if eff_base and candidate_models:
        endpoint = _normalize_chat_endpoint(eff_base)
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if eff_key:
            headers["Authorization"] = f"Bearer {eff_key}"
        opener = _build_opener(cfg)
        errors: list[str] = []
        for mdl in candidate_models:
            body: dict[str, Any] = {
                "model": mdl,
                "messages": messages,
                "temperature": temperature,
            }
            if max_tokens is not None and max_tokens > 0:
                body["max_tokens"] = int(max_tokens)
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(endpoint, data=payload, headers=headers, method="POST")
            try:
                with opener.open(req, timeout=eff_timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
                content = (
                    ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
                )
                if isinstance(content, list):
                    content = "".join(
                        str(part.get("text") or "")
                        for part in content
                        if isinstance(part, dict)
                    )
                if content and str(content).strip():
                    return str(content).strip(), mdl
                errors.append(f"{mdl}: empty response")
            except urllib.error.HTTPError as exc:
                detail = ""
                try:
                    detail = exc.read().decode("utf-8", "replace")[:200]
                except Exception:  # noqa: BLE001
                    pass
                errors.append(f"{mdl}: HTTP {exc.code} {detail}")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{mdl}: {type(exc).__name__}: {exc}")
        raise RuntimeError("LLM HTTP request failed: " + " | ".join(errors))

    if cfg.llm.cli_engine:
        chosen = candidate_models[0] if candidate_models else ""
        return _invoke_cli_engine(cfg.llm.cli_engine, messages, model=chosen, timeout=eff_timeout)

    raise RuntimeError(
        "No LLM backend configured. Set OPENAI_BASE_URL, OPENAI_API_KEY, and OPENAI_MODEL "
        "(or configure [llm] in ~/.config/litkit/config.toml)."
    )


def stream_chat_completion(
    messages: list[dict[str, str]],
    *,
    config: LitkitConfig | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    model: str | None = None,
    temperature: float = 0.2,
    timeout: float | None = None,
) -> Iterator[dict[str, Any]]:
    """Stream events (`init`, `delta`, `done`, `error`) from an OpenAI-compatible API or optional CLI engine."""
    cfg = config or load_config()
    eff_base = (base_url if base_url is not None else cfg.llm.base_url).strip()
    eff_key = (api_key if api_key is not None else cfg.llm.api_key).strip()
    eff_model = (model if model is not None else cfg.llm.model).strip()
    eff_timeout = float(timeout if timeout is not None else cfg.llm.timeout_seconds)

    if eff_base and eff_model:
        endpoint = _normalize_chat_endpoint(eff_base)
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream, application/json",
        }
        if eff_key:
            headers["Authorization"] = f"Bearer {eff_key}"
        payload = json.dumps(
            {
                "model": eff_model,
                "messages": messages,
                "temperature": temperature,
                "stream": True,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        req = urllib.request.Request(endpoint, data=payload, headers=headers, method="POST")
        opener = _build_opener(cfg)
        yield {"type": "init", "engine": "openai", "model": eff_model}
        chunks: list[str] = []
        try:
            with opener.open(req, timeout=eff_timeout) as resp:
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if "text/event-stream" not in ctype:
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
                    content = (
                        ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
                    )
                    if content:
                        chunks.append(str(content))
                        yield {"type": "delta", "text": str(content)}
                    yield {"type": "done", "text": "".join(chunks).strip(), "model": eff_model}
                    return

                for raw_line in resp:
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line or not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        evt = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    choice = (evt.get("choices") or [{}])[0]
                    delta_text = (choice.get("delta") or {}).get("content") or ""
                    if delta_text:
                        chunks.append(str(delta_text))
                        yield {"type": "delta", "text": str(delta_text)}
            yield {"type": "done", "text": "".join(chunks).strip(), "model": eff_model}
            return
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:240]
            except Exception:  # noqa: BLE001
                pass
            yield {"type": "error", "error": f"HTTP {exc.code}: {detail or exc.reason}"}
            return
        except Exception as exc:  # noqa: BLE001
            yield {"type": "error", "error": f"{type(exc).__name__}: {exc}"}
            return

    if cfg.llm.cli_engine:
        yield {"type": "init", "engine": cfg.llm.cli_engine, "model": eff_model or "default"}
        try:
            text, used = _invoke_cli_engine(cfg.llm.cli_engine, messages, model=eff_model, timeout=eff_timeout)
            yield {"type": "delta", "text": text}
            yield {"type": "done", "text": text, "model": used}
        except Exception as exc:  # noqa: BLE001
            yield {"type": "error", "error": str(exc)}
        return

    yield {
        "type": "error",
        "error": (
            "No LLM backend configured. Set OPENAI_BASE_URL, OPENAI_API_KEY, and OPENAI_MODEL "
            "or edit ~/.config/litkit/config.toml."
        ),
    }
