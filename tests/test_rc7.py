"""Deterministic regressions for the RC6 review, independent of FUSE speed."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

from mergerfs_quota.health import check
from mergerfs_quota.live import Live, Record
from mergerfs_quota.planner import forecast_plan
from mergerfs_quota.predict import Forecast, transfer_window
from mergerfs_quota.sync import reconcile
from test_sync import Model


class Replay:
    def __init__(self):
        self.keys = [str(UUID(int=i)) for i in range(1, 5)]
        self.config = dict(limit="72MiB", pool="/pool", directory="data", project_id=1,
                           branches=[dict(name=k, uuid=k, reserve="1MiB") for k in self.keys])
        self.rows = {k: (320, 18432, 5) for k in self.keys}
        self.forecast = Forecast(self.rows, 64, 2**20)
        self.window = transfer_window(73728, 64, 2**20)
        self.moves = self.flushes = 0

    def slack(self):
        return [h-u for u, h, _ in self.rows.values()]

    def tick(self, growth=(0, 0, 0, 0), *, create=False, elapsed=.002):
        # The daemon supplies a fresh immutable-in-practice snapshot per tick.
        self.rows = self.rows.copy()
        for k, amount in zip(self.keys, growth):
            u, h, n = self.rows[k]
            if u + amount > h:
                raise AssertionError(f"premature refusal on {k}: {self.slack()}")
            self.rows[k] = (u+amount, h, n+int(create and amount > 0))
        active, proposal = self.forecast.update(self.rows.copy(), elapsed)
        if any(growth) and not active:
            raise AssertionError("growth was not observed")
        if not proposal:
            return
        snapshot = dict(self.config, sampled_at=0, branches=[
            dict(uuid=k, used_kib=u, hard_kib=h, free_kib=2**18-u, unit_kib=64)
            for k, (u, h, _) in self.rows.items()])
        plan = forecast_plan(self.config, snapshot, *proposal, self.window)
        self.moves += int(any(r["delta_kib"] for r in plan["branches"]))
        for r in plan["branches"]:
            k = r["uuid"]
            self.flushes += int(bool(r["delta_kib"]))
            self.rows[k] = r["used_kib"], r["proposed_kib"], self.rows[k][2]


class WorkloadTests(unittest.TestCase):
    def test_two_files_four_to_one(self):
        replay = Replay()
        for tick in range(200):
            replay.tick((256, 64, 0, 0), create=tick == 0)
        self.assertEqual(sum(replay.slack()), 8448)
        self.assertGreater(replay.moves, 0)
        self.assertLess(replay.moves, 20)

    def test_no_delete_no_permanent_starvation(self):
        replay = Replay()
        for tick in range(200):
            replay.tick((256, 64, 0, 0), create=tick == 0)
        self.assertLess(min(replay.slack()), sum(replay.slack()) // 8)
        for _ in range(100):
            replay.tick()
        self.assertGreaterEqual(min(replay.slack()), sum(replay.slack()) // 8)
        replay.tick((0, 0, 128, 128))

    def test_alternating_appends_do_not_churn(self):
        replay = Replay()
        for tick in range(80):
            replay.tick((64, 0, 0, 0) if tick//8 % 2 == 0 else (0, 64, 0, 0))
        self.assertEqual((replay.moves, replay.flushes), (0, 0))

    def test_no_pause_writer_switch_and_long_flush(self):
        replay = Replay()
        for i in range(120):
            replay.tick((0, 0, 256, 0) if i < 80 else (128, 128, 0, 0),
                        elapsed=.025 if i % 10 == 0 else .002)
        self.assertEqual(sum(replay.slack()), 41728)


class RecoveryTests(unittest.TestCase):
    def test_repeat_crash_during_rollback(self):
        live = Model()
        live.config["limit"] = "3072KiB"
        rows = live.data["branches"]
        for b, r in zip(live.config["branches"], rows):
            b["reserve"] = "64KiB"
            r.update(unit_kib=64, used_kib=128, hard_kib=1024, free_kib=4096)
        keys = [r["uuid"] for r in rows]
        persisted = dict.fromkeys(keys, 1024)
        def flush(key):
            persisted[key] = rows[keys.index(key)]["hard_kib"]
        live.flush = flush
        targets = dict(zip(keys, (3072, 0, 0)))
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / "pending.json"
            for n in (1, 2):
                live.fail = n
                with self.assertRaises(InterruptedError):
                    reconcile(live, journal, 0, forecast=(targets, 2048, 192) if n == 1 else None)
                self.assertTrue(journal.exists())
            self.assertEqual(sum(persisted.values()), 2880)
            self.assertEqual(sum(r["hard_kib"] for r in rows), 3072)
            with patch.object(live, "flush", side_effect=OSError("I/O error")):
                with self.assertRaises(OSError):
                    reconcile(live, journal, 0)
            self.assertTrue(journal.exists())
            self.assertTrue(reconcile(live, journal, 0)["recovered"])
            self.assertEqual(sum(persisted.values()), 3072)
            self.assertFalse(journal.exists())

    @patch("mergerfs_quota.live.enforced")
    @patch("os.fstatvfs")
    def test_recheck_only_on_suspected_shortfall(self, stat, enforced):
        live = Mock(fds={"a": 1}, reserves={"a": 64}, units={"a": 64})
        stat.return_value = Mock(f_flag=0, f_frsize=1024, f_bavail=896, f_favail=100)
        live.record.side_effect = [Record(bytes=n*1024, hard=1024) for n in (128, 192)]
        self.assertEqual(Live.row(live, "a")["used_kib"], 192)
        self.assertEqual(stat.call_count, 2)
        live.record.side_effect = None
        live.record.return_value = Record(bytes=128*1024, hard=1024)
        self.assertEqual(Live.row(live, "a")["free_kib"], 896)
        self.assertEqual(stat.call_count, 5)

    def test_reject_limited_inode_projects(self):
        live = Mock()
        for kind in ("ihard", "isoft"):
            live.record.return_value = Record(hard=1024, inodes=100, valid=15, **{kind: 100})
            with self.assertRaisesRegex(ValueError, "inode"):
                Live.counter(live, "a", inodes=True)

    @patch("os.statvfs")
    def test_health_warns_when_inodes_are_full(self, stat):
        live = Model()
        live.require_enforcement = Mock()
        row = live.data["branches"][0]
        row.update(inode_limit=True, no_inodes=True)
        stat.return_value = Mock(f_blocks=10*2**30, f_frsize=1024, f_bavail=5*2**30)
        alerts = check(live)["alerts"]
        for flag in ("no_inodes", "inode_limit"):
            self.assertIn(row["uuid"] + ":" + flag, alerts)
