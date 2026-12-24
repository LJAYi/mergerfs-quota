"""Restartable shrink-before-grow protocol, single administrative writer."""
import json
from contextlib import ExitStack
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import NamedTuple

from .live import QuotaRace
from .planner import bounds, demand_plan, forecast_plan, inspect, plan, require_dynamic


class Recall(NamedTuple):
    """A single redirected grant returning to its original recipient."""
    targets: dict
    chunk: int
    window: int


def durable(path, data):
    if data is None:
        path.unlink()
    else:
        tmp = tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False)
        try:
            with tmp:
                json.dump(data, tmp)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
        except BaseException:
            Path(tmp.name).unlink(missing_ok=True)
            raise
    fd = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def recover(live, journal, snap):
    """Only undo a raced shrink whose old allowance is still entirely available."""
    require_dynamic(live.config)
    old = json.loads(journal.read_text())
    if "initialize" in old:
        raise ValueError("offline initialization or resize unfinished, resume the original offline command")
    result = inspect(live.config, snap)
    limit = result["limit_kib"]
    current = {r["uuid"]: r["hard_kib"] for r in result["branches"]}
    # A handoff replaces 'before' with 'midpoint' so older services refuse
    # to recover a journal containing a second, still unflushed generation.
    chained = "midpoint" in old or "prior" in old
    if chained and (set(old) != {"config", "midpoint", "after", "prior", "window_kib"}
                    or not isinstance(old["prior"], dict) or not old["prior"]):
        raise ValueError("invalid pipeline journal")
    before, after = old["midpoint" if chained else "before"], old["after"]
    prior = old.get("prior", {})
    if (old["config"] != live.config or any(
            not isinstance(d, dict) or d.keys() != current.keys()
            or any(type(v) != int or v < 4 for v in d.values())
            for d in (before, after)) or sum(before.values()) > limit
            or sum(after.values()) != limit
            or any(v not in (before[k], after[k], prior.get(k)) for k, v in current.items())):
        raise ValueError("pending transaction conflicts with live quotas or config")
    if sum(current.values()) > limit:
        raise ValueError("current limits exceed target")
    resume = None
    if "window_kib" in old:
        window = old["window_kib"]
        moved = sum(max(0, before[k] - after[k]) for k in before)
        step = max(r.get("unit_kib", 4) for r in snap["branches"])
        if (type(window) != int or not 0 < moved <= window or sum(before.values()) != limit
                or any(k not in before or type(v) != int or v < step or v % step
                       or not v < before[k] <= after[k] for k, v in prior.items())
                or sum(before[k] - v for k, v in prior.items()) > window
                or any(v % step for limits in (before, after) for v in limits.values())):
            raise ValueError("invalid bounded transaction")
        # Until the first increase it is safe to restore the original limits.
        # After an increase only finish outstanding increases.
        started = any(current[k] > before[k] for k in current)
        resume = after if started else before
        # A reserve repair can start with an infeasible before image. Only
        # continue shrinking to the recorded target before ANY grant, without
        # a pipeline, when all live usage still fits. The journal stays intact.
        resume_donors = False
        if (not started and not chained and live.config.get("layout") == "project"
                and all(r["used_kib"] <= min(r["hard_kib"], after[r["uuid"]])
                        for r in result["branches"])
                and any(before[r["uuid"]] - r["used_kib"] > r["free_kib"] - r["reserve_kib"]
                        for r in result["branches"])):
            check_reserves(result["branches"], after)
            resume = after
            resume_donors = True
        if ((not resume_donors and any(current[k] > resume[k] for k in current))
                or (started and any(current[k] < before[k] for k in prior))):
            raise ValueError("out-of-order bounded transaction")
    # A process may have died after setquota and before syncfs. Fence previous
    # changes before replacing the journal, even if the next plan is a no-op.
    # A rollback can also die after restoring 'before' but before syncfs.
    # The live value alone cannot prove persistence in either direction.
    live.flush_many([key for key in current if after[key] != before[key] or key in prior])
    repairs = [r for r in result["branches"] if r["used_kib"] > r["hard_kib"]]
    if repairs and (any(current[k] > before[k] for k in current) or any(
            r["used_kib"] > before[r["uuid"]] for r in repairs)):
        raise ValueError("overage not explained by interrupted shrink")
    for r in repairs:
        key = r["uuid"]
        now = inspect(live.config, live.snapshot())
        if {v["uuid"]: v["hard_kib"] for v in now["branches"]} != current:
            raise ValueError("concurrent quota change during recovery")
        live.change(key, current[key], before[key], r["reserve_kib"])
        live.flush(key)
        current[key] = before[key]
    return [r["name"] for r in repairs], current, resume


