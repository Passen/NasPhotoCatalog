from __future__ import annotations

import gc
import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

import numpy as np

from ..config import AppSettings, is_reader_env
from ..database import Database, now_iso
from .incremental_groups import assign_groups

# Preload scikit-learn / SciPy OpenBLAS on the main thread for publisher processes.
# Lazy-importing scipy.special._ufuncs from a background worker thread while uvicorn/anyio
# threads are active can trigger a Windows DLL loader deadlock. Reader mode skips this.
if not is_reader_env():
    try:
        from sklearn.cluster import AgglomerativeClustering as _AgglomerativeClustering
        from sklearn.cluster import KMeans as _KMeans
        from sklearn.linear_model import LogisticRegression as _LogisticRegression
    except ImportError:
        _AgglomerativeClustering = None
        _KMeans = None
        _LogisticRegression = None
else:
    _AgglomerativeClustering = None
    _KMeans = None
    _LogisticRegression = None


def _normalize_rows(mat: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    return mat / np.maximum(norms, 1e-6)


def cluster_unknowns(
    vectors: np.ndarray,
    distance: float,
    *,
    cancel_ev: threading.Event | None = None,
) -> np.ndarray | None:
    """Exact average linkage for small pools, bounded blocks plus vectorized centroid matching for large NAS libraries."""
    if cancel_ev is not None and cancel_ev.is_set():
        return None
    if _AgglomerativeClustering is not None:
        AgglomerativeClustering = _AgglomerativeClustering
    else:
        from sklearn.cluster import AgglomerativeClustering

    def group(block: np.ndarray) -> np.ndarray:
        if len(block) == 1:
            return np.zeros(1, dtype=int)
        return AgglomerativeClustering(
            n_clusters=None,
            metric="cosine",
            linkage="average",
            distance_threshold=distance,
        ).fit_predict(block)

    n_vecs = len(vectors)
    if n_vecs <= 2048:
        return group(vectors)

    dim = vectors.shape[1]
    labels = np.empty(n_vecs, dtype=int)
    cap = min(n_vecs, 4096)
    centers = np.empty((cap, dim), dtype=np.float32)
    totals = np.zeros((cap, dim), dtype=np.float32)
    count = 0
    min_sim = 1.0 - distance + 0.025

    for start in range(0, n_vecs, 512):
        if cancel_ev is not None and cancel_ev.is_set():
            return None
        block = vectors[start:start + 512]
        local = group(block)
        n_local = int(local.max()) + 1
        sums = np.zeros((n_local, dim), dtype=np.float32)
        np.add.at(sums, local, block)
        reps = _normalize_rows(sums)
        mapping = np.full(n_local, -1, dtype=int)
        prior = count
        proposals: dict[int, list[tuple[float, int]]] = {}

        if prior:
            prior_centers_t = centers[:prior].T
            for offset in range(0, n_local, 64):
                scores = reps[offset:offset + 64] @ prior_centers_t
                best_idx = scores.argmax(axis=1)
                row_idx = np.arange(scores.shape[0])
                best_vals = scores[row_idx, best_idx]
                candidates = np.flatnonzero(best_vals >= min_sim)
                for r_i in candidates:
                    match = int(best_idx[r_i])
                    best = float(best_vals[r_i])
                    if prior > 1:
                        saved = scores[r_i, match]
                        scores[r_i, match] = -np.inf
                        second = float(scores[r_i].max())
                        scores[r_i, match] = saved
                        if best - second < 0.06:
                            continue
                    proposals.setdefault(match, []).append((best, offset + int(r_i)))

        for match, options in proposals.items():
            options.sort(reverse=True)
            if len(options) == 1 or options[0][0] - options[1][0] >= 0.06:
                mapping[options[0][1]] = match

        new_needed = int(np.count_nonzero(mapping == -1))
        if count + new_needed > cap:
            while count + new_needed > cap:
                cap = min(n_vecs, cap * 2)
            new_centers = np.empty((cap, dim), dtype=np.float32)
            new_totals = np.zeros((cap, dim), dtype=np.float32)
            new_centers[:count] = centers[:count]
            new_totals[:count] = totals[:count]
            centers, totals = new_centers, new_totals

        for i, match in enumerate(mapping):
            if match == -1:
                match = count
                mapping[i] = match
                count += 1
            totals[match] += sums[i]
            centers[match] = totals[match] / max(float(np.linalg.norm(totals[match])), 1e-6)
        labels[start:start + len(block)] = mapping[local]
    return labels


def _decode_unit_vec(blob: bytes | None, dim: int) -> np.ndarray | None:
    if not blob or dim <= 0 or len(blob) != dim * 4:
        return None
    vec = np.frombuffer(blob, dtype=np.float32)
    norm = float(np.linalg.norm(vec))
    if not np.isfinite(norm) or norm < 1e-6:
        return None
    return (vec / norm).astype(np.float32, copy=False)


class ActiveFaceLearner:
    """
    Streaming, Stable-Cluster-ID Active-Learning Face Recognition Engine:
      1. Trains multi-prototypes (KMeans, up to 5/person) + LogisticRegression from manual samples only.
      2. Streams non-manual foreground faces in bounded 4,096-row chunks (~8 MB RAM/batch).
      3. Preserves existing cluster_ids for unchanged unassigned faces (zero cluster-ID churn / zero GB WAL blowups).
      4. Clusters only newly unclustered faces (cluster_id IS NULL) unless recluster_all=True.
      5. Writes back only actually-changed rows in 500-row mini-transactions with stale-rejection protection.
    """

    def __init__(self, db: Database, settings: AppSettings) -> None:
        self.db = db
        self.settings = settings

    def _detect_main_dim(self, manual_rows: list[dict[str, Any]], has_archived: bool) -> int:
        if manual_rows:
            dim_counts: dict[int, int] = defaultdict(int)
            for r in manual_rows:
                dim_counts[int(r["embedding_dim"])] += 1
            return max(dim_counts, key=lambda d: dim_counts[d])
        join = "JOIN photos p INDEXED BY idx_visible_ids ON p.id=f.photo_id AND p.archived=0" if has_archived else ""
        # Sampled fast path avoids scanning a 4.4 GB faces table when no manual rows exist yet.
        row = self.db.fetchone(
            f"""
            SELECT embedding_dim, COUNT(*) AS c FROM (
                SELECT f.embedding_dim
                FROM faces f INDEXED BY idx_faces_bg {join}
                WHERE f.is_background=0 AND f.embedding IS NOT NULL AND f.embedding_dim > 0
                LIMIT 256
            )
            GROUP BY embedding_dim
            ORDER BY c DESC
            LIMIT 1
            """
        )
        return int(row["embedding_dim"]) if row else 0

    def _load_rejected_vecs(self, face_ids: list[str], main_dim: int) -> dict[str, np.ndarray]:
        out: dict[str, np.ndarray] = {}
        for start in range(0, len(face_ids), 900):
            chunk = face_ids[start:start + 900]
            ph = ",".join("?" for _ in chunk)
            rows = self.db.fetchall(
                f"SELECT id, embedding, embedding_dim FROM faces WHERE id IN ({ph}) AND embedding IS NOT NULL",
                tuple(chunk),
            )
            for r in rows:
                if int(r["embedding_dim"]) != main_dim:
                    continue
                vec = _decode_unit_vec(r["embedding"], main_dim)
                if vec is not None:
                    out[r["id"]] = vec
        return out

    def retrain_and_reclassify(
        self,
        *,
        recluster_all: bool = False,
        cancel_ev: threading.Event | None = None,
        batch_size: int = 4096,
    ) -> dict[str, Any]:
        persons = self.db.fetchall("SELECT id, name, threshold_override FROM persons")
        person_map = {p["id"]: p for p in persons}
        has_archived = self.db.has_archived_photos()
        vis_join = "JOIN photos p INDEXED BY idx_visible_ids ON p.id=f.photo_id AND p.archived=0" if has_archived else ""

        manual_rows = self.db.fetchall(
            f"""
            SELECT f.id, f.photo_id, f.embedding, f.embedding_dim, f.person_id
            FROM faces f INDEXED BY idx_faces_bg_source_cluster {vis_join}
            WHERE f.is_background=0 AND f.assignment_source='manual'
              AND f.embedding IS NOT NULL AND f.embedding_dim > 0
            ORDER BY f.rowid
            """
        )
        main_dim = self._detect_main_dim(manual_rows, has_archived)
        if main_dim <= 0:
            with self.db.transaction() as conn:
                conn.execute(
                    """UPDATE persons SET cover_face_id=NULL WHERE cover_face_id IS NOT NULL
                       AND NOT EXISTS (SELECT 1 FROM visible_faces WHERE id=persons.cover_face_id
                                       AND is_background=0 AND person_id=persons.id)"""
                )
            return {
                "persons": len(persons),
                "total_fg_faces": 0,
                "auto_assigned": 0,
                "suggested": 0,
                "unassigned_clusters": 0,
                "classifier_active": False,
                "hard_negatives": 0,
                "changed_faces": 0,
            }

        try:
            if _KMeans is not None and _LogisticRegression is not None and _AgglomerativeClustering is not None:
                KMeans, LogisticRegression = _KMeans, _LogisticRegression
            else:
                from sklearn.cluster import AgglomerativeClustering as _ac  # noqa: F401
                from sklearn.cluster import KMeans
                from sklearn.linear_model import LogisticRegression
        except ImportError:
            if persons:
                with self.db.transaction() as conn:
                    for r in conn.execute(
                        """SELECT p.id FROM persons p
                           WHERE p.cover_face_id IS NULL
                              OR NOT EXISTS (
                                  SELECT 1 FROM faces f
                                  JOIN photos ph ON ph.id=f.photo_id AND ph.archived=0
                                  WHERE f.id=p.cover_face_id AND f.person_id=p.id
                                    AND f.is_background=0 AND f.crop_rel_path!=''
                              )"""
                    ).fetchall():
                        self.db.refresh_person_cover_in(conn, r[0])
            return {
                "persons": len(persons),
                "total_fg_faces": len(manual_rows),
                "auto_assigned": 0,
                "suggested": 0,
                "unassigned_clusters": 0,
                "classifier_active": False,
                "hard_negatives": 0,
                "changed_faces": 0,
                "skipped": "no_sklearn",
            }

        manual_by_person: dict[str, list[np.ndarray]] = defaultdict(list)
        manual_pairs: set[tuple[str, str]] = set()
        valid_manual_count = 0
        for r in manual_rows:
            if r["person_id"]:
                manual_pairs.add((r["photo_id"], r["person_id"]))
            if int(r["embedding_dim"]) != main_dim:
                continue
            vec = _decode_unit_vec(r["embedding"], main_dim)
            if vec is None:
                continue
            valid_manual_count += 1
            if r["person_id"] and r["person_id"] in person_map:
                manual_by_person[r["person_id"]].append(vec)

        # Also capture manual (photo_id, person_id) pairs for manual faces without embeddings
        if persons:
            for r in self.db.fetchall(
                f"SELECT f.photo_id, f.person_id FROM faces f INDEXED BY idx_faces_bg_source_cluster {vis_join} WHERE f.is_background=0 AND f.assignment_source='manual' AND f.person_id IS NOT NULL AND (f.embedding IS NULL OR f.embedding_dim IS NULL OR f.embedding_dim<=0)"
            ):
                manual_pairs.add((r["photo_id"], r["person_id"]))

        fb_rows = self.db.fetchall("SELECT face_id, person_id FROM face_feedback WHERE feedback_type='rejected'")
        rejected_pairs: set[tuple[str, str]] = set()
        rejected_fids_by_person: dict[str, list[str]] = defaultdict(list)
        all_rejected_fids: set[str] = set()
        for fb in fb_rows:
            fid, pid = fb["face_id"], fb["person_id"]
            if pid not in person_map:
                continue
            rejected_pairs.add((fid, pid))
            rejected_fids_by_person[pid].append(fid)
            all_rejected_fids.add(fid)

        rejected_vec_map = self._load_rejected_vecs(sorted(all_rejected_fids), main_dim) if all_rejected_fids else {}
        rejected_vecs_by_person: dict[str, list[np.ndarray]] = defaultdict(list)
        for pid, fids in rejected_fids_by_person.items():
            for fid in fids:
                vec = rejected_vec_map.get(fid)
                if vec is not None:
                    rejected_vecs_by_person[pid].append(vec)

        prototypes: dict[str, np.ndarray] = {}
        person_auto_thresh: dict[str, float] = {}
        base_auto = float(self.settings.face_auto_threshold)
        base_suggest = float(self.settings.face_suggest_threshold)

        train_X: list[np.ndarray] = []
        train_y: list[str] = []

        for pid, vecs in manual_by_person.items():
            if not vecs:
                continue
            mat = _normalize_rows(np.vstack(vecs))
            n_samples = mat.shape[0]
            k = min(5, max(1, n_samples // 3))
            if k == 1 or n_samples < 4:
                proto = _normalize_rows(mat.mean(axis=0, keepdims=True))
            else:
                km = KMeans(n_clusters=k, n_init=5, random_state=42)
                km.fit(mat)
                proto = _normalize_rows(km.cluster_centers_.astype(np.float32))
            prototypes[pid] = proto

            for v in mat:
                train_X.append(v)
                train_y.append(pid)

            override = person_map[pid].get("threshold_override")
            thresh = float(override) if override is not None else base_auto
            neg_vecs = rejected_vecs_by_person.get(pid, [])
            if neg_vecs:
                neg_mat = _normalize_rows(np.vstack(neg_vecs))
                neg_sims = neg_mat @ proto.T
                max_neg_sim = float(np.max(neg_sims))
                thresh = max(thresh, min(0.84, max_neg_sim + 0.055))
            person_auto_thresh[pid] = thresh

        clf: Any = None
        clf_classes: list[str] = []
        unique_persons = sorted(set(train_y))
        if len(unique_persons) >= 2 and len(train_X) >= 4:
            X_arr = np.vstack(train_X)
            clf = LogisticRegression(C=2.5, max_iter=300, class_weight="balanced")
            clf.fit(X_arr, train_y)
            clf_classes = list(clf.classes_)

        known_pids = list(prototypes.keys())
        positions = {pid: j for j, pid in enumerate(known_pids)}
        forbidden: dict[str, list[int]] = defaultdict(list)
        for fid, pid in rejected_pairs:
            if pid in positions:
                forbidden[fid].append(positions[pid])

        proto_matrix = np.vstack(list(prototypes.values())).astype(np.float32, copy=False) if known_pids else None
        proto_starts = np.cumsum([0] + [len(prototypes[p]) for p in known_pids[:-1]]) if known_pids else None
        clf_columns = [clf_classes.index(p) for p in known_pids] if (clf is not None and known_pids) else []
        clf_w: np.ndarray | None = None
        clf_b: np.ndarray | None = None
        clf_binary = False
        if clf is not None and known_pids:
            clf_w = np.asarray(clf.coef_, dtype=np.float32)
            clf_b = np.asarray(clf.intercept_, dtype=np.float32)
            clf_binary = clf_w.shape[0] == 1
        negatives = [
            (i, np.vstack(rejected_vecs_by_person[p]).astype(np.float32, copy=False))
            for i, p in enumerate(known_pids)
            if rejected_vecs_by_person.get(p)
        ]

        # Stream non-manual foreground faces in bounded chunks so peak RAM stays tiny (< 100 MB even at 500k faces)
        auto_count = 0
        suggested_count = 0
        total_fg_faces = valid_manual_count
        auto_entries: list[tuple[Any, ...]] = []  # (new_tuple, old_tuple, fid)
        auto_conflicts: dict[tuple[str, str], list[tuple[float, int]]] = defaultdict(list)
        updates: list[tuple[Any, ...]] = []  # proposed state, fid, expected person/suggestion/cluster/source
        affected_person_ids: set[str] = set()
        need_cluster_photos: list[str] = []
        need_cluster_ids: list[str] = []
        need_cluster_old: list[tuple[Any, ...]] = []
        need_cluster_blocks: list[np.ndarray] = []
        # Pre-collect one highest-salience unit vector per existing unassigned cluster during the
        # single streaming pass, eliminating ~81k random BLOB seeks into the faces table later!
        rep_cache: dict[int, tuple[float, str, np.ndarray]] = {}

        def _track_rep_tuple(cid: Any, source: str, sal_v: Any, fid_s: str, vec: np.ndarray) -> None:
            if recluster_all or cid is None or source != "unassigned":
                return
            cid_i = int(cid)
            sal = float(sal_v or 0.0)
            cur = rep_cache.get(cid_i)
            if cur is None or sal > cur[0] or (sal == cur[0] and fid_s < cur[1]):
                rep_cache[cid_i] = (sal, fid_s, vec)

        # Stream SQL on read-only connection using raw tuples (zero 400k dict allocations)
        last_rowid = 0
        expected_blob_len = main_dim * 4
        stream_sql = (
            f"""
            SELECT f.rowid AS _rid, f.id, f.photo_id, f.embedding, f.embedding_dim,
                   f.person_id, f.assignment_source, f.det_score, f.sharpness,
                   f.salience_score, f.yaw, f.w, f.h, f.suggested_person_id, f.cluster_id, f.confidence
            FROM faces f INDEXED BY idx_faces_bg {vis_join}
            WHERE f.rowid > ? AND f.is_background=0
              AND f.embedding IS NOT NULL AND f.embedding_dim > 0
            ORDER BY f.rowid ASC
            LIMIT ?
            """
        )

        def _fetch_chunk(rid: int) -> list[tuple[Any, ...]]:
            def _q(conn):
                cur = conn.cursor()
                cur.row_factory = None
                return cur.execute(stream_sql, (rid, batch_size)).fetchall()
            return self.db.read_query(_q)

        while True:
            if cancel_ev is not None and cancel_ev.is_set():
                return {"cancelled": True, "changed_faces": 0}
            chunk = _fetch_chunk(last_rowid)
            if not chunk:
                break
            last_rowid = int(chunk[-1][0])

            # Tuple indices: 0:rowid, 1:id, 2:photo_id, 3:embedding, 4:embedding_dim,
            # 5:person_id, 6:source, 7:det_score, 8:sharpness, 9:salience_score,
            # 10:yaw, 11:w, 12:h, 13:suggested_person_id, 14:cluster_id, 15:confidence
            cand_rows: list[tuple[Any, ...]] = []
            cand_blobs: list[bytes] = []
            for r in chunk:
                source = r[6]
                if source == "manual":
                    continue
                blob = r[3]
                if int(r[4]) != main_dim or not blob or len(blob) != expected_blob_len:
                    if source in ("auto", "suggested"):
                        updates.append((None, None, None, "unassigned", 0.0, r[1], r[5], r[13], r[14], source))
                        if r[5]:
                            affected_person_ids.add(r[5])
                    continue
                cand_rows.append(r)
                cand_blobs.append(blob)

            if not cand_rows:
                continue

            # Vectorized batch decode + L2 normalization for all rows in this chunk
            raw_mat = np.frombuffer(b"".join(cand_blobs), dtype=np.float32).reshape(len(cand_rows), main_dim)
            norms = np.linalg.norm(raw_mat, axis=1)
            good_mask = np.isfinite(norms) & (norms >= 1e-6)
            if not bool(good_mask.all()):
                for i in np.flatnonzero(~good_mask):
                    r = cand_rows[int(i)]
                    if r[6] in ("auto", "suggested"):
                        updates.append((None, None, None, "unassigned", 0.0, r[1], r[5], r[13], r[14], r[6]))
                        if r[5]:
                            affected_person_ids.add(r[5])
                good_idx = np.flatnonzero(good_mask)
                if not len(good_idx):
                    continue
                valid_rows = [cand_rows[int(i)] for i in good_idx]
                mat = raw_mat[good_idx] / norms[good_idx, None]
            else:
                valid_rows = cand_rows
                mat = raw_mat / norms[:, None]

            total_fg_faces += len(valid_rows)

            if not known_pids:
                keep_idx: list[int] = []
                for idx_v, r in enumerate(valid_rows):
                    if recluster_all or r[6] != "unassigned" or r[14] is None:
                        old_t = (r[5], r[13], r[14], r[6], r[15])
                        need_cluster_ids.append(r[1])
                        need_cluster_photos.append(r[2])
                        need_cluster_old.append(old_t)
                        keep_idx.append(idx_v)
                    else:
                        _track_rep_tuple(r[14], r[6], r[9], r[1], mat[idx_v].copy())
                if keep_idx:
                    need_cluster_blocks.append(mat[keep_idx].copy())
                continue

            # Score in 512-row sub-blocks using fast float32 BLAS matmul + direct linear-layer softmax/sigmoid
            for sub_start in range(0, len(valid_rows), 512):
                sub_rows = valid_rows[sub_start:sub_start + 512]
                vecs = mat[sub_start:sub_start + 512]
                similarity = np.maximum.reduceat(vecs @ proto_matrix.T, proto_starts, axis=1).astype(np.float32, copy=False)  # type: ignore[union-attr]
                scores = similarity.copy()
                if clf_w is not None and clf_b is not None:
                    logits = vecs @ clf_w.T + clf_b
                    if clf_binary:
                        p1 = 1.0 / (1.0 + np.exp(-np.clip(logits[:, 0], -40.0, 40.0)))
                        probs = np.column_stack((1.0 - p1, p1))
                    else:
                        logits -= logits.max(axis=1, keepdims=True)
                        exp_l = np.exp(logits)
                        probs = exp_l / exp_l.sum(axis=1, keepdims=True)
                    scores = 0.72 * scores + 0.28 * probs[:, clf_columns]
                for col, neg in negatives:
                    scores[:, col] -= 0.65 * np.maximum(0.0, (vecs @ neg.T).max(axis=1) - 0.70)
                np.maximum(scores, 0.0, out=scores)
                for i, row in enumerate(sub_rows):
                    for col in forbidden.get(row[1], ()):
                        similarity[i, col] = scores[i, col] = -np.inf
                idx = np.arange(len(sub_rows))
                winners = scores.argmax(axis=1)
                best = scores[idx, winners]
                proto = similarity[idx, winners]
                scores[idx, winners] = similarity[idx, winners] = -np.inf
                runners = scores.argmax(axis=1)
                others = similarity.max(axis=1)

                sub_cluster_idx: list[int] = []
                for i, r in enumerate(sub_rows):
                    fid = r[1]
                    old_t = (r[5], r[13], r[14], r[6], r[15])
                    j, k = int(winners[i]), int(runners[i])
                    if not np.isfinite(best[i]):
                        if recluster_all or r[6] != "unassigned" or r[14] is None:
                            need_cluster_ids.append(fid)
                            need_cluster_photos.append(r[2])
                            need_cluster_old.append(old_t)
                            sub_cluster_idx.append(i)
                        else:
                            _track_rep_tuple(r[14], r[6], r[9], fid, vecs[i].copy())
                        continue

                    best_pid = known_pids[j]
                    best_score = float(best[i])
                    best_proto = float(proto[i])
                    second_score = float(scores[i, k]) if np.isfinite(scores[i, k]) else 0.0
                    next_proto = float(others[i])
                    margin = best_score - second_score
                    req_auto = person_auto_thresh.get(best_pid, base_auto)

                    weak_crop = (
                        0 < (r[8] or 0) < 26
                        or 0 < (r[7] or 0) < 0.66
                        or abs(r[10] or 0) > 48
                        or min(r[11], r[12]) < 0.025
                    )
                    conf = round(best_score, 4)
                    if (
                        not weak_crop
                        and best_proto >= req_auto
                        and best_score >= req_auto - 0.03
                        and margin >= 0.075
                        and best_proto - next_proto >= 0.055
                    ):
                        entry_idx = len(auto_entries)
                        auto_conflicts[(r[2], best_pid)].append((best_score, entry_idx))
                        auto_entries.append(((best_pid, None, None, "auto", conf), old_t, fid))
                        auto_count += 1
                    elif best_proto >= base_suggest or best_score >= base_suggest:
                        new_t = (None, best_pid, None, "suggested", conf)
                        if new_t != old_t:
                            updates.append((*new_t, fid, *old_t[:4]))
                            if old_t[0]:
                                affected_person_ids.add(old_t[0])
                        suggested_count += 1
                    else:
                        if recluster_all or r[6] != "unassigned" or r[14] is None:
                            need_cluster_ids.append(fid)
                            need_cluster_photos.append(r[2])
                            need_cluster_old.append(old_t)
                            sub_cluster_idx.append(i)
                        else:
                            _track_rep_tuple(r[14], r[6], r[9], fid, vecs[i].copy())
                if sub_cluster_idx:
                    need_cluster_blocks.append(vecs[sub_cluster_idx].copy())

        # Resolve same-photo duplicate-person conflicts across auto entries
        for pair, matches in auto_conflicts.items():
            if pair not in manual_pairs and len(matches) == 1:
                continue
            matches.sort(reverse=True)
            for score, entry_idx in matches:
                if pair not in manual_pairs and len(matches) > 1 and score - matches[1][0] >= 0.075:
                    continue
                new_t, old_t, fid = auto_entries[entry_idx]
                pid, _, _, _, conf = new_t
                auto_entries[entry_idx] = ((None, pid, None, "suggested", conf), old_t, fid)
                suggested_count += 1
                auto_count -= 1

        for new_t, old_t, fid in auto_entries:
            if new_t != old_t:
                updates.append((*new_t, fid, *old_t[:4]))
                if new_t[0] != old_t[0]:
                    if new_t[0]:
                        affected_person_ids.add(new_t[0])
                    if old_t[0]:
                        affected_person_ids.add(old_t[0])
        auto_entries.clear()
        auto_conflicts.clear()

        if cancel_ev is not None and cancel_ev.is_set():
            return {"cancelled": True, "changed_faces": 0}

        # Match only new/demoted unknowns to the remaining stable groups. Never
        # use a face that is about to be promoted as the old group's anchor.
        anchors: dict[int, str] = {}
        if need_cluster_ids:
            # Pre-allocate umat directly from chunked blocks to halve peak RAM vs Python list + vstack!
            umat = np.empty((len(need_cluster_ids), main_dim), dtype=np.float32)
            pos = 0
            while need_cluster_blocks:
                blk = need_cluster_blocks.pop(0)
                n_b = len(blk)
                umat[pos:pos + n_b] = blk
                pos += n_b
            distance = float(self.settings.face_cluster_eps)
            labels = (np.zeros(1, dtype=int) if len(umat) == 1 else
                      cluster_unknowns(umat, distance, cancel_ev=cancel_ev))
            if labels is None:
                rep_cache.clear()
                return {"cancelled": True, "changed_faces": 0}
            result = assign_groups(
                self.db, umat, labels, need_cluster_ids, need_cluster_photos,
                {u[5] for u in updates}, distance, recluster_all, cancel_ev,
                rep_cache=None if recluster_all else rep_cache,
            )
            rep_cache.clear()
            del umat
            if result is None or (cancel_ev is not None and cancel_ev.is_set()):
                return {"cancelled": True, "changed_faces": 0}
            cids, anchors = result
            for fid, old_t, cid in zip(need_cluster_ids, need_cluster_old, cids):
                new_t = (None, None, cid, "unassigned", 0.0)
                if new_t != old_t:
                    updates.append((*new_t, fid, *old_t[:4]))
                    if old_t[0]:
                        affected_person_ids.add(old_t[0])
            need_cluster_ids.clear()
            need_cluster_old.clear()
            need_cluster_photos.clear()
        else:
            rep_cache.clear()

        # Chunked writeback (500 rows per short transaction) so foreground reads & clicks are never blocked!
        applied_changes = 0
        chunk_sz = 500
        for start in range(0, len(updates), chunk_sz):
            if cancel_ev is not None and cancel_ev.is_set():
                return {"cancelled": True, "changed_faces": applied_changes}
            batch_u = updates[start:start + chunk_sz]
            # Re-verify against any concurrent manual rejection added while we were computing
            with self.db.transaction() as conn:
                fids_with_target = [u[5] for u in batch_u if u[0] or u[1]]
                live_rej: set[tuple[str, str]] = set()
                if fids_with_target:
                    ph = ",".join("?" for _ in fids_with_target)
                    for r in conn.execute(
                        f"SELECT face_id, person_id FROM face_feedback WHERE feedback_type='rejected' AND face_id IN ({ph})",
                        tuple(fids_with_target),
                    ):
                        live_rej.add((r[0], r[1]))
                target_pids = list({u[0] or u[1] for u in batch_u if u[0] or u[1]})
                live_people: set[str] = set()
                if target_pids:
                    pph = ",".join("?" for _ in target_pids)
                    live_people = {
                        r[0] for r in conn.execute(f"SELECT id FROM persons WHERE id IN ({pph})", tuple(target_pids))
                    }
                # A user may have named/merged the destination group or
                # changed the incoming face since this pass read its snapshot.
                reps = [anchors[cid] for cid in {u[2] for u in batch_u} if cid in anchors]
                live_reps = {}
                if reps:
                    ph = ",".join("?" for _ in reps)
                    live_reps = dict(conn.execute(
                        f"""SELECT id, cluster_id FROM visible_faces WHERE is_background=0
                            AND assignment_source='unassigned' AND id IN ({ph})""", reps
                    ))
                safe_batch = [
                    u for u in batch_u
                    if (u[2] not in anchors or live_reps.get(anchors[u[2]]) == u[2])
                    and (not (u[0] or u[1]) or (u[0] or u[1]) in live_people)
                    and not ((u[0] and (u[5], u[0]) in live_rej) or (u[1] and (u[5], u[1]) in live_rej))
                ]
                if safe_batch:
                    cursor = conn.executemany(
                        """
                        UPDATE faces
                        SET person_id=?, suggested_person_id=?, cluster_id=?, assignment_source=?, confidence=?
                        WHERE id=? AND is_background=0 AND assignment_source!='manual'
                          AND person_id IS ? AND suggested_person_id IS ? AND cluster_id IS ? AND assignment_source=?
                        """,
                        safe_batch,
                    )
                    applied_changes += cursor.rowcount
            if start + chunk_sz < len(updates):
                time.sleep(0.002)

        # Refresh covers ONLY for persons affected by updates or having missing/stale covers
        if persons:
            with self.db.transaction() as conn:
                stale_pids = {
                    r[0]
                    for r in conn.execute(
                        """SELECT p.id FROM persons p
                           WHERE p.cover_face_id IS NULL
                              OR NOT EXISTS (
                                  SELECT 1 FROM faces f
                                  JOIN photos ph ON ph.id=f.photo_id AND ph.archived=0
                                  WHERE f.id=p.cover_face_id AND f.person_id=p.id
                                    AND f.is_background=0 AND f.crop_rel_path!=''
                              )"""
                    )
                }
                to_refresh = (affected_person_ids & person_map.keys()) | stale_pids
                for pid in to_refresh:
                    self.db.refresh_person_cover_in(conn, pid)

        if applied_changes > 0:
            self.db.checkpoint_passive()

        # Count current distinct unassigned visible clusters via covering index
        if has_archived:
            cc_row = self.db.fetchone(
                """
                SELECT COUNT(DISTINCT f.cluster_id) AS c
                FROM faces f INDEXED BY idx_faces_unassigned_cluster_cover
                JOIN photos p INDEXED BY idx_visible_ids ON p.id=f.photo_id AND p.archived=0
                WHERE f.is_background=0 AND f.assignment_source='unassigned' AND f.cluster_id IS NOT NULL
                """
            )
        else:
            cc_row = self.db.fetchone(
                """
                SELECT COUNT(*) AS c FROM (
                    SELECT 1 FROM faces f INDEXED BY idx_faces_unassigned_cluster_cover
                    WHERE f.is_background=0 AND f.assignment_source='unassigned' AND f.cluster_id IS NOT NULL
                    GROUP BY f.cluster_id
                )
                """
            )
        cluster_count = int(cc_row["c"]) if cc_row else 0
        if total_fg_faces > 50000:
            gc.collect()

        return {
            "persons": len(persons),
            "total_fg_faces": total_fg_faces,
            "auto_assigned": auto_count,
            "suggested": suggested_count,
            "unassigned_clusters": cluster_count,
            "classifier_active": clf is not None,
            "hard_negatives": len(rejected_pairs),
            "changed_faces": applied_changes,
        }


class _CombinedEvent:
    """Event-compatible proxy set whenever either underlying threading.Event is set."""

    def __init__(self, primary: threading.Event, extra: threading.Event | None = None) -> None:
        self._primary = primary
        self._extra = extra

    def is_set(self) -> bool:
        return self._primary.is_set() or (self._extra is not None and self._extra.is_set())

    def set(self) -> None:
        self._primary.set()

    def wait(self, timeout: float | None = None) -> bool:
        if self._extra is None:
            return self._primary.wait(timeout)
        if self.is_set():
            return True
        deadline = None if timeout is None else time.monotonic() + timeout
        while not self.is_set():
            rem = 0.05 if deadline is None else min(0.05, deadline - time.monotonic())
            if rem <= 0:
                return self.is_set()
            self._primary.wait(rem)
        return True


class BackgroundFaceLearner:
    """
    Coalescing single-worker background scheduler for face reclassification.
    Never occupies HTTP _write_lock or job_manager.busy(), so users can keep naming/confirming at <200 ms.
    """

    _MAX_WAIT_S = 6.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._lib_locks: dict[Path, threading.Lock] = {}
        self._lib_cancels: dict[Path, set[threading.Event]] = defaultdict(set)
        self._active_libs: set[Path] = set()
        self._direct_runs: dict[Path, int] = {}
        self._thread: threading.Thread | None = None
        self._pending: dict[str, Any] | None = None
        self._cancel_ev = threading.Event()
        self._running_dir: Path | None = None
        self._running = False
        self._revision = 0
        self._last_finished_at = ""
        self._last_result: dict[str, Any] = {}
        self._last_error: str | None = None
        self._last_dir: Path | None = None

    def _lib_lock(self, library_dir: Path) -> threading.Lock:
        key = library_dir.resolve()
        with self._lock:
            lk = self._lib_locks.get(key)
            if lk is None:
                lk = threading.Lock()
                self._lib_locks[key] = lk
            return lk

    def _cancel_locked(self, key: Path | None, *, include_direct: bool = True) -> None:
        if key is None or (self._pending and self._pending["library_dir"] == key):
            self._pending = None
        if key is None:
            self._cancel_ev.set()
            if include_direct:
                for evs in self._lib_cancels.values():
                    for ev in evs:
                        ev.set()
        else:
            if self._running_dir == key:
                self._cancel_ev.set()
            if include_direct:
                for ev in self._lib_cancels.get(key, ()):
                    ev.set()
        self._cond.notify_all()

    def run_exclusive(
        self,
        db: Database,
        settings: AppSettings,
        *,
        recluster_all: bool = False,
        cancel_ev: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Run active learning synchronously under the per-library mutex so direct & background runs never race."""
        key = db.library_dir.resolve()
        direct_ev = threading.Event()
        eff_cancel: Any = direct_ev if cancel_ev is None else _CombinedEvent(direct_ev, cancel_ev)
        with self._cond:
            self._direct_runs[key] = self._direct_runs.get(key, 0) + 1
            self._cancel_locked(key, include_direct=False)
            self._lib_cancels[key].add(direct_ev)
        try:
            lib_lock = self._lib_lock(key)
            with lib_lock:
                if db._closed or eff_cancel.is_set():
                    return {"cancelled": True, "changed_faces": 0}
                with self._cond:
                    self._active_libs.add(key)
                    self._running = True
                    self._running_dir = key
                try:
                    res = ActiveFaceLearner(db, settings).retrain_and_reclassify(
                        recluster_all=recluster_all,
                        cancel_ev=eff_cancel,
                    )
                    if not res.get("cancelled"):
                        with self._cond:
                            self._last_dir = key
                            self._last_finished_at = now_iso()
                            self._last_result = res
                            self._last_error = None
                    return res
                except Exception as exc:
                    with self._cond:
                        self._last_dir = key
                        self._last_error = str(exc)
                    raise
                finally:
                    with self._cond:
                        self._active_libs.discard(key)
                        if not self._active_libs:
                            self._running = False
                            self._running_dir = None
                        self._cond.notify_all()
        finally:
            with self._cond:
                evs = self._lib_cancels.get(key)
                if evs is not None:
                    evs.discard(direct_ev)
                    if not evs:
                        self._lib_cancels.pop(key, None)
                self._direct_runs[key] -= 1
                if not self._direct_runs[key]:
                    del self._direct_runs[key]
                self._cond.notify_all()

    def stop_for(self, library_dir: Path, timeout: float = 10.0) -> bool:
        """Cancel queued/running learning for one library and wait strictly until its mutex is idle."""
        key = library_dir.resolve()
        self.cancel_for(key)
        deadline = time.monotonic() + timeout
        with self._cond:
            while (
                key in self._direct_runs
                or key in self._active_libs
                or (self._running and self._running_dir == key)
                or (self._pending is not None and self._pending["library_dir"] == key)
            ):
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return False
                self._cond.wait(rem)
            return True

    def schedule(
        self,
        db: Database,
        settings: AppSettings,
        *,
        debounce_s: float = 2.5,
        recluster_all: bool = False,
    ) -> dict[str, Any]:
        key = db.library_dir.resolve()
        with self._cond:
            self._revision += 1
            # Keep one trailing pass for all edits while the current pass
            # finishes. Continuous input must neither cancel it nor defer forever.
            prev = self._pending if self._pending and self._pending["db"] is db else None
            now = time.monotonic()
            deadline = prev["deadline"] if prev else now + self._MAX_WAIT_S
            run_at = min(deadline, now + max(0.0, debounce_s))
            if prev and prev["run_at"] <= now:
                run_at = now
            self._pending = {
                "db": db,
                "settings": settings.model_copy(deep=True),
                "library_dir": key,
                "run_at": run_at,
                "deadline": deadline,
                "recluster_all": recluster_all or bool(prev and prev["recluster_all"]),
                "revision": self._revision,
            }
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, name="face-learner", daemon=True)
                self._thread.start()
            self._cond.notify_all()
            return self._status_locked(key)

    def cancel_for(self, library_dir: Path | None = None) -> None:
        key = library_dir.resolve() if library_dir is not None else None
        with self._cond:
            self._cancel_locked(key)

    def status(self, library_dir: Path) -> dict[str, Any]:
        key = library_dir.resolve()
        with self._lock:
            return self._status_locked(key)

    def _status_locked(self, library_dir: Path) -> dict[str, Any]:
        key = library_dir.resolve()
        queued = bool(self._pending and self._pending["library_dir"] == key)
        running = bool(key in self._active_libs or (self._running and self._running_dir == key))
        same_last = self._last_dir == key
        return {
            "running": running,
            "queued": queued,
            "revision": self._revision,
            "last_finished_at": self._last_finished_at if same_last else "",
            "last_result": dict(self._last_result) if same_last else {},
            "error": self._last_error if same_last else None,
        }

    def wait_idle(self, timeout: float = 10.0) -> bool:
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._running or self._pending is not None or self._direct_runs or self._active_libs:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return False
                self._cond.wait(rem)
            return True

    def _loop(self) -> None:
        while True:
            with self._cond:
                while self._pending is None:
                    self._cond.wait(timeout=30.0)
                    if self._pending is None:
                        self._thread = None
                        return
                wait_s = self._pending["run_at"] - time.monotonic()
                if wait_s > 0:
                    self._cond.wait(timeout=wait_s)
                    continue
                task = self._pending
                self._pending = None
                lib_key: Path = task["library_dir"]
                cancel_ev = threading.Event()
                self._cancel_ev = cancel_ev
                self._lib_cancels[lib_key].add(cancel_ev)
                self._running = True
                self._running_dir = lib_key
            lib_lock = self._lib_lock(lib_key)
            try:
                with lib_lock:
                    with self._cond:
                        self._active_libs.add(lib_key)
                    try:
                        db: Database = task["db"]
                        if not db._closed and not cancel_ev.is_set():
                            res = ActiveFaceLearner(db, task["settings"]).retrain_and_reclassify(
                                recluster_all=bool(task["recluster_all"]),
                                cancel_ev=cancel_ev,
                            )
                            if not res.get("cancelled"):
                                with self._cond:
                                    self._last_dir = lib_key
                                    self._last_finished_at = now_iso()
                                    self._last_result = res
                                    self._last_error = None
                    finally:
                        with self._cond:
                            self._active_libs.discard(lib_key)
            except Exception as exc:
                with self._cond:
                    self._last_dir = lib_key
                    self._last_error = str(exc)
            finally:
                with self._cond:
                    evs = self._lib_cancels.get(lib_key)
                    if evs is not None:
                        evs.discard(cancel_ev)
                        if not evs:
                            self._lib_cancels.pop(lib_key, None)
                    if not self._active_libs:
                        self._running = False
                        self._running_dir = None
                    self._cond.notify_all()


face_learner_scheduler = BackgroundFaceLearner()
