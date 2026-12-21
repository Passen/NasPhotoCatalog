"""Unified media storage abstraction across local cache files, legacy SQLite BLOBs, and NAS v3/v2 media."""
from __future__ import annotations

import hashlib
import json
import threading
from functools import lru_cache
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from ..database import Database

_MAX_WEBP = 4 * 1024 * 1024
_KEY_RE = re.compile(r"^(thumb|face)-([a-zA-Z0-9_-]{1,128})$")


_index_lock = threading.Lock()


@lru_cache(maxsize=2)
def _pack_index(root: Path, mtime_ns: int):
    from .sync.packs import load_pack_index

    manifest = json.loads((root / "manifest.json").read_bytes())
    return load_pack_index(root / "packs", manifest["all_packs"])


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
        self.index_share = Path(index_share) if index_share.strip() else None

    def _safe_local_path(self, rel_path: str) -> Path | None:
        if not rel_path or ":" in rel_path:
            return None
        p = Path(rel_path)
        if p.is_absolute() or ".." in p.parts or p.suffix.lower() != ".webp":
            return None
        if len(p.parts) < 3 or p.parts[0] != "cache" or p.parts[1] not in ("thumbs", "faces"):
            return None
        root = self.library_dir.resolve()
        target = self.library_dir / p
        try:
            if target.is_symlink():
                return None
            if target.resolve(strict=False) != root / p:
                return None
        except OSError:
            return None
        return target

    def _default_rel_path(self, key: str, rel_hint: str = "") -> str:
        if rel_hint and self._safe_local_path(rel_hint) is not None:
            return rel_hint.replace("\\", "/")
        m = _KEY_RE.match(key)
        if not m:
            return ""
        kind, ident = m.group(1), m.group(2)
        if kind == "thumb":
            return f"cache/thumbs/{ident}.webp"
        return f"cache/faces/{ident}.webp"

    def put_local(self, rel_path: str, data: bytes) -> Path | None:
        if not _validate_webp(data):
            return None
        target = self._safe_local_path(rel_path)
        if target is None:
            return None
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=target.parent) as folder:
            tmp = Path(folder) / "media.tmp"
            tmp.write_bytes(data)
            os.replace(tmp, target)
        return target

    def read_with_etag(
        self,
        key: str,
        rel_path: str = "",
        *,
        expected_sha256: str = "",
        cache_on_nas_hit: bool = True,
    ) -> tuple[bytes, str] | None:
        rel_path = self._default_rel_path(key, rel_path)
        data = self._local_bytes(key, rel_path)
        if data:
            sha = _sha256_bytes(data)
            if not expected_sha256 or sha == expected_sha256:
                return data, f'"{sha}"'

        # Fallback 3: NAS shared media (v3 content-addressed or v2 key-named)
        if self.index_share is not None:
            from .sync.packs import read_from_pack

            root = self.index_share / "v3"
            try:
                stamp = (root / "manifest.json").stat().st_mtime_ns
                with _index_lock:
                    meta = _pack_index(root, stamp).get(key)
                if meta:
                    data = read_from_pack(root / "packs", meta)
                    sha = meta["sha256"]
                    if _validate_webp(data) and (not expected_sha256 or expected_sha256 == sha):
                        if cache_on_nas_hit and rel_path:
                            try:
                                self.put_local(rel_path, data)
                            except OSError:
                                pass
                        return data, f'"{sha}"'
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
                    if cache_on_nas_hit:
                        dest_rel = self._default_rel_path(key, rel_path)
                        if dest_rel:
                            try:
                                self.put_local(dest_rel, data)
                            except OSError:
                                pass
                    return data, f'"{sha}"'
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
        local = self._safe_local_path(rel_path)
        if local is not None and local.is_file():
            try:
                with local.open("rb") as stream:
                    data = stream.read(_MAX_WEBP + 1)
                if _validate_webp(data):
                    return data
            except OSError:
                pass
        row = self.db.fetchone("SELECT data FROM catalog_media WHERE key=?", (key,))
        if row and row.get("data") and len(row["data"]) <= _MAX_WEBP:
            return row["data"]
        return None

    def has_local(self, key: str, rel_path: str = "") -> bool:
        local = self._safe_local_path(rel_path)
        if local is not None and local.is_file():
            return True
        return self.db.fetchone("SELECT 1 FROM catalog_media WHERE key=? LIMIT 1", (key,)) is not None

    def to_dict(self) -> dict[str, Any]:
        return {"library_dir": str(self.library_dir), "index_share": str(self.index_share or "")}
