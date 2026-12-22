import pytest

from app.config import config_manager
from app.database import Database
from app.routers import people
from app.runtime import runtime
from app.services.nas_folders import change_scope, read_scope
from app.services.sync.engine import _collect_unpushed_photo_ops, sync_bidirectional
from app.services.sync.merge import _apply_single_op_in, resolve_conflict
from test_catalog import client, configure, image_file, scan


@pytest.fixture
def pair(client, tmp_path):
    root = configure(client, tmp_path)
    b = Database(tmp_path / "peer")
    try:
        yield runtime.db, b, root
    finally:
        b.close()


def sync(db):
    return sync_bidirectional(db, config_manager.settings.model_copy(update={"device_id": db.library_dir.name}))


def seed(db, ids=("one",), shift=0):
    db.execute("""INSERT INTO photos(id,file_name,jpg_rel_path,rel_dir,thumb_rel_path,created_at)
                  VALUES ('p','IMG_0012.JPG','album/sub/IMG_0012.JPG','album/sub/','cache/thumbs/p.webp','')""")
    for index, fid in enumerate(ids):
        db.execute("""INSERT INTO faces(id,photo_id,x,y,w,h,crop_rel_path)
                      VALUES (?,'p',?,0,.2,.2,?)""", (fid, index*.3+shift, f"cache/faces/{fid}.webp"))


def edit(db, operation, eid, **payload):
    op = dict(operation=operation, entity_type=operation.split(".")[0], entity_id=eid, payload=payload)
    with db.transaction() as conn:
        _apply_single_op_in(conn, db, op, affected_persons=set())
        db.record_op_in(conn, device_id=db.library_dir.name, **op)


@pytest.mark.parametrize("legacy", [False, True])
def test_p0_1_person_merge_syncs_to_peer(pair, monkeypatch, legacy):
    a, b, _ = pair
    seed(a, ("one", "two"))
    edit(a, "face.assign", "one", person_id="x", person_name="张老师")
    edit(a, "face.assign", "two", person_id="y", person_name="张老师2")
    a.add_feedback("one", "y", "confirmed")
    sync(a)
    sync(b)
    monkeypatch.setattr(people, "trigger_learning", lambda *args, **kwargs: {})
    people.merge_persons("x", people.MergeRequest(source_person_id="y"))
    if legacy:
        a.execute("UPDATE sync_ops SET entity_id='y' WHERE operation='person.merge'")
    sync(a)
    sync(b)
    assert b.fetchall("SELECT name FROM persons") == [{"name": "张老师"}]
    assert len(b.fetchall("SELECT id FROM faces WHERE person_id='x'")) == 2
    assert not b.fetchone("SELECT * FROM face_feedback WHERE person_id='y'")
    assert b.fetchone("SELECT * FROM tombstones WHERE entity_id='y'")


def test_p0_2_folder_remove_syncs_to_peer(pair):
    a, b, _ = pair
    seed(a)
    edit(a, "face.assign", "one", person_id="x", person_name="张老师")
    sync(a)
    sync(b)
    paths = [b.library_dir / rel for rel in ("cache/thumbs/p.webp", "cache/faces/one.webp")]
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"cache")
    b.execute("UPDATE photos SET rel_dir=''")
    change_scope(config_manager, a, [], "album", excluded=["album"], root_mode=True)
    sync(a)
    sync(b)
    for table in ("photos", "faces", "face_feedback", "sync_pushed_photos"):
        assert not b.fetchone(f"SELECT * FROM {table}")
    assert not any(path.exists() for path in paths)
    assert read_scope(b)["excluded"] == ["album"]
    assert b.fetchone("SELECT * FROM tombstones WHERE entity_id='p'")
    assert not _collect_unpushed_photo_ops(b, "peer")


