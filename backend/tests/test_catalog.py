"""NAS publisher & reader catalog tests using local synthetic stand-ins for SMB shares."""
from __future__ import annotations

import gzip
import hashlib
import json
import time
import zipfile
from pathlib import Path

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.config import AppSettings, config_manager
from app.database import now_iso
from app.main import app
from app.runtime import runtime
from app.services import catalog
from app.services.face_learning import ActiveFaceLearner, cluster_unknowns

API = "/api/system/catalog/"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config_manager, "path", tmp_path / "config.json")
    monkeypatch.setattr(
        config_manager,
        "_settings",
        AppSettings(library_dir=str(tmp_path / "studio"), catalog_role="publisher"),
    )
    with TestClient(app, base_url="http://127.0.0.1") as c:
        yield c
    if runtime._db:
        runtime._db.close()
        runtime._db = None


def job_result(client, response):
    assert response.status_code == 200, response.text
    for _ in range(400):
        job = client.get("/api/system/jobs/" + response.json()["id"]).json()
        if job["status"] in ("failed", "done", "cancelled"):
            assert job["status"] == "done", job
            return job["result"]
        time.sleep(0.05)
    pytest.fail("worker did not finish")


def image_file(path: Path, seed: int = 123) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = np.random.default_rng(seed).integers(30, 190, (180, 240, 3), dtype=np.uint8)
    path.write_bytes(cv2.imencode(".jpg", img)[1].tobytes())
    return path


def configure(client, tmp_path: Path, role: str = "publisher") -> Path:
    source = tmp_path / "nas-photos"
    response = client.patch(
        "/api/system/settings",
        json={
            "catalog_role": role,
            "library_dir": str(tmp_path / role),
            "photo_root": str(source),
            "index_share": str(source / "_NasPhotoCatalog"),
        },
    )
    assert response.status_code == 200, response.text
    return source


def scan(client, folder: Path):
    return job_result(
        client,
        client.post("/api/photos/import", json={"folder_path": str(folder), "run_face_scan": False}),
    )


def test_startup_skips_model_initialization(client, monkeypatch):
    monkeypatch.setattr(runtime, "_face_engine", None)
    info = client.get("/api/system/info", params={"load_engines": False})
    assert info.status_code == 200
    assert runtime._face_engine is None
    assert info.json()["settings"]["catalog_role"] == "publisher"
    assert info.json()["face_engine"]["deferred"]


def test_index_is_reference_only_and_rescan_follows_rename(client, tmp_path, monkeypatch):
    source = configure(client, tmp_path)
    photo = image_file(source / "2026" / "运动会" / "IMG.JPG")
    original = photo.read_bytes()
    assert scan(client, source)["imported"] == 1
    assert not list(runtime.library_dir.rglob("*.jpg"))
    assert photo.read_bytes() == original
    entry = client.get("/api/photos").json()["items"][0]
    assert "运动会" in entry["batch_name"]

    from app.routers import photos

    with monkeypatch.context() as m:
        m.setattr(photos, "sha256_file", lambda p: pytest.fail("unchanged file was rehashed"))
        assert scan(client, source)["skipped"] == 1

    target = source / "合影" / "moved.JPG"
    target.parent.mkdir()
    photo.rename(target)
    assert scan(client, source)["skipped"] == 1
    current = client.get("/api/photos").json()
    assert current["total"] == 1
    assert "合影" in current["items"][0]["batch_name"]
    assert client.get("/api/photos/" + entry["id"] + "/preview").status_code == 200
    assert client.post("/api/photos/import", json={"folder_path": str(tmp_path)}).status_code == 400
    assert client.post("/api/photos/import", json={"folder_path": str(source), "import_mode": "move"}).status_code == 422


