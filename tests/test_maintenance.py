import errno
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, Mock
from types import SimpleNamespace

from mergerfs_quota.__main__ import main
from mergerfs_quota.maintenance import maintain, entries, Throttle
from mergerfs_quota.health import check

EX = Path(__file__).resolve().parents[1] / "examples"


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        config = json.loads((EX / "config.json").read_text())
        snap = json.loads((EX / "snapshot.json").read_text())
        roots = {b["uuid"]: Path(tmp.name).resolve() / b["name"] for b in config["branches"]}
        paths = {k: p / "projects" for k, p in roots.items()}
        self.a, self.b, self.c = paths.values()
        for p in paths.values():
            p.mkdir(parents=True)
        self.live = SimpleNamespace(paths=paths, roots=roots, config=config,
                                    snapshot=lambda: snap, project=42, require_enforcement=Mock())
        for name, value in (("project_of", 42), ("attrs", {})):
            mock = patch("mergerfs_quota.maintenance." + name, return_value=value)
            mock.start()
            self.addCleanup(mock.stop)

    def test_io_failure(self):
        with patch.object(Path, "lstat", side_effect=OSError(errno.EIO, "disk read failed")):
            with self.assertRaises(OSError):
                list(entries(self.live.paths, Path("."), 42))

    def test_scan_source_and_conflicts(self):
        (self.a/"file").touch()
        (self.b/"file").touch()
        (self.c/"unused").mkdir()
        out = maintain(self.live, "remove-path", "drive1")
        self.assertEqual(out["directories"], 1)
        self.assertEqual(out["skipped"], 1)
        self.assertEqual(out["actions"], [])

    def test_acl(self):
        for p in (self.a, self.b, self.c):
            (p/"private").mkdir()
        (self.a/"private"/"file").write_bytes(b"private")
        (self.a/"private").chmod(0o700)
        for p in (self.b, self.c):
            (p/"private").chmod(0o755)
        self.assertEqual(maintain(self.live, "remove-path", "drive1")["permission_conflicts"], 1)
        (self.a/"private").chmod(0o755)
        with patch("mergerfs_quota.maintenance.attrs",
                   side_effect=lambda p: {"system.posix_acl_default": b"x"} if p == self.a else {}):
            self.assertEqual(maintain(self.live, "remove-path", "drive1")["actions"], [])
        self.assertEqual(len(maintain(self.live, "remove-path", "drive1")["actions"]), 1)

    def test_large_file_and_cursor(self):
        (self.a/"a").write_bytes(b"large")
        (self.a/"b").write_bytes(b"b")
        (self.a/"c").write_bytes(b"c")
        out = maintain(self.live, "remove-path", "drive1", byte_limit=2, max_scan=2)
        self.assertEqual(out["over_budget"], 1)
        self.assertEqual(out["actions"][0]["path"], "b")
        self.assertEqual(out["resume_after"], "b")
        tail = maintain(self.live, "remove-path", "drive1", after=out["resume_after"])
        self.assertEqual([a["path"] for a in tail["actions"]], ["c"])
        with self.assertRaises(ValueError):
            maintain(self.live, "dedup", scope="sub", after="../a")

    def test_skip_single_branch_trees(self):
        for p in (self.a, self.b, self.c):
            (p/p.parent.name).mkdir()
            (p/p.parent.name/"one").touch()
        out = maintain(self.live, "dedup")
        self.assertEqual((out["directories"], out["scanned"]), (3, 0))
        out = maintain(self.live, "balance")
        self.assertEqual(out["directories"], 4)

    def test_throttle(self):
        with patch("time.sleep") as sleep, patch("time.monotonic", return_value=10):
            Throttle(0).charge(1024)
            sleep.assert_not_called()
            Throttle(4096).charge(1024)
            sleep.assert_called_once_with(0.25)

    @patch("mergerfs_quota.__main__.Live")
    @patch("mergerfs_quota.__main__.maintain", return_value={})
    def test_budget_bytes(self, cmd, live):
        with patch("builtins.print"):
            self.assertEqual(main(["balance", str(EX / "config.json"), "--rate", "1MiB"]), 0)
        self.assertEqual(cmd.call_args.args[7], 1024**3)
        self.assertEqual(cmd.call_args.args[-1], 1024**2)

    def test_capacity_alert(self):
        self.live.snapshot()["branches"][0]["free_kib"] += 2**25
        stats = Mock(f_blocks=10*2**30, f_frsize=1024, f_bavail=5*2**30)
        with patch("os.statvfs", return_value=stats):
            self.assertEqual(check(self.live)["alerts"], [])
            stats.f_bavail -= 100
            stats.f_blocks += 1
            self.assertEqual(check(self.live)["alerts"],
                             ["pool:available_mismatch", "pool:total_mismatch"])

    def test_branch_pressure_and_mount_rounding(self):
        b = self.live.snapshot()["branches"][0]
        b["used_kib"] = b["hard_kib"]
        stats = Mock(f_blocks=10*2**22, f_frsize=262144, f_bavail=4*2**22)
        with patch("os.statvfs", return_value=stats):
            self.assertEqual(check(self.live)["alerts"], ["drive1:branch_full"])
            stats.f_bavail += 1
            self.assertIn("pool:available_mismatch", check(self.live)["alerts"])

    def test_cursor_skips_completed_tree(self):
        for name in ("a", "a0", "b"):
            (self.a/name).mkdir()
            (self.a/name/"f").touch()
        result = maintain(self.live, "remove-path", "drive1", after="a0/f")
        self.assertEqual(result["directories"], 3)
        self.assertEqual([a["path"] for a in result["actions"]], ["b/f"])

    def test_unscanned_branch_symlink(self):
        (self.a/"sub").mkdir()
        (self.a/"sub"/"item").touch()
        (self.b/"sub").symlink_to(self.c, target_is_directory=True)
        result = maintain(self.live, "remove-path", "drive1")
        self.assertFalse(result["actions"])
        self.assertEqual(result["examples"][0]["reason"], "name_conflict")
