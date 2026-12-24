"""Run production decisions and transactions against the in-memory quota backend."""
import threading
import unittest
from unittest.mock import Mock, patch

import test_rc20
from mergerfs_quota import events, sync
from mergerfs_quota.planner import size

M = 1024
G = events.GIB


class Resume(unittest.TestCase):
    def setUp(self):
        f = self.f = test_rc20.Failover()
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.setup_rows([n/1024 for n in (200,184,180,180)])
        f.rows[-1]["free_kib"] += G
        f.live.require_enforcement = Mock()

    def grow(self, amounts):
        for r,n in zip(self.f.rows,amounts):
            r["used_kib"] += n*M
            r["free_kib"] -= n*M
            self.assertLessEqual(r["used_kib"],r["hard_kib"])

    def run_batches(self, batches, cost=(103,104)):
        f = self.f
        steps = iter([[0,0,12,12], *batches])
        def wake(*args):
            batch = next(steps,None)
            if batch:
                self.grow(batch)
                return "event"
        def observe(live,keys,pair):
            live.flush_many(keys)
            if len(live.history)==2 and pair:
                self.grow([0,0,*cost])
                return {r["uuid"]:(r["used_kib"]-n*M,r["hard_kib"])
                        for r,n in zip(f.rows[2:],(0,8))}
        with patch.object(events,"wait_for_check",wake), patch.object(sync,"flush_donors",observe), \
                patch.object(events,"emit") as emit, patch.object(events,"notify_ready"):
            events.watch(f.live,f.journal,G,-1,-1)
        self.assertFalse(f.journal.exists())
        self.assertLessEqual(max(f.live.history,default=0),72*1024*G)
        return [c.kwargs for c in emit.call_args_list if "changes" in c.kwargs]

    def test_resume_near_tie(self):
        log = self.run_batches([[0,0,1,1]]*65)
        self.assertEqual([n*1024 for n in self.f.balances()],[45,83,128,127])
        self.assertEqual(len(log),1)

    def test_resumed_writer_reclaims_only_once(self):
        log = self.run_batches([[0,0,16,16]]*9,(72,110))
        self.assertTrue(log[0]["redirected"])
        self.assertEqual(len(log),2)
        self.assertGreater(min(self.f.balances()),0)
        self.assertLessEqual(max(c["delta_kib"] for c in log[1]["changes"]),128*M)

    def test_alternating_writers(self):
        self.run_batches([[0,0,24,0],[0,0,0,24]]*6,(72,110))
        self.assertGreater(min(self.f.balances()),0)

    def test_skip_unfillable_early_grant(self):
        f = self.f
        for r,b,extra in zip(f.rows[2:],f.config["branches"][2:],(64,0)):
            r["free_kib"] = size(b["reserve"])+180*M+extra
        self.assertEqual(self.run_batches([]),[])

    def test_finish_at_fence_keeps_restart_room(self):
        f = self.f
        def fence(live,keys,pair):
            live.flush_many(keys)
            self.grow([0,0,67,70])
            return {r["uuid"]:(r["used_kib"]-8*M,r["hard_kib"]) for r in f.rows[2:]}
        last = {r["uuid"]:r["used_kib"] for r in f.rows}
        self.grow([0,0,12,12])
        req = events.proposal(f.config,f.data,G,last_used=last)[2]
        with patch.object(sync,"flush_donors",fence), patch.object(sync.time,"sleep",
                side_effect=lambda delay:self.grow([0,0,1,12])) as wait:
            result=sync.reconcile(f.live,f.journal,0,forecast=req,prioritize=True)
        wait.assert_called_once_with(.05)
        self.assertEqual(result["redirects"][0]["reason"],"late")
        self.assertEqual(result["redirects"][0]["amount_kib"],64*M)
        self.assertGreaterEqual(f.balances()[2]*1024,160)
        self.assertGreaterEqual(f.balances()[3]*1024,224)

    def test_rollback_not_counted(self):
        f = self.f
        change = f.live.change
        def race(key,before,after,reserve):
            if len(f.live.history)==1 and after<before:
                self.grow([10,105,10,30])
                raise sync.QuotaRace()
            change(key,before,after,reserve)
        f.live.change = race
        log = self.run_batches([[0]*4])
        self.assertTrue(log[0]["recovered"])
        self.assertEqual(log[0]["changes"],[])
        self.assertEqual(max(c["delta_kib"] for c in log[1]["changes"]),128*M)

    def test_stalled_observer_is_bounded_and_not_repeated(self):
        live = self.f.live
        entered, release, completed = (threading.Event() for _ in range(3))
        def read(key):
            entered.set()
            release.wait(2)
            completed.set()
            return 0,1
        live.counter = Mock(side_effect=read)
        live.flush_many = lambda keys: self.assertTrue(entered.wait(1))
        try:
            for _ in range(2):
                self.assertIsNone(sync.flush_donors(live,["a"],self.f.rows[2:]))
                self.assertFalse(completed.is_set())
        finally:
            release.set()
        self.assertTrue(completed.wait(1))
        self.assertEqual(live.counter.call_count,1)
