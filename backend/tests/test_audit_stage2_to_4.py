"""Regression tests for Audit Remediation Stages 2-4 (P0-6, Privacy, v3 Progress, P1-7~P1-11, Export, Timeline)."""
from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

from app.config import AppSettings, config_manager, is_reader_env
from app.database import Database, now_iso
from app.runtime import runtime
from app.services import catalog, visual_search
from app.services.library import preview_cache
from app.services.sync import engine as sync_engine
from test_catalog import API, client, configure, image_file, scan
from test_phase_c_ux import album


def test_p0_6_readonly_env_and_active_dir_isolation(tmp_path, monkeypatch):
    monkeypatch.delenv("NAS_CATALOG_READONLY", raising=False)
    monkeypatch.delenv("NAS_CATALOG_READER", raising=False)
    monkeypatch.delenv("AUTOSELECTZP_READER", raising=False)
    assert is_reader_env() is False

    # Legacy start-reader.bat env vars MUST activate readonly mode!
    for env_key in ("NAS_CATALOG_READER", "AUTOSELECTZP_READER", "NAS_CATALOG_READONLY"):
        monkeypatch.setenv(env_key, "1")
        assert is_reader_env() is True
        monkeypatch.delenv(env_key, raising=False)

    # Even when a publisher DB exists on the same PC, readonly mode MUST stay in isolated reader_dir!
    lib = tmp_path / "lib"
    root = tmp_path / "photos"
    share = tmp_path / "share"
    ws = AppSettings(library_dir=str(lib), photo_root=str(root), index_share=str(share))
    pub_dir = ws.active_dir
    pub_dir.mkdir(parents=True)
    (pub_dir / "library.db").touch()

    monkeypatch.setenv("NAS_CATALOG_READER", "1")
    ro = AppSettings(library_dir=str(lib), photo_root=str(root), index_share=str(share))
    assert ro.is_readonly is True
    assert ro.active_dir != pub_dir
    assert ro.active_dir.name.startswith("nas-reader-")


def test_legacy_v2_sync_blocks_overwriting_workspace_with_local_edits(client, tmp_path):
    root = configure(client, tmp_path)
    image_file(root / "a.jpg")
    scan(client, root)
    client.post(API + "publish").raise_for_status()
    # Workspace DB has local photos (not a pure synced reader) -> v2 full wipe must refuse!
    r = client.post(API + "sync")
    assert r.status_code == 409
    assert "双向同步" in r.json()["detail"]


def test_privacy_default_false_and_purge_embeddings(client, album):
    assert AppSettings().sync_embeddings is False
    # Opt-in push with embeddings
    r = client.post("/api/system/sync/run", json={"include_embeddings": True}).raise_for_status().json()
    assert r["uploaded_embeddings"] == 3
    v3_emb = Path(config_manager.settings.index_share) / "v3" / "embeddings"
    assert list(v3_emb.rglob("*.npce.gz"))

    # Second incremental sync with no new faces must NOT re-export already pushed embeddings!
    r2 = client.post("/api/system/sync/run", json={"include_embeddings": True}).raise_for_status().json()
    assert r2["uploaded_embeddings"] == 0
    assert r2["unchanged"] is True

    # Purge historical embeddings from NAS
    purged = client.post("/api/system/sync/purge-embeddings").raise_for_status().json()
    assert purged["removed_shards"] >= 1
    assert purged["freed_bytes"] > 0
    assert not list(v3_emb.rglob("*.npce.gz"))
    assert not runtime.db.fetchall("SELECT * FROM sync_pushed_embeddings")


