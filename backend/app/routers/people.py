from __future__ import annotations

from bisect import bisect_right
import json
from pathlib import Path
import sqlite3
import threading
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response
from .media import media_response
from pydantic import BaseModel, Field

from ..services import cluster_review as review, deferred_faces, review_actions
from ..services.jobs import job_manager
from ..database import now_iso
from ..config import config_manager
from ..models import ClusterOut, FaceBox, PendingItem, PersonOut
from ..runtime import runtime
from ..services.face_learning import face_learner_scheduler

router = APIRouter(prefix="/api/people", tags=["people"])

_deferred_learning_lock = threading.Lock()
_deferred_learning_libs: set[Path] = set()


def consume_deferred_learning(library_dir: Path) -> bool:
    """Return True (and clear) if people edits deferred learning while an import/analyze job was active."""
    key = library_dir.resolve()
    with _deferred_learning_lock:
        if key in _deferred_learning_libs:
            _deferred_learning_libs.discard(key)
            return True
        return False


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
        crop_url=f"/api/people/faces/{r['id']}/crop" if r.get("crop_rel_path") or r.get("is_background") else "",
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
    if job_manager.busy_writing():
        with _deferred_learning_lock:
            _deferred_learning_libs.add(db.library_dir.resolve())
        return {"deferred": True}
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
    db = runtime.db
    clean = body.name.strip()
    if not clean:
        raise HTTPException(400, "人物姓名不能为空")
    try:
        with db.transaction() as conn:
            existing = conn.execute("SELECT * FROM persons WHERE name=?", (clean,)).fetchone()
            p = db.get_or_create_person_in(conn, clean, body.role_tag)
            if existing is None:
                _record(db, conn, "person.create", p["id"], {
                    "person_id": p["id"],
                    "name": p["name"],
                    "role_tag": p.get("role_tag", ""),
                })
            elif body.role_tag.strip() and not (existing["role_tag"] or ""):
                _record(
                    db,
                    conn,
                    "person.update",
                    p["id"],
                    {"role_tag": p.get("role_tag", "")},
                    before={
                        "name": existing["name"],
                        "role_tag": existing["role_tag"] or "",
                        "threshold_override": existing["threshold_override"],
                    },
                )
        return _build_person_out(p).model_dump()
    except ValueError as exc:
        raise HTTPException(400, str(exc))


def _record(db, conn, operation, entity_id, payload, before=None):
    return db.record_op_in(conn, device_id=config_manager.settings.device_id, operation=operation,
                           entity_type=operation.split(".")[0], entity_id=entity_id, payload=payload, before=before)


_PERSON_PATCH_COLS = ("name", "role_tag", "threshold_override")


class PersonPatch(BaseModel):
    name: str | None = None
    role_tag: str | None = None
    threshold_override: float | None = None
    expected_role_tag: str | None = None


@router.patch("/{person_id}")
def update_person(person_id: str, body: PersonPatch) -> dict[str, Any]:
    db = runtime.db
    changes = body.model_dump(exclude_none=True, exclude={"expected_role_tag"})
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
        if "expected_role_tag" in body.model_fields_set:
            if (body.expected_role_tag or "").strip() != (row["role_tag"] or "").strip():
                raise HTTPException(409, "人物分类已变化，请刷新后重试")
        before = {k: row[k] for k in _PERSON_PATCH_COLS}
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
        row = conn.execute("SELECT * FROM persons WHERE id=?", (person_id,)).fetchone()
        before: dict[str, Any] | None = None
        if row:
            before = {
                "name": row["name"],
                "role_tag": row["role_tag"] or "",
                "threshold_override": row["threshold_override"],
                "cover_face_id": row["cover_face_id"],
                "manual_cover_face_id": row["manual_cover_face_id"],
                "face_ids": [
                    r[0]
                    for r in conn.execute(
                        "SELECT id FROM faces WHERE person_id=? AND is_background=0",
                        (person_id,),
                    )
                ],
            }
        conn.execute(
            "UPDATE faces SET person_id=NULL, suggested_person_id=NULL, assignment_source='unassigned', confidence=0 WHERE person_id=? OR suggested_person_id=?",
            (person_id, person_id),
        )
        conn.execute("DELETE FROM persons WHERE id=?", (person_id,))
        conn.execute("INSERT OR REPLACE INTO tombstones(entity_type,entity_id,deleted_at) VALUES ('person',?,?)",
                     (person_id, now_iso()))
        _record(db, conn, "person.delete", person_id, {"person_id": person_id}, before=before)
    stats = trigger_learning(db, config_manager.settings, retrain=True, async_retrain=async_retrain)
    return {"deleted": person_id, "learning": stats}


