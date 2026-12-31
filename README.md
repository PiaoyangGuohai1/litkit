# litkit

[![CI](https://github.com/PiaoyangGuohai1/litkit/actions/workflows/ci.yml/badge.svg)](https://github.com/PiaoyangGuohai1/litkit/actions/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

English | [简体中文](README.zh-CN.md)

**`litkit`** is a modular, local-first scientific literature toolkit for researchers and AI coding agents. It unifies literature search, open-access retrieval, project catalog management, PDF/JATS-XML parsing, incremental bilingual translation, and a self-contained local Paper Reading Shelf into **one Python 3.12+ package** with a **zero-dependency stdlib core**, optional `[pdf]` extras, a **Thin Agent Skill**, and a **Lean 7-Tool MCP Server**.

---

## Why litkit?

Every stage works **completely standalone** or **chained end-to-end** via `litkit ingest`:

```mermaid
flowchart LR
    S1["Stage 1: Search<br/>PubMed · OpenAlex · EPMC · S2<br/>cite · iCite · Unpaywall · BibTeX/RIS"]
    S2["Stage 2: Fetch & Catalog<br/>PMC XML · OA PDF · Supplements<br/>litkit lib · 2-Layer Ablesci Queue"]
    S3["Stage 3: Parse<br/>JATS XML → MD (stdlib)<br/>PDF → MD & Lossless HTML ([pdf])"]
    S4["Stage 4: Translate<br/>Incremental EN↔ZH Blocks<br/>SQLite SHA-256 Cache · OpenAI API"]
    S5["Stage 5: Reading Shelf<br/>INDEX.tsv · SQLite FTS5 · Local UI<br/>Zotero 4-Color Highlights · Notes"]

    S1 --> S2 --> S3 --> S4 --> S5
    I["litkit ingest &lt;target&gt; --until fetch|md|html|shelf"] -. chains any prefix .-> S2
    M["litkit mcp (7 Atomic Tools)"] -. agent interface .-> S5
```

- **Zero-dependency stdlib core (`dependencies = []`)**: Search, fetch, catalog management (`litkit lib`), JATS XML parsing, SQLite-cached translation, Paper Shelf FTS5/server, and the stdio MCP server all run on Python 3.12 stdlib alone.
- **Optional `[pdf]` tier (`pymupdf`, `pillow`)**: Add high-fidelity native PDF-to-Markdown (TeX CMEX font repair, column-aware reading order, line-number removal, table extraction) and lossless bitmap / vector SVG extraction into interactive HTML.
- **OpenAI-compatible LLM + 100% Offline Fallback**: Configure any OpenAI-compatible endpoint (`OPENAI_BASE_URL`, `OPENAI_API_KEY`, `OPENAI_MODEL`) or optional local CLI hook; everything degrades gracefully offline.
- **Two-Layer Ablesci Safety Model**: Disabled by default (`[ablesci] enabled = false`). Agents can only queue unresolved DOIs; spending credits requires both explicit user account opt-in (Layer 1) and explicit per-batch human approval (Layer 2).

---

## Platform & Install Tier Matrix

| Tier | Install Command | Dependencies | Capabilities Included |
|---|---|---|---|
| **Core (Stdlib)** | `uv tool install git+https://github.com/PiaoyangGuohai1/litkit` | `[]` (Python >=3.12 stdlib only) | Search, OA/XML fetch, supplements, `litkit lib`, Ablesci workflow, `xml-to-md`, `translate`, `shelf`, `notes`, `mcp` |
| **Full (`[pdf]`)** | `uv tool install "litkit[pdf] @ git+https://github.com/PiaoyangGuohai1/litkit"` | `pymupdf>=1.25`, `pillow>=11.0` | Everything in Core **plus** PDF `to-md`, PDF `to-html` (lossless figures + SVG), and PDF `ingest` |

Tested on **macOS** and **Linux** (Python 3.12+).

---

## Quick Start

### 1. Install

Use Git, uv and Python 3.12+. Choose one installation method. If the executables are outside PATH, locate them with `uv tool dir --bin`.

```bash
# Recommended: full install with PDF parsing & lossless HTML figures (from GitHub)
uv tool install "litkit[pdf] @ git+https://github.com/PiaoyangGuohai1/litkit"

# Or core-only (zero third-party Python dependencies)
uv tool install git+https://github.com/PiaoyangGuohai1/litkit

# Or from a local clone
uv tool install ".[pdf]"   # or: uv tool install .
```

> **Note**: Install via the GitHub URL (or a local clone) rather than a bare PyPI name, since `litkit` on PyPI refers to an unrelated package.

### 2. Initialize & Verify

```bash
litkit init              # Creates ~/.config/litkit/config.toml (0600) and ~/PaperLibrary
litkit describe --json   # Release, capabilities and optional dependencies, without user settings
litkit doctor --json     # Verifies Python, [pdf] extras, downloaders, LLM, shelf & Ablesci
```

For PDF work confirm `checks.pdf_extras.ready` is true.

To share one paper shelf with Docrev, set `PAPER_LIBRARY_DIR` to the same directory
for both readers. Explicit `--shelf-dir` and `LITKIT_SHELF_DIR` take precedence.
Both readers use `INDEX.tsv` and the same HTML and JSON annotation files.
Export one paper for a task with `litkit notes ID --format evidence-v1 --out notes.json`.
Run `litkit mcp --notes-file notes.json` to share that export with another agent.
The server reads one regular JSON file (up to 8 MiB) at startup and exposes only
`litkit_read_notes` with no arguments. The export ID and source locations survive the transfer.
Restart the server to switch files.

For scheduled updates, use `litkit lib harvest --refresh`. Set `sort` to `recent`
in `search/queries.tsv` for newest first. A failed query returns `-1` in the per-query
report and exit status 1. Its previous cache stays available for `litkit lib harvest`.

### 3. Run Standalone Stages or End-to-End `ingest`

```bash
# Stage 1: Search PubMed or OpenAlex
litkit search "optimal transport single cell" --max 5
litkit openalex-search "flow matching generative design" --max 5

# Stage 2: Fetch PMC XML / OA PDF / batch pipeline
litkit fetch PMC7092803 --outdir ./papers
litkit oa-fetch 10.1038/s41586-020-2649-2 --outdir ./papers --pdf
litkit pipeline 10.1038/s41586-020-2649-2 PMC7092803 --outdir ./batch

# Stage 3: Parse local PDF or JATS XML
litkit to-md paper.pdf -o draft.md
litkit xml-to-md fulltext.xml -o draft.md
litkit to-html paper.pdf --no-shelf --no-open

# Stage 4: Incremental block-level EN<->ZH Markdown translation (SQLite cached)
litkit translate draft.md --suffix .zh.md

# Stage 5: Local Paper Reading Shelf & Highlights Export
litkit shelf                         # Launches local shelf UI (default http://127.0.0.1:18900)
litkit shelf --search "transport"    # SQLite FTS5 query across metadata & notes
litkit notes MyPaper_2025            # Export highlights, figure boxes & margin notes to Markdown
litkit notes MyPaper_2025 --format evidence-v1 --out notes.json  # Share complete notes, locators and DOI without AI threads or shelf paths

# One-shot chained pipeline (stop at any stage with --until)
litkit ingest paper.pdf --until md
litkit ingest paper.pdf --until html --no-translate
litkit ingest paper.pdf --until shelf --remark "Core baseline method" --no-open
```

`to-md` and `xml-to-md` only write Markdown. To search a paper, run `litkit ingest <original-file> --until shelf --no-translate --no-open --json`, then `litkit shelf --search "title words" --json` and `litkit notes <paper_id> --json` on the same shelf. Read the body at `md_path`. For headless runs use `--no-open` with `ingest` and `to-html`. By default `to-html` also registers the paper.

---

## Configuration (4-Layer Precedence)

Configuration resolves in strict order (highest to lowest):

1. **CLI flags** (e.g., `--shelf-dir`, `--model`, `--enable-ablesci`)
2. **Environment variables** (`LITKIT_CONFIG`, `LITKIT_SHELF_DIR`, `OPENAI_BASE_URL`, `OPENAI_API_KEY`, `OPENAI_MODEL`, `UNPAYWALL_EMAIL`, `NCBI_API_KEY`, `OPENALEX_API_KEY`, `HTTP_PROXY` / `HTTPS_PROXY`, `ABLESCI_COOKIE`)
3. **User config file** (`~/.config/litkit/config.toml`, automatically written with mode `0600`)
4. **Built-in defaults** (`shelf.dir = "~/PaperLibrary"`, `ablesci.enabled = false`, offline-safe)

See [`examples/config.example.toml`](examples/config.example.toml) for a complete template.

---

## Two-Layer Ablesci Authorization Model

`litkit` treats Ablesci (`https://www.ablesci.com`) strictly as an **opt-in** fallback for paywalled DOIs:

1. **Layer 1 — Account Opt-in (`litkit auth ablesci`)**
   - Disabled by default (`[ablesci] enabled = false`). Users outside China or without an Ablesci account experience zero prompts or friction.
   - Enable explicitly with your own account:
     ```bash
     litkit auth ablesci --enable --accept-terms --runner auto
     ```
   - Supports two auth modes: (1) interactive browser session (no passwords stored) or (2) `ABLESCI_COOKIE` environment variable (compatible with Keychain / 1Password / `pass`; **never** written to config files, logs, or queue JSON).
2. **Layer 2 — Per-Batch Approval (`litkit ablesci approve`)**
   - `pipeline`, `ingest`, `ablesci queue`, and MCP `litkit_ablesci_queue` ONLY write `ablesci-queue.json` and NEVER submit requests or spend credits.
   - Execution enforces BOTH Layer 1 and Layer 2:
     ```bash
     litkit ablesci approve --queue ./ablesci/ablesci-queue.json --approved-by "Your Name"
     litkit ablesci execute --queue ./ablesci/ablesci-queue.json --outdir ./ablesci/files
     ```
   - Downloaded PDFs pass cascading transfer (`cloudget` → `aria2c` → built-in `urllib`) and strict integrity verification (`%PDF-`, `%%EOF`, page count, and title match) before `ablesci accept`.

---

## Lean 7-Tool MCP Server & Agent Skill

### Agent Skill

From the project root, use Node.js 22.20+ and npx. The two `-y` flags accept prompts from npx and the installer. Check the project files because an interactive install can exit 0 with closed stdin before writing anything.

```bash
npx -y skills@1.12.2 add PiaoyangGuohai1/litkit --skill litkit --agent universal -y -p --no-telemetry </dev/null
test -s .agents/skills/litkit/SKILL.md && test -s skills-lock.json
```

Or paste [`docs/AI_SETUP_PROMPT.md`](docs/AI_SETUP_PROMPT.md) into any AI assistant (Claude Code, Codex, Antigravity, Cursor, OpenCode) to automate installation and verification.

### MCP Server (`litkit mcp` / `litkit-mcp`)

The default profile lists seven tools and accepts the original `literature_*` calls. Use `litkit mcp --profile legacy` to list those twelve tools.

For agents that only need bibliographic metadata, run `litkit mcp --profile search`.
It exposes one read-only action, `litkit_search`, with `source` (`pubmed` or `openalex`),
`query` (up to 512 characters) and `limit` (1–50, default 10). The same validation
applies to `litkit search --json-stdin` and `litkit openalex-search --json-stdin`.
The CLI command selects the source. Send one JSON object such as
`{"query":"optimal transport","limit":3}`, then close stdin. Results follow the
database's order. Exit 0 includes an empty page, 1 signals an upstream failure,
and 2 signals an invalid request.

Existing scripts can use `--query` and `--page-size` for searches and repeated
`--id` for retrieval. `export --id` defaults to RIS in JSON and `export ID`
defaults to plain BibTeX. Use `--format` to choose a format explicitly.

Merge this stdio entry into clients using `mcpServers`. Alternatively use `"command":"litkit-mcp","args":[]`. If needed, use the absolute executable path from `command -v litkit` or `command -v litkit-mcp`.

```json
{
  "mcpServers": {
    "litkit": {
      "command": "litkit",
      "args": ["mcp"]
    }
  }
}
```

After reloading the client, confirm `tools/list` returns the seven names below. Run `tools/call` with `{"name":"litkit_shelf_search","arguments":{"limit":1}}`. Expect `result.isError=false` and `ok=true` in the JSON text, even on an empty shelf. See the [standalone Skill](skills/litkit/SKILL.md) for a shell test. `litkit unpaywall` and `litkit pipeline` are CLI-only.

| # | Tool Name | Purpose |
|---|---|---|
| 1 | `litkit_search` | Query PubMed, OpenAlex, Europe PMC, Semantic Scholar, `cite`, or `icite` |
| 2 | `litkit_fetch` | Retrieve PMC XML, OA PDF, legal access links, or supplementary files |
| 3 | `litkit_to_md` | Convert a local PDF or JATS XML file to clean Markdown |
| 4 | `litkit_ingest` | Single-paper pipeline (`fetch` → `md` → `html` → `shelf`) with `--until` control |
| 5 | `litkit_shelf_search` | SQLite FTS5 full-text search across shelf metadata, tags, one-liner, and notes |
| 6 | `litkit_read_notes` | Export highlights, figure boxes, margin comments & AI Q&A from a paper ID or HTML |
| 7 | `litkit_ablesci_queue` | Create or inspect a pending Ablesci queue JSON (**strictly read/queue-only**; cannot spend credits) |

---

## Compliance & License

- `litkit` queries documented public scholarly APIs (NCBI E-utilities, OpenAlex, Crossref, Europe PMC, Semantic Scholar, Unpaywall, NIH iCite) and never bypasses CAPTCHAs, paywalls, or anti-bot challenges.
- Released under the [MIT License](LICENSE).
