"""Regression tests for backend performance, v3 sync consistency, storage, and API UX fixes."""
from __future__ import annotations

import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import cv2
import numpy as np
import pytest

from app.config import config_manager
from app.database import Database, now_iso
from app.models import ExportRequest
from app.runtime import runtime
from app.services import cluster_review, exporter
from app.services.face_learning import cluster_unknowns
from app.services.jobs import job_manager
from app.services.library import PreviewImageCache
from app.services.media_store import MediaStore
from app.services.sync import engine as sync_engine
from app.services.sync.engine import sync_bidirectional
from test_catalog import API, client, configure, image_file, scan


def _webp_bytes(seed: int = 1, size: int = 64) -> bytes:
    img = np.random.default_rng(seed).integers(20, 230, (size, size, 3), dtype=np.uint8)
    ok, buf = cv2.imencode(".webp", img)
    assert ok
    return buf.tobytes()


def test_v3_incremental_sync_exact_16char_thumb_and_offline_serve(client, tmp_path, monkeypatch):
    root = configure(client, tmp_path)
    image_file(root / "ev1" / "one.jpg", seed=11)
    scan(client, root)
    db_a = runtime.db
    settings_a = config_manager.settings
    settings_b = settings_a.model_copy(update={"device_id": "peer-b"})
    db_b = Database(tmp_path / "peer_b")
    try:
        # Initial sync (R1): A pushes photo 1, B bootstraps
        r1 = sync_bidirectional(db_a, settings_a)
        assert r1["revision"] == 1
        p1 = db_a.fetchone("SELECT id, thumb_rel_path FROM photos")
        assert len(p1["id"]) == 64 and p1["thumb_rel_path"] == f"cache/thumbs/{p1['id'][:16]}.webp"

        b1 = sync_bidirectional(db_b, settings_b)
        assert b1["bootstrapped_local"] is True and b1["downloaded_media"] >= 1
        assert (db_b.library_dir / p1["thumb_rel_path"]).is_file()
        assert not (db_b.library_dir / "cache" / "thumbs" / f"{p1['id']}.webp").exists()

        # Incremental sync (R2): A adds two more photos and pushes
        image_file(root / "ev2" / "two.jpg", seed=22)
        image_file(root / "ev2" / "three.jpg", seed=33)
        scan(client, root)
        r2 = sync_bidirectional(db_a, settings_a)
        assert r2["revision"] == 2 and r2["uploaded_media"] >= 2

        # Track .npcp opens during incremental pull to verify pack-grouped single-open behavior
        npcp_opens: list[str] = []
        orig_open = Path.open

        def traced_open(self, *args, **kwargs):
            if self.suffix == ".npcp":
                npcp_opens.append(self.name)
            return orig_open(self, *args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(Path, "open", traced_open)
            b2 = sync_bidirectional(db_b, settings_b)

        assert b2["downloaded_media"] >= 2
        assert len(npcp_opens) == len(set(npcp_opens)) and len(npcp_opens) >= 1

        # Verify ALL thumbnails on Peer B live at exact 16-char thumb_rel_path with zero 64-char orphans
        thumb_dir_b = db_b.library_dir / "cache" / "thumbs"
        for row in db_b.fetchall("SELECT id, thumb_rel_path FROM photos"):
            assert row["thumb_rel_path"] == f"cache/thumbs/{row['id'][:16]}.webp"
            assert (db_b.library_dir / row["thumb_rel_path"]).is_file()
            assert not (thumb_dir_b / f"{row['id']}.webp").exists()

        # Offline read with empty index_share must succeed purely from local 16-char files
        offline_store = MediaStore(db_b, "")
        for row in db_b.fetchall("SELECT id, thumb_rel_path FROM photos"):
            data = offline_store.read_bytes("thumb-" + row["id"], row["thumb_rel_path"])
            assert data and data[:4] == b"RIFF"

        # Legacy 64-char filename fallback still works seamlessly if 16-char is moved to 64-char
        sample = db_b.fetchone("SELECT id, thumb_rel_path FROM photos LIMIT 1")
        short_path = db_b.library_dir / sample["thumb_rel_path"]
        long_path = thumb_dir_b / f"{sample['id']}.webp"
        expected = short_path.read_bytes()
        short_path.rename(long_path)
        assert offline_store.has_local("thumb-" + sample["id"], sample["thumb_rel_path"])
        assert offline_store.read_bytes("thumb-" + sample["id"], sample["thumb_rel_path"]) == expected
    finally:
        db_b.close()


def test_media_store_put_local_atomic_and_concurrent(tmp_path):
    db = Database(tmp_path / "lib")
    try:
        store = MediaStore(db)
        payloads = [_webp_bytes(seed=i, size=48) for i in range(12)]

        def worker(i: int) -> Path | None:
            rel = f"cache/thumbs/item_{i % 4}.webp"
            return store.put_local(rel, payloads[i])

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(worker, range(12)))
        assert all(p is not None and p.is_file() for p in results)

        thumb_dir = db.library_dir / "cache" / "thumbs"
        entries = list(thumb_dir.iterdir())
        assert all(e.is_file() and e.suffix == ".webp" for e in entries)
        assert len(entries) == 4
    finally:
        db.close()


