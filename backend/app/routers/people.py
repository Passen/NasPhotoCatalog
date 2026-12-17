from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from ..config import config_manager
from ..models import ClusterOut, FaceBox, PendingItem, PersonOut
from ..runtime import runtime
from ..services.face_learning import ActiveFaceLearner

router = APIRouter(prefix="/api/people", tags=["people"])


def _build_person_out(row: dict[str, Any]) -> PersonOut:
    return PersonOut(
        id=row["id"],
        name=row["name"],
        role_tag=row.get("role_tag", ""),
        cover_face_id=row.get("cover_face_id"),
        cover_url=f"/api/people/faces/{row['cover_face_id']}/crop" if row.get("cover_face_id") else "",
        face_count=int(row.get("face_count", 0)),
        confirmed_count=int(row.get("confirmed_count", 0)),
        rejected_count=int(row.get("rejected_count", 0)),
        photo_count=int(row.get("photo_count", 0)),
        threshold_override=row.get("threshold_override"),
    )


def _row_to_facebox(r: dict[str, Any]) -> FaceBox:
    return FaceBox(
        id=r["id"],
        photo_id=r["photo_id"],
        x=r["x"],
        y=r["y"],
        w=r["w"],
        h=r["h"],
        det_score=r.get("det_score", 0.0),
        sharpness=r.get("sharpness", 0.0),
        salience_score=r.get("salience_score", 0.0),
        yaw=r.get("yaw"),
        pitch=r.get("pitch"),
        is_background=bool(r.get("is_background")),
        crop_url=f"/api/people/faces/{r['id']}/crop" if r.get("crop_rel_path") else "",
        person_id=r.get("person_id"),
        person_name=r.get("person_name"),
        suggested_person_id=r.get("suggested_person_id"),
        suggested_person_name=r.get("suggested_person_name"),
        cluster_id=r.get("cluster_id"),
        assignment_source=r.get("assignment_source", "unassigned"),
        confidence=r.get("confidence", 0.0),
    )


_FACE_LIGHT_COLS = (
    "f.id, f.photo_id, f.x, f.y, f.w, f.h, f.det_score, f.sharpness, f.salience_score, "
    "f.yaw, f.pitch, f.is_background, f.crop_rel_path, f.person_id, "
    "f.suggested_person_id, f.cluster_id, f.assignment_source, f.confidence"
)


@router.get("")
def list_people() -> dict[str, Any]:
    db = runtime.db
    rows = db.fetchall(
        """
        WITH face_agg AS (
            SELECT f.person_id,
                   COUNT(*) AS face_count,
                   COUNT(DISTINCT f.photo_id) AS photo_count,
                   SUM(CASE WHEN f.assignment_source='manual' THEN 1 ELSE 0 END) AS confirmed_count
            FROM faces f INDEXED BY idx_face_stats
            JOIN photos p INDEXED BY idx_visible_ids ON p.id=f.photo_id AND p.archived=0
            WHERE f.is_background=0 AND f.person_id IS NOT NULL
            GROUP BY f.person_id
        ),
        rej_agg AS (
            SELECT fb.person_id, COUNT(*) AS rejected_count
            FROM face_feedback fb
            CROSS JOIN faces vf ON vf.id=fb.face_id
            CROSS JOIN photos p ON p.id=vf.photo_id AND p.archived=0
            WHERE feedback_type='rejected'
            GROUP BY fb.person_id
        )
        SELECT p.*,
               COALESCE(fa.face_count, 0) AS face_count,
               COALESCE(fa.photo_count, 0) AS photo_count,
               COALESCE(fa.confirmed_count, 0) AS confirmed_count,
               COALESCE(ra.rejected_count, 0) AS rejected_count
        FROM persons p
        LEFT JOIN face_agg fa ON fa.person_id=p.id
        LEFT JOIN rej_agg ra ON ra.person_id=p.id
        ORDER BY photo_count DESC, p.name ASC
        """
    )
    rejected = sum(r["rejected_count"] for r in rows)
    rows = [r for r in rows if r["photo_count"]]
    stats = db.fetchone(
        """
        SELECT
            SUM(CASE WHEN f.is_background=0 THEN 1 ELSE 0 END) AS fg_faces,
            SUM(CASE WHEN f.is_background=1 THEN 1 ELSE 0 END) AS bg_faces,
            SUM(CASE WHEN f.is_background=0 AND f.assignment_source='auto' THEN 1 ELSE 0 END) AS auto_faces,
            SUM(CASE WHEN f.is_background=0 AND f.assignment_source='manual' THEN 1 ELSE 0 END) AS manual_faces,
            SUM(CASE WHEN f.is_background=0 AND f.assignment_source='suggested' THEN 1 ELSE 0 END) AS pending_faces,
            COUNT(DISTINCT CASE WHEN f.is_background=0 AND f.assignment_source='unassigned' THEN f.cluster_id END) AS cluster_count
        FROM faces f INDEXED BY idx_face_stats
        JOIN photos p INDEXED BY idx_visible_ids ON p.id=f.photo_id AND p.archived=0
        """
    ) or {}
    return {
        "persons": [_build_person_out(r).model_dump() for r in rows],
        "stats": {
            "total_persons": len(rows),
            "fg_faces": int(stats.get("fg_faces") or 0),
            "bg_faces": int(stats.get("bg_faces") or 0),
            "auto_faces": int(stats.get("auto_faces") or 0),
            "manual_faces": int(stats.get("manual_faces") or 0),
            "pending_faces": int(stats.get("pending_faces") or 0),
            "cluster_count": int(stats.get("cluster_count") or 0),
            "hard_negatives": rejected,
        },
    }


