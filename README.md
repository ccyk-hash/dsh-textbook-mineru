# dsh-textbook-mineru

DeepSeek Harness 教材精讲与 MinerU 自动化插件：以 **Markdown 作为唯一中继文件**，串联「MinerU 抽取 → 图片后处理 → 硬规则 lint → 双路径交付（Word/PDF）」以及「dsh-selfstudy 双向联动」。

## 环境要求

- Node.js >= 22
- DeepSeek Harness `>=0.1.5-rc.3 <0.4.0-0`（兼容 `0.2.0-rc5` 与 `0.3.0`）
- Python 3（建议独立 venv，需安装 `mineru-kit`、`pymupdf`、`pyyaml`、`pillow` 等管线依赖；Word 路线还需 `python-docx`、`beautifulsoup4`、`lxml`、`latex2mathml`、`mathml2omml`，缺少后两项时公式会降级为 Unicode 文本并被验收判为失败）
- 可选：ChemDraw 自动化 CLI、XeLaTeX、Microsoft Word（COM 导出 PDF）、`html2docx` 技能脚本
- 可选目录 OCR：`rapidocr_onnxruntime`（或新版 `rapidocr` 包名）+ `onnxruntime`，仅扫描版教材目录探查需要；未安装不影响插件加载、文本层/书签探查或既有工具。安装到实际执行探查的 Python 环境（例如经腾讯云镜像安装 `rapidocr_onnxruntime onnxruntime`）；本插件不自动安装依赖
- DOCX 验收以内置 OMML/缺字审计为权威阻断项；外部 `accept.py` 仅在有旧工具环境时提供附加探针，缺失不单独作为交付失败依据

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
# 该解释器同时用于 html2docx，需带齐上述 Word 数学转换依赖
# 可选：Matplotlib 中文绘图路由；TS 调 Python 时自动透传为
# TB_MPL_PYTHON / TB_MPL_WHEEL_DIR
mplPython: "C:\\path\\to\\python.exe"
mplWheelDir: "C:\\path\\to\\mpl_wheels"
mineruExe: "D:\\path\\to\\mineru-kit.exe"
mineruHome: "D:\\path\\to\\mineru-home"
chemdrawExe: "C:\\path\\to\\chemdraw-auto.exe"
selfstudy:
  enabled: true
  vaultDir: "D:\\dsh\\selfstudy\\data\\vault"
  apiBaseUrl: "http://127.0.0.1:4935/selfstudy"
  apiCookie: ""   # 或 apiToken
```

可选的目录探查配置项与上面的 `config` 同级：`tocOcrPython`、`tocCacheDir`。二者分别经 `TB_TOC_PYTHON`、`TB_TOC_CACHE_DIR` 透传给 Python 子进程；缓存目录缺省为 `<outputDir>/toc`，探查命令实际由 `pythonExe` 指定的解释器执行。

## 工具（`tb_*`）

| 工具 | 作用 |
| --- | --- |
| `tb_probe_toc` | **先探查目录与章节页码**：按书签/PageLabels → 文本层 → 本地 RapidOCR（最后回退）探查目录、章区间、偏移和 `chapterOverrides` 候选，不调用 MinerU、无 API 费用；未知页码范围先调用它，再定精准抽取范围 |
| `tb_mineru_extract` | 按教材映射（`config/books.default.json`）对指定印刷页范围运行 MinerU，输出 Markdown / 中间 JSON / 图片 / 裁剪校验图；结果带 `detectedNextChapter` 与写作截断 `warnings` |
| `tb_render_preview`（别名 `document_render`） | 将 PDF / DOC / DOCX 指定页渲染为持久化 PNG（默认 150 DPI，范围 72–600），断言目录句柄已释放 |
| `tb_merge_chapters` | 按顺序合并教材分片 Markdown；默认严格校验标题编号连续性，冲突阻断且不写半成品；显式 `renumber: true` 才重编号 |
| `tb_fig_postprocess` | 图片裁剪、转白底/灰阶/阈值化、等比缩放与自适应拼接 |
| `tb_md_lint` | 中继 Markdown 硬规则检查（`\dot{x}`、`\ce{}`、`aligned`、图片引用、公式编号等）；支持全量/单文件图片审计及多文件联合检查 |
| `tb_archive_unreferenced_figs` | 将图片目录中未被引用的图片移入 `_work/figs-unref` 归档区，输出参考/缺失清单；存在缺失或目录外引用时整批不移动 |
| `tb_build_deliverable` | 构建交付物：`docx` / `pdf-from-docx` / `pdf-xelatex` / `all`，保留 `_build/` 编译中间 HTML |
| `tb_sync_to_selfstudy` | 中继 Markdown 切片（H2/H3）、图片 SHA-256 去重入 vault、FSRS 卡片提取与入库（`selfstudy.enabled=false` 时隐藏） |
| `tb_export_from_selfstudy` | 拉取 selfstudy 错题本/组卷导出 → 轻量语法清洗 → lint → 交付物（`selfstudy.enabled=false` 时隐藏） |

## `/textbook` 命令

```text
/textbook help
/textbook books
/textbook lint <md>
/textbook toc <book-id> [--chapter N] [--verify-offset] [--force] [--engine auto|bookmark|text|rapidocr]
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
python python/md_hard_lint.py ./tmp_test/a.md ./tmp_test/b.md --figs-dir ./tmp_test/figs --scope full

