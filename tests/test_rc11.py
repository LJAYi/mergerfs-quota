import copy
import io
import json
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from mergerfs_quota.__main__ import main
from mergerfs_quota.initialize import initialize
from mergerfs_quota.live import project_options
from mergerfs_quota.planner import plan, validate_config, size
from mergerfs_quota.probe import branch_root
from mergerfs_quota.sync import reconcile
from test_sync import Model


class ProjectTests(unittest.TestCase):
    def setUp(self):
        self.live = Model()
        self.live.config["layout"] = self.live.data["layout"] = "project"
        self.live.require_enforcement = Mock()
        for r in self.live.data["branches"]:
            r.update(hard_kib=0, unit_kib=64)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.j = Path(temp.name)/"pending.json"

    def test_exact_suffix(self):
        self.assertEqual(branch_root(Path("/srv/a/1002/data"), "1002/data"), Path("/srv/a"))
        for path in ("/srv/a/data", "/srv/a/x1002/data", "/srv/a/1002/data/d", "/1002/data"):
            with self.assertRaises(ValueError):
                branch_root(Path(path), "1002/data")

    def test_layout_is_explicit(self):
        with self.assertRaises(ValueError):
            validate_config(dict(self.live.config, layout="guess"))
        self.live.data.pop("layout")
        with self.assertRaisesRegex(ValueError, "snapshot"):
            initialize(self.live)

    def test_project_guards(self):
        opts = {"func.create":"mspmfs", "func.mkdir":"mspmfs", "statfs":"full",
                "statfs-ignore":"none", "cache.statfs":"0", "cache.files":"off",
                "inodecalc":"path-hash", "export-support":"true", "moveonenospc":"mfs"}
        def fetch(path, name):
            return opts[name.split(".",2)[2]].encode()
        with patch("os.getxattr", side_effect=fetch, create=True):
            self.assertEqual(project_options("test"), "mfs")
            for key in opts:
                with patch.dict(opts, {key:"unexpected"}), self.assertRaises(ValueError):
                    project_options("test")
            opts["moveonenospc"] = "false"
            self.assertEqual(project_options("test"), "false")
            opts["func.create"] = "mfs"
            with self.assertRaises(ValueError):
                project_options("test")
            opts["func.mkdir"] = "mfs"
            self.assertEqual(project_options("test"), "false")

    def test_init_preview_and_guards(self):
        preview = initialize(self.live)
        self.assertTrue(preview["dry_run"])
        self.assertEqual(sum(preview["limits_kib"].values()), size("10TiB"))
        self.live.data["branches"][0]["hard_kib"] = size("5TiB")
        with self.assertRaisesRegex(ValueError, "unset"):
            initialize(self.live, self.j)
        self.assertFalse(self.j.exists())
        self.assertFalse(self.live.history)

    def test_init_resume_all_stops(self):
        for i in (1,2,3):
            live = copy.deepcopy(self.live)
            live.fail = i
            with self.assertRaises(InterruptedError):
                initialize(live, self.j)
            with self.assertRaisesRegex(ValueError, "offline initialization"):
                reconcile(live, self.j, 0)
            self.assertTrue(initialize(live, self.j)["resumed"])
            self.assertFalse(self.j.exists())
            self.assertEqual(len(live.flushed), 3)
            self.assertEqual(live.history[-1], size("10TiB"))
            self.assertTrue(reconcile(live, self.j, 0)["skipped"])

    def test_init_fail_closed(self):
        self.live.fail = 1
        with self.assertRaises(InterruptedError):
            initialize(self.live, self.j)
        for change in ({"used_kib":64},{"hard_kib":64}):
            with patch.dict(self.live.data["branches"][1],change), self.assertRaises(ValueError):
                initialize(self.live, self.j)
        with patch.object(self.live, "flush_many", side_effect=OSError), self.assertRaises(OSError):
            initialize(self.live, self.j)
        self.assertTrue(self.j.exists())
        self.assertTrue(initialize(self.live,self.j)["resumed"])

    def test_resize_interruption_and_fences(self):
        initialize(self.live, self.j)
        self.live.config["limit"] = "8TiB"
        self.live.history.clear()
        self.live.flushed.clear()
        self.live.fail = 1
        with self.assertRaises(InterruptedError):
            initialize(self.live,self.j,resize=True)
        with self.assertRaises(ValueError):
            initialize(self.live,self.j)
        self.assertTrue(initialize(self.live,self.j,resize=True)["resumed"])
        self.assertEqual(self.live.history[-1],size("8TiB"))
        self.live.config["limit"] = "10TiB"
        initialize(self.live,self.j,resize=True)
        self.assertLessEqual(max(self.live.history),size("10TiB"))
        self.assertEqual(self.live.history[-1],size("10TiB"))
        self.live.config["limit"] = "4TiB"
        with self.assertRaises(ValueError):
            initialize(self.live,self.j,resize=True)
        self.assertFalse(self.j.exists())

    def test_resize_cannot_skip_donor_flush(self):
        initialize(self.live, self.j)
        self.live.history.clear()
        self.live.data["branches"][0]["free_kib"] -= size("512GiB")
        with patch.object(self.live, "flush_many", side_effect=OSError), self.assertRaises(OSError):
            initialize(self.live,self.j,resize=True)
        self.assertLess(max(self.live.history),size("10TiB"))
        self.assertTrue(initialize(self.live,self.j,resize=True)["resumed"])
        self.assertEqual(self.live.history[-1],size("10TiB"))

    def test_project_example(self):
        example = Path(__file__).resolve().parents[1]/"examples/project.json"
        cfg = json.loads(example.read_text())
        rows = [dict(uuid=b["uuid"],used_kib=size(f"{u}TiB"),free_kib=size(f"{f}TiB"),
                     unit_kib=64,hard_kib=size(f"{h}TiB")) for b,u,f,h in
                zip(cfg["branches"],[14,14,25,0],[1,1,1,25],[14,14,25,19])]
        snap = dict(cfg, sampled_at="fixture",branches=rows)
        result = plan(cfg,snap)
        self.assertEqual(result["proposed_kib"],size("72TiB"))
        self.assertGreaterEqual(result["branches"][-1]["free_after_growth_kib"],size("1TiB"))
        with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
            self.assertEqual(main(["broker",str(example),"--execute"]),2)
            with patch("mergerfs_quota.predict.serve", return_value=0) as serve:
                self.assertEqual(main(["predict",str(example),"--execute"]),0)
                serve.assert_called_once_with(cfg, 1024**2, 100, pipeline=False)
            with self.assertRaises(SystemExit):
                main(["init",str(example),"--execute"])
