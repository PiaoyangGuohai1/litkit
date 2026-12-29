# AI 助手一键安装与接入提示词（`litkit`）

将下方提示词直接复制发给你的 AI 编程助手（Claude Code、Codex、Antigravity、Cursor、OpenCode 等），即可自动完成安装、初始化、体检与 Skill/MCP 接入：

```text
请帮我在本机安装并配置开源文献工作流工具 `litkit`，按以下步骤执行：

1. 检查本机 Git、uv、Python 3.12+、Node.js 22.20+ 与 npx 环境：
   - 推荐完整安装（含 PDF 解析与无损原图 HTML；请务必通过 GitHub 直链或本地克隆安装，避免与 PyPI 同名无关包冲突）：
     uv tool install "litkit[pdf] @ git+https://github.com/PiaoyangGuohai1/litkit"
   - 仅安装纯标准库核心（零第三方依赖）：
     uv tool install git+https://github.com/PiaoyangGuohai1/litkit
   - 若在国内网络下载 `[pdf]` 依赖较慢，可加镜像参数：
     uv tool install --index-url https://pypi.tuna.tsinghua.edu.cn/simple "litkit[pdf] @ git+https://github.com/PiaoyangGuohai1/litkit"
   - 若已克隆到本地目录，也可运行 `uv tool install ".[pdf]"` 或 `uv tool install .`。

2. 初始化配置并运行体检：
   若找不到命令，用 `uv tool dir --bin` 查看可执行文件所在目录。
   litkit init
   litkit doctor --json

3. 向我汇报体检结果：
   - 配置文件路径（~/.config/litkit/config.toml，0600 权限）与本地精读书架路径（默认 ~/PaperLibrary）
   - `checks.pdf_extras.ready`（PyMuPDF + Pillow）及可选下载器（cloudget / aria2c）状态
   - LLM 后端状态（如需翻译或行内问答，提示我配置 OPENAI_BASE_URL / OPENAI_API_KEY / OPENAI_MODEL，不要输出密钥明文）
   - 确认 Ablesci（科研通）第一层默认关闭（enabled = false）；除非我明确要求，否则不要启用。

4. 在项目根目录非交互安装 Skill。无终端时交互命令可能退出 0 却未写文件，请核对两个文件。
     npx -y skills@1.12.2 add PiaoyangGuohai1/litkit --skill litkit --agent universal -y -p --no-telemetry </dev/null
     test -s .agents/skills/litkit/SKILL.md && test -s skills-lock.json
   将 stdio 配置合并到客户端的 MCP 设置中，并重载客户端。
     {"mcpServers":{"litkit":{"command":"litkit","args":["mcp"]}}}
   两个入口任选 `litkit mcp` 或 `litkit-mcp`（后者的 args 为空数组）。必要时填写可执行文件的绝对路径。

5. 通过 MCP 实际调用验证接入。
   - 用 tools/list 核对 litkit_search、litkit_fetch、litkit_to_md、litkit_ingest、litkit_shelf_search、litkit_read_notes、litkit_ablesci_queue 共 7 个工具。
   - 以 {"name":"litkit_shelf_search","arguments":{"limit":1}} 调用 tools/call，检查 result.isError=false，解析返回文本确认 ok=true。空书架也可以成功。用 `litkit shelf --list --json` 核对。
   - 汇报实际执行的检查和失败项。`litkit unpaywall` 和 `litkit pipeline` 仅支持 CLI。
   - 如果我提供了要入架的样例，请先用 `litkit ingest <文件> --until shelf --no-translate --no-open --json` 入架，再按标题关键词检索，用 paper_id 回读笔记。to-md 和 xml-to-md 只生成 Markdown。无界面环境给 to-html 和 ingest 加 --no-open。
```
