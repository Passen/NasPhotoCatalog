# NasPhotoCatalog · 项目记忆与工程进度（PROJECT_MEMORY.md）

> 本文档为 **Antigravity** 与 **Codex** 协作维护的持久化项目记忆，用于跨会话保留架构红线、生产库画像、已完成里程碑、实测性能基线及后续路线图。每当对话上下文接近满载或完成重要阶段时自动压缩更新。

---

## 一、项目定位与核心架构红线

1. **统一可编辑桌面工作站（去除维护端/查阅端强制割裂，保留零模型轻量运行与可选只读环保开关）**
   - 原片始终留在 NAS / SMB 原路径，**严禁移动、改写或复制用户原片**。
   - 运行中的 SQLite 与 WAL 必须位于各台电脑本机硬盘（严禁放入 SMB 共享）。
   - 所有工作站均可查看、命名、纠错、归类、扫描与导出；仅当显式设置 `NAS_CATALOG_READONLY=1` 时退回只读模式。
   - **独立桌面应用**：`NasPhotoCatalog.exe`（Electron 34.5.8 + Win32 `BackendHost.exe` Job Object 托管），适配无 Edge / 无 WebView2 的 **Windows 10 IoT Enterprise LTSC (10.0.19044)** 与常规 Win10/11，无黑框 CMD、无孤儿 Python 进程。
   - 共享索引同步支持 v2（向后兼容）与 **v3 多端双向不可变同步**（不可变 `v3/revisions/*.json` + 32 MB `.npcp` 媒体分片包 + 可选模型指纹化 `float16` 向量分片包 + 原子替换 `v3/manifest.json` + 三路自动合并与冲突裁决）。
2. **零重扫与生产数据保护红线**
   - 所有数据库索引与表结构迁移必须**平滑原地升级、100% 兼容现有 130,866 张实拍生产库（`nas-publisher-e6024c6e4d8e171f`）**，严禁要求清空或重扫 NAS 原片。
   - 生产部署目录 `D:\NasPhotoCatalog-Publisher-win64\NasPhotoCatalog-Publisher\`（含 4.4 GB 生产库）更新前必须有有效备份，绝不动 `library_data/`、`models/`、`config.json`。
   - 严禁在仓库、日志或文档中保存任何 GitHub PAT 或私密凭据。
3. **代码与交付一致性**
   - 修改 `frontend/src` 后必须运行 `npx tsc --noEmit` 与 `npm run build` 同步更新 `frontend/dist`。
   - 修改后端/前端后必须通过全量 `pytest`、Playwright `frontend/tests/nas.cjs` 与真实 `NasPhotoCatalog.exe --smoke-test`。

---

## 二、协作约定与本机工具链

- **双 Agent 协作规范（用户明确要求共同完成，不单干）**：
  - **Antigravity**：架构规划、生产库性能画像、数据库/基础管线改造、独立交叉审查、130k 隔离快照压测、热部署与本文档维护。
  - **Codex (`gpt-6.3-astra`)**：核心路由/服务/前端工程实现、交叉排错、自动化回归测试与制作人视角全项目审计。
- **本机真 Codex CLI 路径与调用参数**：
  - 可执行文件：`C:\Users\Administrator\AppData\Local\OpenAI\Codex\bin\6345be12207e4cb0\codex.exe`（不要使用 `.codex\.sandbox-bin\codex.exe`）。
  - 非交互调用：`--ask-for-approval never exec --ignore-user-config -m gpt-6.3-astra -c 'windows.sandbox="elevated"' --disable computer_use --disable browser_use -s <read-only|workspace-write> -C "D:\Agy-Work\NasPhotoCatalog" --skip-git-repo-check --ephemeral -o <outFile> -`（PowerShell 务必用单引号 here-string `@'...'@`）。
- **本机工具链路径**：
  - Python 测试环境：`D:\Agy-Work\AutoSelectZP\backend\.venv\Scripts\python.exe`
  - Node / npm / npx：`C:\Users\Administrator\AppData\Local\Programs\nodejs\`
  - Playwright：`CHROME_PATH=C:/Program Files/Google/Chrome/Application/chrome.exe`，`NODE_PATH=%USERPROFILE%\.cache\codex-runtimes\codex-primary-runtime\dependencies\node\node_modules`
  - Git（`dulwich`）：`D:\Agy-Work\.tools\git-py\Scripts\python.exe`，远端 `https://github.com/Passen/NasPhotoCatalog.git`（基线 `1ff13c1d`，Phase 1+2 提交 `68c75a26`）。
  - 生产库首版升级前完整备份：`D:\NasPhotoCatalog-Publisher-win64\backup-20261221\library.db`（4,369.0 MB）。

