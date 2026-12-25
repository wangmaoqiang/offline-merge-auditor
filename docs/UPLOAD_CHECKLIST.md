# 上传 plugins.qgis.org 检查清单（v1.0.0 正式版）

构建产物：`dist/offline_merge_auditor-1.0.0.zip`（35 个条目，172,990 bytes，SHA-256 `078f22a5f02fd96f7d0ef77d66e0992468cc16dc6f9224a60c46b3ee04bef871`）。
上传地址：<https://plugins.qgis.org/plugins/add/>（支持 GitHub / GitLab / Google 账号登录，无需单独注册 OSGeo ID）。

## 1. 上传前确认

- [x] **作者与邮箱**：`author=wangmaoqiang`、`email=3420251825@qq.com`（已替换早期占位值）。
- [ ] **仓库地址**：`tracker`、`repository`、`homepage` 当前为 `https://github.com/wangmaoqiang/offline-merge-auditor`（及 `/issues`）。上传前请确认该 GitHub 仓库已创建且可公开访问；如实际地址不同，请修改 `metadata.txt` 后重新打包。
- [x] **正式版标记**：`version=1.0.0`、`experimental=False`、`deprecated=False`。
- [x] **版本唯一且一致**：`metadata.txt` 的 `version`、`core/version.py` 的 `PLUGIN_VERSION`、`__init__.py` 的 `version` 与压缩包文件名均为 `1.0.0`。**每次重新上传必须提升版本号（如 1.0.1、1.1.0）**，同步四处后重新运行 `python package_plugin.py`。
- [ ] **构建产物重新生成**：修改任何插件内文件后，重新执行 `python package_plugin.py`，确认输出 `Validation: OK`；不要直接手动改 zip。
- [ ] **pygeodiff 依赖策略**：本包**未内嵌** `pygeodiff` 二进制（插件通过 `import pygeodiff` 使用运行环境中的包，并在缺失时回退系统 `geodiff` CLI）。用户需在 QGIS Python 环境中 `pip install pygeodiff`（界面引导卡片会给出命令），或安装 `geodiff` 并可选设置 `OFFLINE_MERGE_AUDITOR_GEODIFF`、`OFFLINE_MERGE_AUDITOR_BACKEND`。请在仓库 README/issue 中保留此说明；若官方审核对二进制依赖有疑问，以上述策略与 `metadata.txt` 的 `about` 描述回复。

## 2. 官方仓库硬性规则自检（已由 `package_plugin.py` 自动校验）

- [x] zip 根目录为唯一文件夹 `offline_merge_auditor/`，无多余顶层文件。
- [x] `metadata.txt` 位于根目录，`[general]` 含 `name / email / author / qgisMinimumVersion / qgisMaximumVersion / description / about / version / tracker / repository / category / icon` 等字段；`about` 为单行（`configparser` 与 QGIS 均可解析），包含与 Offline Editing、Mergin Maps/QFieldSync、RecoverLand、GeoLineage、NextGIS Connect、Tissot/LayerDiffViewer 的差异说明，以及 `pygeodiff`/CLI 回退、`silent_break` 启发式“不承诺 100% 召回”、v1 限制与中文说明。
- [x] `qgisMinimumVersion=3.34`、`qgisMaximumVersion=4.0`、`category=Database`、`experimental=False`、`deprecated=False`、`icon=icon.png`（`supportsQt6` 已被官方弃用，已移除）。
- [x] `LICENSE` 无扩展名（MIT，含 pygeodiff 第三方声明），无 `LICENSE.*`。
- [x] 插件根目录存在 `__init__.py`（`classFactory`）与 `main_plugin.py`；目录名 ASCII 且为合法 Python 标识符。
- [x] 无 `from PyQt5/PyQt6/PySide... import`，全部经 `qgis.PyQt` 导入；所有 `.py` 可通过编译检查。
- [x] 压缩包不含 `__pycache__`、`.gitignore`、`*.pyc`、`*.part`、`.offline_merge_auditor/`、`*.gpkg`、`*.sqlite`、`*.db`、`*.log`、`_scratch/`。
- [x] 必需资源齐全：`resources/icon.png`（PNG）、`resources/templates/audit_report.html`、`resources/templates/ledger_schema.sql`、`resources/help/manual_en.html`、`resources/help/manual_zh.html`。
- [x] `metadata.txt` 的 `changelog` 说明 1.0.0 正式版功能（并保留 0.1.0 历史）；内置中英文说明书版本号已同步为 1.0.0。

