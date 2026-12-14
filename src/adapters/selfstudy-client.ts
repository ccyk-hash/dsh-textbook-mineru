/**
 * dsh-selfstudy HTTP API 轻量客户端。
 *
 * 基址默认 http://127.0.0.1:4935/selfstudy（DSH Web 挂载的 selfstudy 插件路由），
 * 可在配置 selfstudy.apiBaseUrl 覆盖；可选 selfstudy.apiCookie / selfstudy.apiToken 透传鉴权。
 *
 * 错误约定（结构化 PipelineError code）：
 *  - SELFSTUDY_UNAVAILABLE  网络/连接失败
 *  - SELFSTUDY_AUTH_REQUIRED 401/403 且未提供 apiCookie/apiToken（或凭据失效）
 *  - SELFSTUDY_TIMEOUT      请求或任务轮询超时
 *  - SELFSTUDY_HTTP_<status> 其它 HTTP 错误
 *  - SELFSTUDY_IMPORT_FAILED 导入任务 status=error
 */
import type { SelfstudyConfig } from "../config.js";
import { PipelineError } from "../service.js";

export interface SelfstudyClientOptions {
  /** 单次 HTTP 请求超时（毫秒） */
  requestTimeoutMs?: number;
  /** 导入任务轮询总超时（毫秒） */
  pollTimeoutMs?: number;
  /** 轮询间隔（毫秒） */
  pollIntervalMs?: number;
}

export interface ImportCommitPayload {
  subjectId: string;
  docRole: string;
  sourcePath: string;
  title?: string;
  pageOffset?: number;
  onConflict?: string;
}

export interface ImportJob {
  id: string;
  status: string;
  result?: Record<string, any> | null;
  error?: string | null;
  errorCode?: string | null;
  log?: unknown[];
  [key: string]: unknown;
}

export interface ManualCardPayload {
  subjectId: string;
  front: string;
  back: string;
  chap?: string;
  kind?: string;
  src?: string;
  difficulty?: string;
  unitId?: string;
  tags?: string;
}

export interface MistakeQuery {
  subject: string;
  chap?: string;
  errType?: string;
  q?: string;
  limit?: number;
  offset?: number;
}

function trimBase(baseUrl: string): string {
  const trimmed = (baseUrl ?? "").trim();
  const fallback = "http://127.0.0.1:4935/selfstudy";
  return (trimmed.length > 0 ? trimmed : fallback).replace(/\/+$/, "");
}

export class SelfstudyClient {
  readonly baseUrl: string;
  private readonly headers: Record<string, string>;
  private readonly hasAuth: boolean;
  private readonly requestTimeoutMs: number;
  private readonly pollTimeoutMs: number;
  private readonly pollIntervalMs: number;

  constructor(config: SelfstudyConfig, options: SelfstudyClientOptions = {}) {
    this.baseUrl = trimBase(config.apiBaseUrl);
    this.requestTimeoutMs = options.requestTimeoutMs ?? 30_000;
    this.pollTimeoutMs = options.pollTimeoutMs ?? 15 * 60_000;
    this.pollIntervalMs = options.pollIntervalMs ?? 800;
    const headers: Record<string, string> = { Accept: "application/json, text/markdown;q=0.9, text/plain;q=0.8" };
    const cookie = (config.apiCookie ?? "").trim();
    const token = (config.apiToken ?? "").trim();
    if (cookie) headers.Cookie = cookie;
    if (token) headers.Authorization = token.startsWith("Bearer ") ? token : `Bearer ${token}`;
    this.headers = headers;
    this.hasAuth = cookie.length > 0 || token.length > 0;
  }

  private url(path: string, query?: Record<string, string | number | undefined>): string {
    const base = `${this.baseUrl}/${path.replace(/^\/+/, "")}`;
    if (!query) return base;
    const qs = new URLSearchParams();
    for (const [k, v] of Object.entries(query)) {
      if (v !== undefined && v !== null && String(v).length > 0) qs.set(k, String(v));
    }
    const s = qs.toString();
    return s ? `${base}?${s}` : base;
  }

