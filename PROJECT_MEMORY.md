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
   - 所有数据库索引与表结构迁移必须**平滑原地升级、100% 兼容现有 130,866 张实拍生产库**，严禁要求清空或重扫 NAS 原片。
   - 生产部署目录 `D:\NasPhotoCatalog-Publisher-win64\NasPhotoCatalog-Publisher\`（含 4.4 GB 生产库）更新前必须有有效备份，且仅替换 `backend/app` 与 `frontend/dist`，绝不动 `library_data/`、`models/`、`config.json`。
   - 严禁在仓库、日志或文档中保存任何 GitHub PAT 或私密凭据。
3. **代码与交付一致性**
   - 修改 `frontend/src` 后必须运行 `npx tsc --noEmit` 与 `npm run build` 同步更新 `frontend/dist`。
   - 修改 `backend/app` 或 `frontend/dist` 后必须通过全量 `pytest`、Playwright `frontend/tests/nas.cjs` 与 `scripts/build_reader.py --dry-run`。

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

---

## 五、全量实测基准与验证汇总（2026-12-21）

### 1. 130,866 张生产库只读快照实测（4.4 GB DB · 964,831 人脸）

| 指标 | 优化前（生产实测） | 最终版（130k 快照实测） | 提升幅度 |
|---|---|---|---|
| 零重扫全量迁移（新索引 + 视觉表 + 媒体哈希列 + 固定封面列） | — | **552 ms**（首次建索引 3.34 s） | 零重扫 |
| 首页最新倒序列表 `list_photos(sort='desc', limit=120)` | — | **11.0 ms** | 毫秒级 |
| 点击「人物」聚类 `GET /api/people/clusters` | 6,208 ms 热 / **2–3 分钟** | **195 ms 冷 / 3.9 ms 热** | **1,592×** |
| 人物统计 `GET /api/people` | 644 ms | **0.08 ms 缓存** | **8,050×** |
| 目录树统计 `directory_counts(4,851 目录)` | 1,516.5 ms | **0.50 ms 缓存** | **3,033×** |
| 聚类命名提交（48 张人脸） | **3 分 36 秒 (216,000 ms)** | **19–23 ms**（+0.00 MB WAL） | **~10,000×** |
| 后台 41.4 万前景脸流式重算（不重聚无关簇） | ~216 s（全站卡死） | **12.1–13.6 s**（并发读中位 **10.9 ms**） | **16–18×** |
| 重算内存工作集峰值（WorkingSet） | **4,362 MB**（Private 6.63 GB） | **峰值 280 MB** | **15.6× 降幅** |
| 单次命名 + 重算 WAL 增量 | **~1,880 MB** | **+24–30 MB** | **60–77× 降幅** |

### 2. 自动化回归与万张基准

- `pytest -v backend\tests`：**80 / 80 通过**（含 `test_people_perf.py` 8 项、`test_phase_b_perf.py` 8 项、`test_phase_c_ux.py` 10 项）。
- `npx tsc --noEmit` & `npm run build`：0 错误，已生成最新 `frontend/dist`。
- `scripts/build_reader.py --dry-run`：30 项应用文件通过。
- Playwright E2E `frontend/tests/nas.cjs`：**6 / 6 通过**（含 10,000 张虚拟网格 `< 150` DOM 卡片实测）。
- 万张全链路基准（`benchmark_nas.py --sync` + `benchmark_visual.py`）：10k 无变化同步 `559 ms → 1.6 ms`、发布提速 26%、同步提速 21%、以图搜图 10k 暖查询 Publisher `103.6 ms` / Reader `82.9 ms`。

---

## 六、下一阶段演进路线（源自 GPT 制作人二次审计，面向 13 万 → 50 万张规模）

> 完整审计报告见会话产物 `nas_photo_catalog_producer_reaudit.md`。核心原则：**新增 100 张照片、改 1 个人名、恢复一次中断，都不应付出重处理整个历史库的代价。**

1. **P0 · 发布与并发可靠性**：
   - 发布确认引入 `plan_id` + 删除量摘要校验（防止预览过期后静默偏离确认内容）；
   - Reader 同步提交前检查本机剩余磁盘空间预算；
   - 统一学习调度互斥（消除导入结束直调与后台学习器竞争，切库等待失败时阻断旧生命周期）；
   - 不可变版本发布协议（断电/强杀不留混合版本，支持回退上一版）。
2. **P1 · 50 万级规模与核心效率**：
   - **持久化失败原片问题清单（`issue_log`）**：接管并逐张管理生产库已有的 **61 张解码失败原片**，支持复制路径/忽略/定向重试；
   - **未知人物分层审核中心**：默认隐藏 8.1 万单脸孤立簇（保留独立收件箱），基于现有 embedding 建立簇代表索引提供「高频未知人物」与「疑似同人合并候选」；
   - **搜索与深分页重构**：FTS5 全文检索 + 规范化 `rel_dir` 索引列 + `(captured_at, file_name, id)` 游标分页；
   - **Reader 真正差量关系同步**：按实体变更版本做 `UPSERT` / 定向 `DELETE`，告别改一个人名整表重建；
   - **本地分桶缓存 + NAS 不可变媒体包**（64–256 MB 包替代百万扁平小文件）+ 视觉搜索后台补签与单矩阵内存掩码。
3. **P2 · 产品完成度**：
   - Reader 启动轻量检测新索引并温和提示增量更新；
   - 年→月时间轴快速跳转 + 人物别名/部门/分组档案 + 导出完整清单报告；
   - 非开发者可视化「资料库健康与维护中心」（空间分析、孤儿隔离清理、安全备份、空闲定时增量扫描）。
