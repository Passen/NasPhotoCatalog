"""Source scopes for the NAS catalog. All persisted paths are root-relative."""
from __future__ import annotations

import json
import stat
from ..database import now_iso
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
    selected = [root / f for f in settings.nas_source_folders
                if not any((root / f).is_relative_to(root / skip) for skip in scope.get("excluded", []))]
    if not selected and (scope.get("selected") == [] or settings.nas_source_folders):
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


def folder_filter(value: str, conds: list, params: list, *, direct_only: bool = False) -> None:
    if not value:
        if direct_only:
            conds.append("p.rel_dir = '' COLLATE NOCASE")
        return
    prefix = relative_folder(Path(), value) + "/"
    if direct_only:
        conds.append("p.rel_dir = ? COLLATE NOCASE")
        params.append(prefix)
        return
    # ASCII '/' is 0x2F and '0' is 0x30 -> single contiguous B-tree range scan on idx_photos_archived_reldir!
    upper = prefix[:-1] + "0"
    conds.append("(p.rel_dir >= ? COLLATE NOCASE AND p.rel_dir < ? COLLATE NOCASE)")
    params.extend([prefix, upper])


def directory_counts(db, settings, *, nested: bool = False) -> list[dict]:
    chosen = tuple(settings.nas_source_folders)
    cache_key = repr(("directory_counts", settings.catalog_role, chosen, nested))

    def scan(conn) -> tuple[tuple[str, int, int, str], ...]:
        labels = {s.casefold(): s for s in chosen}
        counts = dict.fromkeys(labels, 0)
        direct_counts: dict[str, int] = {}
        best_cover: dict[str, tuple[str, str]] = {}
        # Covering-index GROUP BY rel_dir aggregates 130k-500k rows down to only unique folders (~4.8k) in C
        # and picks the newest representative photo id per rel_dir with zero heap seeks.
        rows = conn.execute(
            """SELECT rel_dir, COUNT(*), MAX(captured_at), id
               FROM photos INDEXED BY idx_photos_archived_reldir
               WHERE archived=0
               GROUP BY rel_dir COLLATE NOCASE"""
        )
        roots = set(labels)
        for rel_dir, cnt, cap_at, photo_id in rows:
            if not rel_dir:
                continue
            parts = [p for p in str(rel_dir).strip("/").split("/") if p]
            if not parts:
                continue
            cnt_i = int(cnt)
            cap_s = str(cap_at or "")
            pid_s = str(photo_id or "")
            cand = (cap_s, pid_s)
            inside = not chosen
            n_parts = len(parts)
            for i in range(1, n_parts + 1):
                name = "/".join(parts[:i])
                key = name.casefold()
                inside = inside or key in roots
                if inside:
                    labels.setdefault(key, name)
                    counts[key] = counts.get(key, 0) + cnt_i
                    if i == n_parts:
                        direct_counts[key] = direct_counts.get(key, 0) + cnt_i
                    if pid_s and cand > best_cover.get(key, ("", "")):
                        best_cover[key] = cand
                    if chosen and not nested:
                        break
        keys = counts if chosen and not nested else sorted(counts)
        return tuple(
            (labels[k], counts[k], direct_counts.get(k, 0), best_cover[k][1] if k in best_cover else "")
            for k in keys
        )

    cached = db.cached_query(cache_key, scan, immutable=True)
    return [
        {
            "path": p,
            "count": c,
            "direct_count": dc,
            "cover_thumb_url": f"/api/photos/{cid}/thumb" if cid else "",
        }
        for p, c, dc, cid in cached
    ]


def archive_missing(db, paths: list[Path], root: Path, seen: set[str], cancel) -> int:
    """Called once after a successful recursive inventory, including an empty one."""
    with db.transaction() as conn:
        stale: list[tuple[str]] = []
        if paths and all(p != root for p in paths):
            for p in paths:
                pref = p.relative_to(root).as_posix() + "/"
                upper = pref[:-1] + "0"
                for (pid,) in conn.execute(
                    """SELECT id FROM photos INDEXED BY idx_photos_archived_reldir
                       WHERE archived=0 AND rel_dir >= ? COLLATE NOCASE AND rel_dir < ? COLLATE NOCASE""",
                    (pref, upper),
                ):
                    if pid not in seen:
                        stale.append((pid,))
        else:
            prefixes = tuple(p.relative_to(root).as_posix().casefold() + "/" for p in paths if p != root)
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


def cleanup_cache(db, discard):
    local = db.library_dir.resolve()
    for path in discard:
        target = local / path
        try:
            if path.suffix.lower() == ".webp" and target.resolve() == target and not target.is_symlink():
                target.unlink(missing_ok=True)
        except OSError:
            continue


