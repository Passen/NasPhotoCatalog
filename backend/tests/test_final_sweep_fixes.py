"""Comprehensive regression tests for Final Sweep v3 (SWP-P0-1..2, P1-1..12, P2-1..5, P3-A)."""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import cv2
import numpy as np
import pytest

from app.config import AppSettings, config_manager
from app.database import Database, now_iso
from app.models import ExportRequest
from app.routers import people
from app.runtime import runtime
from app.services import deferred_faces, exporter, incremental_groups, nas_folders
from app.services.sync import engine as sync_engine
from app.services.sync import merge as sync_merge
from app.services.sync.packs import model_fingerprint
from test_catalog import client, configure, image_file, job_result, scan
from test_p0_sync_consistency import edit, pair, seed, sync


def _load_script_module(script_name: str):
    path = Path(__file__).resolve().parents[2] / "scripts" / script_name
    spec = importlib.util.spec_from_file_location(script_name.replace(".py", ""), path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _emb(dim: int = 512, seed_val: int = 1) -> np.ndarray:
    rng = np.random.default_rng(seed_val)
    v = rng.standard_normal(dim).astype(np.float32)
    return v / max(float(np.linalg.norm(v)), 1e-6)


# =========================================================================
# SWP-P0-1: Remote person.delete / person.merge + keep_local -> person.restore
# =========================================================================

@pytest.mark.parametrize("remote_kind", ["delete", "merge"])
def test_swp_p0_1_remote_delete_or_merge_keep_local_resurrects_without_split_brain(pair, monkeypatch, remote_kind):
    a, b, _ = pair
    monkeypatch.setattr(people, "trigger_learning", lambda *args, **kwargs: {})
    seed(a, ("f1", "f2"))
    edit(a, "face.assign", "f1", person_id="p1", person_name="林老师")
    edit(a, "face.assign", "f2", person_id="p2", person_name="陈老师")
    sync(a)
    sync(b)

    # PC-A deletes or merges p1 into p2
    if remote_kind == "delete":
        people.delete_person("p1")
    else:
        people.merge_persons("p2", people.MergeRequest(source_person_id="p1"))

    # PC-B concurrently edits p1 locally (renames it)
    edit(b, "person.update", "p1", name="林老师-新名")

    sync(a)
    res_b = sync(b)
    assert len(res_b["conflicts"]) == 1
    cid = res_b["conflicts"][0]["id"]

    # PC-B chooses keep_local -> MUST emit person.restore before re-queued person.update
    sync_merge.resolve_conflict(b, cid, "keep_local")
    ops = b.fetchall("SELECT operation, entity_id, local_seq FROM sync_ops WHERE status='pending' ORDER BY local_seq")
    assert ops[0]["operation"] == "person.restore"
    assert ops[0]["entity_id"] == "p1"

    # Push PC-B -> Pull PC-A: both PCs MUST converge identically (no split-brain!)
    sync(b)
    sync(a)
    for db in (a, b):
        p1 = db.fetchone("SELECT id, name FROM persons WHERE id='p1'")
        assert p1 is not None and p1["name"] == "林老师-新名"
        f1 = db.fetchone("SELECT person_id FROM faces WHERE id='f1'")
        assert f1["person_id"] == "p1"
        assert db.fetchone("SELECT 1 FROM tombstones WHERE entity_type='person' AND entity_id='p1'") is None
        assert db.fetchone("SELECT 1 FROM person_merges WHERE source_person_id='p1'") is None


# =========================================================================
# SWP-P1-1: delete_person / merge_persons record before snapshot; keep_remote restores faces & name
# =========================================================================

@pytest.mark.parametrize("local_kind", ["delete", "merge"])
def test_swp_p1_1_delete_or_merge_keep_remote_restores_name_and_faces(pair, monkeypatch, local_kind):
    a, b, _ = pair
    monkeypatch.setattr(people, "trigger_learning", lambda *args, **kwargs: {})
    seed(a, ("f1", "f2"))
    edit(a, "face.assign", "f1", person_id="p1", person_name="林老师")
    edit(a, "face.assign", "f2", person_id="p2", person_name="陈老师")
    sync(a)
    sync(b)

    # PC-B remotely updates p1's role_tag (not name!)
    edit(b, "person.update", "p1", role_tag="教务处")
    sync(b)

    # PC-A locally deletes or merges p1 via router (must capture before snapshot with name + face_ids)
    if local_kind == "delete":
        people.delete_person("p1")
    else:
        people.merge_persons("p2", people.MergeRequest(source_person_id="p1"))

    op_row = a.fetchone("SELECT before_json FROM sync_ops WHERE operation=? ORDER BY local_seq DESC LIMIT 1",
                        ("person.delete" if local_kind == "delete" else "person.merge",))
    before = json.loads(op_row["before_json"])
    assert before["name"] == "林老师"
    assert "f1" in before["face_ids"]

    res_a = sync(a)
    assert len(res_a["conflicts"]) == 1
    assert "林老师" in res_a["conflicts"][0]["summary"]

    # PC-A chooses keep_remote -> MUST restore p1 with real name "林老师" (not "未命名人物"/"陈老师"), role_tag="教务处", AND face f1!
    sync_merge.resolve_conflict(a, res_a["conflicts"][0]["id"], "keep_remote")
    p1 = a.fetchone("SELECT id, name, role_tag FROM persons WHERE id='p1'")
    assert p1 is not None
    assert p1["name"] == "林老师"
    assert p1["role_tag"] == "教务处"
    assert a.fetchone("SELECT person_id FROM faces WHERE id='f1'")["person_id"] == "p1"


# =========================================================================
# SWP-P1-2: v3 Snapshot & R1 Bootstrap preserve source_scope (selected/excluded)
# =========================================================================

def test_swp_p1_2_v3_snapshot_preserves_source_scope_on_peer_bootstrap(pair):
    a, b, _ = pair
    seed(a, ("f1",))
    with a.transaction() as conn:
        nas_folders.save_scope(conn, ["album"], ["secret_dir"])

    # Push A (creates initial snapshot) and sync fresh peer B (bootstraps from snapshot)
    sync(a)
    res_b = sync(b)
    assert res_b["bootstrapped_local"]
    scope_b = nas_folders.read_scope(b)
    assert scope_b == {"selected": ["album"], "excluded": ["secret_dir"]}


# =========================================================================
# SWP-P1-3: Concurrent same-name _ensure_person keeps both IDs alive
# =========================================================================

def test_swp_p1_3_concurrent_same_name_ensure_person_keeps_both_ids(pair):
    a, b, _ = pair
    seed(a, ("f1", "f2"))
    sync(a)
    sync(b)

    # PC-A creates person pA named "张老师", then updates pA's role_tag
    edit(a, "face.assign", "f1", person_id="pA", person_name="张老师")
    edit(a, "person.update", "pA", role_tag="高三组")
    # PC-B independently creates person pB ALSO named "张老师"
    edit(b, "face.assign", "f2", person_id="pB", person_name="张老师")

    sync(a)
    sync(b)

    # On PC-B, pB stays "张老师", while pA MUST exist as its own row with disambiguated name AND receive role_tag!
    p_a = b.fetchone("SELECT id, name, role_tag FROM persons WHERE id='pA'")
    p_b = b.fetchone("SELECT id, name FROM persons WHERE id='pB'")
    assert p_b is not None and p_b["name"] == "张老师"
    assert p_a is not None and p_a["name"] == "张老师 (NAS pA)"
    assert p_a["role_tag"] == "高三组"
    assert b.fetchone("SELECT person_id FROM faces WHERE id='f1'")["person_id"] == "pA"
    assert b.fetchone("SELECT person_id FROM faces WHERE id='f2'")["person_id"] == "pB"


# =========================================================================
# SWP-P1-4 & SWP-P3-A: Zero SCAN faces in EXPLAIN QUERY PLAN
# =========================================================================

def test_swp_p1_4_and_p3_a_no_full_scan_on_faces(tmp_path):
    db = Database(tmp_path / "idx_check")
    try:
        plans = {
            "ghost_cleanup": db.fetchall(
                "EXPLAIN QUERY PLAN SELECT 1 FROM faces WHERE person_id='p1' OR suggested_person_id='p1' LIMIT 1"
            ),
            "delete_person_fk": db.fetchall(
                "EXPLAIN QUERY PLAN DELETE FROM persons WHERE id='p1'"
            ),
            "merge_feedback": db.fetchall(
                """EXPLAIN QUERY PLAN DELETE FROM face_feedback
                   WHERE person_id='src' AND EXISTS (
                     SELECT 1 FROM face_feedback ff2
                     WHERE ff2.face_id = face_feedback.face_id
                       AND ff2.person_id = 'tgt'
                       AND ff2.feedback_type = face_feedback.feedback_type
                   )"""
            ),
            "purge_pk": db.fetchall(
                "EXPLAIN QUERY PLAN SELECT crop_rel_path FROM faces WHERE id IN ('f1','f2')"
            ),
            "max_cluster": db.fetchall(
                """EXPLAIN QUERY PLAN SELECT COALESCE(MAX(cluster_id), -1) FROM faces
                   WHERE is_background=0 AND assignment_source='unassigned' AND cluster_id IS NOT NULL"""
            ),
        }
        for name, rows in plans.items():
            text = " | ".join(str(r.get("detail", "")) for r in rows)
            assert "SCAN faces" not in text, f"{name} unexpectedly full-scanned faces: {text}"
    finally:
        db.close()


# =========================================================================
# SWP-P2-1: Remote photo.upsert does not overwrite local pending face.reject
# =========================================================================

def test_swp_p2_1_remote_photo_upsert_preserves_pending_local_face_reject(pair):
    a, b, _ = pair
    seed(a, ("f1",))
    edit(a, "face.assign", "f1", person_id="p1", person_name="周老师")
    sync(a)
    sync(b)

    # PC-B rejects f1 from p1 locally (pending op)
    edit(b, "face.reject", "f1", person_id="p1")
    assert b.fetchone("SELECT person_id FROM faces WHERE id='f1'")["person_id"] is None

    # PC-A re-sends a photo.upsert payload containing f1 still assigned to p1 via merge_remote_ops
    remote_op = {
        "op_id": "op_remote_upsert_1",
        "device_id": a.library_dir.name,
        "created_at": now_iso(),
        "operation": "photo.upsert",
        "entity_type": "photo",
        "entity_id": "p",
        "payload": {
            "photo": {"id": "p", "file_name": "IMG_0012.JPG", "jpg_rel_path": "album/sub/IMG_0012.JPG", "rel_dir": "album/sub/"},
            "faces": [{"id": "f1", "photo_id": "p", "x": 0.0, "y": 0.0, "w": 0.2, "h": 0.2, "person_id": "p1", "person_name": "周老师", "assignment_source": "manual"}],
        },
    }
    sync_merge.merge_and_apply_remote_ops(b, [remote_op], commit_id="c_remote_1", revision=99)

    # Pending local face.reject MUST NOT be clobbered!
    assert b.fetchone("SELECT person_id FROM faces WHERE id='f1'")["person_id"] is None


# =========================================================================
# SWP-P2-2: direct_only across photo_timeline and ExportRequest/exporter
# =========================================================================

def test_swp_p2_2_direct_only_timeline_and_export(client, tmp_path):
    root = configure(client, tmp_path)
    image_file(root / "活动" / "top.jpg", 11)
    image_file(root / "活动" / "子目录" / "nested.jpg", 22)
    scan(client, root)
    runtime.db.execute("UPDATE photos SET captured_at='2026-05-01T10:00:00'")

    # Timeline: recursive vs direct_only
    tl_all = client.get("/api/photos/timeline", params={"folder": "活动"}).json()
    tl_dir = client.get("/api/photos/timeline", params={"folder": "活动", "direct_only": True}).json()
    assert sum(b["count"] for b in tl_all["years"]) == 2
    assert sum(b["count"] for b in tl_dir["years"]) == 1

    # Export estimate: recursive vs direct_only
    est_all = client.post("/api/photos/export/estimate", json={"folder": "活动", "output_dir": str(tmp_path / "e1")}).json()
    est_dir = client.post("/api/photos/export/estimate", json={"folder": "活动", "direct_only": True, "output_dir": str(tmp_path / "e2")}).json()
    assert est_all["photo_count"] == 2
    assert est_dir["photo_count"] == 1

    # Actual export with direct_only=True copies ONLY top.jpg
    out_dir = tmp_path / "out_direct"
    res = job_result(client, client.post("/api/photos/export", json={"folder": "活动", "direct_only": True, "output_dir": str(out_dir)}))
    assert res["exported"] == 1
    exported_names = sorted(p.name for p in out_dir.rglob("*.jpg"))
    assert exported_names == ["top.jpg"]


# =========================================================================
# SWP-P2-3: sync_pushed_embeddings composite PK (face_id, model_fp)
# =========================================================================

def test_swp_p2_3_sync_pushed_embeddings_composite_pk_and_mixed_dims(tmp_path):
    lib = tmp_path / "legacy_emb"
    lib.mkdir()
    db_file = lib / "library.db"
    # Create legacy single-column PK sync_pushed_embeddings table
    conn = sqlite3.connect(db_file)
    conn.execute("CREATE TABLE sync_pushed_embeddings (face_id TEXT PRIMARY KEY, model_fp TEXT NOT NULL, pushed_at TEXT NOT NULL)")
    conn.execute("INSERT INTO sync_pushed_embeddings VALUES ('f1', 'legacy_128_fp', '2026-01-01T00:00:00Z')")
    conn.commit()
    conn.close()

    db = Database(lib)
    try:
        # Verify composite PK (face_id, model_fp) migrated cleanly while preserving existing row
        pk_cols = [r["name"] for r in sorted(
            [r for r in db.fetchall("PRAGMA table_info(sync_pushed_embeddings)") if r["pk"] > 0],
            key=lambda r: r["pk"],
        )]
        assert pk_cols == ["face_id", "model_fp"]
        assert db.fetchone("SELECT * FROM sync_pushed_embeddings WHERE face_id='f1'")["model_fp"] == "legacy_128_fp"

        # Seed photo + 512-dim face f1 -> must NOT be blocked by f1's old 128-dim push record!
        db.execute("INSERT INTO photos(id,file_name,jpg_rel_path,rel_dir,created_at) VALUES ('p1','a.jpg','a.jpg','','')")
        db.insert_faces("p1", [{"id": "f1", "x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2, "embedding": _emb(512, 3)}])

        v3 = tmp_path / "v3_mixed"
        v3.mkdir()
        added, records = sync_engine._export_missing_embeddings(db, v3, [])
        fp512 = model_fingerprint("insightface_buffalo_l", 512)
        assert len(added) == 1
        assert ("f1", fp512) in {(r[0], r[1]) for r in records}
    finally:
        db.close()


# =========================================================================
# SWP-P2-4: retry_issues on paired JPG+RAW preserves case & doesn't archive pair
# =========================================================================

def test_swp_p2_4_retry_issues_raw_pair_preserves_existing_jpg_and_case(client, tmp_path, monkeypatch):
    from app.routers import photos as photos_router
    monkeypatch.setattr(photos_router, "_analyze_nas_photo", lambda pid: None)
    root = configure(client, tmp_path)
    jpg = image_file(root / "活动" / "IMG_1001.JPG", 55)
    raw = root / "活动" / "IMG_1001.NEF"
    raw.write_bytes(b"FAKE-RAW-DATA")
    scan(client, root)
    db = runtime.db
    before_photo = db.fetchone("SELECT id, jpg_rel_path, raw_rel_path FROM photos WHERE archived=0")
    assert before_photo["jpg_rel_path"].endswith("IMG_1001.JPG")
    assert before_photo["raw_rel_path"].endswith("IMG_1001.NEF")

    # Record an open decode issue pointing at the RAW file (lowercase rel_path to test exact-case discovery too!)
    db.record_issue(
        rel_path="活动/img_1001.nef",
        file_name="img_1001.nef",
        category="decode",
        detail="raw decode err",
    )
    iss_id = db.fetchone("SELECT id FROM issue_log WHERE rel_path='活动/img_1001.nef'")["id"]

    res = job_result(client, client.post("/api/system/issues/retry", json={"issue_ids": [iss_id]}))
    iss_after = db.fetchone("SELECT * FROM issue_log WHERE id=?", (iss_id,))
    assert res["resolved"] == 1, f"res={res}, issue={iss_after}"
    active = db.fetchall("SELECT id, jpg_rel_path, raw_rel_path FROM photos WHERE archived=0")
    assert len(active) == 1
    assert active[0]["id"] == before_photo["id"]
    assert active[0]["jpg_rel_path"] == "活动/IMG_1001.JPG"
    assert active[0]["raw_rel_path"] == "活动/IMG_1001.NEF"


# =========================================================================
# SWP-P2-5: deferred_faces.recover_crop aborts if face already promoted to foreground
# =========================================================================

def test_swp_p2_5_deferred_faces_preview_never_overwrites_promoted_crop(client, tmp_path):
    root = configure(client, tmp_path)
    src = image_file(root / "g.jpg", 77)
    scan(client, root)
    db = runtime.db
    pid = db.fetchone("SELECT id FROM photos")["id"]
    crop_rel = "cache/faces/f_hi.webp"
    crop_abs = db.library_dir / crop_rel
    crop_abs.parent.mkdir(parents=True, exist_ok=True)
    hi_bytes = b"RIFF\x00\x00\x00\x00WEBPhighres1600"
    crop_abs.write_bytes(hi_bytes)
    db.insert_faces(pid, [{
        "id": "f_hi", "x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2,
        "is_background": 0, "crop_rel_path": crop_rel,
    }])

    # Attempting preview recovery on an already-promoted face MUST NOT overwrite crop_abs
    deferred_faces.recover_crop(db, "f_hi")
    assert crop_abs.read_bytes() == hi_bytes
    # Direct _write_crop_safe(preview_only=True) guard against stale snapshot after promotion
    stale_row = dict(deferred_faces._row(db, "f_hi"))
    store = deferred_faces.MediaStore(db)
    img = np.full((240, 240, 3), 128, dtype=np.uint8)
    assert deferred_faces._write_crop_safe(db, store, stale_row, img, "face-f_hi", crop_rel, preview_only=True) is None
    assert crop_abs.read_bytes() == hi_bytes


# =========================================================================
# SWP-P1-8 & SWP-P1-12: build_desktop out_dir overlap check & .whl rejection
# =========================================================================

def test_swp_p1_8_and_p1_12_build_scripts_safety(tmp_path):
    bd = _load_script_module("build_desktop.py")
    br = _load_script_module("build_reader.py")

    # SWP-P1-12: .whl rejected in both scripts
    assert bd._is_forbidden_name("numpy-1.26.4.whl")
    whl_path = tmp_path / "python" / "Lib" / "site-packages" / "scipy-1.13.0.whl"
    whl_path.parent.mkdir(parents=True, exist_ok=True)
    whl_path.write_bytes(b"wheel")
    assert not br.safe(tmp_path, whl_path)

    # SWP-P1-8: _validate_out_dir blocks overlapping source dirs BEFORE rmtree
    fake_py = tmp_path / "python"
    fake_models = tmp_path / "models"
    fake_py.mkdir(exist_ok=True)
    fake_models.mkdir(exist_ok=True)
    marker = fake_models / "det_10g.onnx"
    marker.write_bytes(b"keep-me")

    with pytest.raises(ValueError):
        bd._validate_out_dir(tmp_path, electron_dir=None, python_dir=fake_py, models_dir=fake_models)
    with pytest.raises(ValueError):
        bd._validate_out_dir(fake_models, electron_dir=None, python_dir=fake_py, models_dir=fake_models)
    with pytest.raises(ValueError):
        bd._validate_out_dir(fake_py / "sub", electron_dir=None, python_dir=fake_py, models_dir=fake_models)
    # Marker untouched
    assert marker.read_bytes() == b"keep-me"
    # Non-overlapping sibling is allowed
    bd._validate_out_dir(tmp_path / "clean-out", electron_dir=None, python_dir=fake_py, models_dir=fake_models)


# =========================================================================
# SWP-P3-A: DELETE /api/photos/{id} cleanup & merge.py role_tag + name clash
# =========================================================================

def test_swp_p3_a_delete_photo_purges_tombstone_and_cache(client, tmp_path):
    root = configure(client, tmp_path)
    image_file(root / "del.jpg", 99)
    scan(client, root)
    db = runtime.db
    row = db.fetchone("SELECT id, thumb_rel_path FROM photos")
    pid = row["id"]
    thumb = db.library_dir / row["thumb_rel_path"]
    assert thumb.is_file()

    r = client.delete(f"/api/photos/{pid}")
    assert r.status_code == 200
    assert db.fetchone("SELECT 1 FROM photos WHERE id=?", (pid,)) is None
    assert db.fetchone("SELECT 1 FROM tombstones WHERE entity_type='photo' AND entity_id=?", (pid,)) is not None
    assert not thumb.exists()


def test_swp_p3_a_batch_confirm_forwards_role_tag_and_rename_clash_disambiguates(pair):
    a, b, _ = pair
    seed(a, ("f1", "f2"))
    edit(a, "face.assign", "f1", person_id="p1", person_name="甲老师")
    edit(a, "face.assign", "f2", person_id="p2", person_name="乙老师")
    sync(a)
    sync(b)

    # Batch confirm with role_tag creates person with role_tag preserved
    with b.transaction() as conn:
        sync_merge._apply_single_op_in(
            conn, b,
            {
                "operation": "face.batch_action", "entity_type": "face", "entity_id": "b1",
                "payload": {"action": "confirm", "items": [{"face_id": "f1", "person_id": "p3", "person_name": "丙老师", "role_tag": "德育处"}]},
            },
            affected_persons=set(),
        )
    assert b.fetchone("SELECT role_tag FROM persons WHERE id='p3'")["role_tag"] == "德育处"

    # person.update renaming p2 to existing "甲老师" disambiguates cleanly instead of raising IntegrityError
    with b.transaction() as conn:
        sync_merge._apply_single_op_in(
            conn, b,
            {"operation": "person.update", "entity_type": "person", "entity_id": "p2", "payload": {"name": "甲老师"}},
            affected_persons=set(),
        )
    assert b.fetchone("SELECT name FROM persons WHERE id='p2'")["name"] == "甲老师 (NAS p2)"


# =========================================================================
# Round 2 Rework Regression Tests (SWP-P0-1 destructive, P1-1, P1-3, P1-4 VDBE, P2-5)
# =========================================================================

@pytest.mark.parametrize("case", ["rmerge_ldelete", "rmerge_lmerge", "rdelete_lmerge"])
def test_r2_swp_p0_1_destructive_vs_destructive_keep_local_converges(pair, monkeypatch, case):
    a, b, _ = pair
    monkeypatch.setattr(people, "trigger_learning", lambda *args, **kwargs: {})
    seed(a, ("f1", "f2", "f3"))
    edit(a, "face.assign", "f1", person_id="p1", person_name="林老师")
    edit(a, "face.assign", "f2", person_id="p2", person_name="陈老师")
    edit(a, "face.assign", "f3", person_id="p3", person_name="黄老师")
    sync(a)
    sync(b)

    # PC-A (remote) performs delete or merge on p1
    if case == "rdelete_lmerge":
        people.delete_person("p1")
    else:
        people.merge_persons("p2", people.MergeRequest(source_person_id="p1"))
    sync(a)

    # PC-B (local) performs conflicting destructive delete or merge on p1 via router-equivalent ops with before snapshot
    b_before = {"name": "林老师", "role_tag": "", "threshold_override": None, "cover_face_id": None, "manual_cover_face_id": None, "face_ids": ["f1"]}
    with b.transaction() as conn:
        if case == "rmerge_ldelete":
            conn.execute("UPDATE faces SET person_id=NULL, assignment_source='unassigned', confidence=0 WHERE person_id='p1'")
            conn.execute("DELETE FROM persons WHERE id='p1'")
            b.record_op_in(conn, device_id=b.library_dir.name, operation="person.delete", entity_type="person", entity_id="p1", payload={"name": "林老师"}, before=b_before)
        else:
            tgt = "p3" if case == "rmerge_lmerge" else "p2"
            tgt_name = "黄老师" if tgt == "p3" else "陈老师"
            conn.execute("UPDATE faces SET person_id=? WHERE person_id='p1'", (tgt,))
            conn.execute("DELETE FROM persons WHERE id='p1'")
            conn.execute("INSERT OR REPLACE INTO person_merges VALUES (?,?,?)", ("p1", tgt, now_iso()))
            b.record_op_in(
                conn, device_id=b.library_dir.name, operation="person.merge", entity_type="person", entity_id=tgt,
                payload={"source_person_id": "p1", "target_person_id": tgt, "source_name": "林老师", "target_name": tgt_name}, before=b_before,
            )

    res_b = sync(b)
    assert len(res_b["conflicts"]) == 1
    sync_merge.resolve_conflict(b, res_b["conflicts"][0]["id"], "keep_local")

    # Push PC-B -> Pull PC-A: both PCs MUST converge identically AND p2 MUST NEVER be harmed!
    sync(b)
    sync(a)
    for db in (a, b):
        assert db.fetchone("SELECT id, name FROM persons WHERE id='p2'")["name"] == "陈老师"
        assert db.fetchone("SELECT person_id FROM faces WHERE id='f2'")["person_id"] == "p2"
        assert db.fetchone("SELECT id FROM persons WHERE id='p1'") is None
        if case == "rmerge_ldelete":
            assert db.fetchone("SELECT person_id FROM faces WHERE id='f1'")["person_id"] is None
        elif case == "rmerge_lmerge":
            assert db.fetchone("SELECT person_id FROM faces WHERE id='f1'")["person_id"] == "p3"
        else:
            assert db.fetchone("SELECT person_id FROM faces WHERE id='f1'")["person_id"] == "p2"


def test_r2_swp_p1_1_describe_merge_target_uses_target_name_not_source_before(tmp_path):
    db = Database(tmp_path / "desc_check")
    try:
        op = {
            "operation": "person.merge",
            "entity_type": "person",
            "entity_id": "p2",
            "payload": {"source_person_id": "p1", "target_person_id": "p2", "source_name": "源老师", "target_name": "目标老师"},
            "before": {"name": "源老师"},
        }
        with db.transaction() as conn:
            info = sync_merge._describe(conn, "person", "p2", op, None, field="person_state")
        assert info["person_name"] == "目标老师"
    finally:
        db.close()


def test_r2_swp_p1_3_secondary_name_collision_falls_back_to_hash_n(pair):
    a, b, _ = pair
    seed(a, ("f1",))
    b.execute("INSERT INTO persons(id, name, created_at) VALUES ('p0', '张老师', '')")
    b.execute("INSERT INTO persons(id, name, created_at) VALUES ('p_taken', '张老师 (NAS pA)', '')")
    with b.transaction() as conn:
        pid = sync_merge._ensure_person(conn, "pA", "张老师")
    assert pid == "pA"
    assert b.fetchone("SELECT name FROM persons WHERE id='pA'")["name"] == "张老师 (NAS pA #2)"


def test_r2_swp_p1_4_partial_idx_upgraded_and_vdbe_delete_person_zero_faces_scan(tmp_path):
    lib = tmp_path / "vdbe_check"
    lib.mkdir()
    db_file = lib / "library.db"
    # Seed a DB with a pre-existing PARTIAL idx_faces_suggested
    raw_db = Database(lib)
    raw_db.execute("DROP INDEX IF EXISTS idx_faces_suggested")
    raw_db.execute("CREATE INDEX idx_faces_suggested ON faces(suggested_person_id) WHERE suggested_person_id IS NOT NULL")
    raw_db.close()

    # Re-opening Database MUST detect WHERE in sqlite_master and recreate idx_faces_suggested non-partial!
    db = Database(lib)
    try:
        for idx_name in ("idx_faces_person", "idx_faces_suggested"):
            row = db.fetchone("SELECT sql FROM sqlite_master WHERE type='index' AND name=?", (idx_name,))
            assert row is not None and "WHERE" not in row["sql"].upper(), f"{idx_name} still partial: {row}"

        faces_root = db.fetchone("SELECT rootpage FROM sqlite_master WHERE type='table' AND name='faces'")["rootpage"]
        vdbe = db.fetchall("EXPLAIN DELETE FROM persons WHERE id='p1'")
        # Zero OpenRead on faces table rootpage (FK check must use idx_faces_person & idx_faces_suggested!)
        bad_scans = [r for r in vdbe if r["opcode"] == "OpenRead" and r["p2"] == faces_root]
        assert not bad_scans, f"FK DELETE unexpectedly scanned faces table (rootpage={faces_root}): {bad_scans}"
    finally:
        db.close()


def test_r2_swp_p2_5_missing_foreground_crop_recovers_from_original(client, tmp_path):
    root = configure(client, tmp_path)
    image_file(root / "fg.jpg", 88)
    scan(client, root)
    db = runtime.db
    pid = db.fetchone("SELECT id FROM photos")["id"]
    crop_rel = "cache/faces/f_missing_fg.webp"
    # Foreground face exists in DB with crop_rel_path set, but local .webp file was deleted/missing on disk
    db.insert_faces(pid, [{
        "id": "f_missing_fg", "x": 0.1, "y": 0.1, "w": 0.3, "h": 0.3,
        "is_background": 0, "crop_rel_path": crop_rel,
    }])
    assert not (db.library_dir / crop_rel).exists()

    recovered = deferred_faces.recover_crop(db, "f_missing_fg")
    assert recovered == crop_rel
    assert (db.library_dir / crop_rel).is_file()
    assert (db.library_dir / crop_rel).stat().st_size > 20
