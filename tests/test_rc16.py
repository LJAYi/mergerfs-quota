"""Offline checks of sampling and refusal evidence, without mounting a pool."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from summarize_rc16 import LIMIT, recovery, stats


class EvidenceTests(unittest.TestCase):
    def test_separate_client_and_pool(self):
        rows = [[t, LIMIT-d, 1, t+1, LIMIT, 0, t+2] for t, d in
                enumerate([0, 1, 1, 0, 1, -1, 0])]
        client, pool = stats(rows, 1), stats(rows, 4)
        self.assertEqual((client["low"],client["high"],client["low_runs"]), (3,1,2))
        self.assertEqual(pool["low"], 0)
        self.assertEqual(pool["zero_available"], len(rows))

    def test_single_sample_is_not_an_interval(self):
        rows = [[t, LIMIT-1, 0, t, LIMIT, 0, t] for t in [0,5_000_000]]
        self.assertEqual(stats(rows,1)["longest_low_span_ms"], 5)
        self.assertEqual(stats(rows[:1],1)["longest_low_span_ms"], 0)

    def test_reject_whole_block_retry_after_partial_write(self):
        mib = 1024**2
        failure = dict(index=0, ack_bytes=mib, client_before_remount=2*mib,
                       client_after_remount=mib+1024, backing_bytes=mib+1024,
                       unconfirmed_bytes=1024, target_blocks=2, resumed_bytes=mib-1024)
        trial = dict(verified_files=4, case="near", results=[[0,122]],
                     failures=[failure], before=[mib//4]*4)
        with TemporaryDirectory() as work:
            path = Path(work)/"trial.jsonl"
            path.write_text(json.dumps(trial))
            self.assertEqual(recovery(path)["partial"], 1)
            failure["resumed_bytes"] = mib
            path.write_text(json.dumps(trial))
            with self.assertRaises(AssertionError):
                recovery(path)
