"""Three-way auto-merge, conflict detection/resolution, and true-delta SQLite apply for NAS Sync v3."""
from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any, Iterable

from ...database import Database, compute_rel_dir, now_iso
from ..nas_folders import cleanup_cache, replay_scope
from .. import review_actions


def _loads(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        v = json.loads(str(raw))
        return v if isinstance(v, dict) else {}
    except (TypeError, ValueError):
        return {}


def _resolve_merged_person(conn: sqlite3.Connection, person_id: str | None) -> str | None:
    if not person_id:
        return None
    seen: set[str] = set()
    cur = person_id
    while cur and cur not in seen:
        seen.add(cur)
        row = conn.execute("SELECT target_person_id FROM person_merges WHERE source_person_id=?", (cur,)).fetchone()
        if not row:
            break
        cur = str(row[0])
    return cur


def _valid_face_crop_rel(rel: Any) -> str:
    if not isinstance(rel, str):
        return ""
    clean = rel.replace("\\", "/").strip()
    if not clean or ":" in clean or not clean.endswith(".webp"):
        return ""
    p = Path(clean)
    if p.is_absolute() or ".." in p.parts or p.parent != Path("cache/faces"):
        return ""
    return p.as_posix()


def _unique_person_name_in(
    conn: sqlite3.Connection,
    base_name: str,
    pid: str,
    *,
    exclude_id: str = "",
    taken_names: dict[str, str] | None = None,
) -> str:
    """Return a guaranteed UNIQUE person name via base -> '(NAS pid)' -> '(NAS pid #n)'."""
    clean = (base_name or "").strip() or f"已恢复人物 ({pid[:6]})"
    owner_id = exclude_id or pid

    def _taken(cand: str) -> bool:
        if taken_names is not None:
            owner = taken_names.get(cand)
            if owner is not None and owner != owner_id:
                return True
        if exclude_id:
            return conn.execute("SELECT 1 FROM persons WHERE name=? AND id!=?", (cand, exclude_id)).fetchone() is not None
        return conn.execute("SELECT 1 FROM persons WHERE name=?", (cand,)).fetchone() is not None

    if not _taken(clean):
        return clean
    first = f"{clean} (NAS {pid})"
    if not _taken(first):
        return first
    n = 2
    while True:
        cand = f"{clean} (NAS {pid} #{n})"
        if not _taken(cand):
            return cand
        n += 1


def _ensure_person(
    conn: sqlite3.Connection,
    person_id: str | None,
    name: str | None,
    role_tag: str = "",
    created_at: str = "",
) -> str | None:
    resolved = _resolve_merged_person(conn, person_id)
    if resolved and conn.execute("SELECT 1 FROM persons WHERE id=?", (resolved,)).fetchone():
        return resolved
    if resolved and conn.execute("SELECT 1 FROM tombstones WHERE entity_type='person' AND entity_id=?", (resolved,)).fetchone():
        return None
    clean_name = (name or "").strip()
    if not clean_name:
        return None
    if not resolved:
        by_name = conn.execute("SELECT id FROM persons WHERE name=?", (clean_name,)).fetchone()
        return str(by_name[0]) if by_name else None
    insert_name = _unique_person_name_in(conn, clean_name, resolved, exclude_id=resolved)
    conn.execute(
        "INSERT OR IGNORE INTO persons(id, name, role_tag, created_at) VALUES (?,?,?,?)",
        (resolved, insert_name, (role_tag or "").strip(), created_at or now_iso()),
    )
    if conn.execute("SELECT 1 FROM persons WHERE id=?", (resolved,)).fetchone():
        return resolved
    return None


_SIG_FIELDS = (("source_signature", ""), ("scanned", 0), ("tags", ""), ("archived", 0),
               ("file_name", ""), ("jpg_rel_path", ""), ("raw_rel_path", ""), ("batch_name", ""))
_SIG_SQL = "'v2|' || " + " || '|' || ".join(f"coalesce({k},{v!r})" for k, v in _SIG_FIELDS)


def _record_pushed_photo_sigs(conn, photos):
    conn.executemany("INSERT OR REPLACE INTO sync_pushed_photos VALUES (?,?)", (
        (p["id"], "v2|" + "|".join(str(p.get(k) or default) for k, default in _SIG_FIELDS))
        for p in photos
    ))


def _resolve_face_alias(conn, fid):
    if not fid or conn is None:
        return fid
    row = conn.execute("SELECT canonical_face_id FROM face_id_aliases WHERE alias_face_id=?", (fid,)).fetchone()
    return row[0] if row else fid


def _bbox_iou(a, b) -> float:
    def overlap(axis, size):
        return max(0, min(a[axis]+a[size], b[axis]+b[size]) - max(a[axis], b[axis]))
    area = overlap("x", "w") * overlap("y", "h")
    union = a["w"]*a["h"] + b["w"]*b["h"] - area
    return area / union if union > 0 else 0.0


def _import_faces(
    conn,
    db,
    faces,
    feedback,
    affected,
    *,
    alias_map: dict[str, str] | None = None,
    has_pending_face_op=None,
):
    inserted = set()
    for f in faces:
        fid = _resolve_face_alias(conn, f["id"])
        existing = conn.execute("SELECT * FROM faces WHERE id=?", (fid,)).fetchone()
        if not existing:
            candidates = conn.execute(
                "SELECT id,x,y,w,h,person_id,assignment_source,is_background FROM faces WHERE photo_id=?",
                (f["photo_id"],))
            best = max((r for r in candidates if r["id"] not in inserted), key=lambda r: _bbox_iou(f, r), default=None)
            if best and _bbox_iou(f, best) >= .55:
                existing = best
                fid = best["id"]
                conn.execute("INSERT OR REPLACE INTO face_id_aliases VALUES (?,?,?)", (f["id"], fid, now_iso()))
                if alias_map is not None:
                    alias_map[f["id"]] = fid
        pid = _resolve_merged_person(conn, f.get("person_id"))
        if pid and not conn.execute("SELECT 1 FROM persons WHERE id=?", (pid,)).fetchone():
            pid = None
        spid = _resolve_merged_person(conn, f.get("suggested_person_id"))
        if spid and not conn.execute("SELECT 1 FROM persons WHERE id=?", (spid,)).fetchone():
            spid = None
        manual = pid and f.get("assignment_source") == "manual"
        if existing:
            if not manual or existing["assignment_source"] == "manual" or existing["is_background"]:
                continue
            if has_pending_face_op is not None and (
                has_pending_face_op(fid) or (f["id"] != fid and has_pending_face_op(f["id"]))
            ):
                continue
            if existing["person_id"]:
                affected.add(existing["person_id"])
            conn.execute("""UPDATE faces SET person_id=?,suggested_person_id=NULL,cluster_id=NULL,
                         assignment_source='manual',confidence=1,hidden_at='' WHERE id=?""", (pid, fid))
        else:
            inserted.add(fid)
            fields = ("id photo_id x y w h det_score sharpness salience_score yaw pitch is_background "
                      "crop_rel_path person_id suggested_person_id cluster_id assignment_source confidence").split()
            data = dict(f, id=fid, person_id=pid, suggested_person_id=spid)
            if f.get("person_id") and not pid:
                if spid and f.get("assignment_source") == "suggested":
                    data["assignment_source"] = "suggested"
                else:
                    data["assignment_source"] = "unassigned"
                    data["confidence"] = 0.0
            elif f.get("suggested_person_id") and not spid and data.get("assignment_source") == "suggested":
                data["assignment_source"] = "unassigned"
                data["confidence"] = 0.0
            cols = [k for k in fields if k in data]
            conn.execute(f"INSERT INTO faces ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
                         tuple(data[k] for k in cols))
        if pid:
            affected.add(pid)
        if manual:
            db.add_feedback_in(conn, fid, pid, "confirmed")
    for item in feedback:
        fid = _resolve_face_alias(conn, item["face_id"])
        if has_pending_face_op is not None and (
            has_pending_face_op(fid) or (item["face_id"] != fid and has_pending_face_op(item["face_id"]))
        ):
            continue
        pid = _resolve_merged_person(conn, item["person_id"])
        if not pid or not conn.execute("SELECT 1 FROM persons WHERE id=?", (pid,)).fetchone():
            continue
        row = conn.execute("SELECT person_id,assignment_source FROM faces WHERE id=?", (fid,)).fetchone()
        if row and (row[1] != "manual" or (row[0] == pid) == (item["feedback_type"] == "confirmed")):
            conn.execute("INSERT OR IGNORE INTO face_feedback VALUES (?,?,?,?,?)",
                         (item["id"], fid, pid, item["feedback_type"], item["created_at"]))


def _apply_single_op_in(
    conn: sqlite3.Connection,
    db: Database,
    op: dict[str, Any],
    *,
    affected_persons: set[str],
    discard=None,
    has_pending_face_op=None,
) -> None:
    """Apply ONE operation directly via targeted delta SQL (zero full-table rebuild!)."""
    etype = str(op.get("entity_type") or "")
    eid = str(op.get("entity_id") or "")
    operation = str(op.get("operation") or "")
    payload = _loads(op.get("payload_json") if "payload_json" in op else op.get("payload"))
    created_at = str(op.get("created_at") or now_iso())

    if etype == "face":
        eid = _resolve_face_alias(conn, eid)
        if operation in {"face.assign", "face.reject", "face.set_background", "face.restore"}:
            review_actions.invalidate_undo_in(conn, eid)
    if etype == "person":
        if operation == "person.restore":
            restore_pid = str(payload.get("person_id") or eid or "").strip()
            if not restore_pid:
                return
            unmerge_from = str(payload.get("unmerge_from") or "").strip()
            conn.execute("DELETE FROM tombstones WHERE entity_type='person' AND entity_id=?", (restore_pid,))
            conn.execute("DELETE FROM person_merges WHERE source_person_id=?", (restore_pid,))
            pref_name = str(payload.get("name") or "").strip()
            role_tag = str(payload.get("role_tag") or "").strip()
            _recreate_person_in(
                conn,
                restore_pid,
                preferred_name=pref_name,
                role_tag=role_tag,
                created_at=created_at,
                drop_tombstone=True,
            )
            updates: dict[str, Any] = {}
            if pref_name:
                updates["name"] = _unique_person_name_in(conn, pref_name, restore_pid, exclude_id=restore_pid)
            if "role_tag" in payload and payload["role_tag"] is not None:
                updates["role_tag"] = role_tag
            if "threshold_override" in payload:
                updates["threshold_override"] = payload["threshold_override"]
            if "manual_cover_face_id" in payload:
                mcov = _resolve_face_alias(conn, payload.get("manual_cover_face_id"))
                updates["manual_cover_face_id"] = mcov or None
            if "cover_face_id" in payload:
                cov = _resolve_face_alias(conn, payload.get("cover_face_id"))
                if cov:
                    updates["cover_face_id"] = cov
            if updates:
                sets = ",".join(f"{k}=?" for k in updates)
                conn.execute(f"UPDATE persons SET {sets} WHERE id=?", (*updates.values(), restore_pid))
            resolved_unmerge = _resolve_merged_person(conn, unmerge_from) if unmerge_from else None
            for raw_fid in payload.get("face_ids") or []:
                fid = _resolve_face_alias(conn, str(raw_fid))
                if has_pending_face_op is not None and (
                    has_pending_face_op(fid) or (str(raw_fid) != fid and has_pending_face_op(str(raw_fid)))
                ):
                    continue
                frow = conn.execute("SELECT person_id FROM faces WHERE id=?", (fid,)).fetchone()
                if not frow:
                    continue
                old_pid = frow["person_id"]
                conn.execute(
                    """UPDATE faces
                       SET person_id=?, suggested_person_id=NULL, cluster_id=NULL,
                           assignment_source='manual', confidence=1.0, is_background=0, hidden_at=''
                       WHERE id=?""",
                    (restore_pid, fid),
                )
                if unmerge_from and unmerge_from != restore_pid:
                    conn.execute(
                        "DELETE FROM face_feedback WHERE face_id=? AND person_id=? AND feedback_type='confirmed'",
                        (fid, unmerge_from),
                    )
                if resolved_unmerge and resolved_unmerge not in (restore_pid, unmerge_from):
                    conn.execute(
                        "DELETE FROM face_feedback WHERE face_id=? AND person_id=? AND feedback_type='confirmed'",
                        (fid, resolved_unmerge),
                    )
                db.add_feedback_in(conn, fid, restore_pid, "confirmed")
                if old_pid and old_pid != restore_pid:
                    affected_persons.add(old_pid)
            affected_persons.add(restore_pid)
            if unmerge_from and conn.execute("SELECT 1 FROM persons WHERE id=?", (unmerge_from,)).fetchone():
                affected_persons.add(unmerge_from)
            if resolved_unmerge and conn.execute("SELECT 1 FROM persons WHERE id=?", (resolved_unmerge,)).fetchone():
                affected_persons.add(resolved_unmerge)
            return
        pid = _resolve_merged_person(conn, eid) or eid
        if operation == "person.create":
            name = str(payload.get("name") or "").strip()
            if name:
                _ensure_person(conn, pid, name, str(payload.get("role_tag") or ""), created_at)
                affected_persons.add(pid)
        elif operation == "person.update":
            existing = conn.execute("SELECT * FROM persons WHERE id=?", (pid,)).fetchone()
            if not existing:
                if payload.get("name"):
                    _ensure_person(conn, pid, str(payload["name"]), str(payload.get("role_tag") or ""), created_at)
                return
            updates = {}
            if "name" in payload and str(payload["name"]).strip():
                new_name = str(payload["name"]).strip()
                updates["name"] = _unique_person_name_in(conn, new_name, pid, exclude_id=pid)
            if "role_tag" in payload and payload["role_tag"] is not None:
                updates["role_tag"] = str(payload["role_tag"]).strip()
            if "threshold_override" in payload:
                updates["threshold_override"] = payload["threshold_override"]
            if updates:
                sets = ",".join(f"{k}=?" for k in updates)
                conn.execute(f"UPDATE persons SET {sets} WHERE id=?", (*updates.values(), pid))
        elif operation == "person.set_cover":
            fid = _resolve_face_alias(conn, payload.get("face_id"))
            if fid:
                conn.execute("UPDATE persons SET manual_cover_face_id=?, cover_face_id=? WHERE id=?", (fid, fid, pid))
            else:
                conn.execute("UPDATE persons SET manual_cover_face_id=NULL WHERE id=?", (pid,))
            affected_persons.add(pid)
        elif operation == "person.merge":
            src = str(payload.get("source_person_id") or "")
            tgt = str(payload.get("target_person_id") or pid)
            # Handle reversing a prior symmetric cross-merge when a newer revision explicitly merges src -> tgt.
            if (
                src and tgt and src != tgt
                and conn.execute("SELECT 1 FROM persons WHERE id=?", (src,)).fetchone()
                and conn.execute(
                    "SELECT 1 FROM person_merges WHERE source_person_id=? AND target_person_id=?",
                    (tgt, src),
                ).fetchone()
            ):
                conn.execute("DELETE FROM person_merges WHERE source_person_id=? AND target_person_id=?", (tgt, src))
                _recreate_person_in(
                    conn,
                    tgt,
                    preferred_name=str(payload.get("target_name") or "").strip() or f"合并人物 ({tgt[:6]})",
                    role_tag=str(payload.get("target_role_tag") or "").strip(),
                    created_at=created_at,
                    drop_tombstone=True,
                    clash_temp_rename_id=src,
                )
            src_id = _resolve_merged_person(conn, src) or src
            tgt_id = _resolve_merged_person(conn, tgt) or tgt

            if src_id and tgt_id and src_id != tgt_id:
                if payload.get("target_name"):
                    ensured = _ensure_person(conn, tgt_id, str(payload["target_name"]), str(payload.get("target_role_tag") or ""), created_at)
                    if ensured:
                        tgt_id = ensured
                if not conn.execute("SELECT 1 FROM persons WHERE id=?", (tgt_id,)).fetchone():
                    return
                conn.execute("INSERT OR REPLACE INTO person_merges(source_person_id, target_person_id, merged_at) VALUES (?,?,?)", (src_id, tgt_id, created_at))
                conn.execute("UPDATE faces SET person_id=? WHERE person_id=?", (tgt_id, src_id))
                conn.execute("UPDATE faces SET suggested_person_id=? WHERE suggested_person_id=?", (tgt_id, src_id))
                conn.execute("UPDATE OR IGNORE face_feedback SET person_id=? WHERE person_id=?", (tgt_id, src_id))
                conn.execute("DELETE FROM face_feedback WHERE person_id=?", (src_id,))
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
                    (tgt_id, tgt_id, tgt_id),
                )
                conn.execute("DELETE FROM persons WHERE id=?", (src_id,))
                conn.execute("INSERT OR REPLACE INTO tombstones(entity_type, entity_id, deleted_at, commit_id) VALUES ('person',?,?,?)", (src_id, created_at, str(op.get("commit_id") or "")))
                affected_persons.add(tgt_id)
        elif operation == "person.delete":
            conn.execute(
                "UPDATE faces SET person_id=NULL, suggested_person_id=NULL, assignment_source='unassigned', confidence=0 WHERE person_id=? OR suggested_person_id=?",
                (pid, pid),
            )
            conn.execute("DELETE FROM persons WHERE id=?", (pid,))
            conn.execute("INSERT OR REPLACE INTO tombstones(entity_type, entity_id, deleted_at, commit_id) VALUES ('person',?,?,?)", (pid, created_at, str(op.get("commit_id") or "")))

    elif etype == "face":
        if operation == "face.restore":
            review_actions.restore_in(conn, eid, payload, affected_persons, resolve=_resolve_merged_person)
        elif operation == "face.assign":
            target_pid = _ensure_person(conn, payload.get("person_id"), payload.get("person_name"), str(payload.get("role_tag") or ""), created_at)
            if not target_pid:
                return
            row = conn.execute("SELECT person_id, suggested_person_id FROM faces WHERE id=?", (eid,)).fetchone()
            if not row:
                return
            old_pid = row["person_id"]
            prev = old_pid or row["suggested_person_id"]
            if prev and prev != target_pid:
                db.add_feedback_in(conn, eid, prev, "rejected")
            crop_rel = _valid_face_crop_rel(payload.get("crop_rel_path"))
            conn.execute(
                """UPDATE faces SET person_id=?, suggested_person_id=NULL, cluster_id=NULL,
                   assignment_source='manual', confidence=1.0, is_background=0, hidden_at='',
                   crop_rel_path=CASE WHEN crop_rel_path='' AND ?!='' THEN ? ELSE crop_rel_path END
                   WHERE id=?""",
                (target_pid, crop_rel, crop_rel, eid),
            )
            db.add_feedback_in(conn, eid, target_pid, "confirmed")
            affected_persons.add(target_pid)
            if old_pid:
                affected_persons.add(old_pid)
        elif operation == "face.reject":
            row = conn.execute("SELECT person_id, suggested_person_id FROM faces WHERE id=?", (eid,)).fetchone()
            if not row:
                return
            rej_pid = _resolve_merged_person(conn, payload.get("person_id")) or row["person_id"] or row["suggested_person_id"]
            if rej_pid and conn.execute("SELECT 1 FROM persons WHERE id=?", (rej_pid,)).fetchone():
                db.add_feedback_in(conn, eid, rej_pid, "rejected")
            conn.execute(
                "UPDATE faces SET person_id=NULL, suggested_person_id=NULL, assignment_source='unassigned', confidence=0.0 WHERE id=?",
                (eid,),
            )
            if row["person_id"]:
                affected_persons.add(row["person_id"])
        elif operation == "face.set_background":
            is_bg = 1 if payload.get("is_background") else 0
            row = conn.execute("SELECT person_id FROM faces WHERE id=?", (eid,)).fetchone()
            if not row:
                return
            if is_bg:
                conn.execute(
                    "UPDATE faces SET is_background=1, hidden_at=?, person_id=NULL, suggested_person_id=NULL, cluster_id=NULL, assignment_source='unassigned', confidence=0 WHERE id=?",
                    (created_at, eid),
                )
            else:
                crop_rel = _valid_face_crop_rel(payload.get("crop_rel_path"))
                if crop_rel:
                    conn.execute(
                        "UPDATE faces SET is_background=0, hidden_at='', crop_rel_path=CASE WHEN crop_rel_path='' THEN ? ELSE crop_rel_path END WHERE id=?",
                        (crop_rel, eid),
                    )
                else:
                    conn.execute("UPDATE faces SET is_background=0, hidden_at='' WHERE id=?", (eid,))
            if row["person_id"]:
                affected_persons.add(row["person_id"])
        elif operation == "face.batch_action":
            action = str(payload.get("action") or "")
            for item in payload.get("items") or []:
                fid = str(item.get("face_id") or "")
                if not fid:
                    continue
                if action == "confirm":
                    _apply_single_op_in(
                        conn,
                        db,
                        {
                            "entity_type": "face",
                            "entity_id": fid,
                            "operation": "face.assign",
                            "payload": {
                                "person_id": item.get("person_id"),
                                "person_name": item.get("person_name"),
                                "role_tag": item.get("role_tag", ""),
                                "crop_rel_path": item.get("crop_rel_path"),
                            },
                            "created_at": created_at,
                        },
                        affected_persons=affected_persons,
                    )
                elif action == "reject":
                    _apply_single_op_in(
                        conn,
                        db,
                        {
                            "entity_type": "face",
                            "entity_id": fid,
                            "operation": "face.reject",
                            "payload": {"person_id": item.get("rejected_person_id") or item.get("person_id")},
                            "created_at": created_at,
                        },
                        affected_persons=affected_persons,
                    )
                elif action == "background":
                    _apply_single_op_in(
                        conn,
                        db,
                        {
                            "entity_type": "face",
                            "entity_id": fid,
                            "operation": "face.set_background",
                            "payload": {"is_background": True},
                            "created_at": created_at,
                        },
                        affected_persons=affected_persons,
                    )

    elif etype == "cluster" and operation == "cluster.name":
        target_pid = _ensure_person(conn, payload.get("person_id"), payload.get("name"), str(payload.get("role_tag") or ""), created_at)
        if not target_pid:
            return
        for fid in payload.get("assigned_face_ids") or []:
            fid = _resolve_face_alias(conn, fid)
            if not conn.execute("SELECT 1 FROM faces WHERE id=?", (fid,)).fetchone():
                continue
            conn.execute(
                """UPDATE faces SET person_id=?, suggested_person_id=NULL, cluster_id=NULL,
                   assignment_source='manual', confidence=1.0, is_background=0, hidden_at='' WHERE id=?""",
                (target_pid, fid),
            )
            db.add_feedback_in(conn, fid, target_pid, "confirmed")
        for fid in payload.get("excluded_face_ids") or []:
            fid = _resolve_face_alias(conn, fid)
            if not conn.execute("SELECT 1 FROM faces WHERE id=?", (fid,)).fetchone():
                continue
            db.add_feedback_in(conn, fid, target_pid, "rejected")
            conn.execute("UPDATE faces SET cluster_id=NULL WHERE id=?", (fid,))
        affected_persons.add(target_pid)

    elif etype == "folder" and operation == "folder.scope":
        replay_scope(conn, db, payload, discard, created_at, op.get("commit_id") or "")
    elif etype == "photo" and operation == "photo.upsert":
        p = payload.get("photo") or {}
        if p.get("id"):
            p = dict(p, rel_dir=compute_rel_dir(p.get("jpg_rel_path"), p.get("raw_rel_path")))
            if conn.execute("SELECT 1 FROM tombstones WHERE entity_type='photo' AND entity_id=?", (p["id"],)).fetchone():
                return
            scope = conn.execute("SELECT value FROM nas_state WHERE key='source_scope'").fetchone()
            if scope and any(p["rel_dir"].casefold().startswith(folder.casefold() + "/")
                             for folder in _loads(scope[0]).get("excluded", [])):
                return
            cols = [
                "id", "file_name", "rel_dir", "jpg_rel_path", "raw_rel_path", "source_signature",
                "thumb_rel_path", "batch_name", "stage", "tags", "captured_at",
                "width", "height", "dhash", "scanned", "use_raw", "created_at", "archived",
            ]
            vals = [p.get(c, 0 if c in ("width", "height", "scanned", "use_raw", "archived") else "") for c in cols]
            updates = ",".join(f"{c}=excluded.{c}" for c in cols if c != "id")
            conn.execute(
                f"INSERT INTO photos ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)}) ON CONFLICT(id) DO UPDATE SET {updates}",
                tuple(vals),
            )
            _record_pushed_photo_sigs(conn, [p])
        for person in payload.get("persons") or []:
            pid, name = person["id"], person["name"]
            if _resolve_merged_person(conn, pid) != pid:
                continue
            if conn.execute("SELECT 1 FROM tombstones WHERE entity_type='person' AND entity_id=?", (pid,)).fetchone():
                continue
            if conn.execute("SELECT 1 FROM persons WHERE id=?", (pid,)).fetchone():
                continue
            unique_name = _unique_person_name_in(conn, name, pid, exclude_id=pid)
            conn.execute(
                "INSERT OR IGNORE INTO persons(id,name,role_tag,created_at) VALUES (?,?,?,?)",
                (pid, unique_name, person.get("role_tag") or "", person["created_at"]),
            )
        _import_faces(
            conn,
            db,
            payload.get("faces") or [],
            payload.get("face_feedback") or [],
            affected_persons,
            has_pending_face_op=has_pending_face_op,
        )