class ClusterMergeRequest(BaseModel):
    target_cluster_id: int
    source_cluster_id: int | None = None
    source_cluster_ids: list[int] = Field(default_factory=list, max_length=100)
    person_name: str = ""
    role_tag: str = ""
    async_retrain: bool = True


class RenameCategoryRequest(BaseModel):
    old_name: str
    new_name: str


@router.post("/categories/rename")
def rename_category(req: RenameCategoryRequest) -> dict[str, Any]:
    old_clean = req.old_name.strip()
    new_clean = req.new_name.strip()
    if old_clean == "未分类":
        old_clean = ""
    if new_clean == "未分类":
        new_clean = ""
    if old_clean == new_clean:
        return {"updated": 0, "old_name": old_clean, "new_name": new_clean}
    db = runtime.db
    with db.transaction() as conn:
        if old_clean == "":
            rows = conn.execute(
                "SELECT id, name, role_tag, threshold_override FROM persons WHERE TRIM(COALESCE(role_tag, '')) IN ('', '未分类')"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, name, role_tag, threshold_override FROM persons WHERE TRIM(COALESCE(role_tag, '')) = ?",
                (old_clean,),
            ).fetchall()
        for r in rows:
            before = {
                "name": r["name"],
                "role_tag": r["role_tag"] or "",
                "threshold_override": r["threshold_override"],
            }
            conn.execute("UPDATE persons SET role_tag=? WHERE id=?", (new_clean, r["id"]))
            _record(db, conn, "person.update", r["id"], {"role_tag": new_clean}, before)
    return {"updated": len(rows), "old_name": old_clean, "new_name": new_clean}


class RejectClusterMergeRequest(BaseModel):
    rep_face_a: str = ""
    rep_face_b: str = ""
    cluster_a: int | None = None
    cluster_b: int | None = None


class DismissRequest(BaseModel):
    cluster_ids: list[int] = Field(default_factory=list, max_length=500)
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
    except review_actions.StaleReview:
        raise
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if result["mode"] == "named":
        if isinstance(result.get("person"), dict):
            result["person"] = _build_person_out(result["person"]).model_dump()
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
    try:
        result = review.dismiss_clusters_as_background(runtime.db, cluster_ids=req.cluster_ids,
                                                       device_id=config_manager.settings.device_id)
    except review_actions.StaleReview:
        raise
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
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
        src_row = conn.execute("SELECT * FROM persons WHERE id=?", (req.source_person_id,)).fetchone()
        if not src_row:
            raise HTTPException(404, "源人物不存在")
        src_face_ids = [
            r[0]
            for r in conn.execute(
                "SELECT id FROM faces WHERE person_id=? AND is_background=0",
                (req.source_person_id,),
            )
        ]
        before = {
            "name": src_row["name"],
            "role_tag": src_row["role_tag"] or "",
            "threshold_override": src_row["threshold_override"],
            "cover_face_id": src_row["cover_face_id"],
            "manual_cover_face_id": src_row["manual_cover_face_id"],
            "face_ids": src_face_ids,
        }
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
        conn.execute(
            """DELETE FROM face_feedback
               WHERE person_id=? AND feedback_type='rejected'
                 AND (
                     EXISTS (
                         SELECT 1 FROM face_feedback c
                         WHERE c.face_id=face_feedback.face_id AND c.person_id=? AND c.feedback_type='confirmed'
                     )
                     OR EXISTS (
                         SELECT 1 FROM faces f
                         WHERE f.id=face_feedback.face_id AND f.person_id=? AND f.assignment_source='manual'
                     )
                 )""",
            (target_person_id, target_person_id, target_person_id),
        )
        conn.execute("INSERT OR REPLACE INTO tombstones VALUES ('person',?,?,?)",
                     (req.source_person_id, now_iso(), ""))
        conn.execute("DELETE FROM persons WHERE id=?", (req.source_person_id,))
        db.refresh_person_cover_in(conn, target_person_id)
        conn.execute("INSERT OR REPLACE INTO person_merges VALUES (?,?,?)",
                     (req.source_person_id, target_person_id, now_iso()))
        _record(
            db,
            conn,
            "person.merge",
            target_person_id,
            {
                "source_person_id": req.source_person_id,
                "target_person_id": target_person_id,
                "target_name": target_row["name"],
                "target_role_tag": target_row["role_tag"] or "",
            },
            before=before,
        )
    stats = trigger_learning(db, config_manager.settings, retrain=True, async_retrain=req.async_retrain)
    return {"merged_into": target_person_id, "learning": stats}


