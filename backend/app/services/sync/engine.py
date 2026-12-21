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
import io
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Iterable

from ...config import AppSettings
from ...database import Database, compute_rel_dir, now_iso
from .. import catalog as legacy_catalog
from ..media_store import MediaStore
from .locking import smb_commit_lock
from .merge import (_op_targets, _SIG_SQL, _import_faces, _record_pushed_photo_sigs, _resolve_face_alias,
                    _resolve_merged_person, list_conflicts, merge_and_apply_remote_ops)
from .packs import (
    iter_unpack_keys_from_packs,
    load_pack_index,
    model_fingerprint,
    read_embeddings_shard,
    read_embeddings_shard_ids,
    unpack_keys_from_packs,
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
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.close()
            os.replace(pending, dest)
        finally:
            tmp.close()
            pending.unlink(missing_ok=True)

_SNAP_TABLES = ("persons", "photos", "faces", "face_feedback", "person_merges", "tombstones")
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
            os.replace(pending, path)
        finally:
            tmp.close()
            pending.unlink(missing_ok=True)
    return raw


def _atomic_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".npc-", suffix=".tmp", delete=False) as tmp:
        pending = Path(tmp.name)
        try:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.close()
            os.replace(pending, path)
        finally:
            tmp.close()
            pending.unlink(missing_ok=True)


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


def _estimate_push_media(db: Database, photo_ops: list[dict[str, Any]] | None = None) -> tuple[int, int]:
    """Quickly estimate media item count and total bytes before packing so sync progress has real totals."""
    if photo_ops is None:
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

    est_count = 0
    est_bytes = 0
    lib_dir = db.library_dir
    for op in photo_ops:
        payload = op["payload"]
        photo = payload["photo"]
        if photo.get("archived"):
            continue
        rels = [photo.get("thumb_rel_path") or f"cache/thumbs/{op['entity_id'][:16]}.webp"]
        for face in payload.get("faces") or []:
            if not face.get("is_background") and face.get("crop_rel_path"):
                rels.append(face["crop_rel_path"])
        for rel in rels:
            if not rel:
                continue
            try:
                st = (lib_dir / rel).stat(follow_symlinks=False)
                if st.st_size > 0:
                    est_count += 1
                    est_bytes += int(st.st_size)
            except OSError:
                continue
    return est_count, est_bytes


def _collect_local_media_for_keys(
    db: Database,
    store: MediaStore,
    existing_pack_index: dict[str, dict[str, Any]],
    photo_ops: list[dict[str, Any]] | None = None,
) -> Iterable[tuple[str, bytes, str]]:
    """Stream payloads to the pack writer, limiting delta reads to changed photos."""
    def candidates():
        if photo_ops is None:
            for row in db.fetchall("SELECT id, thumb_rel_path FROM visible_photos ORDER BY id"):
                yield "thumb-" + row["id"], row["thumb_rel_path"]
            for row in db.fetchall("SELECT id, crop_rel_path FROM visible_faces WHERE is_background=0 AND crop_rel_path != '' ORDER BY id"):
                yield "face-" + row["id"], row["crop_rel_path"]
        else:
            for op in photo_ops:
                payload = op["payload"]
                if payload["photo"]["archived"]:
                    continue
                yield "thumb-" + op["entity_id"], payload["photo"]["thumb_rel_path"]
                for face in payload["faces"]:
                    if not face["is_background"] and face["crop_rel_path"]:
                        yield "face-" + face["id"], face["crop_rel_path"]

    for key, rel in candidates():
        data = store.read_local_bytes_for_publish(key, rel or "")
        if data:
            sha = hashlib.sha256(data).hexdigest()
            if existing_pack_index.get(key, {}).get("sha256") != sha:
                yield key, data, sha


