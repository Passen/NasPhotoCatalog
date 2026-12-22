"""Layered Unknown-People Review & Cross-Cluster Similarity Merge Service.

Designed for 130k-500k scale:
  - Separates high-frequency unknown clusters (face_count >= 2) from singleton noise (~81k 1-face clusters)
    using the covering index `idx_faces_unassigned_cluster_cover`.
  - Computes cosine merge candidates across the top-N multi-face clusters directly from existing SQLite
    embeddings in bounded RAM (< 10 MB) and sub-second latency, honoring persistent `cluster_rejections`
    keyed by permanent representative face IDs.
"""
from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from itertools import islice
import heapq
import sqlite3
from typing import Any

import numpy as np

from ..database import Database, now_iso
from . import review_actions

_VISIBLE = "CROSS JOIN photos p INDEXED BY idx_visible_ids ON p.id=f.photo_id AND p.archived=0"
_UNASSIGNED = "f.is_background=0 AND f.assignment_source='unassigned' AND f.cluster_id IS NOT NULL"
_FACE_LIGHT_COLS = (
    "f.id, f.photo_id, f.x, f.y, f.w, f.h, f.det_score, f.sharpness, f.salience_score, "
    "f.yaw, f.pitch, f.is_background, f.crop_rel_path, f.person_id, "
    "f.suggested_person_id, f.cluster_id, f.assignment_source, f.confidence"
)


def _canonical_pair(a: str, b: str) -> tuple[str, str]:
    return (a, b) if a <= b else (b, a)


def cluster_groups_cached(db: Database) -> tuple[tuple[int, int], ...]:
    """Return cached `(cluster_id, face_count)` tuples sorted DESC by face_count."""
    visible = _VISIBLE if db.has_archived_photos() else ""
    scan = f"FROM faces f INDEXED BY idx_faces_unassigned_cluster_cover {visible} WHERE {_UNASSIGNED}"

    def _query(conn: sqlite3.Connection) -> tuple[tuple[int, int], ...]:
        return tuple(
            (int(r[0]), int(r[1]))
            for r in conn.execute(
                f"SELECT f.cluster_id, COUNT(*) {scan} GROUP BY f.cluster_id ORDER BY COUNT(*) DESC, f.cluster_id"
            )
        )

    return db.cached_query("cluster_counts:" + visible, _query, immutable=True)


def cluster_tier_stats(db: Database) -> dict[str, int]:
    """Split unassigned clusters into frequent (>=2 faces) vs singletons (==1 face) in O(K) RAM."""
    groups = cluster_groups_cached(db)
    frequent = bisect_right(groups, -2, key=lambda pair: -pair[1])
    singletons = len(groups) - frequent
    return {
        "cluster_count": len(groups),
        "frequent_cluster_count": frequent,
        "singleton_cluster_count": singletons,
    }


