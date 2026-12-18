/**
 * /textbook 斜杠命令：教材管线入口与状态面板。
 *
 * 子命令（由 Gemini 裁定认可）：
 *   /textbook                        帮助与状态
 *   /textbook books                  列出内置教材注册表
 *   /textbook toc <bookId> [--chapter N] [--verify-offset] [--force] [--engine MODE]
 *   /textbook lint <md> [--figs-dir DIR]
 *   /textbook extract <bookId> <start> <end> [--out DIR] [--next-title T] [--no-crops]
 *   /textbook figs <src> <outDir> [--width-cm N] [--thr N] [--montage]
 *   /textbook build <md> [docx|pdf-from-docx|pdf-xelatex|all] [--out DIR] [--skip-com]
 */
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { pluginSubdir } from "../config.js";
import type { TextbookPipelineService } from "../service.js";
import { runMineruExtract } from "../tools/mineru-extract.js";
import { runTocProbe, formatTocProbeResult } from "../tools/toc-probe.js";
import { runFigPostprocess } from "../tools/fig-process.js";
import { runMdLint } from "../tools/md-lint.js";
import { runBuildDeliverable } from "../tools/build-deliverable.js";
import { runSyncToSelfstudy, runExportFromSelfstudy } from "../tools/selfstudy-sync.js";
import { describeConfigPaths, type ProgressSink } from "../adapters/tools-compat.js";

function tokenize(input: string): string[] {
  const out: string[] = [];
  let current = "";
  let quote: string | null = null;
  for (const ch of input) {
    if (quote) {
      if (ch === quote) quote = null;
      else current += ch;
      continue;
    }
    if (ch === '"' || ch === "'") {
      quote = ch;
      continue;
    }
    if (/\s/.test(ch)) {
      if (current.length > 0) {
        out.push(current);
        current = "";
      }
      continue;
    }
    current += ch;
  }
  if (current.length > 0) out.push(current);
  return out;
}

function takeFlag(tokens: string[], name: string): { value?: string; present: boolean } {
  const idx = tokens.indexOf(name);
  if (idx < 0) return { present: false };
  const value = tokens[idx + 1];
  tokens.splice(idx, value !== undefined ? 2 : 1);
  return { value, present: true };
}

function takeSwitch(tokens: string[], name: string): boolean {
  const idx = tokens.indexOf(name);
  if (idx < 0) return false;
  tokens.splice(idx, 1);
  return true;
}

function readBooks(): Record<string, any> {
  const p = pluginSubdir("config", "books.default.json");
  if (!existsSync(p)) return {};
  try {
    const data = JSON.parse(readFileSync(p, "utf-8"));
    return (data.books && typeof data.books === "object" ? data.books : data) as Record<string, any>;
  } catch {
    return {};
  }
}

function helpText(service: TextbookPipelineService): string {
  const books = Object.keys(readBooks());
  const paths = describeConfigPaths(service.config, existsSync);
  const lines = [
    "textbook-mineru · 教材精讲与 MinerU 流水线",
    "",
    "用法：",
    "  /textbook                                       显示帮助与状态",
    "  /textbook books                                 列出内置教材注册表",
    "  /textbook toc <bookId> [--chapter N] [--verify-offset] [--force] [--engine MODE]  探查目录与页码范围",
    "  /textbook lint <md> [--figs-dir DIR]            Markdown 硬规则预检",
    "  /textbook extract <bookId> <start> <end> [--out DIR] [--next-title T] [--no-crops]",
    "  /textbook figs <src> <outDir> [--width-cm N] [--thr N] [--montage]",
    "  /textbook build <md> [docx|pdf-from-docx|pdf-xelatex|all] [--out DIR] [--skip-com]",
    "  /textbook sync <md> [--subject ID] [--book ID] [--role notes] [--dry-run] [--out DIR] [--no-cards]",
    "  /textbook export mistakes <subjectId> [--out FILE] [--chap C] [--err-type T] [--q K] [--limit N] [--target docx|none]",
    "  /textbook export exam <examId> [--subject ID] [--answer] [--out FILE] [--target docx|none]",
    "",
    `教材：${books.join(", ") || "(未找到 books.default.json)"}`,
    "配置路径：",
    ...paths.map((p) => `  ${p.exists ? "✓" : "✗"} ${p.key}: ${p.path}`),
  ];
  return lines.join("\n");
}

type CommandResult = { kind: "success"; text?: string } | { kind: "error"; text: string };

