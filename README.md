# 人物分类图库 · NasPhotoCatalog

面向局域网共享存储（NAS / SMB）的**统一可编辑桌面版人物照片索引与分类系统**。原片始终留在 NAS 原位置，本机仅保存轻量 SQLite 索引与缩略图缓存；支持独立 Windows 桌面应用 **`NasPhotoCatalog.exe`**（无黑框 CMD、无 Edge/WebView2 依赖，原生兼容 Win10 LTSC / Win11）、多端统一可编辑与 **Sync v3 不可变双向同步**、未知人物分层审核工作台、问题原片持久化清单，以及面向 50 万张规模的 FTS5 全文搜索与游标深分页。

## 核心特性

- **独立桌面应用 + 统一可编辑工作站（告别黑框 CMD 与维护端/查阅端割裂）**
  - **桌面壳 (`NasPhotoCatalog.exe`)**：基于 Electron 34.5.8 + Win32 `BackendHost.exe` Job Object 进程看门狗，双击直接启动，单实例防重、随机 256-bit 本地 Token 鉴权、任务进行中防误关护栏，关闭窗口零孤儿 Python 进程。
  - **所有工作站均可查看与编辑**：任何安装了本软件的电脑均可浏览、搜索、命名、合并、纠错、导出原片与扫描新增目录（无模型电脑也可完整查看与编辑；仅显式设置 `NAS_CATALOG_READONLY=1` 时进入只读模式）。
  - **Sync v3 不可变双向同步**：点击「双向同步 NAS」执行拉取→三路自动合并→推送，采用不可变版本记录（支持历史回退）、32 MB `.npcp` 媒体分片包、可选模型指纹化 `float16` 向量包与显式冲突裁决，同步前自动检查磁盘空间预算；启动时轻量检测远端更新提醒。
- **未知人物分层审核与资料库健康中心**
  - **分层待命名工作台**：默认聚焦「高频未知人物」（隐藏数万单脸孤立簇），内置「疑似同人一键合并」（基于现有向量质心匹配并记忆排除对）与「单脸收件箱」批量标为路人。
  - **持久化问题原片清单 (`issue_log`)**：自动记录解码失败/空文件/权限异常原片，提供零重扫「排查未入库/损坏原片」、一键重试、忽略/恢复、资源管理器定位与 CSV 导出。
- **面向 50 万张规模的高性能检索引擎**
  - 零重扫原地升级 `rel_dir` 覆盖索引、SQLite FTS5 `trigram` 全文搜索与 3 字段 `(captured_at, file_name, id)` 游标深分页，实测 130,866 张（4.4 GB）生产库第 8 万张深翻页仅 **0.19 ms**、4,851 目录统计冷启 **42 ms**。
- **双机安全隔离与原片零改动**：运行中的 SQLite 与 WAL 始终位于各台电脑本地硬盘（绝不放入 SMB 共享），原片零复制、零移动。
- **原生文件定位**：任意照片、人物核对、问题清单或大图预览一键调用 Win32 `SHOpenFolderAndSelectItems`，直接打开 NAS 文件夹并高亮选中对应原图。

## 按文件夹和参考图找照片

- 左侧文件夹树默认折叠。点击箭头展开，点目录名查看该目录和全部下级照片。筛选文件夹会自动展开匹配路径，清空后恢复之前的展开状态。维护端悬停或聚焦目录可刷新或移出索引，原片保留。
- 点「以图搜图」选择或拖入图片，也可以在图库页按 `Ctrl+V` 粘贴。支持 JPG、PNG、WebP，最大 25 MB、6400 万像素且单边不超过 32768 像素。参考图只在本机内存中处理。
- 默认搜索全部照片，已选目录时可切到「仅当前文件夹」。结果按相似度降序显示，默认最多 30 张。「疑似原图」表示视觉近似，仍需核对连拍细节。工具栏导出当前搜图结果，大图页可单张导出。退出后恢复之前的浏览筛选。
- 维护端和查阅端都能离线搜索。本机使用缩略图计算特征，旧库或同步后的第一次搜索可能需要等待补齐缓存。视觉签名只存于本机 SQLite，不改变共享索引 v2。查看原片大图、定位和导出需要连接 NAS。
- 从旧版源码升级时，维护端重新运行 `setup.bat`，查阅端运行 `setup.bat --reader-only`，以安装上传解析依赖 `python-multipart`。重启应用后生效。

## 目录结构

```text
NasPhotoCatalog/
├── backend/              # FastAPI + SQLite + SCRFD/ArcFace 主动学习引擎
├── frontend/             # React + Vite + Tailwind 前端源码与预编译 dist/
├── scripts/
│   ├── download_models.py  # 维护端 ONNX 模型下载与体检脚本
│   └── build_reader.py     # 轻量查阅端打包脚本（不含模型与本机数据）
├── config.example.json   # 维护端配置示例
├── reader.example.json   # 查阅端配置示例
├── setup.bat             # 一键初始化 Python 虚拟环境与模型（维护端）
├── start.bat             # 启动 NAS 维护端（默认 http://127.0.0.1:8766）
└── start-reader.bat      # 启动 NAS 查阅端（默认 http://127.0.0.1:8765）
```

## 快速上手（Windows）

### 1. 环境准备（无需 Node.js，已内置预编译前端）

