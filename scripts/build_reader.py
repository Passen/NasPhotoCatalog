"""Create an offline Windows x64 reader from a clean, trusted Python 3.11 runtime."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
SKIP = {"__pycache__", ".pytest_cache", ".git", "node_modules", "models", "library_data", ".venv"}
BANNED = ("onnxruntime", "sklearn", "scikit_learn", "scikit-learn", "scipy", "onnx.")
PACKAGES = set("""opentelemetry opentelemetry_api annotated_doc annotated_types anyio click colorama cv2 fastapi h11 httptools idna
numpy numpy.libs packaging piexif pil pillow pillow.libs pydantic pydantic_core rawpy rawpy.libs
starlette typing_extensions typing_extensions.py typing_inspection uvicorn websockets opencv_python_headless
certifi sniffio exceptiongroup multipart python_multipart""".split())


def safe(root, path):
    if path.is_symlink() or path.resolve(strict=True) != root / path.relative_to(root):
        raise ValueError(f"不能打包链接 {path}")
    parts = [item.lower() for item in path.relative_to(root).parts]
    return not (
        SKIP.intersection(parts)
        or any(item.startswith(BANNED) for item in parts)
        or parts[-1].startswith(".env")
        or (parts[-1].startswith(("config.", "reader.")) and path.suffix.lower() not in (".py", ".pyi"))
        or any(ext in parts[-1] for ext in (".db", ".sqlite"))
        or path.suffix.lower() in {".pyc", ".onnx", ".tmp", ".pem", ".key", ".log", ".zip", ".whl",
                                   ".jpg", ".webp", ".jpeg", ".png", ".bat", ".cmd", ".ps1"}
    )


def app_files(root):
    for base, allowed in (("backend/app", {".py"}), ("frontend/dist", {".html", ".js", ".css", ".woff2", ".txt", ".svg"})):
        for path in sorted((root / base).rglob("*")):
            if path.is_file() and path.suffix.lower() in allowed and safe(root, path):
                yield path, path.relative_to(root).as_posix()
    for name in ("LICENSE", "reader.example.json", "scripts/launch.py", "start-reader.bat"):
        src = root / name
        if not src.is_file() or src.resolve() != src:
            raise ValueError(f"缺少文件或路径无效 {name}")
        yield src, name


def runtime_files(root):
    if not (root / "python.exe").is_file() or not (root / "python311._pth").is_file():
        raise ValueError("请提供带有 python.exe 与 python311._pth 的独立 Python 3.11 x64 运行环境")
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        parts = [part.lower() for part in rel.parts]
        if len(parts) == 1:
            if not re.fullmatch(r"python\.exe|python311\.zip|license\.txt|[\w.-]+\.(dll|pyd)", parts[0]):
                continue
        elif parts[0] not in {"dlls", "lib"}:
            continue
        if parts[:2] == ["lib", "site-packages"]:
            if len(parts) < 3 or re.split(r"-(?=\d)", parts[2])[0] not in PACKAGES:
                continue
        if not safe(root, path) and parts != ["python311.zip"]:
            continue
        yield path, "python/" + rel.as_posix()


def prepare_embedded(archive, dest):
    if os.name != "nt" or sys.version_info[:2] != (3, 11) or sys.maxsize < 2**32:
        raise ValueError("请在 Windows x64 上使用 Python 3.11 打包")
    with zipfile.ZipFile(archive) as src:
        for item in src.infolist():
            if item.filename != Path(item.filename).name or ":" in item.filename:
                raise ValueError("需要官方原始嵌入式 Python ZIP")
            src.extract(item, dest)
    if not (dest / "python311.zip").is_file():
        raise ValueError("未找到 Python 3.11 标准库")
    subprocess.run([sys.executable, "-m", "pip", "install", "--only-binary=:all:", "--no-compile",
                    "--target", str(dest / "Lib/site-packages"), "-r", str(ROOT / "scripts/reader-requirements.txt")],
                   check=True)


def verify(archive, work):
    with zipfile.ZipFile(archive) as src:
        if src.testzip():
            raise ValueError("ZIP 校验失败")
        src.extractall(work)
    env = dict(os.environ, NAS_CATALOG_READER="1", NAS_CATALOG_CONFIG=str(work / "reader.json"))
    probe = """import importlib.util,sys
assert sys.maxsize > 2**32 and sys.version_info[:2] == (3,11)
assert all(importlib.util.find_spec(p) is None for p in ('sklearn','scipy','onnxruntime'))
import uvicorn, python_multipart
from app.main import app
from app.config import config_manager
assert config_manager.settings.catalog_role == 'reader'
"""
    subprocess.run([str(work / "python/python.exe"), "-B", "-X", "utf8", "-c", probe],
                   cwd=work, env=env, check=True, timeout=60)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "dist-reader/NasPhotoCatalog-Reader-win64.zip")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--python-dir", type=Path, help="已安装查阅依赖的可信便携 Python 3.11 目录")
    source.add_argument("--embed-zip", type=Path, help="官方 python-3.11.x-embed-amd64.zip，使用 pip 安装查阅依赖")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    files = list(app_files(ROOT))
    names = {name for _, name in files}
    required = {
        "frontend/dist/index.html",
        "frontend/dist/fonts/Inter-LICENSE.txt",
        "backend/app/main.py",
        "backend/app/services/visual_search.py",
        "backend/app/services/deferred_faces.py",
        "backend/app/services/review_actions.py",
        "backend/app/services/sync/engine.py",
        "backend/app/services/sync/recovery.py",
        "backend/app/services/sync/maintenance.py",
        "scripts/launch.py",
        "start-reader.bat",
    }
    missing = sorted(required - names)
    if missing:
        parser.error("缺少关键应用、脚本或前端文件: " + ", ".join(missing))
    for asset in re.findall(r'(?:href|src)="/([^"]+)"', (ROOT / "frontend/dist/index.html").read_text("utf8")):
        if "frontend/dist/" + asset not in names:
            parser.error(f"前端资源缺失 {asset}")
    print(f"应用文件 {len(files)} 项")
    if args.python_dir:
        files.extend(runtime_files(args.python_dir.resolve(strict=True)))
    if args.dry_run:
        print("清单检查通过，未生成文件。实包构建时另行验证运行环境。")
        return 0
    if not (args.python_dir or args.embed_zip):
        parser.error("打包需指定 --python-dir 或 --embed-zip")
    dest = args.output.absolute()
    if dest.suffix.lower() != ".zip" or dest.is_symlink() or (args.embed_zip and dest.resolve() == args.embed_zip.resolve()):
        parser.error("请指定独立的 ZIP 输出路径")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        temp = Path(tmp).resolve()
        if args.embed_zip:
            prepare_embedded(args.embed_zip, temp / "runtime")
            files.extend(runtime_files(temp / "runtime"))
        pending = temp / "bundle.zip"
        with zipfile.ZipFile(pending, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for path, name in files:
                zf.write(path, name)
            zf.writestr("python/python311._pth", "python311.zip\n.\nLib\nDLLs\nLib/site-packages\n../backend\n")
        verify(pending, temp / "test")
        os.replace(pending, dest)
    print(f"查阅端已通过独立导入验证并打包至 {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
