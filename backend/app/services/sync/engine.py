"""Unified NAS Bidirectional Sync v3 Orchestrator (Pull-Merge-Push + Immutable Revisions + Packs).

Guarantees:
  - Immutable revision files (`v3/revisions/<rev>-<commit>.json`) + immutable media packs (`v3/packs/*.npcp`)
    + atomic final swap of `v3/manifest.json` -> power-loss/crash NEVER leaves a half-mixed version.
  - Pre-sync local disk space budget check before downloading media or committing.
  - True delta relational sync (replays incoming ops without `DELETE FROM photos; DELETE FROM persons`).
  - Optional model-fingerprinted float16 embeddings shard sync for multi-PC AI collaboration.
  - Lightweight `check_remote_status()` reading only `v3/manifest.json` (or legacy v2 `index-manifest.json`).
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import shutil
import sqlite3
from contextlib import closing
import tempfile
import threading
import time
import uuid
import zlib
from itertools import islice
from pathlib import Path
from typing import Any, Iterable

from ...config import AppSettings, config_manager
from ...database import Database, compute_rel_dir, now_iso
from .. import catalog as legacy_catalog, media_store
from ..media_store import MediaStore
from ..nas_folders import cleanup_cache, read_scope, save_scope, sync_settings_scope
from .locking import smb_commit_lock
from .recovery import backup_local, needs_recovery, reset_branch, restore_local_analysis
from .merge import (
    _SIG_FIELDS,
    _SIG_SQL,
    _import_faces,
    _op_targets,
    _pending_face_ids_in,
    _record_pushed_photo_sigs,
    _resolve_face_alias,
    _unique_person_name_in,
    _valid_face_crop_rel,
    list_conflicts,
    merge_and_apply_remote_ops,
)
from .packs import (
    iter_unpack_keys_from_packs,
    load_pack_index,
    model_fingerprint,
    read_embeddings_shard,
    read_embeddings_shard_ids,
    replace_with_retry,
    write_embeddings_shard,
    write_media_packs,
)

V3_DIR = "v3"
V3_MANIFEST = "manifest.json"
V3_LOCK = "commit.lock"
DEFAULT_MIN_FREE_BYTES = 256 * 1024 * 1024  # 256 MB local safety headroom

_sync_lock = threading.Lock()
_sync_cancel = threading.Event()
_sync_started_at = 0.0
_sync_progress: dict[str, Any] = {
    "active": False,
    "action": "sync_v3",
    "phase": "",
    "direction": "",
    "current": 0,
    "total": 0,
    "bytes_done": 0,
    "bytes_total": 0,
    "speed_bps": 0,
    "message": "",
    "cancelled": False,
    "cancellable": True,
}


def get_sync_progress() -> dict[str, Any]:
    with _sync_lock:
        snap = _sync_progress.copy()
        if snap["active"] and _sync_started_at > 0 and snap["bytes_done"] > 0:
            elapsed = max(0.05, time.monotonic() - _sync_started_at)
            snap["speed_bps"] = int(snap["bytes_done"] / elapsed)
        return snap


def cancel_sync() -> bool:
    with _sync_lock:
        if not _sync_progress["active"] or not _sync_progress["cancellable"] or _sync_progress["phase"] == "commit":
            return False
        _sync_cancel.set()
        _sync_progress.update(cancelled=True, message="正在安全取消同步…")
        return True


def _sync_check_cancel() -> None:
    if _sync_cancel.is_set():
        raise ValueError("同步已取消")


def _sync_update(**fields: Any) -> None:
    with _sync_lock:
        _sync_progress.update(fields)


def _sync_add_bytes(n: int, step: int = 0) -> None:
    with _sync_lock:
        _sync_progress["bytes_done"] = int(_sync_progress["bytes_done"]) + max(0, int(n))
        if step:
            _sync_progress["current"] = int(_sync_progress["current"]) + step


def _sync_commit_phase(message: str = "正在原子提交版本清单…") -> None:
    with _sync_lock:
        if _sync_cancel.is_set():
            raise ValueError("同步已取消")
        _sync_progress.update(phase="commit", direction="commit", cancellable=False, message=message)


def _atomic_file(dest: Path, src_path: Path) -> None:
    """Atomically publish a local file to `dest` by streaming chunks (zero full-file RAM buffer)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=dest.parent, prefix=".npc-", suffix=".tmp", delete=False) as tmp:
        pending = Path(tmp.name)
        try:
            with src_path.open("rb") as src:
                while chunk := src.read(1024 * 1024):
                    _sync_check_cancel()
                    tmp.write(chunk)
                    _sync_add_bytes(len(chunk))
            _sync_check_cancel()
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.close()
            replace_with_retry(pending, dest)
        finally:
            tmp.close()
            pending.unlink(missing_ok=True)

_SNAP_TABLES = ("person_merges", "tombstones", "persons", "photos", "faces", "face_feedback")
_SNAP_COLS = {
    "persons": ("id", "name", "role_tag", "cover_face_id", "manual_cover_face_id", "threshold_override", "created_at"),
    "photos": (
        "id", "file_name", "jpg_rel_path", "raw_rel_path", "source_signature", "thumb_rel_path",
        "batch_name", "stage", "tags", "captured_at", "width", "height", "dhash", "scanned",
        "use_raw", "created_at", "archived",
    ),
    "faces": (
        "id", "photo_id", "x", "y", "w", "h", "det_score", "sharpness", "salience_score",
        "yaw", "pitch", "is_background", "crop_rel_path", "person_id", "suggested_person_id",
        "cluster_id", "assignment_source", "confidence",
    ),
    "face_feedback": ("id", "face_id", "person_id", "feedback_type", "created_at"),
    "person_merges": ("source_person_id", "target_person_id", "merged_at"),
    "tombstones": ("entity_type", "entity_id", "deleted_at", "commit_id"),
}


def check_disk_space(target_dir: Path, required_bytes: int, min_free_bytes: int = DEFAULT_MIN_FREE_BYTES) -> None:
    """Fail fast before media download or DB commit when local disk headroom is insufficient."""
    target_dir.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(target_dir).free
    need = max(0, int(required_bytes)) + max(0, int(min_free_bytes))
    if free < need:
        raise ValueError(
            f"本机磁盘剩余空间不足：当前可用 {free / (1024 * 1024):.0f} MB，"
            f"本次同步至少需要 {need / (1024 * 1024):.0f} MB（含安全余量），请先清理磁盘后再同步。"
        )


def _atomic_json(path: Path, data: Any) -> bytes:
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".npc-", suffix=".tmp", delete=False) as tmp:
        pending = Path(tmp.name)
        try:
            tmp.write(raw)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.close()
            replace_with_retry(pending, path)
        finally:
            tmp.close()
            pending.unlink(missing_ok=True)
    return raw


def _v3_root(settings: AppSettings) -> Path:
    if not settings.index_share.strip():
        raise ValueError("请先在设置中填写 NAS 共享同步目录")
    return Path(settings.index_share) / V3_DIR


def _read_v3_manifest(v3: Path) -> dict[str, Any] | None:
    mf = v3 / V3_MANIFEST
    if not mf.is_file():
        return None
    data = json.loads(mf.read_bytes().decode("utf-8"))
    if not isinstance(data, dict) or data.get("protocol") != 3 or not isinstance(data.get("revision"), int):
        raise ValueError("NAS v3 同步清单格式无效")
    return data


def _read_revision(v3: Path, rev_file: str) -> dict[str, Any]:
    if "/" in rev_file or "\\" in rev_file or ".." in rev_file:
        raise ValueError("无效的版本记录路径")
    return json.loads((v3 / "revisions" / rev_file).read_bytes().decode("utf-8"))


def check_remote_status(db: Database, settings: AppSettings) -> dict[str, Any]:
    """Lightweight startup/periodic check reading ONLY the tiny manifest file (zero directory scans)."""
    pending_ops = db.pending_ops_count()
    open_conflicts = db.open_conflicts_count()
    local_rev = db.sync_base_revision()
    share_str = settings.index_share.strip()
    if not share_str:
        return {
            "configured": False,
            "connected": False,
            "protocol": 0,
            "local_revision": local_rev,
            "remote_revision": 0,
            "behind_count": 0,
            "pending_ops": pending_ops,
            "open_conflicts": open_conflicts,
            "has_update": False,
            "remote_device": "",
            "remote_published_at": "",
            "error": "",
        }
    folder = Path(share_str)
    try:
        v3 = folder / V3_DIR
        mf = _read_v3_manifest(v3)
        if mf is not None:
            rrev = int(mf["revision"])
            local_cid = db.get_state("sync_v3_commit_id", "")
            has_update = (rrev != local_rev) or (rrev == local_rev and local_cid != str(mf.get("commit_id") or "") and rrev > 0)
            return {
                "configured": True,
                "connected": True,
                "protocol": 3,
                "catalog_id": mf.get("catalog_id", ""),
                "local_revision": local_rev,
                "remote_revision": rrev,
                "behind_count": max(0, rrev - local_rev),
                "pending_ops": pending_ops,
                "open_conflicts": open_conflicts,
                "has_update": has_update,
                "remote_device": str(mf.get("device_name") or ""),
                "remote_published_at": str(mf.get("published_at") or ""),
                "remote_photos": int(mf.get("photos") or 0),
                "remote_persons": int(mf.get("persons") or 0),
                "error": "",
            }
        # Fallback: detect legacy v2 manifest
        legacy_mf = folder / legacy_catalog.MANIFEST
        if legacy_mf.is_file():
            old = legacy_catalog._read_manifest(folder)
            synced_sha = db.get_state("synced_sha", "")
            return {
                "configured": True,
                "connected": True,
                "protocol": 2,
                "local_revision": local_rev,
                "remote_revision": int(old.get("revision") or 0),
                "behind_count": 0 if synced_sha == old.get("catalog_sha256") else 1,
                "pending_ops": pending_ops,
                "open_conflicts": open_conflicts,
                "has_update": bool(old.get("photos")) and synced_sha != old.get("catalog_sha256"),
                "remote_device": "v2 索引",
                "remote_published_at": str(old.get("published_at") or ""),
                "remote_photos": int(old.get("photos") or 0),
                "remote_persons": int(old.get("persons") or 0),
                "error": "",
            }
        return {
            "configured": True,
            "connected": folder.exists() or folder.parent.exists(),
            "protocol": 0,
            "local_revision": local_rev,
            "remote_revision": 0,
            "behind_count": 0,
            "pending_ops": pending_ops,
            "open_conflicts": open_conflicts,
            "has_update": False,
            "remote_device": "",
            "remote_published_at": "",
            "error": "",
        }
    except OSError as exc:
        return {
            "configured": True,
            "connected": False,
            "protocol": 0,
            "local_revision": local_rev,
            "remote_revision": 0,
            "behind_count": 0,
            "pending_ops": pending_ops,
            "open_conflicts": open_conflicts,
            "has_update": False,
            "remote_device": "",
            "remote_published_at": "",
            "error": f"NAS 暂不可达：{exc}",
        }


def _local_media_inventory(db: Database) -> tuple[dict[str, int], dict[str, int], set[str]]:
    """One-pass local cache inventory (`thumbs_sizes`, `faces_sizes`, `blob_keys`) without per-file stat/SQL."""
    thumbs: dict[str, int] = {}
    faces: dict[str, int] = {}
    for sub, dest in (("thumbs", thumbs), ("faces", faces)):
        folder = db.library_dir / "cache" / sub
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    if not entry.name.lower().endswith(".webp"):
                        continue
                    try:
                        st = entry.stat(follow_symlinks=False)
                        if entry.is_file(follow_symlinks=False):
                            dest[entry.name] = int(st.st_size)
                    except OSError:
                        continue
        except OSError:
            continue
    blobs = {str(r["key"]) for r in db.fetchall("SELECT key FROM catalog_media")}
    return thumbs, faces, blobs


def _has_local_from_inventory(
    key: str,
    rel: str,
    thumbs: dict[str, int],
    faces: dict[str, int],
    blobs: set[str],
) -> bool:
    if key in blobs:
        return True
    norm = (rel or "").replace("\\", "/")
    if norm.startswith("cache/thumbs/") and norm[13:] in thumbs:
        return True
    if norm.startswith("cache/faces/") and norm[12:] in faces:
        return True
    if key.startswith("thumb-"):
        ident = key[6:]
        if f"{ident[:16]}.webp" in thumbs or (len(ident) > 16 and f"{ident}.webp" in thumbs):
            return True
    elif key.startswith("face-"):
        if f"{key[5:]}.webp" in faces:
            return True
    return False


