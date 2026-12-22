from __future__ import annotations

import json
import math
import sqlite3
from copy import deepcopy
from functools import wraps
import threading
import uuid
import weakref
from collections import OrderedDict
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

import numpy as np


SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA foreign_keys=ON;
PRAGMA recursive_triggers=ON;  -- REPLACE must fire the displaced row's FTS delete
PRAGMA busy_timeout=15000;
PRAGMA temp_store=MEMORY;
PRAGMA cache_size=-32768;
PRAGMA mmap_size=536870912;
PRAGMA journal_size_limit=67108864;

CREATE TABLE IF NOT EXISTS photos (
    id TEXT PRIMARY KEY,
    file_name TEXT NOT NULL,
    jpg_rel_path TEXT DEFAULT '',
    raw_rel_path TEXT DEFAULT '',
    rel_dir TEXT NOT NULL DEFAULT '',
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

CREATE INDEX IF NOT EXISTS idx_faces_person ON faces(person_id);
CREATE INDEX IF NOT EXISTS idx_faces_suggested ON faces(suggested_person_id);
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

CREATE TABLE IF NOT EXISTS sync_pushed_photos(photo_id TEXT PRIMARY KEY, sig TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS sync_ops (
    op_id TEXT PRIMARY KEY,
    device_id TEXT NOT NULL,
    local_seq INTEGER NOT NULL,
    base_revision INTEGER NOT NULL DEFAULT 0,
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    operation TEXT NOT NULL,
    before_json TEXT NOT NULL DEFAULT '{}',
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'committed', 'conflict', 'dropped'))
);
CREATE INDEX IF NOT EXISTS idx_sync_ops_status_seq ON sync_ops(status, local_seq);
CREATE INDEX IF NOT EXISTS idx_sync_ops_seq ON sync_ops(local_seq);
CREATE INDEX IF NOT EXISTS idx_sync_ops_entity ON sync_ops(entity_type, entity_id, status);

