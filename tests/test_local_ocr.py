import queue
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

import local_ocr
from receipt import Receipt
from review import Review


class FakeSession:
    def __init__(self, providers, fail_disable=False):
        self.providers = list(providers)
        self.fail_disable = fail_disable
        self.fallback_disabled = False

    def get_providers(self):
        return list(self.providers)

    def disable_fallback(self):
        if self.fail_disable:
            raise RuntimeError("fallback cannot be disabled")
        self.fallback_disabled = True


class FakeEngine:
    def __init__(self, providers=("DmlExecutionProvider", "CPUExecutionProvider"), fail=False, fail_disable=False):
        self.sessions = [FakeSession(providers, fail_disable) for _ in range(3)]
        self.text_det = types.SimpleNamespace(infer=types.SimpleNamespace(session=self.sessions[0]))
        self.text_cls = types.SimpleNamespace(infer=types.SimpleNamespace(session=self.sessions[1]))
        self.text_rec = types.SimpleNamespace(session=types.SimpleNamespace(session=self.sessions[2]))
        self.fail, self.calls = fail, 0

    def __call__(self, image, **kwargs):
        self.calls += 1
        if self.fail:
            raise RuntimeError("DirectML inference failed")
        return [[[[0, 0], [1, 0], [1, 1], [0, 1]], "文本", 0.9]], None