---

## 三、生产环境画像（2026-12-21 只读实测）

- **硬件**：Windows x64、15.7 GB RAM、512 GB NVMe SSD。
- **数据规模**：**130,866 张照片**（4,851 个目录、61 张历史解码失败原片）、**964,831 张人脸**（前景 **414,006** / 背景 **550,825** 占 57.1% / 未分配 **402,939** 跨 **128,779** 聚类，其中单脸孤立簇约 **8.1 万**）、本机 SQLite 约 **4.4 GB**（原陈旧 1.88 GB WAL 已回收至 0.00 MB）。

---

## 四、已完成里程碑（2026-12-21 · 全程零重扫）

### 里程碑 1 · Phase 1+2：人物页毫秒级加载与命名秒级提交（提交 `68c75a26`）
- **核心改造**：WAL 读写连接分离 + 安全关闭屏障、零重扫覆盖索引 `idx_faces_unassigned_cluster_cover`、`(write_seq, data_version)` 自动失效只读缓存 `cached_query`、4,096 行分批流式学习（`INDEXED BY idx_faces_bg` 零 `TEMP B-TREE`）、增量保留无关聚类 ID、500 行分片防覆盖回写 + 被动 WAL 回收、防抖合并后台线程 `BackgroundFaceLearner`、`directory_counts` 不可变元组缓存、取消扫描跳过重训；前端 16→48 展开、提交锁定、回车提交、人物搜索与行内改名。
- **生产部署实测**（`http://127.0.0.1:8766`，130,866 张实拍）：`/api/people` **179 ms 冷 / 1.8 ms 缓存**，`/api/people/clusters` **162 ms 冷 / 9.8 ms 热**。

### 里程碑 2 · Phase B：SMB / 同步并发 / 搜图特征保活 / 媒体缓存流水线
- **P0-2 查阅端以图搜图特征保活**：零重扫迁移去掉 `photo_visual_sigs` 外键级联删除并重建触发器，改名等元数据同步 100% 留存本机视觉签名，仅定向清理失效/替换照片。
- **P1-1 无变化同步秒返 + 增量元信息查重**：`nas_state.synced_meta` 校验使 1 万张无变化同步从 **559 ms → 1.6 ms（349×）**；`catalog_media` 与 `catalog_pending` 均增加 `byte_size`、`sha256` 列与防篡改触发器，增量同步与断点续传均不再将数 GB BLOB 读入 Python 内存。
- **P1-2 & P0-4 发布快照复用、并发传输与实时进度**：`preview()` → `publish()` 120s 计划复用免重复扫描压缩；>4 媒体采用 6 线程有界并发传输（≤4 保持顺序确定性）；新增 `/api/system/catalog/progress` 与 `/cancel` 实时进度与可取消回滚。
- **P0-3 & P0-5 扫描识别流水线**：阶段 1 普通 JPEG 单次读入内存同时完成哈希/EXIF/降采样；阶段 2 采用 `IMREAD_REDUCED_COLOR_*` + 2 线程有界预读解码流水线；ONNX CPU 线程限流 + ArcFace 动态 batch 探测。
- **P1-4 & P1-7 缓存升级**：`visual_search` 接入只读连接、4 槽内存特征矩阵缓存与稳定 `np.argpartition` Top-K；预览升级 96 MB L1 编码 JPEG 字节 LRU 缓存；新增 `routers/media.py` 为双端缩略图与人脸裁图提供强 ETag + `304 Not Modified`。
- **P0-6 & P1-13 前端防刷新风暴**：后台识别阶段停止每 10s 全库重刷目录/人物/列表，新增断连提示；查阅端同步保留有效目录/人物/搜索上下文。

### 里程碑 3 · Phase C：专业查图、大图预览、人物核对与导出工作台
- **查图筛选与虚拟网格**：新增 `sort=desc` 默认最新拍摄优先、日期范围（含小数秒边界修复）、仅 RAW、多人交集/并集切换；照片瓷砖支持勾选与 `Shift` 连选及底部悬浮导出栏；>200 张自动启用行级窗口虚拟网格（10,000 张实测渲染卡片 `< 150`），修复 5,000 张刷新截断。
- **专业大图预览（`NasPhotoViewer`）**：移除切图卸载重挂，保留面板态；单 `<img>` 缩略图→高清无闪白渐进切换 + ±1 预加载 + 失败重试；滚轮缩放 / 双击 2× / 拖拽平移；双向高亮联动人脸框、一键「确认建议」与「标为路人」、拍摄时间/分辨率/相对路径展示。
- **人物核对与导出升级**：核对页点头像直弹原图预览、一键「标为路人」、待确认批量勾选原子确认/剔除（含并发人工改派保护）、手动固定人物封面（`persons.manual_cover_face_id`，跨重训保持且无须改 v2 线格式）、弹窗替换原生 `window.confirm`；导出支持记住上次目录、仅 JPG/仅 RAW/双格式、保留目录结构、非分组跳过人脸查询、多人合照单次读 SMB 本地硬链接复用、失败 ID 清单与一键重试、页面刷新恢复导出任务。

