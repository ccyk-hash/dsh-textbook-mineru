/**
 * tb_archive_unreferenced_figs —— 归档 figsDir 中未被任何来源 Markdown 引用的图片。
 *
 * 参数：
 *  - mdPath: string | string[] —— 来源 Markdown 文件、目录或 glob（相对路径按当前工作目录解析）
 *  - figsDir: 图片总目录（必须显式给出；归档只从该目录搬出文件）
 *  - archiveDir?: 归档目录（缺省 <figsDir>/../_work/figs-unref）
 */
import { existsSync } from "node:fs";
import { resolve } from "node:path";
import type { TextbookPipelineService } from "../service.js";
import { PipelineError } from "../service.js";
import { fail, inferErrorCode, ok, type ProgressSink, type ToolResult } from "../adapters/tools-compat.js";

export interface FigAuditArgs {
  mdPath: string | string[];
  figsDir: string;
  archiveDir?: string;
}

function parseAuditOutput(stdout: string): Record<string, any> | null {
  const text = stdout.trim();
  if (!text) return null;
  const candidates = [text, text.slice(text.lastIndexOf("{"), text.lastIndexOf("}") + 1)];
  for (const candidate of candidates) {
    try {
      const parsed = JSON.parse(candidate);
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        return parsed as Record<string, any>;
      }
    } catch {
      /* 尝试下一个候选 */
    }
  }
  return null;
}

function blockedMessage(report: Record<string, any>): string {
  const missing = Array.isArray(report.missing) ? report.missing.length : 0;
  const external = Array.isArray(report.externalRefs) ? report.externalRefs.length : 0;
  return `检测到 ${missing} 个缺失图片引用、${external} 个图目录外引用，归档已中止（未移动任何图片）`;
}

export async function runFigAudit(
  service: TextbookPipelineService,
  args: FigAuditArgs,
  progress: ProgressSink,
  cwd: string,
): Promise<ToolResult> {
  const rawInputs = Array.isArray(args.mdPath)
    ? args.mdPath.filter((item) => typeof item === "string" && item.trim().length > 0)
    : (typeof args.mdPath === "string" && args.mdPath.trim().length > 0 ? [args.mdPath] : []);
  if (rawInputs.length === 0) return fail("INVALID_ARGS", "缺少 mdPath");
  if (typeof args.figsDir !== "string" || !args.figsDir.trim()) {
    return fail("INVALID_ARGS", "缺少 figsDir（归档必须显式指定唯一的图片总目录）");
  }

  const targets = rawInputs.map((item) => resolve(cwd, item));
  const figsDir = resolve(cwd, args.figsDir);
  const archiveDir = args.archiveDir ? resolve(cwd, args.archiveDir) : undefined;
  const isPattern = (value: string) => /[*?[\]{}]/.test(value);
  const missingTarget = targets.find((target) => !isPattern(target) && !existsSync(target));
  if (missingTarget) return fail("INPUT_NOT_FOUND", `找不到 Markdown 输入：${missingTarget}`);
  if (!existsSync(figsDir)) return fail("INPUT_NOT_FOUND", `找不到图片目录：${figsDir}`);

  const pyArgs: string[] = [...targets, "--figs-dir", figsDir, "--json"];
  if (archiveDir) pyArgs.push("--archive-dir", archiveDir);
  progress({
    tool: "tb_archive_unreferenced_figs",
    phase: "start",
    message: `扫描 ${targets.length} 个 Markdown 来源并核对 ${figsDir}`,
  });

  try {
    const { json } = await service.runPython("textbook_mineru/fig_audit.py", pyArgs, {
      timeoutMs: 2 * 60 * 1000,
    });
    const report = json && typeof json === "object" && !Array.isArray(json)
      ? (json as Record<string, any>)
      : null;
    if (!report || typeof report.ok !== "boolean" || typeof report.archiveDir !== "string") {
      return fail("FIGURE_AUDIT_ERROR", "图片归档脚本未返回有效 JSON 结果", report);
    }
    if (!report.ok) {
      const code = typeof report.error === "string"
        ? report.error
        : "ARCHIVE_BLOCKED";
      const message = report.error
        ? String(report.message ?? "图片归档配置错误")
        : blockedMessage(report);
      return fail(code, message, report);
    }
    const moved = Array.isArray(report.moved) ? report.moved.length : 0;
    const skipped = Array.isArray(report.skippedDuplicates) ? report.skippedDuplicates.length : 0;
    progress({
      tool: "tb_archive_unreferenced_figs",
      phase: "done",
      message: `归档完成：移动 ${moved} 张，重复跳过 ${skipped} 张`,
    });
    return ok(report, `未引用图片归档完成：移动 ${moved} 张，重复副本 ${skipped} 张，归档目录 ${report.archiveDir}`);
  } catch (error) {
    if (error instanceof PipelineError) {
      // 有缺失/外部引用时 Python 退出 1，但 stdout 仍完整返回归档报告。
      const detail = error.detail as Record<string, unknown> | undefined;
      const stdout = typeof detail?.stdout === "string" ? detail.stdout : "";
      const report = parseAuditOutput(stdout);
      if (report && typeof report.error === "string") {
        return fail(report.error, String(report.message ?? error.message), report);
      }
      if (report && typeof report.ok === "boolean" && typeof report.archiveDir === "string") {
        return fail("ARCHIVE_BLOCKED", blockedMessage(report), report);
      }
      return fail(inferErrorCode(error.code, detail), error.message, detail ?? null);
    }
    return fail("FIGURE_AUDIT_FAILED", error instanceof Error ? error.message : String(error), null);
  }
}
