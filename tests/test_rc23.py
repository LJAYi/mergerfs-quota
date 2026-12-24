"""Bound first-grant latency without relaxing donor floors or durable fences."""
import unittest
import threading
from unittest.mock import patch

from mergerfs_quota import events, sync
import test_rc20

M = 1024
G = events.GIB


class FirstGrant(unittest.TestCase):
    def setUp(self):
        self.f = test_rc20.Failover()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)

    def decide(self, left, growth, chunk=G, **kwargs):
        f = self.f
        f.setup_rows([n/1024 for n in left])
        f.rows[-1]["free_kib"] += G
        prior = {r["uuid"]:r["used_kib"]-int(n*M) for r,n in zip(f.rows,growth)}
        return events.proposal(f.config, f.data, chunk, last_used=prior, **kwargs)[1:]

    def test_uniform_burst_does_not_transfer(self):
        for growth, delay in [(0,.25),(2.9375,.25),(3,.05),(32,.05)]:
            self.assertEqual(self.decide([192]*4,[growth]*4),(delay,None))
        self.assertEqual(events.IDLE,60)
        self.assertEqual(self.decide([20*1024]*4,[128]*4),(events.NORMAL,None))

    def test_rc22_failed_second_samples_shorten_batch(self):
        for left,growth in [([200,190,195,193],[26,34,31,31]),
                            ([200,195,195,194],[28,31,32,34]),
                            ([200,192,186,187],[23,34,36,37]),
                            ([200,191,191,190],[26,34,34,34])]:
            self.assertEqual(self.decide(left,growth),(.05,None))

    def test_idle_pair_funds_first_grant(self):
        delay, req = self.decide([200,184,168,168],[0,0,12,12])
        self.assertEqual(delay,.05)
        self.assertEqual(req[-1],256*M)
        f = self.f
        result = sync.reconcile(f.live,f.journal,0,forecast=req,prioritize=True)
        self.assertEqual([c["delta_kib"]//M for c in result["changes"]],[-155,-101,128,128])
        self.assertEqual(f.balances(),[n/1024 for n in (45,83,296,296)])
        self.assertEqual(len(f.live.flushed),4)
        self.assertLessEqual(max(f.live.history),72*1024*G)

    def test_threshold_and_near_tie(self):
        _, req = self.decide([200,182.5,168.75,168.75],[0,0,10,10])
        self.assertIsNotNone(req)
        self.assertIsNone(self.decide([200,182.375,168.8125,168.8125],[0,0,10,10])[1])
        self.assertIsNone(self.decide([200,180,170,170],[0,0,10,10])[1])
        _, req = self.decide([200,184,164,172],[0,0,10,10])
        targets = req[0]
        self.assertTrue(all(targets[r["uuid"]]>r["hard_kib"] for r in self.f.rows[2:]))

    def test_no_new_trigger_if_only_partial_or_recent_or_one_active(self):
        left = [200,184,168,168]
        for growth in ([0,1,12,12],[1,1,12,12],[0,0,0,12]):
            self.assertIsNone(self.decide(left,growth)[1])
        for kwargs in [dict(credited={"disk4"}),dict(lent={"disk1":64}),dict(chunk=128*M)]:
            self.assertIsNone(self.decide(left,[0,0,12,12],**kwargs)[1])

    def test_retarget_after_slow_shrink(self):
        _,req = self.decide([200,184,168,168],[0,0,12,12])
        f = self.f
        original = f.live.flush_many
        def flush(keys):
            original(keys)
            if len(f.live.history)==2:
                for r, growth in zip(f.rows[2:],(72,140)):
                    r["used_kib"] += growth*M
                    r["free_kib"] -= growth*M
        with patch.object(f.live,"flush_many",side_effect=flush):
            result = sync.reconcile(f.live,f.journal,0,forecast=req,prioritize=True)
        self.assertTrue(result["redirected"])
        self.assertEqual(f.balances()[3],284/1024)
        self.assertFalse(f.journal.exists())

    def paused(self, peer=0, hot=8, stale=False, elapsed=110):
        _, req = self.decide([200,184,168,168],[0,0,12,12])
        f = self.f
        def flush(live, keys, pair):
            live.flush_many(keys)
            self.assertEqual(len(pair),2)
            recent = {}
            for r,n,tail in zip(f.rows[2:],(72,elapsed),(peer,hot)):
                r["used_kib"] += n*M
                r["free_kib"] -= n*M
                recent[r["uuid"]] = (r["used_kib"]-tail*M, r["hard_kib"]+int(stale))
            return recent
        with patch.object(sync,"flush_donors",side_effect=flush):
            result = sync.reconcile(f.live,f.journal,0,forecast=req,prioritize=True)
        return [c["delta_kib"]//M for c in result["changes"] if c["delta_kib"]>0]

    def test_finished_peer_yields_pending_credit(self):
        self.assertEqual(self.paused(),[256])

    def test_active_peer_or_moderate_growth_keeps_share(self):
        self.assertEqual(self.paused(peer=1),[128,128])
        self.assertEqual(self.paused(hot=1),[128,128])
        self.assertEqual(self.paused(elapsed=80),[128,128])

    def test_changed_hard_limit_blocks_grant(self):
        with self.assertRaisesRegex(ValueError, "concurrent quota change"):
            self.paused(stale=True)
        self.assertTrue(self.f.journal.exists())
        self.assertEqual(len(self.f.live.history),2)
        self.assertTrue(sync.reconcile(self.f.live,self.f.journal,0)["recovered"])

    def test_observer_is_joined_on_flush_error(self):
        f = self.f
        f.live.counter = lambda key: (0,1)
        with patch.object(f.live,"flush_many",side_effect=OSError("syncfs")):
            with self.assertRaisesRegex(OSError,"syncfs"):
                sync.flush_donors(f.live,["a"],f.rows[2:])
        self.assertFalse(any(t.name=="quota-fence" for t in threading.enumerate()))

    def test_slow_fence_observes_only_recipients(self):
        f = self.f
        observed = []
        ready = threading.Event()
        def read(key):
            observed.append(key)
            if len(observed)>=4:
                ready.set()
            return (0,1)
        f.live.counter = read
        with patch.object(f.live,"flush_many",side_effect=lambda keys: ready.wait(2)):
            sample = sync.flush_donors(f.live,["a"],f.rows[2:])
        self.assertEqual(set(sample),{r["uuid"] for r in f.rows[2:]})
        self.assertEqual(set(observed),set(sample))
        self.assertTrue(4 <= len(observed) <= 40)
        self.assertFalse(any(t.name=="quota-fence" for t in threading.enumerate()))
