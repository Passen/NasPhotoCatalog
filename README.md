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

- 左侧文件夹树默认折叠。点击箭头展开，点目录名查看该目录和全部下级照片。筛选文件夹会自动展开匹配路径，清空后恢复之前的展开状态。可编辑工作站悬停或聚焦目录可刷新或移出索引，原片保留。
- 点「以图搜图」选择或拖入图片，也可以在图库页按 `Ctrl+V` 粘贴。支持 JPG、PNG、WebP，最大 25 MB、6400 万像素且单边不超过 32768 像素。参考图只在本机内存中处理。
- 默认搜索全部照片，已选目录时可切到「仅当前文件夹」。结果按相似度降序显示，默认最多 30 张。「疑似原图」表示视觉近似，仍需核对连拍细节。工具栏导出当前搜图结果，大图页可单张导出。退出后恢复之前的浏览筛选。
- 所有工作站（以及只读查阅端）都能离线搜索。本机使用缩略图计算特征，旧库或同步后的第一次搜索可能需要等待补齐缓存。视觉签名只存于本机 SQLite，不会写入共享同步目录（Sync v3 / v2）。查看原片大图、定位和导出需要连接 NAS。
- 从旧版源码升级时，工作站重新运行 `setup.bat`，仅只读查阅环境运行 `setup.bat --reader-only`，以安装上传解析依赖 `python-multipart`。重启应用后生效。

## 目录结构

```text
NasPhotoCatalog/
├── desktop/              # Electron 桌面壳源码、Win32 BackendHost 看门狗与打包脚本
├── backend/              # FastAPI + SQLite + SCRFD/ArcFace 主动学习与 Sync v3 引擎
├── frontend/             # React + Vite + Tailwind 前端源码与预编译 dist/
├── scripts/
│   ├── desktop_backend.py  # 桌面版无头本地后端入口（随机 Token + 优雅关停）
│   ├── launch.py           # 浏览器模式启动入口（单实例工作库锁 + 优雅关停）
│   ├── build_desktop.py    # 独立便携桌面版打包脚本（NasPhotoCatalog-Desktop-win64）
│   ├── download_models.py  # ONNX 人脸模型下载与体检脚本
│   ├── repack_library.py   # 离线备份 16 KiB SQLite 数据页整理与校验脚本（保留原库）
│   └── build_reader.py     # 旧版/轻量只读查阅端打包脚本（不含模型与本机数据）
├── config.example.json   # 统一工作站配置示例
├── reader.example.json   # 只读查阅配置示例
├── setup.bat             # 源码环境一键初始化 Python 虚拟环境与模型
├── start.bat             # 开发/浏览器模式启动工作站（默认 http://127.0.0.1:8766）
└── start-reader.bat      # 开发/浏览器模式启动只读查阅端（默认 http://127.0.0.1:8765）
```

## 快速上手（Windows）

### 1. 环境准备（桌面便携版开箱即用；源码运行无需 Node.js）

- 若使用打包好的便携桌面版（`NasPhotoCatalog-Desktop-win64`），解压后直接双击 **`NasPhotoCatalog.exe`** 即可使用，无需安装 Python、Node.js 或 Edge / WebView2。
- 若从源码目录运行，推荐 Windows x64，安装 uv 或 Python 3.11 x64（脚本优先使用 uv），双击或运行：

```bat
setup.bat
```

该脚本会自动创建 `backend\.venv`，安装 Python 依赖，并下载人脸检测与识别模型（`det_10g.onnx` 与 `w600k_r50.onnx`）。

> 若该电脑无需执行本地人脸扫描/模型推理（仍可在桌面版中完整查看、命名、纠错、导出与双向同步，或仅作只读查阅），可跳过模型下载：
> ```bat
> setup.bat --reader-only
> ```
> 无需安装 GPU 驱动或下载任何 `.onnx` 模型文件。

