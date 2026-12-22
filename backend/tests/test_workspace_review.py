"""Real workspace handles, switch rollback, and review edits racing a delayed worker."""
import json
import os
import subprocess
import sys
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import config_manager
from app.routers import photos
from app.runtime import LibraryBusy, WorkspaceDatabase, runtime
from app.services import library
from app.services.jobs import job_manager
from test_catalog import client, configure, image_file, scan


def test_busy_switch_keeps_previous_database_and_settings(client, tmp_path):
    configure(client, tmp_path)
    db = runtime.db
    config = config_manager.path.read_bytes()
    target = tmp_path / "other"
    other = WorkspaceDatabase(target)
    try:
        with pytest.raises(LibraryBusy):
            WorkspaceDatabase(target)
        result = client.patch("/api/system/settings", json={"workspace_dir": str(target)})
        assert result.status_code == 409 and "打开" in result.json()["detail"]
        assert runtime.db is db and db.fetchone("SELECT 1")
        assert config_manager.path.read_bytes() == config
    finally:
        other.close()
    client.patch("/api/system/settings", json={"workspace_dir": str(target)}).raise_for_status()
    assert runtime.db.library_dir == target
    WorkspaceDatabase(db.library_dir).close()


def test_desktop_reports_busy_across_processes(client, tmp_path):
    configure(client, tmp_path)
    assert runtime.db
    root = Path(__file__).resolve().parents[2]
    env = dict(os.environ, NAS_CATALOG_CONFIG=str(config_manager.path), NAS_CATALOG_PORT="0")
    result = subprocess.run([sys.executable, "-B", "scripts/desktop_backend.py", "--desktop-token-stdin"],
                            input="test-token\n", text=True, capture_output=True, cwd=root, env=env, timeout=20)
    assert result.returncode == 1
    event = json.loads(result.stdout)
    assert event["ready"] is False and "打开" in event["error"]


@pytest.mark.parametrize("failure", ["settings", "scope"])
def test_switch_failure_closes_candidate_only(client, tmp_path, monkeypatch, failure):
    configure(client, tmp_path)
    original = runtime.db
    config = config_manager.path.read_bytes()
    target = tmp_path / "other"
    if failure == "scope":
        other = WorkspaceDatabase(target)
        other.execute("INSERT INTO nas_state VALUES ('source_scope','invalid')")
        other.close()
    else:
        def fail_write(settings):
            raise OSError("full")
        monkeypatch.setattr(config_manager, "_write", fail_write)
    response = client.patch("/api/system/settings", json={"workspace_dir": str(target)})
    assert response.status_code == 400
    assert runtime.db is original and original.fetchone("SELECT 1")
    assert config_manager.path.read_bytes() == config
    WorkspaceDatabase(target).close()


def test_failed_migration_releases_ownership_and_connection(tmp_path, monkeypatch):
    target = tmp_path / "broken"
    def fail(db):
        raise ValueError("migration")
    with monkeypatch.context() as mp:
        mp.setattr(WorkspaceDatabase, "_ensure_migrations", fail)
        with pytest.raises(ValueError, match="migration") as error:
            WorkspaceDatabase(target)
    # Keep the traceback alive so this checks explicit cleanup rather than GC.
    assert error.value
    (target / "library.db").rename(target / "old.db")
    WorkspaceDatabase(target).close()