@pytest.mark.parametrize("bootstrap", [True, False])
def test_p0_3_independent_scans_dedup_faces(pair, bootstrap):
    a, b, _ = pair
    if not bootstrap:
        a.execute("INSERT INTO persons(id,name,created_at) VALUES ('z','其他','')")
        sync(a)
        sync(b)
    seed(a, ("remote",))
    seed(b, ("local",), .01)
    edit(a, "face.assign", "remote", person_id="x", person_name="王老师")
    sync(a)
    sync(b)
    assert b.fetchall("SELECT id,person_id FROM faces") == [{"id": "local", "person_id": "x"}]
    assert b.fetchone("SELECT * FROM face_feedback WHERE face_id='local'")
    edit(a, "face.assign", "remote", person_id="y", person_name="张老师")
    sync(a)
    sync(b)
    assert b.fetchone("SELECT person_id FROM faces")["person_id"] == "y"
    edit(b, "face.set_background", "local", is_background=True)
    sync(b)
    sync(a)
    assert a.fetchone("SELECT is_background FROM faces")["is_background"]


@pytest.mark.parametrize("mode", ["single", "remote_batch", "local_batch"])
def test_p0_4_assign_vs_background_conflict_and_partial_batch_merge(pair, mode):
    a, b, _ = pair
    ids = ["one", "two", "three"]
    seed(a, ids)
    sync(a)
    sync(b)
    if mode == "remote_batch":
        edit(a, "cluster.name", "c", assigned_face_ids=ids, person_id="x", name="王老师")
        edit(b, "face.set_background", "one", is_background=True)
    else:
        edit(a, "face.set_background", "one", is_background=True)
        if mode == "single":
            edit(b, "face.assign", "one", person_id="x", person_name="王老师")
        else:
            edit(b, "face.batch_action", "c", action="confirm",
                 items=[dict(face_id=f, person_id="x", person_name="王老师") for f in ids])
    sync(a)
    conflict, = sync(b)["conflicts"]
    assert conflict["field_name"] == "face_state"
    assert all(v in conflict["summary"] for v in ("王老师", "IMG_0012.JPG", "路人"))
    assert conflict["remote"]["face_crop_url"].endswith("/one/crop")
    if mode == "local_batch":
        assert b.pending_ops_count() == 2
    if mode != "remote_batch":
        assert b.fetchone("SELECT person_id FROM faces WHERE id='one'")["person_id"] == "x"
    resolve_conflict(b, conflict["id"], "keep_local")
    sync(b)
    sync(a)
    for db in (a, b):
        assert db.fetchone("SELECT is_background FROM faces WHERE id='one'")["is_background"] == (mode == "remote_batch")
        if mode != "single":
            assert len(db.fetchall("SELECT id FROM faces WHERE id!='one' AND person_id='x'")) == 2


def test_p0_5_photo_rename_detected_and_synced(pair, client):
    a, b, root = pair
    original = image_file(root / "old" / "old.jpg")
    scan(client, root)
    sync(a)
    sync(b)
    before = a.fetchone("SELECT * FROM photos")
    a.execute("UPDATE sync_pushed_photos SET sig='legacy'")
    assert len(_collect_unpushed_photo_ops(a, "a")) == 1
    sync(a)
    sync(b)
    target = root / "new" / "new.jpg"
    target.parent.mkdir()
    stamp = original.stat().st_mtime_ns
    original.rename(target)
    assert target.stat().st_mtime_ns == stamp
    scan(client, root)
    op, = _collect_unpushed_photo_ops(a, "a")
    assert op["entity_id"] == before["id"]
    sync(a)
    sync(b)
    photo, = b.fetchall("SELECT * FROM photos")
    assert (photo["file_name"], photo["jpg_rel_path"], photo["rel_dir"]) == ("new.jpg", "new/new.jpg", "new/")
    assert not _collect_unpushed_photo_ops(b, "b")


