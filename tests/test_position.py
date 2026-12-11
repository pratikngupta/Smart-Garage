# tests/test_position.py
from unittest import TestCase

from backend.vision.position import PositionEstimator


class PositionEstimatorTests(TestCase):
    def test_median_rejects_single_outlier(self):
        estimator = PositionEstimator(window=5)
        for pct in (0.0, 0.0, 50.0, 0.0, 0.0):
            estimator.push(pct)
        self.assertEqual(estimator.push(0.0), 0)

    def test_window_is_bounded(self):
        estimator = PositionEstimator(window=5)
        for pct in range(10):
            estimator.push(float(pct))
        self.assertEqual(len(estimator._window), 5)
        self.assertEqual(list(estimator._window), [5.0, 6.0, 7.0, 8.0, 9.0])
        self.assertEqual(estimator.push(None), 7)

    def test_invalid_position_is_not_stored(self):
        estimator = PositionEstimator(window=3)
        estimator.push(10.0)
        estimator.push(30.0)
        # None means "no observation": the median of what is remembered stands.
        self.assertEqual(estimator.push(None), 20)
        self.assertEqual(len(estimator._window), 2)
        self.assertEqual(estimator.push(20.0), 20)

    def test_reset_clears_history(self):
        estimator = PositionEstimator(window=5)
        estimator.push(0.0)
        estimator.push(100.0)
        estimator.reset()
        self.assertIsNone(estimator.push(None))
        self.assertEqual(estimator.push(50.0), 50)

    def test_empty_estimator_returns_none(self):
        estimator = PositionEstimator()
        self.assertIsNone(estimator.push(None))
        self.assertIsNone(PositionEstimator(window=5).push(None))
