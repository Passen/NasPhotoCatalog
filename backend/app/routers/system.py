from __future__ import annotations

import json
import os
import socket
import stat
from pathlib import Path
from typing import Any, Literal

from fastapi.responses import StreamingResponse
from ..services import exporter, issue_tracker
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ..config import AppSettings, config_manager, is_reader_env
from ..runtime import LibraryBusy, runtime
from ..services.face_learning import face_learner_scheduler
from .people import trigger_learning
from ..services import catalog, sync, folder_picker, nas_folders
from ..services.jobs import job_manager
from ..services.library import preview_cache
from ..services.sync import maintenance

router = APIRouter(prefix="/api/system", tags=["system"])


@router.get("/info")
def get_system_info(load_engines: bool = True) -> dict[str, Any]:
    db = runtime.db
    settings = config_manager.settings

    def _load_counts(conn) -> dict[str, Any]:
        photo_count = int((conn.execute("SELECT COUNT(*) AS c FROM visible_photos").fetchone() or [0])[0])
        has_archived = db.has_archived_photos(conn)
        if has_archived:
            person_count = int(
                (conn.execute(
                    """SELECT COUNT(*) FROM persons pe WHERE EXISTS (
                           SELECT 1 FROM faces f INDEXED BY idx_faces_person_bg_photo
                           CROSS JOIN photos p INDEXED BY idx_visible_ids ON p.id=f.photo_id AND p.archived=0
                           WHERE f.person_id=pe.id AND f.is_background=0
                           LIMIT 1
                       )"""
                ).fetchone() or [0])[0]
            )
        else:
            person_count = int(
                (conn.execute(
                    """SELECT COUNT(*) FROM persons pe WHERE EXISTS (
                           SELECT 1 FROM faces f INDEXED BY idx_faces_person_bg_photo
                           WHERE f.person_id=pe.id AND f.is_background=0
                           LIMIT 1
                       )"""
                ).fetchone() or [0])[0]
            )
        pending_analysis_count = int(
            (conn.execute("SELECT COUNT(*) AS c FROM photos WHERE archived=0 AND scanned=0").fetchone() or [0])[0]
        )
        open_issues_count = int(
            (conn.execute("SELECT COUNT(*) AS c FROM issue_log WHERE status='open'").fetchone() or [0])[0]
        )
        pending_ops_count = int(
            (conn.execute("SELECT COUNT(*) AS c FROM sync_ops WHERE status='pending'").fetchone() or [0])[0]
        )
        open_conflicts_count = int(
            (conn.execute("SELECT COUNT(*) AS c FROM sync_conflicts WHERE status='open'").fetchone() or [0])[0]
        )
        rev_row = conn.execute("SELECT value FROM nas_state WHERE key='sync_v3_revision'").fetchone()
        try:
            sync_revision = int(rev_row[0]) if rev_row else 0
        except (TypeError, ValueError):
            sync_revision = 0
        scope_row = conn.execute("SELECT value FROM nas_state WHERE key='source_scope'").fetchone()
        excluded_folders: list[str] = []
        if scope_row:
            try:
                excluded_folders = list(json.loads(scope_row[0]).get("excluded", []))
            except (TypeError, ValueError, AttributeError):
                excluded_folders = []
        empty_removal = not photo_count and bool(
            conn.execute(
                "SELECT 1 FROM nas_state WHERE key='empty_removal' AND value=?",
                (settings.index_share,),
            ).fetchone()
        )
        return {
            "photo_count": photo_count,
            "person_count": person_count,
            "pending_analysis_count": pending_analysis_count,
            "open_issues_count": open_issues_count,
            "pending_ops_count": pending_ops_count,
            "open_conflicts_count": open_conflicts_count,
            "sync_revision": sync_revision,
            "excluded_folders": excluded_folders,
            "empty_removal": empty_removal,
        }

    counts = db.cached_query("system_info_counts:" + settings.index_share, _load_counts, immutable=False)
    if settings.is_readonly:
        face = {"ready": False, "backend": "NAS 人物索引", "provider": "只读", "embedding_dim": 0}
    elif load_engines or runtime._face_engine is not None:
        try:
            face = runtime.face_engine.status()
        except Exception as exc:
            face = {"ready": False, "error": str(exc), "backend": "", "provider": "", "embedding_dim": 0}
    else:
        face = {"ready": False, "deferred": True, "backend": "", "provider": "", "embedding_dim": 0}

    return {
        "settings": config_manager.settings.client_settings(),
        "desktop_mode": os.getenv("NAS_CATALOG_DESKTOP") == "1",
        "ai_available": bool(face.get("ready")),
        "reader_only": is_reader_env(),
        "face_engine": face,
        "library_stats": {
            "open_issues_count": counts["open_issues_count"],
            "pending_ops_count": counts["pending_ops_count"],
            "open_conflicts_count": counts["open_conflicts_count"],
            "sync_revision": counts["sync_revision"],
            "device_name": settings.device_name,
            "active_dir": str(runtime.library_dir),
            "learning_status": face_learner_scheduler.status(runtime.library_dir),
            "library_dir": str(runtime.library_dir),
            "photo_count": counts["photo_count"],
            "person_count": counts["person_count"],
            "pending_analysis_count": counts["pending_analysis_count"],
            "excluded_folders": counts["excluded_folders"],
            "empty_removal": counts["empty_removal"],
        },
    }


