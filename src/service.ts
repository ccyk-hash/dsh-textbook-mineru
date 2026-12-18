/**
 * dsh-textbook-mineru 核心服务：ctx.textbookPipeline
 *
 * 封装对 Python 管线的调用（子进程），对外暴露强类型方法供工具与命令复用。
 * 所有耗时调用通过 onProgress 回调逐事件派发。
 */
import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { basename, dirname, join, resolve } from "node:path";
import { pluginSubdir, type TextbookPipelineConfig } from "./config.js";

export class PipelineError extends Error {
  code: string;
  detail?: unknown;
  constructor(code: string, message: string, detail?: unknown) {
    super(message);
    this.name = "PipelineError";
    this.code = code;
    this.detail = detail;
  }
}

export interface RunResult {
  code: number;
  stdout: string;
  stderr: string;
  timedOut: boolean;
}

export interface ProgressEvent {
  phase: string;
  message?: string;
  current?: number;
  total?: number;
  [key: string]: unknown;
}

export type ProgressListener = (event: ProgressEvent) => void;

export interface RunPythonOptions {
  script: string;
  args: string[];
  timeoutMs?: number;
  onProgress?: ProgressListener;
  /** JSONL 模式：逐行解析 stdout 并回调 progress；默认 false */
  jsonl?: boolean;
  cwd?: string;
}

/** 环境变量强制 UTF-8（Windows 下 Python 默认 GBK 会导致 JSON/中文乱码） */
function childEnv(): NodeJS.ProcessEnv {
  return {
    ...process.env,
    PYTHONIOENCODING: "utf-8",
    PYTHONUTF8: "1",
    PYTHONUNBUFFERED: "1",
  };
}

/** 运行子进程并按行流式回调 stdout/stderr。 */
export function spawnCapture(
  command: string,
  args: string[],
  options: {
    timeoutMs?: number;
    cwd?: string;
    env?: NodeJS.ProcessEnv;
    onLine?: (line: string, stream: "stdout" | "stderr") => void;
  } = {},
): Promise<RunResult> {
  const { timeoutMs, cwd, env, onLine } = options;
  return new Promise<RunResult>((resolvePromise) => {
    let stdout = "";
    let stderr = "";
    let timedOut = false;
    let settled = false;
    let timer: NodeJS.Timeout | undefined;

    let child;
    try {
      child = spawn(command, args, {
        cwd,
        env: { ...childEnv(), ...env },
        windowsHide: true,
        shell: false,
        stdio: ["ignore", "pipe", "pipe"],
      });
    } catch (error) {
      resolvePromise({
        code: 127,
        stdout: "",
        stderr: error instanceof Error ? error.message : String(error),
        timedOut: false,
      });
      return;
    }

    const finish = (code: number) => {
      if (settled) return;
      settled = true;
      if (timer) clearTimeout(timer);
      resolvePromise({ code, stdout, stderr, timedOut });
    };

    if (timeoutMs && timeoutMs > 0) {
      timer = setTimeout(() => {
        timedOut = true;
        try {
          child.kill("SIGKILL");
        } catch {
          /* ignore */
        }
        finish(124);
      }, timeoutMs);
    }

    const wire = (stream: "stdout" | "stderr") => {
      let buffer = "";
      return (chunk: Buffer) => {
        const text = chunk.toString("utf8");
        if (stream === "stdout") stdout += text;
        else stderr += text;
        buffer += text;
        let idx: number;
        while ((idx = buffer.indexOf("\n")) >= 0) {
          const line = buffer.slice(0, idx).replace(/\r$/, "");
          buffer = buffer.slice(idx + 1);
          if (onLine && line.length > 0) {
            try {
              onLine(line, stream);
            } catch {
              /* 忽略行监听异常 */
            }
          }
        }
      };
    };

    child.stdout?.on("data", wire("stdout"));
    child.stderr?.on("data", wire("stderr"));
    child.on("error", (error) => {
      stderr += (stderr ? "\n" : "") + error.message;
      finish(127);
    });
    child.on("close", (code) => {
      // 行监听未消费的尾部缓冲不需要回调（JSON 可能跨行尾部）
      finish(code ?? 0);
    });
  });
}

