/**
 * dsh-textbook-mineru 宿主入口（Cordis 插件）。
 *
 * Phase 3 交付范围（按 Gemini 裁定，避免与 Phase 4 的 selfstudy 重叠）：
 *  - 核心工具：tb_mineru_extract / tb_fig_postprocess / tb_md_lint / tb_archive_unreferenced_figs / tb_build_deliverable / tb_docx_audit
 *  - /textbook 命令（帮助+状态 / books / lint / extract / figs / build）
 *  - ctx.textbookPipeline 服务
 *
 * 不抛出 apply：缺失 commands/tools 服务时降级为仅提供 service，并记录 warning。
 */
import { existsSync } from "node:fs";
import { resolveConfig, type TextbookPipelineConfig } from "./config.js";
import { TextbookPipelineService } from "./service.js";
import { registerTools, fail, ok, type ToolDefinitionOptions, type ProgressSink } from "./adapters/tools-compat.js";
import { runMineruExtract } from "./tools/mineru-extract.js";
import { runTocProbe, formatTocProbeResult } from "./tools/toc-probe.js";
import { runFigPostprocess } from "./tools/fig-process.js";
import { runMdLint } from "./tools/md-lint.js";
import { runFigAudit } from "./tools/fig-audit.js";
import { runBuildDeliverable } from "./tools/build-deliverable.js";
import { runDocxAudit } from "./tools/docx-audit.js";
import { runRenderPreview } from "./tools/render-preview.js";
import { runMergeChapters } from "./tools/merge-chapters.js";
import { runSyncToSelfstudy, runExportFromSelfstudy } from "./tools/selfstudy-sync.js";
import { handleTextbookCommand } from "./commands/textbook-cmd.js";

export const name = "dsh-textbook-mineru";

/** Cordis 标准 schema：直接用 resolveConfig 归一化后再简单校验。 */
export const Config = {
  // StandardSchemaV1 兼容的最小实现（Cordis 只调用 '~standard'.validate）
  "~standard": {
    version: 1 as const,
    vendor: "dsh-textbook-mineru",
    validate(value: unknown) {
      try {
        const resolved = resolveConfig(value);
        return { value: resolved };
      } catch (error) {
        return { issues: [{ message: error instanceof Error ? error.message : String(error) }] };
      }
    },
  },
};

function serviceOrUndefined(scope: any, name: string): any {
  try {
    if (typeof scope?.get === "function") {
      const viaGet = scope.get(name);
      if (viaGet !== undefined) return viaGet;
    }
  } catch {
    /* fall through */
  }
  try {
    return Reflect.get(scope, name);
  } catch {
    return undefined;
  }
}

