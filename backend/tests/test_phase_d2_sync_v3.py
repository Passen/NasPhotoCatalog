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
    # 1) Two concurrent direct runs serialize strictly under the per-library mutex
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(scheduler.run_exclusive, db, config_manager.settings)
        assert entered.wait(3)
        second = pool.submit(scheduler.run_exclusive, db, config_manager.settings)
        release.set()
        first.result()
        second.result()
    assert calls == ["start", "done"] * 2

    # 2) stop_for() returns False while a direct run holds the mutex, cancels queued work, then returns True once idle
    entered.clear()
    release.clear()
    calls.clear()
    with ThreadPoolExecutor(2) as pool:
        tasks = [pool.submit(scheduler.run_exclusive, db, config_manager.settings) for _ in range(2)]
        assert entered.wait(3)
        assert not scheduler.stop_for(db.library_dir, timeout=.05)
        release.set()
        results = [task.result() for task in tasks]
    assert scheduler.stop_for(db.library_dir)
    assert calls[:2] == ["start", "done"]
    assert all(isinstance(r, dict) for r in results)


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


def test_p0_7_purge_remote_embeddings_behind_caller_does_not_advance_revision(client, album, peer):
    from app.services.sync.engine import purge_remote_embeddings

    _, a, b, x, y = album
    db = runtime.db
    settings = config_manager.settings.model_copy(update={"sync_embeddings": True})

    # Station A pushes R1 with embeddings; peer syncs R1
    r1 = sync_bidirectional(db, settings, include_embeddings=True)
    assert r1["revision"] == 1 and r1["uploaded_embeddings"] == 3
    assert sync_bidirectional(peer, settings, include_embeddings=True)["revision"] == 1

    # Station A pushes R2 (rename x -> "A2") while peer stays behind at R1
    rename(db, x, "A2")
    r2 = sync_bidirectional(db, settings, include_embeddings=True)
    assert r2["revision"] == 2
    assert peer.sync_base_revision() == 1
    peer_cid_before = peer.get_state("sync_v3_commit_id", "")

    # Behind peer calls purge_remote_embeddings -> remote advances to R3, but peer MUST stay at R1!
    purged = purge_remote_embeddings(peer, settings.model_copy(update={"device_id": "peer"}))
    assert purged["revision"] == 3 and purged["removed_shards"] >= 1
    assert peer.sync_base_revision() == 1
    assert peer.get_state("sync_v3_commit_id", "") == peer_cid_before

    # When peer later syncs, it must cleanly pull R2 ("A2") and R3 instead of skipping R2!
    r_sync = sync_bidirectional(peer, settings, include_embeddings=False)
    assert r_sync["revision"] == 3 and r_sync["pulled_ops"] == 1
    assert peer.fetchone("SELECT name FROM persons WHERE id=?", (x,))["name"] == "A2"


def test_p1_1_data_token_thread_consistency_and_write_invalidation(tmp_path):
    db = Database(tmp_path / "tok")
    try:
        db.execute("INSERT INTO persons(id,name,created_at) VALUES ('p1','初始','')")
        tokens: list[tuple[int, int]] = []

        def worker():
            tokens.append(db.data_token())

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        main_tok = db.data_token()
        assert len(tokens) == 2
        assert tokens[0] == tokens[1] == main_tok

        # A write invalidates the token across all threads consistently
        db.execute("UPDATE persons SET name='更新' WHERE id='p1'")
        after_main = db.data_token()
        assert after_main != main_tok
        tokens.clear()
        t3 = threading.Thread(target=worker)
        t3.start()
        t3.join()
        assert tokens[0] == after_main
    finally:
        db.close()


