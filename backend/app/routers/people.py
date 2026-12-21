from __future__ import annotations

from bisect import bisect_right
import sqlite3
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response
from .media import media_response
from pydantic import BaseModel, Field

from ..services import cluster_review as review
from ..database import now_iso
from ..config import config_manager
from ..models import ClusterOut, FaceBox, PendingItem, PersonOut
from ..runtime import runtime
from ..services.face_learning import face_learner_scheduler

router = APIRouter(prefix="/api/people", tags=["people"])


def _build_person_out(row: dict[str, Any]) -> PersonOut:
    return PersonOut(
        id=row["id"],
        name=row["name"],
        role_tag=row.get("role_tag", ""),
        cover_face_id=row.get("cover_face_id"),
        cover_locked=bool(row.get("manual_cover_face_id")),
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


_VISIBLE = "CROSS JOIN photos p INDEXED BY idx_visible_ids ON p.id=f.photo_id AND p.archived=0"
_UNASSIGNED = "f.is_background=0 AND f.assignment_source='unassigned' AND f.cluster_id IS NOT NULL"


def trigger_learning(db, settings, *, retrain: bool, async_retrain: bool):
    if not retrain and not async_retrain:
        return {}
    if async_retrain or db.fetchone("SELECT 1 FROM faces INDEXED BY idx_faces_bg WHERE is_background=0 LIMIT 1 OFFSET 5000"):
        return {"queued": True, **face_learner_scheduler.schedule(db, settings)}
    return face_learner_scheduler.run_exclusive(db, settings)


@router.get("")
def list_people() -> dict[str, Any]:
    db = runtime.db
    result = db.cached_query("people", lambda _: _people_snapshot(db))
    result["learning_status"] = face_learner_scheduler.status(runtime.library_dir)
    return result


def _people_snapshot(db):
    visible = _VISIBLE if db.has_archived_photos() else ""
    rows = db.fetchall(
        f"""
        WITH face_agg AS (
            SELECT f.person_id,
                   COUNT(*) AS face_count,
                   COUNT(DISTINCT f.photo_id) AS photo_count,
                   SUM(CASE WHEN f.assignment_source='manual' THEN 1 ELSE 0 END) AS confirmed_count
            FROM faces f INDEXED BY idx_faces_person_bg_photo {visible}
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
    source_index = "idx_face_stats" if visible else "idx_faces_bg_source_cluster"
    bg_index = "idx_face_stats" if visible else "idx_faces_bg"
    stats = db.fetchone(
        f"""
        SELECT COUNT(*) AS fg_faces,
            SUM(f.assignment_source='auto') AS auto_faces,
            SUM(f.assignment_source='manual') AS manual_faces,
            SUM(f.assignment_source='suggested') AS pending_faces,
            (SELECT COUNT(*) FROM faces f INDEXED BY {bg_index} {visible}
             WHERE f.is_background=1) AS bg_faces
        FROM faces f INDEXED BY {source_index} {visible}
        WHERE f.is_background=0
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
            **review.cluster_tier_stats(db),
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


def _record(db, conn, operation, entity_id, payload, before=None):
    db.record_op_in(conn, device_id=config_manager.settings.device_id, operation=operation,
                    entity_type=operation.split(".")[0], entity_id=entity_id, payload=payload, before=before)


class PersonPatch(BaseModel):
    name: str | None = None
    role_tag: str | None = None
    threshold_override: float | None = None


@router.patch("/{person_id}")
def update_person(person_id: str, body: PersonPatch) -> dict[str, Any]:
    db = runtime.db
    changes = body.model_dump(exclude_none=True)
    for field in ("name", "role_tag"):
        if field in changes:
            changes[field] = changes[field].strip()
    if changes.get("name") == "":
        raise HTTPException(400, "姓名不能为空")
    if "threshold_override" in changes:
        value = changes["threshold_override"]
        changes["threshold_override"] = max(0.35, min(0.92, value)) if value > 0 else None
    with db.transaction() as conn:
        row = conn.execute("SELECT * FROM persons WHERE id=?", (person_id,)).fetchone()
        if not row:
            raise HTTPException(404, "人物不存在")
        before = {k: row[k] for k in PersonPatch.model_fields}
        try:
            for field, value in changes.items():
                conn.execute(f"UPDATE persons SET {field}=? WHERE id=?", (value, person_id))
        except sqlite3.IntegrityError as exc:
            raise HTTPException(409, "已存在同名人物") from exc
        if changes:
            _record(db, conn, "person.update", person_id, changes, before)
        updated = {**row, **changes}
    return _build_person_out(updated).model_dump()  # type: ignore


@router.delete("/{person_id}")
def delete_person(person_id: str, async_retrain: bool = False) -> dict[str, Any]:
    db = runtime.db
    with db.transaction() as conn:
        conn.execute(
            "UPDATE faces SET person_id=NULL, suggested_person_id=NULL, assignment_source='unassigned', confidence=0 WHERE person_id=? OR suggested_person_id=?",
            (person_id, person_id),
        )
        conn.execute("DELETE FROM persons WHERE id=?", (person_id,))
        conn.execute("INSERT OR REPLACE INTO tombstones(entity_type,entity_id,deleted_at) VALUES ('person',?,?)",
                     (person_id, now_iso()))
        _record(db, conn, "person.delete", person_id, {"person_id": person_id})
    stats = trigger_learning(db, config_manager.settings, retrain=True, async_retrain=async_retrain)
    return {"deleted": person_id, "learning": stats}


class ClusterMergeRequest(BaseModel):
    target_cluster_id: int
    source_cluster_id: int
    person_name: str = ""
    role_tag: str = ""
    async_retrain: bool = True


class RejectClusterMergeRequest(BaseModel):
    rep_face_a: str = ""
    rep_face_b: str = ""
    cluster_a: int | None = None
    cluster_b: int | None = None


class DismissRequest(BaseModel):
    cluster_ids: list[int]
    async_retrain: bool = True


@router.get("/clusters/merge-candidates")
def merge_candidates(min_size: int = 2, threshold: float = 0.54, max_clusters: int = 400, limit: int = 30):
    return review.find_cluster_merge_candidates(runtime.db, min_size=min_size, threshold=threshold,
                                                max_clusters=max_clusters, limit=limit)


@router.post("/clusters/merge")
def merge_clusters(req: ClusterMergeRequest):
    try:
        result = review.merge_unknown_clusters(runtime.db, device_id=config_manager.settings.device_id,
                                                **req.model_dump(exclude={"async_retrain"}))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if result["mode"] == "named":
        result["learning"] = trigger_learning(runtime.db, config_manager.settings, retrain=True,
                                               async_retrain=req.async_retrain)
    return result


@router.post("/clusters/reject-merge")
def reject_merge(req: RejectClusterMergeRequest):
    try:
        return review.reject_cluster_merge(runtime.db, **req.model_dump())
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/clusters/dismiss")
def dismiss_clusters(req: DismissRequest):
    result = review.dismiss_clusters_as_background(runtime.db, cluster_ids=req.cluster_ids,
                                                   device_id=config_manager.settings.device_id)
    if result["dismissed_faces"]:
        result["learning"] = trigger_learning(runtime.db, config_manager.settings, retrain=True,
                                               async_retrain=req.async_retrain)
    return result


class MergeRequest(BaseModel):
    source_person_id: str
    async_retrain: bool = False


@router.post("/{target_person_id}/merge")
def merge_persons(target_person_id: str, req: MergeRequest) -> dict[str, Any]:
    if target_person_id == req.source_person_id:
        raise HTTPException(400, "不能合并同一个人")
    db = runtime.db
    with db.transaction() as conn:
        target_row = conn.execute("SELECT id, name, role_tag FROM persons WHERE id=?", (target_person_id,)).fetchone()
        if not target_row:
            raise HTTPException(404, "目标人物不存在")
        if not conn.execute("SELECT 1 FROM persons WHERE id=?", (req.source_person_id,)).fetchone():
            raise HTTPException(404, "源人物不存在")
        conn.execute(
            "UPDATE faces SET person_id=? WHERE person_id=?",
            (target_person_id, req.source_person_id),
        )
        conn.execute(
            "UPDATE OR IGNORE face_feedback SET person_id=? WHERE person_id=?",
            (target_person_id, req.source_person_id),
        )
        conn.execute("UPDATE faces SET suggested_person_id=? WHERE suggested_person_id=?", (target_person_id, req.source_person_id))
        conn.execute("DELETE FROM face_feedback WHERE person_id=?", (req.source_person_id,))
        conn.execute("INSERT OR REPLACE INTO tombstones VALUES ('person',?,?,?)",
                     (req.source_person_id, now_iso(), ""))
        conn.execute("DELETE FROM persons WHERE id=?", (req.source_person_id,))
        db.refresh_person_cover_in(conn, target_person_id)
        conn.execute("INSERT OR REPLACE INTO person_merges VALUES (?,?,?)",
                     (req.source_person_id, target_person_id, now_iso()))
        _record(db, conn, "person.merge", target_person_id, {
            "source_person_id": req.source_person_id,
            "target_person_id": target_person_id,
            "target_name": target_row["name"],
            "target_role_tag": target_row["role_tag"] or "",
        })
    stats = trigger_learning(db, config_manager.settings, retrain=True, async_retrain=req.async_retrain)
    return {"merged_into": target_person_id, "learning": stats}


@router.get("/{person_id}/faces")
def get_person_faces(
    person_id: str,
    limit: int = 0,
    offset: int = 0,
    source: Literal["", "all", "auto", "manual"] = "",
) -> list[dict[str, Any]]:
    db = runtime.db
    params: list[Any] = [person_id]
    source_clause = ""
    if source in ("auto", "manual"):
        source_clause = "AND f.assignment_source=?"
        params.append(source)
        order_clause = "f.confidence ASC, ph.captured_at DESC, f.id"
    else:
        order_clause = "CASE WHEN f.assignment_source='auto' THEN 0 ELSE 1 END, f.confidence ASC, ph.captured_at DESC, f.id"
    params.extend([limit if limit > 0 else -1, max(0, offset)])
    rows = db.fetchall(
        f"""
        SELECT {_FACE_LIGHT_COLS}, p1.name AS person_name, ph.file_name AS photo_file_name,
               ph.batch_name AS photo_batch, ph.captured_at AS photo_captured_at
        FROM faces f
        LEFT JOIN persons p1 ON f.person_id=p1.id
        JOIN photos ph ON f.photo_id=ph.id AND ph.archived=0
        WHERE f.person_id=? AND f.is_background=0 {source_clause}
        ORDER BY {order_clause} LIMIT ? OFFSET ?
        """,
        tuple(params),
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


@router.get("/background")
def list_background_faces(
    limit: int = Query(80, ge=1, le=200),
    offset: int = Query(0, ge=0),
    q: str = "",
) -> dict[str, Any]:
    """List hidden/passerby faces that have crops so users can inspect and recover accidental markings."""
    db = runtime.db
    q_clean = q.strip()
    filter_sql = ""
    filter_params: list[Any] = []
    if q_clean:
        like = "%" + q_clean.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
        filter_sql = (
            " AND (ph.file_name LIKE ? ESCAPE '!' OR ph.rel_dir LIKE ? ESCAPE '!' "
            "OR ph.batch_name LIKE ? ESCAPE '!' OR ph.captured_at LIKE ? ESCAPE '!')"
        )
        filter_params = [like, like, like, like]
    total = int(
        (
            db.fetchone(
                f"""SELECT COUNT(*) AS c FROM faces f INDEXED BY idx_faces_bg_salience
                    JOIN photos ph ON ph.id=f.photo_id AND ph.archived=0
                    WHERE f.is_background=1 AND f.crop_rel_path != ''{filter_sql}""",
                tuple(filter_params),
            )
            or {"c": 0}
        )["c"]
    )
    rows = db.fetchall(
        f"""
        SELECT {_FACE_LIGHT_COLS}, ph.file_name AS photo_file_name, ph.captured_at AS photo_captured_at
        FROM faces f INDEXED BY idx_faces_bg_salience
        JOIN photos ph ON f.photo_id=ph.id AND ph.archived=0
        WHERE f.is_background=1 AND f.crop_rel_path != ''{filter_sql}
        ORDER BY f.salience_score DESC, f.id ASC
        LIMIT ? OFFSET ?
        """,
        (*filter_params, limit, offset),
    )
    items = []
    for r in rows:
        fb = _row_to_facebox(r).model_dump()
        fb["photo_file_name"] = r["photo_file_name"]
        fb["photo_captured_at"] = r["photo_captured_at"]
        fb["photo_thumb_url"] = f"/api/photos/{r['photo_id']}/thumb"
        items.append(fb)
    return {"total": total, "items": items}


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
def list_clusters(
    min_size: int = 1, limit: int = 0, offset: int = 0,
    sample_limit: Annotated[int, Query(ge=1, le=96)] = 48,
    cluster_id: int | None = None,
    tier: Literal["all", "frequent", "singletons"] = "all",
) -> list[dict[str, Any]]:
    db = runtime.db
    visible = _VISIBLE if db.has_archived_photos() else ""
    scan = f"FROM faces f INDEXED BY idx_faces_unassigned_cluster_cover {visible} WHERE {_UNASSIGNED}"

    if cluster_id is not None:
        row = db.fetchone(f"SELECT COUNT(*) AS n {scan} AND f.cluster_id=?", (cluster_id,))
        groups = [(cluster_id, row["n"])] if row and row["n"] >= max(1, min_size) else []
    else:
        groups = review.cluster_groups_cached(db)
    # Counts are descending. Find tier boundaries without copying 81k singleton tuples.
    floor = max(min_size, 2 if tier == "frequent" else 1)
    end = bisect_right(groups, -floor, key=lambda pair: -pair[1])
    start = max(0, offset)
    if tier == "singletons":
        start += bisect_right(groups, -2, key=lambda pair: -pair[1])
    page = groups[start:min(end, start + limit) if limit > 0 else end]
    result = []
    if not page:
        return result
    meta: dict[int, dict[str, Any]] = {}
    for start_i in range(0, len(page), 400):
        meta.update(review.enrich_cluster_metadata(db, [c for c, _ in page[start_i:start_i + 400]]))
    samples_by_cid: dict[int, list[dict[str, Any]]] = {}
    if len(page) == 1:
        cid = page[0][0]
        samples_by_cid[cid] = db.fetchall(
            f"""
            WITH samples AS MATERIALIZED (
                SELECT f.id {scan} AND f.cluster_id=?
                ORDER BY f.salience_score DESC, f.id ASC LIMIT ?
            )
            SELECT {_FACE_LIGHT_COLS} FROM samples CROSS JOIN faces f ON f.id=samples.id
            ORDER BY f.salience_score DESC, f.id ASC
            """,
            (cid, sample_limit),
        )
    else:
        small_cids = [cid for cid, size in page if size <= sample_limit]
        large_cids = [cid for cid, size in page if size > sample_limit]
        for start_i in range(0, len(small_cids), 400):
            chunk = small_cids[start_i:start_i + 400]
            ph = ",".join("?" for _ in chunk)
            batch_rows = db.fetchall(
                f"""
                WITH samples AS MATERIALIZED (
                    SELECT f.id {scan} AND f.cluster_id IN ({ph})
                )
                SELECT {_FACE_LIGHT_COLS} FROM samples CROSS JOIN faces f ON f.id=samples.id
                ORDER BY f.salience_score DESC, f.id ASC
                """,
                tuple(chunk),
            )
            for r in batch_rows:
                bucket = samples_by_cid.setdefault(int(r["cluster_id"]), [])
                if len(bucket) < sample_limit:
                    bucket.append(r)
        for cid in large_cids:
            samples_by_cid[cid] = db.fetchall(
                f"""
                WITH samples AS MATERIALIZED (
                    SELECT f.id {scan} AND f.cluster_id=?
                    ORDER BY f.salience_score DESC, f.id ASC LIMIT ?
                )
                SELECT {_FACE_LIGHT_COLS} FROM samples CROSS JOIN faces f ON f.id=samples.id
                ORDER BY f.salience_score DESC, f.id ASC
                """,
                (cid, sample_limit),
            )
    for cid, size in page:
        rows = samples_by_cid.get(cid)
        if rows and cid in meta:
            result.append(ClusterOut(cluster_id=cid, face_count=size, photo_count=meta[cid]["photo_count"],
                                     date_span=meta[cid]["date_span"],
                                     sample_faces=[_row_to_facebox(r) for r in rows]).model_dump())
    return result


@router.get("/faces/{face_id}/crop")
def get_face_crop(face_id: str, request: Request) -> Response:
    db = runtime.db
    row = db.fetchone("SELECT crop_rel_path FROM visible_faces WHERE id=?", (face_id,))
    if not row:
        raise HTTPException(404, "缩略图不存在")
    return media_response(request, db, "face-" + face_id, row["crop_rel_path"])


class AssignFaceRequest(BaseModel):
    person_id: str | None = None
    person_name: str | None = None
    role_tag: str = ""
    retrain: bool = True
    async_retrain: bool = False


@router.post("/faces/{face_id}/assign")
def assign_face(face_id: str, req: AssignFaceRequest) -> dict[str, Any]:
    db = runtime.db
    with db.transaction() as conn:
        face = db.fetchone("SELECT person_id, suggested_person_id, is_background FROM faces WHERE id=?", (face_id,))
        if not face:
            raise HTTPException(404, "人脸不存在")

        if req.person_id:
            person = db.fetchone("SELECT * FROM persons WHERE id=?", (req.person_id,))
            if not person:
                raise HTTPException(404, "人物不存在")
        elif req.person_name and req.person_name.strip():
            person = db.get_or_create_person_in(conn, req.person_name.strip(), req.role_tag)
        else:
            raise HTTPException(400, "请指定 person_id 或 person_name")

        old_pid = face.get("person_id") or face.get("suggested_person_id")
        if old_pid and old_pid != person["id"]:
            db.add_feedback_in(conn, face_id, old_pid, "rejected")

        conn.execute(
            """
            UPDATE faces
            SET person_id=?, suggested_person_id=NULL, cluster_id=NULL,
                assignment_source='manual', confidence=1.0, is_background=0
            WHERE id=?
            """,
            (person["id"], face_id),
        )
        db.add_feedback_in(conn, face_id, person["id"], "confirmed")
        if old_pid and old_pid != person["id"]:
            db.refresh_person_cover_in(conn, old_pid)
        person["cover_face_id"] = db.refresh_person_cover_in(conn, person["id"])
        _record(db, conn, "face.assign", face_id, {"person_id": person["id"],
                "person_name": person["name"], "role_tag": person["role_tag"]})
    learning = trigger_learning(db, config_manager.settings, retrain=req.retrain, async_retrain=req.async_retrain)
    return {"face_id": face_id, "person": _build_person_out(person).model_dump(), "learning": learning}


class RejectFaceRequest(BaseModel):
    person_id: str | None = None
    retrain: bool = True
    async_retrain: bool = False


@router.post("/faces/{face_id}/reject")
def reject_face(face_id: str, req: RejectFaceRequest | None = None) -> dict[str, Any]:
    db = runtime.db
    with db.transaction() as conn:
        face = db.fetchone("SELECT person_id, suggested_person_id, is_background FROM faces WHERE id=?", (face_id,))
        if not face:
            raise HTTPException(404, "人脸不存在")

        pid = (req.person_id if req else None) or face.get("person_id") or face.get("suggested_person_id")
        if pid:
            db.add_feedback_in(conn, face_id, pid, "rejected")

        conn.execute(
            """
            UPDATE faces
            SET person_id=NULL, suggested_person_id=NULL, assignment_source='unassigned', confidence=0.0
            WHERE id=?
            """,
            (face_id,),
        )
        retrain = req.retrain if req else True
        _record(db, conn, "face.reject", face_id, {"person_id": pid})
        if face["person_id"]:
            db.refresh_person_cover_in(conn, face["person_id"])
    learning = trigger_learning(db, config_manager.settings, retrain=retrain, async_retrain=bool(req and req.async_retrain))
    return {"rejected_face_id": face_id, "rejected_person_id": pid, "learning": learning}


class ToggleRequest(BaseModel):
    async_retrain: bool = False


@router.post("/faces/{face_id}/toggle-background")
def toggle_face_background(face_id: str, req: ToggleRequest | None = None) -> dict[str, Any]:
    db = runtime.db
    with db.transaction() as conn:
        face = db.fetchone("SELECT person_id, suggested_person_id, is_background FROM faces WHERE id=?", (face_id,))
        if not face:
            raise HTTPException(404, "人脸不存在")
        new_bg = 0 if face["is_background"] else 1
        if new_bg == 1:
            conn.execute(
                "UPDATE faces SET is_background=1, person_id=NULL, suggested_person_id=NULL, cluster_id=NULL, assignment_source='unassigned', confidence=0 WHERE id=?",
                (face_id,),
            )
        else:
            conn.execute("UPDATE faces SET is_background=0 WHERE id=?", (face_id,))
        _record(db, conn, "face.set_background", face_id, {"is_background": bool(new_bg)})
        if face["person_id"]:
            db.refresh_person_cover_in(conn, face["person_id"])
    learning = trigger_learning(db, config_manager.settings, retrain=True, async_retrain=bool(req and req.async_retrain))
    return {"face_id": face_id, "is_background": bool(new_bg), "learning": learning}


class NameClusterRequest(BaseModel):
    name: str
    role_tag: str = ""
    retrain: bool = True
    async_retrain: bool = False
    exclude_face_ids: list[str] = Field(default_factory=list)
    reviewed_face_ids: list[str] = Field(default_factory=list)


@router.post("/clusters/{cluster_id}/name")
def name_cluster(cluster_id: int, req: NameClusterRequest) -> dict[str, Any]:
    db = runtime.db
    clean_name = req.name.strip()
    if not clean_name:
        raise HTTPException(400, "请输入人物姓名")

    with db.transaction() as conn:
        if not conn.execute(
            f"SELECT 1 FROM faces f INDEXED BY idx_faces_unassigned_cluster_cover {_VISIBLE} "
            f"WHERE {_UNASSIGNED} AND f.cluster_id=? LIMIT 1", (cluster_id,),
        ).fetchone():
            raise HTTPException(404, "该聚类已为空")

        reviewed = set(req.reviewed_face_ids)
        excluded = set(req.exclude_face_ids)
        if not reviewed or not excluded.issubset(reviewed):
            raise HTTPException(409, "聚类已变化，请刷新后核对当前人脸")
        if not reviewed.difference(excluded):
            raise HTTPException(400, "请至少保留一张确认的人脸")
        for fid in reviewed:
            if not conn.execute(
                f"SELECT 1 FROM faces f {_VISIBLE} WHERE f.id=? AND f.cluster_id=? AND {_UNASSIGNED}",
                (fid, cluster_id),
            ).fetchone():
                raise HTTPException(409, "聚类已变化，请刷新后核对当前人脸")
        person = db.get_or_create_person_in(conn, clean_name, req.role_tag)
        assigned_count = 0
        excluded_count = 0

        for fid in reviewed:
            if fid in excluded:
                db.add_feedback_in(conn, fid, person["id"], "rejected")
                conn.execute("UPDATE faces SET cluster_id=NULL WHERE id=?", (fid,))
                excluded_count += 1
            else:
                conn.execute(
                    """
                    UPDATE faces
                    SET person_id=?, suggested_person_id=NULL, cluster_id=NULL,
                        assignment_source='manual', confidence=1.0
                    WHERE id=?
                    """,
                    (person["id"], fid),
                )
                db.add_feedback_in(conn, fid, person["id"], "confirmed")
                assigned_count += 1
        person["cover_face_id"] = db.refresh_person_cover_in(conn, person["id"])
        _record(db, conn, "cluster.name", person["id"], {
            "person_id": person["id"], "name": person["name"], "role_tag": person["role_tag"],
            "assigned_face_ids": sorted(reviewed - excluded), "excluded_face_ids": sorted(excluded),
        })
    learning = trigger_learning(db, config_manager.settings, retrain=req.retrain, async_retrain=req.async_retrain)
    return {
        "person": _build_person_out(person).model_dump(),
        "assigned": assigned_count,
        "excluded_as_hard_negatives": excluded_count,
        "learning": learning,
    }


class PinCoverRequest(BaseModel):
    face_id: str | None = None


@router.post("/{person_id}/cover")
def set_person_cover(person_id: str, req: PinCoverRequest) -> dict[str, Any]:
    db = runtime.db
    with db.transaction() as conn:
        person = db.fetchone("SELECT * FROM persons WHERE id=?", (person_id,))
        if not person:
            raise HTTPException(404, "人物不存在")
        if req.face_id:
            face = conn.execute(
                """SELECT f.id FROM faces f JOIN photos p ON p.id=f.photo_id AND p.archived=0
                   WHERE f.id=? AND f.person_id=? AND f.is_background=0 AND f.crop_rel_path!='' LIMIT 1""",
                (req.face_id, person_id),
            ).fetchone()
            if not face:
                raise HTTPException(400, "该人脸不属于当前人物或缺少头像")
            conn.execute(
                "UPDATE persons SET manual_cover_face_id=?, cover_face_id=? WHERE id=?",
                (req.face_id, req.face_id, person_id),
            )
        else:
            conn.execute("UPDATE persons SET manual_cover_face_id=NULL WHERE id=?", (person_id,))
            db.refresh_person_cover_in(conn, person_id)
        updated = dict(conn.execute("SELECT * FROM persons WHERE id=?", (person_id,)).fetchone())
        _record(db, conn, "person.set_cover", person_id, {"face_id": req.face_id})
    return _build_person_out(updated).model_dump()


class BatchFaceItem(BaseModel):
    face_id: str
    person_id: str | None = None


class BatchFaceActionRequest(BaseModel):
    action: Literal["confirm", "reject", "background"]
    items: list[BatchFaceItem] = Field(default_factory=list, max_length=200)
    retrain: bool = True
    async_retrain: bool = True


@router.post("/faces/batch-action")
def batch_face_action(req: BatchFaceActionRequest) -> dict[str, Any]:
    if not req.items:
        return {"processed": 0, "learning": {}}
    db = runtime.db
    affected_persons: set[str] = set()
    processed = 0
    items = []
    with db.transaction() as conn:
        for item in req.items:
            row = conn.execute(
                "SELECT id, person_id, suggested_person_id, is_background, assignment_source FROM faces WHERE id=?",
                (item.face_id,),
            ).fetchone()
            if not row:
                raise HTTPException(404, "人脸不存在")
            old_pid = row["person_id"]
            sug_pid = row["suggested_person_id"]
            if req.action == "confirm":
                target_pid = item.person_id or sug_pid or old_pid
                if not target_pid:
                    raise HTTPException(400, "缺少确认人物")
                if not conn.execute("SELECT 1 FROM persons WHERE id=?", (target_pid,)).fetchone():
                    raise HTTPException(404, "人物不存在")
                prev = old_pid or sug_pid
                if prev and prev != target_pid:
                    db.add_feedback_in(conn, item.face_id, prev, "rejected")
                conn.execute(
                    """UPDATE faces SET person_id=?, suggested_person_id=NULL, cluster_id=NULL,
                       assignment_source='manual', confidence=1.0, is_background=0 WHERE id=?""",
                    (target_pid, item.face_id),
                )
                db.add_feedback_in(conn, item.face_id, target_pid, "confirmed")
                affected_persons.add(target_pid)
                if old_pid and old_pid != target_pid:
                    affected_persons.add(old_pid)
                processed += 1
            elif req.action == "reject":
                if item.person_id and old_pid and old_pid != item.person_id and row["assignment_source"] == "manual":
                    # Face was manually reassigned to a different person after this stale batch was queued.
                    continue
                rej_pid = item.person_id or old_pid or sug_pid
                if rej_pid:
                    db.add_feedback_in(conn, item.face_id, rej_pid, "rejected")
                if not item.person_id or old_pid == item.person_id or sug_pid == item.person_id:
                    conn.execute(
                        """UPDATE faces SET person_id=NULL, suggested_person_id=NULL,
                           assignment_source='unassigned', confidence=0.0 WHERE id=?""",
                        (item.face_id,),
                    )
                    if old_pid:
                        affected_persons.add(old_pid)
                processed += 1
            elif req.action == "background":
                conn.execute(
                    """UPDATE faces SET is_background=1, person_id=NULL, suggested_person_id=NULL,
                       cluster_id=NULL, assignment_source='unassigned', confidence=0.0 WHERE id=?""",
                    (item.face_id,),
                )
                if old_pid:
                    affected_persons.add(old_pid)
                processed += 1
            final = conn.execute("SELECT person_id,is_background FROM faces WHERE id=?", (item.face_id,)).fetchone()
            items.append({"face_id": item.face_id, "person_id": final["person_id"],
                          "is_background": bool(final["is_background"]),
                          "rejected_person_id": rej_pid if req.action == "reject" else None})
        if items:
            _record(db, conn, "face.batch_action", items[0]["face_id"], {"action": req.action, "items": items})
        for pid in affected_persons:
            db.refresh_person_cover_in(conn, pid)
    learning = (
        trigger_learning(db, config_manager.settings, retrain=req.retrain, async_retrain=req.async_retrain)
        if processed > 0
        else {}
    )
    return {"processed": processed, "learning": learning}


@router.post("/retrain")
def trigger_retrain(background: bool = False, recluster: bool = False) -> dict[str, Any]:
    if background:
        return face_learner_scheduler.schedule(runtime.db, config_manager.settings, debounce_s=0.0, recluster_all=recluster)
    return face_learner_scheduler.run_exclusive(runtime.db, config_manager.settings, recluster_all=recluster)
