"""Interleave writes with individual quota transactions, not settled plans."""
from unittest.mock import Mock, patch
import unittest

import test_rc20
from mergerfs_quota import events, planner, sync

G = events.GIB


class CreateRebuild(unittest.TestCase):
    def setUp(self):
        self.f = test_rc20.Failover()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.f.setup_rows([1.5, 13, 1.125, 1.125])
        self.f.rows[-1]['free_kib'] += 3*G
        self.history = events.TransferHistory(self.f.config)
        self.level = 0

    def consume(self, amount):
        self.f.rows[0]['used_kib'] += amount
        self.f.rows[0]['free_kib'] -= amount

    def step(self):
        f, h = self.f, self.history
        last = h.observe(f.data)
        self.level, delay, request = events.proposal(
            f.config, f.data, G, self.level, last_used=last, credited=h.credited,
            lent=h.lent, redirects=h.redirects, create_history=h)
        result = sync.reconcile(f.live, f.journal, 0, forecast=request) if request else dict(changes=[])
        if result['changes']:
            h.applied(result['changes'], result.get('redirects', ()))
        self.assertEqual(sum(r['hard_kib'] for r in f.rows), 72*1024*G)
        self.assertTrue(all(r['used_kib'] <= r['hard_kib'] for r in f.rows))
        self.assertFalse(f.journal.exists())
        return result['changes']

    def test_interleaved_exit_boundary_finishes_rebuild(self):
        changes = []
        candidates = []
        for i in range(40):
            changes.append(self.step())
            candidates.append(max(self.f.balances()) >= 16)
            self.consume(64 if i % 2 == 0 else -64)
        self.assertTrue(any(candidates[:8]))
        self.assertTrue(all(candidates[8:]))
        self.assertLessEqual(sum(bool(c) for c in changes), 8)
        self.assertFalse(any(changes[20:]))

    def test_real_watch_uses_rebuild_phase(self):
        f = self.f
        f.live.require_enforcement = Mock()
        snapshots = []
        def wake(*args):
            snapshots.append(f.balances())
            self.consume(64 if len(snapshots) % 2 else -64)
            return 'event' if len(snapshots) < 40 else None
        with patch.object(events, 'wait_for_check', side_effect=wake), \
                patch.object(events, 'emit') as emitted:
            events.watch(f.live, f.journal, G, 5, 6)
        self.assertTrue(all(max(values) >= 16 for values in snapshots[8:]))
        final = emitted.call_args.kwargs
        self.assertEqual(final['checks'], 40)
        self.assertLessEqual(final['transfers'], 8)
        self.assertEqual(sum(r['hard_kib'] for r in f.rows), 72*1024*G)
        self.assertFalse(f.journal.exists())

    def test_below_lower_threshold_aborts_rebuild(self):
        self.step()
        self.assertTrue(self.history.rebuilding)
        self.consume(384*1024 + 64)
        self.step()
        self.assertFalse(self.history.rebuilding)
        self.assertGreater(self.f.balances()[0], 0)
        self.consume(-64)
        self.step()
        self.assertFalse(self.history.rebuilding)

    def test_gate_change_resets_old_hint(self):
        self.step()
        self.assertTrue(self.history.rebuilding)
        self.f.data['minfreespace_bytes'] += 128*1024**2
        state = planner.bounds(self.f.config, self.f.data)
        self.assertFalse(self.history.update_create_phase(state))
        self.assertTrue(planner.append_priority(state))

    def test_no_physical_candidate_clears_rebuild(self):
        self.step()
        self.assertTrue(self.history.rebuilding)
        for row, branch in zip(self.f.rows, self.f.config['branches']):
            row['free_kib'] = planner.size(branch['reserve']) + 15*G
        state = planner.bounds(self.f.config, self.f.data)
        self.assertEqual(state['create']['blocked_reason'], 'no_branch_room_after_reserves')
        self.assertFalse(self.history.update_create_phase(state))

    def test_restart_drops_hint_without_touching_accounting(self):
        self.step()
        self.consume(64)
        self.assertTrue(self.history.rebuilding)
        self.history = events.TransferHistory(self.f.config)
        self.assertFalse(self.history.rebuilding)
        for _ in range(20):
            self.step()
        self.assertGreater(min(self.f.balances()), 0)
