"""Recover on-demand face media from a verified original or its local thumbnail."""
from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager
import json
import math
import re
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np
import rawpy

from ..config import config_manager
from ..database import Database, vec_to_blob
from ..runtime import runtime
from .catalog import indexed_source
from .face_engine import FaceEngine
from .library import decode_reduced_bgr, resize_limit, sha256_file
from .media_store import MediaStore
from .review_actions import StaleReview
from .sync.merge import _bbox_iou

_crop_locks_guard = threading.Lock()
_crop_locks: dict[str, tuple[threading.RLock, int]] = {}


@contextmanager
def _face_lock(lock_key: str):
    """Per-face reentrant singleflight lock serializing crop recovery and foreground promotion writes."""
    with _crop_locks_guard:
        entry = _crop_locks.get(lock_key)
        if entry is None:
            lk = threading.RLock()
            _crop_locks[lock_key] = (lk, 1)
        else:
            lk, count = entry
            _crop_locks[lock_key] = (lk, count + 1)
    try:
        with lk:
            yield
    finally:
        with _crop_locks_guard:
            cur = _crop_locks.get(lock_key)
            if cur is not None:
                lk_cur, count = cur
                if count <= 1:
                    _crop_locks.pop(lock_key, None)
                else:
                    _crop_locks[lock_key] = (lk_cur, count - 1)


_ROW_SELECT = """SELECT f.id,f.photo_id,f.x,f.y,f.w,f.h,f.is_background,f.crop_rel_path,
                  f.landmarks_json,f.yaw,f.pitch,f.det_score,f.sharpness,f.salience_score,
                  f.embedding IS NOT NULL AND f.embedding_dim>0 AS embedded,
                  p.jpg_rel_path,p.raw_rel_path,p.source_signature,p.use_raw,p.width,p.height,p.thumb_rel_path
           FROM faces f JOIN photos p ON p.id=f.photo_id"""


def _row(db, fid):
    return db.fetchone(f"{_ROW_SELECT} WHERE f.id=? AND p.archived=0", (fid,))


def _valid_box(row) -> bool:
    if not all(isinstance(row[k], (float, int)) and 0 <= row[k] <= 1 for k in ("x", "y", "w", "h")):
        return False
    return bool(row["w"] and row["h"] and row["x"] + row["w"] <= 1.0001 and row["y"] + row["h"] <= 1.0001)


def _needs_features(row) -> bool:
    return bool(
        not row["embedded"]
        or row["landmarks_json"] in (None, "", "[]")
        or row["yaw"] is None
        or row["pitch"] is None
        or not row["det_score"]
    )


def _frame(store, row, settings, *, preview=False) -> tuple[np.ndarray | None, bool]:
    # Browsing a page of deferred faces should not fetch dozens of originals from
    # the NAS. Promotion still prefers the verified original for recognition.
    if preview:
        thumb = _thumbnail(store, row)
        if thumb is not None:
            return thumb, False
    root = Path(settings.photo_root)
    try:
        src = indexed_source(root, row)
        # The primary component is content-addressed. A renamed duplicate can have
        # its own photo ID while retaining the original digest in nas_variants.
        if (src == root / (row["jpg_rel_path"] or row["raw_rel_path"])
                and re.fullmatch("[a-f0-9]{64}", row["photo_id"])):
            digest = sha256_file(src)
            if digest != row["photo_id"] and not store.db.fetchone(
                "SELECT 1 FROM nas_variants WHERE digest=? AND photo_id=?", (digest, row["photo_id"])
            ):
                raise ValueError("照片内容已变化")
        img = decode_reduced_bgr(src, orig_w=row["width"], orig_h=row["height"])
        if indexed_source(root, row) == src:
            return resize_limit(img, 1600), True
    except (ValueError, OSError, RuntimeError, TypeError, cv2.error, rawpy.LibRawError):
        pass
    if preview:
        return None, False
    thumb = _thumbnail(store, row)
    return (thumb, False) if thumb is not None else (None, False)


def _thumbnail(store, row):
    # Local files and legacy blobs only. Never follow a thumbnail hint into another cache.
    hint = row["thumb_rel_path"] or ""
    pid = row["photo_id"]
    if Path(hint).parent != Path("cache/thumbs") or Path(hint).stem not in {pid, pid[:16]}:
        hint = ""
    try:
        raw = store.read_local_bytes_for_publish("thumb-" + row["photo_id"], hint)
        if raw:
            return cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
    except (ValueError, OSError, cv2.error):
        pass
    return None


