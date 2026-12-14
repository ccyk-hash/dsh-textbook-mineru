# dsh-textbook-mineru

DeepSeek Harness 教材精讲与 MinerU 自动化插件：以 **Markdown 作为唯一中继文件**，串联「MinerU 抽取 → 图片后处理 → 硬规则 lint → 双路径交付（Word/PDF）」以及「dsh-selfstudy 双向联动」。

## 环境要求

- Node.js >= 22
- DeepSeek Harness `>=0.1.5-rc.3 <0.4.0-0`（兼容 `0.2.0-rc5` 与 `0.3.0`）
- Python 3（建议独立 venv，需安装 `mineru-kit`、`pymupdf`、`pyyaml`、`pillow` 等管线依赖）
- 可选：ChemDraw 自动化 CLI、XeLaTeX、Microsoft Word（COM 导出 PDF）、`html2docx` 技能脚本

## 安装

```bash
# 1) 安装依赖并构建
cd D:\dsh\plugins\dsh-textbook-mineru
npm install        # 或 pnpm install
npm run build      # 生成 lib/index.js（spec: pnpm run build）

# 2) 挂载到 DSH profile
dsh plugin --profile <profile> add D:\dsh\plugins\dsh-textbook-mineru
```

安装后请按本机路径调整插件配置（`cordis.patch.yml` 模板或 profile 的 `cordis.patch.yml` 中 `config` 字段），关键项：

```yaml
pythonExe: "C:\\path\\to\\python.exe"
mineruExe: "D:\\path\\to\\mineru-kit.exe"
mineruHome: "D:\\path\\to\\mineru-home"
chemdrawExe: "C:\\path\\to\\chemdraw-auto.exe"
selfstudy:
  enabled: true
  vaultDir: "D:\\dsh\\selfstudy\\data\\vault"
  apiBaseUrl: "http://127.0.0.1:4935/selfstudy"
  apiCookie: ""   # 或 apiToken
```

## 工具（`tb_*`）

| 工具 | 作用 |
| --- | --- |
| `tb_mineru_extract` | 按教材映射（`config/books.default.json`）对指定印刷页范围运行 MinerU，输出 Markdown / 中间 JSON / 图片 / 裁剪校验图 |
| `tb_fig_postprocess` | 图片裁剪、转白底/灰阶/阈值化、等比缩放与自适应拼接 |
| `tb_md_lint` | 中继 Markdown 硬规则检查（`\dot{x}`、`\ce{}`、`aligned`、图片引用、公式编号等） |
| `tb_build_deliverable` | 构建交付物：`docx` / `pdf-from-docx` / `pdf-xelatex` / `all`，保留 `_build/` 编译中间 HTML |
| `tb_sync_to_selfstudy` | 中继 Markdown 切片（H2/H3）、图片 SHA-256 去重入 vault、FSRS 卡片提取与入库（`selfstudy.enabled=false` 时隐藏） |
| `tb_export_from_selfstudy` | 拉取 selfstudy 错题本/组卷导出 → 轻量语法清洗 → lint → 交付物（`selfstudy.enabled=false` 时隐藏） |

## `/textbook` 命令

```text
/textbook help
/textbook books
/textbook lint <md>
/textbook extract <book-id> <start-print> <end-print> [--no-rotate-check]
/textbook figs <dir> [--montage]
/textbook build <md> [docx|pdf-from-docx|pdf-xelatex|all] [--out DIR] [--skip-com]
/textbook sync <md> [--subject ID] [--book ID] [--role notes] [--dry-run] [--out DIR] [--no-cards]
/textbook export mistakes <subjectId> [--out FILE] [--chap C] [--err-type T] [--q K] [--limit N] [--target docx|none]
/textbook export exam <examId> [--subject ID] [--answer] [--out FILE] [--target docx|none]
```

## Python 管线（可直接命令行运行）

```bash
# MinerU 切片抽取
python python/mineru_runner.py --book-id pchem_up --start-print 116 --end-print 117 --out-dir ./tmp_test/mineru

# Markdown 硬规则检查
python python/md_hard_lint.py ./tmp_test/sample.md

# 双路径交付
python python/deliverable_pipeline.py ./tmp_test/sample.md --out-dir ./tmp_test/out --target pdf-from-docx --skip-com
python python/deliverable_pipeline.py ./tmp_test/exam.md --out-dir ./tmp_test/out --target pdf-xelatex

# selfstudy 干跑
python python/selfstudy_bridge.py --mode md2vault --md ./tmp_test/sample.md --book-id pchem_up --dry-run
```

## 目录结构

- `src/`：TypeScript 插件层（服务、工具、命令、selfstudy 客户端）
- `python/`：MinerU 运行、图片后处理、lint、HTML/TeX 转换、交付管线、selfstudy 桥接
- `config/books.default.json`：教材页偏移与章节映射
- `scripts/`：Word COM 转换等辅助脚本
- `cordis.patch.yml`：插件挂载声明模板（本机路径请自行调整）

## 许可

MIT
