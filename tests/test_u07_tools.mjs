#!/usr/bin/env node
/**
 * U-07 integration regressions for built plugin:
 * - optional mplPython / mplWheelDir config fields
 * - TextbookPipelineService.runPython automatic TB_MPL_* env passthrough
 * - Python CLI --resolve-only --json contract from built source
 *
 * Run `npm run build` first, then: node tests/test_u07_tools.mjs
 */
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import {
  DEFAULT_CONFIG,
  TextbookPipelineService,
  resolveConfig,
} from "../lib/index.js";

const here = dirname(fileURLToPath(import.meta.url));
const pluginRoot = resolve(here, "..");
const tmp = mkdtempSync(join(tmpdir(), "dsh-u07-tools-"));
try {
  const plain = resolveConfig({ ...DEFAULT_CONFIG });
  assert.equal(plain.mplPython, undefined);
  assert.equal(plain.mplWheelDir, undefined);

  const configured = resolveConfig({
    ...DEFAULT_CONFIG,
    mplPython: "C:/fixture/python.exe",
    mplWheelDir: "C:/fixture/mpl_wheels",
  });
  assert.equal(configured.mplPython, "C:/fixture/python.exe");
  assert.equal(configured.mplWheelDir, "C:/fixture/mpl_wheels");

  // A real child process proves service.runPython forwards the optional fields.
  const envProbe = join(tmp, "env_probe.cjs");
  writeFileSync(
    envProbe,
    [
      "const value = {",
      "  mplPython: process.env.TB_MPL_PYTHON ?? null,",
      "  mplWheelDir: process.env.TB_MPL_WHEEL_DIR ?? null,",
      "  utf8: process.env.PYTHONUTF8,",
      "};",
      "console.log(JSON.stringify(value));",
    ].join("\n"),
    "utf8",
  );
  const service = new TextbookPipelineService(
    resolveConfig({
      ...DEFAULT_CONFIG,
      pythonExe: process.execPath,
      mplPython: "C:/fixture/locked-python.exe",
      mplWheelDir: "C:/fixture/wheels",
    }),
  );
  const { json } = await service.runPython("env_probe.cjs", [], {
    script: envProbe,
    cwd: tmp,
  });
  assert.deepEqual(json, {
    mplPython: "C:/fixture/locked-python.exe",
    mplWheelDir: "C:/fixture/wheels",
    utf8: "1",
  });

  const output = execFileSync(
    "python",
    ["-m", "textbook_mineru.mpl_runner", "--resolve-only", "--json"],
    {
      cwd: pluginRoot,
      env: { ...process.env, PYTHONPATH: join(pluginRoot, "python") },
      encoding: "utf8",
    },
  );
  const routed = JSON.parse(output.trim());
  assert.equal(routed.ok, true);
  assert.ok(routed.python);
  assert.ok(routed.mplVersion);
  assert.ok(["resolved", "installed_offline", "installed_mirror"].includes(routed.source));
  console.log(`U07 tools regression OK: ${JSON.stringify(routed)}`);
} finally {
  rmSync(tmp, { recursive: true, force: true });
}
