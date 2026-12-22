"""Single-writer NAS catalog. Live SQLite and its WAL always stay on the workstation."""
from __future__ import annotations
import threading
import time
from functools import wraps
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import gzip
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat as file_stat
import tempfile
import uuid
import zipfile
from contextlib import closing
from pathlib import Path

from typing import Any

from ..config import AppSettings
from ..database import Database, compute_rel_dir, now_iso
from .library import JPG_EXTS, RAW_EXTS
from .media_store import _validate_webp

ARCHIVE = "AutoSelectZP-index-v1.zip"  # Legacy v1 archive read compatibility
TABLES = ("persons", "photos", "faces")
_MIN_FREE_BYTES = 256 * 1024 * 1024


class PublishPlanMismatch(ValueError):
    """Raised when a confirmed publish plan_id has expired or local/NAS state drifted."""


def _check_local_disk_space(target_dir: Path, required_bytes: int, min_free_bytes: int = _MIN_FREE_BYTES) -> None:
    target_dir.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(target_dir).free
    need = max(0, int(required_bytes)) + max(0, int(min_free_bytes))
    if free < need:
        raise ValueError(
            f"本机磁盘剩余空间不足：当前可用 {free / (1024 * 1024):.0f} MB，"
            f"本次同步至少需要 {need / (1024 * 1024):.0f} MB（含安全余量），请清理磁盘后再重试"
        )


def signature(jpg: Path | None, raw: Path | None) -> str:
    def stamp(path: Path | None):
        if path:
            st = path.stat()
            return [st.st_size, st.st_mtime_ns]
        return None
    return json.dumps([stamp(jpg), stamp(raw)], separators=(",", ":"))


def check_relative(rel: str, allowed: set[str]) -> None:
    p = Path(rel)
    if (
        p.anchor
        or any(Path(part).is_reserved() or "\x00" in part for part in p.parts)
        or ".." in p.parts
        or ":" in rel
        or p.suffix.lower() not in allowed
        or any(part.endswith((" ", ".")) for part in p.parts)
    ):
        raise ValueError("无效的索引相对路径")


def indexed_source(
    root: Path,
    row: dict[str, Any],
    *,
    component: int | None = None,
    resolved_root: Path | None = None,
) -> Path:
    """Resolve and verify a shared-index relative path against the configured NAS photo_root."""
    if not root.is_absolute() or ".." in root.parts:
        raise ValueError("请先配置原片目录")
    stamps = json.loads(row["source_signature"])
    if not isinstance(stamps, list) or len(stamps) != 2:
        raise ValueError("索引原片签名不完整")
    for field, allowed in (("jpg_rel_path", JPG_EXTS), ("raw_rel_path", RAW_EXTS)):
        if row.get(field):
            check_relative(row[field], allowed)
    order = (1, 0) if row.get("use_raw") else (0, 1)
    if component is not None:
        order = (component,)
    base_resolved = resolved_root
    for i in order:
        rel = row.get(("jpg_rel_path", "raw_rel_path")[i])
        if not rel:
            continue
        path = root / rel
        try:
            st = path.stat()
            if base_resolved is None:
                base_resolved = root.resolve(strict=True)
            if path.resolve(strict=True) != base_resolved / rel:
                raise ValueError("索引原片路径不能通过链接跳转")
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise FileNotFoundError("无法访问 NAS，请检查网络和共享权限") from exc
        if [st.st_size, st.st_mtime_ns] != stamps[i]:
            raise FileNotFoundError("原片已变化，请在维护端重新扫描并发布索引")
        return path
    raise FileNotFoundError("原片离线或已移动，请检查 NAS 连接并重新扫描")


# Wire-format allowlist (v2/v1 compatible). Local-only columns and embeddings are never published.
_COLUMNS = {
    "persons": "id name role_tag cover_face_id threshold_override created_at",
    "photos": (
        "id file_name jpg_rel_path raw_rel_path source_signature thumb_rel_path batch_name "
        "event_segment stage tags captured_at width height dhash burst_group_id is_burst_best "
        "cull_score aesthetic_score publish_tier cull_flags_json ai_filtered filter_categories_json "
        "pick stars reviewed scanned use_raw created_at"
    ),
    "faces": (
        "id photo_id x y w h det_score sharpness salience_score ear mar mouth_pucker "
        "mouth_width_ratio mouth_skew yaw pitch is_background crop_rel_path person_id "
        "suggested_person_id cluster_id assignment_source confidence"
    ),
}


