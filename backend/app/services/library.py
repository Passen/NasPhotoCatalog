from __future__ import annotations

import hashlib
import io
import os
import re
import stat
import threading
import time
import uuid
from collections import OrderedDict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
import piexif
import rawpy

JPG_EXTS = {".jpg", ".jpeg"}
RAW_EXTS = {".cr2", ".cr3", ".nef", ".arw", ".dng", ".raf", ".orf", ".rw2", ".pef", ".srw"}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def safe_filename(part: str, default: str = "photo") -> str:
    clean = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", part).strip(" .")
    return clean[:60] if clean else default


def parse_event_folder(folder_path: str) -> tuple[str, str | None]:
    raw = Path(folder_path).name
    m = re.match(r"^(\d{4})[-._年](\d{1,2})[-._月](\d{1,2})日?[ _-]*(.*)$", raw)
    if m:
        try:
            d = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            name = m.group(4).strip() or raw
            return name, d.strftime("%Y-%m-%d")
        except ValueError:
            pass
    return (raw or "未命名活动"), None


def extract_capture_time_from_bytes(buf: bytes, fallback_mtime: float | None = None) -> datetime:
    try:
        exif_dict = piexif.load(buf)
        for ifd, tag in (("Exif", piexif.ExifIFD.DateTimeOriginal), ("0th", piexif.ImageIFD.DateTime)):
            val = exif_dict.get(ifd, {}).get(tag)
            if val:
                s = val.decode("ascii", errors="ignore").strip("\x00 ")
                return datetime.strptime(s, "%Y:%m:%d %H:%M:%S")
    except Exception:
        pass
    if fallback_mtime is not None:
        try:
            return datetime.fromtimestamp(fallback_mtime)
        except Exception:
            pass
    return datetime.now()


def extract_capture_time(path: Path) -> datetime:
    ext = path.suffix.lower()
    if ext in JPG_EXTS:
        try:
            exif_dict = piexif.load(str(path))
            for ifd, tag in (("Exif", piexif.ExifIFD.DateTimeOriginal), ("0th", piexif.ImageIFD.DateTime)):
                val = exif_dict.get(ifd, {}).get(tag)
                if val:
                    s = val.decode("ascii", errors="ignore").strip("\x00 ")
                    return datetime.strptime(s, "%Y:%m:%d %H:%M:%S")
        except Exception:
            pass
    try:
        return datetime.fromtimestamp(path.stat().st_mtime)
    except Exception:
        return datetime.now()


def decode_reduced_bgr(
    path: Path,
    max_side: int = 1600,
    orig_w: int = 0,
    orig_h: int = 0,
    use_raw_half: bool = True,
) -> np.ndarray:
    """Decode image with JPEG DCT downsampling when source dimensions are much larger than max_side."""
    ext = path.suffix.lower()
    if ext in RAW_EXTS:
        return decode_image_bgr(path, use_raw_half=use_raw_half)
    data = np.fromfile(str(path), dtype=np.uint8)
    if not data.size:
        raise ValueError(f"无法解码图像: {path.name}")
    m = max(int(orig_w or 0), int(orig_h or 0))
    flag = cv2.IMREAD_COLOR
    if max_side > 0 and m > 0:
        if m >= max_side * 8:
            flag = cv2.IMREAD_REDUCED_COLOR_8
        elif m >= max_side * 4:
            flag = cv2.IMREAD_REDUCED_COLOR_4
        elif m >= max_side * 2:
            flag = cv2.IMREAD_REDUCED_COLOR_2
    img = None
    if flag != cv2.IMREAD_COLOR:
        try:
            img = cv2.imdecode(data, flag)
        except cv2.error:
            img = None
    if img is None or img.size == 0:
        img = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if img is None or img.size == 0:
        raise ValueError(f"无法解码图像: {path.name}")
    return img


