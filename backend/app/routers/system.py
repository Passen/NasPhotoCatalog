from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ..config import AppSettings, config_manager, is_reader_env
from ..runtime import runtime
from ..services.face_learning import face_learner_scheduler
from .people import trigger_learning
from ..services import catalog, folder_picker, nas_folders
from ..services.jobs import job_manager
from ..services.library import preview_cache

router = APIRouter(prefix="/api/system", tags=["system"])


@router.get("/info")
def get_system_info(load_engines: bool = True) -> dict[str, Any]:
    db = runtime.db
    role = config_manager.settings.catalog_role
    photo_count = int((db.fetchone("SELECT COUNT(*) AS c FROM visible_photos") or {"c": 0})["c"])
    person_count = int((db.fetchone("SELECT COUNT(*) AS c FROM nas_people") or {"c": 0})["c"])
    pending_analysis_count = (
        int((db.fetchone("SELECT COUNT(*) AS c FROM photos WHERE archived=0 AND scanned=0") or {"c": 0})["c"])
        if role == "publisher"
        else 0
    )
    if role == "reader":
        face = {"ready": False, "backend": "NAS 人物索引", "provider": "只读", "embedding_dim": 0}
    elif load_engines or runtime._face_engine is not None:
        face = runtime.face_engine.status()
    else:
        face = {"ready": False, "deferred": True, "backend": "", "provider": "", "embedding_dim": 0}

    return {
        "settings": config_manager.settings.client_settings(),
        "reader_only": is_reader_env(),
        "face_engine": face,
        "library_stats": {
            "learning_status": face_learner_scheduler.status(runtime.library_dir),
            "library_dir": str(runtime.library_dir),
            "photo_count": photo_count,
            "person_count": person_count,
            "pending_analysis_count": pending_analysis_count,
            "excluded_folders": nas_folders.read_scope(db).get("excluded", []) if role == "publisher" else [],
            "empty_removal": role == "publisher" and not photo_count and bool(
                db.fetchone(
                    "SELECT 1 FROM nas_state WHERE key='empty_removal' AND value=?",
                    (config_manager.settings.index_share,),
                )
            ),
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
        if current.catalog_role != "publisher" or patch.get("catalog_role", "publisher") != "publisher":
            raise HTTPException(403, "只有维护端能配置索引子目录")
        if Path(photo_root) == Path(current.photo_root) and (
            current.nas_source_folders or runtime.db.fetchone("SELECT 1 FROM visible_photos LIMIT 1")
        ):
            raise HTTPException(409, "请使用已索引目录中的添加或移出操作")
    elif Path(photo_root) != Path(current.photo_root):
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
        if candidate.catalog_role == "publisher" and Path(candidate.photo_root).is_relative_to(Path(candidate.index_share)):
            raise ValueError("索引目录会被排除扫描，请选择原片目录下的专用子目录或独立共享目录")
        if any(".." in Path(s).parts for s in (candidate.photo_root, candidate.index_share)):
            raise ValueError("路径不能包含上级目录")
        if patch.get("nas_source_folders"):
            nas_folders.scan_paths(candidate, Path(candidate.photo_root))
        for folder in (candidate.photo_root, candidate.index_share):
            if Path(candidate.library_dir).is_relative_to(Path(folder)):
                raise ValueError("本机工作目录不能位于共享目录下")
        if candidate.active_dir != runtime.library_dir:
            candidate.active_dir.mkdir(parents=True, exist_ok=True)
        previous = current
        if (
            candidate.active_dir != previous.active_dir
            and previous.catalog_role == "publisher"
            and previous.nas_source_folders
            and not nas_folders.read_scope(runtime.db)
        ):
            old = runtime.db
            with old.transaction() as conn:
                nas_folders.save_scope(conn, previous.nas_source_folders, [])
        updated = config_manager.update(patch)
        db = runtime.db
        if previous.active_dir != updated.active_dir:
            job_manager.clear_finished()
        if updated.catalog_role == "publisher":
            if setup_scope:
                with db.transaction() as conn:
                    nas_folders.save_scope(conn, updated.nas_source_folders or None, [])
            elif previous.active_dir != updated.active_dir:
                scope = nas_folders.read_scope(db)
                if scope:
                    try:
                        updated = config_manager.update({"nas_source_folders": scope["selected"] or []})
                    except (ValueError, OSError):
                        config_manager.update(previous.model_dump())
                        raise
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
    if settings.catalog_role != "publisher":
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
            face_learner_scheduler.cancel_for(runtime.library_dir)
            face_learner_scheduler.wait_idle(2.0)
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
    if settings.catalog_role != "publisher":
        raise HTTPException(403, "仅维护端可以估算索引大小")
    try:
        return catalog.preview(runtime.db, settings)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise HTTPException(409, f"无法估算索引大小，请检查共享目录。{exc}") from exc


@router.get("/catalog/progress")
def catalog_progress():
    return catalog.get_transfer_progress()


@router.post("/catalog/cancel")
def cancel_catalog():
    return {"cancelled": catalog.cancel_transfer()}

@router.post("/catalog/{action}")
def transfer_catalog(action: str) -> dict[str, Any]:
    settings = config_manager.settings
    if (settings.catalog_role, action) not in {("publisher", "publish"), ("reader", "sync")}:
        raise HTTPException(403, "当前电脑角色不允许该操作")
    try:
        if action == "publish":
            return catalog.publish(runtime.db, settings)
        info = catalog.sync(runtime.db, settings)
        if not info.get("unchanged"):
            preview_cache.clear()
        return info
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
            if config_manager.settings.catalog_role != "publisher":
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


@router.post("/open-folder")
def open_folder(req: OpenFolderRequest) -> dict[str, Any]:
    p = Path(req.path)
    if not p.is_dir():
        raise HTTPException(404, "路径不存在")
    if os.name == "nt":
        os.startfile(str(p))  # type: ignore[attr-defined]
    return {"opened": str(p)}


@router.get("/jobs")
def list_jobs() -> list[dict[str, Any]]:
    return [j.model_dump() for j in job_manager.list_recent(20)]


@router.get("/jobs/{job_id}")
def get_job(job_id: str) -> dict[str, Any]:
    j = job_manager.get(job_id)
    if not j:
        raise HTTPException(404, "任务不存在")
    return j.model_dump()


@router.post("/jobs/{job_id}/cancel")
def cancel_job(job_id: str) -> dict[str, Any]:
    return {"cancelled": job_manager.cancel(job_id)}