def purge_photos(conn, db, targets, discard, stamp, commit=""):
    if targets:
        conn.execute("CREATE TEMP TABLE IF NOT EXISTS removed_ids(id TEXT PRIMARY KEY)")
        conn.execute("DELETE FROM removed_ids")
        conn.executemany("INSERT INTO removed_ids VALUES (?)", targets)
        cand_thumbs: dict[str, Path] = {}
        std_face_ids: list[str] = []
        seen_std_fids: set[str] = set()
        non_std_crops: dict[str, Path] = {}
        for (rel,) in conn.execute("SELECT thumb_rel_path FROM photos WHERE id IN (SELECT id FROM removed_ids)"):
            if rel and Path(rel).parent == Path("cache") / "thumbs" and ":" not in rel:
                p = Path(rel)
                discard.add(p)
                cand_thumbs[rel] = p
                cand_thumbs[p.as_posix()] = p
        for fid, rel in conn.execute("SELECT id, crop_rel_path FROM faces WHERE photo_id IN (SELECT id FROM removed_ids)"):
            if rel and Path(rel).parent == Path("cache") / "faces" and ":" not in rel:
                p = Path(rel)
                discard.add(p)
                norm = p.as_posix()
                if norm == f"cache/faces/{fid}.webp":
                    if fid not in seen_std_fids:
                        seen_std_fids.add(fid)
                        std_face_ids.append(str(fid))
                else:
                    non_std_crops[rel] = p
                    non_std_crops[norm] = p
        affected = [r[0] for r in conn.execute(
            "SELECT DISTINCT person_id FROM faces WHERE photo_id IN removed_ids AND person_id IS NOT NULL")]
        conn.execute("DELETE FROM sync_pushed_photos WHERE photo_id IN removed_ids")
        conn.execute("INSERT OR REPLACE INTO tombstones SELECT 'photo',id,?,? FROM removed_ids",
                     (stamp, commit))
        conn.execute("DELETE FROM face_id_aliases WHERE canonical_face_id IN (SELECT id FROM faces WHERE photo_id IN removed_ids)")
        conn.execute("DELETE FROM sync_pushed_embeddings WHERE face_id IN (SELECT id FROM faces WHERE photo_id IN removed_ids)")
        conn.execute("DELETE FROM photos WHERE id IN (SELECT id FROM removed_ids)")
        conn.execute("DELETE FROM photo_visual_sigs WHERE photo_id IN (SELECT id FROM removed_ids)")
        if std_face_ids:
            for start in range(0, len(std_face_ids), 500):
                chunk = std_face_ids[start : start + 500]
                ph = ",".join("?" for _ in chunk)
                for (rel,) in conn.execute(f"SELECT crop_rel_path FROM faces WHERE id IN ({ph})", tuple(chunk)):
                    if rel:
                        discard.discard(Path(rel))
        for table, col, bucket in (
            ("photos", "thumb_rel_path", cand_thumbs),
            ("faces", "crop_rel_path", non_std_crops),
        ):
            if not bucket:
                continue
            keys = list(bucket.keys())
            if len(keys) <= 500:
                ph = ",".join("?" for _ in keys)
                rows = conn.execute(f"SELECT {col} FROM {table} WHERE {col} IN ({ph})", tuple(keys))
            else:
                conn.execute("CREATE TEMP TABLE IF NOT EXISTS removed_rels(rel TEXT PRIMARY KEY)")
                conn.execute("DELETE FROM removed_rels")
                conn.executemany("INSERT OR IGNORE INTO removed_rels VALUES (?)", ((k,) for k in keys))
                rows = conn.execute(f"SELECT {col} FROM {table} WHERE {col} IN (SELECT rel FROM removed_rels)")
            for (rel,) in rows:
                if rel:
                    discard.discard(Path(rel))
        for pid in affected:
            db.refresh_person_cover_in(conn, pid)
        db.cluster_labels.clear()