def test_v3_sync_progress_cancel_and_shutdown_guard(client, tmp_path, monkeypatch):
    monkeypatch.setenv("NAS_CATALOG_DESKTOP", "1")
    # Simulate active cancellable phase
    with sync_engine._sync_lock:
        sync_engine._sync_progress.update(active=True, phase="media", cancellable=True, cancelled=False, message="传输中")
    try:
        st = client.get("/api/system/status").raise_for_status().json()
        assert st["transfer"]["active"] is True
        prog = client.get("/api/system/sync/progress").raise_for_status().json()
        assert prog["active"] is True and prog["phase"] == "media"
        assert client.post("/api/system/sync/cancel").raise_for_status().json()["cancelled"] is True
        # During atomic commit phase, cancel and desktop shutdown MUST be blocked with 409!
        with sync_engine._sync_lock:
            sync_engine._sync_progress.update(active=True, phase="commit", cancellable=False, cancelled=False)
        assert client.post("/api/system/sync/cancel").raise_for_status().json()["cancelled"] is False
        assert client.post("/api/system/shutdown").status_code == 409
    finally:
        with sync_engine._sync_lock:
            sync_engine._sync_progress.update(active=False, phase="", cancellable=True, cancelled=False)
            sync_engine._sync_cancel.clear()


def test_p1_8_streaming_snapshot_multi_batch_roundtrip(tmp_path):
    lib_a = tmp_path / "a"
    lib_b = tmp_path / "b"
    v3 = tmp_path / "share" / "v3"
    db_a = Database(lib_a)
    db_b = Database(lib_b)
    try:
        with db_a.transaction() as conn:
            conn.execute("INSERT INTO persons(id, name, created_at) VALUES ('p1', '陈老师', ?)", (now_iso(),))
            # > 2000 rows forces multi-batch streaming across flush boundaries
            conn.executemany(
                "INSERT INTO photos(id, file_name, jpg_rel_path, rel_dir, created_at) VALUES (?,?,?,?,?)",
                [(f"ph{i:04d}", f"IMG_{i:04d}.JPG", f"2026/a/IMG_{i:04d}.JPG", "2026/a/", now_iso()) for i in range(2300)],
            )
            conn.executemany(
                "INSERT INTO faces(id, photo_id, x, y, w, h, person_id, assignment_source) VALUES (?,?,0.1,0.1,0.2,0.2,'p1','manual')",
                [(f"fa{i:04d}", f"ph{i:04d}") for i in range(2300)],
            )
            conn.execute(
                "INSERT INTO face_feedback(id, face_id, person_id, feedback_type, created_at) VALUES ('fb1','fa0001','p1','confirmed',?)",
                (now_iso(),),
            )
        snap_name, snap_sha, snap_bytes, counts = sync_engine._write_snapshot(db_a, v3)
        assert counts["photos"] == 2300 and counts["faces"] == 2300 and snap_bytes > 0

        res_counts = sync_engine._apply_snapshot_bootstrap(db_b, v3, snap_name, snap_sha)
        assert res_counts["photos"] == 2300 and res_counts["faces"] == 2300
        assert db_b.fetchone("SELECT COUNT(*) AS c FROM photos")["c"] == 2300
        assert db_b.fetchone("SELECT COUNT(*) AS c FROM faces WHERE person_id='p1'")["c"] == 2300
        assert db_b.fetchone("SELECT COUNT(*) AS c FROM face_feedback WHERE face_id='fa0001'")["c"] >= 1
    finally:
        db_a.close()
        db_b.close()


def test_p1_9_scoped_subfolder_scan_uses_reldir_index(client, tmp_path):
    root = configure(client, tmp_path)
    image_file(root / "target" / "t1.jpg")
    for i in range(20):
        image_file(root / f"other_{i}" / f"o_{i}.jpg")
    scan(client, root)

    # Trace queries across worker thread during subfolder-only refresh
    traced: list[str] = []
    orig_fetchall = runtime.db.fetchall
    def _traced_fetchall(sql, params=()):
        traced.append(sql)
        return orig_fetchall(sql, params)
    runtime.db.fetchall = _traced_fetchall  # type: ignore[method-assign]
    try:
        scan(client, root / "target")
    finally:
        runtime.db.fetchall = orig_fetchall  # type: ignore[method-assign]

    assert any("idx_photos_archived_reldir" in sql for sql in traced)
    assert not any("SELECT id,jpg_rel_path,raw_rel_path,source_signature,scanned,batch_name FROM visible_photos" in sql for sql in traced)


