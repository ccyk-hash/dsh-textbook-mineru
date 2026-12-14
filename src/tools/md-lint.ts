/**
 * tb_md_lint —— 调用 python/md_hard_lint.py 对中继 Markdown 做硬规则检查。
 *
 * 参数：
 *  - path: .md 文件或目录（相对路径按当前工作目录解析）
 *  - figsDir?: 图目录（可选，默认由 linter 从 .md 同目录 figs/ 或 images/ 推断）
 */
import { existsSync } from "node:fs";
import { resolve } from "node:path";
import type { TextbookPipelineService } from "../service.js";
import { PipelineError } from "../service.js";
import { fail, inferErrorCode, ok, type ProgressSink, type ToolResult } from "../adapters/tools-compat.js";

export interface MdLintArgs {
  path: string;
  figsDir?: string;
}

export async function runMdLint(
  service: TextbookPipelineService,
  args: MdLintArgs,
  progress: ProgressSink,
  cwd: string,
): Promise<ToolResult> {
  if (!args.path) return fail("INVALID_ARGS", "缺少 path");
  const target = resolve(cwd, args.path);
  if (!existsSync(target)) return fail("INPUT_NOT_FOUND", `找不到输入：${target}`);

  const pyArgs: string[] = [target, "--json"];
  if (args.figsDir) pyArgs.push("--figs-dir", resolve(cwd, args.figsDir));

  progress({ tool: "tb_md_lint", phase: "start", message: `检查 ${target}` });

  try {
    const { json } = await service.runPython("md_hard_lint.py", pyArgs, {
      timeoutMs: 2 * 60 * 1000,
    });
    const report = (json && typeof json === "object" ? (json as Record<string, any>) : {});
    if (report.ok === false) {
      return fail("LINT_FAILED", `Markdown 硬规则检查未通过：${report.errors ?? 0} 个 ERROR`, report);
    }
    progress({ tool: "tb_md_lint", phase: "done", message: `通过（${report.warnings ?? 0} 个 WARN）` });
    return ok(
      { path: target, report },
      `Markdown 硬规则检查通过（ERROR 0，WARN ${report.warnings ?? 0}）`,
    );
  } catch (error) {
    if (error instanceof PipelineError) {
      // md_hard_lint 退出码 1 时 stdout 仍含完整 JSON 报告
      const detail = error.detail as Record<string, unknown> | undefined;
      const stdout = typeof detail?.stdout === "string" ? detail.stdout : "";
      let reportRaw: unknown = null;
      try {
        reportRaw = stdout ? JSON.parse(stdout) : null;
      } catch {
        // 取最后一个 { ... }
        const s = stdout.lastIndexOf("{");
        const e = stdout.lastIndexOf("}");
        if (s >= 0 && e > s) {
          try {
            reportRaw = JSON.parse(stdout.slice(s, e + 1));
          } catch {
            reportRaw = null;
          }
        }
      }
      const report = (reportRaw && typeof reportRaw === "object" ? reportRaw as Record<string, any> : null);
      const errCount = typeof report?.errors === "number" ? report.errors : 0;
      const warnCount = typeof report?.warnings === "number" ? report.warnings : 0;
      const message = report
        ? `Markdown 硬规则检查未通过：${errCount} 个 ERROR，${warnCount} 个 WARN`
        : error.message;
      return fail(
        error.code === "EXIT_1" ? "LINT_FAILED" : inferErrorCode(error.code, detail),
        message,
        report ?? detail ?? null,
      );
    }
    return fail("LINT_FAILED", error instanceof Error ? error.message : String(error), null);
  }
}