def test_publish_read_only_person_search_offline_and_failed_sync(client, tmp_path):
    source = configure(client, tmp_path)
    photo = image_file(source / "大会" / "a.JPG")
    raw = photo.with_suffix(".NEF")
    raw.write_bytes(b"unmodified RAW companion")
    assert scan(client, source)["imported"] == 1
    db = runtime.db
    pid = db.fetchone("SELECT id FROM photos")["id"]
    person = db.get_or_create_person("张老师")
    db.insert_faces(
        pid,
        [
            dict(
                id="face",
                x=0.2,
                y=0.2,
                w=0.3,
                h=0.4,
                person_id=person["id"],
                assignment_source="manual",
                embedding=np.ones(512, np.float32),
            )
        ],
    )
    db.add_feedback("face", person["id"], "confirmed")
    result = client.post(API + "publish")
    assert result.status_code == 200, result.text
    assert result.json()["photos"] == 1
    assert db.fetchone("SELECT embedding_dim FROM faces")["embedding_dim"] == 512

    configure(client, tmp_path, "reader")
    assert client.get("/api/photos").json()["total"] == 0
    assert client.post(API + "sync").status_code == 200
    for query in ({"q": "张老师"}, {"person_ids": person["id"]}):
        assert client.get("/api/photos", params=query).json()["items"][0]["id"] == pid
    assert runtime.db.fetchone("SELECT embedding FROM faces")["embedding"] is None
    assert not runtime.db.fetchall("SELECT * FROM face_feedback")
    assert client.post("/api/people/retrain").status_code == 200
    assert client.post(API + "publish").status_code == 200

    exported = job_result(
        client,
        client.post("/api/photos/export", json={"output_dir": str(tmp_path / "out"), "person_ids": [person["id"]]}),
    )
    assert exported["exported"] == 2
    assert next((tmp_path / "out").rglob("*.jpg")).read_bytes() == photo.read_bytes()
    assert next((tmp_path / "out").rglob("*.NEF")).read_bytes() == raw.read_bytes()
    assert client.get("/api/photos/" + pid + "/preview").status_code == 200
    assert not list(runtime.library_dir.rglob("*.jpg"))

    snapshot = source / "_NasPhotoCatalog" / "catalog.jsonl.gz"
    snapshot.write_bytes(b"broken")
    assert client.post(API + "sync").status_code >= 400
    photo.unlink()
    raw.unlink()
    assert client.get("/api/photos?q=张老师").json()["total"] == 1
    assert client.get("/api/photos/" + pid + "/thumb").status_code == 200
    assert client.get("/api/photos/" + pid + "/preview").status_code == 404


def test_export_respects_name_search_and_rejects_wrong_snapshot(client, tmp_path):
    source = configure(client, tmp_path)
    image_file(source / "合影" / "a.jpg", 123)
    image_file(source / "合影" / "b.jpg", 234)
    scan(client, source)
    db = runtime.db
    pid = db.fetchone("SELECT id FROM photos WHERE file_name='a.jpg'")["id"]
    person = db.get_or_create_person("周老师")
    db.insert_faces(pid, [dict(id="f1", x=0.2, y=0.2, w=0.2, h=0.2, person_id=person["id"], assignment_source="manual")])
    client.post(API + "publish").raise_for_status()
    configure(client, tmp_path, "reader")
    client.post(API + "sync").raise_for_status()
    result = job_result(
        client,
        client.post("/api/photos/export", json={"output_dir": str(tmp_path / "results"), "q": "周老师 + 合影"}),
    )
    assert result["exported"] == 1

    other = tmp_path / "new-reader"
    client.patch("/api/system/settings", json={"library_dir": str(other)}).raise_for_status()
    next((source / "_NasPhotoCatalog" / "media").glob("thumb-*.webp")).unlink()
    assert client.post(API + "sync").status_code == 409
    assert not runtime.db.fetchall("SELECT id FROM photos")
    configure(client, tmp_path, "reader")
    assert client.get("/api/photos/" + pid + "/thumb").status_code == 200
    assert client.get("/api/photos?q=周老师").json()["total"] == 1