def test_fast_etag_304_skips_file_and_blob_reads(client, tmp_path, monkeypatch):
    source = configure(client, tmp_path)
    image_file(source / "a.jpg", seed=5)
    scan(client, source)
    db = runtime.db
    row = db.fetchone("SELECT id, thumb_rel_path FROM photos")
    pid = row["id"]
    thumb_path = db.library_dir / row["thumb_rel_path"]

    # 1. Publisher local file fast ETag 304 (must NOT open/read file on 304 hit)
    r1 = client.get(f"/api/photos/{pid}/thumb")
    assert r1.status_code == 200
    assert "max-age=60" in r1.headers.get("cache-control", "")
    etag1 = r1.headers["etag"]

    orig_open = Path.open

    def deny_thumb_open(self, *args, **kwargs):
        if self.resolve() == thumb_path.resolve():
            raise AssertionError("304 ETag hit must not open or read local WebP file")
        return orig_open(self, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "open", deny_thumb_open)
        r304 = client.get(f"/api/photos/{pid}/thumb", headers={"If-None-Match": etag1})
        assert r304.status_code == 304

    # Modify file -> returns 200 with updated ETag
    thumb_path.write_bytes(_webp_bytes(seed=99, size=32))
    r200 = client.get(f"/api/photos/{pid}/thumb", headers={"If-None-Match": etag1})
    assert r200.status_code == 200 and r200.headers["etag"] != etag1

    # 2. Reader catalog_media BLOB fast ETag 304 (must NOT read catalog_media.data BLOB)
    assert client.post(API + "publish").status_code == 200
    configure(client, tmp_path, "reader")
    assert client.post(API + "sync").status_code == 200

    rr1 = client.get(f"/api/photos/{pid}/thumb")
    assert rr1.status_code == 200
    retag = rr1.headers["etag"]

    conn = runtime.db._read_conn()
    conn.set_authorizer(
        lambda op, t, col, *_: sqlite3.SQLITE_DENY if t == "catalog_media" and col == "data" else sqlite3.SQLITE_OK
    )
    try:
        rr304 = client.get(f"/api/photos/{pid}/thumb", headers={"If-None-Match": retag})
        assert rr304.status_code == 304
    finally:
        conn.set_authorizer(None)

    # Mutate BLOB -> trigger clears sha256 -> revalidation returns 200
    runtime.db.execute("UPDATE catalog_media SET data=? WHERE key=?", (b"changed", "thumb-" + pid))
    rr200 = client.get(f"/api/photos/{pid}/thumb", headers={"If-None-Match": retag})
    assert rr200.status_code == 200 and rr200.content == b"changed"


