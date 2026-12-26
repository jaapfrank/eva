"""Pure-CPU ONNX SCRFD (`det_10g.onnx`) + ArcFace (`w600k_r50.onnx`) face detector & embedder (#191)."""

from __future__ import annotations

import hashlib
import io
import math
import os
from pathlib import Path
import threading
import time
import weakref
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
_RECOGNIZER_IDLE_SECONDS = 5.0
_ENGINE_LOCK = threading.Lock()
_SHARED_ENGINE: LocalArcFaceEngine | None = None
_SHARED_ENGINE_KEY: str = ""
_RELEASE_TIMER: threading.Timer | None = None


def _idle_release_seconds() -> float:
    """Seconds without a face request before the ~450 MB ONNX engine is released (default 120)."""
    try:
        return max(1.0, float(os.environ.get("EVA_FACE_ENGINE_IDLE_S", "120")))
    except ValueError:
        return 120.0


def _trim_native_heap() -> None:
    try:
        import ctypes

        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:
        pass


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


def _bbox_iou(box_a: Any, box_b: Any) -> float:
    xx1 = max(float(box_a[0]), float(box_b[0]))
    yy1 = max(float(box_a[1]), float(box_b[1]))
    xx2 = min(float(box_a[2]), float(box_b[2]))
    yy2 = min(float(box_a[3]), float(box_b[3]))
    inter = max(0.0, xx2 - xx1) * max(0.0, yy2 - yy1)
    area_a = max(0.0, float(box_a[2]) - float(box_a[0])) * max(0.0, float(box_a[3]) - float(box_a[1]))
    area_b = max(0.0, float(box_b[2]) - float(box_b[0])) * max(0.0, float(box_b[3]) - float(box_b[1]))
    return inter / max(1e-6, area_a + area_b - inter)


class RecognitionUnavailable(RuntimeError):
    """The pinned recognizer could not be loaded."""


