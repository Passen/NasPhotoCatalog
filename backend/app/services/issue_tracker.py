"""Persistent Decode-Failure & Unindexed Originals Issue Tracker.

Captures decode/permission/missing-file failures durably in SQLite `issue_log`,
provides a zero-rescan audit pass over NAS folders to surface historical unindexed/broken
originals (such as the 61 decode-failed originals in the 130k production library),
and supports targeted retry, ignore, Windows Explorer reveal, and CSV export.
"""
from __future__ import annotations

import csv
import io
import threading
from pathlib import Path
from typing import Any, Callable

from ..config import AppSettings
from ..database import Database
from . import nas_folders
from .library import decode_fast_thumb_bgr, scan_folder_pairs


def classify_error(exc: Exception | str) -> str:
    msg = str(exc).lower()
    if isinstance(exc, FileNotFoundError) or "不存在" in msg or "离线" in msg or "移动" in msg:
        return "missing_source"
    if isinstance(exc, PermissionError) or "permission" in msg or "拒绝" in msg or "权限" in msg:
        return "permission_denied"
    if "模型" in msg or "model" in msg or "onnx" in msg:
        return "analysis_failed"
    if "0 字节" in msg or "empty" in msg or "空文件" in msg:
        return "empty_file"
    if any(k in msg for k in ("decode", "解码", "无法读取", "损坏", "raw", "corrupt", "truncate", "libraw", "cv2")):
        return "decode_failed"
    return "import_failed"


def _safe_stat(path: Path | None) -> tuple[int, int]:
    if path is None:
        return 0, 0
    try:
        st = path.stat()
        return int(st.st_size), int(st.st_mtime_ns)
    except OSError:
        return 0, 0


def record_import_failure(
    db: Database,
    root: Path,
    jpg_p: Path | None,
    raw_p: Path | None,
    exc: Exception,
) -> dict[str, Any]:
    primary = jpg_p if jpg_p is not None else raw_p
    if primary is None:
        return {}
    try:
        rel = primary.relative_to(root).as_posix()
    except ValueError:
        rel = primary.name
    fsize, mtime = _safe_stat(primary)
    cat = "empty_file" if fsize == 0 and primary.is_file() else classify_error(exc)
    detail = "原片文件为空 (0 字节)" if cat == "empty_file" else str(exc)
    return db.record_issue(rel, primary.name, cat, detail, file_size=fsize, mtime_ns=mtime)


def record_analysis_failure(
    db: Database,
    photo_row: dict[str, Any] | None,
    photo_id: str,
    file_name: str,
    exc: Exception,
    root: Path | None = None,
) -> dict[str, Any]:
    rel = ""
    if photo_row:
        rel = str(photo_row.get("jpg_rel_path") or photo_row.get("raw_rel_path") or "").replace("\\", "/")
    fsize, mtime = _safe_stat((root / rel) if (root and rel) else None)
    cat = classify_error(exc)
    if cat == "import_failed":
        cat = "analysis_failed"
    return db.record_issue(rel or file_name, file_name, cat, str(exc), photo_id=photo_id, file_size=fsize, mtime_ns=mtime)