### 里程碑 4 · GPT 制作人复审当场热修（P0-01 / P0-03 / P0-07）
- 修复 `catalog_pending` 断点续传读全量 BLOB 的 OOM 隐患（补齐 `byte_size`/`sha256` 列、触发器与 `set_authorizer` 零 BLOB 读取单测）。
- 发布阶段对 `is_background=1` 路人脸默认省略共享裁图媒体（维护端本地完整保留可逆，v2 协议完全兼容），13 万张生产库共享媒体体积直接砍半（**109.6 万 → 54.5 万，立减 50.3% / ~4.2 GB**）。
- 加固 `batch_face_action(reject)` 防止过期批量操作覆盖并发人工改派。

### 里程碑 5 · Phase D1–D5：统一可编辑桌面应用 + Sync v3 不可变同步 + 分层审核工作台 + 50 万级搜索引擎（2026-12-21 已验收，提交 `ea3955b0`）
- **Phase D1 · 独立 Windows 桌面应用 (`NasPhotoCatalog.exe`) 与统一可编辑工作站**：
  - `desktop/supervisor/BackendHost.cs` 编译为 `BackendHost.exe`（`.NET 4.0 /target:winexe`，Win32 `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`，零黑框 CMD、无孤儿 Python）；`desktop/main.js`（Electron 34.5.8）提供单实例锁、闪屏页、256-bit `X-Desktop-Token` 鉴权、多屏边界校验窗口状态、托盘与任务护栏、`--smoke-test`。
  - 统一 `catalog_role="workspace"`（所有工作站均可查看/编辑/扫描/导出，零重扫自动复用旧 `nas-publisher-*` / `nas-reader-*` 目录），仅 `NAS_CATALOG_READONLY=1` 时只读。
- **Phase D2 · 可靠性止血 + Sync v3 多端双向同步与不可变分片媒体包**：
  - `catalog.py`：`preview()` 返回 `plan_id`，`publish()` 校验 `plan_id` / 状态漂移（过期或数据变化返回 409），`_sync_v2()` 与 `sync/engine.py` 同步前均校验本机剩余磁盘预算（含 256 MB 安全余量）。
  - `face_learning.py` & `runtime.py`：每图库统一学习互斥锁 `run_exclusive()` 与 `stop_for(timeout=10.0)` 安全停机屏障，彻底消除导入结束直调与后台防抖线程竞争。
  - `services/sync/{locking,packs,merge,engine}.py` + `media_store.py`：Win32 `CreateFileW` 独占提交锁、`v3/revisions/*.json` 不可变版本（支持回退）、32 MB `.npcp` 不可变媒体分片包（`MediaStore` 按需 O(1) 校验读取）、可选模型指纹化 `float16` 向量分片包、三路自动合并与显式冲突裁决（`保留本机`/`采用 NAS`）、真差量 SQLite 回放（零 `DELETE FROM photos`、`photo_visual_sigs` 零丢失）、`sync_pushed_photos` 独立增量表（13 万模拟照片单条增量筛选 67 ms）；前端升级统一「双向同步 NAS」+ 启动/空闲轻量更新提醒横幅 + 冲突弹窗 + 历史版本回退。
- **Phase D3 · 未知人物分层审核工作台 + 61 张失败原片持久化问题清单**：
  - `services/cluster_review.py` & `PeopleStudio.tsx`：「待命名」升级三段式工作台——默认「高频未知人物」（隐藏 80,679 孤立单脸簇，卡片显示照片数与日期跨度）、基于现有 SQLite 向量质心的「疑似同人合并」（一键合并/合并并命名/永久代表人脸 ID `cluster_rejections` 屏蔽）与「单脸收件箱」（支持批量标为路人）。
  - `services/issue_tracker.py` & `Modals.tsx`：持久化 `issue_log` 表自动记录导入/解码/识别异常并在修复后自动 `resolved`；新增零重扫「排查未入库/损坏原片」任务（直接接管并浮出生产库历史 61 张解码失败原片）、定向重试、忽略/恢复、Explorer 定位原文件与 UTF-8 BOM CSV 导出。