def replay_scope(conn, db, payload, discard, stamp, commit):
    def normalize(value):
        raw = value.replace("\\", "/")
        if raw.startswith("/") or ":" in raw or ".." in raw.split("/") or not raw.strip("/."):
            raise ValueError("同步目录必须是安全的相对路径")
        return raw.strip("/")

    row = conn.execute("SELECT value FROM nas_state WHERE key='source_scope'").fetchone()
    scope = json.loads(row[0]) if row else {}
    old_excluded = {f.casefold() for f in scope.get("excluded", [])}
    old_selected = None if scope.get("selected") is None else {f.casefold() for f in scope.get("selected", [])}
    removed = payload.get("removed")
    if removed:
        folder = normalize(removed)
        prefix = folder + "/"
        upper = prefix[:-1] + "0"
        targets = [(pid,) for pid, rel, jpg, raw in conn.execute(
            """SELECT id,rel_dir,jpg_rel_path,raw_rel_path FROM photos
               WHERE (rel_dir COLLATE NOCASE >= ? AND rel_dir COLLATE NOCASE < ?) OR rel_dir=''""",
            (prefix, upper))
            if (rel or jpg or raw or "").replace("\\", "/").casefold().startswith(prefix.casefold())]
        purge_photos(conn, db, targets, discard, stamp, commit)
        excluded = scope.setdefault("excluded", [])
        if folder not in excluded:
            excluded.append(folder)
        if scope.get("selected") is not None:
            scope["selected"] = [v for v in scope["selected"]
                                 if not (v + "/").casefold().startswith(prefix.casefold())]
    else:
        has_pending_scope = conn.execute(
            "SELECT 1 FROM sync_ops WHERE status='pending' AND operation='folder.scope'"
        ).fetchone()
        if not has_pending_scope:
            for key in ("selected", "excluded"):
                if key in payload:
                    values = payload[key]
                    scope[key] = None if values is None and key == "selected" else [normalize(v) for v in values]
        new_excluded = {f.casefold() for f in scope.get("excluded", [])}
        new_selected = None if scope.get("selected") is None else {f.casefold() for f in scope.get("selected", [])}
        restored = bool(payload.get("restored")) or bool(old_excluded - new_excluded) or (
            old_selected is not None and (new_selected is None or bool(new_selected - old_selected))
        )
        if restored:
            conn.execute("DELETE FROM tombstones WHERE entity_type='photo'")
    save_scope(conn, scope.get("selected"), scope.get("excluded", []))


def sync_settings_scope(db, manager) -> list[str] | None:
    """Align persisted settings.nas_source_folders with db's synced source_scope when applicable."""
    settings = manager.settings
    if settings.is_readonly or settings.catalog_role == "reader":
        return None
    if db.library_dir.resolve() != settings.active_dir.resolve():
        return None
    scope = read_scope(db)
    if not isinstance(scope, dict) or "selected" not in scope:
        return None
    selected = scope.get("selected")
    desired = list(selected) if isinstance(selected, list) else []
    if desired != list(settings.nas_source_folders):
        try:
            manager.update({"nas_source_folders": desired})
        except ValueError:
            return None
    return desired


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
            old_row = conn.execute("SELECT value FROM nas_state WHERE key='source_scope'").fetchone()
            old_scope = json.loads(old_row[0]) if old_row else {}
            selected = None if root_mode else updated
            restored: list[str] = []
            if not removed:
                new_excl_cf = {f.casefold() for f in excluded}
                old_sel = old_scope.get("selected")
                old_sel_cf = None if old_sel is None else {f.casefold() for f in old_sel}
                seen_cf: set[str] = set()
                for f in old_scope.get("excluded", []):
                    cf = f.casefold()
                    if cf not in new_excl_cf and cf not in seen_cf:
                        seen_cf.add(cf)
                        restored.append(f)
                if not root_mode and old_sel_cf is not None:
                    for f in updated:
                        cf = f.casefold()
                        if cf not in old_sel_cf and cf not in seen_cf:
                            seen_cf.add(cf)
                            restored.append(f)
                if restored or (old_sel_cf is not None and selected is None):
                    conn.execute("DELETE FROM tombstones WHERE entity_type='photo'")
            save_scope(conn, selected, excluded)
            op_payload: dict = {"selected": selected, "excluded": excluded, "removed": removed}
            if restored:
                op_payload["restored"] = restored
            db.record_op_in(conn, device_id=settings.device_id, entity_type="folder",
                            entity_id=settings.catalog_id or settings.photo_root, operation="folder.scope",
                            payload=op_payload)
            if removed or (updated and not settings.nas_source_folders):
                targets = []
                for pid, rel in conn.execute("SELECT id,coalesce(nullif(jpg_rel_path,''),raw_rel_path) FROM photos"):
                    key = rel.replace("\\", "/").casefold()
                    if key.startswith(removed.casefold() + "/") if removed else not key.startswith(prefixes):
                        targets.append((pid,))
                if removed:
                    removed_count = len(targets)
                    purge_photos(conn, db, targets, discard, now_iso())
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
    cleanup_cache(db, discard)
    return removed_count
