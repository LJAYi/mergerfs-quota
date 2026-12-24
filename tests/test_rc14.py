"""Replay short refills and slow multi-phase transfers without timing sleeps."""
import unittest

from mergerfs_quota.predict import Forecast


class ProjectTimingTests(unittest.TestCase):
    def setUp(self):
        self.base = {k: (320, 18432, 5) for k in "abcd"}
        self.f = Forecast(self.base, 64, 1024**2, minimum=64)

    def test_whole_transaction_includes_non_flush_time_and_decays(self):
        self.f.observe_transfer(.040)
        self.f.observe_transfer(.005)
        self.assertAlmostEqual(self.f.transfer_seconds, .030)
        self.f.observe_transfer(.050)
        self.assertEqual(self.f.transfer_seconds, .050)

    def test_full_window_only_when_needed(self):
        rows = dict(self.base, a=(16128,18432,6))
        self.f.update(rows, .05, .001)
        self.assertEqual(self.f.window(4608, .001), 3456)
        self.f.observe_transfer(.020)
        self.assertEqual(self.f.window(4608, .001), 4608)
        self.assertEqual(self.f.window(64, .001), 64)

    def test_drop_finished_writers_after_long_transfer(self):
        first = dict(self.base, a=(6464,18432,6), b=(6464,18432,6))
        self.f.update(first, .010, .001)
        self.f.observe_transfer(.032)
        next_rows = dict(first, a=(15872,18432,6))
        _, (targets, _) = self.f.update(next_rows, .032, .001)
        self.assertEqual(len(self.f.samples), 1)
        self.assertGreater(targets["a"], 18432)
        self.assertLessEqual(targets["b"], 18432)

    def test_keep_history_on_short_gap_or_quiet_sample(self):
        for duration, used in ((.002, 6656), (.040, 6464)):
            f = Forecast(self.base, 64, 1024**2)
            first = dict(self.base, a=(6464,18432,6))
            f.update(first, .020, .001)
            f.observe_transfer(.020)
            active, _ = f.update(dict(first, a=(used,18432,6)), duration, .001)
            self.assertTrue(active)
            self.assertEqual(len(f.samples), 2)

    def test_earlier_refill_even_with_fast_syncfs(self):
        base = {k: (64,2048,1) for k in "abcd"}
        rows = dict(base, a=(384,2048,1))
        f = Forecast(base, 64, 2048)
        self.assertEqual(f.update(rows, .01, .001), (True, None))
        f = Forecast(base, 64, 2048)
        f.observe_transfer(.032)
        _, (targets, _) = f.update(rows, .01, .001)
        self.assertGreater(targets["a"], 2048)

    def test_slow_transaction_prioritizes_deadline_without_shrinking_peer(self):
        self.f.observe_transfer(.020)
        fast = dict(self.base, a=(17600,18432,6), b=(12800,18432,6))
        _, (targets, _) = self.f.update(fast, .035, .001)
        self.assertGreater(targets["a"], 18432)
        self.assertEqual(targets["b"], 18432)
