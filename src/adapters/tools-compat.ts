/**
 * 兼容 0.1.5-rc.3（本机实测）与 0.2.x / 0.3.0 的工具注册适配层。
 *
 * 所有 `ctx.tools.register()` 细节收敛在这里：
 *  - 使用宿主 `ctx.tools.register`，不 import `@deepseek-ai/dsh-tools` 运行时，
 *    避免不同 DSH 版本的 `defineTool` 包解析差异；
 *  - 参数以宿主 JSON Schema 子集直接构造（type/description/required + 根 required）；
 *  - 输出统一为 `{ ok, data, errorCode, message }`，并为宿主生成 render 文本；
 *  - 进度事件通过结构化回调 `onProgress` 转发，工具自身不依赖具体 UI API。
 */
import type { TextbookPipelineConfig } from "../config.js";

export interface ToolTextContent {
  type: "text";
  text: string;
}

export interface ToolProgressEvent {
  tool: string;
  phase: string;
  message?: string;
  current?: number;
  total?: number;
  [key: string]: unknown;
}

export interface ProgressSink {
  (event: ToolProgressEvent): void;
}

/** 所有 tb_* 工具的最终结果信封（见规范 Task 8：{ok,data,errorCode,message}） */
export interface ToolResult<T = unknown> {
  ok: boolean;
  data: T;
  errorCode: string | null;
  message: string;
}

export type ParamSpec = {
  type?: string;
  description?: string;
  required?: boolean;
  enum?: string[];
  items?: unknown;
  properties?: Record<string, ParamSpec>;
  additionalProperties?: boolean;
  [key: string]: unknown;
};

export interface ToolDefinitionOptions {
  name: string;
  description: string;
  parameters?: Record<string, ParamSpec>;
  /** 执行：args 已由宿主校验；ctx 为调用执行环境 */
  execute: (args: Record<string, any>, exec: any, progress: ProgressSink) => Promise<ToolResult>;
  /** 结果文本渲染（供模型和 UI 读取） */
  render?: (args: Record<string, any>, result: ToolResult) => string;
}

/** 把作者侧参数规格编译为宿主 JSON Schema（root object + required 数组）。 */
export function buildParametersSchema(spec: Record<string, ParamSpec>): Record<string, any> {
  const properties: Record<string, any> = {};
  const required: string[] = [];
  for (const [key, raw] of Object.entries(spec)) {
    const { required: isRequired, ...rest } = raw ?? {};
    properties[key] = rest;
    if (isRequired === true) required.push(key);
  }
  return {
    type: "object",
    properties,
    ...(required.length > 0 ? { required } : {}),
  };
}

/** 统一成功结果 */
export function ok<T>(data: T, message = "ok"): ToolResult<T> {
  return { ok: true, data, errorCode: null, message };
}

/** 统一失败结果（不抛出宿主裸异常，保持结构化错误码） */
export function fail<T = unknown>(errorCode: string, message: string, data: T | null = null): ToolResult<T | null> {
  return { ok: false, data, errorCode, message };
}

/** 粗判错误码：从 Python 脚本的 JSON / RAW 输出里提取 code 字段。 */
export function inferErrorCode(fallback: string, detail?: unknown): string {
  if (detail && typeof detail === "object") {
    const rec = detail as Record<string, unknown>;
    for (const k of ["code", "errorCode", "error"]) {
      const v = rec[k];
      if (typeof v === "string" && v.trim().length > 0) return v.trim();
    }
  }
  return fallback;
}

// data 与 errorCode 允许任意 JSON / null：使用注解-only schema（宿主 0.1.5 与 0.2/0.3 均支持）。
const OUTPUT_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["ok", "data", "errorCode", "message"],
  properties: {
    ok: { type: "boolean" },
    data: {},
    errorCode: {},
    message: { type: "string" },
  },
};

/**
 * 注册一个 tb_* 工具。返回 disposer（由调用方通过 ctx.effect 收口）。
 *
 * 不直接调用 defineTool，避免 0.1.5 与 0.2/0.3 的包导出差异。
 */
export function registerTool(ctx: any, opts: ToolDefinitionOptions): () => void {
  const parameters = buildParametersSchema(opts.parameters ?? {});
  const definition = {
    name: opts.name,
    description: opts.description,
    parameters,
    output: {
      schema: OUTPUT_SCHEMA,
      render: (_args: unknown, value: ToolResult) => {
        const text = opts.render
          ? opts.render(_args as Record<string, any>, value)
          : value.ok
            ? (typeof value.message === "string" && value.message ? value.message : "ok")
            : `[${value.errorCode ?? "ERROR"}] ${value.message}`;
        return [{ type: "text", text }];
      },
    },
    async execute(args: Record<string, any>, exec: any) {
      const progress: ProgressSink = (event) => {
        try {
          if (exec && exec.agent && typeof exec.agent.emit === "function") {
            exec.agent.emit("textbook/progress", { ...event, callId: exec.callId });
          }
          ctx.logger?.debug?.(`[textbook] ${event.tool}:${event.phase} ${event.message ?? ""}`);
        } catch {
          /* 进度派发失败不影响主流程 */
        }
      };
      try {
        return await opts.execute(args ?? {}, exec, progress);
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error);
        return fail("UNEXPECTED_ERROR", message);
      }
    },
  };
  const dispose = ctx.tools.register(definition);
  return typeof dispose === "function" ? dispose : () => {};
}

/** 便捷注册多个工具并收集 disposer（自动用 ctx.effect 收口）。 */
export function registerTools(ctx: any, label: string, defs: ToolDefinitionOptions[]): void {
  const disposers = defs.map((def) => registerTool(ctx, def));
  if (typeof ctx.effect === "function") {
    ctx.effect(() => () => {
      for (const dispose of disposers) {
        try {
          dispose();
        } catch {
          /* 已卸载 */
        }
      }
    }, label);
  }
}

/** 校验配置中的可选子路径，返回缺失清单（供 /textbook status 使用）。 */
export function describeConfigPaths(config: TextbookPipelineConfig, existsSync: (p: string) => boolean): Array<{ key: string; path: string; exists: boolean }> {
  return [
    { key: "pythonExe", path: config.pythonExe, exists: existsSync(config.pythonExe) },
    { key: "mineruExe", path: config.mineruExe, exists: existsSync(config.mineruExe) },
    { key: "chemdrawExe", path: config.chemdrawExe, exists: existsSync(config.chemdrawExe) },
    { key: "html2docxScript", path: config.html2docxScript, exists: existsSync(config.html2docxScript) },
    { key: "toolsDir", path: config.toolsDir, exists: existsSync(config.toolsDir) },
    { key: "textbookDir", path: config.textbookDir, exists: existsSync(config.textbookDir) },
    { key: "outputDir", path: config.outputDir, exists: existsSync(config.outputDir) },
  ];
}
