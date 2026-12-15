#!/usr/bin/env node
/**
 * Integration regressions for the built tb_md_lint / tb_archive_unreferenced_figs
 * tool wrappers.  Run `npm run build` first, then:
 *   node tests/test_u04_tools.mjs
 */
import assert from "node:assert/strict";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import {
  DEFAULT_CONFIG,
  TextbookPipelineService,
  buildToolDefinitions,
  resolveConfig,
} from "../lib/index.js";

const tmp = mkdtempSync(join(tmpdir(), "dsh-u04-tools-"));
try {
  const config = resolveConfig({
    ...DEFAULT_CONFIG,
    selfstudy: { ...DEFAULT_CONFIG.selfstudy, enabled: false },
  });
  const service = new TextbookPipelineService(config);
  const defs = buildToolDefinitions(service);
  const mdTool = defs.find((item) => item.name === "tb_md_lint");
  const archiveTool = defs.find((item) => item.name === "tb_archive_unreferenced_figs");
  assert.ok(mdTool, "tb_md_lint must be registered");
  assert.ok(archiveTool, "tb_archive_unreferenced_figs must be registered");
  assert.ok(Array.isArray(mdTool.parameters.mdPath.type), "mdPath schema accepts string or array");
  assert.equal(archiveTool.parameters.figsDir.required, true);

  const figs = join(tmp, "figs");
  mkdirSync(figs);
  writeFileSync(join(figs, "used.png"), "used");
  writeFileSync(join(figs, "orphan.png"), "orphan");
  const md = join(tmp, "lesson.md");
  const exec = { cwd: tmp };
  const progress = () => {};
  writeFileSync(md, "![used](figs/used.png)\n");

  const full = await mdTool.execute({ mdPath: md, figsDir: "figs" }, exec, progress);
  assert.equal(full.ok, false);
  assert.equal(full.errorCode, "LINT_FAILED");
  // Failure data preserves the historical direct-report shape.
  assert.equal(full.data.scope, "full");
  assert.equal(full.data.errors, 1);

  const single = await mdTool.execute(
    { mdPath: ["lesson.md"], figsDir: "figs", scope: "single" },
    exec,
    progress,
  );
  assert.equal(single.ok, true, JSON.stringify(single));
  assert.equal(single.data.report.errors, 0);
  assert.equal(single.data.report.warnings, 0);
  assert.deepEqual(single.data.report.infos, [{
    rule: "I8_IMAGE_UNREFERENCED_SINGLE",
    message: "image file not referenced in md: orphan.png",
  }]);

  const legacy = await mdTool.execute(
    { path: "lesson.md", figsDir: "figs", scope: "single" },
    exec,
    progress,
  );
  assert.equal(legacy.ok, true, JSON.stringify(legacy));
  assert.equal(legacy.data.path, md);

  // Implicit inference conflicts across directories must surface as E0.
  mkdirSync(join(tmp, "a", "figs"), { recursive: true });
  mkdirSync(join(tmp, "b", "figs"), { recursive: true });
  writeFileSync(join(tmp, "a", "a.md"), "# A\n");
  writeFileSync(join(tmp, "b", "b.md"), "# B\n");
  const ambiguous = await mdTool.execute(
    { mdPath: ["a/a.md", "b/b.md"], scope: "single" },
    exec,
    progress,
  );
  assert.equal(ambiguous.ok, false);
  assert.equal(ambiguous.errorCode, "E0_AMBIGUOUS_FIGS_DIR");

  // Missing reference blocks all moves and leaves the orphan untouched.
  writeFileSync(md, "![used](figs/used.png)\n![missing](figs/missing.png)\n");
  const blocked = await archiveTool.execute(
    { mdPath: "lesson.md", figsDir: "figs" },
    exec,
    progress,
  );
  assert.equal(blocked.ok, false);
  assert.equal(blocked.errorCode, "ARCHIVE_BLOCKED");
  assert.equal(blocked.data.abortedReason, "MISSING_OR_EXTERNAL_REFS_DETECTED");
  assert.equal(blocked.data.moved.length, 0);
  assert.equal(blocked.data.missing.length, 1);
  assert.equal(blocked.data.missing[0].file, md);
  assert.equal(blocked.data.missing[0].line, 2);
  assert.equal(existsSync(join(figs, "orphan.png")), true);
  const archive = join(tmp, "_work", "figs-unref");
  assert.match(readFileSync(join(archive, "missing.txt"), "utf8"), /lesson\.md:2 -> figs\/missing\.png/);
  assert.equal(readFileSync(join(archive, "unused.txt"), "utf8"), "orphan.png\n");

  // Fixing the source allows the archive to proceed.
  writeFileSync(md, "![used](figs/used.png)\n");
  const archived = await archiveTool.execute(
    { mdPath: md, figsDir: "figs" },
    exec,
    progress,
  );
  assert.equal(archived.ok, true, JSON.stringify(archived));
  assert.equal(archived.data.abortedReason, null);
  assert.equal(archived.data.moved.length, 1);
  assert.equal(archived.data.moved[0].from, "figs/orphan.png");
  assert.equal(existsSync(join(figs, "orphan.png")), false);
  assert.equal(readFileSync(join(archive, "orphan.png"), "utf8"), "orphan");

  // Wrapper surfaces explicit archive-location guard.
  const badArchive = await archiveTool.execute(
    { mdPath: md, figsDir: "figs", archiveDir: "figs/archive" },
    exec,
    progress,
  );
  assert.equal(badArchive.ok, false);
  assert.equal(badArchive.errorCode, "E0_ARCHIVE_INSIDE_FIGS");

  console.log("U-04 TS tool integration checks passed");
} finally {
  rmSync(tmp, { recursive: true, force: true });
}
