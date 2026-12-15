/**
 * tb_docx_audit —— 对既有 DOCX 做 OMML 空基座、缺字占位符、字面量波浪线下标审计。
 *
 * 参数：
 *  - docxPath: DOCX 路径（相对路径按当前工作目录解析）
 */
import { existsSync } from "node:fs";
import { resolve } from "node:path";
import type { TextbookPipelineService } from "../service.js";
import { PipelineError } from "../service.js";
import { fail, inferErrorCode, ok, type ProgressSink, type ToolResult } from "../adapters/tools-compat.js";

export interface DocxAuditArgs {
  docxPath: string;
}

export const DOCX_AUDIT_METRIC_KEYS = [
  "sSup_empty_base",
  "sSub_empty_base",
  "sSubSup_empty_base",
  "missing_glyph_box",
  "literal_tilde_sub",
] as const;

function parseAuditOutput(stdout: string): Record<string, any> | null {
  const text = stdout.trim();
  if (!text) return null;
  const candidates = [text, text.split(/\r?\n/).filter(Boolean).pop() ?? ""];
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

function failedMetrics(report: Record<string, any> | null): string[] {
  if (!report) return [];
  return DOCX_AUDIT_METRIC_KEYS
    .filter((key) => typeof report[key] === "number" && report[key] > 0)
    .map((key) => `${key}=${report[key]}`);
}

export async function runDocxAudit(
  service: TextbookPipelineService,
  args: DocxAuditArgs,
  progress: ProgressSink,
  cwd: string,
): Promise<ToolResult> {
  if (!args.docxPath) return fail("INVALID_ARGS", "缺少 docxPath");
  const target = resolve(cwd, args.docxPath);
  if (!existsSync(target)) return fail("INPUT_NOT_FOUND", `找不到输入：${target}`);

  progress({ tool: "tb_docx_audit", phase: "start", message: `审计 ${target}` });

  try {
    const { json } = await service.runPython("textbook_mineru/docx_audit.py", [target], {
      timeoutMs: 2 * 60 * 1000,
    });
    const report = json && typeof json === "object" && !Array.isArray(json)
      ? json as Record<string, any>
      : null;
    if (!report || typeof report.sSup_empty_base !== "number") {
      return fail("DOCX_AUDIT_ERROR", "DOCX 审计未返回有效的 JSON 计数", report);
    }
    return ok({ path: target, ...report }, "DOCX 审计通过：未发现 OMML 空基座、缺字占位符或字面量波浪线下标残留");
  } catch (error) {
    if (error instanceof PipelineError) {
      // 计数 > 0 时 Python 退出码为 1，但 stdout 仍含完整 JSON 报告。
      const detail = error.detail as Record<string, unknown> | undefined;
      const stdout = typeof detail?.stdout === "string" ? detail.stdout : "";
      const report = parseAuditOutput(stdout);
      if (report && typeof report.sSup_empty_base === "number") {
        const bad = failedMetrics(report);
        return fail(
          "DOCX_AUDIT_FAILED",
          `DOCX 审计未通过：${bad.join("，")}`,
          { path: target, ...report },
        );
      }
      return fail(
        inferErrorCode(error.code, detail),
        error.message,
        detail ?? null,
      );
    }
    return fail("DOCX_AUDIT_FAILED", error instanceof Error ? error.message : String(error), null);
  }
}
