"""Regression tests for NAS inventory, recognition and reconnect, synthetic data only."""
from pathlib import Path

import cv2
import numpy as np
import pytest

from app.config import config_manager
from app.routers import photos
from app.runtime import runtime
from app.services import catalog
from app.services.face_learning import ActiveFaceLearner, cluster_unknowns
from test_catalog import client, configure, image_file, scan
from test_nas_folders import API, action, folders


@pytest.mark.parametrize("explicit", [False, True])
def test_remove_discovered_child_survives_rescan_reopen_and_readd(client, tmp_path, explicit):
    root = configure(client, tmp_path)
    paths = [
        image_file(root / sub / "p.jpg", i)
        for i, sub in enumerate(["校庆/A_%", "校庆/A_%2", "校庆/摄影"])
    ]
    saved = [p.read_bytes() for p in paths]
    if explicit:
        action(client, "add", "校庆").raise_for_status()
    scan(client, root)
    nested = client.get(API + "?nested=true").json()
    assert {d["path"] for d in nested} == {"校庆", "校庆/A_%", "校庆/A_%2", "校庆/摄影"}
    assert action(client, "remove", "校庆/A_%").raise_for_status().json()["removed_photos"] == 1
    assert action(client, "remove", "校庆/A_%").status_code == 400
    assert action(client, "remove", "校庆/..").status_code == 400
    assert client.post("/api/photos/import", json={"folder_path": str(paths[0].parent)}).status_code == 400
    assert scan(client, root)["skipped"] == 2
    configure(client, tmp_path, "reader")
    configure(client, tmp_path)
    assert scan(client, root / "校庆")["skipped"] == 2
    assert folders(client)["校庆"] == 2
    action(client, "add", str(paths[0].parent)).raise_for_status()
    assert scan(client, root)["imported"] == 1
    assert folders(client)["校庆"] == 3
    assert action(client, "remove", "校庆").json()["removed_photos"] == 3
    if explicit:
        assert action(client, "scan").status_code == 400
        assert client.post("/api/photos/import", json={"folder_path": str(root)}).status_code == 400
    else:
        assert scan(client, root)["imported"] == 0
    assert not folders(client)
    assert [p.read_bytes() for p in paths] == saved


def test_whole_root_add_is_additive_and_incremental(client, tmp_path, monkeypatch):
    root = configure(client, tmp_path)
    image_file(root / "1" / "a.jpg")
    image_file(root / "2" / "b.jpg", 5)
    scan(client, root)
    image_file(root / "3" / "c.jpg", 8)
    action(client, "add", "3").raise_for_status()
    assert scan(client, root / "3")["imported"] == 1
    assert len(folders(client)) == 3
    with monkeypatch.context() as m:
        def unexpected(*args):
            raise AssertionError("unchanged pairs should not be restatted or decoded")

        m.setattr(photos, "_index_nas_pair_fast", unexpected)
        assert scan(client, root)["skipped"] == 3
    image_file(root / "2" / "b.jpg", 31)
    stats = scan(client, root)
    assert stats["imported"] == 1 and stats["skipped"] == 2
    assert folders(client) == {"1": 1, "2": 1, "3": 1}


def test_reader_disconnect_resumes_verified_only_and_skips_repeat(client, tmp_path, monkeypatch):
    root = configure(client, tmp_path)
    pub, sync = ("/api/system/catalog/" + s for s in ("publish", "sync"))
    image_file(root / "old.jpg")
    scan(client, root)
    client.post(pub).raise_for_status()
    configure(client, tmp_path, "reader")
    client.post(sync).raise_for_status()
    configure(client, tmp_path)
    for i in range(3):
        image_file(root / f"new{i}.jpg", i)
    scan(client, root)
    client.post(pub).raise_for_status()
    configure(client, tmp_path, "reader")
    hits = []
    real = catalog._webp

    def interrupt(path):
        hits.append(path.name)
        if len(hits) == 3:
            raise OSError("SMB disconnected")
        return real(path)

    monkeypatch.setattr(catalog, "_webp", interrupt)
    assert client.post(sync).status_code == 409
    assert client.get("/api/photos").json()["total"] == 1
    assert len(runtime.db.fetchall("SELECT key FROM catalog_pending")) == 2
    assert len(runtime.db.fetchall("SELECT key FROM catalog_media")) == 1
    runtime.db.execute("UPDATE catalog_pending SET data=x'01' WHERE key=?", (Path(hits[0]).stem,))
    configure(client, tmp_path)
    configure(client, tmp_path, "reader")
    previous = hits.copy()
    hits.clear()
    stats = client.post(sync).raise_for_status().json()
    assert stats["downloaded_media_count"] == 2 and stats["resumed_media_count"] == 1
    assert hits == [previous[0], previous[2]]
    assert client.get("/api/photos").json()["total"] == 4
    assert runtime.db.fetchall("SELECT key FROM catalog_pending") == []
    assert client.post(sync).raise_for_status().json()["unchanged"] is True


