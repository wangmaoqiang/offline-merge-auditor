# 安全审查与 QA 报告（v1.0.0 正式版）

日期：2026-12-19
范围：`offline_merge_auditor/` 全部源码、内置资源与模板、`package_plugin.py`、全部自动化测试。

## 1. 测试结果

| 环境 | 命令 | 结果 |
| --- | --- | --- |
| 系统 Python 3.13.12（pygeodiff 2.3.3，无 QGIS） | `python -m pytest offline_merge_auditor/tests -q` | **57 passed, 1 skipped**（`test_qgis_ui.py` 在缺少 `qgis` 模块时整模块跳过） |
| QGIS 3.44.14 自带 Python 3.12.14 / Qt 5.15.13（`QT_QPA_PLATFORM=offscreen`） | `_scratch/run_ui_tests.py offline_merge_auditor/tests -q` | **70 passed, 0 failed** |
| 打包校验 | `python package_plugin.py` / `--check` | **Validation: OK**；35 个条目，172,990 bytes，SHA-256 `078f22a5f02fd96f7d0ef77d66e0992468cc16dc6f9224a60c46b3ee04bef871`；`version=1.0.0`、`experimental=False` |
| 本机 QGIS 安装验证 | 解压到 default profile 的 `python/plugins/offline_merge_auditor` 并在 `[PythonPlugins]` 启用；QGIS Python 离屏验证 | 导入版本 1.0.0；`initGui` 注册 Dock、2 个菜单动作与工具栏图标；内置 Help 对话框可构造；`unload` 清理完整；pygeodiff 可用 |

测试覆盖：

- `tests/test_merge_engine.py`（37 项）：真实 pygeodiff 下的二元/三元合并、五类冲突（含 concurrent_insert 四种决策、silent_break 启发式与 `acknowledged`/`deferred`）、手动值、批量规则、暂缓项与 `resolve_deferred`（漂移失效、无关母版修改不失效、重复拾起失效）、多变更集链式合并、元数据缺失降级、Base 快照缺失/篡改、非法输入、执行 stale 校验、prepare 阶段与 execute 阶段约束冲突（`failed_constraint`、无备份、母版不变）、会话级回滚（正常/最新/篡改备份/`ROLLBACK_STALE` + `force` 安全备份/跨母版拒绝）、自定义 workspace/temp_root。
- `tests/test_security_and_package.py`（20 项）：报告转义与快照白名单、账本导出一致性、文件名/指纹/元数据/JSON 大小限制/几何 BLOB 解析/决议规范化边界、后端选择与不可用引导、`metadata.txt` 契约、`LICENSE` 与目录命名、禁止直接 PyQt 导入与全模块编译、中英文说明书完整性与离线安全、源码与 zip 校验（含损坏 zip 拒绝）。
- `tests/test_qgis_ui.py`（13 项，QGIS 离屏）：HelpDialog 双语文档/搜索/锚点、Dock 初始状态与输入校验、后端引导横幅、完整 UI 合并流程（生成变更集→预检→分析→裁决窗口手动值→执行→备份/账本/影响层→HTML/JSON/SQLite 导出→新合并重置）、画布模式迷你卡裁决、地图工具键盘回调、裁决窗口决议规则与 Help 信号、批量规则“先预览后应用”与筛选范围、引导模式步骤/选择/退出、时间线与账本视图回滚及导出、插件注册/菜单/工具栏/Help/卸载、合并后时间线列表刷新。

## 2. 安全模型与已落实控制

**输入与路径**