def test_readonly_jobs_allow_people_edits_and_active_sync_fast_409(client, tmp_path):
    configure(client, tmp_path)

    for kind in ("export",):
        started, release = threading.Event(), threading.Event()

        def blocker(job, cancel):
            started.set()
            release.wait(5)
            return {}

        job = job_manager.start(kind, blocker, f"testing {kind}")
        try:
            assert started.wait(3)
            assert job_manager.busy() is True
            assert job_manager.busy_writing() is False
            st = client.get("/api/system/status").raise_for_status().json()
            assert st["busy"] is True and st["busy_writing"] is False

            # People edits MUST succeed while read-only job runs
            created = client.post("/api/people", json={"name": f"人物_{kind}"})
            assert created.status_code == 200, created.text
            pid = created.json()["id"]
            patched = client.patch(f"/api/people/{pid}", json={"role_tag": "教师"})
            assert patched.status_code == 200, patched.text

            # Exclusive jobs (import / sync / second export / settings switch) MUST still be rejected with 409
            assert client.post("/api/photos/import", json={"folder_path": str(tmp_path)}).status_code == 409
            assert client.post("/api/system/sync/run").status_code == 409
            assert client.post("/api/photos/export", json={"output_dir": str(tmp_path / "out")}).status_code == 409
            assert client.patch("/api/system/settings", json={}).status_code == 409
        finally:
            release.set()
            for _ in range(100):
                j = job_manager.get(job.id)
                if j and j.status not in ("queued", "running"):
                    break
                time.sleep(0.02)

    # audit_issues mutates issue_log, so it MUST count as busy_writing() and block settings/writes
    started, release = threading.Event(), threading.Event()
    job = job_manager.start("audit_issues", lambda j, c: (started.set(), release.wait(5), {})[-1], "testing audit_issues")
    try:
        assert started.wait(3)
        assert job_manager.busy() is True
        assert job_manager.busy_writing() is True
        assert client.patch("/api/system/settings", json={}).status_code == 409
    finally:
        release.set()
        for _ in range(100):
            j = job_manager.get(job.id)
            if j and j.status not in ("queued", "running"):
                break
            time.sleep(0.02)

    # Active v3 sync MUST return fast 409 before write lock on mutating endpoints
    with sync_engine._sync_lock:
        sync_engine._sync_progress.update(active=True, phase="media")
    try:
        res = client.post("/api/people", json={"name": "同步期间禁止"})
        assert res.status_code == 409
        assert "同步" in res.json()["detail"]
    finally:
        with sync_engine._sync_lock:
            sync_engine._sync_progress.update(active=False, phase="")


def test_estimate_export_sql_chunked_ids_and_unnamed_folder(client, tmp_path, monkeypatch):
    root = configure(client, tmp_path)
    p_named = image_file(root / "day1" / "named.jpg", seed=1)
    p_unnamed = image_file(root / "day1" / "unnamed.jpg", seed=2)
    scan(client, root)
    db = runtime.db
    rows = {r["file_name"]: r["id"] for r in db.fetchall("SELECT id, file_name FROM photos")}
    pid_named = rows["named.jpg"]
    pid_unnamed = rows["unnamed.jpg"]

    person = db.get_or_create_person("张老师")
    db.insert_faces(
        pid_named,
        [dict(id="f_named", x=0.1, y=0.1, w=0.2, h=0.2, person_id=person["id"], assignment_source="manual")],
    )

    # Add 950 synthetic photos to exceed SQLite's 999 variable limit on photo_ids
    extra_ids = [f"extra_{i:04d}" for i in range(950)]
    with db.transaction() as conn:
        conn.executemany(
            """INSERT INTO photos(id, file_name, jpg_rel_path, rel_dir, source_signature, captured_at, created_at)
               VALUES (?, ?, ?, 'extra/', '[[1000,1],null]', '2026-01-01T00:00:00', ?)""",
            [(eid, f"{eid}.jpg", f"extra/{eid}.jpg", now_iso()) for eid in extra_ids],
        )

    out_dir = tmp_path / "exports"
    out_dir.mkdir()
    all_ids = [pid_named, pid_unnamed, *extra_ids]
    assert len(all_ids) == 952

    # estimate_export MUST NOT call get_faces_for_photos and MUST handle >900 photo_ids
    with monkeypatch.context() as mp:
        mp.setattr(db, "get_faces_for_photos", lambda *a, **kw: pytest.fail("estimate_export must use SQL GROUP BY"))
        est = exporter.estimate_export(
            db,
            ExportRequest(output_dir=str(out_dir), group_by_person=True, photo_ids=all_ids),
        )
    assert est["photo_count"] == 952
    assert est["file_count"] == 952
    assert est["estimated_bytes"] == p_named.stat().st_size + p_unnamed.stat().st_size + 950 * 1000

    # export_photos with group_by_person=True puts unnamed photos into 未命名/ and leaves no temp artifacts
    res = exporter.export_photos(
        db,
        ExportRequest(output_dir=str(out_dir), group_by_person=True, photo_ids=[pid_named, pid_unnamed]),
    )
    out_root = Path(res["output_dir"])
    assert (out_root / "张老师" / "named.jpg").read_bytes() == p_named.read_bytes()
    assert (out_root / "未命名" / "unnamed.jpg").read_bytes() == p_unnamed.read_bytes()
    assert not (out_root / "unnamed.jpg").exists()
    assert not list(out_root.rglob(".npc-*"))