def audit_unindexed_originals(
    db: Database,
    settings: AppSettings,
    *,
    cancel_ev: threading.Event | None = None,
    progress_cb: Callable[[int, int, str], None] | None = None,
) -> dict[str, Any]:
    """
    Zero-rescan audit of configured NAS scope:
      1. Walks NAS folder pairs (stat-only, NO image decode for indexed files).
      2. Compares against `visible_photos` relative paths.
      3. Probes ONLY unindexed files (e.g. the 61 broken originals) to classify and persist
         their exact failure reason in `issue_log`.
      4. Marks previously open issues as `resolved` if they are now cleanly indexed after import.
    """
    root = Path(settings.photo_root)
    if not root.is_absolute() or not root.is_dir():
        raise ValueError(f"原片根目录暂不可达：{root}")
    share = Path(settings.index_share) if settings.index_share.strip() else None
    scope = nas_folders.read_scope(db)
    targets = nas_folders.scan_paths(settings, root, scope)
    ignored = {root / f for f in scope.get("excluded", [])}

    if progress_cb:
        progress_cb(0, 0, "正在读取本机已索引清单…")

    indexed_rels: set[str] = set()
    for r in db._read_conn().execute("SELECT jpg_rel_path, raw_rel_path FROM visible_photos"):
        if r["jpg_rel_path"]:
            indexed_rels.add(str(r["jpg_rel_path"]).replace("\\", "/").casefold())
        if r["raw_rel_path"]:
            indexed_rels.add(str(r["raw_rel_path"]).replace("\\", "/").casefold())

    if progress_cb:
        progress_cb(0, 0, "正在比对 NAS 原片目录（零重扫）…")

    unindexed_pairs: list[tuple[Path | None, Path | None, str]] = []
    scanned_pairs = 0
    for target in targets:
        if cancel_ev and cancel_ev.is_set():
            break
        pairs = scan_folder_pairs(
            target,
            recursive=True,
            excluded=share,
            cancel=cancel_ev,
            ignored=ignored,
        )
        for jpg_p, raw_p in pairs:
            scanned_pairs += 1
            primary = jpg_p if jpg_p is not None else raw_p
            if primary is None:
                continue
            rel = primary.relative_to(root).as_posix()
            jpg_rel = jpg_p.relative_to(root).as_posix().casefold() if jpg_p else ""
            raw_rel = raw_p.relative_to(root).as_posix().casefold() if raw_p else ""
            if (jpg_rel and jpg_rel in indexed_rels) or (raw_rel and raw_rel in indexed_rels):
                continue
            unindexed_pairs.append((jpg_p, raw_p, rel))

    probed = 0
    recorded_broken = 0
    recorded_unindexed = 0
    total_missing = len(unindexed_pairs)


    for idx, (jpg_p, raw_p, rel) in enumerate(unindexed_pairs, start=1):
        if cancel_ev and cancel_ev.is_set():
            break
        primary = jpg_p if jpg_p is not None else raw_p
        assert primary is not None

        if progress_cb:
            progress_cb(idx, total_missing, f"检测异常原片 ({idx}/{total_missing}) · {primary.name}")
        try:
            st = primary.stat()
            fsize, mtime = st.st_size, st.st_mtime_ns
        except OSError as exc:
            db.record_issue(rel, primary.name, classify_error(exc), str(exc), retry=False)
            recorded_broken += 1
            probed += 1
            continue
        if fsize == 0:
            db.record_issue(rel, primary.name, "empty_file", "原片文件为空 (0 字节)", file_size=fsize, mtime_ns=mtime, retry=False)
            recorded_broken += 1
            probed += 1
            continue
        try:
            decode_fast_thumb_bgr(primary, 320)
            # File decodes fine now — record as unindexed so user can click one-click retry/import!
            db.record_issue(
                rel,
                primary.name,
                "unindexed",
                "文件尚未入库（可点击「重试导入」补入索引）",
                file_size=fsize,
                mtime_ns=mtime, retry=False,
            )
            recorded_unindexed += 1
        except Exception as exc:
            db.record_issue(rel, primary.name, classify_error(exc), str(exc), file_size=fsize, mtime_ns=mtime, retry=False)
            recorded_broken += 1
        probed += 1

    # Auto-resolve previously open import/decode issues that are now cleanly indexed
    auto_resolved = 0
    if not (cancel_ev and cancel_ev.is_set()):
        open_rows = db.fetchall("SELECT id, rel_path, photo_id FROM issue_log WHERE status='open'")
        for row in open_rows:
            rlow = str(row["rel_path"]).replace("\\", "/").casefold()
            if rlow in indexed_rels and not row["photo_id"]:
                db.set_issue_status(row["id"], "resolved")
                auto_resolved += 1

    return {
        "scanned_pairs": scanned_pairs,
        "unindexed_found": total_missing,
        "probed": probed,
        "broken_recorded": recorded_broken,
        "unindexed_recorded": recorded_unindexed,
        "auto_resolved": auto_resolved,
        "summary": db.issue_summary(),
    }


def _export_rows(db, sql, params):
    last = 0
    while rows := db.fetchall(sql +
                              " AND rowid>? ORDER BY rowid LIMIT 500", (*params, last)):
        yield from rows
        last = rows[-1]["rowid"]


def csv_chunks(db: Database, *, status: str = "all", category: str = ""):
    sql = "SELECT rowid, * FROM issue_log WHERE 1=1"
    params = []
    if status and status != "all":
        sql += " AND status=?"
        params.append(status)
    if category:
        sql += " AND category=?"
        params.append(category)
    buf = io.StringIO()
    buf.write(chr(0xfeff))
    writer = csv.writer(buf)
    writer.writerow(["状态", "类别", "文件名", "相对路径", "文件大小(字节)", "重试次数", "首次发现", "最近发生", "原因详情"])
    for row in _export_rows(db, sql, params):
        values = [row[k] for k in ("status", "category", "file_name", "rel_path", "file_size",
                                   "retry_count", "first_seen_at", "last_seen_at", "detail")]
        writer.writerow(["'" + v if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@"))
                         else v for v in values])
        if buf.tell() >= 65536:
            yield buf.getvalue()
            buf.seek(0)
            buf.truncate()
    yield buf.getvalue()


def export_issues_csv(db: Database, *, status: str = "all", category: str = "") -> str:
    return "".join(csv_chunks(db, status=status, category=category))