  private mapFetchError(error: unknown): never {
    const message = error instanceof Error ? error.message : String(error);
    if (error instanceof Error && (error.name === "TimeoutError" || error.name === "AbortError")) {
      throw new PipelineError("SELFSTUDY_TIMEOUT", `selfstudy 请求超时：${message}`);
    }
    throw new PipelineError(
      "SELFSTUDY_UNAVAILABLE",
      `无法连接 selfstudy API（${this.baseUrl}）：${message}。请确认 DSH Web / selfstudy 插件正在运行，或检查 selfstudy.apiBaseUrl 配置。`,
    );
  }

  private async requestText(
    method: string,
    path: string,
    options: { query?: Record<string, string | number | undefined>; body?: unknown; timeoutMs?: number } = {},
  ): Promise<{ status: number; text: string; contentType: string }> {
    const url = this.url(path, options.query);
    const headers: Record<string, string> = { ...this.headers };
    let body: string | undefined;
    if (options.body !== undefined) {
      headers["Content-Type"] = "application/json; charset=utf-8";
      body = JSON.stringify(options.body);
    }
    let response: Response;
    try {
      response = await fetch(url, {
        method,
        headers,
        body,
        signal: AbortSignal.timeout(options.timeoutMs ?? this.requestTimeoutMs),
      });
    } catch (error) {
      this.mapFetchError(error);
    }
    const contentType = response.headers.get("content-type") ?? "";
    const text = await response.text();
    if (response.status === 401 || response.status === 403) {
      throw new PipelineError(
        "SELFSTUDY_AUTH_REQUIRED",
        `selfstudy 拒绝访问（HTTP ${response.status}）。` +
          (this.hasAuth
            ? "已配置 apiCookie/apiToken，但凭据无效或已过期，请更新 selfstudy.apiCookie / selfstudy.apiToken。"
            : "请在插件配置 selfstudy.apiCookie 或 selfstudy.apiToken 中提供有效凭据。"),
        { status: response.status, body: text.slice(0, 500) },
      );
    }
    return { status: response.status, text, contentType };
  }

  private parseJson(text: string): any {
    try {
      return JSON.parse(text);
    } catch {
      return null;
    }
  }

  private throwHttp(status: number, text: string, json: any): never {
    const message =
      (json && typeof json === "object" && (json.error || json.message || json.reason)) ||
      (text || "").trim().slice(0, 500) ||
      `HTTP ${status}`;
    const code = json && typeof json === "object" && typeof json.code === "string" && json.code.startsWith("SELFSTUDY_")
      ? json.code
      : `SELFSTUDY_HTTP_${status}`;
    throw new PipelineError(code, `selfstudy API 错误（HTTP ${status}）：${String(message)}`, { status, body: json ?? text.slice(0, 500) });
  }

  private async requestJson(
    method: string,
    path: string,
    options: { query?: Record<string, string | number | undefined>; body?: unknown; timeoutMs?: number } = {},
    allowStatus: number[] = [],
  ): Promise<any> {
    const { status, text } = await this.requestText(method, path, options);
    const json = this.parseJson(text);
    if (status >= 400 && !allowStatus.includes(status)) {
      this.throwHttp(status, text, json);
    }
    if (json === null) {
      if (status >= 400) this.throwHttp(status, text, null);
      throw new PipelineError("SELFSTUDY_BAD_RESPONSE", `selfstudy 返回非 JSON 内容（HTTP ${status}）：${text.slice(0, 200)}`);
    }
    return json;
  }

  /** 健康探活 */
  async ping(): Promise<any> {
    return this.requestJson("GET", "api/ping");
  }