def test_people_background_search_and_person_faces_source_filter(client, tmp_path):
    configure(client, tmp_path)
    db = runtime.db
    db.upsert_photo(dict(id="p1", file_name="meeting_01.jpg", jpg_rel_path="2026/教研/meeting_01.jpg",
                         batch_name="2026/教研", captured_at="2026-03-10T09:00:00", created_at=now_iso()))
    db.upsert_photo(dict(id="p2", file_name="sports_02.jpg", jpg_rel_path="2026/运动会/sports_02.jpg",
                         batch_name="2026/运动会", captured_at="2026-05-20T14:00:00", created_at=now_iso()))
    person = db.get_or_create_person("赵老师")
    db.insert_faces("p1", [
        dict(id="bg1", x=0.1, y=0.1, w=0.2, h=0.2, salience_score=0.9, is_background=True, crop_rel_path="cache/faces/bg1.webp"),
        dict(id="fa1", x=0.4, y=0.1, w=0.2, h=0.2, person_id=person["id"], assignment_source="auto", confidence=0.72, crop_rel_path="cache/faces/fa1.webp"),
    ])
    db.insert_faces("p2", [
        dict(id="bg2", x=0.1, y=0.1, w=0.2, h=0.2, salience_score=0.5, is_background=True, crop_rel_path="cache/faces/bg2.webp"),
        dict(id="fm1", x=0.4, y=0.1, w=0.2, h=0.2, person_id=person["id"], assignment_source="manual", confidence=1.0, crop_rel_path="cache/faces/fm1.webp"),
    ])

    bg_all = client.get("/api/people/background").raise_for_status().json()
    assert bg_all["total"] == 2 and [i["id"] for i in bg_all["items"]] == ["bg1", "bg2"]
    bg_q1 = client.get("/api/people/background", params={"q": "教研"}).raise_for_status().json()
    assert bg_q1["total"] == 1 and bg_q1["items"][0]["id"] == "bg1"
    bg_q2 = client.get("/api/people/background", params={"q": "sports_02"}).raise_for_status().json()
    assert bg_q2["total"] == 1 and bg_q2["items"][0]["id"] == "bg2"

    f_all = client.get(f"/api/people/{person['id']}/faces").raise_for_status().json()
    f_auto = client.get(f"/api/people/{person['id']}/faces", params={"source": "auto"}).raise_for_status().json()
    f_manual = client.get(f"/api/people/{person['id']}/faces", params={"source": "manual"}).raise_for_status().json()
    assert len(f_all) == 2
    assert [f["id"] for f in f_auto] == ["fa1"]
    assert [f["id"] for f in f_manual] == ["fm1"]