class PersonCreate(BaseModel):
    name: str
    role_tag: str = ""


@router.post("")
def create_person(body: PersonCreate) -> dict[str, Any]:
    try:
        p = runtime.db.get_or_create_person(body.name, body.role_tag)
        return _build_person_out(p).model_dump()
    except ValueError as exc:
        raise HTTPException(400, str(exc))


class PersonPatch(BaseModel):
    name: str | None = None
    role_tag: str | None = None
    threshold_override: float | None = None


@router.patch("/{person_id}")
def update_person(person_id: str, body: PersonPatch) -> dict[str, Any]:
    db = runtime.db
    existing = db.fetchone("SELECT * FROM persons WHERE id=?", (person_id,))
    if not existing:
        raise HTTPException(404, "人物不存在")
    if body.name is not None:
        clean = body.name.strip()
        if not clean:
            raise HTTPException(400, "姓名不能为空")
        db.execute("UPDATE persons SET name=? WHERE id=?", (clean, person_id))
    if body.role_tag is not None:
        db.execute("UPDATE persons SET role_tag=? WHERE id=?", (body.role_tag.strip(), person_id))
    if body.threshold_override is not None:
        val = max(0.35, min(0.92, body.threshold_override)) if body.threshold_override > 0 else None
        db.execute("UPDATE persons SET threshold_override=? WHERE id=?", (val, person_id))
    updated = db.fetchone("SELECT * FROM persons WHERE id=?", (person_id,))
    return _build_person_out(updated).model_dump()  # type: ignore


@router.delete("/{person_id}")
def delete_person(person_id: str) -> dict[str, Any]:
    db = runtime.db
    db.execute(
        "UPDATE faces SET person_id=NULL, suggested_person_id=NULL, assignment_source='unassigned', confidence=0 WHERE person_id=? OR suggested_person_id=?",
        (person_id, person_id),
    )
    db.execute("DELETE FROM persons WHERE id=?", (person_id,))
    stats = ActiveFaceLearner(db, config_manager.settings).retrain_and_reclassify()
    return {"deleted": person_id, "learning": stats}


class MergeRequest(BaseModel):
    source_person_id: str


