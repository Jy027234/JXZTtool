"""Optional, offline PP-OCRv6 verification of disputed PP-OCRv3 lines."""

from functools import lru_cache
import hashlib
from importlib import metadata
from pathlib import Path
from threading import Lock


# RapidOCR 3.9.1 package manifest. Only the local ONNX bundle with embedded
# recognition dictionary is supported. Never invoke model/dictionary discovery.
_MODELS = {
    "Det": ("PP-OCRv6_det_small.onnx", "090f04abcd9d9a7498bc4ebf677e4cb9bdce1fe4197ddb7e529f1ef44e1ff94f"),
    "Rec": ("PP-OCRv6_rec_small.onnx", "6f327246b50388f3c176ae304bd95767ea6dc0c9ae92153ef8cbe210b3c14884"),
    "Cls": ("ch_ppocr_mobile_v2.0_cls_mobile.onnx", "e47acedf663230f8863ff1ab0e64dd2d82b838fceb5957146dab185a89d6215c"),
}


@lru_cache(maxsize=1)
def _local_bundle():
    try:
        package = metadata.distribution("rapidocr")
        if package.version != "3.9.1":
            return None
        folder = Path(package.locate_file("rapidocr/models"))
        paths = {}
        for stage, (name, expected) in _MODELS.items():
            path = folder / name
            with path.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                    return None
            paths[f"{stage}.model_path"] = str(path)
        return paths
    except (ImportError, OSError, ValueError):
        return None


def second_read_identity():
    return "rapidocr-3.9.1-v6-small" if _local_bundle() else "unavailable"


class _Reader:
    """RapidOCR mutates its per-call settings. Serialize calls, never cache crops."""

    def __init__(self, paths):
        self._paths = paths
        self._engine = None
        self._lock = Lock()

    def _get_engine(self):
        if self._engine is None:
            from rapidocr import RapidOCR

            self._engine = RapidOCR(params={
                **self._paths,
                "Global.log_level": "error",
                "EngineConfig.onnxruntime.intra_op_num_threads": 1,
                "EngineConfig.onnxruntime.inter_op_num_threads": 1,
            })
        return self._engine

    def recognize(self, images):
        try:
            from rapidocr.ch_ppocr_rec.typings import TextRecInput

            with self._lock:
                result = self._get_engine().text_rec(TextRecInput(img=images))
                if len(result.txts) == len(images):
                    return list(zip(result.txts, result.scores, strict=True))
        except Exception:
            pass  # Unavailable evidence is never agreement, even on a blank.
        return []

    def __call__(self, image):
        try:
            with self._lock:
                result = self._get_engine()(image)
                return list(zip(result.boxes, result.txts, result.scores, strict=True))
        except Exception:
            return []


@lru_cache(maxsize=1)
def _reader():
    paths = _local_bundle()
    return _Reader(paths) if paths else None


@lru_cache(maxsize=4)
def _known_primary(path):
    try:
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest() == (
                "897a3ededb38fee0dae2c1ccee38241f37df202c9509e3abca02e9217c5ee615"
            )
    except OSError:
        return False


def second_reader(engine):
    # Do not label a custom primary recognizer as an independent model.
    session = getattr(getattr(getattr(engine, "text_recognizer", None), "session", None), "session", None)
    path = getattr(session, "_model_path", None)
    if isinstance(path, (str, Path)) and _known_primary(Path(path)):
        return _reader()
    return None


def corroborate_cell(evidence, crop, secondary, threshold):
    """Add review evidence only. Neither reader may fill an unresolved cell."""
    if secondary is None or evidence.get("status") not in ("candidate", "insufficient_confidence", "conflict"):
        return
    from .pdf_cell_recovery import inspect_cell

    def recognize(images):
        readings = secondary.recognize(images)
        if len(readings) != len(images):
            raise ValueError("incomplete cell reading")
        return readings, 0

    try:
        other = inspect_cell(crop, recognize, max(.90, threshold))
    except Exception:
        evidence["cell_evidence"] = "unavailable"
        return
    if other.get("status") != "candidate":
        evidence["cell_evidence"] = "secondary_conflict" if other.get("status") == "conflict" else "unconfirmed"
        return
    evidence.update(secondary_candidate=other["candidate"], secondary_confidence=other["confidence"])
    if evidence.get("status") == "candidate":
        evidence["cell_evidence"] = "exact" if evidence["candidate"] == other["candidate"] else "conflict"
    else:
        evidence["cell_evidence"] = "secondary_only"