def test_p1_10_visual_search_scoped_avoids_full_inventory(client, tmp_path):
    root = configure(client, tmp_path)
    p1 = image_file(root / "subA" / "a.jpg")
    image_file(root / "subB" / "b.jpg")
    scan(client, root)
    payload = p1.read_bytes()
    with patch.object(visual_search, "_inventory", side_effect=AssertionError("Scoped query must not walk all thumbs!")) as _:
        r = client.post("/api/photos/similar", files={"file": ("ref.jpg", payload, "image/jpeg")}, data={"folder": "subA"})
        assert r.status_code == 200
        assert r.json()["indexed_count"] == 1


def test_p1_11_cache_first_preview_and_etag(client, tmp_path):
    preview_cache.clear()
    root = configure(client, tmp_path)
    src = image_file(root / "shot.jpg")
    scan(client, root)
    pid = runtime.db.fetchone("SELECT id FROM visible_photos")["id"]

    # First fetch warms L1 cache and returns ETag + max-age=60
    r1 = client.get(f"/api/photos/{pid}/preview")
    assert r1.status_code == 200
    etag = r1.headers.get("etag")
    assert etag and "max-age=60" in r1.headers.get("cache-control", "")

    # Conditional ETag hits L1 cache (304) without touching source even if file temporarily unreachable;
    # and UNC/SMB paths serve L1 cache 200 directly without SMB stat roundtrips!
    src.unlink()
    r3 = client.get(f"/api/photos/{pid}/preview", headers={"If-None-Match": etag})
    assert r3.status_code == 304
    orig_root = config_manager.settings.photo_root
    orig_ws = config_manager.settings.workspace_dir
    object.__setattr__(config_manager.settings, "workspace_dir", str(runtime.library_dir))
    object.__setattr__(config_manager.settings, "photo_root", r"\\NAS\Photos")
    try:
        r2 = client.get(f"/api/photos/{pid}/preview")
        assert r2.status_code == 200 and r2.content == r1.content
    finally:
        object.__setattr__(config_manager.settings, "photo_root", orig_root)
        object.__setattr__(config_manager.settings, "workspace_dir", orig_ws)


def test_export_estimate_and_safe_independent_copies(client, tmp_path):
    root = configure(client, tmp_path)
    image_file(root / "group" / "g1.jpg")
    scan(client, root)
    pid = runtime.db.fetchone("SELECT id FROM visible_photos")["id"]
    p1 = runtime.db.get_or_create_person("张老师")
    p2 = runtime.db.get_or_create_person("李老师")
    runtime.db.execute(
        "INSERT INTO faces(id, photo_id, x, y, w, h, person_id, assignment_source) VALUES ('f1',?,0.1,0.1,0.2,0.2,?,'manual')",
        (pid, p1["id"]),
    )
    runtime.db.execute(
        "INSERT INTO faces(id, photo_id, x, y, w, h, person_id, assignment_source) VALUES ('f2',?,0.5,0.1,0.2,0.2,?,'manual')",
        (pid, p2["id"]),
    )
    out_dir = tmp_path / "exports"
    out_dir.mkdir()

    # Estimate without hardlinks (2 independent copies) vs with hardlinks (1x disk size)
    est_copy = client.post(
        "/api/photos/export/estimate",
        json={"output_dir": str(out_dir), "group_by_person": True, "use_hardlinks": False},
    ).raise_for_status().json()
    est_link = client.post(
        "/api/photos/export/estimate",
        json={"output_dir": str(out_dir), "group_by_person": True, "use_hardlinks": True},
    ).raise_for_status().json()
    assert est_copy["photo_count"] == 1 and est_copy["file_count"] == 2
    assert est_copy["estimated_bytes"] == est_link["estimated_bytes"] * 2
    assert est_copy["fits"] is True

    # Default export (use_hardlinks=False) produces independent copies (distinct inodes)
    from app.models import ExportRequest
    from app.services.exporter import export_photos
    res_copy = export_photos(runtime.db, ExportRequest(output_dir=str(out_dir), group_by_person=True))
    f_a = Path(res_copy["output_dir"]) / "张老师" / "g1.jpg"
    f_b = Path(res_copy["output_dir"]) / "李老师" / "g1.jpg"
    assert f_a.is_file() and f_b.is_file()
    assert os.stat(f_a).st_ino != os.stat(f_b).st_ino

    # Opt-in hardlink export shares inode on same NTFS volume
    res_link = export_photos(runtime.db, ExportRequest(output_dir=str(out_dir), group_by_person=True, use_hardlinks=True))
    l_a = Path(res_link["output_dir"]) / "张老师" / "g1.jpg"
    l_b = Path(res_link["output_dir"]) / "李老师" / "g1.jpg"
    assert l_a.is_file() and l_b.is_file()
    assert os.stat(l_a).st_ino == os.stat(l_b).st_ino