@router.post("/{target_person_id}/merge")
def merge_persons(target_person_id: str, req: MergeRequest) -> dict[str, Any]:
    if target_person_id == req.source_person_id:
        raise HTTPException(400, "不能合并同一个人")
    db = runtime.db
    if not db.fetchone("SELECT 1 FROM persons WHERE id=?", (target_person_id,)):
        raise HTTPException(404, "目标人物不存在")
    if not db.fetchone("SELECT 1 FROM persons WHERE id=?", (req.source_person_id,)):
        raise HTTPException(404, "源人物不存在")
    with db._lock:
        db._conn.execute(
            "UPDATE faces SET person_id=? WHERE person_id=?",
            (target_person_id, req.source_person_id),
        )
        db._conn.execute(
            "UPDATE OR IGNORE face_feedback SET person_id=? WHERE person_id=?",
            (target_person_id, req.source_person_id),
        )
        db._conn.execute("DELETE FROM persons WHERE id=?", (req.source_person_id,))
        db._conn.commit()
    stats = ActiveFaceLearner(db, config_manager.settings).retrain_and_reclassify()
    return {"merged_into": target_person_id, "learning": stats}


@router.get("/{person_id}/faces")
def get_person_faces(person_id: str, limit: int = 0, offset: int = 0) -> list[dict[str, Any]]:
    db = runtime.db
    rows = db.fetchall(
        f"""
        SELECT {_FACE_LIGHT_COLS}, p1.name AS person_name, ph.file_name AS photo_file_name,
               ph.batch_name AS photo_batch, ph.captured_at AS photo_captured_at
        FROM faces f
        LEFT JOIN persons p1 ON f.person_id=p1.id
        JOIN photos ph ON f.photo_id=ph.id AND ph.archived=0
        WHERE f.person_id=? AND f.is_background=0
        ORDER BY CASE WHEN f.assignment_source='auto' THEN 0 ELSE 1 END, f.confidence ASC, ph.captured_at DESC, f.id LIMIT ? OFFSET ?
        """,
        (person_id, limit if limit > 0 else -1, max(0, offset)),
    )
    out = []
    for r in rows:
        fb = _row_to_facebox(r).model_dump()
        fb["photo_file_name"] = r["photo_file_name"]
        fb["photo_batch"] = r["photo_batch"]
        fb["photo_captured_at"] = r["photo_captured_at"]
        fb["photo_thumb_url"] = f"/api/photos/{r['photo_id']}/thumb"
        out.append(fb)
    return out


@router.get("/pending")
def list_pending_suggestions(limit: int = 80, offset: int = 0) -> list[dict[str, Any]]:
    db = runtime.db
    rows = db.fetchall(
        f"""
        SELECT {_FACE_LIGHT_COLS}, p2.name AS suggested_person_name, p2.role_tag AS sp_role, p2.cover_face_id AS sp_cover,
               ph.file_name AS photo_file_name, ph.batch_name AS photo_batch
        FROM faces f
        JOIN persons p2 ON f.suggested_person_id=p2.id
        JOIN photos ph ON f.photo_id=ph.id AND ph.archived=0
        WHERE f.is_background=0 AND f.assignment_source='suggested'
        ORDER BY f.confidence DESC, f.id
        LIMIT ? OFFSET ?
        """,
        (limit, max(0, offset)),
    )
    items: list[dict[str, Any]] = []
    for r in rows:
        sp = PersonOut(
            id=r["suggested_person_id"],
            name=r["suggested_person_name"],
            role_tag=r.get("sp_role", ""),
            cover_face_id=r.get("sp_cover"),
            cover_url=f"/api/people/faces/{r['sp_cover']}/crop" if r.get("sp_cover") else "",
        )
        items.append(
            PendingItem(
                face=_row_to_facebox(r),
                photo_file_name=r["photo_file_name"],
                photo_thumb_url=f"/api/photos/{r['photo_id']}/thumb",
                photo_batch=r["photo_batch"],
                suggested_person=sp,
            ).model_dump()
        )
    return items


