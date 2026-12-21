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
import uuid
from pathlib import Path
from typing import Any, Iterable

from ...config import AppSettings
from ...database import Database, compute_rel_dir, now_iso
from .. import catalog as legacy_catalog
from ..media_store import MediaStore
from .locking import smb_commit_lock
from .merge import _record_pushed_photo_sigs, list_conflicts, merge_and_apply_remote_ops
from .packs import (
    load_pack_index,
    model_fingerprint,
    read_embeddings_shard,
    unpack_keys_from_packs,
    write_embeddings_shard,
    write_media_packs,
)

V3_DIR = "v3"
V3_MANIFEST = "manifest.json"
V3_LOCK = "commit.lock"
DEFAULT_MIN_FREE_BYTES = 256 * 1024 * 1024  # 256 MB local safety headroom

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
    """Write immutable full v3 checkpoint snapshot (`v3/snapshots/<sha>.jsonl.gz`) including feedback & covers."""
    snaps_dir = v3 / "snapshots"
    snaps_dir.mkdir(parents=True, exist_ok=True)
    counts: dict[str, int] = {}
    with tempfile.NamedTemporaryFile(dir=db.library_dir, prefix=".v3snap-", delete=False) as tf:
        tmp_path = Path(tf.name)
    try:
        with gzip.GzipFile(tmp_path, "wb", compresslevel=5, mtime=0) as gz:
            for table in _SNAP_TABLES:
                cols = _SNAP_COLS[table]
                rows = db.fetchall(f"SELECT {','.join(cols)} FROM {table}")
                counts[table] = len(rows)
                for r in rows:
                    rec = {"t": table, "d": {c: r[c] for c in cols}}
                    gz.write((json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
        raw = tmp_path.read_bytes()
    finally:
        tmp_path.unlink(missing_ok=True)
    sha = hashlib.sha256(raw).hexdigest()
    snap_name = f"{sha[:16]}.jsonl.gz"
    _atomic_bytes(snaps_dir / snap_name, raw)
    return snap_name, sha, len(raw), counts


def _apply_snapshot_bootstrap(
    db: Database,
    v3: Path,
    snap_name: str,
    snap_sha: str,
    *,
    min_free_bytes: int = DEFAULT_MIN_FREE_BYTES,
) -> dict[str, int]:
    """Bootstrap an empty/fresh workstation from a verified immutable v3 snapshot."""
    if "/" in snap_name or "\\" in snap_name or ".." in snap_name:
        raise ValueError("无效的快照文件名")
    snap_path = v3 / "snapshots" / snap_name
    raw = snap_path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != snap_sha:
        raise ValueError("NAS v3 快照校验失败，请重试")
    check_disk_space(db.library_dir, len(raw) * 4, min_free_bytes=min_free_bytes)

    counts = dict.fromkeys(_SNAP_TABLES, 0)
    by_table: dict[str, list[dict[str, Any]]] = {t: [] for t in _SNAP_TABLES}
    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
        for line in gz:
            if not line:
                continue
            rec = json.loads(line.decode("utf-8"))
            t = rec.get("t")
            d = rec.get("d")
            if t in by_table and isinstance(d, dict):
                by_table[t].append(d)
                counts[t] += 1

    with db.transaction() as conn:
        # Keep both identities when independent workstations chose the same display name.
        names = {r["name"]: r["id"] for r in conn.execute("SELECT id,name FROM persons")}
        for person in by_table["persons"]:
            name, pid = person["name"], person["id"]
            if name in names and names[name] != pid:
                person["name"] = f"{name} (NAS {pid})"
            names[person["name"]] = pid
        for table in _SNAP_TABLES:
            cols = _SNAP_COLS[table]
            rows = by_table[table]
            if not rows:
                continue
            if table == "photos":
                cols = [*cols, "rel_dir"]
                for row in rows:
                    row["rel_dir"] = compute_rel_dir(row.get("jpg_rel_path"), row.get("raw_rel_path"))
            ph = ",".join("?" for _ in cols)
            if table in ("persons", "photos", "faces", "face_feedback", "person_merges", "tombstones"):
                conn.executemany(
                    f"INSERT OR IGNORE INTO {table} ({','.join(cols)}) VALUES ({ph})",
                    [[r.get(c) for c in cols] for r in rows],
                )
        _record_pushed_photo_sigs(conn, by_table["photos"])
    return counts


def _export_missing_embeddings(
    db: Database,
    v3: Path,
    existing_shards: list[dict[str, Any]],
    *,
    backend_name: str = "insightface_buffalo_l",
) -> list[dict[str, Any]]:
    """Export foreground embeddings not yet in remote shards as compact float16 shards."""
    already_fids: set[str] = set()
    emb_root = v3 / "embeddings"
    for sh in existing_shards:
        try:
            for fid, _, _ in read_embeddings_shard(emb_root, sh):
                already_fids.add(fid)
        except Exception:
            continue

    rows = db.fetchall(
        "SELECT id, embedding, embedding_dim FROM visible_faces WHERE is_background=0 AND embedding IS NOT NULL AND embedding_dim > 0"
    )
    by_dim: dict[int, list[tuple[str, bytes]]] = {}
    for r in rows:
        if r["id"] in already_fids:
            continue
        dim = int(r["embedding_dim"])
        if dim > 0 and r["embedding"]:
            by_dim.setdefault(dim, []).append((r["id"], r["embedding"]))

    added: list[dict[str, Any]] = []
    for dim, pairs in by_dim.items():
        fp = model_fingerprint(backend_name, dim)
        for start in range(0, len(pairs), 4096):
            meta = write_embeddings_shard(emb_root, fp, dim, pairs[start : start + 4096])
            if meta:
                added.append(meta)
    return added


def _import_embeddings_shards(
    db: Database,
    v3: Path,
    shards: list[dict[str, Any]],
    *,
    allowed_dim: int = 512,
) -> int:
    """Download compatible float16 embedding shards for faces missing local embeddings."""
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
    for sh in shards:
        if (int(sh.get("dim") or 0) != allowed_dim
                or sh.get("model_fp") != model_fingerprint("insightface_buffalo_l", allowed_dim)):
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
            imported += len(updates)
            for _, _, fid in updates:
                missing_ids.discard(fid)
    return imported


_SIG_SQL = "coalesce(source_signature,'') || '|' || coalesce(scanned,0) || '|' || coalesce(tags,'') || '|' || archived"


def _collect_unpushed_photo_ops(db: Database, device_id: str) -> list[dict[str, Any]]:
    photos = db.fetchall(f"""SELECT {','.join(_SNAP_COLS['photos'])} FROM photos p
        LEFT JOIN sync_pushed_photos s ON s.photo_id=p.id
        WHERE s.sig IS NOT ({_SIG_SQL}) ORDER BY p.id""")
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
    if settings.is_readonly:
        raise ValueError("当前处于强制只读模式")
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
            media_items = _collect_local_media_for_keys(db, store, {})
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
            with smb_commit_lock(v3 / V3_LOCK):
                if _read_v3_manifest(v3) is not None:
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
            # Cache thumbnails & foreground face crops from immutable packs
            wanted_keys: list[str] = []
            key_to_rel: dict[str, str] = {}
            for r in db.fetchall("SELECT id, thumb_rel_path FROM visible_photos"):
                k = "thumb-" + r["id"]
                if not store.has_local(k, r.get("thumb_rel_path") or "") and k in pack_index:
                    wanted_keys.append(k)
                    key_to_rel[k] = r.get("thumb_rel_path") or f"cache/thumbs/{r['id'][:16]}.webp"
            for r in db.fetchall("SELECT id, crop_rel_path FROM visible_faces WHERE is_background=0 AND crop_rel_path != ''"):
                k = "face-" + r["id"]
                if not store.has_local(k, r.get("crop_rel_path") or "") and k in pack_index:
                    wanted_keys.append(k)
                    key_to_rel[k] = r["crop_rel_path"]
            est_media_bytes = sum(int(pack_index[k]["length"]) for k in wanted_keys)
            check_disk_space(db.library_dir, est_media_bytes * 2, min_free_bytes=min_free_bytes)
            for start in range(0, len(wanted_keys), 512):
                unpacked = unpack_keys_from_packs(packs_dir, pack_index, wanted_keys[start:start + 512])
                for k, data in unpacked.items():
                    if store.put_local(key_to_rel[k], data) is not None:
                        downloaded_media += 1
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

            # Download newly added pack media needed by pulled photos/faces
            if added_packs_from_pull:
                new_entries = load_pack_index(packs_dir, added_packs_from_pull)
                wanted_new = [k for k in new_entries if not store.has_local(k)]
                est_bytes = sum(int(new_entries[k]["length"]) for k in wanted_new)
                if est_bytes > 0:
                    check_disk_space(db.library_dir, est_bytes * 2, min_free_bytes=min_free_bytes)
                    for start in range(0, len(wanted_new), 512):
                        batch = unpack_keys_from_packs(packs_dir, new_entries, wanted_new[start:start + 512])
                        for k, data in batch.items():
                            rel = store._default_rel_path(k)
                            if rel and store.put_local(rel, data) is not None:
                                downloaded_media += 1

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
                "conflicts": [],
                "photos": p_cnt,
                "persons": pe_cnt,
                "published_at": str(mf.get("published_at") or now_iso()),
            }

        out_ops: list[dict[str, Any]] = []
        for pop in photo_ops:
            out_ops.append(pop)
        for op in pending_ops:
            out_ops.append({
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

        pack_index = load_pack_index(packs_dir, mf.get("all_packs") or []) if photo_ops else {}
        new_media_items = _collect_local_media_for_keys(db, store, pack_index, photo_ops) if photo_ops else []
        added_packs, added_entries = write_media_packs(packs_dir, new_media_items) if new_media_items else ([], {})

        next_rev = remote_rev + 1
        # Write periodic checkpoint snapshot every 25 revisions or on large scan batches
        need_checkpoint = (next_rev % 25 == 0) or (len(photo_ops) >= 100)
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

        with smb_commit_lock(v3 / V3_LOCK):
            current = _read_v3_manifest(v3)
            if current is None or int(current["revision"]) != remote_rev or current["commit_id"] != mf["commit_id"]:
                # Another workstation committed while we were preparing -> release lock and Pull-Merge again!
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