def test_replaced_file_does_not_inherit_person_or_leave_wrong_preview(client, tmp_path):
    source = configure(client, tmp_path)
    file = image_file(source / "大会" / "a.jpg")
    scan(client, source)
    old = client.get("/api/photos").json()["items"][0]["id"]
    image_file(file, 732)
    assert client.get("/api/photos/" + old + "/preview").status_code == 404
    assert scan(client, source)["imported"] == 1
    after = client.get("/api/photos").json()
    assert after["total"] == 1 and after["items"][0]["id"] != old


def test_recognition_keeps_clear_group_faces_and_avoids_false_promotions():
    from app.services.face_engine import foreground_face

    assert foreground_face(0.019, 0.055, 95, 0.91, 6, AppSettings())
    assert not foreground_face(0.019, 0.25, 95, 0.91, 6, AppSettings())
    assert not foreground_face(0.019, 0.055, 8, 0.58, 6, AppSettings())


def test_classifier_does_not_double_count_and_routes_blurry_matches_to_review(client, tmp_path):
    configure(client, tmp_path)
    db = runtime.db
    db.upsert_photo(dict(id="p", file_name="a.jpg", created_at=now_iso()))
    a, b = [db.get_or_create_person(n)["id"] for n in ["A", "B"]]
    va, vb = np.eye(2, 512, dtype=np.float32)
    rows = [
        dict(
            id=name,
            x=0.1,
            y=0.2,
            w=0.2,
            h=0.2,
            embedding=v,
            sharpness=sharp,
            det_score=0.9,
            person_id=pid,
            assignment_source="manual" if pid else "unassigned",
        )
        for name, v, pid, sharp in [("a", va, a, 80), ("b", vb, b, 80), ("blur", va, None, 10), ("clear", vb, None, 85)]
    ]
    db.insert_faces("p", rows)
    db.add_feedback("a", a, "confirmed")
    db.add_feedback("b", b, "confirmed")
    res = ActiveFaceLearner(db, config_manager.settings).retrain_and_reclassify()
    assert res["classifier_active"] is False
    assert db.fetchone("SELECT suggested_person_id FROM faces WHERE id='blur'")["suggested_person_id"] == a
    # Same-photo conflict protection downgrades clear (same photo as manual 'b') to suggested!
    assert db.fetchone("SELECT suggested_person_id FROM faces WHERE id='clear'")["suggested_person_id"] == b


def test_cluster_labels_only_reviewed_ids(client, tmp_path):
    configure(client, tmp_path)
    db = runtime.db
    db.upsert_photo(dict(id="p", file_name="a.jpg", created_at=now_iso()))
    db.insert_faces("p", [dict(id=f"f{i}", x=0.1, y=0.1, w=0.1, h=0.1, cluster_id=1) for i in range(50)])
    seen = [f["id"] for f in client.get("/api/people/clusters").json()[0]["sample_faces"]]
    assert client.post("/api/people/clusters/1/name", json={"name": "Teacher", "reviewed_face_ids": ["stale"]}).status_code == 409
    result = client.post("/api/people/clusters/1/name", json={"name": "Teacher", "reviewed_face_ids": seen[:48]}).json()
    assert result["assigned"] == 48
    assert db.fetchone("SELECT count(*) n FROM face_feedback")["n"] == 48


def test_large_face_pool_matches_across_blocks_without_giant_distance_matrix():
    rng = np.random.default_rng(124)
    samples = np.tile(np.eye(4, 512, dtype=np.float32), (700, 1))
    samples += rng.normal(scale=0.006, size=samples.shape)
    samples /= np.linalg.norm(samples, axis=1, keepdims=True)
    labels = cluster_unknowns(samples, 0.42)
    assert len(set(labels)) == 4
    for i in range(4):
        assert len(set(labels[i::4])) == 1


