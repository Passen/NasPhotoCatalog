import hashlib
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np

from app.database import Database
from app.routers import photos
from app.runtime import runtime
from app.services import catalog, visual_search
from test_catalog import API, client, configure, image_file, scan


def test_migrate_existing(client, tmp_path):
    source = configure(client, tmp_path)
    image_file(source / "a.jpg")
    scan(client, source)
    db = runtime.db
    with sqlite3.connect(db.db_path) as conn:
        conn.executescript("""
            DROP TABLE photo_visual_sigs;
            CREATE TABLE photo_visual_sigs(photo_id TEXT PRIMARY KEY REFERENCES photos(id) ON DELETE CASCADE,
                thumb_sig TEXT, phash BLOB, dhash BLOB, vec BLOB);
            INSERT INTO photo_visual_sigs SELECT id,'saved',x'00',x'00',x'00' FROM photos;
        """)
    upgraded = Database(db.library_dir)
    try:
        assert upgraded.fetchone("SELECT thumb_sig FROM photo_visual_sigs")["thumb_sig"] == "saved"
        assert not upgraded.fetchall("PRAGMA foreign_key_list(photo_visual_sigs)")
    finally:
        upgraded.close()


def test_incremental(client, tmp_path, monkeypatch):
    source = configure(client, tmp_path)
    for i in range(7):
        image_file(source / f"{i}.jpg", i)
    scan(client, source)
    db = runtime.db
    rows = db.fetchall("SELECT id,thumb_rel_path FROM photos")
    person = db.get_or_create_person("Alice")
    db.insert_faces(rows[0]["id"], [dict(id="f", x=.2, y=.2, w=.3, h=.4,
        person_id=person["id"], assignment_source="manual", embedding=np.ones(512, np.float32))])
    assert client.get(API + "preview").status_code == 200
    with monkeypatch.context() as patch:
        patch.setattr(catalog, "_prepare", lambda *args: 1 / 0)
        assert client.post(API + "publish").json()["new_media_count"] == 7
    configure(client, tmp_path, "reader")
    assert client.post(API + "sync").json()["downloaded_media_count"] == 7
    db = runtime.db
    assert all(hashlib.sha256(r["data"]).hexdigest() == r["sha256"]
               for r in db.fetchall("SELECT * FROM catalog_media"))
    visual_search._candidates(db, True, "", "")
    query = "SELECT * FROM photo_visual_sigs ORDER BY photo_id"
    before = db.fetchall(query)
    assert len(before) == 7
    configure(client, tmp_path)
    runtime.db.execute("UPDATE persons SET name='Bob'")
    assert client.post(API + "publish").status_code == 200
    configure(client, tmp_path, "reader")
    assert client.post(API + "sync").json()["downloaded_media_count"] == 0
    assert runtime.db.fetchall(query) == before
    configure(client, tmp_path)
    (runtime.library_dir / rows[1]["thumb_rel_path"]).write_bytes(
        (runtime.library_dir / rows[0]["thumb_rel_path"]).read_bytes())
    runtime.db.delete_photo(rows[2]["id"])
    assert client.post(API + "publish").status_code == 200
    configure(client, tmp_path, "reader")
    assert client.post(API + "sync").json()["downloaded_media_count"] == 1
    assert runtime.db.fetchall(query) == [r for r in before if r["photo_id"] not in
                                         {rows[1]["id"], rows[2]["id"]}]


def test_fast_sync(client, tmp_path, monkeypatch):
    source = configure(client, tmp_path)
    image_file(source / "a.jpg")
    scan(client, source)
    client.post(API + "publish")
    configure(client, tmp_path, "reader")
    assert client.post(API + "sync").status_code == 200
    path = source / "_NasPhotoCatalog" / catalog.CATALOG
    with monkeypatch.context() as patch:
        original = Path.open

        def guarded(self, *args, **kwargs):
            assert self != path
            return original(self, *args, **kwargs)

        patch.setattr(Path, "open", guarded)
        patch.setattr(catalog, "_fingerprint", lambda *args: 1 / 0)
        conn = runtime.db._read_conn()
        conn.set_authorizer(lambda op, t, col, *_: sqlite3.SQLITE_DENY
                            if t == "catalog_media" and col == "data" else sqlite3.SQLITE_OK)
        try:
            assert catalog._sync_v2(runtime.db, path.parent)["unchanged"]
        finally:
            conn.set_authorizer(None)
    path.write_bytes(b"broken")
    assert client.post(API + "sync").status_code == 409