@router.get("/{person_id}/faces")
def get_person_faces(
    person_id: str,
    limit: int = Query(500, ge=1, le=2000),
    offset: int = Query(0, ge=0),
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
    params.extend([limit, offset])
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
    sort: Literal["salience", "recent"] = "salience",
) -> dict[str, Any]:
    """List hidden/passerby faces, including those with deferred crops, so users can inspect and recover accidental markings."""
    db = runtime.db
    q_clean = q.strip()
    use_recent = sort == "recent"
    bg_order_idx = "idx_faces_background_recent" if use_recent else "idx_faces_background_order"
    bg_order_sql = "hidden_at DESC, salience_score DESC, id ASC" if use_recent else "salience_score DESC, id ASC"
    f_order_sql = "f.hidden_at DESC, f.salience_score DESC, f.id ASC" if use_recent else "f.salience_score DESC, f.id ASC"
    bg_alias_order_sql = "bg.hidden_at DESC, bg.salience_score DESC, bg.id ASC" if use_recent else "bg.salience_score DESC, bg.id ASC"
    page_order_sql = "page.hidden_at DESC, page.salience_score DESC, page.id ASC" if use_recent else "page.salience_score DESC, page.id ASC"
    if q_clean:
        like = "%" + q_clean.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
        like_clause = (
            "(ph.file_name LIKE ? ESCAPE '!' OR ph.rel_dir LIKE ? ESCAPE '!' "
            "OR ph.batch_name LIKE ? ESCAPE '!' OR ph.captured_at LIKE ? ESCAPE '!')"
        )
        if len(q_clean) >= 3:
            fts_phrase = '"' + q_clean.replace('"', '""') + '"'
            photo_sql = (
                f"SELECT ph.id FROM photos ph JOIN photos_fts ON photos_fts.rowid=ph.rowid "
                f"WHERE ph.archived=0 AND photos_fts MATCH ? AND {like_clause}"
            )
            photo_params: tuple[Any, ...] = (fts_phrase, like, like, like, like)
        else:
            photo_sql = f"SELECT ph.id FROM photos ph WHERE ph.archived=0 AND {like_clause}"
            photo_params = (like, like, like, like)

        matched_pids = db.cached_query(
            "bg_matched_photos:" + q_clean,
            lambda conn: tuple(r[0] for r in conn.execute(photo_sql + " LIMIT 2001", photo_params)),
            immutable=True,
        )
        if not matched_pids:
            return {"total": 0, "items": []}
        if len(matched_pids) <= 2000:
            pids_json = json.dumps(matched_pids, separators=(",", ":"))
            total = db.cached_query(
                "background_total:" + q_clean,
                lambda conn: conn.execute(
                    """WITH matched(pid) AS (SELECT value FROM json_each(?))
                       SELECT COUNT(*) FROM matched m
                       CROSS JOIN faces f INDEXED BY idx_face_stats
                       WHERE f.photo_id=m.pid AND f.is_background=1""",
                    (pids_json,),
                ).fetchone()[0],
                immutable=True,
            )
            if offset >= total:
                return {"total": total, "items": []}
            rows = db.fetchall(
                f"""
                WITH matched(pid) AS (SELECT value FROM json_each(?)),
                page AS (
                    SELECT f.rowid AS rid, f.hidden_at, f.salience_score, f.id
                    FROM matched m
                    CROSS JOIN faces f INDEXED BY idx_face_stats
                    WHERE f.photo_id=m.pid AND f.is_background=1
                    ORDER BY {f_order_sql}
                    LIMIT ? OFFSET ?
                )
                SELECT {_FACE_LIGHT_COLS}, ph.file_name AS photo_file_name, ph.captured_at AS photo_captured_at
                FROM page
                CROSS JOIN faces f ON f.rowid=page.rid
                CROSS JOIN photos ph ON f.photo_id=ph.id AND ph.archived=0
                ORDER BY {page_order_sql}
                """,
                (pids_json, limit, offset),
            )
        else:
            total = db.cached_query(
                "background_total:" + q_clean,
                lambda conn: conn.execute(
                    f"""SELECT COUNT(*) FROM ({photo_sql}) ph
                        CROSS JOIN faces f INDEXED BY idx_face_stats
                        WHERE f.photo_id=ph.id AND f.is_background=1""",
                    photo_params,
                ).fetchone()[0],
                immutable=True,
            )
            if offset >= total:
                return {"total": total, "items": []}
            rows = db.fetchall(
                f"""
                SELECT {_FACE_LIGHT_COLS}, ph.file_name AS photo_file_name, ph.captured_at AS photo_captured_at
                FROM (
                    SELECT bg.rowid AS rid FROM faces bg INDEXED BY {bg_order_idx}
                    WHERE bg.is_background=1 AND bg.photo_id IN ({photo_sql})
                    ORDER BY {bg_alias_order_sql}
                    LIMIT ? OFFSET ?
                ) page
                CROSS JOIN faces f ON f.rowid=page.rid
                CROSS JOIN photos ph ON f.photo_id=ph.id AND ph.archived=0
                ORDER BY {f_order_sql}
                """,
                (*photo_params, limit, offset),
            )
    else:
        def count_visible(conn):
            # Never seek into the vector-bearing table for a count. With no archived
            # photos, the narrow background index alone contains the answer.
            if not db.has_archived_photos(conn):
                return conn.execute(
                    "SELECT count(*) FROM faces INDEXED BY idx_faces_bg WHERE is_background=1"
                ).fetchone()[0]
            return conn.execute(
                """SELECT count(*) FROM photos ph INDEXED BY idx_visible_ids
                   CROSS JOIN faces f INDEXED BY idx_face_stats
                   WHERE ph.archived=0 AND f.photo_id=ph.id AND f.is_background=1"""
            ).fetchone()[0]

        total = db.cached_query("background_total:", count_visible, immutable=True)
        if offset >= total:
            return {"total": total, "items": []}

        scope = (
            """AND EXISTS (SELECT 1 FROM photos ph INDEXED BY idx_visible_ids
                           WHERE ph.id=bg.photo_id AND ph.archived=0)"""
            if db.has_archived_photos()
            else ""
        )
        rows = db.fetchall(
            f"""
            SELECT {_FACE_LIGHT_COLS}, ph.file_name AS photo_file_name, ph.captured_at AS photo_captured_at
            FROM (
                SELECT bg.rowid AS rid FROM faces bg INDEXED BY {bg_order_idx}
                WHERE bg.is_background=1 {scope}
                ORDER BY {bg_alias_order_sql}
                LIMIT ? OFFSET ?
            ) page
            CROSS JOIN faces f ON f.rowid=page.rid
            CROSS JOIN photos ph ON f.photo_id=ph.id AND ph.archived=0
            ORDER BY {f_order_sql}
            """,
            (limit, offset),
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
def list_pending_suggestions(
    limit: int = Query(80, ge=1, le=2000),
    offset: int = Query(0, ge=0),
) -> list[dict[str, Any]]:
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
    sample_limit: Annotated[int, Query(ge=1, le=500)] = 48,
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
    effective_limit = 500 if limit <= 0 else min(limit, 500)
    page = groups[start:min(end, start + effective_limit)]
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
                                     top_batches=meta[cid].get("top_batches", []),
                                     top_folders=meta[cid].get("top_folders", []),
                                     sample_faces=[_row_to_facebox(r) for r in rows]).model_dump())
    return result


