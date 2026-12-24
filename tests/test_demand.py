import contextlib
import io
import os
from pathlib import Path
import random
import socket
import tempfile
import unittest
from unittest.mock import Mock, patch

from test_sync import Model
from mergerfs_quota.__main__ import main
from mergerfs_quota.demand import BrokerLive, handle, mount_records
from mergerfs_quota.planner import demand_plan
from mergerfs_quota.sync import reconcile


class DemandTests(unittest.TestCase):
    def setUp(self):
        self.live = Model()
        self.rows = self.live.data["branches"]
        for b, r in zip(self.live.config["branches"], self.rows):
            b["reserve"] = "64KiB"
            r.update(hard_kib=512, used_kib=64, free_kib=1024, unit_kib=64)
        self.rows[0]["used_kib"] = 512
        self.live.config["limit"] = "1536KiB"
        self.key = self.rows[0]["uuid"]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.journal = Path(tmp.name) / "pending.json"

    def shift(self, chunk=128):
        return reconcile(self.live, self.journal, 100000, demand=(self.key, chunk))

    def test_transfer_order(self):
        self.assertEqual([r["delta_kib"] for r in self.shift()["changes"]], [-128, 128])
        self.assertEqual(self.live.history, [1408, 1536])
        self.assertEqual([n for k, n in self.live.flushed], [1, 2])

    def test_final_cluster_and_true_full(self):
        self.rows[1]["used_kib"] = 448
        self.rows[2]["used_kib"] = 512
        self.shift()
        self.assertEqual(self.rows[0]["hard_kib"], 576)
        self.rows[0]["used_kib"] = 576
        self.assertTrue(self.shift()["skipped"])
        self.assertEqual(len(self.live.history), 2)

    def test_physical_reserve(self):
        self.rows[0]["free_kib"] = 127
        self.assertTrue(self.shift()["skipped"])
        self.rows[0]["free_kib"] = 128
        self.shift()
        self.assertEqual(self.rows[0]["hard_kib"], 576)

    def test_restart_after_shrink(self):
        self.live.fail = 1
        with self.assertRaises(InterruptedError):
            self.shift()
        self.assertTrue(self.shift()["recovered"])
        self.assertFalse(self.journal.exists())
        self.assertEqual(max(self.live.history), 1536)

    def test_invalid_demand(self):
        for key, chunk in (("foreign", 128), (self.key, 8), (self.key, False)):
            with self.assertRaises(ValueError):
                reconcile(self.live, self.journal, 0, demand=(key, chunk))
        self.rows[1]["hard_kib"] -= 64
        with self.assertRaises(ValueError):
            self.shift()
        self.assertFalse(self.live.history)

    def test_random_limits(self):
        rng = random.Random(123)
        for _ in range(1000):
            for r in self.rows:
                r.update(used_kib=rng.randrange(513), free_kib=rng.randrange(576, 4096))
            dest = rng.choice(self.rows)["uuid"]
            rows = demand_plan(self.live.config, self.live.snapshot(), dest, 130)["branches"]
            self.assertEqual(sum(r["proposed_kib"] for r in rows), 1536)
            for r in rows:
                self.assertGreaterEqual(r["proposed_kib"], max(r["used_kib"], 64))
                self.assertEqual(r["proposed_kib"] % 64, 0)
                self.assertLessEqual(r["delta_kib"], 128 if r["uuid"] == dest else 0)
                self.assertGreaterEqual(r["free_after_growth_kib"], 64)

    def test_cli_requires_opt_in(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            main(["broker", "config.json"])

    def test_wrong_project_or_device(self):
        live = object.__new__(BrokerLive)
        live.project = 123
        with tempfile.TemporaryFile() as f:
            live.fds = {}
            with self.assertRaises(ValueError):
                live.destination(f.fileno())
            live.fds = {self.key: f.fileno()}
            with patch("mergerfs_quota.demand.project_of", return_value=456), self.assertRaises(ValueError):
                live.destination(f.fileno())

    def test_dead_peer(self):
        live = object.__new__(BrokerLive)
        live.death = Mock()
        live.death.poll.return_value = [(7, 1)]
        with self.assertRaisesRegex(ValueError, "exited"):
            live.verify_pool()

    def test_backing_mounts_must_not_delay_allocation(self):
        pool = "1 0 0:1 / /pool rw - fuse.mergerfs pool rw"
        disk = "2 0 7:2 / /mnt rw - ext4 /dev/loop2 rw,nodelalloc,prjquota"
        mounts = mount_records([pool, disk], "/pool", [Path("/mnt")])
        self.assertEqual(mounts, {"/pool": pool, "/mnt": disk})
        for lines in ([pool], [pool, disk, disk], [pool, disk.replace("nodelalloc", "delalloc")]):
            with self.assertRaises(ValueError):
                mount_records(lines, "/pool", [Path("/mnt")])

    def test_no_repeated_grant_above_chunk(self):
        self.rows[0]["used_kib"] = 384
        self.assertTrue(self.shift()["skipped"])
        self.assertFalse(self.live.history)

    @unittest.skipUnless(hasattr(socket, "SO_PEERCRED"), "Linux credentials")
    def test_competing_writer_consumes_grant(self):
        import struct
        peer = Mock()
        self.live.pid, self.live.raw = 234, b"paths"
        self.live.destination = Mock(return_value=self.key)
        self.live.require_enforcement = Mock()
        self.live.row = Mock(side_effect=AssertionError("racy second decision"))
        peer.getsockopt.return_value = struct.pack("3i", 234, 0, 0)
        peer.recv.side_effect = BlockingIOError
        fd = os.dup(1)
        with patch("socket.recv_fds", return_value=(b"paths", [fd], 0, None)), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(handle(peer, self.live, self.journal, 64))
        self.assertEqual(self.live.history, [1472, 1536])

    @unittest.skipUnless(hasattr(socket, "SO_PEERCRED"), "Linux credentials")
    def test_peer_and_branch_validation(self):
        import struct
        peer = Mock()
        self.live.pid, self.live.raw = 234, b"paths"
        for uid, pid in ((1002, 234), (0, 235)):
            peer.getsockopt.return_value = struct.pack("3i", pid, uid, 0)
            with self.assertRaisesRegex(ValueError, "peer"):
                handle(peer, self.live, self.journal, 64)
        peer.getsockopt.return_value = struct.pack("3i", 234, 0, 0)
        fd = os.dup(1)
        with patch("socket.recv_fds", return_value=(b"other", [fd], 0, None)):
            with self.assertRaisesRegex(ValueError, "branches"):
                handle(peer, self.live, self.journal, 64)
        with self.assertRaises(OSError):
            os.fstat(fd)
        self.assertFalse(self.live.history)