def test_read_only_distribution_does_not_load_training_models_or_change_role(client, tmp_path, monkeypatch):
    configure(client, tmp_path, "reader")
    monkeypatch.setenv("NAS_CATALOG_READONLY", "1")
    monkeypatch.setattr(runtime, "_face_engine", None)
    info = client.get("/api/system/info").json()
    assert runtime._face_engine is None
    assert info["settings"]["catalog_role"] == "reader"
    assert client.patch("/api/system/settings", json={"catalog_role": "publisher"}).status_code == 403


def test_v2_estimate_reuse_and_transactional_sync(client, tmp_path):
    source = configure(client, tmp_path)
    share = source / "_NasPhotoCatalog"
    image_file(source / "a.jpg")
    scan(client, source)
    preview = lambda: client.get(API + "preview").raise_for_status().json()
    publish = lambda: client.post(API + "publish").raise_for_status().json()
    sync = lambda: client.post(API + "sync").raise_for_status().json()

    estimate = preview()
    assert not share.exists() and estimate["new_media_count"] == 1
    assert estimate["delta_upload_bytes"] == estimate["estimated_total_bytes"]
    info = publish()
    assert info["version"] == 2 and info["revision"] == 1
    thumb = next((share / "media").glob("thumb-*"))
    stamp = thumb.stat().st_mtime_ns
    assert info["total_bytes"] == sum(f.stat().st_size for f in share.rglob("*") if f.is_file())
    assert info["total_bytes"] == estimate["estimated_total_bytes"]

    configure(client, tmp_path, "reader")
    assert sync()["downloaded_media_count"] == 1
    runtime.db.execute("INSERT INTO photos_fts(photos_fts, rank) VALUES('integrity-check', 1)")
    assert client.get(API + "preview").status_code == 200
    saved = runtime.db.fetchone("SELECT * FROM catalog_media")

    configure(client, tmp_path)
    runtime.db.execute("UPDATE photos SET tags='新标签'")
    stats = preview()
    assert stats["reused_media_count"] == 1 and stats["new_media_count"] == 0
    assert stats["existing_revision"] == 1 and stats["existing_nas_bytes"] == info["total_bytes"]
    assert stats["delta_upload_bytes"] < stats["estimated_total_bytes"]
    assert publish()["revision"] == 2 and thumb.stat().st_mtime_ns == stamp

    configure(client, tmp_path, "reader")
    assert sync()["downloaded_media_count"] == 0
    assert runtime.db.fetchone("SELECT tags FROM photos")["tags"] == "新标签"

    configure(client, tmp_path)
    image_file(source / "b.jpg", 223)
    scan(client, source)
    publish()
    new = next(f for f in (share / "media").glob("thumb-*") if f != thumb)
    data = new.read_bytes()
    new.write_bytes(b"!" * len(data))

    configure(client, tmp_path, "reader")
    assert client.post(API + "sync").status_code == 409
    assert runtime.db.fetchall("SELECT * FROM catalog_media") == [saved]
    assert len(runtime.db.fetchall("SELECT id FROM photos")) == 1

    configure(client, tmp_path)
    publish()
    assert new.read_bytes() == data
    configure(client, tmp_path, "reader")
    assert sync()["downloaded_media_count"] == 1

    configure(client, tmp_path)
    runtime.db.execute("UPDATE photos SET archived=1 WHERE file_name='a.jpg'")
    assert preview()["removed_media_count"] == 1 and thumb.exists()
    publish()
    assert not thumb.exists() and new.exists() and not list(share.rglob("*.tmp"))
    configure(client, tmp_path, "reader")
    sync()
    assert len(runtime.db.fetchall("SELECT key FROM catalog_media")) == 1