# Legacy catalog readers require these wire keys. Neither store nor import
# them as application data. Values from an old database never leave the machine.
_WIRE_DEFAULTS = {
    "persons": {},
    "photos": dict(event_segment="", burst_group_id=0, is_burst_best=1, cull_score=100,
                   aesthetic_score=100, publish_tier="pick", cull_flags_json="[]",
                   ai_filtered=0, filter_categories_json="[]", pick="", stars=0, reviewed=0),
    "faces": dict(ear=None, mar=None, mouth_pucker=None, mouth_width_ratio=None, mouth_skew=None),
}
_STORED = {t: [k for k in _COLUMNS[t].split() if k not in _WIRE_DEFAULTS[t]] for t in TABLES}


def _require_catalog(db: Database, settings: AppSettings, role: str) -> None:
    if not settings.photo_root.strip() or not settings.index_share.strip():
        raise ValueError("请先在设置中填写原片和索引目录")
    if (role == "publisher" and settings.is_readonly) or db.library_dir.resolve() != settings.active_dir.resolve():
        raise ValueError("索引角色与本机数据库不匹配")


MANIFEST = "index-manifest.json"
CATALOG = "catalog.jsonl.gz"
_MAX_WEBP = 4 * 1024 * 1024
_KEY = re.compile(r"(?:thumb|face)-[a-zA-Z0-9_-]{1,128}")


def _media_key(table: str, row: dict[str, Any]) -> str | None:
    if table == "photos":
        return "thumb-" + row["id"]
    if table == "faces" and row["crop_rel_path"]:
        return "face-" + row["id"]
    return None


def _validate(table: str, row: dict[str, Any]) -> None:
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", row["id"]):
        raise ValueError("索引记录编号无效")
    if table == "photos":
        if not row["source_signature"] or not (row["jpg_rel_path"] or row["raw_rel_path"]):
            raise ValueError("只接受 NAS 索引")
        for field, allowed in (("jpg_rel_path", JPG_EXTS), ("raw_rel_path", RAW_EXTS)):
            if row[field]:
                check_relative(row[field], allowed)
        stamps = json.loads(row["source_signature"])
        if not isinstance(stamps, list) or len(stamps) != 2:
            raise ValueError("原片信息不完整")
        for rel, stamp in zip((row["jpg_rel_path"], row["raw_rel_path"]), stamps):
            if rel and not (
                isinstance(stamp, list)
                and len(stamp) == 2
                and all(isinstance(n, int) and n >= 0 for n in stamp)
            ):
                raise ValueError("原片签名无效")
    if table in ("photos", "faces"):
        rel = row["thumb_rel_path" if table == "photos" else "crop_rel_path"]
        if rel or table == "photos":
            check_relative(rel, {".webp"})
            if Path(rel).parent != Path("cache") / ("thumbs" if table == "photos" else "faces"):
                raise ValueError("缩略图缓存位置无效")


def _json(data: Any) -> bytes:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf8")


def _sha(stream) -> str:
    stream.seek(0)
    digest = hashlib.file_digest(stream, "sha256").hexdigest()
    stream.seek(0)
    return digest


def _webp(path: Path) -> bytes:
    if path.is_symlink():
        raise ValueError("索引媒体不支持链接")
    with path.open("rb") as stream:
        data = stream.read(_MAX_WEBP + 1)
    if not 0 < len(data) <= _MAX_WEBP or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        raise ValueError("缩略图损坏或过大")
    return data


def _fingerprint(data: bytes) -> list[Any]:
    return [len(data), hashlib.sha256(data).hexdigest()]


def _read_manifest(folder: Path) -> dict[str, Any]:
    data = json.loads((folder / MANIFEST).read_bytes())
    counts = ("photos", "persons", "faces", "revision", "catalog_bytes", "media_count", "media_bytes", "total_bytes")
    if (
        not isinstance(data, dict)
        or data.get("version") != 2
        or not all(type(data.get(key)) is int and data[key] >= 0 for key in counts)
        or not data["revision"]
        or not data.get("published_at")
        or not re.fullmatch("[0-9a-f]{64}", str(data.get("catalog_sha256")))
    ):
        raise ValueError("共享索引版本或清单信息无效")
    return data


def _media_dir(folder: Path) -> Path:
    media = folder / "media"
    if media.is_symlink() or media.resolve() != folder.resolve() / "media":
        raise ValueError("共享索引的 media 目录不允许指向其他位置")
    return media


