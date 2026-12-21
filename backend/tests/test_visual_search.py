from __future__ import annotations

import gzip
import io
import os
from pathlib import Path
import subprocess
import sys

import cv2
import numpy as np
import pytest
from PIL import Image

from app.runtime import runtime
from app.services import visual_search as vs
from test_catalog import client, configure, scan

URL = "/api/photos/similar"


def picture(seed):
    rng = np.random.default_rng(seed)
    img = np.full((640, 960, 3), rng.integers(60, 200, 3), np.uint8)
    for i in range(75):
        pt = tuple(rng.integers([0, 0], [960, 640]).tolist())
        color = tuple(rng.integers(0, 255, 3).tolist())
        cv2.circle(img, pt, int(rng.integers(5, 105)), color, -1)
    cv2.putText(img, f"Scene {seed}", (92, 320), cv2.FONT_HERSHEY_SIMPLEX, 3, (238, 238, 238), 5)
    return img


def jpg(image, quality=90):
    return cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, quality])[1].tobytes()


def query(client, payload, **kw):
    return client.post(URL, files={"file": ("ref.jpg", payload, "image/jpeg")}, **kw)


@pytest.fixture
def gallery(client, tmp_path):
    root = configure(client, tmp_path)
    for i in range(9):
        p = root / ("A/one" if i == 3 else "AB") / f"{i}.jpg"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(jpg(picture(i)))
    assert scan(client, root)["imported"] == 9
    return root


def test_rank_and_labels(client, gallery):
    src = cv2.imdecode(np.frombuffer((gallery / "A/one/3.jpg").read_bytes(), np.uint8), cv2.IMREAD_COLOR)
    hsv = cv2.cvtColor(src, cv2.COLOR_BGR2HSV)
    hsv[:, :, 1] = hsv[:, :, 1] * .55
    tuned = cv2.convertScaleAbs(cv2.cvtColor(hsv, cv2.COLOR_HSV2BGR), alpha=1.17, beta=25)
    buf = io.BytesIO()
    portrait = Image.fromarray(cv2.cvtColor(src, cv2.COLOR_BGR2RGB)).transpose(Image.Transpose.ROTATE_90)
    exif = Image.Exif()
    exif[274] = 6
    portrait.save(buf, "JPEG", exif=exif)
    cases = [
        jpg(cv2.resize(src, (258, 172)), 28), jpg(tuned), jpg(src[29:-22, 33:-48]),
        jpg(cv2.rotate(src, cv2.ROTATE_90_CLOCKWISE)), buf.getvalue(),
    ]
    for data in cases:
        result = query(client, data, params={"min_score": 0}).raise_for_status().json()
        assert result["total"] == result["indexed_count"] == 9
        first, second = result["items"][:2]
        assert first["file_name"] == "3.jpg"
        assert first["similarity"] >= .72 and first["similarity"] > second["similarity"] + .22
        assert first["match_label"] in ("疑似原图", "高度相似")
        assert set(first) == set(client.get("/api/photos").json()["items"][0]) | {"similarity", "match_label"}


def test_snapshot_reader_offline(client, gallery, tmp_path, monkeypatch):
    data = (gallery / "A/one/3.jpg").read_bytes()
    client.post("/api/system/catalog/publish").raise_for_status()
    with gzip.open(gallery / "_NasPhotoCatalog/catalog.jsonl.gz", "rb") as f:
        text = f.read()
    for key in (b"photo_visual_sigs", b"thumb_sig", b'"vec"', b'"phash"'):
        assert key not in text
    configure(client, tmp_path, "reader")
    client.post("/api/system/catalog/sync").raise_for_status()
    gallery.rename(tmp_path / "offline")
    db = runtime.db
    assert not db.fetchone("SELECT * FROM photo_visual_sigs")
    from app.services.jobs import job_manager
    monkeypatch.setattr(job_manager, "busy", lambda: True)
    for _ in range(2):
        result = query(client, data, data={"folder": "A"}).raise_for_status().json()
        assert result["indexed_count"] == 1 and result["items"][0]["match_label"] == "疑似原图"
    assert db.fetchone("SELECT count(*) AS n FROM photo_visual_sigs")["n"] == 1
    # Replacing a reader thumbnail in place must evict the old signature even
    # when the blob retains its rowid. No original is accessible here.
    pid = result["items"][0]["id"]
    new_image = picture(31)
    db.execute("UPDATE catalog_media SET data=? WHERE key=?",
               (cv2.imencode(".webp", new_image)[1].tobytes(), "thumb-" + pid))
    assert not db.fetchone("SELECT 1 FROM photo_visual_sigs WHERE photo_id=?", (pid,))
    rebuilt = query(client, jpg(new_image)).raise_for_status().json()
    assert rebuilt["items"][0]["id"] == pid and rebuilt["items"][0]["similarity"] >= .88
    monkeypatch.setenv("NAS_CATALOG_READONLY", "1")
    assert client.post("/api/photos/import", json={}).status_code == 403
    assert client.post("/api/system/catalog/publish").status_code == 403
    assert query(client, data, headers={"Origin": "https://example.org"}).status_code == 403
    assert query(client, data, headers={"Host": "example.org"}).status_code == 400


