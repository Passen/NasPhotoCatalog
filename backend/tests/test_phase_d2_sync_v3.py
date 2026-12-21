import gzip
import json
import shutil
import struct
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import config_manager
from app.database import Database
from app.runtime import runtime
from app.services import catalog
from app.services.face_learning import ActiveFaceLearner, face_learner_scheduler as scheduler
from app.services.media_store import MediaStore
from app.services.sync.engine import check_disk_space, sync_bidirectional
from test_catalog import client, API, configure, image_file, scan
from test_phase_c_ux import album

SYNC = "/api/system/sync/"


@pytest.fixture
def peer(tmp_path):
    db = Database(tmp_path / "peer")
    yield db
    db.close()


def test_publish_plan(client, tmp_path, monkeypatch, peer):
    root = configure(client, tmp_path)
    image_file(root / "sample.jpg")
    scan(client, root)

    def preview():
        return client.get(API + "preview").raise_for_status().json()["plan_id"]

    def publish(plan):
        return client.post(API + "publish", params={"plan_id": plan})

    assert publish(preview()).status_code == 200
    plan = preview()
    runtime.db.execute("UPDATE photos SET tags='changed'")
    assert publish(plan).status_code == 409
    plan = preview()
    folder = Path(config_manager.settings.index_share)
    (folder / "media" / "thumb-orphan.webp").write_bytes(b"old")
    assert publish(plan).status_code == 409
    plan = preview()
    cached = catalog._PREPARED_PLAN
    catalog._PREPARED_PLAN = (*cached[:2], 0, *cached[3:])
    assert publish(plan).status_code == 409
    monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(free=0))
    with pytest.raises(ValueError, match="空间不足"):
        check_disk_space(peer.library_dir, 1)
    with pytest.raises(ValueError, match="空间不足"):
        catalog._sync_v2(peer, folder)


