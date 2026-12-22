from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from time import perf_counter
from typing import Any, Literal

import cv2
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import Response
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import Request

from .media import media_response
from ..config import config_manager
from ..database import add_search_filter, now_iso
from ..models import ExportRequest, ImportRequest
from ..runtime import runtime
from ..services import issue_tracker, nas_folders, visual_search
from ..services.catalog import indexed_source, signature
from ..services.exporter import estimate_export, export_photos, resolve_source_path, validate_export_date
from ..services.face_engine import FaceModelUnavailable
from ..services.face_learning import face_learner_scheduler
from ..services.folder_picker import reveal_in_explorer
from ..services.jobs import job_manager
from ..services.library import (
    compute_dhash,
    decode_fast_thumb_bgr,
    JPG_EXTS,
    RAW_EXTS,
    decode_reduced_bgr,
    decode_fast_thumb_from_bytes,
    extract_capture_time_from_bytes,
    extract_capture_time,
    parse_event_folder,
    preview_cache,
    replace_with_retry,
    resize_limit,
    save_webp,
    scan_folder_pairs,
    sha256_file,
)

router = APIRouter(prefix="/api/photos", tags=["photos"])


def _face_dict_fast(r: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": r["id"],
        "photo_id": r["photo_id"],
        "x": r["x"],
        "y": r["y"],
        "w": r["w"],
        "h": r["h"],
        "det_score": r.get("det_score", 0.0),
        "sharpness": r.get("sharpness", 0.0),
        "salience_score": r.get("salience_score", 0.0),
        "yaw": r.get("yaw"),
        "pitch": r.get("pitch"),
        "is_background": bool(r.get("is_background")),
        "crop_url": f"/api/people/faces/{r['id']}/crop" if r.get("crop_rel_path") or r.get("is_background") else "",
        "person_id": r.get("person_id"),
        "person_name": r.get("person_name"),
        "suggested_person_id": r.get("suggested_person_id"),
        "suggested_person_name": r.get("suggested_person_name"),
        "cluster_id": r.get("cluster_id"),
        "assignment_source": r.get("assignment_source", "unassigned"),
        "confidence": r.get("confidence", 0.0),
    }