def enrich_cluster_metadata(db: Database, cluster_ids: list[int]) -> dict[int, dict[str, Any]]:
    """Fetch photo_count, capture date span, and top 2 event folders/batches in ONE covering-index query."""
    if not cluster_ids:
        return {}
    ph = ",".join("?" for _ in cluster_ids)
    visible = "CROSS JOIN photos p ON p.id=f.photo_id AND p.archived=0"
    rows = db.fetchall(
        f"""
        SELECT f.cluster_id,
               p.batch_name,
               p.rel_dir,
               COUNT(DISTINCT f.photo_id) AS photo_count,
               MIN(NULLIF(p.captured_at, '')) AS first_at,
               MAX(NULLIF(p.captured_at, '')) AS last_at
        FROM faces f INDEXED BY idx_faces_unassigned_cluster_cover
        {visible}
        WHERE {_UNASSIGNED} AND f.cluster_id IN ({ph})
        GROUP BY f.cluster_id, p.batch_name, p.rel_dir
        ORDER BY f.cluster_id, photo_count DESC, p.batch_name ASC
        """,
        tuple(cluster_ids),
    )
    acc: dict[int, dict[str, Any]] = {}
    for r in rows:
        cid_i = int(r["cluster_id"])
        entry = acc.get(cid_i)
        if entry is None:
            entry = {
                "photo_count": 0,
                "first_at": "",
                "last_at": "",
                "batch_totals": defaultdict(int),
                "batch_dir_counts": defaultdict(lambda: defaultdict(int)),
            }
            acc[cid_i] = entry
        cnt = int(r.get("photo_count") or 0)
        entry["photo_count"] += cnt
        fa = str(r.get("first_at") or "")
        la = str(r.get("last_at") or "")
        if fa and (not entry["first_at"] or fa < entry["first_at"]):
            entry["first_at"] = fa
        if la and (not entry["last_at"] or la > entry["last_at"]):
            entry["last_at"] = la
        rel_dir = str(r.get("rel_dir") or "").strip("/")
        bname = str(r.get("batch_name") or "").strip() or rel_dir
        if bname:
            entry["batch_totals"][bname] += cnt
            if rel_dir:
                entry["batch_dir_counts"][bname][rel_dir] += cnt

    out: dict[int, dict[str, Any]] = {}
    for cid_i, entry in acc.items():
        first_at = entry["first_at"][:10]
        last_at = entry["last_at"][:10]
        span = ""
        if first_at and last_at:
            span = first_at if first_at == last_at else f"{first_at} ~ {last_at}"
        ranked = sorted(entry["batch_totals"].items(), key=lambda kv: (-kv[1], kv[0]))[:2]
        top_batches = [bname for bname, _ in ranked]
        top_folders: list[str] = []
        for bname in top_batches:
            dcounts = entry["batch_dir_counts"].get(bname)
            if dcounts:
                best_dir = min(dcounts.items(), key=lambda kv: (-kv[1], kv[0]))[0]
                top_folders.append(best_dir)
            else:
                top_folders.append("")
        out[cid_i] = {
            "photo_count": entry["photo_count"],
            "first_captured_at": first_at,
            "last_captured_at": last_at,
            "date_span": span,
            "top_batches": top_batches,
            "top_folders": top_folders,
        }
    return out


def _cluster_rep_face_id(db: Database, cluster_id: int) -> str | None:
    visible = _VISIBLE if db.has_archived_photos() else ""
    row = db.fetchone(
        f"""SELECT f.id FROM faces f INDEXED BY idx_faces_unassigned_cluster_cover {visible}
            WHERE {_UNASSIGNED} AND f.cluster_id=?
            ORDER BY f.salience_score DESC, f.id ASC LIMIT 1""",
        (cluster_id,),
    )
    return str(row["id"]) if row else None


