"""An immutable v3 history may rewind and fork without an upload from the old branch."""
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from app.database import Database
from app.services import catalog
from app.services.media_store import MediaStore
from app.services.sync import engine
from test_sync_delta_streaming import rename, stations


def _name(db):
    return db.fetchone("SELECT name FROM persons WHERE id='p'")["name"]


def _share(settings):
    return {str(p): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
            for p in Path(settings.index_share).rglob("*")}


def _photo(a):
    a.execute("""INSERT INTO photos(id,file_name,created_at,thumb_rel_path)
                 VALUES ('pic','photo.jpg','','cache/thumbs/pic.webp')""")
    a.execute("""INSERT INTO faces(id,photo_id,x,y,w,h,embedding,embedding_dim)
                 VALUES ('f','pic',0,0,.5,.5,?,512)""", (bytes(2048),))
    MediaStore(a).put_local("cache/thumbs/pic.webp", b"RIFF0000WEBPimage")


def test_rollback_fork_keeps_backup_private_vectors_and_no_outbound_delta(stations):
    a, b, settings = stations
    _photo(a)
    rename(a, "retained")
    assert engine.sync_bidirectional(a, settings)["revision"] == 2
    rename(a, "abandoned")
    assert engine.sync_bidirectional(a, settings)["revision"] == 3
    assert engine.sync_bidirectional(b, settings)["revision"] == 3
    engine.rollback_revision(a, settings, 2)
    before = _share(settings)
    response = engine.sync_bidirectional(a, settings)
    assert response["recovered"] and response["revision"] == 2 and not response["pushed_ops"]
    with closing(sqlite3.connect(response["backup_path"])) as old:
        assert old.execute("SELECT name FROM persons").fetchone()[0] == "abandoned"
    assert _name(a) == "retained"
    assert a.fetchone("SELECT embedding FROM faces WHERE id='f'")["embedding"] == bytes(2048)
    assert engine.sync_bidirectional(a, settings)["unchanged"]
    assert _share(settings) == before
    rename(a, "fork")
    assert engine.sync_bidirectional(a, settings)["revision"] == 3
    before = _share(settings)
    assert engine.sync_bidirectional(b, settings)["recovered"]
    assert _name(b) == "fork"
    assert engine.sync_bidirectional(b, settings)["unchanged"]
    assert _share(settings) == before


@pytest.mark.parametrize("pending", ["edit", "photo", "corrupt", "catalog"])
def test_recovery_conflicts_or_bad_checkpoint_keep_workstation(stations, pending):
    a, b, settings = stations
    rename(a, "second")
    engine.sync_bidirectional(a, settings)
    engine.sync_bidirectional(b, settings)
    engine.rollback_revision(a, settings, 1)
    root = Path(settings.index_share) / "v3"
    if pending == "edit":
        rename(b, "my edit")
    if pending == "photo":
        _photo(b)
    if pending == "corrupt":
        next((root / "snapshots").glob("*.gz")).write_bytes(b"invalid")
    if pending == "catalog":
        path = root / "manifest.json"
        path.write_text(json.dumps(dict(json.loads(path.read_bytes()), catalog_id="other")))
    before = _share(settings)
    with pytest.raises(ValueError, match="未同步|快照校验失败|切换图库"):
        engine.sync_bidirectional(b, settings)
    assert b.sync_base_revision() == 2
    assert _name(b) == ("my edit" if pending == "edit" else "second")
    assert b.pending_ops_count() == int(pending == "edit")
    assert bool(b.fetchone("SELECT 1 FROM photos WHERE id='pic'")) == (pending == "photo")
    assert _share(settings) == before


def test_reader_v3_no_remote_writes_even_with_embeddings_and_rollback(stations, tmp_path, monkeypatch):
    a, _, settings = stations
    settings = settings.model_copy(update={"sync_embeddings": True, "photo_root": str(tmp_path / "photos")})
    reader = settings.model_copy(update={"catalog_role": "reader"})
    _photo(a)
    assert engine.sync_bidirectional(a, settings)["uploaded_embeddings"] == 1
    with closing(Database(reader.active_dir)) as db:
        # Obsolete v2 cache should disappear when switching to v3.
        db.execute("INSERT INTO nas_state VALUES ('synced_sha','old')")
        db.execute("INSERT INTO persons(id,name,created_at) VALUES ('unused','old','')")
        before = _share(settings)
        with monkeypatch.context() as env:
            env.setenv("NAS_CATALOG_READONLY", "1")
            result = catalog.sync(db, reader)
            assert result["revision"] == 2 and result["persons"] == 1
            assert result["downloaded_media"] == result["faces"] == result["photos"] == 1
            assert db.fetchone("SELECT embedding FROM faces")["embedding"] is None
            assert MediaStore(db).read_bytes("thumb-pic") == b"RIFF0000WEBPimage"
            assert catalog.sync(db, reader)["unchanged"]
        assert _share(settings) == before
        rename(a, "renamed")
        engine.sync_bidirectional(a, settings)
        before = _share(settings)
        assert catalog.sync(db, reader)["pulled_ops"] == 1
        assert _name(db) == "renamed" and _share(settings) == before
        engine.rollback_revision(a, settings, 1)
        before = _share(settings)
        assert catalog.sync(db, reader)["recovered"]
        assert _name(db) == "initial" and not db.fetchone("SELECT 1 FROM photos")
        assert _share(settings) == before


