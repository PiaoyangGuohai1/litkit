"""Incremental bilingual EN<->ZH translator backed by `litkit.llm` and SQLite caching."""

from __future__ import annotations

import difflib
import hashlib
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ..config import LitkitConfig, load_config
from ..llm import chat_completion, llm_status
from .blocks import Block, needs_translation, parse_blocks
from .cache import TranslationCache

SYSTEM_PROMPT = """You are a senior scientific and technical translator translating Markdown from English into concise, accurate Simplified Chinese.

Rules:
1. Preserve ALL Markdown structure faithfully: headings (#), lists (- / 1.), blockquotes (>), GFM tables (| ... |), bold/italic, math ($...$ and $$...$$), links ([text](url) — translate label only, NEVER modify URLs), and inline code (`...` — NEVER translate identifiers, flags, file paths, or commands inside backticks).
2. Keep established English technical terms, gene/protein symbols, model names, and acronyms intact when clearer in Chinese academic prose.
3. Input contains blocks wrapped in <b id="N">...</b>. Return EVERY block wrapped in matching <b id="N">...</b> tags in the exact same order, with NO extra commentary outside the tags."""

SURGICAL_SYSTEM_PROMPT = """You are a senior bilingual academic editor maintaining two synchronized Markdown documents (English and Simplified Chinese).

Rules:
1. When <previous_source> and <previous_target> are provided, ONLY update the part of <previous_target> that corresponds to the edit between <previous_source> and <updated_source>. Keep all untouched sentences, terminology, math, inline code (`...`), links, heading levels, list markers, and table structure identical.
2. When no previous reference is provided, translate <updated_source> into the target language accurately while preserving all Markdown syntax and inline code (`...`).
3. Return ONLY the resulting Markdown block wrapped in <result>...</result>, with no extra explanation."""

_TAG_RE = re.compile(r'<b\s+id="(\d+)"\s*>(.*?)</b>', re.S)
_RESULT_RE = re.compile(r"<result>(.*?)</result>", re.S)
_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")
_ZH_SUFFIXES = (".zh.md", ".cn.md", ".zh-cn.md")
_EN_SUFFIXES = (".en.md",)


def block_hash(block: Block) -> str:
    return hashlib.sha256(f"{block.kind}\0{block.text.strip()}".encode("utf-8")).hexdigest()


def sha256_text(text: str) -> str:
    norm = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def has_cjk(text: str) -> bool:
    return bool(_CJK_RE.search(text))


def resolve_md_pair(target: Path, suffix: str = ".zh.md") -> tuple[Path, Path, str]:
    """Given either the English or Chinese .md path, return (en_path, zh_path, hinted_side)."""
    p = target.expanduser().resolve()
    name_lower = p.name.lower()
    for zs in _ZH_SUFFIXES:
        if name_lower.endswith(zs):
            stem = p.name[: -len(zs)]
            en_cand_1 = p.with_name(f"{stem}.md")
            en_cand_2 = p.with_name(f"{stem}.en.md")
            en_path = en_cand_2 if en_cand_2.exists() and not en_cand_1.exists() else en_cand_1
            return en_path, p, "zh"
    for es in _EN_SUFFIXES:
        if name_lower.endswith(es):
            stem = p.name[: -len(es)]
            cn_suf = ".cn.md" if suffix == ".zh.md" and p.with_name(f"{stem}.cn.md").exists() else suffix
            return p, p.with_name(f"{stem}{cn_suf}"), "en"
    if name_lower.endswith(".md"):
        stem = p.name[:-3]
        return p, p.with_name(f"{stem}{suffix}"), "en"
    return p, p.with_name(f"{p.name}{suffix}"), "en"


@dataclass
class TranslateStats:
    total_blocks: int = 0
    translatable_blocks: int = 0
    cache_hits: int = 0
    translated_live: int = 0
    failed_blocks: int = 0
    models_used: list[str] = field(default_factory=list)
    offline_fallback: bool = False


