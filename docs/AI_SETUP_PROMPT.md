# AI Agent Setup Prompt for `litkit`

Copy and paste the prompt below into Claude Code, Codex, Antigravity, Cursor, or OpenCode to install, verify, and connect `litkit`:

```text
Please install and configure `litkit` on this machine by following these steps cleanly:

1. Check whether Git, uv, Python 3.12+, Node.js 22.20+ and npx are available.
   - Install `litkit` with PDF extras from GitHub (always use the GitHub URL or a local clone rather than the bare PyPI package name, as PyPI has an unrelated package named `litkit`):
     uv tool install "litkit[pdf] @ git+https://github.com/PiaoyangGuohai1/litkit"
   - (If I only want the zero-dependency stdlib core, install `uv tool install git+https://github.com/PiaoyangGuohai1/litkit` instead; from a local clone use `uv tool install ".[pdf]"` or `uv tool install .`.)

2. Initialize configuration and run diagnostics:
   Locate the executables with `uv tool dir --bin` if needed.
   litkit init
   litkit doctor --json

3. Report the `litkit doctor` summary to me:
   - Config path (~/.config/litkit/config.toml, mode 0600) and Paper Shelf path (default ~/PaperLibrary)
   - Whether `checks.pdf_extras.ready` (PyMuPDF + Pillow) and optional downloaders (`cloudget`, `aria2c`) are ready
   - Current LLM backend status (`OPENAI_BASE_URL` / `OPENAI_API_KEY` / `OPENAI_MODEL` — ask me before setting any credentials; never print secrets)
   - Confirm that Ablesci Layer 1 is disabled by default (`enabled = false`); do NOT enable it unless I explicitly ask.

4. Install the Skill in the project root. Check the files, since an interactive installer can exit 0 without writing anything when stdin is closed.
     npx -y skills@1.12.2 add PiaoyangGuohai1/litkit --skill litkit --agent universal -y -p --no-telemetry </dev/null
     test -s .agents/skills/litkit/SKILL.md && test -s skills-lock.json
   Merge the stdio entry into the client's MCP configuration and reload the client.
     {"mcpServers":{"litkit":{"command":"litkit","args":["mcp"]}}}
   Use `litkit mcp` or `litkit-mcp` (with an empty args array), specifying the absolute executable path if necessary.

5. Verify the connection with actual MCP requests.
   - Check that tools/list returns litkit_search, litkit_fetch, litkit_to_md, litkit_ingest, litkit_shelf_search, litkit_read_notes, litkit_ablesci_queue.
   - Send tools/call with {"name":"litkit_shelf_search","arguments":{"limit":1}}. Check result.isError=false and ok=true in the JSON text. An empty shelf is valid. Compare with `litkit shelf --list --json`.
   - Report which checks ran and any failures. Unpaywall and batch pipeline are CLI-only commands (`litkit unpaywall` and `litkit pipeline`).
   - If I supply a sample for indexing, use `litkit ingest <file> --until shelf --no-translate --no-open --json` before searching for title words and reading notes by paper_id. The to-md and xml-to-md commands only write Markdown. Use --no-open with to-html and ingest in headless environments.
```
