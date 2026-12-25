# Offline Merge Auditor — QGIS 插件

> 面向 QGIS 3.34+（兼容 4.x）的离线编辑合并审计工具：把离线编辑过的 GeoPackage 副本（`.gpkg-diff` + `.meta.json`）**可审计、可解释、可回滚**地合回母版 GeoPackage。当前版本 **1.0.0（首个正式版）**。

插件包位于 `offline_merge_auditor/`，可直接打包上传到 QGIS 官方插件库（plugins.qgis.org）。

## 功能总览

- **两种合并模式**：母版未变时自动二元合并（副本 vs 母版）；母版已变时用保存的 Base 快照做三元合并（`geodiff.rebase`）。元数据缺失时降级为二元合并并给出明确警告。
- **五类冲突识别**：属性冲突（`attr`）、几何冲突（`geom`）、删除/编辑冲突（`delete_edit`）、并发插入（`concurrent_insert`）、可能的静默断链（`silent_break`，**基于字段命名约定的启发式提醒，不承诺 100% 召回**）。
- **裁决窗口**：冲突列表 + Base/Ours/Theirs 空间对比 + 属性差异表 + 悬停影响预览 + 手动值输入。
- **画布内裁决**：`MergeAdjudicationMapTool` 叠加显示冲突要素，迷你卡支持键盘 `1`（采用 ours）/`2`（采用 theirs）/`3`（两者保留，仅并发插入）/`0`（暂缓）/`D`（详情）。
- **批量规则面板**：按冲突类型 + 字段 + 值条件筛选，**必须先预览匹配项**，只对预览出的冲突批量应用，规则记入账本。
- **引导模式**：逐步解释每条冲突的来龙去脉与每个选择的后果。
- **强制备份 + 原子执行**：执行前 stale 校验、重新计算合并、生成 `master_backup_<timestamp>.gpkg`（SHA-256 校验）、写入母版、写入 `merge_ledger.sqlite`；任何一步失败母版保持不变或自动从备份恢复。
- **时间线与会话级回滚**：查看所有会话与状态（`applied` / `rolled_back` / `failed_constraint` / `failed` / `invalidated`），按**会话**回滚（不是操作级撤销）；后续会话标记为 `invalidated`；母版被外部修改时要求确认并先写 `master_before_rollback_*.gpkg` 安全备份。
- **暂缓项与后续会话**：暂缓项可在时间线拾起为新会话，母版相关取值漂移时拒绝（`DEFERRED_STALE`）。
- **合并后影响热力层**：按操作类型着色的只读记忆图层（插入/属性更新/几何更新/删除），删除要素取自备份。
- **审计报告**：自包含 HTML（内嵌 base64 PNG 空间快照、严格 CSP、无脚本无外链）、JSON 会话包、SQLite 账本一致副本。
- **内置说明书**：插件菜单与面板/裁决窗口的 **Help** 按钮打开离线双语文档（English / 简体中文），无需联网。
- **合并引擎**：优先 `pygeodiff`（MIT，本地计算、无网络）；不可用时回退到系统 `geodiff` CLI；都不可用时面板显示安装引导卡片，不静默失败。

### 环境变量

| 变量 | 作用 |
| --- | --- |
| `OFFLINE_MERGE_AUDITOR_BACKEND` | `auto`（默认） / `pygeodiff` / `cli`；非法值会报 `BACKEND_UNAVAILABLE` |
| `OFFLINE_MERGE_AUDITOR_GEODIFF` | 指定 `geodiff` 可执行文件路径（CLI 回退时使用） |

### 与同类工具的边界

本插件只负责“离线副本回到母版后的合并与审计”，不做数据导出、移动端编辑或同步。与 QGIS **Offline Editing**（同步覆盖、无冲突检测）、**Mergin Maps / QFieldSync**（云端协同）、**RecoverLand**、**GeoLineage**、**NextGIS Connect**、**Tissot / LayerDiffViewer** 的定位差异已写入 `metadata.txt` 的 `about` 字段与界面提示。

### v1 限制

- 仅支持 GeoPackage（不做 PostGIS 或其他数据库后端）。
- 三元合并要求创建变更集时由本插件保存在母版旁的 Base 快照。
- 不自动融合几何冲突（只能选边或暂缓）。
- 撤销为会话级，不是操作级。
- 不做跨会话实时协作。
- `silent_break` 是启发式警告（仅检查命名类似 `fid / *_id / *_fid / parent / *_ref` 的字段），不能替代数据库约束检查。

