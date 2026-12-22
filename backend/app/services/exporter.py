from __future__ import annotations

import json
import os
import re
import shutil
import stat
import tempfile
import threading
from collections import OrderedDict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime
from pathlib import Path
from typing import Any

from ..config import config_manager
from ..database import Database, add_search_filter
from ..models import ExportRequest
from .catalog import indexed_source
from .library import replace_with_retry, safe_filename
from .nas_folders import folder_filter

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)?$")
_MAX_PERSON_IDS = 100
_EXPORT_DIRS_LOCK = threading.Lock()
_RECENT_EXPORT_DIRS: OrderedDict[Path, None] = OrderedDict()
_MAX_RECENT_EXPORT_DIRS = 64


def register_export_dir(path: Path) -> None:
    """Remember a recent export directory so POST /api/system/open-folder may open only authorized targets."""
    try:
        resolved = path.resolve(strict=False)
    except OSError:
        return
    with _EXPORT_DIRS_LOCK:
        _RECENT_EXPORT_DIRS[resolved] = None
        _RECENT_EXPORT_DIRS.move_to_end(resolved)
        while len(_RECENT_EXPORT_DIRS) > _MAX_RECENT_EXPORT_DIRS:
            _RECENT_EXPORT_DIRS.popitem(last=False)


