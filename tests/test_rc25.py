"""Regression cases for append starvation, stale recalls and reserve recovery."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch
import test_rc20
from mergerfs_quota import events, sync, health, planner

G = events.GIB
M = 1024


class Boundaries(unittest.TestCase):
    def setUp(self):
        f = self.f = test_rc20.Failover()
        f.setUp()
        self.addCleanup(f.doCleanups)

    def balances(self, values):
        self.f.setup_rows([v/G for v in values])
        self.f.rows[-1]["free_kib"] += 3*G

    def grow(self, i, amount):
        r = self.f.rows[i]
        r["used_kib"] += amount
        r["free_kib"] -= amount

    def test_boundary_does_not_strand_appends_or_oscillate(self):
        f = self.f
        for offset in (-64, 0, 64, 128*M):
            for second in (15*G, 16*G):
                with self.subTest(offset=offset, second=second):
                    self.balances([0, second+offset, 16*G-second, 0])
                    f.run_step([0])
                    self.assertGreater(f.balances()[0], 0)
                    for _ in range(8):
                        f.run_step()
                    stable = f.balances()
                    self.assertGreater(min(stable), 0)
                    for _ in range(4):
                        f.run_step()
                    self.assertEqual(f.balances(), stable)
                    self.assertEqual(sum(stable), 16+offset/G)
                    self.assertFalse(f.journal.exists())

    def test_gate_restored_when_space_returns(self):
        self.balances([G,14*G,G,0])
        self.f.run_step()
        self.assertLess(max(self.f.balances()),16)
        self.grow(0,-3*G)
        for _ in range(6):
            self.f.run_step()
        self.assertGreaterEqual(max(self.f.balances()),16)

    def test_transition_ceiling_and_health_gate(self):
        f = self.f
        f.live.require_enforcement = lambda: None
        f.data['create_policy'] = 'mspmfs'
        for extra,expected in ((0,True),(384*M-64,True),(384*M,True),
                               (768*M-64,True),(768*M,False)):
            self.balances([4*G,4*G,4*G,4*G+extra])
            state = planner.bounds(f.config,f.data)
            self.assertEqual(planner.append_priority(state),expected)
            stat = SimpleNamespace(f_frsize=1024,f_blocks=state['limit_kib'],
                                   f_bavail=16*G+extra)
            with patch.object(health.os,'statvfs',return_value=stat), \
                    patch.object(health,'pending_transaction',return_value=False):
                check = health.check(f.live)
            reason = 'append_priority' if expected else 'quota_split_or_alignment'
            self.assertEqual(check['create']['blocked_reason'],reason)
            self.assertTrue(health.export_blockers(check,False))
            self.assertEqual(bool(health.export_blockers(check,True)),not expected)
            check['alerts'].append('disk1:reserve_at_risk')
            self.assertIn('disk1:reserve_at_risk',health.export_blockers(check,True))

    def recall(self):
        f = self.f
        self.balances([n*M for n in (45,83,50,72)])
        last = {r["uuid"]:r["used_kib"] for r in f.rows}
        key = f.rows[2]["uuid"]
        last[key] -= M
        move = dict(source="disk3", destination="disk4", amount_kib=64*M, used_kib=last[key])
        req = events.proposal(f.config,f.data,G,last_used=last,redirects=[move])[2]
        self.assertEqual(req[-1], 9728)
        return req

    def test_recall_rechecks_during_journal_and_flush(self):
        f = self.f
        for hook in ("durable","flush_donors"):
            for spent in (24*M, 64000):
                with self.subTest(hook=hook,spent=spent):
                    req = self.recall()
                    original = getattr(sync,hook)
                    def race(*args):
                        result = original(*args)
                        if injected.call_count == 1:
                            self.grow(3,spent)
                        return result
                    with patch.object(sync,hook,side_effect=race) as injected:
                        result = sync.reconcile(f.live,f.journal,0,forecast=req)
                    self.assertEqual([n*G for n in f.balances()],[45*M,83*M,50*M,72*M-spent])
                    self.assertFalse(f.journal.exists())
                    self.assertTrue(result["recovered"])

    def test_safe_recall(self):
        req = self.recall()
        sync.reconcile(self.f.live,self.f.journal,0,forecast=req)
        self.assertEqual([n*1024 for n in self.f.balances()],[45,83,59.5,62.5])

    def test_partial_grant_external_usage(self):
        f = self.f
        self.balances([200*M,184*M,168*M,168*M])
        target = {r["uuid"]:r["hard_kib"]+n*M for r,n in zip(f.rows,(-155,-101,64,192))}
        f.live.fail = 3
        with self.assertRaises(InterruptedError):
            sync.reconcile(f.live,f.journal,0,forecast=(target,256*M,256*M))
        intent = f.journal.read_bytes()
        f.rows[3]["free_kib"] = 1024*G+(168+191)*M
        for _ in range(2):
            with self.assertRaisesRegex(ValueError,"physical reserve.*disk4.*1024 KiB"):
                sync.reconcile(f.live,f.journal,0)
            self.assertEqual(f.journal.read_bytes(),intent)
            self.assertEqual(len(f.live.history),3)
        f.rows[3]["free_kib"] += M
        self.assertTrue(sync.reconcile(f.live,f.journal,0)["recovered"])
        self.assertFalse(f.journal.exists())
        self.assertEqual(max(f.live.history),72*1024*G)