class LocalArcFaceEngine:
    """Pure `onnxruntime` + `numpy` + `Pillow` CPU SCRFD + ArcFace extractor."""

    busy: int = 0
    last_used: float = 0.0
    _rec_timer: threading.Timer | None = None

    def __init__(self, models: dict[str, Path]) -> None:
        import onnxruntime as ort  # type: ignore[import-not-found]

        if "CPUExecutionProvider" not in ort.get_available_providers():
            raise RuntimeError("CPUExecutionProvider unavailable")
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 2
        opts.inter_op_num_threads = 1
        # Event-driven camera reflex: no retained CPU arena / memory pattern (keeps idle RSS low).
        opts.enable_cpu_mem_arena = False
        opts.enable_mem_pattern = False
        self._det = ort.InferenceSession(
            str(models["det_10g.onnx"]), sess_options=opts, providers=["CPUExecutionProvider"]
        )
        # Counting and frames without usable landmarks need only the detector.
        self._rec_path = models["w600k_r50.onnx"]
        self._options = opts
        self._rec: Any = None
        self._det_in = self._det.get_inputs()[0].name
        self._det_outs = [o.name for o in self._det.get_outputs()]
        self._rec_in = ""
        self._infer_lock = threading.Lock()
        self.busy = 0
        self.last_used = time.monotonic()

    def _schedule_recognizer_release(self, delay: float) -> None:
        timer = threading.Timer(delay, _release_recognizer, args=(weakref.ref(self),))
        timer.daemon = True
        timer.start()
        self._rec_timer = timer

    def _recognize(self, blob: Any) -> Any:
        with self._infer_lock:
            if self._rec is None:
                import onnxruntime as ort
                try:
                    def identity():
                        info = self._rec_path.stat()
                        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

                    before = identity()
                    if _sha256_file(self._rec_path) != PINNED_MODEL_HASHES["w600k_r50.onnx"]:
                        raise ValueError()
                    session = ort.InferenceSession(
                        str(self._rec_path), sess_options=self._options, providers=["CPUExecutionProvider"]
                    )
                    if before != identity():
                        raise ValueError()
                    self._rec_in = session.get_inputs()[0].name
                except Exception:
                    raise RecognitionUnavailable("Lokale gezichtsherkenning is niet beschikbaar.") from None
                self._rec = session
            try:
                return self._rec.run(None, {self._rec_in: blob})[0]
            finally:
                self._rec_used = time.monotonic()
                if self._rec_timer is None:
                    self._schedule_recognizer_release(_RECOGNIZER_IDLE_SECONDS)

    def _detect_on_pil(
        self,
        pil_rgb: Any,
        *,
        det_thresh: float,
        max_faces: int,
        np: Any,
        image_cls: Any,
    ) -> list[tuple[float, Any, Any]]:
        orig_w, orig_h = pil_rgb.size
        im_ratio = float(orig_h) / float(orig_w)
        new_h, new_w = (
            (640, max(1, int(round(640 / im_ratio))))
            if im_ratio > 1.0
            else (max(1, int(round(640 * im_ratio))), 640)
        )
        det_scale = float(new_h) / float(orig_h)
        canvas = image_cls.new("RGB", (640, 640), (0, 0, 0))
        canvas.paste(pil_rgb.resize((new_w, new_h), image_cls.Resampling.BILINEAR), (0, 0))
        det_arr = np.asarray(canvas, dtype=np.float32)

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

        keep_indices.sort(key=lambda i_idx: float(all_sc[i_idx]) * math.sqrt(max(1.0, float(areas_raw[i_idx]))), reverse=True)
        return [(float(all_sc[i_idx]), all_bx[i_idx], all_kp[i_idx]) for i_idx in keep_indices[:max_faces]]

    def extract_faces(
        self, image_bytes: bytes, *, det_thresh: float = 0.50, max_faces: int = 8
    ) -> list[dict[str, Any]]:
        with _ENGINE_LOCK:
            self.busy += 1
        try:
            return self._extract_faces_impl(image_bytes, det_thresh=det_thresh, max_faces=max_faces)
        finally:
            with _ENGINE_LOCK:
                self.busy -= 1
                self.last_used = time.monotonic()
                idle = self.busy == 0
            if idle:
                _trim_native_heap()

    @staticmethod
    def _decode(image_bytes: bytes, *, still_format: str | None = None):
        if not image_bytes or len(image_bytes) > MAX_IMAGE_BYTES:
            raise ValueError("Afbeelding ontbreekt of is groter dan 6 MB")
        import numpy as _np  # type: ignore[import-not-found]
        from PIL import Image, ImageOps  # type: ignore[import-not-found]

        np: Any = _np

        try:
            opened_ctx = Image.open(io.BytesIO(image_bytes), formats=[still_format] if still_format else None)
        except Exception as exc:
            raise ValueError("Ongeldig of onleesbaar afbeeldingsbestand") from exc
        with opened_ctx as opened:
            if still_format and getattr(opened, "is_animated", False):
                raise ValueError("A single frame is required")
            if opened.width * opened.height > MAX_PIXELS:
                raise ValueError("Afbeeldingsresolutie overschrijdt limiet")
            try:
                pil_rgb = ImageOps.exif_transpose(opened).convert("RGB")
            except Exception as exc:
                raise ValueError("Afbeelding kon niet worden gedecodeerd") from exc
            return pil_rgb, np, Image

    def _extract_faces_impl(
        self, image_bytes: bytes, *, det_thresh: float = 0.50, max_faces: int = 8
    ) -> list[dict[str, Any]]:
        pil_rgb, np, Image = self._decode(image_bytes)
        orig_w, orig_h = pil_rgb.size
        full_arr = np.asarray(pil_rgb)  # uint8: a 4K float32 copy would cost ~100 MB

        highres = max(orig_w, orig_h) >= 1600
        detections = self._detect_on_pil(pil_rgb, det_thresh=det_thresh, max_faces=max_faces, np=np, image_cls=Image)
        if not detections and highres:
            # 2x2 overlapping tile scan catches distant faces on 4K frames that shrink below SCRFD's floor at 640px.
            tw, th = max(640, int(round(orig_w * 0.58))), max(640, int(round(orig_h * 0.58)))
            xs = (0, max(0, orig_w - tw)) if orig_w > tw else (0,)
            ys = (0, max(0, orig_h - th)) if orig_h > th else (0,)
            tiled_raw: list[tuple[float, Any, Any]] = []
            for ty in ys:
                for tx in xs:
                    crop = pil_rgb.crop((tx, ty, min(orig_w, tx + tw), min(orig_h, ty + th)))
                    for sc_t, bx_t, kp_t in self._detect_on_pil(
                        crop, det_thresh=det_thresh, max_faces=max_faces, np=np, image_cls=Image
                    ):
                        tiled_raw.append(
                            (
                                sc_t,
                                bx_t + np.array([tx, ty, tx, ty], dtype=np.float32),
                                kp_t + np.array([[tx, ty]], dtype=np.float32),
                            )
                        )
            tiled_raw.sort(
                key=lambda item: item[0]
                * math.sqrt(max(1.0, max(0.0, float(item[1][2] - item[1][0])) * max(0.0, float(item[1][3] - item[1][1])))),
                reverse=True,
            )
            for cand in tiled_raw:
                if all(_bbox_iou(cand[1], prev[1]) <= 0.40 for prev in detections):
                    detections.append(cand)
                    if len(detections) >= max_faces:
                        break

        if not detections:
            return []

        dst_pts = np.asarray(_ARCFACE_DST_5PTS, dtype=np.float64)
        out_faces: list[dict[str, Any]] = []
        for det_score, bx, kp in detections[:max_faces]:
            if highres:
                # Native-resolution >=640px crop refinement eliminates 4K->640px landmark quantization without upscaling.
                bw, bh = float(bx[2] - bx[0]), float(bx[3] - bx[1])
                cx, cy = float(bx[0] + bx[2]) * 0.5, float(bx[1] + bx[3]) * 0.5
                side = int(round(min(float(max(orig_w, orig_h)), max(640.0, max(bw, bh) * 5.0))))
                rx1 = max(0, min(orig_w - side, int(round(cx - side * 0.5))))
                ry1 = max(0, min(orig_h - side, int(round(cy - side * 0.5))))
                rx2 = min(orig_w, rx1 + side)
                ry2 = min(orig_h, ry1 + side)
                if (rx2 - rx1 < orig_w or ry2 - ry1 < orig_h) and rx2 - rx1 >= 320 and ry2 - ry1 >= 320:
                    sub_dets = self._detect_on_pil(
                        pil_rgb.crop((rx1, ry1, rx2, ry2)),
                        det_thresh=max(0.35, det_thresh - 0.10),
                        max_faces=4,
                        np=np,
                        image_cls=Image,
                    )
                    overlapping = []
                    for ssc, sbx, skp in sub_dets:
                        gbx = sbx + np.array([rx1, ry1, rx1, ry1], dtype=np.float32)
                        if _bbox_iou(gbx, bx) >= 0.30:
                            overlapping.append((ssc, gbx, skp + np.array([[rx1, ry1]], dtype=np.float32)))
                    if overlapping:
                        overlapping.sort(key=lambda item: item[0], reverse=True)
                        det_score, bx, kp = overlapping[0]

            x1 = max(0, min(orig_w, int(round(float(bx[0])))))
            y1 = max(0, min(orig_h, int(round(float(bx[1])))))
            x2 = max(0, min(orig_w, int(round(float(bx[2])))))
            y2 = max(0, min(orig_h, int(round(float(bx[3])))))
            if x2 - x1 < 16 or y2 - y1 < 16:
                continue
            src_pts = kp.astype(np.float64)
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
            rec_out: Any = self._recognize(rec_blob)
            emb_raw = rec_out.reshape(-1)
            norm = float(np.linalg.norm(emb_raw))
            if not math.isfinite(norm) or norm <= 1e-6 or emb_raw.shape[0] != 512:
                continue
            crop_gray = full_arr[y1:y2, x1:x2].astype(np.float32).mean(axis=2)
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
                    "det_score": round(float(det_score), 4),
                    "sharpness": round(sharpness, 4),
                    "frontal_pose": round(max(0.15, min(1.0, 1.0 - asym * 1.15)), 4),
                    "embedding": [float(v / norm) for v in emb_raw],
                }
            )
        return out_faces