def test_reader_cancel_log_preserves_old_index(stations, tmp_path, monkeypatch):
    a, _, settings = stations
    reader = settings.model_copy(update={"photo_root": str(tmp_path), "catalog_role": "reader"})
    with closing(Database(reader.active_dir)) as db:
        catalog.sync(db, reader)
        rename(a, "renamed")
        engine.sync_bidirectional(a, settings)
        before = _share(settings)
        def cancel(*args):
            assert catalog.get_transfer_progress()["action"] == "reader_v3"
            assert catalog.cancel_transfer()
        monkeypatch.setattr(engine, "_sync_add_bytes", cancel)
        with pytest.raises(ValueError, match="已取消"):
            catalog.sync(db, reader)
        assert _name(db) == "initial" and _share(settings) == before


def test_lost_staged_log_never_published(stations, monkeypatch):
    a, _, settings = stations
    rename(a, "second")
    original = engine._atomic_file
    def lost(path, source):
        original(path, source)
        if path.parent.name == "operations":
            path.unlink()
    monkeypatch.setattr(engine, "_atomic_file", lost)
    with pytest.raises(ValueError, match="待提交文件缺失"):
        engine.sync_bidirectional(a, settings)
    assert engine.list_revisions(settings)[0]["revision"] == 1
    assert a.sync_base_revision() == a.pending_ops_count() == 1


def test_p1_7_snapshot_table_order_and_legacy_snapshot_compat(tmp_path):
    import gzip
    import hashlib

    assert engine._SNAP_TABLES.index("person_merges") < engine._SNAP_TABLES.index("persons")
    assert engine._SNAP_TABLES.index("tombstones") < engine._SNAP_TABLES.index("photos")

    # Verify legacy snapshot where person_merges & tombstones appear LAST still reconciles cleanly
    v3 = tmp_path / "share" / "v3"
    (v3 / "snapshots").mkdir(parents=True)
    lines = [
        {"t": "persons", "d": {"id": "src", "name": "旧名", "role_tag": "", "cover_face_id": None, "manual_cover_face_id": None, "threshold_override": None, "created_at": ""}},
        {"t": "persons", "d": {"id": "tgt", "name": "新名", "role_tag": "", "cover_face_id": None, "manual_cover_face_id": None, "threshold_override": None, "created_at": ""}},
        {"t": "photos", "d": {"id": "ph1", "file_name": "a.jpg", "jpg_rel_path": "a.jpg", "raw_rel_path": "", "source_signature": "", "thumb_rel_path": "", "batch_name": "", "stage": "", "tags": "", "captured_at": "", "width": 0, "height": 0, "dhash": "0", "scanned": 1, "use_raw": 0, "created_at": "", "archived": 0}},
        {"t": "faces", "d": {"id": "f1", "photo_id": "ph1", "x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2, "det_score": 0.9, "sharpness": 80.0, "salience_score": 0.5, "yaw": 0.0, "pitch": 0.0, "is_background": 0, "crop_rel_path": "", "person_id": "src", "suggested_person_id": None, "cluster_id": None, "assignment_source": "manual", "confidence": 1.0}},
        {"t": "person_merges", "d": {"source_person_id": "src", "target_person_id": "tgt", "merged_at": ""}},
        {"t": "tombstones", "d": {"entity_type": "person", "entity_id": "src", "deleted_at": "", "commit_id": ""}},
    ]
    raw = gzip.compress("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in lines).encode("utf-8"), mtime=0)
    sha = hashlib.sha256(raw).hexdigest()
    snap_name = f"{sha[:16]}.jsonl.gz"
    (v3 / "snapshots" / snap_name).write_bytes(raw)

    db = Database(tmp_path / "legacy_boot")
    try:
        engine._apply_snapshot_bootstrap(db, v3, snap_name, sha)
        assert db.fetchall("SELECT id FROM persons") == [{"id": "tgt"}]
        assert db.fetchone("SELECT person_id FROM faces WHERE id='f1'")["person_id"] == "tgt"
    finally:
        db.close()


def test_p2_1_replace_with_retry_and_cancellable_commit_lock(tmp_path, monkeypatch):
    import os
    from app.services.sync import locking, packs

    src = tmp_path / "a.tmp"
    dst = tmp_path / "a.dst"
    src.write_bytes(b"hello")
    attempts = {"n": 0}
    orig_replace = os.replace

    def flaky_replace(s, d):
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise PermissionError("transient AV lock")
        return orig_replace(s, d)

    monkeypatch.setattr(os, "replace", flaky_replace)
    packs.replace_with_retry(src, dst)
    assert attempts["n"] == 3 and dst.read_bytes() == b"hello"

    # Cancellable smb_commit_lock must abort promptly instead of blocking 20s!
    lock_path = tmp_path / "commit.lock"
    with locking.smb_commit_lock(lock_path, timeout_s=5.0):
        checks = {"n": 0}

        def cancel_after_one():
            checks["n"] += 1
            if checks["n"] >= 2:
                raise ValueError("同步已取消")

        with pytest.raises(ValueError, match="已取消"):
            with locking.smb_commit_lock(lock_path, timeout_s=20.0, check_cancel=cancel_after_one):
                pass
        assert checks["n"] == 2