def find_cluster_merge_candidates(
    db: Database,
    *,
    min_size: int = 2,
    threshold: float = 0.54,
    max_clusters: int = 400,
    samples_per_cluster: int = 8,
    sample_faces_out: int = 6,
    limit: int = 30,
) -> dict[str, Any]:
    """
    Find high-similarity pairs among top-N multi-face unassigned clusters using existing embeddings.
    Only retain the requested number of matches while ranking pairs.
    """
    min_size = max(2, int(min_size))
    threshold = max(0.35, min(0.95, float(threshold)))
    max_clusters = max(2, min(1000, int(max_clusters)))
    limit = max(1, min(100, int(limit)))


    def _compute(conn: sqlite3.Connection) -> dict[str, Any]:
        groups = list(islice(cluster_groups_cached(db), max_clusters))
        groups = [g for g in groups if g[1] >= min_size]
        if len(groups) < 2:
            return {"candidates": [], "scanned_clusters": len(groups), "threshold": threshold}

        visible = _VISIBLE if db.has_archived_photos() else ""
        scan = f"FROM faces f INDEXED BY idx_faces_unassigned_cluster_cover {visible} WHERE {_UNASSIGNED}"

        cids: list[int] = []
        counts_map: dict[int, int] = {}
        rep_faces: dict[int, str] = {}
        centroids: list[np.ndarray] = []
        dim_expected: int | None = None

        # Batch-collect top-salience sample face IDs (batched for small clusters, indexed LIMIT for large ones)
        sample_ids_by_cid: dict[int, list[str]] = {}
        small_cids = [cid for cid, size in groups if size <= samples_per_cluster]
        large_cids = [cid for cid, size in groups if size > samples_per_cluster]
        for start in range(0, len(small_cids), 400):
            chunk = small_cids[start : start + 400]
            ph = ",".join("?" for _ in chunk)
            for r_cid, r_fid in conn.execute(
                f"SELECT f.cluster_id, f.id {scan} AND f.cluster_id IN ({ph}) "
                f"ORDER BY f.cluster_id, f.salience_score DESC, f.id ASC",
                tuple(chunk),
            ):
                bucket = sample_ids_by_cid.setdefault(int(r_cid), [])
                if len(bucket) < samples_per_cluster:
                    bucket.append(str(r_fid))
        for cid in large_cids:
            sample_ids_by_cid[cid] = [
                str(r[0])
                for r in conn.execute(
                    f"SELECT f.id {scan} AND f.cluster_id=? ORDER BY f.salience_score DESC, f.id ASC LIMIT ?",
                    (cid, samples_per_cluster),
                ).fetchall()
            ]

        all_sample_ids = list(dict.fromkeys(fid for ids in sample_ids_by_cid.values() for fid in ids))
        emb_by_id: dict[str, tuple[bytes | None, int]] = {}
        for start in range(0, len(all_sample_ids), 500):
            chunk = all_sample_ids[start : start + 500]
            ph = ",".join("?" for _ in chunk)
            for er in conn.execute(
                f"SELECT id, embedding, embedding_dim FROM faces WHERE id IN ({ph})",
                tuple(chunk),
            ):
                emb_by_id[str(er["id"])] = (er["embedding"], int(er["embedding_dim"] or 0))

        for cid, size in groups:
            sample_ids = sample_ids_by_cid.get(cid)
            if not sample_ids:
                continue
            vecs: list[np.ndarray] = []
            rep_id = sample_ids[0]
            for fid in sample_ids:
                entry = emb_by_id.get(fid)
                if entry is None:
                    continue
                blob, dim = entry
                if not blob or not 0 < dim <= 4096 or len(blob) != dim * 4:
                    continue
                if dim_expected is None:
                    dim_expected = dim
                elif dim != dim_expected:
                    continue
                v = np.frombuffer(blob, dtype=np.float32)
                norm = float(np.linalg.norm(v))
                if norm > 1e-6 and np.isfinite(v).all():
                    vecs.append(v / norm)
            if not vecs or not rep_id:
                continue
            mean_v = np.mean(np.stack(vecs, axis=0), axis=0)
            norm = float(np.linalg.norm(mean_v))
            if norm <= 1e-6:
                continue
            cids.append(cid)
            counts_map[cid] = size
            rep_faces[cid] = rep_id
            centroids.append((mean_v / norm).astype(np.float32))

        if len(centroids) < 2:
            return {"candidates": [], "scanned_clusters": len(cids), "threshold": threshold}

        # Preload all relevant cluster_rejections in ONE chunked query into memory (zero SQL inside pairs())
        rep_list = list(dict.fromkeys(rep_faces.values()))
        rej_map: dict[str, set[str]] = defaultdict(set)
        for start in range(0, len(rep_list), 400):
            chunk = rep_list[start : start + 400]
            ph = ",".join("?" for _ in chunk)
            for a_id, b_id in conn.execute(
                f"SELECT rep_face_a, rep_face_b FROM cluster_rejections WHERE rep_face_a IN ({ph}) "
                f"UNION ALL SELECT rep_face_a, rep_face_b FROM cluster_rejections WHERE rep_face_b IN ({ph})",
                (*chunk, *chunk),
            ):
                rej_map[str(a_id)].add(str(b_id))
                rej_map[str(b_id)].add(str(a_id))

        mat = np.stack(centroids)
        sim = mat @ mat.T
        total = 0

        def pairs():
            nonlocal total
            for i, ca in enumerate(cids):
                ra = rep_faces[ca]
                rejected = rej_map.get(ra)
                for j in np.flatnonzero(sim[i, i+1:] >= threshold) + i + 1:
                    cb = cids[j]
                    rb = rep_faces[cb]
                    if not rejected or rb not in rejected:
                        total += 1
                        yield min(1.0, float(sim[i, j])), ca, cb, ra, rb

        top_pairs = heapq.nsmallest(limit, pairs(), key=lambda t: (
            -t[0], -(counts_map[t[1]] + counts_map[t[2]]), t[1], t[2]))

        # Batch-load sample faces for involved clusters only
        involved = sorted({cid for _, ca, cb, _, _ in top_pairs for cid in (ca, cb)})
        samples_by_cid: dict[int, list[dict[str, Any]]] = {}

        def _fmt_face(r: sqlite3.Row) -> dict[str, Any]:
            return {
                "id": r["id"],
                "photo_id": r["photo_id"],
                "x": r["x"],
                "y": r["y"],
                "w": r["w"],
                "h": r["h"],
                "det_score": r["det_score"] or 0.0,
                "sharpness": r["sharpness"] or 0.0,
                "salience_score": r["salience_score"] or 0.0,
                "yaw": r["yaw"],
                "pitch": r["pitch"],
                "is_background": bool(r["is_background"]),
                "crop_url": f"/api/people/faces/{r['id']}/crop" if r["crop_rel_path"] else "",
                "person_id": r["person_id"],
                "suggested_person_id": r["suggested_person_id"],
                "cluster_id": r["cluster_id"],
                "assignment_source": r["assignment_source"] or "unassigned",
                "confidence": r["confidence"] or 0.0,
            }

        inv_small = [cid for cid in involved if counts_map[cid] <= sample_faces_out]
        inv_large = [cid for cid in involved if counts_map[cid] > sample_faces_out]
        for start in range(0, len(inv_small), 400):
            chunk = inv_small[start : start + 400]
            ph = ",".join("?" for _ in chunk)
            for r in conn.execute(
                f"""
                WITH samples AS MATERIALIZED (
                    SELECT f.id {scan} AND f.cluster_id IN ({ph})
                )
                SELECT {_FACE_LIGHT_COLS} FROM samples CROSS JOIN faces f ON f.id=samples.id
                ORDER BY f.salience_score DESC, f.id ASC
                """,
                tuple(chunk),
            ):
                bucket = samples_by_cid.setdefault(int(r["cluster_id"]), [])
                if len(bucket) < sample_faces_out:
                    bucket.append(_fmt_face(r))
        for cid in inv_large:
            s_rows = conn.execute(
                f"""
                WITH samples AS MATERIALIZED (
                    SELECT f.id {scan} AND f.cluster_id=?
                    ORDER BY f.salience_score DESC, f.id ASC LIMIT ?
                )
                SELECT {_FACE_LIGHT_COLS} FROM samples CROSS JOIN faces f ON f.id=samples.id
                ORDER BY f.salience_score DESC, f.id ASC
                """,
                (cid, sample_faces_out),
            ).fetchall()
            samples_by_cid[cid] = [_fmt_face(r) for r in s_rows]

        meta_map = enrich_cluster_metadata(db, involved)
        candidates = []
        for score, ca, cb, ra, rb in top_pairs:
            ma = meta_map.get(ca, {})
            mb = meta_map.get(cb, {})
            candidates.append({
                "similarity": round(score, 4),
                "cluster_a": {
                    "cluster_id": ca,
                    "face_count": counts_map[ca],
                    "photo_count": ma.get("photo_count", 0),
                    "date_span": ma.get("date_span", ""),
                    "rep_face_id": ra,
                    "sample_faces": samples_by_cid.get(ca, []),
                },
                "cluster_b": {
                    "cluster_id": cb,
                    "face_count": counts_map[cb],
                    "photo_count": mb.get("photo_count", 0),
                    "date_span": mb.get("date_span", ""),
                    "rep_face_id": rb,
                    "sample_faces": samples_by_cid.get(cb, []),
                },
            })
        return {
            "candidates": candidates,
            "total_matches": total,
            "scanned_clusters": len(cids),
            "threshold": threshold,
        }

    cache_key = f"merge_candidates:{min_size}:{threshold:.3f}:{max_clusters}:{limit}:{sample_faces_out}"
    return db.cached_query(cache_key, _compute)


