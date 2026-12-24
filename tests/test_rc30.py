"""Low-balance rescue should batch useful gaps, not chase each small write."""
from unittest.mock import Mock, patch
import unittest

import test_rc20
from mergerfs_quota import events, sync

G = events.GIB
M = 1024


def scenario(*, pair=(0, 2), amount=128, continuous=False, balances=None):
    f = test_rc20.Failover()
    f.setUp()
    try:
        f.setup_rows(balances or [.25, 16.125, .25, .25])
        f.rows[-1]['free_kib'] += 3*G
        f.live.require_enforcement = Mock()
        records, snapshots = [], []

        def wake(*args):
            snapshots.append([r['hard_kib'] for r in f.rows])
            assert sum(snapshots[-1]) == 72*1024*G
            assert all(0 < r['hard_kib'] and r['used_kib'] <= r['hard_kib'] for r in f.rows)
            sign = 1 if continuous or len(snapshots) % 2 else -1
            changes = [(pair[0], sign*amount)]
            if not continuous:
                changes.append((pair[1], -sign*amount))
            for i, delta in changes:
                f.rows[i]['used_kib'] += delta
                f.rows[i]['free_kib'] -= delta
            return 'event' if len(snapshots) < 60 else None

        with patch.object(events, 'wait_for_check', side_effect=wake), \
                patch.object(events, 'emit', side_effect=lambda **kw: records.append(kw)):
            events.watch(f.live, f.journal, G, 5, 6)
        assert not f.journal.exists()
        return dict(**records[-1], flush_calls=len(f.live.flushed),
                    tail_changes=sum(snapshots[i] != snapshots[i-1] for i in range(20, 60)),
                    balances=f.balances())
    finally:
        f.doCleanups()


class LowBalanceRescue(unittest.TestCase):
    def setUp(self):
        self.f = test_rc20.Failover()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)

    def test_interleaved_small_changes_do_not_transfer(self):
        result = scenario()
        self.assertEqual(result['checks'], 60)
        self.assertEqual(result['transfers'], 0)
        self.assertEqual(result['flush_calls'], 0)

    def test_each_low_pair_and_small_burst_sizes(self):
        for pair in ((0, 2), (2, 0), (0, 3), (3, 0), (2, 3), (3, 2)):
            for amount in (64, 128, M, 16*M):
                with self.subTest(pair=pair, kib=amount):
                    self.assertEqual(scenario(pair=pair, amount=amount)['transfers'], 0)

    def test_threshold_interleaving_settles_without_warmup(self):
        for offset in (-64, 0, 64):
            with self.subTest(offset=offset):
                result = scenario(balances=[(224*M+offset)/G, 16.125, .25, 224/1024])
                self.assertLessEqual(result['transfers'], 2)
                self.assertEqual(result['tail_changes'], 0)

    def test_continuous_writer_gets_batched_refills(self):
        result = scenario(continuous=True, amount=4*M)
        self.assertGreater(result['transfers'], 0)
        self.assertLess(result['transfers'], 10)
        self.assertGreater(result['balances'][0], 0)
        self.assertEqual(result['balances'][1], 16.125)

    def test_similar_balances_wait_but_useful_gap_is_funded(self):
        f = self.f
        f.setup_rows([(128*M+64)/G, 16.125, .25, 128/1024])
        self.assertEqual(f.run_step([0])['changes'], [])
        f.setup_rows([128/1024, 16.125, .25, 128/1024])
        changes = f.run_step([0])['changes']
        self.assertEqual(changes, [dict(branch='disk3', delta_kib=-64*M),
                                   dict(branch='disk1', delta_kib=64*M)])
        self.assertEqual(f.balances()[0], 192/1024)
        self.assertEqual(f.balances()[2], 192/1024)

    def test_exhausted_branch_is_rescued(self):
        f = self.f
        for left in (0, 1, 63):
            with self.subTest(kib=left):
                f.setup_rows([left/G, 16.125, .25, .25])
                f.run_step()
                self.assertGreater(f.balances()[0], .1)
                self.assertEqual(f.balances()[1], 16.125)

    def test_last_aligned_credit_can_still_be_shared(self):
        f = self.f
        # The last branch is also writing and cannot lend. Keep the pool
        # above the append-only band so this exercises the rescue fallback.
        f.setup_rows([0, 16.125, 128/G, .5])
        f.run_step([3])
        self.assertEqual(f.balances()[0], 64/G)
        self.assertEqual(f.balances()[2], 64/G)

    def test_active_donors_and_physical_limits_remain_protected(self):
        f = self.f
        f.setup_rows([0, 16.125, .25, .25])
        self.assertEqual(f.run_step([2, 3])['changes'], [])
        row = f.rows[0]
        row['free_kib'] = events.size(f.config['branches'][0]['reserve'])
        self.assertEqual(f.run_step()['changes'], [])

    def test_rescue_recovers_after_each_quota_change(self):
        f = self.f
        for stop in (1, 2):
            with self.subTest(stop=stop):
                f.setup_rows([128/1024, 16.125, .25, 128/1024])
                f.live.history.clear()
                f.live.fail = stop
                with self.assertRaises(InterruptedError):
                    f.run_step([0])
                self.assertTrue(f.journal.exists())
                f.live.fail = None
                sync.reconcile(f.live, f.journal, 0)
                self.assertLessEqual(max(f.live.history), 72*1024*G)
                self.assertEqual(sum(r['hard_kib'] for r in f.rows), 72*1024*G)
                self.assertFalse(f.journal.exists())