def test_resolve_all_conflicts_and_human_readable_person_summary(client, tmp_path):
    configure(client, tmp_path)
    db_a = runtime.db
    settings_a = config_manager.settings
    settings_b = settings_a.model_copy(update={"device_id": "peer-b"})
    db_b = Database(tmp_path / "peer_b")
    try:
        p1 = db_a.get_or_create_person("王老师")
        p2 = db_a.get_or_create_person("李老师")
        sync_bidirectional(db_a, settings_a)
        sync_bidirectional(db_b, settings_b)

        # Concurrent conflicting edits on BOTH people (name on p1, role_tag on p2)
        with db_a.transaction() as conn:
            conn.execute("UPDATE persons SET name='王校长' WHERE id=?", (p1["id"],))
            db_a.record_op_in(conn, device_id=settings_a.device_id, entity_type="person", entity_id=p1["id"],
                              operation="person.update", payload={"name": "王校长"}, before={"name": "王老师"})
            conn.execute("UPDATE persons SET role_tag='校长' WHERE id=?", (p2["id"],))
            db_a.record_op_in(conn, device_id=settings_a.device_id, entity_type="person", entity_id=p2["id"],
                              operation="person.update", payload={"role_tag": "校长"}, before={"role_tag": ""})
        with db_b.transaction() as conn:
            conn.execute("UPDATE persons SET name='王主任' WHERE id=?", (p1["id"],))
            db_b.record_op_in(conn, device_id=settings_b.device_id, entity_type="person", entity_id=p1["id"],
                              operation="person.update", payload={"name": "王主任"}, before={"name": "王老师"})
            conn.execute("UPDATE persons SET role_tag='班主任' WHERE id=?", (p2["id"],))
            db_b.record_op_in(conn, device_id=settings_b.device_id, entity_type="person", entity_id=p2["id"],
                              operation="person.update", payload={"role_tag": "班主任"}, before={"role_tag": ""})

        # B pushes first, A pulls -> 2 open conflicts on A
        sync_bidirectional(db_b, settings_b)
        pull_res = sync_bidirectional(db_a, settings_a)
        assert pull_res["status"] == "conflicts"
        conflicts = client.get("/api/system/sync/conflicts").raise_for_status().json()["conflicts"]
        assert len(conflicts) == 2

        by_field = {c["field_name"]: c for c in conflicts}
        c_name = by_field["name"]
        assert "姓名" in c_name["summary"] and "王校长" in c_name["summary"] and "王主任" in c_name["summary"]
        assert p1["id"] not in c_name["summary"]
        assert c_name["local"]["display_label"] == "改名为「王校长」"
        assert c_name["remote"]["display_label"] == "改名为「王主任」"

        c_role = by_field["role_tag"]
        assert "角色标签" in c_role["summary"] and "李老师" in c_role["summary"]
        assert p2["id"] not in c_role["summary"]

        # Resolve all via new bulk endpoint
        res_all = client.post("/api/system/sync/conflicts/resolve-all", json={"choice": "keep_local"}).raise_for_status().json()
        assert res_all["resolved"] == 2 and res_all["resolution"] == "keep_local"
        assert db_a.open_conflicts_count() == 0

        # Next sync commits A's kept choices and B converges
        assert sync_bidirectional(db_a, settings_a)["status"] == "synced"
        assert sync_bidirectional(db_b, settings_b)["status"] == "synced"
        assert db_b.fetchone("SELECT name FROM persons WHERE id=?", (p1["id"],))["name"] == "王校长"
        assert db_b.fetchone("SELECT role_tag FROM persons WHERE id=?", (p2["id"],))["role_tag"] == "校长"
    finally:
        db_b.close()


def test_database_query_cache_bounded_lru(tmp_path):
    db = Database(tmp_path / "lru")
    try:
        for i in range(200):
            db.cached_query(f"k:{i}", lambda _c, v=i: v, immutable=True)
        assert len(db._query_cache) == 128
        assert "k:0" not in db._query_cache
        assert "k:72" in db._query_cache

        # Touch oldest surviving entry k:72 so k:73 becomes LRU
        assert db.cached_query("k:72", lambda _c: -1, immutable=True) == 72
        db.cached_query("k:200", lambda _c: 200, immutable=True)
        assert len(db._query_cache) == 128
        assert "k:72" in db._query_cache
        assert "k:73" not in db._query_cache
    finally:
        db.close()


