import copy
import io
import os
from pathlib import Path
import random
import tempfile
import unittest
from unittest.mock import Mock, patch

from mergerfs_quota import events as ev
from mergerfs_quota.__main__ import main
from mergerfs_quota.planner import forecast_plan, size
from mergerfs_quota.sync import reconcile
from test_sync import Model

G = ev.GIB
M = 1024


class Watermarks(unittest.TestCase):
    def setUp(self):
        self.live = Model()
        self.live.require_enforcement = Mock()
        self.cfg, self.snap = self.live.config, self.live.data
        self.cfg["layout"] = self.snap["layout"] = "project"
        self.snap["minfreespace_bytes"] = 16*G*1024
        self.rows = self.snap["branches"]
        for row, branch in zip(self.rows, self.cfg["branches"]):
            row.update(used_kib=100*G, unit_kib=64, free_kib=51*G)
            branch["reserve"] = "1GiB"
        self.split(15*G, 18*G, 18*G)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.journal = Path(tmp.name)/"pending.json"

    def split(self, *left):
        for r, amount in zip(self.rows, left):
            r["hard_kib"] = r["used_kib"] + amount
        self.cfg["limit"] = f"{sum(r['hard_kib'] for r in self.rows)}KiB"

    def decide(self, previous=0):
        return ev.proposal(self.cfg, self.snap, G, previous)

    def test_wide_and_live_gate(self):
        level, delay, req = self.decide()
        self.assertEqual((level,delay,req[-1]), (16*G,5,G))
        self.snap["minfreespace_bytes"] = 8*G*1024
        self.assertEqual(self.decide(), (8*G,5,None))
        self.assertEqual(self.decide(level), (8*G,5,None))

    def test_crossing_and_no_idle_churn(self):
        self.split(13*G,17*G,17*G)
        self.assertIsNone(self.decide()[2])
        level, _, req = self.decide(16*G)
        self.assertLess(level,8*G)
        self.assertEqual(req[-1],G)
        self.assertEqual(self.decide(level)[2], None)

    def test_low_and_zero_gate(self):
        self.split(64*M, 256*M, 256*M)
        for gate in (16*G,0):
            self.snap["minfreespace_bytes"] = gate*1024
            level, delay, req = self.decide()
            self.assertEqual((level, delay, req[-1]), (96*M,.25,128*M))
            result = forecast_plan(self.cfg, self.snap, *req)
            self.assertEqual(result["branches"][0]["delta_kib"], 128*M)
        self.split(0,0,0)
        self.assertEqual(self.decide(), (0,.25,None))

    def test_keep_last_create_candidate(self):
        self.split(0,16*G,2*G)
        req = self.decide()[2]
        rows = forecast_plan(self.cfg, self.snap, *req)["branches"]
        self.assertEqual([r["delta_kib"] for r in rows],[G,0,-G])

    def test_dispersed_create_and_stop(self):
        self.split(15*G,15*G,15*G)
        level = 0
        for _ in range(12):
            level, _, req = self.decide(level)
            if req is None:
                break
            result = reconcile(self.live, self.journal, 0, forecast=req)
            if result.get("skipped"):
                break
        else:
            self.fail("did not settle")
        self.assertTrue(any(r["hard_kib"]-r["used_kib"] >= 16*G for r in self.rows))

    def test_unsafe_inputs(self):
        for chunk in (0,63,G+1):
            with self.assertRaises(ValueError):
                ev.proposal(self.cfg,self.snap,chunk)
        self.split(15*G+1,18*G-1,18*G)
        with self.assertRaisesRegex(ValueError,"unaligned"):
            self.decide()
        self.split(15*G,18*G,18*G)
        self.rows[0]["free_kib"] = 16*G-64
        request = self.decide()[2]
        repaired = forecast_plan(self.cfg, self.snap, *request)
        self.assertEqual(repaired["branches"][0]["delta_kib"], -64)
        self.rows[0]["free_kib"] = 14*G-64
        with self.assertRaisesRegex(ValueError,"reserve"):
            forecast_plan(self.cfg, self.snap, *self.decide()[2])

    def test_random_alignment_reserve_and_window(self):
        rng = random.Random(17)
        for _ in range(500):
            self.split(*(64*rng.randrange(500000) for _ in self.rows))
            for r in self.rows:
                r["free_kib"] = G + r["hard_kib"]-r["used_kib"] + rng.randrange(2*G)
            self.snap["minfreespace_bytes"] = rng.choice([0,1,16*G*1024,16*G*1024+1])
            _, _, request = self.decide(rng.choice([0,16*G]))
            if not request:
                continue
            result = forecast_plan(self.cfg, self.snap, *request)
            rows = result["branches"]
            self.assertEqual(sum(r["delta_kib"] for r in rows),0)
            self.assertLessEqual(sum(max(0,r["delta_kib"]) for r in rows),request[-1])
            for r in rows:
                self.assertGreaterEqual(r["free_after_growth_kib"],G)
                self.assertGreaterEqual(r["proposed_kib"],r["used_kib"])
                self.assertEqual(r["proposed_kib"]%64,0)

    def test_pending_transaction_recovered_on_startup(self):
        for fail in (1,2):
            live = copy.deepcopy(self.live)
            live.fail = fail
            with self.assertRaises(InterruptedError):
                reconcile(live,self.journal,0,forecast=self.decide()[2])
            with patch.object(ev,"wait_for_check",return_value=None), patch.object(ev,"emit") as emit:
                ev.watch(live,self.journal,G,10,11)
            self.assertTrue(emit.call_args_list[0].kwargs["recovered"])
            self.assertFalse(self.journal.exists())
            self.assertLessEqual(max(live.history),size(self.cfg["limit"]))
            self.assertEqual(live.history[-1],size(self.cfg["limit"]))

    def test_overflow_rechecks_and_mount_failure_stops(self):
        self.split(18*G,18*G,18*G)
        def wake(*args):
            self.rows[0]["used_kib"] += 3*G
            return "overflow"
        self.live.require_enforcement.side_effect = [1,1,ValueError("mount changed")]
        with patch.object(ev,"wait_for_check",side_effect=wake), patch.object(ev,"emit") as emit:
            with self.assertRaisesRegex(ValueError,"mount changed"):
                ev.watch(self.live,self.journal,G,10,11)
        self.assertTrue(any("warning" in call.kwargs for call in emit.call_args_list))
        self.assertEqual(emit.call_args.kwargs["reason"], "overflow")
        self.assertFalse(self.journal.exists())