def _inventory(folder: Path) -> dict[str, os.stat_result]:
    media = _media_dir(folder)
    if not media.exists():
        return {}
    with os.scandir(media) as files:
        return {
            f.name[:-5]: f.stat(follow_symlinks=False)
            for f in files
            if f.name.endswith(".webp") and _KEY.fullmatch(f.name[:-5]) and f.is_file(follow_symlinks=False)
        }


def _entries(stream):
    stream.seek(0)
    with gzip.GzipFile(fileobj=stream, mode="rb") as gz:
        while line := gz.readline(2 * 1024 * 1024):
            if not line.endswith(b"\n"):
                raise ValueError("共享索引记录过长或不完整")
            record = json.loads(line)
            if not isinstance(record, dict) or set(record) - {"t", "d", "m"}:
                raise ValueError("共享索引记录格式无效")
            table, row = record["t"], record["d"]
            if table not in TABLES or set(row) != set(_COLUMNS[table].split()):
                raise ValueError("索引中存在未知表或字段")
            _validate(table, row)
            yield table, row, record.get("m")


def _previous_hashes(folder: Path, previous: dict[str, Any]) -> dict[str, Any]:
    if not previous:
        return {}
    try:
        with (folder / CATALOG).open("rb") as src, tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024) as stream:
            shutil.copyfileobj(src, stream, length=1024 * 1024)
            if _sha(stream) == previous["catalog_sha256"]:
                return {_media_key(t, row): m for t, row, m in _entries(stream) if m}
    except (FileNotFoundError, ValueError, EOFError, gzip.BadGzipFile, KeyError):
        pass
    return {}


