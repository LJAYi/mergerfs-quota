import copy
import json
import os
from pathlib import Path
import struct
import tempfile
import unittest
from uuid import UUID

from mergerfs_quota.planner import plan
from mergerfs_quota.probe import parse_unit
from mergerfs_quota.sync import reconcile
from mergerfs_quota.live import QuotaRace
from mergerfs_quota.maintenance import fingerprint, matches, detach_empty

EX = Path(__file__).resolve().parents[1] / "examples"


class Model:
    def __init__(self):
        self.config = json.loads((EX / "config.json").read_text())
        self.data = json.loads((EX / "snapshot.json").read_text())
        self.history = []
        self.flushed = []
        self.fail = None

    def flush(self, key):
        self.flushed.append((key, len(self.history)))

    def flush_many(self, keys):
        for key in keys:
            self.flush(key)

    def snapshot(self):
        return copy.deepcopy(self.data)

    def change(self, key, before, after, reserve):
        rows = self.data["branches"]
        r = next(r for r in rows if r["uuid"] == key)
        if r["hard_kib"] != before or r["used_kib"] > after:
            raise ValueError("unexpected quota")
        r["hard_kib"] = after
        self.history.append(sum(b["hard_kib"] for b in rows))
        if len(self.history) == self.fail:
            raise InterruptedError()


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.live = Model()
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.j = Path(self.dir.name) / "pending.json"

    def test_all_interruptions(self):
        for i in range(1, 4):
            live = Model()
            live.fail = i
            with self.assertRaises(InterruptedError):
                reconcile(live, self.j, 0)
            self.assertTrue(self.j.is_file())
            self.assertTrue(reconcile(live, self.j, 0)["recovered"])
            self.assertFalse(self.j.exists())
            self.assertLess(live.history[0], 10*2**30)
            self.assertLessEqual(max(live.history), 10*2**30)
            self.assertEqual(live.history[-1], 10*2**30)
            self.assertTrue(reconcile(live, self.j, 0)["skipped"])

    def test_out_of_band(self):
        self.live.fail = 1
        with self.assertRaises(InterruptedError):
            reconcile(self.live, self.j, 0)
        self.live.data["branches"][0]["hard_kib"] -= 64
        with self.assertRaisesRegex(ValueError, "conflicts"):
            reconcile(self.live, self.j, 0)
        self.assertTrue(self.j.is_file())

    def test_racing_allocation(self):
        real = self.live.change
        def raced(key, before, after, reserve):
            real(key, before, after, reserve)
            if len(self.live.history) == 1:
                b = next(b for b in self.live.data["branches"] if b["uuid"] == key)
                b["free_kib"] -= after + 64 - b["used_kib"]
                b["used_kib"] = after + 64
                raise QuotaRace()
        self.live.change = raced
        result = reconcile(self.live, self.j, 0)
        self.assertTrue(result["repaired"])
        self.assertFalse(self.j.exists())
        self.assertEqual(max(self.live.history), 10*2**30)
        self.assertEqual(self.live.history[-1], 10*2**30)

    def test_flush_failure_prevents_growth(self):
        def io_error(key):
            raise OSError("barrier failure")
        self.live.flush = io_error
        for _ in range(2):
            with self.assertRaisesRegex(OSError, "barrier"):
                reconcile(self.live, self.j, 0)
            self.assertEqual(len(self.live.history), 1)
            self.assertTrue(self.j.exists())

    def test_bounded_retries_and_resume(self):
        from unittest.mock import patch
        with patch.object(self.live, "change", side_effect=QuotaRace()), patch("time.sleep") as sleep:
            with self.assertRaises(QuotaRace):
                reconcile(self.live, self.j, 0)
            self.assertEqual(sleep.call_count, 3)
        self.assertTrue(self.j.exists())
        self.assertTrue(reconcile(self.live, self.j, 0)["recovered"])
        self.assertFalse(self.j.exists())

    def test_reject_unexplained_overage(self):
        self.live.fail = 1
        with self.assertRaises(InterruptedError):
            reconcile(self.live, self.j, 0)
        for r in self.live.data["branches"]:
            r["used_kib"] = r["hard_kib"] + 64
        with self.assertRaisesRegex(ValueError, "overage"):
            reconcile(self.live, self.j, 0)
        self.assertEqual(len(self.live.history), 1)

    def test_barriers_on_change_only(self):
        reconcile(self.live, self.j, 0)
        self.assertEqual([i for _, i in self.live.flushed], [1, 3, 3])
        reconcile(self.live, self.j, 0)
        self.assertEqual(len(self.live.flushed), 3)

    def test_lost_branch_during_recovery(self):
        self.live.fail = 1
        with self.assertRaises(InterruptedError):
            reconcile(self.live, self.j, 0)
        self.live.data["branches"].pop()
        with self.assertRaises(ValueError):
            reconcile(self.live, self.j, 0)
        self.assertEqual(len(self.live.history), 1)

    def test_small_delta_skipped(self):
        self.live.data["branches"][0]["free_kib"] += 2**25
        self.assertTrue(reconcile(self.live, self.j, 2**30)["skipped"])
        self.assertFalse(self.live.history)
        self.assertFalse(self.j.exists())

    def test_mismatch_no_write(self):
        self.live.config["limit"] = "9TiB"
        with self.assertRaisesRegex(ValueError, "initial total"):
            reconcile(self.live, self.j, 0)
        self.assertFalse(self.live.history)

    def test_bigalloc(self):
        b = bytearray(1024)
        u = self.live.config["branches"][0]["uuid"]
        b[104:120] = UUID(u).bytes
        b[56:58] = b"\x53\xef"
        struct.pack_into("<II", b, 24, 2, 6)
        struct.pack_into("<I", b, 100, 0x200)
        self.assertEqual(parse_unit(b, u), 64)
        self.live.data["branches"][0]["unit_kib"] = 64
        for r in plan(self.live.config, self.live.data)["branches"]:
            self.assertEqual(r["proposed_kib"] % 64, 0)
        self.live.config["limit"] = "10485764KiB"
        with self.assertRaisesRegex(ValueError, "align"):
            plan(self.live.config, self.live.data)

    def test_refuse_mixed_disk_detach(self):
        root = Path(self.dir.name).resolve()
        (root / "projects").mkdir()
        (root / "other-share").mkdir()
        self.live.roots = {self.live.config["branches"][0]["uuid"]: root}
        with self.assertRaisesRegex(ValueError, "other directories"):
            detach_empty(self.live, "drive1", True)

    def test_no_hardlink(self):
        a = self.j
        a.write_bytes(b"a")
        os.link(a, a.with_suffix(".link"))
        with self.assertRaises(ValueError):
            fingerprint(a)

    def test_same_size_different_content(self):
        a, b = self.j, self.j.with_suffix(".other")
        a.write_bytes(b"a")
        b.write_bytes(b"b")
        os.utime(b, ns=(a.stat().st_atime_ns, a.stat().st_mtime_ns))
        from unittest.mock import patch
        with patch("mergerfs_quota.maintenance.attrs", return_value={}):
            self.assertFalse(matches(a, b))
