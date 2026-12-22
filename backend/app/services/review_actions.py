"""Short-lived, library-local undo for individual & batch face edits and v3 restore replay."""
from __future__ import annotations

import json
import sqlite3
import time
import uuid
from typing import Any


class StaleReview(ValueError):
    pass


def review_row(conn: sqlite3.Connection, fid: str) -> dict[str, Any] | None:
    row = conn.execute(
        """SELECT f.photo_id, f.person_id, f.suggested_person_id, f.is_background,
                  f.hidden_at, f.cluster_id, f.assignment_source, f.confidence,
                  pe.manual_cover_face_id IS f.id AS pinned
           FROM faces f JOIN photos p ON p.id=f.photo_id AND p.archived=0
           LEFT JOIN persons pe ON pe.id=f.person_id WHERE f.id=?""", (fid,),
    ).fetchone()
    return dict(row) if row else None


def snapshot(conn: sqlite3.Connection, fid: str, row=None) -> dict[str, Any]:
    face = row or review_row(conn, fid)
    if not face:
        raise StaleReview("人脸已移出图库，请刷新后重试")
    feedback = [dict(r) for r in conn.execute(
        "SELECT id,person_id,feedback_type,created_at FROM face_feedback WHERE face_id=? ORDER BY id",
        (fid,),
    )]
    return {"face": face, "feedback": feedback}


def _payload_references_person(obj: Any, person_id: str) -> bool:
    if isinstance(obj, str):
        return obj == person_id
    if isinstance(obj, dict):
        return any(_payload_references_person(v, person_id) for v in obj.values())
    if isinstance(obj, list):
        return any(_payload_references_person(v, person_id) for v in obj)
    return False


def _cleanup_ghost_person_in(conn: sqlite3.Connection, person_id: str) -> None:
    """Remove a never-synced brand-new person row left completely empty after an undo."""
    if not person_id:
        return
    if conn.execute(
        "SELECT 1 FROM faces WHERE person_id=? OR suggested_person_id=? LIMIT 1",
        (person_id, person_id),
    ).fetchone():
        return
    if conn.execute(
        "SELECT 1 FROM face_feedback WHERE person_id=? LIMIT 1",
        (person_id,),
    ).fetchone():
        return
    if conn.execute(
        "SELECT 1 FROM person_merges WHERE source_person_id=? OR target_person_id=? LIMIT 1",
        (person_id, person_id),
    ).fetchone():
        return
    esc_pid = person_id.replace("!", "!!").replace("%", "!%").replace("_", "!_")
    like_pat = f"%{esc_pid}%"
    for row in conn.execute(
        """SELECT entity_id, payload_json FROM sync_ops
           WHERE status IN ('pending', 'conflict')
             AND (entity_id=? OR payload_json LIKE ? ESCAPE '!')""",
        (person_id, like_pat),
    ):
        if str(row["entity_id"] or "") == person_id:
            return
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except (TypeError, ValueError):
            return
        if _payload_references_person(payload, person_id):
            return
    conn.execute("DELETE FROM persons WHERE id=?", (person_id,))


def _extract_op_face_ids(row: sqlite3.Row) -> list[str]:
    op = str(row["operation"] or "")
    try:
        payload = json.loads(row["payload_json"] or "{}")
    except (TypeError, ValueError):
        payload = {}
    if op == "cluster.name":
        return [
            *(str(x) for x in (payload.get("assigned_face_ids") or []) if x),
            *(str(x) for x in (payload.get("excluded_face_ids") or []) if x),
        ]
    if op == "face.batch_action":
        return [
            str(it["face_id"])
            for it in (payload.get("items") or [])
            if isinstance(it, dict) and it.get("face_id")
        ]
    if str(row["entity_type"] or "") == "face" and row["entity_id"]:
        return [str(row["entity_id"])]
    return []


def _init_undo(conn: sqlite3.Connection) -> None:
    # TEMP tables belong to this writer connection only. Switch library / quit -> all tokens expire.
    conn.execute("""CREATE TEMP TABLE IF NOT EXISTS review_undo (
        face_id TEXT PRIMARY KEY, token TEXT UNIQUE NOT NULL, op_id TEXT NOT NULL,
        before_state TEXT NOT NULL, after_state TEXT NOT NULL, expires REAL NOT NULL,
        created_person_id TEXT NOT NULL DEFAULT ''
    )""")


