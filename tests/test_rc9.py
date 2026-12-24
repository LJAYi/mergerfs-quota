"""Bounded transfer handoff and crash consistency without FUSE."""
import contextlib
import io
from itertools import product
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from mergerfs_quota import sync
from mergerfs_quota.__main__ import main
from mergerfs_quota.health import check
from test_rc8 import ParallelModel


class PipelineTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.journal = Path(tmp.name) / "pending.json"
        self.live = ParallelModel()
        self.addCleanup(self.live.stack.close)
        self.a, self.b, self.c = self.live.keys
        self.mid = self.target(768, 1152, 1152)
        self.end = self.target(512, 1408, 1152)
        self.phases = []
        original = self.live.flush_many

        def flush(keys):
            self.phases.append(set(keys))
            original(keys)
        self.live.flush_many = flush

    def target(self, *values):
        return dict(zip(self.live.keys, values))

    def limits(self):
        return {r["uuid"]: r["hard_kib"] for r in self.live.rows}

    def run_pair(self):
        return sync.reconcile(self.live, self.journal, 0, forecast=(self.mid, 2048, 256),
                              follow=Mock(side_effect=[(self.end, 2048), None]))

    def test_shared_fence_and_terminal_flush(self):
        result = self.run_pair()
        self.assertEqual(self.phases, [{self.a}, set(self.live.keys), {self.b}])
        self.assertEqual(len(result["pipelined"]), 1)
        self.assertEqual(self.limits(), self.end)
        self.assertEqual(self.live.history, [2816, 2944, 3072, 2816, 3072])
        self.assertFalse(self.journal.exists())

    def test_reverse_direction_drains_first(self):
        self.end = self.target(1024, 1024, 1024)
        self.assertNotIn("pipelined", self.run_pair())
        self.assertEqual(self.phases, [{self.a}, {self.b, self.c}])
        self.assertEqual(self.limits(), self.mid)

    def test_shared_fence_failure_blocks_second_growth(self):
        flush = self.live.flush
        def fail(key):
            if key == self.c:
                raise OSError("shared fence")
            flush(key)
        with patch.object(self.live, "flush", fail), self.assertRaisesRegex(OSError, "shared"):
            self.run_pair()
        self.assertEqual(self.limits(), self.target(512, 1152, 1152))
        self.assertTrue(self.journal.exists())
        sync.reconcile(self.live, self.journal, 0)
        self.assertEqual(self.limits(), self.mid)
        self.assertIn(self.c, self.phases[2])

    def test_all_durable_subsets_of_shared_fence(self):
        self.live.fail = 4
        with self.assertRaises(InterruptedError):
            self.run_pair()
        intent = self.journal.read_bytes()
        self.assertNotIn("before", json.loads(intent))
        for values in product((512, 768), (1024, 1152), (1024, 1152)):
            with self.subTest(values=values):
                self.journal.write_bytes(intent)
                for row, hard in zip(self.live.rows, values):
                    row["hard_kib"] = hard
                self.phases.clear()
                out = sync.reconcile(self.live, self.journal, 0)
                self.assertTrue(out["recovered"])
                self.assertEqual(self.phases[0], set(self.live.keys))
                self.assertEqual(self.limits(), self.mid)
                self.assertFalse(self.journal.exists())
                self.assertLessEqual(max(self.live.history), 3072)

    def test_growth_cannot_precede_missing_prior_credit(self):
        self.live.fail = 5
        with self.assertRaises(InterruptedError):
            self.run_pair()
        self.live.rows[2]["hard_kib"] = 1024
        with self.assertRaisesRegex(ValueError, "out-of-order"):
            sync.reconcile(self.live, self.journal, 0)
        self.assertTrue(self.journal.exists())
        self.live.rows[2]["hard_kib"] = 1152
        sync.reconcile(self.live, self.journal, 0)
        self.assertEqual(self.limits(), self.end)

    def test_invalid_handoff_refuses_mutation(self):
        self.live.fail = 4
        with self.assertRaises(InterruptedError):
            self.run_pair()
        old = json.loads(self.journal.read_text())
        for bad in ({}, {self.a: 512}, {self.c: 1152}, {self.c: 64},
                    {self.b: 1025}, {"unknown": 64}, {self.b: True}):
            self.journal.write_text(json.dumps(dict(old, prior=bad)))
            with self.assertRaises(ValueError):
                sync.reconcile(self.live, self.journal, 0)
        self.assertEqual(len(self.live.history), 4)

    def test_failed_journal_replace_preserves_first_intent(self):
        replace = sync.os.replace
        def second(tmp, path):
            if path.exists():
                raise OSError("replace")
            replace(tmp, path)
        with patch.object(sync.os, "replace", second), self.assertRaisesRegex(OSError, "replace"):
            self.run_pair()
        self.assertEqual(self.limits(), self.mid)
        self.assertIn("before", json.loads(self.journal.read_text()))
        self.assertEqual(list(self.journal.parent.iterdir()), [self.journal])
        sync.reconcile(self.live, self.journal, 0)
        self.assertEqual(self.limits(), self.mid)

    def test_bounded_chain(self):
        plans = [self.target(1024 - 64*i, 1024 + 64*i, 1024) for i in range(1, 10)]
        follow = Mock(side_effect=[(p, 2048) for p in plans[1:]])
        out = sync.reconcile(self.live, self.journal, 0, forecast=(plans[0], 2048, 64),
                             follow=follow)
        self.assertEqual(len(out["pipelined"]), 7)
        self.assertEqual(follow.call_count, 7)
        self.assertEqual(self.limits(), plans[7])
        self.assertEqual(len(self.phases), 9)
        self.assertFalse(self.journal.exists())

    def test_pending_journal_even_with_matching_total(self):
        self.live.require_enforcement = Mock()
        self.live.fail = 5
        with self.assertRaises(InterruptedError):
            self.run_pair()
        stats = Mock(f_blocks=3072, f_frsize=1024, f_bavail=2688)
        with patch("mergerfs_quota.live.STATE", self.journal.parent), patch("os.statvfs", return_value=stats):
            self.assertEqual(check(self.live)["alerts"], ["pending_quota_transaction"])
            sync.reconcile(self.live, self.journal, 0)
            self.assertFalse(check(self.live)["alerts"])

    def test_option_is_predict_only(self):
        for cmd in ("sync", "check", "broker"):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                main([cmd, "example.json", "--execute", "--pipeline"])