class Notifications(unittest.TestCase):
    def test_parser(self):
        msg = ev.HEADER.pack(32,3,0,24,2,-1,1) + bytes(8)
        self.assertFalse(ev.overflowed(msg*2))
        self.assertTrue(ev.overflowed(msg + ev.HEADER.pack(24,3,0,24,0x4000,-1,0)))
        for bad in (b"",msg[:-1],msg+b"x",ev.HEADER.pack(24,2,0,24,2,-1,0),
                    ev.HEADER.pack(0,3,0,24,2,-1,0),ev.HEADER.pack(24,3,0,25,2,-1,0)):
            with self.assertRaises(ValueError):
                ev.overflowed(bad)

    def test_continuous_input_is_bounded(self):
        with patch("os.read",return_value=ev.HEADER.pack(24,3,0,24,2,-1,1)) as read:
            self.assertFalse(ev.drain(9))
            self.assertEqual(read.call_count,32)

    def test_stop_precedes_event_and_does_not_wait_for_idle(self):
        rd, wr = os.pipe()
        self.addCleanup(os.close,rd)
        self.addCleanup(os.close,wr)
        os.write(wr,b"x")
        self.assertIsNone(ev.wait_for_check(wr,rd,5,False))

    def test_mark_failure_closes_group(self):
        with patch.object(ev.c,"CDLL") as factory, patch("os.close") as close:
            lib = factory.return_value
            lib.fanotify_init.return_value = 42
            lib.fanotify_mark.side_effect = [0,-1]
            with self.assertRaisesRegex(OSError,"fanotify_mark"), ev.notifications([7,8]):
                self.fail()
            close.assert_called_once_with(42)
            self.assertEqual(lib.fanotify_mark.call_args.args[-2:], (8,None))

    def test_pool_replacement(self):
        live = object.__new__(ev.EventLive)
        live.config = {"pool":"/"}
        with patch.object(ev.Live,"require_enforcement",return_value=7), patch.object(
                ev,"mount_id",side_effect=[10,11]):
            live.require_enforcement()
            with self.assertRaisesRegex(ValueError,"instance changed"):
                live.require_enforcement()

    def test_command_guards(self):
        with patch("sys.stderr",io.StringIO()):
            for options in ([],["--execute","--pipeline"],["--execute","--sample-ms","10"]):
                with self.assertRaises(SystemExit):
                    main(["events","config.json",*options])
        with self.assertRaisesRegex(ValueError,"project directory"):
            ev.serve({}, G)
