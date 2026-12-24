"""Candidate consumption must not undo and restart a completed rebuild."""
from unittest.mock import Mock, patch
import unittest

import test_rc20
from mergerfs_quota import events, planner, sync

G = events.GIB


class CandidateConsumption(unittest.TestCase):
    def setUp(self):
        self.f = test_rc20.Failover()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.f.setup_rows([1.5, 13, 1.125, 1.125])
        self.f.rows[-1]['free_kib'] += 3*G
        self.history = events.TransferHistory(self.f.config)
        self.level = 0

    def consume(self, disk, amount):
        self.f.rows[disk]['used_kib'] += amount
        self.f.rows[disk]['free_kib'] -= amount

    def step(self):
        f, h = self.f, self.history
        prior = h.observe(f.data)
        self.level, _, request = events.proposal(
            f.config, f.data, G, self.level, last_used=prior,
            credited=h.credited, lent=h.lent, redirects=h.redirects, create_history=h)
        result = sync.reconcile(f.live, f.journal, 0, forecast=request) if request else {'changes': []}
        if result['changes']:
            h.applied(result['changes'], result.get('redirects', ()),
                      final_create=result.get('final_create'))
        self.assertEqual(sum(r['hard_kib'] for r in f.rows), 72*1024*G)
        self.assertTrue(all(r['used_kib'] <= r['hard_kib'] for r in f.rows))
        self.assertFalse(f.journal.exists())
        return result['changes']

    def test_candidate_interleaving_settles(self):
        changes = []
        for i in range(60):
            changes.append(self.step())
            self.consume(1, 64 if i % 2 == 0 else -64)
        self.assertLessEqual(sum(bool(c) for c in changes), 8)
        self.assertFalse(any(changes[20:]))
        self.assertGreater(min(self.f.balances()), 0)
        self.assertTrue(self.history.defer_creates(planner.bounds(self.f.config, self.f.data)))

    def test_each_branch_and_aligned_burst_sizes(self):
        for disk in range(4):
            for amount in (64, 1024, 16*1024):
                with self.subTest(disk=disk, kib=amount):
                    self.f.setup_rows([1.5, 13, 1.125, 1.125])
                    self.f.rows[-1]['free_kib'] += 3*G
                    self.history = events.TransferHistory(self.f.config)
                    self.level = 0
                    changes = []
                    for i in range(60):
                        changes.append(self.step())
                        self.consume(disk, amount if i % 2 == 0 else -amount)
                    self.assertLessEqual(sum(bool(c) for c in changes), 8)
                    self.assertFalse(any(changes[20:]))

    def test_real_watch_records_completion_before_next_write(self):
        f = self.f
        f.live.require_enforcement = Mock()
        checks = []
        def wake(*args):
            checks.append([r['hard_kib'] for r in f.rows])
            self.consume(1, 64 if len(checks) % 2 else -64)
            return 'event' if len(checks) < 60 else None
        with patch.object(events, 'wait_for_check', side_effect=wake), \
                patch.object(events, 'emit') as emitted:
            events.watch(f.live, f.journal, G, 5, 6)
        summary = emitted.call_args.kwargs
        self.assertEqual(summary['checks'], 60)
        self.assertLessEqual(summary['transfers'], 8)
        self.assertEqual(checks[20:], [checks[20]]*40)
        self.assertFalse(f.journal.exists())

    def test_continuous_candidate_writes_do_not_refill_each_cluster(self):
        changes = []
        for _ in range(60):
            changes.append(self.step())
            self.consume(1, 64)
        self.assertLessEqual(sum(bool(c) for c in changes), 8)
        self.assertFalse(any(changes[20:]))
        self.assertGreater(min(self.f.balances()), 0)

    def settle_consumed_candidate(self):
        for i in range(20):
            self.step()
            self.consume(1, 64 if i % 2 == 0 else -64)
        self.assertIsNotNone(self.history.create_retry_at)

    def test_real_space_recovery_reenables_creates(self):
        self.settle_consumed_candidate()
        remaining = sum(r['hard_kib']-r['used_kib'] for r in self.f.rows)
        missing = self.history.create_retry_at - remaining
        self.assertGreater(missing, 64)
        self.consume(0, -(missing-64))
        self.step()
        self.assertFalse(self.history.rebuilding)
        self.assertLess(max(self.f.balances()), 16)
        self.consume(0, -64)
        for _ in range(12):
            self.step()
        self.assertGreaterEqual(max(self.f.balances()), 16)
        self.assertIsNone(self.history.create_retry_at)

    def test_threshold_change_clears_retry_watermark(self):
        self.settle_consumed_candidate()
        self.f.data['minfreespace_bytes'] -= 128*1024**2
        self.history.update_create_phase(planner.bounds(self.f.config, self.f.data))
        self.assertIsNone(self.history.create_retry_at)

    def test_below_entry_clears_retry_watermark(self):
        self.settle_consumed_candidate()
        self.consume(1, 384*1024+64)
        self.step()
        self.assertIsNone(self.history.create_retry_at)

    def test_no_physical_candidate_clears_retry_watermark(self):
        self.settle_consumed_candidate()
        for r, b in zip(self.f.rows, self.f.config['branches']):
            r['free_kib'] = planner.size(b['reserve']) + 15*G
        self.history.update_create_phase(planner.bounds(self.f.config, self.f.data))
        self.assertIsNone(self.history.create_retry_at)

    def test_ample_space_does_not_arm_retry_watermark(self):
        self.f.setup_rows([12, 20, 20, 40])
        self.step()
        self.assertIsNone(self.history.create_retry_at)
        self.f.setup_rows([15, 15, 15, 15])
        self.step()
        self.assertIsNone(self.history.create_retry_at)
        self.assertGreaterEqual(max(self.f.balances()), 16)

    def test_restart_discards_hint_and_preserves_accounting(self):
        self.settle_consumed_candidate()
        self.history = events.TransferHistory(self.f.config)
        self.assertIsNone(self.history.create_retry_at)
        for _ in range(12):
            self.step()
        self.assertGreaterEqual(max(self.f.balances()), 16)
