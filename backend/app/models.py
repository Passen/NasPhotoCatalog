from __future__ import annotations

from typing import Any, Literal
from pydantic import BaseModel, Field


class FaceBox(BaseModel):
    id: str
    photo_id: str
    x: float
    y: float
    w: float
    h: float
    det_score: float = 0.0
    sharpness: float = 0.0
    salience_score: float = 0.0
    yaw: float | None = None
    pitch: float | None = None
    is_background: bool = False
    crop_url: str = ""
    person_id: str | None = None
    person_name: str | None = None
    suggested_person_id: str | None = None
    suggested_person_name: str | None = None
    cluster_id: int | None = None
    assignment_source: str = "unassigned"
    confidence: float = 0.0


class PhotoSummary(BaseModel):
    id: str
    file_name: str
    rel_path: str = ""
    has_raw: bool = False
    use_raw: bool = False
    batch_name: str = ""
    stage: str = ""
    tags: str = ""
    captured_at: str = ""
    width: int = 0
    height: int = 0
    scanned: bool = False
    thumb_url: str = ""
    person_names: list[str] = Field(default_factory=list)
    face_count: int = 0
    faces: list[FaceBox] = Field(default_factory=list)


class PersonOut(BaseModel):
    id: str
    name: str
    role_tag: str = ""
    cover_face_id: str | None = None
    cover_locked: bool = False
    cover_url: str = ""
    face_count: int = 0
    confirmed_count: int = 0
    rejected_count: int = 0
    photo_count: int = 0
    threshold_override: float | None = None


class ClusterOut(BaseModel):
    cluster_id: int
    face_count: int
    photo_count: int = 0
    date_span: str = ""
    top_batches: list[str] = Field(default_factory=list)
    top_folders: list[str] = Field(default_factory=list)
    sample_faces: list[FaceBox]


class PendingItem(BaseModel):
    face: FaceBox
    photo_file_name: str
    photo_thumb_url: str
    photo_batch: str
    suggested_person: PersonOut


class ImportRequest(BaseModel):
    folder_path: str
    batch_name: str = ""
    recursive: bool = True
    import_mode: Literal["index"] | None = None
    run_face_scan: bool = True


class ExportRequest(BaseModel):
    folder: str = ""
    direct_only: bool = False
    q: str = ""
    date_from: str = ""
    date_to: str = ""
    photo_ids: list[str] = Field(default_factory=list)
    batch_name: str = ""
    person_ids: list[str] = Field(default_factory=list)
    person_mode: Literal["all", "any"] = "all"
    role_tag: str | None = None
    only_raw: bool = False
    output_dir: str
    group_by_person: bool = False
    group_by_all_persons: bool = False
    preserve_structure: bool = False
    file_format: Literal["both", "jpg", "raw"] = "both"
    use_hardlinks: bool = False


class JobState(BaseModel):
    id: str
    kind: str
    status: Literal["queued", "running", "done", "failed", "cancelled"] = "queued"
    progress: float = 0.0
    current: int = 0
    total: int = 0
    message: str = ""
    result: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
