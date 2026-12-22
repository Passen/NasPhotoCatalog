"""Match newly formed unknown groups to stable IDs without reclustering history."""
from __future__ import annotations

from collections import defaultdict
from threading import Event

import numpy as np

from ..database import Database

# Cosine values always come from the original unit vectors. The hash is used
# only to shortlist pairs when comparing every old group would be too costly.
_MARGIN = 0.06
_TABLES, _BITS, _LIMIT = 20, 12, 8
_EXACT_PAIRS = 2_000_000
_ELIGIBLE = "f.is_background=0 AND f.assignment_source='unassigned' AND f.cluster_id IS NOT NULL"


class _Shortlist:
    """Deterministic angular LSH over incoming centers; bounded candidate pools."""

    def __init__(self, centers: np.ndarray):
        self.centers = centers
        self.planes = np.random.default_rng(4432).standard_normal(
            (centers.shape[1], _TABLES * _BITS), dtype=np.float32
        )
        # Very crowded buckets are ambiguous. Ignore them instead of favoring the first arrivals.
        self.buckets = np.full((_TABLES * 2**_BITS, _LIMIT), -1, dtype=np.int32)
        codes = np.concatenate([self._codes(centers[i:i + 4096]) for i in range(0, len(centers), 4096)])
        for col in range(_TABLES):
            values = codes[:, col]
            order = values.argsort(kind="stable")
            keys = values[order]
            ids, starts, counts = np.unique(keys, return_index=True, return_counts=True)
            for n in range(_LIMIT):
                ok = (counts > n) & (counts <= _LIMIT)
                self.buckets[ids[ok], n] = order[starts[ok] + n]

    def _codes(self, vectors):
        bits = (vectors @ self.planes > 0).reshape(len(vectors), _TABLES, _BITS)
        return bits @ (1 << np.arange(_BITS, dtype=np.int32)) + (np.arange(_TABLES, dtype=np.int32) << _BITS)

    def score(self, old: np.ndarray, minimum: float):
        candidates = self.buckets[self._codes(old)].reshape(len(old), -1)
        rows, col = np.nonzero(candidates >= 0)
        pairs = np.unique(rows * len(self.centers) + candidates[rows, col])
        for offset in range(0, len(pairs), 4096):
            i, j = np.divmod(pairs[offset:offset + 4096], len(self.centers))
            scores = np.einsum("ij,ij->i", old[i], self.centers[j])
            for k in np.flatnonzero(scores >= minimum):
                yield int(i[k]), int(j[k]), float(scores[k])


def _representatives(db: Database, excluded: set[str], cancel: Event | None):
    """One high-salience representative per old cluster, in physical read order."""
    join = ("CROSS JOIN photos p INDEXED BY idx_visible_ids ON p.id=f.photo_id AND p.archived=0"
            if db.has_archived_photos() else "")

    def select(conn):
        rows = conn.execute(f"""SELECT f.cluster_id, f.rowid, f.id FROM faces f
            INDEXED BY idx_faces_unassigned_cluster_cover {join}
            WHERE {_ELIGIBLE} ORDER BY f.cluster_id, f.salience_score DESC, f.id""")
        previous = None
        selected = []
        for n, (cid, rowid, fid) in enumerate(rows):
            if n % 4096 == 0 and cancel is not None and cancel.is_set():
                return []
            if cid != previous and fid not in excluded:
                selected.append(rowid)
                previous = cid
        return sorted(selected)

    return db.read_query(select)


