# NasPhotoCatalog · 项目记忆与工程进度（PROJECT_MEMORY.md）

> 本文档为 **Antigravity** 与 **Codex** 协作维护的持久化项目记忆，用于跨会话保留架构红线、生产库画像、已完成里程碑、实测性能基线及后续路线图。每当对话上下文接近满载或完成重要阶段时自动压缩更新。

---

## 一、项目定位与核心架构红线

1. **双机协同严格隔离（维护端 `publisher` / 查阅端 `reader`）**
   - 原片始终留在 NAS / SMB 原路径，**严禁移动、改写或复制用户原片**。
   - 运行中的 SQLite 与 WAL 必须位于各台电脑本机硬盘（严禁放入 SMB 共享）。
   - 共享索引 v2（`index-manifest.json`、`catalog.jsonl.gz`、`media/*.webp`）严格按字段白名单发布与同步，绝不含原片、人脸向量、反馈表、排除目录或本机密钥。
   - 查阅端保持完全只读、零模型依赖（打包不得包含 `onnxruntime`、`sklearn`、`scipy`、`.onnx`、`.db` 或本机配置）。
2. **零重扫与生产数据保护红线**
   - 所有数据库索引与查询优化必须**平滑原地迁移、100% 兼容现有生产库**，严禁要求用户清空重建或重新扫描已建档的 13 万张 NAS 原片。
   - 生产部署目录 `D:\NasPhotoCatalog-Publisher-win64\NasPhotoCatalog-Publisher\`（含 4.37 GB 生产库）**未经用户明确确认严禁停止进程、修改或覆盖**；任何验证均在隔离只读快照副本上执行并在退出时清理临时目录。
   - 严禁在仓库、日志或文档中保存任何 GitHub PAT 或私密凭据。
3. **代码与交付一致性**
   - 修改 `frontend/src` 后必须运行 `npx tsc --noEmit` 与 `npm run build` 同步更新 `frontend/dist`。
   - 修改 `backend/app` 或 `frontend/dist` 后必须通过全量 `pytest`、Playwright `frontend/tests/nas.cjs` 与 `scripts/build_reader.py --dry-run`。

---

## 二、协作约定与本机工具链

- **双 Agent 分工（用户明确要求共同完成，不单干）**：
  - **Antigravity**：架构规划、只读生产库性能画像、核心底座设计与独立审查验收、隔离快照压测及本文档维护。
  - **Codex (`gpt-6.3-astra`)**：核心路由/服务/前端工程实现、交叉代码审查、SQLite 查询计划验证与回归测试补齐。
- **本机 Codex CLI 路径与调用参数**：
  - 可执行文件：`C:\Users\Administrator\AppData\Local\OpenAI\Codex\bin\6345be12207e4cb0\codex.exe`（同目录含 `codex-code-mode-host.exe`；**不要使用** `.codex\.sandbox-bin\codex.exe`，其缺失 host 会退化到 GUI 模式）。
  - 非交互模式：`--ask-for-approval never exec --ignore-user-config -m gpt-6.3-astra -c 'windows.sandbox="elevated"' --disable computer_use --disable browser_use -s <read-only|workspace-write> -C "D:\Agy-Work\NasPhotoCatalog" --skip-git-repo-check --ephemeral -o <outFile> -`（PowerShell 传参务必使用单引号 here-string `@'...'@` 防反引号转义）。
  - 若用户在 Codex Desktop 客户端中为本仓库打开了可见线程，后续可改用 `codex queue --thread <id> --resume` 实现客户端实时可见协作。
- **本机工具链路径**：
  - Python 测试环境：`D:\Agy-Work\AutoSelectZP\backend\.venv\Scripts\python.exe`
  - Node / npm / npx：`C:\Users\Administrator\AppData\Local\Programs\nodejs\`
  - Playwright：`CHROME_PATH=C:/Program Files/Google/Chrome/Application/chrome.exe`，`NODE_PATH=%USERPROFILE%\.cache\codex-runtimes\codex-primary-runtime\dependencies\node\node_modules`
  - Git（无 `git.exe`）：`D:\Agy-Work\.tools\git-py\Scripts\python.exe`（`dulwich`），远端仓库 `https://github.com/Passen/NasPhotoCatalog.git`（优化前基线提交已备份至 `main`：`1ff13c1d9e4c1a24ef85bb50d7ac4b7bb1e15e08`）。

---

## 三、真实生产环境画像与“人物页/改名极慢”根因（2026-12-21 只读实测）

