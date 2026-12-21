"""Local detectors. Face + private parts: NudeNet (+ Haar for faces). Body: YOLOX-Nano (ONNX).

Any failure raises MediaError: we never upload unblurred media because a model is missing.
"""
import importlib
import importlib.util
import logging
import os
import site
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path

from media.errors import MediaError

log = logging.getLogger("detect")
YOLOX_URL = "https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_nano.onnx"
FACE_CLASSES = {"FACE_FEMALE", "FACE_MALE"}
PRIVATE_CLASSES = {"FEMALE_GENITALIA_EXPOSED", "FEMALE_GENITALIA_COVERED", "MALE_GENITALIA_EXPOSED",
                   "FEMALE_BREAST_EXPOSED", "BUTTOCKS_EXPOSED", "ANUS_EXPOSED"}
NUDE_MIN, PERSON_MIN, SIZE = 0.25, 0.30, 416

# import name -> pip name. Blur needs numpy + opencv + pillow; face/private also nudenet; body also onnxruntime.
PIP_NAMES = {"numpy": "numpy", "cv2": "opencv-python-headless", "PIL": "pillow",
             "nudenet": "nudenet", "onnxruntime": "onnxruntime"}
BASE_DEPS = ("numpy", "cv2", "PIL")
ALL_DEPS = tuple(PIP_NAMES)
_PIP_LOCK = threading.Lock()


def _refresh_paths() -> None:
    """pip may install into the user site, which is not on sys.path if it did not exist at startup."""
    user = site.getusersitepackages()
    if os.path.isdir(user) and user not in sys.path:
        site.addsitedir(user)
    importlib.invalidate_caches()


def ensure_media_deps(needed=ALL_DEPS) -> list:
    """Install missing media packages with pip. Blocking: call from a thread. Returns what is still missing."""
    with _PIP_LOCK:
        _refresh_paths()
        base = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--no-cache-dir", "--quiet"]
        for module in needed:  # one by one: one failing package must not block the others
            if importlib.util.find_spec(module) is not None:
                continue
            package = PIP_NAMES[module]
            log.warning("Installing missing media package: %s", package)
            for extra in ([], ["--user"], ["--user", "--break-system-packages"]):
                try:
                    res = subprocess.run(base + extra + [package], capture_output=True, text=True, timeout=1200)
                except Exception:
                    log.warning("pip could not run for %s", package, exc_info=True)
                    continue
                _refresh_paths()
                if res.returncode == 0 and importlib.util.find_spec(module) is not None:
                    break
                log.warning("pip install %s failed (code %s): %s", package, res.returncode, res.stderr[-600:])
        return [PIP_NAMES[m] for m in needed if importlib.util.find_spec(m) is None]


class Detectors:
    def __init__(self, models_dir: str = str(Path(__file__).resolve().parent.parent / "models")):
        self.dir = Path(models_dir)
        self._nude = self._person = self._haar = None
        self._lock = threading.Lock()

    def load(self, fx: dict) -> None:
        """Blocking (may download the body model once). Call from a thread."""
        with self._lock:
            try:
                need = list(BASE_DEPS)
                if fx["blur_face"] or fx["blur_private"]:
                    need.append("nudenet")
                if fx["blur_body"]:
                    need.append("onnxruntime")
                if any(fx[k] for k in ("blur_face", "blur_private", "blur_body")):
                    still = ensure_media_deps(tuple(need))  # installs what is missing (numpy, opencv ...)
                    if still:
                        raise ImportError("could not install: " + ", ".join(still)
                                          + ". Run: pip install " + " ".join(still))
                if (fx["blur_face"] or fx["blur_private"]) and self._nude is None:
                    from nudenet import NudeDetector
                    self._nude = NudeDetector()
                if fx["blur_face"] and self._haar is None:
                    import cv2
                    if hasattr(cv2, "CascadeClassifier"):
                        self._haar = cv2.CascadeClassifier(
                            cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
                if fx["blur_body"] and self._person is None:
                    import onnxruntime as ort
                    self._person = ort.InferenceSession(str(self._model()), providers=["CPUExecutionProvider"])
            except Exception as e:
                log.exception("detector load failed")
                raise MediaError(f"Blur detector unavailable: {e}") from e

    def _model(self) -> Path:
        path = self.dir / "yolox_nano.onnx"
        if not path.exists():
            self.dir.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".part")
            with urllib.request.urlopen(YOLOX_URL, timeout=60) as r:
                tmp.write_bytes(r.read())
            os.replace(tmp, path)
        return path

    def boxes(self, img, fx: dict) -> list:
        """[(x, y, w, h)] to blur in a BGR image."""
        with self._lock:
            out = []
            if fx["blur_face"] or fx["blur_private"]:
                wanted = (FACE_CLASSES if fx["blur_face"] else set()) | (
                    PRIVATE_CLASSES if fx["blur_private"] else set())
                out += [tuple(d["box"]) for d in self._nude.detect(img)
                        if d["class"] in wanted and d["score"] >= NUDE_MIN]
            if fx["blur_face"] and self._haar is not None:
                import cv2
                gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
                out += [tuple(int(v) for v in b) for b in self._haar.detectMultiScale(gray, 1.1, 5, minSize=(30, 30))]
            if fx["blur_body"]:
                out += self._people(img)
            return out

    def _people(self, img) -> list:
        import cv2
        import numpy as np
        h, w = img.shape[:2]
        ratio = min(SIZE / h, SIZE / w)
        canvas = np.full((SIZE, SIZE, 3), 114, np.uint8)
        small = cv2.resize(img, (max(1, int(w * ratio)), max(1, int(h * ratio))))
        canvas[:small.shape[0], :small.shape[1]] = small
        blob = canvas.transpose(2, 0, 1)[None].astype(np.float32)
        out = self._person.run(None, {self._person.get_inputs()[0].name: blob})[0][0]
        grids, strides = [], []
        for s in (8, 16, 32):
            n = SIZE // s
            x, y = np.meshgrid(np.arange(n), np.arange(n))
            grids.append(np.stack((x, y), 2).reshape(-1, 2))
            strides.append(np.full((n * n, 1), s))
        grid, stride = np.concatenate(grids), np.concatenate(strides)
        centre = (out[:, :2] + grid) * stride / ratio
        size = np.exp(out[:, 2:4]) * stride / ratio
        keep = out[:, 4] * out[:, 5] >= PERSON_MIN   # objectness * "person"
        # no NMS needed: overlapping boxes just blur the same area
        return [(int(cx - bw / 2), int(cy - bh / 2), int(bw), int(bh))
                for (cx, cy), (bw, bh) in zip(centre[keep], size[keep])]