def _split(op):
    kind = op["operation"]
    p = _loads(op.get("payload_json", op.get("payload")))
    if kind == "cluster.name":
        parts = [dict(p, assigned_face_ids=[fid] if key == "assigned_face_ids" else [],
                      excluded_face_ids=[fid] if key == "excluded_face_ids" else [])
                 for key in ("assigned_face_ids", "excluded_face_ids") for fid in p.get(key) or []]
    elif kind == "face.batch_action":
        parts = [dict(p, items=[item]) for item in p.get("items") or []]
    elif kind == "person.update":
        fields = [k for k in ("name", "role_tag", "threshold_override") if k in p]
        parts = [{k: p[k]} for k in fields] if len(fields) > 1 else []
    else:
        return [op]
    if len(parts) <= 1:
        return [op]
    children = []
    for i, part in enumerate(parts):
        part["parent_op_id"] = op["op_id"]
        child = dict(op, op_id=f"{op['op_id']}:{i}")
        if "payload_json" in op:
            child["payload_json"] = json.dumps(part, ensure_ascii=False)
        else:
            child.update(payload=part, parent_op_id=op["op_id"])
        children.append(child)
    return children


def _split_pending(conn, rows):
    for row in rows:
        parts = _split(row)
        if len(parts) > 1:
            conn.execute("UPDATE sync_ops SET status='dropped' WHERE op_id=?", (row["op_id"],))
            conn.executemany("""INSERT INTO sync_ops
                (op_id,device_id,local_seq,base_revision,entity_type,entity_id,operation,before_json,payload_json,created_at)
                VALUES (:op_id,:device_id,:local_seq,:base_revision,:entity_type,:entity_id,:operation,
                        :before_json,:payload_json,:created_at)""", parts)
        yield from parts


