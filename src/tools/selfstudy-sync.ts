/**
 * Task 7：与 dsh-selfstudy 的轻量联动。
 *
 *  - tb_sync_to_selfstudy：中继 .md →（selfstudy_bridge.py md2vault）按 H2/H3 切片、
 *    图片 SHA-256 去重搬入 vault/<subjectId>/assets、公式 \tag{eq} 规范化、提取 FSRS 卡片；
 *    非 dry-run 时逐单元 POST /api/import/commit（异步 jobId）并轮询 /api/import/status，
 *    随后逐条 POST /api/study/card 写入待审卡片。
 *  - tb_export_from_selfstudy：拉取自 selfstudy 的错题本/组卷导出 → 轻量清洗（bridge vault2md）
 *    → tb_md_lint → tb_build_deliverable 生成 Word / PDF。
 */
import { existsSync, mkdirSync, statSync, writeFileSync } from "node:fs";
import { basename, dirname, join, resolve } from "node:path";
import type { TextbookPipelineService } from "../service.js";
import { PipelineError } from "../service.js";
import { SelfstudyClient, type ManualCardPayload } from "../adapters/selfstudy-client.js";
import { fail, ok, type ProgressSink, type ToolResult } from "../adapters/tools-compat.js";
import { runMdLint } from "./md-lint.js";
import { runBuildDeliverable } from "./build-deliverable.js";

const MAX_SLICE_BYTES = 2 * 1024 * 1024;

export interface SyncToSelfstudyArgs {
  md: string;
  subjectId?: string;
  bookId?: string;
  docRole?: string;
  dryRun?: boolean;
  outDir?: string;
  vaultDir?: string;
  cards?: boolean;
}

export interface ExportFromSelfstudyArgs {
  mode: "mistakes" | "exam";
  subjectId?: string;
  examId?: string;
  which?: "paper" | "answer";
  chap?: string;
  errType?: string;
  q?: string;
  limit?: number;
  offset?: number;
  out?: string;
  /** 清洗后进入 lint → build 的构建目标；默认 docx；传 none 仅输出清洗后的 md */
  target?: "docx" | "pdf-from-docx" | "pdf-xelatex" | "all" | "none";
  skipCom?: boolean;
  buildOutDir?: string;
  lint?: boolean;
}

function errInfo(error: unknown): { code: string; message: string } {
  if (error instanceof PipelineError) return { code: error.code, message: error.message };
  return { code: "UNEXPECTED_ERROR", message: error instanceof Error ? error.message : String(error) };
}