- **Phase D4 · 50 万级规模搜索引擎**：
  - 零重扫新增 `photos.rel_dir` + 覆盖索引 `idx_photos_archived_reldir` + 纯 SQLite 自动维护触发器，`folder_filter` 升级单区间 B-Tree 范围扫描，`directory_counts` 升级覆盖索引流式 `GROUP BY rel_dir COLLATE NOCASE`。
  - 零重扫构建外部内容表 `photos_fts`（`tokenize='trigram'`）与全链路同步触发器（含 `integrity-check` 验证），3 字以上查询直走 FTS5、1–2 字自动回退 `LIKE`。
  - `GET /api/photos` 与前端接入 3 字段 `(captured_at, file_name, id)` Keyset 游标分页（深翻页无 `OFFSET`、无重复 `COUNT(*)`）+ 首页 `COUNT(*)` 缓存。
- **Phase D5 · 便携打包与真机验证**：
  - 新增 `scripts/build_desktop.py` 构建免安装便携桌面版 `dist-desktop/NasPhotoCatalog-Desktop-win64/`（含 Electron + `BackendHost.exe` + 嵌入式 Python + 后端 + 前端，零私密/数据库泄漏）；已同步原地部署 `NasPhotoCatalog.exe` 至生产便携目录 `D:\NasPhotoCatalog-Publisher-win64\NasPhotoCatalog-Publisher\`（零重扫打开 130,866 张生产库）；产出含全套 AI 模型的便携 RAR 包 `D:\Agy-Work\Release\NasPhotoCatalog-Desktop-Full-win64.rar`。

### 里程碑 6 · 独立代码审查五阶段全量整改（P0-1~P0-6 + P1-7~P1-12 + P2 体验与隐私加固 · 2026-12-21 已验收）
> 协作说明：阶段 1（P0-1~P0-5）由 Antigravity 与 Codex (`gpt-6.3-astra`) 联合实现并验证（110/110 pytest）；Codex 触发 5 小时配额上限后，由 Antigravity 复核阶段 1 并连续完成阶段 2–6 工程改造、13 万真库基准、原地热部署、便携全量 RAR 重打与 GitHub 推送。
- **阶段 1 · 多机双向同步 P0 一致性止血（P0-1 ~ P0-5）**：
  - **P0-1 人物合并跨机同步**：修复 `routers/people.py` 与 `services/sync/merge.py` 中 `person.merge` 将 `source_person_id` 误作目标 ID 的缺陷（向后兼容旧版操作日志，清理重复 `face_feedback` 并刷新封面）。
  - **P0-2 移出文件夹跨机同步**：补齐 `folder.scope` 接收端完整回放（按 `rel_dir` 清理被移出目录照片、`photo_visual_sigs`、`sync_pushed_photos`、写入照片 `tombstones`、清理未引用缓存 WebP、同步 `source_scope.excluded` 防止回流）。
  - **P0-3 双机独立扫描防重复人脸**：`face_engine.py` 采用量化边界框确定性 `face_id`；`database.py` 零重扫新增 `face_id_aliases` 映射表；`merge.py` `_import_faces` 与快照导入按空间 IoU ≥ 0.55 自动去重归并并维护跨机 `face_aliases`。
  - **P0-4 并发纠错防静默覆盖与批量部分保留**：统一 `face_state` 冲突域（确认人名 vs 标为路人必报显式冲突，绝不静默清人名）；批量命名/批量纠错拆分为逐人脸原子操作，仅冲突人脸进入 `sync_conflicts`，无冲突人脸照常生效，冲突记录附带人物名、照片文件名与人脸裁图地址。
  - **P0-5 原片改名增量感知**：`_SIG_SQL`（`v2|...`）纳入 `file_name`、`jpg_rel_path`、`raw_rel_path`、`batch_name`，原片改名立即可被增量同步识别并推送。
- **阶段 2 · 只读隔离、隐私默认与 Sync v3 实时进度 / 取消 / 关闭护栏（P0-6 + 隐私）**：
  - **P0-6 只读模式与工作库隔离**：`config.py` `is_reader_env()` 统一识别 `NAS_CATALOG_READONLY=1` / `NAS_CATALOG_READER=1` / `AUTOSELECTZP_READER=1` 并同步 `start-reader.bat`；只读与 `reader` 角色强制隔离至 `reader_dir` 绝不误开维护库；`catalog.py:sync()` 拒绝在含未同步改动的编辑库上做破坏性旧版覆盖。
  - **学校师生人脸隐私加固**：`AppSettings.sync_embeddings` 默认改为 `False`（按需主动开启），新增 `purge_remote_embeddings()` 与 `POST /api/system/sync/purge-embeddings` 一键清理 NAS 历史向量包并更新清单。
  - **Sync v3 进度、取消与安全关机护栏**：新增 `GET /api/system/sync/progress`、`POST /api/system/sync/cancel`（豁免写锁），上报已传输字节、吞吐速率与阶段；原子提交阶段锁定禁止取消，并与 `GET /api/system/status` 及 `POST /api/system/shutdown`（提交期返回 409）联动，Electron 主进程关闭时自动保护不中断提交。
- **阶段 3 · 大图库同步与扫描 P1 性能突破（P1-7 ~ P1-9）**：
  - **P1-7 真增量向量同步**：零重扫新增 `sync_pushed_embeddings` 表；`packs.py` 新增仅读头部 ID 的 `read_embeddings_shard_ids()` 与不可变 `_PACK_INDEX_CACHE`；增量同步仅流式导出未推送过的新前景人脸向量（零历史向量全量解压）。
  - **P1-8 全流式快照读写**：`_write_snapshot` 改用 `fetchmany(2000)` + `hashlib.file_digest` + 流式 `_atomic_file`；`_apply_snapshot_bootstrap` 改用逐行流式 `GzipFile` + 2,000 行批量 `executemany`（非冲突照片零单脸 SQL 查表，冲突照片仍走精确 IoU 归并）。
  - **P1-9 局部子目录扫描免全表遍历**：`start_import_folder` 与 `nas_folders.archive_missing` 刷新子目录时直走 `idx_photos_archived_reldir` 范围扫描，避免遍历 13 万全表历史记录。
- **阶段 4 · 搜图、预览缓存优先与导出安全估算（P1-10 ~ P1-11 + 导出安全）**：
  - **P1-10 以图搜图 O(1) 缓存校验**：`visual_search.py` 改为单份全库矩阵 + 布尔掩码子集筛选，千张以上大图库凭 `cache/thumbs` 目录 `mtime_ns` + `data_token` O(1) 复用，小范围搜索按需查单文件，消除每次 13 万次缩略图目录扫描与多矩阵内存冗余。
  - **P1-11 高清预览零 SMB 往返**：`PreviewImageCache.get_cached_jpeg()` 叠加 `ETag` + `304 Not Modified` + `Cache-Control: private, max-age=60`，UNC/SMB 路径命中本机 L1 缓存时直接秒返（断网仍可回看刚看过的照片）。
  - **导出默认安全独立副本 + 导出前空间估算**：`ExportRequest.use_hardlinks` 默认改为 `False`（仍只读一次 SMB 原片，本机按人物生成安全独立副本，可选勾选硬链接）；新增 `POST /api/photos/export/estimate` 零 SMB 预估预计文件数、体积与目标盘可用空间。
- **阶段 5 · P2 专业体验升级**：
  - 顶栏接入 Sync v3 实时进度条（已传输 MB + 速率 MB/s + 一键取消）；人类可读冲突裁决弹窗（人脸头像 + 照片文件名 + 中文动作说明）；首次引导页首推「直接从 NAS 同步现有图库（免重扫）」；设置页明示隐私策略与一键清理 NAS 历史向量包；导出弹窗实时显示预估数/体积/磁盘余量且勾选照片时顶部按钮优先「导出已选 (N)」；照片网格新增「年→月」时间轴快速跳转与额外筛选一键清空条；人物页新增「已隐藏路人」恢复页签与标路人/纠错一键「撤销」通知；大图预览支持自动跨页加载（`onLoadMore`）与 O(page) `Set` 去重追加。

### 里程碑 7 · 开发者全栈代码审查整改（性能与 I/O 优化 + UX 深度打磨 + 桌面壳加固 · 2026-12-21）
- **后端性能、存储与同步修复**：
  - **v3 增量同步缩略图路径一致与按包聚合读取**：修复增量拉取误写 64 位孤儿缩略图导致离线破图与二次 SMB 回退的问题（严格复用 `photo.upsert` 的 16 位 `thumb_rel_path` 并兼容旧 64 位文件兜底）；`MediaStore.put_local()` 改用同目录临时文件原子替换（去除每文件建/删临时子目录）；首次同步改单次本地清点 + 按 `(pack, offset)` 聚合顺序读取 `.npcp`；`_PACK_INDEX_CACHE` 加互斥锁、`write_media_packs` 去 32 MB 拷贝；增量推送提供真实进度计数与字节预算；自动检查点批次阈值调至 `>= 500` 张，`face_feedback` 批量校验写入。
  - **零磁盘读 304 快速 ETag 与只读任务写锁解耦**：`MediaStore.read_with_etag()` 对本地文件使用 `stat` 轻量 ETag、对 `catalog_media` 优先查 `sha256` 列，304 命中零读盘/零读 BLOB；`media.py` 调整为 `private, max-age=60, must-revalidate`；`JobManager.busy_writing()` 将 `export`/`audit_issues` 与人物编辑解耦，导出期间不再锁死人物工作区；活跃同步/传输期间对写接口直接快返 `409`；`catalog._prepare` 补齐 `timeout=15.0` / `busy_timeout=15000`。
  - **导出预估 SQL 聚合与数据库防膨胀**：`estimate_export()` 改轻量列查询 + SQL `GROUP BY` 统计人数（零 `get_faces_for_photos` 加载），支持 `>900` 张 `photo_ids` 分块查询；`group_by_person=True` 将未命名照片归入 `未命名/` 子目录并去除逐文件临时目录；`Database._query_cache` 升级为 128 槽有界 LRU；新增 3 个零重扫部分排序索引（`idx_faces_bg_salience`、`idx_faces_suggested_conf`、`idx_faces_person_source_conf`）；缓存 `/api/system/info` 聚合计数；批量合并候选 `cluster_rejections` 单次预取；`FaceEngine` 推理后释放锁再写裁图；`cluster_unknowns()` 支持 `cancel_ev` 中断、`BackgroundFaceLearner` 默认防抖调整为 2.5s 且仅刷新受影响人物封面；`PreviewImageCache` 增设单飞去重（singleflight）；新增 `POST /api/system/sync/conflicts/resolve-all`、人物冲突人类可读中文摘要、`GET /api/people/background?q=` 搜索与 `GET /api/people/{id}/faces?source=` 来源筛选。
- **前端 UX 与交互升级**：
  - 导出/审计期间解耦人物工作区锁定；在「人物」页导出自动跟随选中人物，零筛选全库导出增加琥珀色警告；切换页签保留画廊滚动位置与已加载数据；后台学习轮询改用轻量 `/api/system/status`；底部状态栏补充耗时/ETA 与「查看失败详情」弹窗；顶栏新增搜索补全与桌面端「最小化到托盘」入口。
  - 画廊支持向下滚动自动加载（保留 `button.more` 兼容）、`Ctrl+点击` 与「批量选择」模式、修复单年时间轴隐藏与重点击年份不取消；侧边栏目录树与人物搜索增加防抖。
  - 大图预览器新增高清加载胶囊、±1 预取防抖与取消、鼠标指针中心缩放、`+`/`-`/`0`/`Space` 快捷键、看图顺手勾选、复制相对路径、点击人脸框聚焦输入及「显示路人」直接找回前景。
  - 人物工作台新增高频组「整组标为路人」与大组后台归类提示、待确认快捷键（`Y`/`N`/`B`/`←`/`→`）+ 行内改归他人 + 确认/剔除撤销、核对页来源筛选 + 批量剔除/标路人 + 可搜索合并输入与确认弹窗、已隐藏路人关键词搜索、设置页 NAS 路径浏览按钮 + 红/绿消息分离 + AI 阈值说明与「恢复默认值」、冲突弹窗批量裁决。
- **桌面壳、选目录与文档加固**：
  - `desktop/main.js` 去除硬编码开发机路径、改为异步 2 MB 轮转日志、新增输入框右键复制粘贴菜单与 `Ctrl + +/-/0` 缩放、关闭卡顿提供「最小化到托盘 / 强制停止并退出 / 取消」三选一并延长安全退出窗口至 10s（`desktop_backend.py` 延长至 8s 并先统一取消后台任务）；`folder_picker.py` 增强辅助置顶窗口定位；同步更新 `README.md` 与 `build_desktop.py` 说明。
- **验证**：`pytest` **130/130 通过**（含新增 `test_perf_ux_fixes.py` 10 项）、`tsc --noEmit` & Vite 构建 0 错误、Playwright `nas.cjs` 6/6 通过、`build_reader.py --dry-run` 与 Electron `--smoke-test` 通过。

### 里程碑 8 · 桌面壳 / 看门狗 / 启动脚本 / 打包与文档稳定性加固（2026-12-22）
- **P0-4 看门狗退出码透传（`desktop/supervisor/BackendHost.cs` & `BackendHost.exe`）**：改用 Win32 `GetExitCodeProcess(pi.hProcess, out childExitCode)` 精确透传子进程退出码（获取失败返回 `1`，彻底修复原先 `Process.GetProcessById` 吞掉非零退出码为 `0` 的缺陷），以 `.NET 4.0 /target:winexe` 重编译并实测 `sys.exit(42)` → `42`、`sys.exit(1)` → `1`、`sys.exit(0)` → `0` 及父进程异常退出后 Job Object 清理子进程。
- **P0-5 & P1-3 桌面壳与后端启停加固（`desktop/main.js`、`scripts/desktop_backend.py`、`scripts/launch.py`）**：
  - `desktop/main.js`：新增 `started` / `shutdownRequested` 状态机；启动期不再因 `host.once('exit')` 误报运行期崩溃，改在 `host.once('close')` 排空 stdout 后再结算启动失败并关闭 `readline`（确保 `.npc-workspace.lock` 冲突与配置错误准确展示）；关停 10s 超时在常规与 `--smoke-test` 模式均抛出 `本地引擎停止超时`（进入三选一安全对话框而非静默硬杀）；判空保护 `splash.destroy()`、补齐启动期关闭 `splash`/`before-quit`/`window-all-closed` 的优雅关停等待；新增 `render-process-gone` 恢复提示；尊重外部显式 `NAS_CATALOG_CONFIG`；`--smoke-test` 额外校验 `#root` 挂载与 `did-fail-load`，退出后自动清理隔离临时目录 `nas-smoke-*`。
  - `scripts/desktop_backend.py`：统一捕获端口绑定、应用导入、配置解析与数据库初始化异常，完整 traceback 写 `stderr` 并向 `stdout` 输出 `{"ready": false, "error": ...}` 后返回 `1`；`finally` 阶段同时等待 `sync` / `catalog` 传输与 `face_learner_scheduler` 空闲，仅在全部后台工作安全停止后于 `runtime._lock` 下执行 `checkpoint_passive()` 与 `close()`。
  - `scripts/launch.py`：兼容 `NAS_CATALOG_READONLY=1` 选择只读端口（`NAS_CATALOG_READER_PORT` / `8765`），并补齐优雅停机与 SQLite 检查点关闭流程。
