/**
 * tb_render_preview / document_render —— 将 PDF/DOC/DOCX 预览页持久化落盘到
 * <outDir>/_build/render/p{page:03d}_dpi{dpi}.png，避免临时文件锁与错误图标。
 */
import { existsSync } from "node:fs";
import { resolve } from "node:path";
import type { TextbookPipelineService } from "../service.js";
import { PipelineError } from "../service.js";
import { fail, inferErrorCode, ok, type ProgressSink, type ToolResult } from "../adapters/tools-compat.js";

export interface RenderPreviewArgs {
  /** 主参数：输入文件 .pdf/.docx/.doc */
  filePath?: string;
  /** 兼容旧调用：path 可替代 filePath */
  path?: string;
  /** 输出根目录；缺省为输入文件父目录 */
  outDir?: string;
  /** 1-based 页码数组（如 [1,3,5]）或范围字符串（如 "1,3-5"）；空/未传=全部 */
  pages?: number[] | string;
  /** 默认 150，范围 [72,600] */
  dpi?: number;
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

export async function runRenderPreview(
  service: TextbookPipelineService,
  args: RenderPreviewArgs,
  progress: ProgressSink,
  cwd: string,
): Promise<ToolResult> {
  const rawPath = typeof args?.filePath === "string" && args.filePath.trim()
    ? args.filePath
    : (typeof args?.path === "string" && args.path.trim() ? args.path : "");
  if (!rawPath) return fail("INVALID_ARGS", "缺少 filePath（兼容别名 path）");

  const target = resolve(cwd, rawPath);
  if (!existsSync(target)) return fail("E_FILE_NOT_FOUND", `找不到输入文件：${target}`);

  const pyArgs: string[] = [target];
  if (typeof args.outDir === "string" && args.outDir.trim()) {
    pyArgs.push("--out-dir", resolve(cwd, args.outDir));
  }
  if (args.pages !== undefined && args.pages !== null) {
    const pageSpec = Array.isArray(args.pages)
      ? args.pages.map((item) => String(item)).join(",")
      : String(args.pages);
    if (pageSpec.trim().length > 0) pyArgs.push("--pages", pageSpec);
  }
  if (args.dpi !== undefined) pyArgs.push("--dpi", String(args.dpi));

  progress({ tool: "tb_render_preview", phase: "start", message: `渲染预览 ${target}` });
  try {
    const { json } = await service.runPython("textbook_mineru/doc_render.py", pyArgs, {
      timeoutMs: 10 * 60 * 1000,
      cwd,
    });
    const report = json && typeof json === "object" && !Array.isArray(json)
      ? (json as Record<string, any>)
      : null;
    if (!report || report.ok !== true || !Array.isArray(report.renderedFiles)) {
      return fail("E_RENDER_FAILED", "渲染脚本未返回有效的 renderedFiles 结果", report);
    }
    progress({
      tool: "tb_render_preview",
      phase: "done",
      message: `已渲染 ${report.renderedFiles.length} 页 → ${String(report.renderDir ?? report.outDir ?? "")}`,
    });
    return ok(
      report,
      `预览渲染完成：${report.renderedFiles.length} 页 → ${String(report.renderDir ?? report.outDir ?? "")}`,
    );
  } catch (error) {
    if (error instanceof PipelineError) {
      const detail = error.detail as Record<string, unknown> | undefined;
      const stdout = typeof detail?.stdout === "string" ? detail.stdout : "";
      const report = parseReport(stdout);
      if (report && typeof report.code === "string") {
        return fail(report.code, String(report.message ?? error.message), report);
      }
      return fail(inferErrorCode(error.code, detail), error.message, detail ?? null);
    }
    return fail("E_RENDER_FAILED", error instanceof Error ? error.message : String(error), null);
  }
}
