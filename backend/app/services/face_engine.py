from __future__ import annotations

import hashlib
import math
import os
import threading
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

import cv2
import numpy as np

if TYPE_CHECKING:
    import onnxruntime as ort

from ..config import AppSettings
from .library import save_webp


class FaceModelUnavailable(RuntimeError):
    """Stop a pending batch without marking the remaining images as scanned."""


# Canonical ArcFace 112x112 5-point template
ARCFACE_DST = np.array(
    [
        [38.2946, 51.6963],
        [73.5318, 51.5014],
        [56.0252, 71.7366],
        [41.5493, 92.3655],
        [70.7299, 92.2041],
    ],
    dtype=np.float32,
)


def is_defocused(size: float, largest: float, sharp: float, max_sharpness: float) -> bool:
    """Reject shallow-DOF bokeh background faces relative to the sharpest face in frame."""
    return max_sharpness >= 100 and (
        (sharp < 35 and sharp < max_sharpness * 0.25)
        or (largest >= 0.08 and sharp < 80 and sharp < max_sharpness * 0.14 and size < largest * 0.85)
    )


def foreground_face(
    size: float,
    largest: float,
    sharpness: float,
    score: float,
    yaw: float,
    settings: AppSettings,
    max_sharpness: float = 0.0,
) -> bool:
    if is_defocused(size, largest, sharpness, max_sharpness):
        return False
    group_member = (
        largest < 0.10
        and size >= max(0.015, largest * 0.30)
        and sharpness >= max(40, settings.passerby_min_sharpness)
        and score >= 0.80
        and abs(yaw) < 40
    )
    if size < settings.passerby_min_rel_size and not group_member:
        return False
    if largest >= 0.14 and size < min(0.045, largest * 0.24):
        return False
    if size < 0.06 and sharpness < settings.passerby_min_sharpness:
        return False
    return abs(yaw) <= settings.passerby_max_yaw


def _umeyama_similarity(src: np.ndarray, dst: np.ndarray) -> np.ndarray:
    m, _ = cv2.estimateAffinePartial2D(src.astype(np.float32), dst.astype(np.float32), method=cv2.LMEDS)
    if m is not None:
        return m
    src_mean = src.mean(axis=0)
    dst_mean = dst.mean(axis=0)
    u = src - src_mean
    v = dst - dst_mean
    denom = float(np.sum(u * u)) + 1e-8
    a = float(np.sum(u[:, 0] * v[:, 0] + u[:, 1] * v[:, 1])) / denom
    b = float(np.sum(u[:, 0] * v[:, 1] - u[:, 1] * v[:, 0])) / denom
    tx = dst_mean[0] - (a * src_mean[0] - b * src_mean[1])
    ty = dst_mean[1] - (b * src_mean[0] + a * src_mean[1])
    return np.array([[a, -b, tx], [b, a, ty]], dtype=np.float32)


def _nms(boxes: np.ndarray, scores: np.ndarray, iou_thresh: float = 0.4) -> list[int]:
    if len(boxes) == 0:
        return []
    x1, y1, x2, y2 = boxes[:, 0], boxes[:, 1], boxes[:, 2], boxes[:, 3]
    areas = np.maximum(0.0, x2 - x1 + 1.0) * np.maximum(0.0, y2 - y1 + 1.0)
    order = scores.argsort()[::-1]
    keep: list[int] = []
    while order.size > 0:
        i = int(order[0])
        keep.append(i)
        if order.size == 1:
            break
        xx1 = np.maximum(x1[i], x1[order[1:]])
        yy1 = np.maximum(y1[i], y1[order[1:]])
        xx2 = np.minimum(x2[i], x2[order[1:]])
        yy2 = np.minimum(y2[i], y2[order[1:]])
        inter = np.maximum(0.0, xx2 - xx1 + 1.0) * np.maximum(0.0, yy2 - yy1 + 1.0)
        iou = inter / np.maximum(1e-6, areas[i] + areas[order[1:]] - inter)
        order = order[1:][iou <= iou_thresh]
    return keep