def _is_reparse(path: Path) -> bool:
    try:
        st = path.lstat()
    except OSError:
        return False
    return bool(
        stat.S_ISLNK(st.st_mode)
        or getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


def is_allowed_export_dir(path: Path) -> bool:
    """Return True iff path resolves equal to or inside a recently created export directory without reparse jumps."""
    if _is_reparse(path):
        return False
    try:
        resolved = path.resolve(strict=True)
    except OSError:
        return False
    with _EXPORT_DIRS_LOCK:
        allowed = list(_RECENT_EXPORT_DIRS.keys())
    for base in allowed:
        try:
            if resolved != base and not resolved.is_relative_to(base):
                continue
            # Also verify lexical components under base contain no symlinks / junctions.
            try:
                rel = path.relative_to(base)
                cur = base
                for part in rel.parts:
                    cur = cur / part
                    if _is_reparse(cur):
                        return False
            except ValueError:
                pass
            return True
        except ValueError:
            continue
    return False


def validate_export_date(val: str) -> str:
    s = (val or "").strip()
    if not s:
        return ""
    if not _DATE_RE.match(s):
        raise ValueError("日期格式无效，请使用 YYYY-MM-DD")
    try:
        datetime.strptime(s[:10], "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError("日期格式无效，请使用 YYYY-MM-DD") from exc
    return s


def resolve_source_path(photo: dict[str, Any]) -> Path:
    return indexed_source(Path(config_manager.settings.photo_root), photo)


def _selected_components(photo: dict[str, Any], file_format: str) -> list[tuple[int, str]]:
    comps: list[tuple[int, str]] = []
    if file_format in ("both", "jpg") and photo.get("jpg_rel_path"):
        comps.append((0, photo["jpg_rel_path"]))
    if file_format in ("both", "raw") and photo.get("raw_rel_path"):
        comps.append((1, photo["raw_rel_path"]))
    return comps


def _unique_dest_paths(folder: Path, src_files: list[Path]) -> list[Path]:
    folder.mkdir(parents=True, exist_ok=True)
    number = 0
    while True:
        suffix = f"_{number}" if number else ""
        paths = [folder / (src.stem + suffix + src.suffix) for src in src_files]
        if not any(path.exists() for path in paths):
            return paths
        number += 1


def _copy_originals(
    photo: dict[str, Any],
    folder: Path,
    *,
    file_format: str = "both",
    local_sources: list[Path] | None = None,
    use_hardlinks: bool = False,
    photo_root: Path | None = None,
    resolved_root: Path | None = None,
    dest_lock: threading.Lock | None = None,
) -> tuple[int, list[Path]]:
    """Export original JPG/RAW byte-for-byte. Reuses local copies for multi-person folders to avoid repeat SMB reads."""
    def _reserve_paths(src_files: list[Path]) -> list[Path]:
        if dest_lock is not None:
            with dest_lock:
                paths = _unique_dest_paths(folder, src_files)
                created: list[Path] = []
                try:
                    for p in paths:
                        p.touch(exist_ok=False)
                        created.append(p)
                except BaseException:
                    for p in created:
                        try:
                            p.unlink(missing_ok=True)
                        except OSError:
                            pass
                    raise
                return paths
        return _unique_dest_paths(folder, src_files)

    if local_sources is not None:
        paths = _reserve_paths(local_sources)
        staged_pairs: list[tuple[Path, Path]] = []
        replaced_dests: list[Path] = []
        committed = False
        try:
            for src, dest in zip(local_sources, paths):
                with tempfile.NamedTemporaryFile(dir=folder, prefix=".npc-", suffix=".tmp", delete=False) as tf:
                    tmp_path = Path(tf.name)
                staged_pairs.append((tmp_path, dest))
                if use_hardlinks:
                    try:
                        tmp_path.unlink(missing_ok=True)
                        os.link(src, tmp_path)
                    except OSError:
                        shutil.copy2(src, tmp_path)
                else:
                    shutil.copy2(src, tmp_path)
            for tmp_path, dest in staged_pairs:
                replace_with_retry(tmp_path, dest)
                replaced_dests.append(dest)
            committed = True
        finally:
            for tmp_path, _ in staged_pairs:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
            if not committed:
                for p in (paths if dest_lock is not None else replaced_dests):
                    try:
                        p.unlink(missing_ok=True)
                    except OSError:
                        pass
        return len(paths), paths

    root = photo_root if photo_root is not None else Path(config_manager.settings.photo_root)
    comps = _selected_components(photo, file_format)
    if not comps:
        return 0, []
    files = [(i, indexed_source(root, photo, component=i, resolved_root=resolved_root)) for i, _ in comps]
    paths = _reserve_paths([src for _, src in files])
    staged_pairs = []
    replaced_dests = []
    committed = False
    try:
        for (i, src), dest in zip(files, paths):
            with tempfile.NamedTemporaryFile(dir=folder, prefix=".npc-", suffix=".tmp", delete=False) as tf:
                tmp_path = Path(tf.name)
            staged_pairs.append((tmp_path, dest))
            shutil.copyfile(src, tmp_path)
            indexed_source(root, photo, component=i, resolved_root=resolved_root)
        for tmp_path, dest in staged_pairs:
            replace_with_retry(tmp_path, dest)
            replaced_dests.append(dest)
        committed = True
    finally:
        for tmp_path, _ in staged_pairs:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        if not committed:
            for p in (paths if dest_lock is not None else replaced_dests):
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass
    return len(files), paths


def _query_export_rows(
    db: Database,
    req: ExportRequest,
    cols: str = "p.*",
    *,
    ordered: bool = True,
) -> list[dict[str, Any]]:
    conds = ["1=1"]
    params: list[Any] = []
    add_search_filter(req.q, conds, params)
    if req.folder or req.direct_only:
        folder_filter(req.folder, conds, params, direct_only=bool(req.direct_only))
    date_from = validate_export_date(req.date_from)
    date_to = validate_export_date(req.date_to)
    if date_from:
        conds.append("p.captured_at >= ?")
        params.append(date_from)
    if date_to:
        conds.append("p.captured_at < date(?, '+1 day')")
        params.append(date_to)
    if req.only_raw:
        conds.append("p.raw_rel_path != ''")
    if req.batch_name:
        conds.append("p.batch_name=?")
        params.append(req.batch_name)
    role_tag = (getattr(req, "role_tag", None) or "").strip()
    if role_tag == "__uncategorized__":
        conds.append(
            "p.id IN (SELECT f.photo_id FROM faces f JOIN persons pe ON pe.id=f.person_id "
            "WHERE f.is_background=0 AND TRIM(COALESCE(pe.role_tag, '')) = '')"
        )
    elif role_tag:
        conds.append(
            "p.id IN (SELECT f.photo_id FROM faces f JOIN persons pe ON pe.id=f.person_id "
            "WHERE f.is_background=0 AND TRIM(COALESCE(pe.role_tag, '')) = ?)"
        )
        params.append(role_tag)
    clean_pids = list(dict.fromkeys(s.strip() for s in (req.person_ids or []) if s and s.strip()))
    if len(clean_pids) > _MAX_PERSON_IDS:
        raise ValueError(f"最多同时筛选 {_MAX_PERSON_IDS} 位人物")
    if clean_pids:
        if req.person_mode == "any":
            ph = ",".join("?" for _ in clean_pids)
            conds.append(f"p.id IN (SELECT f.photo_id FROM faces f WHERE f.person_id IN ({ph}) AND f.is_background=0)")
            params.extend(clean_pids)
        else:
            for pid in clean_pids:
                conds.append("p.id IN (SELECT f.photo_id FROM faces f WHERE f.person_id=? AND f.is_background=0)")
                params.append(pid)

    order_sql = " ORDER BY p.captured_at ASC, p.file_name ASC, p.id" if ordered else ""
    if req.photo_ids:
        unique_ids = list(dict.fromkeys(req.photo_ids))
        if len(unique_ids) <= 900:
            ph = ",".join("?" for _ in unique_ids)
            all_conds = [*conds, f"p.id IN ({ph})"]
            return db.fetchall(
                f"SELECT {cols} FROM visible_photos p WHERE {' AND '.join(all_conds)}{order_sql}",
                tuple([*params, *unique_ids]),
            )
        rows: list[dict[str, Any]] = []
        base_where = " AND ".join(conds)
        for start in range(0, len(unique_ids), 900):
            chunk = unique_ids[start : start + 900]
            ph = ",".join("?" for _ in chunk)
            rows.extend(
                db.fetchall(
                    f"SELECT {cols} FROM visible_photos p WHERE {base_where} AND p.id IN ({ph})",
                    tuple([*params, *chunk]),
                )
            )
        if ordered:
            rows.sort(key=lambda r: (str(r.get("captured_at") or ""), str(r.get("file_name") or ""), str(r["id"])))
        return rows

    return db.fetchall(
        f"SELECT {cols} FROM visible_photos p WHERE {' AND '.join(conds)}{order_sql}",
        tuple(params),
    )


def _query_export_photos(db: Database, req: ExportRequest) -> list[dict[str, Any]]:
    return _query_export_rows(db, req, "p.*", ordered=True)


def _person_group_filters(req: ExportRequest) -> tuple[list[str], str]:
    """When grouping by person under a person/category filter, default to target persons only unless group_by_all_persons is True."""
    if getattr(req, "group_by_all_persons", False):
        return [], ""
    clean_pids = list(dict.fromkeys(s.strip() for s in (req.person_ids or []) if s and s.strip()))
    role_tag = (getattr(req, "role_tag", None) or "").strip()
    return clean_pids, role_tag


def _build_person_scope_clause(person_ids: list[str], role_tag: str) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if person_ids:
        ph = ",".join("?" for _ in person_ids)
        clauses.append(f"f.person_id IN ({ph})")
        params.extend(person_ids)
    if role_tag == "__uncategorized__":
        clauses.append("TRIM(COALESCE(pe.role_tag, '')) = ''")
    elif role_tag:
        clauses.append("TRIM(COALESCE(pe.role_tag, '')) = ?")
        params.append(role_tag)
    if not clauses:
        return "", []
    if len(clauses) == 1:
        return f" AND {clauses[0]}", params
    return f" AND ({' OR '.join(clauses)})", params


def _named_person_counts(
    db: Database,
    photo_ids: list[str],
    person_ids: list[str] | None = None,
    role_tag: str = "",
) -> dict[str, int]:
    """Compute distinct named foreground person count per photo via SQL GROUP BY without loading face dicts."""
    if not photo_ids:
        return {}
    scope_sql, scope_params = _build_person_scope_clause(person_ids or [], role_tag)
    counts: dict[str, int] = {}
    if len(photo_ids) <= 2000:
        for start in range(0, len(photo_ids), 900):
            chunk = photo_ids[start : start + 900]
            ph = ",".join("?" for _ in chunk)
            for row in db.fetchall(
                f"""SELECT f.photo_id, COUNT(DISTINCT pe.name) AS c
                    FROM faces f
                    JOIN persons pe ON pe.id = f.person_id
                    WHERE f.is_background = 0 AND f.photo_id IN ({ph}) AND pe.name != ''{scope_sql}
                    GROUP BY f.photo_id""",
                tuple([*chunk, *scope_params]),
            ):
                counts[row["photo_id"]] = int(row["c"] or 0)
        return counts
    for row in db.fetchall(
        f"""SELECT f.photo_id, COUNT(DISTINCT pe.name) AS c
            FROM faces f INDEXED BY idx_faces_person_bg_photo
            JOIN persons pe ON pe.id = f.person_id
            WHERE f.is_background = 0 AND f.person_id IS NOT NULL AND pe.name != ''{scope_sql}
            GROUP BY f.photo_id""",
        tuple(scope_params),
    ):
        counts[row["photo_id"]] = int(row["c"] or 0)
    return counts


def estimate_export(db: Database, req: ExportRequest) -> dict[str, Any]:
    """Estimate export photo count, file count, disk space bytes (from DB source_signature, zero SMB I/O) and free space."""
    photos = _query_export_rows(db, req, "p.id, p.jpg_rel_path, p.raw_rel_path, p.source_signature", ordered=False)
    group_pids, group_role = _person_group_filters(req)
    person_counts = _named_person_counts(db, [p["id"] for p in photos], group_pids, group_role) if req.group_by_person else {}
    total_files = 0
    estimated_bytes = 0
    skipped_format = 0
    for photo in photos:
        comps = _selected_components(photo, req.file_format)
        if not comps:
            skipped_format += 1
            continue
        folder_mult = max(1, person_counts.get(photo["id"], 0)) if req.group_by_person else 1
        total_files += len(comps) * folder_mult
        size_mult = 1 if req.use_hardlinks else folder_mult
        try:
            stamps = json.loads(photo.get("source_signature") or "[]")
        except (TypeError, ValueError):
            stamps = []
        if isinstance(stamps, list) and len(stamps) == 2:
            for comp_idx, _ in comps:
                entry = stamps[comp_idx]
                if isinstance(entry, list) and entry and isinstance(entry[0], int):
                    estimated_bytes += entry[0] * size_mult
    free_bytes: int | None = None
    fits = True
    out_str = req.output_dir.strip()
    if out_str:
        probe = Path(out_str)
        while not probe.exists() and probe.parent != probe:
            probe = probe.parent
        try:
            free_bytes = shutil.disk_usage(probe).free
            fits = free_bytes > estimated_bytes + 128 * 1024 * 1024
        except OSError:
            free_bytes = None
    return {
        "photo_count": len(photos),
        "eligible_photos": len(photos) - skipped_format,
        "skipped_format": skipped_format,
        "file_count": total_files,
        "estimated_bytes": estimated_bytes,
        "free_bytes": free_bytes,
        "fits": fits,
        "use_hardlinks": bool(req.use_hardlinks),
    }


def _photo_person_names(
    db: Database,
    photo_ids: list[str],
    person_ids: list[str] | None = None,
    role_tag: str = "",
) -> dict[str, list[str]]:
    """Fetch only distinct named foreground person names per photo in 500-photo chunks."""
    if not photo_ids:
        return {}
    scope_sql, scope_params = _build_person_scope_clause(person_ids or [], role_tag)
    names_map: dict[str, set[str]] = {}
    for start in range(0, len(photo_ids), 500):
        chunk = photo_ids[start : start + 500]
        ph = ",".join("?" for _ in chunk)
        for row in db.fetchall(
            f"""SELECT DISTINCT f.photo_id, pe.name AS person_name
                FROM faces f
                JOIN persons pe ON pe.id = f.person_id
                WHERE f.is_background = 0 AND f.photo_id IN ({ph}) AND pe.name != ''{scope_sql}""",
            tuple([*chunk, *scope_params]),
        ):
            names_map.setdefault(row["photo_id"], set()).add(row["person_name"])
    return {pid: sorted(names) for pid, names in names_map.items()}


def export_photos(
    db: Database,
    req: ExportRequest,
    progress_cb: Any = None,
    cancel: Any = None,
) -> dict[str, Any]:
    photo_root = Path(config_manager.settings.photo_root)
    photos = _query_export_photos(db, req)
    if not photos:
        return {
            "exported": 0,
            "exported_photos": 0,
            "skipped_format": 0,
            "failed": 0,
            "failed_photo_ids": [],
            "output_dir": "",
            "all_errors": [],
            "errors": ["没有符合导出条件的照片"],
        }

    ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    dest_root = Path(req.output_dir) / f"NasPhotoCatalog_导出_{ts}"
    dest_root.mkdir(parents=True, exist_ok=False)
    register_export_dir(dest_root)

    # Lightweight SQL query fetching only (photo_id, person_name) in 500-photo chunks (skip when not grouping!).
    group_pids, group_role = _person_group_filters(req)
    person_names_map = _photo_person_names(db, [p["id"] for p in photos], group_pids, group_role) if req.group_by_person else {}
    try:
        resolved_root: Path | None = photo_root.resolve(strict=True)
    except OSError:
        resolved_root = None

    exported = 0
    exported_photos = 0
    skipped_format = 0
    errors: list[str] = []
    failed_photo_ids: list[str] = []
    dest_lock = threading.Lock()

    def _export_one(photo: dict[str, Any], use_lock: bool) -> tuple[int, int, str | None, str, bool]:
        if cancel is not None and cancel.is_set():
            return 0, 0, None, photo["id"], True
        all_written: list[Path] = []
        try:
            rel = (photo.get("jpg_rel_path") or photo.get("raw_rel_path") or "").replace("\\", "/")
            rel_parts = [safe_filename(part, "dir") for part in rel.split("/")[:-1] if part and part not in (".", "..")]
            rel_sub = Path(*rel_parts) if (req.preserve_structure and rel_parts) else Path()

            folders = [dest_root / rel_sub]
            if req.group_by_person:
                person_names = person_names_map.get(photo["id"], [])
                if person_names:
                    folders = list(dict.fromkeys(dest_root / safe_filename(pn, "人物") / rel_sub for pn in person_names))
                else:
                    folders = [dest_root / "未命名" / rel_sub]

            local_first: list[Path] | None = None
            photo_files = 0
            skipped = 0
            for folder in folders:
                count, written = _copy_originals(
                    photo,
                    folder,
                    file_format=req.file_format,
                    local_sources=local_first,
                    use_hardlinks=bool(req.use_hardlinks),
                    photo_root=photo_root,
                    resolved_root=resolved_root,
                    dest_lock=dest_lock if use_lock else None,
                )
                if count == 0:
                    skipped = 1
                    break
                all_written.extend(written)
                if local_first is None:
                    local_first = written
                photo_files += count
            return photo_files, skipped, None, photo["id"], False
        except Exception as exc:
            for p in all_written:
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass
            return 0, 0, f"{photo['file_name']}: {exc}", photo["id"], False

    total_n = len(photos)
    if total_n < 4:
        for idx, photo in enumerate(photos, start=1):
            if cancel is not None and cancel.is_set():
                break
            if progress_cb:
                progress_cb(idx, total_n, f"正在导出原片 {idx}/{total_n} · {photo['file_name']}")
            p_files, p_skip, err_msg, pid, was_cancelled = _export_one(photo, False)
            if was_cancelled:
                break
            skipped_format += p_skip
            if err_msg:
                errors.append(err_msg)
                failed_photo_ids.append(pid)
            elif p_files > 0:
                exported += p_files
                exported_photos += 1
    else:
        done_count = 0
        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="export") as pool:
            it = iter(photos)
            inflight: dict[Any, dict[str, Any]] = {}
            for _ in range(min(8, total_n)):
                if cancel is not None and cancel.is_set():
                    break
                p = next(it, None)
                if p is None:
                    break
                inflight[pool.submit(_export_one, p, True)] = p
            while inflight:
                done, _ = wait(inflight, return_when=FIRST_COMPLETED)
                for fut in done:
                    p = inflight.pop(fut)
                    p_files, p_skip, err_msg, pid, was_cancelled = fut.result()
                    if not was_cancelled:
                        done_count += 1
                        skipped_format += p_skip
                        if err_msg:
                            errors.append(err_msg)
                            failed_photo_ids.append(pid)
                        elif p_files > 0:
                            exported += p_files
                            exported_photos += 1
                        if progress_cb:
                            progress_cb(done_count, total_n, f"正在导出原片 {done_count}/{total_n} · {p['file_name']}")
                    if cancel is None or not cancel.is_set():
                        nxt = next(it, None)
                        if nxt is not None:
                            inflight[pool.submit(_export_one, nxt, True)] = nxt
                if cancel is not None and cancel.is_set():
                    for rem_fut in list(inflight):
                        if rem_fut.cancel():
                            inflight.pop(rem_fut, None)

    return {
        "exported": exported,
        "exported_photos": exported_photos,
        "skipped_format": skipped_format,
        "failed": len(errors),
        "failed_photo_ids": failed_photo_ids,
        "output_dir": str(dest_root),
        "errors": errors[:10],
        "all_errors": errors,
    }
