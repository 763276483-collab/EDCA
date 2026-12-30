"""Out-of-order local model completions. No model files or sleeps."""
from contextlib import ExitStack
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from core import retrieval_service as service


A, B = "synthetic-model-A", "synthetic-model-B"


class AdapterRaceTests(unittest.TestCase):
    def exercise(self, uie, destination, success):
        holder = service.SharedUIEHolder() if uie else service.SharedBGEHolder()
        entered = {key: threading.Event() for key in (A, B)}
        release = {key: threading.Event() for key in (A, B)}
        threads, ready = {}, []
        holder.add_ready_listener(lambda: ready.append(holder.model_dir))

        def fake(key, available):
            return SimpleNamespace(model_path=key, available=available, ready_event=release[key],
                                   error=None if available else "synthetic", unavailable_reason="synthetic")

        # A is initially ready for the A -> B -> A case. In other cases A starts cold.
        slow = B if destination == "return" else A
        winner = A if destination == "return" else B

        def build(key, *args):
            threads[key] = threading.current_thread()
            entered[key].set()
            if not uie:
                release[key].wait(5)
            return fake(key, success if key == slow else True)

        def finish(key):
            self.assertTrue(entered[key].wait(3))
            release[key].set()
            threads[key].join(3)
            self.assertFalse(threads[key].is_alive())

        def state():
            active = holder._worker if uie else holder.adapter
            return holder.status, holder.model_dir, getattr(active, "model_path", None)

        cache = {}
        if destination in ("return", "cached"):
            release[winner].set()
            cache[(winner, tuple(holder.schema)) if uie else winner] = fake(winner, True)
        with ExitStack() as stack:
            stack.enter_context(patch.object(service, "VECTOR_SUPPORT", True))
            if uie:
                stack.enter_context(patch.object(service, "_GLOBAL_UIE_WORKER_CACHE", cache))
                stack.enter_context(patch.object(service, "_UIESingleThreadWorker", build))
            else:
                stack.enter_context(patch.object(service, "_GLOBAL_BGE_CACHE", cache))
                module = SimpleNamespace(load_bundled_bge=build)
                stack.enter_context(patch.dict(sys.modules, {"core.bge_onnx": module}))
            try:
                if destination == "return":
                    holder.load_async(A)
                    self.assertEqual(state(), ("ready", A, A))
                    ready.clear()
                holder.load_async(slow)
                self.assertTrue(entered[slow].wait(3))
                holder.load_async("" if destination == "disable" else winner)
                disabled_reason = holder.error
                finish(slow)
                if destination == "disable":
                    self.assertEqual(holder.status, "unavailable")
                    self.assertEqual(holder.error, disabled_reason)
                    self.assertEqual(ready, [])
                    return
                if destination == "cold":
                    self.assertEqual(holder.status, "loading")
                    self.assertEqual(ready, [])
                    finish(winner)
                self.assertEqual(state(), ("ready", winner, winner))
                self.assertEqual(ready, [winner])
            finally:
                for signal in release.values():
                    signal.set()
                for thread in list(threads.values()):
                    thread.join(3)

    def check_cases(self, uie):
        for destination in ("return", "cached", "cold", "disable"):
            for success in (True, False):
                with self.subTest(destination=destination, success=success):
                    self.exercise(uie, destination, success)

    def test_bge_stale_completion_cannot_override_latest_request(self):
        self.check_cases(False)

    def test_uie_stale_completion_cannot_override_latest_request(self):
        self.check_cases(True)


if __name__ == "__main__":
    unittest.main()
