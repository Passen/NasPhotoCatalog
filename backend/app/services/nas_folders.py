"""Source scopes for the NAS catalog. All persisted paths are root-relative."""
from __future__ import annotations

import json
import stat
from pathlib import Path


def relative_folder(root: Path, value: str) -> str:
    raw = Path(value)
    if ".." in raw.parts or (raw.anchor and not raw.is_absolute()):
        raise ValueError("不能使用上级目录或不完整的盘符路径")
    if raw.is_absolute():
        if not raw.is_relative_to(root):
            raise ValueError("只能选择当前 NAS 原片根目录下的子文件夹")
        raw = raw.relative_to(root)
    if not raw.parts or any(
        p.endswith((" ", ".")) or Path(p).is_reserved() or any(ch in p for ch in ':*?"<>|\0')
        for p in raw.parts
    ):
        raise ValueError("请选择有效的子文件夹，整个根目录请使用全部扫描")
    return raw.as_posix()


def normalize(root: Path, share: Path, values: list[str]) -> list[str]:
    """Lexical validation only. Settings and reader navigation must work offline."""
    result: list[str] = []
    for value in values:
        rel = relative_folder(root, value)
        path = root / rel
        if path.is_relative_to(share) or share.is_relative_to(path):
            raise ValueError("原片子目录不能与索引目录重叠或互相包含")
        for previous in result:
            other = root / previous
            if path.is_relative_to(other) or other.is_relative_to(path):
                raise ValueError(f"已添加「{previous}」，不能重复添加或选择父子目录")
        result.append(rel)
    return result


def check_directory(root: Path, share: Path, folder: Path) -> None:
    """Check live targets only when adding or starting a scan, including junctions."""
    if not root.is_absolute() or not share.is_absolute() or ".." in root.parts + share.parts:
        raise ValueError("请填写完整的原片和共享索引目录")
    if folder != root:
        normalize(root, share, [str(folder)])
    current = root
    for part in folder.relative_to(root).parts:
        current /= part
        info = current.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("原片子目录不能通过链接或联接跳转")
    actual_root = root.resolve(strict=True)
    if not folder.is_dir() or folder.resolve(strict=True) != actual_root / folder.relative_to(root):
        raise ValueError(f"无法访问原片目录，请检查路径和共享权限。{folder}")
    if root.drive.lower() == share.drive.lower():
        actual_share = share.resolve()
        if actual_root.is_relative_to(actual_share):
            raise ValueError("原片根目录不能位于索引目录内")
        if share.is_relative_to(root):
            if actual_share != actual_root / share.relative_to(root):
                raise ValueError("索引目录不能通过链接或联接跳转")
        elif actual_share.is_relative_to(actual_root):
            raise ValueError("独立索引目录不能重定向到原片目录")


def read_scope(db) -> dict:
    # Each publisher database belongs to one photo_root. Never publish the ignore list.
    row = db.fetchone("SELECT value FROM nas_state WHERE key='source_scope'")
    return json.loads(row["value"]) if row else {}


def save_scope(conn, selected: list[str] | None, excluded: list[str]) -> None:
    # None means watch the root, [] means the last manually chosen folder was removed.
    conn.execute(
        "INSERT OR REPLACE INTO nas_state(key,value) VALUES ('source_scope',?)",
        (json.dumps(dict(selected=selected, excluded=excluded), ensure_ascii=False),),
    )


def scan_paths(settings, folder: Path, scope: dict | None = None) -> list[Path]:
    root = Path(settings.photo_root)
    share = Path(settings.index_share)
    scope = scope or {}
    selected = [root / f for f in settings.nas_source_folders]
    if not selected and scope.get("selected") == []:
        raise ValueError("已移出全部指定目录。请添加文件夹，或在引导页明确选择扫描整个根目录")
    if any(folder.is_relative_to(root / f) for f in scope.get("excluded", [])):
        raise ValueError("该文件夹已移出图库，请先重新添加")
    if folder == root:
        paths = selected or [root]
    else:
        if not folder.is_absolute() or (selected and not any(folder.is_relative_to(p) for p in selected)):
            raise ValueError("请先将该子目录添加到已索引目录")
        paths = [folder]
    for path in paths:
        check_directory(root, share, path)
    return paths


def folder_filter(value: str, conds: list, params: list) -> None:
    if not value:
        return
    prefix = relative_folder(Path(), value) + "/"
    conds.append(
        """substr(replace(coalesce(nullif(p.jpg_rel_path,''),p.raw_rel_path),'\\','/'),
                  1,length(?))=? COLLATE NOCASE"""
    )
    params.extend([prefix, prefix])


