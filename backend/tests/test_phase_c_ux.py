from pathlib import Path

import numpy as np
import pytest

from app.config import config_manager
from app.models import ExportRequest
from app.runtime import runtime
from app.services import exporter
from app.services.face_learning import ActiveFaceLearner
from test_catalog import client, configure, image_file, scan


@pytest.fixture
def album(client, tmp_path):
    root = configure(client, tmp_path)
    jpg = image_file(root / "sub" / "a.jpg")
    jpg.with_suffix(".NEF").write_bytes(b"raw original")
    image_file(root / "b.jpg", 42)
    scan(client, root)
    db = runtime.db
    a, b = [r["id"] for r in db.fetchall("SELECT id FROM photos ORDER BY file_name")]
    db.execute("UPDATE photos SET captured_at=CASE WHEN id=? THEN '2025-01-01T23:59:59.500' ELSE '2025-01-02' END", (a,))
    x, y = [db.get_or_create_person(n)["id"] for n in ("Alice", "Bob")]

    def face(fid, pid):
        return dict(id=fid, x=.1, y=.1, w=.2, h=.2, crop_rel_path=fid+".jpg",
                    person_id=pid, assignment_source="manual", embedding=np.ones(512, np.float32))

    db.insert_faces(a, [face("one", x), face("two", y)])
    db.insert_faces(b, [face("three", x)])
    return jpg, a, b, x, y


def test_search(client, album):
    jpg, a, b, x, y = album

    def ids(**params):
        return [p["id"] for p in client.get("/api/photos", params=params).raise_for_status().json()["items"]]

    assert ids(sort="asc") == [a, b]
    assert ids(sort="desc") == [b, a]
    assert ids(only_raw=True) == ids(date_to="2025-01-01") == [a]
    assert ids(person_ids=f"{x},{y}", person_mode="all") == [a]
    assert ids(person_ids=f"{x},{y}", person_mode="any") == [a, b]
    similar = client.post("/api/photos/similar", files={"file": ("a.jpg", jpg.read_bytes(), "image/jpeg")})
    assert similar.raise_for_status().json()["items"][0]["rel_path"] == (
        client.get("/api/photos").json()["items"][0]["rel_path"]) == "sub/a.jpg"


@pytest.mark.parametrize("fmt,names", [("jpg", ["a.jpg"]), ("raw", ["a.NEF"]), ("both", ["a.NEF", "a.jpg"])])
def test_formats(album, tmp_path, monkeypatch, fmt, names):
    jpg, *_ = album
    monkeypatch.setattr(runtime.db, "get_faces_for_photos", lambda *a, **kw: pytest.fail("face query"))
    req = ExportRequest(output_dir=str(tmp_path), preserve_structure=True, file_format=fmt,
                        date_to="2025-01-01", only_raw=True)
    res = exporter.export_photos(runtime.db, req)
    assert res["exported"] == len(names)
    folder = Path(res["output_dir"]) / "sub"
    assert sorted(p.name for p in folder.iterdir()) == names
    for name in names:
        assert (folder / name).read_bytes() == (jpg.parent / name).read_bytes()


@pytest.mark.parametrize("fallback", [False, True])
def test_group_and_retry(album, tmp_path, monkeypatch, fallback):
    jpg, a, *_ = album
    reads = []
    copy = exporter.shutil.copyfile

    def count(src, dest, **kwargs):
        if Path(src).parent == jpg.parent:
            reads.append(Path(src))
        return copy(src, dest, **kwargs)

    def unsupported(*args):
        raise OSError("no hard links")

    monkeypatch.setattr(exporter.shutil, "copyfile", count)
    if fallback:
        monkeypatch.setattr(exporter.os, "link", unsupported)
    req = ExportRequest(output_dir=str(tmp_path), group_by_person=True, photo_ids=[a])
    res = exporter.export_photos(runtime.db, req)
    assert res["exported"] == 4 and res["exported_photos"] == 1
    assert reads == [jpg, jpg.with_suffix(".NEF")]
    for person in ("Alice", "Bob"):
        assert (Path(res["output_dir"]) / person / jpg.name).read_bytes() == jpg.read_bytes()
    jpg.unlink()
    assert exporter.export_photos(runtime.db, req)["failed_photo_ids"] == [a]


def test_cover(client, album):
    _, _, _, x, _ = album
    url = f"/api/people/{x}/cover"
    assert client.post(url, json={"face_id": "three"}).raise_for_status().json()["cover_locked"]
    ActiveFaceLearner(runtime.db, config_manager.settings).retrain_and_reclassify()
    row = runtime.db.fetchone("SELECT * FROM persons WHERE id=?", (x,))
    assert row["manual_cover_face_id"] == row["cover_face_id"] == "three"
    assert not client.post(url, json={"face_id": None}).raise_for_status().json()["cover_locked"]


@pytest.mark.parametrize("action", ["confirm", "reject", "background"])
def test_batch_atomic(client, album, action):
    _, _, _, x, y = album

    def submit(second):
        return client.post("/api/people/faces/batch-action", json={
            "action": action, "retrain": False, "async_retrain": False,
            "items": [{"face_id": fid, "person_id": y if action == "confirm" else x}
                      for fid in ("one", second)]})

    assert submit("missing").status_code == 404
    assert runtime.db.fetchone("SELECT person_id FROM faces WHERE id='one'")["person_id"] == x
    assert submit("three").raise_for_status().json()["processed"] == 2
    for row in runtime.db.fetchall("SELECT * FROM faces WHERE id IN ('one','three')"):
        assert row["person_id"] == (y if action == "confirm" else None)
        assert bool(row["is_background"]) == (action == "background")
