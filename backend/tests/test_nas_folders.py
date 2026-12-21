"""Publisher and offline reader integration. Use only synthetic files below tmp_path."""
from pathlib import Path
import threading
import time

import numpy as np
import pytest

from app.routers import photos
from app.runtime import runtime
from app.services import library
from app.services.jobs import job_manager
from test_catalog import client, configure, image_file, job_result, scan

API = "/api/system/folders"


def action(client, verb, path="", **kwargs):
    return client.post(f"{API}/{verb}", json=dict(path=path, **kwargs))


def folders(client):
    return {f["path"]: f["count"] for f in client.get(API).raise_for_status().json()}


def test_scope_guards_and_setup(client, tmp_path, monkeypatch):
    root = configure(client, tmp_path)
    (root / "教研" / "地理").mkdir(parents=True)
    (root / "杂项" / "索引" / "缓存").mkdir(parents=True)
    (root / "校庆").mkdir()
    share = root / "杂项" / "索引"
    for bad in ("", ".", "..", "教研/../校庆", str(tmp_path), "杂项", "杂项/索引", "杂项/索引/缓存", "C:校庆", "教研."):
        resp = client.patch("/api/system/settings", json={"index_share": str(share), "nas_source_folders": [bad]})
        assert resp.status_code == 400, (bad, resp.text)
    res = client.patch(
        "/api/system/settings",
        json={"index_share": str(share), "nas_source_folders": [r"教研\地理", str(root / "校庆")]},
    )
    assert res.raise_for_status().json()["nas_source_folders"] == ["教研/地理", "校庆"]
    for bad in ("教研", "教研/地理", "教研/地理/A", "杂项", str(share), "校庆/../教研", "不存在"):
        assert action(client, "add", bad).status_code in (400, 409)
    assert client.patch("/api/system/settings", json={"index_share": str(root / "教研")}).status_code == 400
    assert client.patch("/api/system/settings", json={"nas_source_folders": []}).status_code == 409
    assert client.post("/api/photos/import", json={"folder_path": str(root / "杂项")}).status_code == 400
    assert action(client, "scan", "教研").status_code == 400
    configure(client, tmp_path, "reader")
    monkeypatch.setenv("NAS_CATALOG_READONLY", "1")
    for verb in ("add", "scan", "remove"):
        assert action(client, verb, "校庆").status_code == 403


def test_folders_two_phases_filter_publish_remove(client, tmp_path, monkeypatch):
    root = configure(client, tmp_path)
    first = image_file(root / "组_A%" / "班" / "1.jpg", 13)
    second = image_file(root / "组_A%2" / "2.jpg", 20)
    image_file(root / "杂项" / "忽略.jpg", 22)
    originals = [p.read_bytes() for p in (first, second)]
    indexed = []

    def detect(self, img, pid, lib, settings):
        indexed.append(pid)
        crop = "cache/faces/" + pid[:16] + ".webp"
        library.save_webp(img, lib / crop)
        return [dict(id="f" + pid, x=0.1, y=0.1, w=0.2, h=0.2, sharpness=130, crop_rel_path=crop, embedding=np.ones(512, np.float32))]

    monkeypatch.setattr(type(runtime.face_engine), "detect_and_analyze", detect)
    job_result(client, action(client, "add", str(first.parents[1]), scan=True))
    action(client, "add", "组_A%2").raise_for_status()
    assert set(folders(client).values()) == {1, 0}
    result = job_result(client, action(client, "scan"))
    assert result["imported"] == 1 and result["skipped"] == 1 and result["pending_analysis"] == 0
    assert len(indexed) == 2
    assert folders(client) == {"组_A%": 1, "组_A%2": 1}
    assert scan(client, root)["skipped"] == 2
    db = runtime.db
    pids = [db.get_or_create_person(name)["id"] for name in ("李老师", "陈老师")]
    for i, pid in enumerate(indexed):
        db.execute("UPDATE faces SET person_id=?,assignment_source='manual' WHERE photo_id=?", (pids[0], pid))
        if not i:
            db.execute(
                "INSERT INTO faces(id,photo_id,x,y,w,h,person_id,assignment_source) VALUES('extra',?,.5,.2,.1,.2,?,'manual')",
                (pid, pids[1]),
            )

    def find(**params):
        return client.get("/api/photos", params=params).raise_for_status().json()

    assert find(person_ids=",".join(pids), q="李老师 + 陈老师", folder="组_A%")["total"] == 1
    assert find(person_ids=",".join(pids), folder="组_A%2")["total"] == 0
    assert find(q="组_A%/班")["total"] == 1
    assert find(person_ids=pids[0], limit=1, offset=2)["items"] == []
    assert find(limit=1, offset=1)["items"][0]["id"] != find(limit=1)["items"][0]["id"]
    assert client.post("/api/system/catalog/publish").raise_for_status().json()["photos"] == 2
    out = job_result(
        client,
        client.post("/api/photos/export", json=dict(output_dir=str(tmp_path / "out"), folder="组_A%2", person_ids=[pids[0]])),
    )
    assert [p.read_bytes() for p in Path(out["output_dir"]).rglob("*.jpg")] == [originals[1]]
    thumb = runtime.library_dir / db.fetchone("SELECT thumb_rel_path FROM photos WHERE id=?", (indexed[0],))["thumb_rel_path"]
    crop = runtime.library_dir / "cache/faces" / (indexed[0][:16] + ".webp")
    assert thumb.exists() and crop.exists()
    assert action(client, "remove", "组_A%").raise_for_status().json()["removed_photos"] == 1
    assert not thumb.exists() and not crop.exists()
    assert folders(client) == {"组_A%2": 1}
    assert db.fetchone("SELECT count(*) AS n FROM faces")["n"] == 1
    assert client.get("/api/system/info?load_engines=false").json()["library_stats"]["person_count"] == 1
    assert [p["name"] for p in client.get("/api/people").json()["persons"]] == ["李老师"]
    assert client.post("/api/system/catalog/publish").raise_for_status().json()["photos"] == 1
    configure(client, tmp_path, "reader")
    assert client.post("/api/system/catalog/sync").raise_for_status().json()["photos"] == 1
    assert folders(client) == {"组_A%2": 1}
    assert find(folder="组_A%2", q="李老师")["total"] == 1
    assert [p.read_bytes() for p in (first, second)] == originals


