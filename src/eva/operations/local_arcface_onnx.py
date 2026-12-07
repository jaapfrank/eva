"""Pure-CPU ONNX SCRFD (`det_10g.onnx`) + ArcFace (`w600k_r50.onnx`) face detector & embedder (#191)."""

from __future__ import annotations

import hashlib
import io
import math
import os
from pathlib import Path
import threading
from typing import Any

from eva.data_paths import runtime_data_dir

PINNED_MODEL_HASHES: dict[str, str] = {
    "det_10g.onnx": "5838f7fe053675b1c7a08b633df49e7af5495cee0493c7dcf6697200b85b5b91",
    "w600k_r50.onnx": "4c06341c33c2ca1f86781dab0e829f88ad5b64be9fba56e56bc9ebdefc619e43",
}

_ARCFACE_DST_5PTS = (
    (38.2946, 51.6963),
    (73.5318, 51.5014),
    (56.0252, 71.7366),
    (41.5493, 92.3655),
    (70.7299, 92.2041),
)
MAX_IMAGE_BYTES = 6 * 1024 * 1024
MAX_PIXELS = 20_000_000
_VERIFIED_HASH_CACHE: dict[tuple[str, int, int], str] = {}
_ENGINE_LOCK = threading.Lock()
_SHARED_ENGINE: LocalArcFaceEngine | None = None
_SHARED_ENGINE_KEY: str = ""


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1_048_576), b""):
            h.update(chunk)
    return h.hexdigest()


def resolve_pinned_buffalo_models(model_root: Path | str | None = None) -> dict[str, Path] | None:
    """Locate and SHA-256 verify `det_10g.onnx` and `w600k_r50.onnx` (cached by mtime/size)."""
    candidates: list[Path] = []
    if model_root is not None:
        r = Path(model_root)
        candidates.extend([r / "models" / "buffalo_l", r / "buffalo_l", r])
    env_root = os.environ.get("EVA_FACE_MODEL_ROOT", "").strip()
    if env_root:
        er = Path(env_root)
        candidates.extend([er / "models" / "buffalo_l", er / "buffalo_l", er])
    try:
        rt = runtime_data_dir()
        candidates.extend([rt / "models" / "buffalo_l", rt / "wakeword" / "buffalo_l"])
    except Exception:
        pass

    for folder in candidates:
        if not folder.is_dir():
            continue
        det_p, rec_p = folder / "det_10g.onnx", folder / "w600k_r50.onnx"
        if not (det_p.is_file() and rec_p.is_file()):
            continue
        dk = (str(det_p), det_p.stat().st_mtime_ns, det_p.stat().st_size)
        rk = (str(rec_p), rec_p.stat().st_mtime_ns, rec_p.stat().st_size)
        if (
            _VERIFIED_HASH_CACHE.get(dk) == PINNED_MODEL_HASHES["det_10g.onnx"]
            and _VERIFIED_HASH_CACHE.get(rk) == PINNED_MODEL_HASHES["w600k_r50.onnx"]
        ):
            return {"det_10g.onnx": det_p, "w600k_r50.onnx": rec_p}
        d_sha, r_sha = _sha256_file(det_p), _sha256_file(rec_p)
        if d_sha == PINNED_MODEL_HASHES["det_10g.onnx"] and r_sha == PINNED_MODEL_HASHES["w600k_r50.onnx"]:
            _VERIFIED_HASH_CACHE[dk] = d_sha
            _VERIFIED_HASH_CACHE[rk] = r_sha
            return {"det_10g.onnx": det_p, "w600k_r50.onnx": rec_p}
    return None


def _umeyama_similarity_2d(src: Any, dst: Any, np: Any) -> Any:
    src_mean, dst_mean = src.mean(axis=0), dst.mean(axis=0)
    src_demean, dst_demean = src - src_mean, dst - dst_mean
    u, s, vt = np.linalg.svd((dst_demean.T @ src_demean) / 5.0)
    d = np.ones(2, dtype=np.float64)
    if np.linalg.det(u) * np.linalg.det(vt) < 0:
        d[1] = -1.0
    t = np.eye(3, dtype=np.float64)
    r = u @ np.diag(d) @ vt
    scale = float(np.sum(s * d) / max(float(np.sum(src_demean ** 2) / 5.0), 1e-8))
    t[:2, :2] = scale * r
    t[:2, 2] = dst_mean - scale * (r @ src_mean)
    return t