def merge_unknown_clusters(
    db: Database,
    *,
    target_cluster_id: int,
    source_cluster_id: int | None = None,
    source_cluster_ids: list[int] | None = None,
    device_id: str,
    person_name: str = "",
    role_tag: str = "",
) -> dict[str, Any]:
    """Merge two or more unknown clusters into one cluster, or assign all directly to a named person."""
    sources = list(dict.fromkeys([*(source_cluster_ids or []), *([source_cluster_id] if source_cluster_id is not None else [])]))
    sources = [int(c) for c in sources if int(c) != int(target_cluster_id)]
    if not sources:
        raise ValueError("不能合并同一个未命名分组")
    visible = _VISIBLE if db.has_archived_photos() else ""
    clean_name = person_name.strip()

    with db.transaction() as conn:
        src_ids: list[str] = []
        for s_cid in sources:
            rows_s = [
                str(r[0])
                for r in conn.execute(
                    f"SELECT f.id FROM faces f INDEXED BY idx_faces_unassigned_cluster_cover {visible} "
                    f"WHERE {_UNASSIGNED} AND f.cluster_id=?",
                    (s_cid,),
                ).fetchall()
            ]
            if not rows_s:
                raise ValueError("其中一个分组已为空或已被归类，请刷新后重试")
            src_ids.extend(rows_s)
        tgt_ids = [
            str(r[0])
            for r in conn.execute(
                f"SELECT f.id FROM faces f INDEXED BY idx_faces_unassigned_cluster_cover {visible} "
                f"WHERE {_UNASSIGNED} AND f.cluster_id=?",
                (target_cluster_id,),
            ).fetchall()
        ]
        if not src_ids or not tgt_ids:
            raise ValueError("其中一个分组已为空或已被归类，请刷新后重试")

        all_ids = tgt_ids + src_ids
        before_map = {fid: review_actions.snapshot(conn, fid) for fid in (all_ids if clean_name else src_ids)}

        if clean_name:
            existed_person = conn.execute("SELECT 1 FROM persons WHERE name=?", (clean_name,)).fetchone() is not None
            person = db.get_or_create_person_in(conn, clean_name, role_tag)
            created_person_id = "" if existed_person else str(person["id"])
            for start in range(0, len(all_ids), 500):
                chunk = all_ids[start : start + 500]
                ph = ",".join("?" for _ in chunk)
                conn.execute(
                    f"""UPDATE faces
                        SET person_id=?, suggested_person_id=NULL, cluster_id=NULL,
                            assignment_source='manual', confidence=1.0, hidden_at=''
                        WHERE id IN ({ph})""",
                    (person["id"], *chunk),
                )
            for fid in all_ids:
                db.add_feedback_in(conn, fid, person["id"], "confirmed")
                review_actions.invalidate_undo_in(conn, fid)
            person["cover_face_id"] = db.refresh_person_cover_in(conn, person["id"])
            op_id = db.record_op_in(
                conn,
                device_id=device_id,
                entity_type="cluster",
                entity_id=person["id"],
                operation="cluster.name",
                payload={
                    "person_id": person["id"],
                    "name": person["name"],
                    "role_tag": person["role_tag"],
                    "assigned_face_ids": sorted(all_ids),
                    "excluded_face_ids": [],
                },
            )
            batch_undo_token = review_actions.save_batch_undo(
                conn, all_ids, before_map, op_id=op_id, created_person_id=created_person_id
            )
            return {
                "mode": "named",
                "person": person,
                "assigned": len(all_ids),
                "target_cluster_id": target_cluster_id,
                "source_cluster_id": sources[0],
                "source_cluster_ids": sources,
                "batch_undo_token": batch_undo_token,
            }

        # Pure cluster-to-cluster merge: move all faces from source clusters into target_cluster_id
        for start in range(0, len(src_ids), 500):
            chunk = src_ids[start : start + 500]
            ph = ",".join("?" for _ in chunk)
            conn.execute(
                f"UPDATE faces SET cluster_id=? WHERE id IN ({ph})",
                (target_cluster_id, *chunk),
            )
        for fid in src_ids:
            review_actions.invalidate_undo_in(conn, fid)
        batch_undo_token = review_actions.save_batch_undo(conn, src_ids, before_map, op_id="")
        return {
            "mode": "merged",
            "target_cluster_id": target_cluster_id,
            "source_cluster_id": sources[0],
            "source_cluster_ids": sources,
            "moved_faces": len(src_ids),
            "total_faces": len(tgt_ids) + len(src_ids),
            "batch_undo_token": batch_undo_token,
        }