def _cache_stamps(library: Path) -> dict[Path, tuple[int, int, int]]:
    """One directory pass per local cache. Reject links and Windows reparse points."""
    root = library.resolve()
    stamps: dict[Path, tuple[int, int, int]] = {}
    for name in ("thumbs", "faces"):
        directory = library / "cache" / name
        if directory.resolve(strict=True) != root / "cache" / name:
            raise ValueError("本机缓存目录无效")
        with os.scandir(directory) as entries:
            for entry in entries:
                if not entry.name.lower().endswith(".webp"):
                    continue
                st = entry.stat(follow_symlinks=False)
                if (
                    file_stat.S_ISREG(st.st_mode)
                    and not getattr(st, "st_file_attributes", 0) & file_stat.FILE_ATTRIBUTE_REPARSE_POINT
                ):
                    stamps[Path(entry.path)] = (st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    return stamps


def _prepare(db: Database, settings: AppSettings, stage):
    _require_catalog(db, settings, "publisher")
    folder = Path(settings.index_share)
    manifest = folder / MANIFEST
    old = _read_manifest(folder) if manifest.exists() else {}
    stamp = manifest.stat().st_mtime_ns if old else 0
    local = _cache_stamps(db.library_dir)
    previous = db.media_hashes
    verified: dict[Path, tuple[tuple[int, ...], list]] = {}
    existing = _inventory(folder)
    stage.snapshot = (local, _remote_stamps(existing))
    known = _previous_hashes(folder, old)
    legacy = folder / ARCHIVE
    previous_bytes = sum(s.st_size for s in existing.values())
    for path in (manifest, legacy, folder / CATALOG):
        if path.is_file():
            previous_bytes += path.stat().st_size
    info: dict[str, Any] = dict(version=2, revision=old.get("revision", 0) + 1, published_at=now_iso())
    changed: dict[str, tuple[Path | None, list[Any]]] = {}
    wanted: set[str] = set()
    media_bytes = 0
    with closing(sqlite3.connect(db.db_path, timeout=15.0)) as conn, gzip.GzipFile(
        fileobj=stage, mode="wb", compresslevel=5, mtime=0
    ) as out:
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("BEGIN")
        for table in TABLES:
            columns = _STORED[table]
            view = (
                "persons WHERE id IN (SELECT person_id FROM visible_faces "
                "UNION SELECT suggested_person_id FROM visible_faces)"
                if table == "persons"
                else "visible_" + table
            )
            count = 0
            for values in conn.execute(f"SELECT {','.join(columns)} FROM {view} ORDER BY id"):
                _check_cancel()
                row = {**dict(zip(columns, values)), **_WIRE_DEFAULTS[table]}
                if table == "faces" and row.get("is_background"):
                    # Reader never displays passerby crops; omitting them cuts NAS/Reader media volume ~50%
                    # while keeping Publisher local crops intact and 100% reversible.
                    row["crop_rel_path"] = ""
                _validate(table, row)
                record: dict[str, Any] = {"t": table, "d": row}
                key = _media_key(table, row)
                if key:
                    rel = row["thumb_rel_path" if table == "photos" else "crop_rel_path"]
                    path = db.library_dir / rel
                    if path in local:
                        cached = previous.get(path)
                        fp = cached[1] if cached and cached[0] == local[path] else _fingerprint(_webp(path))
                        verified[path] = (local[path], fp)
                    else:
                        # Keep preview read-only and avoid duplicating synced BLOBs on disk.
                        path = None
                        blob = conn.execute("SELECT data FROM catalog_media WHERE key=?", (key,)).fetchone()
                        if not blob or not _validate_webp(blob[0]):
                            raise ValueError("本机缓存缺失或路径无效")
                        fp = _fingerprint(blob[0])
                    record["m"] = fp
                    media_bytes += fp[0]
                    wanted.add(key)
                    st = existing.get(key)
                    match = bool(st and st.st_size == fp[0])
                    if match and (known.get(key) != fp or st.st_mtime_ns >= stamp):
                        with (folder / "media" / (key + ".webp")).open("rb") as remote:
                            match = _sha(remote) == fp[1]
                    if not match:
                        changed[key] = (path, fp)
                out.write(_json(record) + b"\n")
                count += 1
            info[table] = count

    db.media_hashes = verified
    size = stage.tell()
    info.update(
        catalog_bytes=size,
        catalog_sha256=_sha(stage),
        media_count=len(wanted),
        media_bytes=media_bytes,
        total_bytes=0,
    )
    while info["total_bytes"] != size + media_bytes + len(_json(info)):
        info["total_bytes"] = size + media_bytes + len(_json(info))
    orphaned = set(existing) - wanted
    estimate = dict(
        index_share=str(folder),
        has_existing_index=bool(old or legacy.is_file()),
        existing_revision=old.get("revision", 0),
        existing_nas_bytes=previous_bytes,
        estimated_total_bytes=info["total_bytes"],
        delta_upload_bytes=size + len(_json(info)) + sum(f[0] for _, f in changed.values()),
        new_media_count=len(changed),
        reused_media_count=len(wanted) - len(changed),
        removed_media_count=len(orphaned),
    )
    return info, estimate, changed, orphaned



_state_lock = threading.Lock()
_cancel = threading.Event()
transfer_progress = dict(active=False, action="", phase="", current=0, total=0,
                         bytes_done=0, bytes_total=0, message="", cancelled=False)


def get_transfer_progress():
    from .sync import engine
    progress = engine.get_sync_progress()
    if progress["action"] == "reader_v3" and progress["active"]:
        return progress
    with _state_lock:
        return transfer_progress.copy()


def cancel_transfer():
    from .sync import engine
    progress = engine.get_sync_progress()
    if progress["action"] == "reader_v3" and progress["active"]:
        return engine.cancel_sync()
    with _state_lock:
        if not transfer_progress["active"] or transfer_progress["phase"] == "commit":
            return False
        _cancel.set()
        transfer_progress.update(cancelled=True, message="正在取消…")
        return True


def _check_cancel():
    if _cancel.is_set():
        raise ValueError("传输已取消")


def _transfer(action):
    def decorate(fn):
        @wraps(fn)
        def run(*args, **kwargs):
            with _state_lock:
                if transfer_progress["active"]:
                    raise ValueError("正在传输索引")
                _cancel.clear()
                transfer_progress.update(active=True, action=action, phase="prepare", current=0,
                                         total=0, bytes_done=0, bytes_total=0, cancelled=False,
                                         message="正在校验索引")
            try:
                return fn(*args, **kwargs)
            finally:
                with _state_lock:
                    transfer_progress.update(active=False)
                    _cancel.clear()
        return run
    return decorate


def _commit_phase():
    with _state_lock:
        _check_cancel()
        transfer_progress.update(phase="commit", message="正在保存索引")


def _media_io(items, worker):
    with _state_lock:
        transfer_progress.update(phase="media", total=len(items), bytes_total=sum(items.values()),
                                 message="正在传输缩略图")

    def process(key):
        _check_cancel()
        result = worker(key)
        with _state_lock:
            transfer_progress["current"] += 1
            transfer_progress["bytes_done"] += items[key]
        return result

    if len(items) <= 4:
        yield from map(process, items)
    else:
        keys = list(items)
        with ThreadPoolExecutor(max_workers=6) as pool:
            for i in range(0, len(keys), 32):
                yield from pool.map(process, keys[i:i + 32])
    _check_cancel()


_plan_lock = threading.Lock()
_PREPARED_PLAN = None


def _remote_stamps(existing):
    return {key: (st.st_size, st.st_mtime_ns, st.st_ctime_ns) for key, st in existing.items()}


def _plan_key(db, folder):
    def stamp(path):
        try:
            st = path.stat()
            return st.st_size, st.st_mtime_ns
        except FileNotFoundError:
            return None

    return (db.library_dir.resolve(), db.data_token(), str(folder.resolve()),
            stamp(folder / MANIFEST), stamp(folder / CATALOG),
            *(stamp(db.library_dir / "cache" / name) for name in ("thumbs", "faces")))


def preview(db: Database, settings: AppSettings) -> dict[str, Any]:
    global _PREPARED_PLAN
    _discard()
    key = _plan_key(db, Path(settings.index_share))
    stage = tempfile.TemporaryFile(dir=db.library_dir)
    try:
        plan = _prepare(db, settings, stage)
        plan_id = uuid.uuid4().hex[:16]
        timer = threading.Timer(120, _discard, (stage,))
        timer.daemon = True
        with _plan_lock:
            if _PREPARED_PLAN:
                _PREPARED_PLAN[3].close()
            _PREPARED_PLAN = (plan_id, key, time.monotonic() + 120, stage, plan)
        timer.start()
        return {**plan[0], **plan[1], "plan_id": plan_id}
    except Exception:
        _discard(stage)
        stage.close()
        raise


def _discard(stage=None):
    global _PREPARED_PLAN
    with _plan_lock:
        if _PREPARED_PLAN and (stage is None or stage is _PREPARED_PLAN[3]):
            _PREPARED_PLAN[3].close()
            _PREPARED_PLAN = None


@contextmanager
def _prepared(db, settings, folder, expected_plan_id: str | None = None):
    global _PREPARED_PLAN
    with _plan_lock:
        cached, _PREPARED_PLAN = _PREPARED_PLAN, None
    if cached:
        plan_id, key, expiry, stage, plan = cached
        with stage:
            _require_catalog(db, settings, "publisher")
            valid_id = (expected_plan_id is None) or (plan_id == expected_plan_id)
            if (valid_id and time.monotonic() < expiry and key == _plan_key(db, folder)
                    and stage.snapshot == (_cache_stamps(db.library_dir), _remote_stamps(_inventory(folder)))):
                yield stage, plan
                return
            if expected_plan_id is not None:
                raise PublishPlanMismatch("发布预览已过期，或期间本机/NAS 数据及删除数量已发生变化，请重新预览确认后再保存")
    elif expected_plan_id is not None:
        raise PublishPlanMismatch("发布预览已过期或未找到对应确认计划，请重新预览确认后再保存")
    with tempfile.TemporaryFile(dir=db.library_dir) as stage:
        yield stage, _prepare(db, settings, stage)


def _replace_with_retry(src: Path, dst: Path) -> None:
    delays = (0.02, 0.04, 0.06, 0.08, 0.10, 0.12, 0.15)
    for attempt in range(8):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == 7:
                raise
            time.sleep(delays[attempt])


def _replace(path: Path, source) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".npc-", suffix=".tmp", delete=False) as tmp:
        pending = Path(tmp.name)
        try:
            if isinstance(source, bytes):
                tmp.write(source)
            else:
                source.seek(0)
                shutil.copyfileobj(source, tmp, length=1024 * 1024)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.close()
            _replace_with_retry(pending, path)
        finally:
            tmp.close()
            pending.unlink(missing_ok=True)


