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
        row = self.db.fetchone(
            f"""
            SELECT f.embedding_dim, COUNT(*) AS c
            FROM faces f {join}
            WHERE f.is_background=0 AND f.embedding IS NOT NULL AND f.embedding_dim > 0
            GROUP BY f.embedding_dim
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
            FROM faces f {vis_join}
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

        if _KMeans is not None and _LogisticRegression is not None:
            KMeans, LogisticRegression = _KMeans, _LogisticRegression
        else:
            from sklearn.cluster import KMeans
            from sklearn.linear_model import LogisticRegression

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
                f"SELECT f.photo_id, f.person_id FROM faces f {vis_join} WHERE f.is_background=0 AND f.assignment_source='manual' AND f.person_id IS NOT NULL AND (f.embedding IS NULL OR f.embedding_dim IS NULL OR f.embedding_dim<=0)"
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

        proto_matrix = np.vstack(list(prototypes.values())) if known_pids else None
        proto_starts = np.cumsum([0] + [len(prototypes[p]) for p in known_pids[:-1]]) if known_pids else None
        clf_columns = [clf_classes.index(p) for p in known_pids] if (clf is not None and known_pids) else []
        negatives = [
            (i, np.vstack(rejected_vecs_by_person[p]))
            for i, p in enumerate(known_pids)
            if rejected_vecs_by_person.get(p)
        ]

        # Stream non-manual foreground faces in bounded chunks so peak RAM stays tiny (< 100 MB even at 500k faces)
        auto_count = 0
        suggested_count = 0
        total_fg_faces = valid_manual_count
        auto_entries: list[tuple[Any, ...]] = []  # (new_tuple, old_tuple, fid)
        auto_conflicts: dict[tuple[str, str], list[tuple[float, int]]] = defaultdict(list)
        updates: list[tuple[Any, ...]] = []  # (person_id, suggested_person_id, cluster_id, assignment_source, confidence, fid)
        affected_person_ids: set[str] = set()
        need_cluster_ids: list[str] = []
        need_cluster_old: list[tuple[Any, ...]] = []
        need_cluster_vecs: list[np.ndarray] = []

        # Stream SQL on read-only connection so writer lock is never held during scans
        last_rowid = 0
        stream_sql = (
            f"""
            SELECT f.rowid AS _rid, f.id, f.photo_id, f.embedding, f.embedding_dim,
                   f.person_id, f.assignment_source, f.det_score, f.sharpness,
                   f.yaw, f.w, f.h, f.suggested_person_id, f.cluster_id, f.confidence
            FROM faces f INDEXED BY idx_faces_bg {vis_join}
            WHERE f.rowid > ? AND f.is_background=0
              AND f.embedding IS NOT NULL AND f.embedding_dim > 0
            ORDER BY f.rowid ASC
            LIMIT ?
            """
        )

        while True:
            if cancel_ev is not None and cancel_ev.is_set():
                return {"cancelled": True, "changed_faces": 0}
            chunk = self.db.fetchall(stream_sql, (last_rowid, batch_size))
            if not chunk:
                break
            last_rowid = int(chunk[-1]["_rid"])

            valid_rows: list[dict[str, Any]] = []
            valid_vecs: list[np.ndarray] = []
            for r in chunk:
                # Skip still-valid manual rows (already counted in valid_manual_count)
                if r["assignment_source"] == "manual":
                    continue
                if int(r["embedding_dim"]) != main_dim:
                    if r["assignment_source"] in ("auto", "suggested"):
                        updates.append((None, None, None, "unassigned", 0.0, r["id"]))
                        if r["person_id"]:
                            affected_person_ids.add(r["person_id"])
                    continue
                vec = _decode_unit_vec(r["embedding"], main_dim)
                if vec is None:
                    if r["assignment_source"] in ("auto", "suggested"):
                        updates.append((None, None, None, "unassigned", 0.0, r["id"]))
                        if r["person_id"]:
                            affected_person_ids.add(r["person_id"])
                    continue
                total_fg_faces += 1
                valid_rows.append(r)
                valid_vecs.append(vec)

            if not valid_rows:
                continue

            if not known_pids:
                for r, vec in zip(valid_rows, valid_vecs):
                    if recluster_all or r["assignment_source"] != "unassigned" or r["cluster_id"] is None:
                        old_t = (r["person_id"], r["suggested_person_id"], r["cluster_id"], r["assignment_source"], r["confidence"])
                        need_cluster_ids.append(r["id"])
                        need_cluster_old.append(old_t)
                        need_cluster_vecs.append(vec)
                continue

            # Score in 128-row sub-blocks for compact cache footprint
            for sub_start in range(0, len(valid_rows), 128):
                sub_rows = valid_rows[sub_start:sub_start + 128]
                vecs = np.stack(valid_vecs[sub_start:sub_start + 128])
                similarity = np.maximum.reduceat(vecs @ proto_matrix.T, proto_starts, axis=1).astype(np.float64)  # type: ignore[union-attr]
                scores = similarity.copy()
                if clf is not None:
                    scores = 0.72 * scores + 0.28 * clf.predict_proba(vecs)[:, clf_columns]
                for col, neg in negatives:
                    scores[:, col] -= 0.65 * np.maximum(0.0, (vecs @ neg.T).max(axis=1) - 0.70)
                np.maximum(scores, 0.0, out=scores)
                for i, row in enumerate(sub_rows):
                    for col in forbidden.get(row["id"], ()):
                        similarity[i, col] = scores[i, col] = -np.inf
                idx = np.arange(len(sub_rows))
                winners = scores.argmax(axis=1)
                best = scores[idx, winners]
                proto = similarity[idx, winners]
                scores[idx, winners] = similarity[idx, winners] = -np.inf
                runners = scores.argmax(axis=1)
                others = similarity.max(axis=1)

                for i, r in enumerate(sub_rows):
                    fid = r["id"]
                    old_t = (r["person_id"], r["suggested_person_id"], r["cluster_id"], r["assignment_source"], r["confidence"])
                    j, k = int(winners[i]), int(runners[i])
                    if not np.isfinite(best[i]):
                        if recluster_all or r["assignment_source"] != "unassigned" or r["cluster_id"] is None:
                            need_cluster_ids.append(fid)
                            need_cluster_old.append(old_t)
                            need_cluster_vecs.append(vecs[i].copy())
                        continue

                    best_pid = known_pids[j]
                    best_score = float(best[i])
                    best_proto = float(proto[i])
                    second_score = float(scores[i, k]) if np.isfinite(scores[i, k]) else 0.0
                    next_proto = float(others[i])
                    margin = best_score - second_score
                    req_auto = person_auto_thresh.get(best_pid, base_auto)

                    weak_crop = (
                        0 < (r["sharpness"] or 0) < 26
                        or 0 < (r["det_score"] or 0) < 0.66
                        or abs(r["yaw"] or 0) > 48
                        or min(r["w"], r["h"]) < 0.025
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
                        auto_conflicts[(r["photo_id"], best_pid)].append((best_score, entry_idx))
                        auto_entries.append(((best_pid, None, None, "auto", conf), old_t, fid))
                        auto_count += 1
                    elif best_proto >= base_suggest or best_score >= base_suggest:
                        new_t = (None, best_pid, None, "suggested", conf)
                        if new_t != old_t:
                            updates.append((*new_t, fid))
                            if old_t[0]:
                                affected_person_ids.add(old_t[0])
                        suggested_count += 1
                    else:
                        if recluster_all or r["assignment_source"] != "unassigned" or r["cluster_id"] is None:
                            need_cluster_ids.append(fid)
                            need_cluster_old.append(old_t)
                            need_cluster_vecs.append(vecs[i].copy())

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
                updates.append((*new_t, fid))
                if new_t[0] != old_t[0]:
                    if new_t[0]:
                        affected_person_ids.add(new_t[0])
                    if old_t[0]:
                        affected_person_ids.add(old_t[0])
        auto_entries.clear()
        auto_conflicts.clear()

        if cancel_ev is not None and cancel_ev.is_set():
            return {"cancelled": True, "changed_faces": 0}

        # Cluster ONLY faces that actually need a cluster_id (newly scanned / newly demoted, or explicit recluster_all)
        if need_cluster_ids:
            if recluster_all:
                base_cid = 1
            else:
                max_row = self.db.fetchone(
                    "SELECT COALESCE(MAX(cluster_id), 0) AS m FROM faces WHERE is_background=0 AND assignment_source='unassigned' AND cluster_id IS NOT NULL"
                )
                base_cid = int(max_row["m"]) + 1 if max_row else 1

            if len(need_cluster_ids) == 1:
                new_t = (None, None, base_cid, "unassigned", 0.0)
                if new_t != need_cluster_old[0]:
                    updates.append((*new_t, need_cluster_ids[0]))
                    if need_cluster_old[0][0]:
                        affected_person_ids.add(need_cluster_old[0][0])
            else:
                umat = _normalize_rows(np.vstack(need_cluster_vecs))
                need_cluster_vecs.clear()
                raw_labels = cluster_unknowns(umat, float(self.settings.face_cluster_eps), cancel_ev=cancel_ev)
                del umat
                if raw_labels is None:
                    return {"cancelled": True, "changed_faces": 0}
                counts: dict[int, int] = defaultdict(int)
                for lbl in raw_labels:
                    counts[int(lbl)] += 1
                sorted_lbls = sorted(counts.keys(), key=lambda c: (-counts[c], c))
                remap = {old: base_cid + idx for idx, old in enumerate(sorted_lbls)}
                for fid, old_t, lbl in zip(need_cluster_ids, need_cluster_old, raw_labels):
                    new_t = (None, None, remap[int(lbl)], "unassigned", 0.0)
                    if new_t != old_t:
                        updates.append((*new_t, fid))
                        if old_t[0]:
                            affected_person_ids.add(old_t[0])
            need_cluster_ids.clear()
            need_cluster_old.clear()
            need_cluster_vecs.clear()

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
                safe_batch = [
                    u for u in batch_u
                    if (not (u[0] or u[1]) or (u[0] or u[1]) in live_people)
                    and not ((u[0] and (u[5], u[0]) in live_rej) or (u[1] and (u[5], u[1]) in live_rej))
                ]
                if safe_batch:
                    cursor = conn.executemany(
                        """
                        UPDATE faces
                        SET person_id=?, suggested_person_id=?, cluster_id=?, assignment_source=?, confidence=?
                        WHERE id=? AND is_background=0 AND assignment_source!='manual'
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


class BackgroundFaceLearner:
    """
    Coalescing single-worker background scheduler for face reclassification.
    Never occupies HTTP _write_lock or job_manager.busy(), so users can keep naming/confirming at <200 ms.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._lib_locks: dict[Path, threading.Lock] = {}
        self._active_libs: set[Path] = set()
        self._direct_runs: dict[Path, int] = {}
        self._thread: threading.Thread | None = None
        self._pending: dict[str, Any] | None = None
        self._cancel_ev = threading.Event()
        self._running_dir: Path | None = None
        self._running = False
        self._running_recluster = False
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
        with self._cond:
            self._direct_runs[key] = self._direct_runs.get(key, 0) + 1
        try:
            self.cancel_for(db.library_dir)
            lib_lock = self._lib_lock(key)
            with lib_lock:
                if db._closed or (cancel_ev is not None and cancel_ev.is_set()):
                    return {"cancelled": True, "changed_faces": 0}
                with self._cond:
                    self._active_libs.add(key)
                    self._running = True
                    self._running_dir = db.library_dir
                    self._running_recluster = recluster_all
                try:
                    res = ActiveFaceLearner(db, settings).retrain_and_reclassify(
                        recluster_all=recluster_all,
                        cancel_ev=cancel_ev,
                    )
                    if not res.get("cancelled"):
                        with self._cond:
                            self._last_dir = db.library_dir
                            self._last_finished_at = now_iso()
                            self._last_result = res
                            self._last_error = None
                    return res
                except Exception as exc:
                    with self._cond:
                        self._last_dir = db.library_dir
                        self._last_error = str(exc)
                    raise
                finally:
                    with self._cond:
                        self._active_libs.discard(key)
                        if not self._active_libs:
                            self._running = False
                            self._running_dir = None
                            self._running_recluster = False
                        self._cond.notify_all()
        finally:
            with self._cond:
                self._direct_runs[key] -= 1
                if not self._direct_runs[key]:
                    del self._direct_runs[key]
                self._cond.notify_all()

    def stop_for(self, library_dir: Path, timeout: float = 10.0) -> bool:
        """Cancel queued/running learning for one library and wait strictly until its mutex is idle."""
        key = library_dir.resolve()
        self.cancel_for(library_dir)
        deadline = time.monotonic() + timeout
        with self._cond:
            while key in self._direct_runs or key in self._active_libs or (self._running and self._running_dir and self._running_dir.resolve() == key):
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
        with self._cond:
            self._revision += 1
            prev_recluster = bool(self._pending and self._pending["db"] is db and self._pending.get("recluster_all"))
            self._pending = {
                "db": db,
                "settings": settings.model_copy(deep=True),
                "library_dir": db.library_dir,
                "run_at": time.monotonic() + max(0.0, debounce_s),
                "recluster_all": recluster_all or prev_recluster,
                "revision": self._revision,
            }
            # Interrupt any stale in-flight pass so the newest manual edits take effect immediately
            if self._running and not self._running_recluster:
                self._cancel_ev.set()
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, name="face-learner", daemon=True)
                self._thread.start()
            self._cond.notify_all()
            return self._status_locked(db.library_dir)

    def cancel_for(self, library_dir: Path | None = None) -> None:
        with self._cond:
            if library_dir is None or (self._pending and self._pending["library_dir"] == library_dir):
                self._pending = None
            if library_dir is None or self._running_dir == library_dir:
                self._cancel_ev.set()
            self._cond.notify_all()

    def status(self, library_dir: Path) -> dict[str, Any]:
        with self._lock:
            return self._status_locked(library_dir)

    def _status_locked(self, library_dir: Path) -> dict[str, Any]:
        queued = bool(self._pending and self._pending["library_dir"] == library_dir)
        running = bool(self._running and self._running_dir == library_dir)
        same_last = self._last_dir == library_dir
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
            while self._running or self._pending is not None:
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
                self._cancel_ev = threading.Event()
                cancel_ev = self._cancel_ev
                self._running_recluster = task["recluster_all"]
                self._running = True
                self._running_dir = task["library_dir"]
            lib_key = task["library_dir"].resolve()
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
                                    self._last_dir = task["library_dir"]
                                    self._last_finished_at = now_iso()
                                    self._last_result = res
                                    self._last_error = None
                    finally:
                        with self._cond:
                            self._active_libs.discard(lib_key)
            except Exception as exc:
                with self._cond:
                    self._last_dir = task["library_dir"]
                    self._last_error = str(exc)
            finally:
                with self._cond:
                    if not self._active_libs:
                        self._running = False
                        self._running_dir = None
                        self._running_recluster = False
                    self._cond.notify_all()


face_learner_scheduler = BackgroundFaceLearner()