def directory_counts(db, settings, *, nested: bool = False) -> list[dict]:
    chosen = tuple(settings.nas_source_folders) if settings.catalog_role == "publisher" else ()
    cache_key = repr(("directory_counts", settings.catalog_role, chosen, nested))

    def scan(conn) -> tuple[tuple[str, int], ...]:
        labels = {s.casefold(): s for s in chosen}
        counts = dict.fromkeys(labels, 0)
        paths = conn.execute("SELECT coalesce(nullif(jpg_rel_path,''),raw_rel_path) AS rel FROM visible_photos")
        roots = set(labels)
        for (rel,) in paths:
            parts = (rel or "").replace("\\", "/").split("/")[:-1]
            inside = not chosen
            for i in range(1, len(parts) + 1):
                name = "/".join(parts[:i])
                key = name.casefold()
                inside = inside or key in roots
                if inside:
                    labels.setdefault(key, name)
                    counts[key] = counts.get(key, 0) + 1
                    if chosen and not nested:
                        break
        keys = counts if chosen and not nested else sorted(counts)
        return tuple((labels[k], counts[k]) for k in keys)

    cached = db.cached_query(cache_key, scan, immutable=True)
    return [{"path": p, "count": c} for p, c in cached]


def archive_missing(db, paths: list[Path], root: Path, seen: set[str], cancel) -> int:
    """Called once after a successful recursive inventory, including an empty one."""
    prefixes = tuple(p.relative_to(root).as_posix().casefold() + "/" for p in paths if p != root)
    with db.transaction() as conn:
        stale = [
            (pid,)
            for pid, rel in conn.execute(
                "SELECT id,coalesce(nullif(jpg_rel_path,''),raw_rel_path) FROM visible_photos"
            )
            if pid not in seen and (not prefixes or rel.replace("\\", "/").casefold().startswith(prefixes))
        ]
        if cancel.is_set():
            return 0
        conn.executemany("UPDATE photos SET archived=1 WHERE id=?", stale)
        return len(stale)


def change_scope(
    manager,
    db,
    updated: list[str],
    removed: str = "",
    *,
    excluded: list[str],
    root_mode: bool = False,
) -> int:
    """Keep unselected legacy root records recoverable. Delete only an explicitly removed scope."""
    settings = manager.settings
    prefixes = tuple(s.casefold() + "/" for s in updated)
    discard: set[Path] = set()
    removed_count = 0
    try:
        with db.transaction() as conn:
            save_scope(conn, None if root_mode else updated, excluded)
            if removed or (updated and not settings.nas_source_folders):
                targets = []
                for pid, rel in conn.execute("SELECT id,coalesce(nullif(jpg_rel_path,''),raw_rel_path) FROM photos"):
                    key = rel.replace("\\", "/").casefold()
                    if key.startswith(removed.casefold() + "/") if removed else not key.startswith(prefixes):
                        targets.append((pid,))
                if removed:
                    removed_count = len(targets)
                    conn.execute("CREATE TEMP TABLE IF NOT EXISTS removed_ids(id TEXT PRIMARY KEY)")
                    conn.execute("DELETE FROM removed_ids")
                    conn.executemany("INSERT INTO removed_ids VALUES (?)", targets)
                    for table, id_col, col, kind in (
                        ("photos", "id", "thumb_rel_path", "thumbs"),
                        ("faces", "photo_id", "crop_rel_path", "faces"),
                    ):
                        for (rel,) in conn.execute(f"SELECT {col} FROM {table} WHERE {id_col} IN (SELECT id FROM removed_ids)"):
                            if rel and Path(rel).parent == Path("cache") / kind and ":" not in rel:
                                discard.add(Path(rel))
                    conn.execute("DELETE FROM photos WHERE id IN (SELECT id FROM removed_ids)")
                    conn.execute("DELETE FROM photo_visual_sigs WHERE photo_id IN (SELECT id FROM removed_ids)")
                    for (rel,) in conn.execute(
                        "SELECT thumb_rel_path FROM photos UNION ALL SELECT crop_rel_path FROM faces"
                    ):
                        if rel:
                            discard.discard(Path(rel))
                    if removed_count and not conn.execute("SELECT 1 FROM visible_photos LIMIT 1").fetchone():
                        conn.execute(
                            "INSERT OR REPLACE INTO nas_state(key,value) VALUES ('empty_removal',?)",
                            (settings.index_share,),
                        )
                else:
                    conn.executemany("UPDATE photos SET archived=1 WHERE id=?", targets)
                conn.execute(
                    """UPDATE persons SET cover_face_id=NULL WHERE cover_face_id IS NOT NULL
                       AND NOT EXISTS(SELECT 1 FROM visible_faces WHERE id=persons.cover_face_id)"""
                )
                db.cluster_labels.clear()
            if updated != settings.nas_source_folders:
                manager.update({"nas_source_folders": updated})
    except Exception:
        if manager.settings is not settings:
            manager.update({"nas_source_folders": settings.nas_source_folders})
        raise
    local = db.library_dir.resolve()
    for path in discard:
        target = local / path
        try:
            if path.suffix.lower() == ".webp" and target.resolve() == target and not target.is_symlink():
                target.unlink(missing_ok=True)
        except OSError:
            continue
    return removed_count