@router.get("/faces/{face_id}/crop")
def get_face_crop(face_id: str, request: Request) -> Response:
    db = runtime.db
    row = db.fetchone("SELECT is_background,crop_rel_path FROM visible_faces WHERE id=?", (face_id,))
    if not row:
        raise HTTPException(404, "缩略图不存在")
    if row["is_background"] and not row["crop_rel_path"]:
        # Deferred avatars were never published. Use private media before
        # invoking the normal shared-media fallback on an unavailable NAS.
        from ..services.media_store import MediaStore
        if not MediaStore(db).has_local("face-" + face_id):
            row["crop_rel_path"] = deferred_faces.recover_crop(db, face_id)
            if not row["crop_rel_path"]:
                raise HTTPException(404, "缩略图不存在")
    try:
        return media_response(request, db, "face-" + face_id, row["crop_rel_path"])
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        rel = deferred_faces.recover_crop(db, face_id)
        if not rel:
            raise
        return media_response(request, db, "face-" + face_id, rel)


class ReviewExpectation(BaseModel):
    expected_source: str | None = None
    expected_person_id: str | None = None
    expected_background: bool | None = None


def _checked_face(conn, fid, req):
    row = review_actions.review_row(conn, fid)
    provided = req.model_fields_set if req else set()
    if not row:
        if provided.intersection(ReviewExpectation.model_fields):
            raise HTTPException(409, "人脸已移出图库，请刷新后重新核对")
        raise HTTPException(404, "人脸不存在")
    # An explicit null means the reviewer saw no assignment or suggestion.
    if req and (
        (req.expected_source is not None and req.expected_source != row["assignment_source"])
        or ("expected_person_id" in provided and req.expected_person_id !=
            (row["person_id"] or row["suggested_person_id"]))
        or (req.expected_background is not None and req.expected_background != bool(row["is_background"]))
    ):
        raise HTTPException(409, "这张人脸的标注或建议已变化，请刷新后重新核对")
    return row


