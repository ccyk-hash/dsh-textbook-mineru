#!/usr/bin/env node
/**
 * Integration regressions for the built U-05/U-06 tools:
 *   tb_render_preview, document_render, tb_merge_chapters, and the
 *   tb_mineru_extract next-chapter warning passthrough.
 *
 * Run `npm run build` first, then: node tests/test_u05_u06_tools.mjs
 */
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  renameSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import {
  DEFAULT_CONFIG,
  TextbookPipelineService,
  buildToolDefinitions,
  resolveConfig,
} from "../lib/index.js";

const tmp = mkdtempSync(join(tmpdir(), "dsh-u05-u06-tools-"));
try {
  const config = resolveConfig({
    ...DEFAULT_CONFIG,
    selfstudy: { ...DEFAULT_CONFIG.selfstudy, enabled: false },
  });
  const service = new TextbookPipelineService(config);
  const defs = buildToolDefinitions(service);
  const byName = (name) => defs.find((item) => item.name === name);

  const renderTool = byName("tb_render_preview");
  const aliasTool = byName("document_render");
  const mergeTool = byName("tb_merge_chapters");
  const mineruTool = byName("tb_mineru_extract");
  assert.ok(renderTool, "tb_render_preview must be registered");
  assert.ok(aliasTool, "document_render alias must be registered");
  assert.ok(mergeTool, "tb_merge_chapters must be registered");
  assert.ok(mineruTool, "tb_mineru_extract must remain registered");
  assert.ok(Array.isArray(renderTool.parameters.pages.type), "pages accepts array or string");
  assert.equal(mergeTool.parameters.inputs.required, true);
  assert.equal(mergeTool.parameters.outputPath.required, true);
  assert.equal(mergeTool.parameters.renumber.type, "boolean");

  const exec = { cwd: tmp };
  const progress = () => {};
  const resultSink = [];
  const progressSink = (item) => resultSink.push(item);

  // ---------------------------------------------------------------------
  // U-05: render a real multi-page PDF through the registered tool.
  // ---------------------------------------------------------------------
  const pdf = join(tmp, "sample.pdf");
  const makePdf = [
    "import sys, pymupdf",
    "doc = pymupdf.open()",
    "for text in ('page one', 'page two'):",
    "    page = doc.new_page(width=144, height=72)",
    "    page.insert_text((8, 28), text, fontsize=10)",
    "doc.save(sys.argv[1])",
    "doc.close()",
  ].join("\n");
  execFileSync("python", ["-c", makePdf, pdf], { stdio: "pipe" });

  const rendered = await renderTool.execute(
    { filePath: "sample.pdf", outDir: "rendered", pages: [1, 2], dpi: 72 },
    exec,
    progressSink,
  );
  assert.equal(rendered.ok, true, JSON.stringify(rendered));
  const renderDir = join(tmp, "rendered", "_build", "render");
  assert.deepEqual(rendered.data.renderedFiles, [
    resolve(renderDir, "p001_dpi72.png"),
    resolve(renderDir, "p002_dpi72.png"),
  ]);
  assert.deepEqual(rendered.data.renderedPages, [
    { page: 1, path: resolve(renderDir, "p001_dpi72.png"), dpi: 72 },
    { page: 2, path: resolve(renderDir, "p002_dpi72.png"), dpi: 72 },
  ]);
  assert.equal(rendered.data.pdfPath, resolve(pdf));
  assert.equal(rendered.data.renderDir, resolve(renderDir));
  for (const file of rendered.data.renderedFiles) {
    assert.equal(existsSync(file), true, `missing rendered PNG: ${file}`);
    assert.equal(readFileSync(file).subarray(0, 8).toString("hex"), "89504e470d0a1a0a");
  }
  // If PyMuPDF leaked the PDF handle, renameSync would fail on Windows.
  const renamedPdf = join(tmp, "sample-renamed.pdf");
  renameSync(pdf, renamedPdf);
  assert.match(
    renderTool.render({}, rendered),
    /预览渲染完成：2 页/,
  );

  // Legacy alias `path`, single-page string range, and explicit outDir.
  const aliasResult = await aliasTool.execute(
    { path: "sample-renamed.pdf", outDir: "alias-rendered", pages: "2", dpi: 96 },
    exec,
    progressSink,
  );
  assert.equal(aliasResult.ok, true, JSON.stringify(aliasResult));
  assert.deepEqual(aliasResult.data.renderedFiles, [
    resolve(tmp, "alias-rendered", "_build", "render", "p002_dpi96.png"),
  ]);
  assert.equal(resultSink.filter((item) => item.phase === "done").length, 2);

  // Wrapper surfaces Python JSON error codes/messages instead of throwing.
  const badDpi = await renderTool.execute(
    { filePath: "sample-renamed.pdf", dpi: 71 },
    exec,
    progress,
  );
  assert.equal(badDpi.ok, false);
  assert.equal(badDpi.errorCode, "E_INVALID_DPI");
  assert.match(badDpi.message, /72.*600/);
  const badPages = await renderTool.execute(
    { filePath: "sample-renamed.pdf", pages: [9] },
    exec,
    progress,
  );
  assert.equal(badPages.ok, false);
  assert.equal(badPages.errorCode, "E_PAGE_OUT_OF_RANGE");
  const missing = await renderTool.execute({ filePath: "not-here.pdf" }, exec, progress);
  assert.equal(missing.ok, false);
  assert.equal(missing.errorCode, "E_FILE_NOT_FOUND");

  // ---------------------------------------------------------------------
  // U-06: chapter merge, conflict blocking, and explicit renumber.
  // ---------------------------------------------------------------------
  writeFileSync(join(tmp, "batch1.md"), [
    "# 第一章 起始",
    "## 一、节",
    "### （一）小节",
    "#### 1. 条目",
    ":::note 本批覆盖",
    "内部元数据",
    ":::",
    ":::note",
    "教学正常提示",
    ":::",
    "",
  ].join("\n"));
  writeFileSync(join(tmp, "batch2.md"), [
    "# 第二章 后续",
    "## 一、新章首节",
    "### （一）新节",
    "#### 1. 新条目",
    "",
  ].join("\n"));

  const merged = await mergeTool.execute(
    { inputs: ["batch1.md", "batch2.md"], outputPath: "merged/book.md" },
    exec,
    progressSink,
  );
  assert.equal(merged.ok, true, JSON.stringify(merged));
  assert.equal(merged.data.ok, true);
  assert.equal(merged.data.mergedFiles, 2);
  assert.equal(merged.data.strippedNoteBlocks, 1);
  assert.deepEqual(merged.data.renumbered, []);
  const mergedPath = join(tmp, "merged", "book.md");
  assert.equal(merged.data.outputPath, resolve(mergedPath));
  const mergedText = readFileSync(mergedPath, "utf8");
  assert.equal(mergedText.includes("内部元数据"), false);
  assert.equal(mergedText.includes("本批覆盖"), false);
  assert.equal(mergedText.includes(":::note\n教学正常提示\n:::"), true);
  assert.match(mergedText, /# 第二章 后续\n## 一、新章首节/);
  assert.match(mergeTool.render({}, merged), /章节合并完成：2 个分片/);

  writeFileSync(join(tmp, "duplicate.md"), "# 第一章 重复\n");
  const blockedOut = join(tmp, "blocked.md");
  const blocked = await mergeTool.execute(
    { inputs: ["batch1.md", "duplicate.md"], outputPath: blockedOut },
    exec,
    progress,
  );
  assert.equal(blocked.ok, false);
  assert.equal(blocked.errorCode, "E_CHAPTER_MERGE_CONFLICT");
  assert.equal(Array.isArray(blocked.data.conflicts), true);
  assert.equal(blocked.data.conflicts[0].level, "H1");
  assert.equal(blocked.data.conflicts[0].kind, "duplicate");
  assert.equal(existsSync(blockedOut), false, "conflict must not leave a partial output");
  assert.match(mergeTool.render({}, blocked), /行 8｜H1｜duplicate/);

  writeFileSync(join(tmp, "renumber1.md"), "# 第五章 甲\n## 三、节\n");
  writeFileSync(join(tmp, "renumber2.md"), "# 第九章 乙\n");
  const renumberOut = join(tmp, "renumbered.md");
  const renumbered = await mergeTool.execute(
    { inputs: ["renumber1.md", "renumber2.md"], outputPath: renumberOut, renumber: true },
    exec,
    progress,
  );
  assert.equal(renumbered.ok, true, JSON.stringify(renumbered));
  assert.equal(renumbered.data.conflicts.length, 0);
  assert.equal(renumbered.data.renumbered.length, 3);
  const renumberedText = readFileSync(renumberOut, "utf8");
  assert.match(renumberedText, /# 第一章 甲\n## 一、节\n# 第二章 乙/);
  assert.equal(readFileSync(join(tmp, "renumber1.md"), "utf8"), "# 第五章 甲\n## 三、节\n");

  const overlapping = await mergeTool.execute(
    { inputs: ["renumber1.md"], outputPath: "renumber1.md" },
    exec,
    progress,
  );
  assert.equal(overlapping.ok, false);
  assert.equal(overlapping.errorCode, "E_OUTPUT_IS_INPUT");

  // ---------------------------------------------------------------------
  // U-06: tb_mineru_extract reads manifest.detectedNextChapter and appends
  // an automatic warning without introducing a parallel top-level field.
  // ---------------------------------------------------------------------
  const fakeOut = join(tmp, "mineru-fake");
  mkdirSync(fakeOut, { recursive: true });
  writeFileSync(join(fakeOut, "markdown.md"), "# 第1章 主章\n正文\n");
  const fakeManifest = {
    bookId: "demo",
    source: "test-fixture",
    detectedNextChapter: { title: "第2章 下一章", line: 12, pdfPage: 5 },
  };
  writeFileSync(join(fakeOut, "manifest.json"), JSON.stringify(fakeManifest));
  const fakeService = {
    config: service.config,
    runPython: async () => ({
      result: null,
      json: null,
      events: [{ event: "done", outDir: fakeOut }],
    }),
  };
  const fakeMineruTool = buildToolDefinitions(fakeService).find((item) => item.name === "tb_mineru_extract");
  const extracted = await fakeMineruTool.execute(
    { bookId: "demo", startPrint: 1, endPrint: 1, outDir: fakeOut },
    exec,
    progress,
  );
  assert.equal(extracted.ok, true, JSON.stringify(extracted));
  assert.deepEqual(extracted.data.detectedNextChapter, fakeManifest.detectedNextChapter);
  assert.deepEqual(extracted.data.warnings, [
    "检测到下一章边界标题「第2章 下一章」（markdown 第 12 行 / 原 PDF 第 5 页），写作时请在此标题前截断。",
  ]);
  assert.equal("chapterBoundaryWarnings" in extracted.data, false);
  assert.match(fakeMineruTool.render({}, extracted), /检测到下一章边界标题「第2章 下一章」/);

  // Fallback detection has line:null: only the original PDF page is reported.
  writeFileSync(join(fakeOut, "manifest.json"), JSON.stringify({
    ...fakeManifest,
    detectedNextChapter: { title: "第3章 回退命中", line: null, pdfPage: 7 },
  }));
  const fallback = await fakeMineruTool.execute(
    { bookId: "demo", startPrint: 1, endPrint: 1, outDir: fakeOut },
    exec,
    progress,
  );
  assert.equal(fallback.ok, true);
  assert.deepEqual(fallback.data.warnings, [
    "检测到下一章边界标题「第3章 回退命中」（原 PDF 第 7 页），写作时请在此标题前截断。",
  ]);

  // No boundary: explicit null is passed through with an empty warnings array.
  writeFileSync(join(fakeOut, "manifest.json"), JSON.stringify({
    ...fakeManifest,
    detectedNextChapter: null,
  }));
  const none = await fakeMineruTool.execute(
    { bookId: "demo", startPrint: 1, endPrint: 1, outDir: fakeOut },
    exec,
    progress,
  );
  assert.equal(none.ok, true);
  assert.equal(none.data.detectedNextChapter, null);
  assert.deepEqual(none.data.warnings, []);

  console.log("U-05 / U-06 TS tool integration checks passed");
} finally {
  rmSync(tmp, { recursive: true, force: true });
}
