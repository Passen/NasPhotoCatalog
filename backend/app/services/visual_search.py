"""Local-only image retrieval. The reference and its features never enter either cache."""
from __future__ import annotations

import io
import os
import sqlite3
import stat
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NamedTuple

import cv2
import numpy as np
from PIL import Image, ImageOps

from ..database import Database
from .nas_folders import folder_filter

INVALID_IMAGE = "无法识别参考图片，请上传 JPG、PNG 或 WebP 图片"
MAX_PIXELS = 64_000_000
TOP_K = 48
VERSION = "v1:"
_POP = np.unpackbits(np.arange(256, dtype=np.uint8)[:, None], axis=1).sum(axis=1, dtype=np.uint8)
_CELLS = np.repeat(np.repeat(np.arange(16).reshape(4, 4), 16, 0), 16, 1).ravel() * 6
_POOL = ThreadPoolExecutor(max_workers=6, thread_name_prefix="visual")


def decode_reference(stream: io.BufferedIOBase) -> np.ndarray:
    # Check the canvas before allocating pixels, including for the fallback decoder.
    try:
        with Image.open(stream, formats=("JPEG", "PNG", "WEBP")) as im:
            if im.width * im.height > MAX_PIXELS or max(im.size) > 32768:
                raise ValueError("参考图片分辨率过高，请先缩小图片")
            try:
                im.draft("RGB", (720, 720))
                im.thumbnail((1280, 1280), Image.Resampling.LANCZOS)
                oriented = ImageOps.exif_transpose(im)
                return cv2.cvtColor(np.asarray(oriented.convert("RGB")), cv2.COLOR_RGB2BGR)
            except (OSError, SyntaxError, TypeError, ValueError, cv2.error):
                stream.seek(0)
                buf = bytearray()
                while chunk := stream.read(256 * 1024):
                    buf.extend(chunk)
                # OpenCV may synthesize a gray tail for truncated JPEGs.
                if im.format == "JPEG" and b"\xff\xd9" not in buf:
                    raise ValueError(INVALID_IMAGE)
                image = cv2.imdecode(np.frombuffer(buf, np.uint8), cv2.IMREAD_COLOR)
                if image is not None:
                    side = max(image.shape[:2])
                    if side > 1280:
                        return cv2.resize(image, (max(1, image.shape[1] * 1280 // side),
                                                  max(1, image.shape[0] * 1280 // side)),
                                          interpolation=cv2.INTER_AREA)
                    return image
    except (Image.DecompressionBombError, OSError, SyntaxError, TypeError, cv2.error) as exc:
        raise ValueError(INVALID_IMAGE) from exc
    raise ValueError(INVALID_IMAGE)


def _unit(x: np.ndarray) -> np.ndarray:
    return x / max(float(np.linalg.norm(x)), 1e-6)


def signature(bgr: np.ndarray) -> tuple[bytes, bytes, bytes]:
    """Two 64-bit hashes and 168 half floats (336 bytes)."""
    small = cv2.resize(bgr, (64, 64), interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    dct = cv2.dct(cv2.resize(gray, (32, 32), interpolation=cv2.INTER_AREA).astype(np.float32))
    ac = dct[:8, :8].flatten()
    ac[0] = 0
    phash = np.packbits(ac > np.median(ac[1:]))
    dhash = np.packbits(np.diff(cv2.resize(gray, (9, 8), interpolation=cv2.INTER_AREA).astype(np.int16)) > 0)

    gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0)
    gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1)
    mag, angle = cv2.cartToPolar(gx, gy, angleInDegrees=True)
    bins = ((angle.ravel() + 15) / 30).astype(np.int32) % 6
    hist = np.bincount(_CELLS + bins, weights=mag.ravel(), minlength=96).reshape(16, 6)
    hist /= np.maximum(np.linalg.norm(hist, axis=1, keepdims=True), 180)
    lab = cv2.resize(cv2.cvtColor(small, cv2.COLOR_BGR2LAB), (4, 4), interpolation=cv2.INTER_AREA)
    lum = lab[:, :, 0].astype(np.float32).ravel()
    layout = (lum - lum.mean()) / max(lum.std(), 8)
    chroma = (lab[:, :, 1:].astype(np.float32).reshape(-1, 2) - 128) / 32
    chroma -= chroma.mean(axis=0) * .65
    hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
    colors = cv2.calcHist([hsv], [0, 1], None, [8, 2], [0, 180, 0, 256])
    tones = cv2.calcHist([gray], [0], None, [8], [0, 256])
    vec = np.concatenate([.65 * _unit(hist.ravel()), .65 * _unit(layout),
                          .27 * _unit(chroma.ravel()), .22 * _unit(np.sqrt(colors.ravel())),
                          .16 * _unit(np.sqrt(tones.ravel()))])
    return phash.tobytes(), dhash.tobytes(), _unit(vec).astype("<f2").tobytes()


def _stamp(rel: str, st: os.stat_result) -> str:
    return f"{VERSION}{rel}:{st.st_size}:{st.st_mtime_ns}"


def index_thumb(db: Database, photo_id: str, rel: str, thumb: np.ndarray) -> None:
    """Reuse the in-memory 420px image. A concurrent removal must never recreate a photo."""
    try:
        stamp = _stamp(rel, (db.library_dir / rel).stat())
        _store(db, [(photo_id, stamp, *signature(thumb))])
    except (OSError, cv2.error):
        # Optional acceleration. Search retries missing entries from the local thumbnail.
        return


def _store(db, batch):
    with db._lock:
        started = not db._conn.in_transaction
        try:
            if started:
                db._conn.execute("BEGIN IMMEDIATE")
            db._conn.executemany(
                """INSERT OR REPLACE INTO photo_visual_sigs(photo_id,thumb_sig,phash,dhash,vec)
                   SELECT ?,?,?,?,? WHERE EXISTS (SELECT 1 FROM visible_photos WHERE id=?)""",
                [(*entry, entry[0]) for entry in batch],
            )
            if started:
                db._conn.commit()
                db.invalidate_read_cache()
        except BaseException:
            if started and db._conn.in_transaction:
                db._conn.rollback()
            raise


def _inventory(library: Path) -> dict[str, str]:
    folder = library / "cache/thumbs"
    if folder.resolve() != library.resolve() / "cache/thumbs":
        return {}
    files = {}
    try:
        # On Windows the enumeration already contains file sizes and timestamps.
        with os.scandir(folder) as entries:
            for entry in entries:
                if entry.name.endswith(".webp") and entry.is_file(follow_symlinks=False):
                    rel = "cache/thumbs/" + entry.name
                    files[rel] = _stamp(rel, entry.stat(follow_symlinks=False))
    except FileNotFoundError:
        pass
    return files


class Thumb(NamedTuple):
    pid: str
    rel: str
    stamp: str


def _read(db: Database, thumb: Thumb, lib_resolved: Path | None = None):
    try:
        if thumb.stamp.startswith(f"{VERSION}blob:"):
            row = db.fetchone("SELECT data FROM catalog_media WHERE key=?", ("thumb-" + thumb.pid,))
            if not row:
                return None
            data = row["data"]
        else:
            path = db.library_dir / thumb.rel
            resolved_base = lib_resolved if lib_resolved is not None else db.library_dir.resolve()
            if path.is_symlink() or path.resolve() != resolved_base / thumb.rel:
                return None
            data = path.read_bytes()
        if data:
            return cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    except (OSError, cv2.error):
        pass
    return None


def _stat_one(library: Path, rel: str, lib_resolved: Path | None = None) -> str | None:
    if not rel or ":" in rel or "\x00" in rel:
        return None
    rel_p = Path(rel)
    if (
        rel_p.is_absolute()
        or bool(rel_p.anchor)
        or ".." in rel_p.parts
        or rel_p.parent != Path("cache/thumbs")
        or rel_p.suffix.lower() != ".webp"
    ):
        return None
    p = library / rel_p
    try:
        st = p.stat(follow_symlinks=False)
        if (
            not stat.S_ISREG(st.st_mode)
            or getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        ):
            return None
        resolved_base = lib_resolved if lib_resolved is not None else library.resolve()
        if p.resolve(strict=True) != resolved_base / rel_p:
            return None
        return _stamp(rel, st)
    except OSError:
        return None


def _dir_mtime_ns(library: Path) -> int:
    try:
        return (library / "cache" / "thumbs").stat().st_mtime_ns
    except OSError:
        return 0


def _mask_pack(pack, allowed_ids: set[str]):
    pids, rels, stamps, ph, dh, vectors = pack
    idx = [i for i, pid in enumerate(pids) if pid in allowed_ids]
    if not idx:
        return None
    arr = np.asarray(idx, dtype=np.intp)
    return (
        tuple(pids[i] for i in idx),
        tuple(rels[i] for i in idx),
        tuple(stamps[i] for i in idx),
        ph[arr],
        dh[arr],
        vectors[arr],
    )


def _candidates(db: Database, reader: bool, folder: str, people: str):
    conditions, params = ["p.archived=0"], []
    folder_filter(folder, conditions, params)
    for person in dict.fromkeys(s.strip() for s in people.split(",") if s.strip()):
        conditions.append("p.id IN (SELECT photo_id FROM faces WHERE person_id=? AND is_background=0)")
        params.append(person)

    snap_token = db.photo_data_token()
    snap_dir_mtime = _dir_mtime_ns(db.library_dir)
    snap_thumb_seq = getattr(db, "thumb_write_seq", 0)
    with db.visual_lock:
        full_entry = db.visual_cache.get("full")

    # Fast path 1: Reuse the single cached full-library float16 matrix!
    # Bound to photo_data_token() + thumb_write_seq so daily face naming/retraining NEVER invalidates visual cache.
    if (
        full_entry
        and full_entry["token"] == snap_token
        and full_entry["reader"] == reader
        and full_entry.get("thumb_seq") == snap_thumb_seq
    ):
        full_count = len(full_entry["pack"][0])
        full_valid = (
            (full_count >= 1000 and full_entry["dir_mtime"] == snap_dir_mtime)
            or (full_count < 1000 and full_entry["inventory"] == _inventory(db.library_dir))
        )
        if full_valid:
            if not folder and not people:
                return full_entry["pack"]
            def _load_allowed(conn):
                cursor = conn.cursor()
                cursor.row_factory = None
                return {
                    r[0]
                    for r in cursor.execute(
                        f"SELECT p.id FROM photos p WHERE {' AND '.join(conditions)}", params
                    ).fetchall()
                }

            allowed = db.read_query(_load_allowed)
            if not allowed:
                return None
            return _mask_pack(full_entry["pack"], allowed)

    media = "LEFT JOIN catalog_media m ON m.key='thumb-'||p.id"
    stamp_col = "m.rowid"

    def _load_rows(conn):
        cursor = conn.cursor()
        cursor.row_factory = None
        return cursor.execute(
            f"""SELECT p.id,p.thumb_rel_path,{stamp_col},s.thumb_sig,s.phash,s.dhash,s.vec
                FROM photos p {media} LEFT JOIN photo_visual_sigs s ON s.photo_id=p.id
                WHERE {' AND '.join(conditions)}""", params).fetchall()

    # Capture snapshot BEFORE _load_rows and _inventory to eliminate TOCTOU stale-cache stamping.
    snap_token = db.photo_data_token()
    snap_dir_mtime = _dir_mtime_ns(db.library_dir)
    snap_thumb_seq = getattr(db, "thumb_write_seq", 0)
    rows = db.read_query(_load_rows)

    lib_resolved = db.library_dir.resolve()
    # For scoped queries (folder/people), stat ONLY the matched rows instead of walking 130k thumbs!
    scoped = bool(folder or people)
    if scoped and len(rows) <= 2000:
        inventory: dict[str, str] = {}
        for _, rel, rowid, *_ in rows:
            if rel and rel not in inventory:
                st_str = _stat_one(db.library_dir, rel, lib_resolved)
                if st_str:
                    inventory[rel] = st_str
    else:
        inventory = _inventory(db.library_dir)

    available, missing = [], []
    for pid, rel, rowid, cached, ph, dh, vec in rows:
        stamp = inventory.get(rel) or (f"{VERSION}blob:{rowid}:{rel}" if rowid else None)
        if not stamp:
            continue
        if cached == stamp and len(ph) == len(dh) == 8 and len(vec) == 336:
            available.append((pid, rel, stamp, ph, dh, vec))
        else:
            missing.append(Thumb(pid, rel, stamp))

    def rebuild(thumb):
        bgr = _read(db, thumb, lib_resolved)
        if bgr is not None:
            return (thumb, *signature(bgr))

    for i in range(0, len(missing), 96):
        batch = [r for r in _POOL.map(rebuild, missing[i:i + 96]) if r is not None]
        if batch:
            _store(db, [(t.pid, t.stamp, ph, dh, v) for t, ph, dh, v in batch])
            available.extend((*t, *parts) for t, *parts in batch)
    if not available:
        return None
    pids = tuple(row[0] for row in available)
    rels = tuple(row[1] for row in available)
    stamps = tuple(row[2] for row in available)
    ph, dh, vectors = (np.frombuffer(b"".join(row[i] for row in available), dtype).reshape(len(available), -1)
                       for i, dtype in enumerate(("u1", "u1", "<f2"), 3))
    # Keep vectors as float16 in RAM (~44 MB vs ~87 MB float32 at 130k photos) and avoid 130k Thumb NamedTuples.
    result = pids, rels, stamps, ph, dh, vectors
    # Retain ONLY ONE single full-library feature matrix in memory (prevents 4x RAM duplication!).
    if not scoped:
        with db.visual_lock:
            if not getattr(db, "is_closed", getattr(db, "_closed", False)):
                try:
                    cur_token = db.photo_data_token()
                except sqlite3.ProgrammingError:
                    cur_token = None
                if (
                    cur_token == snap_token
                    and getattr(db, "thumb_write_seq", 0) == snap_thumb_seq
                    and _dir_mtime_ns(db.library_dir) == snap_dir_mtime
                    and not getattr(db, "is_closed", getattr(db, "_closed", False))
                ):
                    db.visual_cache.clear()
                    db.visual_cache["full"] = {
                        "token": snap_token,
                        "thumb_seq": snap_thumb_seq,
                        "reader": reader,
                        "dir_mtime": snap_dir_mtime,
                        "inventory": inventory if len(available) < 1000 else None,
                        "pack": result,
                    }
    return result


def _coarse(queries, ph, dh, vectors):
    # Rows correspond to 0/90/270 degrees. Keep only the best orientation per id.
    query = [signature(img) for img in queries]
    qvec = np.frombuffer(b"".join(r[2] for r in query), "<f2").reshape(len(query), -1).astype(np.float32)
    n = len(vectors)
    scores = np.empty((len(query), n), dtype=np.float32)
    # Chunked float16 -> float32 upcast keeps peak scratch memory tiny (< 11 MB) with identical float32 accuracy.
    chunk_sz = 16384
    for start in range(0, n, chunk_sz):
        end = min(n, start + chunk_sz)
        scores[:, start:end] = np.einsum("ik,jk->ij", qvec, vectors[start:end].astype(np.float32))
    scores *= .52
    for i, (qp, qd, _) in enumerate(query):
        hp = _POP[ph ^ np.frombuffer(qp, "u1")].sum(axis=1)
        hd = _POP[dh ^ np.frombuffer(qd, "u1")].sum(axis=1)
        scores[i] += .28 * (1 - hp / 32) + .20 * (1 - hd / 32)
    return scores.max(axis=0), scores.argmax(axis=0)


class Detail(NamedTuple):
    gray: np.ndarray
    points: np.ndarray
    descriptors: np.ndarray | None
    mean: np.ndarray


def _detail(bgr):
    image = cv2.resize(bgr, (192, 192), interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    equal = cv2.createCLAHE(clipLimit=2., tileGridSize=(4, 4)).apply(gray)
    # Four octaves suffice on this fixed-size patch. Tiny octaves add noise and cost.
    orb = cv2.ORB_create(nfeatures=320, nlevels=4, fastThreshold=12, edgeThreshold=14)
    keypoints, desc = orb.detectAndCompute(equal, None)
    points = cv2.KeyPoint_convert(keypoints) if keypoints else np.empty((0, 2), np.float32)
    small = cv2.resize(equal, (80, 80), interpolation=cv2.INTER_AREA)
    return Detail(cv2.GaussianBlur(small, (3, 3), .7), points, desc, np.asarray(cv2.mean(image)[:3]))


def _refine(a: Detail, b: Detail, coarse: float) -> float:
    # Central template tolerates small border edits, translations and rescaling.
    spread = [cv2.meanStdDev(img)[1].item() for img in (a.gray, b.gray)]
    if min(spread) < 2:
        diff = float(np.abs(a.mean - b.mean).mean())
        corr = max(0., 1 - diff / 90) if max(spread) < 5 else 0.
        return float(np.clip(.25 * coarse + .75 * corr, 0, 1))
    corr = 0.
    for width in (64, 60, 56):
        target = cv2.resize(a.gray[8:72, 8:72], (width, width))
        corr = max(corr, cv2.minMaxLoc(cv2.matchTemplate(b.gray, target, cv2.TM_CCOEFF_NORMED))[1])
    matches = 0
    if a.descriptors is not None and b.descriptors is not None and len(b.descriptors) >= 2:
        pairs = cv2.BFMatcher(cv2.NORM_HAMMING).knnMatch(a.descriptors, b.descriptors, k=2)
        valid = [(m.queryIdx, m.trainIdx) for m, n in pairs if m.distance < .77 * n.distance]
        if valid:
            src, dst = np.asarray(valid).T
            matches = np.count_nonzero(np.abs(a.points[src] - b.points[dst]).max(axis=1) < 28)
    local = min(1., matches / 32)
    # Low-detail photos rely on structural agreement when ORB finds few keypoints.
    score = .42 * coarse + .58 * corr
    score = max(score, .25 * coarse + .35 * corr + .40 * local)
    return float(np.clip(score, 0., 1.))


def search(db: Database, reader: bool, stream, *, folder="", person_ids="", limit=30, min_score=.45):
    bgr = decode_reference(stream)
    queries = [bgr, cv2.rotate(bgr, cv2.ROTATE_90_CLOCKWISE), cv2.rotate(bgr, cv2.ROTATE_90_COUNTERCLOCKWISE)]
    candidates = _candidates(db, reader, folder, person_ids)
    if not candidates:
        return 0, []
    pids, rels, stamps, ph, dh, vectors = candidates
    scores, rotations = _coarse(queries, ph, dh, vectors)
    k = max(limit, TOP_K)
    if len(scores) > k * 2:
        subset = np.argpartition(-scores, k - 1)[:k]
        cutoff = scores[subset].min()
        higher = subset[scores[subset] > cutoff]
        subset = np.concatenate((higher, np.flatnonzero(scores == cutoff)[:k - len(higher)]))
        best = subset[np.lexsort((subset, -scores[subset]))]
    else:
        best = np.argsort(-scores, kind="stable")[:k]
    details = [_detail(image) for image in queries]
    lib_resolved = db.library_dir.resolve()

    def rank(i):
        thumb = Thumb(pids[i], rels[i], stamps[i])
        image = _read(db, thumb, lib_resolved)
        if image is not None:
            score = _refine(details[rotations[i]], _detail(image), float(scores[i]))
            if score >= min_score:
                return thumb.pid, round(score, 4)

    matches = [match for match in _POOL.map(rank, best) if match]
    matches.sort(key=lambda m: (-m[1], m[0]))
    return len(pids), matches[:limit]