def test_p0_8_batch_action_confirm_unknown_person_and_reject_syncs_hard_negative(pair):
    from app.services.sync.merge import merge_and_apply_remote_ops

    a, b, _ = pair
    seed(a, ("one", "two"))
    edit(a, "face.assign", "one", person_id="x", person_name="张老师")
    sync(a)
    sync(b)

    # Confirm referencing an unknown/deleted person (without person_name) must NOT raise FOREIGN KEY crash!
    merge_and_apply_remote_ops(
        b,
        [
            {
                "op_id": "confirm-unknown",
                "entity_type": "face",
                "entity_id": "two",
                "operation": "face.batch_action",
                "payload": {"action": "confirm", "items": [{"face_id": "two", "person_id": "ghost_person"}]},
                "created_at": "2026-12-22T00:00:00",
            }
        ],
        commit_id="c2",
        revision=2,
    )
    assert b.fetchone("SELECT person_id FROM faces WHERE id='two'")["person_id"] is None
    assert not b.fetchone("PRAGMA foreign_key_check")

    # Batch reject payload carries rejected_person_id while person_id is None -> must sync hard-negative to peer!
    with a.transaction() as conn:
        conn.execute(
            "UPDATE faces SET person_id=NULL, suggested_person_id=NULL, assignment_source='unassigned', confidence=0 WHERE id='one'"
        )
        a.add_feedback_in(conn, "one", "x", "rejected")
        a.record_op_in(
            conn,
            device_id="a",
            entity_type="face",
            entity_id="one",
            operation="face.batch_action",
            payload={
                "action": "reject",
                "items": [{"face_id": "one", "person_id": None, "is_background": False, "rejected_person_id": "x"}],
            },
        )
    sync(a)
    sync(b)
    assert b.fetchone("SELECT person_id FROM faces WHERE id='one'")["person_id"] is None
    fb = b.fetchone("SELECT feedback_type FROM face_feedback WHERE face_id='one' AND person_id='x'")
    assert fb is not None and fb["feedback_type"] == "rejected"


def test_p1_5_promoted_background_crop_and_media_sync_to_peer(pair):
    from app.services.media_store import MediaStore

    a, b, _ = pair
    a.execute(
        """INSERT INTO photos(id,file_name,jpg_rel_path,rel_dir,thumb_rel_path,created_at)
           VALUES ('p','IMG_BG.JPG','album/IMG_BG.JPG','album/','cache/thumbs/p.webp','')"""
    )
    a.execute("INSERT INTO faces(id,photo_id,x,y,w,h,is_background,crop_rel_path) VALUES ('bg1','p',0.1,0.1,0.2,0.2,1,'')")
    thumb_bytes = b"RIFF1234WEBPthumbdata"
    MediaStore(a).put_local("cache/thumbs/p.webp", thumb_bytes)
    sync(a)
    sync(b)
    assert b.fetchone("SELECT is_background, crop_rel_path FROM faces WHERE id='bg1'") == {
        "is_background": 1,
        "crop_rel_path": "",
    }
    assert not (b.library_dir / "cache/faces/bg1.webp").exists()

    # Promote background face on station A and generate its deferred crop
    crop_bytes = b"RIFF5678WEBPfacecropdata"
    MediaStore(a).put_local("cache/faces/bg1.webp", crop_bytes)
    with a.transaction() as conn:
        a.get_or_create_person_in(conn, "赵老师")
        pid = conn.execute("SELECT id FROM persons WHERE name='赵老师'").fetchone()[0]
        conn.execute(
            "UPDATE faces SET is_background=0, person_id=?, assignment_source='manual', confidence=1.0, crop_rel_path='cache/faces/bg1.webp' WHERE id='bg1'",
            (pid,),
        )
        a.record_op_in(
            conn,
            device_id="a",
            entity_type="face",
            entity_id="bg1",
            operation="face.assign",
            payload={"person_id": pid, "person_name": "赵老师", "role_tag": ""},
        )
    push_res = sync(a)
    assert push_res["uploaded_media"] == 1 and push_res["uploaded_packs"] == 1
    pull_res = sync(b)
    assert pull_res["downloaded_media"] == 1
    assert b.fetchone("SELECT is_background, crop_rel_path FROM faces WHERE id='bg1'") == {
        "is_background": 0,
        "crop_rel_path": "cache/faces/bg1.webp",
    }
    assert (b.library_dir / "cache/faces/bg1.webp").read_bytes() == crop_bytes


