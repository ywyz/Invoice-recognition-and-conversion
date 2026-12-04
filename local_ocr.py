"""Local RapidOCR engine: verified DirectML on Windows, CPU fallback."""

from __future__ import annotations

import platform
import threading

DML = "DmlExecutionProvider"

_LOCK = threading.RLock()
_engine = None
_backend = "CPU"
_dml_rejected = False


def _dml_available():
    try:
        if platform.system() != "Windows":
            return False
        import onnxruntime
        return DML in onnxruntime.get_available_providers()
    except Exception:
        return False


def _build(use_dml):
    from rapidocr_onnxruntime import RapidOCR

    options = dict(intra_op_num_threads=3, inter_op_num_threads=1, det_limit_side_len=1700)
    if use_dml:
        options.update(det_use_dml=True, cls_use_dml=True, rec_use_dml=True)
    return RapidOCR(**options)


def _sessions(engine):
    return (
        engine.text_det.infer.session,
        engine.text_cls.infer.session,
        engine.text_rec.session.session,
    )


def _verified(engine):
    try:
        for session in _sessions(engine):
            if session.get_providers()[:1] != [DML]:
                return False
            session.disable_fallback()
    except Exception:
        return False
    return True


def _ensure():
    global _engine, _backend, _dml_rejected

    with _LOCK:
        if _engine is not None:
            return _engine
        if not _dml_rejected and _dml_available():
            candidate = None
            try:
                candidate = _build(True)
            except Exception:
                pass
            if candidate is not None and _verified(candidate):
                _engine, _backend = candidate, "DirectML"
                return _engine
            _dml_rejected = True
        _engine = _build(False)
        _backend = "CPU"
        return _engine


def _forget_directml():
    global _engine, _backend, _dml_rejected

    with _LOCK:
        _dml_rejected = True
        _engine = None
        _backend = "CPU"


def backend():
    _ensure()
    with _LOCK:
        return _backend


def backend_label():
    with _LOCK:
        if _engine is None:
            return "尚未检测"
        return "DirectML 加速" if _backend == "DirectML" else "CPU"


def ocr(image, **kwargs):
    with _LOCK:
        engine = _ensure()
        if _backend != "DirectML":
            return engine(image, **kwargs)
        try:
            return engine(image, **kwargs)
        except Exception:
            _forget_directml()
            return _ensure()(image, **kwargs)
