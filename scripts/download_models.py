"""Install only approved model filenames. No third-party packages needed."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import os
from pathlib import Path
import sys
import tempfile
import urllib.request
import zipfile

ROOT_DIR = Path(__file__).resolve().parents[1]
BUFFALO_URL = "https://github.com/deepinsight/insightface/releases/download/v0.7/buffalo_l.zip"
BUFFALO_NEEDED = ("det_10g.onnx", "w600k_r50.onnx")

FALLBACK_MODELS = {
    "fallback/face_detection_yunet_2023mar.onnx": (
        "https://media.githubusercontent.com/media/opencv/opencv_zoo/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx"
    ),
    "fallback/face_recognition_sface_2021dec.onnx": (
        "https://media.githubusercontent.com/media/opencv/opencv_zoo/main/models/face_recognition_sface/face_recognition_sface_2021dec.onnx"
    ),
}


OPTIONAL = FALLBACK_MODELS
MAX_ARCHIVE = 512 * 1024 * 1024
MAX_MODEL = 256 * 1024 * 1024


def model_present(path: Path) -> bool:
    """Cheap sanity check for LFS pointers, HTML errors, empty and truncated files."""
    if not path.is_file() or path.is_symlink():
        return False
    minimum = 1024 * 1024 if path.name in BUFFALO_NEEDED else 100 * 1024
    if not minimum <= path.stat().st_size <= MAX_MODEL:
        return False
    with path.open("rb") as f:
        return f.read(1) == b"\x08"  # ONNX ModelProto.ir_version


def check_models(models_dir: Path) -> tuple[list[str], list[str]]:
    core = ["buffalo_l/" + name for name in BUFFALO_NEEDED]
    return ([rel for rel in core if not model_present(models_dir / rel)],
            [rel for rel in OPTIONAL if not model_present(models_dir / rel)])


def copy_limited(src, out, limit):
    count = 0
    while chunk := src.read(512 * 1024):
        count += len(chunk)
        if count > limit:
            raise ValueError("下载或解压的文件过大")
        out.write(chunk)
    return count


@contextmanager
def download(url, limit):
    if not url.startswith("https://"):
        raise ValueError("下载地址需要 HTTPS")
    req = urllib.request.Request(url, headers={"User-Agent": "PhotoModelInstaller/1.0"})
    with tempfile.TemporaryFile() as buf, urllib.request.urlopen(req, timeout=120) as response:
        if not response.geturl().startswith("https://"):
            raise ValueError("重定向目标需要 HTTPS")
        expected = int(response.headers.get("Content-Length") or 0)
        if expected > limit:
            raise ValueError("下载的文件过大")
        actual = copy_limited(response, buf, limit)
        if expected and actual != expected:
            raise ValueError("下载中断，请重试")
        buf.seek(0)
        yield buf


def install_model(root, rel, source):
    target = root / rel
    if target.parent.resolve() != root / Path(rel).parent or target.is_symlink():
        raise ValueError("模型路径不能指向其他目录")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as scratch:
        stage = Path(scratch) / target.name
        with stage.open("wb") as out:
            copy_limited(source, out, MAX_MODEL)
        if not model_present(stage):
            raise ValueError(f"模型格式或大小异常 {rel}")
        os.replace(stage, target)
    print(f"已安装 {rel}")


def extract(root, src, missing):
    with zipfile.ZipFile(src) as zf:
        entries = {}
        for member in zf.infolist():
            name = Path(member.filename).name
            if name not in BUFFALO_NEEDED or member.is_dir():
                continue
            if name in entries or member.file_size > MAX_MODEL:
                raise ValueError(f"压缩包中存在重复或异常条目 {name}")
            entries[name] = member
        for rel in missing:
            if Path(rel).name not in entries:
                raise ValueError(f"压缩包缺少 {rel}")
        for rel in missing:
            with zf.open(entries[Path(rel).name]) as stream:
                install_model(root, rel, stream)


def main():
    parser = argparse.ArgumentParser(description="下载或离线安装人脸模型")
    parser.add_argument("--models-dir", type=Path, default=ROOT_DIR / "models")
    parser.add_argument("--check", action="store_true", help="只列出状态，不写入，不联网")
    parser.add_argument("--with-optional", action="store_true", help="同时下载可选模型")
    sources = parser.add_mutually_exclusive_group()
    sources.add_argument("--archive", type=Path, help="手动下载的 buffalo_l.zip")
    sources.add_argument("--url", default=BUFFALO_URL, help="可信的 HTTPS 镜像文件地址")
    args = parser.parse_args()
    root = args.models_dir.resolve()
    core, optional = check_models(root)
    print("模型目录", root)
    print("缺少或无效的核心模型", core or "无")
    print("缺少或无效的可选模型", optional or "无")
    if args.check:
        return 0
    if core:
        try:
            if args.archive:
                extract(root, args.archive, core)
            else:
                with download(args.url, MAX_ARCHIVE) as src:
                    extract(root, src, core)
        except (OSError, ValueError, RuntimeError, zipfile.BadZipFile) as exc:
            print(f"核心模型未安装完成。{exc}", file=sys.stderr)
            print("可从以下地址手动下载并用 --archive 安装", BUFFALO_URL, file=sys.stderr)
            return 1
    if args.with_optional:
        for rel in optional:
            try:
                with download(OPTIONAL[rel], MAX_MODEL) as src:
                    install_model(root, rel, src)
            except (OSError, ValueError, RuntimeError) as exc:
                print(f"可选模型未安装 {rel}。{exc}", file=sys.stderr)
    return int(bool(check_models(root)[0]))


if __name__ == "__main__":
    raise SystemExit(main())