/** 构造核心工具与可选 selfstudy 工具的定义（供注册与测试复用）。 */
export function buildToolDefinitions(service: TextbookPipelineService): ToolDefinitionOptions[] {
  const renderTool = (name: string, description: string): ToolDefinitionOptions => ({
    name,
    description,
    parameters: {
      filePath: {
        type: "string",
        description: "输入 .pdf/.docx/.doc 路径（相对路径按当前工作目录解析；与兼容别名 path 二选一）",
      },
      path: {
        type: "string",
        description: "旧调用方兼容别名；filePath 存在时优先使用 filePath",
      },
      outDir: {
        type: "string",
        description: "输出根目录；缺省为输入文件父目录，PNG 固定落盘到 <outDir>/_build/render/",
      },
      pages: {
        type: ["array", "string"] as any,
        items: { type: "integer" },
        description: '1-based 页码，整数数组如 [1,3,5] 或范围字符串如 "1,3-5"；空/未传表示全部页',
      },
      dpi: {
        type: "integer",
        description: "渲染 DPI，默认 150，允许范围 [72,600]",
      },
    },
    execute: (args, exec, progress) => {
      const cwd = typeof exec?.cwd === "string" ? exec.cwd : process.cwd();
      return runRenderPreview(service, args as any, progress, cwd);
    },
    render: (_args, result) => {
      if (!result.ok) return `[${result.errorCode}] ${result.message}`;
      const d = result.data as any;
      const files: string[] = Array.isArray(d?.renderedFiles) ? d.renderedFiles : [];
      return `预览渲染完成：${files.length} 页 → ${d?.renderDir ?? d?.outDir ?? ""}\n${files.join("\n")}`;
    },
  });

  return [
    {
      name: "tb_probe_toc",
      description:
        "在调用 tb_mineru_extract 之前，优先使用本工具以零费用、秒级速度探查教材章节与印刷页/PDF 页码范围（自动依次尝试缓存、PDF 书签/PageLabels、文本层、目录页轻量本地 RapidOCR）。不调用 MinerU；二选一传 bookId 或 pdfPath。",
      parameters: {
        bookId: {
          type: "string",
          description: "教材 id（见 /textbook books）；与 pdfPath 二选一；同传时以 pdfPath 为准并保留 bookId 读取注册表偏移",
        },
        pdfPath: {
          type: "string",
          description: "PDF 路径（相对路径按当前工作目录解析）；与 bookId 二选一；同传时以 pdfPath 为准并保留 bookId 读取注册表偏移",
        },
        chapter: { type: "string", description: "章节号（可选，如 5 或 5.1），返回闭区间 startPrint/endPrint 与 startPdf/endPdf" },
        engine: {
          type: "string",
          enum: ["auto", "bookmark", "text", "rapidocr"],
          description: "探查引擎（默认 auto：依次尝试书签/PageLabels、文本层、本地 RapidOCR）",
        },
        maxFrontPages: { type: "integer", minimum: 1, maximum: 200, description: "最多探查前部页数（默认 25，范围 1–200）" },
        dpi: { type: "integer", minimum: 100, maximum: 300, description: "OCR 渲染 DPI（默认 150，范围 100–300）" },
        verifyOffset: { type: "boolean", description: "主动用页眉/页脚印刷页码校准 PDF 偏移" },
        force: { type: "boolean", description: "忽略已有缓存，重新探查" },
      },
      execute: (args, exec, progress) => {
        const cwd = typeof exec?.cwd === "string" ? exec.cwd : process.cwd();
        return runTocProbe(service, args as any, progress, cwd);
      },
      render: (_args, result) => formatTocProbeResult(result),
    },
    {
      name: "tb_mineru_extract",
      description:
        "按教材注册表（config/books.default.json）把指定印刷页范围切片后交给 MinerU 解析，产出 markdown.md / middle.json / content_list.json / manifest.json 与公式回核切片。",
      parameters: {
        bookId: { type: "string", description: "教材 id（见 /textbook books）", required: true },
        startPrint: { type: "integer", description: "起始印刷页码（闭区间）", required: true },
        endPrint: { type: "integer", description: "结束印刷页码（闭区间）", required: true },
        outDir: { type: "string", description: "输出目录；缺省为 <outputDir>/mineru/<bookId>_<start>_<end>" },
        nextSectionTitle: { type: "string", description: "节界标题（可选；用于确定切片终点语义）" },
        verifyCrops: { type: "boolean", description: "是否生成高危公式回核切片（默认 true）" },
        maxPages: { type: "integer", description: "单次切片最大页数（默认 50）" },
      },
      execute: (args, _exec, progress) =>
        runMineruExtract(service, args as any, progress),
      render: (_args, result) => {
        const d = result.data as any;
        if (!result.ok) return `[${result.errorCode}] ${result.message}`;
        const warningText = Array.isArray(d.warnings) && d.warnings.length > 0
          ? `\n${d.warnings.join("\n")}`
          : "";
        return `MinerU 解析完成\n输出目录：${d.outDir}\nmarkdown：${d.markdown ?? "(无)"}\nmanifest：${d.manifest ? "已生成" : "(无)"}${warningText}`;
      },
    },
    {
      name: "tb_fig_postprocess",
      description:
        "对 MinerU 抽出的插图做统一精修：裁白边、移除顶部灰线/底部题注、按统一物理宽度（cm）重采样并留白；可选生成 montage.png 方便抽查。",
      parameters: {
        src: { type: "string", description: "图源：MinerU images/ 目录或 middle.json 路径", required: true },
        outDir: { type: "string", description: "输出目录", required: true },
        widthCm: { type: "number", description: "目标物理宽度 cm（默认 11.5）" },
        thr: { type: "integer", description: "非白阈值 0-255（默认 215；浅灰线稿用 238）" },
        pad: { type: "integer", description: "四边留白像素（默认 24）" },
        montage: { type: "boolean", description: "是否生成 montage.png（默认 false）" },
        noStripTop: { type: "boolean", description: "关闭顶部灰线剥离" },
        noStripBottom: { type: "boolean", description: "关闭底部题注剥离" },
      },
      execute: (args, _exec, progress) => runFigPostprocess(service, args as any, progress),
      render: (_args, result) => {
        if (!result.ok) return `[${result.errorCode}] ${result.message}`;
        const d = result.data as any;
        return `图精修完成：${d.count ?? "?"} 张 → ${d.outDir}${d.montage ? `\nmontage：${d.montage}` : ""}`;
      },
    },
    {
      name: "tb_md_lint",
      description:
        "对一个或多个中继 Markdown 执行硬规则预检（公式/命令/标题/容器/图片双向一致性等）。完整模式对所有 md 与图片目录做联合 E8 一致性检查；single 模式仅检查已引用图片缺失，未引用图片列入顶层 infos 而不报 E8 ERROR。",
      parameters: {
        mdPath: {
          type: ["string", "array"] as any,
          items: { type: "string" },
          description: "Markdown 文件、目录或 glob；可传单个字符串或字符串数组（相对路径按当前工作目录解析）",
        },
        path: {
          type: ["string", "array"] as any,
          items: { type: "string" },
          description: "旧调用方兼容别名；mdPath 存在时优先使用 mdPath",
        },
        figsDir: { type: "string", description: "图片目录（可选；多文件默认推断冲突时须显式传入）" },
        scope: {
          type: "string",
          enum: ["full", "single"],
          description: "full（默认）：双向 E8；single：仅校验引用可达，未引用图片只记 INFO",
        },
      },
      execute: (args, exec, progress) => {
        const cwd = typeof exec?.cwd === "string" ? exec.cwd : process.cwd();
        return runMdLint(service, args as any, progress, cwd);
      },
      render: (_args, result) => {
        if (!result.ok) return `[${result.errorCode}] ${result.message}`;
        const rep = (result.data as any)?.report ?? {};
        const infos = Array.isArray(rep.infos) ? rep.infos : [];
        const infoText = infos.length
          ? `\nINFO：\n${infos.slice(0, 10).map((item: any) => typeof item === "string" ? item : `[${item.rule ?? "INFO"}] ${item.message ?? ""}`).join("\n")}${infos.length > 10 ? `\n… 其余 ${infos.length - 10} 条见结构化结果` : ""}`
          : "";
        return `Lint 通过：ERROR 0，WARN ${rep.warnings ?? 0}，INFO ${infos.length}${infoText}`;
      },
    },
    {
      name: "tb_archive_unreferenced_figs",
      description:
        "归档图片总目录中未被任何来源 Markdown 引用的图片：默认移入 <figsDir>/../_work/figs-unref；目标同名且内容相同则只删除源冗余副本，不同则按 __dup<timestamp> 改名保留。发现缺失引用或图目录外引用时列出清单并中止物理移动。",
      parameters: {
        mdPath: {
          type: ["string", "array"] as any,
          items: { type: "string" },
          description: "来源 Markdown 文件、目录或 glob；可传单个字符串或字符串数组",
          required: true,
        },
        figsDir: {
          type: "string",
          description: "唯一的图片总目录（相对路径按当前工作目录解析；必须显式传入）",
          required: true,
        },
        archiveDir: {
          type: "string",
          description: "可选归档目录；缺省 <figsDir>/../_work/figs-unref",
        },
      },
      execute: (args, exec, progress) => {
        const cwd = typeof exec?.cwd === "string" ? exec.cwd : process.cwd();
        return runFigAudit(service, args as any, progress, cwd);
      },
      render: (_args, result) => {
        const d = result.data as any;
        if (!result.ok) {
          if (d && typeof d.abortedReason === "string") {
            const moved = Array.isArray(d.moved) ? d.moved.length : 0;
            return `[${result.errorCode}] ${result.message}；已移动 ${moved} 张；清单：${d.archiveDir}`;
          }
          return `[${result.errorCode}] ${result.message}`;
        }
        return `${result.message}\n未引用 ${d.unusedCount ?? 0} 张；移动 ${d.moved?.length ?? 0} 张；重复副本 ${d.skippedDuplicates?.length ?? 0} 张`;
      },
    },
    {
      name: "tb_docx_audit",
      description:
        "用纯标准库审计 DOCX 的 OMML 空基座（sSup/sSub/sSubSup 的 m:e 无有效文本）、缺字占位符（□/U+FFFD）及字面量波浪线下标残留，返回结构化计数与样本。",
      parameters: {
        docxPath: { type: "string", description: "待审计的 DOCX 路径（相对路径按当前工作目录解析）", required: true },
      },
      execute: (args, exec, progress) => {
        const cwd = typeof exec?.cwd === "string" ? exec.cwd : process.cwd();
        return runDocxAudit(service, args as any, progress, cwd);
      },
      render: (_args, result) => {
        if (!result.ok) return `[${result.errorCode}] ${result.message}`;
        const d = result.data as any;
        return `DOCX 审计通过：${d.path}\nsSup/sSub/sSubSup 空基座 0；缺字占位 0；波浪线残留 0`;
      },
    },
    {
      name: "tb_build_deliverable",
      description:
        "调用 deliverable_pipeline：Markdown →（冻结版）HTML → html2docx 生成 DOCX →（可选）Word COM 导出 PDF / XeLaTeX 路径 PDF，并带自动验收与结果摘要。",
      parameters: {
        md: { type: "string", description: "中继 Markdown 路径", required: true },
        target: { type: "string", description: "docx | pdf-from-docx | pdf-xelatex | all（默认 docx）" },
        outDir: { type: "string", description: "输出目录（默认配置 outputDir）" },
        skipCom: { type: "boolean", description: "跳过 Word COM（无 Word 环境建议 true）" },
        isCollection: { type: "boolean", description: "合集模式（省略时按 frontmatter 判断）" },
        imgMaxWidth: { type: "number", description: "宽图最大宽度（英寸）" },
      },
      execute: (args, exec, progress) => {
        const cwd = typeof exec?.cwd === "string" ? exec.cwd : process.cwd();
        return runBuildDeliverable(service, args as any, progress, cwd);
      },
      render: (_args, result) => {
        if (!result.ok) return `[${result.errorCode}] ${result.message}`;
        const d = result.data as any;
        return `构建完成（target=${d.target}）\n输出目录：${d.outDir}${d.docx ? `\ndocx：${d.docx}` : ""}${d.pdf ? `\npdf：${d.pdf}` : ""}`;
      },
    },
    renderTool(
      "tb_render_preview",
      "将 PDF/DOC/DOCX 的指定页渲染为持久化 PNG 预览，固定写入 <outDir>/_build/render/p{page:03d}_dpi{dpi}.png；渲染结束即释放 PDF 文件锁，并返回 renderedFiles 字符串路径数组及 renderedPages 元数据。",
    ),
    renderTool(
      "document_render",
      "tb_render_preview 的兼容别名：将 PDF/DOC/DOCX 的指定页渲染为持久化 PNG 预览并返回 renderedFiles。",
    ),
    {
      name: "tb_merge_chapters",
      description:
        "按顺序合并教材分片 Markdown：剥离且仅剥离 :::note 本批覆盖 元数据块，默认严格校验 H1 章 / H2 节 / H3 小节 / H4 条目编号连续性，冲突时输出行号报告并阻断且不写半成品；显式 renumber=true 时按父级作用域从 1 顺延重写编号。",
      parameters: {
        inputs: {
          type: "array",
          items: { type: "string" },
          description: "按合并顺序排列的批次 Markdown 路径数组",
          required: true,
        },
        outputPath: {
          type: "string",
          description: "合订输出 Markdown 路径（不得覆盖任何输入）",
          required: true,
        },
        renumber: {
          type: "boolean",
          description: "默认 false：冲突即阻断；true：显式允许按父级作用域顺延重编号",
        },
      },
      execute: (args, exec, progress) => {
        const cwd = typeof exec?.cwd === "string" ? exec.cwd : process.cwd();
        return runMergeChapters(service, args as any, progress, cwd);
      },
      render: (_args, result) => {
        if (!result.ok) {
          const conflicts = Array.isArray((result.data as any)?.conflicts)
            ? (result.data as any).conflicts
            : [];
          const lines = conflicts
            .slice(0, 12)
            .map((item: any) => `行 ${item.line}｜${item.level}｜${item.kind}：期望 ${item.expected}，实际 ${item.actual}｜${item.heading}`);
          return `[${result.errorCode}] ${result.message}${lines.length ? `\n${lines.join("\n")}` : ""}`;
        }
        const d = result.data as any;
        return `章节合并完成：${d.mergedFiles} 个分片 → ${d.outputPath}\n剥离本批覆盖 note ${d.strippedNoteBlocks} 个；重编号 ${(d.renumbered ?? []).length} 处`;
      },
    },
    ...(service.config.selfstudy.enabled
      ? [
          {
            name: "tb_sync_to_selfstudy",
            description:
              "把教材中继 Markdown 正向同步到 dsh-selfstudy：按 H2/H3 切片为知识单元、图片 SHA-256 去重搬入 vault、公式编号规范化、提取 FSRS 卡片；非 dry-run 时逐单元 POST /api/import/commit 并轮询 /api/import/status，再逐条写入待审卡片。",
            parameters: {
              md: { type: "string", description: "中继 Markdown 路径（相对路径按当前工作目录解析）", required: true },
              subjectId: { type: "string", description: "selfstudy 学科 id（缺省用 bookId 或文件名）" },
              bookId: { type: "string", description: "教材 id（用于同步目录命名；缺省同 subjectId）" },
              docRole: { type: "string", description: "导入角色：notes | textbook | slides | exam_sample（默认 notes）" },
              dryRun: { type: "boolean", description: "true 时只切片/算卡片/生成 manifest，不写 vault 也不调用 selfstudy API" },
              outDir: { type: "string", description: "本地同步输出目录（slices/assets/sync_manifest.json）" },
              vaultDir: { type: "string", description: "selfstudy vault 根目录（缺省用配置 selfstudy.vaultDir）" },
              cards: { type: "boolean", description: "是否把提取的卡片写入 selfstudy（默认 true）" },
            },
            execute: (args, exec, progress) => {
              const cwd = typeof exec?.cwd === "string" ? exec.cwd : process.cwd();
              return runSyncToSelfstudy(service, args as any, progress, cwd);
            },
            render: (_args, result) => {
              if (!result.ok) return `[${result.errorCode}] ${result.message}`;
              return result.message;
            },
          },
          {
            name: "tb_export_from_selfstudy",
            description:
              "从 dsh-selfstudy 反向导出：拉取错题本或组卷 exported Markdown → 轻量语法清洗（\\ce / \\dot / aligned / 公式编号）→ md_hard_lint → tb_build_deliverable 生成 Word/PDF。",
            parameters: {
              mode: { type: "string", enum: ["mistakes", "exam"], description: "mistakes=错题本；exam=组卷导出", required: true },
              subjectId: { type: "string", description: "学科 id（错题本必填；组卷缺省用 examId 作文件名）" },
              examId: { type: "string", description: "selfstudy 组卷 id（mode=exam 必填）" },
              which: { type: "string", enum: ["paper", "answer"], description: "组卷导出版本（默认 paper）" },
              chap: { type: "string", description: "错题本：按章节过滤" },
              errType: { type: "string", description: "错题本：按错误类型过滤" },
              q: { type: "string", description: "错题本：关键词过滤" },
              limit: { type: "integer", description: "错题本：条数上限（默认 50）" },
              offset: { type: "integer", description: "错题本：偏移" },
              out: { type: "string", description: "输出 Markdown 路径（缺省 <outputDir>/selfstudy/...）" },
              target: { type: "string", enum: ["docx", "pdf-from-docx", "pdf-xelatex", "all", "none"], description: "构建目标（默认 docx；none 仅清洗+lint）" },
              skipCom: { type: "boolean", description: "跳过 Word COM PDF 导出" },
              buildOutDir: { type: "string", description: "交付物输出目录" },
            },
            execute: (args, exec, progress) => {
              const cwd = typeof exec?.cwd === "string" ? exec.cwd : process.cwd();
              return runExportFromSelfstudy(service, args as any, progress, cwd);
            },
            render: (_args, result) => {
              if (!result.ok) return `[${result.errorCode}] ${result.message}`;
              return result.message;
            },
          },
        ]
      : []),
  ];
}