- **硬件与生产库规模**（`D:\NasPhotoCatalog-Publisher-win64\NasPhotoCatalog-Publisher\library_data\nas-publisher-e6024c6e4d8e171f\library.db`）：
  - 宿主机：15.7 GB RAM / 512 GB NVMe SSD；生产维护端 `PID 11160` 持续运行（代码与基线 `1ff13c1d` SHA-256 完全一致）。
  - 数据库体积：`library.db` **4,368.60 MB** + `library.db-wal` **1,880.25 MB** + `shm` **3.66 MB**（合计 **6.25 GB**）。
  - 记录规模：**130,866 张照片**（`archived=0`，4,851 个目录）、**964,831 张人脸**（`cache/faces/` 下约 96.5 万个扁平 WebP）：
    - 前景人脸（`is_background=0`）：**414,006**（约 808.6 MB 向量 + 70.6 MB 关键点），其中未命名 **402,939** 张、跨 **129,856** 个聚类（单张孤立簇 81,147 个；Top 1 簇 1,389 张）。
    - 背景路人脸（`is_background=1`）：**550,825**（占表体积约 57%，约 1.08 GB 向量 + 93.9 MB 关键点）。
- **实测卡顿四大叠加根因**（现场抓包到一次真实聚类命名：`09:52:52 → 09:56:28` 耗时 **3 分 36 秒**，内存暴涨至 **6.63 GB Private / 4.26 GB WorkingSet**，WAL 膨胀至 **1.88 GB**）：
  1. **每次命名/确认都同步全库重训 + 二次复杂度重聚类**：`ActiveFaceLearner.retrain_and_reclassify()` 一次性加载 41.4 万条 512 维向量进内存，并把 40.3 万张未命名人脸送入 $O(N \cdot K \cdot D)$ 的 `cluster_unknowns()` 重新聚类（实测约 144 秒 CPU），随后把 40 万行 `cluster_id` 全量回写数据库，直接打爆 1.88 GB WAL 并长时间独占 HTTP `_write_lock` 与 SQLite 写锁。
  2. **人物聚类页无覆盖索引，双次随机回表 80 万次**：`GET /api/people/clusters` 仅靠 `idx_faces_bg_source_cluster` 无法覆盖 `salience_score`/`photo_id`/`id`，对 40.3 万行做两次随机表回查（热态 6.2 秒，冷缓存或撞上写锁时等待 2–3 分钟）。
  3. **单连接全局 `RLock` 抵消 WAL 并发优势 + 目录统计全表重复扫**：所有只读请求与后台写共用单连接锁；每次命名后前端还会链式触发全量 `listFolders()`（扫 13 万照片拼 4,851 个目录耗时 1.5 秒）与重复 `loadData()`。
  4. **前端缺少防重与局部更新**：命名按钮无提交态防重复点击、不支持 `Enter` 提交、刷新清空相邻聚类草稿、无法直接给已有分类改名（后端 `PATCH /api/people/{id}` 未接 UI）、`persons` 引用变化导致重复拉取。

---

## 四、已完成里程碑：Phase 1+2 · 人物页毫秒级加载与命名秒级提交（零重扫 · 2026-12-21）

### 1. 工程改造摘要（Antigravity × Codex 联合实现与交叉审查）

- **数据库层（`backend/app/database.py`、`backend/app/runtime.py`、`backend/app/services/catalog.py`）**：
  - 实现 **WAL 读写连接分离**（主写连接 + 线程局部 `?mode=ro` 只读连接池 + `PRAGMA busy_timeout=15000` / `temp_store=MEMORY` / 页缓存调优 + 安全关闭读屏障 `_reading` 计数锁）。
  - 零重扫自动增量创建覆盖索引 `idx_faces_unassigned_cluster_cover(cluster_id, salience_score DESC, id, photo_id) WHERE is_background=0 AND assignment_source='unassigned' AND cluster_id IS NOT NULL`（96.5 万行表实测建索引仅需 **3.34 秒**）。
  - 引入基于 `(write_seq, PRAGMA data_version)` 的自动失效只读查询缓存 `cached_query(..., immutable=...)`、原子事务上下文 `transaction()`、单人封面增量刷新 `refresh_person_cover_in()` 与被动检查点 `checkpoint_passive()`。
