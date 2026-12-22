"""Explicit, two-step collection of abandoned v3 uploads, never revision history."""
from __future__ import annotations

import hashlib
import json
import re
import stat
import time
from pathlib import Path

from ...config import AppSettings
from .engine import V3_LOCK, V3_MANIFEST, _v3_root
from .locking import smb_commit_lock
from .packs import PACK_MAGIC

GRACE_DAYS = 7
_PACK = re.compile(r"pack-[0-9a-f]{12}")
_PACK_FILE = re.compile(r"(pack-[0-9a-f]{12})\.(npcp|idx\.json)")
_LOG_FILE = re.compile(r"[0-9a-f]{16}\.jsonl\.gz")
_EMB_FP = re.compile(r"[A-Za-z0-9_-]+")
_EMB_FILE = re.compile(r"[0-9a-f]{16}\.npce\.gz")
_STALE = "NAS 内容已变化，请重新预览清理范围"


def _regular(path: Path, *, directory: bool = False):
    info = path.lstat()
    if (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
            or (not directory and info.st_nlink != 1)):
        raise ValueError(f"发现链接或特殊文件，已停止清理：{path.name}")
    return info


def _root(settings: AppSettings) -> Path:
    if settings.is_readonly or settings.catalog_role == "reader":
        raise ValueError("只读模式无法清理同步数据")
    root = _v3_root(settings)
    if not root.is_absolute() or ".." in root.parts:
        raise ValueError("请先设置 NAS 共享目录的完整路径")
    # Do not follow symlinks or NTFS junctions, including those above v3.
    for parent in [*reversed(root.parents), root]:
        _regular(parent, directory=True)
    return root


def _require(valid) -> None:
    if not valid:
        raise ValueError("NAS 版本记录不完整或格式异常，已停止清理")


def _revision_name(doc: dict) -> str:
    revision, commit = doc["revision"], doc["commit_id"]
    _require(type(revision) is int and revision > 0 and re.fullmatch(r"[a-f0-9]{16}", commit))
    return f"{revision:06d}-{commit}.json"


def _references(root: Path, digest) -> tuple[int, set[str], set[str]]:
    """Include detached revisions after rollback, not just the manifest's current branch."""
    def read(path: Path):
        _regular(path)
        raw = path.read_bytes()
        digest.update(hashlib.sha256(raw).digest())
        doc = json.loads(raw)
        _require(doc["protocol"] == 3)
        return doc

    def protect_packs(packs):
        _require(isinstance(packs, list))
        for pack in packs:
            _require(_PACK.fullmatch(pack))
            protected.update((f"packs/{pack}.npcp", f"packs/{pack}.idx.json"))

    def protect_log(folder, name, sha):
        _require(re.fullmatch("[0-9a-f]{64}", sha) and name == sha[:16] + ".jsonl.gz")
        protected.add(f"{folder}/{name}")

    def protect_embeddings(shards):
        if shards is None:
            return
        _require(isinstance(shards, list))
        for sh in shards:
            _require(isinstance(sh, dict))
            fp = sh.get("model_fp")
            shard = sh.get("shard")
            sha = sh.get("sha256")
            _require(
                isinstance(fp, str) and _EMB_FP.fullmatch(fp)
                and isinstance(shard, str) and isinstance(sha, str)
                and re.fullmatch(r"[0-9a-f]{64}", sha)
                and shard == sha[:16] + ".npce.gz"
            )
            protected_embeddings.add(f"embeddings/{fp}/{shard}")

    protected: set[str] = set()
    protected_embeddings: set[str] = set()
    manifest = read(root / V3_MANIFEST)
    _require(manifest["catalog_id"] and manifest["revision_file"] == _revision_name(manifest))
    protect_packs(manifest["all_packs"])
    protect_embeddings(manifest.get("embedding_shards"))
    revisions = root / "revisions"
    _regular(revisions, directory=True)
    parents, checkpoints = {}, set()
    for path in sorted(revisions.iterdir()):
        if path.suffix.lower() != ".json":
            continue
        doc = read(path)
        _require(path.name == _revision_name(doc) and doc["catalog_id"] == manifest["catalog_id"])
        parents[path.name] = doc["parent_commit"]
        protect_packs(doc["all_packs"])
        protect_packs(doc["added_packs"])
        protect_embeddings(doc.get("embedding_shards"))
        if doc["snapshot"] is not None:
            snap = doc["snapshot"]
            protect_log("snapshots", snap["file"], snap["sha256"])
            checkpoints.add(path.name)
        if doc["ops_file"] is not None:
            protect_log("operations", doc["ops_file"], doc["ops_sha256"])
        else:
            _require(doc["ops_count"] == 0 and not doc["ops_sha256"])
    for name, parent in parents.items():
        number = int(name.split("-")[0])
        if number == 1:
            _require(parent == "" and name in checkpoints)
        else:
            _require(f"{number - 1:06d}-{parent}.json" in parents)
    history = manifest["history"]
    _require(isinstance(history, list) and len(history) == manifest["revision"])
    previous = ""
    for number, entry in enumerate(history, start=1):
        _require(entry["revision"] == number and entry["file"] == _revision_name(entry)
                 and parents.get(entry["file"]) == previous)
        previous = entry["commit_id"]
    _require(previous == manifest["commit_id"] and manifest["checkpoint_file"] in checkpoints)
    return manifest["revision"], protected, protected_embeddings


