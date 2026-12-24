"""Fixed limits: no automatic transfers, explicit offline writes and recovery."""
import copy
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from mergerfs_quota import demand, events, health, maintenance, planner, predict, sync
from mergerfs_quota.__main__ import main
from mergerfs_quota.initialize import initialize
from test_sync import Model

G = planner.size('1GiB')


class FixedTests(unittest.TestCase):
    def setUp(self):
        self.live = Model()
        self.live.require_enforcement = Mock()
        self.cfg, self.snap = self.live.config, self.live.data
        self.cfg.update(layout='project', allocation='fixed', limit='60GiB')
        self.snap.update(layout='project', minfreespace_bytes=16*G*1024, create_policy='mspmfs')
        self.rows = self.snap['branches']
        for b, r, cap in zip(self.cfg['branches'], self.rows, (10, 20, 30)):
            b.update(limit=f'{cap}GiB', reserve='1GiB')
            r.update(used_kib=G, hard_kib=cap*G, unit_kib=64, free_kib=100*G)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.j = self.base/'pending.json'

    def test_explicit_dynamic_is_backward_compatible(self):
        model = Model()
        original = planner.plan(model.config, model.data)
        model.config['allocation'] = 'dynamic'
        self.assertEqual(planner.plan(model.config, model.data), original)

    def test_fixed_config_is_complete_and_exact(self):
        planner.validate_config(self.cfg)
        mutations = [lambda c: c.update(allocation='auto'),
                     lambda c: c.update(layout='whole'),
                     lambda c: c.update(limit='61GiB'),
                     lambda c: c['branches'][0].pop('limit'),
                     lambda c: c['branches'][0].update(limit='0KiB'),
                     lambda c: c['branches'][0].update(limit='1KiB'),
                     lambda c: c['branches'][0].update(limit=f'{2**63}KiB'),
                     lambda c: c.update(allocation='dynamic')]
        for mutate in mutations:
            cfg = copy.deepcopy(self.cfg)
            mutate(cfg)
            with self.subTest(cfg=cfg), self.assertRaises(ValueError):
                planner.validate_config(cfg)

    def test_full_branch_is_not_funded_from_other_branches(self):
        self.rows[0]['used_kib'] = self.rows[0]['hard_kib']
        original = copy.deepcopy(self.snap)
        for _ in range(60):
            p = planner.plan(self.cfg, self.snap)
            self.assertEqual([r['delta_kib'] for r in p['branches']], [0, 0, 0])
            self.assertTrue(p['fixed_limits_match'])
        self.assertEqual(self.snap, original)
        self.assertFalse(self.live.history)

    def test_fixed_feasibility_is_per_branch(self):
        for field, value in [('used_kib', 11*G), ('free_kib', 2*G)]:
            snap = copy.deepcopy(self.snap)
            snap['branches'][0].update({field: value}, hard_kib=20*G)
            with self.subTest(field=field), self.assertRaises(ValueError):
                planner.plan(self.cfg, snap)
        self.cfg['branches'][0]['limit'] = f'{10*G+4}KiB'
        self.cfg['branches'][1]['limit'] = f'{20*G-4}KiB'
        with self.assertRaisesRegex(ValueError, 'unaligned'):
            planner.plan(self.cfg, self.snap)

    def test_automatic_entrypoints_reject_before_io(self):
        self.j.write_text('unfinished journal must not be touched')
        self.live.snapshot = Mock(side_effect=AssertionError('unexpected host query'))
        calls = [lambda: events.serve(self.cfg, G),
                 lambda: events.watch(self.live, self.j, G, 1, 2),
                 lambda: events.proposal(self.cfg, self.snap, G),
                 lambda: predict.serve(self.cfg, G, 100),
                 lambda: predict.watch(self.live, self.j, G, .1, lambda: False),
                 lambda: demand.serve(self.cfg, G),
                 lambda: sync.reconcile(self.live, self.j, 0),
                 lambda: sync.transaction(self.live, self.j, 0),
                 lambda: sync.recover(self.live, self.j, self.snap),
                 lambda: planner.demand_plan(self.cfg, self.snap, self.rows[0]['uuid'], G),
                 lambda: planner.forecast_plan(self.cfg, self.snap, None, G)]
        for call in calls:
            with self.assertRaisesRegex(ValueError, 'disabled for fixed'):
                call()
        self.assertEqual(self.j.read_text(), 'unfinished journal must not be touched')
        self.assertFalse(self.live.history)
        self.assertFalse(self.live.flushed)

    def test_cli_rejects_automatic_commands_before_opening_live(self):
        path = self.base/'fixed.json'
        path.write_text(json.dumps(self.cfg))
        with patch('mergerfs_quota.__main__.Live', side_effect=AssertionError('opened live')):
            for command in ('sync', 'events', 'predict', 'broker'):
                with redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(main([command, str(path), '--execute']), 2)
                self.assertIn('disabled for fixed', err.getvalue())
        self.assertFalse(self.live.history)

    def test_offline_preview_and_init(self):
        for row in self.rows:
            row['hard_kib'] = 0
        result = initialize(self.live)
        self.assertEqual(list(result['limits_kib'].values()), [10*G, 20*G, 30*G])
        self.assertFalse(self.live.history)
        initialize(self.live, self.j)
        self.assertEqual([r['hard_kib'] for r in self.rows], [10*G, 20*G, 30*G])
        self.assertFalse(self.j.exists())

    def test_init_and_resize_resume_each_write_boundary(self):
        for resize in (False, True):
            for cut in (1, 2, 3):
                live = copy.deepcopy(self.live)
                for row in live.data['branches']:
                    row['hard_kib'] = 20*G if resize else 0
                # All three limits change; one shrinks before two grow.
                for b, cap in zip(live.config['branches'], (8, 24, 28)):
                    b['limit'] = f'{cap}GiB'
                live.fail = cut
                with self.subTest(resize=resize, cut=cut), self.assertRaises(InterruptedError):
                    initialize(live, self.j, resize=resize)
                result = initialize(live, self.j, resize=resize)
                self.assertTrue(result['resumed'])
                self.assertFalse(self.j.exists())
                self.assertLessEqual(max(live.history), 60*G)
                self.assertEqual([r['hard_kib'] for r in live.data['branches']], [8*G,24*G,28*G])

    def test_resize_flush_failure_and_resume(self):
        self.cfg['branches'][0]['limit'] = '8GiB'
        self.cfg['branches'][2]['limit'] = '32GiB'
        for fail_at in (1, 2):
            live = copy.deepcopy(self.live)
            calls = []
            def flush(key):
                calls.append(key)
                if len(calls) == fail_at:
                    raise OSError('flush failure')
            live.flush = flush
            with self.assertRaises(OSError):
                initialize(live, self.j, resize=True)
            self.assertTrue(self.j.exists())
            live.flush = Mock()
            self.assertTrue(initialize(live, self.j, resize=True)['resumed'])
            self.assertFalse(self.j.exists())

    def test_journal_conflicts_are_preserved(self):
        self.rows[0]['hard_kib'], self.rows[2]['hard_kib'] = 12*G, 28*G
        self.live.fail = 1
        with self.assertRaises(InterruptedError):
            initialize(self.live, self.j, resize=True)
        saved = json.loads(self.j.read_text())
        keys = list(saved['target'])
        saved['target'][keys[0]] += G
        saved['target'][keys[2]] -= G
        self.j.write_text(json.dumps(saved))
        before = self.j.read_bytes()
        with self.assertRaisesRegex(ValueError, 'configured fixed limits'):
            initialize(self.live, self.j, resize=True)
        self.assertEqual(self.j.read_bytes(), before)

    def test_old_dynamic_journal_prevents_mode_switch(self):
        dynamic = copy.deepcopy(self.cfg)
        dynamic.pop('allocation')
        for b in dynamic['branches']:
            b.pop('limit')
        quotas = {r['uuid']: r['hard_kib'] for r in self.rows}
        self.j.write_text(json.dumps(dict(config=dynamic, before=quotas, after=quotas)))
        before = self.j.read_bytes()
        with self.assertRaisesRegex(ValueError, 'conflicting pending'):
            initialize(self.live, self.j, resize=True)
        self.assertEqual(self.j.read_bytes(), before)
        self.assertFalse(self.live.history)

    def health(self):
        st = Mock(f_blocks=60*G, f_frsize=1024,
                  f_bavail=60*G-sum(r['used_kib'] for r in self.rows))
        with patch('os.statvfs', return_value=st), \
                patch('mergerfs_quota.health.pending_transaction', return_value=False):
            return health.check(self.live)

    def test_same_total_drift_is_visible_and_blocks_export(self):
        self.rows[0]['hard_kib'] += G
        self.rows[2]['hard_kib'] -= G
        state = planner.inspect(self.cfg, self.snap)
        self.assertFalse(state['fixed_limits_match'])
        result = self.health()
        self.assertEqual(result['alerts'], ['drive1:fixed_limit_mismatch', 'drive3:fixed_limit_mismatch'])
        self.assertEqual(health.export_blockers(result, True), result['alerts'])
        self.live.paths = {}
        with self.assertRaisesRegex(ValueError, 'differ from live'):
            maintenance.maintain(self.live, 'balance')
        with self.assertRaisesRegex(ValueError, 'differ from live'):
            maintenance.detach_empty(self.live, 'drive1')

    def test_file_maintenance_accepts_matching_fixed_limits(self):
        import test_maintenance
        fixture = test_maintenance.MaintenanceTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        live = fixture.live
        snap = live.snapshot()
        live.config.update(layout='project', allocation='fixed')
        snap['layout'] = 'project'
        for b, row in zip(live.config['branches'], snap['branches']):
            b['limit'] = f"{row['hard_kib']}KiB"
        before = copy.deepcopy(snap)
        (fixture.a/'sample').write_bytes(b'fixed maintenance preview')
        for mode in ('balance','dedup','remove-path'):
            result = maintenance.maintain(live,mode,source='drive1' if mode=='remove-path' else None)
            self.assertTrue(result['dry_run'])
        self.assertEqual(snap, before)
        self.assertTrue((fixture.a/'sample').exists())

    def test_no_candidate_is_fixed_pressure_not_dynamic_rebuild(self):
        for r in self.rows:
            r['used_kib'] = r['hard_kib'] - 8*G
        result = self.health()
        self.assertEqual(result['create']['blocked_reason'], 'fixed_quota_split')
        self.assertIn('fixed_quota_split', result['alerts'])
        self.assertEqual(health.export_blockers(result, True), [])
        self.assertTrue(health.export_blockers(result, False))
        self.assertEqual([r['delta_kib'] for r in planner.plan(self.cfg,self.snap)['branches']], [0,0,0])

    def test_status_cli_exposes_configured_limits(self):
        config, snapshot = self.base/'cfg.json', self.base/'snapshot.json'
        config.write_text(json.dumps(self.cfg))
        snapshot.write_text(json.dumps(self.snap))
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(['status', str(config), '--snapshot', str(snapshot), '--json']), 0)
        self.assertTrue(json.loads(out.getvalue())['fixed_limits_match'])


if __name__ == '__main__':
    unittest.main()
