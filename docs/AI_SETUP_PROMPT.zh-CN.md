# AI 助手一键安装与接入提示词（`litkit`）

将下方提示词直接复制发给你的 AI 编程助手（Claude Code、Codex、Antigravity、Cursor、OpenCode 等），即可自动完成安装、初始化、体检与 Skill/MCP 接入：

```text
请帮我在本机安装并配置开源文献工作流工具 `litkit`，按以下步骤执行：

1. 检查本机 `uv` 与 Python 3.12+ 环境：
   - 推荐完整安装（含 PDF 解析与无损原图 HTML；请务必通过 GitHub 直链或本地克隆安装，避免与 PyPI 同名无关包冲突）：
     uv tool install "litkit[pdf] @ git+https://github.com/PiaoyangGuohai1/litkit"
   - 仅安装纯标准库核心（零第三方依赖）：
     uv tool install git+https://github.com/PiaoyangGuohai1/litkit
   - 若在国内网络下载 `[pdf]` 依赖较慢，可加镜像参数：
     uv tool install --index-url https://pypi.tuna.tsinghua.edu.cn/simple "litkit[pdf] @ git+https://github.com/PiaoyangGuohai1/litkit"
   - 若已克隆到本地目录，也可运行 `uv tool install ".[pdf]"` 或 `uv tool install .`。

2. 初始化配置并运行体检：
   litkit init
   litkit doctor --json

3. 向我汇报体检结果：
   - 配置文件路径（~/.config/litkit/config.toml，0600 权限）与本地精读书架路径（默认 ~/PaperLibrary）
   - `[pdf]` 扩展（PyMuPDF + Pillow）及可选下载器（cloudget / aria2c）状态
   - LLM 后端状态（如需翻译或行内问答，提示我配置 OPENAI_BASE_URL / OPENAI_API_KEY / OPENAI_MODEL，不要输出密钥明文）
   - 确认 Ablesci（科研通）第一层默认关闭（enabled = false）；除非我明确要求，否则不要启用。

4. 为当前环境接入 Agent Skill 与 7 工具 MCP Server：
   - Skill：`npx skills add PiaoyangGuohai1/litkit`
   - MCP 启动命令：`litkit mcp`（暴露 7 个工具：litkit_search、litkit_fetch、litkit_to_md、litkit_ingest、litkit_shelf_search、litkit_read_notes、litkit_ablesci_queue）

5. 运行一次只读健康检查验证：
   litkit shelf --check --json
```
