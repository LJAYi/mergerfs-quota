import copy
import random
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from mergerfs_quota.live import Live
from mergerfs_quota.planner import forecast_plan, plan, size
from mergerfs_quota.predict import Forecast, PredictLive, needs_restore, watch
from mergerfs_quota.sync import reconcile
from test_sync import Model


class ProjectForecastTests(unittest.TestCase):
    def setUp(self):
        self.live = Model()
        self.cfg, self.data = self.live.config, self.live.data
        self.cfg["layout"] = self.data["layout"] = "project"
        self.cfg["limit"] = "3072KiB"
        self.data.update(minfreespace_bytes=512*1024, create_policy="mspmfs")
        self.rows = self.data["branches"]
        for r, b in zip(self.rows, self.cfg["branches"]):
            r.update(hard_kib=1024, used_kib=128, unit_kib=64, free_kib=4096)
            b["reserve"] = "1MiB"
        self.keys = [r["uuid"] for r in self.rows]
        self.targets = dict(zip(self.keys, (3072, 0, 0)))
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.j = Path(temp.name)/"pending.json"

    def test_enforcement_delegates_to_full_project_checks(self):
        live = object.__new__(PredictLive)
        live.config = self.cfg
        with patch.object(Live, "require_enforcement", side_effect=ValueError("bad project")):
            with self.assertRaisesRegex(ValueError, "bad project"):
                live.require_enforcement()

    def test_window_does_not_delay_16g_refill(self):
        g = size("1GiB")
        baseline = {k: (g, 20*g, 1) for k in self.keys}
        f = Forecast(baseline, 64, g, minimum=16*g)
        now = dict(baseline)
        now[self.keys[0]] = (3*g,20*g,2)
        active, (targets, chunk) = f.update(now, 10)
        self.assertTrue(active)
        self.assertEqual(chunk, g)
        self.assertEqual(targets[self.keys[0]], 23*g)
        f.minimum = 0
        self.assertIsNone(f.update(now, 1)[1])

    def test_donate_above_minimum_first(self):
        self.rows[1]["used_kib"] = 512
        result = forecast_plan(self.cfg,self.data,self.targets,1024,320)
        self.assertEqual([r["delta_kib"] for r in result["branches"]], [320,0,-320])
        result = forecast_plan(self.cfg,self.data,self.targets,1024,640)
        self.assertEqual([r["delta_kib"] for r in result["branches"]], [640,-256,-384])

    def test_fallback_not_double_counted(self):
        self.rows[1]["used_kib"] = 448
        self.targets[self.keys[2]] = 1024
        p = forecast_plan(self.cfg,self.data,self.targets,1024,768)
        self.assertEqual([r["delta_kib"] for r in p["branches"]], [448,-448,0])
        self.assertEqual(p["proposed_kib"],3072)

    def test_idle_concentrates_in_bounded_steps(self):
        for r in self.rows:
            r["used_kib"] = 768
        p = plan(self.cfg,self.data)
        self.assertTrue(needs_restore(p, False))
        self.assertEqual(p["create"]["eligible"], [])
        for _ in range(6):
            out = reconcile(self.live,self.j,0,forecast=(None,1024,64))
            self.assertLessEqual(sum(max(c["delta_kib"],0) for c in out["changes"]),64)
            if out.get("skipped"):
                break
        self.assertTrue(out.get("skipped"))
        self.assertEqual(len(plan(self.cfg,self.data)["create"]["eligible"]), 1)
        self.assertGreaterEqual(min(self.live.history), 3072-64)
        self.assertLessEqual(max(self.live.history), 3072)
        self.assertFalse(needs_restore(plan(self.cfg,self.data), True))

    def test_resting_recovery(self):
        for row in self.rows:
            row["used_kib"] = 768
        for stop in (1, 2):
            live = copy.deepcopy(self.live)
            live.fail = stop
            with self.assertRaises(InterruptedError):
                reconcile(live,self.j,0,forecast=(None,1024,64))
            self.assertTrue(reconcile(live,self.j,0)["recovered"])
            self.assertFalse(self.j.exists())
            self.assertEqual(max(live.history),3072)

    def test_idle_observes_changed_gate(self):
        live = self.live
        live.require_enforcement = Mock()
        live.units = live.fds = dict.fromkeys(self.keys,64)
        live.counter = lambda k, inodes: next((r["used_kib"], r["hard_kib"], 1)
                                               for r in self.rows if r["uuid"] == k)
        for r in self.rows:
            r["used_kib"] = 768
        self.data["minfreespace_bytes"] = 0
        def ticks():
            yield 1
            self.assertFalse(live.history)
            self.data["minfreespace_bytes"] = 512*1024
            yield 7
            yield 8
            yield 9
            yield 10
        with patch("time.monotonic", side_effect=ticks()), patch("time.sleep"), patch("builtins.print"):
            watch(live,self.j,1024,.1,Mock(side_effect=[False]*10+[True]))
        self.assertEqual(len(plan(self.cfg,self.data)["create"]["eligible"]),1)
        self.assertLessEqual(max(live.history),3072)

    def test_random_bounded_and_aligned(self):
        rng = random.Random(13)
        for _ in range(800):
            self.data["minfreespace_bytes"] = rng.randrange(2048*1024)
            for r in self.rows:
                r["used_kib"] = rng.randrange(1025)
                r["free_kib"] = 1024 + 1024 - r["used_kib"] + rng.randrange(4096)
            window = rng.randrange(64,2049)
            chunk = rng.randrange(64,2049)
            targets = {k:rng.randrange(3073) for k in self.keys}
            for demand in (targets,None):
                result = forecast_plan(self.cfg,self.data,demand,chunk,window)
                rows = result["branches"]
                self.assertEqual(result["proposed_kib"],3072)
                self.assertLessEqual(sum(max(0,r["delta_kib"]) for r in rows),window)
                for r in rows:
                    self.assertLessEqual(abs(r["delta_kib"]),chunk)
                    self.assertGreaterEqual(r["free_after_growth_kib"],1024)
                    self.assertEqual(r["proposed_kib"]%64,0)
                    self.assertGreaterEqual(r["proposed_kib"],max(64,r["used_kib"]))