def _fingerprint(path: Path) -> tuple[int, ...]:
    info = _regular(path)
    return info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_dev, info.st_ino


def _recognized(path: Path, size: int) -> bool:
    """Foreign files with a similar name are not eligible for deletion."""
    with path.open("rb") as stream:
        if path.suffix == ".npcp":
            return stream.read(len(PACK_MAGIC)) == PACK_MAGIC
        if path.suffix == ".json":
            if size > 16 * 1024 * 1024:
                return False
            try:
                idx = json.load(stream)
            except (ValueError, UnicodeError):
                return False
            return (isinstance(idx, dict) and idx.get("pack") == path.name.split(".")[0]
                    and isinstance(idx.get("entries"), dict))
        if stream.read(2) != b"\x1f\x8b":
            return False
        stream.seek(0)
        return hashlib.file_digest(stream, "sha256").hexdigest()[:16] == path.name[:16]


def _plan(root: Path):
    digest = hashlib.sha256(str(root).encode("utf-8"))
    try:
        revision, protected, protected_embeddings = _references(root, digest)
    except (KeyError, TypeError, json.JSONDecodeError, FileNotFoundError) as exc:
        raise ValueError("找不到完整的 NAS v3 同步记录，已停止清理") from exc
    cutoff = time.time_ns() - GRACE_DAYS * 86400 * 1_000_000_000
    candidates = {}
    keep_packs = set()
    for folder in ("packs", "snapshots", "operations"):
        directory = root / folder
        try:
            _regular(directory, directory=True)
        except FileNotFoundError:
            continue
        pattern = _PACK_FILE if folder == "packs" else _LOG_FILE
        for path in sorted(directory.iterdir()):
            match = pattern.fullmatch(path.name)
            if not match:
                continue
            key = f"{folder}/{path.name}"
            info = _fingerprint(path)
            if key in protected:
                protected.remove(key)
            elif info[1] < cutoff and _recognized(path, info[0]):
                candidates[key] = info
            elif folder == "packs":
                # A newly uploaded index or unrecognized counterpart protects both files.
                keep_packs.add(match[1])
    for pack in keep_packs:
        candidates.pop(f"packs/{pack}.npcp", None)
        candidates.pop(f"packs/{pack}.idx.json", None)
    emb_dir = root / "embeddings"
    try:
        _regular(emb_dir, directory=True)
    except FileNotFoundError:
        emb_dir = None
    if emb_dir is not None:
        for sub in sorted(emb_dir.iterdir()):
            if not _EMB_FP.fullmatch(sub.name):
                continue
            _regular(sub, directory=True)
            for path in sorted(sub.iterdir()):
                if not _EMB_FILE.fullmatch(path.name):
                    continue
                key = f"embeddings/{sub.name}/{path.name}"
                info = _fingerprint(path)
                if key in protected_embeddings:
                    continue
                if info[1] < cutoff and _recognized(path, info[0]):
                    candidates[key] = info
    _require(not protected)
    digest.update(json.dumps(candidates, sort_keys=True).encode("utf-8"))
    return {
        "plan_id": digest.hexdigest(), "revision": revision, "grace_days": GRACE_DAYS,
        "file_count": len(candidates), "total_bytes": sum(info[0] for info in candidates.values()),
    }, candidates


def preview_cleanup(settings: AppSettings) -> dict:
    return _plan(_root(settings))[0]


def cleanup(settings: AppSettings, plan_id: str) -> dict:
    root = _root(settings)
    lock = root / V3_LOCK
    try:
        _regular(lock)
    except FileNotFoundError:
        pass
    with smb_commit_lock(lock):
        plan, candidates = _plan(root)
        if plan["plan_id"] != plan_id:
            raise ValueError(_STALE)
        removed = freed = 0
        for key, info in candidates.items():
            path = root / key
            _regular(path.parent, directory=True)
            if _fingerprint(path) != info:
                raise ValueError(_STALE)
            path.unlink()
            removed += 1
            freed += info[0]
        return {"removed_files": removed, "freed_bytes": freed}