def _nearest(db, centers, excluded, threshold, cancel, rep_cache=None):
    winners = {}
    second = defaultdict(float)
    minimum = threshold - _MARGIN

    if rep_cache is not None:
        dim = centers.shape[1]
        items = [
            (cid, fid, vec)
            for cid, (_, fid, vec) in sorted(rep_cache.items())
            if fid not in excluded and vec is not None and len(vec) == dim
        ]
        if not items:
            return {}
        shortlist = _Shortlist(centers) if len(items) * len(centers) > _EXACT_PAIRS and len(centers) > 128 else None
        for start in range(0, len(items), 500):
            if cancel is not None and cancel.is_set():
                return {}
            chunk = items[start:start + 500]
            old = np.stack([vec for _, _, vec in chunk]).astype(np.float32, copy=False)
            norms = np.linalg.norm(old, axis=1, keepdims=True)
            old = np.divide(old, norms, out=np.zeros_like(old), where=np.isfinite(norms) & (norms > 1e-6))
            if shortlist:
                pairs = shortlist.score(old, minimum)
            else:
                scores = old @ centers.T
                pairs = ((i, j, float(scores[i, j])) for i, j in zip(*np.nonzero(scores >= minimum)))
            for i, j, score in pairs:
                latest = winners.get(j)
                if latest is None or score > latest[0]:
                    if latest is not None:
                        second[j] = latest[0]
                    winners[j] = (score, chunk[i][0], chunk[i][1])
                else:
                    second[j] = max(second[j], score)
        return {j: hit for j, hit in winners.items() if hit[0] >= threshold and hit[0] - second[j] >= _MARGIN}

    rowids = _representatives(db, excluded, cancel)
    if not rowids:
        return {}
    shortlist = _Shortlist(centers) if len(rowids) * len(centers) > _EXACT_PAIRS and len(centers) > 128 else None
    for start in range(0, len(rowids), 500):
        if cancel is not None and cancel.is_set():
            return {}
        chunk = rowids[start:start + 500]
        placeholders = ",".join("?" for _ in chunk)
        rows = db.fetchall(f"""SELECT f.id, f.cluster_id, f.embedding FROM faces f
            WHERE f.rowid IN ({placeholders}) AND {_ELIGIBLE} AND length(f.embedding)=?""",
                           (*chunk, centers.shape[1] * 4))
        if not rows:
            continue
        old = np.frombuffer(b"".join(r["embedding"] for r in rows), dtype=np.float32).reshape(len(rows), -1)
        norms = np.linalg.norm(old, axis=1, keepdims=True)
        old = np.divide(old, norms, out=np.zeros_like(old), where=np.isfinite(norms) & (norms > 1e-6))
        if shortlist:
            pairs = shortlist.score(old, minimum)
        else:
            scores = old @ centers.T
            pairs = ((i, j, float(scores[i, j])) for i, j in zip(*np.nonzero(scores >= minimum)))
        for i, j, score in pairs:
            latest = winners.get(j)
            if latest is None or score > latest[0]:
                if latest is not None:
                    second[j] = latest[0]
                winners[j] = (score, rows[i]["cluster_id"], rows[i]["id"])
            else:
                second[j] = max(second[j], score)
    return {j: hit for j, hit in winners.items() if hit[0] >= threshold and hit[0] - second[j] >= _MARGIN}


def assign_groups(db: Database, vectors: np.ndarray, labels: np.ndarray, ids: list[str],
                  photos: list[str], excluded: set[str], distance: float,
                  recluster_all: bool, cancel: Event | None,
                  rep_cache: dict[int, tuple[float, str, np.ndarray]] | None = None):
    """Return the proposed group per face and the anchors to recheck at write time."""
    rejected = defaultdict(set)
    for r in db.fetchall("SELECT rep_face_a,rep_face_b FROM cluster_rejections"):
        a, b = r["rep_face_a"], r["rep_face_b"]
        rejected[a].add(b)
        rejected[b].add(a)

    # A new provisional group may itself contain two near-identical faces from
    # one picture. Split such collisions rather than letting them bridge groups.
    members = defaultdict(list)
    occupied = defaultdict(set)
    blocked = defaultdict(set)
    split = len(ids)
    for i, raw in enumerate(labels):
        label = int(raw)
        if photos[i] in occupied[label] or ids[i] in blocked[label]:
            label = split
            split += 1
        members[label].append(i)
        occupied[label].add(photos[i])
        blocked[label].update(rejected.get(ids[i], ()))

    groups = sorted(members, key=lambda key: (-len(members[key]), key))
    next_id = 1 if recluster_all else int(db.fetchone(
        "SELECT COALESCE(MAX(cluster_id), 0) AS m FROM faces "
        "WHERE is_background=0 AND assignment_source='unassigned' AND cluster_id IS NOT NULL"
    )["m"]) + 1
    mapping = {key: next_id + j for j, key in enumerate(groups)}
    anchors = {}
    if not recluster_all and next_id > 1:
        centers = np.empty((len(groups), vectors.shape[1]), dtype=np.float32)
        for j, key in enumerate(groups):
            indices = members[key]
            centers[j] = vectors[indices[0]] if len(indices) == 1 else vectors[indices].mean(axis=0)
        centers /= np.maximum(np.linalg.norm(centers, axis=1, keepdims=True), 1e-6)
        minimum = min(1.0, max(0.60, 1.0 - distance + 0.025))
        near = _nearest(db, centers, excluded, minimum, cancel, rep_cache=rep_cache)
        proposals = defaultdict(list)
        for j, (score, cid, rep) in near.items():
            proposals[cid].append((score, groups[j], rep))
        for cid, options in proposals.items():
            if cancel is not None and cancel.is_set():
                return None
            options.sort(reverse=True)
            if len(options) > 1 and options[0][0] - options[1][0] < _MARGIN:
                continue
            _, key, anchor = options[0]
            old = db.fetchall(f"""SELECT f.id, f.photo_id FROM faces f
                INDEXED BY idx_faces_unassigned_cluster_cover WHERE {_ELIGIBLE} AND f.cluster_id=?""", (cid,))
            if any(row["photo_id"] in occupied[key] or row["id"] in blocked[key] for row in old):
                continue
            mapping[key] = cid
            anchors[cid] = anchor
    result = [0] * len(ids)
    for key, indices in members.items():
        for i in indices:
            result[i] = mapping[key]
    return result, anchors
