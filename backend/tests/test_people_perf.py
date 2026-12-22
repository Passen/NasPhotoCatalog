"""Synthetic regressions for people queries, manual edits and background learning."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import numpy as np

from app.config import config_manager
from app.database import now_iso
from app.routers import people, photos
from app.runtime import runtime
from app.services.face_learning import ActiveFaceLearner, BackgroundFaceLearner
from test_catalog import client


def face(fid, cid=None, score=1, **extra):
    return dict(id=fid, x=0, y=0, w=.3, h=.3, salience_score=score,
                crop_rel_path=f"cache/faces/{fid}.webp", cluster_id=cid, **extra)


def seed(pid, *faces):
    db = runtime.db
    db.upsert_photo(dict(id=pid, file_name=pid, created_at=now_iso()))
    db.insert_faces(pid, list(faces))


def test_cluster_page_plan_and_samples(client):
    seed("p", face("b", 7), face("a", 7), face("c", 7, 2), face("d", 3))
    db = runtime.db
    conn = db._read_conn()
    trace = []
    conn.set_trace_callback(trace.append)
    page = people.list_clusters(limit=1, sample_limit=2)
    conn.set_trace_callback(None)
    assert page[0]["face_count"] == 3
    assert [f["id"] for f in page[0]["sample_faces"]] == ["c", "a"]
    assert people.list_clusters(cluster_id=7, sample_limit=2) == page
    assert people.list_clusters(offset=1)[0]["cluster_id"] == 3
    scans = [sql for sql in trace if "idx_faces_unassigned_cluster_cover" in sql]
    assert len(scans) == 3  # cluster_counts + enrich_cluster_metadata + top samples all use covering index
    for sql in scans:
        plan = [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql)]
        assert any("idx_faces_unassigned_cluster_cover" in line for line in plan)
    # SQLite may emit DeferredSeek for a partial index. No table column may be read.
    ops = conn.execute("EXPLAIN " + scans[0]).fetchall()
    table = conn.execute("SELECT rootpage FROM sqlite_master WHERE name='faces'").fetchone()[0]
    cursors = {r[2] for r in ops if r[1] == "OpenRead" and r[3] == table}
    assert not any(r[1] == "Column" and r[2] in cursors for r in ops)
    seed("hidden", face("other", 7, 9))
    db.update_photo_fields("hidden", {"archived": 1})
    assert people.list_clusters(limit=1, sample_limit=2) == page
    assert people.list_people()["stats"]["fg_faces"] == 4
    assert client.get("/api/people/clusters?sample_limit=501").status_code == 422


def test_name_atomic_cover_and_stable_groups(client):
    seed("p", face("a", 1), face("b", 1), face("c", 2), face("d", 1))
    db = runtime.db
    assert not people.list_people()["persons"]
    seq = db.write_seq
    result = people.name_cluster(1, people.NameClusterRequest(
        name="Anna", reviewed_face_ids=["a", "b"], exclude_face_ids=["b"], retrain=False))
    assert db.write_seq == seq + 1
    assert result["person"]["cover_face_id"] == people.list_people()["persons"][0]["cover_face_id"] == "a"
    assert db.fetchone("SELECT cluster_id FROM faces WHERE id='c'")["cluster_id"] == 2
    assert db.fetchone("SELECT cluster_id FROM faces WHERE id='d'")["cluster_id"] == 1
    assert db.fetchone("SELECT feedback_type FROM face_feedback WHERE face_id='b'")["feedback_type"] == "rejected"


def test_streaming_conflicts_rejections_and_idempotence(client):
    db = runtime.db
    pid = db.get_or_create_person("Anna")["id"]
    v = np.array([1., 0.], dtype=np.float32)
    seed("p", face("manual", embedding=v, person_id=pid, assignment_source="manual"),
         face("duplicate", embedding=v))
    seed("q", face("auto", embedding=v))
    seed("r", face("negative", embedding=np.array([.6, .8], dtype=np.float32)))
    seed("s", face("tie1", embedding=v), face("tie2", embedding=v))
    db.add_feedback("negative", pid, "rejected")
    learner = ActiveFaceLearner(db, config_manager.settings)
    result = learner.retrain_and_reclassify(batch_size=2)
    assert result["hard_negatives"] == 1
    assert {r["id"]: r["assignment_source"] for r in db.fetchall("SELECT id, assignment_source FROM faces")} == {
        "manual": "manual", "duplicate": "suggested", "auto": "auto", "negative": "unassigned",
        "tie1": "suggested", "tie2": "suggested",
    }
    assert learner.retrain_and_reclassify(batch_size=2)["changed_faces"] == 0


def test_coalesced_worker_and_nonblocking_reads(client, monkeypatch):
    db = runtime.db
    worker = BackgroundFaceLearner()
    entered, release = Event(), Event()
    calls = []

    def learn(self, **kwargs):
        calls.append(kwargs["recluster_all"])
        with db.transaction() as conn:
            db.get_or_create_person_in(conn, "uncommitted")
            entered.set()
            assert release.wait(5)
        return {"ok": True}

    monkeypatch.setattr(ActiveFaceLearner, "retrain_and_reclassify", learn)
    worker.schedule(db, config_manager.settings, debounce_s=10, recluster_all=True)
    worker.schedule(db, config_manager.settings, debounce_s=0)
    with ThreadPoolExecutor(1) as pool:
        try:
            assert entered.wait(3)
            assert pool.submit(db.fetchall, "SELECT id FROM persons").result(timeout=2) == []
        finally:
            release.set()
            assert worker.wait_idle(5)
    assert calls == [True]
    assert worker.status(db.library_dir)["last_result"] == {"ok": True}


def test_duplicate_name(client):
    db = runtime.db
    db.get_or_create_person("Anna")
    pid = db.get_or_create_person("Bob")["id"]
    response = client.patch(f"/api/people/{pid}", json={"name": "Anna"})
    assert response.status_code == 409
    assert response.json()["detail"] == "已存在同名人物"


def test_cancel_pending_skips_learning(client, monkeypatch):
    seed("p")
    cancel = Event()

    def start(kind, work, message):
        return SimpleNamespace(model_dump=lambda: work(None, cancel))

    monkeypatch.setattr(photos.job_manager, "start", start)
    monkeypatch.setattr(photos.job_manager, "update", lambda *a, **kw: None)
    monkeypatch.setattr(photos, "_analyze_nas_photo", lambda _: cancel.set() or 1)
    monkeypatch.setattr(ActiveFaceLearner, "retrain_and_reclassify", lambda self, **kw: {"ran": True})
    result = photos.start_analyze_pending()
    assert result["analyzed"] == 1 and result["learning"] == {}

def test_directory_counts_cache(client):
    from app.services.nas_folders import directory_counts

    db = runtime.db
    settings = SimpleNamespace(catalog_role="publisher", nas_source_folders=["A"])
    conn = db._read_conn()
    trace = []
    conn.set_trace_callback(trace.append)
    try:
        directory_counts(db, settings)[0]["count"] = 99
        assert directory_counts(db, settings) == [{"path": "A", "count": 0, "direct_count": 0, "cover_thumb_url": ""}]
        assert sum("GROUP BY rel_dir" in sql for sql in trace) == 1
        db.upsert_photo(dict(id="p", file_name="p.jpg", jpg_rel_path="A/B/p.jpg", created_at=now_iso()))
        assert directory_counts(db, settings) == [
            {"path": "A", "count": 1, "direct_count": 0, "cover_thumb_url": "/api/photos/p/thumb"}
        ]
        assert directory_counts(db, settings, nested=True)[1] == {
            "path": "A/B", "count": 1, "direct_count": 1, "cover_thumb_url": "/api/photos/p/thumb"
        }
        settings.nas_source_folders = ["C"]
        assert directory_counts(db, settings) == [{"path": "C", "count": 0, "direct_count": 0, "cover_thumb_url": ""}]
        settings.nas_source_folders = ["A"]
        db.update_photo_fields("p", {"archived": 1})
        assert directory_counts(db, settings) == [{"path": "A", "count": 0, "direct_count": 0, "cover_thumb_url": ""}]
    finally:
        conn.set_trace_callback(None)


def test_stream_scan_plan(client):
    db = runtime.db
    seed("p", face("f", embedding=np.array([1., 0.], dtype=np.float32)))
    seed("other")
    conn = db._read_conn()
    for archived in (0, 1):
        db.update_photo_fields("other", {"archived": archived})
        trace = []
        conn.set_trace_callback(trace.append)
        try:
            ActiveFaceLearner(db, config_manager.settings).retrain_and_reclassify(recluster_all=False)
        finally:
            conn.set_trace_callback(None)
        sql = next(s for s in trace if "f.rowid AS _rid" in s)
        assert ("JOIN photos" in sql) == bool(archived)
        plan = [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql)]
        assert "SEARCH f USING INDEX idx_faces_bg (is_background=? AND rowid>?)" in plan
        assert not any("TEMP B-TREE" in line for line in plan)