@router.get("/clusters")
def list_clusters(min_size: int = 1, limit: int = 0, offset: int = 0) -> list[dict[str, Any]]:
    rows = runtime.db.fetchall(
        f"""
        WITH page AS (
            SELECT f.cluster_id, COUNT(*) AS size
            FROM faces f JOIN photos p ON f.photo_id=p.id AND p.archived=0
            WHERE f.is_background=0 AND f.assignment_source='unassigned' AND f.cluster_id IS NOT NULL
            GROUP BY f.cluster_id HAVING COUNT(*) >= ?
            ORDER BY size DESC, f.cluster_id LIMIT ? OFFSET ?
        ), samples AS (
            SELECT f.id, page.size, row_number() OVER (
                PARTITION BY f.cluster_id ORDER BY f.salience_score DESC, f.id) AS rank
            FROM page JOIN faces f ON f.cluster_id=page.cluster_id
            JOIN photos p ON f.photo_id=p.id AND p.archived=0
            WHERE f.is_background=0 AND f.assignment_source='unassigned'
        )
        SELECT {_FACE_LIGHT_COLS}, samples.size FROM samples JOIN faces f ON f.id=samples.id
        WHERE samples.rank<=48 ORDER BY samples.size DESC, f.cluster_id, samples.rank
        """,
        (max(1, min_size), limit if limit > 0 else -1, max(0, offset)),
    )
    grouped: dict[int, list[dict[str, Any]]] = {}
    for r in rows:
        grouped.setdefault(int(r["cluster_id"]), []).append(r)
    return [
        ClusterOut(
            cluster_id=cid,
            face_count=grp[0]["size"],
            sample_faces=[_row_to_facebox(r) for r in grp],
        ).model_dump()
        for cid, grp in grouped.items()
    ]


@router.get("/faces/{face_id}/crop")
def get_face_crop(face_id: str) -> Response:
    if config_manager.settings.catalog_role == "reader":
        media = runtime.db.fetchone("SELECT data FROM catalog_media WHERE key=?", ("face-" + face_id,))
        if not media:
            raise HTTPException(404, "无人物封面")
        return Response(media["data"], media_type="image/webp", headers={"Cache-Control": "no-cache"})
    row = runtime.db.fetchone("SELECT crop_rel_path FROM visible_faces WHERE id=?", (face_id,))
    if not row or not row.get("crop_rel_path"):
        raise HTTPException(404, "人脸缩略图不存在")
    path = runtime.library_dir / row["crop_rel_path"]
    if not path.exists():
        raise HTTPException(404, "人脸缩略图文件缺失")
    return FileResponse(str(path), media_type="image/webp", headers={"Cache-Control": "public, max-age=86400"})


class AssignFaceRequest(BaseModel):
    person_id: str | None = None
    person_name: str | None = None
    role_tag: str = ""
    retrain: bool = True


@router.post("/faces/{face_id}/assign")
def assign_face(face_id: str, req: AssignFaceRequest) -> dict[str, Any]:
    db = runtime.db
    face = db.fetchone("SELECT * FROM faces WHERE id=?", (face_id,))
    if not face:
        raise HTTPException(404, "人脸不存在")

    if req.person_id:
        person = db.fetchone("SELECT * FROM persons WHERE id=?", (req.person_id,))
        if not person:
            raise HTTPException(404, "人物不存在")
    elif req.person_name and req.person_name.strip():
        person = db.get_or_create_person(req.person_name.strip(), req.role_tag)
    else:
        raise HTTPException(400, "请指定 person_id 或 person_name")

    old_pid = face.get("person_id") or face.get("suggested_person_id")
    if old_pid and old_pid != person["id"]:
        db.add_feedback(face_id, old_pid, "rejected")

    db.execute(
        """
        UPDATE faces
        SET person_id=?, suggested_person_id=NULL, cluster_id=NULL,
            assignment_source='manual', confidence=1.0, is_background=0
        WHERE id=?
        """,
        (person["id"], face_id),
    )
    db.add_feedback(face_id, person["id"], "confirmed")

    learning = ActiveFaceLearner(db, config_manager.settings).retrain_and_reclassify() if req.retrain else {}
    return {"face_id": face_id, "person": _build_person_out(person).model_dump(), "learning": learning}


class RejectFaceRequest(BaseModel):
    person_id: str | None = None
    retrain: bool = True


