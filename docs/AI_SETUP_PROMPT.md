# AI Agent Setup Prompt for `litkit`

Copy and paste the prompt below into Claude Code, Codex, Antigravity, Cursor, or OpenCode to install, verify, and connect `litkit`:

```text
Please install and configure `litkit` on this machine by following these steps cleanly:

1. Check whether `uv` and Python 3.12+ are available.
   - Install `litkit` with PDF extras:
     uv tool install 'litkit[pdf]'
   - (If I only want the zero-dependency stdlib core, install `uv tool install litkit` instead.)

2. Initialize configuration and run diagnostics:
   litkit init
   litkit doctor --json

3. Report the `litkit doctor` summary to me:
   - Config path (~/.config/litkit/config.toml, mode 0600) and Paper Shelf path (default ~/PaperLibrary)
   - Whether `[pdf]` extras (PyMuPDF + Pillow) and optional downloaders (`cloudget`, `aria2c`) are ready
   - Current LLM backend status (`OPENAI_BASE_URL` / `OPENAI_API_KEY` / `OPENAI_MODEL` — ask me before setting any credentials; never print secrets)
   - Confirm that Ablesci Layer 1 is disabled by default (`enabled = false`); do NOT enable it unless I explicitly ask.

4. Connect the Agent Skill and MCP server for this environment:
   - Skill: `npx skills add PiaoyangGuohai1/litkit`
   - MCP stdio command: `litkit mcp` (exposes 7 tools: litkit_search, litkit_fetch, litkit_to_md, litkit_ingest, litkit_shelf_search, litkit_read_notes, litkit_ablesci_queue)

5. Run a quick read-only smoke test:
   litkit shelf --check --json
```
