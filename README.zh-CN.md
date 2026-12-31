# litkit

[![CI](https://github.com/PiaoyangGuohai1/litkit/actions/workflows/ci.yml/badge.svg)](https://github.com/PiaoyangGuohai1/litkit/actions/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

[English](README.md) | 简体中文

**`litkit`** 是一套面向科研人员与 AI 编程助手的模块化本地文献工作流工具集。它将**多源检索、开放获取全文/补充材料抓取、项目文献库管理（`litkit lib`）、PDF/JATS-XML 解析、SQLite 缓存增量中英双语翻译、本地论文精读书架（Zotero 四色高亮 + Word 边距批注 + FTS5 全文搜索）**整合进单一 Python 3.12+ 安装包，并提供 **零依赖标准库核心 + 可选 `[pdf]` 扩展 + 薄 Agent Skill + 7 工具 MCP Server**。

---

## 核心特性

五个阶段既可**独立按需调用**，也可通过 `litkit ingest` 一键串联：

1. **Stage 1 · 多源检索与题录**：PubMed、OpenAlex、Europe PMC、Semantic Scholar、引文追踪（`cite`）、NIH `iCite`、Unpaywall、RIS/BibTeX 导出与 Zotero 清单（`collect`）。
2. **Stage 2 · 全文抓取与项目台账**：优先合法免费通道（PMC XML、OpenAlex OA PDF、arXiv、Springer/Nature/Elsevier OA/Zenodo/Europe PMC 补充材料）；内置 `litkit lib`（`catalog.tsv` 单一真源）与**双层授权科研通（Ablesci）队列**。
3. **Stage 3 · 结构化解析**：纯标准库 `xml-to-md`（JATS XML）；安装 `[pdf]` 后启用原生 `to-md`（TeX CMEX 数学字体补全、双栏阅读顺序、去行号、表格提取）与 `to-html`（无损原图/矢量 SVG + KaTeX 公式 + 三模式阅读器）。
4. **Stage 4 · 增量双语翻译**：块级 SHA-256 SQLite 缓存（`~/.cache/litkit/translate.sqlite`），主后端兼容任意 OpenAI-compatible HTTP API，无配置时优雅离线运行。
5. **Stage 5 · 本地精读书架**：`~/PaperLibrary` 自包含书架（`INDEX.tsv` / `INDEX.md` / `notes/` 侧车 / 中英文 SQLite FTS5 / 本地 Web 书架与自动存盘服务）。

---

## 快速安装

准备好 Git、uv 和 Python 3.12+，任选一种方式安装。若命令不在 PATH 中，可用 `uv tool dir --bin` 查看可执行文件所在目录。

```bash
# 推荐：完整安装（含 PDF 解析与无损原图 HTML，通过 GitHub 直装）
uv tool install "litkit[pdf] @ git+https://github.com/PiaoyangGuohai1/litkit"

# 或仅安装纯标准库核心（零第三方 Python 依赖）
uv tool install git+https://github.com/PiaoyangGuohai1/litkit

# 或从本地克隆目录安装
uv tool install ".[pdf]"   # 纯核心：uv tool install .
```

> **注意**：PyPI 上已有同名无关包，请始终使用上面的 GitHub 直链或本地克隆安装。
>
> **中国大陆网络加速提示**：若下载 `[pdf]` 依赖（PyMuPDF / Pillow）较慢，可在命令行显式指定清华镜像（未硬编码进 `pyproject.toml`）：
> ```bash
> uv tool install --index-url https://pypi.tuna.tsinghua.edu.cn/simple "litkit[pdf] @ git+https://github.com/PiaoyangGuohai1/litkit"
> ```

### 初始化与环境体检

```bash
litkit init              # 生成 ~/.config/litkit/config.toml (0600) 并初始化 ~/PaperLibrary
litkit describe --json   # 查看发行标识、能力和选装缺项
litkit doctor --json     # 检查 Python、[pdf] 扩展、下载器、LLM、书架与 Ablesci 状态
```

---

项目周检用 `litkit lib harvest --refresh`。在 `search/queries.tsv` 里把 `sort` 设为 `recent`，就能按发表日期从新到旧检索。任一检索式失败时，该项返回 `-1`，进程退出码为 1。上次成功的缓存仍可供 `litkit lib harvest` 复用。

与 Docrev 共用书架时，在两个进程中指定同一个 `PAPER_LIBRARY_DIR`。Litkit 优先采用
`--shelf-dir` 和 `LITKIT_SHELF_DIR`。两个阅读器共用 `INDEX.tsv`、论文 HTML 和批注 JSON。
用 `litkit notes ID --format evidence-v1 --out notes.json` 导出指定论文的批注、原文定位和 DOI。
接收方运行 `litkit mcp --notes-file notes.json`，只开放无参数的 `litkit_read_notes`。
服务在启动时读取一份最多 8 MiB 的普通 JSON 文件，保留导出编号和定位。切换文件时重新启动服务。

## 常用命令速查

处理 PDF 前确认体检结果中 `checks.pdf_extras.ready` 为 `true`。

```bash
# 1. 多源检索
litkit search "optimal transport single cell" --max 5
litkit openalex-search "flow matching generative design" --max 5

# 2. 抓取全文与补充材料
litkit fetch PMC7092803 --outdir ./papers
litkit oa-fetch 10.1038/s41586-020-2649-2 --outdir ./papers --pdf
litkit pipeline 10.1038/s41586-020-2649-2 --outdir ./batch

# 3. 解析 PDF / JATS XML 与生成交互式双语精读 HTML
litkit to-md paper.pdf -o draft.md
litkit xml-to-md fulltext.xml -o draft.md
litkit to-html paper.pdf --no-shelf --no-open

# 4. 块级缓存中英双向翻译与同步
litkit translate draft.md --suffix .zh.md

# 5. 本地精读书架与批注导出
litkit shelf                        # 打开本地书架 (http://127.0.0.1:18900)
litkit shelf --search "流匹配"      # SQLite FTS5 同时搜题录、导读与批注
litkit notes MyPaper_2025           # 导出高亮、图框、边距批注与 AI 问答为 Markdown
litkit notes MyPaper_2025 --format evidence-v1 --out notes.json  # 交接该文的批注全文、位置和主文 DOI，排除会话与书架路径

# 6. 一键串联入库（可用 --until 控制停在任意阶段）
litkit ingest paper.pdf --until md
litkit ingest paper.pdf --until html --no-translate
litkit ingest paper.pdf --until shelf --remark "核心基线方法" --no-open
```

`to-md` 和 `xml-to-md` 只生成 Markdown。要在书架上找到论文，先运行 `litkit ingest <原文件> --until shelf --no-translate --no-open --json`，再在同一书架运行 `litkit shelf --search "标题关键词" --json` 和 `litkit notes <paper_id> --json`。正文见返回的 `md_path`。无界面环境给 `ingest` 和 `to-html` 加 `--no-open`。`to-html` 默认也会入架，单独生成 HTML 时加 `--no-shelf`。

---

## 科研通（Ablesci）双层安全授权机制

Ablesci 默认**关闭**（`[ablesci] enabled = false`），对不使用科研通的用户零打扰：

1. **第一层（账号级自愿启用）**：
   ```bash
   litkit auth ablesci --enable --accept-terms --runner auto
   ```
   支持两种方式：① 交互式浏览器登录（不存密码）；② 通过环境变量 `ABLESCI_COOKIE` 传入（兼容系统钥匙串 / 1Password / 密码管理器，**绝不写入** `config.toml`、日志或队列 JSON）。
2. **第二层（逐批人工审批）**：
   `pipeline`、`ingest`、`ablesci queue` 以及 MCP 工具 `litkit_ablesci_queue` 只生成待审批队列 `ablesci-queue.json`，**绝不自动发帖或消耗积分**。执行前必须显式审批：
   ```bash
   litkit ablesci approve --queue ./ablesci/ablesci-queue.json --approved-by "你的名字"
   litkit ablesci execute --queue ./ablesci/ablesci-queue.json --outdir ./ablesci/files
   ```
   下载器按 `cloudget` → `aria2c` → 内置 `urllib` 自动降级，并在 `ablesci accept` 前强制校验 PDF 完整性（`%PDF-`、`%%EOF`、页数与标题核验）。

---

## Agent Skill 与 7 工具 MCP 接入

默认列出七个工具，兼容旧版 `literature_*` 调用。运行 `litkit mcp --profile legacy` 可列出十二个旧工具。

只查题录时，运行 `litkit mcp --profile search`。Agent 只会看到 `litkit_search`，
参数为 `source`（`pubmed` 或 `openalex`）、`query`（最多 512 字符）和 `limit`（1–50，默认 10）。
命令行可用 `litkit search --json-stdin` 或 `litkit openalex-search --json-stdin`。
命令决定数据源，标准输入只传 `{"query":"optimal transport","limit":3}`，写完关闭输入。
结果保留数据库排序。退出码 0 包括查无记录，1 表示上游故障，2 表示输入有误。

旧脚本可继续用 `--query`、`--page-size` 和重复的 `--id`。`export --id` 默认返回含 RIS 的 JSON，
`export ID` 默认输出 BibTeX 原文，`--format` 可指定格式。

在项目根目录使用 Node.js 22.20+ 和 npx。两个 `-y` 分别确认 npx 和安装器的提示，`-p` 指定项目级安装。无终端时交互命令可能返回 0 却未写文件，请检查两个文件。

```bash
npx -y skills@1.12.2 add PiaoyangGuohai1/litkit --skill litkit --agent universal -y -p --no-telemetry </dev/null
test -s .agents/skills/litkit/SKILL.md && test -s skills-lock.json
```

也可直接把 [`docs/AI_SETUP_PROMPT.zh-CN.md`](docs/AI_SETUP_PROMPT.zh-CN.md) 复制给任意 AI 编程助手自动完成安装、初始化、体检与 MCP 挂载。

MCP 通过 stdio 启动，入口任选 `litkit mcp` 或 `litkit-mcp`（后者用 `"command":"litkit-mcp","args":[]`）。客户端找不到命令时，填入 `command -v litkit` 或 `command -v litkit-mcp` 返回的绝对路径。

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

重载客户端后用 `tools/list` 核对 7 个工具（`litkit_search`、`litkit_fetch`、`litkit_to_md`、`litkit_ingest`、`litkit_shelf_search`、`litkit_read_notes`、`litkit_ablesci_queue`）。

用 `tools/call` 调用 `{"name":"litkit_shelf_search","arguments":{"limit":1}}`，检查 `result.isError=false`，并解析返回文本确认 `ok=true`。空书架允许 `total=0`。`litkit unpaywall` 和 `litkit pipeline` 仅支持 CLI。可直接运行[独立 Skill 中的测试命令](skills/litkit/SKILL.md)。

---

## 许可协议

基于 [MIT License](LICENSE) 开源。