def _prepare_edit(db, fid, req):
    row = db.read_query(lambda conn: _checked_face(conn, fid, req))
    if row["is_background"]:
        return deferred_faces.prepare_foreground(db, fid)


class AssignFaceRequest(ReviewExpectation):
    person_id: str | None = None
    person_name: str | None = None
    role_tag: str = ""
    retrain: bool = True
    async_retrain: bool = False


@router.post("/faces/{face_id}/assign")
def assign_face(face_id: str, req: AssignFaceRequest) -> dict[str, Any]:
    db = runtime.db
    # Validate target person parameters BEFORE decoding/detecting deferred originals.
    if req.person_id:
        if not db.fetchone("SELECT 1 FROM persons WHERE id=?", (req.person_id,)):
            raise HTTPException(404, "人物不存在")
    elif not (req.person_name and req.person_name.strip()):
        raise HTTPException(400, "请指定 person_id 或 person_name")

    prepared = _prepare_edit(db, face_id, req)
    with db.transaction() as conn:
        face = _checked_face(conn, face_id, req)
        before = review_actions.snapshot(conn, face_id, face)
        if prepared:
            prepared.apply_in(db, conn)

        created_person_id = ""
        if req.person_id:
            person = db.fetchone("SELECT * FROM persons WHERE id=?", (req.person_id,))
            if not person:
                raise HTTPException(404, "人物不存在")
        elif req.person_name and req.person_name.strip():
            clean_person_name = req.person_name.strip()
            existed_person = conn.execute("SELECT 1 FROM persons WHERE name=?", (clean_person_name,)).fetchone() is not None
            person = db.get_or_create_person_in(conn, clean_person_name, req.role_tag)
            if not existed_person:
                created_person_id = str(person["id"])
        else:
            raise HTTPException(400, "请指定 person_id 或 person_name")

        old_pid = face.get("person_id") or face.get("suggested_person_id")
        if old_pid and old_pid != person["id"]:
            db.add_feedback_in(conn, face_id, old_pid, "rejected")

        conn.execute(
            """
            UPDATE faces
            SET person_id=?, suggested_person_id=NULL, cluster_id=NULL,
                assignment_source='manual', confidence=1.0, is_background=0, hidden_at=''
            WHERE id=?
            """,
            (person["id"], face_id),
        )
        db.add_feedback_in(conn, face_id, person["id"], "confirmed")
        if old_pid and old_pid != person["id"]:
            db.refresh_person_cover_in(conn, old_pid)
        person["cover_face_id"] = db.refresh_person_cover_in(conn, person["id"])
        assign_payload: dict[str, Any] = {
            "person_id": person["id"],
            "person_name": person["name"],
            "role_tag": person["role_tag"] or "",
        }
        crop_row = conn.execute("SELECT crop_rel_path FROM faces WHERE id=?", (face_id,)).fetchone()
        if crop_row and crop_row["crop_rel_path"]:
            assign_payload["crop_rel_path"] = crop_row["crop_rel_path"]
        op_id = _record(db, conn, "face.assign", face_id, assign_payload)
        token = review_actions.save_undo(conn, face_id, op_id, before, created_person_id=created_person_id)
    learning = trigger_learning(db, config_manager.settings, retrain=req.retrain, async_retrain=req.async_retrain)
    return {"undo_token": token, "face_id": face_id, "person": _build_person_out(person).model_dump(), "learning": learning}


class RejectFaceRequest(ReviewExpectation):
    person_id: str | None = None
    retrain: bool = True
    async_retrain: bool = False


