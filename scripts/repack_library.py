"""Repack an offline local backup into a separate 16 KiB page SQLite file.

Example (both paths must be on local disks):
    python scripts/repack_library.py D:\\backup\\library.db D:\\backup\\library-16k.db

No application imports, configuration writes, automatic swaps or media deletion.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path


def _local(path: Path) -> Path:
    if path.anchor.startswith("\\\\"):
        raise ValueError("请使用本地磁盘上的离线备份和输出文件")
    path = path.resolve()
    if os.name == "nt":
        import ctypes
        if ctypes.windll.kernel32.GetDriveTypeW(path.anchor) not in {2, 3}:
            raise ValueError("不支持网络盘，请先把离线备份拷到本机")
    return path


def _check_offline(path: Path) -> None:
    if any(Path(str(path) + ext).exists() for ext in ("-wal", "-shm", "-journal")):
        raise ValueError("检测到 SQLite 日志或共享内存文件，请使用完整关闭后制作的离线备份")


def _snapshot(path: Path) -> tuple[int, int, int]:
    _check_offline(path)
    stat = path.stat()
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


def _contents(conn: sqlite3.Connection) -> tuple[dict[str, int], bytes]:
    counts = {}
    for schema, name, kind, *_ in conn.execute("PRAGMA table_list"):
        if schema == "main" and kind == "table" and not name.startswith("sqlite_"):
            quoted = name.replace('"', '""')
            counts[name] = conn.execute(f'SELECT count(*) FROM "{quoted}"').fetchone()[0]
    if not {"photos", "faces", "persons", "face_feedback"} <= counts.keys():
        raise ValueError("此文件不是可识别的 NasPhotoCatalog 图库")
    # Scan in storage order so checking a large library needs just one vector at a time.
    digest = hashlib.sha256()
    for fid, dim, blob in conn.execute(
        "SELECT id, embedding_dim, embedding FROM faces NOT INDEXED ORDER BY rowid"
    ):
        digest.update(f"{fid}\0{dim}\0{len(blob) if blob is not None else -1}\0".encode())
        if blob:
            digest.update(blob)
    return counts, digest.digest()


def repack(source: Path, output: Path) -> dict[str, int]:
    if output.is_symlink():
        raise FileExistsError(output)
    source, output = _local(source), _local(output)
    if output.exists():
        raise FileExistsError(output)
    _check_offline(output)
    original = _snapshot(source)
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".npc-repack-") as scratch:
        candidate = Path(scratch) / "new.db"
        uri = source.as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True)) as src, closing(sqlite3.connect(candidate)) as dest:
            contents = _contents(src)
            src.backup(dest)
            # Page size changes require rollback journal mode. Touch only the new copy.
            dest.execute("PRAGMA journal_mode=DELETE").fetchone()
            dest.execute("PRAGMA page_size=16384")
            dest.execute("VACUUM")
            if dest.execute("PRAGMA page_size").fetchone()[0] != 16384:
                raise ValueError("未能切换到 16 KiB 数据页")
            # FTS external content references hidden rowids that VACUUM may renumber.
            if dest.execute("SELECT 1 FROM sqlite_master WHERE name='photos_fts'").fetchone():
                dest.execute("INSERT INTO photos_fts(photos_fts) VALUES ('rebuild')")
                dest.execute("INSERT INTO photos_fts(photos_fts, rank) VALUES ('integrity-check', 1)")
            dest.execute("ANALYZE")
            dest.commit()
            if (dest.execute("PRAGMA integrity_check").fetchone() != ("ok",)
                    or dest.execute("PRAGMA foreign_key_check").fetchone() is not None
                    or _contents(dest) != contents):
                raise ValueError("完整性、外键、行数或人脸特征校验失败")
        if _snapshot(source) != original:
            raise ValueError("源文件发生变化，请重新制作离线备份")
        _check_offline(output)
        # Publish only an already verified file. Neither operation replaces an existing destination.
        if os.name == "nt":
            os.rename(candidate, output)
        else:
            os.link(candidate, output)
    return contents[0]


def main() -> None:
    parser = argparse.ArgumentParser(description="从已关闭的本地图库备份制作 16 KiB 页副本，保留原库。")
    parser.add_argument("source", type=Path, help="本机离线备份 .db")
    parser.add_argument("output", type=Path, help="新文件路径，必须不存在")
    args = parser.parse_args()
    try:
        counts = repack(args.source, args.output)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    print(f"副本已验证，照片 {counts['photos']} 张，人脸 {counts['faces']} 个。原库保持不变。")


if __name__ == "__main__":
    main()
