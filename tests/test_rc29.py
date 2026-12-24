"""Candidate refills under writes inside and between quota transactions."""
from unittest.mock import Mock, patch
import unittest

import test_rc20
from mergerfs_quota import events, planner, sync

G = events.GIB


def scenario(*, offset=0, during_flush=False, continuous=False):
    f = test_rc20.Failover()
    f.setUp()
    try:
        f.setup_rows([1.5, 13, 1.125, 1.125])
        f.rows[-1]['free_kib'] += 3*G
        f.rows[0]['used_kib'] -= offset
        f.rows[0]['free_kib'] += offset
        f.live.require_enforcement = Mock()
        snapshots, records, fences = [], [], []
        flush = f.live.flush
        def consume(amount):
            f.rows[1]['used_kib'] += amount
            f.rows[1]['free_kib'] -= amount
        def fence(key):
            flush(key)
            fences.append(key)
            if during_flush and key == f.rows[1]['uuid'] and f.balances()[1] >= 16:
                consume(64)
        def wake(*args):
            snapshots.append([r['hard_kib'] for r in f.rows])
            assert sum(snapshots[-1]) == 72*1024*G
            assert all(0 < r['hard_kib'] and r['used_kib'] <= r['hard_kib'] for r in f.rows)
            # Flush-only case reproduces the review; continuous also writes
            # between transactions, so idle refilling cannot hide the issue.
            if continuous:
                consume(64)
            elif not during_flush:
                consume(64 if len(snapshots) % 2 else -64)
            return 'event' if len(snapshots) < 60 else None
        f.live.flush = fence
        with patch.object(events, 'wait_for_check', side_effect=wake), \
                patch.object(events, 'emit', side_effect=lambda **kw: records.append(kw)):
            events.watch(f.live, f.journal, G, 5, 6)
        assert not f.journal.exists()
        return dict(**records[-1], flush_calls=len(fences),
                    tail_changes=sum(snapshots[i] != snapshots[i-1] for i in range(20, 60)),
                    grant_kib=sum(max(0, c['delta_kib']) for r in records for c in r.get('changes', [])),
                    balances=f.balances())
    finally:
        f.doCleanups()


class CandidateBatching(unittest.TestCase):
    def test_flush_time_consumption_is_batched(self):
        result = scenario(during_flush=True)
        self.assertLessEqual(result['transfers'], 8)
        self.assertLessEqual(result['flush_calls'], 24)
        self.assertEqual(result['tail_changes'], 0)
        self.assertGreaterEqual(result['balances'][1], 16)

    def test_continuous_writes_inside_and_between_transactions(self):
        result = scenario(during_flush=True, continuous=True)
        self.assertLessEqual(result['transfers'], 8)
        self.assertEqual(result['tail_changes'], 0)
        self.assertGreaterEqual(result['balances'][1], 16)

    def test_adjacent_and_retry_boundaries(self):
        for offset in (-64, 0, 64, 384*1024-64, 384*1024, 384*1024+64):
            for during_flush in (False, True):
                with self.subTest(offset=offset, during_flush=during_flush):
                    result = scenario(offset=offset, during_flush=during_flush)
                    self.assertLessEqual(result['transfers'], 8)
                    self.assertEqual(result['tail_changes'], 0)

    def setUp(self):
        self.f = test_rc20.Failover()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.f.setup_rows([.5, 16-64/G, .125, .125])

    def test_headroom_is_retained_instead_of_immediately_recalled(self):
        f = self.f
        sync.reconcile(f.live, f.journal, 0, forecast=(None, G, G))
        candidate = f.rows[1]['hard_kib']
        for _ in range(12):
            f.run_step()
            self.assertEqual(f.rows[1]['hard_kib'], candidate)

    def test_refill_respects_physical_room_and_window(self):
        f = self.f
        row = f.rows[1]
        reserve = planner.size(f.config['branches'][1]['reserve'])
        row['free_kib'] = reserve + row['hard_kib'] - row['used_kib'] + 192
        for window, expected in ((64, 64), (128, 64), (G, 192)):
            with self.subTest(window=window):
                result = planner.forecast_plan(f.config, f.data, None, window, window)
                deltas = [r['delta_kib'] for r in result['branches']]
                self.assertEqual(deltas[1], expected)
                self.assertLessEqual(sum(max(0, d) for d in deltas), window)
                self.assertEqual(sum(deltas), 0)
                self.assertTrue(all(r['proposed_kib'] >= max(64, r['used_kib']) for r in result['branches']))

    def test_low_surplus_never_funds_extra_on_credit(self):
        f = self.f
        f.setup_rows([64/G, 16-64/G, 64/G, 64/G])
        result = planner.forecast_plan(f.config, f.data, None, G, G)
        self.assertEqual(result['branches'][1]['delta_kib'], 128)
        self.assertEqual(sum(r['delta_kib'] for r in result['branches']), 0)
        self.assertEqual(result['proposed_kib'], result['limit_kib'])

    def test_buffered_grant_recovers_after_each_quota_change(self):
        f = self.f
        initial = [.5, 16-64/G, .125, .125]
        for stop in (1, 2):
            with self.subTest(stop=stop):
                f.setup_rows(initial)
                f.live.history.clear()
                f.live.fail = stop
                with self.assertRaises(InterruptedError):
                    sync.reconcile(f.live, f.journal, 0, forecast=(None, G, G))
                self.assertTrue(f.journal.exists())
                f.live.fail = None
                self.assertTrue(sync.reconcile(f.live, f.journal, 0)['recovered'])
                self.assertLessEqual(max(f.live.history), 72*1024*G)
                self.assertEqual(sum(r['hard_kib'] for r in f.rows), 72*1024*G)
                self.assertFalse(f.journal.exists())