def save_undo(
    conn: sqlite3.Connection,
    fid: str,
    op_id: str,
    before: dict[str, Any],
    *,
    created_person_id: str = "",
) -> str:
    _init_undo(conn)
    now = time.monotonic()
    token = uuid.uuid4().hex
    conn.execute("DELETE FROM temp.review_undo WHERE expires<=?", (now,))
    conn.execute(
        """INSERT OR REPLACE INTO temp.review_undo
           (face_id, token, op_id, before_state, after_state, expires, created_person_id)
           VALUES (?,?,?,?,?,?,?)""",
        (fid, token, op_id, json.dumps(before), json.dumps(snapshot(conn, fid)), now + 300, created_person_id or ""),
    )
    conn.execute("""DELETE FROM temp.review_undo WHERE rowid IN
                    (SELECT rowid FROM temp.review_undo ORDER BY rowid DESC LIMIT -1 OFFSET 128)""")
    return token


def invalidate_undo_in(conn: sqlite3.Connection, fid: str) -> None:
    """Even an identical later decision supersedes this face's undo token."""
    if conn.execute("SELECT 1 FROM sqlite_temp_master WHERE type='table' AND name='review_undo'").fetchone():
        conn.execute("DELETE FROM temp.review_undo WHERE face_id=?", (fid,))


def restore_in(conn: sqlite3.Connection, fid: str, payload: dict[str, Any],
               affected: set[str], *, resolve=None) -> None:
    """Restore only this face and the specific feedback pairs changed by the original edit."""
    current = conn.execute("SELECT person_id,photo_id FROM faces WHERE id=?", (fid,)).fetchone()
    face = dict(payload["face"])
    if not current or current["photo_id"] != face["photo_id"]:
        return

    def person(value):
        if not value:
            return None
        target = resolve(conn, value) if resolve else value
        if conn.execute("SELECT 1 FROM persons WHERE id=?", (target,)).fetchone():
            return target
        if resolve:
            return None  # A remote deletion takes precedence over a historical identity.
        raise StaleReview("原人物已删除或合并，无法恢复之前的标注")

    pid, suggested = person(face["person_id"]), person(face["suggested_person_id"])
    if (face["person_id"] and not pid) or (face["suggested_person_id"] and not suggested):
        face.update(assignment_source="unassigned", confidence=0, cluster_id=None)
    cluster_id = None if resolve is not None else face.get("cluster_id")
    changed = {person(value) for value in payload["changed_people"]} - {None}
    if current[0]:
        affected.add(current[0])
    hidden_at = (face.get("hidden_at") or "") if face["is_background"] else ""
    conn.execute("""UPDATE faces SET person_id=?,suggested_person_id=?,is_background=?,
                    hidden_at=?,cluster_id=?,assignment_source=?,confidence=? WHERE id=?""",
                 (pid, suggested, face["is_background"], hidden_at, cluster_id,
                  face["assignment_source"], face["confidence"], fid))
    conn.executemany("DELETE FROM face_feedback WHERE face_id=? AND person_id=?",
                     ((fid, person_id) for person_id in changed))
    restored = set()
    for item in payload["feedback"]:
        target = person(item["person_id"])
        if target in changed and target not in restored:
            if target == pid and face["assignment_source"] == "manual" and item["feedback_type"] != "confirmed":
                continue
            restored.add(target)
            conn.execute("""INSERT INTO face_feedback(id,face_id,person_id,feedback_type,created_at)
                            VALUES (?,?,?,?,?)""",
                         (item["id"], fid, target, item["feedback_type"], item["created_at"]))
    if pid:
        affected.add(pid)
        if face["pinned"]:
            # Do not overwrite a different cover pinned later by a user.
            conn.execute("""UPDATE persons SET manual_cover_face_id=?
                            WHERE id=? AND manual_cover_face_id IS NULL""", (fid, pid))


def undo_in(conn: sqlite3.Connection, db, fid: str, token: str, device_id: str) -> None:
    _init_undo(conn)
    record = conn.execute(
        """SELECT u.*,o.status FROM temp.review_undo u JOIN sync_ops o ON o.op_id=u.op_id
           WHERE u.face_id=? AND u.token=? AND u.expires>?""",
        (fid, token, time.monotonic()),
    ).fetchone()
    if not record or record["status"] not in ("pending", "committed"):
        raise StaleReview("该操作已失效或涉及同步冲突，请刷新后核对")
    before = json.loads(record["before_state"])
    after = json.loads(record["after_state"])
    live = snapshot(conn, fid)
    a, b = after["face"], live["face"]
    # Learning can regroup a rejected face while the user is reaching for Undo.
    # Never undo across a newer manual decision, new feedback, or a changed photo.
    automated = (a["assignment_source"] == "unassigned" and b["assignment_source"] != "manual"
                 and a["is_background"] == b["is_background"] and a["photo_id"] == b["photo_id"])
    if live["feedback"] != after["feedback"] or (a != b and not automated):
        raise StaleReview("这张人脸已有新的标注，未撤销后续修改")
    previous = {r["id"]: r["person_id"] for r in before["feedback"]}
    submitted = {r["id"]: r["person_id"] for r in after["feedback"]}
    changed = ({previous[i] for i in previous.keys() - submitted.keys()} |
               {submitted[i] for i in submitted.keys() - previous.keys()})
    payload = {
        "face": before["face"],
        "changed_people": sorted(changed),
        "feedback": [row for row in before["feedback"] if row["person_id"] in changed],
    }
    affected: set[str] = set()
    restore_in(conn, fid, payload, affected)
    for person_id in affected:
        db.refresh_person_cover_in(conn, person_id)
    if record["status"] == "pending":
        # No peer has seen this edit. Avoid sending two contradictory changes.
        conn.execute("UPDATE sync_ops SET status='dropped' WHERE op_id=?", (record["op_id"],))
        _cleanup_ghost_person_in(conn, str(record["created_person_id"] or ""))
    else:
        db.record_op_in(conn, device_id=device_id, entity_type="face", entity_id=fid,
                        operation="face.restore", payload=payload)
    conn.execute("DELETE FROM temp.review_undo WHERE face_id=?", (fid,))