def _write_snapshot(db: Database, v3: Path) -> tuple[str, str, int, dict[str, int]]:
    """Stream immutable full v3 checkpoint snapshot (`v3/snapshots/<sha>.jsonl.gz`) in 2,000-row chunks (<20 MiB RAM)."""
    snaps_dir = v3 / "snapshots"
    snaps_dir.mkdir(parents=True, exist_ok=True)
    counts: dict[str, int] = {}
    _sync_update(phase="snapshot", direction="push", message="正在流式生成同步快照…")
    with tempfile.NamedTemporaryFile(dir=db.library_dir, prefix=".v3snap-", delete=False) as tf:
        tmp_path = Path(tf.name)
    try:
        def _stream(conn) -> None:
            with gzip.GzipFile(tmp_path, "wb", compresslevel=5, mtime=0) as gz:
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
                            rec = {"t": table, "d": {c: row[i] for i, c in enumerate(cols)}}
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
        names = {r["name"]: r["id"] for r in conn.execute("SELECT id,name FROM persons")}
        deleted = {r[0] for r in conn.execute("SELECT entity_id FROM tombstones WHERE entity_type='photo'")}
        existing_face_photos = {r[0] for r in conn.execute("SELECT DISTINCT photo_id FROM faces")}
        merge_map = {r[0]: r[1] for r in conn.execute("SELECT source_person_id, target_person_id FROM person_merges")}
        alias_map = {r[0]: r[1] for r in conn.execute("SELECT alias_face_id, canonical_face_id FROM face_id_aliases")}
        affected: set[str] = set()
        buf_table: str | None = None
        buf_rows: list[dict[str, Any]] = []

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
            nonlocal buf_rows
            if not buf_table or not buf_rows:
                buf_rows = []
                return
            t = buf_table
            rows = buf_rows
            buf_rows = []
            if t == "persons":
                cols = _SNAP_COLS["persons"]
                for person in rows:
                    name, pid = person["name"], person["id"]
                    if name in names and names[name] != pid:
                        person["name"] = f"{name} (NAS {pid})"
                    names[person["name"]] = pid
                    if person.get("cover_face_id") or person.get("manual_cover_face_id"):
                        person_covers.append((pid, person.get("cover_face_id"), person.get("manual_cover_face_id")))
                ph = ",".join("?" for _ in cols)
                conn.executemany(
                    f"INSERT OR IGNORE INTO persons ({','.join(cols)}) VALUES ({ph})",
                    [[r.get(c) for c in cols] for r in rows],
                )
            elif t == "photos":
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
                        pid = resolve_pid(r.get("person_id"))
                        spid = resolve_pid(r.get("suggested_person_id"))
                        fast_vals.append(
                            tuple(
                                pid if c == "person_id" else (spid if c == "suggested_person_id" else r.get(c))
                                for c in fcols
                            )
                        )
                        if pid:
                            affected.add(pid)
                            if r.get("assignment_source") == "manual":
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
                        _import_faces(conn, db, merge_rows, [], affected)
                        for r in conn.execute("SELECT alias_face_id, canonical_face_id FROM face_id_aliases"):
                            alias_map[r[0]] = r[1]
            elif t == "face_feedback":
                parsed: dict[tuple[str, str], str] = {}
                for fb in rows:
                    raw_fid = fb.get("face_id")
                    fid = alias_map.get(raw_fid, raw_fid) if raw_fid else None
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
                        if r.get("source_person_id") and r.get("target_person_id"):
                            merge_map[r["source_person_id"]] = r["target_person_id"]

        with gzip.GzipFile(snap_path, "rb") as gz:
            for line in gz:
                if not line:
                    continue
                _sync_check_cancel()
                rec = json.loads(line.decode("utf-8"))
                t = rec.get("t")
                d = rec.get("d")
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