@dataclass
class SyncResult:
    en_path: Path
    zh_path: Path
    direction: str  # "en2zh" | "zh2en" | "none"
    total_blocks: int = 0
    kept_blocks: int = 0
    updated_blocks: int = 0
    inserted_blocks: int = 0
    deleted_blocks: int = 0
    models_used: list[str] = field(default_factory=list)
    offline_fallback: bool = False


def _make_batches(blocks: list[Block], max_chars: int = 2400, max_items: int = 10) -> list[list[Block]]:
    batches: list[list[Block]] = []
    cur: list[Block] = []
    cur_chars = 0
    for blk in blocks:
        blen = len(blk.text)
        if cur and (cur_chars + blen > max_chars or len(cur) >= max_items):
            batches.append(cur)
            cur = []
            cur_chars = 0
        cur.append(blk)
        cur_chars += blen
    if cur:
        batches.append(cur)
    return batches


def _format_batch(batch: list[Block]) -> str:
    return "\n\n".join(f'<b id="{blk.index}">\n{blk.text}\n</b>' for blk in batch)


def _parse_batch_response(raw: str) -> dict[int, str]:
    out: dict[int, str] = {}
    for match in _TAG_RE.finditer(raw):
        out[int(match.group(1))] = match.group(2).strip()
    return out


def _llm_ready(
    cfg: LitkitConfig,
    *,
    api_base: str | None = None,
    model: str | None = None,
    models: list[str] | None = None,
    caller: Callable[[list[dict[str, str]], list[str]], tuple[str, str]] | None = None,
) -> bool:
    if caller is not None:
        return True
    eff_base = (api_base if api_base is not None else cfg.llm.base_url).strip()
    eff_models = [m for m in (models or []) if m and m.strip()]
    if model and model.strip():
        eff_models.insert(0, model.strip())
    if not eff_models and cfg.llm.model:
        eff_models.append(cfg.llm.model)
    if eff_base and eff_models:
        return True
    return bool(llm_status(cfg).get("cli_available"))


