"""Boundary churn regression and strict crash-evidence phase checks."""
import copy
import importlib.util
from pathlib import Path
import unittest

import test_rc20
from mergerfs_quota import events, planner

G = events.GIB
M = 1024
ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('replay_rc25', ROOT/'tools/replay_rc25.py')
replay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(replay)


class Hysteresis(unittest.TestCase):
    def setUp(self):
        self.f = test_rc20.Failover()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.f.setup_rows([.125, 16, .125, .125])
        self.f.rows[-1]['free_kib'] += 3*G

    def consume(self, amount):
        self.f.rows[0]['used_kib'] += amount
        self.f.rows[0]['free_kib'] -= amount

    def settle(self):
        count = moved = 0
        for _ in range(64):
            result = self.f.run_step()
            if not result or not result['changes']:
                self.assertFalse(self.f.journal.exists())
                self.assertEqual(sum(r['hard_kib'] for r in self.f.rows), 72*1024*G)
                return count, moved
            count += 1
            moved += sum(max(0, c['delta_kib']) for c in result['changes'])
        self.fail('quota transfers failed to settle')

    def test_tiny_allocate_delete_stops_repeated_transfers(self):
        self.assertEqual(self.settle(), (0, 0))
        self.consume(64)
        self.assertEqual(self.settle(), (3, 3*G))
        self.consume(-64)
        self.assertEqual(self.settle(), (0, 0))
        for _ in range(20):
            self.consume(64)
            self.assertEqual(self.settle(), (0, 0))
            self.consume(-64)
            self.assertEqual(self.settle(), (0, 0))
        self.assertGreater(min(self.f.balances()), 0)

    def test_release_threshold_restores_candidate_without_churn(self):
        self.consume(64)
        self.settle()
        self.consume(-(384*M + 64))
        self.assertFalse(planner.append_priority(planner.bounds(self.f.config, self.f.data)))
        self.assertGreater(self.settle()[0], 0)
        self.assertGreaterEqual(max(self.f.balances()), 16)
        for _ in range(10):
            self.consume(64)
            self.assertEqual(self.settle(), (0, 0))
            self.consume(-64)
            self.assertEqual(self.settle(), (0, 0))

    def test_candidate_is_the_latch_in_upper_band(self):
        for offset, with_candidate, without_candidate in (
                (384*M-64, True, True), (384*M, False, True),
                (768*M-64, False, True), (768*M, False, False)):
            for balances, expected in (
                    ([offset/G, 16, 0, 0], with_candidate),
                    ([4, 4, 4, 4+offset/G], without_candidate)):
                with self.subTest(offset=offset, balances=balances):
                    self.f.setup_rows(balances)
                    self.f.rows[-1]['free_kib'] += 3*G
                    state = planner.bounds(self.f.config, self.f.data)
                    self.assertEqual(planner.append_priority(state), expected)
                    # A fresh process derives exactly the same decision.
                    fresh = copy.deepcopy(self.f.data)
                    self.assertEqual(events.proposal(self.f.config, fresh, G),
                                     events.proposal(self.f.config, self.f.data, G))

    def test_zero_gate_and_single_branch_have_no_hysteresis_band(self):
        state = planner.bounds(self.f.config, self.f.data)
        state['minfreespace_kib'] = 0
        self.assertFalse(planner.append_priority(state))
        state['minfreespace_kib'] = 16*G
        state['branches'] = state['branches'][:1]
        self.assertFalse(planner.append_priority(state))


class CutEvidence(unittest.TestCase):
    def records(self):
        keys = ['disk1', 'disk2', 'disk3', 'disk4']
        before_caps = dict.fromkeys(keys, 18*G)
        after_caps = {k: 18*G + delta*M for k, delta in zip(keys, (256, -192, -64, 0))}
        pending = dict(config=dict(branches=[dict(uuid=k) for k in keys]),
                       before=before_caps, after=after_caps, window_kib=256*M)
        initial = dict(mode='status', boot='old', pending=None,
                       counters=[[18*G-256*M, 18*G] for _ in keys])
        paused = dict(armed=True, boot='old', pending=pending,
                      counters=[[u, after_caps[k]] for k, (u, h) in zip(keys, initial['counters'])])
        paused['counters'][0][0] += 40*M
        before = copy.deepcopy(paused)
        before.pop('armed')
        before['mode'] = 'status'
        before['counters'][0][0] += 280*M
        pre = dict(copy.deepcopy(before), boot='new')
        final = dict(copy.deepcopy(pre), pending=None)
        armed = [initial, dict(ready=True), paused]
        after = [pre, dict(reason='recovery', recovered=True), dict(ready=True),
                 dict(blockers=[]), final]
        return armed, before, after

    def test_complete_phases(self):
        replay.validate_cut_phases(*self.records())

    def test_missing_duplicated_or_reordered_phase_is_rejected(self):
        for phase in ('initial', 'ready', 'armed', 'pre', 'recovery', 'post_ready', 'export'):
            for duplicate in (False, True):
                with self.subTest(phase=phase, duplicate=duplicate):
                    armed, before, after = self.records()
                    sequence, index = ((armed, ('initial', 'ready', 'armed').index(phase))
                                       if phase in ('initial', 'ready', 'armed') else
                                       (after, ('pre', 'recovery', 'post_ready', 'export').index(phase)))
                    if duplicate:
                        sequence.append(copy.deepcopy(sequence[index]))
                    else:
                        sequence.pop(index)
                    with self.assertRaises(AssertionError):
                        replay.validate_cut_phases(armed, before, after)
        for first, second in ((0, 1), (1, 2), (2, 3), (3, 4)):
            armed, before, after = self.records()
            after[first], after[second] = after[second], after[first]
            with self.assertRaises(AssertionError):
                replay.validate_cut_phases(armed, before, after)

    def test_changed_recovery_snapshot_is_rejected(self):
        for field in ('used', 'hard', 'pending', 'boot', 'final_boot', 'armed_pending'):
            with self.subTest(field=field):
                armed, before, after = self.records()
                if field in ('used', 'hard'):
                    after[0]['counters'][0][field == 'hard'] += 64
                elif field == 'pending':
                    after[0]['pending']['window_kib'] += 64
                elif field == 'boot':
                    after[0]['boot'] = 'old'
                elif field == 'final_boot':
                    after[-1]['boot'] = 'other'
                else:
                    armed[-1]['pending']['window_kib'] += 64
                with self.assertRaises(AssertionError):
                    replay.validate_cut_phases(armed, before, after)
