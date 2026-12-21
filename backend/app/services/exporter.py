from __future__ import annotations

import os
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from ..config import config_manager
from ..database import Database, add_search_filter
from ..models import ExportRequest
from .catalog import indexed_source
from .library import safe_filename
from .nas_folders import folder_filter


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
) -> tuple[int, list[Path]]:
    """Export original JPG/RAW byte-for-byte. Reuses local copies for multi-person folders to avoid repeat SMB reads."""
    if local_sources is not None:
        paths = _unique_dest_paths(folder, local_sources)
        with tempfile.TemporaryDirectory(dir=folder, prefix=".npc-") as tmp:
            for src, dest in zip(local_sources, paths):
                staged = Path(tmp) / dest.name
                if use_hardlinks:
                    try:
                        os.link(src, staged)
                    except OSError:
                        shutil.copy2(src, staged)
                else:
                    shutil.copy2(src, staged)
            for dest in paths:
                (Path(tmp) / dest.name).rename(dest)
        return len(paths), paths

    root = Path(config_manager.settings.photo_root)
    comps = _selected_components(photo, file_format)
    if not comps:
        return 0, []
    files = [(i, indexed_source(root, photo, component=i)) for i, _ in comps]
    paths = _unique_dest_paths(folder, [src for _, src in files])
    with tempfile.TemporaryDirectory(dir=folder, prefix=".npc-") as tmp:
        for (i, src), path in zip(files, paths):
            shutil.copyfile(src, Path(tmp) / path.name)
            indexed_source(root, photo, component=i)
        for path in paths:
            (Path(tmp) / path.name).rename(path)
    return len(files), paths


def _query_export_photos(db: Database, req: ExportRequest) -> list[dict[str, Any]]:
    conds = ["1=1"]
    params: list[Any] = []
    add_search_filter(req.q, conds, params)
    folder_filter(req.folder, conds, params)
    if req.date_from:
        conds.append("p.captured_at >= ?")
        params.append(req.date_from)
    if req.date_to:
        conds.append("p.captured_at < date(?, '+1 day')")
        params.append(req.date_to)
    if req.only_raw:
        conds.append("p.raw_rel_path != ''")
    if req.photo_ids:
        ph = ",".join("?" for _ in req.photo_ids)
        conds.append(f"p.id IN ({ph})")
        params.extend(req.photo_ids)
    if req.batch_name:
        conds.append("p.batch_name=?")
        params.append(req.batch_name)
    if req.person_ids:
        if req.person_mode == "any":
            ph = ",".join("?" for _ in req.person_ids)
            conds.append(f"EXISTS (SELECT 1 FROM faces f WHERE f.photo_id=p.id AND f.person_id IN ({ph}) AND f.is_background=0)")
            params.extend(req.person_ids)
        else:
            for pid in req.person_ids:
                conds.append("EXISTS (SELECT 1 FROM faces f WHERE f.photo_id=p.id AND f.person_id=? AND f.is_background=0)")
                params.append(pid)

    return db.fetchall(
        f"SELECT p.* FROM visible_photos p WHERE {' AND '.join(conds)} ORDER BY p.captured_at ASC, p.file_name ASC, p.id",
        tuple(params),
    )


def estimate_export(db: Database, req: ExportRequest) -> dict[str, Any]:
    """Estimate export photo count, file count, disk space bytes (from DB source_signature, zero SMB I/O) and free space."""
    import json
    photos = _query_export_photos(db, req)
    faces_map = db.get_faces_for_photos([p["id"] for p in photos], include_bg=False) if req.group_by_person else {}
    total_files = 0
    estimated_bytes = 0
    skipped_format = 0
    for photo in photos:
        comps = _selected_components(photo, req.file_format)
        if not comps:
            skipped_format += 1
            continue
        folder_mult = 1
        if req.group_by_person:
            names = {f["person_name"] for f in faces_map.get(photo["id"], []) if f.get("person_name")}
            if names:
                folder_mult = len(names)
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


def export_photos(
    db: Database,
    req: ExportRequest,
    progress_cb: Any = None,
    cancel: Any = None,
) -> dict[str, Any]:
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

    # Skip face query entirely when not grouping by person!
    faces_map = db.get_faces_for_photos([p["id"] for p in photos], include_bg=False) if req.group_by_person else {}
    exported = 0
    exported_photos = 0
    skipped_format = 0
    errors: list[str] = []
    failed_photo_ids: list[str] = []

    for idx, photo in enumerate(photos, start=1):
        if cancel is not None and cancel.is_set():
            break
        if progress_cb:
            progress_cb(idx, len(photos), f"正在导出原片 {idx}/{len(photos)} · {photo['file_name']}")
        try:
            rel = (photo.get("jpg_rel_path") or photo.get("raw_rel_path") or "").replace("\\", "/")
            rel_parts = [safe_filename(part, "dir") for part in rel.split("/")[:-1] if part and part not in (".", "..")]
            rel_sub = Path(*rel_parts) if (req.preserve_structure and rel_parts) else Path()

            folders = [dest_root / rel_sub]
            if req.group_by_person:
                p_faces = faces_map.get(photo["id"], [])
                person_names = sorted({f["person_name"] for f in p_faces if f.get("person_name")})
                if person_names:
                    folders = [dest_root / safe_filename(pn, "人物") / rel_sub for pn in person_names]

            local_first: list[Path] | None = None
            photo_files = 0
            for folder in folders:
                count, written = _copy_originals(
                    photo,
                    folder,
                    file_format=req.file_format,
                    local_sources=local_first,
                    use_hardlinks=bool(req.use_hardlinks),
                )
                if count == 0:
                    skipped_format += 1
                    break
                if local_first is None:
                    local_first = written
                photo_files += count
            if photo_files > 0:
                exported += photo_files
                exported_photos += 1
        except Exception as exc:
            errors.append(f"{photo['file_name']}: {exc}")
            failed_photo_ids.append(photo["id"])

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