## 安装与使用

1. 在 QGIS 中通过“插件 → 管理并安装插件 → 从 ZIP 安装”选择 `dist/offline_merge_auditor-1.0.0.zip`，或把 `offline_merge_auditor/` 复制到 QGIS 插件目录。
2. 确保运行 QGIS 的 Python 环境中可用 `pygeodiff`（推荐）或 PATH 中存在 `geodiff`。若均不可用，面板顶部会出现引导卡片，按提示安装后点击 “Re-check engine”。
3. 打开面板（工具栏图标或菜单 **Plugins → Offline Merge Auditor**）：
   - 选择母版 GeoPackage；
   - 添加 `.gpkg-diff`（可连同同名 `.meta.json`）或 `.meta.json`；
   - 如手头只有离线副本 GeoPackage，可用 “Create changeset…” 从“母版 + 离线副本”生成变更集与 Base 快照；
   - **Analyze** → 查看预检卡片与冲突摘要 → 打开裁决窗口、画布模式、批量规则或引导模式完成裁决 → **Review & execute…**；
   - 完成后可查看账本/报告、导出 HTML/JSON/SQLite、打开合并后影响图层，或到 **Timeline & rollback** 回滚会话、拾起暂缓项。
4. 任何界面页面都可以点击 **Help** 打开内置中英文说明书。

### 测试

在普通 Python（无 QGIS）下运行核心与安全/打包测试：

```bash
python -m pytest offline_merge_auditor/tests -q
# 57 passed, 1 skipped（QGIS 界面测试在无 qgis 模块时自动跳过）
```

在 QGIS 自带的 Python 环境中运行全部测试（含离屏界面集成测试）：

```bat
set QT_QPA_PLATFORM=offscreen
python-qgis-ltr.bat -m pip install pytest   :: 仅测试时需要；QGIS 默认环境不带 pytest
python-qgis-ltr.bat -m pytest offline_merge_auditor/tests -q
```

> 本机 QGIS 3.44.14 环境未安装 pytest，开发时将其装在插件目录之外的临时目录 `_scratch/qgis_pytest`，通过 `_scratch/run_ui_tests.py` 运行；这两个路径不在插件与上传包内。
> 实测：QGIS 3.44.14（Python 3.12 / Qt 5.15）离屏环境下 **70 passed**。

### 打包

```bash
python package_plugin.py            # 生成 dist/offline_merge_auditor-1.0.0.zip
python package_plugin.py --check    # 仅校验源码与已有压缩包
```

打包脚本会校验：必需文件齐全、目录名 ASCII、无 `LICENSE.*` 扩展名、`metadata.txt` 可被 `configparser` 解析且必填字段非空、版本与 `core/version.py` 一致、`icon=icon.png` 且图标为真实 PNG、无直接 `PyQt5/PyQt6/PySide` 导入、无 `__pycache__`/`.gitignore`/运行期数据（`.gpkg`/`.sqlite` 等）残留；压缩包根目录只有 `offline_merge_auditor/`。

## 发布信息确认

`offline_merge_auditor/metadata.txt` 已填入维护者信息（`author=wangmaoqiang`、`email=3420251825@qq.com`）及仓库地址（`https://github.com/wangmaoqiang/offline-merge-auditor`），并设置 `experimental=False`、`version=1.0.0`。**如果实际仓库地址或发布账号不同，请在上传前修改**；每次重新上传必须递增 `version`（并保持 `core/version.py` 与 `__init__.py` 同步，再重新运行 `python package_plugin.py`）。完整检查项见 [docs/UPLOAD_CHECKLIST.md](docs/UPLOAD_CHECKLIST.md)。

## 文档

- [docs/UPLOAD_CHECKLIST.md](docs/UPLOAD_CHECKLIST.md) — 上传官方插件库检查清单
- [docs/SECURITY_AND_QA_REPORT.md](docs/SECURITY_AND_QA_REPORT.md) — 安全审查、测试结果与本次集成测试发现并修复的问题
- `offline_merge_auditor/resources/help/manual_en.html` / `manual_zh.html` — 插件内置英文/中文说明书

## 许可

MIT，见 `offline_merge_auditor/LICENSE`（包含对 `pygeodiff` 的第三方声明）。
