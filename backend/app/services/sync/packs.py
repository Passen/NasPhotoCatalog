"""Immutable sharded NAS media packs (.npcp) and optional float16 embeddings shards (.npce).

Replaces millions of tiny SMB files with append-only 32 MB immutable binary packs + JSON index,
cutting SMB metadata roundtrips by 100x+ while keeping O(1) random-access reads and SHA-256 verification.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import struct
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Any, Iterable, Iterator

import numpy as np

PACK_MAGIC = b"NPCP\x01\x00\x00\x00"
PACK_MAX_BYTES = 32 * 1024 * 1024
_ENTRY_HDR = struct.Struct("<H64sI")  # key_len, sha256_ascii(64), data_len


def replace_with_retry(src: Path, dst: Path) -> None:
    """Retry os.replace() against transient Windows/SMB sharing violations."""
    delays = (0.02, 0.04, 0.06, 0.08, 0.10, 0.12, 0.15)
    for attempt in range(8):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == 7:
                raise
            time.sleep(delays[attempt])


def _atomic_write(path: Path, data: bytes | bytearray | memoryview) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".npc-", suffix=".tmp", delete=False) as tmp:
        pending = Path(tmp.name)
        try:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.close()
            replace_with_retry(pending, path)
        finally:
            tmp.close()
            pending.unlink(missing_ok=True)


def write_media_packs(
    packs_dir: Path,
    items: Iterable[tuple[str, bytes, str]],
    *,
    max_pack_bytes: int = PACK_MAX_BYTES,
    collect_index: bool = True,
) -> tuple[list[str], dict[str, dict[str, Any]]]:
    """
    Write `(key, webp_bytes, sha256_hex)` items into immutable `.npcp` pack files + `.idx.json`.
    Returns `(created_pack_ids, entries_index)` where `entries_index[key] = {pack, offset, length, sha256}`.
    """
    packs_dir.mkdir(parents=True, exist_ok=True)
    pack_ids: list[str] = []
    index: dict[str, dict[str, Any]] = {}

    buf = bytearray(PACK_MAGIC)
    cur_entries: dict[str, dict[str, Any]] = {}

    def flush() -> None:
        nonlocal buf, cur_entries
        if not cur_entries:
            return
        pack_id = f"pack-{uuid.uuid4().hex[:12]}"
        pack_path = packs_dir / f"{pack_id}.npcp"
        idx_path = packs_dir / f"{pack_id}.idx.json"
        _atomic_write(pack_path, buf)
        for k, meta in cur_entries.items():
            meta["pack"] = pack_id
            if collect_index:
                index[k] = meta
        _atomic_write(
            idx_path,
            json.dumps({"pack": pack_id, "entries": cur_entries}, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
        )
        pack_ids.append(pack_id)
        buf = bytearray(PACK_MAGIC)
        cur_entries = {}

    for key, data, sha in items:
        key_b = key.encode("utf-8")
        if len(key_b) > 65535 or len(sha) != 64:
            raise ValueError("无效的媒体打包键或校验值")
        entry_size = _ENTRY_HDR.size + len(key_b) + len(data)
        if cur_entries and len(buf) + entry_size > max_pack_bytes:
            flush()
        buf.extend(_ENTRY_HDR.pack(len(key_b), sha.encode("ascii"), len(data)))
        buf.extend(key_b)
        data_offset = len(buf)
        buf.extend(data)
        cur_entries[key] = {"pack": "", "offset": data_offset, "length": len(data), "sha256": sha}

    flush()
    return pack_ids, index


_PACK_INDEX_LOCK = threading.Lock()
_PACK_INDEX_CACHE_MAX = 1024
_PACK_INDEX_CACHE: OrderedDict[tuple[str, str], dict[str, dict[str, Any]]] = OrderedDict()


def load_pack_index(packs_dir: Path, pack_ids: Iterable[str], *, cache: bool = True) -> dict[str, dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    root_key = str(packs_dir.resolve()) if packs_dir.exists() else str(packs_dir)
    for pid in pack_ids:
        if not isinstance(pid, str) or not pid.replace("-", "").isalnum():
            raise ValueError("无效的媒体包编号")
        cache_key = (root_key, pid)
        with _PACK_INDEX_LOCK:
            cached = _PACK_INDEX_CACHE.get(cache_key)
            if cached is not None:
                _PACK_INDEX_CACHE.move_to_end(cache_key)
        if cached is None:
            idx_path = packs_dir / f"{pid}.idx.json"
            if not idx_path.is_file():
                continue
            doc = json.loads(idx_path.read_text(encoding="utf-8"))
            entries = doc.get("entries") or {}
            validated: dict[str, dict[str, Any]] = {}
            for key, meta in entries.items():
                if meta.get("pack") != pid or not 0 < int(meta["length"]) <= 4194304:
                    raise ValueError("媒体包索引无效")
                validated[key] = meta
            if cache:
                with _PACK_INDEX_LOCK:
                    _PACK_INDEX_CACHE[cache_key] = validated
                    _PACK_INDEX_CACHE.move_to_end(cache_key)
                    while len(_PACK_INDEX_CACHE) > _PACK_INDEX_CACHE_MAX:
                        _PACK_INDEX_CACHE.popitem(last=False)
            cached = validated
        merged.update(cached)
    return merged


def read_from_pack(packs_dir: Path, meta: dict[str, Any]) -> bytes:
    """O(1) single-seek read of one verified WebP payload from an immutable `.npcp` pack."""
    pack_id = str(meta["pack"])
    offset = int(meta["offset"])
    length = int(meta["length"])
    sha = str(meta["sha256"])
    if "/" in pack_id or "\\" in pack_id or ".." in pack_id:
        raise ValueError("无效的媒体包编号")
    pack_path = packs_dir / f"{pack_id}.npcp"
    with pack_path.open("rb") as f:
        magic = f.read(len(PACK_MAGIC))
        if magic != PACK_MAGIC:
            raise ValueError(f"媒体包头损坏: {pack_id}")
        f.seek(offset)
        data = f.read(length)
    if len(data) != length or hashlib.sha256(data).hexdigest() != sha:
        raise ValueError(f"媒体包内容校验失败: {pack_id}")
    return data


def iter_unpack_keys_from_packs(
    packs_dir: Path,
    pack_entries: dict[str, dict[str, Any]],
    wanted_keys: Iterable[str],
) -> Iterator[tuple[str, bytes]]:
    """Stream-read keys grouped by pack file (one open + sequential seeks per pack) with SHA-256 verify."""
    by_pack: dict[str, list[tuple[int, int, str, str]]] = {}
    for key in wanted_keys:
        meta = pack_entries.get(key)
        if not meta:
            continue
        pid = str(meta["pack"])
        by_pack.setdefault(pid, []).append((int(meta["offset"]), int(meta["length"]), str(meta["sha256"]), key))

    for pid in sorted(by_pack):
        if "/" in pid or "\\" in pid or ".." in pid:
            raise ValueError("无效的媒体包编号")
        items = by_pack[pid]
        items.sort(key=lambda t: t[0])
        pack_path = packs_dir / f"{pid}.npcp"
        with pack_path.open("rb") as f:
            if f.read(len(PACK_MAGIC)) != PACK_MAGIC:
                raise ValueError(f"媒体包头损坏: {pid}")
            for offset, length, sha, key in items:
                f.seek(offset)
                data = f.read(length)
                if len(data) != length or hashlib.sha256(data).hexdigest() != sha:
                    raise ValueError(f"媒体包内容校验失败: {key}")
                yield key, data


def unpack_keys_from_packs(
    packs_dir: Path,
    pack_entries: dict[str, dict[str, Any]],
    wanted_keys: Iterable[str],
) -> dict[str, bytes]:
    """Batch-read keys grouped by pack file (one open + sequential seeks per pack) with SHA-256 verify."""
    return dict(iter_unpack_keys_from_packs(packs_dir, pack_entries, wanted_keys))


# ---------------- Optional Model-Fingerprinted float16 Embeddings Shards ----------------

def model_fingerprint(backend: str, dim: int) -> str:
    clean = "".join(c if c.isalnum() or c in "-_" else "_" for c in (backend or "unknown"))
    return f"{clean}_d{int(dim)}"


def write_embeddings_shard(
    emb_root: Path,
    model_fp: str,
    dim: int,
    rows: list[tuple[str, bytes]],
) -> dict[str, Any] | None:
    """
    Write compact gzip-compressed float16 embeddings shard (`face_id -> float16[dim]`).
    Each `rows` element is `(face_id, raw_float32_bytes)`.
    """
    if not rows or dim <= 0:
        return None
    fids: list[str] = []
    vecs: list[np.ndarray] = []
    expected_bytes = dim * 4
    for fid, blob in rows:
        if not blob or len(blob) != expected_bytes:
            continue
        arr = np.frombuffer(blob, dtype=np.float32)
        if np.isfinite(arr).all():
            fids.append(fid)
            vecs.append(arr.astype("<f2"))
    if not fids:
        return None
    mat_bytes = np.stack(vecs).tobytes()
    header = json.dumps({"model_fp": model_fp, "dim": dim, "face_ids": fids}, separators=(",", ":")).encode("utf-8")
    payload = struct.pack("<I", len(header)) + header + mat_bytes
    compressed = gzip.compress(payload, compresslevel=5, mtime=0)
    sha = hashlib.sha256(compressed).hexdigest()
    shard_dir = emb_root / model_fp
    shard_name = f"{sha[:16]}.npce.gz"
    _atomic_write(shard_dir / shard_name, compressed)
    return {
        "model_fp": model_fp,
        "dim": dim,
        "shard": shard_name,
        "count": len(fids),
        "bytes": len(compressed),
        "sha256": sha,
    }


def read_embeddings_shard_ids(emb_root: Path, meta: dict[str, Any]) -> list[str]:
    """Read ONLY the header face_ids from a shard without unpacking float16 matrices."""
    model_fp = str(meta["model_fp"])
    shard = str(meta["shard"])
    if any(bad in model_fp + shard for bad in ("/", "\\", "..")):
        raise ValueError("无效的特征包路径")
    path = emb_root / model_fp / shard
    with gzip.open(path, "rb") as gz:
        raw_len = gz.read(4)
        if len(raw_len) < 4:
            return []
        (hlen,) = struct.unpack("<I", raw_len)
        header = json.loads(gz.read(hlen).decode("utf-8"))
    if header.get("model_fp") != model_fp or int(header.get("dim") or 0) != int(meta.get("dim") or 0):
        raise ValueError("特征包模型或维度不匹配")
    return [str(fid) for fid in header.get("face_ids") or []]


def read_embeddings_shard(emb_root: Path, meta: dict[str, Any]) -> list[tuple[str, bytes, int]]:
    """Read and verify an embeddings shard, returning `[(face_id, float32_bytes, dim), ...]`."""
    model_fp = str(meta["model_fp"])
    shard = str(meta["shard"])
    sha = str(meta["sha256"])
    if any(bad in model_fp + shard for bad in ("/", "\\", "..")):
        raise ValueError("无效的特征包路径")
    path = emb_root / model_fp / shard
    compressed = path.read_bytes()
    if hashlib.sha256(compressed).hexdigest() != sha:
        raise ValueError(f"特征向量包校验失败: {shard}")
    payload = gzip.decompress(compressed)
    (hlen,) = struct.unpack("<I", payload[:4])
    header = json.loads(payload[4 : 4 + hlen].decode("utf-8"))
    dim = int(header["dim"])
    if header["model_fp"] != model_fp or dim != meta["dim"]:
        raise ValueError("特征包模型或维度不匹配")
    fids: list[str] = list(header["face_ids"])
    mat = np.frombuffer(payload[4 + hlen :], dtype="<f2").reshape(len(fids), dim).astype("<f4")
    # Re-normalize unit length after float16 quantization
    norms = np.maximum(np.linalg.norm(mat, axis=1, keepdims=True), 1e-6)
    mat = (mat / norms).astype("<f4")
    return [(fid, mat[i].tobytes(), dim) for i, fid in enumerate(fids)]
