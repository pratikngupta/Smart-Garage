# tests/test_resilience_retry.py
import unittest
from unittest import mock

from backend.resilience.retry import retry_call


class RetryTests(unittest.TestCase):
    def test_succeeds_after_transient_failures(self):
        calls = []

        def fn():
            calls.append(1)
            if len(calls) < 3:
                raise TimeoutError("blip")
            return "ok"

        with mock.patch("time.sleep"):
            assert retry_call(fn, attempts=3, base_delay=0.5) == "ok"
        assert len(calls) == 3

    def test_gives_up_after_attempts_and_reraises(self):
        def fn():
            raise ValueError("always")

        with mock.patch("time.sleep"), self.assertRaises(ValueError):
            retry_call(fn, attempts=2, base_delay=0.5)

    def test_retry_on_predicate_stops_early(self):
        calls = []

        def fn():
            calls.append(1)
            raise PermissionError("401")

        def pred(e):  # do not retry 4xx-like
            return not isinstance(e, PermissionError)
        with mock.patch("time.sleep"), self.assertRaises(PermissionError):
            retry_call(fn, attempts=5, retry_on=pred)
        assert len(calls) == 1  # refused on the first failure

    def test_backoff_delays_are_bounded(self):
        sleeps = []

        def fn():
            raise TimeoutError()

        with mock.patch("time.sleep", side_effect=sleeps.append), self.assertRaises(TimeoutError):
            retry_call(fn, attempts=4, base_delay=0.5, backoff=2.0, max_delay=4.0)
        assert sleeps == [0.5, 1.0, 2.0]  # 0.5, 1.0, 2.0 (next would be 4.0 but we stop)
