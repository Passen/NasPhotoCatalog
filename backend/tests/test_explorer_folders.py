"""Tests for Explorer folder APIs: directory_counts direct_count/cover_thumb_url & direct_only queries."""
from __future__ import annotations

from app.runtime import runtime
from app.services import nas_folders
from test_catalog import client, configure, image_file, scan


def test_exp1_directory_counts_direct_count_and_newest_cover_rollup(client, tmp_path):
    """GET /api/system/folders?nested=true returns accurate recursive count, direct_count, and newest subtree cover."""
    root = configure(client, tmp_path)
    image_file(root / "root.jpg", 1)
    image_file(root / "2026" / "direct.jpg", 2)
    image_file(root / "2026" / "sport" / "old.jpg", 3)
    image_file(root / "2026" / "sport" / "new.jpg", 4)
    image_file(root / "2025" / "ceremony" / "c1.jpg", 5)
    scan(client, root)

    db = runtime.db
    by_name = {r["file_name"]: r["id"] for r in db.fetchall("SELECT id, file_name FROM photos")}
    db.execute("UPDATE photos SET captured_at='2026-01-10T10:00:00' WHERE id=?", (by_name["direct.jpg"],))
    db.execute("UPDATE photos SET captured_at='2026-02-01T10:00:00' WHERE id=?", (by_name["old.jpg"],))
    db.execute("UPDATE photos SET captured_at='2026-05-20T10:00:00' WHERE id=?", (by_name["new.jpg"],))
    db.execute("UPDATE photos SET captured_at='2025-09-01T10:00:00' WHERE id=?", (by_name["c1.jpg"],))

    rows = client.get("/api/system/folders", params={"nested": "true"}).raise_for_status().json()
    by_path = {r["path"]: r for r in rows}

    assert by_path["2026"]["count"] == 3
    assert by_path["2026"]["direct_count"] == 1
    assert by_path["2026"]["cover_thumb_url"] == f"/api/photos/{by_name['new.jpg']}/thumb"

    assert by_path["2026/sport"]["count"] == 2
    assert by_path["2026/sport"]["direct_count"] == 2
    assert by_path["2026/sport"]["cover_thumb_url"] == f"/api/photos/{by_name['new.jpg']}/thumb"

    assert by_path["2025"]["count"] == 1
    assert by_path["2025"]["direct_count"] == 0
    assert by_path["2025"]["cover_thumb_url"] == f"/api/photos/{by_name['c1.jpg']}/thumb"


def test_exp1_list_photos_direct_only_and_covering_plans(client, tmp_path):
    """GET /api/photos?direct_only=true returns only immediate folder photos and uses covering idx_photos_archived_reldir."""
    root = configure(client, tmp_path)
    image_file(root / "root.jpg", 1)
    image_file(root / "2026" / "direct.jpg", 2)
    image_file(root / "2026" / "sub" / "child.jpg", 3)
    image_file(root / "2025" / "sub" / "only_child.jpg", 4)
    scan(client, root)

    def names(**params):
        res = client.get("/api/photos", params=params).raise_for_status().json()
        return res["total"], sorted(it["file_name"] for it in res["items"])

    # Recursive vs direct_only on parent with direct + child photos
    assert names(folder="2026", direct_only="false") == (2, ["child.jpg", "direct.jpg"])
    assert names(folder="2026", direct_only="true") == (1, ["direct.jpg"])

    # Parent with 0 direct photos
    assert names(folder="2025", direct_only="false") == (1, ["only_child.jpg"])
    assert names(folder="2025", direct_only="true") == (0, [])

    # Root direct_only=true returns only root-level photos
    assert names(direct_only="true") == (1, ["root.jpg"])
    assert names(direct_only="false")[0] == 4

    # Case-insensitive match
    assert names(folder="2026/SUB", direct_only="true") == (1, ["child.jpg"])

    # Invalid folder still returns 400
    assert client.get("/api/photos", params={"folder": "../escape", "direct_only": "true"}).status_code == 400

    # Verify covering index query plans (zero heap seeks, zero TEMP B-TREE)
    conn = runtime.db._read_conn()
    p_counts = " | ".join(
        str(r[-1])
        for r in conn.execute(
            "EXPLAIN QUERY PLAN SELECT rel_dir, COUNT(*), MAX(captured_at), id "
            "FROM photos INDEXED BY idx_photos_archived_reldir WHERE archived=0 GROUP BY rel_dir COLLATE NOCASE"
        ).fetchall()
    )
    assert "COVERING INDEX idx_photos_archived_reldir" in p_counts
    assert "TEMP B-TREE" not in p_counts

    for fld in ("2026", ""):
        conds, params = ["p.archived=0"], []
        nas_folders.folder_filter(fld, conds, params, direct_only=True)
        plan = " | ".join(
            str(r[-1])
            for r in conn.execute(
                f"EXPLAIN QUERY PLAN SELECT p.id, p.captured_at, p.file_name FROM photos p "
                f"WHERE {' AND '.join(conds)} ORDER BY p.captured_at DESC, p.file_name DESC, p.id DESC LIMIT 51",
                tuple(params),
            ).fetchall()
        )
        assert "COVERING INDEX idx_photos_archived_reldir" in plan
        assert "TEMP B-TREE" not in plan