export async function handleTextbookCommand(
  service: TextbookPipelineService,
  rawInput: string,
  cwd: string,
): Promise<CommandResult> {
  const tokens = tokenize((rawInput ?? "").trim());
  const sub = tokens.shift()?.toLowerCase() ?? "";

  const progress: ProgressSink = (event) => {
    try {
      service.emitProgress(event as any);
    } catch {
      /* ignore */
    }
  };

  try {
    if (sub === "" || sub === "help") {
      return { kind: "success", text: helpText(service) };
    }

    if (sub === "books") {
      const books = readBooks();
      const rows = Object.entries(books).map(([id, b]: [string, any]) => {
        const offset = b.pdfPageOffset ?? 0;
        return `  ${id} — ${b.title ?? ""} (subjectId=${b.subjectId ?? "?"}, offset=+${offset})`;
      });
      return { kind: "success", text: rows.length > 0 ? rows.join("\n") : "未找到内置教材注册表" };
    }

    if (sub === "toc") {
      const chapter = takeFlag(tokens, "--chapter");
      const engine = takeFlag(tokens, "--engine");
      const verifyOffset = takeSwitch(tokens, "--verify-offset");
      const force = takeSwitch(tokens, "--force");
      if (chapter.present && (chapter.value === undefined || chapter.value.startsWith("--") || !chapter.value.trim())) {
        return { kind: "error", text: "--chapter 缺少章节号" };
      }
      if (engine.present && (engine.value === undefined || engine.value.startsWith("--") || !engine.value.trim())) {
        return { kind: "error", text: "--engine 缺少引擎模式" };
      }
      const unknown = tokens.find((token) => token.startsWith("-"));
      if (unknown) return { kind: "error", text: `未知参数：${unknown}` };
      const [bookId, ...extra] = tokens;
      if (!bookId || extra.length > 0) {
        return { kind: "error", text: "用法：/textbook toc <bookId> [--chapter N] [--verify-offset] [--force] [--engine MODE]" };
      }
      let normalizedEngine: "auto" | "bookmark" | "text" | "rapidocr" | undefined;
      if (engine.present) {
        const value = engine.value!.trim().toLowerCase();
        if (!["auto", "bookmark", "text", "rapidocr"].includes(value)) {
          return { kind: "error", text: "--engine 仅支持 auto、bookmark、text、rapidocr" };
        }
        normalizedEngine = value as "auto" | "bookmark" | "text" | "rapidocr";
      }
      const res = await runTocProbe(service, {
        bookId,
        chapter: chapter.present ? chapter.value!.trim() : undefined,
        engine: normalizedEngine,
        verifyOffset,
        force,
      }, progress, cwd);
      return { kind: res.ok ? "success" : "error", text: formatTocProbeResult(res) };
    }

    if (sub === "lint") {
      const figs = takeFlag(tokens, "--figs-dir");
      const path = tokens[0];
      if (!path) return { kind: "error", text: "用法：/textbook lint <md> [--figs-dir DIR]" };
      const res = await runMdLint(service, { path, figsDir: figs.value }, progress, cwd);
      if (!res.ok) {
        const rep = res.data && typeof res.data === "object" ? res.data as Record<string, any> : {};
        const details: string[] = [];
        for (const f of rep.files ?? []) {
          for (const e of f.errors ?? []) details.push(`ERROR ${e}`);
        }
        return { kind: "error", text: `[${res.errorCode}] ${res.message}\n${details.join("\n")}`.trim() };
      }
      const rep = (res.data as any)?.report ?? {};
      return { kind: "success", text: `Lint 通过：ERROR 0，WARN ${rep.warnings ?? 0}` };
    }

    if (sub === "extract") {
      const out = takeFlag(tokens, "--out");
      const nextTitle = takeFlag(tokens, "--next-title");
      const noCrops = takeFlag(tokens, "--no-crops");
      const [bookId, startRaw, endRaw] = tokens;
      const start = Number(startRaw);
      const end = Number(endRaw);
      if (!bookId || !Number.isFinite(start) || !Number.isFinite(end)) {
        return { kind: "error", text: "用法：/textbook extract <bookId> <start> <end> [--out DIR] [--next-title T] [--no-crops]" };
      }
      const res = await runMineruExtract(service, {
        bookId,
        startPrint: start,
        endPrint: end,
        outDir: out.value,
        nextSectionTitle: nextTitle.value,
        verifyCrops: !noCrops.present,
      }, progress);
      if (!res.ok) return { kind: "error", text: `[${res.errorCode}] ${res.message}` };
      const data = res.data as any;
      return { kind: "success", text: `MinerU 解析完成：${data.outDir}\nmarkdown: ${data.markdown ?? "(无)"}` };
    }

    if (sub === "figs") {
      const width = takeFlag(tokens, "--width-cm");
      const thr = takeFlag(tokens, "--thr");
      const montage = takeFlag(tokens, "--montage");
      const [src, outDir] = tokens;
      if (!src || !outDir) {
        return { kind: "error", text: "用法：/textbook figs <src> <outDir> [--width-cm N] [--thr N] [--montage]" };
      }
      const res = await runFigPostprocess(service, {
        src,
        outDir,
        widthCm: width.value !== undefined ? Number(width.value) : undefined,
        thr: thr.value !== undefined ? Number(thr.value) : undefined,
        montage: montage.present,
      }, progress);
      if (!res.ok) return { kind: "error", text: `[${res.errorCode}] ${res.message}` };
      const data = res.data as any;
      return { kind: "success", text: `图精修完成：${data.count ?? "?"} 张 → ${outDir}` };
    }

    if (sub === "build") {
      const out = takeFlag(tokens, "--out");
      const skipCom = takeFlag(tokens, "--skip-com");
      const imgMax = takeFlag(tokens, "--img-max-width");
      const collectionFlag = takeFlag(tokens, "--is-collection");
      const noCollectionFlag = takeFlag(tokens, "--no-collection");
      const [md, maybeTarget] = tokens;
      if (!md) {
        return { kind: "error", text: "用法：/textbook build <md> [docx|pdf-from-docx|pdf-xelatex|all] [--out DIR] [--skip-com]" };
      }
      const target = (maybeTarget ?? "docx") as any;
      const res = await runBuildDeliverable(service, {
        md,
        target,
        outDir: out.value,
        skipCom: skipCom.present,
        isCollection: collectionFlag.present ? true : noCollectionFlag.present ? false : undefined,
        imgMaxWidth: imgMax.value !== undefined ? Number(imgMax.value) : undefined,
      }, progress, cwd);
      if (!res.ok) return { kind: "error", text: `[${res.errorCode}] ${res.message}` };
      const data = res.data as any;
      return { kind: "success", text: `构建完成：${data.target}\n输出目录：${data.outDir}` };
    }

    if (sub === "sync") {
      const subject = takeFlag(tokens, "--subject");
      const book = takeFlag(tokens, "--book");
      const role = takeFlag(tokens, "--role");
      const out = takeFlag(tokens, "--out");
      const dryRun = takeFlag(tokens, "--dry-run");
      const noCards = takeFlag(tokens, "--no-cards");
      const md = tokens[0];
      if (!md) {
        return { kind: "error", text: "用法：/textbook sync <md> [--subject ID] [--book ID] [--role notes] [--dry-run] [--out DIR] [--no-cards]" };
      }
      const res = await runSyncToSelfstudy(service, {
        md,
        subjectId: subject.value,
        bookId: book.value,
        docRole: role.value,
        dryRun: dryRun.present,
        outDir: out.value,
        cards: noCards.present ? false : undefined,
      }, progress, cwd);
      if (!res.ok) return { kind: "error", text: `[${res.errorCode}] ${res.message}` };
      return { kind: "success", text: res.message };
    }

    if (sub === "export") {
      const kind = tokens.shift()?.toLowerCase();
      if (kind !== "mistakes" && kind !== "exam") {
        return { kind: "error", text: "用法：/textbook export mistakes <subjectId> | /textbook export exam <examId>" };
      }
      const subject = takeFlag(tokens, "--subject");
      const out = takeFlag(tokens, "--out");
      const target = takeFlag(tokens, "--target");
      const chap = takeFlag(tokens, "--chap");
      const errType = takeFlag(tokens, "--err-type");
      const q = takeFlag(tokens, "--q");
      const limit = takeFlag(tokens, "--limit");
      const answer = takeFlag(tokens, "--answer");
      const buildOut = takeFlag(tokens, "--build-out");
      const id = tokens[0];
      const exportArgs: Record<string, any> = {
        mode: kind,
        out: out.value,
        target: (target.value ?? "docx") as any,
        buildOutDir: buildOut.value,
      };
      if (kind === "mistakes") {
        if (!id) return { kind: "error", text: "用法：/textbook export mistakes <subjectId> [--out FILE] [--chap C] [--err-type T] [--q K] [--limit N] [--target docx|none]" };
        exportArgs.subjectId = id;
        exportArgs.chap = chap.value;
        exportArgs.errType = errType.value;
        exportArgs.q = q.value;
        if (limit.value !== undefined) exportArgs.limit = Number(limit.value);
      } else {
        if (!id) return { kind: "error", text: "用法：/textbook export exam <examId> [--subject ID] [--answer] [--out FILE] [--target docx|none]" };
        exportArgs.examId = id;
        if (subject.value) exportArgs.subjectId = subject.value;
        exportArgs.which = answer.present ? "answer" : "paper";
      }
      const res = await runExportFromSelfstudy(service, exportArgs as any, progress, cwd);
      if (!res.ok) return { kind: "error", text: `[${res.errorCode}] ${res.message}` };
      return { kind: "success", text: res.message };
    }

    return { kind: "error", text: `未知子命令「${sub}」。输入 /textbook 查看帮助。` };
  } catch (error) {
    return { kind: "error", text: error instanceof Error ? error.message : String(error) };
  }
}