@_transfer("publish")
def publish(db: Database, settings: AppSettings, *, expected_plan_id: str | None = None) -> dict[str, Any]:
    folder = Path(settings.index_share)
    with _prepared(db, settings, folder, expected_plan_id=expected_plan_id) as (stage, plan):
        info, estimate, changed, orphaned = plan
        if not info["photos"] and not (
            estimate["has_existing_index"]
            and db.fetchone("SELECT 1 FROM nas_state WHERE key='empty_removal' AND value=?", (settings.index_share,))
        ):
            raise ValueError("维护端尚无照片，已保留原有共享索引")
        media = _media_dir(folder)
        media.mkdir(parents=True, exist_ok=True)
        _check_local_disk_space(db.library_dir, int(estimate.get("delta_upload_bytes") or 0))
        with tempfile.TemporaryDirectory(dir=db.library_dir) as scratch:
            replaced: list[tuple[Path, Path | None]] = []
            replaced_lock = threading.Lock()

            def write(target: Path, payload) -> None:
                if target.is_symlink():
                    raise ValueError("共享索引不支持链接")
                backup = None
                if target.exists():
                    backup = Path(scratch) / target.name
                    shutil.copyfile(target, backup)
                _replace(target, payload)
                with replaced_lock:
                    replaced.append((target, backup))

            try:
                local_root = db.library_dir.resolve()
                def upload(key):
                    path, fp = changed[key]
                    if path is None:
                        blob = db.fetchone("SELECT data FROM catalog_media WHERE key=?", (key,))
                        if not blob:
                            raise ValueError("本机缓存缺失")
                        data = blob["data"]
                    else:
                        if path.resolve() != local_root / path.relative_to(db.library_dir):
                            raise ValueError("本机缓存路径无效")
                        data = _webp(path)
                    if _fingerprint(data) != fp:
                        db.media_hashes = {}
                        raise ValueError("缓存已变化，请重新保存")
                    write(media / (key + ".webp"), data)

                for _ in _media_io({k: fp[0] for k, (_, fp) in changed.items()}, upload):
                    pass
                _commit_phase()
                write(folder / CATALOG, stage)
                _replace(folder / MANIFEST, _json(info))
            except Exception:
                try:
                    header = _read_manifest(folder)
                except (OSError, ValueError):
                    header = {}
                if header == info or (header and header["revision"] >= info["revision"]):
                    raise
                for target, backup in reversed(replaced):
                    try:
                        if backup is None:
                            target.unlink(missing_ok=True)
                        else:
                            with backup.open("rb") as src:
                                _replace(target, src)
                    except (OSError, ValueError):
                        continue
                raise
        leftovers = 0
        for path in [*(media / (key + ".webp") for key in orphaned), folder / ARCHIVE]:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                leftovers += 1
        db.execute("DELETE FROM nas_state WHERE key='empty_removal'")
        return {**info, **estimate, "cleanup_pending": leftovers}


