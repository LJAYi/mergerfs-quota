import contextlib
import io
from pathlib import Path
import random
import tempfile
import unittest
from unittest.mock import Mock, patch

from mergerfs_quota.__main__ import main
from mergerfs_quota.planner import forecast_plan
from mergerfs_quota.predict import (Forecast, PredictLive, read_counters,
                                   sample_delay, serve, transfer_window, watch)
from mergerfs_quota.sync import reconcile
from test_sync import Model


class ForecastTests(unittest.TestCase):
    def setUp(self):
        self.base = {k: (64, 2048, 1) for k in "abcd"}
        self.forecast = Forecast(self.base, 64, 2048)

    def test_quiet_and_deletion(self):
        self.assertEqual(self.forecast.update(self.base, .002), (False, None))
        deleted = dict(self.base, a=(0, 2048, 0))
        self.assertIsNone(self.forecast.update(deleted, .002)[1])
        self.assertEqual(self.forecast.update(deleted, .002), (False, None))

    def test_same_growth_only_fast_writer_needs_runway(self):
        new = dict(self.base, a=(576, 2048, 1))
        self.assertIsNone(self.forecast.update(new, .5)[1])
        fast = Forecast(self.base, 64, 2048)
        self.assertGreater(fast.update(new, .002)[1][0]["a"], 2048)

    def test_creation_and_idle_reset(self):
        counters = dict(self.base, a=(64, 2048, 4))
        self.assertEqual(self.forecast.update(counters, .002), (True, None))
        self.assertEqual(self.forecast.update(counters, .002), (False, None))
        self.assertEqual(self.forecast.start, counters)

    def test_continuous_creation_not_starved(self):
        for i in range(1, 17):
            active, forecast = self.forecast.update(dict(self.base, a=(64*(i+1), 2048, i+1)), .002)
        self.assertIsNotNone(forecast)

    def test_hot_branch_bypasses_creation_wait(self):
        _, forecast = self.forecast.update(dict(self.base, a=(1024, 2048, 2)), .002)
        self.assertGreater(forecast[0]["a"], 2048)

    def test_no_spare_or_no_pressure(self):
        for sample in [self.base, {"a": (128,128,1), "b": (64,128,1)}]:
            self.assertEqual(Forecast(sample, 64, 64).update(sample, .002), (False, None))

    def test_adaptive_polling(self):
        ample = {"a": (64, 2**21, 1)}
        self.assertEqual(sample_delay(ample, .1, False), .4)
        self.assertEqual(sample_delay(ample, .1, True), .1)
        self.assertEqual(sample_delay(self.base, .1, False), .016)
        self.assertEqual(sample_delay(self.base, .002, False), .008)
        self.assertEqual(sample_delay(self.base, .1, True), .002)
        self.assertEqual(sample_delay({"a": (64, 64, 1)}, .1, True), .4)

    def test_window_scales_with_total(self):
        self.assertEqual(transfer_window(73728, 64, 1024**2), 4608)
        self.assertEqual(transfer_window(72 * 1024**3, 64, 1024**2), 1024**2)
        self.assertEqual(transfer_window(73728, 64, 511), 448)
        self.assertEqual(transfer_window(256, 64, 1024), 64)

    def test_refill_after_delete_or_startup(self):
        skewed = dict(self.base, a=(64, 128, 1))
        for initial in (skewed, dict(skewed, b=(1984, 2048, 2))):
            f = Forecast(initial, 64, 512)
            active, (targets, _) = f.update(skewed, .002)
            self.assertFalse(active)
            self.assertTrue(all(t == 576 for t in targets.values()))
            self.assertIsNotNone(f.update(dict(skewed, a=(64, 448, 1)), .002)[1])
            self.assertIsNone(f.update(dict(skewed, a=(64, 576, 1)), .002)[1])

    def test_one_long_writer_after_short_files(self):
        for i in range(1, 21):
            current = dict(self.base, a=(64+i*64, 2048, 2), b=(128, 2048, 8))
            _, proposal = self.forecast.update(current, .002)
        self.assertGreater(proposal[0]["a"], 2048)
        self.assertLess(proposal[0]["b"], 2048)

    def test_uniform_files_ignore_brief_jitter(self):
        current = dict(self.base, a=(1024, 2048, 2), b=(960, 2048, 2))
        targets = Forecast(self.base, 64, 8192).update(current, .002)[1][0]
        self.assertEqual(targets["a"], targets["b"])

    def test_late_starter_with_same_rate_keeps_equal_share(self):
        f = Forecast(self.base, 64, 8192)
        counters = dict(self.base, a=(1600, 2048, 2), b=(576, 2048, 2))
        # Equal recent growth, but a has written three times as much as b.
        high = f._headroom(counters, dict(a=256, b=256, c=0, d=0), 5888)
        self.assertEqual(high["a"] + 1600, high["b"] + 576)

    def test_reject_unsafe_mount_options(self):
        live = Mock(config={"pool": "/pool"}, roots={}, control="/pool/.mergerfs")
        options = {"moveonenospc": b"false", "cache.files": b"off", "statfs": b"full"}
        for bad in options:
            def get_option(path, key):
                name = key.removeprefix("user.mergerfs.")
                return b"wrong" if name == bad else options[name]
            with patch("mergerfs_quota.predict.mount_records"), patch.object(Path, "read_text", return_value=""), \
                    patch("os.getxattr", side_effect=get_option, create=True), self.assertRaisesRegex(ValueError, bad):
                PredictLive.require_enforcement(live)

    def test_below_trigger_no_action(self):
        f = Forecast(self.base, 64, 256)
        self.assertEqual(f.update(dict(self.base, a=(192, 2048, 1)), .002), (True, None))

    def test_reject_bad_total(self):
        live = Mock(fds={"a": 1})
        live.counter.return_value = (192, 128, 1)
        with self.assertRaises(ValueError):
            read_counters(live, 128)
        live.counter.return_value = (64, 128, 1)
        with self.assertRaises(ValueError):
            read_counters(live, 256)

    def test_explicit_cli_only(self):
        for args in (["predict", "config.json"], ["sync", "config.json", "--sample-ms", "25"]):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                main(args)
        for interval in (0, 1, 1001):
            with self.assertRaises(ValueError):
                serve({}, 64, interval)