@router.post("/faces/{face_id}/reject")
def reject_face(face_id: str, req: RejectFaceRequest | None = None) -> dict[str, Any]:
    db = runtime.db
    with db.transaction() as conn:
        face = _checked_face(conn, face_id, req)
        before = review_actions.snapshot(conn, face_id, face)

        pid = (req.person_id if req else None) or face.get("person_id") or face.get("suggested_person_id")
        if pid:
            if not conn.execute("SELECT 1 FROM persons WHERE id=?", (pid,)).fetchone():
                raise HTTPException(409, "人物已删除或合并，请刷新后重试")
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
        op_id = _record(db, conn, "face.reject", face_id, {"person_id": pid})
        if face["person_id"]:
            db.refresh_person_cover_in(conn, face["person_id"])
        token = review_actions.save_undo(conn, face_id, op_id, before)
    learning = trigger_learning(db, config_manager.settings, retrain=retrain, async_retrain=bool(req and req.async_retrain))
    return {"undo_token": token, "face_id": face_id, "rejected_face_id": face_id, "rejected_person_id": pid, "learning": learning}


class ToggleRequest(ReviewExpectation):
    async_retrain: bool = False


@router.post("/faces/{face_id}/toggle-background")
def toggle_face_background(face_id: str, req: ToggleRequest | None = None) -> dict[str, Any]:
    db = runtime.db
    prepared = _prepare_edit(db, face_id, req)
    with db.transaction() as conn:
        face = _checked_face(conn, face_id, req)
        before = review_actions.snapshot(conn, face_id, face)
        if prepared:
            prepared.apply_in(db, conn)
        new_bg = 0 if face["is_background"] else 1
        if new_bg == 1:
            conn.execute(
                "UPDATE faces SET is_background=1, hidden_at=?, person_id=NULL, suggested_person_id=NULL, cluster_id=NULL, assignment_source='unassigned', confidence=0 WHERE id=?",
                (now_iso(), face_id),
            )
        else:
            conn.execute("UPDATE faces SET is_background=0, hidden_at='' WHERE id=?", (face_id,))
        bg_payload: dict[str, Any] = {"is_background": bool(new_bg)}
        if new_bg == 0:
            crop_row = conn.execute("SELECT crop_rel_path FROM faces WHERE id=?", (face_id,)).fetchone()
            if crop_row and crop_row["crop_rel_path"]:
                bg_payload["crop_rel_path"] = crop_row["crop_rel_path"]
        op_id = _record(db, conn, "face.set_background", face_id, bg_payload)
        if face["person_id"]:
            db.refresh_person_cover_in(conn, face["person_id"])
        token = review_actions.save_undo(conn, face_id, op_id, before)
    learning = trigger_learning(db, config_manager.settings, retrain=True, async_retrain=bool(req and req.async_retrain))
    return {"undo_token": token, "face_id": face_id, "is_background": bool(new_bg), "learning": learning}


class UndoRequest(BaseModel):
    undo_token: str
    async_retrain: bool = False


@router.post("/faces/{face_id}/undo")
def undo_face(face_id: str, req: UndoRequest) -> dict[str, Any]:
    db = runtime.db
    settings = config_manager.settings
    with db.transaction() as conn:
        review_actions.undo_in(conn, db, face_id, req.undo_token, settings.device_id)
    learning = trigger_learning(db, settings, retrain=True, async_retrain=req.async_retrain)
    return {"face_id": face_id, "learning": learning}


@router.post("/undo-batch")
def undo_batch(req: UndoRequest) -> dict[str, Any]:
    db = runtime.db
    settings = config_manager.settings
    with db.transaction() as conn:
        res = review_actions.undo_batch_in(conn, db, req.undo_token, settings.device_id)
    learning = trigger_learning(db, settings, retrain=True, async_retrain=req.async_retrain)
    return {**res, "learning": learning}