def _export_missing_embeddings(
    db: Database,
    v3: Path,
    existing_shards: list[dict[str, Any]],
    *,
    backend_name: str = "insightface_buffalo_l",
) -> list[dict[str, Any]]:
    """Incrementally export ONLY foreground embeddings not yet recorded in `sync_pushed_embeddings`."""
    emb_root = v3 / "embeddings"
    # Seed local pushed-embeddings index once from remote shard headers (zero matrix decompression!)
    if existing_shards and not db.fetchone("SELECT 1 FROM sync_pushed_embeddings LIMIT 1"):
        seed_rows: list[tuple[str, str]] = []
        for sh in existing_shards:
            _sync_check_cancel()
            fp = str(sh.get("model_fp") or "")
            try:
                for fid in read_embeddings_shard_ids(emb_root, sh):
                    seed_rows.append((fid, fp))
            except Exception:
                continue
        if seed_rows:
            with db.transaction() as conn:
                conn.executemany("INSERT OR IGNORE INTO sync_pushed_embeddings(face_id, model_fp) VALUES (?,?)", seed_rows)

    added: list[dict[str, Any]] = []
    exported_records: list[tuple[str, str]] = []

    def _collect_and_write(conn) -> None:
        cur = conn.execute(
            """SELECT f.id, f.embedding, f.embedding_dim
               FROM faces f
               JOIN photos p ON p.id=f.photo_id AND p.archived=0
               LEFT JOIN sync_pushed_embeddings s ON s.face_id=f.id
               WHERE f.is_background=0 AND f.embedding IS NOT NULL AND f.embedding_dim > 0
                 AND s.face_id IS NULL"""
        )
        buffers: dict[int, list[tuple[str, bytes]]] = {}

        def flush_dim(dim: int) -> None:
            pairs = buffers.get(dim)
            if not pairs:
                return
            fp = model_fingerprint(backend_name, dim)
            meta = write_embeddings_shard(emb_root, fp, dim, pairs)
            if meta:
                added.append(meta)
                _sync_add_bytes(int(meta.get("bytes") or 0), step=len(pairs))
                for fid, _ in pairs:
                    exported_records.append((fid, fp))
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
    if exported_records:
        with db.transaction() as conn:
            conn.executemany("INSERT OR REPLACE INTO sync_pushed_embeddings(face_id, model_fp) VALUES (?,?)", exported_records)
    return added


def _import_embeddings_shards(
    db: Database,
    v3: Path,
    shards: list[dict[str, Any]],
    *,
    allowed_dim: int = 512,
) -> int:
    """Download compatible float16 embedding shards ONLY for faces missing local vectors."""
    if not shards:
        return 0
    missing_ids = {
        r["id"]
        for r in db.fetchall("SELECT id FROM visible_faces WHERE is_background=0 AND (embedding IS NULL OR embedding_dim <= 0)")
    }
    if not missing_ids:
        return 0
    emb_root = v3 / "embeddings"
    imported = 0
    expected_fp = model_fingerprint("insightface_buffalo_l", allowed_dim)
    for sh in shards:
        _sync_check_cancel()
        if int(sh.get("dim") or 0) != allowed_dim or sh.get("model_fp") != expected_fp:
            continue
        try:
            entries = read_embeddings_shard(emb_root, sh)
        except Exception:
            continue
        updates = [(blob, dim, fid) for fid, blob, dim in entries if fid in missing_ids]
        if updates:
            with db.transaction() as conn:
                conn.executemany(
                    "UPDATE faces SET embedding=?, embedding_dim=? WHERE id=? AND (embedding IS NULL OR embedding_dim <= 0)",
                    updates,
                )
                conn.executemany(
                    "INSERT OR REPLACE INTO sync_pushed_embeddings(face_id, model_fp) VALUES (?,?)",
                    [(fid, expected_fp) for _, _, fid in updates],
                )
            imported += len(updates)
            _sync_add_bytes(int(sh.get("bytes") or 0), step=len(updates))
            for _, _, fid in updates:
                missing_ids.discard(fid)
            if not missing_ids:
                break
    return imported