def _init_batch_undo(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TEMP TABLE IF NOT EXISTS review_batch_undo (
        token TEXT PRIMARY KEY,
        op_ids_json TEXT NOT NULL DEFAULT '[]',
        face_op_map_json TEXT NOT NULL DEFAULT '{}',
        snapshots_json TEXT NOT NULL,
        expires REAL NOT NULL,
        created_person_id TEXT NOT NULL DEFAULT ''
    )""")


def save_batch_undo(
    conn: sqlite3.Connection,
    face_ids: list[str],
    before_map: dict[str, dict[str, Any]],
    op_id: str = "",
    op_ids: list[str] | None = None,
    face_op_map: dict[str, str] | None = None,
    created_person_id: str = "",
) -> str:
    """Save a 5-minute transactional undo snapshot for a multi-face batch/cluster operation."""
    _init_batch_undo(conn)
    now = time.monotonic()
    token = uuid.uuid4().hex
    conn.execute("DELETE FROM temp.review_batch_undo WHERE expires<=?", (now,))
    items = []
    for fid in face_ids:
        before = before_map.get(fid)
        if not before:
            continue
        after = snapshot(conn, fid)
        items.append({"face_id": fid, "before": before, "after": after})
    if not items:
        return ""
    all_ops = list(dict.fromkeys([*(op_ids or []), *([op_id] if op_id else [])]))
    resolved_face_ops: dict[str, str] = {}
    if face_op_map:
        for entry in items:
            fid = str(entry["face_id"])
            oid = str(face_op_map.get(fid) or "")
            if oid:
                resolved_face_ops[fid] = oid
                if oid not in all_ops:
                    all_ops.append(oid)
    elif op_ids and len(op_ids) == len(items):
        for entry, oid in zip(items, op_ids):
            if oid:
                resolved_face_ops[str(entry["face_id"])] = str(oid)
    elif len(all_ops) == 1:
        only_op = all_ops[0]
        for entry in items:
            resolved_face_ops[str(entry["face_id"])] = only_op
    conn.execute(
        """INSERT OR REPLACE INTO temp.review_batch_undo
           (token, op_ids_json, face_op_map_json, snapshots_json, expires, created_person_id)
           VALUES (?,?,?,?,?,?)""",
        (
            token,
            json.dumps(all_ops),
            json.dumps(resolved_face_ops),
            json.dumps(items),
            now + 300,
            created_person_id or "",
        ),
    )
    conn.execute("""DELETE FROM temp.review_batch_undo WHERE rowid IN
                    (SELECT rowid FROM temp.review_batch_undo ORDER BY rowid DESC LIMIT -1 OFFSET 32)""")
    return token


def undo_batch_in(conn: sqlite3.Connection, db, token: str, device_id: str) -> dict[str, Any]:
    """Atomically revert a 5-minute batch/cluster review operation if none of its faces were manually edited afterwards."""
    _init_batch_undo(conn)
    record = conn.execute(
        """SELECT token, op_ids_json, face_op_map_json, snapshots_json, expires, created_person_id
           FROM temp.review_batch_undo WHERE token=? AND expires>?""",
        (token, time.monotonic()),
    ).fetchone()
    if not record:
        raise StaleReview("该批次撤销已过期或失效，请刷新后核对")
    op_ids: list[str] = json.loads(record["op_ids_json"] or "[]")
    face_op_map: dict[str, str] = json.loads(record["face_op_map_json"] or "{}")
    created_person_id = str(record["created_person_id"] or "")
    items = json.loads(record["snapshots_json"])
    if not items:
        raise StaleReview("该批次无可撤销的人脸记录")

    resolved_ops: dict[str, tuple[str, str]] = {}
    split_face_ops: dict[str, dict[str, tuple[str, str]]] = {}
    all_tracked_ops = list(dict.fromkeys([*op_ids, *face_op_map.values()]))
    for oid in all_tracked_ops:
        if not oid:
            continue
        op_row = conn.execute(
            "SELECT op_id, status, entity_type, entity_id, operation, payload_json FROM sync_ops WHERE op_id=?",
            (oid,),
        ).fetchone()
        if not op_row:
            raise StaleReview("该批次操作已涉及同步冲突或已失效，请刷新后核对")
        st = str(op_row["status"])
        if st in ("pending", "committed"):
            resolved_ops[oid] = (oid, st)
        elif st == "dropped":
            esc_oid = oid.replace("!", "!!").replace("%", "!%").replace("_", "!_")
            child_rows = conn.execute(
                """SELECT op_id, status, entity_type, entity_id, operation, payload_json
                   FROM sync_ops WHERE op_id LIKE ? ESCAPE '!'""",
                (esc_oid + ":%",),
            ).fetchall()
            valid_children = [ch for ch in child_rows if str(ch["op_id"])[len(oid) + 1:].isdigit()]
            if not valid_children:
                raise StaleReview("该批次操作已涉及同步冲突或已失效，请刷新后核对")
            child_map: dict[str, tuple[str, str]] = {}
            for ch in valid_children:
                cst = str(ch["status"])
                if cst not in ("pending", "committed"):
                    raise StaleReview("该批次操作已涉及同步冲突或已失效，请刷新后核对")
                for cfid in _extract_op_face_ids(ch):
                    child_map[cfid] = (str(ch["op_id"]), cst)
            split_face_ops[oid] = child_map
        else:
            raise StaleReview("该批次操作已涉及同步冲突或已失效，请刷新后核对")

    face_effective_op: dict[str, tuple[str, str]] = {}
    if all_tracked_ops:
        default_oid = all_tracked_ops[0] if len(all_tracked_ops) == 1 else ""
        for entry in items:
            fid = str(entry["face_id"])
            oid = str(face_op_map.get(fid) or default_oid)
            if not oid:
                raise StaleReview("该批次操作已涉及同步冲突或已失效，请刷新后核对")
            if oid in resolved_ops:
                face_effective_op[fid] = resolved_ops[oid]
            elif oid in split_face_ops:
                eff = split_face_ops[oid].get(fid)
                if eff is None:
                    raise StaleReview("该批次操作已涉及同步冲突或已失效，请刷新后核对")
                face_effective_op[fid] = eff
            else:
                raise StaleReview("该批次操作已涉及同步冲突或已失效，请刷新后核对")

    prepared: list[tuple[str, dict[str, Any]]] = []
    for entry in items:
        fid = str(entry["face_id"])
        before = entry["before"]
        after = entry["after"]
        live = snapshot(conn, fid)
        a, b = after["face"], live["face"]
        automated = (
            a["assignment_source"] == "unassigned"
            and b["assignment_source"] != "manual"
            and a["is_background"] == b["is_background"]
            and a["photo_id"] == b["photo_id"]
        )
        if live["feedback"] != after["feedback"] or (a != b and not automated):
            raise StaleReview("该批次中已有部分人脸被后续修改，无法整批撤销")
        previous = {r["id"]: r["person_id"] for r in before["feedback"]}
        submitted = {r["id"]: r["person_id"] for r in after["feedback"]}
        changed = (
            {previous[i] for i in previous.keys() - submitted.keys()}
            | {submitted[i] for i in submitted.keys() - previous.keys()}
        )
        payload = {
            "face": before["face"],
            "changed_people": sorted(changed),
            "feedback": [row for row in before["feedback"] if row["person_id"] in changed],
        }
        prepared.append((fid, payload))

    affected: set[str] = set()
    for fid, payload in prepared:
        restore_in(conn, fid, payload, affected)
    for person_id in affected:
        db.refresh_person_cover_in(conn, person_id)

    pending_to_drop: set[str] = set()
    committed_to_restore: list[tuple[str, dict[str, Any]]] = []
    for fid, payload in prepared:
        eff = face_effective_op.get(fid)
        if eff is None:
            continue
        eff_oid, eff_st = eff
        if eff_st == "pending":
            pending_to_drop.add(eff_oid)
        else:
            committed_to_restore.append((fid, payload))
    for oid in pending_to_drop:
        conn.execute("UPDATE sync_ops SET status='dropped' WHERE op_id=? AND status='pending'", (oid,))
    for fid, payload in committed_to_restore:
        db.record_op_in(
            conn,
            device_id=device_id,
            entity_type="face",
            entity_id=fid,
            operation="face.restore",
            payload=payload,
        )
    if created_person_id and not committed_to_restore:
        _cleanup_ghost_person_in(conn, created_person_id)
    conn.execute("DELETE FROM temp.review_batch_undo WHERE token=?", (token,))
    return {"restored": len(prepared)}