class NameClusterRequest(BaseModel):
    name: str
    role_tag: str = ""
    retrain: bool = True
    async_retrain: bool = False
    exclude_face_ids: list[str] = Field(default_factory=list)
    reviewed_face_ids: list[str] = Field(default_factory=list)
    apply_all: bool = False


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
        target_ids = set(reviewed)
        if req.apply_all:
            all_rows = conn.execute(
                f"SELECT f.id FROM faces f INDEXED BY idx_faces_unassigned_cluster_cover {_VISIBLE} "
                f"WHERE {_UNASSIGNED} AND f.cluster_id=?",
                (cluster_id,),
            ).fetchall()
            target_ids.update(str(r[0]) for r in all_rows)
        before_map = {fid: review_actions.snapshot(conn, fid) for fid in target_ids}
        existed_person = conn.execute("SELECT 1 FROM persons WHERE name=?", (clean_name,)).fetchone() is not None
        person = db.get_or_create_person_in(conn, clean_name, req.role_tag)
        created_person_id = "" if existed_person else str(person["id"])
        assigned_count = 0
        excluded_count = 0

        for fid in target_ids:
            if fid in excluded:
                db.add_feedback_in(conn, fid, person["id"], "rejected")
                conn.execute("UPDATE faces SET cluster_id=NULL WHERE id=?", (fid,))
                excluded_count += 1
            else:
                conn.execute(
                    """
                    UPDATE faces
                    SET person_id=?, suggested_person_id=NULL, cluster_id=NULL,
                        assignment_source='manual', confidence=1.0, hidden_at=''
                    WHERE id=?
                    """,
                    (person["id"], fid),
                )
                db.add_feedback_in(conn, fid, person["id"], "confirmed")
                assigned_count += 1
            review_actions.invalidate_undo_in(conn, fid)
        person["cover_face_id"] = db.refresh_person_cover_in(conn, person["id"])
        op_id = _record(db, conn, "cluster.name", person["id"], {
            "person_id": person["id"], "name": person["name"], "role_tag": person["role_tag"],
            "assigned_face_ids": sorted(target_ids - excluded), "excluded_face_ids": sorted(excluded),
        })
        batch_undo_token = review_actions.save_batch_undo(
            conn, sorted(target_ids), before_map, op_id=op_id, created_person_id=created_person_id
        )
    learning = trigger_learning(db, config_manager.settings, retrain=req.retrain, async_retrain=req.async_retrain)
    return {
        "person": _build_person_out(person).model_dump(),
        "assigned": assigned_count,
        "excluded_as_hard_negatives": excluded_count,
        "batch_undo_token": batch_undo_token,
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


class BatchFaceItem(ReviewExpectation):
    face_id: str
    person_id: str | None = None


class BatchFaceActionRequest(BaseModel):
    action: Literal["confirm", "reject", "background", "restore_fg"]
    items: list[BatchFaceItem] = Field(default_factory=list, max_length=200)
    retrain: bool = True
    async_retrain: bool = True


@router.post("/faces/batch-action")
def batch_face_action(req: BatchFaceActionRequest) -> dict[str, Any]:
    if not req.items:
        return {"processed": 0, "learning": {}}
    seen_ids: set[str] = set()
    for item in req.items:
        if item.face_id in seen_ids:
            raise HTTPException(400, f"批量操作包含重复的人脸 ID：{item.face_id}")
        seen_ids.add(item.face_id)

    db = runtime.db
    affected_persons: set[str] = set()
    processed = 0
    items = []
    prepared: dict[str, deferred_faces.PreparedFace] = {}
    if req.action in ("confirm", "restore_fg"):
        # Validate all expectations and target persons BEFORE decoding any NAS originals.
        def _precheck_fg(conn) -> list[str]:
            bg_ids: list[str] = []
            target_pids: set[str] = set()
            for item in req.items:
                row = _checked_face(conn, item.face_id, item)
                if req.action == "confirm":
                    target_pid = item.person_id or row["suggested_person_id"] or row["person_id"]
                    if not target_pid:
                        raise HTTPException(400, "缺少确认人物")
                    target_pids.add(target_pid)
                if row["is_background"]:
                    bg_ids.append(item.face_id)
            if target_pids:
                ph = ",".join("?" for _ in target_pids)
                found_pids = {
                    r[0] for r in conn.execute(f"SELECT id FROM persons WHERE id IN ({ph})", tuple(target_pids))
                }
                if len(found_pids) != len(target_pids):
                    raise HTTPException(404, "人物不存在")
            return bg_ids

        bg_face_ids = db.read_query(_precheck_fg)
        if bg_face_ids:
            prepared = deferred_faces.prepare_foreground_batch(db, bg_face_ids)

    batch_undo_token = ""
    ts_now = now_iso()
    with db.transaction() as conn:
        person_info_cache: dict[str, tuple[str, str]] = {}
        before_map: dict[str, dict[str, Any]] = {}
        touched_ids: list[str] = []
        for item in req.items:
            row = _checked_face(conn, item.face_id, item)
            before_map[item.face_id] = review_actions.snapshot(conn, item.face_id, row)
            if pending := prepared.pop(item.face_id, None):
                pending.apply_in(db, conn)
            old_pid = row["person_id"]
            sug_pid = row["suggested_person_id"]
            rej_pid = None
            if req.action == "confirm":
                target_pid = item.person_id or sug_pid or old_pid
                if not target_pid:
                    raise HTTPException(400, "缺少确认人物")
                if target_pid not in person_info_cache:
                    prow = conn.execute("SELECT name, role_tag FROM persons WHERE id=?", (target_pid,)).fetchone()
                    if not prow:
                        raise HTTPException(404, "人物不存在")
                    person_info_cache[target_pid] = (prow["name"], prow["role_tag"] or "")
                prev = old_pid or sug_pid
                if prev and prev != target_pid:
                    db.add_feedback_in(conn, item.face_id, prev, "rejected")
                conn.execute(
                    """UPDATE faces SET person_id=?, suggested_person_id=NULL, cluster_id=NULL,
                       assignment_source='manual', confidence=1.0, is_background=0, hidden_at='' WHERE id=?""",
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
                    if not conn.execute("SELECT 1 FROM persons WHERE id=?", (rej_pid,)).fetchone():
                        raise HTTPException(409, "人物已删除或合并，请刷新后重试")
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
                    """UPDATE faces SET is_background=1, hidden_at=?, person_id=NULL, suggested_person_id=NULL,
                       cluster_id=NULL, assignment_source='unassigned', confidence=0.0 WHERE id=?""",
                    (ts_now, item.face_id),
                )
                if old_pid:
                    affected_persons.add(old_pid)
                processed += 1
            elif req.action == "restore_fg":
                conn.execute(
                    "UPDATE faces SET is_background=0, hidden_at='' WHERE id=?",
                    (item.face_id,),
                )
                processed += 1
            touched_ids.append(item.face_id)
            review_actions.invalidate_undo_in(conn, item.face_id)
            final = conn.execute("SELECT person_id, is_background, crop_rel_path FROM faces WHERE id=?", (item.face_id,)).fetchone()
            entry: dict[str, Any] = {
                "face_id": item.face_id,
                "person_id": final["person_id"],
                "is_background": bool(final["is_background"]),
                "rejected_person_id": rej_pid if req.action == "reject" else None,
            }
            if req.action == "confirm":
                pinfo = person_info_cache.get(final["person_id"])
                if pinfo:
                    entry["person_name"], entry["role_tag"] = pinfo
                if final["crop_rel_path"]:
                    entry["crop_rel_path"] = final["crop_rel_path"]
            elif req.action == "restore_fg" and final["crop_rel_path"]:
                entry["crop_rel_path"] = final["crop_rel_path"]
            items.append(entry)
        op_ids: list[str] = []
        face_op_map: dict[str, str] = {}
        if items:
            if req.action == "restore_fg":
                # Emit standard face.set_background ops (fully compatible with existing v3 merge replay)
                for entry in items:
                    payload = {"is_background": False}
                    if entry.get("crop_rel_path"):
                        payload["crop_rel_path"] = entry["crop_rel_path"]
                    oid = _record(db, conn, "face.set_background", entry["face_id"], payload)
                    op_ids.append(oid)
                    face_op_map[str(entry["face_id"])] = oid
            else:
                oid = _record(db, conn, "face.batch_action", items[0]["face_id"], {"action": req.action, "items": items})
                op_ids.append(oid)
                for entry in items:
                    face_op_map[str(entry["face_id"])] = oid
        if touched_ids:
            batch_undo_token = review_actions.save_batch_undo(
                conn, touched_ids, before_map, op_ids=op_ids, face_op_map=face_op_map
            )
        for pid in affected_persons:
            db.refresh_person_cover_in(conn, pid)
    learning = (
        trigger_learning(db, config_manager.settings, retrain=req.retrain, async_retrain=req.async_retrain)
        if processed > 0
        else {}
    )
    return {"processed": processed, "batch_undo_token": batch_undo_token, "learning": learning}


@router.post("/retrain")
def trigger_retrain(background: bool = False, recluster: bool = False) -> dict[str, Any]:
    if background:
        return face_learner_scheduler.schedule(runtime.db, config_manager.settings, debounce_s=0.0, recluster_all=recluster)
    return face_learner_scheduler.run_exclusive(runtime.db, config_manager.settings, recluster_all=recluster)