@router.patch("/settings")
def update_settings(patch: dict[str, Any]) -> dict[str, Any]:
    current = config_manager.settings
    photo_root = patch.get("photo_root", current.photo_root)
    if not isinstance(photo_root, str):
        raise HTTPException(400, "原片根目录无效")
    setup_scope = "nas_source_folders" in patch
    if setup_scope:
        if current.is_readonly:
            raise HTTPException(403, "只有维护端能配置索引子目录")
        if Path(photo_root) == Path(current.photo_root) and (
            current.nas_source_folders or runtime.db.fetchone("SELECT 1 FROM visible_photos LIMIT 1")
        ):
            raise HTTPException(409, "请使用已索引目录中的添加或移出操作")
    elif (Path(photo_root) != Path(current.photo_root)
          or patch.get("library_dir", current.library_dir) != current.library_dir
          or patch.get("workspace_dir", current.workspace_dir) != current.workspace_dir):
        patch["nas_source_folders"] = []
    if is_reader_env() and patch.get("catalog_role", "reader") != "reader":
        raise HTTPException(403, "查阅版仅支持同步、检索和导出")
    try:
        candidate = AppSettings.model_validate({**current.model_dump(), **patch})
        if not Path(candidate.library_dir).is_absolute():
            raise ValueError("请指定本机绝对路径")
        workdir = Path(candidate.library_dir)
        if workdir.drive.startswith("\\\\") or workdir.resolve().drive.startswith("\\\\"):
            raise ValueError("工作目录必须在本机硬盘，不能放在 NAS 上")
        if not all(Path(p).is_absolute() for p in (candidate.photo_root, candidate.index_share)):
            raise ValueError("原片和共享索引目录需要完整路径")
        if Path(candidate.photo_root).is_relative_to(Path(candidate.index_share)):
            raise ValueError("索引目录会被排除扫描，请选择原片目录下的专用子目录或独立共享目录")
        if any(".." in Path(s).parts for s in (candidate.photo_root, candidate.index_share)):
            raise ValueError("路径不能包含上级目录")
        if patch.get("nas_source_folders"):
            nas_folders.scan_paths(candidate, Path(candidate.photo_root))
        for folder in (candidate.photo_root, candidate.index_share):
            if Path(candidate.library_dir).is_relative_to(Path(folder)):
                raise ValueError("本机工作目录不能位于共享目录下")
        previous = current
        switching = candidate.active_dir != previous.active_dir
        if switching and not previous.is_readonly and previous.nas_source_folders and not nas_folders.read_scope(runtime.db):
            old = runtime.db
            with old.transaction() as conn:
                nas_folders.save_scope(conn, previous.nas_source_folders, [])

        def prepare_scope(db, conn, changes):
            # Validate the candidate scope while the old database and lock still belong to us.
            if setup_scope:
                nas_folders.save_scope(conn, candidate.nas_source_folders or None, [])
            elif switching:
                scope = nas_folders.read_scope(db)
                if scope:
                    if not isinstance(scope, dict) or "selected" not in scope:
                        raise ValueError("工作库目录配置无效")
                    changes["nas_source_folders"] = scope["selected"] or []

        prepare = prepare_scope if not candidate.is_readonly and (setup_scope or switching) else None
        updated = runtime.configure(patch, prepare=prepare)
        if switching:
            job_manager.clear_finished()
    except LibraryBusy as exc:
        raise HTTPException(409, str(exc)) from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc
    if previous.models_dir != updated.models_dir:
        runtime._face_engine = None
    return updated.client_settings()


