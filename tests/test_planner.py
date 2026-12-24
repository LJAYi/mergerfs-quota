import contextlib
import io
import json
from pathlib import Path
import random
import unittest
from unittest.mock import patch

from mergerfs_quota.__main__ import main
from mergerfs_quota.planner import inspect, plan, size
from mergerfs_quota.probe import quota

EX = Path(__file__).resolve().parents[1] / "examples"


class PlannerTests(unittest.TestCase):
    def setUp(self):
        self.c = json.loads((EX / "config.json").read_text())
        self.s = json.loads((EX / "snapshot.json").read_text())

    def test_replay(self):
        result = plan(self.c, self.s)
        self.assertEqual(result["proposed_kib"], size("10TiB"))
        self.assertEqual(result["used_kib"], size("5TiB"))
        self.assertTrue(result["dry_run"])
        self.s["branches"].reverse()
        self.assertEqual(result, plan(self.c, self.s))
        self.assertEqual(sum(r["delta_kib"] for r in result["branches"]), 0)

    def test_lost_disk(self):
        self.s["branches"].pop()
        with self.assertRaisesRegex(ValueError, "UUID"):
            plan(self.c, self.s)

    def test_duplicate_disk(self):
        self.s["branches"][1] = self.s["branches"][0]
        with self.assertRaisesRegex(ValueError, "UUID"):
            plan(self.c, self.s)

    def test_wrong_identity(self):
        for k in ("project_id", "directory", "pool"):
            with self.assertRaises(ValueError):
                plan(self.c, {**self.s, k: "wrong"})

    def test_fail_closed(self):
        for limit in ("0TiB", "3KiB", "4TiB", "30TiB", "10TB"):
            with self.assertRaises(ValueError):
                plan({**self.c, "limit": limit}, self.s)
        for bad in ({"used_kib": -1}, {"free_kib": 0}, {"hard_kib": 0},
                    {"hard_kib": 1}, {"used_kib": 0.5}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                plan(self.c, {**self.s, "branches": [{**self.s["branches"][0], **bad}]
                             + self.s["branches"][1:]})

    def test_no_unlimited_zero(self):
        self.s["branches"][0].update(used_kib=0, hard_kib=0)
        self.assertIsNone(inspect(self.c, self.s)["hard_kib"])
        self.s["branches"][0]["hard_kib"] = 4
        self.c["limit"] = f"{size('3TiB') + 4}KiB"
        self.assertEqual(plan(self.c, self.s)["branches"][0]["proposed_kib"], 4)

    def test_no_room(self):
        self.c["limit"] = "5TiB"
        for b, r in zip(self.c["branches"], self.s["branches"]):
            r["free_kib"] = size(b["reserve"])
        self.assertEqual(plan(self.c, self.s)["proposed_kib"], size("5TiB"))

    def test_rounding_and_ties(self):
        for b, r in zip(self.c["branches"], self.s["branches"]):
            b["reserve"] = "0KiB"
            r.update(used_kib=4, free_kib=20)
        self.c["limit"] = "28KiB"
        self.assertEqual([r["proposed_kib"] for r in plan(self.c, self.s)["branches"]],
                         [12, 8, 8])

    def test_random_invariants(self):
        rng = random.Random(42)
        for _ in range(1000):
            minimum = maximum = 0
            for b, r in zip(self.c["branches"], self.s["branches"]):
                u, f = rng.randrange(10**9), rng.randrange(8, 10**10)
                r.update(used_kib=u, free_kib=f + size(b["reserve"]))
                minimum += max(1, (u + 3) // 4)
                maximum += (u + f) // 4
            target = rng.randint(minimum, maximum) * 4
            self.c["limit"] = f"{target}KiB"
            result = plan(self.c, self.s)
            self.assertEqual(result["proposed_kib"], target)
            for r in result["branches"]:
                self.assertGreaterEqual(r["proposed_kib"], max(1, r["used_kib"]))
                self.assertGreaterEqual(r["free_after_growth_kib"], r["reserve_kib"])
                self.assertEqual(r["proposed_kib"] % 4, 0)

    @patch("mergerfs_quota.__main__.collect", side_effect=AssertionError)
    def test_offline_cli(self, _):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = main(["plan", str(EX / "config.json"), "--snapshot",
                         str(EX / "snapshot.json"), "--json"])
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(buf.getvalue())["dry_run"])

    @patch("mergerfs_quota.probe.read")
    def test_project_csv(self, read):
        read.side_effect = ["project quota on /disk (/dev/dm-1) is on",
                            "Project,BlockUsed,BlockSoftLimit,BlockHardLimit\n"
                            "#420,2,0,5\n#42,10,0,20"]
        self.assertEqual(quota("/disk", 42), (10, 20))

    @patch("mergerfs_quota.probe.read", return_value="project quota on /disk is off")
    def test_quota_off(self, _):
        with self.assertRaises(ValueError):
            quota("/disk", 42)
