from __future__ import annotations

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


def _copy_originals(photo: dict[str, Any], folder: Path) -> int:
    """Export the original JPG+RAW pair byte-for-byte without decoding, metadata edits, or name collisions."""
    root = Path(config_manager.settings.photo_root)
    files = [
        (i, indexed_source(root, photo, component=i))
        for i, key in enumerate(("jpg_rel_path", "raw_rel_path"))
        if photo.get(key)
    ]
    folder.mkdir(parents=True, exist_ok=True)
    number = 0
    while True:
        suffix = f"_{number}" if number else ""
        paths = [folder / (src.stem + suffix + src.suffix) for _, src in files]
        if not any(path.exists() for path in paths):
            break
        number += 1
    with tempfile.TemporaryDirectory(dir=folder, prefix=".npc-") as tmp:
        for (i, src), path in zip(files, paths):
            shutil.copyfile(src, Path(tmp) / path.name)
            indexed_source(root, photo, component=i)
        for path in paths:
            (Path(tmp) / path.name).rename(path)
    return len(files)


def export_photos(
    db: Database,
    req: ExportRequest,
    progress_cb: Any = None,
    cancel: Any = None,
) -> dict[str, Any]:
    conds = ["1=1"]
    params: list[Any] = []
    add_search_filter(req.q, conds, params)
    folder_filter(req.folder, conds, params)
    if req.photo_ids:
        ph = ",".join("?" for _ in req.photo_ids)
        conds.append(f"p.id IN ({ph})")
        params.extend(req.photo_ids)
    if req.batch_name:
        conds.append("p.batch_name=?")
        params.append(req.batch_name)
    if req.person_ids:
        for pid in req.person_ids:
            conds.append("EXISTS (SELECT 1 FROM faces f WHERE f.photo_id=p.id AND f.person_id=? AND f.is_background=0)")
            params.append(pid)

    photos = db.fetchall(
        f"SELECT p.* FROM visible_photos p WHERE {' AND '.join(conds)} ORDER BY p.captured_at ASC, p.file_name ASC, p.id",
        tuple(params),
    )
    if not photos:
        return {"exported": 0, "failed": 0, "output_dir": "", "errors": ["没有符合导出条件的照片"]}

    ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    dest_root = Path(req.output_dir) / f"NasPhotoCatalog_导出_{ts}"
    dest_root.mkdir(parents=True, exist_ok=False)

    faces_map = db.get_faces_for_photos([p["id"] for p in photos], include_bg=False)
    exported = 0
    errors: list[str] = []

    for idx, photo in enumerate(photos, start=1):
        if cancel is not None and cancel.is_set():
            break
        if progress_cb:
            progress_cb(idx, len(photos), f"正在导出原片 {idx}/{len(photos)} · {photo['file_name']}")
        try:
            p_faces = faces_map.get(photo["id"], [])
            person_names = sorted({f["person_name"] for f in p_faces if f.get("person_name")})
            folders = [dest_root]
            if req.group_by_person and person_names:
                folders = [dest_root / safe_filename(pn, "人物") for pn in person_names]
            for folder in folders:
                exported += _copy_originals(photo, folder)
        except Exception as exc:
            errors.append(f"{photo['file_name']}: {exc}")

    return {
        "exported": exported,
        "failed": len(errors),
        "output_dir": str(dest_root),
        "errors": errors[:10],
    }