CREATE TABLE IF NOT EXISTS sync_applied (
    op_id TEXT PRIMARY KEY,
    commit_id TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 0,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_conflicts (
    id TEXT PRIMARY KEY,
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    field_name TEXT NOT NULL DEFAULT '',
    local_op_id TEXT NOT NULL,
    remote_op_id TEXT NOT NULL DEFAULT '',
    base_json TEXT NOT NULL DEFAULT '{}',
    local_json TEXT NOT NULL DEFAULT '{}',
    remote_json TEXT NOT NULL DEFAULT '{}',
    summary TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open', 'resolved')),
    resolution TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sync_conflicts_status ON sync_conflicts(status);

CREATE TABLE IF NOT EXISTS sync_entity_versions (
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(entity_type, entity_id)
);

CREATE TABLE IF NOT EXISTS person_merges (
    source_person_id TEXT PRIMARY KEY,
    target_person_id TEXT NOT NULL,
    merged_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tombstones (
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    deleted_at TEXT NOT NULL,
    commit_id TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(entity_type, entity_id)
);

CREATE TABLE IF NOT EXISTS cluster_rejections (
    rep_face_a TEXT NOT NULL,
    rep_face_b TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(rep_face_a, rep_face_b)
);

CREATE INDEX IF NOT EXISTS idx_reject_b ON cluster_rejections(rep_face_b);
CREATE TABLE IF NOT EXISTS issue_log (
    id TEXT PRIMARY KEY,
    rel_path TEXT NOT NULL UNIQUE,
    file_name TEXT NOT NULL,
    photo_id TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    file_size INTEGER NOT NULL DEFAULT 0,
    mtime_ns INTEGER NOT NULL DEFAULT 0,
    retry_count INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open', 'ignored', 'resolved')),
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_issue_photo ON issue_log(photo_id);
CREATE INDEX IF NOT EXISTS idx_issue_log_status_cat ON issue_log(status, category, last_seen_at DESC);

CREATE TABLE IF NOT EXISTS face_id_aliases (
    alias_face_id TEXT PRIMARY KEY,
    canonical_face_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_face_aliases_canonical ON face_id_aliases(canonical_face_id);

CREATE TABLE IF NOT EXISTS sync_pushed_embeddings (
    face_id TEXT NOT NULL,
    model_fp TEXT NOT NULL,
    PRIMARY KEY(face_id, model_fp)
);

CREATE TABLE IF NOT EXISTS sync_remote_emb_index (
    face_id TEXT NOT NULL,
    model_fp TEXT NOT NULL,
    shard TEXT NOT NULL,
    PRIMARY KEY(face_id, model_fp)
);
CREATE INDEX IF NOT EXISTS idx_sync_remote_emb_shard ON sync_remote_emb_index(model_fp, shard);

CREATE TABLE IF NOT EXISTS sync_pushed_media (
    key TEXT PRIMARY KEY,
    sha256 TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS photo_epoch (
    k INTEGER PRIMARY KEY CHECK(k = 1),
    v INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO photo_epoch(k, v) VALUES (1, 0);
"""


def compute_rel_dir(jpg_rel_path: str = "", raw_rel_path: str = "") -> str:
    """Normalized POSIX parent directory with trailing '/' (or '' for root files) for single-range B-tree scans."""
    rel = (jpg_rel_path or raw_rel_path or "").replace("\\", "/").strip()
    idx = rel.rfind("/")
    return rel[: idx + 1] if idx >= 0 else ""


def add_search_filter(q: str, conds: list[str], params: list[Any], *, use_fts: bool = True) -> None:
    if q.strip():
        tokens = [t for t in q.replace("+", " ").replace("、", " ").replace("，", " ").replace(",", " ").split() if t]
        for tok in tokens:
            like = "%" + tok.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
            if use_fts and len(tok) >= 3:
                fts_phrase = '"' + tok.replace('"', '""') + '"'
                conds.append(
                    """p.id IN (
                        SELECT ph.id FROM photos ph JOIN photos_fts ON photos_fts.rowid = ph.rowid
                        WHERE photos_fts MATCH ?
                        UNION
                        SELECT f.photo_id FROM faces f WHERE f.is_background=0 AND f.person_id IN (
                            SELECT pe.id FROM persons pe WHERE pe.name LIKE ? ESCAPE '!' OR pe.role_tag LIKE ? ESCAPE '!'
                        )
                    )"""
                )
                params.extend([fts_phrase, like, like])
            else:
                conds.append(
                    """(
                        p.file_name LIKE ? ESCAPE '!' OR p.batch_name LIKE ? ESCAPE '!' OR p.stage LIKE ? ESCAPE '!' OR p.tags LIKE ? ESCAPE '!'
                        OR p.captured_at LIKE ? ESCAPE '!' OR p.rel_dir LIKE ? ESCAPE '!'
                        OR p.id IN (
                            SELECT f.photo_id FROM faces f WHERE f.is_background=0 AND f.person_id IN (
                                SELECT pe.id FROM persons pe WHERE pe.name LIKE ? ESCAPE '!' OR pe.role_tag LIKE ? ESCAPE '!'
                            )
                        )
                    )"""
                )
                params.extend([like, like, like, like, like, like, like, like])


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


class _ReadConnGuard:
    __slots__ = ("__weakref__",)


class Database:
    _QUERY_CACHE_MAX = 128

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
        self._read_finalizers: dict[sqlite3.Connection, tuple[weakref.finalize, ...]] = {}
        self._closed = False
        self.write_seq = 0
        self.thumb_write_seq: int = 0
        self._thumb_seq_lock = threading.Lock()
        self.cluster_labels: dict[tuple, np.ndarray] = {}
        self.media_hashes: dict[Path, tuple[tuple[int, ...], list]] = {}
        self.visual_cache: dict[Any, Any] = {}
        self._query_cache: OrderedDict[str, tuple[tuple[int, int], Any]] = OrderedDict()
        self._query_cache_lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=15.0)
        try:
            self._conn.row_factory = sqlite3.Row
            with self._lock:
                # 512-float embeddings plus metadata typically consume >2 KiB each.
                # Choose the page size before WAL creation; never rewrite an existing library.
                is_fresh = self._conn.execute("PRAGMA page_count").fetchone()[0] == 0
                self._is_fresh_db = is_fresh
                if is_fresh:
                    self._conn.execute("PRAGMA page_size=16384")
                self._conn.executescript(SCHEMA_SQL)
                self._conn.execute("""INSERT OR IGNORE INTO sync_pushed_photos
                    SELECT j.key,j.value FROM nas_state n, json_each(CASE WHEN json_valid(n.value) THEN n.value ELSE '{}' END) j
                    WHERE n.key='sync_v3_pushed_photos' AND j.type='text'""")
                self._conn.execute("DELETE FROM nas_state WHERE key='sync_v3_pushed_photos'")
                self._ensure_migrations()
                self._conn.commit()
                self._optimize()
        except BaseException:
            self._conn.close()
            raise

    def _optimize(self) -> None:
        # Include rarely accessed tables on fresh connections. Limit sampling on
        # SQLite versions before 3.46 which do not bound optimize automatically.
        try:
            self._conn.execute("PRAGMA analysis_limit=1000")
            self._conn.execute("PRAGMA optimize=0x10002").fetchall()
        except sqlite3.Error:
            # Optional statistics maintenance cannot block shutdown.
            pass

    def _ensure_migrations(self) -> None:
        photo_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(photos)").fetchall()}
        if "source_signature" not in photo_cols:
            self._conn.execute("ALTER TABLE photos ADD COLUMN source_signature TEXT DEFAULT ''")
        if "archived" not in photo_cols:
            self._conn.execute("ALTER TABLE photos ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")
        added_rel_dir = False
        if "rel_dir" not in photo_cols:
            self._conn.execute("ALTER TABLE photos ADD COLUMN rel_dir TEXT NOT NULL DEFAULT ''")
            added_rel_dir = True
        person_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(persons)").fetchall()}
        if "manual_cover_face_id" not in person_cols:
            self._conn.execute("ALTER TABLE persons ADD COLUMN manual_cover_face_id TEXT")
        face_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(faces)").fetchall()}
        if "hidden_at" not in face_cols:
            self._conn.execute("ALTER TABLE faces ADD COLUMN hidden_at TEXT DEFAULT ''")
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
        spe_info = self._conn.execute("PRAGMA table_info(sync_pushed_embeddings)").fetchall()
        spe_pks = [r[1] for r in sorted((r for r in spe_info if r[5] > 0), key=lambda r: r[5])]
        if spe_info and spe_pks != ["face_id", "model_fp"]:
            self._conn.execute(
                """CREATE TABLE sync_pushed_embeddings_v2 (
                    face_id TEXT NOT NULL,
                    model_fp TEXT NOT NULL,
                    PRIMARY KEY(face_id, model_fp)
                )"""
            )
            self._conn.execute(
                "INSERT OR IGNORE INTO sync_pushed_embeddings_v2(face_id, model_fp) SELECT face_id, model_fp FROM sync_pushed_embeddings"
            )
            self._conn.execute("DROP TABLE sync_pushed_embeddings")
            self._conn.execute("ALTER TABLE sync_pushed_embeddings_v2 RENAME TO sync_pushed_embeddings")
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
        for idx_name, col_name in (("idx_faces_person", "person_id"), ("idx_faces_suggested", "suggested_person_id")):
            idx_row = self._conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' AND name=?",
                (idx_name,),
            ).fetchone()
            if idx_row and idx_row[0] and "WHERE" in str(idx_row[0]).upper():
                self._conn.execute(f"DROP INDEX IF EXISTS {idx_name}")
            self._conn.execute(f"CREATE INDEX IF NOT EXISTS {idx_name} ON faces({col_name})")
        self._conn.execute(
            """CREATE INDEX IF NOT EXISTS idx_faces_person_bg_photo
               ON faces(person_id, is_background, photo_id, assignment_source)
               WHERE person_id IS NOT NULL AND is_background=0"""
        )
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_face_stats ON faces(photo_id, is_background, person_id, assignment_source, cluster_id)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_visible_ids ON photos(id, captured_at, file_name) WHERE archived=0")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_faces_bg_source_cluster ON faces(is_background, assignment_source, cluster_id)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_photos_archived_captured ON photos(archived, captured_at, file_name, id)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_photos_archived_batch ON photos(archived, batch_name, captured_at)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_photos_archived_scanned ON photos(archived, scanned)")
        self._conn.execute(
            """CREATE INDEX IF NOT EXISTS idx_faces_unassigned_cluster_cover
               ON faces(cluster_id, salience_score DESC, id, photo_id)
               WHERE is_background=0 AND assignment_source='unassigned' AND cluster_id IS NOT NULL"""
        )
        self._conn.execute(
            """CREATE INDEX IF NOT EXISTS idx_faces_background_order
               ON faces(is_background, salience_score DESC, id, photo_id)
               WHERE is_background=1"""
        )
        self._conn.execute(
            """CREATE INDEX IF NOT EXISTS idx_faces_background_recent
               ON faces(is_background, hidden_at DESC, salience_score DESC, id, photo_id)
               WHERE is_background=1"""
        )
        self._conn.execute(
            """CREATE INDEX IF NOT EXISTS idx_faces_suggested_conf
               ON faces(assignment_source, confidence DESC, id)
               WHERE is_background=0 AND assignment_source='suggested'"""
        )
        self._conn.execute(
            """CREATE INDEX IF NOT EXISTS idx_faces_person_source_conf
               ON faces(person_id, is_background, assignment_source, confidence ASC, id, photo_id)
               WHERE person_id IS NOT NULL AND is_background=0"""
        )
        self._conn.execute(
            """CREATE INDEX IF NOT EXISTS idx_faces_person_cover_pick
               ON faces(person_id, assignment_source, salience_score DESC, id, photo_id)
               WHERE person_id IS NOT NULL AND is_background=0 AND crop_rel_path != ''"""
        )
        self._conn.execute(
            """CREATE INDEX IF NOT EXISTS idx_faces_fg_missing_emb
               ON faces(id, photo_id)
               WHERE is_background=0 AND (embedding IS NULL OR embedding_dim <= 0)"""
        )
        # Drop obsolete review indexes and strict prefixes only after replacements
        # exist. idx_faces_bg is intentional: learning streams in rowid order.
        for obsolete in ("idx_faces_bg_salience", "idx_faces_background_review",
                         "idx_faces_photo", "idx_faces_photo_bg_person",
                         "idx_feedback_face", "idx_photos_captured", "idx_photos_batch",
                         "idx_faces_cluster"):
            self._conn.execute(f"DROP INDEX IF EXISTS {obsolete}")
        mig_v3_row = self._conn.execute("SELECT value FROM nas_state WHERE key='schema_mig_v3'").fetchone()
        if not (mig_v3_row and mig_v3_row[0] == "1"):
            if not getattr(self, "_is_fresh_db", False):
                # Upgrade pre-v3 non-covering indexes in place on existing production libraries
                self._conn.execute("DROP INDEX IF EXISTS idx_faces_person_bg_photo")
                self._conn.execute(
                    """CREATE INDEX idx_faces_person_bg_photo
                       ON faces(person_id, is_background, photo_id, assignment_source)
                       WHERE person_id IS NOT NULL AND is_background=0"""
                )
                self._conn.execute("DROP INDEX IF EXISTS idx_faces_person_source_conf")
                self._conn.execute(
                    """CREATE INDEX idx_faces_person_source_conf
                       ON faces(person_id, is_background, assignment_source, confidence ASC, id, photo_id)
                       WHERE person_id IS NOT NULL AND is_background=0"""
                )
                self._conn.execute("DROP INDEX IF EXISTS idx_visible_ids")
                self._conn.execute(
                    "CREATE INDEX idx_visible_ids ON photos(id, captured_at, file_name) WHERE archived=0"
                )
            self._conn.execute("INSERT OR REPLACE INTO nas_state(key, value) VALUES ('schema_mig_v3', '1')")
        self._conn.executescript(
            """
            CREATE TRIGGER IF NOT EXISTS photos_epoch_ai AFTER INSERT ON photos BEGIN
                UPDATE photo_epoch SET v = v + 1 WHERE k = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS photos_epoch_ad AFTER DELETE ON photos BEGIN
                UPDATE photo_epoch SET v = v + 1 WHERE k = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS photos_epoch_au AFTER UPDATE OF archived, thumb_rel_path, rel_dir ON photos BEGIN
                UPDATE photo_epoch SET v = v + 1 WHERE k = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS media_epoch_ai AFTER INSERT ON catalog_media
            WHEN NEW.key LIKE 'thumb-%' BEGIN
                UPDATE photo_epoch SET v = v + 1 WHERE k = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS media_epoch_au AFTER UPDATE OF data ON catalog_media
            WHEN NEW.key LIKE 'thumb-%' BEGIN
                UPDATE photo_epoch SET v = v + 1 WHERE k = 1;
            END;
            CREATE TRIGGER IF NOT EXISTS media_epoch_ad AFTER DELETE ON catalog_media
            WHEN OLD.key LIKE 'thumb-%' BEGIN
                UPDATE photo_epoch SET v = v + 1 WHERE k = 1;
            END;
            """
        )
        mig_row = self._conn.execute("SELECT value FROM nas_state WHERE key='schema_mig_v2'").fetchone()
        mig_v2_done = bool(mig_row and mig_row[0] == "1")
        fts_exists = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='photos_fts'"
        ).fetchone()
        # Zero-rescan backfill for normalized rel_dir (500k-scale folder filtering & directory_counts)
        if added_rel_dir or not mig_v2_done:
            need_rel_backfill = added_rel_dir or (
                self._conn.execute(
                    """SELECT 1 FROM photos
                       WHERE rel_dir='' AND (
                           instr(jpg_rel_path, '/') > 0 OR instr(jpg_rel_path, char(92)) > 0
                           OR instr(raw_rel_path, '/') > 0 OR instr(raw_rel_path, char(92)) > 0
                       ) LIMIT 1"""
                ).fetchone()
                is not None
            )
            if need_rel_backfill:
                cur = self._conn.execute(
                    """SELECT id, jpg_rel_path, raw_rel_path FROM photos
                       WHERE rel_dir='' AND (
                           instr(jpg_rel_path, '/') > 0 OR instr(jpg_rel_path, char(92)) > 0
                           OR instr(raw_rel_path, '/') > 0 OR instr(raw_rel_path, char(92)) > 0
                       )"""
                )
                while True:
                    batch = cur.fetchmany(5000)
                    if not batch:
                        break
                    updates = [
                        (compute_rel_dir(r[1] or "", r[2] or ""), r[0])
                        for r in batch
                    ]
                    self._conn.executemany("UPDATE photos SET rel_dir=? WHERE id=?", updates)
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_photos_archived_reldir ON photos(archived, rel_dir COLLATE NOCASE, captured_at, file_name, id)"
        )
        # Apply the FTS change before any nested directory correction. SQLite
        # does not guarantee ordering between separate AFTER triggers.
        if not mig_v2_done or not fts_exists:
            self._conn.executescript(
                """
                BEGIN IMMEDIATE;
                DROP TRIGGER IF EXISTS photos_reldir_ai;
                DROP TRIGGER IF EXISTS photos_reldir_au;
                DROP TRIGGER IF EXISTS photos_fts_ai;
                DROP TRIGGER IF EXISTS photos_fts_au;
                CREATE VIRTUAL TABLE IF NOT EXISTS photos_fts USING fts5(
                    file_name,
                    batch_name,
                    stage,
                    tags,
                    captured_at,
                    rel_dir,
                    content='photos',
                    content_rowid='rowid',
                    tokenize='trigram'
                );

                CREATE TRIGGER IF NOT EXISTS photos_fts_ai AFTER INSERT ON photos BEGIN
                    INSERT INTO photos_fts(rowid, file_name, batch_name, stage, tags, captured_at, rel_dir)
                    VALUES (NEW.rowid, NEW.file_name, NEW.batch_name, NEW.stage, NEW.tags, NEW.captured_at, NEW.rel_dir);
                    UPDATE photos SET rel_dir = (
                        WITH RECURSIVE s(p, r) AS (
                            SELECT '', replace(coalesce(nullif(NEW.jpg_rel_path, ''), NEW.raw_rel_path, ''), char(92), '/')
                            UNION ALL
                            SELECT p || substr(r, 1, instr(r, '/')), substr(r, instr(r, '/') + 1)
                            FROM s WHERE instr(r, '/') > 0
                        )
                        SELECT p FROM s WHERE instr(r, '/') = 0 LIMIT 1
                    ) WHERE id = NEW.id AND NEW.rel_dir = '' AND (
                        instr(NEW.jpg_rel_path, '/') OR instr(NEW.jpg_rel_path, char(92))
                        OR instr(NEW.raw_rel_path, '/') OR instr(NEW.raw_rel_path, char(92))
                    );
                END;

                CREATE TRIGGER IF NOT EXISTS photos_fts_ad AFTER DELETE ON photos BEGIN
                    INSERT INTO photos_fts(photos_fts, rowid, file_name, batch_name, stage, tags, captured_at, rel_dir)
                    VALUES ('delete', OLD.rowid, OLD.file_name, OLD.batch_name, OLD.stage, OLD.tags, OLD.captured_at, OLD.rel_dir);
                END;

                CREATE TRIGGER IF NOT EXISTS photos_fts_au AFTER UPDATE OF file_name, batch_name, stage, tags, captured_at, rel_dir,
                    jpg_rel_path, raw_rel_path ON photos BEGIN
                    INSERT INTO photos_fts(photos_fts, rowid, file_name, batch_name, stage, tags, captured_at, rel_dir)
                    VALUES ('delete', OLD.rowid, OLD.file_name, OLD.batch_name, OLD.stage, OLD.tags, OLD.captured_at, OLD.rel_dir);
                    INSERT INTO photos_fts(rowid, file_name, batch_name, stage, tags, captured_at, rel_dir)
                    VALUES (NEW.rowid, NEW.file_name, NEW.batch_name, NEW.stage, NEW.tags, NEW.captured_at, NEW.rel_dir);
                    UPDATE photos SET rel_dir = (
                        WITH RECURSIVE s(p, r) AS (
                            SELECT '', replace(coalesce(nullif(NEW.jpg_rel_path, ''), NEW.raw_rel_path, ''), char(92), '/')
                            UNION ALL
                            SELECT p || substr(r, 1, instr(r, '/')), substr(r, instr(r, '/') + 1)
                            FROM s WHERE instr(r, '/') > 0
                        )
                        SELECT p FROM s WHERE instr(r, '/') = 0 LIMIT 1
                    ) WHERE id = NEW.id AND NEW.rel_dir = OLD.rel_dir AND (
                        OLD.jpg_rel_path IS NOT NEW.jpg_rel_path OR OLD.raw_rel_path IS NOT NEW.raw_rel_path
                    );
                END;
                """
            )
            fts_built = self._conn.execute("SELECT value FROM nas_state WHERE key='fts5_v2_built'").fetchone()
            if not fts_exists or not fts_built or fts_built[0] != "1":
                self._conn.execute("INSERT INTO photos_fts(photos_fts) VALUES('rebuild')")
                self._conn.execute("INSERT OR REPLACE INTO nas_state(key, value) VALUES ('fts5_v2_built', '1')")
            self._conn.execute("INSERT OR REPLACE INTO nas_state(key, value) VALUES ('schema_mig_v2', '1')")

    @property
    def is_closed(self) -> bool:
        return self._closed

    def bump_thumb_write_seq(self) -> int:
        with self._thumb_seq_lock:
            self.thumb_write_seq += 1
            return self.thumb_write_seq

    def _reap_read_conn(self, conn: sqlite3.Connection) -> None:
        with self._read_conns_lock:
            removed = conn in self._read_conns
            self._read_conns.discard(conn)
            fins = self._read_finalizers.pop(conn, ())
        for fin in fins:
            fin.detach()
        if removed:
            try:
                conn.close()
            except sqlite3.Error:
                pass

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
        conn.execute("PRAGMA mmap_size=536870912")
        guard = _ReadConnGuard()
        with self._read_conns_lock:
            if self._closed:
                conn.close()
                raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
            self._read_conns.add(conn)
            fins: list[weakref.finalize] = []
            for target in (guard, threading.current_thread()):
                try:
                    fin = weakref.finalize(target, self._reap_read_conn, conn)
                    fin.atexit = False
                    fins.append(fin)
                except TypeError:
                    pass
            self._read_finalizers[conn] = tuple(fins)
        self._read_local.conn = conn
        self._read_local.guard = guard
        return conn

    def invalidate_read_cache(self) -> None:
        with self._query_cache_lock:
            self.write_seq += 1
            self._query_cache.clear()

    @_reading
    def data_token(self, conn: sqlite3.Connection | None = None) -> tuple[int, int]:
        with self._query_cache_lock:
            return (self.write_seq, 0)

    @_reading
    def photo_data_token(self) -> int:
        conn = self._conn if self._in_tx() else self._read_conn()
        row = conn.execute("SELECT v FROM photo_epoch WHERE k=1").fetchone()
        return int(row[0]) if row else 0

    @_reading
    def read_query(self, fn):
        return fn(self._read_conn())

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
                self._query_cache.move_to_end(key)
                return hit[1] if immutable else deepcopy(hit[1])
        value = fn(conn)
        with self._query_cache_lock:
            # Verify no write raced during computation
            if self.data_token(conn) == token:
                self._query_cache[key] = (token, value if immutable else deepcopy(value))
                self._query_cache.move_to_end(key)
                while len(self._query_cache) > self._QUERY_CACHE_MAX:
                    self._query_cache.popitem(last=False)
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
                self._optimize()
                row = self._conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                return (int(row[0]), int(row[1]), int(row[2])) if row else None
        except sqlite3.Error:
            return None

    def close(self) -> None:
        with self._read_conns_lock:
            already_closed = self._closed
            self._closed = True
        with self.visual_lock:
            self.visual_cache.clear()
        with self._lock:
            with self._read_conns_lock:
                self._read_conns_lock.wait_for(lambda: not self._reading_count)
                conns = list(self._read_conns)
                self._read_conns.clear()
                for fins in list(self._read_finalizers.values()):
                    for fin in fins:
                        fin.detach()
                self._read_finalizers.clear()
            for rc in conns:
                try:
                    rc.close()
                except sqlite3.Error:
                    pass
            try:
                self._read_local.conn = None
                self._read_local.guard = None
            except Exception:
                pass
            try:
                from .services.media_store import close_pack_index
                close_pack_index(self.library_dir)
            except Exception:
                pass
            if not already_closed and self.write_seq:
                self._optimize()
            try:
                self._conn.close()
            except sqlite3.Error:
                pass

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
            "id", "file_name", "jpg_rel_path", "raw_rel_path", "rel_dir", "source_signature",
            "thumb_rel_path", "batch_name", "stage", "tags",
            "captured_at", "width", "height", "dhash",
            "scanned", "use_raw", "created_at",
        ]
        jpg_rel = record.get("jpg_rel_path") or ""
        raw_rel = record.get("raw_rel_path") or ""
        record = dict(record, rel_dir=compute_rel_dir(jpg_rel, raw_rel))
        defaults = {
            "jpg_rel_path": "", "raw_rel_path": "",
            "source_signature": "",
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
            conn.execute("DELETE FROM tombstones WHERE entity_type='photo' AND entity_id=?", (record["id"],))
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
        with self.transaction() as conn:
            if "jpg_rel_path" in fields or "raw_rel_path" in fields:
                paths = fields
                if "jpg_rel_path" not in fields or "raw_rel_path" not in fields:
                    old = conn.execute(
                        "SELECT jpg_rel_path, raw_rel_path FROM photos WHERE id=?", (photo_id,)
                    ).fetchone()
                    if not old:
                        return
                    paths = {**dict(old), **fields}
                fields = dict(fields, rel_dir=compute_rel_dir(paths["jpg_rel_path"], paths["raw_rel_path"]))
            sets = ",".join(f"{k}=?" for k in fields)
            vals = list(fields.values()) + [photo_id]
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
        # Fast O(log N) covering lookup on idx_faces_person_cover_pick (manual first, then auto/other)
        row = conn.execute(
            """
            SELECT f.id FROM faces f INDEXED BY idx_faces_person_cover_pick
            CROSS JOIN photos p INDEXED BY idx_visible_ids ON p.id=f.photo_id AND p.archived=0
            WHERE f.person_id=? AND f.is_background=0 AND f.crop_rel_path!='' AND f.assignment_source='manual'
            ORDER BY f.salience_score DESC, f.id ASC
            LIMIT 1
            """,
            (person_id,),
        ).fetchone()
        if row is None:
            row = conn.execute(
                """
                SELECT f.id FROM faces f INDEXED BY idx_faces_person_cover_pick
                CROSS JOIN photos p INDEXED BY idx_visible_ids ON p.id=f.photo_id AND p.archived=0
                WHERE f.person_id=? AND f.is_background=0 AND f.crop_rel_path!='' AND f.assignment_source='auto'
                ORDER BY f.salience_score DESC, f.id ASC
                LIMIT 1
                """,
                (person_id,),
            ).fetchone()
        if row is None:
            row = conn.execute(
                """
                SELECT f.id FROM faces f INDEXED BY idx_faces_person_cover_pick
                CROSS JOIN photos p INDEXED BY idx_visible_ids ON p.id=f.photo_id AND p.archived=0
                WHERE f.person_id=? AND f.is_background=0 AND f.crop_rel_path!=''
                ORDER BY f.salience_score DESC, f.id ASC
                LIMIT 1
                """,
                (person_id,),
            ).fetchone()
        cover_id = row[0] if row else None
        conn.execute("UPDATE persons SET cover_face_id=? WHERE id=? AND cover_face_id IS NOT ?", (cover_id, person_id, cover_id))
        return cover_id

    def get_state(self, key: str, default: str = "") -> str:
        row = self.fetchone("SELECT value FROM nas_state WHERE key=?", (key,))
        return str(row["value"]) if row and row.get("value") is not None else default

    def set_state_in(self, conn: sqlite3.Connection, key: str, value: str) -> None:
        conn.execute("INSERT OR REPLACE INTO nas_state(key,value) VALUES (?,?)", (key, value))

    def sync_base_revision_in(self, conn: sqlite3.Connection) -> int:
        row = conn.execute("SELECT value FROM nas_state WHERE key='sync_v3_revision'").fetchone()
        try:
            return int(row[0]) if row else 0
        except (TypeError, ValueError):
            return 0

    def sync_base_revision(self) -> int:
        try:
            return int(self.get_state("sync_v3_revision", "0") or 0)
        except (TypeError, ValueError):
            return 0

    def record_op_in(
        self,
        conn: sqlite3.Connection,
        *,
        device_id: str,
        entity_type: str,
        entity_id: str,
        operation: str,
        payload: dict[str, Any],
        before: dict[str, Any] | None = None,
    ) -> str:
        """Record a local user mutation inside the SAME SQLite transaction as the business change."""
        seq_row = conn.execute("SELECT COALESCE(MAX(local_seq), 0) + 1 FROM sync_ops").fetchone()
        next_seq = int(seq_row[0]) if seq_row else 1
        base_rev = self.sync_base_revision_in(conn)
        op_id = uuid.uuid4().hex
        conn.execute(
            """INSERT INTO sync_ops
               (op_id, device_id, local_seq, base_revision, entity_type, entity_id,
                operation, before_json, payload_json, created_at, status)
               VALUES (?,?,?,?,?,?,?,?,?,?, 'pending')""",
            (
                op_id,
                device_id or "local",
                next_seq,
                base_rev,
                entity_type,
                entity_id,
                operation,
                json.dumps(before or {}, ensure_ascii=False, separators=(",", ":")),
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                now_iso(),
            ),
        )
        return op_id

    def pending_ops_count(self) -> int:
        row = self.fetchone("SELECT COUNT(*) AS c FROM sync_ops WHERE status='pending'")
        return int(row["c"]) if row else 0

    def open_conflicts_count(self) -> int:
        row = self.fetchone("SELECT COUNT(*) AS c FROM sync_conflicts WHERE status='open'")
        return int(row["c"]) if row else 0

    def open_issues_count(self) -> int:
        row = self.fetchone("SELECT COUNT(*) AS c FROM issue_log WHERE status='open'")
        return int(row["c"]) if row else 0

    def record_issue(
        self,
        rel_path: str,
        file_name: str,
        category: str,
        detail: str,
        *,
        photo_id: str = "",
        file_size: int = 0,
        mtime_ns: int = 0,
        retry: bool = True,
    ) -> dict[str, Any]:
        """Upsert a persistent issue_log row by POSIX rel_path (preserves 'ignored' unless file changed)."""
        clean_rel = rel_path.replace("\\", "/").strip()
        if not clean_rel:
            clean_rel = file_name.strip() or f"unknown-{uuid.uuid4().hex[:8]}"
        now = now_iso()
        with self.transaction() as conn:
            existing = conn.execute("SELECT * FROM issue_log WHERE rel_path=?", (clean_rel,)).fetchone()
            if existing:
                file_changed = (
                    (mtime_ns > 0 and existing["mtime_ns"] != mtime_ns)
                    or (file_size > 0 and existing["file_size"] != file_size)
                )
                next_status = "open" if (existing["status"] == "resolved" or file_changed) else existing["status"]
                conn.execute(
                    """UPDATE issue_log
                       SET file_name=?, photo_id=?, category=?, detail=?, file_size=?, mtime_ns=?,
                           retry_count=retry_count+?, status=?, last_seen_at=?
                       WHERE id=?""",
                    (
                        file_name or existing["file_name"],
                        photo_id or existing["photo_id"],
                        category,
                        detail[:1000],
                        int(file_size),
                        int(mtime_ns or existing["mtime_ns"]),
                        int(retry), next_status,
                        now,
                        existing["id"],
                    ),
                )
                row = conn.execute("SELECT * FROM issue_log WHERE id=?", (existing["id"],)).fetchone()
                return dict(row)
            iid = uuid.uuid4().hex[:16]
            conn.execute(
                """INSERT INTO issue_log
                   (id, rel_path, file_name, photo_id, category, detail, file_size, mtime_ns,
                    retry_count, status, first_seen_at, last_seen_at)
                   VALUES (?,?,?,?,?,?,?,?, 0, 'open', ?, ?)""",
                (iid, clean_rel, file_name, photo_id, category, detail[:1000], int(file_size), int(mtime_ns), now, now),
            )
            row = conn.execute("SELECT * FROM issue_log WHERE id=?", (iid,)).fetchone()
            return dict(row)

    def resolve_issue(self, *, rel_path: str = "", photo_id: str = "", import_only: bool = False) -> int:
        clean_rel = rel_path.replace("\\", "/").strip()
        if not clean_rel and not photo_id:
            return 0
        if not self.fetchone("SELECT 1 FROM issue_log WHERE (rel_path=? OR photo_id=?) AND status!='resolved' LIMIT 1",
                             (clean_rel, photo_id or None)):
            return 0
        now = now_iso()
        with self.transaction() as conn:
            if import_only:
                cur = conn.execute(
                    "UPDATE issue_log SET status='resolved', last_seen_at=? WHERE status!='resolved' AND rel_path=? AND photo_id=''",
                    (now, clean_rel),
                )
                return cur.rowcount
            if clean_rel and photo_id:
                cur = conn.execute(
                    "UPDATE issue_log SET status='resolved', last_seen_at=? WHERE status!='resolved' AND (rel_path=? OR photo_id=?)",
                    (now, clean_rel, photo_id),
                )
            elif clean_rel:
                cur = conn.execute(
                    "UPDATE issue_log SET status='resolved', last_seen_at=? WHERE status!='resolved' AND rel_path=?",
                    (now, clean_rel),
                )
            else:
                cur = conn.execute(
                    "UPDATE issue_log SET status='resolved', last_seen_at=? WHERE status!='resolved' AND photo_id=?",
                    (now, photo_id),
                )
            return int(cur.rowcount or 0)

    def set_issue_status(self, issue_id: str, status: str) -> dict[str, Any]:
        if status not in ("open", "ignored", "resolved"):
            raise ValueError("无效的问题状态")
        with self.transaction() as conn:
            cur = conn.execute("UPDATE issue_log SET status=?, last_seen_at=? WHERE id=?", (status, now_iso(), issue_id))
            if cur.rowcount == 0:
                raise KeyError("问题记录不存在")
            row = conn.execute("SELECT * FROM issue_log WHERE id=?", (issue_id,)).fetchone()
            return dict(row)

    def issue_summary(self) -> dict[str, Any]:
        rows = self.fetchall("SELECT status, category, COUNT(*) AS c FROM issue_log GROUP BY status, category")
        by_status = {"open": 0, "ignored": 0, "resolved": 0}
        by_category: dict[str, int] = {}
        for r in rows:
            st = r["status"]
            cnt = int(r["c"])
            by_status[st] = by_status.get(st, 0) + cnt
            if st == "open":
                cat = r["category"]
                by_category[cat] = by_category.get(cat, 0) + cnt
        return {
            "open": by_status["open"],
            "ignored": by_status["ignored"],
            "resolved": by_status["resolved"],
            "total": sum(by_status.values()),
            "by_category": by_category,
        }

    def list_issues(
        self,
        *,
        status: str = "open",
        category: str = "",
        q: str = "",
        limit: int = 200,
        offset: int = 0,
    ) -> dict[str, Any]:
        conds = ["1=1"]
        params: list[Any] = []
        if status and status != "all":
            conds.append("status=?")
            params.append(status)
        if category:
            conds.append("category=?")
            params.append(category)
        if q.strip():
            like = "%" + q.strip().replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
            conds.append("(rel_path LIKE ? ESCAPE '!' OR file_name LIKE ? ESCAPE '!' OR detail LIKE ? ESCAPE '!')")
            params.extend([like, like, like])
        where = " AND ".join(conds)
        total = int((self.fetchone(f"SELECT COUNT(*) AS c FROM issue_log WHERE {where}", tuple(params)) or {"c": 0})["c"])
        items = self.fetchall(
            f"SELECT * FROM issue_log WHERE {where} ORDER BY last_seen_at DESC, rel_path ASC LIMIT ? OFFSET ?",
            (*params, max(1, min(limit, 2000)), max(0, offset)),
        )
        return {"total": total, "items": items, "summary": self.issue_summary()}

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

    def get_face_summaries_for_photos(
        self,
        photo_ids: list[str],
    ) -> dict[str, tuple[int, list[str]]]:
        """Covering-index-only summary returning {photo_id: (fg_face_count, sorted_person_names)} with ZERO faces heap seeks."""
        if not photo_ids:
            return {}

        def _query(conn: sqlite3.Connection) -> dict[str, tuple[int, list[str]]]:
            cur = conn.cursor()
            cur.row_factory = None
            counts: dict[str, int] = {pid: 0 for pid in photo_ids}
            pids_by_photo: dict[str, set[str]] = {}
            distinct_person_ids: set[str] = set()
            unique_pids = list(dict.fromkeys(photo_ids))
            for start in range(0, len(unique_pids), 900):
                chunk = unique_pids[start:start + 900]
                placeholders = ",".join("?" for _ in chunk)
                raw = cur.execute(
                    f"""
                    SELECT f.photo_id, f.person_id, COUNT(*)
                    FROM faces f INDEXED BY idx_face_stats
                    WHERE f.photo_id IN ({placeholders}) AND f.is_background=0
                    GROUP BY f.photo_id, f.person_id
                    """,
                    tuple(chunk),
                ).fetchall()
                for photo_id, person_id, cnt in raw:
                    counts[photo_id] = counts.get(photo_id, 0) + int(cnt or 0)
                    if person_id:
                        distinct_person_ids.add(person_id)
                        pids_by_photo.setdefault(photo_id, set()).add(person_id)
            name_map: dict[str, str] = {}
            if distinct_person_ids:
                p_list = list(distinct_person_ids)
                for s in range(0, len(p_list), 900):
                    chunk = p_list[s:s + 900]
                    pph = ",".join("?" for _ in chunk)
                    for pid, pname in cur.execute(f"SELECT id, name FROM persons WHERE id IN ({pph})", tuple(chunk)):
                        if pname:
                            name_map[pid] = pname
            out: dict[str, tuple[int, list[str]]] = {}
            for photo_id in photo_ids:
                names = sorted({name_map[p] for p in pids_by_photo.get(photo_id, ()) if p in name_map})
                out[photo_id] = (counts.get(photo_id, 0), names)
            return out

        return self.read_query(_query)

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
        # For group photos (>=3 faces), sort spatially row-by-row (top->bottom, left->right within each row)
        for pid, flist in out.items():
            if len(flist) >= 3:
                out[pid] = sort_faces_by_rows(flist)
        return out


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None:
        return default
    try:
        f = float(val)
    except (TypeError, ValueError):
        return default
    return f if math.isfinite(f) else default


def sort_faces_by_rows(faces: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Adaptive row-by-row spatial ordering (top->bottom rows, left->right within each row) for group photos."""
    if len(faces) < 3:
        return sorted(faces, key=lambda f: (_safe_float(f.get("x"), 0.0), _safe_float(f.get("y"), 0.0)))
    heights = sorted(max(0.01, _safe_float(f.get("h"), 0.05)) for f in faces)
    med_h = heights[len(heights) // 2]
    row_tol = max(0.035, med_h * 0.65)
    max_row_spread = row_tol * 1.4

    def _cy(f: dict[str, Any]) -> float:
        return _safe_float(f.get("y"), 0.0) + max(0.0, _safe_float(f.get("h"), 0.0)) * 0.5

    by_y = sorted(faces, key=lambda f: (_cy(f), _safe_float(f.get("x"), 0.0)))
    rows: list[tuple[float, float, list[dict[str, Any]]]] = []
    for f in by_y:
        cy = _cy(f)
        if rows and abs(cy - rows[-1][1]) <= row_tol and (cy - rows[-1][0]) <= max_row_spread:
            row_start_y, _, grp = rows[-1]
            grp.append(f)
            avg_y = sum(_cy(x) for x in grp) / len(grp)
            rows[-1] = (row_start_y, avg_y, grp)
        else:
            rows.append((cy, cy, [f]))
    ordered: list[dict[str, Any]] = []
    for _, _, grp in rows:
        grp.sort(key=lambda f: (_safe_float(f.get("x"), 0.0), _safe_float(f.get("y"), 0.0)))
        ordered.extend(grp)
    return ordered