def decode_fast_thumb_from_bytes(buf: bytes, name: str, max_side: int = 420) -> tuple[np.ndarray, int, int]:
    """Decode JPEG/RAW thumbnail + original dimensions from an already-read in-memory buffer (single SMB read)."""
    if not buf:
        raise ValueError(f"图像文件为空: {name}")
    ext = Path(name).suffix.lower()
    if ext in RAW_EXTS:
        w = h = 0
        try:
            with rawpy.imread(io.BytesIO(buf)) as raw:
                w = int(raw.sizes.width)
                h = int(raw.sizes.height)
                if raw.sizes.flip in (5, 6):
                    w, h = h, w
                try:
                    thumb = raw.extract_thumb()
                    if thumb.format == rawpy.ThumbFormat.JPEG and thumb.data:
                        arr = np.frombuffer(thumb.data, dtype=np.uint8)
                        im = cv2.imdecode(arr, cv2.IMREAD_REDUCED_COLOR_2 | cv2.IMREAD_IGNORE_ORIENTATION)
                        if im is None or im.size == 0:
                            im = cv2.imdecode(arr, cv2.IMREAD_COLOR | cv2.IMREAD_IGNORE_ORIENTATION)
                        if im is not None and im.size > 0 and max(im.shape[:2]) >= 160:
                            if raw.sizes.flip == 3:
                                im = cv2.rotate(im, cv2.ROTATE_180)
                            elif raw.sizes.flip in (5, 6) and (im.shape[1] > im.shape[0]) != (w > h):
                                im = cv2.rotate(
                                    im,
                                    cv2.ROTATE_90_CLOCKWISE if raw.sizes.flip == 6 else cv2.ROTATE_90_COUNTERCLOCKWISE,
                                )
                            return resize_limit(im, max_side), w, h
                except Exception:
                    pass
                rgb = raw.postprocess(use_camera_wb=True, half_size=True, no_auto_bright=True, output_bps=8)
                full = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
                fh, fw = full.shape[:2]
                return resize_limit(full, max_side), w or fw, h or fh
        except Exception as exc:
            raise ValueError(f"无法解码 RAW 图像: {name}") from exc
    orig_w = orig_h = 0
    try:
        from PIL import Image
        with Image.open(io.BytesIO(buf)) as im:
            orig_w, orig_h = im.size
            exif = im.getexif()
            if exif and exif.get(274) in (5, 6, 7, 8):
                orig_w, orig_h = orig_h, orig_w
    except Exception:
        orig_w = orig_h = 0

    data = np.frombuffer(buf, dtype=np.uint8)
    m = max(orig_w, orig_h)
    flag = cv2.IMREAD_COLOR
    if m >= max_side * 8:
        flag = cv2.IMREAD_REDUCED_COLOR_8
    elif m >= max_side * 4:
        flag = cv2.IMREAD_REDUCED_COLOR_4
    elif m >= max_side * 2:
        flag = cv2.IMREAD_REDUCED_COLOR_2
    try:
        img = cv2.imdecode(data, flag)
    except cv2.error:
        img = None
    if img is None or img.size == 0:
        img = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if img is None or img.size == 0:
        raise ValueError(f"无法解码图像: {name}")
    ih, iw = img.shape[:2]
    if orig_w <= 0 or orig_h <= 0:
        orig_w, orig_h = iw, ih
    elif (iw > ih) != (orig_w > orig_h) and iw != ih:
        orig_w, orig_h = orig_h, orig_w
    return resize_limit(img, max_side), orig_w, orig_h


def decode_image_bgr(path: Path, use_raw_half: bool = False) -> np.ndarray:
    ext = path.suffix.lower()
    if ext in RAW_EXTS:
        with rawpy.imread(str(path)) as raw:
            rgb = raw.postprocess(
                use_camera_wb=True,
                half_size=use_raw_half,
                no_auto_bright=True,
                output_bps=8,
            )
        return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    data = np.fromfile(str(path), dtype=np.uint8)
    img = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if img is None or img.size == 0:
        raise ValueError(f"无法解码图像: {path.name}")
    return img


