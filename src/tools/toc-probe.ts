/**
 * tb_probe_toc —— 在调用 MinerU 之前探查教材目录与印刷页/PDF 页码范围。
 *
 * 只调度本地 textbook_mineru/toc_probe.py；不调用 MinerU，也不触发任何付费 API。
 */
import { join, resolve } from "node:path";
import type { TextbookPipelineService } from "../service.js";
import { PipelineError } from "../service.js";
import { fail, ok, type ProgressSink, type ToolResult } from "../adapters/tools-compat.js";

export type TocProbeEngine = "auto" | "bookmark" | "text" | "rapidocr";

export interface TocProbeArgs {
  /** 教材注册表 id；与 pdfPath 至少提供一个；同传时 pdfPath 为文件源 */
  bookId?: string;
  /** PDF 路径；与 bookId 至少提供一个；相对路径按 cwd 解析 */
  pdfPath?: string;
  chapter?: string;
  engine?: TocProbeEngine;
  maxFrontPages?: number;
  dpi?: number;
  verifyOffset?: boolean;
  force?: boolean;
}

type ProbeReport = Record<string, any>;

const PROBE_ENGINES = new Set<TocProbeEngine>(["auto", "bookmark", "text", "rapidocr"]);
const TOOL = "tb_probe_toc";
const PROBE_TIMEOUT_MS = 3 * 60 * 1000;
const OCR_INSTALL_MIRROR = "https://mirrors.cloud.tencent.com/pypi/simple";

function isRecord(value: unknown): value is Record<string, any> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function entriesCount(report: Record<string, any> | undefined): number {
  return report && Array.isArray(report.entries) ? report.entries.length : 0;
}

/** 工具 render 与 /textbook toc 共用的结果文本。 */
export function formatTocProbeResult(result: ToolResult): string {
  if (!result.ok) {
    const lines = [`[${result.errorCode ?? "ERROR"}] ${result.message}`];
    if (result.errorCode === "TOC_NOT_FOUND") {
      lines.push("建议使用 tb_render_preview 查看前部目录页");
    }
    return lines.join("\n");
  }
  const d = isRecord(result.data) ? result.data : {};
  const pages = Array.isArray(d.tocPagesPdf) && d.tocPagesPdf.length > 0
    ? d.tocPagesPdf.join(", ")
    : "(无)";
  const lines = [
    "目录探查完成",
    `来源：${d.method ?? "unknown"}（缓存命中：${d.cacheHit ? "是" : "否"}）`,
    `偏移：${d.pdfPageOffset ?? "未知"}`,
    `目录页：${pages}`,
    `条目：${entriesCount(d)} 条`,
  ];
  if (isRecord(d.chapterRange)) {
    const r = d.chapterRange;
    lines.push(
      `章节 ${r.chapter}：print ${r.startPrint ?? "?"}-${r.endPrint ?? "?"} / pdf ${r.startPdf ?? "?"}-${r.endPdf ?? "?"}`,
    );
  }
  if (Array.isArray(d.warnings) && d.warnings.length > 0) {
    lines.push("告警：");
    for (const warning of d.warnings.slice(0, 5)) lines.push(`- ${String(warning)}`);
    if (d.warnings.length > 5) lines.push(`- …其余 ${d.warnings.length - 5} 条`);
  }
  return lines.join("\n");
}

function parseReport(stdout: unknown): ProbeReport | undefined {
  if (typeof stdout !== "string" || !stdout.trim()) return undefined;
  try {
    const parsed: unknown = JSON.parse(stdout.trim());
    return isRecord(parsed) ? parsed : undefined;
  } catch {
    return undefined;
  }
}

function reportFromDetail(detail: unknown): ProbeReport | undefined {
  if (!isRecord(detail)) return undefined;
  if (isRecord(detail.json)) return detail.json;
  return parseReport(detail.stdout);
}