class ForecastTransactionTests(unittest.TestCase):
    def setUp(self):
        self.live = Model()
        self.live.config["limit"] = "3072KiB"
        self.rows = self.live.data["branches"]
        for b, r in zip(self.live.config["branches"], self.rows):
            b["reserve"] = "64KiB"
            r.update(unit_kib=64, used_kib=128, hard_kib=1024, free_kib=4096)
        self.targets = dict(zip((r["uuid"] for r in self.rows), (3072, 0, 0)))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.j = Path(tmp.name) / "pending.json"

    def apply(self):
        return reconcile(self.live, self.j, 0, forecast=(self.targets, 2048))

    def test_fresh_limits_donor_buffer_and_order(self):
        self.rows[1]["used_kib"] = 896
        self.apply()
        self.assertEqual(self.live.history, [2304, 2240, 3072])
        self.assertEqual(len(self.live.flushed), 3)

    def test_crash(self):
        self.live.fail = 2
        with self.assertRaises(InterruptedError):
            self.apply()
        self.assertTrue(self.j.exists())
        self.assertTrue(self.apply()["recovered"])
        self.assertLessEqual(max(self.live.history), 3072)
        self.assertEqual(self.live.history[-1], 3072)
        self.assertFalse(self.j.exists())

    def test_bounded_recovery_partial_shrink(self):
        self.live.fail = 1
        with self.assertRaises(InterruptedError):
            self.apply()
        result = reconcile(self.live, self.j, 0)
        self.assertTrue(result["recovered"])
        self.assertEqual(self.live.history, [2304, 3072])
        self.assertTrue(all(r["hard_kib"] == 1024 for r in self.rows))

    def test_bounded_recovery_partial_growth(self):
        self.targets = dict(zip(self.targets, (0, 2048, 2048)))
        self.live.fail = 2
        with self.assertRaises(InterruptedError):
            reconcile(self.live, self.j, 0, forecast=(self.targets, 2048, 256))
        self.assertEqual(self.live.history, [2816, 2944])
        self.live.fail = 3
        with self.assertRaises(InterruptedError):
            reconcile(self.live, self.j, 0)
        self.assertTrue(self.j.exists())
        self.assertTrue(reconcile(self.live, self.j, 0)["recovered"])
        self.assertEqual(self.live.history, [2816, 2944, 3072])
        self.assertEqual([r["hard_kib"] for r in self.rows], [768, 1152, 1152])
        self.assertFalse(self.j.exists())

    def test_audit_after_stall(self):
        live = self.live
        live.require_enforcement = Mock()
        live.units = live.fds = {r["uuid"]: 64 for r in self.rows}
        live.counter = lambda k, inodes: next((r["used_kib"], r["hard_kib"], 1)
                                              for r in self.rows if r["uuid"] == k)
        # A branch remains at the same usage, but the global budget becomes
        # available after a deletion on another branch.
        for row in self.rows:
            row["used_kib"] = 1024
        def ticks():
            yield 10
            self.rows[2]["used_kib"] = 128
            yield 11
            self.assertTrue(live.history)
            yield 16
            yield 22
        with patch("time.monotonic", side_effect=ticks()), patch("time.sleep"), \
                contextlib.redirect_stdout(io.StringIO()):
            watch(live, self.j, 256, .1, Mock(side_effect=[False]*8 + [True]))
        self.assertEqual([r["hard_kib"] for r in self.rows], [1280, 1280, 512])
        self.assertEqual(len(live.history), 9)
        self.assertGreaterEqual(min(live.history), 3072 - 192)
        self.assertLessEqual(max(live.history), 3072)

    def test_reserve_and_invalid_targets(self):
        self.rows[0]["free_kib"] = 960
        self.assertTrue(self.apply()["skipped"])
        self.rows[0]["free_kib"] -= 1
        with self.assertRaises(ValueError):
            self.apply()
        self.targets.popitem()
        with self.assertRaises(ValueError):
            self.apply()
        self.assertFalse(self.live.history)

    def test_resample_immediately_after_recovery_then_stop_if_blocked(self):
        live = self.live
        live.require_enforcement = Mock()
        live.units = live.fds = {r["uuid"]: 64 for r in self.rows}
        self.rows[0]["used_kib"] = 1024
        live.counter = lambda k, inodes: next((r["used_kib"], r["hard_kib"], 1)
                                              for r in self.rows if r["uuid"] == k)
        results = [dict(changes=[], recovered=True), dict(changes=[], skipped=True)]
        with patch("mergerfs_quota.predict.reconcile", side_effect=results) as adjust, \
                patch("time.sleep") as sleep, patch("builtins.print"):
            watch(live, self.j, 256, .1, Mock(side_effect=[False]*6 + [True]))
        self.assertEqual(adjust.call_count, 2)
        self.assertEqual(sleep.call_count, 2)

    def test_random_limits(self):
        rng = random.Random(5)
        for _ in range(1000):
            chunk = rng.randrange(64, 2048)
            for r in self.rows:
                r.update(used_kib=rng.randrange(1025), free_kib=rng.randrange(1088, 4096))
                self.targets[r["uuid"]] = rng.randrange(3073)
            window = rng.randrange(64, 2048)
            rows = forecast_plan(self.live.config, self.live.snapshot(), self.targets, chunk, window)["branches"]
            self.assertLessEqual(sum(max(0, -r["delta_kib"]) for r in rows), window)
            self.assertEqual(sum(r["proposed_kib"] for r in rows), 3072)
            for r in rows:
                self.assertEqual(r["proposed_kib"] % 64, 0)
                self.assertGreaterEqual(r["proposed_kib"], (1024+7*r["used_kib"])/8)
                self.assertGreaterEqual(r["free_after_growth_kib"], 64)
                self.assertLessEqual(abs(r["delta_kib"]), chunk)