若无法自动下载模型，可先获取 [InsightFace 发布包](https://github.com/deepinsight/insightface/releases/download/v0.7/buffalo_l.zip)，使用 `--archive` 离线导入，或将这两个文件直接放进 `models\buffalo_l\`。

```bat
backend\.venv\Scripts\python.exe scripts\download_models.py --archive buffalo_l.zip
backend\.venv\Scripts\python.exe scripts\download_models.py --check
```

- `--check` 仅读取并报告缺失项，检查文件大小与格式标记。退出码 0 表示检查完成。`--models-dir` 指定安装目录，需与配置文件的 `models_dir` 一致。
- `--url` 可指定可信的 HTTPS 镜像，`--with-optional` 可额外下载 OpenCV YuNet/SFace 回退模型。模型缺失时仍可浏览、编辑、双向同步与建立目录缩略图索引，补齐模型并重启后可继续人脸识别。
- `library_dir` 必须位于本机硬盘，绝不可放入 NAS。桌面便携版检测同目录存在 `portable.flag` / `config.json` / `library_data` 时使用同目录配置，否则写入 `%LOCALAPPDATA%\NasPhotoCatalog\config.json`；浏览器模式可通过 `NAS_CATALOG_CONFIG` 指定独立配置文件。为保护人名和缩略图，请按团队角色限制共享同步目录的 SMB 访问权限。

### 2. 启动方式（推荐桌面应用）

- **推荐方式：双击 `NasPhotoCatalog.exe`（独立桌面应用）**
  - 无黑框 CMD 窗口、单实例防重、内置输入框右键剪切/复制/粘贴（方便直接粘贴 `\\NAS\Photos` 等 UNC 路径）与 `Ctrl + + / - / 0` 缩放；后台扫描或同步期间支持最小化到系统托盘，关闭窗口自动触发优雅关停与 SQLite WAL 检查点。
  1. 首次启动在引导页或「设置」中填入 NAS 原片根目录（例如 `\\NAS\Photos`）与共享同步目录（例如 `\\NAS\Photos\_NasPhotoCatalog`）。
  2. 新建图库可选择扫描整根或点击「＋ 添加子文件夹」逐个添加目录；若团队共享目录已有数据，直接点击顶部「双向同步 NAS」即可一键拉取全部索引与缩略图。
  3. 任意工作站均可在「人物」页完成分层命名、疑似同人合并、纠错、导出原片与新增目录扫描；编辑完成后点击「双向同步 NAS」执行 **Sync v3 不可变双向同步**（拉取 → 三路自动合并 → 推送，支持冲突裁决与历史版本回退，同时兼容拉取/发布旧版 v2 只读索引）。
  4. 即使断开 NAS，也可离线检索人名、浏览缩略图与 `Ctrl+V` 以图搜图；连回 NAS 后即可查看原图、资源管理器定位或原字节导出 JPG+RAW。
- **开发 / 浏览器模式（`start.bat` / `start-reader.bat`）**
  - 仅在开发调试或需要纯浏览器访问时使用：`start.bat` 启动统一可编辑工作站（默认 `http://127.0.0.1:8766`，可用 `NAS_CATALOG_PORT` 修改端口）；`start-reader.bat` 启动只读查阅模式（默认 `http://127.0.0.1:8765`，可用 `NAS_CATALOG_READER_PORT` 修改端口，兼容同步 v2 索引与 Sync v3 拉取）。
  - **单进程工作库锁（`.npc-workspace.lock`）**：每个本地工作区目录通过 OS 级文件锁 `.npc-workspace.lock` 保证同时仅有一个后端进程持有。若在同一工作库上同时启动 `NasPhotoCatalog.exe` 与 `start.bat`，后启动的实例会被安全拦截并提示“此图库已在另一个程序中打开”，不会损坏 SQLite 索引；日常使用建议仅运行 `NasPhotoCatalog.exe`（`start-reader.bat` 始终隔离在独立的只读工作区目录中，与工作站目录互不冲突）。

### 3. 构建独立桌面版与轻量只读查阅端

#### 3.1 构建独立便携桌面版（推荐分发）

在 Windows x64 下先构建 Electron 桌面壳（`node package-win.cjs` 会自动检测并用 `.NET 4.0 csc.exe` 编译缺失或过期的 `BackendHost.cs`），再用 `scripts\build_desktop.py` 组装便携目录（默认要求通过 `--python-dir` 或根目录 `python/` 提供嵌入式 Python，开发调试可显式加 `--allow-no-python`；可选 `--zip` 压缩、可选 `--models-dir` 校验并内置 `.onnx` 模型；自动打包 `LICENSE`、校验前端资源并排除 `library_data/`、`config*.json`、`.env*`、`*.db*`、`*.sqlite*`、符号链接等）：

```bat
cd desktop
node package-win.cjs
cd ..
backend\.venv\Scripts\python.exe scripts\build_desktop.py --python-dir path\to\python-embed --dry-run
backend\.venv\Scripts\python.exe scripts\build_desktop.py --python-dir path\to\python-embed --zip
```

默认输出至 `dist-desktop\NasPhotoCatalog-Desktop-win64`（含 `NasPhotoCatalog.exe`、`resources\BackendHost.exe`、`LICENSE`、嵌入式 Python、后端/前端产物与 `使用说明.txt`）。可使用 `NasPhotoCatalog.exe --smoke-test` 进行无侵入冒烟自检：它会自动创建隔离临时目录与临时库（`nas-smoke-*`，不触碰正式 `library_data/` 或 `config.json`），校验页面标题、`#root` 渲染挂载与 `desktop_mode`，并在退出时自动清理临时目录。

#### 3.2 构建旧版/轻量只读查阅端（v2 兼容分发）

在 Windows x64 + Python 3.11 下执行。`--dry-run` 只校验应用和前端资源清单。实际打包可选择以下任一来源。

- `--embed-zip` 使用从 [Python 官网](https://www.python.org/downloads/windows/) 获取的 Python 3.11 Windows embeddable package (64-bit) 原始文件。下例将该文件命名为 `python-embed.zip`。需要 pip 联网安装 `scripts/reader-requirements.txt` 中的依赖。
- `--python-dir` 使用预先装好查阅依赖的可信便携运行时目录，内含 `python.exe`、`python311._pth`、标准库及 `Lib\site-packages`。不要指向普通虚拟环境或个人工作目录。

```bat
backend\.venv\Scripts\python.exe scripts\build_reader.py --dry-run
backend\.venv\Scripts\python.exe scripts\build_reader.py --embed-zip python-embed.zip
```

默认输出 `dist-reader\NasPhotoCatalog-Reader-win64.zip`，可用 `--output` 修改。脚本先在隔离目录中试导入查阅应用，校验其未安装 scikit-learn、SciPy、ONNX Runtime，再替换目标 ZIP。查阅端解压后运行 `start-reader.bat`（只读模式，兼容 v2 索引与 Sync v3 拉取），无需 Node.js、系统 Python 或人脸模型。启动脚本支持 `--no-browser`。

## 开发与测试

从项目根目录运行。浏览器测试使用临时图库和本机 Chrome，可通过 `CHROME_PATH` 和 `PYTHON_BIN` 指定浏览器及 Python 解释器。万张基准使用合成照片和向量，`--sync` 额外验证发布和同步。对于已完成备份的大规模离线 SQLite 图库，可使用 `scripts\repack_library.py <源备份.db> <新输出.db>` 在本机磁盘上制作 16 KiB 数据页副本并自动校验表完整性、外键、行数与人脸向量摘要（严格只读源备份，不修改原库与配置）。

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