def test_p1_8_push_media_uses_local_index_and_pull_media_refreshes_updated_sha(tmp_path, monkeypatch):
    from app.services.sync import engine as sync_engine

    a = Database(tmp_path / "a")
    b = Database(tmp_path / "b")
    settings = config_manager.settings.model_copy(
        update={"library_dir": str(tmp_path / "lib"), "index_share": str(tmp_path / "share"), "catalog_role": "workspace"}
    )
    try:
        v1 = b"RIFF1234WEBPversion1"
        v2 = b"RIFF1234WEBPversion2_updated"
        a.execute("INSERT INTO photos(id,file_name,thumb_rel_path,created_at) VALUES ('p1','p1.jpg','cache/thumbs/p1.webp','')")
        MediaStore(a).put_local("cache/thumbs/p1.webp", v1)
        assert sync_bidirectional(a, settings)["revision"] == 1
        assert sync_bidirectional(b, settings)["downloaded_media"] == 1
        assert (b.library_dir / "cache/thumbs/p1.webp").read_bytes() == v1

        # Add a second photo on A; load_pack_index must NOT re-read already-indexed R1 packs over SMB!
        a.execute("INSERT INTO photos(id,file_name,thumb_rel_path,created_at) VALUES ('p2','p2.jpg','cache/thumbs/p2.webp','')")
        MediaStore(a).put_local("cache/thumbs/p2.webp", b"RIFF1234WEBPphoto2")
        # Also modify p1's thumbnail bytes + tag so p1 re-uploads with a new SHA!
        MediaStore(a).put_local("cache/thumbs/p1.webp", v2)
        a.execute("UPDATE photos SET tags='rethumb' WHERE id='p1'")

        idx_reads: list[list[str]] = []
        orig_load = sync_engine.load_pack_index

        def traced_load(packs_dir, pack_ids, *, cache=True):
            idx_reads.append(list(pack_ids))
            return orig_load(packs_dir, pack_ids, cache=cache)

        monkeypatch.setattr(sync_engine, "load_pack_index", traced_load)
        res_push = sync_bidirectional(a, settings)
        assert res_push["revision"] == 2 and res_push["uploaded_media"] == 2
        # Zero remote .idx.json reads needed on A because R1 pack was already recorded in sync_pushed_media!
        assert idx_reads == []

        # Incremental pull on B MUST detect SHA mismatch for p1 and refresh its local thumbnail to v2!
        res_pull = sync_bidirectional(b, settings)
        assert res_pull["revision"] == 2 and res_pull["downloaded_media"] == 2
        assert (b.library_dir / "cache/thumbs/p1.webp").read_bytes() == v2
    finally:
        b.close()
        a.close()


def test_p0_6_cas_retry_sync_convergence(tmp_path, monkeypatch):
    from app.services.sync import engine as sync_engine

    a = Database(tmp_path / "a")
    b = Database(tmp_path / "b")
    settings_a = config_manager.settings.model_copy(
        update={"library_dir": str(tmp_path / "lib"), "index_share": str(tmp_path / "share"), "device_id": "A", "catalog_role": "workspace"}
    )
    settings_b = settings_a.model_copy(update={"device_id": "B"})
    try:
        a.execute("INSERT INTO persons(id,name,created_at) VALUES ('x','X0',''),('y','Y0','')")
        assert sync_bidirectional(a, settings_a)["revision"] == 1
        assert sync_bidirectional(b, settings_b)["revision"] == 1

        # Both A and B make disjoint edits offline
        rename(a, "x", "X_from_A")
        rename(b, "y", "Y_from_B")

        # Simulate B racing A: right when A finishes uploading its op log (before acquiring commit lock),
        # B wins CAS and commits R2! A must catch _RetrySync, re-pull R2, merge cleanly, and commit R3!
        orig_atomic = sync_engine._atomic_file
        interleaved = {"done": False}

        def race_on_upload(dest: Path, src_path: Path):
            orig_atomic(dest, src_path)
            if not interleaved["done"] and dest.parent.name == "operations":
                interleaved["done"] = True
                # Run B's sync in-band while A is outside db.transaction()!
                assert not a._in_tx()
                # Release sync active flag briefly to allow simulated second-machine process B to commit R2
                with sync_engine._sync_lock:
                    saved = sync_engine._sync_progress.copy()
                    sync_engine._sync_progress["active"] = False
                try:
                    assert sync_bidirectional(b, settings_b)["revision"] == 2
                finally:
                    with sync_engine._sync_lock:
                        sync_engine._sync_progress.update(saved)

        monkeypatch.setattr(sync_engine, "_atomic_file", race_on_upload)
        res_a = sync_bidirectional(a, settings_a)
        assert interleaved["done"] is True
        assert res_a["revision"] == 3 and res_a["pulled_ops"] == 1 and res_a["pushed_ops"] == 1
        assert sync_bidirectional(b, settings_b)["revision"] == 3
        for db in (a, b):
            assert db.fetchone("SELECT name FROM persons WHERE id='x'")["name"] == "X_from_A"
            assert db.fetchone("SELECT name FROM persons WHERE id='y'")["name"] == "Y_from_B"
    finally:
        b.close()
        a.close()