class LocalArcFaceEngine:
    """Pure `onnxruntime` + `numpy` + `Pillow` CPU SCRFD + ArcFace extractor."""

    def __init__(self, models: dict[str, Path]) -> None:
        import onnxruntime as ort  # type: ignore[import-not-found]

        if "CPUExecutionProvider" not in ort.get_available_providers():
            raise RuntimeError("CPUExecutionProvider unavailable")
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 2
        opts.inter_op_num_threads = 1
        self._det = ort.InferenceSession(
            str(models["det_10g.onnx"]), sess_options=opts, providers=["CPUExecutionProvider"]
        )
        self._rec = ort.InferenceSession(
            str(models["w600k_r50.onnx"]), sess_options=opts, providers=["CPUExecutionProvider"]
        )
        self._det_in = self._det.get_inputs()[0].name
        self._det_outs = [o.name for o in self._det.get_outputs()]
        self._rec_in = self._rec.get_inputs()[0].name
        self._infer_lock = threading.Lock()

    def extract_faces(
        self, image_bytes: bytes, *, det_thresh: float = 0.50, max_faces: int = 8
    ) -> list[dict[str, Any]]:
        if not image_bytes or len(image_bytes) > MAX_IMAGE_BYTES:
            raise ValueError("Afbeelding ontbreekt of is groter dan 6 MB")
        import numpy as _np  # type: ignore[import-not-found]
        from PIL import Image, ImageOps  # type: ignore[import-not-found]

        np: Any = _np

        try:
            opened_ctx = Image.open(io.BytesIO(image_bytes))
        except Exception as exc:
            raise ValueError("Ongeldig of onleesbaar afbeeldingsbestand") from exc
        with opened_ctx as opened:
            if opened.width * opened.height > MAX_PIXELS:
                raise ValueError("Afbeeldingsresolutie overschrijdt limiet")
            try:
                pil_rgb = ImageOps.exif_transpose(opened).convert("RGB")
            except Exception as exc:
                raise ValueError("Afbeelding kon niet worden gedecodeerd") from exc
            orig_w, orig_h = pil_rgb.size
            im_ratio = float(orig_h) / float(orig_w)
            new_h, new_w = (640, max(1, int(round(640 / im_ratio)))) if im_ratio > 1.0 else (max(1, int(round(640 * im_ratio))), 640)
            det_scale = float(new_h) / float(orig_h)
            canvas = Image.new("RGB", (640, 640), (0, 0, 0))
            canvas.paste(pil_rgb.resize((new_w, new_h), Image.Resampling.BILINEAR), (0, 0))
            det_arr = np.asarray(canvas, dtype=np.float32)
            full_arr = np.asarray(pil_rgb, dtype=np.float32)

        det_blob = ((det_arr - 127.5) / 128.0).transpose(2, 0, 1)[None, ...]
        with self._infer_lock:
            net_outs: list[Any] = list(self._det.run(self._det_outs, {self._det_in: det_blob}))

        scores_all, bboxes_all, kps_all = [], [], []
        for idx, stride in enumerate((8, 16, 32)):
            scores = net_outs[idx].reshape(-1)
            keep_mask = scores >= det_thresh
            if not np.any(keep_mask):
                continue
            fh, fw = 640 // stride, 640 // stride
            centers = np.repeat(
                np.stack(np.mgrid[:fh, :fw][::-1], axis=-1).astype(np.float32).reshape(-1, 2) * stride,
                2,
                axis=0,
            )[keep_mask]
            sc = scores[keep_mask]
            bp = (net_outs[idx + 3].reshape(-1, 4) * stride)[keep_mask]
            kp = (net_outs[idx + 6].reshape(-1, 10) * stride)[keep_mask]
            boxes = np.stack(
                [centers[:, 0] - bp[:, 0], centers[:, 1] - bp[:, 1], centers[:, 0] + bp[:, 2], centers[:, 1] + bp[:, 3]],
                axis=-1,
            ) / det_scale
            pts = np.empty((len(sc), 5, 2), dtype=np.float32)
            for j in range(5):
                pts[:, j, 0] = (centers[:, 0] + kp[:, 2 * j]) / det_scale
                pts[:, j, 1] = (centers[:, 1] + kp[:, 2 * j + 1]) / det_scale
            scores_all.append(sc)
            bboxes_all.append(boxes)
            kps_all.append(pts)

        if not scores_all:
            return []
        all_sc = np.concatenate(scores_all, axis=0)
        all_bx = np.concatenate(bboxes_all, axis=0)
        all_kp = np.concatenate(kps_all, axis=0)

        order = all_sc.argsort()[::-1]
        keep_indices: list[int] = []
        areas_raw = np.maximum(0.0, all_bx[:, 2] - all_bx[:, 0]) * np.maximum(0.0, all_bx[:, 3] - all_bx[:, 1])
        while order.size > 0 and len(keep_indices) < max_faces * 2:
            i = int(order[0])
            keep_indices.append(i)
            if order.size == 1:
                break
            rest = order[1:]
            xx1, yy1 = np.maximum(all_bx[i, 0], all_bx[rest, 0]), np.maximum(all_bx[i, 1], all_bx[rest, 1])
            xx2, yy2 = np.minimum(all_bx[i, 2], all_bx[rest, 2]), np.minimum(all_bx[i, 3], all_bx[rest, 3])
            inter = np.maximum(0.0, xx2 - xx1) * np.maximum(0.0, yy2 - yy1)
            order = rest[inter / np.maximum(1e-6, areas_raw[i] + areas_raw[rest] - inter) <= 0.40]

        keep_indices.sort(key=lambda idx: float(all_sc[idx]) * math.sqrt(max(1.0, float(areas_raw[idx]))), reverse=True)
        dst_pts = np.asarray(_ARCFACE_DST_5PTS, dtype=np.float64)
        out_faces: list[dict[str, Any]] = []
        for idx in keep_indices[:max_faces]:
            x1 = max(0, min(orig_w, int(round(float(all_bx[idx, 0])))))
            y1 = max(0, min(orig_h, int(round(float(all_bx[idx, 1])))))
            x2 = max(0, min(orig_w, int(round(float(all_bx[idx, 2])))))
            y2 = max(0, min(orig_h, int(round(float(all_bx[idx, 3])))))
            if x2 - x1 < 16 or y2 - y1 < 16:
                continue
            src_pts = all_kp[idx].astype(np.float64)
            try:
                m_inv = np.linalg.inv(_umeyama_similarity_2d(src_pts, dst_pts, np))
            except Exception:
                continue
            aligned_pil = pil_rgb.transform(
                (112, 112),
                Image.Transform.AFFINE,
                tuple(float(v) for v in m_inv[:2].reshape(-1)),
                resample=Image.Resampling.BILINEAR,
            )
            rec_blob = ((np.asarray(aligned_pil, dtype=np.float32) - 127.5) / 127.5).transpose(2, 0, 1)[None, ...]
            with self._infer_lock:
                rec_out: Any = self._rec.run(None, {self._rec_in: rec_blob})[0]
            emb_raw = rec_out.reshape(-1)
            norm = float(np.linalg.norm(emb_raw))
            if not math.isfinite(norm) or norm <= 1e-6 or emb_raw.shape[0] != 512:
                continue
            crop_gray = full_arr[y1:y2, x1:x2].mean(axis=2)
            sharpness = (
                max(0.15, min(1.0, float((np.abs(crop_gray[:, 1:] - crop_gray[:, :-1]).mean() + np.abs(crop_gray[1:, :] - crop_gray[:-1, :]).mean()) / 22.0)))
                if crop_gray.shape[0] >= 4 and crop_gray.shape[1] >= 4
                else 0.5
            )
            eye_dist = max(1.0, float(np.linalg.norm(src_pts[1] - src_pts[0])))
            asym = abs(abs(float(src_pts[2, 0] - src_pts[0, 0])) - abs(float(src_pts[1, 0] - src_pts[2, 0]))) / eye_dist
            out_faces.append(
                {
                    "bbox": [x1, y1, x2, y2],
                    "oppervlak": (x2 - x1) * (y2 - y1),
                    "det_score": round(float(all_sc[idx]), 4),
                    "sharpness": round(sharpness, 4),
                    "frontal_pose": round(max(0.15, min(1.0, 1.0 - asym * 1.15)), 4),
                    "embedding": [float(v / norm) for v in emb_raw],
                }
            )
        return out_faces


def get_shared_arcface_engine(model_root: Path | str | None = None) -> LocalArcFaceEngine | None:
    global _SHARED_ENGINE, _SHARED_ENGINE_KEY
    models = resolve_pinned_buffalo_models(model_root)
    if models is None:
        return None
    key = f"{models['det_10g.onnx']}:{models['w600k_r50.onnx']}"
    with _ENGINE_LOCK:
        if _SHARED_ENGINE is None or _SHARED_ENGINE_KEY != key:
            try:
                _SHARED_ENGINE = LocalArcFaceEngine(models)
                _SHARED_ENGINE_KEY = key
            except Exception:
                _SHARED_ENGINE = None
                _SHARED_ENGINE_KEY = ""
        return _SHARED_ENGINE


__all__ = [
    "LocalArcFaceEngine",
    "PINNED_MODEL_HASHES",
    "get_shared_arcface_engine",
    "resolve_pinned_buffalo_models",
]