- 推荐 Windows x64，安装 uv 或 Python 3.11 x64。安装脚本优先使用 uv。
- 克隆仓库后，在维护端电脑双击或运行：

```bat
setup.bat
```

该脚本会自动创建 `backend\.venv`，安装 Python 依赖，并下载维护端所需的 2 个核心人脸模型（`det_10g.onnx` 与 `w600k_r50.onnx`）。

> 若仅部署**查阅端**，可跳过模型下载：
> ```bat
> setup.bat --reader-only
> ```
> 查阅端无需安装 GPU 驱动或下载任何 `.onnx` 模型文件。

若维护端无法自动下载，可先获取 [InsightFace 发布包](https://github.com/deepinsight/insightface/releases/download/v0.7/buffalo_l.zip)，使用 `--archive` 离线导入，或将这两个文件直接放进 `models\buffalo_l\`。

```bat
backend\.venv\Scripts\python.exe scripts\download_models.py --archive buffalo_l.zip
backend\.venv\Scripts\python.exe scripts\download_models.py --check
```

- `--check` 仅读取并报告缺失项，检查文件大小与格式标记。退出码 0 表示检查完成。`--models-dir` 指定安装目录，需与配置文件的 `models_dir` 一致。
- `--url` 可指定可信的 HTTPS 镜像，`--with-optional` 可额外下载 OpenCV YuNet/SFace 回退模型。模型缺失时仍可建立目录和缩略图索引，补齐模型并重启后可继续识别。
- 维护端首次启动生成 `config.json`，查阅端生成独立的 `reader.json`。可通过 `NAS_CATALOG_CONFIG` 指定配置文件，避免两端共用同一文件。`library_dir` 需位于本机磁盘。为保护人名和缩略图，请限制共享索引目录的访问权限，建议仅维护端可写。

### 2. 启动维护端与查阅端

- **维护端（扫描、打标与发布索引）**：运行 `start.bat`，浏览器自动打开 `http://127.0.0.1:8766`（可通过环境变量 `NAS_CATALOG_PORT` 修改端口）。
  1. 首次启动在引导页填写 NAS 原片路径（例如 `\\NAS\Photos`）与专用索引保存目录（例如 `\\NAS\Photos\_NasPhotoCatalog`）。
  2. 选择扫描整个根目录，或点击「＋ 添加子文件夹」逐个添加需要索引的目录。
  3. 扫描完成后在「人物」页完成聚类命名与待确认核对，点击顶部「保存到 NAS」，核对空间与增量体积后确认保存。
- **查阅端（日常查图与原片导出）**：运行 `start-reader.bat`，浏览器自动打开 `http://127.0.0.1:8765`（可通过 `NAS_CATALOG_READER_PORT` 修改端口）。
  1. 在「设置」中填写与维护端一致的 NAS 原片路径和共享索引目录。
  2. 点击「同步索引」，此后即使断开 NAS 也可离线检索人名和浏览缩略图；连回 NAS 即可预览原图、定位原片或批量原字节导出 JPG+RAW。

### 3. 构建便携查阅端

在 Windows x64 + Python 3.11 下执行。`--dry-run` 只校验应用和前端资源清单。实际打包可选择以下任一来源。

- `--embed-zip` 使用从 [Python 官网](https://www.python.org/downloads/windows/) 获取的 Python 3.11 Windows embeddable package (64-bit) 原始文件。下例将该文件命名为 `python-embed.zip`。需要 pip 联网安装 `scripts/reader-requirements.txt` 中的依赖。
- `--python-dir` 使用预先装好查阅依赖的可信便携运行时目录，内含 `python.exe`、`python311._pth`、标准库及 `Lib\site-packages`。不要指向普通虚拟环境或个人工作目录。

```bat
backend\.venv\Scripts\python.exe scripts\build_reader.py --dry-run
backend\.venv\Scripts\python.exe scripts\build_reader.py --embed-zip python-embed.zip
```

默认输出 `dist-reader\NasPhotoCatalog-Reader-win64.zip`，可用 `--output` 修改。脚本先在隔离目录中试导入查阅应用，校验其未安装 scikit-learn、SciPy、ONNX Runtime，再替换目标 ZIP。查阅端解压后运行 `start-reader.bat`，无需 Node.js、系统 Python 或人脸模型。启动脚本支持 `--no-browser`。

## 开发与测试

从项目根目录运行。浏览器测试使用临时图库和本机 Chrome，可通过 `CHROME_PATH` 和 `PYTHON_BIN` 指定浏览器及 Python 解释器。万张基准使用合成照片和向量，`--sync` 额外验证发布和同步。

```bat
backend\.venv\Scripts\python.exe -m pytest -v backend\tests
backend\.venv\Scripts\python.exe backend\scripts\benchmark_nas.py --sync
backend\.venv\Scripts\python.exe backend\scripts\benchmark_visual.py
cd frontend
npm ci
npx tsc --noEmit
npm run build
npm install --no-save playwright
node tests\nas.cjs
```

## 模型与开源许可

本项目代码采用 [MIT License](LICENSE) © 2026 Passen。模型权重不随代码分发，使用前请核对 [InsightFace](https://github.com/deepinsight/insightface) 与 [OpenCV Zoo](https://github.com/opencv/opencv_zoo) 的模型许可及用途限制。字体另见 [Inter 许可](frontend/public/fonts/Inter-LICENSE.txt)。