def _crop(img, row):
    h, w = img.shape[:2]
    x, y = row["x"] * w, row["y"] * h
    bw, bh = row["w"] * w, row["h"] * h
    pad = max(bw, bh) * .32
    region = img[max(0, round(y - 1.15 * pad)):round(y + bh + .9 * pad),
                 max(0, round(x - pad)):round(x + bw + pad)]
    if region.size:
        resized = cv2.resize(region, (160, 160), interpolation=cv2.INTER_AREA)
        ok, data = cv2.imencode(".webp", resized, [cv2.IMWRITE_WEBP_QUALITY, 85])
        if ok:
            return data.tobytes()
    return None


def _extract_face_fields(row, found, engine) -> dict:
    matches = [f for f in found if _bbox_iou(row, f) >= .55]
    if len(matches) != 1:
        return {}
    face = matches[0]
    fields = {}
    vec = np.asarray(face.get("embedding"), dtype=np.float32)
    if (not row["embedded"] and vec.ndim == 1 and vec.size == getattr(engine, "embedding_dim", 512)
            and np.isfinite(vec).all() and 0 < np.linalg.norm(vec) < math.inf):
        fields["embedding"], fields["embedding_dim"] = vec_to_blob(vec)
    for key in ("sharpness", "det_score", "salience_score", "yaw", "pitch"):
        missing = row[key] is None or (key not in ("yaw", "pitch") and not row[key])
        if missing and face.get(key) is not None and math.isfinite(face[key]):
            fields[key] = float(face[key])
    points = np.asarray(face.get("landmarks"))
    if row["landmarks_json"] in (None, "", "[]") and points.shape == (5, 2) and np.isfinite(points).all():
        fields["landmarks_json"] = json.dumps(points.tolist())
    return fields


def _features_for_photo(db, rows, img, settings) -> dict[str, dict]:
    """Run face detection ONCE for a photo and extract verified fields for each matching row."""
    if not rows:
        return {}
    try:
        engine = runtime.face_engine
        photo_id = rows[0]["photo_id"]
        if isinstance(engine, FaceEngine):
            if len(rows) == 1:
                r0 = rows[0]
                found = engine.detect_and_analyze(
                    img, photo_id, db.library_dir, settings,
                    review_match=lambda face: _bbox_iou(r0, face) >= .55,
                )
            else:
                found = engine.detect_and_analyze(
                    img, photo_id, db.library_dir, settings,
                    review_match=lambda face: any(_bbox_iou(r, face) >= .55 for r in rows),
                    allow_multiple_review=True,
                )
        else:
            # Older backends generate every crop. Keep those scratch files isolated.
            with tempfile.TemporaryDirectory(dir=db.library_dir, prefix=".npc-face-") as work:
                found = engine.detect_and_analyze(img, photo_id, Path(work), settings)
        return {row["id"]: _extract_face_fields(row, found, engine) for row in rows}
    except Exception:
        # Optional native inference can fail independently of decoding or manual review.
        return {}


def _features(db, row, img, settings):
    return _features_for_photo(db, [row], img, settings).get(row["id"], {})


@dataclass
class PreparedFace:
    row: dict
    fields: dict

    def apply_in(self, db, conn):
        fid = self.row["id"]
        if self.row != _row(db, fid):
            raise StaleReview("照片或人脸已变化，请刷新后重新标注")
        if self.fields:
            cols = ",".join(f"{key}=?" for key in self.fields)
            conn.execute(f"UPDATE faces SET {cols} WHERE id=?", (*self.fields.values(), fid))


def _write_crop_safe(
    db: Database,
    store: MediaStore,
    row: dict,
    img: np.ndarray,
    key: str,
    rel: str,
    *,
    preview_only: bool = False,
    no_overwrite: bool = False,
) -> str | None:
    fid = row["id"]
    try:
        data = _crop(img, row)
        if not data:
            return None
        lock_key = f"{db.library_dir.resolve()}::{fid}"
        with _face_lock(lock_key):
            live = _row(db, fid)
            if live != row:
                return None
            if preview_only and (not live["is_background"] or bool(live["crop_rel_path"])):
                return None
            if (preview_only or no_overwrite) and store.has_local(key, rel):
                return rel
            if store.put_local(rel, data):
                return rel
    except (ValueError, OSError, cv2.error):
        pass
    if store.has_local(key, rel):
        return rel
    return None