def _collect_unpushed_photo_ops(db: Database, device_id: str) -> list[dict[str, Any]]:
    photos = db.fetchall(f"""SELECT {','.join(_SNAP_COLS['photos'])},rel_dir FROM photos p
        LEFT JOIN sync_pushed_photos s ON s.photo_id=p.id
        WHERE s.sig IS NOT ({_SIG_SQL})
        AND NOT EXISTS (SELECT 1 FROM tombstones WHERE entity_type='photo' AND entity_id=p.id)
        ORDER BY p.id""")
    scope = db.fetchone("SELECT value FROM nas_state WHERE key='source_scope'")
    if scope:
        excluded = tuple(f.casefold() + "/" for f in json.loads(scope["value"]).get("excluded", []))
        photos = [p for p in photos if not compute_rel_dir(p["jpg_rel_path"], p["raw_rel_path"]).casefold().startswith(excluded)]
    ops = []
    for start in range(0, len(photos), 500):
        batch = photos[start:start + 500]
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
            rows = db.fetchall(f"""SELECT id,name,role_tag,created_at FROM persons
                WHERE id IN ({','.join('?' for _ in part)})""", tuple(part))
            people.update({r["id"]: r for r in rows})
        for photo in batch:
            pid = photo["id"]
            # Seed identities before faces even when person.create follows this scan.
            seeds = []
            for face in grouped[pid]:
                for field in ("person_id", "suggested_person_id"):
                    person = people.pop(face[field], None)
                    if person:
                        seeds.append(person)
            ops.append({
                "op_id": uuid.uuid4().hex, "device_id": device_id,
                "entity_type": "photo", "entity_id": pid, "operation": "photo.upsert",
                "payload": {"photo": photo, "faces": grouped[pid], "persons": seeds}, "created_at": now_iso(),
            })
    return ops


