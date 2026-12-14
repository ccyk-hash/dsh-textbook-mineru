/**
 * tb_build_deliverable —— 调用 python/deliverable_pipeline.py 生成 DOCX / PDF。
 *
 * 参数：
 *  - md: 中继 Markdown 路径
 *  - target?: docx | pdf-from-docx | pdf-xelatex | all（默认 docx）
 *  - outDir?: 输出目录（默认配置 outputDir）
 *  - skipCom?: 跳过 Word COM（沙箱/无 Word 环境建议 true；默认 false）
 *  - isCollection?: 合集模式（省略时按 frontmatter is_collection 判断）
 *  - imgMaxWidth?: 宽图最大宽度（英寸/文档单位，透传）
 */
import { existsSync } from "node:fs";
import { resolve } from "node:path";
import type { TextbookPipelineService } from "../service.js";
import { PipelineError } from "../service.js";
import { fail, inferErrorCode, ok, type ProgressSink, type ToolResult } from "../adapters/tools-compat.js";

export interface BuildDeliverableArgs {
  md: string;
  target?: "docx" | "pdf-from-docx" | "pdf-xelatex" | "all";
  outDir?: string;
  skipCom?: boolean;
  isCollection?: boolean;
  imgMaxWidth?: number;
}

const VALID_TARGETS = new Set(["docx", "pdf-from-docx", "pdf-xelatex", "all"]);

export async function runBuildDeliverable(
  service: TextbookPipelineService,
  args: BuildDeliverableArgs,
  progress: ProgressSink,
  cwd: string,
): Promise<ToolResult> {
  if (!args.md) return fail("INVALID_ARGS", "缺少 md");
  const md = resolve(cwd, args.md);
  if (!existsSync(md)) return fail("INPUT_NOT_FOUND", `找不到 Markdown：${md}`);
  const target = args.target ?? "docx";
  if (!VALID_TARGETS.has(target)) {
    return fail("INVALID_ARGS", `不支持的 target：${target}（可选 docx / pdf-from-docx / pdf-xelatex / all）`);
  }
  const outDir = args.outDir ? resolve(cwd, args.outDir) : resolve(service.config.outputDir);

  const pyArgs: string[] = [md, "--out-dir", outDir, "--target", target];
  if (args.skipCom === true) pyArgs.push("--skip-com");
  if (args.isCollection === true) pyArgs.push("--is-collection");
  if (args.isCollection === false) pyArgs.push("--no-collection");
  if (typeof args.imgMaxWidth === "number") pyArgs.push("--img-max-width", String(args.imgMaxWidth));

  // 把插件配置中的路径写入临时配置，确保 pipeline 调用与插件配置一致
  const configPath = await writeRuntimeConfig(service, outDir);
  if (configPath) pyArgs.push("--config", configPath);

  progress({ tool: "tb_build_deliverable", phase: "start", message: `构建 ${md} → ${target}` });

  try {
    const { result, json } = await service.runPython("deliverable_pipeline.py", pyArgs, {
      timeoutMs: 30 * 60 * 1000,
      onProgress: (event) => {
        progress({ tool: "tb_build_deliverable", phase: String(event.phase ?? "progress"), message: event.message });
      },
    });

    // 提取摘要 JSON（脚本以 "JSON {...}" 行输出）
    let summary = json && typeof json === "object" ? (json as Record<string, any>) : null;
    if (!summary) {
      for (const line of result.stdout.split(/\r?\n/).reverse()) {
        if (!line.startsWith("JSON ")) continue;
        try {
          summary = JSON.parse(line.slice(5));
          break;
        } catch {
          /* continue */
        }
      }
    }

    if (!summary) {
      return fail("PIPELINE_NO_REPORT", "deliverable_pipeline 未输出结构化结果", {
        returncode: result.code,
        stdoutTail: result.stdout.slice(-2000),
        stderrTail: result.stderr.slice(-2000),
      });
    }

    const okFlag = summary.ok === true;
    const firstReport = Array.isArray(summary.reports) && summary.reports.length > 0 ? summary.reports[0] : null;
    const data = {
      md,
      outDir,
      target,
      summary,
      docx: firstReport && typeof firstReport.docx === "string" ? firstReport.docx : null,
      pdf: firstReport && typeof firstReport.pdf === "string" ? firstReport.pdf : null,
      html: firstReport && typeof firstReport.html === "string" ? firstReport.html : null,
      buildDir: firstReport && typeof firstReport.buildDir === "string" ? firstReport.buildDir : (firstReport && typeof firstReport.tex === "string" ? resolve(firstReport.tex, "../../") : null),
      reports: summary.reports,
    };

    if (!okFlag) {
      const errors: string[] = [];
      for (const rep of summary.reports ?? []) {
        for (const e of rep?.errors ?? []) errors.push(String(e));
      }
      return fail("BUILD_FAILED", errors.length > 0 ? errors.join("; ") : "构建未通过验收", data);
    }

    progress({ tool: "tb_build_deliverable", phase: "done", message: `构建完成：${target}` });
    return ok(data, `交付物已生成（${target}）`);
  } catch (error) {
    if (error instanceof PipelineError) {
      // 退出码 1：stdout 里仍有 "JSON {...}" 摘要 + 完整 details
      const detail = error.detail as Record<string, unknown> | undefined;
      const stdout = typeof detail?.stdout === "string" ? detail.stdout : "";
      let summary: Record<string, any> | null = null;
      for (const line of stdout.split(/\r?\n/).reverse()) {
        if (!line.startsWith("JSON ")) continue;
        try {
          summary = JSON.parse(line.slice(5));
          break;
        } catch {
          /* continue */
        }
      }
      const errors: string[] = [];
      for (const rep of summary?.reports ?? []) {
        for (const e of rep?.errors ?? []) errors.push(String(e));
      }
      return fail(
        error.code === "EXIT_1" ? "BUILD_FAILED" : inferErrorCode(error.code, detail),
        errors.length > 0 ? errors.join("; ") : error.message,
        summary ?? detail ?? null,
      );
    }
    return fail("BUILD_FAILED", error instanceof Error ? error.message : String(error), null);
  }
}

/** 写入聚合后的 pipeline 配置到输出目录的 _build 下，供 deliverable_pipeline.py 读取。 */
async function writeRuntimeConfig(service: TextbookPipelineService, outDir: string): Promise<string | null> {
  try {
    const { mkdirSync, writeFileSync } = await import("node:fs");
    const { join } = await import("node:path");
    const dir = join(outDir, ".textbook-runtime");
    mkdirSync(dir, { recursive: true });
    const path = join(dir, "pipeline.config.json");
    const cfg = {
      pythonExe: service.config.pythonExe,
      html2docxScript: service.config.html2docxScript,
      toolsDir: service.config.toolsDir,
      xelatexExe: service.config.xelatexExe,
      keepBuildHtml: service.config.keepBuildHtml,
      buildHtmlDir: service.config.buildHtmlDir,
    };
    writeFileSync(path, JSON.stringify(cfg, null, 2), "utf-8");
    return path;
  } catch {
    return null;
  }
}
