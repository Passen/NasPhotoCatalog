"""V3 incrementals must stay bounded and cancellable even when there are no media packs."""
import gzip
import json
import tracemalloc
from pathlib import Path

import pytest

from app.config import AppSettings
from app.database import Database
from app.services.sync import engine, merge


@pytest.fixture
def stations(tmp_path):
    a, b = Database(tmp_path / "a"), Database(tmp_path / "b")
    settings = AppSettings(library_dir=str(tmp_path / "libs"), index_share=str(tmp_path / "share"))
    try:
        a.execute("INSERT INTO persons(id,name,created_at) VALUES ('p','initial','')")
        assert engine.sync_bidirectional(a, settings)["revision"] == 1
        assert engine.sync_bidirectional(b, settings)["revision"] == 1
        yield a, b, settings
    finally:
        b.close()
        a.close()


def rename(db, name):
    with db.transaction() as c:
        c.execute("UPDATE persons SET name=? WHERE id='p'", (name,))
        db.record_op_in(c, device_id="A", entity_type="person", entity_id="p",
                        operation="person.update", payload={"name": name})


def test_delta_batched_photos_and_legacy_peer(stations, monkeypatch):
    a, b, settings = stations
    with a.transaction() as conn:
        conn.executemany("INSERT INTO photos(id,file_name,created_at) VALUES (?, 'test.jpg','')",
                         ((str(i),) for i in range(1050)))
        conn.executemany("INSERT INTO faces(id,photo_id,x,y,w,h) VALUES (?,?,0,0,.5,.5)",
                         ((str(i),str(i)) for i in range(1050)))
    rename(a, "first")
    phases = set()
    raw = Path.read_bytes
    def no_bulk(p):
        assert not p.name.endswith(".jsonl.gz")
        return raw(p)
    def no_buffer(*args, **kwargs):
        pytest.fail("whole in-memory gzip codec used for an operation log")
    update = engine._sync_update
    def track(**kw):
        if "phase" in kw:
            phases.add(kw["phase"])
        return update(**kw)
    monkeypatch.setattr(Path, "read_bytes", no_bulk)
    monkeypatch.setattr(gzip, "compress", no_buffer)
    monkeypatch.setattr(gzip, "decompress", no_buffer)
    monkeypatch.setattr(engine, "_collect_unpushed_photo_ops", no_buffer)
    monkeypatch.setattr(engine, "_sync_update", track)
    assert engine.sync_bidirectional(a, settings)["pushed_ops"] == 1051
    rename(a, "latest")
    assert engine.sync_bidirectional(a, settings)["pushed_ops"] == 1
    assert engine.sync_bidirectional(b, settings)["pulled_ops"] == 1052
    assert b.fetchone("SELECT COUNT(*) AS n FROM faces")["n"] == 1050
    assert b.fetchone("SELECT name FROM persons")["name"] == "latest"
    assert engine.sync_bidirectional(b, settings)["unchanged"]
    assert {"prepare_delta", "upload_log", "download_log", "merge"} <= phases
    assert not list(b.library_dir.glob(".npc-delta-*"))


@pytest.mark.parametrize("phase", ["download_log", "merge", "commit"])
def test_log_only_cancellation_atomic(stations, monkeypatch, phase):
    a, b, settings = stations
    for i in range(6):
        rename(a, f"after_{i}")
    engine.sync_bidirectional(a, settings)
    update = engine._sync_add_bytes
    apply = merge._apply_single_op_in
    commit = engine._sync_commit_phase
    results = []

    def check(when):
        if when == phase and not results:
            assert engine.get_sync_progress()["phase"] == when
            results.append(engine.cancel_sync())
    def on_transfer(*args, **kwargs):
        update(*args, **kwargs)
        check("download_log")
    def on_apply(*args, **kwargs):
        apply(*args, **kwargs)
        check("merge")
    def on_commit(*args, **kwargs):
        commit(*args, **kwargs)
        check("commit")
    monkeypatch.setattr(engine, "_sync_add_bytes", on_transfer)
    monkeypatch.setattr(merge, "_apply_single_op_in", on_apply)
    monkeypatch.setattr(engine, "_sync_commit_phase", on_commit)
    if phase == "commit":
        assert engine.sync_bidirectional(b, settings)["revision"] == 2
        assert results == [False]
    else:
        with pytest.raises(ValueError, match="取消"):
            engine.sync_bidirectional(b, settings)
        assert results == [True]
        assert b.sync_base_revision() == 1
        assert b.fetchone("SELECT name FROM persons")["name"] == "initial"
        assert b.fetchone("SELECT COUNT(*) AS n FROM sync_applied")["n"] == 0
        assert not list(b.library_dir.glob(".npc-delta-*"))
        assert engine.sync_bidirectional(b, settings)["revision"] == 2
    assert b.fetchone("SELECT name FROM persons")["name"] == "after_5"


def test_bad_later_revision_does_not_partially_advance(stations):
    a, b, settings = stations
    for name in ["early", "late"]:
        rename(a, name)
        engine.sync_bidirectional(a, settings)
    root = Path(settings.index_share) / "v3"
    doc = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    revision = json.loads((root / "revisions" / doc["revision_file"]).read_text(encoding="utf-8"))
    path = root / "operations" / revision["ops_file"]
    path.write_bytes(b"broken")
    with pytest.raises(ValueError, match="校验失败"):
        engine.sync_bidirectional(b, settings)
    assert b.sync_base_revision() == 1
    assert b.fetchone("SELECT name FROM persons")["name"] == "initial"
    assert not list(b.library_dir.glob(".npc-delta-*"))