def _photo_summary_dict(row: dict[str, Any], faces: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    f_list = faces or []
    person_names = sorted({f["person_name"] for f in f_list if f.get("person_name") and not f.get("is_background")})
    return {
        "id": row["id"],
        "file_name": row["file_name"],
        "rel_path": (row.get("jpg_rel_path") or row.get("raw_rel_path") or "").replace("\\", "/"),
        "has_raw": bool(row.get("raw_rel_path")),
        "use_raw": bool(row.get("use_raw")),
        "batch_name": row.get("batch_name", ""),
        "stage": row.get("stage", ""),
        "tags": row.get("tags", ""),
        "captured_at": row.get("captured_at", ""),
        "width": int(row.get("width", 0)),
        "height": int(row.get("height", 0)),
        "scanned": bool(row.get("scanned", 0)),
        "thumb_url": f"/api/photos/{row['id']}/thumb",
        "person_names": person_names,
        "face_count": sum(1 for f in f_list if not f.get("is_background")),
        "faces": [_face_dict_fast(f) for f in f_list],
    }


def _photo_summary_dict_fast(row: dict[str, Any], face_count: int, person_names: list[str]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "file_name": row["file_name"],
        "rel_path": (row.get("jpg_rel_path") or row.get("raw_rel_path") or "").replace("\\", "/"),
        "has_raw": bool(row.get("raw_rel_path")),
        "use_raw": bool(row.get("use_raw")),
        "batch_name": row.get("batch_name", ""),
        "stage": row.get("stage", ""),
        "tags": row.get("tags", ""),
        "captured_at": row.get("captured_at", ""),
        "width": int(row.get("width", 0)),
        "height": int(row.get("height", 0)),
        "scanned": bool(row.get("scanned", 0)),
        "thumb_url": f"/api/photos/{row['id']}/thumb",
        "person_names": person_names,
        "face_count": face_count,
        "faces": [],
    }


def _flush_phase1_batch(
    db: Any,
    pending_writes: list[tuple[Any, ...]],
) -> None:
    if not pending_writes:
        return
    with db.transaction() as conn:
        for entry in pending_writes:
            record, sig_entry, rel_for_issue = entry[0], entry[1], entry[2]
            db.upsert_photo(record, replace_index_path=True)
            if sig_entry is not None:
                conn.execute(
                    """INSERT OR REPLACE INTO photo_visual_sigs(photo_id,thumb_sig,phash,dhash,vec)
                       SELECT ?,?,?,?,? WHERE EXISTS (SELECT 1 FROM visible_photos WHERE id=?)""",
                    (*sig_entry, sig_entry[0]),
                )
            if rel_for_issue:
                db.resolve_issue(rel_path=rel_for_issue, photo_id=record["id"], import_only=True)
    bump = getattr(db, "bump_thumb_write_seq", None)
    if bump is not None:
        bump()
    pending_writes.clear()


def _index_nas_pair_fast(
    jpg_path: Path | None,
    raw_path: Path | None,
    batch_name: str,
    changed: set[str] | None = None,
    scope: Path | None = None,
    known_stamp: str | None = None,
    pending_writes: list[tuple[Any, ...]] | None = None,
    staged_ids: set[str] | None = None,
    batch_flush_size: int = 64,
    flush_fn: Any = None,
) -> tuple[str, bool, bool]:
    """Phase 1: fast index + thumbnail with zero AI inference (single SMB read + batched DB writes)."""
    primary = jpg_path if jpg_path is not None else raw_path
    assert primary is not None
    db = runtime.db
    settings = config_manager.settings
    lib_dir = runtime.library_dir
    root = Path(settings.photo_root)

    def _do_flush() -> None:
        if flush_fn is not None:
            flush_fn()
        elif pending_writes is not None:
            flushed_ids = [entry[3] for entry in pending_writes if len(entry) > 3]
            _flush_phase1_batch(db, pending_writes)
            if staged_ids is not None:
                staged_ids.clear()
            if changed is not None:
                changed.update(flushed_ids)

    jpg_rel = jpg_path.relative_to(root).as_posix() if jpg_path else ""
    raw_rel = raw_path.relative_to(root).as_posix() if raw_path else ""
    stamp = known_stamp if known_stamp is not None else signature(jpg_path, raw_path)
    known = db.fetchone(
        "SELECT id, scanned FROM visible_photos WHERE jpg_rel_path=? AND raw_rel_path=? AND source_signature=?",
        (jpg_rel, raw_rel, stamp),
    )
    if known:
        return known["id"], False, not bool(known["scanned"])

    buf = None
    primary_mtime: float | None = None
    ext_lower = primary.suffix.lower()
    if ext_lower in JPG_EXTS or ext_lower in RAW_EXTS:
        primary_size: int | None = None
        comp_idx = 0 if jpg_rel else 1
        if known_stamp is not None:
            try:
                parsed_stamps = json.loads(known_stamp)
                if (
                    isinstance(parsed_stamps, list)
                    and len(parsed_stamps) == 2
                    and isinstance(parsed_stamps[comp_idx], list)
                    and len(parsed_stamps[comp_idx]) == 2
                ):
                    primary_size = int(parsed_stamps[comp_idx][0])
                    primary_mtime = int(parsed_stamps[comp_idx][1]) / 1e9
            except (TypeError, ValueError):
                primary_size = None
        if primary_size is None:
            st = primary.stat()
            primary_size = st.st_size
            primary_mtime = st.st_mtime
        if primary_size <= 64 * 1024 * 1024:
            buf = primary.read_bytes()
    digest = hashlib.sha256(buf).hexdigest() if buf is not None else sha256_file(primary)
    if stamp != signature(jpg_path, raw_path):
        raise ValueError("原片在扫描期间发生变化，请重新扫描")

    if pending_writes and staged_ids and digest in staged_ids:
        _do_flush()

    matches = db.fetchall(
        """SELECT id, scanned, jpg_rel_path, raw_rel_path, archived FROM photos
           WHERE id=? OR id IN (SELECT photo_id FROM nas_variants WHERE digest=?)
           ORDER BY archived, id""",
        (digest, digest),
    )
    relative = Path(jpg_rel or raw_rel)

    def old_path(row: dict[str, Any]) -> Path:
        return Path(row["jpg_rel_path"] or row["raw_rel_path"])

    previous = next((r for r in matches if old_path(r) == relative), None)
    if not previous:
        for candidate in matches:
            old = old_path(candidate)
            if old.is_absolute() or ".." in old.parts or not (root / old).is_relative_to(scope or root):
                continue
            if settings.nas_source_folders and not any(old.is_relative_to(Path(d)) for d in settings.nas_source_folders):
                continue
            if not (root / old).is_file():
                previous = candidate
                break

    photo_id = previous["id"] if previous else digest
    if not previous and matches:
        photo_id = hashlib.sha256(f"{digest}:{relative.as_posix().casefold()}".encode()).hexdigest()
        if any(r["id"] == photo_id for r in matches):
            photo_id = hashlib.sha256(os.urandom(32)).hexdigest()
    if previous:
        if pending_writes:
            _do_flush()
        db.update_photo_fields(
            photo_id,
            {
                "jpg_rel_path": jpg_rel,
                "raw_rel_path": raw_rel,
                "source_signature": stamp,
                "use_raw": int(not jpg_rel),
                "archived": 0,
                "file_name": primary.name,
                "batch_name": batch_name,
            },
            replace_index_path=True,
        )
        if changed is not None:
            changed.add(photo_id)
        return photo_id, False, not bool(previous["scanned"])

    if ext_lower in JPG_EXTS:
        cap_dt = (
            extract_capture_time_from_bytes(buf, primary_mtime)
            if buf is not None
            else extract_capture_time(primary)
        )
    elif primary_mtime is not None:
        try:
            cap_dt = datetime.fromtimestamp(primary_mtime)
        except (OSError, OverflowError, ValueError):
            cap_dt = datetime.now()
    else:
        cap_dt = extract_capture_time(primary)
    use_raw = not jpg_rel
    decode_path = raw_path if use_raw else jpg_path
    assert decode_path is not None
    thumb, w, h = (
        decode_fast_thumb_from_bytes(buf, primary.name, 420)
        if buf is not None
        else decode_fast_thumb_bgr(decode_path, 420)
    )
    gray_thumb = cv2.cvtColor(thumb, cv2.COLOR_BGR2GRAY)
    dhash = compute_dhash(gray_thumb)
    thumb_rel = f"cache/thumbs/{photo_id[:16]}.webp"
    save_webp(thumb, lib_dir / thumb_rel, quality=84)
    bump = getattr(db, "bump_thumb_write_seq", None)
    if bump is not None:
        bump()

    if buf is None and stamp != signature(jpg_path, raw_path):
        raise ValueError("原片在扫描期间发生变化，请重新扫描")

    record: dict[str, Any] = {
        "id": photo_id,
        "file_name": primary.name,
        "jpg_rel_path": jpg_rel,
        "raw_rel_path": raw_rel,
        "source_signature": stamp,
        "thumb_rel_path": thumb_rel,
        "batch_name": batch_name,
        "captured_at": cap_dt.isoformat(timespec="seconds"),
        "width": w,
        "height": h,
        "dhash": dhash,
        "scanned": 0,
        "use_raw": 1 if use_raw else 0,
        "created_at": now_iso(),
    }
    if photo_id != digest:
        record["variant_digest"] = digest
    if pending_writes is not None:
        sig_entry = None
        try:
            thumb_st = (lib_dir / thumb_rel).stat()
            sig_entry = (photo_id, visual_search._stamp(thumb_rel, thumb_st), *visual_search.signature(thumb))
        except (OSError, cv2.error):
            sig_entry = None
        pending_writes.append(
            (record, sig_entry, relative.as_posix(), photo_id, primary.name, batch_name, True, True, jpg_path, raw_path)
        )
        if staged_ids is not None:
            staged_ids.add(photo_id)
            staged_ids.add(digest)
        if len(pending_writes) >= max(1, batch_flush_size):
            _do_flush()
    else:
        db.upsert_photo(record, replace_index_path=True)
        visual_search.index_thumb(db, photo_id, thumb_rel, thumb)
        if changed is not None:
            changed.add(photo_id)
    return photo_id, True, True


def _decode_pending(photo_id):
    db = runtime.db
    settings = config_manager.settings
    lib_dir = runtime.library_dir
    row = db.fetchone("SELECT * FROM visible_photos WHERE id=?", (photo_id,))
    if not row or row.get("scanned"):
        return None
    src = indexed_source(Path(settings.photo_root), row)
    img = decode_reduced_bgr(src, max_side=1600, orig_w=row.get("width", 0),
                             orig_h=row.get("height", 0), use_raw_half=True)
    return db, settings, lib_dir, row, src, resize_limit(img, 1600)


def _analyze_nas_photo(photo_id: str, future=None) -> int:
    frame = future.result() if future is not None else _decode_pending(photo_id)
    if frame is None:
        return 0
    db, settings, lib_dir, row, src, det_img = frame
    # Detector IDs are deterministic. A delayed result must not overwrite an existing
    # reviewed crop before the database check, even if the same face was found again.
    with tempfile.TemporaryDirectory(dir=lib_dir, prefix=".npc-scan-") as work:
        stage = Path(work)
        faces = runtime.face_engine.detect_and_analyze(det_img, photo_id, stage, settings)
        # Fast direct stat against verified source_signature avoids a redundant SMB resolve(strict=True) roundtrip.
        unchanged = False
        try:
            stamps = json.loads(row.get("source_signature") or "[]")
            if isinstance(stamps, list) and len(stamps) == 2:
                root = Path(settings.photo_root)
                comp_idx = 1 if (row.get("raw_rel_path") and src == root / row["raw_rel_path"]) else 0
                expected = stamps[comp_idx]
                cur_st = src.stat()
                unchanged = isinstance(expected, list) and [cur_st.st_size, cur_st.st_mtime_ns] == expected
        except (OSError, TypeError, ValueError):
            unchanged = False
        if not unchanged and indexed_source(Path(settings.photo_root), row) != src:
            raise FileNotFoundError("原片在识别期间发生变化，请重新扫描")
        # A queued decode may outlive an archive, replacement or manual decision.
        # Only an empty, still pending row may accept detector output. Never replace
        # existing faces (and their FK-owned manual feedback) on a stale worker.
        staged_moves: list[tuple[Path, Path]] = []
        with db.transaction() as conn:
            live = conn.execute(
                "SELECT scanned,source_signature,jpg_rel_path,raw_rel_path,use_raw FROM photos WHERE id=? AND archived=0", (photo_id,)
            ).fetchone()
            if not live or any(live[k] != row[k] for k in ("source_signature","jpg_rel_path","raw_rel_path","use_raw")):
                raise ValueError("照片索引已变化，请重新扫描")
            if live["scanned"]:
                return 0
            if conn.execute("SELECT 1 FROM faces WHERE photo_id=? LIMIT 1", (photo_id,)).fetchone():
                conn.execute("UPDATE photos SET scanned=1 WHERE id=?", (photo_id,))
                return 0
            resolved_lib = lib_dir.resolve()
            for face in faces:
                crop = Path(face.get("crop_rel_path") or "")
                if not crop.name:
                    continue
                if crop.parent != Path("cache/faces") or crop.suffix != ".webp" or ":" in crop.name:
                    raise ValueError("无效的人脸裁剪路径")
                src_crop = stage / crop
                if src_crop.is_file():
                    target = resolved_lib / crop
                    if target.resolve(strict=False) != target:
                        raise ValueError("裁剪缓存路径不能通过链接跳转")
                    staged_moves.append((src_crop, target))
            db.insert_faces(photo_id, faces, scanned=True)
        for src_crop, target in staged_moves:
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                replace_with_retry(src_crop, target)
            except PermissionError:
                # DB transaction already committed; deferred_faces can recover any locked crop on demand.
                pass
    return len(faces)


_DEFAULT_ANALYZE_NAS_PHOTO = _analyze_nas_photo


def _run_analyze_batch(ids, cancel):
    if len(ids) <= 2 or _analyze_nas_photo is not _DEFAULT_ANALYZE_NAS_PHOTO:
        for pid in ids:
            yield lambda pid=pid: _analyze_nas_photo(pid)
        return
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = {}
        for i, pid in enumerate(ids):
            if cancel.is_set():
                return
            for j in range(i + len(pending), min(i + 4, len(ids))):
                pending[j] = pool.submit(_decode_pending, ids[j])
            yield lambda pid=pid, future=pending.pop(i): _analyze_nas_photo(pid, future)


@router.get("/batches")
def list_batches() -> list[dict[str, Any]]:
    return runtime.db.list_batches()


def _apply_role_tag_filter(role_tag: str | None, conds: list[str], params: list[Any]) -> None:
    rt = (role_tag or "").strip()
    if rt == "__uncategorized__":
        conds.append(
            "p.id IN (SELECT f.photo_id FROM faces f JOIN persons pe ON pe.id=f.person_id "
            "WHERE f.is_background=0 AND TRIM(COALESCE(pe.role_tag, '')) = '')"
        )
    elif rt:
        conds.append(
            "p.id IN (SELECT f.photo_id FROM faces f JOIN persons pe ON pe.id=f.person_id "
            "WHERE f.is_background=0 AND TRIM(COALESCE(pe.role_tag, '')) = ?)"
        )
        params.append(rt)


@router.get("/timeline")
def photo_timeline(
    folder: str = "",
    direct_only: bool = False,
    person_ids: str = "",
    person_mode: Literal["all", "any"] = "all",
    role_tag: str | None = None,
    q: str = "",
    only_raw: bool = False,
) -> dict[str, Any]:
    """Fast year/month photo count summary for quick timeline jump (uses idx_photos_archived_captured)."""
    db = runtime.db
    conds = ["p.archived=0", "length(p.captured_at) >= 7"]
    params: list[Any] = []
    if only_raw:
        conds.append("p.raw_rel_path != ''")
    if folder or direct_only:
        try:
            nas_folders.folder_filter(folder, conds, params, direct_only=direct_only)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    _apply_role_tag_filter(role_tag, conds, params)
    pids = list(dict.fromkeys(s.strip() for s in person_ids.split(",") if s.strip()))
    if len(pids) > 100:
        raise HTTPException(400, "最多同时筛选 100 位人物")
    if pids:
        if person_mode == "any":
            ph = ",".join("?" for _ in pids)
            conds.append(f"p.id IN (SELECT f.photo_id FROM faces f WHERE f.person_id IN ({ph}) AND f.is_background=0)")
            params.extend(pids)
        else:
            for pid in pids:
                conds.append("p.id IN (SELECT f.photo_id FROM faces f WHERE f.person_id=? AND f.is_background=0)")
                params.append(pid)
    add_search_filter(q, conds, params)
    where = " AND ".join(conds)
    cache_key = f"timeline:{where}:{repr(params)}"

    def _query(conn):
        rows = conn.execute(
            f"SELECT substr(p.captured_at, 1, 7) AS ym, COUNT(*) AS c FROM photos p WHERE {where} GROUP BY ym ORDER BY ym DESC",
            tuple(params),
        ).fetchall()
        years: dict[str, dict[str, Any]] = {}
        for ym, cnt in rows:
            ym_s = str(ym or "")
            if len(ym_s) != 7 or ym_s[4] != "-":
                continue
            y, m = ym_s[:4], ym_s[5:7]
            bucket = years.setdefault(y, {"year": y, "count": 0, "months": []})
            bucket["count"] += int(cnt)
            bucket["months"].append({"month": m, "ym": ym_s, "count": int(cnt)})
        return {"years": list(years.values())}

    return db.cached_query(cache_key, _query)


def _encode_cursor(captured_at: str, file_name: str, photo_id: str) -> str:
    raw = json.dumps([captured_at, file_name, photo_id], ensure_ascii=False, separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).decode()


def _decode_cursor(token: str) -> tuple[str, str, str]:
    try:
        data = json.loads(base64.b64decode(token, altchars=b"-_", validate=True).decode())
        if not isinstance(data, list) or len(data) != 3 or not all(isinstance(v, str) for v in data):
            raise ValueError
        if not data[2] or _encode_cursor(*data) != token:
            raise ValueError
        return data[0], data[1], data[2]
    except (ValueError, RecursionError) as exc:
        raise HTTPException(400, "Invalid cursor") from exc


_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)?$")


