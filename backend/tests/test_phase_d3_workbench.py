import csv
import io

import numpy as np

from app.runtime import runtime
from app.routers import people
from app.services.face_engine import FaceEngine
from test_catalog import client, configure, image_file, job_result, scan
from test_phase_c_ux import album

CL = "/api/people/clusters"
ISS = "/api/system/issues"


def test_review(client, album, monkeypatch):
    db = runtime.db
    calls = []
    monkeypatch.setattr(people, "trigger_learning", lambda *args, **kwargs: calls.append(kwargs))
    for i, pid in enumerate(album[1:3]):
        db.insert_faces(pid, [dict(id=f"f{i}-{k}", cluster_id=k, x=.1, y=.1, w=.2, h=.2,
                                   crop_rel_path="a.jpg", embedding=np.ones(512, np.float32))
                              for k in range(1, 4 if i else 6)])
    stats = client.get("/api/people").json()["stats"]
    assert (stats["cluster_count"], stats["frequent_cluster_count"], stats["singleton_cluster_count"]) == (5, 3, 2)
    rows = client.get(CL + "?tier=frequent").json()
    assert len(rows) == 3 and rows[0]["photo_count"] == 2
    assert rows[0]["date_span"] == "2025-01-01 ~ 2025-01-02"
    assert len(client.get(CL + "?tier=singletons").json()) == 2
    assert len(client.get(CL).json()) == 5

    def pairs():
        return client.get(CL + "/merge-candidates").raise_for_status().json()["candidates"]

    def post(action, **params):
        return client.post(CL + "/" + action, json=params).raise_for_status().json()

    pair = pairs()[0]
    assert pair["similarity"] == 1
    post("reject-merge", rep_face_b=pair["cluster_a"]["rep_face_id"], rep_face_a=pair["cluster_b"]["rep_face_id"])
    db.execute("UPDATE faces SET cluster_id=cluster_id+10")
    assert len(pairs()) == 2
    assert post("merge", target_cluster_id=11, source_cluster_id=13)["total_faces"] == 4
    assert post("merge", target_cluster_id=11, source_cluster_id=12, person_name="陈老师")["assigned"] == 6
    assert post("dismiss", cluster_ids=[14, 15])["dismissed_faces"] == 2
    assert len(calls) == 2 and not client.get(CL).json()


def test_issue_cycle(client, tmp_path, monkeypatch):
    root = configure(client, tmp_path)
    root.mkdir(exist_ok=True)
    bad = root / "空.jpg"
    bad.touch()
    image_file(root / "good.jpg")
    scan(client, root)
    db = runtime.db
    issue = client.get(ISS).json()["items"][0]
    assert issue["category"] == "empty_file"
    iid = issue["id"]
    client.post(f"{ISS}/{iid}/status", json={"status": "ignored"}).raise_for_status()
    (root / "old.jpg").write_bytes(b"broken")
    audit = job_result(client, client.post(ISS + "/audit"))
    assert audit["probed"] == audit["broken_recorded"] == 2
    assert db.open_issues_count() == 1
    assert client.get(ISS + "?status=ignored").json()["items"][0]["id"] == iid
    image_file(bad, 456)
    monkeypatch.setattr(FaceEngine, "detect_and_analyze", lambda *args: [])
    result = job_result(client, client.post(ISS + "/retry", json={"issue_ids": [iid]}))
    assert result["resolved"] == 1
    assert db.fetchone("SELECT scanned FROM visible_photos WHERE file_name=?", (bad.name,))["scanned"]
    assert client.get(ISS + "?status=resolved").json()["items"][0]["id"] == iid
    data = client.get(ISS + "/export.csv").content
    assert data.startswith(bytes.fromhex("efbbbf"))
    rows = list(csv.DictReader(io.StringIO(data.decode("utf-8-sig"))))
    assert len(rows) == 2 and len(rows[0]) == 9 and {r["文件名"] for r in rows} == {bad.name, "old.jpg"}


def test_analysis_retry_and_reveal(client, tmp_path, monkeypatch):
    from app.services import folder_picker
    root = configure(client, tmp_path)
    photo = image_file(root / "abc.jpg")
    scan(client, root)

    def fail(*args):
        raise RuntimeError("model unavailable")

    monkeypatch.setattr(FaceEngine, "detect_and_analyze", fail)
    job_result(client, client.post("/api/photos/analyze-pending"))
    item = client.get(ISS).json()["items"][0]
    assert item["photo_id"] and item["category"] == "analysis_failed"
    scan(client, root)
    assert job_result(client, client.post(ISS + "/retry", json={}))["failed"] == 1
    assert client.get(ISS).json()["items"][0]["retry_count"] == 1
    seen = []
    monkeypatch.setattr(folder_picker, "reveal_in_explorer", seen.append)
    client.post(f"{ISS}/{item['id']}/reveal").raise_for_status()
    assert seen == [photo]
    monkeypatch.setattr(FaceEngine, "detect_and_analyze", lambda *args: [])
    assert job_result(client, client.post(ISS + "/retry", json={}))["resolved"] == 1
    assert runtime.db.open_issues_count() == 0
    unsafe = runtime.db.record_issue("../abc.jpg", "abc.jpg", "missing_source", "missing")
    assert client.post(f"{ISS}/{unsafe['id']}/reveal").status_code == 400
    assert seen == [photo]


def test_issue_readonly(client, tmp_path, monkeypatch):
    monkeypatch.setenv("NAS_CATALOG_READONLY", "1")
    configure(client, tmp_path, role="reader")
    for path in ("/audit", "/retry", "/item/status"):
        assert client.post(ISS + path, json={}).status_code == 403