@pytest.mark.parametrize("kind", ["import", "analyze", "retry_issues"])
def test_review_allowed_only_during_additive_jobs(client, tmp_path, kind, monkeypatch):
    configure(client, tmp_path)
    db = runtime.db
    db.execute("INSERT INTO photos(id,file_name,created_at) VALUES('p','photo','')")
    db.insert_faces("p", [dict(id="f", x=0, y=0, w=.5, h=.5)])
    job, _ = job_manager.create(kind)
    try:
        endpoint = "/api/people/faces/f/assign"
        data = {"person_name":"Alice", "retrain":False, "expected_source":"unassigned"}
        result = client.post(endpoint, json=data)
        if kind == "retry_issues":
            assert result.status_code == 409
            assert not db.pending_ops_count()
        else:
            assert result.is_success
            assert db.fetchone("SELECT assignment_source FROM faces")["assignment_source"] == "manual"
            assert client.post(endpoint, json=data).status_code == 409
            assert client.post("/api/people/retrain").status_code == 409
            assert client.delete("/api/people/example").status_code == 409
        assert client.post("/api/system/sync/run").status_code == 409
        assert client.patch("/api/system/settings", json={}).status_code == 409
        monkeypatch.setenv("NAS_CATALOG_READONLY", "1")
        assert client.post(endpoint, json=data).status_code == 403
        assert client.post("/api/people/faces/f/undo", json={}).status_code == 403
    finally:
        job.status = "done"
        job_manager.clear_finished()


@pytest.mark.parametrize("scanned", [False, True])
def test_late_worker_preserves_manual_face_feedback_and_cache(client, tmp_path, monkeypatch, scanned):
    root = configure(client, tmp_path)
    image_file(root / "frame.jpg")
    scan(client, root)
    db = runtime.db
    pid = db.fetchone("SELECT id FROM photos")["id"]
    future = Future()
    future.set_result(photos._decode_pending(pid))
    rel = "cache/faces/known.webp"
    crop = db.library_dir / rel
    crop.write_bytes(b"original crop")
    box = dict(id="known", x=.1, y=.1, w=.2, h=.2, crop_rel_path=rel)
    db.insert_faces(pid, [box], scanned=scanned)
    client.post("/api/people/faces/known/assign", json={"person_name":"Alice","retrain":False}).raise_for_status()
    feedback = db.fetchall("SELECT * FROM face_feedback")

    def detect(img, photo_id, folder, settings):
        library.save_webp(img, folder / rel)
        library.save_webp(img, folder / "cache/faces/orphan.webp")
        return [box, dict(box, id="orphan", crop_rel_path="cache/faces/orphan.webp")]

    monkeypatch.setattr(runtime, "_face_engine", SimpleNamespace(detect_and_analyze=detect))
    assert photos._analyze_nas_photo(pid, future) == 0
    assert db.fetchall("SELECT * FROM face_feedback") == feedback
    assert db.fetchall("SELECT assignment_source FROM faces") == [{"assignment_source":"manual"}]
    assert crop.read_bytes() == b"original crop"
    assert not (crop.parent / "orphan.webp").exists()


@pytest.mark.parametrize("kind", ["import", "analyze"])
def test_structural_people_mutations_blocked_and_learning_deferred_during_additive_jobs(client, tmp_path, kind, monkeypatch):
    from app.routers import people
    from app.services.face_learning import face_learner_scheduler

    configure(client, tmp_path)
    db = runtime.db
    db.execute("INSERT INTO photos(id,file_name,created_at) VALUES('p','photo','')")
    p1 = db.get_or_create_person("Alice")
    p2 = db.get_or_create_person("Bob")
    db.insert_faces("p", [dict(id="f1", x=0, y=0, w=.5, h=.5)])

    learn_calls = []
    monkeypatch.setattr(face_learner_scheduler, "run_exclusive", lambda *a, **kw: learn_calls.append("sync") or {})
    monkeypatch.setattr(face_learner_scheduler, "schedule", lambda *a, **kw: learn_calls.append("async") or {})

    job, _ = job_manager.create(kind)
    try:
        # Structural mutations MUST be blocked with 409 during import/analyze!
        assert client.post(f"/api/people/{p1['id']}/merge", json={"source_person_id": p2["id"]}).status_code == 409
        assert client.delete(f"/api/people/{p1['id']}").status_code == 409
        assert client.post("/api/people/clusters/merge", json={"target_cluster_id": 1, "source_cluster_id": 2}).status_code == 409
        assert client.post("/api/people/clusters/dismiss", json={"cluster_ids": [1]}).status_code == 409
        assert client.post("/api/people/retrain").status_code == 409

        # Non-structural review edits MUST succeed and defer learning cleanly!
        patch_res = client.patch(f"/api/people/{p1['id']}", json={"role_tag": "教师"})
        assert patch_res.status_code == 200
        assign_res = client.post("/api/people/faces/f1/assign", json={"person_id": p1["id"], "retrain": True})
        assert assign_res.status_code == 200
        assert assign_res.json()["learning"] == {"deferred": True}
        assert not learn_calls
        undo_token = assign_res.json()["undo_token"]
        undo_res = client.post("/api/people/faces/f1/undo", json={"undo_token": undo_token})
        assert undo_res.status_code == 200
        assert undo_res.json()["learning"] == {"deferred": True}
        assert people.consume_deferred_learning(db.library_dir) is True
        assert people.consume_deferred_learning(db.library_dir) is False
    finally:
        job.status = "done"
        job_manager.clear_finished()