def _estimate_push_media(db: Database) -> tuple[int, int]:
    """Inventory for the initial publication. Incrementals count only changed media."""
    thumbs, faces, blobs = _local_media_inventory(db)
    blob_sizes: dict[str, int] = {}
    if blobs:
        for r in db.fetchall("SELECT key, COALESCE(byte_size, length(data)) AS sz FROM catalog_media"):
            blob_sizes[str(r["key"])] = int(r.get("sz") or 0)
    est_count = 0
    est_bytes = 0
    for row in db.fetchall("SELECT id, thumb_rel_path FROM visible_photos"):
        k = "thumb-" + row["id"]
        rel = (row.get("thumb_rel_path") or "").replace("\\", "/")
        sz = (
            thumbs.get(rel[13:]) if rel.startswith("cache/thumbs/") else None
        ) or thumbs.get(f"{row['id'][:16]}.webp") or thumbs.get(f"{row['id']}.webp") or blob_sizes.get(k, 0)
        if sz > 0:
            est_count += 1
            est_bytes += sz
    for row in db.fetchall("SELECT id, crop_rel_path FROM visible_faces WHERE is_background=0 AND crop_rel_path != ''"):
        k = "face-" + row["id"]
        rel = (row.get("crop_rel_path") or "").replace("\\", "/")
        sz = (
            faces.get(rel[12:]) if rel.startswith("cache/faces/") else None
        ) or faces.get(f"{row['id']}.webp") or blob_sizes.get(k, 0)
        if sz > 0:
            est_count += 1
            est_bytes += sz
    return est_count, est_bytes


def _photo_sig(photo: dict[str, Any]) -> str:
    return "v2|" + "|".join(str(photo.get(k) or default) for k, default in _SIG_FIELDS)


def _photo_media(payload):
    photo = payload["photo"]
    if not photo["archived"]:
        yield "thumb-" + photo["id"], photo["thumb_rel_path"]
        for face in payload["faces"]:
            if not face["is_background"] and face["crop_rel_path"]:
                yield "face-" + face["id"], face["crop_rel_path"]


def _op_media_refs(op: dict[str, Any]):
    operation = op.get("operation")
    payload = op.get("payload") or {}
    if operation == "photo.upsert":
        yield from _photo_media(payload)
    elif operation == "face.assign":
        crop = _valid_face_crop_rel(payload.get("crop_rel_path"))
        if crop and op.get("entity_id"):
            yield "face-" + str(op["entity_id"]), crop
    elif operation == "face.set_background":
        if not payload.get("is_background"):
            crop = _valid_face_crop_rel(payload.get("crop_rel_path"))
            if crop and op.get("entity_id"):
                yield "face-" + str(op["entity_id"]), crop
    elif operation == "face.batch_action" and payload.get("action") == "confirm":
        for item in payload.get("items") or []:
            fid = item.get("face_id")
            crop = _valid_face_crop_rel(item.get("crop_rel_path"))
            if fid and crop:
                yield "face-" + str(fid), crop


def _initial_media(conn, store):
    for sql in ("SELECT 'thumb-'||id,thumb_rel_path FROM visible_photos ORDER BY id",
                "SELECT 'face-'||id,crop_rel_path FROM visible_faces WHERE is_background=0 AND crop_rel_path!='' ORDER BY id"):
        cur = conn.execute(sql)
        while True:
            batch = cur.fetchmany(1000)
            if not batch:
                break
            for key, rel in batch:
                _sync_check_cancel()
                data = store.read_local_bytes_for_publish(key, rel or "")
                if data:
                    yield key, data, hashlib.sha256(data).hexdigest()