- **主动学习与后台调度（`backend/app/services/face_learning.py`、`backend/app/routers/photos.py`）**：
  - `retrain_and_reclassify()` 改为 **4,096 行分批流式扫描**（使用 `INDEXED BY idx_faces_bg` 跳过 57% 背景行，零 `TEMP B-TREE`），峰值内存恒定低位。
  - 默认 `recluster_all=False`：**增量保留无关未命名聚类的 `cluster_id`**，仅对新增/刚解除归属的人脸局部聚类，彻底消除 40 万行无效重聚与 1.88 GB WAL 写放大。
  - 写回按 **500 行分片事务** 提交并校验目标人物仍存在、绝不覆盖并发人工标注；完成后触发 `checkpoint_passive()`。
  - 向量化动态容量 `cluster_unknowns()`；新增防抖合并后台调度器 `BackgroundFaceLearner`（不占 HTTP `_write_lock`、切换图库或移出目录前安全取消并等待空闲）。
  - 取消导入/补扫任务时跳过同步全库重训，立即释放界面。
- **人物与系统接口（`backend/app/routers/people.py`、`backend/app/routers/system.py`、`backend/app/services/nas_folders.py`）**：
  - `GET /api/people` 使用索引聚合 + `cached_query`，并附带 `learning_status`。
  - `GET /api/people/clusters` 使用 `idx_faces_unassigned_cluster_cover` 零回表分页计数 + `WITH samples AS MATERIALIZED` 精准抽样；新增 `sample_limit`（默认 48，范围 1–96）与单组 `cluster_id` 展开参数。
  - `name_cluster` / `assign_face` / `reject_face` / `toggle_face_background` / `merge_persons` / `delete_person` 全部改为**单事务原子落库 + 即时更新人物封面**；前景人脸超过 5,000 时 `trigger_learning` 自动转后台异步合并执行；重命名冲突返回明确 `409`。
  - `nas_folders.directory_counts()` 接入 `db.cached_query(..., immutable=True)` 不可变元组缓存，写入自动失效。
- **前端体验与交互修复（`PeopleStudio.tsx`、`NasPhotoViewer.tsx`、`App.tsx`、`api.ts`、`types.ts`、`index.css`）**：
  - `PeopleStudio` 默认每组首屏抽样 16 张、支持一键展开 48 张；接入加载态/失败重试、单组提交锁定（「保存中…」）、`Enter` 回车提交、`AbortController` 取消过期请求、局部更新聚类列表并保留相邻草稿、后台归类状态非阻塞轮询与无闪烁静默刷新。
  - 接通已有后端能力：人物墙/核对页/侧边栏**人物搜索**、已知人物**行内改名与角色编辑**（`PATCH /api/people/{id}`）。
  - 命名/确认改走轻量 `onPeopleUpdated()`（不再误触发全量 4,851 目录扫描）；修复 `activeJob` 轮询定时器 600 ms 重建抖动。

### 2. 130,866 张真实生产库只读快照压测对比（零写入生产库，零重扫）

> 测试方式：通过 SQLite `mode=ro` + `backup()` API 从生产 4.37 GB `library.db` 拷贝隔离快照，跑完升级迁移、接口实测、命名 48 张与后台 41.4 万前景脸流式重算并校验并发读，结束后自动清理临时目录。

| 实测指标（130,866 张图 · 964,831 张人脸 · 4.37 GB DB） | 优化前（生产实测） | 优化后（130k 快照实测） | 提升幅度 |
|---|---|---|---|
| 首次升级建覆盖索引（一次性，零重扫） | — | **3.34 s** | 无需重扫 |
| 点击「人物」加载统计 `GET /api/people` | 644 ms（热） | **171.0 ms 冷 / 0.08 ms 缓存** | **8,050×**（命中） |
| 点击「人物」加载聚类列表 `GET /api/people/clusters` | 6,208 ms 热 / **2–3 分钟**（冷或撞锁） | **170.6 ms 冷 / 3.9 ms 热** | **1,592×**（热态） |
| 聚类翻页（第 2 页）/ 单组展开至 48 张 | 6,200+ ms | **6.4 ms / 1.0 ms** | **~1,000×** |
| 目录树统计 `directory_counts(4,851 dirs)` | 1,516.5 ms | **506.6 ms 冷 / 0.55 ms 缓存** | **2,757×**（命中） |
| 聚类命名提交（48 张人脸）界面响应 | **3 分 36 秒 (216,000 ms)** | **19.3 ms**（+0.00 MB WAL） | **11,192×** |
| 后台全库重算（414,006 前景人脸）耗时 | ~216 s（全程卡死 UI 与读请求） | **12.06 s**（后台无阻塞，无关聚类 ID 不变） | **17.9×** |
| 重算期间并发刷人物聚类延迟（40 次采样） | 阻塞至结束（>3 分钟） | **中位 10.4 ms**（最大 204.8 ms） | **零卡死** |
| 重算期间工作集内存峰值（WorkingSet） | **4,362 MB**（Private 6,789 MB） | **峰值 279.4 MB**（增量 +30.6 MB） | **15.6× 降幅** |
| 单次命名+重算 WAL 日志增量 | **~1,880 MB** | **+24.27 MB**（含被动 checkpoint） | **77× 降幅** |