_PERSON_FIELD_LABELS: dict[str, str] = {
    "name": "姓名",
    "role_tag": "角色标签",
    "threshold_override": "自动阈值",
    "manual_cover_face_id": "封面头像",
    "__delete__": "删除人物",
    "__merge__": "合并人物",
    "__merge_target__": "合并人物",
    "__restore__": "恢复人物",
    "__unmerge__": "撤销合并",
}


def _describe(conn, etype, eid, op, value, field: str = ""):
    info = {"op": op, "value": value}
    if etype == "face":
        photo = conn.execute("SELECT file_name FROM photos JOIN faces ON faces.photo_id=photos.id WHERE faces.id=?",
                             (eid,)).fetchone()
        action, target = value
        if action == "background":
            label = "标为路人" if target else "取消路人"
        elif action == "restore":
            label = "撤销标注，恢复之前的人脸归属"
        else:
            p = _loads(op.get("payload_json", op.get("payload")))
            item = (p.get("items") or [{}])[0]
            eff_target = target or (item.get("rejected_person_id") or item.get("person_id"))
            person = conn.execute("SELECT name FROM persons WHERE id=?", (eff_target,)).fetchone() if eff_target else None
            name = person[0] if person else p.get("person_name") or p.get("name") or item.get("person_name") or "未知人物"
            label = ("归类为" if action == "assign" else "排除") + name
        info.update(display_label=label, photo_file_name=photo[0] if photo else "未知照片",
                    face_crop_url=f"/api/people/faces/{eid}/crop")
    elif etype == "person":
        person = conn.execute("SELECT name FROM persons WHERE id=?", (eid,)).fetchone()
        before = _loads(op.get("before_json") if "before_json" in op else op.get("before"))
        payload = _loads(op.get("payload_json") if "payload_json" in op else op.get("payload"))
        operation = str(op.get("operation") or "")
        is_merge_target = (
            operation == "person.merge"
            and (
                field == "__merge_target__"
                or (field != "__merge__" and str(payload.get("target_person_id") or "") == eid)
            )
        )
        person_name = (
            (str(person[0]) if person and person[0] else "")
            or (
                str(payload.get("target_name") or "")
                if is_merge_target
                else str(before.get("name") or "")
            )
            or str(payload.get("name") or "")
            or "未命名人物"
        )
        effective_field = field
        if not effective_field:
            if operation == "person.delete":
                effective_field = "__delete__"
            elif operation == "person.merge":
                effective_field = "__merge__"
            elif operation == "person.restore":
                effective_field = "__restore__"
            elif operation == "person.set_cover":
                effective_field = "manual_cover_face_id"
        if effective_field == "__delete__":
            label = f"删除人物「{person_name}」"
        elif effective_field == "__restore__":
            label = f"恢复人物「{person_name}」"
        elif effective_field == "__unmerge__":
            label = f"从「{person_name}」拆回人物"
        elif effective_field in ("__merge__", "__merge_target__"):
            tgt_id = str(payload.get("target_person_id") or value or "")
            tgt_row = conn.execute("SELECT name FROM persons WHERE id=?", (tgt_id,)).fetchone() if tgt_id else None
            tgt_name = (str(tgt_row[0]) if tgt_row and tgt_row[0] else "") or str(payload.get("target_name") or "目标人物")
            label = f"合并至「{tgt_name}」"
        elif effective_field == "manual_cover_face_id":
            label = "固定封面头像" if value else "恢复自动封面"
        elif effective_field == "threshold_override":
            label = f"自动阈值 {float(value):.2f}" if isinstance(value, (int, float)) else "恢复默认自动阈值"
        elif effective_field == "role_tag":
            label = f"角色标签「{value}」" if value else "清空角色标签"
        elif effective_field == "name":
            label = f"改名为「{value}」"
        else:
            flabel = _PERSON_FIELD_LABELS.get(effective_field, effective_field or "属性")
            label = f"{flabel}：{value if value not in (None, '') else '空'}"
        info.update(
            display_label=label,
            person_name=person_name,
            field_label=_PERSON_FIELD_LABELS.get(effective_field, effective_field),
        )
    return info