def _validate_date_param(val: str) -> str:
    s = val.strip()
    if not s:
        return ""
    if not _DATE_RE.match(s):
        raise HTTPException(400, "日期格式无效，请使用 YYYY-MM-DD")
    try:
        datetime.strptime(s[:10], "%Y-%m-%d")
    except ValueError as exc:
        raise HTTPException(400, "日期格式无效，请使用 YYYY-MM-DD") from exc
    return s


@router.get("")
def list_photos(
    batch: str = "",
    person_ids: str = "",
    person_mode: Literal["all", "any"] = "all",
    role_tag: str | None = None,
    folder: str = "",
    direct_only: bool = False,
    q: str = "",
    date_from: str = "",
    date_to: str = "",
    only_raw: bool = False,
    sort: Literal["asc", "desc"] = "asc",
    limit: int = Query(500, ge=1, le=5000),
    offset: int = Query(0, ge=0),
    cursor: str = "",
    include_total: bool = True,
    include_faces: bool = True,
) -> dict[str, Any]:
    db = runtime.db
    conds = ["1=1"]
    params: list[Any] = []

    date_from = _validate_date_param(date_from)
    date_to = _validate_date_param(date_to)

    if batch:
        conds.append("p.batch_name=?")
        params.append(batch)
    if date_from:
        conds.append("p.captured_at >= ?")
        params.append(date_from)
    if date_to:
        conds.append("p.captured_at < date(?, '+1 day')")
        params.append(date_to)
    if only_raw:
        conds.append("p.raw_rel_path != ''")
    if folder or direct_only:
        try:
            nas_folders.folder_filter(folder, conds, params, direct_only=direct_only)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    _apply_role_tag_filter(role_tag, conds, params)
    pids = list(dict.fromkeys(s.strip() for s in person_ids.split(",") if s.strip()))
    if len(pids) > 100:
        raise HTTPException(400, "最多同时筛选 100 位人物")
    if pids:
        if person_mode == "any":
            ph = ",".join("?" for _ in pids)
            conds.append(f"p.id IN (SELECT f.photo_id FROM faces f WHERE f.person_id IN ({ph}) AND f.is_background=0)")
            params.extend(pids)
        else:
            for pid in pids:
                conds.append("p.id IN (SELECT f.photo_id FROM faces f WHERE f.person_id=? AND f.is_background=0)")
                params.append(pid)

    add_search_filter(q, conds, params)
    base_where = " AND ".join(conds)

    boundary = _decode_cursor(cursor) if cursor else None
    total = None
    if include_total:
        args = tuple(params)
        total = db.cached_query(
            repr(("photo_count", base_where, args)),
            lambda conn: conn.execute(
                f"SELECT COUNT(*) FROM photos p WHERE p.archived=0 AND {base_where}", args
            ).fetchone()[0],
            immutable=True,
        )
    tail = "LIMIT ?"
    if boundary:
        op = "<" if sort == "desc" else ">"
        conds.append(f"(p.captured_at, p.file_name, p.id) {op} (?, ?, ?)")
        params.extend(boundary)
    params.append(limit + 1)
    if not cursor and offset:
        tail += " OFFSET ?"
        params.append(offset)
    order = "p.captured_at DESC, p.file_name DESC, p.id DESC" if sort == "desc" else "p.captured_at ASC, p.file_name ASC, p.id ASC"
    outer_order = "page.captured_at DESC, page.file_name DESC, page.id DESC" if sort == "desc" else "page.captured_at ASC, page.file_name ASC, page.id ASC"
    rows = db.fetchall(
        f"""
        WITH page AS MATERIALIZED (
            SELECT p.id, p.captured_at, p.file_name
            FROM photos p
            WHERE p.archived=0 AND {' AND '.join(conds)}
            ORDER BY {order}
            {tail}
        )
        SELECT p.id, p.file_name, p.jpg_rel_path, p.raw_rel_path, p.use_raw, p.batch_name, p.stage, p.tags,
               p.captured_at, p.width, p.height, p.scanned
        FROM page
        CROSS JOIN photos p ON p.id=page.id
        ORDER BY {outer_order}
        """,
        tuple(params),
    )
    has_more = len(rows) > limit
    next_cursor = None
    if has_more:
        rows.pop()
        last = rows[-1]
        next_cursor = _encode_cursor(last["captured_at"] or "", last["file_name"] or "", last["id"])
    if include_faces:
        fmap = db.get_faces_for_photos([r["id"] for r in rows], include_bg=False)
        items = [_photo_summary_dict(r, fmap.get(r["id"], [])) for r in rows]
    else:
        smap = db.get_face_summaries_for_photos([r["id"] for r in rows])
        items = [_photo_summary_dict_fast(r, *smap.get(r["id"], (0, []))) for r in rows]
    return {"total": total, "items": items, "has_more": has_more, "next_cursor": next_cursor}


