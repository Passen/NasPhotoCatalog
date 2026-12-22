"""Unified media storage abstraction across local cache files, legacy SQLite BLOBs, and NAS v3/v2 media."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from ..database import Database

_MAX_WEBP = 4 * 1024 * 1024
_KEY_RE = re.compile(r"^(thumb|face)-([a-zA-Z0-9_-]{1,128})$")

_MANIFEST_TTL = 5.0
_OFFLINE_BACKOFF = 10.0

_index_lock = threading.Lock()
_manifest_state: dict[tuple[str, str], tuple[float, int, int]] = {}  # (lib_key, share_key) -> (checked_monotonic, st_size, st_mtime_ns)
_offline_until: dict[tuple[str, str], float] = {}  # (lib_key, share_key) -> monotonic deadline
_refresh_locks: dict[tuple[str, str], threading.Lock] = {}  # (lib_key, share_key) -> singleflight refresh lock
_pack_dbs: dict[str, tuple[threading.Lock, sqlite3.Connection]] = {}
_lib_generation: dict[str, int] = {}
_global_close_gen = 0
_state_epoch = 0


def _norm_lib_key(library_dir: Path) -> str:
    try:
        return os.path.normcase(str(library_dir.resolve()))
    except OSError:
        return os.path.normcase(str(library_dir))


def _norm_share_key(root: Path | str) -> str:
    return os.path.normcase(str(Path(root)))


def _current_gen(lib_key: str) -> tuple[int, int]:
    """Must be called while holding _index_lock."""
    return (_global_close_gen, _lib_generation.get(lib_key, 0))


def invalidate_pack_manifest(
    index_share: Path | str | None = None,
    library_dir: Path | None = None,
) -> None:
    """Clear cached pack manifest state and offline circuit-breaker entries for matching library/share."""
    global _state_epoch
    share_str = str(index_share).strip() if index_share is not None else ""
    target_lib = _norm_lib_key(library_dir) if library_dir is not None else None
    target_shares: set[str] | None = None
    if share_str:
        sp = Path(share_str)
        target_shares = {
            os.path.normcase(str(sp)),
            os.path.normcase(str(sp / "v3")),
        }
        if sp.name.lower() == "v3" and sp.parent != sp:
            target_shares.add(os.path.normcase(str(sp.parent)))
    with _index_lock:
        _state_epoch += 1
        if target_lib is None and target_shares is None:
            _manifest_state.clear()
            _offline_until.clear()
            return
        for store in (_manifest_state, _offline_until):
            for state_key in list(store.keys()):
                lk_k, sk_k = state_key
                if (target_lib is None or lk_k == target_lib) and (
                    target_shares is None or sk_k in target_shares
                ):
                    store.pop(state_key, None)


def _pack_db(
    library_dir: Path,
    expected_gen: tuple[int, int] | None = None,
) -> tuple[threading.Lock, sqlite3.Connection] | None:
    key = _norm_lib_key(library_dir)
    with _index_lock:
        if expected_gen is not None and _current_gen(key) != expected_gen:
            return None
        entry = _pack_dbs.get(key)
        if entry is not None:
            return entry
        db_path = library_dir / "cache" / "pack_index.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_path), check_same_thread=False, timeout=10.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA cache_size=-4096")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS pack_entries (
                share_root TEXT NOT NULL,
                key TEXT NOT NULL,
                pack_id TEXT NOT NULL,
                offset INTEGER NOT NULL,
                length INTEGER NOT NULL,
                sha256 TEXT NOT NULL,
                PRIMARY KEY(share_root, key)
            ) WITHOUT ROWID;
            CREATE INDEX IF NOT EXISTS idx_pack_entries_pack ON pack_entries(share_root, pack_id);
            CREATE TABLE IF NOT EXISTS pack_loaded (
                share_root TEXT NOT NULL,
                pack_id TEXT NOT NULL,
                PRIMARY KEY(share_root, pack_id)
            ) WITHOUT ROWID;
            """
        )
        conn.commit()
        entry = (threading.Lock(), conn)
        _pack_dbs[key] = entry
        return entry