def test_preview_and_analysis(client, tmp_path, monkeypatch):
    source = configure(client, tmp_path)
    source.mkdir(exist_ok=True)
    path = source / "big.jpg"
    path.write_bytes(cv2.imencode(".jpg", np.zeros((1800, 3600, 3), np.uint8))[1].tobytes())
    reads = []
    original = Path.read_bytes

    def read(self):
        if self == path:
            reads.append(self)
        return original(self)

    monkeypatch.setattr(Path, "read_bytes", read)
    monkeypatch.setattr(photos, "sha256_file", lambda *_: 1 / 0)
    scan(client, source)
    assert reads == [path]
    pid = runtime.db.fetchone("SELECT id FROM photos")["id"]
    shapes = []
    monkeypatch.setattr(runtime, "_face_engine", SimpleNamespace(
        detect_and_analyze=lambda frame, *_: shapes.append(frame.shape) or []))
    assert photos._analyze_nas_photo(pid) == 0
    assert shapes == [(800, 1600, 3)]
    url = f"/api/photos/{pid}/preview"
    first = client.get(url)
    assert first.status_code == 200
    monkeypatch.setattr(cv2, "imencode", lambda *_: 1 / 0)
    assert client.get(url).content == first.content
    path.unlink()
    assert client.get(url).status_code == 404


def test_etags(client, tmp_path):
    source = configure(client, tmp_path)
    image_file(source / "a.jpg")
    scan(client, source)
    db = runtime.db
    row = db.fetchone("SELECT id,thumb_rel_path FROM photos")
    pid = row["id"]
    crop = "cache/faces/f.webp"
    thumb = db.library_dir / row["thumb_rel_path"]
    (db.library_dir / crop).write_bytes(thumb.read_bytes())
    db.insert_faces(pid, [dict(id="f", x=.2, y=.2, w=.3, h=.4, crop_rel_path=crop,
                               embedding=np.ones(512, np.float32))])
    for role in ("publisher", "reader"):
        if role == "reader":
            assert client.post(API + "publish").status_code == 200
            configure(client, tmp_path, role)
            assert client.post(API + "sync").status_code == 200
        for url, key, path in [(f"/api/photos/{pid}/thumb", "thumb-" + pid, thumb),
                               ("/api/people/faces/f/crop", "face-f", db.library_dir / crop)]:
            headers = {"If-None-Match": client.get(url).headers["etag"]}
            assert client.get(url, headers=headers).status_code == 304
            if role == "publisher":
                path.write_bytes(cv2.imencode(".webp", np.zeros((32, 32, 3), np.uint8))[1].tobytes())
            else:
                runtime.db.execute("UPDATE catalog_media SET data=? WHERE key=?", (b"changed", key))
            assert client.get(url, headers=headers).status_code == 200