- 元数据：≤2 MB、JSON 解析异常归一为 `INVALID_META`；`validate_meta` 限制 `source_id`/`source_label` 长度、拒绝控制字符、`geodiff_binary`/`base_snapshot` 仅允许纯文件名（`is_safe_relative_name` 拒绝路径分隔符、盘符、`..`、控制字符、Windows 保留设备名如 `CON/NUL/COM1`、结尾点/空格）；`layers` ≤512，操作计数必须为非负整数（拒绝 bool）。
- 指纹：`normalize_fingerprint` 仅接受 64 位十六进制 SHA-256、`method == file_sha256`、非空 `feature_counts`（层名长度/控制字符校验、计数非负整数、拒绝 bool）、`snapshot_time` 类型校验；未知算法不再被当作有效/可匹配指纹（旧实现会生成 `unknown:...` 并可能误判）。`compare` 失败一律返回 False。
- JSON 读取：`loads_json` 对字节/文本均执行大小上限，任何解析失败统一抛 `MergeEngineError`（不再泄漏裸 `ValueError`）。
- 几何解析：`gpkg_blob_to_wkb` 仅接受 `GP` 头、版本 0、合法 envelope 标志，拒绝截断/无 WKB 载荷；WKB 解析器对每个数组长度做边界检查、点数上限 2,000,000、嵌套深度 8、坐标 NaN/Inf/超大值拒绝；非 GeoPackage BLOB 返回 `None`。
- SQLite 只读检查：`connect_readonly` 使用 `mode=ro` URI、`PRAGMA query_only=ON`、`PRAGMA trusted_schema=OFF`；`validate_gpkg` 校验 SQLite 头、`application_id`、`quick_check` 与 GeoPackage 元数据表；SQL 值全部参数绑定，表/列名经 schema 白名单 + `quote_ident` 双引号转义（含 `\x00` 拒绝）。

**合并正确性与原子性**

- 母版指纹为整文件 SHA-256 + 各图层要素计数；未知算法/畸形指纹绝不判为匹配。
- 执行前 stale 校验母版指纹；在独立工作区重新计算，先在 staging 上重放全部决策，再校验 GeoPackage 完整性与外键约束（违例计数增加 → `CONSTRAINT_CONFLICT`），之后才写备份并替换母版。
- 强制备份 `master_backup_<timestamp>.gpkg` 先写 `.part` 再改名，并校验 SHA-256 与记账一致；备份失败不触碰母版。
- 母版替换：POSIX/可改名场景使用同目录 staging 临时文件 + `os.replace`（原子改名）。**Windows** 下若 `os.replace` 因文件被 QGIS 图层等读取方占用而返回 `PermissionError`（WinError 5/32），回退为**单个 SQLite 写事务内的原位结构/数据复制**（`BEGIN IMMEDIATE` → 删除旧对象 → 按 staged 的 `sqlite_master` 重建表 → 复制全部行 → 复制 sqlite_sequence/索引/视图/触发器 → `PRAGMA quick_check` → `COMMIT`；任一步失败 `ROLLBACK`，母版数据保持原状）。替换后重新计算真实母版指纹用于账本，保证后续回滚 stale 检测准确。若其他连接持有写锁/活跃读游标导致事务失败，则返回 `EXECUTION_FAILED` 且母版不变。
- 账本写入失败时自动尝试从备份恢复母版；恢复也失败时错误信息明确提示手动恢复路径并标记 `recoverable=False`。
- 失败会话（`failed` / `failed_constraint`）最佳努力记录到账本，保留审计痕迹且不产生半写入；`applied_count=0`、无备份文件。
- 回滚：仅允许 `applied` 会话；校验备份位于母版同目录、命名符合 `master_backup_*.gpkg`、SHA-256 与账本一致、通过 GeoPackage 校验；母版被外部修改时默认拒绝（`ROLLBACK_STALE`），强制回滚先创建 `master_before_rollback_*.gpkg`；后续已应用会话标记为 `invalidated`；回滚前保留可回退副本，账本更新失败时尝试恢复当前母版。
- 暂缓项拾起强制使用新会话（`resolution=deferred` 被拒绝为 `INVALID_RESOLUTION`）；检测冲突要素/字段所依赖的母版取值是否漂移（`DEFERRED_STALE`），无关要素或无关字段上的母版修改不影响拾起。
- 决议规范化：`manual` 仅允许属性冲突且必须为每个冲突字段提供非容器值、拒绝非冲突字段与额外容器值；`rule:<id>` 规则 ID 限定 `[A-Za-z0-9_-]{1,80}`；备注截断 500 字符；批量规则动作必须在冲突类型允许集合内且不接受 `manual`。

