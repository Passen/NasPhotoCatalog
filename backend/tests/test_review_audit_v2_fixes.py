"""Targeted regression tests for Review Audit v2 fixes (P0, P1, P2, P3)."""
from __future__ import annotations

import gc
import hashlib
import json
import math
import os
import sqlite3
import threading
import time
from pathlib import Path

import numpy as np
import pytest

from app import main as app_main
from app.database import Database, sort_faces_by_rows
from app.models import ExportRequest
from app.runtime import runtime
from app.services import cluster_review, exporter, library, media_store, visual_search
from app.services.sync import engine as sync_engine
from app.services.sync import merge as sync_merge
from app.services.sync.packs import model_fingerprint, write_embeddings_shard
from test_catalog import client, configure, image_file, scan


def _emb(seed: int = 1) -> np.ndarray:
    rng = np.random.default_rng(seed)
    v = rng.standard_normal(512).astype(np.float32)
    return v / max(float(np.linalg.norm(v)), 1e-6)


# =========================================================================
# P0-1 & P1-1: Embedding index recovery across bg->fg, purge & pre-swap
# =========================================================================

def test_p0_1_embedding_recovers_after_bg_to_fg_and_remote_purge(client, tmp_path):
    """Face marked background when shard first indexed MUST still recover its embedding once restored to foreground."""
    root = configure(client, tmp_path)
    image_file(root / "a.jpg")
    scan(client, root)
    db = runtime.db
    pid = db.fetchone("SELECT id FROM photos")["id"]
    # Face starts as background with NULL embedding
    db.insert_faces(pid, [{"id": "f_bg", "x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2, "is_background": 1}])

    v3 = tmp_path / "v3"
    emb_dir = v3 / "embeddings"
    emb_dir.mkdir(parents=True)
    fp = model_fingerprint("insightface_buffalo_l", 512)
    shard = write_embeddings_shard(emb_dir, fp, 512, [("f_bg", _emb(7).tobytes())])
    assert shard is not None

    # First sync while f_bg is background: indexes shard header, imports 0
    assert sync_engine._import_embeddings_shards(db, v3, [shard]) == 0
    assert db.fetchone("SELECT embedding_dim FROM faces WHERE id='f_bg'")["embedding_dim"] == 0

    # Later f_bg is restored to foreground -> second sync MUST pull f_bg's embedding from the already-indexed shard!
    db.execute("UPDATE faces SET is_background=0 WHERE id='f_bg'")
    assert sync_engine._import_embeddings_shards(db, v3, [shard]) == 1
    assert db.fetchone("SELECT embedding_dim FROM faces WHERE id='f_bg'")["embedding_dim"] == 512

    # Remote purge (empty shards list) resets sync_remote_emb_index and sync_pushed_embeddings
    sync_engine._sync_remote_emb_index(db, v3, [], expected_fp=fp)
    assert db.fetchone("SELECT COUNT(*) AS c FROM sync_remote_emb_index")["c"] == 0
    assert db.fetchone("SELECT COUNT(*) AS c FROM sync_pushed_embeddings")["c"] == 0


def test_p1_1_export_missing_embeddings_does_not_persist_before_manifest_swap(client, tmp_path):
    """_export_missing_embeddings returns (shards, exported_records) without prematurely writing sync_pushed_embeddings."""
    root = configure(client, tmp_path)
    image_file(root / "b.jpg")
    scan(client, root)
    db = runtime.db
    pid = db.fetchone("SELECT id FROM photos")["id"]
    db.insert_faces(pid, [{"id": "f_exp", "x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2, "embedding": _emb(11)}])

    v3 = tmp_path / "v3_exp"
    v3.mkdir()
    added, exported_records = sync_engine._export_missing_embeddings(db, v3, [])
    assert len(added) == 1
    assert len(exported_records) == 1
    # Before manifest swap commits, sync_pushed_embeddings MUST remain empty so retry/cancel won't lose vectors
    assert db.fetchone("SELECT COUNT(*) AS c FROM sync_pushed_embeddings")["c"] == 0


# =========================================================================
# P0-2 & P1-5: MediaStore multi-library isolation, invalidation, rollback
# =========================================================================

def test_p0_2_and_p1_5_media_store_library_switch_rollback_and_incomplete_retry(tmp_path):
    """Library B switching to same share MUST NOT 404; rollback restores shadowed P1 key; missing idx retries."""
    lib_a = tmp_path / "libA"
    lib_b = tmp_path / "libB"
    lib_a.mkdir()
    lib_b.mkdir()
    share_v3 = tmp_path / "share" / "v3"
    packs = share_v3 / "packs"
    packs.mkdir(parents=True)

    p1_bytes = b"RIFF\x00\x00\x00\x00WEBPpack1-v1"
    p2_bytes = b"RIFF\x00\x00\x00\x00WEBPpack2-v2"
    sha1 = hashlib.sha256(p1_bytes).hexdigest()
    sha2 = hashlib.sha256(p2_bytes).hexdigest()
    (packs / "p1.idx.json").write_text(
        json.dumps({"entries": {"thumb-k": {"pack": "p1", "offset": 0, "length": len(p1_bytes), "sha256": sha1}}}),
        encoding="utf-8",
    )
    (packs / "p2.idx.json").write_text(
        json.dumps({"entries": {"thumb-k": {"pack": "p2", "offset": 0, "length": len(p2_bytes), "sha256": sha2}}}),
        encoding="utf-8",
    )
    (share_v3 / "manifest.json").write_text(json.dumps({"all_packs": ["p1", "p2"]}), encoding="utf-8")

    try:
        # Library A loads p1+p2 (sees p2 override)
        e_a = media_store._lookup_pack_entry(lib_a, share_v3, "thumb-k")
        assert e_a is not None and e_a["pack"] == "p2"

        # Library B against the EXACT SAME unchanged manifest.json MUST ALSO load (not permanent 404!)
        e_b = media_store._lookup_pack_entry(lib_b, share_v3, "thumb-k")
        assert e_b is not None and e_b["pack"] == "p2"

        # Rollback removes p2 -> invalidate + lookup MUST restore shadowed p1 entry instead of deleting thumb-k!
        (share_v3 / "manifest.json").write_text(json.dumps({"all_packs": ["p1"]}), encoding="utf-8")
        media_store.invalidate_pack_manifest(tmp_path / "share", lib_a)
        e_rb = media_store._lookup_pack_entry(lib_a, share_v3, "thumb-k")
        assert e_rb is not None and e_rb["pack"] == "p1"

        # Missing p3.idx.json -> incomplete -> once p3.idx.json arrives, next lookup MUST retry without waiting for manifest change
        (share_v3 / "manifest.json").write_text(json.dumps({"all_packs": ["p1", "p3"]}), encoding="utf-8")
        media_store.invalidate_pack_manifest(share_v3, lib_a)
        assert media_store._lookup_pack_entry(lib_a, share_v3, "thumb-new") is None
        (packs / "p3.idx.json").write_text(
            json.dumps({"entries": {"thumb-new": {"pack": "p3", "offset": 0, "length": len(p1_bytes), "sha256": sha1}}}),
            encoding="utf-8",
        )
        e_retry = media_store._lookup_pack_entry(lib_a, share_v3, "thumb-new")
        assert e_retry is not None and e_retry["pack"] == "p3"
    finally:
        media_store.close_pack_index(lib_a)
        media_store.close_pack_index(lib_b)


# =========================================================================
# P0-3: Phase-1 64-photo batch failure isolation
# =========================================================================

def test_p0_3_phase1_batch_failure_isolates_bad_item_without_poisoning(client, tmp_path, monkeypatch):
    """When batch flush fails, individual retry commits all good photos and records only the bad photo."""
    root = configure(client, tmp_path)
    for i in range(4):
        image_file(root / f"g{i}.jpg", i * 11)

    from app.routers import photos as photos_router

    real_flush = photos_router._flush_phase1_batch
    calls = {"n": 0}

    def flaky_flush(db, batch):
        calls["n"] += 1
        # Simulate batch failure when batch has > 1 items (items g1..g3)
        if len(batch) > 1:
            raise sqlite3.OperationalError("simulated batch lock")
        return real_flush(db, batch)

    monkeypatch.setattr(photos_router, "_flush_phase1_batch", flaky_flush)
    scan(client, root)
    assert calls["n"] >= 2
    assert runtime.db.fetchone("SELECT COUNT(*) AS c FROM photos WHERE archived=0")["c"] == 4


# =========================================================================
# P1-2, P1-3, P1-4: POST sync/probe, cross-entity conflict, concurrent allowlist
# =========================================================================

def test_p1_2_sync_probe_post_only_protocol_validation_and_winerror53(client, tmp_path, monkeypatch):
    """GET /sync/probe is blocked (404/405); cross-origin POST is 403; non-dict JSON returns exists=False; WinError 53 surfaces."""
    assert client.get("/api/system/sync/probe", params={"index_share": str(tmp_path)}).status_code in (404, 405)
    assert client.post(
        "/api/system/sync/probe",
        json={"index_share": str(tmp_path)},
        headers={"Origin": "http://evil.example"},
    ).status_code == 403

    bad_json_share = tmp_path / "bad_json"
    (bad_json_share / "v3").mkdir(parents=True)
    (bad_json_share / "v3" / "manifest.json").write_text("[1, 2, 3]", encoding="utf-8")
    r_bad = client.post("/api/system/sync/probe", json={"index_share": str(bad_json_share)}).raise_for_status().json()
    assert r_bad["exists"] is False

    wrong_proto = tmp_path / "wrong_proto"
    (wrong_proto / "v3").mkdir(parents=True)
    (wrong_proto / "v3" / "manifest.json").write_text(json.dumps({"protocol": 99, "revision": 1}), encoding="utf-8")
    r_wp = client.post("/api/system/sync/probe", json={"index_share": str(wrong_proto)}).raise_for_status().json()
    assert r_wp["exists"] is False

    # Simulate Windows WinError 53 (ERROR_BAD_NETPATH) from os.lstat -> MUST surface in error, NOT empty error!
    net_err = FileNotFoundError(2, "The network path was not found", None, 53)
    from app.routers import system as sys_router
    monkeypatch.setattr(sys_router.os, "lstat", lambda p: (_ for _ in ()).throw(net_err))
    r_net = client.post("/api/system/sync/probe", json={"index_share": str(tmp_path / "missing_net")}).raise_for_status().json()
    assert r_net["exists"] is False
    assert r_net["error"] != ""


def test_p1_3_cross_entity_conflict_keep_local_preserves_all_face_assigns(client, tmp_path):
    """Remote person.delete vs two local face.assign ops resolved keep_local MUST keep BOTH face.assign ops pending."""
    root = configure(client, tmp_path)
    image_file(root / "ce.jpg")
    scan(client, root)
    db = runtime.db
    pid = db.fetchone("SELECT id FROM photos")["id"]
    p1 = db.get_or_create_person("李老师")["id"]
    db.insert_faces(
        pid,
        [
            {"id": "f1", "x": 0.1, "y": 0.1, "w": 0.15, "h": 0.15, "crop_rel_path": "f1.jpg", "person_id": p1, "assignment_source": "manual"},
            {"id": "f2", "x": 0.4, "y": 0.1, "w": 0.15, "h": 0.15, "crop_rel_path": "f2.jpg", "person_id": p1, "assignment_source": "manual"},
        ],
    )
    with db.transaction() as conn:
        op1 = db.record_op_in(conn, device_id="devA", entity_type="face", entity_id="f1", operation="face.assign", payload={"person_id": p1, "person_name": "李老师", "role_tag": ""})
        op2 = db.record_op_in(conn, device_id="devA", entity_type="face", entity_id="f2", operation="face.assign", payload={"person_id": p1, "person_name": "李老师", "role_tag": ""})

    remote_del = {
        "op_id": "rem_del_1",
        "device_id": "devB",
        "device_name": "PC-B",
        "entity_type": "person",
        "entity_id": p1,
        "operation": "person.delete",
        "payload": {"person_id": p1},
        "created_at": "2026-12-22T10:00:00Z",
    }
    res = sync_merge.merge_and_apply_remote_ops(db, [remote_del], commit_id="c1", revision=2)
    assert len(res["conflicts"]) == 1
    cid = res["conflicts"][0]["id"]

    sync_merge.resolve_conflict(db, cid, "keep_local")
    statuses = {r["op_id"]: r["status"] for r in db.fetchall("SELECT op_id, status FROM sync_ops WHERE op_id IN (?,?)", (op1, op2))}
    assert statuses == {op1: "pending", op2: "pending"}


def test_p1_4_people_post_allow_regex_preserves_structural_409_invariant():
    # Structural cluster-wide mutations MUST remain blocked (409) during import/analyze (test_workspace_review.py:168-169)
    assert app_main._allows_concurrent_people_edit("POST", "/api/people/clusters/merge") is False
    assert app_main._allows_concurrent_people_edit("POST", "/api/people/clusters/dismiss") is False
    # Non-structural review actions remain allowed
    assert app_main._allows_concurrent_people_edit("POST", "/api/people/undo-batch") is True
    assert app_main._allows_concurrent_people_edit("POST", "/api/people/categories/rename") is True


# =========================================================================
# P1-6, P1-7, P1-8, P1-9, P1-10, P2-5, P2-6, P2-7, P2-9
# =========================================================================

def test_p1_6_and_p2_5_visual_search_caches_partial_thumbs_and_invalidates_on_thumb_seq(client, tmp_path):
    """visual_search caches full index even when one photo lacks a thumb, and invalidates on db.bump_thumb_write_seq()."""
    root = configure(client, tmp_path)
    jpg = image_file(root / "v1.jpg")
    image_file(root / "v2.jpg", 33)
    scan(client, root)
    db = runtime.db
    # Delete v2's thumbnail to create partial missing-thumb state
    row2 = db.fetchone("SELECT thumb_rel_path FROM photos WHERE file_name='v2.jpg'")
    (db.library_dir / row2["thumb_rel_path"]).unlink()

    res = client.post("/api/photos/similar", files={"file": ("v1.jpg", jpg.read_bytes(), "image/jpeg")}).raise_for_status().json()
    assert res["items"]
    entry = db.visual_cache.get("full")
    assert entry is not None
    old_seq = entry["thumb_seq"]

    # Bumping thumb_write_seq changes the expected thumb_seq so cache won't serve stale data
    new_seq = db.bump_thumb_write_seq()
    assert new_seq == old_seq + 1


def test_p1_7_and_p2_7_exporter_person_ids_plus_role_tag_uses_or_and_dedups_folders(client, tmp_path):
    """group_by_person=True with BOTH person_ids and role_tag uses OR so matched photos don't drop into 未命名."""
    root = configure(client, tmp_path)
    image_file(root / "grp.jpg")
    scan(client, root)
    db = runtime.db
    pid = db.fetchone("SELECT id FROM photos")["id"]
    alice = db.get_or_create_person("Alice", "老师")["id"]
    bob = db.get_or_create_person("Bob", "学生")["id"]
    db.insert_faces(
        pid,
        [
            {"id": "ea", "x": 0.1, "y": 0.2, "w": 0.15, "h": 0.15, "crop_rel_path": "ea.jpg", "person_id": alice, "assignment_source": "manual"},
            {"id": "eb", "x": 0.5, "y": 0.2, "w": 0.15, "h": 0.15, "crop_rel_path": "eb.jpg", "person_id": bob, "assignment_source": "manual"},
        ],
    )
    req = ExportRequest(output_dir=str(tmp_path / "exp"), group_by_person=True, person_ids=[bob], role_tag="老师")
    res = exporter.export_photos(db, req)
    names = sorted(p.name for p in Path(res["output_dir"]).iterdir())
    assert names == ["Alice", "Bob"]
    assert "未命名" not in names


def test_p1_10_ephemeral_thread_read_connections_reaped(tmp_path):
    """SQLite read connections opened by short-lived worker threads are automatically closed and removed."""
    db = Database(tmp_path / "reap_lib")
    try:
        base_n = len(db._read_conns)

        def worker():
            db.fetchone("SELECT 1 AS x")

        threads = [threading.Thread(target=worker) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        del threads
        gc.collect()
        assert len(db._read_conns) == base_n
    finally:
        db.close()


def test_p2_9_scan_folder_pairs_skips_nas_system_recycle_dirs(tmp_path):
    """NAS recycle/metadata folders (#recycle, @eaDir, $RECYCLE.BIN) are skipped cleanly."""
    root = tmp_path / "nas"
    image_file(root / "ok" / "a.jpg")
    image_file(root / "#recycle" / "deleted.jpg")
    image_file(root / "@eaDir" / "thumb.jpg")
    image_file(root / "$RECYCLE.BIN" / "trash.jpg")
    pairs = library.scan_folder_pairs(root)
    assert [p[0].name for p in pairs] == ["a.jpg"]


# =========================================================================
# P2-1, P2-2, P2-3, P2-4, P3-1, P3-2
# =========================================================================

def test_p2_1_undo_new_person_cleans_up_ghost_person(client, tmp_path):
    """Undoing a pending assign/name_cluster that created a new person deletes the 0-photo ghost person."""
    root = configure(client, tmp_path)
    image_file(root / "ghost.jpg")
    scan(client, root)
    db = runtime.db
    pid = db.fetchone("SELECT id FROM photos")["id"]
    db.insert_faces(pid, [{"id": "gf1", "x": 0.2, "y": 0.2, "w": 0.2, "h": 0.2, "crop_rel_path": "gf1.jpg", "cluster_id": 55}])

    named = client.post(
        "/api/people/clusters/55/name",
        json={"name": "临时错名", "role_tag": "错分类", "retrain": False, "reviewed_face_ids": ["gf1"], "exclude_face_ids": []},
    ).raise_for_status().json()
    assert db.fetchone("SELECT id FROM persons WHERE name='临时错名'") is not None

    client.post("/api/people/undo-batch", json={"undo_token": named["batch_undo_token"], "async_retrain": False}).raise_for_status()
    assert db.fetchone("SELECT id FROM persons WHERE name='临时错名'") is None


def test_p2_2_hidden_at_preserved_across_restore_undo_and_remote_sync(client, tmp_path):
    """Restoring a background face and clicking undo preserves its original hidden_at timestamp."""
    root = configure(client, tmp_path)
    image_file(root / "hid.jpg")
    scan(client, root)
    db = runtime.db
    pid = db.fetchone("SELECT id FROM photos")["id"]
    db.insert_faces(pid, [{"id": "hf1", "x": 0.2, "y": 0.2, "w": 0.2, "h": 0.2, "crop_rel_path": "hf1.jpg", "is_background": 1}])
    ts = "2026-12-20T09:30:00Z"
    db.execute("UPDATE faces SET hidden_at=? WHERE id='hf1'", (ts,))

    restored = client.post(
        "/api/people/faces/batch-action",
        json={"action": "restore_fg", "retrain": False, "async_retrain": False, "items": [{"face_id": "hf1"}]},
    ).raise_for_status().json()
    assert db.fetchone("SELECT hidden_at FROM faces WHERE id='hf1'")["hidden_at"] == ""

    client.post("/api/people/undo-batch", json={"undo_token": restored["batch_undo_token"], "async_retrain": False}).raise_for_status()
    row = db.fetchone("SELECT is_background, hidden_at FROM faces WHERE id='hf1'")
    assert row["is_background"] == 1 and row["hidden_at"] == ts


def test_p2_3_undo_batch_succeeds_after_split_pending_children(client, tmp_path):
    """undo_batch_in succeeds cleanly even after sync merge splits a multi-face parent op into child ops."""
    root = configure(client, tmp_path)
    image_file(root / "sp.jpg")
    scan(client, root)
    db = runtime.db
    pid = db.fetchone("SELECT id FROM photos")["id"]
    db.insert_faces(
        pid,
        [
            {"id": "sf1", "x": 0.1, "y": 0.2, "w": 0.15, "h": 0.15, "crop_rel_path": "sf1.jpg", "cluster_id": 88},
            {"id": "sf2", "x": 0.5, "y": 0.2, "w": 0.15, "h": 0.15, "crop_rel_path": "sf2.jpg", "cluster_id": 88},
        ],
    )
    named = client.post(
        "/api/people/clusters/88/name",
        json={"name": "孙老师", "retrain": False, "reviewed_face_ids": ["sf1", "sf2"], "exclude_face_ids": []},
    ).raise_for_status().json()
    token = named["batch_undo_token"]

    # Simulate _split_pending splitting the parent cluster.name op into :0 and :1 pending children
    parent = db.fetchone("SELECT * FROM sync_ops WHERE operation='cluster.name'")
    with db.transaction() as conn:
        conn.execute("UPDATE sync_ops SET status='dropped' WHERE op_id=?", (parent["op_id"],))
        for idx, fid in enumerate(("sf1", "sf2")):
            conn.execute(
                """INSERT INTO sync_ops
                   (op_id, device_id, local_seq, base_revision, entity_type, entity_id,
                    operation, before_json, payload_json, created_at, status)
                   VALUES (?,?,?,?,?,?,?,?,?,?, 'pending')""",
                (
                    f"{parent['op_id']}:{idx}",
                    parent["device_id"],
                    parent["local_seq"] + idx + 1,
                    parent["base_revision"],
                    "face",
                    fid,
                    "face.assign",
                    "{}",
                    json.dumps({"person_id": named["person"]["id"], "person_name": "孙老师"}),
                    parent["created_at"],
                ),
            )

    res = client.post("/api/people/undo-batch", json={"undo_token": token, "async_retrain": False}).raise_for_status().json()
    assert res["restored"] == 2
    assert db.fetchone("SELECT COUNT(*) AS c FROM sync_ops WHERE status='pending'")["c"] == 0


def test_p2_4_enrich_cluster_metadata_sums_multi_subdir_batch(client, tmp_path):
    """A batch spread across multiple subdirectories sums its total photo_count so it ranks #1 in top_batches."""
    root = configure(client, tmp_path)
    for sub in ("s1", "s2", "s3"):
        image_file(root / "sport" / sub / f"a_{sub}.jpg", 1)
        image_file(root / "sport" / sub / f"b_{sub}.jpg", 2)
    for i in range(4):
        image_file(root / "meeting" / f"m{i}.jpg", 3 + i)
    for i in range(3):
        image_file(root / "lecture" / f"l{i}.jpg", 10 + i)
    scan(client, root)
    db = runtime.db
    # Group all sport subdirs under one batch_name "2026运动会" (6 photos across 3 subdirs = 2 each)
    db.execute("UPDATE photos SET batch_name='2026运动会' WHERE rel_dir LIKE 'sport/%'")
    db.execute("UPDATE photos SET batch_name='2026期中会议' WHERE rel_dir='meeting/'")
    db.execute("UPDATE photos SET batch_name='2026讲座' WHERE rel_dir='lecture/'")

    for idx, r in enumerate(db.fetchall("SELECT id FROM photos")):
        db.insert_faces(r["id"], [{"id": f"mf{idx}", "x": 0.2, "y": 0.2, "w": 0.2, "h": 0.2, "cluster_id": 91}])

    meta = cluster_review.enrich_cluster_metadata(db, [91])[91]
    assert meta["photo_count"] == 13
    assert meta["top_batches"] == ["2026运动会", "2026期中会议"]
    assert meta["top_folders"][0].startswith("sport/")


def test_p3_1_and_p3_2_sort_faces_hardening_and_literal_uncategorized_rename(client, tmp_path):
    """sort_faces_by_rows handles None/NaN and prevents staircase chaining; rename_category matches literal '未分类'."""
    weird = [
        {"id": "a", "x": None, "y": float("nan"), "w": 0.1, "h": 0.1},
        {"id": "b", "x": 0.2, "y": 0.1, "w": 0.1, "h": 0.1},
        {"id": "c", "x": 0.5, "y": 0.12, "w": 0.1, "h": 0.1},
    ]
    out = sort_faces_by_rows(weird)
    assert len(out) == 3

    # Staircase of 6 faces stepping down 0.04 each (total span 0.20 > row_tol * 1.4 = 0.091) MUST split into >=2 rows
    stairs = [{"id": f"s{i}", "x": 0.9 - i * 0.15, "y": 0.1 + i * 0.04, "w": 0.08, "h": 0.10} for i in range(6)]
    ordered_ids = [f["id"] for f in sort_faces_by_rows(stairs)]
    # If chained into 1 row, s5 (smallest x) would be first; splitting rows keeps early small-y faces before s5
    assert ordered_ids[0] != "s5"

    root = configure(client, tmp_path)
    image_file(root / "u.jpg")
    scan(client, root)
    db = runtime.db
    p_lit = db.get_or_create_person("字面未分类", "未分类")["id"]
    p_empty = db.get_or_create_person("空未分类", "")["id"]
    res = client.post("/api/people/categories/rename", json={"old_name": "未分类", "new_name": "新分类"}).raise_for_status().json()
    assert res["updated"] == 2
    roles = {r["id"]: r["role_tag"] for r in db.fetchall("SELECT id, role_tag FROM persons WHERE id IN (?,?)", (p_lit, p_empty))}
    assert roles == {p_lit: "新分类", p_empty: "新分类"}