def sync_bidirectional(
    db: Database,
    settings: AppSettings,
    *,
    include_embeddings: bool | None = None,
    min_free_bytes: int = DEFAULT_MIN_FREE_BYTES,
) -> dict[str, Any]:
    """
    Execute unified Pull-Merge-Push bidirectional sync against `settings.index_share / v3`.
    Zero-rescan compatible with existing Publisher DBs and preserves prior revisions immutably.
    """
    global _sync_started_at
    if settings.is_readonly:
        raise ValueError("当前处于强制只读模式")
    with _sync_lock:
        if _sync_progress["active"]:
            raise ValueError("正在执行 NAS 双向同步，请稍候")
        _sync_cancel.clear()
        _sync_started_at = time.monotonic()
        _sync_progress.update(
            active=True,
            action="sync_v3",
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
        return _sync_bidirectional_impl(db, settings, include_embeddings=include_embeddings, min_free_bytes=min_free_bytes)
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
) -> dict[str, Any]:
    v3 = _v3_root(settings)
    check_disk_space(db.library_dir, 0, min_free_bytes)
    v3.mkdir(parents=True, exist_ok=True)
    packs_dir = v3 / "packs"
    revs_dir = v3 / "revisions"
    ops_dir = v3 / "operations"
    store = MediaStore(db, settings.index_share)
    sync_emb = settings.sync_embeddings if include_embeddings is None else bool(include_embeddings)

    # Reject pushing if unresolved open conflicts already exist locally
    existing_conflicts = list_conflicts(db, only_open=True)
    if existing_conflicts:
        return {
            "status": "conflicts",
            "revision": db.sync_base_revision(),
            "pulled_ops": 0,
            "pushed_ops": 0,
            "auto_merged": 0,
            "conflicts": existing_conflicts,
            "message": f"存在 {len(existing_conflicts)} 项未解决冲突，请先确认保留方案",
        }

    pulled_ops_total = 0
    auto_merged_total = 0
    bootstrapped = False
    downloaded_media = 0
    imported_embeddings = 0

    for attempt in range(3):
        _sync_check_cancel()
        mf = _read_v3_manifest(v3)
        local_rev = db.sync_base_revision()

        # ---------------- CASE 1: Initial v3 Bootstrap from local library ----------------
        if mf is None:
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
            # Build immutable media packs + full snapshot + optional embeddings shards BEFORE acquiring lock
            est_count, est_bytes = _estimate_push_media(db, None)
            _sync_update(
                phase="media",
                direction="push",
                current=0,
                total=est_count,
                bytes_done=0,
                bytes_total=est_bytes,
                message="正在打包上传缩略图分片包…",
            )
            def _tracked_media(gen):
                for key, data, sha in gen:
                    _sync_check_cancel()
                    _sync_add_bytes(len(data), step=1)
                    yield key, data, sha

            media_items = _tracked_media(_collect_local_media_for_keys(db, store, {}))
            new_pack_ids, pack_entries = write_media_packs(packs_dir, media_items)
            snap_name, snap_sha, snap_bytes, snap_counts = _write_snapshot(db, v3)
            emb_shards = _export_missing_embeddings(db, v3, []) if sync_emb else []

            commit_id = uuid.uuid4().hex[:16]
            catalog_id = settings.catalog_id or f"cat_{uuid.uuid4().hex[:12]}"
            rev_num = 1
            rev_file = f"{rev_num:06d}-{commit_id}.json"
            rev_doc = {
                "protocol": 3,
                "catalog_id": catalog_id,
                "revision": rev_num,
                "commit_id": commit_id,
                "parent_commit": "",
                "device_id": settings.device_id,
                "device_name": settings.device_name,
                "published_at": now_iso(),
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
                "published_at": rev_doc["published_at"],
                "photos": snap_counts["photos"],
                "persons": snap_counts["persons"],
                "faces": snap_counts["faces"],
                "history": [{"revision": rev_num, "commit_id": commit_id, "file": rev_file, "published_at": rev_doc["published_at"], "device_name": settings.device_name}],
            }
            _sync_commit_phase("正在原子提交初始同步版本 R1…")
            with smb_commit_lock(v3 / V3_LOCK):
                if _read_v3_manifest(v3) is not None:
                    _sync_update(phase="pull", direction="pull", cancellable=True, message="检测到其他电脑已初始化，转为合并同步…")
                    continue  # Another workstation initialized v3 simultaneously -> loop & pull-merge!
                _atomic_json(revs_dir / rev_file, rev_doc)
                _atomic_json(v3 / V3_MANIFEST, new_manifest)
            with db.transaction() as conn:
                conn.execute("UPDATE sync_ops SET status='committed' WHERE status='pending'")
                db.set_state_in(conn, "sync_v3_revision", str(rev_num))
                db.set_state_in(conn, "sync_v3_commit_id", commit_id)
                db.set_state_in(conn, "sync_v3_catalog_id", catalog_id)
                conn.execute(f"INSERT OR REPLACE INTO sync_pushed_photos SELECT id,{_SIG_SQL} FROM photos")
            return {
                "status": "synced",
                "bootstrapped_remote": True,
                "revision": rev_num,
                "commit_id": commit_id,
                "pulled_ops": 0,
                "pushed_ops": 0,
                "uploaded_media": len(pack_entries),
                "uploaded_packs": len(new_pack_ids),
                "uploaded_embeddings": sum(s["count"] for s in emb_shards),
                "auto_merged": 0,
                "conflicts": [],
                "photos": snap_counts["photos"],
                "persons": snap_counts["persons"],
                "published_at": rev_doc["published_at"],
            }

        # ---------------- CASE 2: Remote v3 exists -> PULL missing revisions ----------------
        remote_rev = int(mf["revision"])
        history: list[dict[str, Any]] = list(mf.get("history") or [])
        local_commit = db.get_state("sync_v3_commit_id", "")
        if local_rev and not any(h["revision"] == local_rev and h["commit_id"] == local_commit for h in history):
            raise ValueError("NAS 已回退或切换图库，请保留本机数据并使用新的本机索引目录重新同步")


        # Merge missing rows on first connection, preserving local annotations
        if local_rev == 0:
            pack_index = load_pack_index(packs_dir, mf.get("all_packs") or [])
            ckpt_file = str(mf.get("checkpoint_file") or mf.get("revision_file"))
            ckpt = _read_revision(v3, ckpt_file)
            snap_info = ckpt.get("snapshot")
            if not snap_info:
                raise ValueError("NAS 缺少初始快照，已停止同步")
            _apply_snapshot_bootstrap(db, v3, snap_info["file"], snap_info["sha256"], min_free_bytes=min_free_bytes)
            local_rev = int(ckpt["revision"])
            bootstrapped = True
            # Cache thumbnails & foreground face crops from immutable packs (single local inventory pass + pack-grouped reads)
            thumbs_inv, faces_inv, blobs_inv = _local_media_inventory(db)
            wanted_keys: list[str] = []
            key_to_rel: dict[str, str] = {}
            for r in db.fetchall("SELECT id, thumb_rel_path FROM visible_photos"):
                k = "thumb-" + r["id"]
                rel = r.get("thumb_rel_path") or f"cache/thumbs/{r['id'][:16]}.webp"
                if k in pack_index and not _has_local_from_inventory(k, rel, thumbs_inv, faces_inv, blobs_inv):
                    wanted_keys.append(k)
                    key_to_rel[k] = rel
            for r in db.fetchall("SELECT id, crop_rel_path FROM visible_faces WHERE is_background=0 AND crop_rel_path != ''"):
                k = "face-" + r["id"]
                rel = r["crop_rel_path"]
                if k in pack_index and not _has_local_from_inventory(k, rel, thumbs_inv, faces_inv, blobs_inv):
                    wanted_keys.append(k)
                    key_to_rel[k] = rel
            wanted_keys.sort(key=lambda k: (str(pack_index[k]["pack"]), int(pack_index[k]["offset"])))
            est_media_bytes = sum(int(pack_index[k]["length"]) for k in wanted_keys)
            check_disk_space(db.library_dir, est_media_bytes * 2, min_free_bytes=min_free_bytes)
            _sync_update(phase="media", direction="pull", current=0, total=len(wanted_keys), bytes_total=est_media_bytes, message="正在下载缩略图分片包…")
            for k, data in iter_unpack_keys_from_packs(packs_dir, pack_index, wanted_keys):
                _sync_check_cancel()
                if store.put_local(key_to_rel[k], data) is not None:
                    downloaded_media += 1
                _sync_add_bytes(len(data), step=1)
            with db.transaction() as conn:
                db.set_state_in(conn, "sync_v3_revision", str(local_rev))
                db.set_state_in(conn, "sync_v3_commit_id", str(ckpt["commit_id"]))
                db.set_state_in(conn, "sync_v3_catalog_id", str(mf.get("catalog_id") or ""))


        # Pull incremental delta ops for revisions > local_rev
        if remote_rev > local_rev:
            to_pull = [h for h in history if int(h["revision"]) > local_rev]
            to_pull.sort(key=lambda h: int(h["revision"]))
            all_remote_ops: list[dict[str, Any]] = []
            added_packs_from_pull: list[str] = []
            for h in to_pull:
                rdoc = _read_revision(v3, h["file"])
                added_packs_from_pull.extend(rdoc.get("added_packs") or [])
                ops_file = rdoc.get("ops_file")
                if ops_file:
                    if not re.fullmatch(r"[a-f0-9]+[.]jsonl[.]gz", ops_file):
                        raise ValueError("无效的同步日志路径")
                    raw_ops = (ops_dir / ops_file).read_bytes()
                    if hashlib.sha256(raw_ops).hexdigest() != rdoc.get("ops_sha256"):
                        raise ValueError(f"同步日志校验失败: {ops_file}")
                    for line in gzip.decompress(raw_ops).splitlines():
                        if line:
                            op_obj = json.loads(line.decode("utf-8"))
                            op_obj["commit_id"] = rdoc["commit_id"]
                            op_obj["revision"] = rdoc["revision"]
                            all_remote_ops.append(op_obj)

            # Download newly added pack media needed by pulled photos/faces using exact DB rel_paths
            if added_packs_from_pull:
                pull_key_to_rel: dict[str, str] = {}
                for op in all_remote_ops:
                    if op.get("operation") == "photo.upsert":
                        pl = op.get("payload") or {}
                        ph_obj = pl.get("photo") or {}
                        pid = ph_obj.get("id") or op.get("entity_id")
                        if pid and ph_obj.get("thumb_rel_path"):
                            pull_key_to_rel["thumb-" + str(pid)] = str(ph_obj["thumb_rel_path"])
                        for face_obj in pl.get("faces") or []:
                            fid = face_obj.get("id")
                            if fid and face_obj.get("crop_rel_path"):
                                pull_key_to_rel["face-" + str(fid)] = str(face_obj["crop_rel_path"])
                new_entries = load_pack_index(packs_dir, added_packs_from_pull)
                thumbs_inv, faces_inv, blobs_inv = _local_media_inventory(db)
                wanted_new: list[str] = []
                wanted_rels: dict[str, str] = {}
                for k in new_entries:
                    rel = pull_key_to_rel.get(k) or store._default_rel_path(k)
                    if rel and not _has_local_from_inventory(k, rel, thumbs_inv, faces_inv, blobs_inv):
                        wanted_new.append(k)
                        wanted_rels[k] = rel
                wanted_new.sort(key=lambda k: (str(new_entries[k]["pack"]), int(new_entries[k]["offset"])))
                est_bytes = sum(int(new_entries[k]["length"]) for k in wanted_new)
                if est_bytes > 0:
                    check_disk_space(db.library_dir, est_bytes * 2, min_free_bytes=min_free_bytes)
                    _sync_update(phase="media", direction="pull", current=0, total=len(wanted_new), bytes_total=est_bytes, message="正在下载新增缩略图…")
                    for k, data in iter_unpack_keys_from_packs(packs_dir, new_entries, wanted_new):
                        _sync_check_cancel()
                        rel = wanted_rels[k]
                        if rel and store.put_local(rel, data) is not None:
                            downloaded_media += 1
                        _sync_add_bytes(len(data), step=1)

            merge_res = merge_and_apply_remote_ops(
                db,
                all_remote_ops,
                commit_id=str(mf["commit_id"]),
                revision=remote_rev,
            )
            pulled_ops_total += merge_res["applied_remote_ops"]
            auto_merged_total += merge_res["auto_merged"]

            if merge_res["conflicts"]:
                with db.transaction() as conn:
                    db.set_state_in(conn, "sync_v3_revision", str(remote_rev))
                    db.set_state_in(conn, "sync_v3_commit_id", str(mf["commit_id"]))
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
                }

            with db.transaction() as conn:
                db.set_state_in(conn, "sync_v3_revision", str(remote_rev))
                db.set_state_in(conn, "sync_v3_commit_id", str(mf["commit_id"]))
                db.set_state_in(conn, "sync_v3_catalog_id", str(mf.get("catalog_id") or ""))

            local_rev = remote_rev

        # Import compatible optional embeddings shards for any faces missing vectors locally
        if sync_emb and mf.get("embedding_shards"):
            imported_embeddings += _import_embeddings_shards(db, v3, list(mf["embedding_shards"]))

        # ---------------- CASE 3: PUSH pending local ops & new photos/media ----------------
        pending_ops = db.fetchall("SELECT * FROM sync_ops WHERE status='pending' ORDER BY local_seq ASC")
        photo_ops = _collect_unpushed_photo_ops(db, settings.device_id)
        existing_emb_shards = list(mf.get("embedding_shards") or [])
        added_emb_shards = []
        if sync_emb and (photo_ops or not existing_emb_shards):
            added_emb_shards = _export_missing_embeddings(db, v3, existing_emb_shards)
        if not pending_ops and not photo_ops and not added_emb_shards:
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
            }

        out_ops: list[dict[str, Any]] = []
        for pop in photo_ops:
            out_ops.append(pop)
        for op in pending_ops:
            aliases = {}
            for kind, eid, field, value in _op_targets(op):
                fid = value if field == "manual_cover_face_id" else eid if kind == "face" else None
                if fid:
                    matches = db.fetchall("SELECT alias_face_id FROM face_id_aliases WHERE canonical_face_id=?", (fid,))
                    if matches:
                        aliases[fid] = [r["alias_face_id"] for r in matches]
            out_ops.append({
                "face_aliases": aliases,
                "op_id": op["op_id"],
                "device_id": op["device_id"],
                "entity_type": op["entity_type"],
                "entity_id": op["entity_id"],
                "operation": op["operation"],
                "before": json.loads(op["before_json"] or "{}"),
                "payload": json.loads(op["payload_json"] or "{}"),
                "created_at": op["created_at"],
            })

        # Write immutable ops blob + any new media packs + optional embeddings shards BEFORE acquiring lock
        ops_raw = gzip.compress(
            "".join(json.dumps(o, ensure_ascii=False, separators=(",", ":")) + "\n" for o in out_ops).encode("utf-8"),
            compresslevel=5,
            mtime=0,
        )
        ops_sha = hashlib.sha256(ops_raw).hexdigest()
        ops_file = f"{ops_sha[:16]}.jsonl.gz"
        _atomic_bytes(ops_dir / ops_file, ops_raw)

        if photo_ops:
            pack_index = load_pack_index(packs_dir, mf.get("all_packs") or [])
            est_count, est_bytes = _estimate_push_media(db, photo_ops)
            _sync_update(
                phase="media",
                direction="push",
                current=0,
                total=est_count,
                bytes_done=0,
                bytes_total=est_bytes,
                message="正在打包上传新增缩略图分片包…",
            )

            def _tracked_delta(gen):
                for key, data, sha in gen:
                    _sync_check_cancel()
                    _sync_add_bytes(len(data), step=1)
                    yield key, data, sha

            new_media_items = _tracked_delta(_collect_local_media_for_keys(db, store, pack_index, photo_ops))
            added_packs, added_entries = write_media_packs(packs_dir, new_media_items)
        else:
            added_packs, added_entries = [], {}

        next_rev = remote_rev + 1
        # Write periodic checkpoint snapshot every 25 revisions or on large scan batches
        need_checkpoint = (next_rev % 25 == 0) or (len(photo_ops) >= 500)
        snap_meta = None
        if need_checkpoint:
            sname, ssha, sbytes, scounts = _write_snapshot(db, v3)
            snap_meta = {"file": sname, "sha256": ssha, "bytes": sbytes, "counts": scounts}

        commit_id = uuid.uuid4().hex[:16]
        rev_file = f"{next_rev:06d}-{commit_id}.json"
        all_packs = list(dict.fromkeys([*(mf.get("all_packs") or []), *added_packs]))
        all_emb_shards = [*existing_emb_shards, *added_emb_shards]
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
            "ops_count": len(out_ops),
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

        _sync_commit_phase(f"正在原子提交同步版本 R{next_rev}…")
        with smb_commit_lock(v3 / V3_LOCK):
            current = _read_v3_manifest(v3)
            if current is None or int(current["revision"]) != remote_rev or current["commit_id"] != mf["commit_id"]:
                # Another workstation committed while we were preparing -> release lock and Pull-Merge again!
                _sync_update(phase="pull", direction="pull", cancellable=True, message="检测到并发提交，正在重新拉取合并…")
                continue
            _atomic_json(revs_dir / rev_file, rev_doc)
            _atomic_json(v3 / V3_MANIFEST, new_manifest)

        # Mark local pending ops committed & applied
        with db.transaction() as conn:
            for op in pending_ops:
                conn.execute("UPDATE sync_ops SET status='committed' WHERE op_id=?", (op["op_id"],))
                conn.execute(
                    "INSERT OR IGNORE INTO sync_applied(op_id, commit_id, revision, applied_at) VALUES (?,?,?,?)",
                    (op["op_id"], commit_id, next_rev, pub_at),
                )
            db.set_state_in(conn, "sync_v3_revision", str(next_rev))
            db.set_state_in(conn, "sync_v3_commit_id", commit_id)
            _record_pushed_photo_sigs(conn, (op["payload"]["photo"] for op in photo_ops))

        return {
            "status": "synced",
            "bootstrapped_local": bootstrapped,
            "revision": next_rev,
            "commit_id": commit_id,
            "pulled_ops": pulled_ops_total,
            "pushed_ops": len(out_ops),
            "auto_merged": auto_merged_total,
            "downloaded_media": downloaded_media,
            "uploaded_media": len(added_entries),
            "uploaded_packs": len(added_packs),
            "imported_embeddings": imported_embeddings,
            "uploaded_embeddings": sum(s["count"] for s in added_emb_shards),
            "conflicts": [],
            "photos": p_cnt,
            "persons": pe_cnt,
            "published_at": pub_at,
        }

    raise RuntimeError("多台电脑同时提交冲突次数过多，请稍后重试双向同步")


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
        if new_rev:
            db.set_state_in(conn, "sync_v3_revision", str(new_rev))
            db.set_state_in(conn, "sync_v3_commit_id", commit_id)
    return {"removed_shards": removed_files, "freed_bytes": freed_bytes, "revision": new_rev}