def test_learning_mutex(client, album, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    calls = []

    def train(self, **kwargs):
        calls.append("start")
        entered.set()
        assert release.wait(5)
        calls.append("done")
        return {}

    monkeypatch.setattr(ActiveFaceLearner, "retrain_and_reclassify", train)
    db = runtime.db
    with ThreadPoolExecutor(2) as pool:
        tasks = [pool.submit(scheduler.run_exclusive, db, config_manager.settings) for _ in range(2)]
        assert entered.wait(3)
        assert not scheduler.stop_for(db.library_dir, timeout=.05)
        release.set()
        for task in tasks:
            task.result()
    assert scheduler.stop_for(db.library_dir)
    assert calls == ["start", "done"] * 2


def rename(db, pid, name):
    with db.transaction() as conn:
        conn.execute("UPDATE persons SET name=? WHERE id=?", (name, pid))
        db.record_op_in(conn, device_id=db.library_dir.name, entity_type="person",
                        entity_id=pid, operation="person.update", payload={"name": name})


def test_nonempty(client, album, peer):
    _, a, b, x, y = album
    settings = config_manager.settings
    sync_bidirectional(runtime.db, settings)
    peer.execute("INSERT INTO photos(id,file_name,created_at) VALUES (?, 'mine',''),('extra','extra','')", (a,))
    peer.execute("INSERT INTO persons(id,name,created_at) VALUES (?, 'local','')", (x,))
    peer.execute("""INSERT INTO faces(id,photo_id,x,y,w,h,person_id,assignment_source)
                    VALUES ('one',?,0,0,1,1,?,'manual')""", (a, x))
    peer.execute("INSERT INTO persons(id,name,created_at) VALUES ('local-id','Bob','')")
    peer.execute("""INSERT INTO faces(id,photo_id,x,y,w,h,person_id,assignment_source)
                    VALUES ('extra-face','extra',0,0,1,1,'local-id','manual')""")
    sync_bidirectional(peer, settings)
    assert peer.fetchone("SELECT name FROM persons WHERE id=?", (x,))["name"] == "local"
    assert peer.fetchone("SELECT file_name FROM photos WHERE id=?", (a,))["file_name"] == "mine"
    assert peer.fetchone("SELECT w FROM faces WHERE id='one'")["w"] == 1
    assert peer.fetchone("SELECT id FROM faces WHERE id='three'")
    assert peer.fetchone("SELECT id FROM persons WHERE id=?", (y,))
    sync_bidirectional(runtime.db, settings)
    assert runtime.db.fetchone("SELECT id FROM photos WHERE id='extra'")
    assert runtime.db.fetchone("SELECT person_id FROM faces WHERE id='extra-face'")["person_id"] == "local-id"
    peer.execute("UPDATE photos SET archived=1 WHERE id='extra'")
    sync_bidirectional(peer, settings)
    sync_bidirectional(runtime.db, settings)
    assert not runtime.db.fetchone("SELECT id FROM visible_photos WHERE id='extra'")


def test_roundtrip(client, album, peer):
    _, a, b, x, y = album
    db = runtime.db
    settings = config_manager.settings.model_copy(update={"sync_embeddings": True, "device_id": "B"})
    root = Path(settings.index_share) / "v3"

    def run():
        response = client.post(SYNC + "run", json={"include_embeddings": True})
        assert response.status_code == 200, response.text
        return response.json()

    assert run()["revision"] == 1
    first = next((root / "revisions").glob("*.json"))
    original = first.read_bytes()
    assert list((root / "packs").glob("*.npcp"))
    data = gzip.decompress(next((root / "embeddings").glob("*/*.npce.gz")).read_bytes())
    assert len(data) - 4 - struct.unpack("<I", data[:4])[0] == 3 * 512 * 2
    result = sync_bidirectional(peer, settings)
    assert result["imported_embeddings"] == 3 and result["downloaded_media"] >= 2
    rel = peer.fetchone("SELECT thumb_rel_path FROM photos WHERE id=?", (a,))["thumb_rel_path"]
    path = peer.library_dir / rel
    expected = path.read_bytes()
    path.unlink()
    assert MediaStore(peer, settings.index_share).read_bytes("thumb-" + a, rel) == expected
    assert path.read_bytes() == expected
    for station in (db, peer):
        station.execute("INSERT OR REPLACE INTO photo_visual_sigs VALUES (?, 'sig', X'01', X'02', X'03')", (a,))
        station.execute("""CREATE TRIGGER no_delete BEFORE DELETE ON photos
                           BEGIN SELECT RAISE(ABORT, 'unexpected delete'); END""")
    signatures = {s: s.fetchall("SELECT * FROM photo_visual_sigs ORDER BY photo_id") for s in (db, peer)}
    rename(db, x, "A1")
    rename(peer, y, "B1")
    run()
    assert sync_bidirectional(peer, settings)["auto_merged"] == 1
    assert client.get(SYNC + "check").json()["has_update"]
    run()
    for station in (db, peer):
        assert {r["name"] for r in station.fetchall("SELECT name FROM persons")} == {"A1", "B1"}
        assert station.fetchall("SELECT * FROM photo_visual_sigs ORDER BY photo_id") == signatures[station]
    for choice, winner in [("keep_local", "local"), ("keep_remote", "remote")]:
        rename(db, x, "local" + choice)
        rename(peer, x, "remote" + choice)
        sync_bidirectional(peer, settings)
        assert run()["status"] == "conflicts"
        conflict, = client.get(SYNC + "conflicts").json()["conflicts"]
        assert client.post(SYNC + "conflicts/" + conflict["id"] + "/resolve", json={"choice": choice}).is_success
        assert run()["status"] == "synced"
        sync_bidirectional(peer, settings)
        for station in (db, peer):
            assert station.fetchone("SELECT name FROM persons WHERE id=?", (x,))["name"] == winner + choice
    history = client.get(SYNC + "revisions").json()["revisions"]
    assert client.post(SYNC + "rollback", json={"revision": history[1]["revision"]}).is_success
    assert json.loads((root / "manifest.json").read_bytes())["commit_id"] == history[1]["commit_id"]
    assert first.read_bytes() == original


def test_incremental_batches(peer, monkeypatch):
    from app.services.sync.engine import _collect_unpushed_photo_ops, _record_pushed_photo_sigs

    with peer.transaction() as conn:
        conn.executemany("INSERT INTO photos(id,file_name,created_at) VALUES (?, 'sample','')",
                         ((str(n),) for n in range(1001)))
    queries = []
    fetch = peer.fetchall

    def traced(sql, *args):
        queries.append(sql)
        return fetch(sql, *args)

    monkeypatch.setattr(peer, "fetchall", traced)
    ops = _collect_unpushed_photo_ops(peer, "device")
    assert len(ops) == 1001 and len(queries) == 4
    with peer.transaction() as conn:
        _record_pushed_photo_sigs(conn, (op["payload"]["photo"] for op in ops))
    queries.clear()
    assert not _collect_unpushed_photo_ops(peer, "device")
    assert len(queries) == 1
    peer.execute("UPDATE photos SET tags='changed' WHERE id='42'")
    changed, = _collect_unpushed_photo_ops(peer, "device")
    assert changed["entity_id"] == "42"