def reconcile(live, journal, threshold, *, demand=None, forecast=None, follow=None,
              prioritize=False):
    require_dynamic(live.config)
    delays = (0.025, 0.1, 0.25)
    completed = []
    for attempt in range(len(delays) + 1):
        try:
            result = transaction(live, journal, threshold, demand=demand, forecast=forecast,
                                 follow=follow, completed=completed, prioritize=prioritize)
            if completed:
                result["pipelined"] = completed
            if attempt:
                result["allocation_retries"] = attempt
            return result
        except QuotaRace:
            if attempt == len(delays):
                raise
            time.sleep(delays[attempt])


def create_pressure(result):
    """Cross the create threshold promptly, with hysteresis for small refills."""
    minimum = result.get("minfreespace_kib", 0)
    if not minimum:
        return False
    buffer = max(result["unit_kib"], minimum // 8)
    for row in result["branches"]:
        slack = row["hard_kib"] - row["used_kib"]
        target = row["proposed_kib"] - row["used_kib"]
        if (slack < minimum <= target or
                (minimum <= slack < minimum + buffer and target >= minimum + 2 * buffer)):
            return True
    return False


def flush_donors(live, keys, pair):
    """Observe a pair during a slow fence. Only the main thread mutates quotas."""
    previous = getattr(live, "_quota_observer", None)
    if (len(pair) != 2 or not hasattr(live, "counter")
            or (previous is not None and previous.is_alive())):
        live.flush_many(keys)
        return None
    ids = tuple(r["uuid"] for r in pair)
    stop = threading.Event()
    samples = []
    errors = []
    pins = ExitStack()

    def observe():
        try:
            # Limit attempts, not syscall duration. Late samples are discarded.
            for _ in range(20):
                if stop.wait(.05):
                    return
                values = {}
                for key in ids:
                    if stop.is_set():
                        return
                    values[key] = read(key)
                samples.append((time.monotonic(), values))
        except Exception as exc:
            errors.append(exc)
        finally:
            pins.close()

    try:
        read = live.pin_counters(ids, pins) if hasattr(live, "pin_counters") else live.counter
        observer = threading.Thread(target=observe, name="quota-fence", daemon=True)
        live._quota_observer = observer
        observer.start()
    except BaseException:
        pins.close()
        raise
    try:
        live.flush_many(keys)
    finally:
        stop.set()
        observer.join(.01)
    if observer.is_alive():
        return None
    if errors:
        raise errors[0]
    if len(samples) >= 2 and time.monotonic() - samples[-2][0] <= .15:
        return samples[-2][1]
    return None


def prioritize_grants(live, recipients, current, target, recent=None):
    """Reassign only unissued grants after a slow shrink, never donor limits."""
    now = bounds(live.config, live.snapshot())
    rows = {r["uuid"]: r for r in now["branches"]}
    if {k: r["hard_kib"] for k, r in rows.items()} != current:
        raise ValueError("concurrent quota change before grant")
    if recent and any(hard != current[k] for k, (_,hard) in recent.items()):
        raise ValueError("concurrent quota change during donor flush")

    def left(r):
        return current[r["uuid"]] - rows[r["uuid"]]["used_kib"]

    # Both writers can still be active at the instant a long fence ends.
    # Allow one more interval only with comparable, substantial headroom
    # and no clear leader. Never wait on a depleted or rapidly draining pair.
    late = False
    if recent and len(recipients)==2:
        def can_wait(r):
            k = r["uuid"]
            tail = rows[k]["used_kib"] - recent[k][0]
            spent = rows[k]["used_kib"] - r["used_kib"]
            return (r["delta_kib"] <= 2*left(r) <= 2*r["delta_kib"]
                    and 2*spent >= left(r) and 0 < 3*tail <= left(r))
        if all(can_wait(r) for r in recipients):
            recent = {k:(row["used_kib"],current[k]) for k,row in rows.items()}
            time.sleep(.05)
            rows = {r["uuid"]:r for r in bounds(live.config,live.snapshot())["branches"]}
            if {k:r["hard_kib"] for k,r in rows.items()} != current:
                raise ValueError("concurrent quota change during final sample")
            late = True

    first = min(recipients, key=left)
    key = first["uuid"]
    growth = rows[key]["used_kib"] - first["used_kib"]
    if growth <= 0:
        return False
    step = now["unit_kib"]
    room = rows[key]["free_kib"] - rows[key]["reserve_kib"] + rows[key]["used_kib"] - target[key]
    moved = 0
    for r in recipients:
        other = r["uuid"]
        if other == key:
            continue
        peer_growth = rows[other]["used_kib"] - r["used_kib"]
        # A quiet sample is weak evidence when the two writers consumed
        # almost the same amount and have comparable remaining balances.
        close = (4 * peer_growth >= 3 * growth and 4 * left(first) >= 3 * left(r)
                 and left(r)-left(first) < max(step, r["delta_kib"]//8))
        if close and not late:
            continue
        # The first writer spent at least its remaining balance during
        # this fence. A peer with most of a grant still in hand can yield
        # even before their balances diverge by a full factor of two.
        urgent = (growth >= left(first) and 2 * peer_growth < growth
                  and left(r) > left(first) and 4 * left(r) >= 3 * r["delta_kib"])
        # The whole-fence average hides a writer that has finished. Only
        # redirect its pending share if it retained room and the other
        # recipient is still consuming a material amount near the end.
        paused = (recent and growth >= left(first)
                  and left(r) > left(first) and 2 * left(r) >= r["delta_kib"]
                  and rows[other]["used_kib"] == recent[other][0]
                  and rows[key]["used_kib"] - recent[key][0] >= max(step, first["delta_kib"]//32))
        slowed = (late and left(r) > left(first)
                  and rows[key]["used_kib"] - recent[key][0] >= max(step, first["delta_kib"]//32)
                  and 4 * (rows[other]["used_kib"] - recent[other][0])
                  <= rows[key]["used_kib"] - recent[key][0])
        if (not urgent and not paused and not slowed and (left(r) <= max(2 * left(first), r["delta_kib"] // 4)
                            or 4 * peer_growth >= 3 * growth)):
            continue
        take = min(r["delta_kib"], room - moved) // step * step
        if late:
            # A single late observation never justifies redirecting more
            # than half, or leaving less than 1.25 shares for a restart.
            take = min(take, r["delta_kib"]//2, left(r)-r["delta_kib"]//4)//step*step
        if take <= 0:
            continue
        target[other] -= take
        r["delta_kib"] -= take
        r["redirect_reason"] = ("late" if late else "urgent" if urgent
                                else "paused" if paused else "imbalance")
        r["redirect_kib"] = take
        r["redirect_used_kib"] = rows[other]["used_kib"]
        moved += take
    if not moved:
        return False
    target[key] += moved
    first["delta_kib"] += moved
    check_reserves(rows.values(), target)
    return True


def transaction(live, journal, threshold, *, demand=None, forecast=None,
                follow=None, completed=None, prioritize=False):
    require_dynamic(live.config)
    if follow is not None and completed is None:
        raise ValueError("pipeline requires a completion log")
    config = live.config
    snap = live.snapshot()
    recovering = journal.exists()
    repairs = []
    resume = None
    if recovering:
        repairs, expected, resume = recover(live, journal, snap)
        snap = live.snapshot()
    # Finish interrupted transactions with the ordinary recovery algorithm.
    if not recovering and forecast:
        result = forecast_plan(config, snap, *forecast)
    elif not recovering and demand:
        result = demand_plan(config, snap, *demand)
    else:
        result = plan(config, snap)
    limit = result["limit_kib"]
    rows = result["branches"]
    if resume is not None:
        for row in rows:
            new = resume[row["uuid"]]
            delta = new - row["hard_kib"]
            if new < row["used_kib"] or new - row["used_kib"] > row["free_kib"] - row["reserve_kib"]:
                missing = new - row["used_kib"] - row["free_kib"] + row["reserve_kib"]
                if new < row["used_kib"]:
                    raise ValueError(f"cannot resume below usage on {row['name']}")
                raise ValueError(f"cannot resume within physical reserve on {row['name']}: "
                                 f"free at least {missing} KiB and retry with pending.json intact")
            row.update(proposed_kib=new, delta_kib=delta)
    current = {r["uuid"]: r["hard_kib"] for r in rows}
    target = {r["uuid"]: r["proposed_kib"] for r in rows}
    if recovering and current != expected:
        raise ValueError("concurrent quota change after recovery")
    if sum(current.values()) > limit or (not recovering and sum(current.values()) != limit):
        raise ValueError("initial total must equal configured limit")
    changed = sorted((r for r in rows if r["delta_kib"]), key=lambda r: r["delta_kib"])
    urgent = create_pressure(result)
    pressure = urgent or any(
        (r["hard_kib"] - r["used_kib"] <= min(threshold, r["hard_kib"] // 10)
         and r["delta_kib"] > 0) or
        r["free_kib"] - r["reserve_kib"] < r["hard_kib"] - r["used_kib"]
        for r in rows)
    details = {}
    if "create" in result:
        details.update(minfreespace_bytes=result["minfreespace_bytes"],
                       create=result["create"], create_pressure=urgent)
    if not recovering and (not changed or
                           (not demand and not forecast and not pressure and
                            all(abs(r["delta_kib"]) < threshold for r in changed))):
        return dict(changes=[], skipped=True, total_kib=limit, **details)
    window = forecast[-1] if forecast and not recovering else None
    prior = {}
    previous = None
    while True:
        if changed and resume is None:
            # The live map advances with every change. A revised grant must
            # retain the original full before image, including all donors.
            intent = dict(config=config, before=current.copy(), after=target.copy())
            if window is not None:
                intent["window_kib"] = window
            if prior:
                intent["midpoint"] = intent.pop("before")
                intent["prior"] = prior
            durable(journal, intent)

        donors = [r for r in changed if r["delta_kib"] < 0]
        recipients = [r for r in changed if r["delta_kib"] > 0]
        recall = None
        if isinstance(forecast, Recall) and not recovering and changed:
            donor, = donors
            receiver, = recipients
            recall = donor["uuid"], receiver["uuid"]
        apply_phase(live, donors, current, target, limit, recall=recall)
        # Pending increases are disjoint from these donors. The shared fence
        # commits the previous increases and makes this step's credits safe.
        revise = prioritize and window and not recovering and follow is None and len(recipients) > 1
        recent = flush_donors(live, list(prior) + [r["uuid"] for r in donors],
                              recipients if revise else ())
        if revise and prioritize_grants(live, recipients, current, target, recent):
            # Both intents have the same before image and durable reductions.
            # Persist the revised destination before issuing even one increase.
            durable(journal, dict(intent, after=target))
            details["redirected"] = True
            winner = next(r for r in recipients if target[r["uuid"]] > r["proposed_kib"])
            details["redirects"] = [
                dict(source=r["name"], destination=winner["name"], amount_kib=r["redirect_kib"],
                     used_kib=r["redirect_used_kib"], reason=r["redirect_reason"])
                for r in recipients if "redirect_kib" in r]
            recipients = [r for r in recipients if r["delta_kib"]]
            changed = donors + recipients
        if previous is not None:
            completed.append(previous)
        apply_phase(live, recipients, current, target, limit, recall=recall)
        entry = dict(changes=[dict(branch=r["name"], delta_kib=r["delta_kib"])
                              for r in changed],
                     recovered=recovering, repaired=repairs, total_kib=limit)
        prior = {r["uuid"]: r["hard_kib"] for r in recipients}
        # Limit a burst to eight transfers before returning to the main poll.
        if not follow or not window or not prior or len(completed) >= 7:
            break
        proposal = follow()
        if proposal is None:
            break
        # Before replacing the journal, verify the common midpoint. A
        # recipient must never shrink until its last increase is durable.
        snap = live.snapshot()
        verify_target(config, snap, target)
        next_rows = forecast_plan(config, snap, *proposal, window)["branches"]
        pending = sorted((r for r in next_rows if r["delta_kib"]), key=lambda r: r["delta_kib"])
        if not pending or any(r["uuid"] in prior and r["delta_kib"] < 0 for r in pending):
            break
        previous, changed = entry, pending
        target = {r["uuid"]: r["proposed_kib"] for r in next_rows}

    live.flush_many(list(prior))
    final = live.snapshot()
    verify_target(config, final, target)
    if details:
        state = inspect(config, final)
        details.update(final_create=state["create"],
                       final_minfreespace_bytes=state["minfreespace_bytes"])
        entry.update(details)
    if journal.exists():
        durable(journal, None)
    return entry


def apply_phase(live, rows, current, target, limit, *, recall=None):
    for r in rows:
        key = r["uuid"]
        actual = bounds(live.config, live.snapshot())["branches"]
        if any(x["hard_kib"] != current[x["uuid"]] for x in actual):
            raise ValueError("concurrent quota change")
        if recall:
            # Re-evaluate after writing the intent and again after syncfs.
            # No grant has been issued, so bounded recovery can still undo
            # the shrink. Other transfers, reserve repairs and recovery keep
            # their own rules.
            src, dst = recall
            left = {x["uuid"]:target[x["uuid"]]-x["used_kib"] for x in actual}
            if left[src] <= 0 or left[src] < left[dst] or left[src]*len(left) < sum(left.values()):
                raise QuotaRace("recall donor lost its surplus")
        if r["delta_kib"] > 0:
            check_reserves(actual, target)
        if sum(current.values()) + r["delta_kib"] > limit:
            raise ValueError("growth would exceed total")
        live.change(key, current[key], target[key], r["reserve_kib"])
        current[key] = target[key]


def verify_target(config, snapshot, target):
    final = bounds(config, snapshot)
    if final["hard_kib"] != final["limit_kib"] or any(
            r["hard_kib"] != target[r["uuid"]] for r in final["branches"]):
        raise ValueError("final readback mismatch")
    check_reserves(final["branches"], target)


def check_reserves(rows, target):
    for row in rows:
        if target[row["uuid"]] - row["used_kib"] > row["free_kib"] - row["reserve_kib"]:
            raise ValueError("physical reserve changed during transfer")