- **P1-5 打包、启动脚本与运维工具说明**：
  - `desktop/package-win.cjs` 自动检测并调用 `.NET 4.0 csc.exe` 编译缺失或过期的 `BackendHost.cs`，为 `LOCALAPPDATA` 增加 `os.tmpdir()` 回退，并将 `package-win.cjs` 与 `package-lock.json` 排除出 `app.asar`。
  - `scripts/build_desktop.py` 移除硬编码开发机 Python 路径，默认强制提供有效嵌入式 Python（支持 `--allow-no-python` 显式放行），强校验 `--models-dir` 存在且含 `.onnx` 文件，对齐 `.gitignore` / `build_reader.py` 禁用项（含 `.venv`/`.test-tmp`/`.env*`/`config.*.json`/`.npc-workspace.lock`/`*.sqlite*`/`*.pem`/`*.key`/`*.tmp`/`*.part`），拒绝符号链接，校验 `frontend/dist/index.html` 引用资源存在，并自动打包 `LICENSE`。
  - `scripts/build_reader.py` 扩展 `--dry-run` 关键文件哨兵校验（新增 `scripts/launch.py`、`start-reader.bat`、`deferred_faces.py`、`review_actions.py`、`sync/{engine,recovery,maintenance}.py`）。
  - 更新 `start.bat`（标题改为「工作站」并支持 `python\python.exe` 回退）、`setup.bat`（`--reader-only` 提示覆盖只读与零模型工作站）、`config.example.json`（`catalog_role: "workspace"`）、`README.md`（补充 `.npc-workspace.lock` 单进程工作库锁、`--smoke-test` 隔离临时库与离线 16 KiB 数据页整理工具 `scripts/repack_library.py` 说明）。

