import random
import unittest
from unittest.mock import Mock, patch
from pathlib import Path
import tempfile

from mergerfs_quota import events
from mergerfs_quota.planner import forecast_plan, size
from test_sync import Model

G = size("1GiB")
M = 1024


class Appends(unittest.TestCase):
    def setUp(self):
        self.live = Model()
        self.live.require_enforcement = Mock()
        self.cfg = self.live.config
        self.snap = self.live.data
        self.cfg["layout"] = self.snap["layout"] = "project"
        self.snap["minfreespace_bytes"] = 16*G*1024
        self.rows = self.snap["branches"]
        for row,b in zip(self.rows,self.cfg["branches"]):
            row.update(used_kib=G,unit_kib=64,free_kib=50*G)
            b["reserve"] = "1GiB"
        self.prior = {r["uuid"]:G-64 for r in self.rows}
        self.split(144,216,216)

    def split(self,*amounts):
        for row,n in zip(self.rows,amounts):
            row["hard_kib"] = G+n*M
        self.cfg["limit"] = f"{sum(amounts)+3072}MiB"

    def request(self):
        return events.proposal(self.cfg,self.snap,G,last_used=self.prior)[2]

    def test_early_only_with_growth(self):
        self.assertIsNone(events.proposal(self.cfg,self.snap,G)[2])
        self.assertIsNotNone(self.request())
        self.prior[self.rows[0]["uuid"]] = G
        self.assertIsNone(self.request())
        self.prior[self.rows[0]["uuid"]] = G+64
        self.assertIsNone(self.request())

    def test_all_writing_can_still_lend_above_floor(self):
        req = self.request()
        result = forecast_plan(self.cfg,self.snap,*req)
        delta = [r["delta_kib"] for r in result["branches"]]
        self.assertEqual(delta[0],128*M)
        self.assertEqual(sum(delta),0)
        self.assertTrue(all(216*M+d >= 144*M for d in delta[1:]))
        self.assertTrue(all(d<0 for d in delta[1:]))

    def test_no_immediate_reclaim_from_active_recipient(self):
        self.split(144,224,208)
        previous = self.cfg["branches"][1]["name"]
        req = events.proposal(self.cfg,self.snap,G,last_used=self.prior,credited={previous})[2]
        rows = forecast_plan(self.cfg,self.snap,*req)["branches"]
        self.assertEqual(rows[1]["delta_kib"],0)
        self.assertLess(rows[2]["delta_kib"],0)
        self.prior[rows[1]["uuid"]] = G
        req = events.proposal(self.cfg,self.snap,G,last_used=self.prior,credited={previous})[2]
        self.assertLess(forecast_plan(self.cfg,self.snap,*req)["branches"][1]["delta_kib"],0)

    def test_aligned_early_boundary(self):
        self.split(168,204,204)
        self.assertIsNotNone(self.request())
        self.rows[0]["hard_kib"] += 64
        self.rows[1]["hard_kib"] -= 64
        self.assertIsNone(self.request())

    def test_grant_survives_noop_until_growth_stops(self):
        self.split(192,216,216)
        seen = []
        original = events.proposal
        def decision(*args,**kwargs):
            seen.append(set(kwargs["credited"]))
            if len(seen)<=2:
                return original(*args,**kwargs)
            return 0,.25,None
        def next_check(*args):
            if len(seen)==1:
                self.rows[0]["used_kib"] += 48*M
            elif len(seen) in (2,3):
                self.rows[0]["used_kib"] += M
            return "event" if len(seen)<5 else None
        with tempfile.TemporaryDirectory() as d, patch.object(events,"emit"), patch.object(
                events,"wait_for_check",side_effect=next_check), patch.object(
                events,"proposal",side_effect=decision):
            events.watch(self.live,Path(d)/"pending.json",G,5,6)
        self.assertEqual(seen,[set(),set(),{"drive1"},{"drive1"},set()])

    def test_tiny_equal_or_no_room(self):
        self.rows[0]["free_kib"] = G+144*M
        self.assertIsNone(self.request())
        self.rows[0]["free_kib"] = 50*G
        for left in (0,1,200):
            self.split(left,left,left)
            self.assertIsNone(self.request())

    def test_does_not_change_ordinary_policy(self):
        for left in ((13*1024,17*1024,17*1024),(1800,2300,2400),(10,20,17000)):
            self.split(*left)
            self.assertEqual(self.request(),events.proposal(self.cfg,self.snap,G)[2])
        self.split(144,216,216)
        for gate in (0,64,576):
            self.snap["minfreespace_bytes"] = gate*1024**2
            self.assertEqual(self.request(),events.proposal(self.cfg,self.snap,G)[2])

    def test_does_not_chase_its_own_change(self):
        with tempfile.TemporaryDirectory() as d, patch.object(events,"emit"), patch.object(
                events,"wait_for_check") as wait:
            self.split(192,216,216)
            def advance(*args):
                n = wait.call_count
                if n == 1:
                    self.rows[0]["used_kib"] += 48*M
                    return "event"
                return "follow" if n == 2 else None
            wait.side_effect = advance
            with patch.object(events.time,"monotonic",side_effect=[1,2,3,4]):
                events.watch(self.live,Path(d)/"pending.json",G,5,6)
            self.assertEqual([c.args[3] for c in wait.call_args_list],[False,True,False])
            self.assertEqual(wait.call_args_list[1].args[2],0)
            self.assertEqual(wait.call_args_list[2].args[2],.25)

    def test_random_active_conservation(self):
        rng = random.Random(180)
        for _ in range(600):
            self.split(*(rng.randrange(1700) for r in self.rows))
            for row in self.rows:
                row["free_kib"] = row["hard_kib"] + 64*rng.randrange(5000)
                self.prior[row["uuid"]] = G - rng.choice((0,64))
            req = self.request()
            if req:
                rows = forecast_plan(self.cfg,self.snap,*req)["branches"]
                self.assertEqual(sum(r["delta_kib"] for r in rows),0)
                self.assertLessEqual(sum(max(0,r["delta_kib"]) for r in rows),req[-1])
                self.assertLessEqual(req[-1],256*M)
                for r in rows:
                    self.assertEqual(r["proposed_kib"]%64,0)
                    self.assertGreaterEqual(r["proposed_kib"],G)
                    self.assertGreaterEqual(r["free_after_growth_kib"],G)