def translate_blocks(
    blocks: list[Block],
    *,
    cache: TranslationCache | None = None,
    config: LitkitConfig | None = None,
    models: list[str] | None = None,
    model: str | None = None,
    api_base: str | None = None,
    api_key: str | None = None,
    workers: int | None = None,
    offline: bool = False,
    refresh: bool = False,
    caller: Callable[[list[dict[str, str]], list[str]], tuple[str, str]] | None = None,
) -> tuple[dict[int, str], TranslateStats]:
    """Translate translatable blocks with SHA-256 SQLite caching and graceful offline fallback."""
    cfg = config or load_config()
    eff_workers = max(1, int(workers if workers is not None else cfg.translate.workers))
    stats = TranslateStats(total_blocks=len(blocks), models_used=[])
    targets = [b for b in blocks if b.translatable]
    stats.translatable_blocks = len(targets)
    if not targets:
        return {}, stats

    own_cache = cache is None
    if cache is None:
        cache = TranslationCache(config=cfg)

    try:
        hashes = {b.index: block_hash(b) for b in targets}
        cached = {} if refresh else cache.get_many(list(set(hashes.values())))
        result: dict[int, str] = {}
        missing: list[Block] = []
        used_models: set[str] = set()

        missing_by_hash: dict[str, list[Block]] = {}
        for blk in targets:
            h = hashes[blk.index]
            if h in cached:
                zh, used_model = cached[h]
                result[blk.index] = zh
                used_models.add(used_model)
                stats.cache_hits += 1
            else:
                if h not in missing_by_hash:
                    missing.append(blk)
                missing_by_hash.setdefault(h, []).append(blk)

        can_call_live = (not offline) and _llm_ready(
            cfg, api_base=api_base, model=model, models=models, caller=caller
        )
        if missing and can_call_live:
            model_list: list[str] = []
            if models:
                model_list.extend([m.strip() for m in models if m and m.strip()])
            if model and model.strip() and model.strip() not in model_list:
                model_list.insert(0, model.strip())
            if not model_list and cfg.llm.model:
                model_list.append(cfg.llm.model)

            def invoke(msgs: list[dict[str, str]]) -> tuple[str, str]:
                if caller is not None:
                    return caller(msgs, model_list)
                return chat_completion(
                    msgs,
                    config=cfg,
                    base_url=api_base,
                    api_key=api_key,
                    models=model_list or None,
                )

            def run_batch(batch: list[Block]) -> tuple[dict[int, tuple[str, str]], int]:
                local_out: dict[int, tuple[str, str]] = {}
                failed = 0
                try:
                    raw, used_model = invoke(
                        [
                            {"role": "system", "content": SYSTEM_PROMPT},
                            {"role": "user", "content": _format_batch(batch)},
                        ]
                    )
                    parsed = _parse_batch_response(raw)
                    for blk in batch:
                        if blk.index in parsed and parsed[blk.index]:
                            local_out[blk.index] = (parsed[blk.index], used_model)
                    dropped = [b for b in batch if b.index not in local_out]
                    for blk in dropped:
                        try:
                            s_raw, s_model = invoke(
                                [
                                    {"role": "system", "content": SYSTEM_PROMPT},
                                    {"role": "user", "content": _format_batch([blk])},
                                ]
                            )
                            s_parsed = _parse_batch_response(s_raw)
                            zh = s_parsed.get(blk.index) or s_raw.strip()
                            if zh:
                                local_out[blk.index] = (zh, s_model)
                            else:
                                failed += 1
                        except Exception:  # noqa: BLE001
                            failed += 1
                except Exception:  # noqa: BLE001
                    failed += len(batch)
                return local_out, failed

            batches = _make_batches(missing)
            to_cache: list[tuple[str, str, str]] = []
            with ThreadPoolExecutor(max_workers=max(1, min(eff_workers, len(batches)))) as pool:
                for batch_res, failed in pool.map(run_batch, batches):
                    stats.failed_blocks += failed
                    for idx, (zh, used_model) in batch_res.items():
                        h = hashes[idx]
                        used_models.add(used_model)
                        to_cache.append((h, zh, used_model))
                        for dup in missing_by_hash[h]:
                            result[dup.index] = zh
                            stats.translated_live += 1
            cache.put_many(to_cache)
        elif missing:
            stats.offline_fallback = True
            stats.failed_blocks += sum(len(v) for v in missing_by_hash.values())

        stats.models_used = sorted(used_models)
        return result, stats
    finally:
        if own_cache:
            cache.close()


def translate_surgical(
    updated_source: str,
    *,
    direction: str,
    prev_source: str | None = None,
    prev_target: str | None = None,
    config: LitkitConfig | None = None,
    models: list[str] | None = None,
    model: str | None = None,
    api_base: str | None = None,
    api_key: str | None = None,
    caller: Callable[[list[dict[str, str]], list[str]], tuple[str, str]] | None = None,
) -> tuple[str, str]:
    """Surgically translate or update a single Markdown block between ZH and EN."""
    cfg = config or load_config()
    target_lang = "English" if direction == "zh2en" else "Simplified Chinese"
    if prev_source is not None and prev_target is not None:
        user_prompt = (
            f"Target language: {target_lang}\n\n"
            f"<previous_source>\n{prev_source}\n</previous_source>\n\n"
            f"<previous_target>\n{prev_target}\n</previous_target>\n\n"
            f"<updated_source>\n{updated_source}\n</updated_source>"
        )
    else:
        user_prompt = (
            f"Target language: {target_lang}\n\n"
            f"<updated_source>\n{updated_source}\n</updated_source>"
        )

    model_list: list[str] = []
    if models:
        model_list.extend([m.strip() for m in models if m and m.strip()])
    if model and model.strip() and model.strip() not in model_list:
        model_list.insert(0, model.strip())
    if not model_list and cfg.llm.model:
        model_list.append(cfg.llm.model)

    msgs = [
        {"role": "system", "content": SURGICAL_SYSTEM_PROMPT},
        {"role": "user", "content": user_prompt},
    ]
    if caller is not None:
        raw, used_model = caller(msgs, model_list)
    else:
        raw, used_model = chat_completion(
            msgs,
            config=cfg,
            base_url=api_base,
            api_key=api_key,
            models=model_list or None,
        )

    m = _RESULT_RE.search(raw)
    out = (m.group(1) if m else raw).strip()
    return out, used_model