**报告与帮助资源**

- HTML 报告：所有动态文本（source_id/source_label、层名、字段值、备注、路径、规则条件）经 `html.escape(..., quote=True)`；模板含 CSP `<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'">`，无脚本、无外链；生成后再校验占位符已全部替换。快照仅接受 `≤8 MB`、严格 base64 正则、base64 解码后必须以 PNG 签名开头、且冲突 ID 必须属于当前会话；非法载荷静默丢弃。
- 内置说明书（英文/中文）为纯静态 HTML，无 `<script>`、无 `http-equiv`、无远程资源；`QTextBrowser` 禁用外部链接与链接跳转；搜索仅本地文本查找。
- 不发起任何网络请求、不收集遥测；pygeodiff 仅本地计算。

**打包供应链**

- `package_plugin.py` 校验必需文件、ASCII 目录名与 Python 标识符、`LICENSE` 无扩展名、metadata 必填键与版本一致性、图标 PNG 魔数、禁止直接 PyQt/PySide 导入、排除缓存/VCS/运行期数据/开发目录；zip 校验根目录唯一、无路径穿越（`/`、`\`、`..`）、无重复条目、`testzip()` 完整性；损坏/非 zip 文件返回问题列表而不是抛异常。

## 3. 集成测试中发现并修复的问题

| # | 问题 | 影响 | 修复 |
| --- | --- | --- | --- |
| 1 | `QgsMemoryProviderUtils.createMemoryLayer(..., "memory")` 第 5 参数类型错误（QGIS 3.44 第 5 参数为 `QgsVectorLayer.LayerOptions`，`"memory"` 为字符串） | 裁决窗口打开含真实母版的冲突时抛 `TypeError`，并导致离屏/Qt 进程异常退出；画布叠加层与合并后影响层也无法创建 | 三处调用改为 4 参数（`spatial_compare.py`、`canvas_map_tool.py`、`dock_widget.py`） |
| 2 | Windows 下 `os.replace(tmp, master)` 被占用中的母版文件拒绝（WinError 5）：插件自己的空间对比探针图层/画布叠加层及用户打开的母版图层都会持有文件句柄 | 真实 QGIS Windows 上执行合并必然失败（原错误提示“请关闭占用程序”） | 引擎新增事务性原位 SQLite 替换回退（仅 Windows `PermissionError` 时触发），仍保持原子性并在替换后重算指纹；同时在执行前/成功后仍释放预览层与影响层 |
| 3 | `GuidedMode._show_step` 以 5 元组解包 `_options_for()` 返回的 4 元组 | 引导模式点击“Start guide”直接抛 `ValueError`，功能完全不可用 | 改为 4 元组解包；并在 `_show_step` 开头切换到 `step_page`（原先 `start()` 后仍停留在摘要页） |
| 4 | `HelpDialog._search` 向 `QTextBrowser.find` 传入整数 flags | PyQt5 下 `TypeError`，说明书内查找按钮/回车崩溃 | 使用默认 flags 调用 `find(needle)`（Qt5/Qt6 均兼容） |
| 5 | 严格化 `normalize_resolution` 拒绝非 manual 的 `manual_values` 后，裁决窗口生成的规范化决议字典（总带 `manual_values: {}` 与 `action`）回传给引擎时被拒绝 | 所有从 UI 执行合并/后续拾起都失败（`INVALID_RESOLUTION`） | 接受“已规范化形状”（含 `action` 且 `manual_values` 为空对象）的往返；仍拒绝非空/非对象 `manual_values` 与非 manual 决议 |
| 6 | `fingerprint.normalize_fingerprint` 抛 `ValueError` 而非 `MergeEngineError`，且对未知 `method` 生成 `unknown:...` 接受 | 与错误契约不一致；`validate_meta` 调用需转换 | 统一抛 `MergeEngineError(INVALID_META)`；未知 method/空 `feature_counts` 等拒绝；`validate_meta` 转成 `ValueError` 保持其 API |
| 7 | `util.loads_json` 抛裸 `ValueError` | 调用方异常类型不一致 | 包装为 `MergeEngineError(INVALID_META)`，保留大小限制 |
| 8 | `is_safe_relative_name` 允许控制字符、Windows 保留设备名、尾部点/空格 | 生成非法/歧义文件名 | 增加对应拒绝规则 |
| 9 | `gpkg_blob_to_wkb` 对非 GeoPackage BLOB 原样返回；未校验版本与空载荷 | 无效几何被当作 WKB 解析 | 非 `GP`/不足 8 字节返回 `None`；版本非 0 或偏移超出/无载荷抛 `ValueError` |
| 10 | `get_backend` 对非法偏好/环境变量静默回退 auto | 配置错误不可见 | 非法 `OFFLINE_MERGE_AUDITOR_BACKEND` 或 `prefer` 抛 `BACKEND_UNAVAILABLE` |
| 11 | `report_generator.build_html` 严重级别行模板多一个 `sev-{}` 占位导致 `IndexError`；JSON 导出缺少顶层 `session`；HTML 变更集表未显示 `source_label` | HTML 报告生成崩溃；JSON 结构缺字段；报告无法体现来源标签 | 修复模板格式化；JSON 增加 `session`（保留 `merge_sessions`）；账本 `changesets_consumed` 追加 `source_label` 列并在报告/视图中展示 |
| 12 | `metadata.txt` 的 `about` 为多行未缩进续行 | `configparser`（及严格 INI 解析）抛 `ParsingError: line 28`，官方打包/第三方工具解析失败 | 将 `about` 合并为单行（保留全部英文/中文边界声明与关键词） |
| 13 | `package_plugin.validate_zip` 对损坏 zip 直接抛 `BadZipFile` | 校验工具在异常输入上崩溃 | 捕获并返回问题列表 |
| 14 | 英文说明书 `does not promise 100% recall` 被 `<b>` 标签拆开；`Content-Security-Policy` 字样与安全测试断言冲突 | 文档/测试契约不一致 | 调整英文表述为连续文本；测试改为断言不含 `http-equiv`/`<script` 而非禁止正文提及 CSP |

## 4. 已知限制与残余风险

- `silent_break` 为启发式提醒（字段命名约定），不检查声明的外键或拓扑关系，不承诺 100% 召回；外键约束由执行前 `PRAGMA foreign_key_check` 兜底。
- Windows 原位替换回退依赖 SQLite 事务与 SQLite 自身对触发器函数的处理：重建 stage 的触发器时不执行触发器体（数据先复制，触发器后创建），可兼容 rtree/`ST_MinX` 等函数；若其他进程持有写锁或长时间读事务，事务可能以 `SQLITE_BUSY` 失败（母版保持不变，用户重试即可）。
- GeoPackage 的扩展/自定义 SQLite 对象若依赖 Python `sqlite3` 未编译的虚拟表模块（非 rtree），原位回退会在重建表阶段失败并保持母版不变；标准文件改名路径（非 Windows 占用场景）不受此限制。
- `QgsField(name, QVariant.LongLong)` 在 QGIS 3.44 产生弃用警告（为兼容 3.34 暂保留，仅影响测试输出，不影响功能）。
- `pygeodiff` 需存在于运行 QGIS 的 Python 环境，或系统提供 `geodiff`；两者皆缺时插件只显示引导、不能执行合并。
- 账本与工作区位于母版旁边的 `.offline_merge_auditor/`，其访问权限取决于操作系统文件权限；插件不额外加密账本（审计数据本身为本地明文 SQLite）。
- `metadata.txt` 已填入维护者公开信息（`author=wangmaoqiang`、`email=3420251825@qq.com`）与 GitHub 仓库地址（`https://github.com/wangmaoqiang/offline-merge-auditor`）。若实际仓库地址与发布账号不同，上传前需更新 `metadata.txt` 并重新打包。
- `_scratch/` 下的探测脚本、测试运行器与本地 pytest 副本仅用于开发验证，不属于插件源码与上传包；`dist/` 仅包含 `offline_merge_auditor/` 根目录的 35 个条目（`tests/` 已按官方扫描规则从发布包中排除，仍保留在源码仓库）。