_MAX_FILE = 25 * 1024 * 1024
_TOO_LARGE = "参考图片不能超过 25 MB"


class _ReferenceForm(MultiPartParser):
    # Starlette normally spools uploads >1 MiB to disk. Keep this route in memory
    # and reject oversize data before UploadFile.write, even for chunked requests.
    spool_max_size = max_file_size = _MAX_FILE + 1
    received = 0

    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        if self._current_part.file is not None:
            self.received += end - start
            if self.received > _MAX_FILE:
                raise MultiPartException(_TOO_LARGE)
        super().on_part_data(data, start, end)


async def _bounded_body(request: Request):
    received = 0
    async for block in request.stream():
        received += len(block)
        if received > _MAX_FILE + 64 * 1024:
            raise MultiPartException(_TOO_LARGE)
        for i in range(0, len(block), 256 * 1024):
            yield block[i:i + 256 * 1024]


def _similar(file: UploadFile, limit: int, minimum: float, folder: str, people: str):
    start = perf_counter()
    db = runtime.db
    settings = config_manager.settings
    if db.library_dir != settings.active_dir:
        raise HTTPException(409, "图库已切换，请重试")
    try:
        indexed, matches = visual_search.search(
            db, False, file.file, limit=limit,
            min_score=minimum, folder=folder, person_ids=people,
        )
        items = []
        if matches:
            ids = [pid for pid, _ in matches]
            placeholders = ",".join("?" for _ in ids)
            rows = db.fetchall(f"SELECT * FROM visible_photos WHERE id IN ({placeholders})", tuple(ids))
            by_id = {row["id"]: row for row in rows}
            faces = db.get_faces_for_photos(ids, include_bg=False)
            for pid, score in matches:
                if pid in by_id:
                    label = "疑似原图" if score >= .88 else "高度相似" if score >= .72 else "相似画面"
                    items.append({**_photo_summary_dict(by_id[pid], faces.get(pid)),
                                  "similarity": score, "match_label": label})
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except sqlite3.ProgrammingError as exc:
        if db is not runtime.db:
            raise HTTPException(409, "图库已切换，请重试") from exc
        raise
    if db is not runtime.db:
        raise HTTPException(409, "图库已切换，请重试")
    return dict(total=len(items), indexed_count=indexed, elapsed_ms=round((perf_counter() - start) * 1000, 1), items=items)