def _join_blocks(texts: list[str]) -> str:
    return "\n\n".join(t.strip() for t in texts if t.strip()) + "\n"


def _is_translatable_zh_block(blk: Block) -> bool:
    if blk.kind in {"frontmatter", "code", "hr", "html"}:
        return False
    return has_cjk(blk.text) or needs_translation(blk.text)


def sync_markdown_pair(
    en_path: Path,
    zh_path: Path,
    *,
    direction: str = "auto",
    cache: TranslationCache | None = None,
    config: LitkitConfig | None = None,
    models: list[str] | None = None,
    model: str | None = None,
    api_base: str | None = None,
    api_key: str | None = None,
    workers: int | None = None,
    offline: bool = False,
    force: bool = False,
    caller: Callable[[list[dict[str, str]], list[str]], tuple[str, str]] | None = None,
) -> SyncResult:
    """Synchronize an English Markdown file and its Chinese companion file block-by-block."""
    cfg = config or load_config()
    own_cache = cache is None
    if cache is None:
        cache = TranslationCache(config=cfg)

    try:
        en_exists = en_path.is_file()
        zh_exists = zh_path.is_file()
        if not en_exists and not zh_exists:
            raise FileNotFoundError(f"Neither {en_path} nor {zh_path} exists")

        snap = cache.get_snapshot(en_path)
        en_text = en_path.read_text(encoding="utf-8", errors="replace") if en_exists else ""
        zh_text = zh_path.read_text(encoding="utf-8", errors="replace") if zh_exists else ""
        en_sha = sha256_text(en_text) if en_exists else ""
        zh_sha = sha256_text(zh_text) if zh_exists else ""

        actual_dir = direction
        if actual_dir == "auto":
            if not zh_exists:
                actual_dir = "en2zh"
            elif not en_exists:
                actual_dir = "zh2en"
            elif snap is not None:
                en_changed = en_sha != snap["en_sha"]
                zh_changed = zh_sha != snap["zh_sha"]
                if not en_changed and not zh_changed and not force:
                    return SyncResult(
                        en_path=en_path,
                        zh_path=zh_path,
                        direction="none",
                        total_blocks=len(snap["pairs"]),
                        kept_blocks=len(snap["pairs"]),
                    )
                if zh_changed and not en_changed:
                    actual_dir = "zh2en"
                elif en_changed and not zh_changed:
                    actual_dir = "en2zh"
                else:
                    actual_dir = "zh2en" if zh_path.stat().st_mtime > en_path.stat().st_mtime else "en2zh"
            else:
                actual_dir = "en2zh"

        can_call_live = (not offline) and _llm_ready(
            cfg, api_base=api_base, model=model, models=models, caller=caller
        )
        eff_offline = offline or (not can_call_live)
        models_used: set[str] = set()

        if actual_dir == "en2zh":
            en_blocks = parse_blocks(en_text)
            if snap is None or not zh_exists or force:
                translations, stats = translate_blocks(
                    en_blocks,
                    cache=cache,
                    config=cfg,
                    models=models,
                    model=model,
                    api_base=api_base,
                    api_key=api_key,
                    workers=workers,
                    offline=eff_offline,
                    caller=caller,
                )
                models_used.update(stats.models_used)
                pairs: list[list[str]] = []
                for b in en_blocks:
                    zh_blk = translations.get(b.index, b.text) if b.translatable else b.text
                    pairs.append([b.text, zh_blk])
                new_zh_text = _join_blocks([p[1] for p in pairs])
                zh_path.parent.mkdir(parents=True, exist_ok=True)
                zh_path.write_text(new_zh_text, encoding="utf-8")
                cache.put_snapshot(en_path, zh_path, en_sha, sha256_text(new_zh_text), pairs)
                return SyncResult(
                    en_path=en_path,
                    zh_path=zh_path,
                    direction="en2zh",
                    total_blocks=len(pairs),
                    kept_blocks=stats.cache_hits + (len(pairs) - stats.translatable_blocks),
                    updated_blocks=stats.translated_live,
                    models_used=sorted(models_used),
                    offline_fallback=stats.offline_fallback,
                )

            old_en = [p[0] for p in snap["pairs"]]
            old_zh = [p[1] for p in snap["pairs"]]
            new_en = [b.text for b in en_blocks]
            matcher = difflib.SequenceMatcher(a=old_en, b=new_en, autojunk=False)

            new_pairs: list[list[str]] = []
            kept = updated = inserted = deleted = 0
            offline_hit = False
            for tag, i1, i2, j1, j2 in matcher.get_opcodes():
                if tag == "equal":
                    for k in range(j2 - j1):
                        new_pairs.append([new_en[j1 + k], old_zh[i1 + k]])
                        kept += 1
                elif tag == "delete":
                    deleted += i2 - i1
                elif tag == "replace" and (i2 - i1) == (j2 - j1) and not eff_offline:
                    for k in range(j2 - j1):
                        blk = en_blocks[j1 + k]
                        if not blk.translatable:
                            new_pairs.append([blk.text, blk.text])
                        else:
                            zh_upd, m_used = translate_surgical(
                                blk.text,
                                direction="en2zh",
                                prev_source=old_en[i1 + k],
                                prev_target=old_zh[i1 + k],
                                config=cfg,
                                models=models,
                                model=model,
                                api_base=api_base,
                                api_key=api_key,
                                caller=caller,
                            )
                            models_used.add(m_used)
                            new_pairs.append([blk.text, zh_upd])
                        updated += 1
                else:
                    if tag == "replace":
                        deleted += i2 - i1
                    sub_blocks = [
                        Block(
                            idx,
                            en_blocks[j].kind,
                            en_blocks[j].text,
                            en_blocks[j].translatable,
                            en_blocks[j].level,
                            en_blocks[j].lang,
                        )
                        for idx, j in enumerate(range(j1, j2))
                    ]
                    tr, st = translate_blocks(
                        sub_blocks,
                        cache=cache,
                        config=cfg,
                        models=models,
                        model=model,
                        api_base=api_base,
                        api_key=api_key,
                        workers=workers,
                        offline=eff_offline,
                        caller=caller,
                    )
                    if st.offline_fallback:
                        offline_hit = True
                    models_used.update(st.models_used)
                    for sb in sub_blocks:
                        zh_blk = tr.get(sb.index, sb.text) if sb.translatable else sb.text
                        new_pairs.append([sb.text, zh_blk])
                        inserted += 1

            new_zh_text = _join_blocks([p[1] for p in new_pairs])
            zh_path.write_text(new_zh_text, encoding="utf-8")
            cache.put_snapshot(en_path, zh_path, en_sha, sha256_text(new_zh_text), new_pairs)
            return SyncResult(
                en_path=en_path,
                zh_path=zh_path,
                direction="en2zh",
                total_blocks=len(new_pairs),
                kept_blocks=kept,
                updated_blocks=updated,
                inserted_blocks=inserted,
                deleted_blocks=deleted,
                models_used=sorted(models_used),
                offline_fallback=offline_hit,
            )

        # ZH -> EN
        zh_blocks = parse_blocks(zh_text)
        if snap is None and en_exists:
            en_blocks_init = parse_blocks(en_text)
            if len(en_blocks_init) == len(zh_blocks):
                snap = {"pairs": [[eb.text, zb.text] for eb, zb in zip(en_blocks_init, zh_blocks)]}

        old_en = [p[0] for p in snap["pairs"]] if snap else []
        old_zh = [p[1] for p in snap["pairs"]] if snap else []
        new_zh = [b.text for b in zh_blocks]
        matcher = difflib.SequenceMatcher(a=old_zh, b=new_zh, autojunk=False)

        new_pairs = []
        kept = updated = inserted = deleted = 0
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == "equal":
                for k in range(j2 - j1):
                    new_pairs.append([old_en[i1 + k], new_zh[j1 + k]])
                    kept += 1
            elif tag == "delete":
                deleted += i2 - i1
            elif tag == "replace" and (i2 - i1) == (j2 - j1):
                for k in range(j2 - j1):
                    blk = zh_blocks[j1 + k]
                    if not _is_translatable_zh_block(blk) or not has_cjk(blk.text) or eff_offline:
                        new_pairs.append([blk.text, blk.text])
                    else:
                        en_upd, m_used = translate_surgical(
                            blk.text,
                            direction="zh2en",
                            prev_source=old_zh[i1 + k],
                            prev_target=old_en[i1 + k],
                            config=cfg,
                            models=models,
                            model=model,
                            api_base=api_base,
                            api_key=api_key,
                            caller=caller,
                        )
                        models_used.add(m_used)
                        new_pairs.append([en_upd, blk.text])
                    updated += 1
            else:
                if tag == "replace":
                    deleted += i2 - i1
                for j in range(j1, j2):
                    blk = zh_blocks[j]
                    if not _is_translatable_zh_block(blk) or not has_cjk(blk.text) or eff_offline:
                        new_pairs.append([blk.text, blk.text])
                    else:
                        en_new, m_used = translate_surgical(
                            blk.text,
                            direction="zh2en",
                            prev_source=None,
                            prev_target=None,
                            config=cfg,
                            models=models,
                            model=model,
                            api_base=api_base,
                            api_key=api_key,
                            caller=caller,
                        )
                        models_used.add(m_used)
                        new_pairs.append([en_new, blk.text])
                    inserted += 1

        new_en_text = _join_blocks([p[0] for p in new_pairs])
        en_path.parent.mkdir(parents=True, exist_ok=True)
        en_path.write_text(new_en_text, encoding="utf-8")
        cache.put_snapshot(en_path, zh_path, sha256_text(new_en_text), zh_sha, new_pairs)
        return SyncResult(
            en_path=en_path,
            zh_path=zh_path,
            direction="zh2en",
            total_blocks=len(new_pairs),
            kept_blocks=kept,
            updated_blocks=updated,
            inserted_blocks=inserted,
            deleted_blocks=deleted,
            models_used=sorted(models_used),
            offline_fallback=eff_offline,
        )
    finally:
        if own_cache:
            cache.close()