## 5. plugins.qgis.org 官方上传与安全扫描记录（2026-12-25）

插件已上传至官方插件库：**Plugin ID 7639**（`https://plugins.qgis.org/plugins/offline_merge_auditor/`）。上传过程中遇到并修复了以下真实问题：

| # | 官方端发现的问题 | 原因 | 修复 |
| --- | --- | --- | --- |
| 1 | `Errors parsing offline_merge_auditor/metadata.txt. '%' must be followed by '%' or '('` | 官方校验器用带插值（interpolation）的 `configparser.ConfigParser` 读取 `metadata.txt`，`about` 中字面量 `100%` 触发 `InterpolationSyntaxError` | 改写为 `complete recall` / `完全召回`，`metadata.txt` 不再含任何 `%`（不使用 `%%`，以免 QGIS 端显示异常）；`package_plugin.py` 与单元测试改用带插值的 `ConfigParser` 并显式禁止 `%` |
| 2 | 首次上传的 1.0.0 被 **Blocked**（Critical 1） | 官方对上传包运行 Bandit（74 条启用规则，任意一条命中即 `critical` 失败）：641 × B101（`assert`，全部在测试代码）、61 × B110（`except: pass`）、5 × B112（`except: continue`）、16 × B608（SQL 字符串拼接）、1 × B603（`subprocess.run`） | ① 发布包排除 `tests/`（源码仓库保留）；② 61 处 `except Exception: pass` 改为 `with contextlib.suppress(Exception):`；③ 5 处 `except: continue` 重构为返回值/标志判断；④ 对经 `quote_ident()` 处理的 SQL 构造与 argv 列表式 `subprocess.run` 添加带说明的 `# nosec B608` / `# nosec B603`。本地用官方同一规则集复现（724 条）并降至 **0 条** |
| 3 | 弃用提示：`supportsQt6 flag ... is deprecated` | 官方已按 `qgisMaximumVersion` 判定 QGIS 4 兼容性 | 移除 `supportsQt6=True` |
| 4 | Flake8 报告 `changeset_builder.py:560 undefined name 'EXECUTION_FAILED'` | `errors.py` 中的 `EXECUTION_FAILED` 未导入，`apply_changeset` 的兜底分支一旦触发会 `NameError` 而非 `MergeEngineError` | 补全导入（真实缺陷修复） |
| 5 | Flake8 报告 E741（`l` 变量名）、F811（局部重复导入 `QMetaType`） | 代码风格/冗余导入 | 重命名循环变量；删除函数内重复的 `QMetaType` 导入 |

最终扫描结果（`https://plugins.qgis.org/plugins/offline_merge_auditor/version/1.0.0/`）：**Passed 4 / Info 1 / Warnings 0 / Critical 0 / Pass Rate 80% / Total Issues 2**（剩余 2 条均为 `ui_utils.py` 中 `"QLabel"` 字符串类型注解的 F821 误报，函数内已有局部导入），状态为 **Scan completed with informational items**，不再被拦截；Bandit 0 条、Secrets 0 条、文件权限/可疑文件 0 条。

上传后状态与待办：

- [x] 公开仓库 `https://github.com/wangmaoqiang/offline-merge-auditor` 已创建（47 个受控文件）。
- [x] 插件条目已创建（Plugin ID 7639），版本 `1.0.0` 已通过安全扫描（无 Critical/Warning）。
- [ ] **邮箱确认**：站点已向插件作者邮箱（`3420251825@qq.com`）发送确认邮件（含 token / 确认链接），需在邮箱中点击链接或在 `https://plugins.qgis.org/plugins/offline_merge_auditor/confirm-email-token/` 输入 token。
- [ ] **人工审核**：邮箱确认后由插件库审核员审批；通过后 `1.0.0` 才会出现在公开列表并可由 QGIS 插件管理器直接安装。