### 3. 自动化回归验证（2026-12-21）

- 后端单测：`pytest -v backend\tests` → **62 / 62 通过**（含 `test_people_perf.py` 8 项新增覆盖索引字节码/查询计划/缓存失效/并发读与流式冲突测试）。
- 前端校验：`npx tsc --noEmit` 0 错误；`npm run build` 更新 `frontend/dist`（`index-DKOW6c16.js` / `index-DMGZLP9t.css`）。
- 查阅端清单：`scripts/build_reader.py --dry-run` → 29 项应用文件通过。
- 浏览器 E2E：`node frontend\tests\nas.cjs` → **5 / 5 场景全部通过**。
- 万张合成全链路（含 v2 发布与查阅端同步）：`backend\scripts\benchmark_nas.py --sync` → **全通过**（15k 向量冷分类 `1,703.4 ms` / 0 错分、重复分类 `431.1 ms` / 0 冗余写回、人物筛选 `2.1 ms`、多人交集 `2.2 ms`、人物墙 `0.4 ms`、v2 发布/查阅端同步/改名零媒体增量同步全通过）。

---

## 五、后续优化路线图（源自联合审计报告）

> 详细源码级诊断见本会话产物 `nas_photo_catalog_audit.md`。以下按投入产出比排序，供后续分阶段与 Codex 协同推进：

1. **阶段 B · SMB 吞吐与发布/同步架构升级**
   - **P0-2**：去掉查阅端 `photo_visual_sigs` 对 `photos` 的 `ON DELETE CASCADE`，改为绑定缩略图内容指纹，避免改一个人名同步后清空数万张以图搜图特征。
   - **P1-1**：查阅端无变化同步入口先比对远程 `catalog_sha256` 与本机 `synced_sha`，毫秒级秒返不再全量重读并哈希 `catalog_media`。
   - **P0-4 & P1-2**：发布/同步接入 `JobManager` 后台进度与可取消；预估弹窗与确认发布通过 `plan_id` 复用压缩快照；`media/*.webp` 4–8 线程并发传输；修复 `catalog.py` 中 `st_mtime_ns >= stamp` 在粗粒度 SMB 下的全量误重读。
   - **P0-3 & P0-5**：阶段 1 JPEG 单次读入内存完成哈希/EXIF/降采样；阶段 2 生产者-消费者降采样流水线 + ArcFace 动态 batch 探测 + CPU 线程限流。
   - **P0-6 & P1-7**：后台识别期间按数据版本号刷新（消除 1.8s 刷新风暴）；预览加 L1 编码字节 LRU 缓存（免 SMB stat 与重编码）；缩略图/头像 URL 版本化 + `immutable` 浏览器缓存。
2. **阶段 C · 专业查图与人物审核体验**
   - **P1-6 & P1-9**：照片网格行级虚拟滚动 + 游标分页（消除 5,000 张刷新截断）；拍摄时间正/倒序切换、日期范围筛选、**多选勾选导出**（仅 JPG/RAW、保留目录、记住上次导出路径、合照防重复读 SMB、失败精准重试）。
   - **P1-10 & P2-1**：核对页点击人脸头像直弹原图预览、待确认批量勾选确认/拒绝、前端接通一键标路人（`toggle-background`）、手动固定人物封面（不被重训覆盖）。
   - **P1-11 & P1-13**：大图预览取消切图卸载重挂（缩略图→高清无闪白、保留面板态）、滚轮缩放/平移、悬停人脸框联动、相邻预加载、细粒度报错重试；查阅端同步保留当前筛选上下文。
3. **P3 · 十万级生产库体量治理（可选独立维护工具）**
   - 当前生产库中 550,825 张背景路人脸占用了 ~1.17 GB 数据库空间及 55 万个扁平裁图文件；后续可提供“归档/瘦身背景路人特征与裁图”可选工具（不动前景人脸、不重扫原片），可将 4.37 GB 生产库瘦身约一半并大幅降低 NTFS 单目录文件数。
