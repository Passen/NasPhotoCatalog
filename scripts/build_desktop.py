"""Build a standalone portable Windows x64 desktop distribution (`NasPhotoCatalog-Desktop-win64`).

Packages:
  - Electron desktop shell (`NasPhotoCatalog.exe`, `resources/app.asar`, `resources/BackendHost.exe`, DLLs/PAKs)
  - Embedded Python runtime (supplied via `--python-dir` or local `python/`, required unless `--allow-no-python`)
  - Backend application (`backend/app`) and headless launcher (`scripts/desktop_backend.py`)
  - Built frontend (`frontend/dist`) and MIT `LICENSE`
  - Optional ONNX face models (`--models-dir`, validated to exist and contain `.onnx` files when specified)

NEVER bundles `library_data/`, `config.json`, `config.*.json`, `.env*`, `*.db*`, `*.sqlite*`, `*.log`, `*.pem`, `*.key`, `*.whl`, `.venv`, `.test-tmp`, `.npc-workspace.lock`, symlinks, or `__pycache__`.
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import stat
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ELECTRON_DIR = ROOT / "desktop" / "release" / "NasPhotoCatalog-win32-x64"
DEFAULT_OUT_DIR = ROOT / "dist-desktop" / "NasPhotoCatalog-Desktop-win64"
DEFAULT_PYTHON_CANDIDATES = [
    ROOT / "python",
]

FORBIDDEN_NAMES = {
    "library_data",
    "config.json",
    "reader.json",
    "__pycache__",
    ".pytest_cache",
    ".git",
    "node_modules",
    ".venv",
    ".test-tmp",
    ".env",
    ".npc-workspace.lock",
    ".ds_store",
    "thumbs.db",
}
FORBIDDEN_SUFFIXES = {
    ".db",
    ".db-wal",
    ".db-shm",
    ".sqlite",
    ".sqlite3",
    ".sqlite-wal",
    ".sqlite-shm",
    ".pyc",
    ".pyo",
    ".log",
    ".pem",
    ".key",
    ".tmp",
    ".part",
    ".whl",
}


def _is_forbidden_name(name: str) -> bool:
    lower = name.lower()
    if lower in FORBIDDEN_NAMES:
        return True
    if lower.startswith(".env.") and lower != ".env.example":
        return True
    if lower.startswith("config.") and lower.endswith(".json") and lower != "config.example.json":
        return True
    if lower.startswith("reader.") and lower.endswith(".json") and lower != "reader.example.json":
        return True
    if any(ext in lower for ext in (".db-wal", ".db-shm", ".sqlite-wal", ".sqlite-shm")):
        return True
    return Path(lower).suffix in FORBIDDEN_SUFFIXES


def _ignore_junk(_dir: str, names: list[str]) -> set[str]:
    return {name for name in names if _is_forbidden_name(name)}


def _assert_no_symlinks(base: Path, *, ignore_forbidden: bool = True) -> None:
    if base.is_symlink():
        raise ValueError(f"不能打包符号链接: {base}")
    if not base.is_dir():
        return
    resolved_base = base.resolve(strict=True)
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        cur = Path(dirpath)
        if ignore_forbidden:
            dirnames[:] = [d for d in dirnames if not _is_forbidden_name(d)]
        for name in list(dirnames) + filenames:
            if ignore_forbidden and _is_forbidden_name(name):
                continue
            item = cur / name
            if item.is_symlink():
                raise ValueError(f"不能打包符号链接: {item}")
            try:
                item.resolve(strict=True).relative_to(resolved_base)
            except ValueError as exc:
                raise ValueError(f"检测到越界链接路径: {item}") from exc


def _resolve_python_dir(explicit: str, *, allow_no_python: bool = False) -> Path | None:
    if explicit:
        p = Path(explicit)
        if not (p / "python.exe").is_file():
            raise SystemExit(f"指定的嵌入式 Python 目录缺少 python.exe: {p}")
        return p
    for cand in DEFAULT_PYTHON_CANDIDATES:
        if (cand / "python.exe").is_file():
            return cand
    if allow_no_python:
        return None
    raise SystemExit(
        "未找到嵌入式 Python 运行环境（缺少 python/python.exe）。"
        "请通过 --python-dir 指定便携 Python 目录，或在开发调试时显式传入 --allow-no-python。"
    )


def _validate_models_dir(models_dir: Path | None) -> None:
    if models_dir is None:
        return
    if not models_dir.is_dir():
        raise SystemExit(f"指定的模型目录不存在: {models_dir}")
    has_onnx = any(p.is_file() and p.suffix.lower() == ".onnx" for p in models_dir.rglob("*"))
    if not has_onnx:
        raise SystemExit(f"指定的模型目录未包含任何 .onnx 模型文件: {models_dir}")


def _validate_frontend_dist(dist_dir: Path) -> None:
    dist_index = dist_dir / "index.html"
    if not dist_index.is_file() or dist_index.is_symlink():
        raise FileNotFoundError("frontend/dist/index.html 缺失，请先在 frontend/ 运行 npm run build")
    referenced = re.findall(r'(?:href|src)="/([^"]+)"', dist_index.read_text(encoding="utf-8"))
    if not referenced:
        raise FileNotFoundError("frontend/dist/index.html 未引用任何构建资源，请重新运行 npm run build")
    for asset in referenced:
        asset_path = dist_dir / asset
        if not asset_path.is_file() or asset_path.is_symlink():
            raise FileNotFoundError(f"frontend/dist/index.html 引用的前端资源缺失或为无效链接: {asset}")


def _is_reparse_or_symlink(path: Path) -> bool:
    if path.is_symlink():
        return True
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(getattr(st, "st_file_attributes", 0) & reparse_flag)


def _assert_no_out_reparse(out_dir: Path) -> None:
    if _is_reparse_or_symlink(out_dir):
        raise ValueError(f"输出目录不能是符号链接或重解析点: {out_dir}")
    out_abs = Path(os.path.abspath(out_dir))
    if _is_reparse_or_symlink(out_abs):
        raise ValueError(f"输出目录不能是符号链接或重解析点: {out_dir}")
    for parent in out_abs.parents:
        if _is_reparse_or_symlink(parent):
            raise ValueError(f"输出目录父路径包含符号链接或重解析点: {parent}")


def _validate_out_dir(
    out_dir: Path,
    *,
    electron_dir: Path,
    python_dir: Path | None,
    models_dir: Path | None,
) -> None:
    _assert_no_out_reparse(out_dir)
    out_resolved = out_dir.resolve()
    root_resolved = ROOT.resolve()
    if out_resolved == out_resolved.parent:
        raise ValueError(f"输出目录不能是磁盘根目录: {out_dir}")
    if out_resolved == root_resolved or root_resolved.is_relative_to(out_resolved):
        raise ValueError(f"输出目录不能与项目根目录重合或包含项目根目录: {out_dir}")
    source_dirs: list[tuple[str, Path | None]] = [
        ("electron_dir", electron_dir),
        ("python_dir", python_dir),
        ("models_dir", models_dir),
        ("backend/app", ROOT / "backend" / "app"),
        ("frontend/dist", ROOT / "frontend" / "dist"),
        ("scripts", ROOT / "scripts"),
    ]
    for label, src in source_dirs:
        if src is None:
            continue
        src_resolved = src.resolve()
        if (
            out_resolved == src_resolved
            or src_resolved.is_relative_to(out_resolved)
            or out_resolved.is_relative_to(src_resolved)
        ):
            raise ValueError(f"输出目录与源目录 {label} 重叠，已阻止清理: {out_dir} <-> {src}")


def _collect_manifest(electron_dir: Path, python_dir: Path | None, models_dir: Path | None) -> dict[str, int]:
    def count_files(base: Path | None) -> int:
        if not base or not base.is_dir():
            return 0
        total = 0
        for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
            dirnames[:] = [d for d in dirnames if not _is_forbidden_name(d)]
            total += sum(1 for f in filenames if not _is_forbidden_name(f))
        return total

    return {
        "backend_app_files": count_files(ROOT / "backend" / "app"),
        "frontend_dist_files": count_files(ROOT / "frontend" / "dist"),
        "electron_files": count_files(electron_dir),
        "python_files": count_files(python_dir),
        "model_files": count_files(models_dir),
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
    _validate_frontend_dist(ROOT / "frontend" / "dist")
    backend_entry = ROOT / "scripts" / "desktop_backend.py"
    if not backend_entry.is_file() or backend_entry.is_symlink():
        raise FileNotFoundError("scripts/desktop_backend.py 缺失或为无效链接")
    license_file = ROOT / "LICENSE"
    if not license_file.is_file() or license_file.is_symlink():
        raise FileNotFoundError("LICENSE 文件缺失或为无效链接")
    if not (electron_dir / "NasPhotoCatalog.exe").is_file():
        raise FileNotFoundError(f"Electron 打包产物缺失: {electron_dir / 'NasPhotoCatalog.exe'}，请先运行 node desktop/package-win.cjs")
    if not (electron_dir / "resources" / "BackendHost.exe").is_file():
        raise FileNotFoundError("resources/BackendHost.exe 缺失，请重新运行 node desktop/package-win.cjs")
    _validate_models_dir(models_dir)

    _assert_no_symlinks(electron_dir)
    _assert_no_symlinks(ROOT / "backend" / "app")
    _assert_no_symlinks(ROOT / "frontend" / "dist")
    if python_dir is not None:
        _assert_no_symlinks(python_dir)
    if models_dir is not None:
        _assert_no_symlinks(models_dir)
    _validate_out_dir(
        out_dir,
        electron_dir=electron_dir,
        python_dir=python_dir,
        models_dir=models_dir,
    )

    stats = _collect_manifest(electron_dir, python_dir, models_dir)
    if dry_run:
        return stats

    _assert_no_out_reparse(out_dir)
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.parent.mkdir(parents=True, exist_ok=True)

    # 1. Copy Electron desktop shell
    shutil.copytree(electron_dir, out_dir, ignore=_ignore_junk, symlinks=False)
    # 2. Bundle project LICENSE (preserving Electron's LICENSE alongside if present)
    electron_license = out_dir / "LICENSE"
    if electron_license.is_file() and not (out_dir / "LICENSE.electron.txt").exists():
        electron_license.rename(out_dir / "LICENSE.electron.txt")
    shutil.copy2(license_file, out_dir / "LICENSE")
    # 3. Copy backend/app & scripts/desktop_backend.py
    shutil.copytree(ROOT / "backend" / "app", out_dir / "backend" / "app", ignore=_ignore_junk, symlinks=False)
    (out_dir / "scripts").mkdir(parents=True, exist_ok=True)
    shutil.copy2(backend_entry, out_dir / "scripts" / "desktop_backend.py")
    # 4. Copy frontend/dist
    shutil.copytree(ROOT / "frontend" / "dist", out_dir / "frontend" / "dist", ignore=_ignore_junk, symlinks=False)
    # 5. Copy embedded Python runtime if available
    if python_dir is not None:
        shutil.copytree(python_dir, out_dir / "python", ignore=_ignore_junk, symlinks=False)
    # 6. Optional ONNX models
    if models_dir is not None:
        shutil.copytree(models_dir, out_dir / "models", ignore=_ignore_junk, symlinks=False)
    # 7. Portable marker + concise quick-start README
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
        "5. 注意事项：工作区通过 .npc-workspace.lock 防止多进程同时打开同一本地图库；请勿同时运行 start.bat 争用同一目录。\n"
        "6. 数据安全：本机索引与缩略图缓存在本机硬盘 library_data/ 下，绝不修改、复制或移动 NAS 原片。\n",
        encoding="utf-8",
    )

    # Sanity check: ensure zero forbidden files leaked into output
    leaked = [p for p in out_dir.rglob("*") if _is_forbidden_name(p.name)]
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
    parser.add_argument("--allow-no-python", action="store_true", help="Allow building without an embedded Python runtime (dev/testing only)")
    parser.add_argument("--models-dir", default="", help="Optional ONNX models directory to include")
    parser.add_argument("--no-portable-flag", action="store_true")
    parser.add_argument("--zip", action="store_true", help="Also compress into a .zip archive")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    py_dir = _resolve_python_dir(args.python_dir, allow_no_python=args.allow_no_python)
    models_dir = Path(args.models_dir) if args.models_dir else None
    _validate_models_dir(models_dir)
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