def test_scoped_empty_and_failed_rescan(client, tmp_path):
    root = configure(client, tmp_path)
    a = image_file(root / "a" / "one.jpg")
    b = image_file(root / "ab" / "two.jpg", 42)
    scan(client, root)
    old = runtime.db.fetchone("SELECT id FROM photos WHERE file_name='one.jpg'")["id"]
    a.unlink()
    bad = a.with_name("broken.jpg")
    bad.write_bytes(b"corrupt")
    assert scan(client, a.parent)["failed"] == 1
    assert client.get("/api/photos").json()["total"] == 2
    bad.unlink()
    scan(client, a.parent)
    assert client.get("/api/photos").json()["total"] == 1 and b.exists()
    for suffix in ("", "/preview", "/thumb"):
        assert client.get(f"/api/photos/{old}" + suffix).status_code == 404
    assert client.post(f"/api/photos/{old}/reveal").status_code == 404
    image_file(a)
    assert scan(client, a.parent)["skipped"] == 1
    image_file(a, 417)
    scan(client, a.parent)
    assert client.get("/api/photos").json()["total"] == 2
    assert client.post(f"/api/photos/{old}/reveal").status_code == 404


def test_cancel_keeps_unseen_and_manual_labels(client, tmp_path, monkeypatch):
    root = configure(client, tmp_path)
    old = image_file(root / "a" / "old.jpg")
    scan(client, root)
    old.unlink()
    image_file(root / "a" / "first.jpg", 1)
    image_file(root / "a" / "second.jpg", 2)
    entered, release = threading.Event(), threading.Event()
    original = photos._index_nas_pair_fast

    def blocked(*args):
        result = original(*args)
        entered.set()
        assert release.wait(5)
        return result

    monkeypatch.setattr(photos, "_index_nas_pair_fast", blocked)
    monkeypatch.setattr(photos, "reveal_in_explorer", lambda path: None)
    job = action(client, "scan").raise_for_status().json()
    try:
        assert entered.wait(5)
        assert action(client, "add", "a").status_code == 409
        one = runtime.db.fetchone("SELECT id FROM photos WHERE file_name='first.jpg'")["id"]
        assert client.post(f"/api/photos/{one}/reveal").status_code == 200
        client.post("/api/system/jobs/" + job["id"] + "/cancel").raise_for_status()
    finally:
        release.set()
    for _ in range(100):
        if not job_manager.busy():
            break
        time.sleep(0.02)
    assert job_manager.get(job["id"]).status == "cancelled"
    assert client.get("/api/photos").json()["total"] == 2
    assert runtime.db.fetchone("SELECT scanned FROM photos WHERE id=?", (one,))["scanned"] == 0
    monkeypatch.setattr(photos, "_index_nas_pair_fast", original)
    assert scan(client, root)["archived"] == 1