def _op_targets(op: dict[str, Any], conn=None) -> list[tuple[str, str, str, Any]]:
    """Expand an op into `(entity_type, entity_id, field, target_value)` atoms for 3-way conflict detection."""
    etype = str(op.get("entity_type") or "")
    eid = str(op.get("entity_id") or "")
    operation = str(op.get("operation") or "")
    payload = _loads(op.get("payload_json") if "payload_json" in op else op.get("payload"))

    if etype == "person":
        if operation == "person.update":
            atoms = []
            for k in ("name", "role_tag", "threshold_override"):
                if k in payload:
                    atoms.append(("person", eid, k, payload[k]))
            return atoms
        if operation == "person.set_cover":
            return [("person", eid, "manual_cover_face_id", _resolve_face_alias(conn, payload.get("face_id")))]
        if operation == "person.delete":
            return [("person", eid, "__delete__", True)]
        if operation == "person.merge":
            src = str(payload.get("source_person_id") or "")
            target = str(payload.get("target_person_id") or eid)
            return [("person", src, "__merge__", target), ("person", target, "__merge_target__", src)]
        if operation == "person.restore":
            restore_pid = str(payload.get("person_id") or eid)
            atoms = [("person", restore_pid, "__restore__", True)]
            unmerge_from = str(payload.get("unmerge_from") or "")
            if unmerge_from:
                atoms.append(("person", unmerge_from, "__unmerge__", restore_pid))
            return atoms

    def state(fid, action, value):
        return ("face", _resolve_face_alias(conn, fid), "face_state", (action, value))

    if operation == "face.assign":
        return [state(eid, "assign", payload.get("person_id") or payload.get("person_name"))]
    if operation == "face.restore":
        return [state(eid, "restore", payload)]
    if operation == "face.reject":
        return [state(eid, "reject", payload.get("person_id"))]
    if operation == "face.set_background":
        return [state(eid, "background", bool(payload.get("is_background")))]
    if operation == "face.batch_action":
        action = payload.get("action")
        return [
            state(
                item["face_id"],
                "assign" if action == "confirm" else action,
                True
                if action == "background"
                else ((item.get("rejected_person_id") or item.get("person_id")) if action == "reject" else item.get("person_id")),
            )
            for item in payload.get("items") or []
        ]
    if operation == "cluster.name":
        pid = payload.get("person_id") or payload.get("name")
        atoms = [state(fid, "assign", pid) for fid in payload.get("assigned_face_ids") or []]
        atoms.extend(state(fid, "reject", pid) for fid in payload.get("excluded_face_ids") or [])


        return atoms
    return []


def _conflict_summary(
    etype: str,
    eid: str,
    field: str,
    local_val: Any,
    remote_val: Any,
    *,
    person_name: str = "",
    local_label: str = "",
    remote_label: str = "",
) -> str:
    if etype == "person":
        pname = person_name or "该人物"
        flabel = _PERSON_FIELD_LABELS.get(field, field)
        l_txt = local_label or (str(local_val) if local_val not in (None, "") else "空")
        r_txt = remote_label or (str(remote_val) if remote_val not in (None, "") else "空")
        if field in ("__delete__", "__merge__", "__merge_target__", "__restore__", "__unmerge__"):
            return f"人物「{pname}」存在操作冲突：本机「{l_txt}」，NAS「{r_txt}」"
        return f"人物「{pname}」的{flabel}存在冲突：本机「{l_txt}」，NAS「{r_txt}」"
    if etype == "face":
        l_txt = local_label or str(local_val)
        r_txt = remote_label or str(remote_val)
        return f"同一张人脸的归属存在冲突：本机「{l_txt}」，NAS「{r_txt}」"
    return f"{etype}（{field}）存在并发冲突"