---

## 五、全量实测基准与验证汇总（2026-12-21）

### 1. 130,866 张生产库只读快照实测（4.4 GB DB · 964,831 人脸）

| 指标 | 优化前 / 审计实测 | 里程碑 6 最终版（130k 真实快照实测） | 提升幅度 |
|---|---|---|---|
| 零重扫原地升级（从原始 4.4 GB 备份库 / 生产现库增量升级） | — | **7.26 s**（全套升级）/ **1.19 s**（生产现库热升） | 零重扫 |
| 13 万行 `photos_fts` `integrity-check` | — | **260.5 ms · 通过** | 100% 一致 |
| 目录树统计 `directory_counts(4,851 目录)` | 1,516.5 ms | **42.3 ms 冷 / 0.42 ms 缓存** | **35.8× 冷 / 3,610× 热** |
| 子目录局部刷新读取（23 张子目录 vs 全库 130,866 张） | 全表 321.7 ms（88.4 MiB） | **0.18 ms**（`idx_photos_archived_reldir`） | **1,812×** |
| 年→月时间轴汇总（130,866 张 · 268 个月） | — | **208.45 ms 冷**（`cached_query` 热缓存毫秒级） | 流畅秒出 |
| 流式快照生成 `_write_snapshot`（130,866 照片 + 964,831 人脸） | ~870 MiB (0.85 GiB) 峰值 | **6.6 MiB** Python 堆峰值（gzip 67.4 MB，含 `tracemalloc` 80.8 s） | **~132× 省内存** |
| 流式快照恢复 `_apply_snapshot_bootstrap`（全量导入空库） | ~1,864 MiB (1.82 GiB) 峰值 | **6.5 MiB** Python 堆峰值（零误差全量校验通过） | **~287× 省内存** |
| 关键词搜索（精确文件名 / 未命中 miss） | `LIKE` 108–111 ms | **FTS5 19.4–22.7 ms** | **4.9–5.6×** |
| 第 80,000 张深翻页（`OFFSET` vs 3 字段游标） | `OFFSET` 8.3–70.9 ms | **Keyset 游标 0.19 ms**（100% 逐项一致） | **44–373×** |
| 点击「人物」分层聚类（总 128,779 簇 → 48,100 高频 / 默认隐藏 80,679 单脸） | 6,208 ms 热 / **2–3 分钟** | **158.3 ms 冷 / 0.03 ms 缓存** | **> 1,000×** |
| Top 400 簇疑似同人合并检出（41.4 万前景脸，实测检出 7 组，最高 0.785） | — | **211.1 ms 冷 / 0.51 ms 缓存** | 毫秒级 |
| 聚类命名提交（48 张人脸） | **3 分 36 秒 (216,000 ms)** | **19–23 ms**（+0.00 MB WAL） | **~10,000×** |
| 后台 41.4 万前景脸流式重算（工作集峰值 280 MB） | ~216 s / 4,362 MB RAM | **12.1–13.6 s / 280 MB**（并发读中位 10.9 ms） | **16–18× / 15.6× 省内存** |