def test_atomic_face_commit_and_midscan_replacement(client, tmp_path, monkeypatch):
    root = configure(client, tmp_path)
    target = image_file(root / "a" / "p.jpg")
    scan(client, root)
    db = runtime.db
    pid = db.fetchone("SELECT id FROM photos")["id"]
    face = dict(id="existing", x=0.2, y=0.3, w=0.1, h=0.1)
    db.insert_faces(pid, [face])
    with pytest.raises(KeyError):
        db.insert_faces(pid, [face, {}], scanned=True)
    assert db.fetchone("SELECT id FROM faces")["id"] == "existing"

    def changed(*args, **kwargs):
        image_file(target, 987)
        return []

    monkeypatch.setattr(runtime.face_engine, "detect_and_analyze", changed)
    res = job_result(client, client.post("/api/photos/analyze-pending"))
    assert res["failed"] == res["pending_analysis"] == 1
    assert db.fetchone("SELECT scanned FROM photos")["scanned"] == 0
    assert db.fetchone("SELECT id FROM faces")["id"] == "existing"


def test_reveal_raw_and_invalid_paths(client, tmp_path, monkeypatch):
    root = configure(client, tmp_path)
    from app.services.catalog import signature

    raw = image_file(root / "目录, 1" / "图 1.CR3")
    db = runtime.db
    db.upsert_photo(
        dict(
            id="file",
            file_name=raw.name,
            raw_rel_path=raw.relative_to(root).as_posix(),
            source_signature=signature(None, raw),
            created_at="t",
        )
    )
    calls = []
    monkeypatch.setattr(photos, "reveal_in_explorer", calls.append)
    url = "/api/photos/file/reveal"
    assert client.post(url).status_code == 200 and calls == [raw]
    for path in ("../图.CR3", r"\\other\photos\x.CR3", "C:abc.CR3", r"dir\..\a.CR3", "con.CR3"):
        db.update_photo_fields("file", dict(raw_rel_path=path))
        assert client.post(url).status_code == 403
    db.update_photo_fields("file", dict(raw_rel_path="offline.CR3"))
    assert client.post(url).status_code == 404 and calls == [raw]