def decode_fast_thumb_bgr(path: Path, max_side: int = 420) -> tuple[np.ndarray, int, int]:
    """Fast phase-1 thumbnail decode returning (thumb_bgr, original_width, original_height)."""
    ext = path.suffix.lower()
    if ext in RAW_EXTS:
        w = h = 0
        try:
            with rawpy.imread(str(path)) as raw:
                w = int(raw.sizes.width)
                h = int(raw.sizes.height)
                if raw.sizes.flip in (5, 6):
                    w, h = h, w
                try:
                    thumb = raw.extract_thumb()
                    if thumb.format == rawpy.ThumbFormat.JPEG and thumb.data:
                        arr = np.frombuffer(thumb.data, dtype=np.uint8)
                        im = cv2.imdecode(arr, cv2.IMREAD_REDUCED_COLOR_2 | cv2.IMREAD_IGNORE_ORIENTATION)
                        if im is None or im.size == 0:
                            im = cv2.imdecode(arr, cv2.IMREAD_COLOR | cv2.IMREAD_IGNORE_ORIENTATION)
                        if im is not None and im.size > 0 and max(im.shape[:2]) >= 160:
                            if raw.sizes.flip == 3:
                                im = cv2.rotate(im, cv2.ROTATE_180)
                            elif raw.sizes.flip in (5, 6) and (im.shape[1] > im.shape[0]) != (w > h):
                                im = cv2.rotate(
                                    im,
                                    cv2.ROTATE_90_CLOCKWISE if raw.sizes.flip == 6 else cv2.ROTATE_90_COUNTERCLOCKWISE,
                                )
                            return resize_limit(im, max_side), w, h
                except Exception:
                    pass
        except Exception:
            pass
        full = decode_image_bgr(path, use_raw_half=True)
        fh, fw = full.shape[:2]
        return resize_limit(full, max_side), w or fw, h or fh

    orig_w = orig_h = 0
    try:
        from PIL import Image
        with Image.open(path) as im:
            orig_w, orig_h = im.size
            exif = im.getexif()
            if exif and exif.get(274) in (5, 6, 7, 8):
                orig_w, orig_h = orig_h, orig_w
    except Exception:
        orig_w = orig_h = 0

    data = np.fromfile(str(path), dtype=np.uint8)
    m = max(orig_w, orig_h)
    flag = cv2.IMREAD_COLOR
    if m >= max_side * 8:
        flag = cv2.IMREAD_REDUCED_COLOR_8
    elif m >= max_side * 4:
        flag = cv2.IMREAD_REDUCED_COLOR_4
    elif m >= max_side * 2:
        flag = cv2.IMREAD_REDUCED_COLOR_2
    if not data.size:
        raise ValueError(f"图像文件为空: {path.name}")
    try:
        img = cv2.imdecode(data, flag)
    except cv2.error:
        img = None
    if img is None or img.size == 0:
        img = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if img is None or img.size == 0:
        raise ValueError(f"无法解码图像: {path.name}")
    ih, iw = img.shape[:2]
    if orig_w <= 0 or orig_h <= 0:
        orig_w, orig_h = iw, ih
    elif (iw > ih) != (orig_w > orig_h) and iw != ih:
        orig_w, orig_h = orig_h, orig_w
    return resize_limit(img, max_side), orig_w, orig_h


def resize_limit(img: np.ndarray, max_side: int) -> np.ndarray:
    if max_side <= 0:
        return img.copy()
    h, w = img.shape[:2]
    m = max(h, w)
    if m <= max_side:
        return img.copy()
    scale = max_side / float(m)
    nw = max(1, int(round(w * scale)))
    nh = max(1, int(round(h * scale)))
    interp = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_LINEAR
    return cv2.resize(img, (nw, nh), interpolation=interp)


def compute_dhash(gray_small: np.ndarray) -> str:
    tiny = cv2.resize(gray_small, (9, 8), interpolation=cv2.INTER_AREA)
    diff = tiny[:, :-1] > tiny[:, 1:]
    val = 0
    for idx, bit in enumerate(diff.flatten()):
        if bit:
            val |= 1 << idx
    return str(val)