class FolderAction(BaseModel):
    path: str = ""
    scan: bool = False


@router.get("/folders")
def list_folders(nested: bool = False) -> list[dict[str, Any]]:
    return nas_folders.directory_counts(runtime.db, config_manager.settings, nested=nested)


@router.post("/folders/{action}")
def manage_folder(action: str, req: FolderAction) -> dict[str, Any]:
    from ..models import ImportRequest
    from .photos import start_import_folder

    settings = config_manager.settings
    if settings.is_readonly:
        raise HTTPException(403, "只有维护端能管理索引目录")
    root = Path(settings.photo_root)
    share = Path(settings.index_share)
    folders = settings.nas_source_folders
    try:
        if action == "scan" and not req.path:
            return start_import_folder(ImportRequest(folder_path=str(root), import_mode="index"))
        rel = nas_folders.relative_folder(root, req.path)
        scope = nas_folders.read_scope(runtime.db)
        excluded = scope.get("excluded", [])
        indexed = {Path(f["path"]): f["path"] for f in nas_folders.directory_counts(runtime.db, settings, nested=True)}
        match = indexed.get(Path(rel))
        root_mode = not folders and scope.get("selected") != [] and (
            bool(scope) or bool(runtime.db.fetchone("SELECT 1 FROM visible_photos LIMIT 1"))
        )
        if action == "add":
            if match:
                raise ValueError(f"已添加「{match}」，可使用刷新扫描")
            if any(Path(rel) != Path(f) and Path(rel).is_relative_to(Path(f)) for f in excluded):
                raise ValueError("请先重新添加已移出的上级目录")
            nas_folders.check_directory(root, share, root / rel)
            restoring = any(Path(rel) == Path(f) for f in excluded)
            covered = any(Path(rel).is_relative_to(Path(f)) for f in folders)
            updated = folders if root_mode or (restoring and covered) else nas_folders.normalize(root, share, [*folders, rel])
            nas_folders.change_scope(
                config_manager,
                runtime.db,
                updated,
                excluded=[f for f in excluded if Path(f) != Path(rel)],
                root_mode=root_mode,
            )
            if not req.scan:
                return {"path": rel, "nas_source_folders": updated}
        elif not match:
            raise ValueError("该文件夹不在已索引目录中")
        elif action == "remove":
            updated = [f for f in folders if f != match]
            excluded = [f for f in excluded if not Path(f).is_relative_to(Path(match))]
            if root_mode or match not in folders:
                excluded.append(match)
            if not face_learner_scheduler.stop_for(runtime.library_dir, timeout=10.0):
                raise HTTPException(409, "人脸学习尚未停止，请稍后再移除目录")
            count = nas_folders.change_scope(
                config_manager,
                runtime.db,
                updated,
                match,
                excluded=excluded,
                root_mode=root_mode,
            )
            preview_cache.clear()
            trigger_learning(runtime.db, config_manager.settings, retrain=True, async_retrain=False)
            return {"removed_photos": count, "nas_source_folders": updated}
        elif action != "scan":
            raise HTTPException(404, "未知目录操作")
        return start_import_folder(ImportRequest(folder_path=str(root / (match or rel)), import_mode="index"))
    except (OSError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/catalog/preview")
def preview_catalog() -> dict[str, Any]:
    settings = config_manager.settings
    if settings.is_readonly:
        raise HTTPException(403, "当前工作站为只读模式")
    try:
        return catalog.preview(runtime.db, settings)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise HTTPException(409, f"无法估算索引大小，请检查共享目录。{exc}") from exc


@router.get("/catalog/progress")
async def catalog_progress():
    v3_prog = sync.get_sync_progress()
    if v3_prog.get("active"):
        return v3_prog
    return catalog.get_transfer_progress()


@router.post("/catalog/cancel")
async def cancel_catalog():
    if sync.get_sync_progress().get("active"):
        return {"cancelled": sync.cancel_sync()}
    return {"cancelled": catalog.cancel_transfer()}

def _stop_learning_or_409() -> None:
    if not face_learner_scheduler.stop_for(runtime.library_dir, timeout=10.0):
        raise HTTPException(409, "后台人脸学习尚未停止，请稍后再试")


@router.post("/catalog/{action}")
def transfer_catalog(action: str, plan_id: str | None = None) -> dict[str, Any]:
    settings = config_manager.settings
    if action not in {"publish", "sync"}:
        raise HTTPException(404, "未知操作")
    if settings.is_readonly and action == "publish":
        raise HTTPException(403, "当前电脑角色不允许该操作")
    _stop_learning_or_409()
    try:
        if action == "publish":
            return catalog.publish(runtime.db, settings, expected_plan_id=plan_id)
        info = catalog.sync(runtime.db, settings)
        if not info.get("unchanged"):
            preview_cache.clear()
        return info
    except catalog.PublishPlanMismatch as exc:
        raise HTTPException(409, str(exc)) from exc
    except Exception as exc:
        hint = (
            "恢复连接后请重新保存到 NAS，再通知查阅端同步"
            if action == "publish"
            else "本机上一版仍可用。恢复连接后请再次同步，已校验的缩略图可复用"
        )
        raise HTTPException(409, f"索引传输失败。{hint}。{exc}") from exc


@router.post("/pick-folder")
def pick_folder(title: str = "选择文件夹", initial: str = "") -> dict[str, Any]:
    try:
        if initial:
            if config_manager.settings.is_readonly:
                raise HTTPException(403, "仅维护端可指定 NAS 起始目录")
            if not Path(initial).is_absolute() or ".." in Path(initial).parts:
                raise HTTPException(400, "请填写完整的原片根目录")
        return {"path": folder_picker.choose_folder(title, initial) if initial else folder_picker.choose_folder(title)}
    except folder_picker.PickerBusy:
        raise HTTPException(409, "文件夹选择窗口已打开，请先完成选择或取消。")
    except OSError as exc:
        raise HTTPException(500, f"无法打开选择窗口，请直接粘贴文件夹路径。{exc}") from exc


class OpenFolderRequest(BaseModel):
    path: str


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        st = path.lstat()
    except OSError:
        return False
    return bool(
        stat.S_ISLNK(st.st_mode)
        or getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


def _matches_allowed_root(p: Path, root: Path) -> bool:
    if not root.is_absolute():
        return False
    try:
        rel = p.relative_to(root)
    except ValueError:
        return False
    cur = root
    for part in rel.parts:
        cur = cur / part
        if _is_reparse_or_symlink(cur):
            raise HTTPException(403, "不允许打开链接或跳转目录")
    if _is_reparse_or_symlink(p):
        raise HTTPException(403, "不允许打开链接或跳转目录")
    if p.exists():
        try:
            if not p.resolve(strict=True).is_relative_to(root.resolve(strict=True)):
                raise HTTPException(403, "不允许打开越权目录")
        except OSError as exc:
            raise HTTPException(403, "无法验证目标目录") from exc
    return True


@router.post("/open-folder")
def open_folder(req: OpenFolderRequest) -> dict[str, Any]:
    raw = (req.path or "").strip()
    if not raw or "\x00" in raw:
        raise HTTPException(400, "路径无效")
    p = Path(raw)
    if not p.is_absolute() or ".." in p.parts:
        raise HTTPException(400, "请提供完整的绝对路径")
    if _is_reparse_or_symlink(p):
        raise HTTPException(403, "不允许打开链接或跳转目录")

    settings = config_manager.settings
    allowed = False
    for cfg_root in (settings.photo_root, settings.index_share):
        if cfg_root and cfg_root.strip() and _matches_allowed_root(p, Path(cfg_root.strip())):
            allowed = True
            break
    if not allowed and exporter.is_allowed_export_dir(p):
        allowed = True
    if not allowed:
        raise HTTPException(403, "仅允许打开已配置的图库、索引或本次导出目录")
    if not p.is_dir():
        raise HTTPException(404, "路径不存在")
    resolved = p.resolve(strict=True)
    if os.name == "nt":
        os.startfile(str(resolved))  # type: ignore[attr-defined]
    return {"opened": str(resolved)}


@router.get("/jobs")
async def list_jobs() -> list[dict[str, Any]]:
    return [j.model_dump() for j in job_manager.list_recent(20)]


@router.get("/jobs/{job_id}")
async def get_job(job_id: str) -> dict[str, Any]:
    j = job_manager.get(job_id)
    if not j:
        raise HTTPException(404, "任务不存在")
    return j.model_dump()


@router.post("/jobs/{job_id}/cancel")
async def cancel_job(job_id: str) -> dict[str, Any]:
    return {"cancelled": job_manager.cancel(job_id)}

@router.get("/status")
async def desktop_status():
    job = next((j for j in job_manager.list_recent() if j.status in ("queued", "running")), None)
    v3_prog = sync.get_sync_progress()
    v2_prog = catalog.get_transfer_progress()
    transfer = v3_prog if v3_prog.get("active") else v2_prog
    return {
        "busy": job_manager.busy(),
        "busy_writing": job_manager.busy_writing(),
        "job": job,
        "transfer": transfer,
        "learning": face_learner_scheduler.status(runtime.library_dir),
    }


@router.post("/shutdown")
def shutdown():
    if os.getenv("NAS_CATALOG_DESKTOP") != "1":
        raise HTTPException(403, "仅桌面应用可退出")
    from ..main import trigger_shutdown

    if sync.get_sync_progress()["active"] and not sync.cancel_sync():
        raise HTTPException(409, "正在原子提交同步版本，请稍后退出")
    if catalog.get_transfer_progress()["active"] and not catalog.cancel_transfer():
        raise HTTPException(409, "正在提交索引，请稍后退出")
    for job in job_manager.list_recent():
        if job.status in ("queued", "running"):
            job_manager.cancel(job.id)
    face_learner_scheduler.cancel_for(None)
    trigger_shutdown()
    return {"ok": True}


class SyncRequest(BaseModel):
    include_embeddings: bool | None = None


class ConflictRequest(BaseModel):
    choice: Literal["keep_local", "keep_remote"]


class RollbackRequest(BaseModel):
    revision: int


def _sync_call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except Exception as exc:
        raise HTTPException(409, f"NAS 同步操作失败：{exc}") from exc


def _writable_settings():
    settings = config_manager.settings
    if settings.is_readonly:
        raise HTTPException(403, "只读模式无法修改同步数据")
    return settings


@router.get("/sync/check")
def check_sync():
    return _sync_call(sync.check_remote_status, runtime.db, config_manager.settings)


class SyncProbeRequest(BaseModel):
    index_share: str = ""


_MAX_PROBE_MANIFEST_BYTES = 16 * 1024 * 1024


def _empty_probe(error: str = "") -> dict[str, Any]:
    return {
        "exists": False,
        "protocol": 0,
        "revision": 0,
        "photos": 0,
        "persons": 0,
        "device_name": "",
        "published_at": "",
        "error": error,
    }


def _extract_unc_host(raw: str) -> str:
    norm = raw.replace("/", "\\")
    if norm.upper().startswith("\\\\?\\UNC\\"):
        rest = norm[8:]
    elif norm.startswith("\\\\"):
        rest = norm[2:]
    else:
        return ""
    host = rest.split("\\", 1)[0].strip()
    if host in ("", ".", "?"):
        return ""
    return host


def _is_plain_not_found(exc: OSError) -> bool:
    winerr = getattr(exc, "winerror", None)
    if winerr is not None:
        return winerr in (2, 3)  # ERROR_FILE_NOT_FOUND / ERROR_PATH_NOT_FOUND only (surface WinError 53/67!)
    return isinstance(exc, FileNotFoundError)


def _stat_probe_path(target: Path) -> os.stat_result | None:
    try:
        lst = os.lstat(target)
    except OSError as exc:
        if _is_plain_not_found(exc):
            return None
        raise
    if stat.S_ISLNK(lst.st_mode) or (
        getattr(lst, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    ):
        raise ValueError("不允许访问符号链接或跳转路径")
    try:
        return os.stat(target)
    except OSError as exc:
        if _is_plain_not_found(exc):
            return None
        raise


def _read_bounded_json(path: Path, st: os.stat_result) -> Any:
    if st.st_size > _MAX_PROBE_MANIFEST_BYTES:
        raise ValueError("同步清单文件过大")
    with path.open("rb") as fh:
        raw = fh.read(_MAX_PROBE_MANIFEST_BYTES + 1)
    if len(raw) > _MAX_PROBE_MANIFEST_BYTES:
        raise ValueError("同步清单文件过大")
    return json.loads(raw)


@router.post("/sync/probe")
def probe_sync_share(body: SyncProbeRequest) -> dict[str, Any]:
    """Read-only probe for NasSetup to detect whether an existing shared catalog already exists at index_share."""
    raw = (body.index_share or "").strip()
    if not raw or "\x00" in raw:
        return _empty_probe("")
    p = Path(raw)
    if not p.is_absolute() or ".." in p.parts:
        return _empty_probe("")
    unc_host = _extract_unc_host(raw)
    if unc_host:
        try:
            with socket.create_connection((unc_host, 445), timeout=2.0):
                pass
        except OSError as exc:
            return _empty_probe(f"无法连接 NAS 主机 {unc_host}（SMB 445 端口不可达）：{exc}")
    try:
        root_st = _stat_probe_path(p)
        if root_st is None:
            return _empty_probe("")
        if not stat.S_ISDIR(root_st.st_mode):
            return _empty_probe("所选路径不是有效目录")
        v3_dir = p / "v3"
        v3_dir_st = _stat_probe_path(v3_dir)
        if v3_dir_st is not None and stat.S_ISDIR(v3_dir_st.st_mode):
            v3_manifest = v3_dir / "manifest.json"
            v3_st = _stat_probe_path(v3_manifest)
            if v3_st is not None and stat.S_ISREG(v3_st.st_mode):
                mf = _read_bounded_json(v3_manifest, v3_st)
                if not isinstance(mf, dict) or type(mf.get("protocol")) is not int or mf.get("protocol") != 3:
                    return _empty_probe("NAS v3 同步清单格式无效")
                return {
                    "exists": True,
                    "protocol": 3,
                    "revision": int(mf.get("revision") or 0),
                    "photos": int(mf.get("photo_count") or mf.get("photos") or 0),
                    "persons": int(mf.get("person_count") or mf.get("persons") or 0),
                    "device_name": str(mf.get("device_name") or ""),
                    "published_at": str(mf.get("published_at") or ""),
                    "error": "",
                }
        v2_manifest = p / "index-manifest.json"
        v2_st = _stat_probe_path(v2_manifest)
        if v2_st is not None and stat.S_ISREG(v2_st.st_mode):
            mf = _read_bounded_json(v2_manifest, v2_st)
            if not isinstance(mf, dict) or type(mf.get("version")) is not int or mf.get("version") != 2:
                return _empty_probe("NAS v2 同步清单格式无效")
            return {
                "exists": True,
                "protocol": 2,
                "revision": int(mf.get("revision") or 0),
                "photos": int(mf.get("photos") or 0),
                "persons": int(mf.get("persons") or 0),
                "device_name": "",
                "published_at": str(mf.get("published_at") or ""),
                "error": "",
            }
        return _empty_probe("")
    except (OSError, ValueError, TypeError) as exc:
        return _empty_probe(str(exc))


@router.get("/sync/progress")
async def sync_progress():
    return sync.get_sync_progress()


@router.post("/sync/cancel")
async def sync_cancel():
    return {"cancelled": sync.cancel_sync()}


@router.post("/sync/purge-embeddings")
def purge_sync_embeddings():
    settings = _writable_settings()
    _stop_learning_or_409()
    return _sync_call(sync.purge_remote_embeddings, runtime.db, settings)


class CleanupRequest(BaseModel):
    plan_id: str


def _cleanup_settings():
    settings = _writable_settings()
    if settings.catalog_role == "reader":
        raise HTTPException(403, "查阅端无法清理同步数据")
    return settings


@router.get("/sync/cleanup/preview")
def preview_sync_cleanup():
    return _sync_call(maintenance.preview_cleanup, _cleanup_settings())


@router.post("/sync/cleanup")
def cleanup_sync(body: CleanupRequest):
    return _sync_call(maintenance.cleanup, _cleanup_settings(), body.plan_id)


@router.post("/sync/run")
def run_sync(body: SyncRequest | None = None):
    settings = _writable_settings()
    _stop_learning_or_409()
    result = _sync_call(sync.sync_bidirectional, runtime.db, settings,
                        include_embeddings=body.include_embeddings if body else None)
    if result.get("pulled_ops") or result.get("bootstrapped_local") or result.get("downloaded_media"):
        preview_cache.clear()
    if not settings.is_readonly:
        scope = nas_folders.read_scope(runtime.db)
        if scope and isinstance(scope, dict) and "selected" in scope:
            synced_selected = scope.get("selected") or []
            if synced_selected != config_manager.settings.nas_source_folders:
                try:
                    config_manager.update({"nas_source_folders": synced_selected})
                except (OSError, ValueError):
                    pass
    return result


@router.get("/sync/conflicts")
def sync_conflicts():
    return {"conflicts": sync.list_conflicts(runtime.db, only_open=True)}


@router.post("/sync/conflicts/resolve-all")
def resolve_all_sync_conflicts(body: ConflictRequest):
    _writable_settings()
    _stop_learning_or_409()
    result = _sync_call(sync.resolve_all_conflicts, runtime.db, body.choice)
    preview_cache.clear()
    return result


@router.post("/sync/conflicts/{conflict_id}/resolve")
def resolve_sync_conflict(conflict_id: str, body: ConflictRequest):
    _writable_settings()
    _stop_learning_or_409()
    result = _sync_call(sync.resolve_conflict, runtime.db, conflict_id, body.choice)
    preview_cache.clear()
    return result


@router.get("/sync/revisions")
def sync_revisions():
    return {"revisions": _sync_call(sync.list_revisions, config_manager.settings)}


@router.post("/sync/rollback")
def rollback_sync(body: RollbackRequest):
    settings = _writable_settings()
    _stop_learning_or_409()
    return _sync_call(sync.rollback_revision, runtime.db, settings, body.revision)


class IssueStatus(BaseModel):
    status: Literal["open", "ignored", "resolved"]


class IssueRetry(BaseModel):
    issue_ids: list[str] = []


@router.get("/issues")
def issues(status: str = "open", category: str = "", q: str = "", limit: int = 200, offset: int = 0):
    return runtime.db.list_issues(status=status, category=category, q=q, limit=limit, offset=offset)


@router.get("/issues/export.csv")
def issue_export(status: str = "all", category: str = ""):
    return StreamingResponse(issue_tracker.csv_chunks(runtime.db, status=status, category=category),
                             media_type="text/csv", headers={"Content-Disposition": 'attachment; filename="issues.csv"'})


@router.post("/issues/audit")
def audit_issues():
    def work(job, cancel):
        result = issue_tracker.audit_unindexed_originals(
            runtime.db, config_manager.settings, cancel_ev=cancel,
            progress_cb=lambda i, n, msg: job_manager.update(job, i, n, msg))

        count = result["probed"]
        job_manager.update(job, count, count, f"已核对 {result['scanned_pairs']} 组原片，发现 {count} 组未入库")
        return result

    return job_manager.start("audit_issues", work, "正在核对原片目录").model_dump()


class IssueIgnoreBatch(BaseModel):
    category: str = ""
    q: str = ""


@router.post("/issues/ignore-filtered")
def ignore_filtered_issues(req: IssueIgnoreBatch) -> dict[str, Any]:
    if config_manager.settings.is_readonly:
        raise HTTPException(403, "只读模式无法修改问题状态")
    db = runtime.db
    conds = ["status='open'"]
    params: list[Any] = []
    if req.category.strip():
        conds.append("category=?")
        params.append(req.category.strip())
    if req.q.strip():
        like = "%" + req.q.strip().replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
        conds.append("(rel_path LIKE ? ESCAPE '!' OR file_name LIKE ? ESCAPE '!' OR detail LIKE ? ESCAPE '!')")
        params.extend([like, like, like])
    from ..database import now_iso
    with db.transaction() as conn:
        cur = conn.execute(
            f"UPDATE issue_log SET status='ignored', last_seen_at=? WHERE {' AND '.join(conds)}",
            (now_iso(), *params),
        )
        updated = int(cur.rowcount or 0)
    return {"ignored": updated}


@router.post("/issues/{issue_id}/status")
def change_issue(issue_id: str, req: IssueStatus):
    try:
        return runtime.db.set_issue_status(issue_id, req.status)
    except KeyError as exc:
        raise HTTPException(404, "问题记录不存在") from exc


def _issue_path(rel: str) -> Path:
    from ..services.library import JPG_EXTS, RAW_EXTS

    root = Path(config_manager.settings.photo_root)
    if not rel or not root.is_absolute():
        raise ValueError("无效原片路径")
    catalog.check_relative(rel, JPG_EXTS | RAW_EXTS)
    path = root / rel
    current = root
    for part in Path(rel).parts:
        current /= part
        if current.is_symlink() or getattr(current.lstat(), "st_file_attributes", 0) & 1024:
            raise ValueError("不支持链接路径")
    if not path.resolve(strict=True).is_relative_to(root.resolve()) or not path.is_file():
        raise ValueError("无效原片路径")
    return path


@router.post("/issues/{issue_id}/reveal")
def reveal_issue(issue_id: str):
    row = runtime.db.fetchone("SELECT rel_path FROM issue_log WHERE id=?", (issue_id,))
    if not row:
        raise HTTPException(404, "问题记录不存在")
    try:
        folder_picker.reveal_in_explorer(_issue_path(row["rel_path"]))
    except (ValueError, OSError, RuntimeError) as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True}


@router.post("/issues/retry")
def retry_issues(req: IssueRetry):
    from .photos import _index_nas_pair_fast, _analyze_nas_photo
    from ..services.library import JPG_EXTS, RAW_EXTS

    def work(job, cancel):
        db = runtime.db
        settings = config_manager.settings
        root = Path(settings.photo_root)
        share = Path(settings.index_share) if settings.index_share.strip() else None
        scope = nas_folders.read_scope(db)
        excluded_roots = [root / f for f in scope.get("excluded", [])]
        ids = list(dict.fromkeys(req.issue_ids)) or [
            row["id"] for row in db.fetchall("SELECT id FROM issue_log WHERE status='open'")]
        resolved = failed = analyzed = 0
        for i, iid in enumerate(ids, 1):
            if cancel.is_set():
                break
            row = db.fetchone("SELECT * FROM issue_log WHERE id=?", (iid,))
            if not row:
                failed += 1
                continue
            rel = row["rel_path"]
            pid = row["photo_id"]
            job_manager.update(job, i-1, len(ids), f"重试 {i}/{len(ids)} · {row['file_name']}")
            path = None
            try:
                path = _issue_path(rel)
                if any(path.is_relative_to(ex) for ex in excluded_roots) or (
                    share is not None and share.is_absolute() and path.is_relative_to(share)
                ):
                    raise ValueError("该文件夹已移出图库，请先重新添加")
                existing = db.fetchone("SELECT scanned FROM visible_photos WHERE id=?", (pid,)) if pid else None
                if existing is None:
                    ext = path.suffix.lower()
                    if ext not in JPG_EXTS | RAW_EXTS:
                        raise ValueError("不支持的原片格式")
                    stem_lower = path.stem.lower()
                    jpg: Path | None = path if ext in JPG_EXTS else None
                    raw: Path | None = path if ext in RAW_EXTS else None
                    with os.scandir(path.parent) as entries:
                        siblings = sorted(entries, key=lambda e: e.name.lower())
                    for item in siblings:
                        cand = Path(item.path)
                        if cand.stem.lower() != stem_lower:
                            continue
                        cand_ext = cand.suffix.lower()
                        if cand_ext not in JPG_EXTS and cand_ext not in RAW_EXTS:
                            continue
                        try:
                            info = item.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        if (
                            stat.S_ISLNK(info.st_mode)
                            or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
                            or not stat.S_ISREG(info.st_mode)
                        ):
                            continue
                        if cand_ext in JPG_EXTS and jpg is None:
                            jpg = _issue_path(cand.relative_to(root).as_posix())
                        elif cand_ext in RAW_EXTS and raw is None:
                            raw = _issue_path(cand.relative_to(root).as_posix())
                    for item in siblings:
                        if item.name.lower() == path.name.lower():
                            exact = _issue_path((path.parent / item.name).relative_to(root).as_posix())
                            if ext in JPG_EXTS:
                                jpg = exact
                            else:
                                raw = exact
                            break
                    relative = path.parent.relative_to(root)
                    event = relative.as_posix() if relative.parts else (root.name or root.drive.split("\\")[-1] or "图库根目录")
                    pid, _, scan = _index_nas_pair_fast(jpg, raw, event)
                else:
                    scan = not bool(existing["scanned"])
                if scan:
                    _analyze_nas_photo(pid)
                    analyzed += 1
                db.execute("UPDATE issue_log SET retry_count=retry_count+1 WHERE id=?", (iid,))
                db.resolve_issue(rel_path=rel, photo_id=pid)
                resolved += 1
            except Exception as exc:
                failed += 1
                size, stamp = issue_tracker._safe_stat(path)
                category = issue_tracker.classify_error(exc)
                if path and not size:
                    category = "empty_file"
                elif pid and category == "import_failed":
                    category = "analysis_failed"
                db.record_issue(rel, row["file_name"], category, str(exc), photo_id=pid,
                                file_size=size, mtime_ns=stamp)
        if analyzed and not cancel.is_set():
            face_learner_scheduler.run_exclusive(db, config_manager.settings, cancel_ev=cancel)
        job_manager.update(job, resolved + failed, len(ids), f"重试完成，恢复 {resolved} 项，失败 {failed} 项")
        return {"resolved": resolved, "failed": failed, "analyzed": analyzed}

    return job_manager.start("retry_issues", work, "正在重试原片").model_dump()
