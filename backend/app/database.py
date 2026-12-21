from __future__ import annotations

import json
import sqlite3
from copy import deepcopy
from functools import wraps
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

import numpy as np


SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA foreign_keys=ON;
PRAGMA busy_timeout=15000;
PRAGMA temp_store=MEMORY;
PRAGMA cache_size=-32768;
PRAGMA journal_size_limit=67108864;

CREATE TABLE IF NOT EXISTS photos (
    id TEXT PRIMARY KEY,
    file_name TEXT NOT NULL,
    jpg_rel_path TEXT DEFAULT '',
    raw_rel_path TEXT DEFAULT '',
    source_signature TEXT DEFAULT '',
    thumb_rel_path TEXT DEFAULT '',
    batch_name TEXT DEFAULT '',
    stage TEXT DEFAULT '',
    tags TEXT DEFAULT '',
    captured_at TEXT DEFAULT '',
    width INTEGER DEFAULT 0,
    height INTEGER DEFAULT 0,
    dhash TEXT DEFAULT '0',
    scanned INTEGER DEFAULT 0,
    use_raw INTEGER DEFAULT 0,
    archived INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_photos_captured ON photos(captured_at);
CREATE INDEX IF NOT EXISTS idx_photos_batch ON photos(batch_name);

CREATE TABLE IF NOT EXISTS nas_variants (
    digest TEXT NOT NULL,
    photo_id TEXT NOT NULL REFERENCES photos(id) ON DELETE CASCADE,
    PRIMARY KEY(digest, photo_id)
);

CREATE TABLE IF NOT EXISTS nas_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS persons (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    role_tag TEXT DEFAULT '',
    cover_face_id TEXT,
    threshold_override REAL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS faces (
    id TEXT PRIMARY KEY,
    photo_id TEXT NOT NULL REFERENCES photos(id) ON DELETE CASCADE,
    x REAL NOT NULL,
    y REAL NOT NULL,
    w REAL NOT NULL,
    h REAL NOT NULL,
    landmarks_json TEXT DEFAULT '[]',
    embedding BLOB,
    embedding_dim INTEGER DEFAULT 0,
    det_score REAL DEFAULT 0.0,
    sharpness REAL DEFAULT 0.0,
    salience_score REAL DEFAULT 0.0,
    yaw REAL,
    pitch REAL,
    is_background INTEGER DEFAULT 0,
    crop_rel_path TEXT DEFAULT '',
    person_id TEXT REFERENCES persons(id) ON DELETE SET NULL,
    suggested_person_id TEXT REFERENCES persons(id) ON DELETE SET NULL,
    cluster_id INTEGER,
    assignment_source TEXT DEFAULT 'unassigned',
    confidence REAL DEFAULT 0.0
);

CREATE INDEX IF NOT EXISTS idx_faces_photo ON faces(photo_id);
CREATE INDEX IF NOT EXISTS idx_faces_person ON faces(person_id);
CREATE INDEX IF NOT EXISTS idx_faces_suggested ON faces(suggested_person_id);
CREATE INDEX IF NOT EXISTS idx_faces_cluster ON faces(cluster_id);
CREATE INDEX IF NOT EXISTS idx_faces_bg ON faces(is_background);

CREATE TABLE IF NOT EXISTS face_feedback (
    id TEXT PRIMARY KEY,
    face_id TEXT NOT NULL REFERENCES faces(id) ON DELETE CASCADE,
    person_id TEXT NOT NULL REFERENCES persons(id) ON DELETE CASCADE,
    feedback_type TEXT NOT NULL CHECK(feedback_type IN ('confirmed', 'rejected')),
    created_at TEXT NOT NULL,
    UNIQUE(face_id, person_id, feedback_type)
);

CREATE INDEX IF NOT EXISTS idx_feedback_person ON face_feedback(person_id);
CREATE INDEX IF NOT EXISTS idx_feedback_face ON face_feedback(face_id);

CREATE TABLE IF NOT EXISTS photo_visual_sigs (
    photo_id TEXT PRIMARY KEY,
    thumb_sig TEXT NOT NULL,
    phash BLOB NOT NULL,
    dhash BLOB NOT NULL,
    vec BLOB NOT NULL
);

CREATE TABLE IF NOT EXISTS catalog_pending (
    key TEXT PRIMARY KEY,
    data BLOB NOT NULL,
    byte_size INTEGER,
    sha256 TEXT
);

CREATE TABLE IF NOT EXISTS catalog_media (
    key TEXT PRIMARY KEY,
    data BLOB NOT NULL,
    byte_size INTEGER,
    sha256 TEXT
);

-- Reader thumbnails are local SQLite blobs, not files. Invalidate in-place updates too.
CREATE TRIGGER IF NOT EXISTS visual_media_changed AFTER UPDATE OF data ON catalog_media
WHEN NEW.key LIKE 'thumb-%'
BEGIN
    DELETE FROM photo_visual_sigs WHERE photo_id=substr(NEW.key,7);
END;

CREATE TRIGGER IF NOT EXISTS invalidate_sync_meta AFTER UPDATE OF data ON catalog_media
BEGIN
    DELETE FROM nas_state WHERE key='synced_meta';
END;

CREATE TRIGGER IF NOT EXISTS catalog_media_hash_reset AFTER UPDATE OF data ON catalog_media
WHEN OLD.data IS NOT NEW.data AND NEW.sha256 IS OLD.sha256
BEGIN
    UPDATE catalog_media SET byte_size=NULL, sha256=NULL WHERE key=NEW.key;
END;

CREATE TRIGGER IF NOT EXISTS catalog_pending_hash_reset AFTER UPDATE OF data ON catalog_pending
WHEN OLD.data IS NOT NEW.data AND NEW.sha256 IS OLD.sha256
BEGIN
    UPDATE catalog_pending SET byte_size=NULL, sha256=NULL WHERE key=NEW.key;
END;
"""


def add_search_filter(q: str, conds: list[str], params: list[Any]) -> None:
    if q.strip():
        tokens = [t for t in q.replace("+", " ").replace("、", " ").replace("，", " ").replace(",", " ").split() if t]
        for tok in tokens:
            like = "%" + tok.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
            conds.append(
                """(
                    p.file_name LIKE ? ESCAPE '!' OR p.batch_name LIKE ? ESCAPE '!' OR p.stage LIKE ? ESCAPE '!' OR p.tags LIKE ? ESCAPE '!'
                    OR p.captured_at LIKE ? ESCAPE '!'
                    OR p.id IN (
                        SELECT f.photo_id FROM faces f WHERE f.is_background=0 AND f.person_id IN (
                            SELECT pe.id FROM persons pe WHERE pe.name LIKE ? ESCAPE '!' OR pe.role_tag LIKE ? ESCAPE '!'
                        )
                    )
                )"""
            )
            params.extend([like, like, like, like, like, like, like])


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def vec_to_blob(vec: np.ndarray | None) -> tuple[bytes | None, int]:
    if vec is None or vec.size == 0:
        return None, 0
    arr = np.asarray(vec, dtype=np.float32).reshape(-1)
    return arr.tobytes(), int(arr.size)


def blob_to_vec(blob: bytes | None, dim: int) -> np.ndarray | None:
    if not blob or dim <= 0 or len(blob) != dim * 4:
        return None
    return np.frombuffer(blob, dtype=np.float32).copy()


def _reading(method):
    @wraps(method)
    def guarded(self, *args, **kwargs):
        with self._read_conns_lock:
            if self._closed:
                raise sqlite3.ProgrammingError("Database closed")
            self._reading_count += 1
        try:
            return method(self, *args, **kwargs)
        finally:
            with self._read_conns_lock:
                self._reading_count -= 1
                self._read_conns_lock.notify_all()
    return guarded


class Database:
    def __init__(self, library_dir: Path) -> None:
        self.library_dir = Path(library_dir)
        self.library_dir.mkdir(parents=True, exist_ok=True)
        (self.library_dir / "cache" / "thumbs").mkdir(parents=True, exist_ok=True)
        (self.library_dir / "cache" / "faces").mkdir(parents=True, exist_ok=True)
        self.db_path = self.library_dir / "library.db"
        self._lock = threading.RLock()
        self.visual_lock = threading.Lock()
        self._read_local = threading.local()
        self._tx_local = threading.local()
        self._read_conns_lock = threading.Condition()
        self._reading_count = 0
        self._read_conns: set[sqlite3.Connection] = set()
        self._closed = False
        self.write_seq = 0
        self.cluster_labels: dict[tuple, np.ndarray] = {}
        self.media_hashes: dict[Path, tuple[tuple[int, ...], list]] = {}
        self.visual_cache: dict[Any, Any] = {}
        self._query_cache: dict[str, tuple[tuple[int, int], Any]] = {}
        self._query_cache_lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=15.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(SCHEMA_SQL)
            self._ensure_migrations()
            self._conn.commit()

    def _ensure_migrations(self) -> None:
        photo_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(photos)").fetchall()}
        if "source_signature" not in photo_cols:
            self._conn.execute("ALTER TABLE photos ADD COLUMN source_signature TEXT DEFAULT ''")
        if "archived" not in photo_cols:
            self._conn.execute("ALTER TABLE photos ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")
        person_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(persons)").fetchall()}
        if "manual_cover_face_id" not in person_cols:
            self._conn.execute("ALTER TABLE persons ADD COLUMN manual_cover_face_id TEXT")
        media_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(catalog_media)").fetchall()}
        if "byte_size" not in media_cols:
            self._conn.execute("ALTER TABLE catalog_media ADD COLUMN byte_size INTEGER")
        if "sha256" not in media_cols:
            self._conn.execute("ALTER TABLE catalog_media ADD COLUMN sha256 TEXT")
        pending_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(catalog_pending)").fetchall()}
        if "byte_size" not in pending_cols:
            self._conn.execute("ALTER TABLE catalog_pending ADD COLUMN byte_size INTEGER")
        if "sha256" not in pending_cols:
            self._conn.execute("ALTER TABLE catalog_pending ADD COLUMN sha256 TEXT")
        # Zero-rescan migration: drop ON DELETE CASCADE from photo_visual_sigs so metadata-only
        # reader syncs preserve 100% of locally computed visual search signatures.
        sig_ddl_row = self._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='photo_visual_sigs'"
        ).fetchone()
        if sig_ddl_row and "CASCADE" in str(sig_ddl_row[0]).upper():
            self._conn.execute(
                """CREATE TABLE photo_visual_sigs_v2 (
                    photo_id TEXT PRIMARY KEY,
                    thumb_sig TEXT NOT NULL,
                    phash BLOB NOT NULL,
                    dhash BLOB NOT NULL,
                    vec BLOB NOT NULL
                )"""
            )
            self._conn.execute(
                "INSERT OR IGNORE INTO photo_visual_sigs_v2 SELECT photo_id, thumb_sig, phash, dhash, vec FROM photo_visual_sigs"
            )
            self._conn.execute("DROP TRIGGER IF EXISTS visual_media_changed")
            self._conn.execute("DROP TABLE photo_visual_sigs")
            self._conn.execute("ALTER TABLE photo_visual_sigs_v2 RENAME TO photo_visual_sigs")
            self._conn.execute("""CREATE TRIGGER visual_media_changed AFTER UPDATE OF data ON catalog_media
                WHEN NEW.key LIKE 'thumb-%' BEGIN
                DELETE FROM photo_visual_sigs WHERE photo_id=substr(NEW.key,7);
                END""")
        self._conn.execute("CREATE VIEW IF NOT EXISTS visible_photos AS SELECT * FROM photos WHERE archived=0")
        self._conn.execute("""CREATE VIEW IF NOT EXISTS visible_faces AS
            SELECT f.* FROM faces f JOIN visible_photos p ON p.id=f.photo_id""")
        self._conn.execute("""CREATE VIEW IF NOT EXISTS nas_people AS
            SELECT * FROM persons WHERE id IN (
                SELECT person_id FROM visible_faces WHERE person_id IS NOT NULL AND is_background=0
            )""")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_photo_paths ON photos(jpg_rel_path,raw_rel_path)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_photo_raw_paths ON photos(raw_rel_path)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_faces_person_bg_photo ON faces(person_id, is_background, photo_id)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_faces_photo_bg_person ON faces(photo_id, is_background, person_id)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_face_stats ON faces(photo_id, is_background, person_id, assignment_source, cluster_id)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_visible_ids ON photos(id) WHERE archived=0")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_faces_bg_source_cluster ON faces(is_background, assignment_source, cluster_id)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_photos_archived_captured ON photos(archived, captured_at, file_name, id)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_photos_archived_batch ON photos(archived, batch_name, captured_at)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_photos_archived_scanned ON photos(archived, scanned)")
        self._conn.execute(
            """CREATE INDEX IF NOT EXISTS idx_faces_unassigned_cluster_cover
               ON faces(cluster_id, salience_score DESC, id, photo_id)
               WHERE is_background=0 AND assignment_source='unassigned' AND cluster_id IS NOT NULL"""
        )

    def _in_tx(self) -> bool:
        return bool(getattr(self._tx_local, "depth", 0) > 0)

    def _read_conn(self) -> sqlite3.Connection:
        if self._in_tx():
            return self._conn
        conn: sqlite3.Connection | None = getattr(self._read_local, "conn", None)
        if conn is not None:
            return conn
        uri = f"{self.db_path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, check_same_thread=False, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA cache_size=-16384")
        with self._read_conns_lock:
            if self._closed:
                conn.close()
                raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
            self._read_conns.add(conn)
        self._read_local.conn = conn
        return conn

    def invalidate_read_cache(self) -> None:
        self.write_seq += 1
        with self._query_cache_lock:
            self._query_cache.clear()

    @_reading
    def data_token(self, conn: sqlite3.Connection | None = None) -> tuple[int, int]:
        c = conn or self._read_conn()
        row = c.execute("PRAGMA data_version").fetchone()
        dv = int(row[0]) if row else 0
        return (self.write_seq, dv)

    @_reading
    def cached_query(self, key: str, fn: Any, *, immutable: bool = False) -> Any:
        """Skip copying only for deeply immutable results such as tuples of integer pairs."""
        if self._in_tx():
            return fn(self._conn)
        conn = self._read_conn()
        token = self.data_token(conn)
        with self._query_cache_lock:
            hit = self._query_cache.get(key)
            if hit is not None and hit[0] == token:
                return hit[1] if immutable else deepcopy(hit[1])
        value = fn(conn)
        with self._query_cache_lock:
            # Verify no write raced during computation
            if self.data_token(conn) == token:
                self._query_cache[key] = (token, value if immutable else deepcopy(value))
        return value

    def has_archived_photos(self, conn: sqlite3.Connection | None = None) -> bool:
        if conn is not None:
            return conn.execute("SELECT 1 FROM photos WHERE archived=1 LIMIT 1").fetchone() is not None
        return bool(
            self.cached_query(
                "has_archived",
                lambda c: c.execute("SELECT 1 FROM photos WHERE archived=1 LIMIT 1").fetchone() is not None,
            )
        )

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Serialize writes in a single atomic transaction; nested calls share the outer transaction."""
        with self._lock:
            depth = getattr(self._tx_local, "depth", 0)
            self._tx_local.depth = depth + 1
            started = depth == 0 and not self._conn.in_transaction
            try:
                if started:
                    self._conn.execute("BEGIN IMMEDIATE")
                yield self._conn
                if started:
                    self._conn.commit()
                    self.invalidate_read_cache()
            except BaseException:
                if started and self._conn.in_transaction:
                    self._conn.rollback()
                raise
            finally:
                self._tx_local.depth = depth

    def checkpoint_passive(self) -> tuple[int, int, int] | None:
        """Non-blocking WAL checkpoint; returns (busy, log_frames, checkpointed_frames)."""
        try:
            with self._lock:
                if self._closed or self._conn.in_transaction:
                    return None
                row = self._conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                return (int(row[0]), int(row[1]), int(row[2])) if row else None
        except sqlite3.Error:
            return None

    def close(self) -> None:
        with self._lock:
            with self._read_conns_lock:
                self._closed = True
                self._read_conns_lock.wait_for(lambda: not self._reading_count)
                conns = list(self._read_conns)
                self._read_conns.clear()
            for rc in conns:
                try:
                    rc.close()
                except sqlite3.Error:
                    pass
            try:
                self._read_local.conn = None
            except Exception:
                pass
            self.visual_cache.clear()
            self._conn.close()

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Cursor:
        with self.transaction() as conn:
            return conn.execute(sql, params)

    @_reading
    def fetchall(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        if self._in_tx():
            with self._lock:
                cur = self._conn.execute(sql, params)
                return [dict(r) for r in cur.fetchall()]
        conn = self._read_conn()
        cur = conn.execute(sql, params)
        return [dict(r) for r in cur.fetchall()]

    @_reading
    def fetchone(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        if self._in_tx():
            with self._lock:
                cur = self._conn.execute(sql, params)
                row = cur.fetchone()
                return dict(row) if row is not None else None
        conn = self._read_conn()
        cur = conn.execute(sql, params)
        row = cur.fetchone()
        return dict(row) if row is not None else None

    def photo_exists(self, photo_id: str) -> bool:
        return self.fetchone("SELECT 1 FROM photos WHERE id=?", (photo_id,)) is not None

    def upsert_photo(self, record: dict[str, Any], *, replace_index_path: bool = False) -> None:
        cols = [
            "id", "file_name", "jpg_rel_path", "raw_rel_path", "source_signature",
            "thumb_rel_path", "batch_name", "stage", "tags",
            "captured_at", "width", "height", "dhash",
            "scanned", "use_raw", "created_at",
        ]
        defaults = {
            "jpg_rel_path": "", "raw_rel_path": "", "source_signature": "",
            "thumb_rel_path": "", "batch_name": "",
            "stage": "", "tags": "", "captured_at": "",
            "width": 0, "height": 0, "dhash": "0", "scanned": 0, "use_raw": 0,
        }
        vals = [record[c] if record.get(c) is not None else defaults.get(c) for c in cols]
        placeholders = ",".join("?" for _ in cols)
        updates = ",".join(f"{c}=excluded.{c}" for c in cols if c != "id")
        sql = f"INSERT INTO photos ({','.join(cols)}) VALUES ({placeholders}) ON CONFLICT(id) DO UPDATE SET {updates}"
        with self.transaction() as conn:
            conn.execute(sql, tuple(vals))
            if replace_index_path:
                self._retire_replaced_path(record["id"], record)
                if record.get("variant_digest"):
                    conn.execute("INSERT OR IGNORE INTO nas_variants VALUES (?,?)",
                                 (record["variant_digest"], record["id"]))

    def _retire_replaced_path(self, photo_id: str, fields: dict[str, Any]) -> None:
        for column in ("jpg_rel_path", "raw_rel_path"):
            if fields.get(column):
                self._conn.execute(
                    f"UPDATE photos SET archived=1 WHERE {column}=? AND id!=? AND archived=0",
                    (fields[column], photo_id),
                )

    def update_photo_fields(self, photo_id: str, fields: dict[str, Any], *, replace_index_path: bool = False) -> None:
        if not fields:
            return
        sets = ",".join(f"{k}=?" for k in fields)
        vals = list(fields.values()) + [photo_id]
        with self.transaction() as conn:
            conn.execute(f"UPDATE photos SET {sets} WHERE id=?", tuple(vals))
            if replace_index_path:
                self._retire_replaced_path(photo_id, fields)

    def delete_photo(self, photo_id: str) -> None:
        with self.transaction() as conn:
            conn.execute("DELETE FROM photos WHERE id=?", (photo_id,))
            conn.execute("DELETE FROM photo_visual_sigs WHERE photo_id=?", (photo_id,))

    def insert_faces(self, photo_id: str, faces: list[dict[str, Any]], *, scanned: bool = False) -> None:
        with self.transaction():
            self._conn.execute("DELETE FROM faces WHERE photo_id=?", (photo_id,))
            for f in faces:
                blob, dim = vec_to_blob(f.get("embedding"))
                self._conn.execute(
                    """
                    INSERT INTO faces (
                        id, photo_id, x, y, w, h, landmarks_json,
                        embedding, embedding_dim,
                        det_score, sharpness, salience_score, yaw, pitch,
                        is_background, crop_rel_path, person_id, suggested_person_id,
                        cluster_id, assignment_source, confidence
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        f["id"], photo_id, f["x"], f["y"], f["w"], f["h"],
                        json.dumps(f.get("landmarks", [])),
                        blob, dim,
                        f.get("det_score", 0.0), f.get("sharpness", 0.0),
                        f.get("salience_score", 0.0),
                        f.get("yaw"), f.get("pitch"),
                        1 if f.get("is_background") else 0,
                        f.get("crop_rel_path", ""),
                        f.get("person_id"), f.get("suggested_person_id"),
                        f.get("cluster_id"), f.get("assignment_source", "unassigned"),
                        f.get("confidence", 0.0),
                    ),
                )
            if scanned:
                self._conn.execute("UPDATE photos SET scanned=1 WHERE id=?", (photo_id,))

    def get_or_create_person_in(self, conn: sqlite3.Connection, name: str, role_tag: str = "") -> dict[str, Any]:
        clean = name.strip()
        if not clean:
            raise ValueError("人物姓名不能为空")
        row = conn.execute("SELECT * FROM persons WHERE name=?", (clean,)).fetchone()
        if row is not None:
            existing = dict(row)
            if role_tag and not existing.get("role_tag"):
                conn.execute("UPDATE persons SET role_tag=? WHERE id=?", (role_tag.strip(), existing["id"]))
                existing["role_tag"] = role_tag.strip()
            return existing
        pid = uuid.uuid4().hex[:16]
        conn.execute(
            "INSERT INTO persons (id, name, role_tag, created_at) VALUES (?,?,?,?)",
            (pid, clean, role_tag.strip(), now_iso()),
        )
        return dict(conn.execute("SELECT * FROM persons WHERE id=?", (pid,)).fetchone())  # type: ignore[arg-type]

    def get_or_create_person(self, name: str, role_tag: str = "") -> dict[str, Any]:
        with self.transaction() as conn:
            return self.get_or_create_person_in(conn, name, role_tag)

    def add_feedback_in(self, conn: sqlite3.Connection, face_id: str, person_id: str, feedback_type: str) -> None:
        opposite = "rejected" if feedback_type == "confirmed" else "confirmed"
        conn.execute(
            "DELETE FROM face_feedback WHERE face_id=? AND person_id=? AND feedback_type=?",
            (face_id, person_id, opposite),
        )
        conn.execute(
            """
            INSERT OR REPLACE INTO face_feedback (id, face_id, person_id, feedback_type, created_at)
            VALUES (?,?,?,?,?)
            """,
            (uuid.uuid4().hex[:16], face_id, person_id, feedback_type, now_iso()),
        )

    def add_feedback(self, face_id: str, person_id: str, feedback_type: str) -> None:
        with self.transaction() as conn:
            self.add_feedback_in(conn, face_id, person_id, feedback_type)

    def refresh_person_cover_in(self, conn: sqlite3.Connection, person_id: str) -> str | None:
        """Immediately pick the best visible cover face for one person (honoring manual pin)."""
        manual_row = conn.execute(
            "SELECT manual_cover_face_id FROM persons WHERE id=?",
            (person_id,),
        ).fetchone()
        manual_fid = manual_row[0] if manual_row else None
        if manual_fid:
            ok = conn.execute(
                """SELECT 1 FROM faces f
                   JOIN photos p ON p.id=f.photo_id AND p.archived=0
                   WHERE f.id=? AND f.person_id=? AND f.is_background=0 AND f.crop_rel_path!=''
                   LIMIT 1""",
                (manual_fid, person_id),
            ).fetchone()
            if ok:
                conn.execute(
                    "UPDATE persons SET cover_face_id=? WHERE id=? AND cover_face_id IS NOT ?",
                    (manual_fid, person_id, manual_fid),
                )
                return str(manual_fid)
            conn.execute("UPDATE persons SET manual_cover_face_id=NULL WHERE id=?", (person_id,))
        row = conn.execute(
            """
            SELECT f.id FROM faces f
            JOIN photos p ON p.id=f.photo_id AND p.archived=0
            WHERE f.person_id=? AND f.is_background=0 AND f.crop_rel_path!=''
            ORDER BY CASE WHEN f.assignment_source='manual' THEN 0 ELSE 1 END, f.salience_score DESC
            LIMIT 1
            """,
            (person_id,),
        ).fetchone()
        cover_id = row[0] if row else None
        conn.execute("UPDATE persons SET cover_face_id=? WHERE id=? AND cover_face_id IS NOT ?", (cover_id, person_id, cover_id))
        return cover_id

    def list_batches(self) -> list[dict[str, Any]]:
        return self.fetchall(
            """
            SELECT batch_name, COUNT(*) as count,
                   0 as picked_count,
                   MAX(captured_at) as latest_at
            FROM visible_photos
            GROUP BY batch_name
            ORDER BY latest_at DESC
            """
        )

    def get_faces_for_photos(
        self,
        photo_ids: list[str],
        include_bg: bool = False,
        *,
        analysis: bool = False,
    ) -> dict[str, list[dict[str, Any]]]:
        if not photo_ids:
            return {}
        if len(photo_ids) > 900:
            groups: dict[str, list[dict[str, Any]]] = {}
            for start in range(0, len(photo_ids), 900):
                groups.update(self.get_faces_for_photos(photo_ids[start:start + 900], include_bg, analysis=analysis))
            return groups
        placeholders = ",".join("?" for _ in photo_ids)
        bg_clause = "" if include_bg else "AND f.is_background=0"
        rows = self.fetchall(
            f"""
            SELECT f.id, f.photo_id, f.x, f.y, f.w, f.h,
                   {"f.embedding, f.embedding_dim, f.landmarks_json," if analysis else ""}
                   f.det_score, f.sharpness, f.salience_score, f.yaw, f.pitch, f.is_background,
                   f.crop_rel_path, f.person_id, f.suggested_person_id, f.cluster_id,
                   f.assignment_source, f.confidence,
                   p1.name AS person_name, p2.name AS suggested_person_name
            FROM faces f
            LEFT JOIN persons p1 ON f.person_id = p1.id
            LEFT JOIN persons p2 ON f.suggested_person_id = p2.id
            WHERE f.photo_id IN ({placeholders}) {bg_clause}
            ORDER BY f.x ASC
            """,
            tuple(photo_ids),
        )
        out: dict[str, list[dict[str, Any]]] = {pid: [] for pid in photo_ids}
        for r in rows:
            out[r["photo_id"]].append(r)
        return out