def _release_recognizer(reference: weakref.ReferenceType[LocalArcFaceEngine]) -> None:
    engine = reference()
    if engine is None:
        return
    with engine._infer_lock:
        engine._rec_timer = None
        remaining = _RECOGNIZER_IDLE_SECONDS - (time.monotonic() - engine._rec_used)
        if remaining > 0:
            engine._schedule_recognizer_release(remaining)
            return
        engine._rec = None
        engine._rec_in = ""
    _trim_native_heap()


def _release_if_idle() -> None:
    """Drop the shared engine after the idle window so Core RSS returns to its resting size."""
    global _SHARED_ENGINE, _SHARED_ENGINE_KEY, _RELEASE_TIMER
    released = False
    with _ENGINE_LOCK:
        eng = _SHARED_ENGINE
        _RELEASE_TIMER = None
        if eng is None:
            return
        left = _idle_release_seconds() - (time.monotonic() - eng.last_used)
        if eng.busy > 0 or left > 0:
            _RELEASE_TIMER = threading.Timer(
                max(1.0, left) if eng.busy == 0 else min(5.0, _idle_release_seconds()), _release_if_idle
            )
            _RELEASE_TIMER.daemon = True
            _RELEASE_TIMER.start()
            return
        _SHARED_ENGINE, _SHARED_ENGINE_KEY = None, ""
        released = True
    if released:
        del eng
        import gc

        gc.collect()
        _trim_native_heap()


