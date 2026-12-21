import sqlite3

import pytest

from app.config import config_manager
from app.database import Database, add_search_filter
from app.runtime import runtime
from app.services.nas_folders import directory_counts, folder_filter
from app.services.sync.merge import _apply_single_op_in
from test_catalog import client


def check(db):
    db.execute("INSERT INTO photos_fts(photos_fts) VALUES('integrity-check')")
    db.execute("INSERT INTO photos_fts(photos_fts, rank) VALUES('integrity-check', 1)")


def test_plans(client):
    db = runtime.db
    for name in ("Day", "day"):
        db.upsert_photo(dict(id=name, file_name="a", jpg_rel_path=name+"/a", created_at=""))
    conditions, params = [], []
    folder_filter("day", conditions, params)

    def plan(sql, args=()):
        return " ".join(r["detail"] for r in db.fetchall("EXPLAIN QUERY PLAN " + sql, tuple(args)))

    source = " FROM photos p WHERE archived=0 AND "
    assert "idx_photos_archived_reldir" in plan("SELECT id" + source + conditions[0], params)
    trace = []
    db.read_query(lambda c: c.set_trace_callback(trace.append))
    counts = directory_counts(db, config_manager.settings)
    db.read_query(lambda c: c.set_trace_callback(None))
    assert len(counts) == 1 and counts[0]["count"] == 2
    group = plan(next(q for q in trace if "GROUP BY rel_dir" in q))
    assert "COVERING INDEX idx_photos_archived_reldir" in group and "TEMP B-TREE" not in group
    for op, direction in ((">", "ASC"), ("<", "DESC")):
        order = ", ".join(f"{k} {direction}" for k in ("captured_at", "file_name", "id"))
        page = plan("SELECT *" + source + f"(captured_at,file_name,id) {op} (?,?,?) ORDER BY {order} LIMIT 5",
                    ("", "", ""))
        assert "idx_photos_archived_captured" in page and "TEMP B-TREE" not in page


def test_search_and_writes(client):
    db = runtime.db
    insert = "INSERT OR REPLACE INTO photos(id,file_name,jpg_rel_path,created_at) VALUES('a',?,?, '')"
    db.execute(insert, ("old.jpg", "Before/a"))
    check(db)
    db.execute("UPDATE photos SET jpg_rel_path='Moved/a',tags='edited' WHERE id='a'")
    check(db)
    db.execute(insert, ("ABC12345.jpg", "旅行纪念册/a"))
    check(db)
    person = db.get_or_create_person("Alice")
    db.insert_faces("a", [dict(id="f", x=.1, y=.1, w=.2, h=.2, person_id=person["id"])])
    for q in ("行纪念", "bc1", "234", "ABC Alice", "旅行", "纪", "123+旅行纪念"):
        assert client.get("/api/photos", params={"q": q}).json()["total"] == 1
    db.execute("UPDATE photos SET archived=1")
    assert client.get("/api/photos?q=ABC").json()["total"] == 0
    db.update_photo_fields("a", {"jpg_rel_path": "Changed/a"})
    check(db)
    photo = dict(id="a", file_name="new", raw_rel_path="Folder/a", created_at="")
    db.upsert_photo(photo)
    check(db)
    with db.transaction() as conn:
        _apply_single_op_in(conn, db, dict(entity_type="photo", operation="photo.upsert",
                            payload={"photo": dict(photo, raw_rel_path="Remote/a")}), affected_persons=set())
    check(db)
    assert client.get("/api/photos?q=Remote").json()["total"] == 1
    db.delete_photo("a")
    check(db)


@pytest.mark.parametrize("sort", ["asc", "desc"])
def test_pages(client, sort):
    db = runtime.db
    for i in range(17):
        db.upsert_photo(dict(id=str(i), file_name=f"图{i%2}", captured_at=str(i%3), created_at=""))

    def page(**kwargs):
        return client.get("/api/photos", params=dict(sort=sort, limit=3, **kwargs)).raise_for_status().json()

    expected = [r["id"] for offset in range(0, 17, 3) for r in page(offset=offset)["items"]]
    actual = []
    cursor = ""
    for _ in range(6):
        p = page(cursor=cursor, offset=999 if cursor else 0, include_total=not cursor)
        assert p["total"] == (None if cursor else 17)
        actual.extend(r["id"] for r in p["items"])
        cursor = p["next_cursor"]
        assert bool(cursor) == p["has_more"] == (len(actual) < 17)
    assert expected == actual and len(set(actual)) == 17
    for bad in ("!", "W10=", "bnVsbA=="):
        assert client.get("/api/photos", params={"cursor": bad}).status_code == 400


def test_migration(tmp_path):
    conn = sqlite3.connect(tmp_path / "library.db")
    conn.executescript("""
        CREATE TABLE photos(id TEXT PRIMARY KEY, file_name TEXT, jpg_rel_path TEXT, raw_rel_path TEXT,
            captured_at TEXT, stage TEXT, tags TEXT, batch_name TEXT, created_at TEXT, scanned INTEGER);
        INSERT INTO photos VALUES('1','legacy','Trip/a','','','','','','',0);
    """)
    conn.close()
    db = Database(tmp_path)
    try:
        check(db)
        conditions, params = [], []
        folder_filter("trip", conditions, params)
        add_search_filter("rip", conditions, params)
        row = db.fetchone("SELECT rel_dir FROM photos p WHERE " + " AND ".join(conditions), tuple(params))
        assert row["rel_dir"] == "Trip/"
    finally:
        db.close()


def test_count_cache_and_cursor_sql(client):
    from app.routers.photos import list_photos

    db = runtime.db
    for i in range(2):
        db.upsert_photo(dict(id=str(i), file_name="abc", created_at=""))
    trace = []
    conn = db._read_conn()
    conn.set_trace_callback(trace.append)
    try:
        first = list_photos(limit=1, offset=0)
        assert list_photos(limit=1, offset=1)["total"] == first["total"] == 2
        assert sum("SELECT COUNT(*) FROM photos p" in q for q in trace) == 1
        trace.clear()
        list_photos(limit=1, offset=10, cursor=first["next_cursor"], include_total=False, q="abc")
        assert not any("COUNT(*)" in q or "OFFSET" in q for q in trace)
        db.delete_photo("0")
        assert list_photos(limit=1, offset=0)["total"] == 1
    finally:
        conn.set_trace_callback(None)