def _index_pending(conn, index, check_cancel):
    """Index just entity references on disk. Splitting may append new sync_ops rows."""
    index.execute("CREATE TABLE targets (kind TEXT, entity TEXT, seq INTEGER, op_id TEXT)")
    last = conn.execute("SELECT max(rowid) FROM sync_ops WHERE status='pending'").fetchone()[0]
    if last is None:
        return False
    cursor = conn.execute("""SELECT * FROM sync_ops WHERE rowid<=? AND status='pending'
                            ORDER BY rowid""", (last,))
    for op in _split_pending(conn, (dict(row) for row in cursor)):
        check_cancel()
        atoms = _op_targets(op, conn)
        keys = {(kind, eid) for kind, eid, _, _ in atoms}
        for kind, _, field, value in atoms:
            if kind == "face" and field == "face_state" and isinstance(value, tuple) and value[0] == "assign" and value[1]:
                target_pid = _resolve_merged_person(conn, str(value[1])) or str(value[1])
                keys.add(("person_assign_ref", target_pid))
        index.executemany("INSERT INTO targets VALUES (?,?,?,?)",
                          ((kind, eid, op["local_seq"], op["op_id"]) for kind, eid in keys))
    index.execute("CREATE INDEX by_entity ON targets(kind,entity,seq)")
    return True


def _local_matches(conn, index, kind, eid):
    for (op_id,) in index.execute("SELECT op_id FROM targets WHERE kind=? AND entity=? ORDER BY seq, rowid", (kind, eid)):
        row = conn.execute("SELECT * FROM sync_ops WHERE op_id=?", (op_id,)).fetchone()
        if not row:
            continue
        op = dict(row)
        for etype, entity, field, value in _op_targets(op, conn):
            if etype == kind and entity == eid:
                yield op, field, value


def _local_assign_refs(conn, index, pid):
    for (op_id,) in index.execute(
        "SELECT op_id FROM targets WHERE kind='person_assign_ref' AND entity=? ORDER BY seq, rowid", (pid,)
    ):
        row = conn.execute("SELECT * FROM sync_ops WHERE op_id=?", (op_id,)).fetchone()
        if not row:
            continue
        op = dict(row)
        for etype, entity, field, value in _op_targets(op, conn):
            if etype == "face" and field == "face_state" and isinstance(value, tuple) and value[0] == "assign":
                target_pid = _resolve_merged_person(conn, str(value[1])) or str(value[1]) if value[1] else ""
                if target_pid == pid:
                    yield op, entity, field, value


def _pending_face_ids_in(conn: sqlite3.Connection, *, exclude_op_ids: Iterable[str] = ()) -> set[str]:
    """Collect canonical face IDs targeted by currently pending local sync_ops."""
    excluded = set(exclude_op_ids)
    fids: set[str] = set()
    for row in conn.execute("SELECT * FROM sync_ops WHERE status='pending'"):
        if str(row["op_id"]) in excluded:
            continue
        op = dict(row)
        for kind, eid, _, _ in _op_targets(op, conn):
            if kind == "face" and eid:
                fids.add(eid)
    return fids


def _recreate_person_in(
    conn: sqlite3.Connection,
    pid: str,
    *,
    preferred_name: str = "",
    role_tag: str = "",
    created_at: str = "",
    drop_tombstone: bool = True,
    clash_temp_rename_id: str = "",
) -> None:
    if drop_tombstone:
        conn.execute("DELETE FROM tombstones WHERE entity_type='person' AND entity_id=?", (pid,))
    if conn.execute("SELECT 1 FROM persons WHERE id=?", (pid,)).fetchone():
        return
    base_name = (preferred_name or "").strip() or f"已恢复人物 ({pid[:6]})"
    clash = conn.execute("SELECT id FROM persons WHERE name=? AND id!=?", (base_name, pid)).fetchone()
    if clash and clash_temp_rename_id and str(clash[0]) == clash_temp_rename_id:
        tmp_name = _unique_person_name_in(
            conn, f"__merge_tmp_{clash_temp_rename_id}", clash_temp_rename_id, exclude_id=clash_temp_rename_id
        )
        conn.execute("UPDATE persons SET name=? WHERE id=?", (tmp_name, clash_temp_rename_id))
    name = _unique_person_name_in(conn, base_name, pid, exclude_id=pid)
    conn.execute(
        "INSERT OR IGNORE INTO persons(id, name, role_tag, created_at) VALUES (?,?,?,?)",
        (pid, name, (role_tag or "").strip(), created_at or now_iso()),
    )


