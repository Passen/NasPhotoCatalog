"""All shares and media here are synthetic and isolated by tmp_path."""
import gzip
import hashlib
import json
import os
import time
from pathlib import Path

import pytest

from app.config import config_manager
from app.runtime import runtime
from app.services.sync import engine, maintenance
from app.services.sync.packs import write_media_packs
from test_catalog import client, configure
from test_phase_d2_sync_v3 import rename

API = "/api/system/sync/cleanup"


@pytest.fixture
def v3(client, tmp_path):
    configure(client, tmp_path)
    runtime.db.execute("INSERT INTO persons(id,name,created_at) VALUES ('p1','Demo','')")
    settings = config_manager.settings
    engine.sync_bidirectional(runtime.db, settings)
    return Path(settings.index_share) / "v3"


def _age(path):
    t = time.time() - 9 * 86400
    os.utime(path, (t, t))
    return path


def _log(root, folder, data):
    compressed = gzip.compress(data, mtime=0)
    name = hashlib.sha256(compressed).hexdigest()[:16] + ".jsonl.gz"
    path = root / folder / name
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(compressed)
    return path


def _preview(client):
    return client.get(API + "/preview").raise_for_status().json()


def _apply(client, plan):
    return client.post(API, json={"plan_id": plan["plan_id"]})


def test_gc_only_collects_unreferenced_aged_uploads(client, v3):
    settings = config_manager.settings
    rename(runtime.db, "p1", "Updated")
    engine.sync_bidirectional(runtime.db, settings)
    engine.rollback_revision(runtime.db, settings, 1)
    protected = [_age(path) for path in v3.rglob("*.jsonl.gz")]
    assert {path.parent.name for path in protected} == {"operations", "snapshots"}
    protected.append(_log(v3, "operations", b"just uploaded"))
    for name in ("unused.jsonl.gz", "a" * 16 + ".jsonl.gz", ".npc-upload.tmp"):
        unknown = v3 / "operations" / name
        unknown.write_bytes(b"not a catalog")
        protected.append(_age(unknown))
    data = b"media"
    ids, _ = write_media_packs(v3 / "packs", [("crop", data, hashlib.sha256(data).hexdigest())])
    stale = [_age(p) for p in (v3 / "packs").glob(ids[0] + ".*")]
    stale.extend(_age(_log(v3, folder, b"abandoned")) for folder in ("operations", "snapshots"))
    plan = _preview(client)
    assert plan["grace_days"] == 7 and plan["file_count"] == 4
    assert plan["total_bytes"] == sum(p.stat().st_size for p in stale)
    assert _apply(client, plan).raise_for_status().json() == {
        "removed_files": 4, "freed_bytes": plan["total_bytes"]}
    assert all(p.exists() for p in protected)
    assert not any(p.exists() for p in stale)
    assert _preview(client)["file_count"] == 0


def test_gc_rejects_changed_preview_and_unsafe_history(client, v3):
    upload = _age(_log(v3, "operations", b"abandoned"))
    plan = _preview(client)
    assert plan["file_count"] == 1
    os.utime(upload, None)
    assert _apply(client, plan).status_code == 409
    _age(upload)
    plan = _preview(client)
    rename(runtime.db, "p1", "New revision")
    engine.sync_bidirectional(runtime.db, config_manager.settings)
    assert _apply(client, plan).status_code == 409
    revision = next((v3 / "revisions").glob("000001-*.json"))
    doc = json.loads(revision.read_bytes())
    doc["snapshot"]["file"] = "../../other"
    revision.write_text(json.dumps(doc), encoding="utf-8")
    assert client.get(API + "/preview").status_code == 409
    assert _apply(client, plan).status_code == 409
    assert upload.exists()


def test_gc_keeps_entire_media_pair_when_index_is_fresh_or_unknown(client, v3):
    data = b"photo"
    ids, _ = write_media_packs(v3 / "packs", [("thumb", data, hashlib.sha256(data).hexdigest())])
    pack = _age(v3 / "packs" / (ids[0] + ".npcp"))
    idx = v3 / "packs" / (ids[0] + ".idx.json")
    assert _preview(client)["file_count"] == 0
    _age(idx)
    assert _preview(client)["file_count"] == 2
    idx.write_bytes(b"unrelated file")
    _age(idx)
    assert _apply(client, _preview(client)).raise_for_status().json()["removed_files"] == 0
    assert pack.exists() and idx.exists()


def test_gc_rejects_missing_snapshot_and_linked_file(client, v3, tmp_path):
    upload = _age(_log(v3, "operations", b"abandoned"))
    other = tmp_path / "keep"
    os.link(upload, other)
    assert client.get(API + "/preview").status_code == 409
    assert upload.exists() and other.exists()
    other.unlink()
    plan = _preview(client)
    next((v3 / "snapshots").iterdir()).unlink()
    assert _apply(client, plan).status_code == 409
    assert upload.exists()


def test_gc_recomputes_references_under_lock(client, v3, monkeypatch):
    from contextlib import contextmanager

    upload = _age(_log(v3, "operations", b"abandoned"))
    plan = _preview(client)

    @contextmanager
    def concurrent_commit(lock):
        assert lock == v3 / "commit.lock"
        os.utime(upload, None)
        yield

    monkeypatch.setattr(maintenance, "smb_commit_lock", concurrent_commit)
    assert _apply(client, plan).status_code == 409
    assert upload.exists()


def test_gc_reader_forbidden(client, tmp_path):
    configure(client, tmp_path, role="reader")
    assert client.get(API + "/preview").status_code == 403
    assert client.post(API, json={"plan_id": "anything"}).status_code == 403


def test_gc_collects_orphan_embeddings_and_survives_purge(client, v3):
    import numpy as np
    from app.services.sync.packs import model_fingerprint, write_embeddings_shard

    settings = config_manager.settings
    # Push a real embedding shard in R2 so it is referenced by manifest & history
    vec = np.ones(512, dtype=np.float32)
    vec /= np.linalg.norm(vec)
    runtime.db.execute("INSERT INTO photos(id,file_name,created_at) VALUES ('ph1','1.jpg','')")
    runtime.db.execute(
        "INSERT INTO faces(id,photo_id,x,y,w,h,embedding,embedding_dim) VALUES ('f1','ph1',0.1,0.1,0.2,0.2,?,512)",
        (vec.tobytes(),),
    )
    r2 = engine.sync_bidirectional(runtime.db, settings, include_embeddings=True)
    assert r2["uploaded_embeddings"] == 1
    ref_shard = next((v3 / "embeddings").rglob("*.npce.gz"))
    _age(ref_shard)

    # Create an unreferenced aged orphan embedding shard
    fp = model_fingerprint("insightface_buffalo_l", 512)
    orphan_meta = write_embeddings_shard(v3 / "embeddings", fp, 512, [("orphan_face", (vec * 0.5).tobytes())])
    orphan_path = _age(v3 / "embeddings" / fp / orphan_meta["shard"])

    # Preview & cleanup must collect ONLY the aged orphan shard, keeping the referenced shard intact!
    plan = _preview(client)
    assert plan["file_count"] == 1 and plan["total_bytes"] == orphan_path.stat().st_size
    assert _apply(client, plan).raise_for_status().json()["removed_files"] == 1
    assert not orphan_path.exists()
    assert ref_shard.exists()

    # After purge_remote_embeddings deletes the historical shard file, preview_cleanup MUST still succeed cleanly!
    engine.purge_remote_embeddings(runtime.db, settings)
    assert not ref_shard.exists()
    assert _preview(client)["file_count"] == 0