def test_nas_manual_wins_ambiguous_auto_and_rejected_never_go_live(client, tmp_path):
    configure(client, tmp_path)
    db = runtime.db
    ident = db.get_or_create_person("王老师")["id"]
    face = np.eye(1, 512, dtype=np.float32)[0]

    def entry(fid, manual=False):
        vector = face.copy()
        if fid == "rejected":
            vector[0], vector[1] = 0.65, np.sqrt(1 - 0.65 ** 2)
        return dict(
            id=fid,
            x=0.1,
            y=0.2,
            w=0.2,
            h=0.2,
            embedding=vector,
            person_id=ident if manual else None,
            assignment_source="manual" if manual else "unassigned",
        )

    for pid, members in [
        ("1", [entry("tagged", True), entry("lookalike")]),
        ("2", [entry("ambiguous1"), entry("ambiguous2")]),
        ("3", [entry("other")]),
        ("4", [entry("rejected")]),
    ]:
        db.upsert_photo(dict(id=pid, file_name=pid + ".jpg", created_at="t"))
        db.insert_faces(pid, members)
    db.add_feedback("rejected", ident, "rejected")
    engine = ActiveFaceLearner(db, config_manager.settings)
    res = engine.retrain_and_reclassify()
    assert res["auto_assigned"] == 1 and res["suggested"] == 3
    tags = {r["id"]: r["assignment_source"] for r in db.fetchall("SELECT * FROM faces")}
    assert tags["tagged"] == "manual" and tags["other"] == "auto" and tags["rejected"] == "unassigned"
    assert engine.retrain_and_reclassify()["changed_faces"] == 0
    assert client.get("/api/photos", params=dict(q="王老师")).json()["total"] == 2


def test_large_pool_does_not_fold_distinct_clusters_into_one_center():
    base = np.zeros((2560, 4), dtype=np.float32)
    base[:, 0] = 1
    base[512:1024, 0] = 0.8
    base[512:768, 1] = 0.6
    base[768:1024, 1] = -0.6
    labels = cluster_unknowns(base, 0.42)
    assert labels[520] != labels[780]


def test_people_pages_stable_counts_and_only_visible_faces(client, tmp_path):
    configure(client, tmp_path)
    db = runtime.db
    person = db.get_or_create_person("黄老师")["id"]
    for pid in ("visible", "hidden"):
        db.upsert_photo(dict(id=pid, file_name=pid + ".jpg", created_at="t"))

        def member(i, **fields):
            return dict(id=pid + str(i), x=0.2, y=0.2, w=0.1, h=0.1, salience_score=i, **fields)

        db.insert_faces(
            pid,
            [member(i, cluster_id=1 if i < 51 else 2) for i in range(53)]
            + [member(i, assignment_source="manual", person_id=person) for i in (60, 61)]
            + [member(i, assignment_source="suggested", suggested_person_id=person) for i in (70, 71)],
        )
    db.execute("UPDATE photos SET archived=1 WHERE id='hidden'")

    def page(route, offset):
        return client.get("/api/people/" + route, params={"limit": 1, "offset": offset}).raise_for_status().json()

    grp = page("clusters", 0)[0]
    assert grp["face_count"] == 51 and len(grp["sample_faces"]) == 48
    assert grp["sample_faces"][0]["id"] == "visible50"
    assert page("clusters", 1)[0]["face_count"] == 2
    assert page(person + "/faces", 1)[0]["id"] == "visible61"
    assert page("pending", 1)[0]["face"]["id"] == "visible71"
    for route in ("clusters", "pending", person + "/faces"):
        assert page(route, 2) == []


def test_publisher_uncertain_manifest_ack_does_not_revert_committed_media(client, tmp_path, monkeypatch):
    root = configure(client, tmp_path)
    pub = "/api/system/catalog/publish"
    image_file(root / "a.jpg")
    scan(client, root)
    client.post(pub).raise_for_status()
    image_file(root / "b.jpg", 42)
    scan(client, root)
    original = catalog._replace

    def lost_ack(path, payload):
        original(path, payload)
        if path.name == catalog.MANIFEST:
            raise OSError("rename acknowledged too late")

    monkeypatch.setattr(catalog, "_replace", lost_ack)
    assert client.post(pub).status_code == 409
    configure(client, tmp_path, "reader")
    assert client.post("/api/system/catalog/sync").raise_for_status().json()["photos"] == 2


def test_warm_publish_skips_verified_thumbnails_but_rechecks_changes(client, tmp_path, monkeypatch):
    root = configure(client, tmp_path)
    image_file(root / "day" / "a.jpg")
    scan(client, root)
    pub = "/api/system/catalog/publish"
    client.post(pub).raise_for_status()
    db = runtime.db
    thumb = db.library_dir / db.fetchone("SELECT thumb_rel_path FROM visible_photos")["thumb_rel_path"]
    db.execute("UPDATE photos SET tags='标签'")
    with monkeypatch.context() as m:
        def unexpected(path):
            raise AssertionError(f"unchanged cached WebP was reopened {path}")

        m.setattr(catalog, "_webp", unexpected)
        assert client.post(pub).raise_for_status().json()["new_media_count"] == 0
    thumb.write_bytes(cv2.imencode(".webp", np.full((48, 48, 3), 128, np.uint8))[1].tobytes())
    assert client.post(pub).raise_for_status().json()["new_media_count"] == 1
    assert next((root / "_NasPhotoCatalog" / "media").glob("thumb-*.webp")).read_bytes() == thumb.read_bytes()


def test_legacy_selected_root_does_not_expand_after_switching_catalogs(client, tmp_path):
    root = configure(client, tmp_path)
    image_file(root / "selected" / "1.jpg")
    image_file(root / "private" / "2.jpg")
    action(client, "add", "selected").raise_for_status()
    runtime.db.execute("DELETE FROM nas_state WHERE key='source_scope'")
    configure(client, tmp_path / "second")
    configure(client, tmp_path)
    assert scan(client, root)["imported"] == 1
    assert folders(client) == {"selected": 1}