def merge_and_apply_remote_ops(
    db: Database,
    remote_ops: Iterable[dict[str, Any]],
    *,
    commit_id: str,
    revision: int,
    discard: set | None = None,
    index_path=":memory:",
    check_cancel=lambda: None,
) -> dict[str, Any]:
    """
    Three-way merge remote operations against local pending `sync_ops` and apply non-conflicting
    changes directly to SQLite in a single atomic transaction.
    """
    applied_count = 0
    auto_merged_count = 0
    deduped_count = 0
    scope_changed = False
    new_conflicts: list[dict[str, Any]] = []
    affected_persons: set[str] = set()
    own_cleanup = discard is None
    if own_cleanup:
        discard = set()

    with db.transaction() as conn, closing(sqlite3.connect(index_path)) as index:
        def applied(op_id):
            return conn.execute("SELECT 1 FROM sync_applied WHERE op_id=?", (op_id,)).fetchone()

        has_pending = _index_pending(conn, index, check_cancel)

        def _has_pending_face_op(fid: str) -> bool:
            return bool(
                has_pending
                and index.execute("SELECT 1 FROM targets WHERE kind='face' AND entity=? LIMIT 1", (fid,)).fetchone()
            )

        conflicted_local_ids: set[str] = set()
        deduped_local_ids: set[str] = set()

        def _record_conflict(
            *,
            c_etype: str,
            c_eid: str,
            c_field: str,
            latest_lop: dict[str, Any],
            all_local_ids: list[str],
            rop_obj: dict[str, Any],
            rop_id_val: str,
            local_desc: dict[str, Any],
            remote_desc: dict[str, Any],
            summary: str,
            l_val: Any,
            r_val: Any,
        ) -> None:
            blocked.add(rop_id_val)
            conflicted_local_ids.update(all_local_ids)
            local_desc["related_local_op_ids"] = all_local_ids
            cid = uuid.uuid4().hex[:16]
            conn.execute(
                """INSERT INTO sync_conflicts
                   (id, entity_type, entity_id, field_name, local_op_id, remote_op_id,
                    base_json, local_json, remote_json, summary, status, resolution, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?, 'open', '', ?)""",
                (
                    cid,
                    c_etype,
                    c_eid,
                    c_field,
                    latest_lop["op_id"],
                    rop_id_val,
                    latest_lop.get("before_json") or "{}",
                    json.dumps(local_desc, ensure_ascii=False),
                    json.dumps(remote_desc, ensure_ascii=False),
                    summary,
                    now_iso(),
                ),
            )
            for lid in all_local_ids:
                conn.execute("UPDATE sync_ops SET status='conflict' WHERE op_id=?", (lid,))
            new_conflicts.append({
                "id": cid,
                "entity_type": c_etype,
                "entity_id": c_eid,
                "field_name": c_field,
                "summary": summary,
                "local_value": l_val,
                "remote_value": r_val,
            })

        blocked = {r[0] for r in conn.execute("SELECT remote_op_id FROM sync_conflicts WHERE status='open'")}
        for rop in (part for op in remote_ops if op.get("op_id") not in blocked and not applied(op.get("op_id"))
                    for part in _split(op)):
            check_cancel()
            rop_id = str(rop.get("op_id") or "")
            if not rop_id or rop_id in blocked or (rop.get("parent_op_id") and applied(rop_id)):
                continue
            # A workstation may know a NAS face by its own independent scan ID.
            for local_id, aliases in rop.get("face_aliases", {}).items():
                if conn.execute("SELECT 1 FROM faces WHERE id=?", (local_id,)).fetchone():
                    continue
                for alias in aliases:
                    canonical = _resolve_face_alias(conn, alias)
                    if conn.execute("SELECT 1 FROM faces WHERE id=?", (canonical,)).fetchone():
                        conn.execute("INSERT OR IGNORE INTO face_id_aliases VALUES (?,?,?)",
                                     (local_id, canonical, now_iso()))
                        break
            r_atoms = _op_targets(rop, conn)
            has_conflict = False
            matched = False
            for etype, eid, r_field, r_val in r_atoms:
                local_matches = list(_local_matches(conn, index, etype, eid)) if has_pending else []
                overlapping: list[tuple[dict[str, Any], str, Any]] = []
                disjoint_hits = 0
                for lop, l_field, l_val in local_matches:
                    matched = True
                    same_field = l_field == r_field
                    delete_vs_edit = "__delete__" in (l_field, r_field) or "__merge__" in (l_field, r_field)
                    if same_field or delete_vs_edit:
                        overlapping.append((lop, l_field, l_val))
                    else:
                        disjoint_hits += 1

                if overlapping:
                    latest_lop, latest_field, latest_val = overlapping[-1]
                    all_local_ids = list(dict.fromkeys(o["op_id"] for o, _, _ in overlapping))
                    same_field = latest_field == r_field
                    already_conflicted = any(lid in conflicted_local_ids for lid in all_local_ids)
                    if not already_conflicted and same_field and latest_val == r_val:
                        # Latest local state matches remote -> deduplicate all overlapping single-atom local ops
                        for o, _, _ in overlapping:
                            if len(_op_targets(o, conn)) == 1:
                                deduped_local_ids.add(o["op_id"])
                        deduped_count += 1
                        auto_merged_count += disjoint_hits
                        continue

                    has_conflict = True
                    extra_assign_ops = (
                        list(_local_assign_refs(conn, index, eid))
                        if (etype == "person" and r_field == "__delete__")
                        else []
                    )
                    if extra_assign_ops:
                        all_local_ids = list(
                            dict.fromkeys([*all_local_ids, *(o["op_id"] for o, _, _, _ in extra_assign_ops)])
                        )
                    local = _describe(conn, etype, eid, latest_lop, latest_val, field=latest_field)
                    remote = _describe(conn, etype, eid, rop, r_val, field=r_field)
                    if etype == "face":
                        summary = (f"照片 {local['photo_file_name']} 中的人脸存在冲突："
                                   f"本机「{local['display_label']}」，NAS「{remote['display_label']}」")
                    elif etype == "person":
                        summary = _conflict_summary(
                            etype,
                            eid,
                            r_field if same_field else "__delete__",
                            latest_val,
                            r_val,
                            person_name=str(local.get("person_name") or remote.get("person_name") or ""),
                            local_label=str(local.get("display_label") or ""),
                            remote_label=str(remote.get("display_label") or ""),
                        )
                        if extra_assign_ops:
                            summary = f"{summary}（含 {len(extra_assign_ops)} 条本机人脸归类）"
                    else:
                        summary = _conflict_summary(etype, eid, r_field if same_field else "__delete__", latest_val, r_val)
                    _record_conflict(
                        c_etype=etype,
                        c_eid=eid,
                        c_field=r_field,
                        latest_lop=latest_lop,
                        all_local_ids=all_local_ids,
                        rop_obj=rop,
                        rop_id_val=rop_id,
                        local_desc=local,
                        remote_desc=remote,
                        summary=summary,
                        l_val=latest_val,
                        r_val=r_val,
                    )
                    break

                auto_merged_count += disjoint_hits

                # Cross-entity conflict: local pending person.delete vs remote face.assign
                if (
                    has_pending
                    and etype == "face"
                    and r_field == "face_state"
                    and isinstance(r_val, tuple)
                    and r_val[0] == "assign"
                    and r_val[1]
                ):
                    target_pid = _resolve_merged_person(conn, str(r_val[1])) or str(r_val[1])
                    del_ops = [
                        (lop, l_field, l_val)
                        for lop, l_field, l_val in _local_matches(conn, index, "person", target_pid)
                        if l_field == "__delete__"
                    ]
                    if del_ops:
                        matched = True
                        has_conflict = True
                        latest_lop, latest_field, latest_val = del_ops[-1]
                        all_local_ids = list(dict.fromkeys(o["op_id"] for o, _, _ in del_ops))
                        local = _describe(conn, "person", target_pid, latest_lop, latest_val, field="__delete__")
                        remote = _describe(conn, "face", eid, rop, r_val, field=r_field)
                        summary = (
                            f"人物「{local.get('person_name') or '该人物'}」存在操作冲突："
                            f"本机「{local['display_label']}」，NAS「照片 {remote['photo_file_name']} {remote['display_label']}」"
                        )
                        _record_conflict(
                            c_etype="person",
                            c_eid=target_pid,
                            c_field="__delete__",
                            latest_lop=latest_lop,
                            all_local_ids=all_local_ids,
                            rop_obj=rop,
                            rop_id_val=rop_id,
                            local_desc=local,
                            remote_desc=remote,
                            summary=summary,
                            l_val=latest_val,
                            r_val=r_val,
                        )
                        break

                # Cross-entity conflict: remote person.delete vs local pending face.assign
                if has_pending and etype == "person" and r_field == "__delete__":
                    assign_ops = list(_local_assign_refs(conn, index, eid))
                    if assign_ops:
                        matched = True
                        has_conflict = True
                        latest_lop, l_fid, l_field, l_val = assign_ops[-1]
                        all_local_ids = list(dict.fromkeys(o["op_id"] for o, _, _, _ in assign_ops))
                        local = _describe(conn, "face", l_fid, latest_lop, l_val, field=l_field)
                        remote = _describe(conn, "person", eid, rop, r_val, field="__delete__")
                        summary = (
                            f"人物「{remote.get('person_name') or '该人物'}」存在操作冲突："
                            f"本机「照片 {local['photo_file_name']} {local['display_label']}」，NAS「{remote['display_label']}」"
                        )
                        _record_conflict(
                            c_etype="person",
                            c_eid=eid,
                            c_field="__delete__",
                            latest_lop=latest_lop,
                            all_local_ids=all_local_ids,
                            rop_obj=rop,
                            rop_id_val=rop_id,
                            local_desc=local,
                            remote_desc=remote,
                            summary=summary,
                            l_val=l_val,
                            r_val=r_val,
                        )
                        break

            if not has_conflict:
                if rop.get("entity_type") == "folder" and rop.get("operation") == "folder.scope":
                    scope_changed = True
                _apply_single_op_in(
                    conn,
                    db,
                    rop,
                    affected_persons=affected_persons,
                    discard=discard,
                    has_pending_face_op=_has_pending_face_op if has_pending else None,
                )
                conn.execute(
                    "INSERT OR IGNORE INTO sync_applied(op_id, commit_id, revision, applied_at) VALUES (?,?,?,?)",
                    (rop_id, rop.get("commit_id", commit_id), rop.get("revision", revision), now_iso()),
                )
                applied_count += 1
                if not matched and has_pending:
                    auto_merged_count += 1

        # A concurrent local selection must retain exclusions just received from NAS.
        if has_pending:
            scope = conn.execute("SELECT value FROM nas_state WHERE key='source_scope'").fetchone()
            if scope:
                for op in conn.execute("""SELECT op_id,payload_json FROM sync_ops
                                          WHERE status='pending' AND operation='folder.scope'"""):
                    old_p = _loads(op["payload_json"])
                    if not old_p.get("removed"):
                        merged_p = _loads(scope[0])
                        if old_p.get("restored"):
                            merged_p["restored"] = old_p["restored"]
                        conn.execute(
                            "UPDATE sync_ops SET payload_json=? WHERE op_id=?",
                            (json.dumps(merged_p, ensure_ascii=False), op["op_id"]),
                        )

        for lid in deduped_local_ids:
            conn.execute("UPDATE sync_ops SET status='committed' WHERE op_id=? AND status='pending'", (lid,))

        # Re-apply non-conflicting local pending ops if any remote op touched another field on same entity
        for pid in affected_persons:
            check_cancel()
            db.refresh_person_cover_in(conn, pid)

    if own_cleanup:
        cleanup_cache(db, discard)
    return {
        "applied_remote_ops": applied_count,
        "auto_merged": auto_merged_count,
        "deduped": deduped_count,
        "conflicts": new_conflicts,
        "scope_changed": scope_changed,
    }


def list_conflicts(db: Database, *, only_open: bool = True) -> list[dict[str, Any]]:
    where = "WHERE status='open'" if only_open else ""
    rows = db.fetchall(f"SELECT * FROM sync_conflicts {where} ORDER BY created_at DESC")
    out = []
    for r in rows:
        item = dict(r)
        item["base"] = _loads(r.get("base_json"))
        item["local"] = _loads(r.get("local_json"))
        item["remote"] = _loads(r.get("remote_json"))
        out.append(item)
    return out


