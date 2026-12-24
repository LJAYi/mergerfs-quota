"""RC21 release gates, including the RC20 audit counterexamples."""
from pathlib import Path
from unittest.mock import patch
import unittest

from mergerfs_quota import events, sync, health, live, initialize
import test_rc20
import test_rc11

G = events.GIB


class Recovery(unittest.TestCase):
    def setUp(self):
        f = self.f = test_rc20.Failover()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.j = f.journal
        self.live = f.live

    def interrupt(self, count):
        for i in (2,3):
            row = self.f.rows[i]
            row["free_kib"] = row["hard_kib"]-row["used_kib"]+(1024*G if i==3 else 0)-G//4
        with self.assertRaises(InterruptedError):
            if not count:
                with patch.object(self.live,"change",side_effect=InterruptedError):
                    self.f.run_step()
            else:
                self.live.fail = count
                self.f.run_step()
        self.assertTrue(self.j.exists())

    def recover(self):
        self.assertTrue(sync.reconcile(self.live,self.j,0)["recovered"])
        self.assertFalse(self.j.exists())
        self.assertLessEqual(max(self.live.history),72*1024*G)
        self.assertEqual(self.live.history[-1],72*1024*G)
        self.assertEqual(self.f.balances()[2:], [19.75,39.75])
        self.assertTrue(any(n == 2 for k,n in self.live.flushed))

    def test_before_shrink(self):
        self.interrupt(0)
        self.recover()

    def test_partial(self):
        self.interrupt(1)
        self.recover()

    def test_all_shrinks(self):
        self.interrupt(2)
        self.recover()

    def test_interrupted_twice(self):
        self.interrupt(0)
        self.live.fail = 1
        with self.assertRaises(InterruptedError):
            sync.reconcile(self.live,self.j,0)
        self.recover()

    def test_unsafe_target_rejected_before_shrink(self):
        self.interrupt(0)
        self.f.rows[2]["free_kib"] -= 64
        with self.assertRaises(ValueError):
            sync.reconcile(self.live,self.j,0)
        self.assertTrue(self.j.exists())
        self.assertEqual(self.live.history,[])

    def test_nearest_create(self):
        f = self.f
        f.setup_rows([1,16-64/G,1,1])
        for r in f.rows:
            r["free_kib"] += G
        changes = f.run_step()["changes"]
        # RC29 restores the nearest candidate with bounded refill headroom.
        self.assertEqual(f.balances()[1],16.125)
        self.assertEqual(sum(abs(c["delta_kib"]) for c in changes),2*(64+G//8))

    def test_urgent_writer_boundaries(self):
        f = self.f
        for balance in [1-64/G,1,1+64/G,1.5,2]:
            f.setup_rows([balance,16,6,7])
            before = {r["uuid"]:r["used_kib"] for r in f.rows}
            _,delay,_ = events.proposal(f.config,f.data,G,last_used=before)
            self.assertLessEqual(delay,.25)
            for n in range(32):
                step = int(delay*G/4)
                row = f.rows[0]
                row["used_kib"] += step
                row["free_kib"] -= step
                self.assertGreater(row["hard_kib"],row["used_kib"])
                _,delay,req=events.proposal(f.config,f.data,G,last_used=before)
                before = {r["uuid"]:r["used_kib"] for r in f.rows}
                if req:
                    sync.reconcile(f.live,f.journal,0,forecast=req)
                self.assertGreaterEqual(f.balances()[1],16)


class Gates(unittest.TestCase):
    def test_bound_evidence(self):
        from summarize_rc21 import verify
        row = dict(version="0.3.0rc21",identity={"wheel":"one"},before=[1024],after=[512],
                   pool_available_kib=[512,1024,1024,512],nfs_available_kib=[512,1024,1024,512])
        verify(row,row["identity"])
        with self.assertRaises(ValueError):
            verify(row,{"wheel":"two"})
        row["nfs_available_kib"] = [0]*4
        with self.assertRaises(ValueError):
            verify(row,row["identity"])

    def test_export_retry_and_digest(self):
        from unittest.mock import Mock, mock_open
        from hashlib import sha256
        source = Mock(config={"layout":"project"})
        source.require_enforcement.return_value = 123
        sha = sha256(b"stock").hexdigest()
        split = dict(alerts=["quota_split_or_alignment"],create={"blocked_reason":"quota_split_or_alignment"})
        ok = dict(alerts=[],create={"blocked_reason":None})
        with patch("builtins.open",mock_open(read_data=b"stock")), patch.object(health,"check",side_effect=[split,ok]), patch("time.sleep") as wait:
            self.assertEqual(health.export_check(source,sha)["blockers"],[])
            wait.assert_called_once()
        with patch("builtins.open",mock_open(read_data=b"bad")),self.assertRaises(ValueError):
            health.export_check(source,sha)
        with patch("builtins.open",mock_open(read_data=b"stock")), patch.object(health,"check",return_value=split):
            self.assertTrue(health.export_check(source,sha,0)["blockers"])

    def test_export_pressure(self):
        for alerts in (["mspmfs_no_candidate_hang_risk"],
                       ["pool_below_minfreespace","disk1:branch_full"]):
            result = dict(alerts=alerts, create={"blocked_reason":"pool_below_minfreespace"})
            self.assertFalse(health.export_blockers(result,True))
            self.assertTrue(health.export_blockers(result,False))
        for problem in ("pending_quota_transaction","quota_total_mismatch","disk1:reserve_at_risk",
                        "pool:available_mismatch","quota_split_or_alignment","unexpected"):
            result=dict(alerts=[problem,"pool_below_minfreespace"],create={"blocked_reason":"pool_below_minfreespace"})
            self.assertIn(problem,health.export_blockers(result,True))

    def test_submount(self):
        for name in ("archive","path with spaces"):
            path = "/srv/b/data/"+name
            with self.assertRaisesRegex(ValueError,"nested mount"):
                live.reject_submounts([Path("/srv/b/data")],["1 2 3:4 / "+path.replace(" ",r"\040")+" rw - ext4 /dev/loop0 rw"])
        live.reject_submounts([Path("/srv/b/data")],["1 2 3:4 / /srv/b/data-other rw - ext4 /dev/loop0 rw"])

    def test_extra_capabilities(self):
        for key in ("CapPrm","CapEff","CapBnd"):
            status = "Name: mergerfs\n"+"".join(f"{k}: {1<<24 if k==key else 0:x}\n" for k in ("CapPrm","CapEff","CapBnd"))
            with patch.object(Path,"read_text",return_value=status),self.assertRaises(ValueError):
                live.Live.verify_process(123)

    def test_offline_free_drift(self):
        for resize in (False,True):
            f=test_rc11.ProjectTests()
            f.setUp()
            self.addCleanup(f.doCleanups)
            if resize:
                initialize.initialize(f.live,f.j)
                f.live.config["limit"]="8TiB"
                f.live.history.clear()
            f.live.fail=1
            with self.assertRaises(InterruptedError):
                initialize.initialize(f.live,f.j,resize=resize)
            f.live.data["branches"][0]["free_kib"]+=1024
            self.assertTrue(initialize.initialize(f.live,f.j,resize=resize)["resumed"])
