"""RC19 emergency grants. Exercise both journal versions at the donor fence."""
import json
from pathlib import Path
import random
import tempfile
import unittest
from unittest.mock import patch

from mergerfs_quota import events, sync
from mergerfs_quota.planner import forecast_plan
from test_sync import Model


M = 1024
G = 1024 * M


class Emergency(unittest.TestCase):
    def setUp(self):
        self.live = Model()
        self.config = self.live.config
        self.snap = self.live.data
        self.config["layout"] = self.snap["layout"] = "project"
        self.snap["minfreespace_bytes"] = 16*G*1024
        self.rows = self.snap["branches"]
        for b, row in zip(self.config["branches"], self.rows):
            b["reserve"] = "1GiB"
            row.update(used_kib=4*G, unit_kib=64, free_kib=8*G)
        self.split(128,128,320)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.journal = Path(tmp.name)/"pending.json"

    def split(self, *amounts):
        for row, n in zip(self.rows, amounts):
            row["hard_kib"] = row["used_kib"] + n*M
        self.limit = sum(r["hard_kib"] for r in self.rows)
        self.config["limit"] = f"{self.limit}KiB"
        self.before = {r["uuid"]:r["hard_kib"] for r in self.rows}

    def decision(self, active=(0,1), chunk=G):
        prior = {r["uuid"]:r["used_kib"] - (64 if i in active else 0)
                 for i,r in enumerate(self.rows)}
        return events.proposal(self.config, self.snap, chunk, last_used=prior)

    def test_window_tracks_balance_and_chunk(self):
        self.assertEqual(self.decision()[2][-1], 256*M)
        self.assertEqual(self.decision(chunk=192*M+1)[2][-1], 192*M)
        self.assertEqual(self.decision(chunk=64*M)[2][-1], 64*M)
        self.assertEqual(self.decision(active=(0,1,2))[2][-1], 128*M)
        self.split(70,90,224)
        self.assertEqual(self.decision()[2][-1], 192*M)
        self.split(30,40,122)
        self.assertEqual(self.decision()[2][-1], 128*M)

    def test_floor_and_unchanged_idle_check(self):
        _, delay, req = self.decision()
        self.assertEqual(delay, .05)
        plan = forecast_plan(self.config,self.snap,*req)
        self.assertEqual([r["delta_kib"]//M for r in plan["branches"]], [128,128,-256])
        self.assertGreaterEqual(plan["branches"][2]["proposed_kib"]-4*G, 48*M)
        self.assertEqual(self.decision(active=())[1:], (.25,None))
        self.split(0,128,320)
        self.assertIsNotNone(self.decision(active=())[2])
        self.assertEqual(events.IDLE, 60)

    def schedule(self, growth=(104,8), *, prioritize=True, conflict=False):
        request = self.decision()[2]
        original = self.live.flush_many
        def flush(keys):
            original(keys)
            if len(self.live.history)==1:
                for r,amount in zip(self.rows,growth):
                    r["used_kib"] += amount*M
                    r["free_kib"] -= amount*M
                if conflict:
                    self.rows[2]["hard_kib"] += 64
        with patch.object(self.live,"flush_many",side_effect=flush):
            return sync.reconcile(self.live,self.journal,0,forecast=request,prioritize=prioritize)

    def deltas(self):
        self.assertFalse(self.journal.exists())
        self.assertLessEqual(max(self.live.history),self.limit)
        self.assertEqual(self.live.history[-1],self.limit)
        return [r["hard_kib"]-self.before[r["uuid"]] for r in self.rows]

    def test_retargets_only_unissued_credits(self):
        result = self.schedule()
        self.assertEqual(self.deltas(),[256*M,0,-256*M])
        self.assertEqual(len(result["changes"]),2)
        self.assertTrue(result["redirected"])
        self.assertEqual([n for _,n in self.live.flushed],[1,2])

    def test_reverse_order(self):
        self.schedule((8,104))
        self.assertEqual(self.deltas(),[0,256*M,-256*M])

    def test_near_tie_shares_first_grant(self):
        self.split(167,169,240)
        req = self.decision()[2]
        rows = forecast_plan(self.config,self.snap,*req)["branches"]
        self.assertGreater(rows[0]["delta_kib"],0)
        self.assertEqual(rows[0]["delta_kib"],rows[1]["delta_kib"])

    def test_active_writer_is_not_drained_when_idle_donor_exists(self):
        self.split(48,296,232)
        req = self.decision()[2]
        rows = forecast_plan(self.config,self.snap,*req)["branches"]
        self.assertEqual(rows[1]["delta_kib"],0)
        self.assertLess(rows[2]["delta_kib"],0)

    def test_no_redirect_on_tie(self):
        self.schedule((100,100))
        self.assertEqual(self.deltas(),[128*M,128*M,-256*M])

    def test_divergence_during_slow_fence(self):
        self.schedule((72,32))
        self.assertEqual(self.deltas(),[256*M,0,-256*M])

    def test_do_not_redirect_when_peer_is_also_low(self):
        self.schedule((72,33))
        self.assertEqual(self.deltas(),[128*M,128*M,-256*M])

    def test_do_not_redirect_on_moderate_consumption(self):
        self.schedule((62,10))
        self.assertEqual(self.deltas(),[128*M,128*M,-256*M])

    def test_similarly_busy_peer_keeps_grant(self):
        self.schedule((116,90))
        self.assertEqual(self.deltas(),[128*M,128*M,-256*M])

    def test_divergence_shortens_only_active_event_batches(self):
        self.split(170,190,216)
        _, delay, req = self.decision(active=(0,1,2))
        self.assertIsNone(req)
        self.assertEqual(delay,.05)
        self.split(192,192,192)
        self.assertEqual(self.decision(active=(0,1,2))[1],.25)

    def test_default_transaction_unaffected(self):
        self.schedule(prioritize=False)
        self.assertEqual(self.deltas(),[128*M,128*M,-256*M])

    def test_physical_reserve_limits_redirect(self):
        self.rows[0]["free_kib"] = G + (128+160)*M + 31
        self.schedule()
        self.assertEqual(self.deltas(),[160*M,96*M,-256*M])

    def test_random_growth_during_fence(self):
        rng = random.Random(190)
        revisions = 0
        for _ in range(500):
            for row in self.rows:
                row.update(used_kib=4*G, free_kib=8*G)
            self.split(128,128,320)
            # Vary the headroom above the initial grant, including partial
            # clusters. Both the limits and the available space must hold.
            for row in self.rows[:2]:
                row["free_kib"] = G + 256*M + rng.randrange(256*M)
            request = self.decision()[2]
            plan = forecast_plan(self.config,self.snap,*request)["branches"]
            recipients = [r for r in plan if r["delta_kib"] > 0]
            target = {r["uuid"]:r["proposed_kib"] for r in plan}
            for row,r in zip(self.rows,plan):
                row["hard_kib"] += min(0,r["delta_kib"])
                amount = rng.randrange(row["hard_kib"] - row["used_kib"] + 1)
                row["used_kib"] += amount
                row["free_kib"] -= amount
            current = {r["uuid"]:r["hard_kib"] for r in self.rows}
            revisions += sync.prioritize_grants(self.live,recipients,current,target)
            self.assertEqual(sum(target.values()),self.limit)
            self.assertEqual(target[self.rows[2]["uuid"]],current[self.rows[2]["uuid"]])
            for row,r in zip(self.rows,plan):
                value = target[row["uuid"]]
                self.assertEqual(value%64,0)
                self.assertEqual(value,self.before[row["uuid"]]+r["delta_kib"])
                self.assertGreaterEqual(value,row["hard_kib"])
                self.assertLessEqual(value-row["used_kib"],row["free_kib"]-G)
        self.assertGreater(revisions,0)
        self.assertLess(revisions,500)

    def test_out_of_band_stops_before_any_increase(self):
        with self.assertRaisesRegex(ValueError,"concurrent quota change"):
            self.schedule(conflict=True)
        self.assertEqual(len(self.live.history),1)
        self.assertTrue(self.journal.exists())

    def interrupt_revision(self, written):
        original = sync.durable
        writes = []
        def save(path, data):
            writes.append(data)
            if len(writes)==1 or written:
                original(path,data)
            if len(writes)==2:
                raise InterruptedError()
        with patch.object(sync,"durable",side_effect=save), self.assertRaises(InterruptedError):
            self.schedule()
        self.assertEqual(len(self.live.history),1)
        intent = json.loads(self.journal.read_text())
        self.assertEqual(intent["before"],self.before)
        self.assertEqual(sum(intent["after"].values()),self.limit)
        self.assertEqual(intent["after"],writes[int(written)]["after"])
        self.assertNotEqual(writes[0]["after"],writes[1]["after"])
        self.assertTrue(sync.reconcile(self.live,self.journal,0)["recovered"])
        self.assertEqual(self.deltas(),[0,0,0])

    def test_crash_before_revision(self):
        self.interrupt_revision(False)

    def test_crash_after_revision(self):
        self.interrupt_revision(True)

    def test_crash_after_first_partial_grant(self):
        self.rows[0]["free_kib"] = G + (128+160)*M
        self.live.fail = 2
        with self.assertRaises(InterruptedError):
            self.schedule()
        self.assertTrue(self.journal.exists())
        self.assertTrue(sync.reconcile(self.live,self.journal,0)["recovered"])
        self.assertEqual(self.deltas(),[160*M,96*M,-256*M])