def translate_markdown_file(
    source: str | Path,
    *,
    out: str | Path | None = None,
    suffix: str = ".zh.md",
    direction: str = "auto",
    config: LitkitConfig | None = None,
    model: str | None = None,
    offline: bool = False,
    force: bool = False,
    cache: TranslationCache | None = None,
    caller: Callable[[list[dict[str, str]], list[str]], tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """High-level CLI/API helper to translate/sync a Markdown file."""
    src_path = Path(source).expanduser().resolve()
    if not src_path.is_file():
        raise FileNotFoundError(f"Markdown file not found: {src_path}")

    en_path, zh_path, hinted = resolve_md_pair(src_path, suffix=suffix)
    if out is not None:
        out_path = Path(out).expanduser().resolve()
        if hinted == "zh" or direction == "zh2en":
            en_path = out_path
        else:
            zh_path = out_path

    eff_dir = direction
    if eff_dir == "en":
        eff_dir = "en2zh"
    elif eff_dir == "zh":
        eff_dir = "zh2en"

    res = sync_markdown_pair(
        en_path,
        zh_path,
        direction=eff_dir,
        cache=cache,
        config=config,
        model=model,
        offline=offline,
        force=force,
        caller=caller,
    )
    return {
        "ok": True,
        "en_path": str(res.en_path),
        "zh_path": str(res.zh_path),
        "direction": res.direction,
        "total_blocks": res.total_blocks,
        "kept_blocks": res.kept_blocks,
        "updated_blocks": res.updated_blocks,
        "inserted_blocks": res.inserted_blocks,
        "deleted_blocks": res.deleted_blocks,
        "models_used": res.models_used,
        "offline_fallback": res.offline_fallback,
    }
