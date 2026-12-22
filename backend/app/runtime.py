from __future__ import annotations

import threading
from contextlib import ExitStack
from pathlib import Path

from .config import config_manager, AppSettings
from .services.sync.locking import smb_commit_lock
from .services.face_learning import face_learner_scheduler
from .database import Database
from .services.face_engine import FaceEngine
from .services.library import preview_cache


class LibraryBusy(RuntimeError):
    """Another backend owns this local workspace."""


class WorkspaceDatabase(Database):
    """Hold an OS file handle from before migrations until all SQLite readers are closed."""

    def __init__(self, library_dir: Path) -> None:
        library_dir = Path(library_dir)
        if not library_dir.is_absolute() or library_dir.drive.startswith("\\\\") or library_dir.resolve().drive.startswith("\\\\"):
            raise ValueError("工作库必须使用本机绝对路径")
        library_dir.mkdir(parents=True, exist_ok=True)
        if library_dir.resolve().drive.startswith("\\\\"):
            raise ValueError("工作库必须使用本机绝对路径")
        self._ownership = ExitStack()
        try:
            self._ownership.enter_context(smb_commit_lock(library_dir / ".npc-workspace.lock", timeout_s=0.5))
        except TimeoutError as exc:
            raise LibraryBusy("此图库已在另一个程序中打开，请先退出该程序再打开图库。") from exc
        try:
            super().__init__(library_dir)
        except BaseException:
            self._ownership.close()
            raise

    def close(self) -> None:
        try:
            super().close()
        finally:
            self._ownership.close()


class RuntimeContext:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._db: Database | None = None
        self._face_engine: FaceEngine | None = None

    @property
    def library_dir(self) -> Path:
        return config_manager.settings.active_dir

    @property
    def db(self) -> Database:
        with self._lock:
            target = self.library_dir
            if self._db is None or self._db.library_dir.resolve() != target.resolve():
                self._switch(target)
            return self._db

    @staticmethod
    def _save_settings(db, patch, prepare):
        if not prepare:
            return config_manager.update(patch)
        previous = config_manager.settings
        try:
            with db.transaction() as conn:
                prepare(db, conn, patch)
                return config_manager.update(patch)
        except BaseException:
            if config_manager.settings is not previous:
                config_manager.update(previous.model_dump())
            raise

    def _switch(self, target: Path, patch: dict | None = None, prepare=None) -> None:
        # Never close the last working DB or save the proposed path before gaining ownership.
        previous = self._db
        candidate = WorkspaceDatabase(target)
        try:
            if previous and not face_learner_scheduler.stop_for(previous.library_dir, timeout=10.0):
                raise LibraryBusy("后台人脸学习尚未停止，请稍后再切换工作库")
            if patch is not None:
                self._save_settings(candidate, patch, prepare)
        except BaseException:
            candidate.close()
            raise
        self._db = candidate
        preview_cache.clear()
        if previous:
            previous.close()

    def configure(self, patch: dict, *, prepare=None) -> AppSettings:
        with self._lock:
            target = AppSettings.model_validate({**config_manager.settings.model_dump(), **patch}).active_dir
            if self._db and target.resolve() == self._db.library_dir.resolve():
                return self._save_settings(self._db, patch, prepare)
            self._switch(target, patch, prepare)
            return config_manager.settings

    @property
    def face_engine(self) -> FaceEngine:
        with self._lock:
            if self._face_engine is None:
                self._face_engine = FaceEngine(Path(config_manager.settings.models_dir))
            return self._face_engine

    def reload_library(self, new_dir: str) -> None:
        self.configure({"library_dir": new_dir})


runtime = RuntimeContext()
