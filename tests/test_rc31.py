"""Sustained low-balance writes must amortize rescue fences without overspending."""
import itertools
import unittest
from unittest.mock import Mock, patch

import test_rc20
from mergerfs_quota import events

G = events.GIB
M = 1024


def mixed(*, pair=(0, 2), burst=M, during_flush=False):
    f = test_rc20.Failover()
    f.setUp()
    try:
        f.setup_rows([.25, 16.125, .25, .25])
        f.rows[-1]['free_kib'] += 3*G
        f.live.require_enforcement = Mock()
        records, remaining, checks = [], {i: 320*M for i in pair}, []
        low = [r['hard_kib'] - r['used_kib'] for r in f.rows]

        def consume(amount):
            for i in pair:
                row = f.rows[i]
                take = min(amount, remaining[i])
                if row['used_kib'] + take > row['hard_kib']:
                    raise AssertionError('simulated write would exceed quota')
                row['used_kib'] += take
                row['free_kib'] -= take
                remaining[i] -= take
                low[i] = min(low[i], row['hard_kib'] - row['used_kib'])

        flush = f.live.flush
        def fence(key):
            flush(key)
            if during_flush:
                consume(64)
        f.live.flush = fence

        def wake(*args):
            checks.append(True)
            assert len(checks) < 12000
            assert sum(r['hard_kib'] for r in f.rows) == 72*1024*G
            if not any(remaining.values()):
                return None
            consume(burst)
            return 'event'

        with patch.object(events, 'wait_for_check', side_effect=wake), \
                patch.object(events, 'emit', side_effect=lambda **kw: records.append(kw)):
            events.watch(f.live, f.journal, G, 5, 6)
        assert not f.journal.exists()
        grants = [sum(max(0, c['delta_kib']) for c in r['changes'])
                  for r in records if r.get('changes')]
        return dict(transfers=len(grants), grants_kib=grants,
                    fences=len(f.live.flushed), minimum_balance_kib=low,
                    final_balances=f.balances())
    finally:
        f.doCleanups()


class SustainedRescue(unittest.TestCase):
    def test_real_trial_shape_batches_small_rescues(self):
        result = mixed()
        self.assertLessEqual(result['transfers'], 8)
        self.assertTrue(all(n >= 32*M for n in result['grants_kib']))
        self.assertLessEqual(result['fences'], 32)

    def test_each_pair_and_writes_during_persistence(self):
        for pair in itertools.combinations((0, 2, 3), 2):
            for burst in (64, M, 16*M):
                with self.subTest(pair=pair, burst=burst):
                    result = mixed(pair=pair, burst=burst, during_flush=True)
                    self.assertLessEqual(result['transfers'], 9)
                    self.assertGreater(min(result['minimum_balance_kib']), 0)

    def test_cluster_scale_rescue_and_physical_cap(self):
        f = test_rc20.Failover()
        f.setUp()
        self.addCleanup(f.doCleanups)
        for donor in (128, 192, 256, 512, 1024):
            with self.subTest(donor_kib=donor):
                f.setup_rows([0, 16.125, donor/G, .5])
                f.run_step([3])
                self.assertGreaterEqual(f.balances()[0]*G, 64)
                self.assertGreaterEqual(f.balances()[2]*G, 64)
        f.setup_rows([0, 16.125, .25, .25])
        r = f.rows[0]
        reserve = events.size(f.config['branches'][0]['reserve'])
        r['free_kib'] = reserve + 64
        f.run_step()
        self.assertEqual(f.balances()[0]*G, 64)

    def test_small_chunk_does_not_erase_relative_hysteresis(self):
        f = test_rc20.Failover()
        f.setUp()
        self.addCleanup(f.doCleanups)
        # At the gate exactly: extra headroom on this candidate would be
        # ordinary supply for a 64 KiB window, bypassing the rescue path.
        f.setup_rows([(256*M-128)/G, 16, .25, .25])
        last = {r['uuid']: r['used_kib']-(64 if i==0 else 0)
                for i,r in enumerate(f.rows)}
        from mergerfs_quota import sync
        request = events.proposal(f.config,f.data,64,last_used=last)[2]
        if request:
            self.assertEqual(sync.reconcile(f.live,f.journal,0,forecast=request)['changes'], [])