# 归档未被引用的图片（同哈希文件仅清理源文件，不同内容自动改名保留）
python python/textbook_mineru/fig_audit.py ./tmp_test/sample.md --figs-dir ./tmp_test/figs

# 预览渲染（持久化到 <outDir>/_build/render/p001_dpi150.png）
python python/textbook_mineru/doc_render.py ./sample.pdf --out-dir ./tmp_test/out --pages 1-3 --dpi 150

# 教材分片合并（默认严格校验；加 --renumber 才显式重编号）
python python/textbook_mineru/merge_chapters.py ./part1.md ./part2.md -o ./tmp_test/book.md --json

# Matplotlib 中文解释器路由（核心在插件 python/textbook_mineru/mpl_runner.py；
# 工作区薄封装 tools/mpl_runner.py 复用同一实现，不复制核心逻辑）
python python/textbook_mineru/mpl_runner.py --resolve-only --json

# 目录与页码探查（不调用 MinerU；先让 PYTHONPATH 指向插件 python/ 目录）
python -m textbook_mineru.toc_probe --book-id organic_7th --verify-offset --json
# 也可直接指定 pdf；默认按 PDF 指纹缓存，加 --force 强制重新探查；OCR 依赖见“环境要求”

# 长章节进度账本（纯标准库、原子写回；--json 输出保证 ASCII JSON）
# 先让 PYTHONPATH 指向插件 python/ 目录；以下路径相对任务目录
python -m textbook_mineru.state_tracker ./_work/state.json --init --chapter "第7章 酶动力学" --total-batches 5
python -m textbook_mineru.state_tracker ./_work/state.json --update-batch 1 --status done --file ./part1.md --lint-ok
python -m textbook_mineru.state_tracker ./_work/state.json --skip-item batch_docx_build --reason "已确认仅交付全章合集"
python -m textbook_mineru.state_tracker ./_work/state.json --validate --json
# 用目标解释器执行绘图脚本；临时 sitecustomize 注入中文字体头（Agg + 负号修复）
# 在工作区根目录可执行：python tools/mpl_runner.py tools/check_mpl.py

# 双路径交付
python python/deliverable_pipeline.py ./tmp_test/sample.md --out-dir ./tmp_test/out --target pdf-from-docx --skip-com
python python/deliverable_pipeline.py ./tmp_test/exam.md --out-dir ./tmp_test/out --target pdf-xelatex
# 仅做内置 DOCX 审计时可指定输出报告；回归时用带数学依赖的解释器启动
python python/deliverable_pipeline.py ./tmp_test/sample.md --out-dir ./tmp_test/out --target docx --json ./tmp_test/build.json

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