def _estimate_pose_from_kps5(kps5: np.ndarray) -> tuple[float, float]:
    """Signed yaw (positive toward image right) and pitch from 5 facial keypoints."""
    le, re, nose, lm, rm = np.asarray(kps5, dtype=float)
    axis = re - le
    span = max(1.0, float(np.linalg.norm(axis)))
    axis /= span
    down = np.array([-axis[1], axis[0]])
    origin = (le + re) * 0.5
    dx = (nose - origin) @ axis / span
    mouth = (lm + rm) * 0.5 - origin
    ratio = (nose - origin) @ down / max(1.0, mouth @ down)
    if abs(axis[1]) < 0.45:
        ratio = 0.5 * (ratio + (nose[1] - origin[1]) / max(1.0, mouth[1]))
    pitch = np.clip((ratio - 0.6) * 132.0, -55.0, 60.0)
    return round(math.degrees(math.atan(2 * dx)), 1), round(float(pitch), 1)


class FaceEngine:
    """
    NAS people classification face engine (DirectML/CUDA GPU with automatic CPU fallback):
      - det_10g.onnx (SCRFD face detection + 5 keypoints)
      - w600k_r50.onnx (512-dim ArcFace embeddings)
    Gracefully falls back to OpenCV YuNet + SFace if buffalo_l is unavailable.
    """

    def __init__(self, models_dir: Path) -> None:
        self.models_dir = Path(models_dir)
        self._lock = threading.RLock()
        self.backend_name = "uninitialized"
        self.provider_name = "CPUExecutionProvider"
        self.embedding_dim = 512

        self._det_sess: ort.InferenceSession | None = None
        self._rec_sess: ort.InferenceSession | None = None
        self._det_path: Path | None = None
        self._rec_path: Path | None = None
        self._rec_dynamic_batch: bool = False
        self._yunet: Any = None
        self._sface: Any = None
        self._anchor_cache: dict[tuple[int, int, int], np.ndarray] = {}

        self._init_sessions()

    def _make_session(self, onnx_path: Path, *, force_cpu: bool = False) -> ort.InferenceSession:
        import onnxruntime as ort
        avail = ort.get_available_providers()
        preferred = (
            ["CPUExecutionProvider"]
            if force_cpu
            else [p for p in ("DmlExecutionProvider", "CUDAExecutionProvider", "CPUExecutionProvider") if p in avail]
        )
        if not preferred:
            preferred = ["CPUExecutionProvider"]

        def _build_opts(use_dml: bool) -> ort.SessionOptions:
            so = ort.SessionOptions()
            so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            so.log_severity_level = 3
            cpu_threads = max(1, (os.cpu_count() or 4) - 2)
            so.intra_op_num_threads = cpu_threads
            so.inter_op_num_threads = 1
            if use_dml:
                so.enable_mem_pattern = False
                so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
            return so

        use_dml = "DmlExecutionProvider" in preferred
        try:
            sess = ort.InferenceSession(str(onnx_path), sess_options=_build_opts(use_dml), providers=preferred)
        except Exception:
            if preferred == ["CPUExecutionProvider"]:
                raise
            sess = ort.InferenceSession(str(onnx_path), sess_options=_build_opts(False), providers=["CPUExecutionProvider"])
        self.provider_name = sess.get_providers()[0]
        return sess

    def _is_dml(self, sess: ort.InferenceSession | None) -> bool:
        if sess is None:
            return False
        try:
            return "DmlExecutionProvider" in sess.get_providers()
        except Exception:
            return False

    def _fallback_det_to_cpu(self) -> bool:
        if self._det_path is None or not self._is_dml(self._det_sess):
            return False
        self._det_sess = self._make_session(self._det_path, force_cpu=True)
        return True

    def _fallback_rec_to_cpu(self) -> bool:
        if self._rec_path is None or not self._is_dml(self._rec_sess):
            return False
        self._rec_sess = self._make_session(self._rec_path, force_cpu=True)
        shape0 = self._rec_sess.get_inputs()[0].shape[0] if self._rec_sess.get_inputs() and self._rec_sess.get_inputs()[0].shape else 1
        self._rec_dynamic_batch = not isinstance(shape0, int) or shape0 != 1
        return True

    def _init_sessions(self) -> None:
        bdir = self.models_dir / "buffalo_l"
        det_p = bdir / "det_10g.onnx"
        rec_p = bdir / "w600k_r50.onnx"
        if det_p.exists() and rec_p.exists():
            try:
                det = self._make_session(det_p)
                rec = self._make_session(rec_p)
            except Exception:
                # A broken or interrupted model installation must not break basic browsing.
                self._try_fallback()
                return
            self._det_sess, self._rec_sess = det, rec
            self._det_path, self._rec_path = det_p, rec_p
            shape0 = rec.get_inputs()[0].shape[0] if rec.get_inputs() and rec.get_inputs()[0].shape else 1
            self._rec_dynamic_batch = not isinstance(shape0, int) or shape0 != 1
            self.backend_name = "insightface_buffalo_l"
            self.embedding_dim = 512
            return

        self._try_fallback()

    def _try_fallback(self) -> None:
        try:
            fdir = self.models_dir / "fallback"
            y_p = fdir / "face_detection_yunet_2023mar.onnx"
            s_p = fdir / "face_recognition_sface_2021dec.onnx"
            if y_p.exists() and s_p.exists():
                self._yunet = cv2.FaceDetectorYN.create(str(y_p), "", (960, 960), 0.78, 0.3, 5000)
                self._sface = cv2.dnn.readNetFromONNX(str(s_p))
                self.backend_name = "opencv_yunet_sface"
                self.provider_name = "OpenCV-CPU"
                self.embedding_dim = 128
        except (cv2.error, OSError):
            self._yunet = self._sface = None

    def status(self) -> dict[str, Any]:
        return {
            "ready": self.backend_name != "uninitialized",
            "backend": self.backend_name,
            "provider": self.provider_name,
            "embedding_dim": self.embedding_dim,
        }

    def _detect_scrfd(
        self, img_bgr: np.ndarray, input_size: int = 640, score_thresh: float = 0.48
    ) -> list[tuple[np.ndarray, float, np.ndarray]]:
        assert self._det_sess is not None
        h, w = img_bgr.shape[:2]
        scale = float(input_size) / max(h, w)
        nw, nh = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
        resized = cv2.resize(img_bgr, (nw, nh), interpolation=cv2.INTER_LINEAR)
        padded = np.zeros((input_size, input_size, 3), dtype=np.uint8)
        padded[:nh, :nw] = resized

        blob = cv2.dnn.blobFromImage(
            padded, 1.0 / 128.0, (input_size, input_size), (127.5, 127.5, 127.5), swapRB=True
        )
        in_name = self._det_sess.get_inputs()[0].name
        try:
            outputs = self._det_sess.run(None, {in_name: blob})
        except Exception:
            if not self._fallback_det_to_cpu():
                raise
            assert self._det_sess is not None
            in_name = self._det_sess.get_inputs()[0].name
            outputs = self._det_sess.run(None, {in_name: blob})

        strides = (8, 16, 32)
        fmc = 3
        all_boxes: list[np.ndarray] = []
        all_scores: list[np.ndarray] = []
        all_kps: list[np.ndarray] = []

        for idx, stride in enumerate(strides):
            scores = outputs[idx].reshape(-1)
            bbox_preds = outputs[idx + fmc].reshape(-1, 4) * stride
            kps_preds = outputs[idx + fmc * 2].reshape(-1, 10) * stride

            fh, fw = input_size // stride, input_size // stride
            key = (fh, fw, stride)
            centers = self._anchor_cache.get(key)
            if centers is None:
                yy, xx = np.mgrid[:fh, :fw]
                c = np.stack([xx, yy], axis=-1).reshape(-1, 2) * stride
                centers = np.repeat(c, 2, axis=0).astype(np.float32)
                self._anchor_cache[key] = centers

            pos = np.where(scores >= score_thresh)[0]
            if pos.size == 0:
                continue
            sc = scores[pos]
            c_pos = centers[pos]
            bp = bbox_preds[pos]
            kp = kps_preds[pos]

            x1 = c_pos[:, 0] - bp[:, 0]
            y1 = c_pos[:, 1] - bp[:, 1]
            x2 = c_pos[:, 0] + bp[:, 2]
            y2 = c_pos[:, 1] + bp[:, 3]
            boxes = np.stack([x1, y1, x2, y2], axis=-1) / scale

            kps = np.empty((pos.size, 5, 2), dtype=np.float32)
            for k in range(5):
                kps[:, k, 0] = (c_pos[:, 0] + kp[:, k * 2]) / scale
                kps[:, k, 1] = (c_pos[:, 1] + kp[:, k * 2 + 1]) / scale

            all_boxes.append(boxes)
            all_scores.append(sc)
            all_kps.append(kps)

        if not all_boxes:
            return []

        boxes_cat = np.concatenate(all_boxes, axis=0)
        scores_cat = np.concatenate(all_scores, axis=0)
        kps_cat = np.concatenate(all_kps, axis=0)
        keep = _nms(boxes_cat, scores_cat, iou_thresh=0.4)

        results: list[tuple[np.ndarray, float, np.ndarray]] = []
        for i in keep:
            b = boxes_cat[i]
            b[0] = np.clip(b[0], 0, w - 1)
            b[1] = np.clip(b[1], 0, h - 1)
            b[2] = np.clip(b[2], 0, w - 1)
            b[3] = np.clip(b[3], 0, h - 1)
            if (b[2] - b[0]) >= 12 and (b[3] - b[1]) >= 12:
                results.append((b, float(scores_cat[i]), kps_cat[i]))
        return results

    def _extract_embedding_arcface(self, aligned_112_bgr: np.ndarray) -> np.ndarray:
        assert self._rec_sess is not None
        blob = cv2.dnn.blobFromImage(
            aligned_112_bgr, 1.0 / 127.5, (112, 112), (127.5, 127.5, 127.5), swapRB=True
        )
        in_name = self._rec_sess.get_inputs()[0].name
        try:
            feat = self._rec_sess.run(None, {in_name: blob})[0].reshape(-1).astype(np.float32)
        except Exception:
            if not self._fallback_rec_to_cpu():
                raise
            assert self._rec_sess is not None
            in_name = self._rec_sess.get_inputs()[0].name
            feat = self._rec_sess.run(None, {in_name: blob})[0].reshape(-1).astype(np.float32)
        norm = float(np.linalg.norm(feat))
        return feat / max(norm, 1e-6)

    def _extract_embeddings_arcface_batch(self, aligned_list: list[np.ndarray]) -> list[np.ndarray]:
        assert self._rec_sess is not None
        if not aligned_list:
            return []
        if len(aligned_list) == 1 or not self._rec_dynamic_batch:
            return [self._extract_embedding_arcface(img) for img in aligned_list]
        out: list[np.ndarray] = []
        max_batch = 16
        for start in range(0, len(aligned_list), max_batch):
            chunk = aligned_list[start : start + max_batch]
            if len(chunk) == 1 or not self._rec_dynamic_batch:
                out.extend(self._extract_embedding_arcface(img) for img in chunk)
                continue
            try:
                blob = cv2.dnn.blobFromImages(
                    chunk, 1.0 / 127.5, (112, 112), (127.5, 127.5, 127.5), swapRB=True
                )
                in_name = self._rec_sess.get_inputs()[0].name
                feats = np.asarray(self._rec_sess.run(None, {in_name: blob})[0], dtype=np.float32)
                if feats.ndim == 2 and feats.shape[0] == len(chunk):
                    norms = np.maximum(np.linalg.norm(feats, axis=1, keepdims=True), 1e-6)
                    feats = feats / norms
                    out.extend(feats[i].copy() for i in range(len(chunk)))
                    continue
            except Exception:
                if self._fallback_rec_to_cpu():
                    return self._extract_embeddings_arcface_batch(aligned_list)
                self._rec_dynamic_batch = False
            out.extend(self._extract_embedding_arcface(img) for img in chunk)
        return out

    def _detect_fallback(self, img_bgr: np.ndarray) -> list[tuple[np.ndarray, float, np.ndarray]]:
        if self._yunet is None:
            return []
        h, w = img_bgr.shape[:2]
        side = 960
        scale = side / float(max(h, w))
        nw, nh = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
        sq = np.zeros((side, side, 3), dtype=np.uint8)
        sq[:nh, :nw] = cv2.resize(img_bgr, (nw, nh), interpolation=cv2.INTER_LINEAR)
        _, faces = self._yunet.detect(sq)
        if faces is None:
            return []
        out = []
        for row in faces:
            x1, y1 = max(0.0, row[0] / scale), max(0.0, row[1] / scale)
            x2, y2 = min(float(w), (row[0] + row[2]) / scale), min(float(h), (row[1] + row[3]) / scale)
            if x2 - x1 < 12 or y2 - y1 < 12:
                continue
            kps = np.array([[row[4 + 2 * k] / scale, row[5 + 2 * k] / scale] for k in range(5)], dtype=np.float32)
            out.append((np.array([x1, y1, x2, y2], dtype=np.float32), float(row[14]), kps))
        return out

    def detect_and_analyze(
        self,
        img_bgr: np.ndarray,
        photo_id: str,
        library_dir: Path,
        settings: AppSettings,
        *,
        review_match: Callable[[dict], bool] | None = None,
        allow_multiple_review: bool = False,
    ) -> list[dict[str, Any]]:
        """Keep all boxes. Recognize foreground faces, or one explicitly restored face."""
        if self.backend_name == "uninitialized":
            raise FaceModelUnavailable("人脸识别模型尚未就绪，请先运行 scripts/download_models.py 下载模型")

        h, w = img_bgr.shape[:2]
        with self._lock:
            if self._det_sess is not None:
                raw_dets = self._detect_scrfd(img_bgr, input_size=640, score_thresh=0.48)
            else:
                raw_dets = self._detect_fallback(img_bgr)

            if not raw_dets:
                return []

            max_rel = max(min((b[2] - b[0]) / w, (b[3] - b[1]) / h) for b, _, _ in raw_dets)
            aligned_faces: list[np.ndarray] = []
            sharp_values: list[float] = []
            for bbox, det_score, kps5 in raw_dets:
                m_align = _umeyama_similarity(kps5, ARCFACE_DST)
                aligned = cv2.warpAffine(img_bgr, m_align, (112, 112), flags=cv2.INTER_LINEAR, borderValue=0)
                gray_face = cv2.cvtColor(aligned[16:96, 16:96], cv2.COLOR_BGR2GRAY)
                sharp_values.append(float(cv2.Laplacian(gray_face, cv2.CV_64F).var()))
                aligned_faces.append(aligned)

        results: list[dict[str, Any]] = []
        used_face_ids: set[str] = set()
        for (bbox, det_score, kps5), sharpness in zip(raw_dets, sharp_values):
            x1, y1, x2, y2 = [float(v) for v in bbox]
            bw, bh = x2 - x1, y2 - y1
            nx, ny, nw, nh = x1 / w, y1 / h, bw / w, bh / h

            yaw, pitch = _estimate_pose_from_kps5(kps5)

            rel_size = min(nw, nh)
            cx_norm = nx + nw * 0.5
            cy_norm = ny + nh * 0.45
            center_bonus = 1.0 - 0.35 * math.hypot(cx_norm - 0.5, cy_norm - 0.45)
            pose_factor = max(0.15, 1.0 - abs(yaw) / 90.0)
            sharp_factor = min(1.0, sharpness / 60.0)
            size_factor = min(1.0, rel_size / 0.08)
            salience = round(
                float(
                    0.38 * size_factor
                    + 0.28 * sharp_factor
                    + 0.20 * det_score
                    + 0.14 * pose_factor * center_bonus
                ),
                4,
            )

            qx, qy, qw, qh = int(round(nx * 50.0)), int(round(ny * 50.0)), int(round(nw * 50.0)), int(round(nh * 50.0))
            ordinal = 0
            while True:
                face_id = hashlib.sha256(f"{photo_id}:{qx}:{qy}:{qw}:{qh}:{ordinal}".encode("utf-8")).hexdigest()[:16]
                if face_id not in used_face_ids:
                    used_face_ids.add(face_id)
                    break
                ordinal += 1
            results.append(
                {
                    "id": face_id,
                    "photo_id": photo_id,
                    "x": round(nx, 5),
                    "y": round(ny, 5),
                    "w": round(nw, 5),
                    "h": round(nh, 5),
                    "landmarks": kps5.round(1).tolist(),
                    "embedding": None,
                    "det_score": round(det_score, 4),
                    "sharpness": round(sharpness, 2),
                    "salience_score": salience,
                    "yaw": yaw,
                    "pitch": pitch,
                    "crop_rel_path": "",
                }
            )

        max_sharp = max((f["sharpness"] for f in results), default=0.0)
        for face in results:
            face["is_background"] = not foreground_face(
                min(face["w"], face["h"]),
                max_rel,
                face["sharpness"],
                face["det_score"],
                face["yaw"],
                settings,
                max_sharpness=max_sharp,
            )
        if results and all(f["is_background"] for f in results):
            best = max(results, key=lambda f: f["salience_score"])
            yaw = abs(best["yaw"] or 0.0)
            frontal_distant = (
                len(results) == 1
                and best["det_score"] >= 0.65
                and best["sharpness"] >= 20.0
                and yaw <= 35.0
            )
            if (
                (best["det_score"] >= 0.70 and best["sharpness"] >= 12.0 and yaw <= settings.passerby_max_yaw)
                or frontal_distant
            ) and not is_defocused(min(best["w"], best["h"]), max_rel, best["sharpness"], max_sharp):
                best["is_background"] = False

        # Classification (including the distant portrait fallback) must finish first.
        # Preserve detector indices until each vector and crop has been matched to its box.
        if review_match is None:
            indices = [i for i, face in enumerate(results) if not face["is_background"]]
        else:
            indices = [i for i, face in enumerate(results) if review_match(face)]
            if not indices or (not allow_multiple_review and len(indices) != 1):
                return []
        if not indices:
            return sorted(results, key=lambda r: r["x"])
        selected = [aligned_faces[i] for i in indices]
        with self._lock:
            if self._rec_sess is not None:
                embeddings: list[np.ndarray | None] = list(self._extract_embeddings_arcface_batch(selected))
            elif self._sface is not None:
                embeddings = []
                for aligned in selected:
                    blob = cv2.dnn.blobFromImage(aligned, 1.0, (112, 112), (0, 0, 0), swapRB=True)
                    self._sface.setInput(blob)
                    feat = self._sface.forward().reshape(-1).astype(np.float32)
                    embeddings.append(feat / max(float(np.linalg.norm(feat)), 1e-6))
            else:
                embeddings = [None] * len(selected)

        # Never hold the inference lock during WebP encoding or disk I/O. The review
        # path already crops from the original stored box and must not overwrite siblings.
        if review_match is not None:
            matched: list[dict[str, Any]] = []
            for i, emb in zip(indices, embeddings, strict=True):
                results[i]["embedding"] = emb
                matched.append(results[i])
            return matched

        for i, emb in zip(indices, embeddings, strict=True):
            face = results[i]
            face["embedding"] = emb
            x1, y1, x2, y2 = (float(v) for v in raw_dets[i][0])
            bw, bh = x2 - x1, y2 - y1
            pad = max(bw, bh) * 0.32
            cx0 = max(0, int(round(x1 - pad)))
            cy0 = max(0, int(round(y1 - pad * 1.15)))
            cx1 = min(w, int(round(x2 + pad)))
            cy1 = min(h, int(round(y2 + pad * 0.9)))
            crop_rel = f"cache/faces/{face['id']}.webp"
            crop_img = img_bgr[cy0:cy1, cx0:cx1]
            if crop_img.size > 0:
                crop_resized = cv2.resize(crop_img, (160, 160), interpolation=cv2.INTER_AREA)
                save_webp(crop_resized, library_dir / crop_rel, quality=85)
                face["crop_rel_path"] = crop_rel

        results.sort(key=lambda r: r["x"])
        return results