def test_p1_6_person_merge_clears_contradictory_rejected_feedback(pair, monkeypatch):
    a, b, _ = pair
    seed(a, ("one", "two"))
    edit(a, "face.assign", "one", person_id="x", person_name="张老师")
    edit(a, "face.assign", "two", person_id="y", person_name="张老师2")
    # Face 'two' was previously rejected from 'x' and confirmed for 'y'
    a.add_feedback("two", "x", "rejected")
    sync(a)
    sync(b)
    assert b.fetchone("SELECT 1 FROM face_feedback WHERE face_id='two' AND person_id='x' AND feedback_type='rejected'")

    monkeypatch.setattr(people, "trigger_learning", lambda *args, **kwargs: {})
    people.merge_persons("x", people.MergeRequest(source_person_id="y"))
    sync(a)
    sync(b)
    # On peer B, replaying person.merge must drop the contradictory ('two', 'x', 'rejected') row while keeping 'confirmed'
    fbs = b.fetchall("SELECT feedback_type FROM face_feedback WHERE face_id='two' AND person_id='x'")
    assert fbs == [{"feedback_type": "confirmed"}]


def test_p1_2_multi_edit_conflict_keep_remote_no_leak_and_subsequent_remote_blocked(pair):
    from app.services.sync.merge import resolve_all_conflicts

    a, b, _ = pair
    seed(a, ("one",))
    edit(a, "face.assign", "one", person_id="x", person_name="初始名")
    sync(a)
    sync(b)

    # Local B edits person x name TWICE offline (L1 -> Draft1, L2 -> FinalLocal)
    edit(b, "person.update", "x", name="Draft1")
    edit(b, "person.update", "x", name="FinalLocal")
    # Remote A edits person x name TWICE (R1 -> Remote1, R2 -> Remote2) and pushes
    edit(a, "person.update", "x", name="Remote1")
    edit(a, "person.update", "x", name="Remote2")
    sync(a)

    res = sync(b)
    assert res["status"] == "conflicts"
    # Both R1 and R2 must be blocked by conflict (R2 must NOT silently overwrite local 'FinalLocal'!)
    assert len(res["conflicts"]) == 2
    assert b.fetchone("SELECT name FROM persons WHERE id='x'")["name"] == "FinalLocal"
    # ALL local pending edits (L1 and L2) must be marked 'conflict' (zero pending edits left!)
    assert b.pending_ops_count() == 0

    # Resolve all conflicts as keep_remote -> R1 then R2 apply, BOTH L1 & L2 dropped, nothing leaks on next sync!
    resolve_all_conflicts(b, "keep_remote")
    assert b.pending_ops_count() == 0
    assert b.fetchone("SELECT name FROM persons WHERE id='x'")["name"] == "Remote2"
    res2 = sync(b)
    assert res2["pushed_ops"] == 0 and res2["status"] == "synced"
    sync(a)
    assert a.fetchone("SELECT name FROM persons WHERE id='x'")["name"] == "Remote2"
    assert b.fetchone("SELECT name FROM persons WHERE id='x'")["name"] == "Remote2"


def test_p1_2_person_delete_vs_face_assign_conflict_keep_remote(pair):
    a, b, _ = pair
    seed(a, ("one", "two"))
    edit(a, "face.assign", "one", person_id="x", person_name="张老师")
    edit(a, "face.assign", "two", person_id="y", person_name="李老师")
    sync(a)
    sync(b)

    # Local B deletes person x while remote A assigns face two -> person x
    edit(b, "person.delete", "x", person_id="x")
    edit(a, "face.assign", "two", person_id="x", person_name="张老师")
    sync(a)
    res = sync(b)
    assert res["status"] == "conflicts" and len(res["conflicts"]) == 1
    # Choosing keep_remote removes local tombstone, recreates x cleanly, and applies face.assign!
    resolve_conflict(b, res["conflicts"][0]["id"], "keep_remote")
    assert not b.fetchone("SELECT 1 FROM tombstones WHERE entity_type='person' AND entity_id='x'")
    assert b.fetchone("SELECT name FROM persons WHERE id='x'")["name"] == "张老师"
    assert b.fetchone("SELECT person_id FROM faces WHERE id='two'")["person_id"] == "x"
    assert sync(b)["pushed_ops"] == 0