def test_fast_decode_rotation_small_and_raw_fallback(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    import piexif
    from PIL import Image

    small = tmp_path / "small.jpg"
    Image.new("RGB", (1, 1)).save(small)
    assert library.decode_fast_thumb_bgr(small)[1:] == (1, 1)
    photo = tmp_path / "vertical.jpg"
    Image.new("RGB", (1200, 800)).save(photo, exif=piexif.dump({"0th": {274: 6}}))
    thumb, w, h = library.decode_fast_thumb_bgr(photo)
    assert (w, h) == (800, 1200) and thumb.shape[:2] == (420, 280)
    Image.new("RGB", (100, 60)).save(photo, exif=b"Exif\0\0broken")
    assert library.decode_fast_thumb_bgr(photo)[1:] == (100, 60)
    raw = SimpleNamespace(
        sizes=SimpleNamespace(width=6000, height=4000, flip=6),
        extract_thumb=lambda: SimpleNamespace(format=library.rawpy.ThumbFormat.JPEG, data=b"bad"),
        postprocess=lambda **kwargs: np.zeros((3000, 2000, 3), np.uint8),
    )
    monkeypatch.setattr(library.rawpy, "imread", lambda p: nullcontext(raw))
    thumb, w, h = library.decode_fast_thumb_bgr(tmp_path / "bad.CR3")
    assert (w, h) == (4000, 6000) and thumb.shape[:2] == (420, 280)


def test_last_removal_syncs_empty_only_after_confirmation(client, tmp_path):
    root = configure(client, tmp_path)
    original = image_file(root / "a" / "one.jpg")
    action(client, "add", "a").raise_for_status()
    scan(client, root)
    publish = "/api/system/catalog/publish"
    client.post(publish).raise_for_status()
    configure(client, tmp_path, "reader")
    sync = "/api/system/catalog/sync"
    assert client.post(sync).raise_for_status().json()["photos"] == 1
    configure(client, tmp_path)
    action(client, "remove", "a").raise_for_status()
    assert client.post(publish).raise_for_status().json()["photos"] == 0
    assert client.post(publish).status_code == 409
    configure(client, tmp_path, "reader")
    assert client.post(sync).raise_for_status().json()["photos"] == 0
    assert not runtime.db.fetchall("SELECT * FROM catalog_media") and original.exists()


def test_native_picker_receives_root(client, tmp_path, monkeypatch):
    from app.services import folder_picker

    root = configure(client, tmp_path)
    monkeypatch.setattr(folder_picker, "_show_dialog", lambda title, initial: initial)
    res = client.post("/api/system/pick-folder", params={"initial": str(root)})
    assert res.raise_for_status().json()["path"] == str(root)


def test_same_bytes_rename_resume_and_cross_folder_match(client, tmp_path, monkeypatch):
    root = configure(client, tmp_path)
    a = image_file(root / "A" / "a.jpg", 76)
    b = image_file(root / "B" / "b.jpg", 76)
    assert a.read_bytes() == b.read_bytes()

    def detect(self, img, pid, lib, settings):
        return [dict(id="f" + pid, x=0.25, y=0.2, w=0.1, h=0.12, sharpness=100, embedding=np.ones(512, np.float32))]

    monkeypatch.setattr(type(runtime.face_engine), "detect_and_analyze", detect)
    action(client, "add", "A").raise_for_status()
    action(client, "add", "B").raise_for_status()
    first = job_result(client, action(client, "scan"))
    assert first["imported"] == first["analyzed"] == 2
    db = runtime.db
    assert len(client.get("/api/people/clusters").json()) == 1
    pid = db.fetchone("SELECT id FROM photos WHERE file_name='a.jpg'")["id"]
    client.post("/api/people/faces/f" + pid + "/assign", json={"person_name": "李老师"}).raise_for_status()
    assert client.get("/api/photos?q=李老师").json()["total"] == 2
    a.rename(a.with_name("改名.jpg"))
    b.rename(b.with_name("同内容改名.jpg"))
    for folder in ("A", "B", ""):
        result = job_result(client, action(client, "scan", folder))
        assert result["analyzed"] == result["imported"] == result["archived"] == 0
    assert folders(client) == {"A": 1, "B": 1}
    assert db.fetchone("SELECT count(*) AS n FROM photos")["n"] == 2
    photo = client.get("/api/photos/" + pid).json()
    assert photo["file_name"] == "改名.jpg" and photo["person_names"] == ["李老师"]
    assert photo["faces"][0]["assignment_source"] == "manual"


def test_partial_replacement_does_not_leave_two_visible_versions(client, tmp_path):
    root = configure(client, tmp_path)
    file = image_file(root / "a" / "one.jpg")
    missing = image_file(root / "a" / "other.jpg", 7)
    scan(client, root)
    image_file(file, 999)
    missing.unlink()
    (root / "a" / "bad.jpg").write_bytes(b"")
    assert scan(client, root)["failed"] == 1
    assert [p["file_name"] for p in client.get("/api/photos").json()["items"]].count("one.jpg") == 1
    assert client.get("/api/photos").json()["total"] == 2


def test_pending_and_cluster_sync_to_reader(client, tmp_path):
    root = configure(client, tmp_path)
    image_file(root / "a" / "test.jpg")
    scan(client, root)
    db = runtime.db
    p = db.get_or_create_person("周老师")["id"]
    pid = db.fetchone("SELECT id FROM photos")["id"]
    face = dict(x=0.1, y=0.2, w=0.1, h=0.2, det_score=0.92, sharpness=95.0)
    db.insert_faces(
        pid,
        [
            dict(face, id="u", cluster_id=1),
            dict(face, id="s", suggested_person_id=p, assignment_source="suggested"),
        ],
    )
    assert client.get("/api/people/clusters").json()[0]["sample_faces"][0]["id"] == "u"
    assert client.get("/api/people/pending").json()[0]["face"]["id"] == "s"
    client.post("/api/system/catalog/publish").raise_for_status()
    configure(client, tmp_path, "reader")
    assert client.post("/api/system/catalog/sync").raise_for_status().json()["faces"] == 2
    assert client.get("/api/people/pending").json()[0]["suggested_person"]["name"] == "周老师"