/** 尝试在文本中定位最后一个完整 JSON 对象（跳过日志前缀）。 */
export function extractJson(text: string, preferJsonl = false): unknown {
  const trimmed = text.trim();
  if (!trimmed) return undefined;
  if (preferJsonl) {
    const lines = trimmed.split(/\r?\n/).map((l) => l.trim()).filter(Boolean);
    for (let i = lines.length - 1; i >= 0; i--) {
      try {
        return JSON.parse(lines[i]);
      } catch {
        /* next line */
      }
    }
  }
  try {
    return JSON.parse(trimmed);
  } catch {
    /* fall through */
  }
  const start = trimmed.lastIndexOf("{");
  const end = trimmed.lastIndexOf("}");
  if (start >= 0 && end > start) {
    try {
      return JSON.parse(trimmed.slice(start, end + 1));
    } catch {
      /* ignore */
    }
  }
  return undefined;
}

/** 找到插件内 python 脚本路径 */
export function pythonScript(name: string): string {
  const p = pluginSubdir("python", name);
  if (!existsSync(p)) throw new PipelineError("SCRIPT_NOT_FOUND", `找不到 Python 脚本：${p}`);
  return p;
}

export class TextbookPipelineService {
  config: TextbookPipelineConfig;
  readonly name = "textbookPipeline";
  private listeners = new Set<ProgressListener>();

  constructor(config: TextbookPipelineConfig) {
    this.config = config;
  }

  /** 订阅进度事件；返回取消订阅函数。 */
  onProgress(listener: ProgressListener): () => void {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  }

  /** 广播进度事件（供 /textbook 命令与工具共用）。 */
  emitProgress(event: ProgressEvent): void {
    for (const listener of this.listeners) {
      try {
        listener(event);
      } catch {
        /* ignore listener failure */
      }
    }
  }

  /** 通用 Python 调用；jsonl=true 时把 stdout 每行 JSON 解析并转发 onProgress。 */
  async runPython(scriptName: string, args: string[], options: Partial<RunPythonOptions> = {}): Promise<{ result: RunResult; json: unknown; events: unknown[] }> {
    const script = options.script || pythonScript(scriptName);
    const events: unknown[] = [];
    const extraEnv: NodeJS.ProcessEnv = {};
    if (this.config.mplPython) extraEnv.TB_MPL_PYTHON = this.config.mplPython;
    if (this.config.mplWheelDir) extraEnv.TB_MPL_WHEEL_DIR = this.config.mplWheelDir;
    if (this.config.tocOcrPython) extraEnv.TB_TOC_PYTHON = this.config.tocOcrPython;
    if (this.config.tocCacheDir) extraEnv.TB_TOC_CACHE_DIR = this.config.tocCacheDir;
    const result = await spawnCapture(this.config.pythonExe, [script, ...args], {
      timeoutMs: options.timeoutMs,
      cwd: options.cwd ?? pluginRootDir(),
      env: extraEnv,
      onLine: (line, stream) => {
        if (stream !== "stdout") return;
        let parsed: unknown;
        try {
          parsed = JSON.parse(line);
        } catch {
          return;
        }
        events.push(parsed);
        if (options.jsonl) {
          const rec = parsed as Record<string, unknown>;
          options.onProgress?.({
            phase: typeof rec.event === "string" ? rec.event : "progress",
            message: typeof rec.message === "string" ? rec.message : undefined,
            raw: rec,
          });
        }
      },
    });
    if (result.timedOut) {
      throw new PipelineError("TIMEOUT", `${basename(script)} 执行超时`);
    }
    const json = extractJson(result.stdout, options.jsonl);
    if (result.code !== 0) {
      const rec = json && typeof json === "object" ? (json as Record<string, unknown>) : {};
      const code = typeof rec.code === "string" ? rec.code : `EXIT_${result.code}`;
      const message = typeof rec.message === "string"
        ? rec.message
        : (result.stderr.trim() || result.stdout.trim() || `进程退出码 ${result.code}`).slice(0, 800);
      throw new PipelineError(code, message, {
        returncode: result.code,
        stdout: result.stdout.slice(-2000),
        stderr: result.stderr.slice(-2000),
        ...(json !== undefined ? { json } : {}),
      });
    }
    return { result, json, events };
  }
}

function pluginRootDir(): string {
  return pluginSubdir();
}
