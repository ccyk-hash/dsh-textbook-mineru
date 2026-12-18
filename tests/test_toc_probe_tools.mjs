#!/usr/bin/env node
/**
 * tb_probe_toc / /textbook toc / TOC configuration regressions.
 * Run `npm run build` first, then `node --test tests/test_toc_probe_tools.mjs`.
 */
import test from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { copyFileSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { basename, delimiter, dirname, join, resolve } from "node:path";
import {
  DEFAULT_CONFIG,
  TextbookPipelineService,
  apply,
  buildToolDefinitions,
  resolveConfig,
} from "../lib/index.js";

const MAKE_FIXTURES = `
import sys
from pathlib import Path
import fitz

root = Path(sys.argv[1])

doc = fitz.open()
lines = [
    "目录",
    "第1章 绪论 ........ 1",
    "1.1 化学基础 ........ 2",
    "第2章 原子结构 ...... 3",
    "2.1 电子云 .......... 4",
    "第3章 化学键 ........ 5",
    "3.1 共价键 .......... 6",
]
for index in range(8):
    page = doc.new_page(width=595, height=842)
    if index == 0:
        page.insert_text((72, 100), "Synthetic Chemistry Textbook", fontsize=20)
        page.insert_text((72, 135), "Offline fixture for local text-layer probe", fontsize=12)
    elif index == 1:
        page.insert_text((80, 90), "Contents", fontsize=20)
        for row, line in enumerate(lines[1:]):
            page.insert_text((80, 150 + row * 34), line, fontname="china-s", fontsize=12)
    else:
        printed = index - 1
        page.insert_text((80, 110), f"Chapter body sample {printed}", fontsize=18)
        page.insert_text((80, 150), f"Printed page {printed} contains ordinary textbook prose.", fontsize=12)
        page.insert_text((290, 805), str(printed), fontsize=11)
doc.save(root / "book.pdf", garbage=3, deflate=True)
doc.set_page_labels([{"startpage": 2, "style": "D", "firstpagenum": 1}])
doc.save(root / "book_with_labels.pdf", garbage=3, deflate=True)
doc.close()

doc = fitz.open()
for index in range(2):
    page = doc.new_page(width=595, height=842)
    page.insert_text((72, 110), f"Ordinary prose page {index + 1}; there is no directory listing here.", fontsize=12)
doc.save(root / "plain.pdf", garbage=3, deflate=True)
doc.close()
`;

test("tb_probe_toc TypeScript integration", async (t) => {
  const tmp = mkdtempSync(join(tmpdir(), "dsh-toc-probe-tools-"));
  try {
    execFileSync("python", ["-c", MAKE_FIXTURES, tmp], { encoding: "utf8" });
    const bookPdf = join(tmp, "book.pdf");
    const plainPdf = join(tmp, "plain.pdf");
    const makeConfig = (overrides = {}) => resolveConfig({
      ...DEFAULT_CONFIG,
      pythonExe: "python",
      textbookDir: tmp,
      outputDir: join(tmp, "out"),
      selfstudy: { ...DEFAULT_CONFIG.selfstudy, enabled: false },
      ...overrides,
    });
    const makeService = (overrides = {}) => new TextbookPipelineService(makeConfig(overrides));

    await t.test("config keeps TOC options optional and passes non-empty values to Python", async () => {
      const defaults = resolveConfig({
        ...DEFAULT_CONFIG,
        selfstudy: { ...DEFAULT_CONFIG.selfstudy, enabled: false },
      });
      assert.equal(defaults.tocOcrPython, undefined);
      assert.equal(defaults.tocCacheDir, undefined);
      const blank = resolveConfig({
        ...DEFAULT_CONFIG,
        tocOcrPython: "   ",
        tocCacheDir: "  ",
      });
      assert.equal(blank.tocOcrPython, undefined);
      assert.equal(blank.tocCacheDir, undefined);
      const configured = resolveConfig({
        ...DEFAULT_CONFIG,
        tocOcrPython: "C:/ocr/python.exe",
        tocCacheDir: "C:/probe-cache",
      });
      assert.equal(configured.tocOcrPython, "C:/ocr/python.exe");
      assert.equal(configured.tocCacheDir, "C:/probe-cache");
      assert.equal(configured.pythonExe, DEFAULT_CONFIG.pythonExe);

      const probe = join(tmp, "env_probe.cjs");
      writeFileSync(probe, [
        'process.stdout.write(JSON.stringify({ python: process.env.TB_TOC_PYTHON ?? null, cache: process.env.TB_TOC_CACHE_DIR ?? null }));',
        "",
      ].join("\n"));
      const service = new TextbookPipelineService(resolveConfig({
        ...DEFAULT_CONFIG,
        pythonExe: process.execPath,
        tocOcrPython: "C:/ocr/python.exe",
        tocCacheDir: "C:/probe-cache",
        selfstudy: { ...DEFAULT_CONFIG.selfstudy, enabled: false },
      }));
      const { json } = await service.runPython(probe, [], { script: probe });
      assert.deepEqual(json, { python: "C:/ocr/python.exe", cache: "C:/probe-cache" });
    });

    await t.test("registration precedes MinerU and schema carries the agreed contract", () => {
      const defs = buildToolDefinitions(makeService());
      assert.equal(defs[0].name, "tb_probe_toc");
      assert.ok(defs.findIndex((item) => item.name === "tb_mineru_extract") > 0);
      const probe = defs[0];
      assert.match(probe.description, /在调用 tb_mineru_extract 之前/);
      assert.match(probe.description, /零费用/);
      assert.match(probe.description, /不调用 MinerU；二选一传 bookId 或 pdfPath/);
      assert.equal(probe.parameters.bookId.required, undefined);
      assert.equal(probe.parameters.pdfPath.required, undefined);
      assert.deepEqual(probe.parameters.engine.enum, ["auto", "bookmark", "text", "rapidocr"]);
      assert.equal(probe.parameters.maxFrontPages.minimum, 1);
      assert.equal(probe.parameters.maxFrontPages.maximum, 200);
      assert.equal(probe.parameters.dpi.minimum, 100);
      assert.equal(probe.parameters.dpi.maximum, 300);
      for (const name of ["verifyOffset", "force"]) {
        assert.equal(probe.parameters[name].type, "boolean");
      }
      assert.equal(typeof probe.execute, "function");
      assert.equal(typeof probe.render, "function");
    });

    await t.test("relative PDF success, chapter range, default cache, and render", async () => {
      const service = makeService();
      const probe = buildToolDefinitions(service)[0];
      const progress = [];
      const first = await probe.execute({ pdfPath: "book.pdf", engine: " TEXT ", chapter: "2" }, { cwd: tmp }, (e) => progress.push(e));
      assert.equal(first.ok, true, JSON.stringify(first));
      const report = first.data;
      assert.equal(report.method, "text_layer");
      assert.equal(report.pdfPageOffset, 2);
      assert.equal(report.cacheHit, false);
      assert.equal(report.bookId, null);
      assert.equal(report.pdfPath, resolve(bookPdf));
      assert.equal(existsSync(report.cachePath), true);
      assert.equal(dirname(report.cachePath), resolve(tmp, "out", "toc"));
      assert.deepEqual(report.chapterRange, {
        chapter: "2", title: "第2章 原子结构", startPrint: 3, endPrint: 4, startPdf: 5, endPdf: 6, effectiveOffset: 2,
      });
      assert.equal(report.entries.length, 2);
      assert.equal(first.message, "目录探查完成（text_layer）：2 条，offset=2。");
      assert.deepEqual(progress, [
        { tool: "tb_probe_toc", phase: "start", message: "探查目录：book.pdf" },
        { tool: "tb_probe_toc", phase: "done", message: "text_layer · 2 条 · offset=2" },
      ]);
      const rendered = probe.render({}, first);
      for (const line of [
        "目录探查完成", "来源：text_layer（缓存命中：否）", "偏移：2", "目录页：2", "条目：2 条",
        "章节 2：print 3-4 / pdf 5-6",
      ]) assert.ok(rendered.split("\n").includes(line), rendered);

      const secondProgress = [];
      const second = await probe.execute({ pdfPath: bookPdf }, { cwd: tmp }, (e) => secondProgress.push(e));
      assert.equal(second.ok, true, JSON.stringify(second));
      assert.equal(second.data.cacheHit, true);
      assert.equal(second.data.entries.length, 6);
      assert.equal(second.message, "目录探查完成（text_layer，命中缓存）：6 条，offset=2。");
      assert.match(secondProgress[1].message, /^text_layer · 6 条 · offset=2$/);
      assert.ok(probe.render({}, second).includes("来源：text_layer（缓存命中：是）"));
    });

    await t.test("both identifiers, normalized engine, limits, and explicit cache directory", async () => {
      const service = makeService({ tocCacheDir: join(tmp, "custom-cache") });
      const probe = buildToolDefinitions(service)[0];
      const progress = [];
      const result = await probe.execute({
        bookId: " pchem_up ", pdfPath: "book.pdf", engine: " TEXT ", maxFrontPages: 200, dpi: 300,
      }, { cwd: tmp }, (e) => progress.push(e));
      assert.equal(result.ok, true, JSON.stringify(result));
      assert.equal(result.data.bookId, "pchem_up");
      assert.equal(result.data.pdfPath, resolve(bookPdf));
      assert.equal(result.data.method, "text_layer");
      assert.equal(result.data.pdfPageOffset, 12, "built-in book registry offset must be retained");
      assert.equal(result.data.cacheHit, false);
      assert.equal(dirname(result.data.cachePath), resolve(tmp, "custom-cache"));
      assert.equal(basename(result.data.cachePath), "pchem_up.toc.json");
      assert.equal(existsSync(result.data.cachePath), true);
      assert.equal(progress[0].message, "探查目录：pchem_up (book.pdf)");
    });

    await t.test("invalid arguments fail before spawning", async () => {
      const probe = buildToolDefinitions(makeService())[0];
      const cases = [
        [{}, "至少提供一个"],
        [{ bookId: "  ", pdfPath: "  " }, "至少提供一个"],
        [{ pdfPath: "book.pdf", engine: "magic" }, "engine 仅支持"],
        [{ pdfPath: "book.pdf", engine: "" }, "engine 仅支持"],
        [{ pdfPath: "book.pdf", maxFrontPages: 0 }, "maxFrontPages"],
        [{ pdfPath: "book.pdf", maxFrontPages: 201 }, "maxFrontPages"],
        [{ pdfPath: "book.pdf", maxFrontPages: 1.5 }, "maxFrontPages"],
        [{ pdfPath: "book.pdf", dpi: 99 }, "dpi"],
        [{ pdfPath: "book.pdf", dpi: 301 }, "dpi"],
        [{ pdfPath: "book.pdf", dpi: 150.5 }, "dpi"],
      ];
      for (const [args, fragment] of cases) {
        const progress = [];
        const result = await probe.execute(args, { cwd: tmp }, (e) => progress.push(e));
        assert.equal(result.ok, false, JSON.stringify(args));
        assert.equal(result.errorCode, "INVALID_ARGS", JSON.stringify(args));
        assert.match(result.message, new RegExp(fragment));
        assert.equal(progress.length, 1);
        assert.equal(progress[0].phase, "fail");
        assert.match(progress[0].message, /^\[INVALID_ARGS\]/);
      }
    });

    await t.test("complete failure reports survive stdout truncation and map to stable errors", async () => {
      const probe = buildToolDefinitions(makeService())[0];

      const notFoundEvents = [];
      const notFound = await probe.execute({ pdfPath: "plain.pdf", engine: "text", maxFrontPages: 2 }, { cwd: tmp }, (e) => notFoundEvents.push(e));
      assert.equal(notFound.ok, false);
      assert.equal(notFound.errorCode, "TOC_NOT_FOUND");
      assert.equal(notFound.message, "未找到有效目录（method=none）");
      assert.equal(notFound.data.status, "not_found");
      assert.deepEqual(notFound.data.entries, []);
      assert.equal(notFoundEvents.at(-1).phase, "fail");
      assert.equal(notFoundEvents.at(-1).message, "[TOC_NOT_FOUND] 未找到有效目录（method=none）");
      const notFoundText = probe.render({}, notFound);
      assert.equal(notFoundText, "[TOC_NOT_FOUND] 未找到有效目录（method=none）\n建议使用 tb_render_preview 查看前部目录页");

      const missingEvents = [];
      const missing = await probe.execute({ pdfPath: "book.pdf", chapter: "99" }, { cwd: tmp }, (e) => missingEvents.push(e));
      assert.equal(missing.ok, false);
      assert.equal(missing.errorCode, "CHAPTER_NOT_FOUND");
      assert.equal(missing.message, "未找到章节「99」");
      assert.equal(missing.data.code, "CHAPTER_NOT_FOUND");
      assert.equal(missing.data.entries.length, 6, "full diagnostic entries must survive error conversion");
      assert.equal(missingEvents.at(-1).message, "[CHAPTER_NOT_FOUND] 未找到章节「99」");
      assert.ok(!probe.render({}, missing).includes("建议使用 tb_render_preview"));

      const partialEvents = [];
      const partial = await probe.execute({ pdfPath: "book_with_labels.pdf", engine: "bookmark", verifyOffset: true }, { cwd: tmp }, (e) => partialEvents.push(e));
      assert.equal(partial.ok, false);
      assert.equal(partial.errorCode, "TOC_PARTIAL");
      assert.equal(partial.message, "目录探查仅部分完成（method=page_labels，0 条）");
      assert.equal(partial.data.status, "partial");
      assert.equal(partial.data.method, "page_labels");
      assert.ok(partial.data.warnings.includes("OFFSET_VERIFY_SKIPPED_NO_ENTRIES"));
      assert.equal(partialEvents.at(-1).phase, "fail");
      assert.equal(partialEvents.at(-1).message, "[TOC_PARTIAL] 目录探查仅部分完成（method=page_labels，0 条）");
      assert.ok(probe.render({}, partial).startsWith("[TOC_PARTIAL] "));
    });

    await t.test("missing RapidOCR returns install guidance without throwing", async () => {
      const shadow = join(tmp, "ocr_shadow");
      mkdirSync(shadow);
      for (const name of ["rapidocr", "rapidocr_onnxruntime"]) {
        writeFileSync(join(shadow, `${name}.py`), 'raise ModuleNotFoundError("simulated missing local OCR")');
      }
      const previous = process.env.PYTHONPATH;
      process.env.PYTHONPATH = [shadow, previous].filter(Boolean).join(delimiter);
      try {
        const probe = buildToolDefinitions(makeService())[0];
        const progress = [];
        const result = await probe.execute({ pdfPath: "plain.pdf", engine: "rapidocr" }, { cwd: tmp }, (e) => progress.push(e));
        assert.equal(result.ok, false, JSON.stringify(result));
        assert.equal(result.errorCode, "TOC_OCR_UNAVAILABLE");
        assert.equal(result.message, "未安装轻量本地 OCR 依赖（rapidocr_onnxruntime / rapidocr），无法探查扫描版目录。请运行：python -m pip install -i https://mirrors.cloud.tencent.com/pypi/simple rapidocr_onnxruntime onnxruntime");
        assert.equal(result.data.code, "TOC_OCR_UNAVAILABLE");
        assert.equal(result.data.exitCode, 3);
        assert.deepEqual(progress, [
          { tool: "tb_probe_toc", phase: "start", message: "探查目录：plain.pdf" },
          { tool: "tb_probe_toc", phase: "fail", message: `[TOC_OCR_UNAVAILABLE] ${result.message}` },
        ]);
        assert.equal(probe.render({}, result), `[TOC_OCR_UNAVAILABLE] ${result.message}`);
      } finally {
        if (previous === undefined) delete process.env.PYTHONPATH;
        else process.env.PYTHONPATH = previous;
      }
    });

    await t.test("/textbook toc exposes parsing errors and keeps boolean flags position-independent", async () => {
      let registered;
      const ctx = {
        provide() {},
        inject(names, callback) {
          if (!names.includes("commands")) return;
          callback({
            commands: {
              register(definition) {
                registered = definition;
                return () => {};
              },
            },
            effect() {},
          });
        },
        logger: { info() {}, warn() {} },
      };
      apply(ctx, makeConfig());
      assert.ok(registered, "/textbook must register a command");
      assert.match(registered.description, /toc/);
      assert.match(registered.input.hint, /toc <bookId>.*--engine/);
      const invoke = (rawInput) => registered.handler({ rawInput, cwd: tmp });

      const errors = [
        ["toc", "用法：/textbook toc"],
        ["toc --force", "用法：/textbook toc"],
        ["toc book extra", "用法：/textbook toc"],
        ["toc book --chapter", "--chapter 缺少章节号"],
        ["toc book --chapter --force", "--chapter 缺少章节号"],
        ["toc book --engine", "--engine 缺少引擎模式"],
        ["toc book --engine --force", "--engine 缺少引擎模式"],
        ["toc book --engine magic", "--engine 仅支持 auto、bookmark、text、rapidocr"],
        ["toc book --bogus", "未知参数：--bogus"],
        ["toc book --chapter=2", "未知参数：--chapter=2"],
        ["toc --force --verify-offset --engine magic book", "--engine 仅支持"],
        ["toc --verify-offset --force --chapter 2 --engine magic book", "--engine 仅支持"],
      ];
      for (const [rawInput, fragment] of errors) {
        const result = await invoke(rawInput);
        assert.equal(result.kind, "error", rawInput);
        assert.ok(result.text.includes(fragment), `${rawInput} -> ${result.text}`);
      }
      const registry = JSON.parse(readFileSync(new URL("../config/books.default.json", import.meta.url), "utf8"));
      copyFileSync(bookPdf, join(tmp, registry.books.pchem_up.file));
      const success = await invoke("toc --force --engine text --chapter 2 pchem_up");
      assert.equal(success.kind, "success", success.text);
      assert.match(success.text, /目录探查完成/);
      assert.match(success.text, /来源：text_layer/);
      assert.match(success.text, /章节 2：print 3-4 \/ pdf 15-16/);
      assert.equal(success.text.includes("缓存命中：否"), true);
      const help = await invoke("help");
      assert.equal(help.kind, "success");
      assert.match(help.text, /\/textbook toc <bookId> \[--chapter N\]/);
    });
  } finally {
    rmSync(tmp, { recursive: true, force: true });
  }
});
