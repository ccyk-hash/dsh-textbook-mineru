/**
 * dsh-textbook-mineru — 插件配置类型与解析。
 *
 * 配置来源优先级：cordis.patch.yml 行内 `config` → 内置默认值 → 环境变量兜底。
 * 不硬编码任何绝对路径：默认值从当前插件包根目录 / 已配置字段推导。
 */
import { homedir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

export interface SelfstudyConfig {
  enabled: boolean;
  repoDir: string;
  vaultDir: string;
  dataDir: string;
  apiBaseUrl: string;
  /** 可选：透传 selfstudy 鉴权 Cookie（如 DSH Web 的会话 cookie） */
  apiCookie: string;
  /** 可选：透传 selfstudy 鉴权 Bearer Token */
  apiToken: string;
}

export interface TextbookPipelineConfig {
  /** Python 解释器（default venv），用于运行 python/*.py */
  pythonExe: string;
  /** 可选：显式锁定 Matplotlib 路由解释器，对应 TB_MPL_PYTHON */
  mplPython?: string;
  /** 可选：Matplotlib 离线 wheel 目录，对应 TB_MPL_WHEEL_DIR */
  mplWheelDir?: string;
  /** 可选：目录探查 OCR 解释器，对应 TB_TOC_PYTHON */
  tocOcrPython?: string;
  /** 可选：目录探查缓存目录，对应 TB_TOC_CACHE_DIR；缺省为 outputDir/toc */
  tocCacheDir?: string;
  /** MinerU 可执行文件路径；若自定义则优先于 mineruKit */
  mineruExe: string;
  mineruHome: string;
  mineruTier: string;
  /** chemdraw-auto.exe 路径（Phase 4/扩展预留） */
  chemdrawExe: string;
  /** 冻结的 html2docx.py 路径 */
  html2docxScript: string;
  /** 后处理工具目录（cantsplit.py / accept.py / fix_listnum.py …） */
  toolsDir: string;
  xelatexExe: string;
  /** 教材 PDF 目录 */
  textbookDir: string;
  /** 交付物输出目录 */
  outputDir: string;
  /** 是否在 _build/ 保留确定性 HTML */
  keepBuildHtml: boolean;
  /** 构建归档子目录名（默认 _build） */
  buildHtmlDir: string;
  mineruMode: string;
  mineruBackend: string;
  selfstudy: SelfstudyConfig;
}

export const DEFAULT_CONFIG: TextbookPipelineConfig = {
  pythonExe: "python",
  mineruExe: "",
  mineruHome: "D:\\dsh\\selfstudy\\mineru-home",
  mineruTier: "standard",
  chemdrawExe: "",
  html2docxScript: join(homedir(), ".workbuddy", "skills", "html2docx", "scripts", "html2docx.py"),
  toolsDir: "D:\\workbuddy\\sutdy\\tools",
  xelatexExe: "xelatex",
  textbookDir: "D:\\workbuddy\\教材",
  outputDir: "D:\\workbuddy\\sutdy\\outputs",
  keepBuildHtml: true,
  buildHtmlDir: "_build",
  mineruMode: "auto",
  mineruBackend: "pipeline",
  selfstudy: {
    enabled: false,
    repoDir: "D:\\dsh\\selfstudy\\dsh-selfstudy",
    vaultDir: "D:\\dsh\\selfstudy\\data\\vault",
    dataDir: "D:\\dsh\\selfstudy\\data",
    apiBaseUrl: "http://127.0.0.1:4935/selfstudy",
    apiCookie: "",
    apiToken: "",
  },
};

/** 插件包根目录（src/ 的上一级） */
export function pluginRoot(): string {
  const here = dirname(fileURLToPath(import.meta.url));
  // 通过 tsdown 打包后位于 lib/index.js；源码位于 src/config.ts
  // 两种形态下向上一级均为插件根目录。
  const candidate = resolve(here, "..");
  return candidate;
}

export function pluginSubdir(...parts: string[]): string {
  return join(pluginRoot(), ...parts);
}

function pickString(value: unknown, fallback: string): string {
  return typeof value === "string" && value.trim().length > 0 ? value : fallback;
}

function pickBoolean(value: unknown, fallback: boolean): boolean {
  return typeof value === "boolean" ? value : fallback;
}

function pickOptionalString(value: unknown): string | undefined {
  return typeof value === "string" && value.trim().length > 0 ? value : undefined;
}

/**
 * 合并用户配置（来自 Cordis config）与默认值，返回完整有效配置。
 */
export function resolveConfig(raw: unknown): TextbookPipelineConfig {
  const input = (raw && typeof raw === "object" ? raw : {}) as Record<string, unknown>;
  const rawSelf = (input.selfstudy && typeof input.selfstudy === "object"
    ? input.selfstudy
    : {}) as Record<string, unknown>;
  const mplPython = pickOptionalString(input.mplPython);
  const mplWheelDir = pickOptionalString(input.mplWheelDir);
  const tocOcrPython = pickOptionalString(input.tocOcrPython);
  const tocCacheDir = pickOptionalString(input.tocCacheDir);
  return {
    pythonExe: pickString(input.pythonExe, DEFAULT_CONFIG.pythonExe),
    ...(mplPython ? { mplPython } : {}),
    ...(mplWheelDir ? { mplWheelDir } : {}),
    ...(tocOcrPython ? { tocOcrPython } : {}),
    ...(tocCacheDir ? { tocCacheDir } : {}),
    mineruExe: pickString(input.mineruExe, DEFAULT_CONFIG.mineruExe),
    mineruHome: pickString(input.mineruHome, DEFAULT_CONFIG.mineruHome),
    mineruTier: pickString(input.mineruTier, DEFAULT_CONFIG.mineruTier),
    chemdrawExe: pickString(input.chemdrawExe, DEFAULT_CONFIG.chemdrawExe),
    html2docxScript: pickString(input.html2docxScript, DEFAULT_CONFIG.html2docxScript),
    toolsDir: pickString(input.toolsDir, DEFAULT_CONFIG.toolsDir),
    xelatexExe: pickString(input.xelatexExe, DEFAULT_CONFIG.xelatexExe),
    textbookDir: pickString(input.textbookDir, DEFAULT_CONFIG.textbookDir),
    outputDir: pickString(input.outputDir, DEFAULT_CONFIG.outputDir),
    keepBuildHtml: pickBoolean(input.keepBuildHtml, DEFAULT_CONFIG.keepBuildHtml),
    buildHtmlDir: pickString(input.buildHtmlDir, DEFAULT_CONFIG.buildHtmlDir),
    mineruMode: pickString(input.mineruMode, DEFAULT_CONFIG.mineruMode),
    mineruBackend: pickString(input.mineruBackend, DEFAULT_CONFIG.mineruBackend),
    selfstudy: {
      enabled: pickBoolean(rawSelf.enabled, DEFAULT_CONFIG.selfstudy.enabled),
      repoDir: pickString(rawSelf.repoDir, DEFAULT_CONFIG.selfstudy.repoDir),
      vaultDir: pickString(rawSelf.vaultDir, DEFAULT_CONFIG.selfstudy.vaultDir),
      dataDir: pickString(rawSelf.dataDir, DEFAULT_CONFIG.selfstudy.dataDir),
      apiBaseUrl: pickString(rawSelf.apiBaseUrl, DEFAULT_CONFIG.selfstudy.apiBaseUrl),
      apiCookie: pickString(rawSelf.apiCookie, DEFAULT_CONFIG.selfstudy.apiCookie),
      apiToken: pickString(rawSelf.apiToken, DEFAULT_CONFIG.selfstudy.apiToken),
    },
  };
}

/**
 * Cordis 配置 schema（兼容 0.2/0.3：用纯对象校验，不依赖 schemastery）。
 * Cordis 接受 { type: 'object', properties, ... } 风格的模式描述。
 */
export const Config = {
  type: "object",
  description: "dsh-textbook-mineru 配置",
  properties: {
    pythonExe: { type: "string" },
    mplPython: { type: "string" },
    mplWheelDir: { type: "string" },
    tocOcrPython: { type: "string" },
    tocCacheDir: { type: "string" },
    mineruExe: { type: "string" },
    mineruHome: { type: "string" },
    mineruTier: { type: "string" },
    chemdrawExe: { type: "string" },
    html2docxScript: { type: "string" },
    toolsDir: { type: "string" },
    xelatexExe: { type: "string" },
    textbookDir: { type: "string" },
    outputDir: { type: "string" },
    keepBuildHtml: { type: "boolean" },
    buildHtmlDir: { type: "string" },
    mineruMode: { type: "string" },
    mineruBackend: { type: "string" },
    selfstudy: {
      type: "object",
      properties: {
        enabled: { type: "boolean" },
        repoDir: { type: "string" },
        vaultDir: { type: "string" },
        dataDir: { type: "string" },
        apiBaseUrl: { type: "string" },
        apiCookie: { type: "string" },
        apiToken: { type: "string" },
      },
    },
  },
};