@router.post("/similar", openapi_extra={"requestBody": {"required": True, "content": {
    "multipart/form-data": {"schema": {"type": "object", "required": ["file"],
                                      "properties": {"file": {"type": "string", "format": "binary"}}}}
}}})
async def similar_photos(request: Request, limit: int = Query(30, ge=1, le=100),
                         min_score: float = Query(.45, ge=0, le=1), folder: str = "", person_ids: str = ""):
    if not request.headers.get("content-type", "").lower().startswith("multipart/form-data"):
        raise HTTPException(400, visual_search.INVALID_IMAGE)
    try:
        form = await _ReferenceForm(request.headers, _bounded_body(request), max_files=1, max_fields=4).parse()
    except MultiPartException as exc:
        raise HTTPException(413 if exc.message == _TOO_LARGE else 400, exc.message) from exc
    except ValueError as exc:
        raise HTTPException(400, visual_search.INVALID_IMAGE) from exc
    try:
        file = form.get("file")
        if not isinstance(file, UploadFile) or not file.size:
            raise HTTPException(400, visual_search.INVALID_IMAGE)
        try:
            limit = int(form.get("limit", limit))
            min_score = float(form.get("min_score", min_score))
            folder = str(form.get("folder", folder))
            person_ids = str(form.get("person_ids", person_ids))
            if not 1 <= limit <= 100 or not 0 <= min_score <= 1 or person_ids.count(",") > 99:
                raise ValueError
        except (TypeError, ValueError):
            raise HTTPException(400, "请检查搜索范围、数量和相似度")
        return await run_in_threadpool(_similar, file, limit, min_score, folder, person_ids)
    finally:
        await form.close()