def test_cache_refresh_filters_and_delete(client, gallery):
    db = runtime.db
    rows = db.fetchall("SELECT * FROM photo_visual_sigs")
    assert len(rows) == 9
    assert all((len(r["phash"]), len(r["dhash"]), len(r["vec"])) == (8, 8, 336) for r in rows)
    row = db.fetchone("SELECT * FROM photos WHERE file_name='3.jpg'")
    pid = row["id"]
    person = db.get_or_create_person("Teacher")
    db.execute("INSERT INTO faces(id,photo_id,x,y,w,h,person_id) VALUES ('sample',?,.2,.2,.1,.1,?)", (pid, person["id"]))
    data = jpg(picture(15))
    path = db.library_dir / row["thumb_rel_path"]
    path.write_bytes(cv2.imencode(".webp", picture(15))[1].tobytes())
    res = query(client, data, params={"limit": 1}).json()
    assert res["total"] == 1 and res["items"][0]["id"] == pid
    assert query(client, data, data={"person_ids": person["id"], "folder": "AB"}).json()["indexed_count"] == 0
    assert query(client, data, params={"person_ids": person["id"]}).json()["indexed_count"] == 1
    db.update_photo_fields(pid, {"archived": 1})
    assert query(client, data, params={"folder": "A"}).json()["indexed_count"] == 0
    db.update_photo_fields(pid, {"archived": 0})
    path.unlink()
    assert query(client, data, params={"folder": "A"}).json()["indexed_count"] == 0
    db.delete_photo(pid)
    assert not db.fetchone("SELECT 1 FROM photo_visual_sigs WHERE photo_id=?", (pid,))


def test_bounded_in_memory_upload(client, gallery, tmp_path, monkeypatch):
    import tempfile
    def fail(*args, **kw):
        pytest.fail("reference must never be spooled to disk")
    monkeypatch.setattr(tempfile.SpooledTemporaryFile, "rollover", fail)
    before = {p for p in tmp_path.rglob("*")}
    for bad in [b"not a file", jpg(picture(4))[:12000], b"\xff\xd8\xff\xe1\x00", b""]:
        r = query(client, bad)
        assert r.status_code == 400 and "无法识别参考图片" in r.text
    assert query(client, b"x" * (25 * 1024 * 1024 + 1)).status_code == 413
    assert query(client, jpg(picture(3)) + bytes(2 * 1024 * 1024)).status_code == 200
    assert {p for p in tmp_path.rglob("*")} == before


def test_reader_dependencies_and_manifest(tmp_path):
    root = Path(__file__).resolve().parents[2]
    env = dict(os.environ, NAS_CATALOG_READONLY="1", NAS_CATALOG_CONFIG=str(tmp_path / "reader.json"),
               PYTHONPATH=str(root / "backend"))
    probe = """import sys
def guard(event,args):
    if event=='import' and args[0].split('.')[0] in ('sklearn','onnxruntime','scipy'):
        raise AssertionError(args[0])
sys.addaudithook(guard)
from app.services import visual_search
from app.main import app
assert not set(sys.modules) & {'sklearn','onnxruntime','scipy'}
"""
    for args in (["-c", probe], ["scripts/build_reader.py", "--dry-run"]):
        subprocess.run([sys.executable, "-B", *args], cwd=root, env=env, check=True, timeout=30)