def test_timeline_and_passerby_recovery(client, album):
    _, a, b, x, y = album
    runtime.db.execute("UPDATE photos SET captured_at='2025-05-12T10:00:00' WHERE id=?", (a,))
    runtime.db.execute("UPDATE photos SET captured_at='2026-03-01T09:00:00' WHERE id=?", (b,))
    tl = client.get("/api/photos/timeline").raise_for_status().json()
    assert [yr["year"] for yr in tl["years"]] == ["2026", "2025"]
    assert tl["years"][0]["months"][0]["ym"] == "2026-03"

    # Mark face 'one' as passerby -> appears in /api/people/background -> toggle restores it
    client.post("/api/people/faces/one/toggle-background", json={"async_retrain": False}).raise_for_status()
    bg = client.get("/api/people/background").raise_for_status().json()
    assert bg["total"] >= 1 and any(item["id"] == "one" for item in bg["items"])
    client.post("/api/people/faces/one/toggle-background", json={"async_retrain": False}).raise_for_status()
    bg2 = client.get("/api/people/background").raise_for_status().json()
    assert not any(item["id"] == "one" for item in bg2["items"])


def test_role_tag_filter_and_person_expected_role_tag_concurrency(client, tmp_path):
    root = configure(client, tmp_path)
    image_file(root / "p1.jpg", seed=1)
    image_file(root / "p2.jpg", seed=2)
    image_file(root / "p3.jpg", seed=3)
    image_file(root / "p4.jpg", seed=4)
    scan(client, root)
    db = runtime.db
    by_name = {r["file_name"]: r["id"] for r in db.fetchall("SELECT id, file_name FROM visible_photos")}
    db.execute("UPDATE photos SET captured_at='2026-01-10T10:00:00' WHERE id=?", (by_name["p1.jpg"],))
    db.execute("UPDATE photos SET captured_at='2026-02-10T10:00:00' WHERE id=?", (by_name["p2.jpg"],))
    db.execute("UPDATE photos SET captured_at='2026-03-10T10:00:00' WHERE id=?", (by_name["p3.jpg"],))
    db.execute("UPDATE photos SET captured_at='2026-04-10T10:00:00' WHERE id=?", (by_name["p4.jpg"],))

    leader = db.get_or_create_person("陈校长", "校领导")
    untagged = db.get_or_create_person("林同学", "")
    teacher = db.get_or_create_person("周老师", "教师")

    db.insert_faces(by_name["p1.jpg"], [dict(id="f1", x=.1, y=.1, w=.2, h=.2, person_id=leader["id"], assignment_source="manual")])
    db.insert_faces(by_name["p2.jpg"], [dict(id="f2", x=.1, y=.1, w=.2, h=.2, person_id=untagged["id"], assignment_source="manual")])
    # p3 has leader ONLY as background and teacher as foreground -> must NOT match role_tag=校领导!
    db.insert_faces(by_name["p3.jpg"], [
        dict(id="f3a", x=.1, y=.1, w=.2, h=.2, person_id=leader["id"], is_background=True),
        dict(id="f3b", x=.5, y=.1, w=.2, h=.2, person_id=teacher["id"], assignment_source="manual"),
    ])
    # p4 has unassigned foreground face only -> must NOT match __uncategorized__!
    db.insert_faces(by_name["p4.jpg"], [dict(id="f4", x=.1, y=.1, w=.2, h=.2, assignment_source="unassigned")])

    r_leader = client.get("/api/photos", params={"role_tag": "校领导"}).raise_for_status().json()
    assert [i["file_name"] for i in r_leader["items"]] == ["p1.jpg"] and r_leader["total"] == 1

    r_uncat = client.get("/api/photos", params={"role_tag": "__uncategorized__"}).raise_for_status().json()
    assert [i["file_name"] for i in r_uncat["items"]] == ["p2.jpg"] and r_uncat["total"] == 1

    tl_leader = client.get("/api/photos/timeline", params={"role_tag": "校领导"}).raise_for_status().json()
    assert tl_leader["years"][0]["count"] == 1 and tl_leader["years"][0]["months"][0]["ym"] == "2026-01"
    tl_uncat = client.get("/api/photos/timeline", params={"role_tag": "__uncategorized__"}).raise_for_status().json()
    assert tl_uncat["years"][0]["count"] == 1 and tl_uncat["years"][0]["months"][0]["ym"] == "2026-02"

    out_dir = tmp_path / "exp"
    out_dir.mkdir()
    est_leader = client.post("/api/photos/export/estimate", json={"output_dir": str(out_dir), "role_tag": "校领导"}).raise_for_status().json()
    est_uncat = client.post("/api/photos/export/estimate", json={"output_dir": str(out_dir), "role_tag": "__uncategorized__"}).raise_for_status().json()
    assert est_leader["photo_count"] == 1 and est_uncat["photo_count"] == 1

    # Malformed dates rejected with 400 on export estimate and export start
    assert client.post("/api/photos/export/estimate", json={"output_dir": str(out_dir), "date_from": "not-a-date"}).status_code == 400
    assert client.post("/api/photos/export", json={"output_dir": str(out_dir), "date_to": "2026-02-31"}).status_code == 400

    # Optimistic expected_role_tag concurrency check on PATCH /api/people/{id}
    stale = client.patch(f"/api/people/{leader['id']}", json={"role_tag": "教研员", "expected_role_tag": "教师"})
    assert stale.status_code == 409 and "分类已变化" in stale.json()["detail"]
    ok = client.patch(f"/api/people/{leader['id']}", json={"role_tag": "教研员", "expected_role_tag": "校领导"})
    assert ok.status_code == 200 and ok.json()["role_tag"] == "教研员"

    # Parameter bounds on faces/pending/dismiss
    assert client.get(f"/api/people/{leader['id']}/faces", params={"limit": 0}).status_code == 422
    assert client.get(f"/api/people/{leader['id']}/faces", params={"limit": 2001}).status_code == 422
    assert client.get("/api/people/pending", params={"limit": 2001}).status_code == 422
    assert client.post("/api/people/clusters/dismiss", json={"cluster_ids": list(range(501))}).status_code == 422


def test_default_config_path_honors_nas_catalog_readonly_env():
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[2]
    env = {k: v for k, v in os.environ.items() if k not in ("NAS_CATALOG_CONFIG", "AUTOSELECTZP_CONFIG", "NAS_CATALOG_READER", "AUTOSELECTZP_READER")}
    env["NAS_CATALOG_READONLY"] = "1"
    env["PYTHONPATH"] = str(root / "backend")
    code = (
        "import os; "
        "orig = os.replace; "
        "os.replace = lambda s, d: None if str(d).endswith('reader.json') else orig(s, d); "
        "from app import config; "
        "print(config.DEFAULT_CONFIG_PATH.name)"
    )
    res = subprocess.run([sys.executable, "-B", "-c", code], cwd=root, env=env, capture_output=True, text=True, check=True, timeout=20)
    assert res.stdout.strip() == "reader.json"