def test_push_cancel_keeps_local_edits(stations, monkeypatch):
    a, _, settings = stations
    rename(a, "unpublished")
    original = engine._sync_add_bytes
    seen = []
    def cancel_log(*args, **kwargs):
        original(*args, **kwargs)
        if engine.get_sync_progress()["phase"] == "upload_log" and not seen:
            seen.append(engine.cancel_sync())
    monkeypatch.setattr(engine, "_sync_add_bytes", cancel_log)
    with pytest.raises(ValueError, match="取消"):
        engine.sync_bidirectional(a, settings)
    assert seen == [True]
    assert a.sync_base_revision() == 1
    assert a.pending_ops_count() == 1
    assert engine.check_remote_status(a, settings)["remote_revision"] == 1
    assert not list(a.library_dir.glob(".npc-delta-*"))
    assert engine.sync_bidirectional(a, settings)["revision"] == 2


def test_cancel_upload_after_merge_rolls_back_both_directions(stations, monkeypatch):
    a, b, settings = stations
    rename(a, "remote")
    engine.sync_bidirectional(a, settings)
    b.execute("INSERT INTO photos(id,file_name,created_at) VALUES ('new','a.jpg','')")
    update = engine._sync_add_bytes

    def cancel(*args, **kwargs):
        update(*args, **kwargs)
        if engine.get_sync_progress()["phase"] == "upload_log":
            assert engine.cancel_sync()

    with monkeypatch.context() as mp:
        mp.setattr(engine, "_sync_add_bytes", cancel)
        with pytest.raises(ValueError, match="取消"):
            engine.sync_bidirectional(b, settings)
    # Completed pull R2 is preserved outside SMB upload I/O; outbound photo push remains unsent.
    assert b.sync_base_revision() == 2
    assert b.fetchone("SELECT name FROM persons")["name"] == "remote"
    assert b.fetchone("SELECT COUNT(*) AS n FROM sync_applied")["n"] == 1
    assert not b.fetchone("SELECT 1 FROM sync_pushed_photos")
    assert not list(b.library_dir.glob(".npc-delta-*"))
    result = engine.sync_bidirectional(b, settings)
    assert result["pulled_ops"] == 0 and result["pushed_ops"] == 1 and result["revision"] == 3


def test_new_peer_rejects_incomplete_history_before_checkpoint_is_saved(stations, tmp_path):
    a, _, settings = stations
    rename(a, "remote")
    engine.sync_bidirectional(a, settings)
    root = Path(settings.index_share) / "v3"
    doc = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    path = root / "revisions" / doc["revision_file"]
    revision = json.loads(path.read_text(encoding="utf-8"))
    revision["ops_count"] += 1
    path.write_text(json.dumps(revision), encoding="utf-8")
    peer = Database(tmp_path / "fresh")
    try:
        with pytest.raises(ValueError, match="校验失败"):
            engine.sync_bidirectional(peer, settings)
        assert peer.sync_base_revision() == 0
        assert not peer.fetchone("SELECT 1 FROM persons")
        assert not peer.fetchone("SELECT 1 FROM sync_applied")
        assert not list(peer.library_dir.glob(".npc-delta-*"))
    finally:
        peer.close()


def test_merge_does_not_buffer_pending_payloads(stations):
    a, b, settings = stations
    rename(a, "remote")
    engine.sync_bidirectional(a, settings)
    with b.transaction() as conn:
        for i in range(512):
            b.record_op_in(conn, device_id="b", entity_type="person", entity_id=f"p{i}",
                           operation="person.update", payload={"role_tag":"x" * 32768})
    # The pending JSON alone is 16 MiB. The remote rename touches none of it.
    tracemalloc.start()
    try:
        result = engine.sync_bidirectional(b, settings)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert result["pushed_ops"] == 512 and result["pulled_ops"] == 1
    assert peak < 8 * 1024 * 1024


def test_media_delta_reports_byte_budget_and_reuses_pack(stations, monkeypatch):
    a, b, settings = stations
    path = "cache/thumbs/p.webp"
    data = b"RIFF1234WEBPpiece"
    (a.library_dir / path).write_bytes(data)
    a.execute("INSERT INTO photos(id,file_name,thumb_rel_path,created_at) VALUES ('p','p.jpg',?,'')", (path,))
    progress = []
    update = engine._sync_add_bytes

    def observe(*args, **kwargs):
        update(*args, **kwargs)
        state = engine.get_sync_progress()
        if state["phase"] == "media" and state["direction"] == "push":
            progress.append((state["bytes_total"], state["bytes_done"]))

    monkeypatch.setattr(engine, "_sync_add_bytes", observe)
    assert engine.sync_bidirectional(a, settings)["uploaded_media"] == 1
    assert progress[-1] == (len(data), len(data))
    a.execute("UPDATE photos SET tags='reviewed'")
    assert engine.sync_bidirectional(a, settings)["uploaded_packs"] == 0
    assert engine.sync_bidirectional(b, settings)["downloaded_media"] == 1
    assert (b.library_dir / path).read_bytes() == data
