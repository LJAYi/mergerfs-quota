"""Consecutive near-full grants with real planner and transaction model."""
import unittest
from unittest.mock import Mock, patch

import test_rc20
from mergerfs_quota import events, sync

M = 1024
G = events.GIB


class Donors(unittest.TestCase):
    def setUp(self):
        f = self.f = test_rc20.Failover()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.h = events.TransferHistory(f.config)
        self.level = 0
        self.seed([211,208,202,144])

    def seed(self, left):
        self.f.setup_rows([n/1024 for n in left])
        self.f.rows[-1]["free_kib"] += G
        self.h.observe(self.f.data)

    def grow(self, amounts):
        for r, n in zip(self.f.rows, amounts):
            r["used_kib"] += int(n*M)
            r["free_kib"] -= int(n*M)

    def step(self, amounts):
        f = self.f
        self.grow(amounts)
        prior = self.h.observe(f.data)
        self.level, delay, req = events.proposal(f.config, f.data, G, self.level,
            last_used=prior, credited=self.h.credited, lent=self.h.lent)
        changes = sync.reconcile(f.live, f.journal, 0, forecast=req,
            prioritize=events.TIGHT_WINDOW < req[-1] <= events.EMERGENCY_WINDOW)["changes"] if req else []
        self.h.applied(changes)
        self.assertEqual(sum(c["delta_kib"] for c in changes), 0)
        self.assertLessEqual(max(f.live.history, default=0), 72*1024*G)
        self.assertFalse(f.journal.exists())
        return {c["branch"]:c["delta_kib"]/M for c in changes}

    def first(self):
        self.assertEqual(self.step([3,4,6,24]), {"disk1":-71.5,"disk2":-56.5,"disk4":128})

    def test_no_reverse_after_equal_growth_or_follow(self):
        self.first()
        for _ in range(8):
            self.assertFalse(self.step([4]*4))
        self.assertEqual(self.h.lent, {"disk1":39.5*M,"disk2":24.5*M})
        self.assertFalse(self.step([0]*4))
        self.assertFalse(self.step([4]*4))
        self.assertEqual(self.f.balances()[2]*1024,160)

    def test_accelerating_donor_can_receive(self):
        self.first()
        changes = self.step([12,4,4,4])
        self.assertGreater(changes["disk1"],0)
        self.assertNotIn("disk2",changes)
        self.assertNotIn("disk1",self.h.lent)

    def test_idle_surplus_is_available(self):
        self.first()
        changes = self.step([4,4,4,0])
        self.assertLess(changes["disk4"],0)
        self.assertGreater(changes["disk1"],0)
        self.assertGreater(changes["disk2"],0)

    def test_normal_watermark_and_exhaustion_override(self):
        for left in (0,64):
            self.seed([left+4,204,204,204])
            self.h.lent = {"disk1":128*M}
            self.assertGreater(self.step([4]*4)["disk1"],0)

    def test_recent_active_donor_keeps_mean_and_skips_supplement(self):
        self.seed([132,132,212,228])
        self.h.lent = {"disk4":64*M}
        self.assertGreater(self.step([4]*4)["disk1"],0)
        self.assertGreaterEqual(self.f.balances()[3]*1024,172)
        self.seed([192,160,208,232])
        self.h.lent = {"disk4":64*M}
        changes = self.step([64,32,0,8])
        self.assertNotIn("disk4",changes)
        self.assertLess(changes["disk3"],0)

    def test_history_expires_on_consumption_delete_or_exit(self):
        self.first()
        self.grow([71.5,-1,0,0])
        self.h.observe(self.f.data)
        self.assertFalse(self.h.lent)
        self.h.lent = {"disk3":64*M}
        self.grow([0,0,0,-8192])
        self.h.observe(self.f.data)
        self.assertFalse(self.h.lent)

    def test_no_physical_headroom(self):
        self.first()
        r = self.f.rows[0]
        r["free_kib"] = r["hard_kib"] - r["used_kib"]
        self.assertNotIn("disk1", self.step([12,4,4,4]))

    def test_watch_tracks_applied_changes(self):
        f = self.f
        f.live.require_enforcement = Mock()
        increments = iter(([3,4,6,24],[4]*4,[4]*4,None))
        def wake(*args):
            amounts = next(increments)
            if amounts:
                self.grow(amounts)
                return "event"
        with patch.object(events,"wait_for_check",side_effect=wake), patch.object(events,"emit") as emit:
            events.watch(f.live, f.journal, G, 5, 6)
        self.assertEqual(emit.call_args.kwargs["transfers"],1)
        self.assertEqual([v*1024 for v in f.balances()], [128.5,139.5,188,240])