def test_cluster_unknowns_respects_cancel_ev(monkeypatch):
    rng = np.random.default_rng(7)
    vecs = rng.normal(size=(2600, 16)).astype(np.float32)
    vecs /= np.linalg.norm(vecs, axis=1, keepdims=True)

    # Pre-cancelled event exits immediately
    ev_pre = threading.Event()
    ev_pre.set()
    assert cluster_unknowns(vecs[:100], 0.4, cancel_ev=ev_pre) is None

    # Cancellation triggered during first 512-item block stops before remaining blocks
    ev_mid = threading.Event()
    from app.services import face_learning as fl

    orig_cls = fl._AgglomerativeClustering
    blocks_seen = 0

    class CountingAgglo:
        def __init__(self, *args, **kwargs):
            self._inner = orig_cls(*args, **kwargs) if orig_cls else None

        def fit_predict(self, block):
            nonlocal blocks_seen
            blocks_seen += 1
            ev_mid.set()
            return np.zeros(len(block), dtype=int)

    monkeypatch.setattr(fl, "_AgglomerativeClustering", CountingAgglo)
    assert cluster_unknowns(vecs, 0.4, cancel_ev=ev_mid) is None
    assert blocks_seen == 1


def test_preview_singleflight_date_validation_and_batched_merge_queries(client, tmp_path, monkeypatch):
    root = configure(client, tmp_path)
    img_path = image_file(root / "shot.jpg", seed=77)

    # 1. PreviewImageCache singleflight deduplicates simultaneous decode/encode calls
    cache = PreviewImageCache(max_items=8)
    decode_calls = 0
    entered, release = threading.Event(), threading.Event()
    from app.services import library as lib_mod

    orig_decode = lib_mod.decode_image_bgr

    def slow_decode(path, **kwargs):
        nonlocal decode_calls
        decode_calls += 1
        entered.set()
        assert release.wait(5)
        return orig_decode(path, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(lib_mod, "decode_image_bgr", slow_decode)
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(cache.get_or_encode_jpeg, "k1", img_path, 800, 85)
            assert entered.wait(3)
            f2 = pool.submit(cache.get_or_encode_jpeg, "k1", img_path, 800, 85)
            time.sleep(0.05)
            release.set()
            b1, b2 = f1.result(timeout=5), f2.result(timeout=5)
    assert b1 == b2 and decode_calls == 1

    # 2. Invalid date_from / date_to rejected cleanly with 400
    assert client.get("/api/photos", params={"date_from": "not-a-date"}).status_code == 400
    assert client.get("/api/photos", params={"date_to": "2025-13-45"}).status_code == 400
    assert client.get("/api/photos", params={"date_from": "2025-01-01", "date_to": "2025-12-31"}).status_code == 200

    # 3. cluster_review batches cluster_rejections into <=1 query instead of N per-cluster queries
    db = runtime.db
    for i in range(10):
        db.upsert_photo(dict(id=f"cp{i}", file_name=f"cp{i}.jpg", captured_at="2026-01-01", created_at=now_iso()))
        vec = np.ones(16, dtype=np.float32)
        db.insert_faces(
            f"cp{i}",
            [
                dict(id=f"cf{i}_a", cluster_id=i + 1, x=0.1, y=0.1, w=0.2, h=0.2,
                     salience_score=0.9, crop_rel_path="cache/faces/x.webp", embedding=vec),
                dict(id=f"cf{i}_b", cluster_id=i + 1, x=0.5, y=0.1, w=0.2, h=0.2,
                     salience_score=0.8, crop_rel_path="cache/faces/y.webp", embedding=vec),
            ],
        )
    trace: list[str] = []
    conn = db._read_conn()
    conn.set_trace_callback(trace.append)
    try:
        mc = cluster_review.find_cluster_merge_candidates(db, min_size=2, threshold=0.5)
    finally:
        conn.set_trace_callback(None)
    assert len(mc["candidates"]) > 0
    rej_queries = [q for q in trace if "cluster_rejections" in q]
    assert len(rej_queries) == 1

    # 4. /api/system/info caches aggregate counts across repeated calls
    from app.routers import system as system_router

    trace.clear()
    conn.set_trace_callback(trace.append)
    try:
        i1 = system_router.get_system_info(load_engines=False)
        i2 = system_router.get_system_info(load_engines=False)
    finally:
        conn.set_trace_callback(None)
    assert i1["library_stats"]["photo_count"] == i2["library_stats"]["photo_count"] == 10
    assert sum("FROM visible_photos" in q for q in trace) == 1
    # Mutating DB invalidates the cached system_info_counts immediately
    db.delete_photo("cp0")
    i3 = system_router.get_system_info(load_engines=False)
    assert i3["library_stats"]["photo_count"] == 9
