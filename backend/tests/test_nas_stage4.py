"""Two-phase import, resume, Explorer reveal, and 1,200-photo composite-index speed tests."""
from __future__ import annotations

import time
from pathlib import Path

import numpy as np

from app.routers import photos as photos_router
from app.runtime import runtime
from app.services import face_engine as fe
from test_catalog import client, configure, image_file, job_result, scan


def test_nas_two_phase_import_and_resume(client, tmp_path, monkeypatch):
    source = configure(client, tmp_path, "publisher")
    image_file(source / "校庆" / "p1.jpg", 101)
    image_file(source / "校庆" / "p2.jpg", 202)

    called_ids: list[str] = []

    def stub_detect(self, img_bgr, photo_id, library_dir, settings):
        called_ids.append(photo_id)
        return []

    monkeypatch.setattr(fe.FaceEngine, "detect_and_analyze", stub_detect)

    res1 = job_result(
        client,
        client.post(
            "/api/photos/import",
            json={"folder_path": str(source), "recursive": True, "import_mode": "index", "run_face_scan": False},
        ),
    )
    assert res1["imported"] == 2 and res1["analyzed"] == 0 and res1["pending_analysis"] == 2
    assert called_ids == []

    info = client.get("/api/system/info?load_engines=false").raise_for_status().json()
    assert info["library_stats"]["photo_count"] == 2
    assert info["library_stats"]["pending_analysis_count"] == 2

    listing = client.get("/api/photos").raise_for_status().json()
    assert listing["total"] == 2
    assert all(not item["scanned"] for item in listing["items"])
    assert client.get(f"/api/photos/{listing['items'][0]['id']}/thumb").status_code == 200

    res2 = job_result(client, client.post("/api/photos/analyze-pending"))
    assert res2["analyzed"] == 2 and res2["pending_analysis"] == 0
    assert len(called_ids) == 2

    info2 = client.get("/api/system/info?load_engines=false").raise_for_status().json()
    assert info2["library_stats"]["pending_analysis_count"] == 0

    configure(client, tmp_path, "reader")
    job_result(client, client.post("/api/photos/analyze-pending"))


def test_reveal_photo_in_folder_works_for_publisher_and_reader(client, tmp_path, monkeypatch):
    revealed: list[Path] = []
    monkeypatch.setattr(photos_router, "reveal_in_explorer", lambda p: revealed.append(p))

    source = configure(client, tmp_path, "publisher")
    target = image_file(source / "运动会" / "IMG_001.jpg", 303)
    scan(client, source)
    pid = client.get("/api/photos").raise_for_status().json()["items"][0]["id"]

    r1 = client.post(f"/api/photos/{pid}/reveal").raise_for_status().json()
    assert Path(r1["revealed"]) == target and revealed[-1] == target

    client.post("/api/system/catalog/publish").raise_for_status()
    configure(client, tmp_path, "reader")
    client.post("/api/system/catalog/sync").raise_for_status()
    r2 = client.post(f"/api/photos/{pid}/reveal").raise_for_status().json()
    assert Path(r2["revealed"]) == target and revealed[-1] == target

    target.unlink()
    assert client.post(f"/api/photos/{pid}/reveal").status_code == 404


def test_nas_person_filtering_uses_composite_index_and_stays_fast(client, tmp_path):
    configure(client, tmp_path, "publisher")
    db = runtime.db

    persons = [db.get_or_create_person(f"成员{i:02d}") for i in range(20)]
    vec = np.ones(512, dtype=np.float32)
    vec /= np.linalg.norm(vec)
    with db._lock, db._conn as conn:
        for i in range(1200):
            pid = f"nas-{i:04d}"
            conn.execute(
                """INSERT INTO photos(id, file_name, jpg_rel_path, source_signature, batch_name,
                   captured_at, width, height, scanned, created_at)
                   VALUES(?,?,?,?,?,?,?,?,1,'2026-12-17T00:00:00')""",
                (
                    pid,
                    f"IMG_{i:04d}.JPG",
                    f"活动/{i // 100}/IMG_{i:04d}.JPG",
                    f"sig-{i}",
                    f"活动{i // 100}",
                    f"2026-12-17T10:{i // 60:02d}:{i % 60:02d}",
                    6000,
                    4000,
                ),
            )
            p_main = persons[i % 20]["id"]
            p_co = persons[(i + 7) % 20]["id"]
            for j, who in enumerate((p_main, p_co)):
                conn.execute(
                    """INSERT INTO faces(id, photo_id, x, y, w, h, embedding, embedding_dim,
                       det_score, sharpness, salience_score, is_background, person_id, assignment_source, confidence)
                       VALUES(?,?,?,?,?,?,?,512,0.95,120.0,0.85,0,?,'manual',0.99)""",
                    (f"f-{i}-{j}", pid, 0.2 + j * 0.3, 0.2, 0.1, 0.15, vec.tobytes(), who),
                )

    plan = db.fetchall(
        """EXPLAIN QUERY PLAN
           SELECT p.id FROM photos p
           WHERE p.archived=0 AND p.id IN (SELECT f.photo_id FROM faces f WHERE f.person_id=? AND f.is_background=0)
           ORDER BY p.captured_at ASC, p.file_name ASC, p.id LIMIT 120 OFFSET 0""",
        (persons[0]["id"],),
    )
    plan_text = " ".join(str(row.get("detail", "")) for row in plan)
    assert "idx_faces_person_bg_photo" in plan_text, plan_text

    t0 = time.perf_counter()
    res = client.get(f"/api/photos?person_ids={persons[0]['id']}&limit=120").raise_for_status().json()
    dt_photos = (time.perf_counter() - t0) * 1000
    assert res["total"] == 120 and len(res["items"]) == 120
    assert dt_photos < 500, f"Person photo lookup too slow: {dt_photos:.1f}ms"

    t1 = time.perf_counter()
    ppl = client.get("/api/people").raise_for_status().json()
    dt_people = (time.perf_counter() - t1) * 1000
    assert len(ppl["persons"]) == 20 and ppl["persons"][0]["photo_count"] == 120
    assert dt_people < 500, f"People list too slow: {dt_people:.1f}ms"

    t2 = time.perf_counter()
    pfaces = client.get(f"/api/people/{persons[0]['id']}/faces").raise_for_status().json()
    dt_faces = (time.perf_counter() - t2) * 1000
    assert len(pfaces) == 120
    assert "embedding" not in pfaces[0]
    assert dt_faces < 500, f"Person faces too slow: {dt_faces:.1f}ms"
