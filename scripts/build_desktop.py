"""Build a standalone portable Windows x64 desktop distribution (`NasPhotoCatalog-Desktop-win64`).

Packages:
  - Electron desktop shell (`NasPhotoCatalog.exe`, `resources/app.asar`, `resources/BackendHost.exe`, DLLs/PAKs)
  - Embedded Python runtime (supplied via `--python-dir` or auto-detected)
  - Backend application (`backend/app`) and headless launcher (`scripts/desktop_backend.py`)
  - Built frontend (`frontend/dist`)
  - Optional ONNX face models (`--models-dir`, omitted by default for lightweight workstations)

NEVER bundles `library_data/`, `config.json`, `*.db`, `*.log`, `.venv`, or `__pycache__`.
"""
from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ELECTRON_DIR = ROOT / "desktop" / "release" / "NasPhotoCatalog-win32-x64"
DEFAULT_OUT_DIR = ROOT / "dist-desktop" / "NasPhotoCatalog-Desktop-win64"
DEFAULT_PYTHON_CANDIDATES = [
    Path(r"D:\NasPhotoCatalog-Publisher-win64\NasPhotoCatalog-Publisher\python"),
    ROOT / "python",
]

FORBIDDEN_NAMES = {"library_data", "config.json", "reader.json", "__pycache__", ".pytest_cache", ".git", "node_modules"}
FORBIDDEN_SUFFIXES = {".db", ".db-wal", ".db-shm", ".pyc", ".pyo", ".log"}


def _ignore_junk(_dir: str, names: list[str]) -> set[str]:
    ignored: set[str] = set()
    for name in names:
        if name in FORBIDDEN_NAMES or Path(name).suffix.lower() in FORBIDDEN_SUFFIXES:
            ignored.add(name)
    return ignored


def _resolve_python_dir(explicit: str) -> Path | None:
    if explicit:
        p = Path(explicit)
        if not (p / "python.exe").is_file():
            raise FileNotFoundError(f"指定的嵌入式 Python 目录缺少 python.exe: {p}")
        return p
    for cand in DEFAULT_PYTHON_CANDIDATES:
        if (cand / "python.exe").is_file():
            return cand
    return None


def _collect_manifest(electron_dir: Path, python_dir: Path | None, models_dir: Path | None) -> dict[str, int]:
    app_files = [
        p for p in (ROOT / "backend" / "app").rglob("*")
        if p.is_file() and "__pycache__" not in p.parts and p.suffix.lower() not in FORBIDDEN_SUFFIXES
    ]
    dist_files = [p for p in (ROOT / "frontend" / "dist").rglob("*") if p.is_file()]
    electron_files = [p for p in electron_dir.rglob("*") if p.is_file()] if electron_dir.is_dir() else []
    py_files = [p for p in python_dir.rglob("*") if p.is_file()] if python_dir and python_dir.is_dir() else []
    model_files = [p for p in models_dir.rglob("*") if p.is_file()] if models_dir and models_dir.is_dir() else []
    return {
        "backend_app_files": len(app_files),
        "frontend_dist_files": len(dist_files),
        "electron_files": len(electron_files),
        "python_files": len(py_files),
        "model_files": len(model_files),
    }


