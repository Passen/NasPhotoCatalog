"""Review concurrency, deferred media, local undo and replay between two isolated libraries."""
import hashlib
import json
import os
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from app.config import config_manager
from app.database import Database
from app.routers import people
from app.runtime import runtime
from app.services import catalog, library, review_actions
from app.services.sync import engine, merge
from test_catalog import client, image_file

FACES = "/api/people/faces/"


@pytest.fixture
def studio(client, tmp_path, monkeypatch):
    root = tmp_path / "source"
    jpg = image_file(root / "frame.jpg")
    config_manager.update({"photo_root": str(root), "index_share": str(tmp_path / "share"),
                           "models_dir": str(tmp_path / "empty")})
    monkeypatch.setattr(people, "trigger_learning", lambda *a, **kw: {})
    db = runtime.db
    db.execute("""INSERT INTO photos(id,file_name,jpg_rel_path,source_signature,thumb_rel_path,created_at)
                  VALUES ('p','frame.jpg','frame.jpg',?,'cache/thumbs/p.webp','')""",
               (catalog.signature(jpg, None),))
    db.execute("INSERT INTO persons(id,name,created_at) VALUES ('a','Alice',''),('b','Bob','')")
    box = dict(x=.2, y=.15, w=.25, h=.3)
    db.insert_faces("p", [
        dict(box, id="bg", is_background=True),
        dict(box, id="manual", person_id="a", assignment_source="manual", confidence=1,
             crop_rel_path="cache/faces/manual.webp"),
        dict(box, id="pending", suggested_person_id="b", assignment_source="suggested", confidence=.56),
    ])
    db.add_feedback("manual", "a", "confirmed")
    db.execute("UPDATE persons SET cover_face_id='manual',manual_cover_face_id='manual' WHERE id='a'")
    return db, jpg


def test_background_crop_without_path_and_cache_hit(client, studio):
    db, jpg = studio
    page = client.get("/api/people/background").raise_for_status().json()
    assert page["total"] == 1
    url = page["items"][0]["crop_url"]
    assert url == FACES + "bg/crop"
    result = client.get(url).raise_for_status()
    assert cv2.imdecode(np.frombuffer(result.content, np.uint8), 1).shape == (160, 160, 3)
    jpg.unlink()
    assert client.get(url, headers={"If-None-Match": result.headers["etag"]}).status_code == 304
    assert db.fetchone("SELECT is_background FROM faces WHERE id='bg'")["is_background"]
    assert not db.pending_ops_count()


@pytest.mark.parametrize("mode", ["modified", "escape", "offline"])
def test_untrusted_original_uses_only_local_thumb(client, studio, tmp_path, mode):
    db, jpg = studio
    if mode == "modified":
        jpg.write_bytes(jpg.read_bytes() + b"changed")
    elif mode == "escape":
        outside = image_file(tmp_path / "private.jpg")
        db.execute("UPDATE photos SET jpg_rel_path='../private.jpg',source_signature=?",
                   (catalog.signature(outside, None),))
    else:
        jpg.unlink()
    url = FACES + "bg/crop"
    library.save_webp(np.full((150, 200, 3), 199, np.uint8), db.library_dir / "other.webp")
    db.execute("UPDATE photos SET thumb_rel_path='cache/thumbs/../../other.webp'")
    assert client.get(url).status_code == 404
    library.save_webp(np.full((150, 200, 3), 77, np.uint8), db.library_dir / "cache/thumbs/p.webp")
    data = client.get(url).raise_for_status().content
    assert abs(cv2.imdecode(np.frombuffer(data, np.uint8), 1).mean() - 77) < 3
    db.execute("UPDATE photos SET archived=1")
    assert client.get(url).status_code == 404