@router.post("/analyze-pending")
def start_analyze_pending() -> dict[str, Any]:
    """Resume Phase-2 background face analysis for unanalyzed NAS photos."""
    settings = config_manager.settings
    if settings.is_readonly:
        raise HTTPException(403, "仅 NAS 维护端支持后台人脸分析")

    def work(job: Any, cancel_ev: threading.Event) -> dict[str, Any]:
        rows = runtime.db.fetchall(
            "SELECT id, file_name FROM visible_photos WHERE scanned=0 ORDER BY captured_at ASC, file_name ASC"
        )
        total = len(rows)
        if total == 0:
            job_manager.update(
                job,
                0,
                0,
                "所有照片已完成人脸分析",
                result={"phase": "done", "analyzed": 0, "pending_analysis": 0},
            )
            return {"phase": "done", "analyzed": 0, "failed": 0, "pending_analysis": 0, "errors": []}
        analyzed = 0
        faces_found = 0
        errors: list[str] = []
        tasks = _run_analyze_batch([r["id"] for r in rows], cancel_ev)
        for idx, (row, analyze) in enumerate(zip(rows, tasks), start=1):
            if cancel_ev.is_set():
                break
            job_manager.update(
                job,
                idx - 1,
                total,
                f"后台人脸识别 ({idx}/{total}) · {row['file_name']}",
                result={"phase": "analyzing", "analyzed": analyzed, "pending_analysis": total - analyzed},
            )
            try:
                faces_found += analyze()
                analyzed += 1
                runtime.db.resolve_issue(photo_id=row["id"])
            except FaceModelUnavailable as exc:
                prow = runtime.db.fetchone("SELECT jpg_rel_path, raw_rel_path FROM visible_photos WHERE id=?", (row["id"],))
                issue_tracker.record_analysis_failure(runtime.db, prow, row["id"], row["file_name"], exc, Path(config_manager.settings.photo_root))
                errors.append(str(exc))
                break
            except Exception as exc:
                errors.append(f"{row['file_name']}: {exc}")
                prow = runtime.db.fetchone("SELECT jpg_rel_path, raw_rel_path FROM visible_photos WHERE id=?", (row["id"],))
                issue_tracker.record_analysis_failure(
                    runtime.db, prow, row["id"], row["file_name"], exc, Path(config_manager.settings.photo_root)
                )
        from .people import consume_deferred_learning

        learning_stats: dict[str, Any] = {}
        deferred = not cancel_ev.is_set() and consume_deferred_learning(runtime.library_dir)
        if (analyzed > 0 or deferred) and not cancel_ev.is_set():
            job_manager.update(
                job,
                analyzed,
                total,
                "正在自动归类与分组人物…",
                result={"phase": "classifying", "analyzed": analyzed, "pending_analysis": max(0, total - analyzed)},
            )
            if not cancel_ev.is_set():
                learning_stats = face_learner_scheduler.run_exclusive(runtime.db, config_manager.settings, cancel_ev=cancel_ev)
                if not cancel_ev.is_set() and consume_deferred_learning(runtime.library_dir):
                    face_learner_scheduler.schedule(runtime.db, config_manager.settings)
        remaining = max(0, total - analyzed)
        job_manager.update(
            job,
            analyzed,
            total,
            f"后台人脸分析完成：已识别 {analyzed} 张，检测到 {faces_found} 张人脸",
            result={"phase": "done", "analyzed": analyzed, "pending_analysis": remaining},
        )
        return {
            "phase": "done",
            "analyzed": analyzed,
            "faces_found": faces_found,
            "failed": len(errors),
            "pending_analysis": remaining,
            "errors": errors[:10],
            "learning": learning_stats,
        }

    job = job_manager.start("analyze", work, "准备开始后台人脸识别…")
    return job.model_dump()


@router.get("/{photo_id}")
def get_photo(photo_id: str, include_bg: bool = False) -> dict[str, Any]:
    db = runtime.db
    row = db.fetchone("SELECT * FROM visible_photos WHERE id=?", (photo_id,))
    if not row:
        raise HTTPException(404, "照片不存在")
    fmap = db.get_faces_for_photos([photo_id], include_bg=include_bg)
    return _photo_summary_dict(row, fmap.get(photo_id, []))


@router.post("/{photo_id}/reveal")
def reveal_photo_in_folder(photo_id: str) -> dict[str, Any]:
    """Open Windows Explorer directly to the photo's NAS folder with the original file selected."""
    settings = config_manager.settings
    db = runtime.db
    row = db.fetchone("SELECT * FROM visible_photos WHERE id=?", (photo_id,))
    if not row or db.library_dir != settings.active_dir:
        raise HTTPException(404, "照片不存在")
    try:
        src = indexed_source(Path(settings.photo_root), row)
    except (ValueError, KeyError, TypeError, IndexError) as exc:
        raise HTTPException(403, "原片路径或索引签名无效") from exc
    except OSError as exc:
        raise HTTPException(404, f"原片暂时不可用，请检查 NAS 连接或原片位置：{exc}") from exc
    if settings is not config_manager.settings or not src.is_file():
        raise HTTPException(404, "找不到原片文件，请检查 NAS 连接或原片是否已移动")
    try:
        reveal_in_explorer(src)
    except OSError as exc:
        raise HTTPException(500, f"无法打开文件资源管理器：{exc}") from exc
    return {"revealed": str(src), "folder": str(src.parent), "file_name": src.name}


@router.get("/{photo_id}/thumb")
def get_thumb(photo_id: str, request: Request) -> Response:
    db = runtime.db
    row = db.fetchone("SELECT thumb_rel_path FROM visible_photos WHERE id=?", (photo_id,))
    if not row:
        raise HTTPException(404, "缩略图不存在")
    return media_response(request, db, "thumb-" + photo_id, row["thumb_rel_path"])


@router.get("/{photo_id}/preview")
def get_preview(
    photo_id: str,
    request: Request,
    max_side: int = Query(1800, ge=320, le=3200),
) -> Response:
    db = runtime.db
    row = db.fetchone("SELECT * FROM visible_photos WHERE id=?", (photo_id,))
    if not row:
        raise HTTPException(404, "照片不存在")
    key = f"{photo_id}:{row.get('source_signature','')}:{'raw' if row.get('use_raw') else 'jpg'}"
    etag = f'"{hashlib.blake2b(f"{key}:{max_side}".encode(), digest_size=12).hexdigest()}"'
    headers = {"ETag": etag, "Cache-Control": "private, max-age=60"}
    cached = preview_cache.get_cached_jpeg(key, max_side=max_side, quality=88)
    is_unc = config_manager.settings.photo_root.strip().startswith("\\\\")
    # For SMB/UNC shares (or conditional ETag revalidation), serve warm L1 cache without extra SMB roundtrips.
    if cached is not None and (is_unc or request.headers.get("if-none-match") == etag):
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers=headers)
        return Response(content=cached, media_type="image/jpeg", headers=headers)
    src = resolve_source_path(row)
    payload = preview_cache.get_or_encode_jpeg(
        key, src, max_side=max_side, quality=88,
        orig_w=int(row.get("width") or 0), orig_h=int(row.get("height") or 0))
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return Response(content=payload, media_type="image/jpeg", headers=headers)