/** 注册工具（工具注入 scope）。异常只记日志，不让宿主起不来。 */
function mountTools(scope: any, service: TextbookPipelineService): void {
  try {
    const defs = buildToolDefinitions(service);
    registerTools(scope, "dsh-textbook-mineru: tools", defs);
    scope.logger?.info?.(`[dsh-textbook-mineru] 已注册 ${defs.length} 个工具`);
  } catch (error) {
    scope.logger?.warn?.(
      "[dsh-textbook-mineru] 工具注册失败：%s",
      error instanceof Error ? error.message : String(error),
    );
  }
}

/** 注册 /textbook 命令（命令注入 scope 单独提供，避免缺 commands 服务时连工具一起丢）。 */
function mountCommand(scope: any, service: TextbookPipelineService): void {
  try {
    const dispose = scope.commands.register({
      name: "textbook",
      description: "教材管线：help / books / toc / lint / extract / figs / build",
      input: { hint: "books | toc <bookId> [--chapter N] [--engine MODE] | lint <md> | extract <bookId> <start> <end> | figs <src> <outDir> | build <md> [target]" },
      async handler(invocation: any) {
        const cwd = typeof invocation?.cwd === "string" ? invocation.cwd : process.cwd();
        return handleTextbookCommand(service, invocation?.rawInput ?? "", cwd);
      },
    });
    scope.effect(() => () => {
      try {
        dispose?.();
      } catch {
        /* 已卸载 */
      }
    }, "dsh-textbook-mineru: /textbook");
    scope.logger?.info?.("[dsh-textbook-mineru] 已注册 /textbook 命令");
  } catch (error) {
    scope.logger?.warn?.(
      "[dsh-textbook-mineru] /textbook 注册失败：%s",
      error instanceof Error ? error.message : String(error),
    );
  }
}

