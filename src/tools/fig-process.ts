/**
 * tb_fig_postprocess —— 调用 python/fig_postprocess.py 精修插图。
 *
 * 参数：
 *  - src: MinerU images/ 目录或 middle.json 路径
 *  - outDir: 输出目录
 *  - widthCm?: 目标物理宽度（cm，默认 11.5）
 *  - thr?: 非白阈值（默认 215；浅灰线条用 238）
 *  - pad?: 留白像素（默认 24）
 *  - montage?: 是否生成 montage.png（默认 false）
 *  - noStripTop / noStripBottom?: 关闭顶部灰线/底部题注剥离（默认 false）
 */
import { existsSync } from "node:fs";
import { join, resolve } from "node:path";
import type { TextbookPipelineService } from "../service.js";
import { PipelineError } from "../service.js";
import { fail, inferErrorCode, ok, type ProgressSink, type ToolResult } from "../adapters/tools-compat.js";

export interface FigPostprocessArgs {
  src: string;
  outDir: string;
  widthCm?: number;
  thr?: number;
  pad?: number;
  montage?: boolean;
  noStripTop?: boolean;
  noStripBottom?: boolean;
}

export async function runFigPostprocess(
  service: TextbookPipelineService,
  args: FigPostprocessArgs,
  progress: ProgressSink,
): Promise<ToolResult> {
  if (!args.src) return fail("INVALID_ARGS", "缺少 src");
  if (!args.outDir) return fail("INVALID_ARGS", "缺少 outDir");

  const src = resolve(args.src);
  const outDir = resolve(args.outDir);
  if (!existsSync(src)) return fail("SRC_NOT_FOUND", `找不到图源：${src}`);

  const pyArgs: string[] = ["--src", src, "--out-dir", outDir];
  if (typeof args.widthCm === "number") pyArgs.push("--width-cm", String(args.widthCm));
  if (typeof args.thr === "number") pyArgs.push("--thr", String(args.thr));
  if (typeof args.pad === "number") pyArgs.push("--pad", String(args.pad));
  if (args.montage === true) pyArgs.push("--montage");
  if (args.noStripTop === true) pyArgs.push("--no-strip-top");
  if (args.noStripBottom === true) pyArgs.push("--no-strip-bottom");

  progress({ tool: "tb_fig_postprocess", phase: "start", message: `精修 ${src}` });

  try {
    const { json } = await service.runPython("fig_postprocess.py", pyArgs, {
      timeoutMs: 10 * 60 * 1000,
    });
    const data = (json && typeof json === "object" ? (json as Record<string, unknown>) : {});
    if (data.ok === false) {
      return fail(inferErrorCode("FIG_FAILED", data), String(data.error ?? data.message ?? "图后处理失败"), data);
    }
    progress({ tool: "tb_fig_postprocess", phase: "done", message: `输出目录 ${outDir}` });
    return ok(
      {
        ...data,
        outDir,
        montage: args.montage === true && existsSync(join(outDir, "montage.png"))
          ? join(outDir, "montage.png")
          : null,
      },
      `图后处理完成：${outDir}`,
    );
  } catch (error) {
    if (error instanceof PipelineError) {
      return fail(inferErrorCode(error.code, error.detail), error.message, error.detail ?? null);
    }
    return fail("FIG_FAILED", error instanceof Error ? error.message : String(error), null);
  }
}