  /** 提交导入任务（异步契约：返回 jobId；同步 wait=true 由调用方显式使用 commitImportSync） */
  async commitImport(payload: ImportCommitPayload & Record<string, unknown>): Promise<{ jobId: string; status?: string; reused?: boolean }> {
    const json = await this.requestJson("POST", "api/import/commit", { body: { ...payload, wait: false } });
    if (!json || json.ok === false || !json.jobId) {
      throw new PipelineError("SELFSTUDY_IMPORT_FAILED", `selfstudy 导入未受理：${json?.error ?? "缺少 jobId"}`);
    }
    return { jobId: String(json.jobId), status: json.status, reused: json.reused };
  }

  /** 同步导入（body.wait=true，selfstudy 返回 200 + finalizeImport 结果） */
  async commitImportSync(payload: ImportCommitPayload & Record<string, unknown>): Promise<any> {
    return this.requestJson("POST", "api/import/commit", { body: { ...payload, wait: true } });
  }

  /** 查询导入任务状态 */
  async importStatus(jobId: string): Promise<ImportJob> {
    const json = await this.requestJson("GET", "api/import/status", { query: { id: jobId } });
    if (!json || json.ok === false || !json.job) {
      throw new PipelineError("SELFSTUDY_IMPORT_FAILED", `查询导入任务失败：${json?.error ?? jobId}`);
    }
    return json.job as ImportJob;
  }

  /** 轮询导入任务直到 done / error / 超时 */
  async waitImport(
    jobId: string,
    onProgress?: (job: ImportJob) => void,
  ): Promise<Record<string, any> | null> {
    const started = Date.now();
    let lastStatus = "";
    while (true) {
      const job = await this.importStatus(jobId);
      if (job.status !== lastStatus) {
        lastStatus = String(job.status);
        try {
          onProgress?.(job);
        } catch {
          /* ignore */
        }
      }
      if (job.status === "done" || job.status === "error") {
        if (job.status === "error") {
          throw new PipelineError(
            typeof job.errorCode === "string" && job.errorCode ? job.errorCode : "SELFSTUDY_IMPORT_FAILED",
            `selfstudy 导入任务失败：${job.error ?? "未知错误"}`,
            { jobId, job },
          );
        }
        return (job.result ?? {}) as Record<string, any>;
      }
      if (Date.now() - started > this.pollTimeoutMs) {
        throw new PipelineError("SELFSTUDY_TIMEOUT", `等待 selfstudy 导入任务超时（jobId=${jobId}，最后状态 ${job.status}）`);
      }
      await new Promise((resolve) => setTimeout(resolve, this.pollIntervalMs));
    }
  }

  /** 新增一张 FSRS 卡片（进入待审队列 audit=pending） */
  async addCard(payload: ManualCardPayload): Promise<{ id?: string; [key: string]: unknown }> {
    const json = await this.requestJson("POST", "api/study/card", { body: payload }, [400]);
    if (!json || json.ok === false) {
      const message = String(json?.error ?? json?.message ?? json?.reason ?? "新增卡片失败");
      const duplicate = /已存在|重复/.test(message);
      throw new PipelineError(duplicate ? "SELFSTUDY_CARD_DUPLICATE" : "SELFSTUDY_CARD_FAILED", message, { body: json });
    }
    return json;
  }

  /** 拉取错题本（按科） */
  async fetchMistakes(query: MistakeQuery): Promise<any> {
    return this.requestJson("GET", "api/mistakes", { query: query as any });
  }

  /** 导出试卷/答案（md / tex） */
  async exportExam(id: string, format: "md" | "tex", which: "paper" | "answer"): Promise<string> {
    const { status, text } = await this.requestText("GET", "api/exam/export", { query: { id, format, which } });
    if (status >= 400) {
      this.throwHttp(status, text, this.parseJson(text));
    }
    return text;
  }

  /** 列出导入角色（诊断用） */
  async listImportRoles(): Promise<any> {
    return this.requestJson("GET", "api/import/roles");
  }
}