def scan_folder_pairs(
    folder: Path,
    recursive: bool = True,
    excluded: Path | None = None,
    *,
    cancel: threading.Event | None = None,
    ignored: set[Path] | None = None,
    stamps: dict[Path, tuple[int, int]] | None = None,
) -> list[tuple[Path | None, Path | None]]:
    """Scan folder (with bounded 8-thread concurrency over SMB subtrees) and pair JPG + RAW files with the same stem."""
    by_dir_stem: dict[tuple[Path, str], dict[str, Path]] = {}
    skip_dirs = {
        "_nasphotocatalog",
        "_autoselectzp",
        "library_data",
        "cache",
        ".git",
        "__pycache__",
        "#recycle",
        "@eadir",
        "@recycle",
        "$recycle.bin",
        "system volume information",
    }
    abort_ev = threading.Event()

    def _stopped() -> bool:
        return abort_ev.is_set() or (cancel is not None and cancel.is_set())

    def scan_one_dir(cur: Path) -> tuple[list[Path], list[tuple[tuple[Path, str], str, Path]], dict[Path, tuple[int, int]]]:
        subdirs: list[Path] = []
        found: list[tuple[tuple[Path, str], str, Path]] = []
        local_stamps: dict[Path, tuple[int, int]] = {}
        if _stopped():
            return subdirs, found, local_stamps
        try:
            with os.scandir(cur) as directory:
                entries = sorted(directory, key=lambda p: p.name.lower())
        except OSError:
            if excluded is not None:
                abort_ev.set()
                raise
            return subdirs, found, local_stamps
        for item in entries:
            if _stopped():
                return [], found, local_stamps
            entry = Path(item.path)
            if entry == excluded or (ignored and entry in ignored):
                continue
            if item.name.lower() in skip_dirs:
                continue
            try:
                info = item.stat(follow_symlinks=False)
            except OSError:
                if excluded is not None:
                    abort_ev.set()
                    raise
                continue
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                continue
            if stat.S_ISDIR(info.st_mode):
                if (
                    recursive
                    and entry.name.lower() not in skip_dirs
                    and not entry.name.startswith(("NasPhotoCatalog_导出", "AutoSelectZP_导出"))
                ):
                    subdirs.append(entry)
            elif stat.S_ISREG(info.st_mode):
                ext = entry.suffix.lower()
                if stamps is not None and (ext in JPG_EXTS or ext in RAW_EXTS):
                    local_stamps[entry] = (info.st_size, info.st_mtime_ns)
                if ext in JPG_EXTS:
                    found.append(((entry.parent, entry.stem.lower()), "jpg", entry))
                elif ext in RAW_EXTS:
                    found.append(((entry.parent, entry.stem.lower()), "raw", entry))
        return subdirs, found, local_stamps

    def merge_result(found: list[tuple[tuple[Path, str], str, Path]], local_stamps: dict[Path, tuple[int, int]]) -> None:
        if stamps is not None and local_stamps:
            stamps.update(local_stamps)
        for key, kind, entry in found:
            by_dir_stem.setdefault(key, {})[kind] = entry

    first_subdirs, first_found, first_stamps = scan_one_dir(folder)
    merge_result(first_found, first_stamps)

    if recursive and first_subdirs and not _stopped():
        if len(first_subdirs) == 1:
            # Small subtree fast path: avoid threadpool spinup until branching grows
            queue = list(first_subdirs)
            while queue and not _stopped():
                if len(queue) >= 3:
                    break
                sd, fd, ls = scan_one_dir(queue.pop(0))
                merge_result(fd, ls)
                queue.extend(sd)
            first_subdirs = queue
        if first_subdirs and not _stopped():
            with ThreadPoolExecutor(max_workers=8, thread_name_prefix="scan") as pool:
                pending_futures = {pool.submit(scan_one_dir, d) for d in first_subdirs}
                try:
                    while pending_futures:
                        done, pending_futures = wait(pending_futures, return_when=FIRST_COMPLETED)
                        for fut in done:
                            sd, fd, ls = fut.result()
                            merge_result(fd, ls)
                            if not _stopped():
                                for child in sd:
                                    pending_futures.add(pool.submit(scan_one_dir, child))
                        if _stopped():
                            for fut in pending_futures:
                                fut.cancel()
                            break
                except BaseException:
                    abort_ev.set()
                    for fut in pending_futures:
                        fut.cancel()
                    raise

    pairs: list[tuple[Path | None, Path | None]] = []
    for _, grp in sorted(by_dir_stem.items(), key=lambda kv: (str(kv[0][0]).lower(), kv[0][1])):
        pairs.append((grp.get("jpg"), grp.get("raw")))
    return pairs


def replace_with_retry(src: Path, dest: Path, *, attempts: int = 6) -> None:
    """Atomically replace dest with src, retrying briefly on transient Windows Defender/antivirus locks."""
    for attempt in range(attempts):
        try:
            os.replace(src, dest)
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(0.005 * (attempt + 1))