def _write_snapshot(
    db: Database,
    v3: Path,
    *,
    capture: dict[str, Any] | None = None,
) -> tuple[str, str, int, dict[str, int]]:
    """Stream immutable full v3 checkpoint snapshot (`v3/snapshots/<sha>.jsonl.gz`) in 2,000-row chunks (<20 MiB RAM)."""
    snaps_dir = v3 / "snapshots"
    snaps_dir.mkdir(parents=True, exist_ok=True)
    counts: dict[str, int] = {}
    _sync_update(phase="snapshot", direction="push", message="正在流式生成同步快照…")
    with tempfile.NamedTemporaryFile(dir=db.library_dir, prefix=".v3snap-", delete=False) as tf:
        tmp_path = Path(tf.name)
    try:
        def _stream(conn) -> None:
            if capture is not None:
                capture["pending_op_ids"] = [
                    str(r[0]) for r in conn.execute("SELECT op_id FROM sync_ops WHERE status='pending'")
                ]
                capture["photo_sigs"] = []
            with gzip.GzipFile(tmp_path, "wb", compresslevel=5, mtime=0) as gz:
                scope_row = conn.execute("SELECT value FROM nas_state WHERE key='source_scope'").fetchone()
                if scope_row and scope_row[0]:
                    try:
                        scope_val = json.loads(scope_row[0])
                    except (TypeError, ValueError):
                        scope_val = None
                    if isinstance(scope_val, dict):
                        meta_rec = {"t": "meta", "k": "source_scope", "d": scope_val}
                        gz.write((json.dumps(meta_rec, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
                for table in _SNAP_TABLES:
                    cols = _SNAP_COLS[table]
                    cur = conn.execute(f"SELECT {','.join(cols)} FROM {table}")
                    cnt = 0
                    while True:
                        _sync_check_cancel()
                        batch = cur.fetchmany(2000)
                        if not batch:
                            break
                        lines: list[bytes] = []
                        for row in batch:
                            row_dict = {c: row[i] for i, c in enumerate(cols)}
                            if capture is not None and table == "photos":
                                capture["photo_sigs"].append((str(row_dict["id"]), _photo_sig(row_dict)))
                            rec = {"t": table, "d": row_dict}
                            lines.append((json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
                        gz.write(b"".join(lines))
                        cnt += len(batch)
                    counts[table] = cnt

        db.read_query(_stream)
        snap_bytes = tmp_path.stat().st_size
        with tmp_path.open("rb") as f:
            sha = hashlib.file_digest(f, "sha256").hexdigest()
        snap_name = f"{sha[:16]}.jsonl.gz"
        _atomic_file(snaps_dir / snap_name, tmp_path)
    finally:
        tmp_path.unlink(missing_ok=True)
    return snap_name, sha, snap_bytes, counts


def _apply_snapshot_bootstrap(
    db: Database,
    v3: Path,
    snap_name: str,
    snap_sha: str,
    *,
    min_free_bytes: int = DEFAULT_MIN_FREE_BYTES,
    meta_out: dict[str, Any] | None = None,
) -> dict[str, int]:
    """Stream-bootstrap a workstation from a verified immutable v3 snapshot in bounded 2,000-row batches."""
    if "/" in snap_name or "\\" in snap_name or ".." in snap_name:
        raise ValueError("无效的快照文件名")
    snap_path = v3 / "snapshots" / snap_name
    _sync_update(phase="snapshot", direction="pull", message="正在校验并流式导入快照…")
    snap_size = snap_path.stat().st_size
    with snap_path.open("rb") as f:
        actual_sha = hashlib.file_digest(f, "sha256").hexdigest()
    if actual_sha != snap_sha:
        raise ValueError("NAS v3 快照校验失败，请重试")
    check_disk_space(db.library_dir, snap_size * 4, min_free_bytes=min_free_bytes)

    counts = dict.fromkeys(_SNAP_TABLES, 0)
    person_covers: list[tuple[str, str | None, str | None]] = []

    with db.transaction() as conn:
        preexisting_persons = {r[0] for r in conn.execute("SELECT id FROM persons")}
        live_persons = set(preexisting_persons)
        names = {r["name"]: r["id"] for r in conn.execute("SELECT id,name FROM persons")}
        deleted = {r[0] for r in conn.execute("SELECT entity_id FROM tombstones WHERE entity_type='photo'")}
        deleted_persons = {r[0] for r in conn.execute("SELECT entity_id FROM tombstones WHERE entity_type='person'")}
        existing_face_photos = {r[0] for r in conn.execute("SELECT DISTINCT photo_id FROM faces")}
        merge_map = {r[0]: r[1] for r in conn.execute("SELECT source_person_id, target_person_id FROM person_merges")}
        alias_map = {r[0]: r[1] for r in conn.execute("SELECT alias_face_id, canonical_face_id FROM face_id_aliases")}
        pending_face_ids = _pending_face_ids_in(conn)
        has_pending_face_op = pending_face_ids.__contains__ if pending_face_ids else None
        affected: set[str] = set()
        buf_table: str | None = None
        buf_rows: list[dict[str, Any]] = []
        saw_data_tables = False
        late_merges: list[tuple[str, str]] = []
        late_photo_tombstones: set[str] = set()
        late_person_tombstones: set[str] = set()

        def resolve_pid(pid: str | None) -> str | None:
            if not pid or not merge_map:
                return pid
            seen: set[str] = set()
            cur = pid
            while cur in merge_map and cur not in seen:
                seen.add(cur)
                cur = merge_map[cur]
            return cur

        def flush_buf() -> None:
            nonlocal buf_rows, saw_data_tables
            if not buf_table or not buf_rows:
                buf_rows = []
                return
            t = buf_table
            rows = buf_rows
            buf_rows = []
            if t == "persons":
                saw_data_tables = True
                cols = _SNAP_COLS["persons"]
                kept_persons: list[dict[str, Any]] = []
                for person in rows:
                    pid = person["id"]
                    if pid in deleted_persons or resolve_pid(pid) != pid:
                        continue
                    if pid in live_persons:
                        continue
                    cand = _unique_person_name_in(
                        conn,
                        str(person.get("name") or ""),
                        pid,
                        exclude_id=pid,
                        taken_names=names,
                    )
                    person["name"] = cand
                    names[cand] = pid
                    kept_persons.append(person)
                    if person.get("cover_face_id") or person.get("manual_cover_face_id"):
                        person_covers.append((pid, person.get("cover_face_id"), person.get("manual_cover_face_id")))
                if kept_persons:
                    ph = ",".join("?" for _ in cols)
                    conn.executemany(
                        f"INSERT OR IGNORE INTO persons ({','.join(cols)}) VALUES ({ph})",
                        [[r.get(c) for c in cols] for r in kept_persons],
                    )
                    kept_ids = [r["id"] for r in kept_persons]
                    for start in range(0, len(kept_ids), 500):
                        chunk = kept_ids[start : start + 500]
                        cph = ",".join("?" for _ in chunk)
                        live_persons.update(
                            str(r[0]) for r in conn.execute(f"SELECT id FROM persons WHERE id IN ({cph})", tuple(chunk))
                        )
            elif t == "photos":
                saw_data_tables = True
                kept = [r for r in rows if r["id"] not in deleted] if deleted else rows
                if kept:
                    cols = [*_SNAP_COLS["photos"], "rel_dir"]
                    for row in kept:
                        row["rel_dir"] = compute_rel_dir(row.get("jpg_rel_path"), row.get("raw_rel_path"))
                    ph = ",".join("?" for _ in cols)
                    conn.executemany(
                        f"INSERT OR IGNORE INTO photos ({','.join(cols)}) VALUES ({ph})",
                        [[r.get(c) for c in cols] for r in kept],
                    )
                    _record_pushed_photo_sigs(conn, kept)
            elif t == "faces":
                saw_data_tables = True
                kept = [r for r in rows if r["photo_id"] not in deleted] if deleted else rows
                if kept:
                    fcols = _SNAP_COLS["faces"]
                    fast_vals: list[tuple[Any, ...]] = []
                    fast_manual: list[tuple[str, str]] = []
                    merge_rows: list[dict[str, Any]] = []
                    for r in kept:
                        if r["photo_id"] in existing_face_photos or r["id"] in alias_map:
                            merge_rows.append(r)
                            continue
                        raw_pid = r.get("person_id")
                        raw_spid = r.get("suggested_person_id")
                        pid = resolve_pid(raw_pid)
                        if pid and (pid in deleted_persons or pid not in live_persons):
                            pid = None
                        spid = resolve_pid(raw_spid)
                        if spid and (spid in deleted_persons or spid not in live_persons):
                            spid = None
                        src_val = r.get("assignment_source")
                        conf_val = r.get("confidence")
                        if raw_pid and not pid:
                            if spid and src_val == "suggested":
                                pass
                            else:
                                src_val = "unassigned"
                                conf_val = 0.0
                        elif raw_spid and not spid and src_val == "suggested":
                            src_val = "unassigned"
                            conf_val = 0.0
                        row_vals = []
                        for c in fcols:
                            if c == "person_id":
                                row_vals.append(pid)
                            elif c == "suggested_person_id":
                                row_vals.append(spid)
                            elif c == "assignment_source":
                                row_vals.append(src_val)
                            elif c == "confidence":
                                row_vals.append(conf_val)
                            else:
                                row_vals.append(r.get(c))
                        fast_vals.append(tuple(row_vals))
                        if pid:
                            affected.add(pid)
                            if src_val == "manual":
                                fast_manual.append((r["id"], pid))
                    if fast_vals:
                        ph = ",".join("?" for _ in fcols)
                        conn.executemany(
                            f"INSERT OR IGNORE INTO faces ({','.join(fcols)}) VALUES ({ph})",
                            fast_vals,
                        )
                        if fast_manual:
                            ts = now_iso()
                            conn.executemany(
                                "DELETE FROM face_feedback WHERE face_id=? AND person_id=? AND feedback_type='rejected'",
                                fast_manual,
                            )
                            conn.executemany(
                                "INSERT OR REPLACE INTO face_feedback (id, face_id, person_id, feedback_type, created_at) VALUES (?,?,?,?,?)",
                                [(uuid.uuid4().hex[:16], fid, pid, "confirmed", ts) for fid, pid in fast_manual],
                            )
                    if merge_rows:
                        _import_faces(
                            conn,
                            db,
                            merge_rows,
                            [],
                            affected,
                            alias_map=alias_map,
                            has_pending_face_op=has_pending_face_op,
                        )
            elif t == "face_feedback":
                parsed: dict[tuple[str, str], str] = {}
                for fb in rows:
                    raw_fid = fb.get("face_id")
                    fid = alias_map.get(raw_fid, raw_fid) if raw_fid else None
                    if has_pending_face_op is not None and (
                        (fid and has_pending_face_op(fid)) or (raw_fid and raw_fid != fid and has_pending_face_op(raw_fid))
                    ):
                        continue
                    pid = resolve_pid(fb.get("person_id"))
                    ftype = fb.get("feedback_type")
                    if fid and pid and ftype in ("confirmed", "rejected"):
                        parsed[(fid, pid)] = ftype
                if parsed:
                    cand_fids = list({fid for fid, _ in parsed})
                    cand_pids = list({pid for _, pid in parsed})
                    valid_fids: set[str] = set()
                    for start in range(0, len(cand_fids), 500):
                        chunk = cand_fids[start : start + 500]
                        ph = ",".join("?" for _ in chunk)
                        valid_fids.update(
                            r[0] for r in conn.execute(f"SELECT id FROM faces WHERE id IN ({ph})", tuple(chunk))
                        )
                    valid_pids: set[str] = set()
                    for start in range(0, len(cand_pids), 500):
                        chunk = cand_pids[start : start + 500]
                        ph = ",".join("?" for _ in chunk)
                        valid_pids.update(
                            r[0] for r in conn.execute(f"SELECT id FROM persons WHERE id IN ({ph})", tuple(chunk))
                        )
                    ts = now_iso()
                    del_params: list[tuple[str, str, str]] = []
                    ins_params: list[tuple[str, str, str, str, str]] = []
                    for (fid, pid), ftype in parsed.items():
                        if fid in valid_fids and pid in valid_pids:
                            opposite = "rejected" if ftype == "confirmed" else "confirmed"
                            del_params.append((fid, pid, opposite))
                            ins_params.append((uuid.uuid4().hex[:16], fid, pid, ftype, ts))
                    if del_params:
                        conn.executemany(
                            "DELETE FROM face_feedback WHERE face_id=? AND person_id=? AND feedback_type=?",
                            del_params,
                        )
                        conn.executemany(
                            "INSERT OR REPLACE INTO face_feedback (id, face_id, person_id, feedback_type, created_at) VALUES (?,?,?,?,?)",
                            ins_params,
                        )
            elif t in ("person_merges", "tombstones"):
                cols = _SNAP_COLS[t]
                ph = ",".join("?" for _ in cols)
                conn.executemany(
                    f"INSERT OR IGNORE INTO {t} ({','.join(cols)}) VALUES ({ph})",
                    [[r.get(c) for c in cols] for r in rows],
                )
                if t == "person_merges":
                    for r in rows:
                        src, tgt = r.get("source_person_id"), r.get("target_person_id")
                        if src and tgt:
                            merge_map[src] = tgt
                            if saw_data_tables:
                                late_merges.append((src, tgt))
                else:
                    for r in rows:
                        et, eid_val = r.get("entity_type"), r.get("entity_id")
                        if et == "photo" and eid_val:
                            deleted.add(eid_val)
                            if saw_data_tables:
                                late_photo_tombstones.add(eid_val)
                        elif et == "person" and eid_val:
                            deleted_persons.add(eid_val)
                            if saw_data_tables:
                                late_person_tombstones.add(eid_val)

        with gzip.GzipFile(snap_path, "rb") as gz:
            for line in gz:
                if not line:
                    continue
                _sync_check_cancel()
                rec = json.loads(line.decode("utf-8"))
                t = rec.get("t")
                d = rec.get("d")
                if t == "meta":
                    if rec.get("k") == "source_scope" and isinstance(d, dict) and ("selected" in d or "excluded" in d):
                        has_pending_scope = conn.execute(
                            "SELECT 1 FROM sync_ops WHERE status='pending' AND operation='folder.scope' LIMIT 1"
                        ).fetchone()
                        if not has_pending_scope:
                            raw_sel = d.get("selected")
                            raw_excl = d.get("excluded") or []
                            if (raw_sel is None or isinstance(raw_sel, list)) and isinstance(raw_excl, list):
                                def _norm_scope_path(value: Any) -> str:
                                    if not isinstance(value, str) or "\x00" in value:
                                        raise ValueError("同步目录必须是安全的相对路径")
                                    raw_p = value.replace("\\", "/")
                                    if raw_p.startswith("/") or ":" in raw_p or ".." in raw_p.split("/") or not raw_p.strip("/."):
                                        raise ValueError("同步目录必须是安全的相对路径")
                                    return raw_p.strip("/")

                                sel = None if raw_sel is None else [_norm_scope_path(v) for v in raw_sel]
                                excl = [_norm_scope_path(v) for v in raw_excl]
                                save_scope(conn, sel, excl)
                                if meta_out is not None:
                                    meta_out["scope_changed"] = True
                    continue
                if t not in counts or not isinstance(d, dict):
                    continue
                counts[t] += 1
                if t != buf_table:
                    flush_buf()
                    buf_table = t
                buf_rows.append(d)
                if len(buf_rows) >= 2000:
                    flush_buf()
            flush_buf()

        # Backward compatibility for legacy snapshots where person_merges/tombstones appeared last
        if late_merges:
            for src, _ in late_merges:
                tgt = resolve_pid(src)
                if tgt and tgt != src and conn.execute("SELECT 1 FROM persons WHERE id=?", (tgt,)).fetchone():
                    conn.execute("UPDATE faces SET person_id=? WHERE person_id=?", (tgt, src))
                    conn.execute("UPDATE faces SET suggested_person_id=? WHERE suggested_person_id=?", (tgt, src))
                    conn.execute("UPDATE OR IGNORE face_feedback SET person_id=? WHERE person_id=?", (tgt, src))
                    conn.execute("DELETE FROM face_feedback WHERE person_id=?", (src,))
                    conn.execute("DELETE FROM persons WHERE id=?", (src,))
                    affected.add(tgt)
        if late_person_tombstones:
            for pid in late_person_tombstones:
                if pid not in preexisting_persons:
                    conn.execute(
                        "UPDATE faces SET person_id=NULL, suggested_person_id=NULL, assignment_source='unassigned', confidence=0 WHERE person_id=? OR suggested_person_id=?",
                        (pid, pid),
                    )
                    conn.execute("DELETE FROM persons WHERE id=?", (pid,))
        if late_photo_tombstones:
            for ph_id in late_photo_tombstones:
                if ph_id not in existing_face_photos:
                    conn.execute("DELETE FROM photos WHERE id=?", (ph_id,))

        for pid, cov, mcov in person_covers:
            for key, old in (("cover_face_id", cov), ("manual_cover_face_id", mcov)):
                if old:
                    conn.execute(
                        f"UPDATE persons SET {key}=? WHERE id=? AND {key}=?",
                        (_resolve_face_alias(conn, old), pid, old),
                    )
        for pid in affected:
            db.refresh_person_cover_in(conn, pid)
    _sync_add_bytes(snap_size)
    return counts


def _shard_key(sh: dict[str, Any]) -> str:
    return f"{sh.get('model_fp') or ''}/{sh.get('shard') or ''}"


def _read_state_json_list(db: Database, key: str) -> list[str]:
    raw = db.get_state(key, "[]")
    try:
        val = json.loads(raw)
        return [str(x) for x in val] if isinstance(val, list) else []
    except (TypeError, ValueError):
        return []


def _invalidate_pack_manifest(index_share: str | Path | None, library_dir: Path | None) -> None:
    fn = getattr(media_store, "invalidate_pack_manifest", None)
    if callable(fn):
        fn(index_share, library_dir)


def _sync_remote_emb_index(
    db: Database,
    v3: Path,
    shards: list[dict[str, Any]],
    expected_fp: str | None = None,
) -> None:
    """Incrementally index remote embedding shard headers into local `sync_remote_emb_index` and `sync_pushed_embeddings`."""
    indexed_set = set(_read_state_json_list(db, "sync_v3_indexed_emb_shards"))
    legacy_seen = db.get_state("sync_v3_seen_emb_shards", "")
    remote_all_set = {_shard_key(sh) for sh in shards}
    if expected_fp:
        scoped_indexed = {k for k in indexed_set if k.startswith(f"{expected_fp}/")}
        scoped_remote = {_shard_key(sh) for sh in shards if str(sh.get("model_fp") or "") == expected_fp}
        dropped = (scoped_indexed - scoped_remote) or (indexed_set if not shards else set())
    else:
        dropped = indexed_set - remote_all_set

    need_reset = bool(dropped) or bool(legacy_seen)
    if not need_reset and not shards:
        has_stale = db.fetchone("SELECT 1 FROM sync_pushed_embeddings LIMIT 1") or db.fetchone(
            "SELECT 1 FROM sync_remote_emb_index LIMIT 1"
        )
        need_reset = bool(has_stale)

    if need_reset:
        with db.transaction() as conn:
            conn.execute("DELETE FROM sync_remote_emb_index")
            conn.execute("DELETE FROM sync_pushed_embeddings")
            db.set_state_in(conn, "sync_v3_indexed_emb_shards", "[]")
            conn.execute("DELETE FROM nas_state WHERE key='sync_v3_seen_emb_shards'")
        indexed_set = set()

    target_shards = (
        [sh for sh in shards if str(sh.get("model_fp") or "") == expected_fp]
        if expected_fp
        else list(shards)
    )
    unindexed = [sh for sh in target_shards if _shard_key(sh) not in indexed_set]
    if not unindexed:
        return

    emb_root = v3 / "embeddings"
    alias_map = {
        str(r["alias_face_id"]): str(r["canonical_face_id"])
        for r in db.fetchall("SELECT alias_face_id, canonical_face_id FROM face_id_aliases")
    }
    for sh in unindexed:
        _sync_check_cancel()
        fp = str(sh.get("model_fp") or "")
        shard_name = str(sh.get("shard") or "")
        if not fp or not shard_name:
            continue
        try:
            fids = read_embeddings_shard_ids(emb_root, sh)
        except Exception:
            continue
        idx_rows = [(fid, fp, shard_name) for fid in fids]
        push_rows: list[tuple[str, str]] = []
        for fid in fids:
            push_rows.append((fid, fp))
            canon = alias_map.get(fid)
            if canon and canon != fid:
                push_rows.append((canon, fp))
        indexed_set.add(_shard_key(sh))
        with db.transaction() as conn:
            if idx_rows:
                conn.executemany(
                    "INSERT OR REPLACE INTO sync_remote_emb_index(face_id, model_fp, shard) VALUES (?,?,?)",
                    idx_rows,
                )
            if push_rows:
                conn.executemany(
                    "INSERT OR IGNORE INTO sync_pushed_embeddings(face_id, model_fp) VALUES (?,?)",
                    push_rows,
                )
            db.set_state_in(conn, "sync_v3_indexed_emb_shards", json.dumps(sorted(indexed_set)))


def _record_pushed_embeddings_in(
    conn: sqlite3.Connection,
    db: Database,
    exported_records: list[tuple[str, str, str]],
    added_shards: list[dict[str, Any]],
) -> None:
    if exported_records:
        conn.executemany(
            "INSERT OR REPLACE INTO sync_pushed_embeddings(face_id, model_fp) VALUES (?,?)",
            [(fid, fp) for fid, fp, _ in exported_records],
        )
        conn.executemany(
            "INSERT OR REPLACE INTO sync_remote_emb_index(face_id, model_fp, shard) VALUES (?,?,?)",
            exported_records,
        )
    if added_shards:
        row = conn.execute("SELECT value FROM nas_state WHERE key='sync_v3_indexed_emb_shards'").fetchone()
        try:
            existing = set(json.loads(row[0])) if row and row[0] else set()
        except (TypeError, ValueError):
            existing = set()
        for meta in added_shards:
            existing.add(_shard_key(meta))
        db.set_state_in(conn, "sync_v3_indexed_emb_shards", json.dumps(sorted(existing)))


def _embedding_model_fp(dim: int, backend_name: str | None = None) -> str:
    inferred = backend_name if backend_name else ("opencv_yunet_sface" if int(dim) == 128 else "insightface_buffalo_l")
    return model_fingerprint(inferred, dim)


def _export_missing_embeddings(
    db: Database,
    v3: Path,
    existing_shards: list[dict[str, Any]],
    *,
    backend_name: str | None = None,
) -> tuple[list[dict[str, Any]], list[tuple[str, str, str]]]:
    """Incrementally export ONLY foreground embeddings not yet recorded in `sync_pushed_embeddings`.

    Does NOT mutate `sync_pushed_embeddings` until the caller atomically swaps `manifest.json`.
    """
    _sync_remote_emb_index(db, v3, existing_shards, expected_fp=None)
    emb_root = v3 / "embeddings"
    added: list[dict[str, Any]] = []
    exported_records: list[tuple[str, str, str]] = []
    clean_override = (
        "".join(c if c.isalnum() or c in "-_" else "_" for c in backend_name)
        if backend_name
        else ""
    )

    def _collect_and_write(conn) -> None:
        cur = conn.execute(
            """SELECT f.id, f.embedding, f.embedding_dim
               FROM faces f
               JOIN photos p ON p.id=f.photo_id AND p.archived=0
               LEFT JOIN sync_pushed_embeddings s
                      ON s.face_id=f.id
                     AND s.model_fp=(
                         CASE WHEN ? != '' THEN ? || '_d' || f.embedding_dim
                              WHEN f.embedding_dim = 128 THEN 'opencv_yunet_sface_d128'
                              ELSE 'insightface_buffalo_l_d' || f.embedding_dim
                         END
                     )
               WHERE f.is_background=0 AND f.embedding IS NOT NULL AND f.embedding_dim > 0
                 AND s.face_id IS NULL
                 AND NOT EXISTS (
                     SELECT 1 FROM face_id_aliases a
                     JOIN sync_remote_emb_index r
                       ON r.face_id=a.alias_face_id
                      AND r.model_fp=(
                          CASE WHEN ? != '' THEN ? || '_d' || f.embedding_dim
                               WHEN f.embedding_dim = 128 THEN 'opencv_yunet_sface_d128'
                               ELSE 'insightface_buffalo_l_d' || f.embedding_dim
                          END
                      )
                     WHERE a.canonical_face_id=f.id
                 )""",
            (clean_override, clean_override, clean_override, clean_override),
        )
        buffers: dict[int, list[tuple[str, bytes]]] = {}

        def flush_dim(dim: int) -> None:
            pairs = buffers.get(dim)
            if not pairs:
                return
            fp = _embedding_model_fp(dim, backend_name)
            meta = write_embeddings_shard(emb_root, fp, dim, pairs)
            if meta:
                added.append(meta)
                _sync_add_bytes(int(meta.get("bytes") or 0), step=len(pairs))
                shard_name = str(meta.get("shard") or "")
                for fid, _ in pairs:
                    exported_records.append((fid, fp, shard_name))
            buffers[dim] = []

        while True:
            _sync_check_cancel()
            batch = cur.fetchmany(2048)
            if not batch:
                break
            for fid, blob, dim_val in batch:
                dim = int(dim_val or 0)
                if dim > 0 and blob:
                    buf = buffers.setdefault(dim, [])
                    buf.append((str(fid), blob))
                    if len(buf) >= 4096:
                        flush_dim(dim)
        for dim in list(buffers):
            flush_dim(dim)

    db.read_query(_collect_and_write)
    return added, exported_records


def _import_embeddings_shards(
    db: Database,
    v3: Path,
    shards: list[dict[str, Any]],
    *,
    allowed_dim: int = 512,
    min_free_bytes: int = DEFAULT_MIN_FREE_BYTES,
) -> int:
    """Download compatible float16 embedding shards ONLY for faces currently missing local vectors."""
    expected_fp = model_fingerprint("insightface_buffalo_l", allowed_dim)
    _sync_remote_emb_index(db, v3, shards, expected_fp)
    if not shards:
        return 0
    missing_ids = {
        r["id"]
        for r in db.fetchall(
            """SELECT f.id
               FROM faces f INDEXED BY idx_faces_fg_missing_emb
               CROSS JOIN photos p INDEXED BY idx_visible_ids ON p.id=f.photo_id AND p.archived=0
               WHERE f.is_background=0 AND (f.embedding IS NULL OR f.embedding_dim <= 0)"""
        )
    }
    if not missing_ids:
        return 0
    matching_by_name = {
        str(sh.get("shard") or ""): sh
        for sh in shards
        if int(sh.get("dim") or 0) == allowed_dim
        and sh.get("model_fp") == expected_fp
        and sh.get("shard")
    }
    if not matching_by_name:
        return 0

    alias_map: dict[str, str] = {}
    lookup_ids: set[str] = set(missing_ids)
    for r in db.fetchall("SELECT alias_face_id, canonical_face_id FROM face_id_aliases"):
        aid = str(r["alias_face_id"])
        cid = str(r["canonical_face_id"])
        alias_map[aid] = cid
        if cid in missing_ids:
            lookup_ids.add(aid)
        if aid in missing_ids:
            lookup_ids.add(cid)

    needed_shard_names: set[str] = set()
    lookup_list = list(lookup_ids)
    for start in range(0, len(lookup_list), 500):
        _sync_check_cancel()
        chunk = lookup_list[start : start + 500]
        ph = ",".join("?" for _ in chunk)
        for r in db.fetchall(
            f"SELECT DISTINCT shard FROM sync_remote_emb_index WHERE model_fp=? AND face_id IN ({ph})",
            (expected_fp, *chunk),
        ):
            sname = str(r["shard"] or "")
            if sname in matching_by_name:
                needed_shard_names.add(sname)

    if not needed_shard_names:
        return 0
    needed_shards = [matching_by_name[name] for name in sorted(needed_shard_names)]
    total_shard_bytes = sum(int(sh.get("bytes") or 0) for sh in needed_shards)
    est_bytes = len(missing_ids) * allowed_dim * 8
    if total_shard_bytes > 0:
        est_bytes = min(est_bytes, total_shard_bytes * 6)
    check_disk_space(db.library_dir, est_bytes, min_free_bytes=min_free_bytes)

    emb_root = v3 / "embeddings"
    imported = 0
    for sh in needed_shards:
        _sync_check_cancel()
        try:
            entries = read_embeddings_shard(emb_root, sh)
        except Exception:
            continue
        updates: list[tuple[bytes, int, str]] = []
        pushed_rows: list[tuple[str, str]] = []
        for fid, blob, dim in entries:
            target_fid = alias_map.get(fid, fid)
            if target_fid not in missing_ids and fid in missing_ids:
                target_fid = fid
            if target_fid in missing_ids:
                updates.append((blob, dim, target_fid))
                pushed_rows.append((target_fid, expected_fp))
                if target_fid != fid:
                    pushed_rows.append((fid, expected_fp))
        if updates:
            with db.transaction() as conn:
                conn.executemany(
                    "UPDATE faces SET embedding=?, embedding_dim=? WHERE id=? AND (embedding IS NULL OR embedding_dim <= 0)",
                    updates,
                )
                conn.executemany(
                    "INSERT OR REPLACE INTO sync_pushed_embeddings(face_id, model_fp) VALUES (?,?)",
                    pushed_rows,
                )
            imported += len(updates)
            _sync_add_bytes(int(sh.get("bytes") or 0), step=len(updates))
            for _, _, fid in updates:
                missing_ids.discard(fid)
            if not missing_ids:
                break
    return imported


_UNPUSHED_SQL = f"""SELECT {','.join(_SNAP_COLS['photos'])},rel_dir FROM photos p
    LEFT JOIN sync_pushed_photos s ON s.photo_id=p.id
    WHERE s.sig IS NOT ({_SIG_SQL})
    AND NOT EXISTS (SELECT 1 FROM tombstones WHERE entity_type='photo' AND entity_id=p.id)
    ORDER BY p.id"""


def _collect_unpushed_photo_ops(db: Database, device_id: str) -> list[dict[str, Any]]:
    """Compatibility helper for callers expecting a list. The sync engine streams a cursor."""
    return list(_photo_ops(db, device_id, db.fetchall(_UNPUSHED_SQL)))


def _photo_ops(db, device_id, rows):
    scope = json.loads(db.get_state("source_scope", "{}"))
    excluded = tuple(f.casefold() + "/" for f in scope.get("excluded", []))
    rows = iter(rows)
    while page := list(islice(rows, 500)):
        _sync_check_cancel()
        batch = [dict(p) for p in page if not excluded or not
                 compute_rel_dir(p["jpg_rel_path"], p["raw_rel_path"]).casefold().startswith(excluded)]
        if not batch:
            continue
        grouped = {p["id"]: [] for p in batch}
        for face in db.fetchall(f"""SELECT {','.join(_SNAP_COLS['faces'])} FROM faces
                WHERE photo_id IN ({','.join('?' for _ in batch)})""", tuple(grouped)):
            grouped[face["photo_id"]].append(face)
        refs = {face[k] for faces in grouped.values() for face in faces
                for k in ("person_id", "suggested_person_id") if face[k]}
        people = {}
        ids = list(refs)
        for offset in range(0, len(ids), 500):
            part = ids[offset:offset + 500]
            persons = db.fetchall(f"""SELECT id,name,role_tag,created_at FROM persons
                WHERE id IN ({','.join('?' for _ in part)})""", tuple(part))
            people.update({r["id"]: r for r in persons})
        for photo in batch:
            pid = photo["id"]
            # Seed identities before faces even when person.create follows this scan.
            seeds = []
            for face in grouped[pid]:
                for field in ("person_id", "suggested_person_id"):
                    person = people.pop(face[field], None)
                    if person:
                        seeds.append(person)
            yield {
                "op_id": uuid.uuid4().hex, "device_id": device_id,
                "entity_type": "photo", "entity_id": pid, "operation": "photo.upsert",
                "payload": {"photo": photo, "faces": grouped[pid], "persons": seeds}, "created_at": now_iso(),
            }


def sync_bidirectional(
    db: Database,
    settings: AppSettings,
    *,
    include_embeddings: bool | None = None,
    min_free_bytes: int = DEFAULT_MIN_FREE_BYTES,
    pull_only: bool = False,
) -> dict[str, Any]:
    """
    Execute unified Pull-Merge-Push bidirectional sync against `settings.index_share / v3`.
    Zero-rescan compatible with existing Publisher DBs and preserves prior revisions immutably.
    """
    global _sync_started_at
    if (settings.is_readonly or settings.catalog_role == "reader") and not pull_only:
        raise ValueError("当前处于强制只读模式")
    with _sync_lock:
        if _sync_progress["active"]:
            raise ValueError("正在执行 NAS 双向同步，请稍候")
        _sync_cancel.clear()
        _sync_started_at = time.monotonic()
        _sync_progress.update(
            active=True,
            action="reader_v3" if pull_only else "sync_v3",
            phase="prepare",
            direction="check",
            current=0,
            total=0,
            bytes_done=0,
            bytes_total=0,
            speed_bps=0,
            message="正在连接 NAS 并检查版本…",
            cancelled=False,
            cancellable=True,
        )
    try:
        return _sync_bidirectional_impl(db, settings, include_embeddings=include_embeddings,
                                        min_free_bytes=min_free_bytes, pull_only=pull_only)
    finally:
        with _sync_lock:
            _sync_progress.update(active=False, cancellable=True)
            _sync_cancel.clear()


def _sync_bidirectional_impl(
    db: Database,
    settings: AppSettings,
    *,
    include_embeddings: bool | None = None,
    min_free_bytes: int = DEFAULT_MIN_FREE_BYTES,
    pull_only: bool = False,
) -> dict[str, Any]:
    v3 = _v3_root(settings)
    check_disk_space(db.library_dir, 0, min_free_bytes)
    if not pull_only:
        v3.mkdir(parents=True, exist_ok=True)
    sync_emb = settings.sync_embeddings if include_embeddings is None else bool(include_embeddings)

    # Reject pushing if unresolved open conflicts already exist locally
    existing_conflicts = list_conflicts(db, only_open=True)
    if existing_conflicts:
        if pull_only:
            raise ValueError("本机存在未解决的标注冲突，已停止查阅端同步")
        return {
            "status": "conflicts",
            "revision": db.sync_base_revision(),
            "pulled_ops": 0,
            "pushed_ops": 0,
            "auto_merged": 0,
            "conflicts": existing_conflicts,
            "message": f"存在 {len(existing_conflicts)} 项未解决冲突，请先确认保留方案",
        }

    for attempt in range(3):
        _sync_check_cancel()
        mf = _read_v3_manifest(v3)
        if pull_only and mf is None:
            raise ValueError("NAS v3 清单缺失，请检查共享目录和网络连接")
        recover = needs_recovery(db, mf)
        discard: set[Path] = set()
        with tempfile.TemporaryDirectory(dir=db.library_dir, prefix=".npc-delta-") as folder:
            stage = Path(folder)
            checkpoint, logs, packs = _stage_pull(db, v3, mf, stage, min_free_bytes, recover=recover)
            try:
                result = _sync_attempt(
                    db,
                    settings,
                    mf,
                    checkpoint,
                    logs,
                    packs,
                    stage,
                    discard,
                    sync_emb,
                    min_free_bytes,
                    pull_only=pull_only,
                    recover=recover,
                )
            except _RetrySync:
                continue
            cleanup_cache(db, discard)
            if result.get("status") != "empty":
                _invalidate_pack_manifest(settings.index_share, db.library_dir)
            if (result.get("source_scope_changed") or result.get("recovered")) and not pull_only and not settings.is_readonly:
                sync_settings_scope(db, config_manager)
            return result
    raise RuntimeError("多台电脑同时提交冲突次数过多，请稍后重试双向同步")


class _RetrySync(Exception):
    """Another writer won the manifest compare-and-swap."""


def _stage_pull(db, v3, mf, stage, min_free_bytes, *, recover=False):
    """Verify the complete revision chain and spool compressed logs before taking the writer."""
    if not mf:
        return None, [], []
    base = 0 if recover else db.sync_base_revision()
    parent = db.get_state("sync_v3_commit_id", "")
    history = mf.get("history") or []
    checkpoint = None
    packs = []
    if not base:
        filename = mf.get("checkpoint_file") or mf["revision_file"]
        checkpoint = _read_revision(v3, filename)
        base, parent = int(checkpoint["revision"]), checkpoint["commit_id"]
        if (checkpoint.get("catalog_id") != mf["catalog_id"] or not 1 <= base <= len(history)
                or history[base - 1]["file"] != filename or history[base - 1]["commit_id"] != parent
                or base != mf.get("checkpoint_revision", base)):
            raise ValueError("NAS 快照版本校验失败")
        snap = checkpoint.get("snapshot") or {}
        name = snap.get("file", "")
        if not re.fullmatch(r"[a-f0-9]+[.]jsonl[.]gz", name):
            raise ValueError("NAS 快照文件名无效")
        src = v3 / "snapshots" / name
        size = src.stat().st_size
        check_disk_space(stage, size * 5, min_free_bytes)
        _sync_update(phase="snapshot", direction="pull", current=0, total=1, bytes_done=0,
                     bytes_total=size, message=f"正在下载并校验 R{base} 快照…")
        (stage / "snapshots").mkdir()
        digest = hashlib.sha256()
        with src.open("rb") as remote, (stage / "snapshots" / name).open("wb") as local:
            while chunk := remote.read(1024 * 1024):
                _sync_check_cancel()
                digest.update(chunk)
                local.write(chunk)
                _sync_add_bytes(len(chunk))
        if not size or digest.hexdigest() != snap.get("sha256"):
            raise ValueError("NAS v3 快照校验失败，请重试")
        packs = list(mf.get("all_packs") or [])
    logs = []
    for h in sorted(history, key=lambda entry: int(entry["revision"])):
        if int(h["revision"]) <= base:
            continue
        _sync_check_cancel()
        rev = _read_revision(v3, h["file"])
        if (rev.get("catalog_id") != mf["catalog_id"]
                or rev["revision"] != base + 1 or rev["revision"] != h["revision"]
                or rev["commit_id"] != h["commit_id"] or rev.get("parent_commit", parent) != parent):
            raise ValueError("同步版本链校验失败")
        base, parent = rev["revision"], rev["commit_id"]
        if not checkpoint:
            packs.extend(rev.get("added_packs") or [])
        name = rev.get("ops_file")
        if not name:
            if rev.get("ops_count"):
                raise ValueError("同步日志校验失败，缺少操作文件")
            continue
        if not re.fullmatch(r"[a-f0-9]+[.]jsonl[.]gz", name):
            raise ValueError("无效的同步日志路径")
        src, dest = v3 / "operations" / name, stage / f"{base}.jsonl.gz"
        if not src.is_file() or src.resolve() != (v3 / "operations").resolve() / name:
            raise ValueError("同步日志校验失败，文件缺失或路径无效")
        size = src.stat().st_size
        check_disk_space(stage, size, min_free_bytes)
        _sync_update(phase="download_log", direction="pull", current=0, total=1, bytes_done=0,
                     bytes_total=size, message=f"正在下载 R{base} 增量日志…")
        digest = hashlib.sha256()
        with src.open("rb") as remote, dest.open("wb") as local:
            while chunk := remote.read(1024 * 1024):
                _sync_check_cancel()
                digest.update(chunk)
                local.write(chunk)
                _sync_add_bytes(len(chunk))
        _sync_check_cancel()
        if not size or digest.hexdigest() != rev.get("ops_sha256"):
            raise ValueError(f"同步日志校验失败: {name}")
        logs.append((dest, base, parent, rev.get("ops_count")))
    if base != mf["revision"] or parent != mf["commit_id"]:
        raise ValueError("同步版本链校验失败")
    return checkpoint, logs, packs


def _read_logs(logs):
    processed = 0
    for path, revision, commit, expected in logs:
        count = 0
        try:
            with gzip.open(path, "rb") as stream:
                for line in stream:
                    _sync_check_cancel()
                    if not line.strip():
                        continue
                    op = json.loads(line)
                    if not isinstance(op, dict) or not op.get("op_id") or not op.get("operation"):
                        raise ValueError("同步日志校验失败，操作记录无效")
                    op.update(revision=revision, commit_id=commit)
                    yield op
                    count += 1
                    processed += 1
                    if processed % 100 == 0:
                        _sync_update(current=processed)
            _sync_check_cancel()
        except (OSError, EOFError, zlib.error, UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"R{revision} 同步日志校验失败") from exc
        if expected is not None and count != expected:
            raise ValueError(f"R{revision} 同步日志条数校验失败")
        _sync_update(current=processed)


def _local_media_sha(store: MediaStore, key: str, rel: str) -> str:
    for candidate in store._local_candidates(key, rel):
        try:
            with candidate.open("rb") as f:
                return hashlib.file_digest(f, "sha256").hexdigest()
        except OSError:
            continue
    row = store.db.fetchone("SELECT sha256, data FROM catalog_media WHERE key=?", (key,))
    if row:
        if row.get("sha256"):
            return str(row["sha256"])
        if row.get("data"):
            return hashlib.sha256(row["data"]).hexdigest()
    return ""


def _pull_media(db, store, packs_dir, packs, min_free_bytes, bootstrap, *, stage: Path | None = None):
    if not packs:
        return 0
    downloaded = 0
    inventory = _local_media_inventory(db) if bootstrap else None
    seen_keys: set[str] = set()
    own_stage = stage is None
    tmp_ctx = tempfile.TemporaryDirectory(dir=db.library_dir, prefix=".npc-pull-") if own_stage else None
    try:
        plan_dir = Path(tmp_ctx.name) if tmp_ctx is not None else stage
        plan_db = plan_dir / "pull_plan.db"  # type: ignore[operator]
        with closing(sqlite3.connect(plan_db)) as plan:
            plan.execute(
                """CREATE TABLE wanted (
                    pack_ord INTEGER NOT NULL,
                    pack_id TEXT NOT NULL,
                    key TEXT PRIMARY KEY,
                    rel TEXT NOT NULL,
                    offset INTEGER NOT NULL,
                    length INTEGER NOT NULL,
                    sha256 TEXT NOT NULL
                )"""
            )
            plan.execute("CREATE INDEX idx_wanted_pack ON wanted(pack_ord, offset)")
            total_count = 0
            total_bytes = 0
            # Plan newest-first so each key resolves to its latest pack entry, with batched 500-key SQL lookups.
            for pack_ord, pack in enumerate(reversed(packs)):
                _sync_check_cancel()
                entries = load_pack_index(packs_dir, [pack], cache=False)
                if not entries:
                    raise ValueError(f"NAS 媒体包索引缺失或为空：{pack}")
                thumb_ids: list[str] = []
                face_ids: list[str] = []
                for key in entries:
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)
                    kind, _, ident = key.partition("-")
                    if kind == "thumb" and ident:
                        thumb_ids.append(ident)
                    elif kind == "face" and ident:
                        face_ids.append(ident)

                rows_to_insert: list[tuple[int, str, str, str, int, int, str]] = []
                # Batch-query visible_photos in 500-key chunks
                for start in range(0, len(thumb_ids), 500):
                    _sync_check_cancel()
                    chunk = thumb_ids[start : start + 500]
                    ph = ",".join("?" for _ in chunk)
                    for row in db.fetchall(f"SELECT id, thumb_rel_path FROM visible_photos WHERE id IN ({ph})", tuple(chunk)):
                        key = "thumb-" + row["id"]
                        meta = entries[key]
                        rel = store._default_rel_path(key, row["thumb_rel_path"])
                        if not rel:
                            continue
                        if inventory is not None:
                            need = not _has_local_from_inventory(key, rel, *inventory)
                        else:
                            need = _local_media_sha(store, key, rel) != str(meta["sha256"])
                        if need:
                            length = int(meta["length"])
                            rows_to_insert.append(
                                (pack_ord, str(meta["pack"]), key, rel, int(meta["offset"]), length, str(meta["sha256"]))
                            )
                            total_count += 1
                            total_bytes += length

                # Batch-query face_id_aliases + visible_faces in 500-key chunks
                if face_ids:
                    alias_lookup: dict[str, str] = {}
                    for start in range(0, len(face_ids), 500):
                        _sync_check_cancel()
                        chunk = face_ids[start : start + 500]
                        ph = ",".join("?" for _ in chunk)
                        for r in db.fetchall(
                            f"SELECT alias_face_id, canonical_face_id FROM face_id_aliases WHERE alias_face_id IN ({ph})",
                            tuple(chunk),
                        ):
                            alias_lookup[str(r["alias_face_id"])] = str(r["canonical_face_id"])
                    canon_to_raws: dict[str, list[str]] = {}
                    for raw_fid in face_ids:
                        canon_fid = alias_lookup.get(raw_fid, raw_fid)
                        canon_to_raws.setdefault(canon_fid, []).append(raw_fid)
                    canon_list = list(canon_to_raws.keys())
                    for start in range(0, len(canon_list), 500):
                        _sync_check_cancel()
                        chunk = canon_list[start : start + 500]
                        ph = ",".join("?" for _ in chunk)
                        for row in db.fetchall(
                            f"SELECT id, crop_rel_path FROM visible_faces WHERE id IN ({ph}) AND is_background=0",
                            tuple(chunk),
                        ):
                            canon_fid = str(row["id"])
                            local_key = "face-" + canon_fid
                            rel = store._default_rel_path(local_key, row["crop_rel_path"])
                            if not rel:
                                continue
                            for raw_fid in canon_to_raws.get(canon_fid, ()):
                                pack_key = "face-" + raw_fid
                                meta = entries[pack_key]
                                if inventory is not None:
                                    need = not _has_local_from_inventory(local_key, rel, *inventory)
                                else:
                                    need = _local_media_sha(store, local_key, rel) != str(meta["sha256"])
                                if need:
                                    length = int(meta["length"])
                                    rows_to_insert.append(
                                        (pack_ord, str(meta["pack"]), pack_key, rel, int(meta["offset"]), length, str(meta["sha256"]))
                                    )
                                    total_count += 1
                                    total_bytes += length
                                break

                if rows_to_insert:
                    plan.executemany(
                        "INSERT OR IGNORE INTO wanted(pack_ord, pack_id, key, rel, offset, length, sha256) VALUES (?,?,?,?,?,?,?)",
                        rows_to_insert,
                    )
            plan.commit()
            if total_count == 0:
                return 0
            # Upfront disk space check against total planned download bytes across all packs
            check_disk_space(db.library_dir, total_bytes * 2, min_free_bytes)
            _sync_update(
                phase="media",
                direction="pull",
                current=0,
                total=total_count,
                bytes_done=0,
                bytes_total=total_bytes,
                message="正在下载新增缩略图…",
            )
            pack_ords = [r[0] for r in plan.execute("SELECT DISTINCT pack_ord FROM wanted ORDER BY pack_ord")]
            for p_ord in pack_ords:
                _sync_check_cancel()
                pack_entries: dict[str, dict[str, Any]] = {}
                pack_wanted: dict[str, str] = {}
                for pack_id, key, rel, offset, length, sha in plan.execute(
                    "SELECT pack_id, key, rel, offset, length, sha256 FROM wanted WHERE pack_ord=? ORDER BY offset",
                    (p_ord,),
                ):
                    pack_entries[key] = {"pack": pack_id, "offset": offset, "length": length, "sha256": sha}
                    pack_wanted[key] = rel
                for key, data in iter_unpack_keys_from_packs(packs_dir, pack_entries, pack_wanted):
                    _sync_check_cancel()
                    if store.put_local(pack_wanted[key], data) is not None:
                        downloaded += 1
                    _sync_add_bytes(len(data), step=1)
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()
    return downloaded


def _local_size(store, key, rel):
    for candidate in store._local_candidates(key, rel):
        try:
            return candidate.stat(follow_symlinks=False).st_size
        except OSError:
            pass
    blob = store.db.fetchone("SELECT COALESCE(byte_size,length(data)) AS n FROM catalog_media WHERE key=?", (key,))
    return blob["n"] if blob else 0


def _sync_remote_pack_index(db: Database, packs_dir: Path, remote_packs: list[str]) -> None:
    """Incrementally index remote `.idx.json` files into local `sync_pushed_media` ONLY for unseen packs."""
    indexed_list = _read_state_json_list(db, "sync_v3_indexed_packs")
    indexed_set = set(indexed_list)
    remote_set = set(remote_packs)
    # If remote rolled back and dropped packs we previously indexed, rebuild cleanly
    if indexed_set - remote_set:
        with db.transaction() as conn:
            conn.execute("DELETE FROM sync_pushed_media")
            db.set_state_in(conn, "sync_v3_indexed_packs", "[]")
        indexed_set = set()
    missing_packs = [p for p in remote_packs if p not in indexed_set]
    if not missing_packs:
        return
    for pack in missing_packs:
        _sync_check_cancel()
        entries = load_pack_index(packs_dir, [pack], cache=False)
        rows = [(k, str(v["sha256"])) for k, v in entries.items()]
        indexed_set.add(pack)
        with db.transaction() as conn:
            if rows:
                conn.executemany("INSERT OR REPLACE INTO sync_pushed_media(key, sha256) VALUES (?,?)", rows)
            db.set_state_in(conn, "sync_v3_indexed_packs", json.dumps(sorted(indexed_set)))


def _record_pushed_media_in(
    conn: sqlite3.Connection,
    db: Database,
    uploaded_pairs: list[tuple[str, str]],
    added_packs: list[str],
) -> None:
    if uploaded_pairs:
        conn.executemany("INSERT OR REPLACE INTO sync_pushed_media(key, sha256) VALUES (?,?)", uploaded_pairs)
    if added_packs:
        row = conn.execute("SELECT value FROM nas_state WHERE key='sync_v3_indexed_packs'").fetchone()
        try:
            existing = set(json.loads(row[0])) if row and row[0] else set()
        except (TypeError, ValueError):
            existing = set()
        existing.update(added_packs)
        db.set_state_in(conn, "sync_v3_indexed_packs", json.dumps(sorted(existing)))


def _push_media(db, store, packs_dir, mf, stage, log):
    _sync_update(phase="media", direction="push", current=0, total=0, bytes_done=0,
                 bytes_total=0, message="正在核对新增缩略图…")
    uploaded = 0
    uploaded_pairs: list[tuple[str, str]] = []
    with closing(sqlite3.connect(stage / "media.db")) as index:
        index.execute("CREATE TABLE media (key TEXT PRIMARY KEY, rel TEXT, sha TEXT) WITHOUT ROWID")
        size = 0
        seen_keys: set[str] = set()
        with gzip.open(log, "rb") as stream:
            for line in stream:
                _sync_check_cancel()
                if not line.strip():
                    continue
                op = json.loads(line)
                for key, rel in _op_media_refs(op):
                    if key in seen_keys:
                        continue
                    length = _local_size(store, key, rel)
                    if length:
                        seen_keys.add(key)
                        index.execute("INSERT OR REPLACE INTO media(key,rel) VALUES (?,?)", (key, rel))
                        size += length
        index.commit()
        if not size:
            return [], 0, []
        # Incrementally seed local sync_pushed_media only for remote packs not yet recorded locally!
        _sync_remote_pack_index(db, packs_dir, list(mf.get("all_packs") or []))
        all_keys = [r[0] for r in index.execute("SELECT key FROM media")]
        for start in range(0, len(all_keys), 500):
            _sync_check_cancel()
            chunk = all_keys[start : start + 500]
            ph = ",".join("?" for _ in chunk)
            known = db.fetchall(f"SELECT key, sha256 FROM sync_pushed_media WHERE key IN ({ph})", tuple(chunk))
            if known:
                index.executemany(
                    "UPDATE media SET sha=? WHERE key=?",
                    ((r["sha256"], r["key"]) for r in known),
                )
        index.commit()

        total = index.execute("SELECT count(*) FROM media").fetchone()[0]
        _sync_update(total=total, bytes_total=size, message="正在打包上传新增缩略图…")

        def items():
            nonlocal uploaded
            for i, (key, rel, previous) in enumerate(index.execute("SELECT key, rel, sha FROM media"), 1):
                _sync_check_cancel()
                data = store.read_local_bytes_for_publish(key, rel)
                _sync_update(current=i)
                if data:
                    sha = hashlib.sha256(data).hexdigest()
                    if previous != sha:
                        uploaded += 1
                        uploaded_pairs.append((key, sha))
                        _sync_add_bytes(len(data))
                        yield key, data, sha

        ids, _ = write_media_packs(packs_dir, items(), collect_index=False)
    return ids, uploaded, uploaded_pairs


def _prepare_delta(db: Database, device_id: str, path: Path, meta_db_path: Path) -> tuple[int, int, bool]:
    _sync_update(phase="prepare_delta", direction="push", current=0, total=0, bytes_done=0,
                 bytes_total=0, message="正在生成增量日志…")
    count = photos = 0
    has_media_ops = False

    def _run(rconn) -> None:
        nonlocal count, photos, has_media_ops
        with closing(sqlite3.connect(meta_db_path)) as meta:
            meta.execute("CREATE TABLE pushed_ops (op_id TEXT PRIMARY KEY) WITHOUT ROWID")
            meta.execute("CREATE TABLE pushed_photos (photo_id TEXT PRIMARY KEY, sig TEXT NOT NULL) WITHOUT ROWID")
            op_buf: list[tuple[str]] = []
            sig_buf: list[tuple[str, str]] = []

            def flush_meta() -> None:
                if op_buf:
                    meta.executemany("INSERT OR IGNORE INTO pushed_ops VALUES (?)", op_buf)
                    op_buf.clear()
                if sig_buf:
                    meta.executemany("INSERT OR REPLACE INTO pushed_photos VALUES (?,?)", sig_buf)
                    sig_buf.clear()

            with gzip.GzipFile(path, "wb", compresslevel=5, mtime=0) as stream:
                # Emit folder.scope ops first so restored folders clear exclusions/tombstones before photo.upsert!
                streams = (
                    (True, _pending_ops(db, rconn, scope_only=True)),
                    (False, _photo_ops(db, device_id, rconn.execute(_UNPUSHED_SQL))),
                    (True, _pending_ops(db, rconn, scope_only=False)),
                )
                for is_sync_op, ops in streams:
                    for op in ops:
                        _sync_check_cancel()
                        stream.write((json.dumps(op, ensure_ascii=False, separators=(",", ":")) + "\n").encode())
                        count += 1
                        if op["operation"] == "photo.upsert":
                            photos += 1
                            has_media_ops = True
                            photo_doc = op["payload"]["photo"]
                            sig_buf.append((str(photo_doc["id"]), _photo_sig(photo_doc)))
                        else:
                            if is_sync_op:
                                op_buf.append((str(op["op_id"]),))
                            if not has_media_ops and any(True for _ in _op_media_refs(op)):
                                has_media_ops = True
                        if len(op_buf) >= 1000 or len(sig_buf) >= 1000:
                            flush_meta()
                        if count % 100 == 0:
                            _sync_update(current=count)
            flush_meta()
            meta.commit()

    db.read_query(_run)
    _sync_check_cancel()
    return photos, count, has_media_ops


def _enrich_face_crop_payload(conn: sqlite3.Connection, op: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    operation = op["operation"]
    if operation == "face.assign":
        if not payload.get("crop_rel_path"):
            row = conn.execute(
                "SELECT crop_rel_path FROM faces WHERE id=? AND is_background=0 AND crop_rel_path!=''",
                (op["entity_id"],),
            ).fetchone()
            if row and _valid_face_crop_rel(row[0]):
                payload = dict(payload, crop_rel_path=_valid_face_crop_rel(row[0]))
    elif operation == "face.set_background" and not payload.get("is_background"):
        if not payload.get("crop_rel_path"):
            row = conn.execute(
                "SELECT crop_rel_path FROM faces WHERE id=? AND is_background=0 AND crop_rel_path!=''",
                (op["entity_id"],),
            ).fetchone()
            if row and _valid_face_crop_rel(row[0]):
                payload = dict(payload, crop_rel_path=_valid_face_crop_rel(row[0]))
    elif operation == "face.batch_action" and payload.get("action") == "confirm":
        items = payload.get("items") or []
        need_fids = [str(it["face_id"]) for it in items if it.get("face_id") and not it.get("crop_rel_path")]
        if need_fids:
            crops: dict[str, str] = {}
            for start in range(0, len(need_fids), 500):
                chunk = need_fids[start : start + 500]
                ph = ",".join("?" for _ in chunk)
                for r in conn.execute(
                    f"SELECT id, crop_rel_path FROM faces WHERE id IN ({ph}) AND is_background=0 AND crop_rel_path!=''",
                    tuple(chunk),
                ):
                    valid = _valid_face_crop_rel(r[1])
                    if valid:
                        crops[str(r[0])] = valid
            if crops:
                new_items = [
                    dict(it, crop_rel_path=crops[str(it["face_id"])])
                    if it.get("face_id") and not it.get("crop_rel_path") and str(it["face_id"]) in crops
                    else it
                    for it in items
                ]
                payload = dict(payload, items=new_items)
    return payload


def _pending_ops(db, conn, *, scope_only: bool | None = None):
    if scope_only is True:
        sql = "SELECT * FROM sync_ops WHERE status='pending' AND operation='folder.scope' ORDER BY local_seq"
    elif scope_only is False:
        sql = "SELECT * FROM sync_ops WHERE status='pending' AND operation!='folder.scope' ORDER BY local_seq"
    else:
        sql = "SELECT * FROM sync_ops WHERE status='pending' ORDER BY local_seq"
    for row in conn.execute(sql):
        op = dict(row)
        aliases = {}
        for kind, eid, field, value in _op_targets(op):
            fid = value if field == "manual_cover_face_id" else eid if kind == "face" else None
            if fid:
                matches = db.fetchall("SELECT alias_face_id FROM face_id_aliases WHERE canonical_face_id=?", (fid,))
                if matches:
                    aliases[fid] = [r["alias_face_id"] for r in matches]
        payload = _enrich_face_crop_payload(conn, op, json.loads(op["payload_json"] or "{}"))
        if op["operation"] == "person.restore":
            extra_fids = [
                str(fid)
                for fid in [
                    *(payload.get("face_ids") or []),
                    payload.get("cover_face_id"),
                    payload.get("manual_cover_face_id"),
                ]
                if fid
            ]
            for fid in dict.fromkeys(extra_fids):
                if fid not in aliases:
                    matches = db.fetchall("SELECT alias_face_id FROM face_id_aliases WHERE canonical_face_id=?", (fid,))
                    if matches:
                        aliases[fid] = [r["alias_face_id"] for r in matches]
        yield {
            "face_aliases": aliases,
            "op_id": op["op_id"],
            "device_id": op["device_id"],
            "entity_type": op["entity_type"],
            "entity_id": op["entity_id"],
            "operation": op["operation"],
            "before": json.loads(op["before_json"] or "{}"),
            "payload": payload,
            "created_at": op["created_at"],
        }


def _check_staged_files(v3, revision, added_shards):
    """Recheck new objects under the commit lock, which is also held by orphan cleanup."""
    paths = []
    if revision["ops_file"]:
        paths.append(v3 / "operations" / revision["ops_file"])
    if revision["snapshot"]:
        paths.append(v3 / "snapshots" / revision["snapshot"]["file"])
    for pack in revision["added_packs"]:
        paths.extend(v3 / "packs" / (pack + ext) for ext in (".npcp", ".idx.json"))
    paths.extend(v3 / "embeddings" / s["model_fp"] / s["shard"] for s in added_shards)
    for path in paths:
        _sync_check_cancel()
        if not path.is_file() or not path.stat().st_size:
            raise ValueError(f"NAS 待提交文件缺失，已停止提交，请重试：{path.name}")


def _dedup_embedding_shards(shards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[str, str]] = set()
    out: list[dict[str, Any]] = []
    for sh in shards:
        k = (str(sh.get("model_fp") or ""), str(sh.get("shard") or ""))
        if k not in seen:
            seen.add(k)
            out.append(sh)
    return out


def _sync_attempt(db, settings, mf, checkpoint, logs, packs, stage, discard, sync_emb, min_free_bytes,
                  *, pull_only=False, recover=False):
    v3 = _v3_root(settings)
    packs_dir, revs_dir, ops_dir = v3 / "packs", v3 / "revisions", v3 / "operations"
    store = MediaStore(db, settings.index_share)
    local_rev = db.sync_base_revision()
    pulled_ops_total = auto_merged_total = downloaded_media = imported_embeddings = 0
    bootstrapped = False
    scope_changed = False

    # ---------------- CASE 1: Initial v3 Bootstrap from local library ----------------
    if mf is None:
        if pull_only:
            raise ValueError("查阅端不能初始化 NAS 索引")
        photo_count = int((db.fetchone("SELECT COUNT(*) AS c FROM visible_photos") or {"c": 0})["c"])
        person_count = int((db.fetchone("SELECT COUNT(*) AS c FROM persons") or {"c": 0})["c"])
        if photo_count == 0 and person_count == 0:
            return {
                "status": "empty",
                "revision": 0,
                "pulled_ops": 0,
                "pushed_ops": 0,
                "auto_merged": 0,
                "conflicts": [],
                "message": "本机与 NAS 均尚无照片，请先导入文件夹后再同步",
            }
        # Build immutable media packs + full snapshot + optional embeddings shards OUTSIDE db.transaction()!
        est_count, est_bytes = _estimate_push_media(db)
        _sync_update(
            phase="media",
            direction="push",
            current=0,
            total=est_count,
            bytes_done=0,
            bytes_total=est_bytes,
            cancellable=True,
            message="正在打包上传缩略图分片包…",
        )
        uploaded = 0
        uploaded_media_pairs: list[tuple[str, str]] = []

        def _pack_initial_media(rconn) -> list[str]:
            def _tracked_media():
                nonlocal uploaded
                for key, data, sha in _initial_media(rconn, store):
                    uploaded += 1
                    uploaded_media_pairs.append((key, sha))
                    _sync_check_cancel()
                    _sync_add_bytes(len(data), step=1)
                    yield key, data, sha

            pack_ids, _ = write_media_packs(packs_dir, _tracked_media(), collect_index=False)
            return pack_ids

        new_pack_ids = db.read_query(_pack_initial_media)
        snap_capture: dict[str, Any] = {}
        snap_name, snap_sha, snap_bytes, snap_counts = _write_snapshot(db, v3, capture=snap_capture)
        emb_shards, exported_emb_records = _export_missing_embeddings(db, v3, []) if sync_emb else ([], [])
        commit_id = uuid.uuid4().hex[:16]
        catalog_id = settings.catalog_id or f"cat_{uuid.uuid4().hex[:12]}"
        rev_num = 1
        rev_file = f"{rev_num:06d}-{commit_id}.json"
        pub_at = now_iso()
        rev_doc = {
            "protocol": 3,
            "catalog_id": catalog_id,
            "revision": rev_num,
            "commit_id": commit_id,
            "parent_commit": "",
            "device_id": settings.device_id,
            "device_name": settings.device_name,
            "published_at": pub_at,
            "snapshot": {"file": snap_name, "sha256": snap_sha, "bytes": snap_bytes, "counts": snap_counts},
            "ops_file": None,
            "ops_sha256": "",
            "ops_count": 0,
            "all_packs": new_pack_ids,
            "added_packs": new_pack_ids,
            "embedding_shards": emb_shards,
            "photos": snap_counts["photos"],
            "persons": snap_counts["persons"],
            "faces": snap_counts["faces"],
        }
        new_manifest = {
            "protocol": 3,
            "catalog_id": catalog_id,
            "revision": rev_num,
            "commit_id": commit_id,
            "parent_commit": "",
            "revision_file": rev_file,
            "checkpoint_revision": rev_num,
            "checkpoint_file": rev_file,
            "all_packs": new_pack_ids,
            "embedding_shards": emb_shards,
            "device_id": settings.device_id,
            "device_name": settings.device_name,
            "published_at": pub_at,
            "photos": snap_counts["photos"],
            "persons": snap_counts["persons"],
            "faces": snap_counts["faces"],
            "history": [{"revision": rev_num, "commit_id": commit_id, "file": rev_file, "published_at": pub_at, "device_name": settings.device_name}],
        }
        with smb_commit_lock(v3 / V3_LOCK, check_cancel=_sync_check_cancel):
            if _read_v3_manifest(v3) is not None:
                _sync_update(phase="pull", direction="pull", cancellable=True, message="检测到其他电脑已初始化，转为合并同步…")
                raise _RetrySync
            _check_staged_files(v3, rev_doc, emb_shards)
            _sync_commit_phase("正在原子提交初始同步版本 R1…")
            _atomic_json(revs_dir / rev_file, rev_doc)
            _atomic_json(v3 / V3_MANIFEST, new_manifest)
        # Short final local commit after manifest swap
        with db.transaction() as conn:
            pending_op_ids = snap_capture.get("pending_op_ids") or []
            for start in range(0, len(pending_op_ids), 500):
                chunk = pending_op_ids[start : start + 500]
                ph = ",".join("?" for _ in chunk)
                conn.execute(
                    f"UPDATE sync_ops SET status='committed' WHERE status='pending' AND op_id IN ({ph})",
                    tuple(chunk),
                )
            photo_sigs = snap_capture.get("photo_sigs") or []
            if photo_sigs:
                conn.executemany("INSERT OR REPLACE INTO sync_pushed_photos VALUES (?,?)", photo_sigs)
            _record_pushed_media_in(conn, db, uploaded_media_pairs, new_pack_ids)
            _record_pushed_embeddings_in(conn, db, exported_emb_records, emb_shards)
            db.set_state_in(conn, "sync_v3_revision", str(rev_num))
            db.set_state_in(conn, "sync_v3_commit_id", commit_id)
            db.set_state_in(conn, "sync_v3_catalog_id", catalog_id)
        db.checkpoint_passive()
        return {
            "status": "synced",
            "bootstrapped_remote": True,
            "revision": rev_num,
            "commit_id": commit_id,
            "pulled_ops": 0,
            "pushed_ops": 0,
            "uploaded_media": uploaded,
            "uploaded_packs": len(new_pack_ids),
            "uploaded_embeddings": sum(s["count"] for s in emb_shards),
            "auto_merged": 0,
            "conflicts": [],
            "photos": snap_counts["photos"],
            "persons": snap_counts["persons"],
            "published_at": pub_at,
            "source_scope_changed": False,
        }

    # ---------------- CASE 2: Pull / Recovery / Local Bootstrap (dedicated pull transaction, zero SMB I/O) ----------------
    remote_rev = int(mf["revision"])
    history = list(mf.get("history") or [])
    saved_pending_packs = _read_state_json_list(db, "sync_v3_pending_packs")
    need_pull_tx = recover or pull_only or (local_rev == 0) or (remote_rev > local_rev)
    backup: Path | None = None
    merge_res: dict[str, Any] | None = None
    pull_had_changes = False

    if need_pull_tx:
        with db.transaction() as conn:
            if recover or pull_only:
                # Recheck under BEGIN IMMEDIATE, after network I/O. Never discard a
                # local edit or treat the abandoned branch as a fresh outbound delta.
                legacy = not db.sync_base_revision_in(conn) and (
                    db.get_state("synced_sha", "") or conn.execute("SELECT 1 FROM catalog_media LIMIT 1").fetchone()
                )
                pending_cnt = int(conn.execute("SELECT COUNT(*) FROM sync_ops WHERE status='pending'").fetchone()[0])
                conflict_cnt = int(conn.execute("SELECT COUNT(*) FROM sync_conflicts WHERE status='open'").fetchone()[0])
                if (pending_cnt or conflict_cnt
                        or (not legacy and conn.execute(_UNPUSHED_SQL + " LIMIT 1").fetchone())):
                    raise ValueError("本机有未同步的操作或照片，与 NAS 版本冲突。已保留本机数据并暂停恢复，请先备份并处理本机修改")
                if recover and not pull_only:
                    backup = backup_local(db, conn, lambda n: check_disk_space(stage, n, min_free_bytes),
                                          _sync_update, _sync_check_cancel)
                if recover or (pull_only and legacy):
                    reset_branch(conn, _sync_check_cancel)
                    conn.execute("DELETE FROM sync_pushed_media")
                    conn.execute("DELETE FROM sync_remote_emb_index")
                    conn.execute(
                        "DELETE FROM nas_state WHERE key IN ('sync_v3_indexed_packs','sync_v3_seen_emb_shards','sync_v3_indexed_emb_shards','sync_v3_pending_packs')"
                    )
                    saved_pending_packs = []

            local_rev = db.sync_base_revision_in(conn)
            # Merge missing rows on first connection, preserving local annotations
            if local_rev == 0:
                snap_info = checkpoint.get("snapshot")
                if not snap_info:
                    raise ValueError("NAS 缺少初始快照，已停止同步")
                snap_meta_out: dict[str, Any] = {}
                counts = _apply_snapshot_bootstrap(
                    db, stage, snap_info["file"], snap_info["sha256"],
                    min_free_bytes=min_free_bytes, meta_out=snap_meta_out,
                )
                if any(counts.get(t) != n for t, n in (snap_info.get("counts") or {}).items()):
                    raise ValueError("NAS 快照行数校验失败")
                if snap_meta_out.get("scope_changed"):
                    scope_changed = True
                local_rev = int(checkpoint["revision"])
                bootstrapped = True
                pull_had_changes = True
            if remote_rev > local_rev:
                _sync_update(phase="merge", direction="pull", current=0, bytes_done=0, bytes_total=0,
                             total=sum(item[3] or 0 for item in logs), message="正在合并增量标注…")
                with closing(_read_logs(logs)) as ops:
                    merge_res = merge_and_apply_remote_ops(
                        db, ops, commit_id=str(mf["commit_id"]), revision=remote_rev, discard=discard,
                        index_path=stage / "pending.db", check_cancel=_sync_check_cancel)
                _sync_check_cancel()
                pulled_ops_total += merge_res["applied_remote_ops"]
                auto_merged_total += merge_res["auto_merged"]
                scope_changed = scope_changed or bool(merge_res.get("scope_changed"))
                pull_had_changes = True
                if (pull_only or recover) and merge_res["conflicts"]:
                    raise ValueError("NAS 版本存在标注冲突，已保留本机索引")
            if recover and backup:
                _sync_update(phase="restore", direction="local", message="正在恢复本机人脸特征…")
                restore_local_analysis(conn, backup, _sync_check_cancel)
            if pull_had_changes:
                db.set_state_in(conn, "sync_v3_revision", str(remote_rev))
                db.set_state_in(conn, "sync_v3_commit_id", str(mf["commit_id"]))
                db.set_state_in(conn, "sync_v3_catalog_id", str(mf.get("catalog_id") or ""))
                if packs:
                    merged_pending = list(dict.fromkeys([*saved_pending_packs, *packs]))
                    db.set_state_in(conn, "sync_v3_pending_packs", json.dumps(merged_pending))
        db.checkpoint_passive()

    # Pull media packs OUTSIDE db.transaction() (writing local cache files is idempotent and needs no SQLite write lock)
    effective_packs = list(dict.fromkeys([*saved_pending_packs, *packs]))
    if effective_packs:
        downloaded_media += _pull_media(db, store, packs_dir, effective_packs, min_free_bytes, bootstrapped, stage=stage)
        with db.transaction() as conn:
            conn.execute("DELETE FROM nas_state WHERE key='sync_v3_pending_packs'")

    if merge_res and merge_res["conflicts"]:
        _sync_commit_phase("正在保存同步冲突…")
        return {
            "status": "conflicts",
            "bootstrapped_local": bootstrapped,
            "revision": remote_rev,
            "pulled_ops": pulled_ops_total,
            "pushed_ops": 0,
            "auto_merged": auto_merged_total,
            "downloaded_media": downloaded_media,
            "conflicts": list_conflicts(db, only_open=True),
            "message": f"检测到 {len(merge_res['conflicts'])} 项并发冲突，请先确认保留方案",
            "source_scope_changed": scope_changed,
        }

    if pull_only or recover:
        if pull_only and not recover and _read_v3_manifest(v3) != mf:
            raise _RetrySync
        _sync_commit_phase("正在保存本机索引…")
        p_cnt = int((db.fetchone("SELECT COUNT(*) AS c FROM visible_photos") or {"c": 0})["c"])
        pe_cnt = int((db.fetchone("SELECT COUNT(*) AS c FROM persons") or {"c": 0})["c"])
        f_cnt = int((db.fetchone("SELECT COUNT(*) AS c FROM visible_faces") or {"c": 0})["c"])
        res = {
            "status": "synced",
            "version": 3,
            "unchanged": not pull_had_changes and downloaded_media == 0,
            "bootstrapped_local": bootstrapped,
            "revision": remote_rev,
            "commit_id": mf["commit_id"],
            "pulled_ops": pulled_ops_total,
            "pushed_ops": 0,
            "auto_merged": auto_merged_total,
            "downloaded_media": downloaded_media,
            "uploaded_embeddings": 0,
            "conflicts": [],
            "photos": p_cnt,
            "persons": pe_cnt,
            "faces": f_cnt,
            "published_at": mf.get("published_at", ""),
            "source_scope_changed": scope_changed,
        }
        if recover:
            res.update(
                recovered=True,
                backup_path=str(backup or ""),
                message=f"已按 NAS 历史恢复到 R{mf['revision']}" + (f"，本机备份保存在 {backup}" if backup else ""),
            )
        return res

    # ---------------- CASE 3: Outbound Delta Push (ALL SMB I/O & lock OUTSIDE db.transaction()!) ----------------
    # Import compatible optional embeddings shards for any faces missing vectors locally
    if sync_emb and mf.get("embedding_shards"):
        imported_embeddings += _import_embeddings_shards(
            db, v3, list(mf["embedding_shards"]), min_free_bytes=min_free_bytes
        )
    # Prepare the log on local disk using a read-only WAL snapshot (zero write lock!)
    log = stage / "out.jsonl.gz"
    meta_db = stage / "pushed_meta.db"
    photo_count, op_count, has_media_ops = _prepare_delta(db, settings.device_id, log, meta_db)
    existing_emb_shards = list(mf.get("embedding_shards") or [])
    added_emb_shards, exported_emb_records = _export_missing_embeddings(db, v3, existing_emb_shards) if sync_emb else ([], [])
    if not op_count and not added_emb_shards:
        _sync_commit_phase("正在提交本机同步结果…")
        p_cnt = int((db.fetchone("SELECT COUNT(*) AS c FROM visible_photos") or {"c": 0})["c"])
        pe_cnt = int((db.fetchone("SELECT COUNT(*) AS c FROM persons") or {"c": 0})["c"])
        return {
            "status": "synced",
            "unchanged": not bootstrapped and pulled_ops_total == 0 and downloaded_media == 0 and imported_embeddings == 0,
            "bootstrapped_local": bootstrapped,
            "revision": remote_rev,
            "commit_id": str(mf["commit_id"]),
            "pulled_ops": pulled_ops_total,
            "pushed_ops": 0,
            "auto_merged": auto_merged_total,
            "downloaded_media": downloaded_media,
            "imported_embeddings": imported_embeddings,
            "uploaded_embeddings": 0,
            "conflicts": [],
            "photos": p_cnt,
            "persons": pe_cnt,
            "published_at": str(mf.get("published_at") or now_iso()),
            "source_scope_changed": scope_changed,
        }

    ops_file: str | None = None
    ops_sha = ""
    if op_count > 0:
        with log.open("rb") as stream:
            ops_sha = hashlib.file_digest(stream, "sha256").hexdigest()
        ops_file = f"{ops_sha[:16]}.jsonl.gz"
        _sync_update(phase="upload_log", direction="push", bytes_done=0, bytes_total=log.stat().st_size,
                     current=0, total=1, cancellable=True, message="正在上传增量日志…")
        _atomic_file(ops_dir / ops_file, log)
        _sync_check_cancel()

    added_packs: list[str] = []
    uploaded = 0
    uploaded_media_pairs: list[tuple[str, str]] = []
    if has_media_ops:
        added_packs, uploaded, uploaded_media_pairs = _push_media(db, store, packs_dir, mf, stage, log)
    next_rev = remote_rev + 1
    # Write periodic checkpoint snapshot every 25 revisions or on large scan batches
    need_checkpoint = (next_rev % 25 == 0) or (photo_count >= 500)
    snap_meta = None
    if need_checkpoint:
        sname, ssha, sbytes, scounts = _write_snapshot(db, v3)
        snap_meta = {"file": sname, "sha256": ssha, "bytes": sbytes, "counts": scounts}
    commit_id = uuid.uuid4().hex[:16]
    rev_file = f"{next_rev:06d}-{commit_id}.json"
    all_packs = list(dict.fromkeys([*(mf.get("all_packs") or []), *added_packs]))
    all_emb_shards = _dedup_embedding_shards([*existing_emb_shards, *added_emb_shards])
    p_cnt = int((db.fetchone("SELECT COUNT(*) AS c FROM visible_photos") or {"c": 0})["c"])
    pe_cnt = int((db.fetchone("SELECT COUNT(*) AS c FROM persons") or {"c": 0})["c"])
    f_cnt = int((db.fetchone("SELECT COUNT(*) AS c FROM visible_faces") or {"c": 0})["c"])
    pub_at = now_iso()
    rev_doc = {
        "protocol": 3,
        "catalog_id": mf.get("catalog_id", ""),
        "revision": next_rev,
        "commit_id": commit_id,
        "parent_commit": mf["commit_id"],
        "device_id": settings.device_id,
        "device_name": settings.device_name,
        "published_at": pub_at,
        "snapshot": snap_meta,
        "ops_file": ops_file,
        "ops_sha256": ops_sha,
        "ops_count": op_count,
        "all_packs": all_packs,
        "added_packs": added_packs,
        "embedding_shards": all_emb_shards,
        "photos": p_cnt,
        "persons": pe_cnt,
        "faces": f_cnt,
    }
    new_history = [*history, {"revision": next_rev, "commit_id": commit_id, "file": rev_file, "published_at": pub_at, "device_name": settings.device_name}]
    new_manifest = {
        **mf,
        "revision": next_rev,
        "commit_id": commit_id,
        "parent_commit": mf["commit_id"],
        "revision_file": rev_file,
        "checkpoint_revision": next_rev if snap_meta else mf.get("checkpoint_revision", 1),
        "checkpoint_file": rev_file if snap_meta else mf.get("checkpoint_file", rev_file),
        "all_packs": all_packs,
        "embedding_shards": all_emb_shards,
        "device_id": settings.device_id,
        "device_name": settings.device_name,
        "published_at": pub_at,
        "photos": p_cnt,
        "persons": pe_cnt,
        "faces": f_cnt,
        "history": new_history,
    }
    with smb_commit_lock(v3 / V3_LOCK, check_cancel=_sync_check_cancel):
        current = _read_v3_manifest(v3)
        if current is None or int(current["revision"]) != remote_rev or current["commit_id"] != mf["commit_id"]:
            # Another workstation committed while we were preparing -> release lock and Pull-Merge again!
            _sync_update(phase="pull", direction="pull", cancellable=True, message="检测到并发提交，正在重新拉取合并…")
            raise _RetrySync
        _check_staged_files(v3, rev_doc, added_emb_shards)
        _sync_commit_phase(f"正在原子提交同步版本 R{next_rev}…")
        _atomic_json(revs_dir / rev_file, rev_doc)
        _atomic_json(v3 / V3_MANIFEST, new_manifest)
    # Short millisecond post-commit DB update: mark ONLY exact pushed ops & pushed photo sigs!
    with closing(sqlite3.connect(meta_db)) as meta, db.transaction() as conn:
        op_cur = meta.execute("SELECT op_id FROM pushed_ops")
        while batch := op_cur.fetchmany(500):
            ids = [r[0] for r in batch]
            conn.executemany(
                "INSERT OR IGNORE INTO sync_applied(op_id,commit_id,revision,applied_at) VALUES (?,?,?,?)",
                [(oid, commit_id, next_rev, pub_at) for oid in ids],
            )
            ph = ",".join("?" for _ in ids)
            conn.execute(
                f"UPDATE sync_ops SET status='committed' WHERE status='pending' AND op_id IN ({ph})",
                tuple(ids),
            )
        sig_cur = meta.execute("SELECT photo_id, sig FROM pushed_photos")
        while batch := sig_cur.fetchmany(2000):
            conn.executemany("INSERT OR REPLACE INTO sync_pushed_photos VALUES (?,?)", batch)
        _record_pushed_media_in(conn, db, uploaded_media_pairs, added_packs)
        _record_pushed_embeddings_in(conn, db, exported_emb_records, added_emb_shards)
        db.set_state_in(conn, "sync_v3_revision", str(next_rev))
        db.set_state_in(conn, "sync_v3_commit_id", commit_id)
    db.checkpoint_passive()
    return {
        "status": "synced",
        "bootstrapped_local": bootstrapped,
        "revision": next_rev,
        "commit_id": commit_id,
        "pulled_ops": pulled_ops_total,
        "pushed_ops": op_count,
        "auto_merged": auto_merged_total,
        "downloaded_media": downloaded_media,
        "uploaded_media": uploaded,
        "uploaded_packs": len(added_packs),
        "imported_embeddings": imported_embeddings,
        "uploaded_embeddings": sum(s["count"] for s in added_emb_shards),
        "conflicts": [],
        "photos": p_cnt,
        "persons": pe_cnt,
        "published_at": pub_at,
        "source_scope_changed": scope_changed,
    }


def list_revisions(settings: AppSettings) -> list[dict[str, Any]]:
    v3 = _v3_root(settings)
    mf = _read_v3_manifest(v3)
    if not mf:
        return []
    return list(reversed(mf.get("history") or []))


def rollback_revision(db: Database, settings: AppSettings, target_revision: int) -> dict[str, Any]:
    """Atomically switch `v3/manifest.json` back to a retained immutable prior revision."""
    if settings.is_readonly:
        raise ValueError("当前处于强制只读模式")
    v3 = _v3_root(settings)
    with smb_commit_lock(v3 / V3_LOCK):
        mf = _read_v3_manifest(v3)
        if not mf:
            raise ValueError("NAS 尚无 v3 历史版本")
        history = list(mf.get("history") or [])
        match = next((h for h in history if int(h["revision"]) == int(target_revision)), None)
        if not match:
            raise ValueError(f"未找到版本 R{target_revision}")
        rdoc = _read_revision(v3, match["file"])
        kept_history = [h for h in history if int(h["revision"]) <= int(target_revision)]
        # Locate latest checkpoint <= target_revision
        ckpt_rev = int(mf.get("checkpoint_revision") or 1)
        ckpt_file = str(mf.get("checkpoint_file") or match["file"])
        for h in reversed(kept_history):
            hd = _read_revision(v3, h["file"])
            if hd.get("snapshot"):
                ckpt_rev = int(hd["revision"])
                ckpt_file = h["file"]
                break
        rolled = {
            **mf,
            "revision": int(rdoc["revision"]),
            "commit_id": str(rdoc["commit_id"]),
            "parent_commit": str(rdoc.get("parent_commit") or ""),
            "revision_file": match["file"],
            "checkpoint_revision": ckpt_rev,
            "checkpoint_file": ckpt_file,
            "all_packs": list(rdoc.get("all_packs") or []),
            "embedding_shards": list(rdoc.get("embedding_shards") or []),
            "device_id": settings.device_id,
            "device_name": settings.device_name,
            "published_at": now_iso(),
            "photos": int(rdoc.get("photos") or 0),
            "persons": int(rdoc.get("persons") or 0),
            "faces": int(rdoc.get("faces") or 0),
            "history": kept_history,
        }
        _atomic_json(v3 / V3_MANIFEST, rolled)
    _invalidate_pack_manifest(settings.index_share, db.library_dir)
    return {"rolled_back_to": int(target_revision), "commit_id": rolled["commit_id"]}


def purge_remote_embeddings(db: Database, settings: AppSettings) -> dict[str, Any]:
    """Delete historical float16 embedding shards on NAS and publish an immutable revision clearing them."""
    if settings.is_readonly:
        raise ValueError("当前处于强制只读模式")
    v3 = _v3_root(settings)
    emb_root = v3 / "embeddings"
    removed_files = 0
    freed_bytes = 0
    new_rev = 0
    commit_id = ""
    pre_local_rev = db.sync_base_revision()
    pre_local_cid = db.get_state("sync_v3_commit_id", "")
    was_at_head = False
    with smb_commit_lock(v3 / V3_LOCK):
        mf = _read_v3_manifest(v3)
        if emb_root.is_dir():
            for path in sorted(emb_root.rglob("*.npce.gz")):
                try:
                    freed_bytes += path.stat().st_size
                    path.unlink(missing_ok=True)
                    removed_files += 1
                except OSError:
                    continue
            for sub in sorted(emb_root.rglob("*"), reverse=True):
                if sub.is_dir():
                    try:
                        sub.rmdir()
                    except OSError:
                        pass
        if mf is not None and mf.get("embedding_shards"):
            was_at_head = (
                pre_local_rev > 0
                and pre_local_rev == int(mf["revision"])
                and pre_local_cid == str(mf.get("commit_id") or "")
            )
            next_rev = int(mf["revision"]) + 1
            commit_id = uuid.uuid4().hex[:16]
            rev_file = f"{next_rev:06d}-{commit_id}.json"
            pub_at = now_iso()
            history = list(mf.get("history") or [])
            history.append({
                "revision": next_rev,
                "commit_id": commit_id,
                "file": rev_file,
                "published_at": pub_at,
                "device_name": settings.device_name,
            })
            rev_doc = {
                "protocol": 3,
                "catalog_id": mf.get("catalog_id", ""),
                "revision": next_rev,
                "commit_id": commit_id,
                "parent_commit": mf["commit_id"],
                "device_id": settings.device_id,
                "device_name": settings.device_name,
                "published_at": pub_at,
                "snapshot": None,
                "ops_file": None,
                "ops_sha256": "",
                "ops_count": 0,
                "all_packs": list(mf.get("all_packs") or []),
                "added_packs": [],
                "embedding_shards": [],
                "photos": int(mf.get("photos") or 0),
                "persons": int(mf.get("persons") or 0),
                "faces": int(mf.get("faces") or 0),
            }
            new_manifest = {
                **mf,
                "revision": next_rev,
                "commit_id": commit_id,
                "parent_commit": mf["commit_id"],
                "revision_file": rev_file,
                "embedding_shards": [],
                "device_id": settings.device_id,
                "device_name": settings.device_name,
                "published_at": pub_at,
                "history": history,
            }
            _atomic_json(v3 / "revisions" / rev_file, rev_doc)
            _atomic_json(v3 / V3_MANIFEST, new_manifest)
            new_rev = next_rev
    with db.transaction() as conn:
        conn.execute("DELETE FROM sync_pushed_embeddings")
        conn.execute("DELETE FROM sync_remote_emb_index")
        conn.execute("DELETE FROM nas_state WHERE key IN ('sync_v3_seen_emb_shards','sync_v3_indexed_emb_shards')")
        if new_rev and was_at_head:
            cur_rev = db.sync_base_revision_in(conn)
            cur_cid_row = conn.execute("SELECT value FROM nas_state WHERE key='sync_v3_commit_id'").fetchone()
            cur_cid = str(cur_cid_row[0]) if cur_cid_row else ""
            if cur_rev == pre_local_rev and cur_cid == pre_local_cid:
                db.set_state_in(conn, "sync_v3_revision", str(new_rev))
                db.set_state_in(conn, "sync_v3_commit_id", commit_id)
    return {"removed_shards": removed_files, "freed_bytes": freed_bytes, "revision": new_rev}