def build(
    *,
    electron_dir: Path,
    out_dir: Path,
    python_dir: Path | None,
    models_dir: Path | None,
    portable_flag: bool,
    dry_run: bool,
    make_zip: bool,
) -> dict[str, int]:
    if not (ROOT / "frontend" / "dist" / "index.html").is_file():
        raise FileNotFoundError("frontend/dist/index.html 缺失，请先在 frontend/ 运行 npm run build")
    if not (ROOT / "scripts" / "desktop_backend.py").is_file():
        raise FileNotFoundError("scripts/desktop_backend.py 缺失")
    if not (electron_dir / "NasPhotoCatalog.exe").is_file():
        raise FileNotFoundError(f"Electron 打包产物缺失: {electron_dir / 'NasPhotoCatalog.exe'}，请先运行 node desktop/package-win.cjs")
    if not (electron_dir / "resources" / "BackendHost.exe").is_file():
        raise FileNotFoundError("resources/BackendHost.exe 缺失，请重新运行 node desktop/package-win.cjs")

    stats = _collect_manifest(electron_dir, python_dir, models_dir)
    if dry_run:
        return stats

    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.parent.mkdir(parents=True, exist_ok=True)

    # 1. Copy Electron desktop shell
    shutil.copytree(electron_dir, out_dir, ignore=_ignore_junk)
    # 2. Copy backend/app & scripts/desktop_backend.py
    shutil.copytree(ROOT / "backend" / "app", out_dir / "backend" / "app", ignore=_ignore_junk)
    (out_dir / "scripts").mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "scripts" / "desktop_backend.py", out_dir / "scripts" / "desktop_backend.py")
    # 3. Copy frontend/dist
    shutil.copytree(ROOT / "frontend" / "dist", out_dir / "frontend" / "dist", ignore=_ignore_junk)
    # 4. Copy embedded Python runtime if available
    if python_dir is not None:
        shutil.copytree(python_dir, out_dir / "python", ignore=_ignore_junk)
    # 5. Optional ONNX models
    if models_dir is not None and models_dir.is_dir():
        shutil.copytree(models_dir, out_dir / "models", ignore=_ignore_junk)
    # 6. Portable marker + concise quick-start README
    if portable_flag:
        (out_dir / "portable.flag").write_text("portable=1\n", encoding="utf-8")
    (out_dir / "使用说明.txt").write_text(
        "NasPhotoCatalog 桌面版（统一可编辑工作站）\n"
        "==========================================\n"
        "1. 启动方式：直接双击 NasPhotoCatalog.exe 启动（单实例防重、无黑框控制台、无需 Edge / WebView2）。\n"
        "2. 首次配置与同步：在「设置」中填入 NAS 原片目录与共享同步目录（输入框支持右键复制/粘贴 UNC 路径），\n"
        "   点击「双向同步 NAS」即可执行 Sync v3 拉取/合并/推送并协同编辑，同时兼容旧版 v2 只读索引。\n"
        "3. 实用快捷操作：图库页可直接按 Ctrl+V 粘贴图片进行「以图搜图」；支持 Ctrl + + / - / 0 缩放界面。\n"
        "4. 后台任务与退出：扫描或同步期间可最小化到系统托盘继续运行；关闭窗口会自动安全保存并停止后台引擎。\n"
        "5. 注意事项：请勿与 start.bat / start-reader.bat 同时运行并访问同一 library_data/ 目录，以免发生数据库锁冲突。\n"
        "6. 数据安全：本机索引与缩略图缓存在本机硬盘 library_data/ 下，绝不修改、复制或移动 NAS 原片。\n",
        encoding="utf-8",
    )

    # Sanity check: ensure zero forbidden files leaked into output
    leaked = [
        p for p in out_dir.rglob("*")
        if p.name in FORBIDDEN_NAMES or (p.is_file() and p.suffix.lower() in FORBIDDEN_SUFFIXES)
    ]
    if leaked:
        raise RuntimeError(f"打包输出包含禁用文件: {leaked[:5]}")

    if make_zip:
        zip_base = out_dir.parent / out_dir.name
        archive = shutil.make_archive(str(zip_base), "zip", root_dir=out_dir.parent, base_dir=out_dir.name)
        print(f"ZIP_CREATED={archive}")

    return stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build standalone Windows x64 NasPhotoCatalog desktop distribution.")
    parser.add_argument("--electron-dir", default=str(DEFAULT_ELECTRON_DIR))
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR))
    parser.add_argument("--python-dir", default="")
    parser.add_argument("--models-dir", default="", help="Optional ONNX models directory to include")
    parser.add_argument("--no-portable-flag", action="store_true")
    parser.add_argument("--zip", action="store_true", help="Also compress into a .zip archive")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    py_dir = _resolve_python_dir(args.python_dir)
    models_dir = Path(args.models_dir) if args.models_dir else None
    stats = build(
        electron_dir=Path(args.electron_dir),
        out_dir=Path(args.out_dir),
        python_dir=py_dir,
        models_dir=models_dir,
        portable_flag=not args.no_portable_flag,
        dry_run=args.dry_run,
        make_zip=args.zip,
    )
    print("DESKTOP_BUILD_OK", stats)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