def save_webp(img_bgr: np.ndarray, dest: Path, quality: int = 84) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    ok, buf = cv2.imencode(".webp", img_bgr, [int(cv2.IMWRITE_WEBP_QUALITY), quality])
    if not ok:
        raise RuntimeError(f"无法编码 WebP: {dest}")
    tmp = dest.parent / f".{dest.name}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        tmp.write_bytes(buf.tobytes())
        replace_with_retry(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


class PreviewImageCache:
    """In-memory LRU cache of decoded preview Mats + L1 encoded JPEG bytes for fast NAS browsing."""

    def __init__(self, max_items: int = 24, max_encoded_bytes: int = 96 * 1024 * 1024) -> None:
        self.max_items = max_items
        self.max_encoded_bytes = max_encoded_bytes
        self._lock = threading.RLock()
        self._cache: OrderedDict[tuple[str, int], np.ndarray] = OrderedDict()
        self._encoded: OrderedDict[tuple[str, int, int], bytes] = OrderedDict()
        self._encoded_bytes = 0
        self._load_inflight: dict[tuple[str, int], threading.Event] = {}
        self._enc_inflight: dict[tuple[str, int, int], threading.Event] = {}

    def get_or_load(self, key: str, path: Path, max_side: int = 1800, orig_w: int = 0, orig_h: int = 0) -> np.ndarray:
        ckey = (key, max_side)
        while True:
            my_ev: threading.Event | None = None
            cached: np.ndarray | None = None
            with self._lock:
                if ckey in self._cache:
                    self._cache.move_to_end(ckey)
                    return self._cache[ckey].copy()
                larger = min((size for name, size in self._cache if name == key and size >= max_side > 0), default=None)
                if larger:
                    cached = self._cache.get((key, larger))
                    self._cache.move_to_end((key, larger))
                if cached is None:
                    inflight = self._load_inflight.get(ckey)
                    if inflight is not None:
                        wait_ev = inflight
                    else:
                        my_ev = threading.Event()
                        self._load_inflight[ckey] = my_ev
                        wait_ev = None
                else:
                    wait_ev = None
            if wait_ev is not None:
                wait_ev.wait()
                continue
            try:
                if cached is not None:
                    img = cached
                elif orig_w > 0 or orig_h > 0:
                    img = decode_reduced_bgr(path, max_side=max_side, orig_w=orig_w, orig_h=orig_h, use_raw_half=(max_side <= 1800))
                else:
                    img = decode_image_bgr(path, use_raw_half=(max_side <= 1800))
                scaled = resize_limit(img, max_side)
                with self._lock:
                    self._cache[ckey] = scaled
                    self._cache.move_to_end(ckey)
                    while len(self._cache) > self.max_items:
                        self._cache.popitem(last=False)
                    return scaled.copy()
            finally:
                if my_ev is not None:
                    with self._lock:
                        if self._load_inflight.get(ckey) is my_ev:
                            self._load_inflight.pop(ckey, None)
                    my_ev.set()

    def get_cached_jpeg(self, key: str, max_side: int = 1800, quality: int = 88) -> bytes | None:
        ekey = (key, max_side, quality)
        with self._lock:
            hit = self._encoded.get(ekey)
            if hit is not None:
                self._encoded.move_to_end(ekey)
            return hit

    def get_or_encode_jpeg(
        self,
        key: str,
        path: Path,
        max_side: int = 1800,
        quality: int = 88,
        orig_w: int = 0,
        orig_h: int = 0,
    ) -> bytes:
        ekey = (key, max_side, quality)
        while True:
            my_ev: threading.Event | None = None
            with self._lock:
                hit = self._encoded.get(ekey)
                if hit is not None:
                    self._encoded.move_to_end(ekey)
                    return hit
                inflight = self._enc_inflight.get(ekey)
                if inflight is not None:
                    wait_ev = inflight
                else:
                    my_ev = threading.Event()
                    self._enc_inflight[ekey] = my_ev
                    wait_ev = None
            if wait_ev is not None:
                wait_ev.wait()
                continue
            try:
                img = self.get_or_load(key, path, max_side=max_side, orig_w=orig_w, orig_h=orig_h)
                ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
                if not ok:
                    raise RuntimeError("预览生成失败")
                payload = buf.tobytes()
                with self._lock:
                    old = self._encoded.pop(ekey, None)
                    if old is not None:
                        self._encoded_bytes -= len(old)
                    self._encoded[ekey] = payload
                    self._encoded_bytes += len(payload)
                    self._encoded.move_to_end(ekey)
                    while self._encoded and (self._encoded_bytes > self.max_encoded_bytes or len(self._encoded) > self.max_items * 4):
                        _, evicted = self._encoded.popitem(last=False)
                        self._encoded_bytes -= len(evicted)
                return payload
            finally:
                if my_ev is not None:
                    with self._lock:
                        if self._enc_inflight.get(ekey) is my_ev:
                            self._enc_inflight.pop(ekey, None)
                    my_ev.set()

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()
            self._encoded.clear()
            self._encoded_bytes = 0


preview_cache = PreviewImageCache(max_items=24)