export async function runTocProbe(
  service: TextbookPipelineService,
  args: TocProbeArgs,
  progress: ProgressSink,
  cwd: string,
): Promise<ToolResult> {
  const invalid = (message: string): ToolResult => {
    progress({ tool: TOOL, phase: "fail", message: `[INVALID_ARGS] ${message}` });
    return fail("INVALID_ARGS", message);
  };

  const bookId = typeof args.bookId === "string" && args.bookId.trim() ? args.bookId.trim() : undefined;
  const rawPdf = typeof args.pdfPath === "string" && args.pdfPath.trim() ? args.pdfPath.trim() : undefined;
  if (!bookId && !rawPdf) return invalid("bookId 与 pdfPath 至少提供一个");

  let engine: TocProbeEngine | undefined;
  if (args.engine !== undefined) {
    const normalized = typeof args.engine === "string" ? args.engine.trim().toLowerCase() : "";
    if (!PROBE_ENGINES.has(normalized as TocProbeEngine)) {
      return invalid("engine 仅支持 auto、bookmark、text、rapidocr");
    }
    engine = normalized as TocProbeEngine;
  }
  if (args.maxFrontPages !== undefined
    && (!Number.isInteger(args.maxFrontPages) || args.maxFrontPages < 1 || args.maxFrontPages > 200)) {
    return invalid("maxFrontPages 必须为 1–200 的整数");
  }
  if (args.dpi !== undefined
    && (!Number.isInteger(args.dpi) || args.dpi < 100 || args.dpi > 300)) {
    return invalid("dpi 必须为 100–300 的整数");
  }

  const pdfPath = rawPdf ? resolve(cwd, rawPdf) : undefined;
  const target = bookId && rawPdf ? `${bookId} (${rawPdf})` : (bookId ?? rawPdf)!;
  const pyArgs: string[] = [];
  if (bookId) pyArgs.push("--book-id", bookId);
  if (pdfPath) pyArgs.push("--pdf", pdfPath);
  if (engine) pyArgs.push("--engine", engine);
  if (args.maxFrontPages !== undefined) pyArgs.push("--max-front-pages", String(args.maxFrontPages));
  if (args.dpi !== undefined) pyArgs.push("--dpi", String(args.dpi));
  if (args.verifyOffset === true) pyArgs.push("--verify-offset");
  if (args.chapter !== undefined) pyArgs.push("--chapter", String(args.chapter));
  if (args.force === true) pyArgs.push("--force");
  if (service.config.textbookDir) pyArgs.push("--textbook-dir", service.config.textbookDir);
  const cacheDir = resolve(cwd, service.config.tocCacheDir ?? join(service.config.outputDir, "toc"));
  pyArgs.push("--cache-dir", cacheDir, "--json");

  progress({ tool: TOOL, phase: "start", message: `探查目录：${target}` });

  const failed = (code: string, message: string, data: unknown): ToolResult => {
    progress({ tool: TOOL, phase: "fail", message: `[${code}] ${message}` });
    return fail(code, message, data);
  };

  try {
    const { result, json } = await service.runPython("textbook_mineru/toc_probe.py", pyArgs, {
      timeoutMs: PROBE_TIMEOUT_MS,
      jsonl: false,
    });
    const report = isRecord(json) ? json : undefined;
    if (result.code !== 0 || !report || report.ok !== true) {
      return failed("TOC_PROBE_FAILED", "目录探查脚本未返回成功的有效 JSON 结果", report ?? null);
    }
    const count = entriesCount(report);
    progress({
      tool: TOOL,
      phase: "done",
      message: `${report.method} · ${count} 条 · offset=${report.pdfPageOffset}`,
    });
    const message = `目录探查完成（${report.method}${report.cacheHit ? "，命中缓存" : ""}）：${count} 条，offset=${report.pdfPageOffset ?? "未知"}。`;
    return ok(report, message);
  } catch (error) {
    if (error instanceof PipelineError) {
      const detail = isRecord(error.detail) ? error.detail : undefined;
      const report = reportFromDetail(error.detail);
      const code = typeof report?.code === "string" && report.code ? report.code : error.code;
      if (code === "TOC_OCR_UNAVAILABLE") {
        const message = `未安装轻量本地 OCR 依赖（rapidocr_onnxruntime / rapidocr），无法探查扫描版目录。请运行：${service.config.pythonExe} -m pip install -i ${OCR_INSTALL_MIRROR} rapidocr_onnxruntime onnxruntime`;
        return failed(code, message, report ?? { pythonExe: service.config.pythonExe, detail });
      }
      const exitCode = detail?.returncode;
      if (exitCode === 1 && report) {
        const count = entriesCount(report);
        if (report.code === "CHAPTER_NOT_FOUND") {
          return failed("CHAPTER_NOT_FOUND", `未找到章节「${args.chapter}」`, report);
        }
        if (report.status === "partial") {
          return failed("TOC_PARTIAL", `目录探查仅部分完成（method=${report.method}，${count} 条）`, report);
        }
        return failed("TOC_NOT_FOUND", `未找到有效目录（method=${report.method}）`, report);
      }
      const message = typeof report?.message === "string" && report.message ? report.message : error.message;
      return failed(code, message, report ?? detail ?? null);
    }
    const message = error instanceof Error ? error.message : String(error);
    return failed("TOC_PROBE_FAILED", message, null);
  }
}