def _resolve_conflict_row_in(
    conn: sqlite3.Connection,
    db: Database,
    row: sqlite3.Row,
    choice: str,
    affected: set[str],
) -> None:
    conflict_id = str(row["id"])
    base_info = _loads(row["base_json"])
    local_info = _loads(row["local_json"])
    remote_info = _loads(row["remote_json"])
    local_op_id = str(row["local_op_id"])
    remote_op = remote_info.get("op") if isinstance(remote_info, dict) else None
    local_op = local_info.get("op") if isinstance(local_info, dict) else None
    extra_ids = (local_info.get("related_local_op_ids") or []) if isinstance(local_info, dict) else []
    related_ids = list(dict.fromkeys([local_op_id, *extra_ids]))

    if choice == "keep_remote":
        if local_op and isinstance(local_op, dict):
            l_operation = str(local_op.get("operation") or "")
            l_payload = _loads(local_op.get("payload_json") if "payload_json" in local_op else local_op.get("payload"))
            r_payload = _loads(remote_op.get("payload_json") if "payload_json" in remote_op else remote_op.get("payload")) if isinstance(remote_op, dict) else {}
            if l_operation == "person.delete":
                del_pid = str(local_op.get("entity_id") or l_payload.get("person_id") or "")
                if del_pid:
                    r_operation = str((remote_op or {}).get("operation") or "")
                    r_tgt = str(r_payload.get("target_person_id") or (remote_op or {}).get("entity_id") or "")
                    use_r_target_name = r_operation == "person.merge" and r_tgt == del_pid
                    preferred_name = (
                        str(r_payload.get("person_name") or "")
                        or str(r_payload.get("name") or "")
                        or (str(r_payload.get("target_name") or "") if use_r_target_name else "")
                        or str(base_info.get("name") or "")
                        or str(local_info.get("person_name") or "")
                    )
                    _recreate_person_in(
                        conn,
                        del_pid,
                        preferred_name=preferred_name,
                        role_tag=str(
                            r_payload.get("role_tag")
                            or (r_payload.get("target_role_tag") if use_r_target_name else "")
                            or base_info.get("role_tag")
                            or ""
                        ),
                        created_at=str((remote_op or {}).get("created_at") or now_iso()),
                    )
                    if base_info.get("threshold_override") is not None:
                        conn.execute(
                            "UPDATE persons SET threshold_override=? WHERE id=? AND threshold_override IS NULL",
                            (base_info["threshold_override"], del_pid),
                        )
                    if base_info.get("manual_cover_face_id"):
                        mcov = _resolve_face_alias(conn, str(base_info["manual_cover_face_id"]))
                        conn.execute(
                            "UPDATE persons SET manual_cover_face_id=? WHERE id=? AND manual_cover_face_id IS NULL",
                            (mcov, del_pid),
                        )
                    for restored_fid in base_info.get("face_ids") or []:
                        rfid = _resolve_face_alias(conn, str(restored_fid))
                        conn.execute(
                            """UPDATE faces
                               SET person_id=?, suggested_person_id=NULL, cluster_id=NULL,
                                   assignment_source='manual', confidence=1.0, hidden_at=''
                               WHERE id=? AND person_id IS NULL AND is_background=0""",
                            (del_pid, rfid),
                        )
                        if conn.execute("SELECT 1 FROM faces WHERE id=? AND person_id=?", (rfid, del_pid)).fetchone():
                            db.add_feedback_in(conn, rfid, del_pid, "confirmed")
                    affected.add(del_pid)
            elif l_operation == "person.merge":
                l_src = str(l_payload.get("source_person_id") or "")
                l_tgt = str(l_payload.get("target_person_id") or local_op.get("entity_id") or "")
                if l_src and l_tgt:
                    conn.execute(
                        "DELETE FROM person_merges WHERE source_person_id=? AND target_person_id=?",
                        (l_src, l_tgt),
                    )
                    r_operation = str((remote_op or {}).get("operation") or "")
                    r_src = str(r_payload.get("source_person_id") or "")
                    r_tgt = str(r_payload.get("target_person_id") or (remote_op or {}).get("entity_id") or "")
                    is_cross_merge = r_operation == "person.merge" and r_src == l_tgt and r_tgt == l_src
                    remote_targets_l_src = str((remote_op or {}).get("entity_id") or "") == l_src
                    preferred_name = (
                        (str(r_payload.get("target_name") or "") if is_cross_merge else "")
                        or (str(r_payload.get("name") or "") if remote_targets_l_src else "")
                        or (str(r_payload.get("person_name") or "") if remote_targets_l_src else "")
                        or str(base_info.get("name") or "")
                        or str(local_info.get("person_name") or "")
                    )
                    role_tag = str(
                        (r_payload.get("target_role_tag") if is_cross_merge else "")
                        or (r_payload.get("role_tag") if remote_targets_l_src else "")
                        or base_info.get("role_tag")
                        or ""
                    )
                    _recreate_person_in(
                        conn,
                        l_src,
                        preferred_name=preferred_name,
                        role_tag=role_tag,
                        created_at=str((remote_op or {}).get("created_at") or now_iso()),
                        clash_temp_rename_id=l_tgt if is_cross_merge else "",
                    )
                    if base_info.get("threshold_override") is not None:
                        conn.execute(
                            "UPDATE persons SET threshold_override=? WHERE id=? AND threshold_override IS NULL",
                            (base_info["threshold_override"], l_src),
                        )
                    if base_info.get("manual_cover_face_id"):
                        mcov = _resolve_face_alias(conn, str(base_info["manual_cover_face_id"]))
                        conn.execute(
                            "UPDATE persons SET manual_cover_face_id=? WHERE id=? AND manual_cover_face_id IS NULL",
                            (mcov, l_src),
                        )
                    if not is_cross_merge:
                        for restored_fid in base_info.get("face_ids") or []:
                            rfid = _resolve_face_alias(conn, str(restored_fid))
                            conn.execute(
                                """UPDATE faces
                                   SET person_id=?, suggested_person_id=NULL, cluster_id=NULL,
                                       assignment_source='manual', confidence=1.0, hidden_at=''
                                   WHERE id=? AND (person_id=? OR person_id IS NULL) AND is_background=0""",
                                (l_src, rfid, l_tgt),
                            )
                            if conn.execute("SELECT 1 FROM faces WHERE id=? AND person_id=?", (rfid, l_src)).fetchone():
                                conn.execute(
                                    "DELETE FROM face_feedback WHERE face_id=? AND person_id=? AND feedback_type='confirmed'",
                                    (rfid, l_tgt),
                                )
                                db.add_feedback_in(conn, rfid, l_src, "confirmed")
                    affected.add(l_src)
                    affected.add(l_tgt)
        if remote_op:
            pending_fids = _pending_face_ids_in(conn, exclude_op_ids=related_ids)
            _apply_single_op_in(
                conn,
                db,
                remote_op,
                affected_persons=affected,
                has_pending_face_op=pending_fids.__contains__ if pending_fids else None,
            )
            rop_id = str(remote_op.get("op_id") or row["remote_op_id"])
            if rop_id:
                conn.execute(
                    "INSERT OR IGNORE INTO sync_applied(op_id, commit_id, revision, applied_at) VALUES (?,?,?,?)",
                    (rop_id, str(remote_op.get("commit_id") or "resolved"), int(remote_op.get("revision") or 0), now_iso()),
                )
        for lid in related_ids:
            conn.execute("UPDATE sync_ops SET status='dropped' WHERE op_id=?", (lid,))
    else:
        # Keep local: drop only earlier ops superseded on the same (entity_type, entity_id, field);
        # preserve & re-mark pending every distinct entity/field op (e.g. multiple face.assign ops vs remote person.delete).
        loaded_ops: list[tuple[str, dict[str, Any], set[tuple[str, str, str]]]] = []
        for lid in related_ids:
            op_row = conn.execute("SELECT * FROM sync_ops WHERE op_id=?", (lid,)).fetchone()
            if not op_row:
                continue
            op_dict = dict(op_row)
            atoms = {(et, eid, fld) for et, eid, fld, _ in _op_targets(op_dict, conn)}
            loaded_ops.append((lid, op_dict, atoms))
        loaded_ops.sort(key=lambda item: (int(item[1].get("local_seq") or 0), item[0] == local_op_id))

        local_op_obj = next((d for lid, d, _ in loaded_ops if lid == local_op_id), local_op)
        destructive_person_ids: set[str] = set()
        if isinstance(local_op_obj, dict) and str(local_op_obj.get("operation") or "") in ("person.delete", "person.merge"):
            for et, eid, fld, _ in _op_targets(local_op_obj, conn):
                if et == "person" and fld in ("__delete__", "__merge__"):
                    destructive_person_ids.add(eid)

        latest_for_atom: dict[tuple[str, str, str], str] = {}
        for lid, _, atoms in loaded_ops:
            for atom in atoms:
                latest_for_atom[atom] = lid

        kept_ops: list[tuple[str, dict[str, Any]]] = []
        dropped_ids: list[str] = []
        for lid, op_dict, atoms in loaded_ops:
            if lid == local_op_id:
                kept_ops.append((lid, op_dict))
                continue
            if atoms and destructive_person_ids and all(
                et == "person" and eid in destructive_person_ids for et, eid, _ in atoms
            ):
                dropped_ids.append(lid)
                continue
            if atoms and all(latest_for_atom.get(atom) != lid for atom in atoms):
                dropped_ids.append(lid)
                continue
            kept_ops.append((lid, op_dict))

        if kept_ops:
            for lid, op_dict in kept_ops:
                _apply_single_op_in(conn, db, op_dict, affected_persons=affected)
                if lid == local_op_id:
                    conn.execute("UPDATE sync_ops SET status='pending' WHERE op_id=?", (lid,))
                else:
                    conn.execute("UPDATE sync_ops SET status='pending' WHERE op_id=? AND status='conflict'", (lid,))
        else:
            if local_op:
                _apply_single_op_in(conn, db, local_op, affected_persons=affected)
            conn.execute("UPDATE sync_ops SET status='pending' WHERE op_id=?", (local_op_id,))
        for lid in dropped_ids:
            conn.execute("UPDATE sync_ops SET status='dropped' WHERE op_id=? AND status='conflict'", (lid,))

        # When keeping local changes against a remote person.delete or person.merge, emit a
        # person.restore op ordered strictly BEFORE all re-queued pending ops so peers clear
        # tombstones/person_merges and recreate the person + faces before replaying local ops!
        r_operation = str((remote_op or {}).get("operation") or "") if isinstance(remote_op, dict) else ""
        r_payload = (
            _loads(remote_op.get("payload_json") if "payload_json" in remote_op else remote_op.get("payload"))
            if isinstance(remote_op, dict)
            else {}
        )
        restore_pid = ""
        unmerge_from = ""
        if r_operation == "person.delete":
            restore_pid = str(r_payload.get("person_id") or (remote_op or {}).get("entity_id") or "").strip()
        elif r_operation == "person.merge":
            restore_pid = str(r_payload.get("source_person_id") or "").strip()
            unmerge_from = str(r_payload.get("target_person_id") or (remote_op or {}).get("entity_id") or "").strip()
        if restore_pid:
            live_person = conn.execute("SELECT * FROM persons WHERE id=?", (restore_pid,)).fetchone()
            restore_payload: dict[str, Any] | None = None
            if live_person:
                live_face_ids = [
                    str(r[0])
                    for r in conn.execute(
                        "SELECT id FROM faces WHERE person_id=? AND is_background=0 ORDER BY id",
                        (restore_pid,),
                    )
                ]
                restore_payload = {
                    "person_id": restore_pid,
                    "name": live_person["name"],
                    "role_tag": live_person["role_tag"] or "",
                    "threshold_override": live_person["threshold_override"],
                    "cover_face_id": live_person["cover_face_id"],
                    "manual_cover_face_id": live_person["manual_cover_face_id"],
                    "face_ids": live_face_ids,
                    "unmerge_from": unmerge_from,
                }
            elif restore_pid in destructive_person_ids or base_info or unmerge_from:
                # Local op itself deleted/merged `restore_pid`; synthesize `person.restore` from its
                # captured `before` snapshot so peers unmerge/clear tombstones & restore `restore_pid`'s
                # faces BEFORE replaying the local `person.delete` / `person.merge` cleanly.
                local_op_before = (
                    _loads(
                        local_op_obj.get("before_json")
                        if "before_json" in local_op_obj
                        else local_op_obj.get("before")
                    )
                    if isinstance(local_op_obj, dict)
                    else {}
                )
                snap = {**local_op_before, **base_info}
                snap_face_ids = [str(fid) for fid in (snap.get("face_ids") or []) if fid]
                restore_payload = {
                    "person_id": restore_pid,
                    "name": str(snap.get("name") or local_info.get("person_name") or f"已恢复人物 ({restore_pid[:6]})"),
                    "role_tag": str(snap.get("role_tag") or ""),
                    "threshold_override": snap.get("threshold_override"),
                    "cover_face_id": snap.get("cover_face_id"),
                    "manual_cover_face_id": snap.get("manual_cover_face_id"),
                    "face_ids": snap_face_ids,
                    "unmerge_from": unmerge_from,
                }
            if restore_payload is not None:
                restore_json = json.dumps(restore_payload, ensure_ascii=False, separators=(",", ":"))
                existing_restore = conn.execute(
                    "SELECT op_id, local_seq FROM sync_ops WHERE status='pending' AND operation='person.restore' AND entity_id=? LIMIT 1",
                    (restore_pid,),
                ).fetchone()
                if existing_restore:
                    er_id = str(existing_restore["op_id"])
                    er_seq = int(existing_restore["local_seq"])
                    min_other_row = conn.execute(
                        "SELECT MIN(local_seq) FROM sync_ops WHERE status IN ('pending', 'conflict') AND op_id!=?",
                        (er_id,),
                    ).fetchone()
                    if min_other_row and min_other_row[0] is not None and er_seq >= int(min_other_row[0]):
                        target_seq = max(1, int(min_other_row[0]))
                        conn.execute(
                            "UPDATE sync_ops SET local_seq = local_seq + 1 WHERE status IN ('pending', 'conflict') AND op_id!=? AND local_seq >= ?",
                            (er_id, target_seq),
                        )
                        conn.execute(
                            "UPDATE sync_ops SET local_seq=?, payload_json=?, created_at=? WHERE op_id=?",
                            (target_seq, restore_json, now_iso(), er_id),
                        )
                    else:
                        conn.execute(
                            "UPDATE sync_ops SET payload_json=?, created_at=? WHERE op_id=?",
                            (restore_json, now_iso(), er_id),
                        )
                else:
                    min_seq_row = conn.execute(
                        "SELECT MIN(local_seq) FROM sync_ops WHERE status IN ('pending', 'conflict')"
                    ).fetchone()
                    if min_seq_row and min_seq_row[0] is not None:
                        restore_seq = max(1, int(min_seq_row[0]))
                        conn.execute(
                            "UPDATE sync_ops SET local_seq = local_seq + 1 WHERE status IN ('pending', 'conflict') AND local_seq >= ?",
                            (restore_seq,),
                        )
                    else:
                        max_seq_row = conn.execute("SELECT COALESCE(MAX(local_seq), 0) + 1 FROM sync_ops").fetchone()
                        restore_seq = int(max_seq_row[0]) if max_seq_row else 1
                    device_id = str(
                        (local_op_obj.get("device_id") if isinstance(local_op_obj, dict) else "")
                        or (local_op.get("device_id") if isinstance(local_op, dict) else "")
                        or "local"
                    )
                    conn.execute(
                        """INSERT INTO sync_ops
                           (op_id, device_id, local_seq, base_revision, entity_type, entity_id,
                            operation, before_json, payload_json, created_at, status)
                           VALUES (?,?,?,?,?,?,?,?,?,?, 'pending')""",
                        (
                            uuid.uuid4().hex,
                            device_id,
                            restore_seq,
                            db.sync_base_revision_in(conn),
                            "person",
                            restore_pid,
                            "person.restore",
                            "{}",
                            restore_json,
                            now_iso(),
                        ),
                    )
        rop_id = str((remote_op or {}).get("op_id") or row["remote_op_id"])
        if rop_id:
            conn.execute(
                "INSERT OR IGNORE INTO sync_applied(op_id, commit_id, revision, applied_at) VALUES (?,?,?,?)",
                (rop_id, "superseded", 0, now_iso()),
            )

    conn.execute(
        "UPDATE sync_conflicts SET status='resolved', resolution=? WHERE id=?",
        (choice, conflict_id),
    )


