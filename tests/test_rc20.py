"""RC20 regression cases. No mounts, privileges or quota writes required."""
import json
import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

from mergerfs_quota import events, sync
from test_sync import Model, EX

G = events.GIB


class Failover(unittest.TestCase):
    def setUp(self):
        self.live = Model()
        self.config = self.live.config = json.loads((EX / "project.json").read_text())
        self.data = self.live.data = dict(self.config, sampled_at="test",
                                          minfreespace_bytes=16*G*1024, branches=[])
        self.rows = self.data["branches"]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.journal = Path(tmp.name)/"pending.json"
        self.setup_rows([12,20,20,40])

    def setup_rows(self, balances):
        self.rows.clear()
        for n, b, t, free in zip(balances, self.config["branches"],
                                  [14,14,24,20], [400,400,1100,1024]):
            hard = t*1024*G
            self.rows.append(dict(uuid=b["uuid"], hard_kib=hard, unit_kib=64,
                                  free_kib=free*G+int(n*G), used_kib=hard-int(n*G)))

    def request(self, active=()):
        last = {r["uuid"]:r["used_kib"]-(64 if i in active else 0)
                for i,r in enumerate(self.rows)}
        return events.proposal(self.config, self.data, G, last_used=last)[2]

    def run_step(self, active=()):
        req = self.request(active)
        return sync.reconcile(self.live, self.journal, 0, forecast=req) if req else None

    def balances(self):
        return [(r["hard_kib"]-r["used_kib"])/G for r in self.rows]

    def test_starvation(self):
        self.setup_rows([0,16,7,7])
        self.run_step()
        self.assertEqual(self.balances(), [1,16,6,7])
        self.assertEqual(sum(self.balances()), 30)
        self.assertEqual(self.run_step()["changes"], [])
        self.assertFalse(self.journal.exists())

    def test_slow_writer_keeps_create_candidate(self):
        self.setup_rows([7,16,7,7])
        for i in range(30):
            self.run_step([0])
            self.assertGreaterEqual(self.balances()[0], .25)
            self.assertGreaterEqual(self.balances()[1], 16)
            self.rows[0]["used_kib"] += G//4
            self.rows[0]["free_kib"] -= G//4
        self.assertEqual(sum(self.balances()), 29.5)

    def test_small_idle_donor_does_not_ping_pong(self):
        self.setup_rows([0,16,2,.5])
        self.run_step()
        self.assertEqual(self.balances(), [1,16,1,.5])
        self.assertEqual(self.run_step()["changes"], [])
        self.assertEqual(self.balances(), [1,16,1,.5])

    def test_no_rescue_from_other_active_writers(self):
        self.setup_rows([0,16,2,.5])
        self.assertEqual(self.run_step([2,3])["changes"], [])
        self.assertEqual(self.balances(), [0,16,2,.5])

    def test_supplement_is_bounded_and_protects_credited_writers(self):
        self.setup_rows([x/1024 for x in [128,128,208,224]])
        for rate, protected, amount in [(8,(),256), (48,(),165), (8,("disk4",),165)]:
            last = {r["uuid"]: r["used_kib"]-n*1024
                    for r,n in zip(self.rows,[64,32,0,rate])}
            req = events.proposal(self.config,self.data,G,last_used=last,credited=protected)[2]
            plan = sync.forecast_plan(self.config,self.data,*req)
            deltas = [r["delta_kib"]/1024 for r in plan["branches"]]
            self.assertEqual(sum(deltas[:2]), amount)
            self.assertEqual(deltas[2:], [-165,165-amount])
            self.assertGreaterEqual(224+deltas[3],86)

    def test_protect_other_growing_branch(self):
        self.setup_rows([0,16,7,7])
        self.run_step([0,2])
        self.assertEqual(self.balances(), [1,16,7,6])

    def test_last_writer_after_shared_transfer(self):
        self.setup_rows([x/1024 for x in [43,86,224,148]])
        self.rows[-1]["free_kib"] += G
        last = {r["uuid"]:r["used_kib"] for r in self.rows}
        last[self.rows[-1]["uuid"]] -= 8192
        def grants(credited):
            return events.proposal(self.config,self.data,G,last_used=last,credited=credited)[2]
        self.assertIsNone(grants(set()))
        req = grants({"disk4"})
        plan = sync.forecast_plan(self.config,self.data,*req)
        delta = [r["delta_kib"] for r in plan["branches"]]
        self.assertGreater(delta[3],96*1024)
        self.assertEqual(delta[:3],[0,0,-delta[3]])
        last[self.rows[-2]["uuid"]] -= 64
        self.assertIsNone(grants({"disk4"}))

    def test_sole_writer_without_idle_surplus_waits(self):
        self.setup_rows([x/1024 for x in [112,114,144,134]])
        self.rows[-1]["free_kib"] += G
        last = {r["uuid"]:r["used_kib"] for r in self.rows}
        last[self.rows[-1]["uuid"]] -= 8192
        self.assertIsNone(events.proposal(self.config,self.data,G,last_used=last,
                                         credited={"disk4"})[2])

    def test_keep_at_least_one_candidate(self):
        self.setup_rows([0,16,16,16])
        self.run_step()
        self.assertEqual(self.balances(), [1,16,15,16])

    def test_tight_branch_with_ample_donors(self):
        self.setup_rows([.625,4,4,4])
        self.run_step([0])
        self.assertGreater(self.balances()[0], 1.5)

    def test_exact_deficit_repair(self):
        self.rows[3]["free_kib"] -= G-1
        result = self.run_step()
        self.assertEqual(len(result["changes"]),2)
        self.assertEqual(self.balances(), [12,20,21,39])
        self.assertLessEqual(max(self.live.history), 72*1024*G)

    def test_refuse_large_deficit(self):
        self.rows[3]["free_kib"] -= G+1
        with self.assertRaisesRegex(ValueError, "deficit"):
            self.run_step()
        self.assertFalse(self.journal.exists())
        self.assertFalse(self.live.history)

    def interrupted(self):
        self.live.fail = 1
        with self.assertRaises(InterruptedError):
            self.run_step()
        self.assertEqual(self.balances(), [12,20,20,39])
        self.assertTrue(self.journal.exists())

    def test_restore_before_when_possible(self):
        self.interrupted()
        sync.reconcile(self.live, self.journal, 0)
        self.assertEqual(self.balances(), [12,20,20,40])

    def test_interrupted_with_external_growth(self):
        self.interrupted()
        self.rows[3]["free_kib"] -= G
        result = sync.reconcile(self.live, self.journal, 0)
        self.assertTrue(result["recovered"])
        self.assertEqual(self.balances(), [13,20,20,39])
        self.assertFalse(self.journal.exists())
        self.assertEqual(self.live.flushed[-1][1],2)

    def test_recovery_requires_fence(self):
        self.interrupted()
        self.rows[3]["free_kib"] -= G
        with patch.object(self.live,"flush_many",side_effect=OSError("I/O")):
            with self.assertRaises(OSError):
                sync.reconcile(self.live,self.journal,0)
        self.assertEqual(len(self.live.history),1)
        self.assertTrue(self.journal.exists())

    def test_neither_map_safe(self):
        self.interrupted()
        self.rows[3]["free_kib"] -= G
        self.rows[0]["free_kib"] = 12*G
        with self.assertRaisesRegex(ValueError,"reserve"):
            sync.reconcile(self.live,self.journal,0)
        self.assertEqual(len(self.live.history),1)
        self.assertTrue(self.journal.exists())

    def test_ready_after_check(self):
        addr = str(self.journal.with_name("ready"))
        with socket.socket(socket.AF_UNIX,socket.SOCK_DGRAM) as sock:
            sock.bind(addr)
            sock.settimeout(1)
            with patch.dict(os.environ, NOTIFY_SOCKET=addr):
                events.notify_ready()
                self.assertEqual(sock.recv(128),b"READY=1")
