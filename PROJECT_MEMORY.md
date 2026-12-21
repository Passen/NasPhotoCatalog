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

### 里程碑 5 · Phase D1–D5：统一可编辑桌面应用 + Sync v3 不可变同步 + 分层审核工作台 + 50 万级搜索引擎（2026-12-21 已验收）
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
  - 新增 `scripts/build_desktop.py` 构建免安装便携桌面版 `dist-desktop/NasPhotoCatalog-Desktop-win64/`（含 Electron + `BackendHost.exe` + 嵌入式 Python + 后端 + 前端，零私密/数据库泄漏）；已同步原地部署 `NasPhotoCatalog.exe` 至生产便携目录 `D:\NasPhotoCatalog-Publisher-win64\NasPhotoCatalog-Publisher\`（零重扫打开 130,866 张生产库）。

---

## 五、全量实测基准与验证汇总（2026-12-21）

### 1. 130,866 张生产库只读快照实测（4.4 GB DB · 964,831 人脸）

| 指标 | 优化前（生产实测） | Phase D1–D5 最终版（130k 真实快照实测） | 提升幅度 |
|---|---|---|---|
| 零重扫原地升级（`rel_dir` 回填 + 索引 + FTS5 全文重建 + 新表） | — | **9.69 s**（首次一次性；后续冷启 **53.3 ms**） | 零重扫 |
| 13 万行 `photos_fts` `integrity-check` | — | **260.5 ms · 通过** | 100% 一致 |
| 目录树统计 `directory_counts(4,851 目录)` | 1,516.5 ms | **42.3 ms 冷 / 0.42 ms 缓存** | **35.8× 冷 / 3,610× 热** |
| 目录筛选 `folder_filter('2004')`（B-Tree 范围扫描） | 全表 `substr` 扫描 | **0.14 ms**（`idx_photos_archived_reldir`） | 百倍级 |
| 关键词搜索（精确文件名 / 未命中 miss） | `LIKE` 108–111 ms | **FTS5 19.4–22.7 ms** | **4.9–5.6×** |
| 第 80,000 张深翻页（`OFFSET` vs 3 字段游标） | `OFFSET` 8.3–70.9 ms | **Keyset 游标 0.19 ms**（100% 逐项一致） | **44–373×** |
| 点击「人物」分层聚类（总 128,779 簇 → 48,100 高频 / 默认隐藏 80,679 单脸） | 6,208 ms 热 / **2–3 分钟** | **158.3 ms 冷 / 0.03 ms 缓存** | **> 1,000×** |
| Top 20 高频簇照片数与日期跨度补充（覆盖索引） | 642.2 ms（优化前） | **39.75 ms** | **16.2×** |
| Top 400 簇疑似同人合并检出（41.4 万前景脸，实测检出 7 组，最高 0.785） | — | **211.1 ms 冷 / 0.51 ms 缓存** | 毫秒级 |
| 聚类命名提交（48 张人脸） | **3 分 36 秒 (216,000 ms)** | **19–23 ms**（+0.00 MB WAL） | **~10,000×** |
| 后台 41.4 万前景脸流式重算（工作集峰值 280 MB） | ~216 s / 4,362 MB RAM | **12.1–13.6 s / 280 MB**（并发读中位 10.9 ms） | **16–18× / 15.6× 省内存** |

### 2. 自动化回归与真机桌面自检

- `pytest -q backend\tests`：**101 / 101 通过**（含 D1 统一工作站、D2 Sync v3 / `plan_id` / 磁盘预算 / 学习互斥、D3 分层审核 / 问题清单、D4 FTS5 / `rel_dir` / 游标分页全套单测）。
- `npx tsc --noEmit` & `npm run build`：0 错误，已更新 `frontend/dist`。
- Playwright E2E `frontend/tests/nas.cjs`：**6 / 6 通过**（覆盖统一双向同步、分层待命名、问题原片清单、多目录与 10,000 张虚拟网格）。
- **Win10 IoT Enterprise LTSC (10.0.19044，无 Edge / 无 WebView2) 桌面真机实启自检**：`dist-desktop/NasPhotoCatalog-Desktop-win64/NasPhotoCatalog.exe --smoke-test` **退出码 0（约 5.1 s，无黑框 CMD、无孤儿 Python 进程）**。

---

## 六、后续可选演进（已归档当前主目标，余下为长期增强）

1. **真实多机 SMB 网络压测**：在两台连接 `\\YZ_Photo\一中图库` 的真实办公电脑上实测 Sync v3 并发冲突裁决、SMB 断网恢复与大索引增量 `.npcp` 分片同步；同时在生产工作台点击一次「排查未入库/损坏原片」接管历史 61 张失败原片。
2. **长期产品增强（P2）**：年→月时间轴快速跳转、人物别名/部门分组档案、定时空闲增量扫描与可视化空间回收中心。