@router.post("/import")
def start_import_folder(req: ImportRequest) -> dict[str, Any]:
    settings = config_manager.settings
    if settings.is_readonly:
        raise HTTPException(403, "仅 NAS 维护端可建立索引")
    if req.import_mode not in (None, "index"):
        raise HTTPException(400, "维护端只建立索引，不能复制或移动原片")
    folder = Path(req.folder_path)
    root = Path(settings.photo_root)
    try:
        scope = nas_folders.read_scope(runtime.db)
        targets = nas_folders.scan_paths(settings, folder, scope)
        ignored = {root / f for f in scope.get("excluded", [])}
    except (OSError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc
    if not folder.exists() or not folder.is_dir():
        raise HTTPException(400, f"目录不存在: {req.folder_path}")

    parsed_name, _ = parse_event_folder(str(folder))
    batch_name = req.batch_name.strip() or parsed_name

    def work(job: Any, cancel_ev: threading.Event) -> dict[str, Any]:
        job_manager.update(job, 0, 0, f"正在扫描目录 {folder.name}...")
        stamps: dict[Path, tuple[int, int]] = {}
        pairs = [
            pair
            for target in targets
            for pair in scan_folder_pairs(
                target,
                recursive=req.recursive,
                excluded=Path(settings.index_share),
                cancel=cancel_ev,
                ignored=ignored,
                stamps=stamps,
            )
        ]
        total = len(pairs)
        imported = 0
        skipped = 0
        errors: list[str] = []
        touched: set[str] = set()
        seen: set[str] = set()
        changed: set[str] = set()
        pending_scan: list[tuple[str, str]] = []
        hidden = 0

        if targets and all(t != root for t in targets):
            prev_rows: list[dict[str, Any]] = []
            for t in targets:
                pref = t.relative_to(root).as_posix() + "/"
                upper = pref[:-1] + "0"
                prev_rows.extend(
                    runtime.db.fetchall(
                        """SELECT id,jpg_rel_path,raw_rel_path,source_signature,scanned,batch_name
                           FROM photos INDEXED BY idx_photos_archived_reldir
                           WHERE archived=0 AND rel_dir >= ? COLLATE NOCASE AND rel_dir < ? COLLATE NOCASE""",
                        (pref, upper),
                    )
                )
        else:
            prev_rows = runtime.db.fetchall(
                "SELECT id,jpg_rel_path,raw_rel_path,source_signature,scanned,batch_name FROM visible_photos"
            )
        previous = {(r["jpg_rel_path"], r["raw_rel_path"]): r for r in prev_rows}
        pending_writes: list[tuple[Any, ...]] = []
        staged_ids: set[str] = set()

        def _commit_pending_item(item: tuple[Any, ...]) -> None:
            nonlocal imported, skipped
            _, _, _, pid, item_fname, item_event, item_is_new, item_needs_scan, _, _ = item
            touched.add(item_event)
            seen.add(pid)
            changed.add(pid)
            if item_is_new:
                imported += 1
            else:
                skipped += 1
            if item_needs_scan:
                pending_scan.append((pid, item_fname))

        def _flush_pending_safe() -> None:
            if not pending_writes:
                return
            batch = list(pending_writes)
            pending_writes.clear()
            staged_ids.clear()
            try:
                _flush_phase1_batch(runtime.db, list(batch))
                for item in batch:
                    _commit_pending_item(item)
            except Exception:
                # Isolate any single bad photo by retrying each entry in its own transaction
                for item in batch:
                    _, _, _, _, item_fname, _, _, _, item_jpg, item_raw = item
                    try:
                        _flush_phase1_batch(runtime.db, [item])
                        _commit_pending_item(item)
                    except Exception as item_exc:
                        errors.append(f"{item_fname}: {item_exc}")
                        issue_tracker.record_import_failure(runtime.db, root, item_jpg, item_raw, item_exc)

        for idx, (jpg_p, raw_p) in enumerate(pairs, start=1):
            if cancel_ev.is_set():
                break
            fname = (jpg_p or raw_p).name  # type: ignore
            paths = (jpg_p, raw_p)
            has_all_stamps = all((p is None or p in stamps) for p in paths)
            pair_stamp = (
                json.dumps([list(stamps[p]) if p is not None else None for p in paths], separators=(",", ":"))
                if has_all_stamps
                else None
            )
            known = previous.get(tuple(p.relative_to(root).as_posix() if p else "" for p in paths))
            if known and pair_stamp is not None and known["source_signature"] == pair_stamp:
                seen.add(known["id"])
                touched.add(known["batch_name"])
                skipped += 1
                if not known["scanned"]:
                    pending_scan.append((known["id"], fname))
                if idx % 512 == 0:
                    job_manager.update(job, idx, total, f"阶段 1/2 核对目录 ({idx}/{total})")
                continue
            job_manager.update(
                job,
                idx - 1,
                total,
                f"阶段 1/2 导入与缩略图 ({idx}/{total}) · {fname}",
                result={
                    "phase": "indexing",
                    "indexed": imported,
                    "skipped": skipped,
                    "total_pairs": total,
                    "analyzed": 0,
                    "pending_analysis": len(pending_scan),
                },
            )
            try:
                event = batch_name
                if not req.batch_name.strip():
                    relative = (jpg_p or raw_p).parent.relative_to(root)  # type: ignore
                    event = relative.as_posix() if relative.parts else (root.name or root.drive.split("\\")[-1] or "图库根目录")
                photo_id, is_new, needs_scan = _index_nas_pair_fast(
                    jpg_p, raw_p, event, changed, folder, pair_stamp, pending_writes, staged_ids,
                    1 if imported == 0 else 64, _flush_pending_safe,
                )
                if not is_new:
                    touched.add(event)
                    seen.add(photo_id)
                    skipped += 1
                    if needs_scan:
                        pending_scan.append((photo_id, fname))
                    primary_p = jpg_p if jpg_p is not None else raw_p
                    if primary_p is not None:
                        try:
                            runtime.db.resolve_issue(rel_path=primary_p.relative_to(root).as_posix(),
                                                     photo_id=photo_id, import_only=needs_scan)
                        except ValueError:
                            pass
            except Exception as exc:
                errors.append(f"{fname}: {exc}")
                issue_tracker.record_import_failure(runtime.db, root, jpg_p, raw_p, exc)

        _flush_pending_safe()

        if req.recursive and not errors and not cancel_ev.is_set():
            for target in targets:
                nas_folders.check_directory(root, Path(settings.index_share), target)
            hidden = nas_folders.archive_missing(runtime.db, targets, root, seen, cancel_ev)
        if seen:
            runtime.db.execute("DELETE FROM nas_state WHERE key='empty_removal'")

        analyzed = 0
        if req.run_face_scan and not cancel_ev.is_set():
            analyze_list = list(dict(pending_scan).items())
            need = len(analyze_list)
            tasks = _run_analyze_batch([pid for pid, _ in analyze_list], cancel_ev)
            for idx, ((pid, fname), analyze) in enumerate(zip(analyze_list, tasks), start=1):
                if cancel_ev.is_set():
                    break
                job_manager.update(
                    job,
                    idx - 1,
                    need,
                    f"阶段 2/2 后台人脸识别 ({idx}/{need}) · {fname}",
                    result={
                        "phase": "analyzing",
                        "indexed": imported,
                        "skipped": skipped,
                        "total_pairs": total,
                        "analyzed": analyzed,
                        "pending_analysis": max(0, need - analyzed),
                    },
                )
                try:
                    analyze()
                    analyzed += 1
                    changed.add(pid)
                    runtime.db.resolve_issue(photo_id=pid)
                except FaceModelUnavailable as exc:
                    prow = runtime.db.fetchone("SELECT jpg_rel_path, raw_rel_path FROM visible_photos WHERE id=?", (pid,))
                    issue_tracker.record_analysis_failure(runtime.db, prow, pid, fname, exc, root)
                    errors.append(str(exc))
                    break
                except Exception as exc:
                    errors.append(f"{fname}: {exc}")
                    prow = runtime.db.fetchone("SELECT jpg_rel_path, raw_rel_path FROM visible_photos WHERE id=?", (pid,))
                    issue_tracker.record_analysis_failure(runtime.db, prow, pid, fname, exc, root)

        from .people import consume_deferred_learning

        learning_stats: dict[str, Any] = {}
        deferred = not cancel_ev.is_set() and consume_deferred_learning(runtime.library_dir)
        if not cancel_ev.is_set() and (hidden or analyzed or deferred or (changed and req.run_face_scan)):
            job_manager.update(
                job,
                total,
                total,
                "正在自动归类与分组人物…",
                result={"phase": "classifying", "indexed": imported, "analyzed": analyzed},
            )
            if not cancel_ev.is_set():
                learning_stats = face_learner_scheduler.run_exclusive(runtime.db, config_manager.settings, cancel_ev=cancel_ev)
                if not cancel_ev.is_set() and consume_deferred_learning(runtime.library_dir):
                    face_learner_scheduler.schedule(runtime.db, config_manager.settings)

        remaining = int((runtime.db.fetchone("SELECT COUNT(*) AS c FROM photos WHERE archived=0 AND scanned=0") or {"c": 0})["c"])
        job_manager.update(
            job,
            total,
            total,
            f"完成：新增 {imported} 张，复用 {skipped} 张，已识别人脸 {analyzed} 张",
            result={"phase": "done", "indexed": imported, "analyzed": analyzed, "pending_analysis": remaining},
        )
        return {
            "phase": "done",
            "imported": imported,
            "skipped": skipped,
            "analyzed": analyzed,
            "archived": hidden,
            "pending_analysis": remaining,
            "failed": len(errors),
            "errors": errors[:10],
            "batch_name": next(iter(touched)) if len(touched) == 1 else "",
            "learning": learning_stats,
        }

    job = job_manager.start("import", work, f"开始扫描 {batch_name}")
    return job.model_dump()


class ExportPhotoRequest(ExportRequest):
    role_tag: str | None = None


def _validate_export_filters(req: ExportPhotoRequest) -> None:
    if req.folder:
        nas_folders.relative_folder(Path(), req.folder)
    validate_export_date(req.date_from)
    validate_export_date(req.date_to)
    clean_pids = list(dict.fromkeys(s.strip() for s in (req.person_ids or []) if s and s.strip()))
    if len(clean_pids) > 100:
        raise ValueError("最多同时筛选 100 位人物")


@router.post("/export/estimate")
def estimate_export_photos(req: ExportPhotoRequest) -> dict[str, Any]:
    try:
        _validate_export_filters(req)
        return estimate_export(runtime.db, req)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/export")
def start_export(req: ExportPhotoRequest) -> dict[str, Any]:
    try:
        _validate_export_filters(req)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if not req.output_dir.strip():
        raise HTTPException(400, "请指定导出目录")

    photo_root = Path(config_manager.settings.photo_root)
    output = Path(req.output_dir)
    share = Path(config_manager.settings.index_share)
    if not photo_root.is_absolute() or not share.is_absolute():
        raise HTTPException(400, "请先配置共享目录")
    if not output.is_absolute() or ".." in output.parts:
        raise HTTPException(400, "请指定完整导出路径")
    if any(output.is_relative_to(p) or output.resolve().is_relative_to(p.resolve()) for p in (photo_root, share)):
        raise HTTPException(400, "请在 NAS 图库以外选择导出目录")

    def work(job: Any, cancel_ev: threading.Event) -> dict[str, Any]:
        return export_photos(
            runtime.db,
            req,
            cancel=cancel_ev,
            progress_cb=lambda c, t, m: job_manager.update(job, c, t, m),
        )

    job = job_manager.start("export", work, "准备导出原片...")
    return job.model_dump()


@router.delete("/{photo_id}")
def delete_photo(photo_id: str) -> dict[str, Any]:
    if config_manager.settings.is_readonly:
        raise HTTPException(403, "只读模式无法删除照片索引")
    if not face_learner_scheduler.stop_for(runtime.library_dir, timeout=10.0):
        raise HTTPException(409, "后台人脸学习尚未停止，请稍后再删除照片")
    db = runtime.db
    discard: set[Path] = set()
    with db.transaction() as conn:
        if conn.execute("SELECT 1 FROM photos WHERE id=?", (photo_id,)).fetchone():
            nas_folders.purge_photos(conn, db, [(photo_id,)], discard, now_iso())
    nas_folders.cleanup_cache(db, discard)
    preview_cache.clear()
    return {"deleted": photo_id}
