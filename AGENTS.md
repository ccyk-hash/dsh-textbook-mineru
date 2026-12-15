# dsh-textbook-mineru 插件源码维护规范

本文件约束 `dsh/plugins/dsh-textbook-mineru` 仓库的代码、配置、测试与文档修改。
面向操作者的教材工作流在对应工作区 `AGENTS.md`；这里是源码维护与回归底线。

## 五条铁律

1. **核心代码不写死本机路径。** `python/` 与 `src/` 不得硬编码本机盘符或用户目录（如 `C:\Python314`、`D:\dsh\textbook-mineru`、某个用户名目录）。本机解释器、wheel 目录、工具路径由配置文件（`pythonExe`、`mplPython`、`mplWheelDir`、`toolsDir` 等）或环境变量（如 `TB_MPL_PYTHON`、`TB_MPL_WHEEL_DIR`、`TB_MD_DPI`）注入；文档中的本机路径只能作为示例。
2. **Python 能力与 TS 契约同步。** 修改 `textbook_mineru` 或管线脚本的公开函数、CLI 参数/输出 JSON 时，同步检查 TypeScript 工具 schema、`service.ts` 透传、`src/index.ts` 注册与兼容适配；新增 Python-only 辅助模块若经最终裁定不暴露为工具，须在 README/本规范说明其公共入口与限制。
3. **向后兼容。** `tb_md_lint` 的旧 `path` 调用继续等价全量检查（默认 `full`）；新增 `scope="single"` 等为可选项。合并进 `accept` 的审计字段只增不删；现有工具名称、常用参数与返回结构不得静默改名或改变语义。需要显式行为变更时写测试与迁移说明。
4. **写/移动操作先校验、再原子落盘。** 会覆盖或移动输入文件的路径必须先做前置校验/冲突检查（合订编号冲突、缺失/外部图片引用、非法状态等命中即阻断，不留半成品），优先写同目录临时文件再 `os.replace` 原子替换；越过输入目录或可逆归档区时不得破坏输入。状态账本 `textbook_mineru.state_tracker` 为追加/深合并语义，保留未知历史字段与已有跳过记录。
5. **提交前全量回归。** 每次涉及插件公共能力的改动，至少运行全部 Python 单测（`python -m unittest discover -s tests -p "test_*.py" -v`）与 TypeScript 构建/工具回归（`npm run build` 及 `tests/test_*.mjs`）；若受本机运行环境限制无法完成某项，明确报告具体命令/原因，不能以局部测试代替全量。

## U-08 固定裁定（验收依据）

- **不新建 `accept.py`。** 外部脚本 `cfg.toolsDir/accept.py` 不存在时，`deliverable_pipeline` 保留告警并跳过外部探针；内置 `textbook_mineru.docx_audit` 合入 `accept.json` 的 OMML/缺字指标与 `fail` 为权威阻断判据。不要恢复旧脚本依赖，不要把外部脚本缺失单独算作成功或失败。
- **状态账本 `python/textbook_mineru/state_tracker.py`：** 纯标准库，不新增 TS 工具；交付公共函数 `init_state`、`update_batch`、`skip_item`、`load_state`、`validate_state` 与 CLI。更新采用读取后深合并、保留未知字段与历史、同目录临时文件 + `os.replace` 原子写回；`--validate` 校验 `chapter`、`updatedAt`、`gates`、`batches`、`skippedItems`、`deliverables` 等完整性。CLI 的 `--json` 输出需在 Windows 非 UTF-8 管道下仍是合法 JSON（`ensure_ascii=True` 或显式 UTF-8 stdout）。
- **`__init__.py` 懒导出陷阱：** 包顶层 `__getattr__` 导入子模块必须使用 `importlib.import_module(".name", __name__)`；写 `from . import name` 会递归触发自身导致 `RecursionError`。
- **绘图路由：** 核心唯一实现是 `python/textbook_mineru/mpl_runner.py`（顶层仅标准库，不导入 matplotlib）；工作区 `tools/mpl_runner.py` 仅薄封装，不复制路由逻辑。解释器解析顺序：显式参数/环境锁定严格 → 已装 matplotlib 候选 → 离线 wheel ABI 匹配 → 腾讯镜像回退；DSH 内置 Python 兜底，禁止无镜像裸装；使用 `PIP_CONFIG_FILE=os.devnull` 隔离外部 pip.ini。CJK 字体头与原有 `sitecustomize` 链必须保留。
- **文档与验收：** 修改能力同步维护插件 `README.md` 与工作区 `AGENTS.md`。真实第7章任务的全链路验收应在工作副本/隔离目录执行并保留前后快照与报告，不把旧交付当成新链路通过，也不破坏原始产物。运行 `state_tracker` 验证应覆盖新初始化的隔离状态或如实初始化的 `_work` 状态，不伪造历史。

## 常用回归入口

```bash
# 插件根目录
py -3 -m unittest discover -s tests -p "test_*.py" -v
npm run build
node --test tests/test_u04_tools.mjs tests/test_u05_u06_tools.mjs tests/test_u07_tools.mjs

# 工作区薄封装/中文绘图烟雾检查
py -3 tools/mpl_runner.py --resolve-only --json
py -3 tools/mpl_runner.py tools/check_mpl.py
```

测试必须离线可重复，不真实安装 pip 包、不依赖联网 Gemini/浏览器会话；外部渲染器/COM 能力缺失时在报告中显式标注已做与未做项目。
