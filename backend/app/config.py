from __future__ import annotations

import hashlib
import json
import os
import socket
import tempfile
import uuid
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationInfo, field_validator, model_validator

ROOT_DIR = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = Path(
    os.environ.get("NAS_CATALOG_CONFIG")
    or os.environ.get("AUTOSELECTZP_CONFIG")
    or str(ROOT_DIR / ("reader.json" if "1" in (os.environ.get("NAS_CATALOG_READER"), os.environ.get("AUTOSELECTZP_READER")) else "config.json"))
)


def is_reader_env() -> bool:
    """Honor explicit read-only / legacy reader environment overrides cleanly."""
    return any(os.environ.get(k) == "1" for k in ("NAS_CATALOG_READONLY", "NAS_CATALOG_READER", "AUTOSELECTZP_READER"))


def _default_device_name() -> str:
    try:
        return socket.gethostname().strip() or "Workstation"
    except Exception:
        return "Workstation"


class AppSettings(BaseModel):
    library_dir: str = str(DEFAULT_CONFIG_PATH.parent / "library_data")
    workspace_dir: str = ""
    catalog_role: Literal["workspace", "publisher", "reader"] = "workspace"
    device_id: str = Field(default_factory=lambda: uuid.uuid4().hex[:16])
    device_name: str = Field(default_factory=_default_device_name)
    catalog_id: str = ""
    photo_root: str = ""
    index_share: str = ""
    nas_source_folders: list[str] = Field(default_factory=list)
    models_dir: str = str(ROOT_DIR / "models")
    check_updates_on_start: bool = True
    sync_embeddings: bool = False
    passerby_min_rel_size: float = 0.022
    passerby_min_sharpness: float = 16.0
    passerby_max_yaw: float = 68.0
    face_auto_threshold: float = 0.60
    face_suggest_threshold: float = 0.42
    face_cluster_eps: float = 0.42

    @field_validator("nas_source_folders")
    @classmethod
    def normalize_folders(cls, values: list[str], info: ValidationInfo) -> list[str]:
        if not values:
            return []
        from .services.nas_folders import normalize
        return normalize(Path(info.data.get("photo_root", "")), Path(info.data.get("index_share", "")), values)

    @field_validator("library_dir", "models_dir", mode="before")
    @classmethod
    def workstation_path(cls, value, info):
        default = ROOT_DIR / ("library_data" if info.field_name == "library_dir" else "models")
        if not isinstance(value, (str, Path)):
            raise ValueError("需要本机路径")
        path = Path(value or default)
        if not path.is_absolute() or path.drive.startswith("\\\\") or ".." in path.parts:
            raise ValueError("请填写本机绝对路径")
        if path.resolve().drive.startswith("\\\\"):
            raise ValueError("工作目录不能重定向到网络共享")
        return str(path)

    @field_validator("workspace_dir", mode="before")
    @classmethod
    def optional_workstation_path(cls, value):
        if not value:
            return ""
        if not isinstance(value, (str, Path)):
            raise ValueError("需要本机路径")
        path = Path(value)
        if not path.is_absolute() or path.drive.startswith("\\\\") or ".." in path.parts:
            raise ValueError("工作区目录必须为本机绝对路径")
        if path.resolve().drive.startswith("\\\\"):
            raise ValueError("工作区目录不能重定向到网络共享")
        return str(path)

    @model_validator(mode="after")
    def validate_locations(self):
        # Empty paths are allowed only for the first-run setup screen.
        for value in (self.photo_root, self.index_share):
            if not value:
                continue
            folder = Path(value)
            if not folder.is_absolute() or ".." in folder.parts:
                raise ValueError("请填写完整的共享路径")
            if Path(self.library_dir).is_relative_to(folder):
                raise ValueError("本机工作目录不能位于共享目录下")
            if self.workspace_dir and Path(self.workspace_dir).is_relative_to(folder):
                raise ValueError("本机工作区目录不能位于共享目录下")
        if self.photo_root and self.index_share and Path(self.photo_root).is_relative_to(Path(self.index_share)):
            raise ValueError("原片目录不能位于索引目录内")
        return self

    def client_settings(self) -> dict[str, Any]:
        return self.model_dump()

    @property
    def is_readonly(self) -> bool:
        return is_reader_env()

    @property
    def active_dir(self) -> Path:
        if self.workspace_dir:
            return Path(self.workspace_dir)
        base = Path(self.library_dir)
        # Zero-rescan compatibility: preserve legacy Publisher & Reader local DB paths automatically.
        root_key = os.path.normcase(os.path.normpath(self.photo_root))
        pub_dir = base / ("nas-publisher-" + hashlib.sha256(root_key.encode()).hexdigest()[:16])
        reader_key = root_key + "|" + os.path.normcase(os.path.normpath(self.index_share))
        reader_dir = base / ("nas-reader-" + hashlib.sha256(reader_key.encode()).hexdigest()[:16])
        # Read-only / legacy reader mode MUST remain strictly isolated from an editable workspace DB.
        if self.is_readonly or self.catalog_role == "reader":
            return reader_dir
        if (pub_dir / "library.db").is_file():
            return pub_dir
        if (reader_dir / "library.db").is_file():
            return reader_dir
        return pub_dir


class ConfigManager:
    def __init__(self, path: Path = DEFAULT_CONFIG_PATH) -> None:
        self.path = path
        self._settings = self._load()

    def _load(self) -> AppSettings:
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8-sig"))
                if is_reader_env():
                    data["catalog_role"] = "reader"
                elif data.get("catalog_role") in (None, "", "publisher", "reader"):
                    # Preserve smooth upgrade: all terminals operate as unified editable workspaces.
                    data["catalog_role"] = "workspace"
                changed = False
                if not data.get("device_id"):
                    data["device_id"] = uuid.uuid4().hex[:16]
                    changed = True
                if not data.get("device_name"):
                    data["device_name"] = _default_device_name()
                    changed = True
                settings = AppSettings.model_validate(data)
                if changed:
                    try:
                        self._write(settings)
                    except OSError:
                        pass
                return settings
            except (OSError, ValueError) as exc:
                raise ValueError(f"无法读取配置，已保留原文件。{self.path}") from exc
        s = AppSettings(catalog_role="reader" if is_reader_env() else "workspace")
        self._write(s)
        return s

    def _write(self, settings: AppSettings) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Unique sibling files avoid overwriting a pre-existing .tmp or following its links.
        with tempfile.TemporaryDirectory(dir=self.path.parent, prefix=".settings-") as temp:
            staged = Path(temp) / "settings.tmp"
            staged.write_text(settings.model_dump_json(indent=2), encoding="utf-8")
            os.replace(staged, self.path)

    @property
    def settings(self) -> AppSettings:
        return self._settings

    def update(self, patch: dict[str, Any]) -> AppSettings:
        merged = self._settings.model_dump()
        merged.update(patch)
        updated = AppSettings.model_validate(merged)
        self._write(updated)
        self._settings = updated
        return self._settings

    def save(self) -> None:
        self._write(self._settings)


config_manager = ConfigManager()