def close_pack_index(library_dir: Path | None = None) -> None:
    """Close local pack_index.db handles cleanly (e.g., on Database.close or library switch)."""
    global _global_close_gen
    with _index_lock:
        if library_dir is None:
            _global_close_gen += 1
            items = list(_pack_dbs.items())
            _pack_dbs.clear()
            _manifest_state.clear()
            _offline_until.clear()
            _refresh_locks.clear()
        else:
            key = _norm_lib_key(library_dir)
            _lib_generation[key] = _lib_generation.get(key, 0) + 1
            entry = _pack_dbs.pop(key, None)
            items = [(key, entry)] if entry is not None else []
            for store in (_manifest_state, _offline_until, _refresh_locks):
                for state_key in [k for k in store if k[0] == key]:
                    store.pop(state_key, None)
    for _, (lk, conn) in items:
        with lk:
            try:
                conn.close()
            except sqlite3.Error:
                pass


def _lookup_pack_entry(library_dir: Path, root: Path, key: str) -> dict[str, Any] | None:
    """Lookup pack location from local SQLite WITHOUT ROWID table with incremental SMB sync + offline circuit breaker."""
    lib_key = _norm_lib_key(library_dir)
    share_key = _norm_share_key(root)
    state_key = (lib_key, share_key)
    now = time.monotonic()
    with _index_lock:
        start_gen = _current_gen(lib_key)
        if now < _offline_until.get(state_key, 0.0):
            return None
        cached_st = _manifest_state.get(state_key)
        need_refresh = cached_st is None or (now - cached_st[0]) >= _MANIFEST_TTL
        refresh_lock = _refresh_locks.setdefault(state_key, threading.Lock()) if need_refresh else None

    if refresh_lock is not None:
        with refresh_lock:
            now2 = time.monotonic()
            with _index_lock:
                if _current_gen(lib_key) != start_gen:
                    return None
                if now2 < _offline_until.get(state_key, 0.0):
                    return None
                cached_st = _manifest_state.get(state_key)
                still_need_refresh = cached_st is None or (now2 - cached_st[0]) >= _MANIFEST_TTL
                refresh_epoch = _state_epoch
            if still_need_refresh:
                try:
                    mf_st = (root / "manifest.json").stat()
                    sig = (mf_st.st_size, mf_st.st_mtime_ns)
                except OSError:
                    with _index_lock:
                        if _current_gen(lib_key) == start_gen:
                            _offline_until[state_key] = time.monotonic() + _OFFLINE_BACKOFF
                    return None
                changed = cached_st is None or (cached_st[1], cached_st[2]) != sig
                incomplete = False
                if changed:
                    try:
                        manifest = json.loads((root / "manifest.json").read_bytes())
                        if not isinstance(manifest, dict):
                            raise ValueError("manifest.json 格式无效")
                        all_packs = list(
                            dict.fromkeys(
                                str(p)
                                for p in (manifest.get("all_packs") or [])
                                if isinstance(p, str) and p.replace("-", "").isalnum()
                            )
                        )
                        db_entry = _pack_db(library_dir, expected_gen=start_gen)
                        if db_entry is None:
                            return None
                        lk, conn = db_entry
                        with lk:
                            loaded = {
                                r[0]
                                for r in conn.execute(
                                    "SELECT pack_id FROM pack_loaded WHERE share_root=?", (share_key,)
                                ).fetchall()
                            }
                        desired = set(all_packs)
                        removed = loaded - desired
                        full_rebuild = bool(removed)
                        to_load = all_packs if full_rebuild else [p for p in all_packs if p not in loaded]

                        packs_dir = root / "packs"
                        parsed_packs: list[tuple[str, list[tuple[str, str, str, int, int, str]]]] = []
                        for pid in to_load:
                            idx_path = packs_dir / f"{pid}.idx.json"
                            if not idx_path.is_file():
                                incomplete = True
                                if full_rebuild:
                                    # Preserve pack application order during rollback rebuilds
                                    break
                                continue
                            doc = json.loads(idx_path.read_text(encoding="utf-8"))
                            if not isinstance(doc, dict):
                                raise ValueError("媒体包索引无效")
                            entries = doc.get("entries") or {}
                            if not isinstance(entries, dict):
                                raise ValueError("媒体包索引无效")
                            batch: list[tuple[str, str, str, int, int, str]] = []
                            for k, meta in entries.items():
                                if not isinstance(meta, dict):
                                    raise ValueError("媒体包索引无效")
                                length = int(meta["length"])
                                if meta.get("pack") != pid or not 0 < length <= _MAX_WEBP:
                                    raise ValueError("媒体包索引无效")
                                batch.append(
                                    (share_key, str(k), pid, int(meta["offset"]), length, str(meta["sha256"]))
                                )
                            parsed_packs.append((pid, batch))

                        if full_rebuild or parsed_packs:
                            with _index_lock:
                                if _current_gen(lib_key) != start_gen:
                                    return None
                            with lk:
                                with conn:
                                    if full_rebuild:
                                        conn.execute(
                                            "DELETE FROM pack_entries WHERE share_root=?",
                                            (share_key,),
                                        )
                                        conn.execute(
                                            "DELETE FROM pack_loaded WHERE share_root=?",
                                            (share_key,),
                                        )
                                    for pid, batch in parsed_packs:
                                        if batch:
                                            conn.executemany(
                                                """INSERT OR REPLACE INTO pack_entries
                                                   (share_root, key, pack_id, offset, length, sha256)
                                                   VALUES (?,?,?,?,?,?)""",
                                                batch,
                                            )
                                        conn.execute(
                                            "INSERT OR REPLACE INTO pack_loaded(share_root, pack_id) VALUES (?,?)",
                                            (share_key, pid),
                                        )
                    except sqlite3.ProgrammingError:
                        return None
                    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
                        with _index_lock:
                            if _current_gen(lib_key) == start_gen:
                                _offline_until[state_key] = time.monotonic() + _OFFLINE_BACKOFF
                        return None
                with _index_lock:
                    if _current_gen(lib_key) == start_gen:
                        if not incomplete and _state_epoch == refresh_epoch:
                            _manifest_state[state_key] = (time.monotonic(), sig[0], sig[1])
                        _offline_until.pop(state_key, None)

    try:
        db_entry = _pack_db(library_dir, expected_gen=start_gen)
        if db_entry is None:
            return None
        lk, conn = db_entry
        with lk:
            row = conn.execute(
                "SELECT pack_id, offset, length, sha256 FROM pack_entries WHERE share_root=? AND key=?",
                (share_key, key),
            ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    return {"pack": row[0], "offset": row[1], "length": row[2], "sha256": row[3]}


def _validate_webp(data: bytes) -> bool:
    return 0 < len(data) <= _MAX_WEBP and data[:4] == b"RIFF" and data[8:12] == b"WEBP"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class MediaStore:
    """
    Transparent unified media reader/writer for peer workstations:
      1. Local cache WebP file (`cache/thumbs/...` or `cache/faces/...`)
      2. Legacy Reader SQLite `catalog_media` BLOB (backward compat + progressive cache)
      3. Optional NAS fallback (`v3/media/<prefix>/<sha256>.webp` or `media/<key>.webp`),
         caching locally upon verified read so offline browsing & later publishing stay seamless.
    """

    def __init__(self, db: Database, index_share: str = "") -> None:
        self.db = db
        self.library_dir = db.library_dir
        self._root = self.library_dir.resolve()
        self.index_share = Path(index_share) if index_share.strip() else None

    def _safe_local_path(self, rel_path: str) -> Path | None:
        if not rel_path or ":" in rel_path:
            return None
        p = Path(rel_path)
        if p.is_absolute() or ".." in p.parts or p.suffix.lower() != ".webp":
            return None
        if len(p.parts) < 3 or p.parts[0] != "cache" or p.parts[1] not in ("thumbs", "faces"):
            return None
        target = self.library_dir / p
        try:
            if target.is_symlink():
                return None
            if target.resolve(strict=False) != self._root / p:
                return None
        except OSError:
            return None
        return target

    def _default_rel_path(self, key: str, rel_hint: str = "") -> str:
        m = _KEY_RE.match(key)
        if not m:
            return ""
        kind, ident = m.group(1), m.group(2)
        if (rel_hint and Path(rel_hint).parent == Path("cache") / (kind + "s")
                and self._safe_local_path(rel_hint) is not None):
            return rel_hint.replace("\\", "/")
        if kind == "thumb":
            return f"cache/thumbs/{ident[:16]}.webp"
        return f"cache/faces/{ident}.webp"

    def _local_candidates(self, key: str, rel_path: str = "") -> list[Path]:
        rels: list[str] = []
        m = _KEY_RE.match(key)
        if m:
            kind, ident = m.group(1), m.group(2)
            if rel_path and Path(rel_path).parent == Path("cache") / (kind + "s"):
                rels.append(rel_path)
            if kind == "thumb":
                rels.append(f"cache/thumbs/{ident[:16]}.webp")
                if len(ident) > 16:
                    rels.append(f"cache/thumbs/{ident}.webp")
            else:
                rels.append(f"cache/faces/{ident}.webp")
        out: list[Path] = []
        seen: set[Path] = set()
        for rel in rels:
            cand = self._safe_local_path(rel)
            if cand is not None and cand not in seen:
                seen.add(cand)
                out.append(cand)
        return out

    def put_local(self, rel_path: str, data: bytes) -> Path | None:
        if not _validate_webp(data):
            return None
        target = self._safe_local_path(rel_path)
        if target is None:
            return None
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.parent / f".{target.name}.{uuid.uuid4().hex[:8]}.tmp"
        try:
            tmp.write_bytes(data)
            for attempt in range(6):
                try:
                    os.replace(tmp, target)
                    break
                except PermissionError:
                    if attempt == 5:
                        raise
                    time.sleep(0.005 * (attempt + 1))
        finally:
            tmp.unlink(missing_ok=True)
        if Path(rel_path).parts[1] == "thumbs":
            bump = getattr(self.db, "bump_thumb_write_seq", None)
            if bump is not None:
                bump()
        return target

    def read_with_etag(
        self,
        key: str,
        rel_path: str = "",
        *,
        expected_sha256: str = "",
        cache_on_nas_hit: bool = True,
        if_none_match: str = "",
    ) -> tuple[bytes | None, str] | None:
        dest_rel = self._default_rel_path(key, rel_path)
        for local in self._local_candidates(key, rel_path):
            try:
                st = local.stat(follow_symlinks=False)
            except OSError:
                continue
            if (
                not stat.S_ISREG(st.st_mode)
                or getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or not 0 < st.st_size <= _MAX_WEBP
            ):
                continue
            if not expected_sha256:
                stat_etag = f'"{st.st_size:x}-{st.st_mtime_ns:x}"'
                if if_none_match and if_none_match == stat_etag:
                    return None, stat_etag
                try:
                    with local.open("rb") as stream:
                        data = stream.read(_MAX_WEBP + 1)
                    if _validate_webp(data):
                        return data, stat_etag
                except OSError:
                    continue
            else:
                try:
                    with local.open("rb") as stream:
                        data = stream.read(_MAX_WEBP + 1)
                    if _validate_webp(data):
                        sha = _sha256_bytes(data)
                        if sha == expected_sha256:
                            etag = f'"{sha}"'
                            if if_none_match and if_none_match == etag:
                                return None, etag
                            return data, etag
                except OSError:
                    continue

        # Fallback 2: Legacy Reader SQLite `catalog_media` BLOB (fast ETag without BLOB read on 304)
        meta_row = self.db.fetchone("SELECT byte_size, sha256 FROM catalog_media WHERE key=?", (key,))
        if meta_row is not None:
            sha = meta_row.get("sha256")
            bsize = meta_row.get("byte_size")
            if (
                sha
                and (bsize is None or 0 < int(bsize) <= _MAX_WEBP)
                and (not expected_sha256 or sha == expected_sha256)
                and if_none_match
                and if_none_match == f'"{sha}"'
            ):
                return None, f'"{sha}"'
            row = self.db.fetchone("SELECT data, sha256 FROM catalog_media WHERE key=?", (key,))
            if row and row.get("data") and len(row["data"]) <= _MAX_WEBP:
                data = row["data"]
                sha = row.get("sha256") or _sha256_bytes(data)
                if not expected_sha256 or sha == expected_sha256:
                    etag = f'"{sha}"'
                    if if_none_match and if_none_match == etag:
                        return None, etag
                    return data, etag

        # Fallback 3: NAS shared media (v3 content-addressed or v2 key-named)
        if self.index_share is not None:
            if getattr(self.db, "is_closed", getattr(self.db, "_closed", False)):
                return None
            from .sync.packs import read_from_pack

            root = self.index_share / "v3"
            try:
                meta = _lookup_pack_entry(self.library_dir, root, key)
                if meta:
                    data = read_from_pack(root / "packs", meta)
                    sha = meta["sha256"]
                    if _validate_webp(data) and (not expected_sha256 or expected_sha256 == sha):
                        if cache_on_nas_hit and dest_rel:
                            try:
                                self.put_local(dest_rel, data)
                            except OSError:
                                pass
                        etag = f'"{sha}"'
                        if if_none_match and if_none_match == etag:
                            return None, etag
                        return data, etag
            except (OSError, ValueError, KeyError, TypeError):
                pass
            candidates: list[Path] = []
            if expected_sha256 and re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
                candidates.append(self.index_share / "v3" / "media" / expected_sha256[:2] / f"{expected_sha256}.webp")
            if _KEY_RE.match(key):
                candidates.append(self.index_share / "media" / f"{key}.webp")
            for remote in candidates:
                try:
                    if not remote.is_file() or remote.is_symlink():
                        continue
                    with remote.open("rb") as stream:
                        data = stream.read(_MAX_WEBP + 1)
                    if not _validate_webp(data):
                        continue
                    sha = _sha256_bytes(data)
                    if expected_sha256 and sha != expected_sha256:
                        continue
                    if cache_on_nas_hit and dest_rel:
                        try:
                            self.put_local(dest_rel, data)
                        except OSError:
                            pass
                    etag = f'"{sha}"'
                    if if_none_match and if_none_match == etag:
                        return None, etag
                    return data, etag
                except OSError:
                    continue
        return None

    def read_bytes(self, key: str, rel_path: str = "", *, expected_sha256: str = "") -> bytes | None:
        res = self.read_with_etag(key, rel_path, expected_sha256=expected_sha256)
        if res is None:
            return None
        return res[0]

    def read_local_bytes_for_publish(self, key: str, rel_path: str = "") -> bytes | None:
        data = self._local_bytes(key, rel_path)
        return data if data and _validate_webp(data) else None

    def _local_bytes(self, key: str, rel_path: str) -> bytes | None:
        """Read locally available media (file or legacy BLOB) without fetching from NAS."""
        for local in self._local_candidates(key, rel_path):
            try:
                st = local.stat(follow_symlinks=False)
                if not stat.S_ISREG(st.st_mode) or getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    continue
                with local.open("rb") as stream:
                    data = stream.read(_MAX_WEBP + 1)
                if _validate_webp(data):
                    return data
            except OSError:
                continue
        row = self.db.fetchone("SELECT data FROM catalog_media WHERE key=?", (key,))
        if row and row.get("data") and len(row["data"]) <= _MAX_WEBP:
            return row["data"]
        return None

    def has_local(self, key: str, rel_path: str = "") -> bool:
        for local in self._local_candidates(key, rel_path):
            try:
                st = local.stat(follow_symlinks=False)
                if (
                    stat.S_ISREG(st.st_mode)
                    and not getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    and 0 < st.st_size <= _MAX_WEBP
                ):
                    return True
            except OSError:
                continue
        return (
            self.db.fetchone(
                "SELECT 1 FROM catalog_media WHERE key=? AND (byte_size IS NULL OR (byte_size > 0 AND byte_size <= ?)) LIMIT 1",
                (key, _MAX_WEBP),
            )
            is not None
        )

    def to_dict(self) -> dict[str, Any]:
        return {"library_dir": str(self.library_dir), "index_share": str(self.index_share or "")}