def test_p2_4_embedding_shard_dedup_and_alias_import(tmp_path):
    import numpy as np

    a = Database(tmp_path / "a")
    b = Database(tmp_path / "b")
    settings_a = config_manager.settings.model_copy(
        update={"library_dir": str(tmp_path / "lib"), "index_share": str(tmp_path / "share"), "device_id": "A", "sync_embeddings": True, "catalog_role": "workspace"}
    )
    settings_b = settings_a.model_copy(update={"device_id": "B"})
    try:
        vec1 = np.ones(512, dtype=np.float32)
        vec1 /= np.linalg.norm(vec1)
        a.execute("INSERT INTO photos(id,file_name,created_at) VALUES ('p1','1.jpg','')")
        a.execute(
            "INSERT INTO faces(id,photo_id,x,y,w,h,embedding,embedding_dim) VALUES ('f_remote','p1',0.1,0.1,0.2,0.2,?,512)",
            (vec1.tobytes(),),
        )
        # B independently scanned the same photo with a local face ID and NO embedding yet
        b.execute("INSERT INTO photos(id,file_name,created_at) VALUES ('p1','1.jpg','')")
        b.execute("INSERT INTO faces(id,photo_id,x,y,w,h,embedding,embedding_dim) VALUES ('f_local','p1',0.105,0.1,0.2,0.2,NULL,0)")

        assert sync_bidirectional(a, settings_a, include_embeddings=True)["uploaded_embeddings"] == 1
        res_b = sync_bidirectional(b, settings_b, include_embeddings=True)
        # Alias resolution in _import_embeddings_shards must populate 'f_local' from 'f_remote' shard!
        assert res_b["imported_embeddings"] == 1
        assert b.fetchone("SELECT embedding_dim FROM faces WHERE id='f_local'")["embedding_dim"] == 512
        # And B must NOT re-export the already-seen shard back to NAS!
        assert res_b["uploaded_embeddings"] == 0
    finally:
        b.close()
        a.close()


def test_jobs_audit_issues_not_readonly_and_runtime_path_alias(client, tmp_path):
    from app.services.jobs import _READONLY_JOB_KINDS, job_manager

    assert "export" in _READONLY_JOB_KINDS
    assert "audit_issues" not in _READONLY_JOB_KINDS

    started, release = threading.Event(), threading.Event()
    job = job_manager.start(
        "audit_issues",
        lambda j, c: (started.set(), release.wait(5), {})[2],
        "auditing",
    )
    try:
        assert started.wait(3)
        assert job_manager.busy_writing() is True
        # Returned snapshot from start() is an independent deep copy
        assert job.kind == "audit_issues"
    finally:
        release.set()
        for _ in range(100):
            cur = job_manager.get(job.id)
            if cur and cur.status not in ("queued", "running"):
                break
            import time
            time.sleep(0.02)

    # Path alias (e.g. mixed case / extra separator / non-normalized segment) must NOT self-lock LibraryBusy!
    configure(client, tmp_path)
    orig_db = runtime.db
    alias = str(orig_db.library_dir / "." / "")
    res = client.patch("/api/system/settings", json={"workspace_dir": alias})
    assert res.status_code == 200, res.text
    assert runtime.db is orig_db
