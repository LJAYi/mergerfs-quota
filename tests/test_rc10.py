import unittest
from unittest.mock import patch

from mergerfs_quota.live import Live
from mergerfs_quota.predict import Forecast, PredictLive


class AdaptiveTests(unittest.TestCase):
    def setUp(self):
        self.base = {k: (64, 2048, 1) for k in "abcd"}

    def test_wall_clock_and_decay(self):
        live = object.__new__(PredictLive)
        with patch.object(Live, "flush_many") as flush, patch(
                "time.perf_counter_ns", side_effect=[0, 8000000, 10000000, 11000000]):
            live.flush_many([])
            self.assertEqual(live.flush_seconds, 0)
            live.flush_many(["a", "b"])
            self.assertEqual(live.flush_seconds, .008)
            live.flush_many(["c"])
            self.assertEqual(live.flush_seconds, .006)
            self.assertEqual(flush.call_count, 2)
            flush.side_effect = OSError("syncfs")
            with patch("time.perf_counter_ns", return_value=0), self.assertRaises(OSError):
                live.flush_many(["b"])
            self.assertEqual(live.flush_seconds, .006)

    def test_slow_flush_advances_capped_trigger(self):
        counters = dict(self.base, a=(384, 2048, 1))
        for delay, expected in ((0, False), (.005, True)):
            f = Forecast(self.base, 64, 2048)
            self.assertEqual(bool(f.update(counters, .01, delay)[1]), expected)

    def test_slow_flush_advances_time_trigger(self):
        counters = dict(self.base, a=(704, 2048, 1))
        for delay, expected in ((0, False), (.01, True)):
            f = Forecast(self.base, 64, 8192)
            self.assertEqual(bool(f.update(counters, .04, delay)[1]), expected)

    def test_stall_does_not_drain_donors_without_bound(self):
        f = Forecast(self.base, 64, 2048)
        self.assertEqual(f.update(dict(self.base, a=(192, 2048, 1)), .001, 10), (True, None))

    def test_window_tracks_speed_and_latency(self):
        f = Forecast(self.base, 64, 65536)
        f.update(dict(self.base, a=(1088, 2048, 1)), .005)
        self.assertEqual(f.window(4608, 0), 3456)
        self.assertEqual(f.window(4608, .009), 3456)
        self.assertEqual(f.window(4608, .0115), 4160)
        self.assertEqual(f.window(4608, .014), 4608)
        self.assertEqual(f.window(64, .01), 64)
        f = Forecast(self.base, 64, 65536)
        f.update(dict(self.base, a=(1088, 2048, 1)), .001)
        self.assertEqual(f.window(4608, .002), 4608)

    def test_concurrent_writers_and_stale_samples(self):
        f = Forecast(self.base, 64, 65536)
        f.update(dict(self.base, a=(576, 2048, 1)), .01)
        f.update(dict(self.base, a=(576, 2048, 1), b=(128, 2048, 1)), .01, .005)
        self.assertEqual(f.window(4608, 0), 4608)
        f.update(dict(self.base, a=(576, 2048, 1), b=(192, 2048, 1)), .01, .005)
        self.assertEqual(len(f.samples), 2)
        self.assertEqual(f.window(4608, 0), 3456)

    def test_prioritize_near_exhaustion_without_making_others_donors(self):
        f = Forecast(self.base, 64, 8192)
        counters = dict(self.base, a=(1920, 2048, 1), b=(1280, 2048, 1))
        _, (targets, _) = f.update(counters, .01, .005)
        self.assertGreater(targets["a"], 2048)
        self.assertEqual(targets["b"], 2048)