function safeFileName(name: string): string {
  return name.replace(/[\\/:*?"<>|\s]+/g, "_").replace(/^_+|_+$/g, "") || "export";
}

function ensureDir(dir: string): void {
  if (!existsSync(dir)) mkdirSync(dir, { recursive: true });
}

/** 正向：中继 md 同步到 selfstudy（vault / 导入任务 / 卡片） */
export async function runSyncToSelfstudy(
  service: TextbookPipelineService,
  args: SyncToSelfstudyArgs,
  progress: ProgressSink,
  cwd: string,
): Promise<ToolResult> {
  if (!args.md) return fail("INVALID_ARGS", "缺少 md");
  const mdAbs = resolve(cwd, args.md);
  if (!existsSync(mdAbs)) return fail("INPUT_NOT_FOUND", `找不到 Markdown：${mdAbs}`);

  const cfg = service.config.selfstudy;
  const dryRun = args.dryRun === true;
  if (!dryRun && !cfg.enabled) {
    return fail("SELFSTUDY_DISABLED", "selfstudy.enabled=false：正向入库已停用；可先用 dryRun=true 预览切片与卡片");
  }

  const bookId = (args.bookId ?? args.subjectId ?? basename(mdAbs, ".md")).trim() || "book";
  const docRole = (args.docRole ?? "notes").trim();
  const outDirArg = args.outDir ? resolve(cwd, args.outDir) : undefined;
  const vaultDir = args.vaultDir ? resolve(cwd, args.vaultDir) : cfg.vaultDir;

  const pyArgs: string[] = [
    "--mode", "md2vault",
    "--md", mdAbs,
    "--book-id", bookId,
    "--doc-role", docRole,
  ];
  if (args.subjectId) pyArgs.push("--subject-id", args.subjectId);
  if (outDirArg) pyArgs.push("--out-dir", outDirArg);
  if (!dryRun && vaultDir) pyArgs.push("--vault-dir", vaultDir);
  if (dryRun) pyArgs.push("--dry-run");

  progress({ tool: "tb_sync_to_selfstudy", phase: "bridge", message: dryRun ? "dry-run：切片并生成 manifest" : "切片、搬图并生成 manifest" });

  let manifest: any;
  try {
    const { json } = await service.runPython("selfstudy_bridge.py", pyArgs, {
      jsonl: true,
      timeoutMs: 10 * 60 * 1000,
      cwd,
      onProgress: (ev: any) => {
        const raw = ev?.raw ?? {};
        progress({
          tool: "tb_sync_to_selfstudy",
          phase: typeof raw.phase === "string" ? raw.phase : "bridge",
          message: typeof raw.message === "string" ? raw.message : undefined,
        });
      },
    });
    if (!json || typeof json !== "object" || (json as any).ok === false) {
      const rec = (json && typeof json === "object" ? json : {}) as Record<string, unknown>;
      return fail(String(rec.code ?? "BRIDGE_FAILED"), String(rec.message ?? "selfstudy_bridge 未返回有效 manifest"));
    }
    manifest = json;
  } catch (error) {
    const info = errInfo(error);
    return fail(info.code, info.message);
  }

  const summary = {
    dryRun,
    md: mdAbs,
    bookId,
    subjectId: manifest.subjectId ?? args.subjectId ?? bookId,
    docRole,
    outDir: manifest.outDir,
    manifestPath: manifest.outDir ? join(manifest.outDir, "sync_manifest.json") : undefined,
    counts: manifest.counts ?? {
      units: Array.isArray(manifest.units) ? manifest.units.length : 0,
      cards: Array.isArray(manifest.cards) ? manifest.cards.length : 0,
      assets: Array.isArray(manifest.assets) ? manifest.assets.length : 0,
    },
    warnings: manifest.warnings ?? [],
  };

  if (dryRun) {
    return ok(
      { ...summary, manifest },
      `dry-run 完成：${summary.counts.units} 个知识单元，${summary.counts.cards} 张卡片，${summary.counts.assets} 张去重图片（未写入 vault/selfstudy）`,
    );
  }

  // ── 非 dry-run：逐单元导入（每个单元一个 import job，异步 202 + 轮询 status）─────────
  const client = new SelfstudyClient(cfg);
  const units: any[] = Array.isArray(manifest.units) ? manifest.units : [];
  const cards: any[] = args.cards === false ? [] : (Array.isArray(manifest.cards) ? manifest.cards : []);

  const imported: Array<Record<string, unknown>> = [];
  const skippedUnits: Array<Record<string, unknown>> = [];
  const failedUnits: Array<Record<string, unknown>> = [];

  try {
    for (let i = 0; i < units.length; i++) {
      const unit = units[i];
      const title = String(unit.title ?? `单元 ${i + 1}`);
      progress({
        tool: "tb_sync_to_selfstudy",
        phase: "import",
        current: i + 1,
        total: units.length,
        message: `导入知识单元：${title}`,
      });
      const slicePath = String(unit.mdPath ?? (manifest.outDir ? join(manifest.outDir, String(unit.file ?? "")) : ""));
      if (!slicePath || !existsSync(slicePath)) {
        failedUnits.push({ seq: unit.seq, title, code: "SLICE_NOT_FOUND", message: `找不到切片文件：${slicePath}` });
        continue;
      }
      const size = statSync(slicePath).size;
      if (size > MAX_SLICE_BYTES) {
        failedUnits.push({ seq: unit.seq, title, code: "SLICE_TOO_LARGE", message: `切片 ${size} 字节超过 2 MiB 上限` });
        continue;
      }
      try {
        const { jobId } = await client.commitImport({
          subjectId: String(unit.subjectId ?? manifest.subjectId ?? summary.subjectId),
          docRole: String(unit.docRole ?? docRole),
          sourcePath: slicePath,
          title,
          pageOffset: 0,
        });
        const result = await client.waitImport(jobId, (job) => {
          progress({
            tool: "tb_sync_to_selfstudy",
            phase: "import-status",
            current: i + 1,
            total: units.length,
            message: `${title}：${String(job.status)}`,
            jobId,
          });
        });
        imported.push({
          seq: unit.seq,
          title,
          jobId,
          resourceId: result?.resourceId ?? null,
          units: result?.units ?? result?.unitCount ?? null,
        });
      } catch (error) {
        const info = errInfo(error);
        if (info.code === "SELFSTUDY_AUTH_REQUIRED" || info.code === "SELFSTUDY_UNAVAILABLE") throw error;
        const duplicate = info.code === "DUPLICATE_IMPORT" || /重复导入|DUPLICATE_IMPORT/.test(info.message);
        if (duplicate) {
          skippedUnits.push({ seq: unit.seq, title, code: "DUPLICATE_IMPORT", message: info.message });
        } else {
          failedUnits.push({ seq: unit.seq, title, code: info.code, message: info.message });
        }
      }
    }

    // ── 卡片：逐条 POST /api/study/card（重复卡视为 skipped）───────────────────────
    const createdCards: Array<Record<string, unknown>> = [];
    let skippedCards = 0;
    const failedCards: Array<Record<string, unknown>> = [];
    for (let i = 0; i < cards.length; i++) {
      const card = cards[i];
      progress({
        tool: "tb_sync_to_selfstudy",
        phase: "card",
        current: i + 1,
        total: cards.length,
        message: `写入卡片：${String(card.front ?? "").slice(0, 40)}`,
      });
      const payload: ManualCardPayload = {
        subjectId: String(card.subjectId ?? manifest.subjectId ?? summary.subjectId),
        front: String(card.front ?? ""),
        back: String(card.back ?? ""),
        kind: typeof card.kind === "string" ? card.kind : "fact",
        chap: typeof card.chap === "string" ? card.chap : "",
        src: typeof card.src === "string" ? card.src : "",
        difficulty: "2",
      };
      try {
        const res = await client.addCard(payload);
        createdCards.push({ id: res?.id ?? null, front: payload.front.slice(0, 60) });
      } catch (error) {
        const info = errInfo(error);
        if (info.code === "SELFSTUDY_AUTH_REQUIRED" || info.code === "SELFSTUDY_UNAVAILABLE") throw error;
        if (info.code === "SELFSTUDY_CARD_DUPLICATE" || /已存在/.test(info.message)) {
          skippedCards += 1;
        } else {
          failedCards.push({ front: payload.front.slice(0, 60), code: info.code, message: info.message });
        }
      }
    }

    const resultData = {
      ...summary,
      dryRun: false,
      vaultDir,
      vaultAssets: manifest.vaultAssets ?? [],
      imported,
      skipped: skippedUnits,
      failed: failedUnits,
      cardsResult: {
        created: createdCards.length,
        skipped: skippedCards,
        failed: failedCards.length,
        items: createdCards,
        failures: failedCards,
      },
      ok: failedUnits.length === 0 && failedCards.length === 0,
    };
    if (!resultData.ok) {
      return fail(
        "SELFSTUDY_PARTIAL_FAIL",
        `部分导入失败：单元失败 ${failedUnits.length}，跳过 ${skippedUnits.length}；卡片失败 ${failedCards.length}，跳过 ${skippedCards}`,
        resultData,
      );
    }
    return ok(
      resultData,
      `同步完成：导入单元 ${imported.length}，跳过 ${skippedUnits.length}；卡片新增 ${createdCards.length}，跳过重复 ${skippedCards}；图片资产 ${summary.counts.assets} 张（vault: ${vaultDir}）`,
    );
  } catch (error) {
    const info = errInfo(error);
    const partial = {
      ...summary,
      dryRun: false,
      vaultDir,
      imported,
      skipped: skippedUnits,
      failed: failedUnits,
      note: "manifest 与本地切片/资产已保留，可在修复 selfstudy 连接或鉴权后重试",
    };
    return fail(info.code, info.message, partial);
  }
}

/** 把错题列表渲染成标准中继 Markdown（供 lint → build） */
function mistakesToMarkdown(subjectId: string, payload: any): string {
  const rows: any[] = Array.isArray(payload?.mistakes) ? payload.mistakes : [];
  const total = typeof payload?.total === "number" ? payload.total : rows.length;
  const lines: string[] = [];
  lines.push(`# 错题本 · ${subjectId.replace(/\$/g, "")}`);
  lines.push("");
  lines.push(`> 导出自 dsh-selfstudy 错题本；共 ${total} 条${rows.length < total ? `（本页 ${rows.length} 条）` : ""}。`);
  lines.push("");
  if (rows.length === 0) {
    lines.push("## 暂无错题");
    lines.push("");
    lines.push("当前筛选条件下没有记录。");
    lines.push("");
    return lines.join("\n");
  }
  rows.forEach((m, i) => {
    const chap = String(m.chap ?? ".").replace(/\$/g, "").trim() || "未分章";
    lines.push(`## ${chap} · 第 ${i + 1} 题`);
    lines.push("");
    lines.push(`- 错误类型：${String(m.errType ?? "").trim() || "未标注"}`);
    lines.push("");
    lines.push("**题干**");
    lines.push("");
    lines.push(String(m.stem ?? "").trim() || "（空）");
    lines.push("");
    lines.push("**我的答案**");
    lines.push("");
    lines.push(String(m.wrongAnswer ?? "").trim() || "（未作答）");
    lines.push("");
    lines.push("**正确答案**");
    lines.push("");
    lines.push(String(m.correct ?? "").trim() || "（未填写）");
    lines.push("");
    if (m.aiNote && String(m.aiNote).trim()) {
      lines.push("**AI 解析**");
      lines.push("");
      lines.push(String(m.aiNote).trim());
      lines.push("");
    }
  });
  return lines.join("\n");
}

/** 反向：从 selfstudy 拉错题/组卷 → 轻量清洗 → md_hard_lint → tb_build_deliverable */
export async function runExportFromSelfstudy(
  service: TextbookPipelineService,
  args: ExportFromSelfstudyArgs,
  progress: ProgressSink,
  cwd: string,
): Promise<ToolResult> {
  const mode = args.mode;
  if (mode !== "mistakes" && mode !== "exam") {
    return fail("INVALID_ARGS", "mode 必须是 mistakes 或 exam");
  }
  if (mode === "exam" && !args.examId) {
    return fail("INVALID_ARGS", "导出试卷需要 examId");
  }
  const subjectId = (args.subjectId ?? "").trim();
  if (mode === "mistakes" && !subjectId) {
    return fail("INVALID_ARGS", "导出错题本需要 subjectId");
  }
  const client = new SelfstudyClient(service.config.selfstudy);

  // 1) 拉取内容
  progress({ tool: "tb_export_from_selfstudy", phase: "fetch", message: mode === "exam" ? `导出试卷 ${args.examId}` : `拉取错题本 ${subjectId}` });
  let rawMd = "";
  try {
    if (mode === "exam") {
      rawMd = await client.exportExam(String(args.examId), "md", args.which === "answer" ? "answer" : "paper");
    } else {
      const payload = await client.fetchMistakes({
        subject: subjectId,
        chap: args.chap,
        errType: args.errType,
        q: args.q,
        limit: args.limit,
        offset: args.offset,
      });
      rawMd = mistakesToMarkdown(subjectId, payload);
    }
  } catch (error) {
    const info = errInfo(error);
    return fail(info.code, info.message);
  }
  if (!rawMd.trim()) return fail("EMPTY_EXPORT", "selfstudy 返回了空内容");

  // 2) 落盘到输出目录（raw + cleaned）
  const outDirDefault = join(service.config.outputDir, "selfstudy");
  const suffix = mode === "exam" ? `_exam_${safeFileName(String(args.examId))}_${args.which === "answer" ? "answer" : "paper"}` : "_mistakes";
  const outPath = args.out
    ? resolve(cwd, args.out)
    : join(outDirDefault, `${safeFileName(subjectId || "export")}${suffix}.md`);
  const rawPath = outPath.replace(/\.md$/i, "") + ".raw.md";
  try {
    ensureDir(dirname(outPath));
    writeFileSync(outPath, rawMd, "utf-8");
    writeFileSync(rawPath, rawMd, "utf-8");
  } catch (error) {
    return fail("IO_ERROR", `写入导出 Markdown 失败：${error instanceof Error ? error.message : String(error)}`);
  }

  // 3) 轻量清洗（bridge vault2md，输出覆盖到 outPath）
  progress({ tool: "tb_export_from_selfstudy", phase: "clean", message: "轻量语法清洗" });
  let cleanStats: unknown = null;
  try {
    const { json } = await service.runPython(
      "selfstudy_bridge.py",
      ["--mode", "vault2md", "--in", outPath, "--out", outPath],
      { timeoutMs: 2 * 60 * 1000, cwd },
    );
    if (!json || (json as any).ok === false) {
      return fail("BRIDGE_FAILED", `清洗失败：${(json as any)?.message ?? "未知错误"}`, { rawPath });
    }
    cleanStats = (json as any).stats ?? null;
  } catch (error) {
    const info = errInfo(error);
    return fail(info.code, info.message, { rawPath });
  }

  // 4) lint
  progress({ tool: "tb_export_from_selfstudy", phase: "lint", message: "送入 md_hard_lint" });
  const lintRes = await runMdLint(service, { path: outPath }, progress, cwd);
  if (!lintRes.ok) {
    return fail("LINT_FAILED", `导出 Markdown 未通过硬规则检查：${lintRes.message}`, {
      rawPath,
      md: outPath,
      lint: lintRes.data,
    });
  }

  // 5) build（可跳过）
  const target = args.target ?? "docx";
  if (target === "none") {
    return ok(
      { rawPath, md: outPath, cleanStats, lint: lintRes.data, build: null },
      `导出与清洗完成（未构建）：${outPath}`,
    );
  }
  progress({ tool: "tb_export_from_selfstudy", phase: "build", message: `构建交付物（target=${target}）` });
  const buildRes = await runBuildDeliverable(
    service,
    {
      md: outPath,
      target,
      outDir: args.buildOutDir ? resolve(cwd, args.buildOutDir) : undefined,
      skipCom: args.skipCom === true ? true : undefined,
    },
    progress,
    cwd,
  );
  if (!buildRes.ok) {
    return fail("BUILD_FAILED", `交付物构建失败：${buildRes.message}`, {
      rawPath,
      md: outPath,
      lint: lintRes.data,
      build: buildRes.data,
    });
  }
  return ok(
    { rawPath, md: outPath, cleanStats, lint: lintRes.data, build: buildRes.data },
    `导出完成：${outPath}\n${buildRes.message}`,
  );
}