def get_shared_arcface_engine(model_root: Path | str | None = None) -> LocalArcFaceEngine | None:
    global _SHARED_ENGINE, _SHARED_ENGINE_KEY, _RELEASE_TIMER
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
        if _SHARED_ENGINE is not None:
            _SHARED_ENGINE.last_used = time.monotonic()
            if _RELEASE_TIMER is None:
                _RELEASE_TIMER = threading.Timer(_idle_release_seconds(), _release_if_idle)
                _RELEASE_TIMER.daemon = True
                _RELEASE_TIMER.start()
        return _SHARED_ENGINE


def count_visible_faces(image_bytes: bytes, media_type: str) -> int | None:
    """Count up to eight local detections. No recognition, vectors or profiles."""
    formats = {"image/jpeg": "JPEG", "image/png": "PNG", "image/webp": "WEBP"}
    if media_type not in formats:
        raise ValueError("Unsupported still image")
    frame, np, image_cls = LocalArcFaceEngine._decode(image_bytes, still_format=formats[media_type])
    engine = get_shared_arcface_engine()
    if engine is None:
        return None
    with _ENGINE_LOCK:
        engine.busy += 1
    try:
        candidates = engine._detect_on_pil(frame, det_thresh=0.60, max_faces=8, np=np, image_cls=image_cls)
        return sum(1 for score, box, _ in candidates if math.isfinite(score) and 0.60 <= score <= 1
                   and all(math.isfinite(float(v)) for v in box)
                   and 0 <= box[0] < box[2] <= frame.width and 0 <= box[1] < box[3] <= frame.height)
    finally:
        with _ENGINE_LOCK:
            engine.busy -= 1
            engine.last_used = time.monotonic()
            idle = engine.busy == 0
        if idle:
            _trim_native_heap()


__all__ = [
    "LocalArcFaceEngine",
    "count_visible_faces",
    "PINNED_MODEL_HASHES",
    "get_shared_arcface_engine",
    "resolve_pinned_buffalo_models",
]