def resolve_conflict(db: Database, conflict_id: str, choice: str) -> dict[str, Any]:
    """Resolve an open conflict with `keep_local` or `keep_remote` atomically."""
    if choice not in ("keep_local", "keep_remote"):
        raise ValueError("冲突解决方案必须为 keep_local 或 keep_remote")
    affected: set[str] = set()
    with db.transaction() as conn:
        row = conn.execute("SELECT * FROM sync_conflicts WHERE id=?", (conflict_id,)).fetchone()
        if not row:
            raise KeyError("冲突记录不存在")
        if row["status"] != "open":
            return {"id": conflict_id, "status": "resolved", "resolution": row["resolution"]}
        _resolve_conflict_row_in(conn, db, row, choice, affected)
        for pid in affected:
            db.refresh_person_cover_in(conn, pid)
    return {"id": conflict_id, "status": "resolved", "resolution": choice}


def resolve_all_conflicts(db: Database, choice: str) -> dict[str, Any]:
    """Resolve all open conflicts atomically in creation order."""
    if choice not in ("keep_local", "keep_remote"):
        raise ValueError("冲突解决方案必须为 keep_local 或 keep_remote")
    affected: set[str] = set()
    resolved_ids: list[str] = []
    with db.transaction() as conn:
        rows = conn.execute(
            "SELECT * FROM sync_conflicts WHERE status='open' ORDER BY rowid ASC"
        ).fetchall()
        for row in rows:
            _resolve_conflict_row_in(conn, db, row, choice, affected)
            resolved_ids.append(str(row["id"]))
        for pid in affected:
            db.refresh_person_cover_in(conn, pid)
    return {"resolved": len(resolved_ids), "ids": resolved_ids, "resolution": choice, "choice": choice}