@router.post("/faces/{face_id}/reject")
def reject_face(face_id: str, req: RejectFaceRequest | None = None) -> dict[str, Any]:
    db = runtime.db
    face = db.fetchone("SELECT * FROM faces WHERE id=?", (face_id,))
    if not face:
        raise HTTPException(404, "人脸不存在")

    pid = (req.person_id if req else None) or face.get("person_id") or face.get("suggested_person_id")
    if pid:
        db.add_feedback(face_id, pid, "rejected")

    db.execute(
        """
        UPDATE faces
        SET person_id=NULL, suggested_person_id=NULL, assignment_source='unassigned', confidence=0.0
        WHERE id=?
        """,
        (face_id,),
    )
    retrain = req.retrain if req else True
    learning = ActiveFaceLearner(db, config_manager.settings).retrain_and_reclassify() if retrain else {}
    return {"rejected_face_id": face_id, "rejected_person_id": pid, "learning": learning}


@router.post("/faces/{face_id}/toggle-background")
def toggle_face_background(face_id: str) -> dict[str, Any]:
    db = runtime.db
    face = db.fetchone("SELECT * FROM faces WHERE id=?", (face_id,))
    if not face:
        raise HTTPException(404, "人脸不存在")
    new_bg = 0 if face["is_background"] else 1
    if new_bg == 1:
        db.execute(
            "UPDATE faces SET is_background=1, person_id=NULL, suggested_person_id=NULL, cluster_id=NULL, assignment_source='unassigned', confidence=0 WHERE id=?",
            (face_id,),
        )
    else:
        db.execute("UPDATE faces SET is_background=0 WHERE id=?", (face_id,))
    learning = ActiveFaceLearner(db, config_manager.settings).retrain_and_reclassify()
    return {"face_id": face_id, "is_background": bool(new_bg), "learning": learning}


class NameClusterRequest(BaseModel):
    name: str
    role_tag: str = ""
    exclude_face_ids: list[str] = Field(default_factory=list)
    reviewed_face_ids: list[str] = Field(default_factory=list)


@router.post("/clusters/{cluster_id}/name")
def name_cluster(cluster_id: int, req: NameClusterRequest) -> dict[str, Any]:
    db = runtime.db
    clean_name = req.name.strip()
    if not clean_name:
        raise HTTPException(400, "请输入人物姓名")

    faces = db.fetchall(
        "SELECT id FROM visible_faces WHERE cluster_id=? AND assignment_source='unassigned' AND is_background=0",
        (cluster_id,),
    )
    if not faces:
        raise HTTPException(404, "该聚类已为空")

    reviewed = set(req.reviewed_face_ids)
    current = {f["id"] for f in faces}
    if not reviewed or not reviewed.issubset(current) or not set(req.exclude_face_ids).issubset(reviewed):
        raise HTTPException(409, "聚类已变化，请刷新后核对当前人脸")
    if not reviewed.difference(req.exclude_face_ids):
        raise HTTPException(400, "请至少保留一张确认的人脸")
    faces = [f for f in faces if f["id"] in reviewed]
    person = db.get_or_create_person(clean_name, req.role_tag)
    excluded = set(req.exclude_face_ids)
    assigned_count = 0
    excluded_count = 0

    for f in faces:
        fid = f["id"]
        if fid in excluded:
            db.add_feedback(fid, person["id"], "rejected")
            db.execute("UPDATE faces SET cluster_id=NULL WHERE id=?", (fid,))
            excluded_count += 1
        else:
            db.execute(
                """
                UPDATE faces
                SET person_id=?, suggested_person_id=NULL, cluster_id=NULL,
                    assignment_source='manual', confidence=1.0
                WHERE id=?
                """,
                (person["id"], fid),
            )
            db.add_feedback(fid, person["id"], "confirmed")
            assigned_count += 1

    learning = ActiveFaceLearner(db, config_manager.settings).retrain_and_reclassify()
    return {
        "person": _build_person_out(person).model_dump(),
        "assigned": assigned_count,
        "excluded_as_hard_negatives": excluded_count,
        "learning": learning,
    }


@router.post("/retrain")
def trigger_retrain() -> dict[str, Any]:
    return ActiveFaceLearner(runtime.db, config_manager.settings).retrain_and_reclassify()