@_transfer("sync")
def _sync_v2(db: Database, folder: Path) -> dict[str, Any]:
    info = _read_manifest(folder)
    cat_st = (folder / CATALOG).stat()
    counts = {t: info[t] for t in TABLES}
    meta = dict(sha=info["catalog_sha256"], bytes=info["catalog_bytes"],
                mtime_ns=cat_st.st_mtime_ns, media_count=info["media_count"], counts=counts)
    saved = db.fetchone("SELECT value FROM nas_state WHERE key='synced_meta'")
    try:
        previous_meta = json.loads(saved["value"]) if saved else None
    except (ValueError, TypeError):
        previous_meta = None
    if (previous_meta == meta and cat_st.st_size == meta["bytes"]
            and not db.fetchone("SELECT 1 FROM catalog_pending LIMIT 1")
            and all(db.fetchone(f"SELECT COUNT(*) AS n FROM {t}")["n"] == n
                    for t, n in {**counts, "catalog_media": info["media_count"]}.items())):
        return dict(info, downloaded_media_count=0, resumed_media_count=0,
                    reused_media_count=info["media_count"], unchanged=True)
    _check_local_disk_space(db.library_dir, info["catalog_bytes"] * 2)
    media_dir = _media_dir(folder)
    with tempfile.TemporaryFile(dir=db.library_dir) as stage:
        with (folder / CATALOG).open("rb") as src:
            while chunk := src.read(1024 * 1024):
                _check_cancel()
                stage.write(chunk)
        if stage.tell() != info["catalog_bytes"] or _sha(stage) != info["catalog_sha256"]:
            raise ValueError("共享索引内容变化或校验失败，请稍后重试")

        local = {r["key"]: [r["byte_size"], r["sha256"]] for r in db.fetchall("SELECT key,byte_size,sha256 FROM catalog_media")}
        backfill: list[tuple[int, str, str]] = []
        for key, fp in local.items():
            if None in fp:
                _check_cancel()
                row = db.fetchone("SELECT data FROM catalog_media WHERE key=?", (key,))
                if row:
                    local[key] = _fingerprint(row["data"])
                    backfill.append((local[key][0], local[key][1], key))
        if backfill:
            with db.transaction() as conn:
                conn.executemany("UPDATE catalog_media SET byte_size=?,sha256=? WHERE key=?", backfill)
        pending = {r["key"]: [r["byte_size"], r["sha256"]] for r in db.fetchall("SELECT key,byte_size,sha256 FROM catalog_pending")}
        pending_backfill: list[tuple[int, str, str]] = []
        for key, fp in pending.items():
            if None in fp:
                _check_cancel()
                row = db.fetchone("SELECT data FROM catalog_pending WHERE key=?", (key,))
                if row:
                    pending[key] = _fingerprint(row["data"])
                    pending_backfill.append((pending[key][0], pending[key][1], key))
        if pending_backfill:
            with db.transaction() as conn:
                conn.executemany("UPDATE catalog_pending SET byte_size=?,sha256=? WHERE key=?", pending_backfill)
        wanted: set[str] = set()
        missing: dict[str, list[Any]] = {}
        counts = dict.fromkeys(TABLES, 0)
        size = 0
        for table, row, fp in _entries(stage):
            _check_cancel()
            counts[table] += 1
            key = _media_key(table, row)
            if key:
                if (
                    key in wanted
                    or not isinstance(fp, list)
                    or len(fp) != 2
                    or type(fp[0]) is not int
                    or not 0 < fp[0] <= _MAX_WEBP
                    or not re.fullmatch("[0-9a-f]{64}", str(fp[1]))
                ):
                    raise ValueError("缩略图清单无效")
                wanted.add(key)
                size += fp[0]
                if local.get(key) != fp:
                    missing[key] = fp
        if any(info[t] != counts[t] for t in TABLES) or len(wanted) != info["media_count"] or info["media_bytes"] != size:
            raise ValueError("共享索引记录数量不匹配")

        resumed = {k for k, fp in missing.items() if pending.get(k) == fp}
        with db.transaction() as conn:
            conn.executemany("DELETE FROM catalog_pending WHERE key=?", ((k,) for k in pending.keys() - resumed))
        batch: list[tuple[str, bytes, int, str]] = []

        def checkpoint() -> None:
            if batch:
                with db.transaction() as conn:
                    conn.executemany("INSERT OR REPLACE INTO catalog_pending(key,data,byte_size,sha256) VALUES (?,?,?,?)", batch)
                batch.clear()

        buffered = 0
        def download(key):
            data = _webp(media_dir / (key + ".webp"))
            fp = _fingerprint(data)
            if fp != missing[key]:
                raise ValueError("共享缩略图不完整，请重新同步")
            return key, data, fp[0], fp[1]

        try:
            sizes = {k: fp[0] for k, fp in missing.items() if k not in resumed}
            if sizes:
                _check_local_disk_space(db.library_dir, sum(sizes.values()) * 2 + info["catalog_bytes"] * 2)
            for key, data, byte_size, sha in _media_io(sizes, download):
                batch.append((key, data, byte_size, sha))
                buffered += len(data)
                if len(batch) >= 32 or buffered >= 4 * 1024 * 1024:
                    checkpoint()
                    buffered = 0
        finally:
            checkpoint()
        if _read_manifest(folder) != info:
            raise ValueError("同步期间共享索引已变化，请重新同步")

        result = {
            **info,
            "downloaded_media_count": len(missing) - len(resumed),
            "resumed_media_count": len(resumed),
            "reused_media_count": len(wanted) - len(missing),
        }
        _commit_phase()
        with db.transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO nas_state VALUES ('synced_meta',?)", (json.dumps(meta),))
            if (
                not missing
                and len(local) == len(wanted)
                and conn.execute("SELECT 1 FROM nas_state WHERE key='synced_sha' AND value=?", (info["catalog_sha256"],)).fetchone()
                and all(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] == counts[t] for t in TABLES)
            ):
                return {**result, "unchanged": True}
            conn.execute("DELETE FROM photos")
            conn.execute("DELETE FROM persons")
            columns = {**_STORED, "photos": [*_STORED["photos"], "rel_dir"]}
            sql = {
                t: f"INSERT INTO {t} ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})"
                for t, cols in columns.items()
            }
            for table, row, _ in _entries(stage):
                if table == "photos":
                    row["rel_dir"] = compute_rel_dir(row["jpg_rel_path"], row["raw_rel_path"])
                conn.execute(sql[table], [row[k] for k in columns[table]])
            conn.executemany("DELETE FROM catalog_media WHERE key=?", [(k,) for k in local.keys() - wanted])
            conn.executemany(
                "INSERT OR REPLACE INTO catalog_media(key,data,byte_size,sha256) "
                "SELECT key,data,?,? FROM catalog_pending WHERE key=?",
                ((*fp, key) for key, fp in missing.items()),
            )
            conn.execute("DELETE FROM photo_visual_sigs WHERE photo_id NOT IN (SELECT id FROM photos)")
            conn.execute("DELETE FROM photo_visual_sigs WHERE photo_id IN "
                         "(SELECT substr(key,7) FROM catalog_pending WHERE key LIKE 'thumb-%')")
            conn.execute("DELETE FROM catalog_pending")
            conn.execute("INSERT OR REPLACE INTO nas_state VALUES ('synced_sha',?)", (info["catalog_sha256"],))
        return result