export function apply(ctx: any, rawConfig?: Partial<TextbookPipelineConfig>): void {
  const config = resolveConfig(rawConfig);
  const service = new TextbookPipelineService(config);

  // 提供 ctx.textbookPipeline 服务（provide 自带 fiber effect，卸载自动清理）
  try {
    ctx.provide("textbookPipeline", service);
  } catch (error) {
    ctx.logger?.warn?.(
      "[dsh-textbook-mineru] service 提供失败：%s",
      error instanceof Error ? error.message : String(error),
    );
  }

  // 工具与命令分别声明所需服务：Cordis 4.1 下跨服务属性访问要求显式 inject。
  try {
    ctx.inject(["tools"], (scope: any) => mountTools(scope, service));
  } catch (error) {
    ctx.logger?.warn?.(
      "[dsh-textbook-mineru] tools 注入不可用：%s",
      error instanceof Error ? error.message : String(error),
    );
  }
  try {
    ctx.inject(["commands"], (scope: any) => mountCommand(scope, service));
  } catch (error) {
    ctx.logger?.warn?.(
      "[dsh-textbook-mineru] commands 注入不可用：%s",
      error instanceof Error ? error.message : String(error),
    );
  }

  // 配置自检（只记录，不阻断加载）
  const missing: string[] = [];
  for (const [key, value] of Object.entries({
    pythonExe: config.pythonExe,
    html2docxScript: config.html2docxScript,
    toolsDir: config.toolsDir,
    textbookDir: config.textbookDir,
    outputDir: config.outputDir,
  })) {
    if (!value || !existsSync(value)) missing.push(`${key}=${value || "(空)"}`);
  }
  if (missing.length > 0) {
    ctx.logger?.warn?.("[dsh-textbook-mineru] 以下配置路径不存在：%s", missing.join("; "));
  }
}

export { TextbookPipelineService } from "./service.js";
export { resolveConfig, DEFAULT_CONFIG } from "./config.js";
