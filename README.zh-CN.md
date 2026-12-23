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
litkit doctor            # 一键检查 Python、[pdf] 扩展、下载器、LLM、书架与 Ablesci 状态
```

---

## 常用命令速查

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
litkit to-html paper.pdf --no-open

# 4. 块级缓存中英双向翻译与同步
litkit translate draft.md --suffix .zh.md

# 5. 本地精读书架与批注导出
litkit shelf                        # 打开本地书架 (http://127.0.0.1:18900)
litkit shelf --search "流匹配"      # SQLite FTS5 同时搜题录、导读与批注
litkit notes MyPaper_2025           # 导出高亮、图框、边距批注与 AI 问答为 Markdown

# 6. 一键串联入库（可用 --until 控制停在任意阶段）
litkit ingest paper.pdf --until md
litkit ingest paper.pdf --until html --no-translate
litkit ingest paper.pdf --until shelf --remark "核心基线方法" --no-open
```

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

```bash
npx skills add PiaoyangGuohai1/litkit
```

也可直接把 [`docs/AI_SETUP_PROMPT.zh-CN.md`](docs/AI_SETUP_PROMPT.zh-CN.md) 复制给任意 AI 编程助手自动完成安装、初始化、体检与 MCP 挂载。

MCP 配置示例（7 个高内聚原子工具：`litkit_search`、`litkit_fetch`、`litkit_to_md`、`litkit_ingest`、`litkit_shelf_search`、`litkit_read_notes`、`litkit_ablesci_queue`）：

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

---

## 许可协议

基于 [MIT License](LICENSE) 开源。