def test_v1_reader_then_migrate(client, tmp_path):
    source = configure(client, tmp_path)
    image_file(source / "a.jpg")
    scan(client, source)
    share = source / "_NasPhotoCatalog"
    share.mkdir()
    archive = share / catalog.ARCHIVE
    row = runtime.db.fetchone("SELECT * FROM photos")
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("manifest.json", json.dumps(dict(version=1, photos=1, persons=0, faces=0)))
        z.writestr("photos.jsonl", json.dumps(row))
        z.writestr("faces.jsonl", "")
        z.writestr("persons.jsonl", "")
        z.write(runtime.library_dir / row["thumb_rel_path"], "media/thumb-" + row["id"] + ".webp")
    configure(client, tmp_path, "reader")
    assert client.post(API + "sync").raise_for_status().json()["version"] == 1
    configure(client, tmp_path)
    client.post(API + "publish").raise_for_status()
    assert not archive.exists()
    configure(client, tmp_path, "reader")
    assert client.post(API + "sync").raise_for_status().json()["downloaded_media_count"] == 0


def test_publish_rollback_and_reader_rejects_untrusted_catalog(client, tmp_path, monkeypatch):
    source = configure(client, tmp_path)
    share = source / "_NasPhotoCatalog"
    image_file(source / "event.jpg")
    scan(client, source)
    client.post(API + "publish").raise_for_status()

    def snapshot():
        return {f.relative_to(share): f.read_bytes() for f in share.rglob("*") if f.is_file()}

    prior = snapshot()
    configure(client, tmp_path, "reader")
    client.post(API + "sync").raise_for_status()
    old_media = runtime.db.fetchone("SELECT * FROM catalog_media")
    configure(client, tmp_path)
    db = runtime.db
    thumb = db.library_dir / db.fetchone("SELECT thumb_rel_path FROM photos")["thumb_rel_path"]
    thumb.write_bytes(cv2.imencode(".webp", np.full((100, 150, 3), 95, np.uint8))[1].tobytes())
    db.execute("UPDATE photos SET tags='新标签'")
    real = catalog._replace

    def interrupted(path, payload):
        if path.name == catalog.MANIFEST:
            raise OSError("simulated disconnect")
        real(path, payload)

    with monkeypatch.context() as m:
        m.setattr(catalog, "_replace", interrupted)
        assert client.post(API + "publish").status_code == 409
    assert snapshot() == prior
    assert client.post(API + "publish").raise_for_status().json()["new_media_count"] == 1

    configure(client, tmp_path, "reader")
    manifest = share / catalog.MANIFEST
    metadata = share / catalog.CATALOG
    header, blob = manifest.read_bytes(), metadata.read_bytes()
    metadata.write_bytes(blob + b"!")
    assert client.post(API + "sync").status_code == 409
    for patch in ({"jpg_rel_path": "../outside.jpg"}, {"recipe_json": "private"}):
        item = json.loads(gzip.decompress(blob))
        item["d"].update(patch)
        malformed = gzip.compress((json.dumps(item) + "\n").encode())
        metadata.write_bytes(malformed)
        manifest.write_text(
            json.dumps(
                dict(
                    json.loads(header),
                    catalog_bytes=len(malformed),
                    catalog_sha256=hashlib.sha256(malformed).hexdigest(),
                )
            ),
            encoding="utf8",
        )
        assert client.post(API + "sync").status_code == 409
        assert runtime.db.fetchone("SELECT * FROM catalog_media") == old_media
        assert runtime.db.fetchone("SELECT tags FROM photos")["tags"] != "新标签"
    manifest.write_bytes(header)
    metadata.write_bytes(blob)
    assert client.post(API + "sync").raise_for_status().json()["downloaded_media_count"] == 1
    assert runtime.db.fetchone("SELECT data FROM catalog_media")["data"] == thumb.read_bytes()


def test_publisher_index_cannot_exclude_entire_album_or_network_workdir(client, tmp_path, monkeypatch):
    source = configure(client, tmp_path)
    assert client.patch("/api/system/settings", json={"index_share": str(source)}).status_code == 400
    monkeypatch.setattr(Path, "mkdir", lambda *a, **k: (_ for _ in ()).throw(AssertionError("network workdir touched")))
    assert client.patch("/api/system/settings", json={"library_dir": r"\\example.invalid\shared"}).status_code == 400