## 3. 建议在真实 QGIS 中做的人工验收（上传前/发布后）

1. 在干净的 QGIS 用户配置（新 profile）中“从 ZIP 安装” `dist/offline_merge_auditor-1.0.0.zip`，重启 QGIS，确认：
   - 菜单 **Plugins → Offline Merge Auditor** 出现主面板动作与 “Help / Manual” 动作，工具栏图标可见。
   - 面板可停靠/浮动，关闭后重新打开正常；**Help** 按钮与菜单均打开中英文说明书，搜索框与锚点跳转正常。
2. 在无 `pygeodiff` 的环境验证：面板顶部显示安装引导卡片（含 `pip install pygeodiff`、CLI 与两个环境变量说明），点击 “Re-check engine” 后状态正确刷新，不出现未捕获异常。
3. 用真实项目 GeoPackage（含 rtree 空间索引、UNIQUE/外键约束、多图层）走完整流程：生成变更集 → 制造属性/几何/删除-编辑/并发插入/静默断链冲突 → 分别用裁决窗口、画布模式（1/2/3/0/D）、批量规则（预览后应用）、引导模式、暂缓与后续拾起 → 执行 → 核对备份、账本、影响图层、HTML/JSON/SQLite 报告 → 时间线回滚（含后续会话被 `invalidated` 的情况）。
4. Windows 下保持母版图层在 QGIS 工程中打开时执行合并：确认母版可被安全更新（引擎在 `os.replace` 被占用时自动回退到单事务 SQLite 原位替换），失败时母版不变；执行后重新加载图层查看新数据。
5. 卸载插件（插件管理器取消勾选）确认无残留 dock/动作/QgsTask 报错。

## 4. 上传步骤

1. 完成第 1 节确认后运行：
   ```bash
   python package_plugin.py
   python package_plugin.py --check
   ```
2. 打开 <https://plugins.qgis.org/plugins/add/>，使用 GitHub 账号登录（点击 GitHub 图标），上传 `dist/offline_merge_auditor-1.0.0.zip`（或创建仓库后通过插件仓库发布流程）。
3. 上传后检查插件页面：图标、描述、`about` 中文/英文说明、版本、仓库链接正确；等待审核（首次上传会经过人工审核）。
4. 若审核反馈 `qgisMaximumVersion`、作者信息或第三方依赖问题，按反馈修改 `metadata.txt`、提升版本号、重新打包并再次上传（不要覆盖已发布版本号）。

## 5. 发布进度（2026-12-25 更新）

- [x] 已用 GitHub 账号 `wangmaoqiang` 登录 plugins.qgis.org 并完成站点注册（`https://plugins.qgis.org/accounts/3rdparty/signup/`）。
- [x] 代码仓库已推送：`https://github.com/wangmaoqiang/offline-merge-auditor`。
- [x] 插件已上传（Plugin ID **7639**）：`https://plugins.qgis.org/plugins/offline_merge_auditor/`，当前版本 `1.0.0`。
- [x] 安全扫描通过：Bandit 0、Secrets 0、Warnings 0、Critical 0（仅 2 条 `QLabel` 字符串注解的 Flake8 误报），状态 *Scan completed with informational items*（不被拦截）。
- [ ] **待邮箱确认**：确认邮件已重发至 `3420251825@qq.com`；在邮箱中点击确认链接，或打开 `https://plugins.qgis.org/plugins/offline_merge_auditor/confirm-email-token/` 输入邮件里的 token。
- [ ] **待人工审核**：审核通过后插件才会公开可见并可通过 QGIS 插件管理器安装。

### 如后续需要再传新版（1.0.1 等）

1. 同步提升 `offline_merge_auditor/metadata.txt`、`core/version.py`、`__init__.py`、中英文说明书里的版本号；
2. `python package_plugin.py` → 确认 `Validation: OK`，并确认 `tests/` 未被打进 zip；
3. 在插件页面 “Add version” 上传新包（或删除旧版本后重新上传，注意已发布版本不可覆盖复用）；
4. 上传前本地自检：用官方 Bandit 规则集跑一遍发布包，结果须为 0；`metadata.txt` 不得包含 `%`。