@pytest.mark.parametrize("choice", ["keep_remote", "keep_local"])
def test_p1_2_symmetric_cross_merge_convergence(pair, choice):
    a, b, _ = pair
    seed(a, ("one", "two"))
    edit(a, "face.assign", "one", person_id="x", person_name="张老师")
    edit(a, "face.assign", "two", person_id="y", person_name="李老师")
    sync(a)
    sync(b)

    # Symmetric cross-merge: A merges y -> x, B merges x -> y
    edit(a, "person.merge", "x", source_person_id="y", target_person_id="x", target_name="张老师")
    edit(b, "person.merge", "y", source_person_id="x", target_person_id="y", target_name="李老师")
    sync(b)
    res_m = sync(a)
    assert res_m["status"] == "conflicts" and len(res_m["conflicts"]) == 1
    resolve_conflict(a, res_m["conflicts"][0]["id"], choice)
    sync(a)
    sync(b)
    expected = [{"id": "y", "name": "李老师"}] if choice == "keep_remote" else [{"id": "x", "name": "张老师"}]
    winner_id = expected[0]["id"]
    assert a.fetchall("SELECT id, name FROM persons") == expected
    assert b.fetchall("SELECT id, name FROM persons") == expected
    assert len(a.fetchall("SELECT id FROM faces WHERE person_id=?", (winner_id,))) == 2
    assert len(b.fetchall("SELECT id FROM faces WHERE person_id=?", (winner_id,))) == 2


def test_p1_3_readd_removed_folder_clears_tombstones_and_syncs(pair, client):
    a, b, root = pair
    jpg = image_file(root / "album" / "readd.jpg", seed=55)
    scan(client, root)
    pid = a.fetchone("SELECT id FROM photos")["id"]
    sync(a)
    sync(b)
    assert b.fetchone("SELECT id FROM photos WHERE id=?", (pid,))

    # Remove folder 'album' and sync removal to peer B
    change_scope(config_manager, a, [], "album", excluded=["album"], root_mode=True)
    sync(a)
    res_rm = sync(b)
    assert res_rm["source_scope_changed"] is True
    assert not b.fetchone("SELECT 1 FROM photos")
    assert b.fetchone("SELECT 1 FROM tombstones WHERE entity_type='photo' AND entity_id=?", (pid,))

    # Re-add folder 'album', rescan original file (same photo_id!), and sync -> must clear tombstones and sync cleanly!
    change_scope(config_manager, a, [], "", excluded=[], root_mode=True)
    scan(client, root)
    assert a.fetchone("SELECT id FROM photos WHERE id=?", (pid,))
    push_res = sync(a)
    assert push_res["pushed_ops"] >= 2  # folder.scope + photo.upsert
    pull_res = sync(b)
    assert pull_res["source_scope_changed"] is True
    assert b.fetchone("SELECT id FROM photos WHERE id=?", (pid,))
    assert not b.fetchone("SELECT 1 FROM tombstones WHERE entity_type='photo' AND entity_id=?", (pid,))
    assert jpg.exists()


def test_p2_2_remote_restore_clears_cluster_id(pair):
    from app.services import review_actions
    from app.services.sync.merge import _resolve_merged_person

    a, _, _ = pair
    seed(a, ("one",))
    a.execute("UPDATE faces SET cluster_id=77 WHERE id='one'")
    snap = a.read_query(lambda c: review_actions.snapshot(c, "one"))
    assert snap["face"]["cluster_id"] == 77
    a.execute("UPDATE faces SET cluster_id=NULL WHERE id='one'")

    # Local restore (resolve=None) keeps local cluster_id
    with a.transaction() as conn:
        review_actions.restore_in(conn, "one", dict(snap, changed_people=[]), set(), resolve=None)
    assert a.fetchone("SELECT cluster_id FROM faces WHERE id='one'")["cluster_id"] == 77

    # Remote replay (resolve is not None) must NOT replay sender's workstation-local cluster_id
    with a.transaction() as conn:
        review_actions.restore_in(conn, "one", dict(snap, changed_people=[]), set(), resolve=_resolve_merged_person)
    assert a.fetchone("SELECT cluster_id FROM faces WHERE id='one'")["cluster_id"] is None
