# tests/test_resilience_offthread.py
import threading
import time
import unittest

from backend.resilience.offthread import TaskRunner


class TaskRunnerTests(unittest.TestCase):
    def test_runs_fn_off_the_calling_thread(self):
        r = TaskRunner()
        done = threading.Event()
        where = []

        def work():
            where.append(threading.current_thread().name)
            done.set()

        r.submit(work)
        assert done.wait(2)
        assert where and where[0] != threading.current_thread().name
        r.shutdown()

    def test_exceptions_go_to_on_error_not_the_caller(self):
        r = TaskRunner()
        boom = RuntimeError("x")
        seen = []
        got = threading.Event()

        def bad():
            raise boom

        r.submit(bad, on_error=lambda e: (seen.append(e), got.set()))
        assert got.wait(2)
        assert seen == [boom]
        r.shutdown()

    def test_single_worker_serializes(self):
        r = TaskRunner()
        order = []
        lock = threading.Lock()

        def mk(i):
            def w():
                with lock:
                    order.append(("start", i))
                time.sleep(0.02)
                with lock:
                    order.append(("end", i))
            return w

        futs = [r.submit(mk(i)) for i in range(3)]
        [f.result(5) for f in futs]
        # One worker runs each task to completion before the next starts; a
        # multi-worker scheduler would interleave starts with ends instead.
        assert order == [
            ("start", 0), ("end", 0),
            ("start", 1), ("end", 1),
            ("start", 2), ("end", 2),
        ]
        r.shutdown()
