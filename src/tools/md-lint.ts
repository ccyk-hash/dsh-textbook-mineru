/**
 * tb_md_lint —— 调用 python/md_hard_lint.py 对中继 Markdown 做硬规则检查。
 *
 * 参数：
 *  - mdPath?: string | string[] —— .md 文件、目录或 glob；可一次传多个来源。
 *  - path?: string | string[] —— 旧调用方兼容别名；mdPath 存在时优先用 mdPath。
 *  - figsDir?: 图目录（可选，默认由 linter 从 .md 同目录 figs/ 或 images/ 推断）
 *  - scope?: "full" | "single"（默认 full；single 时未引用图片列入顶层 infos，不报 E8 ERROR）
 */
import { existsSync } from "node:fs";
import { resolve } from "node:path";
import type { TextbookPipelineService } from "../service.js";
import { PipelineError } from "../service.js";
import { fail, inferErrorCode, ok, type ProgressSink, type ToolResult } from "../adapters/tools-compat.js";

export type MdLintScope = "full" | "single";

export interface MdLintArgs {
  mdPath?: string | string[];
  /** @deprecated 兼容既有 slash command / selfstudy 导出调用 */
  path?: string | string[];
  figsDir?: string;
  scope?: MdLintScope;
}

function parseReport(stdout: string): Record<string, any> | null {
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

function normalizeInputs(raw: string | string[] | undefined): string[] {
  if (Array.isArray(raw)) return raw.filter((item) => typeof item === "string" && item.trim().length > 0);
  return typeof raw === "string" && raw.trim().length > 0 ? [raw] : [];
}

export async function runMdLint(
  service: TextbookPipelineService,
  args: MdLintArgs,
  progress: ProgressSink,
  cwd: string,
): Promise<ToolResult> {
  const rawInputs = normalizeInputs(args.mdPath ?? args.path);
  if (rawInputs.length === 0) return fail("INVALID_ARGS", "缺少 mdPath（或兼容参数 path）");
  const scope: MdLintScope = args.scope ?? "full";
  if (scope !== "full" && scope !== "single") {
    return fail("INVALID_ARGS", "scope 仅支持 full 或 single");
  }

  const targets = rawInputs.map((item) => resolve(cwd, item));
  const isPattern = (value: string) => /[*?[\]{}]/.test(value);
  const missingTarget = targets.find((target) => !isPattern(target) && !existsSync(target));
  if (missingTarget) return fail("INPUT_NOT_FOUND", `找不到输入：${missingTarget}`);

  const pyArgs: string[] = [...targets, "--json", "--scope", scope];
  if (args.figsDir) pyArgs.push("--figs-dir", resolve(cwd, args.figsDir));
  const label = targets.length === 1 ? targets[0] : `${targets.length} 个输入`;

  progress({ tool: "tb_md_lint", phase: "start", message: `检查 ${label}（scope=${scope}）` });

  try {
    const { json } = await service.runPython("md_hard_lint.py", pyArgs, {
      timeoutMs: 2 * 60 * 1000,
    });
    const report = (json && typeof json === "object" ? (json as Record<string, any>) : {});
    const infoCount = Array.isArray(report.infos) ? report.infos.length : 0;
    const data = {
      ...(targets.length === 1 ? { path: targets[0] } : {}),
      paths: targets,
      report,
    };
    if (report.ok === false) {
      return fail(
        "LINT_FAILED",
        `Markdown 硬规则检查未通过：${report.errors ?? 0} 个 ERROR`,
        data,
      );
    }
    progress({ tool: "tb_md_lint", phase: "done", message: `通过（${report.warnings ?? 0} 个 WARN，${infoCount} 条 INFO）` });
    return ok(
      data,
      `Markdown 硬规则检查通过（ERROR 0，WARN ${report.warnings ?? 0}，INFO ${infoCount}）`,
    );
  } catch (error) {
    if (error instanceof PipelineError) {
      // 退出码 1/2 时 stdout 仍可能是完整 JSON 报告/错误对象。
      const detail = error.detail as Record<string, unknown> | undefined;
      const stdout = typeof detail?.stdout === "string" ? detail.stdout : "";
      const report = parseReport(stdout);
      if (report && typeof report.errors === "number") {
        const errCount = report.errors;
        const warnCount = typeof report.warnings === "number" ? report.warnings : 0;
        const structuredCode = typeof report.error === "string"
          ? report.error
          : (typeof report.errorCode === "string" ? report.errorCode : null);
        const message = structuredCode
          ? String(report.message ?? error.message)
          : `Markdown 硬规则检查未通过：${errCount} 个 ERROR，${warnCount} 个 WARN`;
        return fail(
          structuredCode ?? (error.code === "EXIT_1" ? "LINT_FAILED" : inferErrorCode(error.code, detail)),
          message,
          report,
        );
      }
      if (report && typeof report.error === "string") {
        return fail(report.error, String(report.message ?? error.message), report);
      }
      return fail(
        error.code === "EXIT_1" ? "LINT_FAILED" : inferErrorCode(error.code, detail),
        error.message,
        detail ?? null,
      );
    }
    return fail("LINT_FAILED", error instanceof Error ? error.message : String(error), null);
  }
}
