/**
 * tb_mineru_extract —— 调用 python/mineru_runner.py 做教材切片解析。
 *
 * 参数：
 *  - bookId: 教材 id（config/books.default.json 的 key）
 *  - startPrint / endPrint: 印刷页码（闭区间）
 *  - outDir: 输出目录（缺省 outputDir/mineru/<bookId>_<start>_<end>）
 *  - nextSectionTitle?: 节界标题（可选）
 *  - verifyCrops?: 是否生成高危公式回核切片（默认 true）
 *  - maxPages?: 单次切片最大页数（默认 50）
 */
import { existsSync, readFileSync } from "node:fs";
import { join, resolve } from "node:path";
import type { TextbookPipelineService } from "../service.js";
import { PipelineError } from "../service.js";
import { fail, inferErrorCode, ok, type ProgressSink, type ToolResult } from "../adapters/tools-compat.js";

export interface MineruExtractArgs {
  bookId: string;
  startPrint: number;
  endPrint: number;
  outDir?: string;
  nextSectionTitle?: string;
  verifyCrops?: boolean;
  maxPages?: number;
}

export async function runMineruExtract(
  service: TextbookPipelineService,
  args: MineruExtractArgs,
  progress: ProgressSink,
): Promise<ToolResult> {
  if (!args.bookId) return fail("INVALID_ARGS", "缺少 bookId");
  if (!Number.isInteger(args.startPrint) || !Number.isInteger(args.endPrint)) {
    return fail("INVALID_ARGS", "startPrint / endPrint 必须为整数");
  }
  if (args.startPrint > args.endPrint) {
    return fail("BAD_RANGE", `startPrint(${args.startPrint}) 大于 endPrint(${args.endPrint})`);
  }

  // 校验教材注册表 & 输出目录
  const outDir = args.outDir
    ? resolve(args.outDir)
    : resolve(service.config.outputDir, "mineru", `${args.bookId}_${args.startPrint}_${args.endPrint}`);

  const pyArgs: string[] = [
    "--book-id", args.bookId,
    "--start-print", String(args.startPrint),
    "--end-print", String(args.endPrint),
    "--out-dir", outDir,
    "--textbook-dir", service.config.textbookDir,
  ];
  if (service.config.mineruExe) pyArgs.push("--mineru", service.config.mineruExe);
  if (service.config.mineruHome) pyArgs.push("--mineru-home", service.config.mineruHome);
  if (service.config.mineruTier) pyArgs.push("--tier", service.config.mineruTier);
  if (args.nextSectionTitle) pyArgs.push("--next-section-title", args.nextSectionTitle);
  if (args.verifyCrops === false) pyArgs.push("--no-verify-crops");
  if (Number.isInteger(args.maxPages) && args.maxPages! > 0) {
    pyArgs.push("--max-pages", String(args.maxPages));
  }

  progress({ tool: "tb_mineru_extract", phase: "start", message: `解析 ${args.bookId} p${args.startPrint}-${args.endPrint}` });

  try {
    const { events } = await service.runPython("mineru_runner.py", pyArgs, {
      timeoutMs: 20 * 60 * 1000,
      jsonl: true,
      onProgress: (event) => {
        progress({
          tool: "tb_mineru_extract",
          phase: String(event.phase ?? "progress"),
          message: event.message,
          raw: event.raw,
        });
      },
    });

    const doneEvent = [...events].reverse().find((e) => e && typeof e === "object" && (e as any).event === "done") as Record<string, any> | undefined;
    const manifestPath = join(outDir, "manifest.json");
    const manifest = existsSync(manifestPath) ? readJsonSafe(manifestPath) : undefined;
    const mdPath = existsSync(join(outDir, "markdown.md")) ? join(outDir, "markdown.md") : null;

    // 若脚本输出 done 前没有任何内容，但已生成 markdown.md，也视为成功
    if (!doneEvent && !mdPath) {
      return fail("MINERU_NO_OUTPUT", "MinerU 未产出 markdown.md", { outDir, events });
    }

    progress({ tool: "tb_mineru_extract", phase: "done", message: `输出目录 ${outDir}` });

    const manifestRecord = manifest && typeof manifest === "object" && !Array.isArray(manifest)
      ? manifest as Record<string, any>
      : undefined;
    const detectedNextChapter = manifestRecord?.detectedNextChapter ?? null;
    const warnings: string[] = [];
    if (detectedNextChapter && typeof detectedNextChapter === "object") {
      const boundary = detectedNextChapter as Record<string, any>;
      const locations: string[] = [];
      if (typeof boundary.line === "number" && Number.isFinite(boundary.line)) {
        locations.push(`markdown 第 ${boundary.line} 行`);
      }
      if (typeof boundary.pdfPage === "number" && Number.isFinite(boundary.pdfPage)) {
        locations.push(`原 PDF 第 ${boundary.pdfPage} 页`);
      }
      const where = locations.length > 0 ? `（${locations.join(" / ")}）` : "";
      warnings.push(
        `检测到下一章边界标题「${String(boundary.title ?? "")}」${where}，写作时请在此标题前截断。`,
      );
    }

    return ok(
      {
        outDir,
        markdown: mdPath,
        middleJson: join(outDir, "middle.json"),
        contentListJson: join(outDir, "content_list.json"),
        manifest,
        detectedNextChapter,
        warnings,
        events,
        verifyCropsDir: existsSync(join(outDir, "verify_crops")) ? join(outDir, "verify_crops") : null,
      },
      `MinerU 解析完成：${outDir}`,
    );
  } catch (error) {
    if (error instanceof PipelineError) {
      const detail = error.detail as Record<string, unknown> | undefined;
      const events = detail?.events;
      return fail(inferErrorCode(error.code, detail), error.message, { outDir, detail, events });
    }
    return fail("MINERU_FAILED", error instanceof Error ? error.message : String(error), { outDir });
  }
}

function readJsonSafe(path: string): unknown {
  try {
    return JSON.parse(readFileSync(path, "utf-8"));
  } catch {
    return undefined;
  }
}