def sync(db: Database, settings: AppSettings) -> dict[str, Any]:
    _require_catalog(db, settings, "reader")
    if not settings.is_readonly and settings.catalog_role != "reader":
        has_local_edits = db.pending_ops_count() > 0 or (
            db.fetchone("SELECT 1 FROM visible_photos LIMIT 1") is not None
            and db.fetchone("SELECT 1 FROM nas_state WHERE key='synced_sha'") is None
            and db.fetchone("SELECT 1 FROM catalog_media LIMIT 1") is None
        )
        if has_local_edits:
            raise ValueError("当前工作站包含本机图库或未同步的修改，请使用「双向同步 NAS」以免覆盖本机标注")
    folder = Path(settings.index_share)
    if settings.is_readonly or settings.catalog_role == "reader":
        from .sync import engine
        if db.sync_base_revision() or (folder / engine.V3_DIR / engine.V3_MANIFEST).is_file():
            return engine.sync_bidirectional(db, settings, pull_only=True)
    if (folder / MANIFEST).is_file():
        return _sync_v2(db, folder)
    if not (folder / ARCHIVE).is_file():
        raise ValueError("未找到可用的 NAS 索引，请检查共享目录并确认维护端已完成同步")
    with tempfile.TemporaryFile(dir=db.library_dir) as stage:
        with (folder / ARCHIVE).open("rb") as source:
            shutil.copyfileobj(source, stage, length=1024 * 1024)
        stage.seek(0)
        with zipfile.ZipFile(stage) as z:
            return _restore(db, z)


