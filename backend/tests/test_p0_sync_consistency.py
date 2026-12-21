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