def test_parallel_cancel(client, tmp_path, monkeypatch):
    source = configure(client, tmp_path)
    for i in range(8):
        image_file(source / f"{i}.jpg", i)
    scan(client, source)
    assert client.post(API + "publish").status_code == 200
    folder = source / "_NasPhotoCatalog"
    before = {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()}
    for path in (runtime.library_dir / "cache/thumbs").glob("*.webp"):
        path.write_bytes(cv2.imencode(".webp", np.zeros((40, 40, 3), np.uint8))[1].tobytes())
    original = catalog._replace

    def cancel(path, payload):
        original(path, payload)
        if isinstance(payload, bytes):
            assert catalog.get_transfer_progress()["total"] == 8
            assert catalog.cancel_transfer()

    monkeypatch.setattr(catalog, "_replace", cancel)
    assert client.post(API + "publish").status_code == 409
    assert client.get(API + "progress").json()["cancelled"]
    assert not client.post(API + "cancel").json()["cancelled"]
    assert before == {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def test_prefetch_consumer(client, tmp_path, monkeypatch):
    source = configure(client, tmp_path)
    for i in range(6):
        image_file(source / f"{i}.jpg", i)
    scan(client, source)
    ids = [row["id"] for row in runtime.db.fetchall("SELECT id FROM photos ORDER BY id")]
    workers = set()
    calls = []
    original = photos.decode_reduced_bgr

    def decode(*args, **kwargs):
        workers.add(threading.get_ident())
        return original(*args, **kwargs)

    def detect(frame, pid, *_):
        calls.append((pid, threading.get_ident()))
        return []

    monkeypatch.setattr(photos, "decode_reduced_bgr", decode)
    monkeypatch.setattr(runtime, "_face_engine", SimpleNamespace(detect_and_analyze=detect))
    assert [task() for task in photos._run_analyze_batch(ids, threading.Event())] == [0] * 6
    assert calls == [(pid, threading.get_ident()) for pid in ids]
    assert 0 < len(workers) <= 2 and threading.get_ident() not in workers


def test_bg_crops_omitted_and_pending_resume_metadata(client, tmp_path, monkeypatch):
    source = configure(client, tmp_path)
    image_file(source / "a.jpg")
    scan(client, source)
    db = runtime.db
    row = db.fetchone("SELECT id, thumb_rel_path FROM photos")
    pid = row["id"]
    thumb_bytes = (db.library_dir / row["thumb_rel_path"]).read_bytes()
    (db.library_dir / "cache/faces/fg.webp").write_bytes(thumb_bytes)
    (db.library_dir / "cache/faces/bg.webp").write_bytes(thumb_bytes)
    db.insert_faces(pid, [
        dict(id="fg", x=.2, y=.2, w=.2, h=.2, is_background=False, crop_rel_path="cache/faces/fg.webp",
             embedding=np.ones(512, np.float32)),
        dict(id="bg", x=.6, y=.6, w=.1, h=.1, is_background=True, crop_rel_path="cache/faces/bg.webp",
             embedding=np.ones(512, np.float32)),
    ])
    pub = client.post(API + "publish").raise_for_status().json()
    # Only thumb + fg face crop published; bg crop omitted (~50% media reduction) yet kept locally on Publisher
    assert pub["media_count"] == 2
    assert (db.library_dir / "cache/faces/bg.webp").is_file()
    assert db.fetchone("SELECT crop_rel_path FROM faces WHERE id='bg'")["crop_rel_path"] == "cache/faces/bg.webp"
    assert not (source / "_NasPhotoCatalog/media/face-bg.webp").exists()

    configure(client, tmp_path, "reader")
    # Simulate interrupted sync leaving verified metadata in catalog_pending
    real_webp = catalog._webp
    seen = []

    def fail_second(path):
        seen.append(path.name)
        if len(seen) == 2:
            raise OSError("disconnect")
        return real_webp(path)

    monkeypatch.setattr(catalog, "_webp", fail_second)
    assert client.post(API + "sync").status_code == 409
    monkeypatch.setattr(catalog, "_webp", real_webp)
    pend = runtime.db.fetchone("SELECT key, byte_size, sha256 FROM catalog_pending")
    assert pend and pend["byte_size"] > 0 and len(pend["sha256"]) == 64

    # Resuming must NOT read catalog_pending.data BLOBs into Python RAM!
    conn = runtime.db._read_conn()
    conn.set_authorizer(
        lambda op, t, col, *_: sqlite3.SQLITE_DENY if t == "catalog_pending" and col == "data" else sqlite3.SQLITE_OK
    )
    try:
        res = catalog._sync_v2(runtime.db, source / "_NasPhotoCatalog")
    finally:
        conn.set_authorizer(None)
    assert res["resumed_media_count"] == 1 and res["downloaded_media_count"] == 1
    assert runtime.db.fetchone("SELECT crop_rel_path FROM faces WHERE id='bg'")["crop_rel_path"] == ""
