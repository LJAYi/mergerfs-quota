"""Concurrency, recovery and validation boundaries for phase-based syncfs."""
from contextlib import ExitStack
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from mergerfs_quota.live import Live
from mergerfs_quota.sync import reconcile
from test_sync import Model


class ParallelModel(Model):
    flush_many = Live.flush_many

    def __init__(self):
        super().__init__()
        self._workers = None
        self.stack = ExitStack()
        self.config["limit"] = "3072KiB"
        self.rows = self.data["branches"]
        for b, r in zip(self.config["branches"], self.rows):
            b["reserve"] = "64KiB"
            r.update(unit_kib=64, used_kib=128, hard_kib=1024, free_kib=4096)
        self.keys = [r["uuid"] for r in self.rows]


class PhaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.journal = Path(tmp.name) / "pending.json"
        self.live = ParallelModel()
        self.addCleanup(self.live.stack.close)
        self.a, self.b, self.c = self.live.keys

    def move(self, *, multi_donor=False):
        targets = (768, 768, 1536) if multi_donor else (512, 1280, 1280)
        return reconcile(self.live, self.journal, 0,
                         forecast=(dict(zip(self.live.keys, targets)), 2048, 512))

    def test_parallel_shrink_then_single_growth(self):
        rendezvous = threading.Barrier(2, timeout=3)
        finished = set()
        def flush(k):
            self.assertTrue(self.journal.exists())
            if k != self.c:
                self.assertEqual(self.live.history, [2816, 2560])
                rendezvous.wait()
            else:
                self.assertEqual(finished, {self.a, self.b})
                self.assertEqual(self.live.history[-1], 3072)
            finished.add(k)
        self.live.flush = flush
        self.move(multi_donor=True)
        self.assertEqual(finished, set(self.live.keys))
        self.assertFalse(self.journal.exists())

    def test_donor_failure_joins_siblings_and_blocks_growth(self):
        rendezvous = threading.Barrier(2, timeout=3)
        finished = threading.Event()
        def flush(k):
            rendezvous.wait()
            if k == self.a:
                raise OSError("donor")
            finished.set()
        with patch.object(self.live, "flush", flush), self.assertRaisesRegex(OSError, "donor"):
            self.move(multi_donor=True)
        self.assertTrue(finished.is_set())
        self.assertTrue(self.journal.exists())
        self.assertEqual(self.live.history, [2816, 2560])
        self.assertTrue(reconcile(self.live, self.journal, 0)["recovered"])
        self.assertEqual([r["hard_kib"] for r in self.live.rows], [1024]*3)

    def test_growth_flush_failure_requires_full_recovery_fence(self):
        def flush(k):
            if k == self.b:
                raise OSError("recipient")
        with patch.object(self.live, "flush", flush), self.assertRaisesRegex(OSError, "recipient"):
            self.move()
        self.assertTrue(self.journal.exists())
        self.assertEqual(self.live.history, [2560, 2816, 3072])
        workers = self.live._workers
        self.assertTrue(reconcile(self.live, self.journal, 0)["recovered"])
        self.assertIs(workers, self.live._workers)
        self.assertCountEqual([k for k, _ in self.live.flushed], self.live.keys)
        self.assertFalse(self.journal.exists())

    def test_one_to_one_never_starts_workers(self):
        target = dict(zip(self.live.keys, (768, 1280, 1024)))
        reconcile(self.live, self.journal, 0, forecast=(target, 2048, 256))
        self.assertEqual(self.live.flushed, [(self.a, 1), (self.b, 2)])
        self.assertIsNone(self.live._workers)

    def test_recovery_flush_error_keeps_original_intent(self):
        self.live.fail = 2
        with self.assertRaises(InterruptedError):
            self.move(multi_donor=True)
        intent = self.journal.read_bytes()
        with patch.object(self.live, "flush", side_effect=OSError("recheck")):
            with self.assertRaisesRegex(OSError, "recheck"):
                reconcile(self.live, self.journal, 0)
        self.assertEqual(self.journal.read_bytes(), intent)
        self.assertEqual(self.live.history, [2816, 2560])
        self.assertTrue(reconcile(self.live, self.journal, 0)["recovered"])
        self.assertEqual(self.live.history[-1], 3072)

    def test_submit_failure_waits_for_accepted_work(self):
        self.live._workers = Mock()
        accepted = Mock()
        self.live._workers.submit.side_effect = [accepted, RuntimeError("submit")]
        with patch("mergerfs_quota.live.wait") as wait:
            with self.assertRaisesRegex(RuntimeError, "submit"):
                self.move(multi_donor=True)
        wait.assert_called_once_with([accepted])
        self.assertTrue(self.journal.exists())
        self.assertEqual(self.live.history, [2816, 2560])

    def test_foreign_change_between_increases(self):
        change = self.live.change
        def alter(*args):
            change(*args)
            if len(self.live.history) == 2:
                self.live.rows[0]["hard_kib"] += 64
        self.live.change = alter
        with self.assertRaisesRegex(ValueError, "concurrent"):
            self.move()
        self.assertEqual(self.live.history, [2560, 2816])
        self.assertTrue(self.journal.exists())
        with self.assertRaisesRegex(ValueError, "conflicts"):
            reconcile(self.live, self.journal, 0)

    def test_reserve_lost_on_donor_stops_growth(self):
        self.live.flush = lambda k: self.live.rows[0].update(free_kib=384)
        with self.assertRaisesRegex(ValueError, "reserve"):
            self.move()
        self.assertEqual(self.live.history, [2560])
        self.assertTrue(self.journal.exists())

    def test_reserve_lost_while_flushing_growth(self):
        def flush(k):
            if k == self.b:
                self.live.rows[1].update(free_kib=1152)
        self.live.flush = flush
        with self.assertRaisesRegex(ValueError, "reserve"):
            self.move()
        self.assertEqual(self.live.history[-1], 3072)
        self.assertTrue(self.journal.exists())

    def test_snapshot_pool_change_after_per_device_checks(self):
        live = Mock(config=self.live.config, project=42, roots=self.live.keys)
        live.verify_pool.side_effect = [None, ValueError("branch changed")]
        with self.assertRaisesRegex(ValueError, "branch changed"):
            Live.snapshot(live)
        self.assertEqual(live.row.call_count, 3)
        self.assertEqual(live.verify_pool.call_count, 2)