@pytest.mark.parametrize("action", ["assign", "toggle-background", "batch-action"])
def test_promote_only_matching_embedding_outside_writer(client, studio, monkeypatch, action):
    db, jpg = studio
    def analyze(img, pid, destination, settings):
        assert not db._in_tx()
        assert destination != db.library_dir
        return [dict(x=.7, y=.5, w=.25, h=.3, embedding=np.ones(512)),
                dict(x=.2, y=.15, w=.25, h=.3, embedding=np.eye(1, 512)[0], yaw=5,
                     sharpness=37, landmarks=[[1, 2]] * 5)]
    monkeypatch.setattr(runtime, "_face_engine", SimpleNamespace(detect_and_analyze=analyze))
    item = {"person_id": "b", "expected_background": True, "expected_person_id": None}
    if action == "batch-action":
        client.post(FACES + action, json={"action": "confirm", "items": [dict(item, face_id="bg")]}).raise_for_status()
    else:
        client.post(FACES + "bg/" + action, json=item).raise_for_status()
    row = db.fetchone("SELECT * FROM faces WHERE id='bg'")
    assert not row["is_background"] and row["embedding_dim"] == 512
    assert np.frombuffer(row["embedding"], np.float32).sum() == 1
    assert row["sharpness"] == 37 and row["yaw"] == 5 and len(json.loads(row["landmarks_json"])) == 5
    assert row["crop_rel_path"] == "cache/faces/bg.webp"
    assert (db.library_dir / row["crop_rel_path"]).is_file()
    assert not list(db.library_dir.glob(".npc-face-*"))


def test_missing_source_never_invents_embedding_or_crop(client, studio):
    db, jpg = studio
    jpg.unlink()
    client.post(FACES + "bg/assign", json={"person_id":"a"}).raise_for_status()
    assert db.fetchone("SELECT person_id,embedding,crop_rel_path FROM faces WHERE id='bg'") == {
        "person_id":"a", "embedding":None, "crop_rel_path":""}


def test_damaged_raw_degrades_to_cached_thumbnail(client, studio, monkeypatch):
    db, jpg = studio
    raw = jpg.with_suffix(".NEF")
    raw.write_bytes(b"damaged")
    db.execute("UPDATE photos SET jpg_rel_path='',raw_rel_path=?,source_signature=?,use_raw=1",
               (raw.name, catalog.signature(None, raw)))
    library.save_webp(np.full((180, 240, 3), 120, np.uint8), db.library_dir / "cache/thumbs/p.webp")
    monkeypatch.setattr(runtime, "_face_engine", SimpleNamespace(detect_and_analyze=lambda *args: []))
    client.post(FACES + "bg/toggle-background").raise_for_status()
    assert db.fetchone("SELECT embedding,crop_rel_path FROM faces WHERE id='bg'") == {
        "embedding":None, "crop_rel_path":"cache/faces/bg.webp"}


def test_readonly_crop_uses_private_cache_without_editing_rows(client, studio, monkeypatch):
    editable, _ = studio
    editable_path = editable.library_dir
    monkeypatch.setenv("NAS_CATALOG_READONLY", "1")
    db = runtime.db
    assert db.library_dir != editable_path
    db.execute("INSERT INTO photos(id,file_name,thumb_rel_path,created_at) VALUES('p','a','cache/thumbs/p.webp','')")
    db.insert_faces("p", [dict(id="bg", x=.1, y=.2, w=.2, h=.2, is_background=True)])
    library.save_webp(np.full((180, 240, 3), 90, np.uint8), db.library_dir / "cache/thumbs/p.webp")
    before = db.fetchall("SELECT * FROM faces")
    client.get(FACES + "bg/crop").raise_for_status()
    assert db.fetchall("SELECT * FROM faces") == before and not db.pending_ops_count()
    assert (db.library_dir / "cache/faces/bg.webp").is_file()
    assert not (editable_path / "cache/faces/bg.webp").exists()
    assert client.post(FACES + "bg/toggle-background").status_code == 403


def test_crop_hint_cannot_return_a_whole_photo(client, studio):
    db, jpg = studio
    jpg.unlink()
    library.save_webp(np.full((180, 320, 3), 100, np.uint8), db.library_dir / "cache/thumbs/private.webp")
    db.execute("UPDATE faces SET crop_rel_path='cache/thumbs/private.webp' WHERE id='bg'")
    assert client.get(FACES + "bg/crop").status_code == 404