### 2. 自动化回归与真机桌面自检

- 后端自动化测试：里程碑 8 全量回归 **241 / 241 通过**（0 失败；含 `test_face_review`、`test_workspace_review`、`test_sync_delta_streaming`、`test_sync_recovery`、`test_sync_maintenance`、`test_incremental_learning`、`test_p0_sync_consistency`、`test_phase_d1_unified` 看门狗退出码透传 `0`/`1`/`42` 与 Job Object 清理等全部用例），`scripts/build_reader.py --dry-run` **43 项应用与脚本清单通过**，`desktop/main.js` 与 `desktop/package-win.cjs` 通过 `node --check`。
- `npx tsc --noEmit` & `npm run build`：0 错误，Vite 1,586 模块，已更新 `frontend/dist`。
- Playwright E2E `frontend/tests/nas.cjs`：**9 / 9 通过**（覆盖统一双向同步、新电脑免重扫引导、分层待命名、问题原片清单、多目录、双窗口并发 409 刷新、Token 撤销、`PersonFolders` 样式与 `role_tag` 分类筛选、10,000 张虚拟网格）。
- **工作库锁、离线 16 KiB 页整理与真机自检**：
  - 本地工作区统一通过 `.npc-workspace.lock` OS 级独占锁防止桌面版与 `start.bat` 并发打开同一 SQLite 数据库。
  - `scripts/repack_library.py` 支持对完整关闭后的离线本地备份制作 16 KiB 数据页副本并自动校验 `integrity_check` / `foreign_key_check` / 全表行数 / 人脸特征 SHA-256（原库零修改）。
  - `NasPhotoCatalog.exe --smoke-test` 默认使用自动创建的隔离临时目录与临时库（`nas-smoke-*`，不触碰正式 `library_data/` 或 `config.json`），验证标题、`#root` 渲染挂载与 `desktop_mode` 后自动清理临时目录（此前在生产便携目录与独立解压 RAR 包中均实测退出码 0、约 6.1 s；130,866 张生产库零重扫打开与 WAL 0.00 MB 由生产启动实测验证）。

---

## 六、后续可选演进（已归档当前主目标，余下为长期增强）

1. **真实多机 SMB 网络压测**：在两台连接 `\\YZ_Photo\一中图库` 的真实办公电脑上实测 Sync v3 双向同步（含并发冲突裁决、人物合并、目录移出、SMB 断网恢复与大索引增量 `.npcp` 分片传输）；同时在生产工作台点击一次「排查未入库/损坏原片」接管历史 61 张失败原片。
2. **长期产品增强（P2+）**：人物别名/部门分组档案、定时空闲增量扫描与可视化空间回收中心。