def _restore(db: Database, z: zipfile.ZipFile) -> dict[str, Any]:
    info = json.loads(z.read("manifest.json"))
    if info.get("version") != 1 or not info.get("photos"):
        raise ValueError("索引不兼容或为空")
    with db.transaction() as conn:
        conn.execute("DELETE FROM photos")
        conn.execute("DELETE FROM persons")
        conn.execute("DELETE FROM catalog_media")
        conn.execute("DELETE FROM catalog_pending")
        conn.execute("DELETE FROM photo_visual_sigs")
        conn.execute("DELETE FROM nas_state WHERE key IN ('synced_sha','synced_meta')")
        for table in TABLES:
            columns = _STORED[table]
            sql = f"INSERT INTO {table} ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})"
            count = 0
            with z.open(table + ".jsonl") as stream:
                for line in stream:
                    row = json.loads(line)
                    _validate(table, row)
                    conn.execute(sql, [row[k] for k in columns])
                    count += 1
            if count != info[table]:
                raise ValueError("共享索引记录数量不匹配")
        for item in z.infolist():
            if item.filename.startswith("media/") and item.filename.endswith(".webp"):
                if not _KEY.fullmatch(item.filename[6:-5]) or item.file_size > _MAX_WEBP:
                    raise ValueError("缩略图过大")
                data = z.read(item)
                conn.execute("INSERT INTO catalog_media VALUES (?,?,?,?)", (item.filename[6:-5], data, *_fingerprint(data)))
        missing = conn.execute(
            """SELECT 1 FROM photos p LEFT JOIN catalog_media m
               ON m.key='thumb-'||p.id WHERE m.key IS NULL LIMIT 1"""
        ).fetchone()
        if missing:
            raise ValueError("共享索引缺少缩略图")
    return info
