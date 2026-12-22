"""Comprehensive tests for Optimization Batches 1, 2, and 3."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import numpy as np
import pytest

from app.config import config_manager
from app.database import Database, sort_faces_by_rows
from app.models import ExportRequest
from app.runtime import runtime
from app.services import catalog, cluster_review, exporter, library, media_store, sync, visual_search
from app.services.sync import engine as sync_engine
from app.services.sync.packs import model_fingerprint, write_embeddings_shard
from test_catalog import client, configure, image_file, scan


def _emb(seed: int = 1) -> np.ndarray:
    rng = np.random.default_rng(seed)
    v = rng.standard_normal(512).astype(np.float32)
    return v / max(float(np.linalg.norm(v)), 1e-6)


# =========================================================================
# Batch 1: Quick-win Fixes
# =========================================================================

def test_batch1_catalog_progress_and_cancel_delegate_to_v3_sync(client, monkeypatch):
    """GET /api/system/catalog/progress & POST /cancel transparently reflect active v3 sync."""
    cancelled = []
    monkeypatch.setattr(catalog, "get_transfer_progress", lambda: {"active": False, "action": "", "current": 0, "total": 0})
    monkeypatch.setattr(
        sync,
        "get_sync_progress",
        lambda: {"active": True, "action": "sync_v3", "phase": "pull", "current": 3, "total": 10, "message": "同步 v3 中"},
    )
    monkeypatch.setattr(catalog, "cancel_transfer", lambda: False)
    monkeypatch.setattr(sync, "cancel_sync", lambda: (cancelled.append(True) or True))

    prog = client.get("/api/system/catalog/progress").raise_for_status().json()
    assert prog["active"] is True
    assert prog["message"] == "同步 v3 中"
    assert prog["current"] == 3 and prog["total"] == 10

    res = client.post("/api/system/catalog/cancel").raise_for_status().json()
    assert res["cancelled"] is True
    assert cancelled == [True]


def test_batch1_export_group_by_person_scopes_to_filtered_target_by_default(client, tmp_path):
    """group_by_person=True with person_ids or role_tag creates folders ONLY for matched target persons unless group_by_all_persons=True."""
    root = configure(client, tmp_path)
    image_file(root / "ev" / "group.jpg")
    scan(client, root)
    db = runtime.db
    pid_photo = db.fetchone("SELECT id FROM photos")["id"]
    alice = db.get_or_create_person("Alice", "教师")["id"]
    bob = db.get_or_create_person("Bob", "学生")["id"]
    db.insert_faces(
        pid_photo,
        [
            {"id": "f1", "x": 0.1, "y": 0.2, "w": 0.15, "h": 0.15, "crop_rel_path": "f1.jpg", "person_id": alice, "assignment_source": "manual", "embedding": _emb(1)},
            {"id": "f2", "x": 0.5, "y": 0.2, "w": 0.15, "h": 0.15, "crop_rel_path": "f2.jpg", "person_id": bob, "assignment_source": "manual", "embedding": _emb(2)},
        ],
    )

    # Default: person_ids=[alice], group_by_all_persons=False -> only Alice folder
    est_scoped = exporter.estimate_export(db, ExportRequest(output_dir=str(tmp_path / "out1"), group_by_person=True, person_ids=[alice]))
    assert est_scoped["file_count"] == 1
    res_scoped = exporter.export_photos(db, ExportRequest(output_dir=str(tmp_path / "out1"), group_by_person=True, person_ids=[alice]))
    assert sorted(p.name for p in Path(res_scoped["output_dir"]).iterdir()) == ["Alice"]

    # Role-tag filter also scopes to matching role_tag persons by default
    res_role = exporter.export_photos(db, ExportRequest(output_dir=str(tmp_path / "out2"), group_by_person=True, role_tag="教师"))
    assert sorted(p.name for p in Path(res_role["output_dir"]).iterdir()) == ["Alice"]

    # Opt-in group_by_all_persons=True creates folders for both Alice and Bob
    est_all = exporter.estimate_export(
        db,
        ExportRequest(output_dir=str(tmp_path / "out3"), group_by_person=True, person_ids=[alice], group_by_all_persons=True),
    )
    assert est_all["file_count"] == 2
    res_all = exporter.export_photos(
        db,
        ExportRequest(output_dir=str(tmp_path / "out3"), group_by_person=True, person_ids=[alice], group_by_all_persons=True),
    )
    assert sorted(p.name for p in Path(res_all["output_dir"]).iterdir()) == ["Alice", "Bob"]


def test_batch1_timeline_respects_q_and_only_raw(client, tmp_path):
    """GET /api/photos/timeline honors search query q and only_raw filter."""
    root = configure(client, tmp_path)
    p1 = image_file(root / "alpha" / "a1.jpg")
    p1.with_suffix(".CR3").write_bytes(b"raw")
    image_file(root / "beta" / "b1.jpg", 20)
    scan(client, root)
    db = runtime.db
    ids = {r["file_name"]: r["id"] for r in db.fetchall("SELECT id, file_name FROM photos")}
    db.execute("UPDATE photos SET captured_at='2024-03-10T10:00:00' WHERE id=?", (ids["a1.jpg"],))
    db.execute("UPDATE photos SET captured_at='2025-06-15T10:00:00' WHERE id=?", (ids["b1.jpg"],))

    def _yms(params=None):
        data = client.get("/api/photos/timeline", params=params or {}).raise_for_status().json()
        return [m["ym"] for y in data["years"] for m in y["months"]]

    assert set(_yms()) == {"2024-03", "2025-06"}
    assert _yms({"only_raw": "true"}) == ["2024-03"]
    assert _yms({"q": "beta"}) == ["2025-06"]


def test_batch1_import_embeddings_shards_skips_seen_shards_even_with_zero_matches(client, tmp_path, monkeypatch):
    """_import_embeddings_shards persists seen_shards even on 0 matching updates and skips re-reading them."""
    root = configure(client, tmp_path)
    image_file(root / "x.jpg")
    scan(client, root)
    db = runtime.db
    pid = db.fetchone("SELECT id FROM photos")["id"]
    # Face missing embedding
    db.insert_faces(pid, [{"id": "missing_f", "x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2, "crop_rel_path": "m.jpg"}])

    v3 = tmp_path / "v3"
    emb_dir = v3 / "embeddings"
    emb_dir.mkdir(parents=True)
    # Shard contains an unrelated face_id -> 0 matching updates
    shard_meta = write_embeddings_shard(
        emb_dir,
        model_fingerprint("insightface_buffalo_l", 512),
        512,
        [("other_face_id", _emb(9).tobytes())],
    )
    assert shard_meta is not None

    full_reads = []
    header_reads = []
    real_read = sync_engine.read_embeddings_shard
    real_read_ids = sync_engine.read_embeddings_shard_ids

    def spy_read(emb_root, sh):
        full_reads.append(sh["shard"])
        return real_read(emb_root, sh)

    def spy_read_ids(emb_root, sh):
        header_reads.append(sh["shard"])
        return real_read_ids(emb_root, sh)

    monkeypatch.setattr(sync_engine, "read_embeddings_shard", spy_read)
    monkeypatch.setattr(sync_engine, "read_embeddings_shard_ids", spy_read_ids)

    # First run indexes the shard header once, downloads 0 full matrices (missing_f not in header)
    n1 = sync_engine._import_embeddings_shards(db, v3, [shard_meta])
    assert n1 == 0
    assert len(header_reads) == 1
    assert len(full_reads) == 0

    # Second run skips both header read and full matrix read completely
    n2 = sync_engine._import_embeddings_shards(db, v3, [shard_meta])
    assert n2 == 0
    assert len(header_reads) == 1
    assert len(full_reads) == 0


# =========================================================================
# Batch 2: 130k Backend & Memory Optimizations
# =========================================================================

def test_batch2_covering_indexes_and_deferred_join_plans(client, tmp_path):
    """Verify EXPLAIN QUERY PLAN uses all Batch 2 covering indexes with zero heap seeks."""
    root = configure(client, tmp_path)
    image_file(root / "p.jpg")
    scan(client, root)
    db = runtime.db
    conn = db._read_conn()

    def plan(sql: str, params=()) -> str:
        return " | ".join(str(r[-1]) for r in conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall())

    assert "COVERING INDEX idx_faces_person_bg_photo" in plan(
        "SELECT f.person_id, COUNT(*), COUNT(DISTINCT f.photo_id), SUM(f.assignment_source='manual') "
        "FROM faces f INDEXED BY idx_faces_person_bg_photo WHERE f.is_background=0 AND f.person_id IS NOT NULL GROUP BY f.person_id"
    )
    assert "idx_faces_person_source_conf" in plan(
        "SELECT f.id FROM faces f WHERE f.person_id=? AND f.is_background=0 AND f.assignment_source='auto' ORDER BY f.confidence ASC, f.id LIMIT 50",
        ("p1",),
    )
    assert "COVERING INDEX idx_faces_person_cover_pick" in plan(
        "SELECT f.id FROM faces f INDEXED BY idx_faces_person_cover_pick "
        "WHERE f.person_id=? AND f.is_background=0 AND f.crop_rel_path!='' AND f.assignment_source='manual' "
        "ORDER BY f.salience_score DESC, f.id ASC LIMIT 1",
        ("p1",),
    )
    assert "COVERING INDEX idx_faces_fg_missing_emb" in plan(
        "SELECT f.id FROM faces f INDEXED BY idx_faces_fg_missing_emb "
        "WHERE f.is_background=0 AND (f.embedding IS NULL OR f.embedding_dim <= 0)"
    )
    assert "COVERING INDEX idx_face_stats" in plan(
        "SELECT f.photo_id, f.person_id, COUNT(*) FROM faces f INDEXED BY idx_face_stats "
        "WHERE f.photo_id IN ('a','b') AND f.is_background=0 GROUP BY f.photo_id, f.person_id"
    )


def test_batch2_list_photos_include_faces_false_fast_path(client, tmp_path, monkeypatch):
    """GET /api/photos?include_faces=false skips get_faces_for_photos heap reads while returning face_count and person_names."""
    root = configure(client, tmp_path)
    image_file(root / "one.jpg")
    scan(client, root)
    db = runtime.db
    pid = db.fetchone("SELECT id FROM photos")["id"]
    alice = db.get_or_create_person("Alice")["id"]
    db.insert_faces(
        pid,
        [
            {"id": "ff1", "x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2, "crop_rel_path": "ff1.jpg", "person_id": alice, "assignment_source": "manual"},
            {"id": "ff2", "x": 0.5, "y": 0.1, "w": 0.2, "h": 0.2, "crop_rel_path": "ff2.jpg", "assignment_source": "unassigned"},
        ],
    )

    with monkeypatch.context() as mp:
        mp.setattr(db, "get_faces_for_photos", lambda *a, **kw: pytest.fail("must not read faces heap"))
        res = client.get("/api/photos", params={"include_faces": "false"}).raise_for_status().json()
        assert len(res["items"]) == 1
        item = res["items"][0]
        assert item["face_count"] == 2
        assert item["person_names"] == ["Alice"]
        assert item["faces"] == []

    # Detail endpoint still loads full faces list
    detail = client.get(f"/api/photos/{pid}").raise_for_status().json()
    assert detail["face_count"] == 2
    assert len(detail["faces"]) == 2


def test_batch2_media_store_sqlite_pack_index_and_offline_circuit_breaker(tmp_path):
    """MediaStore indexes packs into local SQLite WITHOUT ROWID pack_index.db and trips offline circuit breaker cleanly."""
    lib_dir = tmp_path / "lib"
    lib_dir.mkdir()
    share_v3 = tmp_path / "share_v3"
    packs = share_v3 / "packs"
    packs.mkdir(parents=True)
    payload = b"RIFF\x00\x00\x00\x00WEBPfake-thumb-bytes"
    sha = hashlib.sha256(payload).hexdigest()
    (packs / "pack001.pack").write_bytes(payload)
    (packs / "pack001.idx.json").write_text(
        json.dumps({"entries": {"thumb-abc": {"pack": "pack001", "offset": 0, "length": len(payload), "sha256": sha}}}),
        encoding="utf-8",
    )
    (share_v3 / "manifest.json").write_text(json.dumps({"all_packs": ["pack001"]}), encoding="utf-8")

    try:
        entry = media_store._lookup_pack_entry(lib_dir, share_v3, "thumb-abc")
        assert entry is not None
        assert entry["pack"] == "pack001" and entry["length"] == len(payload)
        assert (lib_dir / "cache" / "pack_index.db").is_file()

        # Verify offline share triggers circuit breaker cleanly without throwing
        import os as _os
        missing_share = tmp_path / "offline_v3"
        assert media_store._lookup_pack_entry(lib_dir, missing_share, "thumb-abc") is None
        expected_key = (_os.path.normcase(str(lib_dir.resolve())), _os.path.normcase(str(missing_share)))
        assert expected_key in media_store._offline_until
    finally:
        media_store.close_pack_index(lib_dir)


def test_batch2_visual_search_photo_epoch_and_float16_cache(client, tmp_path):
    """photo_data_token() stays stable across face edits (preventing 130k visual cache busts) and stores float16 vectors."""
    root = configure(client, tmp_path)
    jpg = image_file(root / "v1.jpg")
    scan(client, root)
    db = runtime.db
    tok0 = db.photo_data_token()

    # Face & person mutations must NOT bump photo_data_token
    pid = db.fetchone("SELECT id FROM photos")["id"]
    p_id = db.get_or_create_person("Tester")["id"]
    db.insert_faces(pid, [{"id": "vf1", "x": 0.2, "y": 0.2, "w": 0.2, "h": 0.2, "person_id": p_id, "assignment_source": "manual"}])
    assert db.photo_data_token() == tok0

    # Visual search populates float16 vector matrix in cache
    res = client.post("/api/photos/similar", files={"file": ("v1.jpg", jpg.read_bytes(), "image/jpeg")}).raise_for_status().json()
    assert res["items"]
    entry = db.visual_cache.get("full")
    assert entry is not None
    assert entry["pack"][5].dtype == np.float16

    # Inserting a new photo DOES bump photo_data_token
    image_file(root / "v2.jpg", 99)
    scan(client, root)
    assert db.photo_data_token() != tok0


def test_batch2_parallel_scan_and_parallel_export(client, tmp_path):
    """Threaded scan_folder_pairs traverses nested trees and parallel export_photos exports all files safely."""
    root = configure(client, tmp_path)
    for idx in range(6):
        image_file(root / f"dir_{idx % 3}" / f"sub_{idx % 2}" / f"img_{idx}.jpg", idx * 17)
    pairs = library.scan_folder_pairs(root)
    assert len(pairs) == 6
    scan(client, root)
    out = tmp_path / "par_out"
    res = exporter.export_photos(runtime.db, ExportRequest(output_dir=str(out), preserve_structure=False))
    assert res["exported"] == 6
    assert res["exported_photos"] == 6
    assert len(list(Path(res["output_dir"]).glob("*.jpg"))) == 6


# =========================================================================
# Batch 3: High-Frequency People Workflow Upgrades
# =========================================================================

def test_batch3_spatial_row_sorting_for_group_photos():
    """sort_faces_by_rows orders multi-row group photos top-row left->right, then bottom-row left->right."""
    # Back row (y ~ 0.15) scrambled horizontally + front row (y ~ 0.55) scrambled horizontally
    faces = [
        {"id": "front_right", "x": 0.72, "y": 0.56, "w": 0.08, "h": 0.10},
        {"id": "back_mid", "x": 0.42, "y": 0.14, "w": 0.08, "h": 0.10},
        {"id": "front_left", "x": 0.12, "y": 0.54, "w": 0.08, "h": 0.10},
        {"id": "back_right", "x": 0.75, "y": 0.16, "w": 0.08, "h": 0.10},
        {"id": "front_mid", "x": 0.45, "y": 0.58, "w": 0.08, "h": 0.10},
        {"id": "back_left", "x": 0.10, "y": 0.15, "w": 0.08, "h": 0.10},
    ]
    ordered = [f["id"] for f in sort_faces_by_rows(faces)]
    assert ordered == ["back_left", "back_mid", "back_right", "front_left", "front_mid", "front_right"]


def test_batch3_cluster_top_batches_apply_all_and_batch_undo(client, tmp_path):
    """Clusters expose top_batches/top_folders; name_cluster(apply_all=True) names full cluster and undo-batch reverts atomically."""
    root = configure(client, tmp_path)
    image_file(root / "2025运动会" / "p1.jpg", 1)
    image_file(root / "2025运动会" / "p2.jpg", 2)
    image_file(root / "2025教研" / "p3.jpg", 3)
    scan(client, root)
    db = runtime.db
    pids = [r["id"] for r in db.fetchall("SELECT id FROM photos ORDER BY file_name")]
    for i, pid in enumerate(pids):
        db.insert_faces(
            pid,
            [
                {
                    "id": f"cf{i}",
                    "x": 0.2,
                    "y": 0.2,
                    "w": 0.2,
                    "h": 0.2,
                    "salience_score": 10.0 - i,
                    "crop_rel_path": f"cf{i}.jpg",
                    "cluster_id": 42,
                    "assignment_source": "unassigned",
                    "embedding": _emb(42),
                }
            ],
        )

    clusters = client.get("/api/people/clusters", params={"cluster_id": 42, "sample_limit": 2}).raise_for_status().json()
    assert len(clusters) == 1
    assert clusters[0]["top_batches"][0] == "2025运动会"
    assert "2025运动会" in clusters[0]["top_folders"][0]

    # Name with reviewed_face_ids=[cf0, cf1] and apply_all=True -> also assigns cf2!
    named = client.post(
        "/api/people/clusters/42/name",
        json={
            "name": "王老师",
            "role_tag": "教师",
            "retrain": False,
            "reviewed_face_ids": ["cf0", "cf1"],
            "exclude_face_ids": [],
            "apply_all": True,
        },
    ).raise_for_status().json()
    assert named["assigned"] == 3
    token = named["batch_undo_token"]
    assert token
    assert db.fetchone("SELECT COUNT(*) AS c FROM faces WHERE assignment_source='manual'")["c"] == 3

    # Undo the entire batch within 5 minutes
    undone = client.post("/api/people/undo-batch", json={"undo_token": token, "async_retrain": False}).raise_for_status().json()
    assert undone["restored"] == 3
    assert db.fetchone("SELECT COUNT(*) AS c FROM faces WHERE assignment_source='unassigned' AND cluster_id=42")["c"] == 3
    assert db.fetchone("SELECT COUNT(*) AS c FROM sync_ops WHERE status='pending'")["c"] == 0


def test_batch3_multi_cluster_merge_and_undo(client, tmp_path):
    """POST /api/people/clusters/merge supports source_cluster_ids (3+ clusters) and returns a working batch_undo_token."""
    root = configure(client, tmp_path)
    image_file(root / "m.jpg")
    scan(client, root)
    db = runtime.db
    pid = db.fetchone("SELECT id FROM photos")["id"]
    db.insert_faces(
        pid,
        [
            {"id": "mc1", "x": 0.1, "y": 0.2, "w": 0.1, "h": 0.1, "crop_rel_path": "mc1.jpg", "cluster_id": 10, "embedding": _emb(10)},
            {"id": "mc2", "x": 0.3, "y": 0.2, "w": 0.1, "h": 0.1, "crop_rel_path": "mc2.jpg", "cluster_id": 20, "embedding": _emb(10)},
            {"id": "mc3", "x": 0.5, "y": 0.2, "w": 0.1, "h": 0.1, "crop_rel_path": "mc3.jpg", "cluster_id": 30, "embedding": _emb(10)},
        ],
    )

    merged = client.post(
        "/api/people/clusters/merge",
        json={"target_cluster_id": 10, "source_cluster_ids": [20, 30], "async_retrain": False},
    ).raise_for_status().json()
    assert merged["mode"] == "merged"
    assert merged["moved_faces"] == 2
    assert merged["total_faces"] == 3
    token = merged["batch_undo_token"]
    assert token

    rows = {r["id"]: r["cluster_id"] for r in db.fetchall("SELECT id, cluster_id FROM faces")}
    assert rows == {"mc1": 10, "mc2": 10, "mc3": 10}

    # Undo restores mc2 -> 20 and mc3 -> 30
    client.post("/api/people/undo-batch", json={"undo_token": token, "async_retrain": False}).raise_for_status()
    rows_after = {r["id"]: r["cluster_id"] for r in db.fetchall("SELECT id, cluster_id FROM faces")}
    assert rows_after == {"mc1": 10, "mc2": 20, "mc3": 30}


def test_batch3_background_recent_sort_restore_fg_and_undo(client, tmp_path):
    """dismiss_clusters stamps hidden_at; background?sort=recent orders newest first; batch-action restore_fg restores & supports undo."""
    root = configure(client, tmp_path)
    image_file(root / "bg.jpg")
    scan(client, root)
    db = runtime.db
    pid = db.fetchone("SELECT id FROM photos")["id"]
    db.insert_faces(
        pid,
        [
            {"id": "bf_old", "x": 0.1, "y": 0.2, "w": 0.15, "h": 0.15, "salience_score": 9.0, "crop_rel_path": "bo.jpg", "is_background": 1},
            {"id": "bf_new", "x": 0.5, "y": 0.2, "w": 0.15, "h": 0.15, "salience_score": 1.0, "crop_rel_path": "bn.jpg", "cluster_id": 77, "is_background": 0},
        ],
    )
    db.execute("UPDATE faces SET hidden_at='2024-01-01T00:00:00Z' WHERE id='bf_old'")

    dismissed = client.post("/api/people/clusters/dismiss", json={"cluster_ids": [77], "async_retrain": False}).raise_for_status().json()
    assert dismissed["dismissed_faces"] == 1
    assert dismissed["batch_undo_token"]

    # sort=recent puts bf_new (lower salience, newer hidden_at) BEFORE bf_old
    recent = client.get("/api/people/background", params={"sort": "recent"}).raise_for_status().json()["items"]
    assert [it["id"] for it in recent[:2]] == ["bf_new", "bf_old"]

    # sort=salience puts bf_old (salience 9.0) BEFORE bf_new (salience 1.0)
    sal = client.get("/api/people/background", params={"sort": "salience"}).raise_for_status().json()["items"]
    assert [it["id"] for it in sal[:2]] == ["bf_old", "bf_new"]

    # Batch restore_fg recovers bf_new cleanly and emits standard face.set_background op
    restored = client.post(
        "/api/people/faces/batch-action",
        json={"action": "restore_fg", "retrain": False, "async_retrain": False, "items": [{"face_id": "bf_new"}]},
    ).raise_for_status().json()
    assert restored["processed"] == 1
    assert db.fetchone("SELECT is_background, hidden_at FROM faces WHERE id='bf_new'") == {"is_background": 0, "hidden_at": ""}
    ops = db.fetchall("SELECT operation FROM sync_ops WHERE entity_id='bf_new' AND status='pending'")
    assert any(o["operation"] == "face.set_background" for o in ops)

    # Undo restore_fg returns bf_new to background
    client.post("/api/people/undo-batch", json={"undo_token": restored["batch_undo_token"], "async_retrain": False}).raise_for_status()
    assert db.fetchone("SELECT is_background FROM faces WHERE id='bf_new'")["is_background"] == 1


def test_batch3_rename_category_sync_probe_and_ignore_filtered_issues(client, tmp_path):
    """Test category rename, read-only sync/probe (v3/v2/empty), and batch ignore-filtered issues."""
    root = configure(client, tmp_path)
    image_file(root / "ok.jpg")
    scan(client, root)
    db = runtime.db

    # 1. Category rename
    p1 = db.get_or_create_person("张一", "高一1班")["id"]
    p2 = db.get_or_create_person("张二", "高一1班")["id"]
    p3 = db.get_or_create_person("李三", "教务处")["id"]
    res_cat = client.post("/api/people/categories/rename", json={"old_name": "高一1班", "new_name": "高二1班"}).raise_for_status().json()
    assert res_cat["updated"] == 2
    roles = {r["id"]: r["role_tag"] for r in db.fetchall("SELECT id, role_tag FROM persons")}
    assert roles[p1] == "高二1班" and roles[p2] == "高二1班" and roles[p3] == "教务处"

    # 2. Read-only POST sync/probe
    empty_share = tmp_path / "empty_share"
    empty_share.mkdir()
    assert client.post("/api/system/sync/probe", json={"index_share": str(empty_share)}).raise_for_status().json()["exists"] is False

    v3_share = tmp_path / "v3_share"
    (v3_share / "v3").mkdir(parents=True)
    (v3_share / "v3" / "manifest.json").write_text(
        json.dumps({"protocol": 3, "revision": 12, "photo_count": 130000, "person_count": 420, "device_name": "MainPC", "published_at": "2026-12-20T08:00:00Z"}),
        encoding="utf-8",
    )
    p_v3 = client.post("/api/system/sync/probe", json={"index_share": str(v3_share)}).raise_for_status().json()
    assert p_v3["exists"] is True and p_v3["protocol"] == 3 and p_v3["revision"] == 12 and p_v3["photos"] == 130000

    v2_share = tmp_path / "v2_share"
    v2_share.mkdir()
    (v2_share / "index-manifest.json").write_text(
        json.dumps({"version": 2, "revision": 5, "photos": 800, "persons": 20, "published_at": "2026-01-01T00:00:00Z"}),
        encoding="utf-8",
    )
    p_v2 = client.post("/api/system/sync/probe", json={"index_share": str(v2_share)}).raise_for_status().json()
    assert p_v2["exists"] is True and p_v2["protocol"] == 2 and p_v2["photos"] == 800

    # 3. Batch ignore filtered issues
    db.record_issue("dir/a.jpg", "a.jpg", "corrupt_image", "bad header")
    db.record_issue("dir/b.jpg", "b.jpg", "corrupt_image", "truncated")
    db.record_issue("dir/c.jpg", "c.jpg", "permission_denied", "access denied")
    ign = client.post("/api/system/issues/ignore-filtered", json={"category": "corrupt_image"}).raise_for_status().json()
    assert ign["ignored"] == 2
    open_issues = client.get("/api/system/issues", params={"status": "open"}).raise_for_status().json()["items"]
    assert [it["file_name"] for it in open_issues] == ["c.jpg"]
