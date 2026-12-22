"""Local-only recovery when an immutable v3 history has been rewound."""
from __future__ import annotations

import sqlite3
import uuid
from contextlib import closing
from pathlib import Path


def needs_recovery(db, manifest) -> bool:
    """Only the same catalog can replace a known local branch."""
    revision = db.sync_base_revision()
    if not manifest:
        if revision:
            raise ValueError("NAS v3 清单缺失。已保留本机索引，请检查共享目录和网络连接")
        return False
    history = manifest.get("history") or []
    if (not history or not manifest.get("catalog_id") or not manifest.get("commit_id")
            or any(not isinstance(h, dict) or h.get("revision") != i or not h.get("commit_id")
                   or not h.get("file") for i, h in enumerate(history, 1))
            or history[-1]["revision"] != manifest["revision"]
            or history[-1]["commit_id"] != manifest["commit_id"]
            or history[-1]["file"] != manifest.get("revision_file")):
        raise ValueError("NAS 同步版本链校验失败，已保留本机索引")
    if not revision:
        return False
    if db.get_state("sync_v3_catalog_id", "") != manifest["catalog_id"]:
        raise ValueError("NAS 已切换图库，已保留本机数据。请使用独立的本机索引目录同步新图库")
    commit = db.get_state("sync_v3_commit_id", "")
    return revision > len(history) or history[revision - 1]["commit_id"] != commit


def backup_local(db, conn, check_space, update, check_cancel) -> Path:
    """The caller holds BEGIN IMMEDIATE. A separate reader sees all committed WAL pages."""
    size = conn.execute("PRAGMA page_count").fetchone()[0] * conn.execute("PRAGMA page_size").fetchone()[0]
    check_space(size * 2)  # Backup plus space to rewrite the main database in WAL.
    root = db.library_dir.resolve() / "recovery"
    if root.resolve() != root:
        raise ValueError("本机备份目录不能指向其他目录")
    root.mkdir(exist_ok=True)
    dest = root / f"before-R{db.sync_base_revision()}-{uuid.uuid4().hex}.db"
    stage = dest.with_suffix(".partial")

    def progress(_status, remaining, pages):
        check_cancel()
        update(phase="backup", direction="local", current=pages - remaining, total=pages,
               message="检测到 NAS 版本回退，正在备份本机图库…")

    try:
        with closing(sqlite3.connect(db.db_path.resolve().as_uri() + "?mode=ro", uri=True)) as src:
            with closing(sqlite3.connect(stage)) as dst:
                src.backup(dst, pages=512, progress=progress)
                if dst.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise ValueError("本机备份校验失败，已停止恢复")
        stage.replace(dest)
    finally:
        stage.unlink(missing_ok=True)
    return dest


def reset_branch(conn, check_cancel):
    """Inside the same SQLite transaction as snapshot import and log replay."""
    for table in ("face_feedback", "faces", "nas_variants", "photos", "persons", "person_merges",
                  "tombstones", "face_id_aliases", "cluster_rejections", "sync_applied",
                  "sync_entity_versions", "sync_pushed_photos", "sync_pushed_embeddings",
                  "sync_ops", "sync_conflicts", "photo_visual_sigs", "catalog_media", "catalog_pending"):
        check_cancel()
        conn.execute(f"DELETE FROM {table}")
    conn.execute("""DELETE FROM nas_state WHERE key IN
                 ('sync_v3_revision','sync_v3_commit_id','sync_v3_catalog_id','synced_sha','source_scope')""")


def restore_local_analysis(conn, backup, check_cancel):
    """Restore private data only for the same face identity, photo and geometry."""
    with closing(sqlite3.connect(backup.as_uri() + "?mode=ro&immutable=1", uri=True)) as src:
        faces = src.execute("""SELECT embedding, embedding_dim, landmarks_json, id, photo_id, x,y,w,h
                               FROM faces WHERE embedding IS NOT NULL OR landmarks_json != '[]'""")
        while batch := faces.fetchmany(512):
            check_cancel()
            conn.executemany("""UPDATE faces SET embedding=?,embedding_dim=?,landmarks_json=?
                                WHERE id=? AND photo_id=? AND x=? AND y=? AND w=? AND h=?""", batch)
        variants = src.execute("SELECT digest,photo_id,photo_id FROM nas_variants")
        while batch := variants.fetchmany(512):
            check_cancel()
            conn.executemany("""INSERT OR IGNORE INTO nas_variants(digest,photo_id)
                                SELECT ?,? WHERE EXISTS (SELECT 1 FROM photos WHERE id=?)""", batch)