def reject_cluster_merge(
    db: Database,
    *,
    rep_face_a: str = "",
    rep_face_b: str = "",
    cluster_a: int | None = None,
    cluster_b: int | None = None,
) -> dict[str, Any]:
    fa = rep_face_a.strip() or (_cluster_rep_face_id(db, cluster_a) if cluster_a is not None else "") or ""
    fb = rep_face_b.strip() or (_cluster_rep_face_id(db, cluster_b) if cluster_b is not None else "") or ""
    if not fa or not fb or fa == fb:
        raise ValueError("无法定位要拒绝合并的代表人脸")
    pa, pb = _canonical_pair(fa, fb)
    with db.transaction() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO cluster_rejections(rep_face_a, rep_face_b, created_at) VALUES (?,?,?)",
            (pa, pb, now_iso()),
        )
    return {"rejected": [pa, pb]}


def dismiss_clusters_as_background(
    db: Database,
    *,
    cluster_ids: list[int],
    device_id: str,
) -> dict[str, Any]:
    """Batch-mark all unassigned foreground faces in the selected clusters (e.g. singletons) as passerby."""
    clean_ids = sorted({int(c) for c in cluster_ids})
    if not clean_ids:
        return {"dismissed_clusters": 0, "dismissed_faces": 0}
    if len(clean_ids) > 500:
        raise ValueError("单次最多批量标为路人 500 个未命名分组")
    visible = _VISIBLE if db.has_archived_photos() else ""
    face_ids: list[str] = []
    matched = set()
    batch_undo_token = ""
    ts_now = now_iso()
    with db.transaction() as conn:
        for start in range(0, len(clean_ids), 400):
            chunk = clean_ids[start : start + 400]
            ph = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"SELECT f.id, f.cluster_id FROM faces f INDEXED BY idx_faces_unassigned_cluster_cover {visible} "
                f"WHERE {_UNASSIGNED} AND f.cluster_id IN ({ph})",
                tuple(chunk),
            ).fetchall()
            matched.update(r[1] for r in rows)
            face_ids.extend(str(r[0]) for r in rows)
        before_map = {fid: review_actions.snapshot(conn, fid) for fid in face_ids}
        for start in range(0, len(face_ids), 500):
            chunk = face_ids[start : start + 500]
            ph = ",".join("?" for _ in chunk)
            conn.execute(
                f"""UPDATE faces
                    SET is_background=1, hidden_at=?, person_id=NULL, suggested_person_id=NULL,
                        cluster_id=NULL, assignment_source='unassigned', confidence=0.0
                    WHERE id IN ({ph})""",
                (ts_now, *chunk),
            )
        for fid in face_ids:
            review_actions.invalidate_undo_in(conn, fid)
        if face_ids:
            op_id = db.record_op_in(
                conn,
                device_id=device_id,
                entity_type="face",
                entity_id=face_ids[0],
                operation="face.batch_action",
                payload={
                    "action": "background",
                    "items": [{"face_id": fid, "person_id": None, "is_background": True} for fid in face_ids],
                },
            )
            batch_undo_token = review_actions.save_batch_undo(conn, face_ids, before_map, op_id=op_id)
    return {"dismissed_clusters": len(matched), "dismissed_faces": len(face_ids), "batch_undo_token": batch_undo_token}
