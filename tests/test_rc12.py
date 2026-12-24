import copy
import random
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from mergerfs_quota.health import check
from mergerfs_quota.initialize import initialize
from mergerfs_quota.planner import plan, size
from mergerfs_quota.probe import pool_settings
from mergerfs_quota.sync import reconcile
from test_sync import Model


G = size("1GiB")


class MinimumTests(unittest.TestCase):
    def setUp(self):
        self.live = Model()
        self.live.require_enforcement = Mock()
        self.cfg, self.snap = self.live.config, self.live.data
        self.cfg["layout"] = self.snap["layout"] = "project"
        self.snap["minfreespace_bytes"] = 16 * G * 1024
        self.rows = self.snap["branches"]
        self.cfg["limit"] = "315GiB"
        for b, r in zip(self.cfg["branches"], self.rows):
            b["reserve"] = "1GiB"
            r.update(used_kib=100*G, hard_kib=105*G, unit_kib=64, free_kib=101*G)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.j = Path(temp.name) / "pending.json"

    def split(self, *slack):
        for r, n in zip(self.rows, slack):
            r["hard_kib"] = r["used_kib"] + n
        self.cfg["limit"] = f"{sum(r['hard_kib'] for r in self.rows)}KiB"

    def test_read_runtime_each_time(self):
        with patch("os.getxattr", create=True) as get:
            self.assertEqual(pool_settings({}, "ctl"), {})
            get.assert_not_called()
            for raw in (b"17179869184", b"0", b"1025"):
                get.side_effect = [raw, b"mspmfs"]
                self.snap.update(pool_settings(self.cfg, "ctl"))
                self.assertEqual(get.call_args_list[-2].args, ("ctl", "user.mergerfs.minfreespace"))
                self.assertEqual(self.snap["create_policy"], "mspmfs")
                self.assertEqual(plan(self.cfg, self.snap)["minfreespace_kib"], (int(raw)+1023)//1024)
            get.side_effect = None
            for get.return_value in (b"16G", b"-1", b" 1", b"", b"18446744073709551616"):
                with self.assertRaises(ValueError):
                    pool_settings(self.cfg, "ctl")
            get.side_effect = OSError()
            with self.assertRaises(OSError):
                pool_settings(self.cfg, "ctl")

    def test_zero_legacy_and_invalid(self):
        for bad in (None, -1, 2**64, True, 1.5):
            with self.assertRaises(ValueError):
                plan(self.cfg, dict(self.snap, minfreespace_bytes=bad))
        self.snap.pop("minfreespace_bytes")
        old = plan(self.cfg, self.snap)
        self.assertNotIn("create", old)
        zero = plan(self.cfg, dict(self.snap, minfreespace_bytes=0))
        self.assertEqual(zero["branches"], old["branches"])
        self.assertEqual(len(zero["create"]["eligible"]), 3)

    def test_exact_edge_and_one_byte_over(self):
        self.split(5*G, 5*G, 6*G)
        p = plan(self.cfg, self.snap)
        self.assertEqual(p["create"]["eligible"], [])
        self.assertEqual(p["proposed_create"]["eligible"], ["drive1"])
        self.snap["minfreespace_bytes"] += 1
        self.assertEqual(plan(self.cfg, self.snap)["proposed_create"]["blocked_reason"],
                         "pool_below_minfreespace")

    def test_keep_eligible_and_protect_reserve(self):
        self.split(10*G, 10*G, 16*G)
        self.rows[0]["free_kib"] = 17*G - 64
        p = plan(self.cfg, self.snap)
        self.assertEqual(p["proposed_create"]["eligible"], ["drive2", "drive3"])
        self.assertGreaterEqual(p["branches"][0]["free_after_growth_kib"], G)
        for r in self.rows:
            r["free_kib"] = 16*G
        self.assertEqual(plan(self.cfg, self.snap)["proposed_create"]["blocked_reason"],
                         "no_branch_room_after_reserves")

    def test_small_urgent_change_and_replay(self):
        self.split(16*G-64, 16*G, 16*G+64)
        for stop in (1, 2):
            live = copy.deepcopy(self.live)
            live.fail = stop
            with self.assertRaises(InterruptedError):
                reconcile(live, self.j, G)
            self.assertTrue(reconcile(live, self.j, G)["recovered"])
            self.assertLessEqual(max(live.history), 348*G)
            self.assertFalse(self.j.exists())
        result = reconcile(self.live, self.j, G)
        self.assertTrue(result["create_pressure"])
        self.assertEqual(len(result["final_create"]["eligible"]), 3)
        self.assertEqual(len(self.live.flushed), 2)
        self.assertTrue(reconcile(self.live, self.j, G)["skipped"])
        self.assertEqual(len(self.live.flushed), 2)

    def test_preemptive_and_runtime_change(self):
        self.split(17*G, 24*G, 25*G)
        self.assertTrue(reconcile(self.live, self.j, 100*G)["create_pressure"])
        self.snap["minfreespace_bytes"] = 32*G*1024
        result = reconcile(self.live, self.j, 100*G)
        self.assertEqual(len(result["final_create"]["eligible"]), 2)
        self.assertTrue(reconcile(self.live, self.j, 100*G)["skipped"])

    def test_offline_resize_deterministic(self):
        self.split(10*G, 10*G, 20*G)
        self.cfg["limit"] = "316GiB"
        self.live.fail = 1
        with self.assertRaises(InterruptedError):
            initialize(self.live, self.j, resize=True)
        result = initialize(self.live, self.j, resize=True)
        self.assertTrue(result["resumed"])
        self.assertEqual(result["proposed_create"]["eligible"], ["drive1"])

    def test_health_no_eligible_no_churn(self):
        self.split(2*G, 3*G, 10*G)
        stat = Mock(f_blocks=315*G, f_frsize=1024, f_bavail=15*G)
        with patch("os.statvfs", return_value=stat), patch("mergerfs_quota.health.pending_transaction", return_value=False):
            self.assertEqual(check(self.live)["alerts"], ["pool_below_minfreespace"])
            self.snap["create_policy"] = "mspmfs"
            self.assertIn("mspmfs_no_candidate_hang_risk", check(self.live)["alerts"])
            self.snap["create_policy"] = "mfs"
            self.assertEqual(check(self.live)["alerts"], ["pool_below_minfreespace"])
        self.assertTrue(reconcile(self.live, self.j, G)["skipped"])
        self.assertFalse(self.live.flushed)

    def test_below_threshold_still_repairs_reserve(self):
        self.split(2*G, 3*G, 10*G)
        self.rows[-1]["free_kib"] = 9*G
        self.assertTrue(reconcile(self.live, self.j, 100*G)["changes"])
        self.assertLessEqual(self.rows[-1]["hard_kib"], 108*G)

    def test_full_size_project(self):
        import json
        cfg = json.loads((Path(__file__).resolve().parents[1]/"examples/project.json").read_text())
        rows = [dict(uuid=b["uuid"], used_kib=u*1024*G, free_kib=f*G,
                     hard_kib=h*1024*G, unit_kib=64) for b, u, f, h in
                zip(cfg["branches"], [14,14,25,0], [105,104,151,25487], [14,14,25,19])]
        snap = dict(cfg, sampled_at="model", branches=rows, minfreespace_bytes=16*G*1024)
        p = plan(cfg, snap)
        self.assertEqual(p["proposed_kib"], size("72TiB"))
        self.assertEqual(len(p["proposed_create"]["eligible"]), 4)
        self.assertGreaterEqual(p["branches"][-1]["free_after_growth_kib"], size("1TiB"))

    def test_random_optimum_by_exhaustive_search(self):
        rng = random.Random(1200)
        for _ in range(600):
            self.snap["minfreespace_bytes"] = rng.randint(1, 400*1024)
            minimum = (self.snap["minfreespace_bytes"] + 1023)//1024
            options = {0: 0}
            for r in self.rows:
                used = rng.randrange(0, 600, 4)
                lo = max(1, (used+63)//64)
                hi = lo+rng.randrange(7)
                r.update(used_kib=used, hard_kib=rng.randint(lo, hi)*64,
                         free_kib=G + hi*64 - used + rng.randrange(64))
                best = {}
                for n, count in options.items():
                    for h in range(lo, hi+1):
                        score = count + (h*64-used >= minimum)
                        best[n+h] = max(best.get(n+h, 0), score)
                options = best
            total = rng.choice(list(options))
            self.cfg["limit"] = f"{total*64}KiB"
            p = plan(self.cfg, self.snap)
            self.assertEqual(len(p["proposed_create"]["eligible"]), options[total])
            self.assertEqual(p["proposed_kib"], total*64)
            for r, out in zip(self.rows, p["branches"]):
                r["hard_kib"] = out["proposed_kib"]
                self.assertGreaterEqual(r["hard_kib"], max(1, r["used_kib"]))
                self.assertEqual(r["hard_kib"] % 64, 0)
                self.assertGreaterEqual(out["free_after_growth_kib"], G)
            self.assertTrue(all(r["delta_kib"] == 0 for r in plan(self.cfg, self.snap)["branches"]))