@pytest.mark.parametrize("kind", ["export", "audit_issues"])
def test_settings_and_sync_maintenance_blocked_during_export_and_audit(client, tmp_path, kind):
    configure(client, tmp_path)
    job, _ = job_manager.create(kind)
    try:
        assert client.patch("/api/system/settings", json={}).status_code == 409
        assert client.post("/api/system/sync/rollback", json={"revision": 1}).status_code == 409
        assert client.post("/api/system/sync/cleanup", json={"plan_id": "p"}).status_code == 409
        assert client.post("/api/system/sync/purge-embeddings").status_code == 409
        assert client.post("/api/system/sync/conflicts/resolve-all", json={"choice": "keep_local"}).status_code == 409
        assert client.post("/api/system/sync/conflicts/c1/resolve", json={"choice": "keep_local"}).status_code == 409
    finally:
        job.status = "done"
        job_manager.clear_finished()


def test_similar_blocked_with_409_during_active_sync(client, tmp_path):
    from app.services.sync import engine as sync_engine

    configure(client, tmp_path)
    with sync_engine._sync_lock:
        sync_engine._sync_progress.update(active=True, phase="media")
    try:
        r = client.post("/api/photos/similar", files={"file": ("a.jpg", b"123", "image/jpeg")})
        assert r.status_code == 409
    finally:
        with sync_engine._sync_lock:
            sync_engine._sync_progress.update(active=False, phase="")


def test_open_folder_security_allowlist(client, tmp_path, monkeypatch):
    from app.services import exporter

    root = configure(client, tmp_path)
    root.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside"
    outside.mkdir(parents=True, exist_ok=True)
    opened: list[str] = []
    if hasattr(os, "startfile"):
        monkeypatch.setattr(os, "startfile", opened.append)

    # Reject relative paths and .. traversal (400)
    assert client.post("/api/system/open-folder", json={"path": "relative/dir"}).status_code == 400
    assert client.post("/api/system/open-folder", json={"path": str(root / ".." / "outside")}).status_code == 400

    # Reject UNC outside configured roots and arbitrary local paths (403)
    assert client.post("/api/system/open-folder", json={"path": r"\\evil-host\share\secret"}).status_code == 403
    assert client.post("/api/system/open-folder", json={"path": str(outside)}).status_code == 403
    assert not opened

    # Allow configured photo_root and registered export directory (200)
    r_root = client.post("/api/system/open-folder", json={"path": str(root)})
    assert r_root.status_code == 200
    export_dir = tmp_path / "exports" / "NasPhotoCatalog_导出_20261222"
    export_dir.mkdir(parents=True, exist_ok=True)
    assert client.post("/api/system/open-folder", json={"path": str(export_dir)}).status_code == 403
    exporter.register_export_dir(export_dir)
    assert client.post("/api/system/open-folder", json={"path": str(export_dir)}).status_code == 200
