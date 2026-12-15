/**
 * tb_merge_chapters —— 合并有序教材分片 Markdown。
 *
 * 默认严格校验章节编号连续性，冲突时阻断且不产生半成品输出；
 * 仅显式传 renumber: true 才按父级作用域顺延重写编号。
 */
import { resolve } from "node:path";
import type { TextbookPipelineService } from "../service.js";
import { PipelineError } from "../service.js";
import { fail, inferErrorCode, ok, type ProgressSink, type ToolResult } from "../adapters/tools-compat.js";

export interface MergeChaptersArgs {
  inputs: string[];
  outputPath: string;
  renumber?: boolean;
}

function parseReport(stdout: string): Record<string, any> | null {
  const text = stdout.trim();
  if (!text) return null;
  const lines = text.split(/\r?\n/).filter((line) => line.trim().length > 0);
  const candidates = [text, lines[lines.length - 1] ?? ""];
  for (const candidate of candidates) {
    try {
      const parsed = JSON.parse(candidate);
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        return parsed as Record<string, any>;
      }
    } catch {
      /* try next candidate */
    }
  }
  return null;
}

export async function runMergeChapters(
  service: TextbookPipelineService,
  args: MergeChaptersArgs,
  progress: ProgressSink,
  cwd: string,
): Promise<ToolResult> {
  if (!Array.isArray(args.inputs) || args.inputs.length === 0) {
    return fail("INVALID_ARGS", "inputs 必须是非空的 Markdown 路径数组");
  }
  if (args.inputs.some((item) => typeof item !== "string" || !item.trim())) {
    return fail("INVALID_ARGS", "inputs 中存在空路径或非字符串项");
  }
  if (typeof args.outputPath !== "string" || !args.outputPath.trim()) {
    return fail("INVALID_ARGS", "缺少 outputPath");
  }

  const inputs = args.inputs.map((item) => resolve(cwd, item));
  const outputPath = resolve(cwd, args.outputPath);
  const pyArgs: string[] = ["--json"];
  if (args.renumber === true) pyArgs.push("--renumber");
  pyArgs.push(...inputs, "-o", outputPath);

  progress({
    tool: "tb_merge_chapters",
    phase: "start",
    message: `合并 ${inputs.length} 个分片${args.renumber === true ? "（显式重编号）" : "（严格校验）"}`,
  });

  try {
    const { json } = await service.runPython("textbook_mineru/merge_chapters.py", pyArgs, {
      timeoutMs: 5 * 60 * 1000,
      cwd,
    });
    const report = json && typeof json === "object" && !Array.isArray(json)
      ? (json as Record<string, any>)
      : null;
    if (!report || report.ok !== true || typeof report.outputPath !== "string") {
      return fail("E_MERGE_FAILED", "章节合并脚本未返回有效的成功报告", report);
    }
    progress({
      tool: "tb_merge_chapters",
      phase: "done",
      message: `合并完成：${report.mergedFiles} 个分片 → ${report.outputPath}`,
    });
    return ok(
      report,
      `章节合并完成：${report.mergedFiles} 个分片 → ${report.outputPath}；剥离本批覆盖 note ${report.strippedNoteBlocks} 个，重编号 ${(report.renumbered ?? []).length} 处`,
    );
  } catch (error) {
    if (error instanceof PipelineError) {
      const detail = error.detail as Record<string, unknown> | undefined;
      const stdout = typeof detail?.stdout === "string" ? detail.stdout : "";
      const report = parseReport(stdout);
      if (report) {
        const code = typeof report.code === "string" ? report.code : error.code;
        return fail(code, String(report.message ?? error.message), report);
      }
      return fail(inferErrorCode(error.code, detail), error.message, detail ?? null);
    }
    return fail("E_MERGE_FAILED", error instanceof Error ? error.message : String(error), null);
  }
}