def test_same_stamp_different_content_is_not_used_for_deferred_crop(client, studio):
    db, jpg = studio
    raw = jpg.read_bytes() + b"OK"
    jpg.write_bytes(raw)
    digest = hashlib.sha256(raw).hexdigest()
    db.execute("INSERT INTO photos(id,file_name,jpg_rel_path,source_signature,created_at) VALUES (?,?,?,?, '')",
               (digest, jpg.name, jpg.name, catalog.signature(jpg, None)))
    db.execute("UPDATE faces SET photo_id=? WHERE id='bg'", (digest,))
    st = jpg.stat()
    jpg.write_bytes(raw[:-2] + b"XX")
    os.utime(jpg, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert client.get(FACES + "bg/crop").status_code == 404


def test_recover_missing_metadata_preserves_existing_embedding(client, studio, monkeypatch):
    db, _ = studio
    original = np.eye(1, 512, dtype=np.float32).tobytes()
    db.execute("UPDATE faces SET embedding=?,embedding_dim=512 WHERE id='bg'", (original,))
    def analyze(*args):
        return [dict(x=.2, y=.15, w=.25, h=.3, embedding=np.ones(512), yaw=9, pitch=2)]
    monkeypatch.setattr(runtime, "_face_engine", SimpleNamespace(detect_and_analyze=analyze))
    client.post(FACES + "bg/toggle-background").raise_for_status()
    assert db.fetchone("SELECT embedding,yaw,pitch FROM faces WHERE id='bg'") == {
        "embedding":original, "yaw":9, "pitch":2}


def test_promotion_rechecks_after_preparation(client, studio, monkeypatch):
    db, _ = studio
    def analyze(*args):
        db.execute("UPDATE faces SET is_background=0,person_id='a',assignment_source='manual' WHERE id='bg'")
        return []
    monkeypatch.setattr(runtime, "_face_engine", SimpleNamespace(detect_and_analyze=analyze))
    result = client.post(FACES + "bg/assign", json={"expected_background": True, "person_id":"b"})
    assert result.status_code == 409
    assert db.fetchone("SELECT person_id FROM faces WHERE id='bg'")["person_id"] == "a"
    assert not db.pending_ops_count()


@pytest.mark.parametrize("action,expected", [
    ("assign", {"expected_person_id":None}), ("toggle-background", {"expected_source":"auto"}),
    ("reject", {"expected_background":True}), ("batch-action", {"expected_person_id":"a"}),
])
def test_stale_review_is_atomic(client, studio, action, expected):
    db, _ = studio
    data = dict(expected, person_id="a")
    if action == "batch-action":
        data = {"action":"background","items":[{"face_id":"manual"}, dict(data, face_id="pending")]}
        path = action
    else:
        path = "pending/" + action
    before = db.fetchall("SELECT * FROM faces")
    res = client.post(FACES + path, json=data)
    assert res.status_code == 409 and "刷新" in res.json()["detail"]
    assert db.fetchall("SELECT * FROM faces") == before
    assert db.pending_ops_count() == 0


@pytest.mark.parametrize("action", ["assign", "reject", "toggle-background"])
def test_undo_restores_feedback_and_cover_once(client, studio, action):
    db, _ = studio
    before = db.fetchall("SELECT * FROM face_feedback")
    data = dict(expected_source="manual", expected_person_id="a", expected_background=False)
    if action == "assign":
        data["person_id"] = "b"
    result = client.post(FACES + "manual/" + action, json=data).raise_for_status().json()
    assert result["face_id"] == "manual"
    payload = {"undo_token": result["undo_token"], "async_retrain": True}
    assert client.post(FACES + "pending/undo", json=payload).status_code == 409
    client.post(FACES + "manual/undo", json=payload).raise_for_status()
    assert db.fetchall("SELECT * FROM face_feedback") == before
    assert db.fetchone("SELECT manual_cover_face_id FROM persons WHERE id='a'")["manual_cover_face_id"] == "manual"
    assert db.fetchone("SELECT person_id FROM faces WHERE id='manual'")["person_id"] == "a"
    assert not db.pending_ops_count()
    assert client.post(FACES + "manual/undo", json=payload).status_code == 409


def test_undo_expiry_and_intervening_review(client, studio, monkeypatch):
    db, _ = studio
    clock = SimpleNamespace(monotonic=lambda: 100.)
    monkeypatch.setattr(review_actions, "time", clock)
    def edit():
        return client.post(FACES + "pending/reject").raise_for_status().json()
    before = edit()
    clock.monotonic = lambda: 400.
    assert client.post(FACES + "pending/undo", json=before).status_code == 409
    latest = edit()
    client.post(FACES + "pending/assign", json={"person_id":"a"}).raise_for_status()
    assert client.post(FACES + "pending/undo", json=latest).status_code == 409
    assert db.fetchone("SELECT person_id FROM faces WHERE id='pending'")["person_id"] == "a"


def test_repeated_batch_decision_invalidates_previous_undo(client, studio):
    db, _ = studio
    action = client.post(FACES + "manual/toggle-background").raise_for_status().json()
    client.post(FACES + "batch-action", json={"action":"background","items":[{"face_id":"manual"}]}).raise_for_status()
    assert client.post(FACES + "manual/undo", json=action).status_code == 409
    assert db.fetchone("SELECT is_background FROM faces WHERE id='manual'")["is_background"] == 1


def test_committed_undo_roundtrip(client, studio, tmp_path):
    db, _ = studio
    settings = config_manager.settings
    peer = Database(tmp_path / "peer")
    try:
        engine.sync_bidirectional(db, settings)
        engine.sync_bidirectional(peer, settings)
        edit = client.post(FACES + "manual/assign", json={"person_id":"b"}).raise_for_status().json()
        engine.sync_bidirectional(db, settings)
        engine.sync_bidirectional(peer, settings)
        assert peer.fetchone("SELECT person_id FROM faces WHERE id='manual'")["person_id"] == "b"
        client.post(FACES + "manual/undo", json=edit).raise_for_status()
        assert db.fetchone("SELECT operation FROM sync_ops WHERE status='pending'")["operation"] == "face.restore"
        engine.sync_bidirectional(db, settings)
        engine.sync_bidirectional(peer, settings)
        assert peer.fetchone("SELECT person_id FROM faces WHERE id='manual'")["person_id"] == "a"
        assert peer.fetchall("SELECT * FROM face_feedback") == db.fetchall("SELECT * FROM face_feedback")
        assert peer.fetchone("SELECT cover_face_id FROM persons WHERE id='a'")["cover_face_id"] == "manual"
        assert peer.fetchone("SELECT cover_face_id FROM persons WHERE id='b'")["cover_face_id"] is None
    finally:
        peer.close()


@pytest.mark.parametrize("merged", [False, True])
def test_restore_never_resurrects_deleted_person(studio, merged):
    db, _ = studio
    state = db.read_query(lambda c: review_actions.snapshot(c, "manual"))
    db.execute("DELETE FROM persons WHERE id='a'")
    if merged:
        db.execute("INSERT INTO person_merges VALUES ('a','b','')")
    op = dict(entity_type="face", entity_id="manual", op_id="undo", operation="face.restore",
              payload=dict(state, changed_people=["a"]))
    merge.merge_and_apply_remote_ops(db, [op], commit_id="new", revision=5)
    assert not db.fetchone("SELECT 1 FROM persons WHERE id='a'")
    assert db.fetchone("SELECT person_id FROM faces WHERE id='manual'")["person_id"] == ("b" if merged else None)
    assert not db.fetchone("PRAGMA foreign_key_check")


def test_restore_conflicts_with_pending_local_review(client, studio):
    db, _ = studio
    state = db.read_query(lambda c: review_actions.snapshot(c, "manual"))
    client.post(FACES + "manual/reject").raise_for_status()
    op = dict(entity_type="face", entity_id="manual", op_id="restore", operation="face.restore",
              payload=dict(state, changed_people=["a"]))
    result = merge.merge_and_apply_remote_ops(db, [op], commit_id="new", revision=3)
    assert len(result["conflicts"]) == 1
    assert db.fetchone("SELECT person_id FROM faces WHERE id='manual'")["person_id"] is None
    merge.resolve_conflict(db, result["conflicts"][0]["id"], "keep_remote")
    assert db.fetchone("SELECT person_id FROM faces WHERE id='manual'")["person_id"] == "a"


def test_deleted_feedback_target_prevents_partial_undo(client, studio):
    db, _ = studio
    db.add_feedback("pending", "a", "rejected")
    edit = client.post(FACES + "pending/assign", json={"person_id":"a"}).raise_for_status().json()
    db.execute("DELETE FROM persons WHERE id='a'")
    assert client.post(FACES + "pending/undo", json=edit).status_code == 409


def test_preview_crop_does_not_lock_in_blurry_thumb_on_promote(client, studio, monkeypatch):
    db, jpg = studio
    # High-res original is bright (~220); local preview thumbnail is dark (~35).
    bright = np.full((800, 1000, 3), 220, np.uint8)
    ok, encoded = cv2.imencode(".jpg", bright, [int(cv2.IMWRITE_JPEG_QUALITY), 95])
    assert ok
    jpg.write_bytes(encoded.tobytes())
    db.execute(
        "UPDATE photos SET source_signature=?, width=1000, height=800 WHERE id='p'",
        (catalog.signature(jpg, None),),
    )
    library.save_webp(np.full((180, 240, 3), 35, np.uint8), db.library_dir / "cache/thumbs/p.webp")
    monkeypatch.setattr(runtime, "_face_engine", SimpleNamespace(detect_and_analyze=lambda *args: []))

    # 1. GET /crop caches dark preview crop on disk WITHOUT persisting crop_rel_path in DB.
    preview_resp = client.get(FACES + "bg/crop").raise_for_status()
    preview_mean = cv2.imdecode(np.frombuffer(preview_resp.content, np.uint8), 1).mean()
    assert abs(preview_mean - 35) < 5
    assert db.fetchone("SELECT crop_rel_path FROM faces WHERE id='bg'")["crop_rel_path"] == ""

    # 2. Promoting bg via assign MUST regenerate crop from the 1600px original (~220) and record crop_rel_path in sync_ops!
    client.post(FACES + "bg/assign", json={"person_id": "a"}).raise_for_status()
    row = db.fetchone("SELECT is_background, crop_rel_path FROM faces WHERE id='bg'")
    assert row["is_background"] == 0 and row["crop_rel_path"] == "cache/faces/bg.webp"
    promoted_bytes = (db.library_dir / row["crop_rel_path"]).read_bytes()
    promoted_mean = cv2.imdecode(np.frombuffer(promoted_bytes, np.uint8), 1).mean()
    assert promoted_mean > 190
    op = db.fetchone("SELECT payload_json FROM sync_ops WHERE operation='face.assign' AND entity_id='bg'")
    assert op and json.loads(op["payload_json"]).get("crop_rel_path") == "cache/faces/bg.webp"


def test_offline_promote_never_poisons_embedding_or_landmarks_from_thumbnail(client, studio, monkeypatch):
    db, jpg = studio
    jpg.unlink()
    library.save_webp(np.full((180, 240, 3), 110, np.uint8), db.library_dir / "cache/thumbs/p.webp")
    detect_calls = []

    def bad_detect(*args, **kwargs):
        detect_calls.append(args)
        return [dict(x=.2, y=.15, w=.25, h=.3, embedding=np.ones(512, np.float32),
                     yaw=12, pitch=-3, sharpness=50, det_score=0.95, landmarks=[[1, 2]] * 5)]

    monkeypatch.setattr(runtime, "_face_engine", SimpleNamespace(detect_and_analyze=bad_detect))
    client.post(FACES + "bg/assign", json={"person_id": "a"}).raise_for_status()
    assert not detect_calls
    row = db.fetchone("SELECT is_background, embedding, embedding_dim, landmarks_json, crop_rel_path FROM faces WHERE id='bg'")
    assert row["is_background"] == 0
    assert row["embedding"] is None and row["embedding_dim"] == 0
    assert row["landmarks_json"] == "[]"
    assert row["crop_rel_path"] == "cache/faces/bg.webp"


def test_batch_face_action_rejects_duplicates_and_decodes_photo_once(client, studio, monkeypatch):
    from app.services import deferred_faces

    db, _ = studio
    db.execute(
        """INSERT INTO faces(id, photo_id, x, y, w, h, is_background, crop_rel_path, assignment_source)
           VALUES ('bg2', 'p', 0.6, 0.2, 0.25, 0.3, 1, '', 'unassigned')"""
    )
    decode_calls = []
    detect_calls = []
    real_decode = deferred_faces.decode_reduced_bgr

    def counted_decode(*args, **kwargs):
        decode_calls.append(args)
        return real_decode(*args, **kwargs)

    def counted_detect(img, pid, dest, settings):
        detect_calls.append(pid)
        return [
            dict(x=.2, y=.15, w=.25, h=.3, embedding=np.eye(1, 512, 0)[0], yaw=2, sharpness=40, landmarks=[[1, 2]] * 5),
            dict(x=.6, y=.20, w=.25, h=.3, embedding=np.eye(1, 512, 1)[0], yaw=-4, sharpness=44, landmarks=[[3, 4]] * 5),
        ]

    monkeypatch.setattr(deferred_faces, "decode_reduced_bgr", counted_decode)
    monkeypatch.setattr(runtime, "_face_engine", SimpleNamespace(detect_and_analyze=counted_detect))

    # Duplicate face_id rejected with 400 BEFORE decode/detect!
    dup = client.post(FACES + "batch-action", json={
        "action": "confirm",
        "items": [{"face_id": "bg", "person_id": "a"}, {"face_id": "bg", "person_id": "b"}],
    })
    assert dup.status_code == 400
    assert not decode_calls and not detect_calls

    # Missing/non-existent person rejected BEFORE decode/detect!
    bad_assign = client.post(FACES + "bg/assign", json={"person_id": "nonexistent"})
    assert bad_assign.status_code == 404
    assert not decode_calls and not detect_calls

    # Batch confirm BOTH background faces on photo 'p' -> single decode + single detect!
    db.execute("UPDATE persons SET role_tag='教师' WHERE id='b'")
    res = client.post(FACES + "batch-action", json={
        "action": "confirm",
        "items": [{"face_id": "bg", "person_id": "a"}, {"face_id": "bg2", "person_id": "b"}],
    })
    res.raise_for_status()
    assert res.json()["processed"] == 2
    assert len(decode_calls) == 1
    assert len(detect_calls) == 1
    for fid, pid in (("bg", "a"), ("bg2", "b")):
        r = db.fetchone("SELECT is_background, person_id, embedding_dim, crop_rel_path FROM faces WHERE id=?", (fid,))
        assert r["is_background"] == 0 and r["person_id"] == pid and r["embedding_dim"] == 512
        assert r["crop_rel_path"] == f"cache/faces/{fid}.webp"
    op = db.fetchone("SELECT payload_json FROM sync_ops WHERE operation='face.batch_action'")
    payload = json.loads(op["payload_json"])
    by_fid = {it["face_id"]: it for it in payload["items"]}
    assert by_fid["bg"]["person_name"] == "Alice" and by_fid["bg"]["crop_rel_path"] == "cache/faces/bg.webp"
    assert by_fid["bg2"]["person_name"] == "Bob" and by_fid["bg2"]["role_tag"] == "教师"
    assert by_fid["bg2"]["crop_rel_path"] == "cache/faces/bg2.webp"


def test_create_person_records_sync_op_and_merge_clears_contradictory_feedback(client, studio):
    db, _ = studio
    created = client.post("/api/people", json={"name": "王老师", "role_tag": "教研员"}).raise_for_status().json()
    op = db.fetchone("SELECT * FROM sync_ops WHERE operation='person.create' AND entity_id=?", (created["id"],))
    assert op is not None
    assert json.loads(op["payload_json"])["name"] == "王老师"

    # Face 'manual' is confirmed as 'a', and also rejected as 'b'. Merging 'a' into 'b' must remove contradictory 'rejected'.
    db.add_feedback("manual", "b", "rejected")
    client.post("/api/people/b/merge", json={"source_person_id": "a", "async_retrain": False}).raise_for_status()
    fbs = db.fetchall("SELECT feedback_type FROM face_feedback WHERE face_id='manual' AND person_id='b'")
    assert [r["feedback_type"] for r in fbs] == ["confirmed"]


def test_concurrent_recover_crop_singleflight(client, studio):
    from concurrent.futures import ThreadPoolExecutor

    def fetch(_):
        r = client.get(FACES + "bg/crop")
        return r.status_code, len(r.content)

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(fetch, range(6)))
    assert all(code == 200 and size > 100 for code, size in results)