def _prepare(db, fid, *, promote, preview: bool | None = None):
    settings = config_manager.settings
    row = _row(db, fid)
    if not row or (promote and (not row["is_background"] or settings.is_readonly)):
        return None
    if not _valid_box(row):
        return None
    store = MediaStore(db)
    key = "face-" + fid
    rel = store._default_rel_path(key)
    if not rel:
        return None
    hint = row["crop_rel_path"] or ""
    if Path(hint).parent != Path("cache/faces") or not store._safe_local_path(hint):
        hint = ""
    # Only treat an existing crop as final when crop_rel_path was already persisted on the DB row;
    # a blurry 420px preview cached by GET /crop must be upgraded from the 1600px original on promotion.
    persisted_crop = bool(promote and hint and store.read_local_bytes_for_publish(key, hint) is not None)
    fields = {}
    img = None
    from_original = False
    need_features = promote and _needs_features(row)
    use_preview = (not promote) if preview is None else bool(preview)
    if not persisted_crop or need_features:
        img, from_original = _frame(store, row, settings, preview=use_preview)
    if persisted_crop:
        fields["crop_rel_path"] = hint if (db.library_dir / hint).is_file() else rel
    elif img is not None:
        written = _write_crop_safe(db, store, row, img, key, rel, preview_only=use_preview, no_overwrite=not promote)
        if written:
            fields["crop_rel_path"] = written
    # CRITICAL: Never extract permanent embeddings/landmarks from a 420px thumbnail fallback!
    if need_features and img is not None and from_original:
        fields.update(_features(db, row, img, settings))
    return PreparedFace(row, fields)


def recover_crop(db: Database, face_id: str) -> str | None:
    """GET may populate the private media cache but never changes catalog rows."""
    lock_key = f"{db.library_dir.resolve()}::{face_id}"
    with _face_lock(lock_key):
        live = _row(db, face_id)
        if not live:
            return None
        store = MediaStore(db)
        key = "face-" + face_id
        rel = store._default_rel_path(key)
        if rel and store.has_local(key, rel):
            return rel
        # Missing foreground crops recover from the verified 1600px original first (falling back
        # to thumbnail only if offline); background faces use lightweight thumbnail preview.
        result = _prepare(db, face_id, promote=False, preview=bool(live["is_background"]))
        if result and result.fields.get("crop_rel_path"):
            return result.fields["crop_rel_path"]
        if rel and store.has_local(key, rel) and _row(db, face_id):
            return rel
        return None


def prepare_foreground(db: Database, face_id: str) -> PreparedFace | None:
    """Decode off-lock. Apply the verified result in the same transaction as promotion."""
    return _prepare(db, face_id, promote=True)


def prepare_foreground_batch(db: Database, face_ids: list[str]) -> dict[str, PreparedFace]:
    """Batch-prepare background faces grouped by photo_id so each photo is decoded/detected at most ONCE."""
    settings = config_manager.settings
    if settings.is_readonly or not face_ids:
        return {}
    unique_ids = list(dict.fromkeys(face_ids))
    rows_by_photo: dict[str, list[dict]] = defaultdict(list)
    for start in range(0, len(unique_ids), 500):
        chunk = unique_ids[start : start + 500]
        ph = ",".join("?" for _ in chunk)
        for row in db.fetchall(f"{_ROW_SELECT} WHERE f.id IN ({ph}) AND p.archived=0", tuple(chunk)):
            if row["is_background"] and _valid_box(row):
                rows_by_photo[row["photo_id"]].append(row)

    if not rows_by_photo:
        return {}

    store = MediaStore(db)
    prepared: dict[str, PreparedFace] = {}
    for photo_rows in rows_by_photo.values():
        items: list[tuple[dict, str, str, str, bool, bool]] = []
        need_any_img = False
        for row in photo_rows:
            fid = row["id"]
            key = "face-" + fid
            rel = store._default_rel_path(key)
            if not rel:
                continue
            hint = row["crop_rel_path"] or ""
            if Path(hint).parent != Path("cache/faces") or not store._safe_local_path(hint):
                hint = ""
            persisted_crop = bool(hint and store.read_local_bytes_for_publish(key, hint) is not None)
            need_feat = _needs_features(row)
            if not persisted_crop or need_feat:
                need_any_img = True
            items.append((row, key, rel, hint, persisted_crop, need_feat))

        img, from_original = _frame(store, photo_rows[0], settings, preview=False) if need_any_img else (None, False)
        feat_map: dict[str, dict] = {}
        if img is not None and from_original:
            feat_rows = [row for row, _, _, _, _, need_feat in items if need_feat]
            if feat_rows:
                feat_map = _features_for_photo(db, feat_rows, img, settings)

        for row, key, rel, hint, persisted_crop, need_feat in items:
            fields: dict = {}
            if persisted_crop:
                fields["crop_rel_path"] = hint if (db.library_dir / hint).is_file() else rel
            elif img is not None:
                written = _write_crop_safe(db, store, row, img, key, rel)
                if written:
                    fields["crop_rel_path"] = written
            if need_feat and from_original and row["id"] in feat_map:
                fields.update(feat_map[row["id"]])
            prepared[row["id"]] = PreparedFace(row, fields)
    return prepared