class LocalOCRTests(unittest.TestCase):
    def setUp(self):
        for name, value in (("_engine", None), ("_backend", "CPU"), ("_dml_rejected", False)):
            patcher = patch.object(local_ocr, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_verified_directml_sessions_disable_fallback_and_are_cached(self):
        engine = FakeEngine()
        built = []
        def build(use_dml):
            built.append(use_dml)
            return engine
        with patch.object(local_ocr, "_dml_available", return_value=True), \
             patch.object(local_ocr, "_build", side_effect=build):
            self.assertEqual(local_ocr.backend(), "DirectML")
            self.assertEqual(local_ocr.backend(), "DirectML")
            self.assertEqual(local_ocr.backend_label(), "DirectML 加速")
        self.assertEqual([session.fallback_disabled for session in engine.sessions], [True, True, True])
        self.assertEqual(built, [True])

    def test_disable_fallback_failure_rejects_directml(self):
        built = []
        def build(use_dml):
            built.append(use_dml)
            return FakeEngine(fail_disable=use_dml)
        with patch.object(local_ocr, "_dml_available", return_value=True), \
             patch.object(local_ocr, "_build", side_effect=build):
            self.assertEqual(local_ocr.backend(), "CPU")
            self.assertEqual(local_ocr.backend(), "CPU")
        self.assertEqual(built, [True, False])

    def test_backend_label_does_not_initialize_the_engine(self):
        with patch.object(local_ocr, "_ensure", side_effect=AssertionError("engine initialized")):
            self.assertEqual(local_ocr.backend_label(), "尚未检测")
        with patch.object(local_ocr, "_engine", object()), \
             patch.object(local_ocr, "_backend", "DirectML"), \
             patch.object(local_ocr, "_ensure", side_effect=AssertionError("engine initialized")):
            self.assertEqual(local_ocr.backend_label(), "DirectML 加速")

    def test_unverified_sessions_fall_back_and_directml_is_not_retried(self):
        built = []
        def build(use_dml):
            built.append(use_dml)
            return FakeEngine(("CPUExecutionProvider",))
        with patch.object(local_ocr, "_dml_available", return_value=True), \
             patch.object(local_ocr, "_build", side_effect=build):
            self.assertEqual(local_ocr.backend(), "CPU")
            self.assertEqual(local_ocr.backend(), "CPU")
        self.assertEqual(built, [True, False])

    def test_init_failure_falls_back_to_cpu(self):
        def build(use_dml):
            if use_dml:
                raise RuntimeError("no DirectML device")
            return FakeEngine(("CPUExecutionProvider",))
        with patch.object(local_ocr, "_dml_available", return_value=True), \
             patch.object(local_ocr, "_build", side_effect=build):
            self.assertEqual(local_ocr.backend(), "CPU")

    def test_inference_failure_retries_same_call_once_on_cpu_and_caches_it(self):
        dml, cpu = FakeEngine(fail=True), FakeEngine(("CPUExecutionProvider",))
        engines = {True: dml, False: cpu}
        with patch.object(local_ocr, "_dml_available", return_value=True), \
             patch.object(local_ocr, "_build", side_effect=lambda use: engines[use]):
            self.assertEqual(local_ocr.ocr("image")[0][0][1], "文本")
            self.assertEqual(local_ocr.ocr("image")[0][0][1], "文本")
            self.assertEqual((dml.calls, cpu.calls, local_ocr.backend()), (1, 2, "CPU"))

    def test_concurrent_inference_is_serialized(self):
        active = peak = 0
        guard = threading.Lock()

        class SlowEngine(FakeEngine):
            def __call__(self, image, **kwargs):
                nonlocal active, peak
                with guard:
                    active += 1
                    peak = max(peak, active)
                time.sleep(0.05)
                with guard:
                    active -= 1
                return super().__call__(image, **kwargs)

        engine = SlowEngine()
        with patch.object(local_ocr, "_dml_available", return_value=True), \
             patch.object(local_ocr, "_build", return_value=engine):
            workers = [threading.Thread(target=local_ocr.ocr, args=("image",)) for _ in range(2)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(5)
        self.assertEqual(peak, 1)
        self.assertEqual(engine.calls, 2)

    def test_cpu_failure_propagates_after_single_retry(self):
        engines = {True: FakeEngine(fail=True), False: FakeEngine(("CPUExecutionProvider",), fail=True)}
        with patch.object(local_ocr, "_dml_available", return_value=True), \
             patch.object(local_ocr, "_build", side_effect=lambda use: engines[use]):
            with self.assertRaises(RuntimeError):
                local_ocr.ocr("image")
            self.assertEqual([engines[True].calls, engines[False].calls], [1, 1])

    def test_non_windows_never_attempts_directml(self):
        built = []
        with patch.object(local_ocr, "_dml_available", return_value=False), \
             patch.object(local_ocr, "_build", side_effect=lambda use: built.append(use) or FakeEngine()):
            self.assertEqual(local_ocr.backend(), "CPU")
        self.assertEqual(built, [False])

    def test_receipt_crop_path_keeps_detection_disabled(self):
        import receipt
        calls = []
        def fake(image, **kwargs):
            calls.append(kwargs)
            return [["重读"]], None
        token = receipt.Token(20, 20, 10, 10, "单价", 1)
        with patch.object(receipt.local_ocr, "ocr", side_effect=fake):
            self.assertEqual(receipt._read_crop(np.zeros((40, 40, 3), dtype=np.uint8), token, 0.1, 0.2), "重读")
        self.assertEqual(calls, [{"use_det": False, "use_cls": False}])


class LocalFilesStatusTests(unittest.TestCase):
    class Value:
        def __init__(self):
            self.value = ""

        def set(self, value):
            self.value = value

    def setUp(self):
        for name, value in (("_engine", None), ("_backend", "CPU"), ("_dml_rejected", False)):
            patcher = patch.object(local_ocr, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        review = types.SimpleNamespace(rows=[])
        review.app = types.SimpleNamespace(queue=queue.Queue(), status=self.Value())
        review.app.run = lambda title, work, done: done(work())
        review.append = lambda receipt: review.rows.append(types.SimpleNamespace(receipt=receipt))
        review.refresh = lambda: None
        self.review = review

    def test_completed_status_reports_the_worker_backend_without_initializing_models(self):
        source = str(Path(__file__).parent / "fixture.jpg")
        receipt = Receipt(source=source)
        with patch.object(local_ocr, "_engine", object()), \
             patch.object(local_ocr, "_backend", "DirectML"), \
             patch.object(local_ocr, "_ensure", side_effect=AssertionError("engine initialized")), \
             patch("review.recognize", return_value=receipt):
            Review.local_files(self.review, [source])
        self.assertEqual(self.review.app.status.value, "本机识别完成 1 张 · DirectML 加速")
        self.assertEqual([row.receipt.source for row in self.review.rows], [source])

    def test_invalid_photos_report_cpu_without_initializing_models(self):
        source = str(Path(__file__).parent / "missing.jpg")
        with patch.object(local_ocr, "_ensure", side_effect=AssertionError("engine initialized")), \
             patch("review.recognize", side_effect=OSError("cannot identify image file")):
            Review.local_files(self.review, [source])
        self.assertEqual(self.review.app.status.value, "本机识别完成 1 张 · 尚未检测")
        self.assertIn("识别失败", self.review.rows[0].receipt.warnings[0])


class RequirementsTests(unittest.TestCase):
    def test_windows_requirements_use_exactly_one_onnxruntime_flavor(self):
        requirements = [Requirement(line.strip()) for line in
                        (Path(__file__).parent.parent / "requirements.txt").read_text("utf8").splitlines()
                        if line.strip()]
        flavor_names = {"onnxruntime", "onnxruntime-directml"}
        active = [r for r in requirements
                  if canonicalize_name(r.name) in flavor_names
                  and (r.marker is None or r.marker.evaluate({"sys_platform": "win32"}))]
        self.assertEqual([canonicalize_name(r.name) for r in active], ["onnxruntime-directml"])
        rapidocr = next(r for r in requirements if canonicalize_name(r.name) == "rapidocr-onnxruntime")
        self.assertIsNotNone(rapidocr.marker)
        self.assertFalse(rapidocr.marker.evaluate({"sys_platform": "win32"}))
        self.assertTrue(rapidocr.marker.evaluate({"sys_platform": "linux"}))
