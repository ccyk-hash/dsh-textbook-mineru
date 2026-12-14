/**
 * dsh-textbook-mineru 宿主入口（Cordis 插件）。
 *
 * Phase 3 交付范围（按 Gemini 裁定，避免与 Phase 4 的 selfstudy 重叠）：
 *  - 核心 4 个工具：tb_mineru_extract / tb_fig_postprocess / tb_md_lint / tb_build_deliverable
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
import { runFigPostprocess } from "./tools/fig-process.js";
import { runMdLint } from "./tools/md-lint.js";
import { runBuildDeliverable } from "./tools/build-deliverable.js";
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

/** 构造 4 个核心工具的定义（供注册与测试复用）。 */
export function buildToolDefinitions(service: TextbookPipelineService): ToolDefinitionOptions[] {
  return [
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
        return `MinerU 解析完成\n输出目录：${d.outDir}\nmarkdown：${d.markdown ?? "(无)"}\nmanifest：${d.manifest ? "已生成" : "(无)"}`;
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
        "对中继 Markdown 执行 10 条硬规则预检（YAML frontmatter、节头层级、图片路径可达、公式不能跨行、$ 配对等），返回 ERROR/WARN 明细。",
      parameters: {
        path: { type: "string", description: "Markdown 文件或目录路径（相对路径按当前工作目录解析）", required: true },
        figsDir: { type: "string", description: "图片目录（可选；默认由 linter 推断）" },
      },
      execute: (args, exec, progress) => {
        const cwd = typeof exec?.cwd === "string" ? exec.cwd : process.cwd();
        return runMdLint(service, args as any, progress, cwd);
      },
      render: (_args, result) => {
        if (!result.ok) return `[${result.errorCode}] ${result.message}`;
        const rep = (result.data as any)?.report ?? {};
        return `Lint 通过：ERROR 0，WARN ${rep.warnings ?? 0}${Array.isArray(rep.warningsDetail) && rep.warningsDetail.length ? `\n${rep.warningsDetail.slice(0, 10).join("\n")}` : ""}`;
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

/** 注册 4 个核心工具（工具注入 scope）。异常只记日志，不让宿主起不来。 */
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
      description: "教材管线：help / books / lint / extract / figs / build",
      input: { hint: "books | lint <md> | extract <bookId> <start> <end> | figs <src> <outDir> | build <md> [target]" },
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
