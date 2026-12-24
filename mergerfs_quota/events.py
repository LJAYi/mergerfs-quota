"""Wake on backing filesystem changes. Only verified quotas authorize transfers."""
from contextlib import contextmanager, ExitStack
import ctypes as c
import json
import os
import select
import signal
import socket
import struct
import time

from .live import Live, exclusive, mount_id
from .planner import append_priority, append_thresholds, bounds, create_headroom, size, require_dynamic
from .predict import transfer_window
from .sync import Recall, reconcile

IDLE = 60
NORMAL = 5
URGENT = .25
CONTENDED = .05
GIB = size("1GiB")
TIGHT_WINDOW = size("128MiB")
EMERGENCY_WINDOW = 2 * TIGHT_WINDOW
HEADER = struct.Struct("=IBBHQii")  # linux/fanotify.h, metadata version 3
OVERFLOW = 0x4000


class EventLive(Live):
    identity = None

    def require_enforcement(self):
        pid = super().require_enforcement()
        fd = os.open(self.config["pool"], os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
        try:
            identity = (pid, mount_id(fd))
        finally:
            os.close(fd)
        if self.identity is not None and self.identity != identity:
            raise ValueError("mergerfs instance changed")
        self.identity = identity
        return pid


@contextmanager
def notifications(roots):
    libc = c.CDLL(None, use_errno=True)
    try:
        init, mark = libc.fanotify_init, libc.fanotify_mark
    except AttributeError as exc:
        raise ValueError("events requires Linux fanotify with FAN_REPORT_FID") from exc
    # CLOEXEC | NONBLOCK | REPORT_FID. No event opens a data descriptor.
    fd = init(0x203, os.O_RDONLY)
    if fd < 0:
        raise OSError(c.get_errno(), "fanotify_init failed, check kernel and permissions")
    try:
        for root in roots:
            # ADD | FILESYSTEM, MODIFY | CREATE. NULL selects the pinned root fd.
            if mark(fd, 0x101, c.c_uint64(0x102), root, None):
                raise OSError(c.get_errno(), "fanotify_mark failed on ext4 branch")
        yield fd
    finally:
        os.close(fd)


def overflowed(data):
    pos = 0
    overflow = False
    if not data:
        raise ValueError("unexpected fanotify EOF")
    while pos < len(data):
        if len(data) - pos < HEADER.size:
            raise ValueError("short fanotify metadata")
        length, version, _, meta, mask, fd, _ = HEADER.unpack_from(data, pos)
        if version != 3 or not HEADER.size <= meta <= length <= len(data) - pos or fd != -1:
            raise ValueError("invalid fanotify metadata")
        overflow |= bool(mask & OVERFLOW)
        pos += length
    return overflow


def drain(fd):
    # Bound work under a continuous stream. Unread events keep the fd ready.
    overflow = False
    for _ in range(32):
        try:
            data = os.read(fd, 65536)
        except BlockingIOError:
            break
        overflow |= overflowed(data)
    return overflow


@contextmanager
def shutdown():
    # Wake a blocking poll immediately without raising during a quota change.
    with ExitStack() as stack:
        rd, wr = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
        stack.callback(os.close, rd)
        stack.callback(os.close, wr)
        for sig in (signal.SIGTERM, signal.SIGINT):
            stack.callback(signal.signal, sig, signal.signal(sig, lambda *_: None))
        stack.callback(signal.set_wakeup_fd, signal.set_wakeup_fd(wr))
        yield rd


def wait_for_check(fd, stop, delay, follow):
    poll = select.poll()
    poll.register(stop, select.POLLIN)
    poll.register(fd, select.POLLIN)
    deadline = time.monotonic() + (URGENT if follow else IDLE)
    ready = dict(poll.poll(round((URGENT if follow else IDLE) * 1000)))
    if stop in ready:
        return None
    if fd not in ready:
        return "follow" if follow else "audit"
    # Keep marks installed while coalescing. Never slide the deadline on writes.
    poll.unregister(fd)
    if poll.poll(max(0, round(1000 * min(delay, deadline - time.monotonic())))):
        return None
    return "overflow" if drain(fd) else "event"


class TransferHistory:
    """Short-lived hints for scheduling, never an input to quota accounting."""
    def __init__(self, config):
        self.names = {b["uuid"]: b["name"] for b in config["branches"]}
        self.credited = set()
        self.lent = {}
        self.previous = None
        self.redirects = ()
        self.rebuilding = False
        self.create_thresholds = None
        self.create_retry_at = None

    def update_create_phase(self, state):
        thresholds = append_thresholds(state)
        if thresholds != self.create_thresholds:
            self.rebuilding = False
            self.create_retry_at = None
            self.create_thresholds = thresholds
        gate, entry, release = thresholds
        remaining = state["limit_kib"] - state["used_kib"]
        # After leaving create mode in the transition band, require a band
        # of actual space recovery before trying again. Quota transfers do
        # not change this watermark; a tiny deletion cannot undo appends.
        if (entry == release or remaining < entry or
                state["create"]["blocked_reason"] not in (None, "quota_split_or_alignment")):
            self.rebuilding = False
            self.create_retry_at = None
        elif state["create"]["eligible"]:
            self.rebuilding = False
        elif not self.rebuilding:
            if remaining < release and self.create_retry_at is None:
                self.create_retry_at = remaining + entry - gate
            if remaining >= max(release, self.create_retry_at or 0):
                self.rebuilding = True
                self.create_retry_at = None
        return self.rebuilding

    def defer_creates(self, state):
        return (self.create_retry_at is not None and not self.rebuilding
                and not state["create"]["eligible"]
                and state["limit_kib"] - state["used_kib"] < self.create_retry_at)

    def observe(self, snap):
        used = {r["uuid"]: r["used_kib"] for r in snap["branches"]}
        prior, self.previous = self.previous, used
        if self.lent:
            remaining = sum(r["hard_kib"] - r["used_kib"] for r in snap["branches"])
            if remaining >= 2*GIB*len(used) or remaining*1024 >= snap["minfreespace_bytes"]:
                self.lent.clear()
        if prior:
            for key, value in used.items():
                name = self.names[key]
                growth = value - prior[key]
                if growth <= 0:
                    self.credited.discard(name)
                if name in self.lent:
                    if growth < 0 or growth >= self.lent[name]:
                        del self.lent[name]
                    else:
                        self.lent[name] -= growth
        return prior

    def applied(self, changes, redirects=(), *, final_create=None):
        # Use the transaction's verified final snapshot, not only the next
        # event snapshot: a writer may immediately consume the new candidate.
        if final_create is not None and final_create["eligible"]:
            self.rebuilding = False
        # A redirected share can be recalled only until the next transfer.
        self.redirects = redirects
        for change in changes:
            name, delta = change["branch"], change["delta_kib"]
            if delta > 0:
                self.credited.add(name)
                self.lent.pop(name, None)
            elif delta < 0:
                self.credited.discard(name)
                self.lent[name] = self.lent.get(name, 0) - delta


def proposal(config, snap, chunk, previous=0, *, last_used=None, credited=(), lent=(), redirects=(),
             create_history=None):
    require_dynamic(config)
    state = bounds(config, snap)
    step, rows = state["unit_kib"], state["branches"]
    limit = state["limit_kib"]
    if state["hard_kib"] != limit or not step <= chunk <= GIB:
        raise ValueError("events requires complete hard limits and a chunk of one cluster to 1GiB")
    # The mounted create threshold is unchanged. In the narrow transition
    # band, share slack as in append-only mode instead of rebuilding a gate.
    rebuilding = create_history.update_create_phase(state) if create_history is not None else False
    deferred_create = create_history is not None and create_history.defer_creates(state)
    gate = 0 if deferred_create or append_priority(state, rebuilding=rebuilding) else state["minfreespace_kib"]
    maximum = window = transfer_window(limit, step, chunk)
    slack = [r["hard_kib"] - r["used_kib"] for r in rows]
    if any(r["hard_kib"] % step for r in rows):
        raise ValueError("unaligned quota")
    if any(left > r["free_kib"] - r["reserve_kib"] for r, left in zip(rows, slack)):
        # Recalculate the exact deficit from a fresh snapshot under the lock.
        return previous, URGENT, (None, maximum, maximum)
    average = sum(slack) // (len(rows) * step) * step
    # A zero create gate must not disable refills for existing files.
    level = gate if gate and average >= gate else min(gate or window, average // (2*step)*step)
    tight = average < 2*GIB or min(slack) <= 2*GIB
    if average < 2*GIB:
        window = min(window, max(step, TIGHT_WINDOW // step * step))
    cushion = create_headroom(state, window) if gate else 0
    delay = URGENT if tight else NORMAL
    # If dispersion alone blocks all creates, work towards a feasible create
    # plan one bounded transaction at a time. Never reduce the mount's gate.
    if gate and state["create"]["blocked_reason"] == "quota_split_or_alignment":
        return level, URGENT, (None, window, window)
    # Cover a crossing even when this batch also lowered the pool watermark.
    trigger = max(level, min(previous, gate or window))
    # When the entire remainder is below the create gate, protect appends
    # that actually grew since the preceding check. No rate or time estimate.
    # A quota transfer alone changes hard limits, never the used counters.
    growing = set()
    near_full = average < 2*GIB and sum(slack) < gate
    if last_used and near_full:
        growing = {r["uuid"] for r in rows if r["used_kib"] > last_used[r["uuid"]]}
        # Ignore slack changes caused by our own grants, but still handle
        # an exhausted branch even if its last attempted write failed.
        if not growing and min(slack) >= step:
            return level, delay, None
        # Uniform bursts can turn into a hot pair within one long batch.
        # Coalesce faster while a batch consumes >= 1/64 of the remainder.
        # This changes only the next event delay, never the idle audit.
        if growing and (len(growing) < len(rows) or min(slack) * 32 < average * 31
                        or 64 * sum(r["used_kib"] - last_used[r["uuid"]] for r in rows)
                        >= sum(slack)):
            delay = CONTENDED
    early = average * 7 // (8*step) * step
    # Before any lending, use the existing near-tie band as an earlier
    # trigger when idle surplus alone covers the entire emergency grant.
    # Don't start a small transfer that would tie up both fences.
    emergency = min(maximum, EMERGENCY_WINDOW, average * 3 // 2) // step * step
    advance = False
    if (1 < len(growing) < len(rows) and not lent and not credited
            and emergency > window and min(slack) > early):
        floor = (average + 4*step-1) // (4*step) * step
        spare = sum((left-floor) // step * step for r,left in zip(rows,slack)
                    if left > average and r["uuid"] not in growing)
        first_level = average * 15 // (16*step) * step
        eligible = first_level + average // (32*step)*step
        room = sum((r["free_kib"]-r["reserve_kib"]-left)//step*step
                   for r,left in zip(rows,slack) if r["uuid"] in growing and left <= eligible)
        if min(spare,room) >= emergency:
            early = first_level
            advance = True
    # After a shared grant, one writer may stop with an oversized balance.
    # Let the sole remaining recipient draw on that surplus before it
    # crosses the regular low watermark. No rate estimate or extra timer.
    lone = (len(growing) == 1 and average >= step
            and any(r["name"] in credited and r["uuid"] in growing for r in rows)
            and any(r["uuid"] not in growing and left * 2 >= average * 3
                    for r,left in zip(rows,slack)))
    if lone:
        early = average * 5 // (4*step) * step
    # Shrinking a donor can itself put it below the early trigger. Don't
    # fund that reversal from active peers unless consumption takes the
    # lead or the ordinary low watermark is reached. Idle surplus is safe.
    deferred = set()
    if lent and growing and not any(left > average and r["uuid"] not in growing
                                    for r, left in zip(rows, slack)):
        growth = {r["uuid"]: r["used_kib"] - last_used[r["uuid"]]
                  for r in rows if r["uuid"] in growing}
        total = sum(growth.values())
        deferred = {r["uuid"] for r, left in zip(rows, slack)
                    if r["name"] in lent and left > trigger and r["uuid"] in growth
                    and growth[r["uuid"]]*len(growth) <= total}
    refill = any(r["uuid"] in growing and r["uuid"] not in deferred
                 and left <= early and (lone or left < average)
                 and r["free_kib"] - r["reserve_kib"] - left >= step
                 for r, left in zip(rows, slack))
    # Only draw a larger grant when at least one above-average donor has
    # stopped consuming quota. A slower peer may supplement a short grant below.
    idle = {r["uuid"] for r, left in zip(rows, slack)
            if refill and left > average and r["uuid"] not in growing}
    if idle:
        window = max(window, emergency)
    # Two active writers can straddle the trigger by a single cluster.
    # Include the near tie so that neither loses the entire first grant.
    band = 32 if advance else 16
    cutoff = early + average // (band*step)*step if window > TIGHT_WINDOW and idle else early
    targets = {}
    for r, left in zip(rows, slack):
        used, hard = r["used_kib"], r["hard_kib"]
        if refill and r["uuid"] in growing and r["uuid"] not in deferred and left <= cutoff:
            # Leave a buffer above the mean, bounded by one transfer window.
            target = hard + window if idle else used + average + min(window, average // (2*step)*step)
        elif left <= trigger and left < average and (not growing or left < step or r["uuid"] in growing):
            goal = min(average, trigger + window)
            target = used + goal
        else:
            # Protect existing create candidates and leave donors their share.
            keep = max(average, min(left, gate + cushion) if left >= gate else 0)
            if refill and left > average:
                quarters = 1 if r["uuid"] in idle else 3
                keep = (average * quarters + 4*step-1) // (4*step) * step
                if r["uuid"] in growing and r["name"] in lent:
                    keep = average
            if r["uuid"] in growing and (idle or r["name"] in credited):
                # Prefer waiting for an idle donor to taking a live writer's
                # space back. With no idle donor retain the RC18 protection.
                keep = left
            target = min(hard, used + keep)
        targets[r["uuid"]] = target
    # Only return an actual redirected share, once. Do not infer resumption
    # from writes that were already observed during the donor fence.
    if redirects and near_full and growing:
        by_name = {r["name"]:(r,left) for r,left in zip(rows,slack)}
        for move in redirects:
            src,low = by_name[move["source"]]
            dst,high = by_name[move["destination"]]
            if (src["uuid"] not in growing or src["used_kib"] <= move["used_kib"]
                    or low > early or high <= average or low >= average):
                continue
            amount = min(move["amount_kib"], TIGHT_WINDOW, maximum, high-average,
                         (high-low)//2, src["free_kib"]-src["reserve_kib"]-low)//step*step
            if amount:
                recall = {r["uuid"]:r["hard_kib"] for r in rows}
                recall[src["uuid"]] += amount
                recall[dst["uuid"]] -= amount
                return level, CONTENDED, Recall(recall, amount, amount)
    if not any(targets[r["uuid"]] > r["hard_kib"] for r in rows):
        return level, delay, None
    if idle and window > TIGHT_WINDOW:
        # When two hot writers share a grant, a single idle donor can
        # leave the first transfer too small. Use idle credit first, then
        # only the missing part from much slower, above-average writers.
        receivers = [r for r in rows if targets[r["uuid"]] > r["hard_kib"]]
        gap = window - sum(r["hard_kib"]-targets[r["uuid"]] for r in rows
                           if r["uuid"] in idle)
        if gap > 0 and len(receivers) >= 2:
            peak = max(r["used_kib"]-last_used[r["uuid"]] for r in receivers)
            floor = (average + 2*step-1) // (2*step) * step
            for r, left in sorted(zip(rows, slack), key=lambda p: -p[1]):
                key = r["uuid"]
                if (left <= average or key in idle or r["name"] in credited or r["name"] in lent
                        or 4*(r["used_kib"] - last_used[key]) >= 3*peak):
                    continue
                take = min(gap, (left - floor) // step * step)
                targets[key] -= take
                gap -= take
    # A protected create candidate can skew the average so far that no
    # other disk is allowed to lend. Keep one candidate and use only idle
    # surplus above the low watermark. If every other branch is also
    # below it, split only the gap between the richest idle and poorest.
    active_low = last_used and any(left <= 2*GIB and r["used_kib"] > last_used[r["uuid"]]
                                   for left, r in zip(slack, rows))
    offered = sum(max(0,r["hard_kib"]-targets[r["uuid"]]) for r in rows)
    if (gate and sum(slack) >= gate and
            ((not offered and min(slack) < min(GIB, level)) or
             (active_low and offered < window//2))):
        protected = slack.index(max(slack))
        for i, (r, left) in enumerate(zip(rows, slack)):
            key = r["uuid"]
            if (i == protected or targets[key] != r["hard_kib"]
                    or (last_used and r["used_kib"] > last_used[key])):
                continue
            spare = (left - level) // step * step
            if spare > 0:
                targets[key] -= min(spare, window)
        offered = sum(max(0,r["hard_kib"]-targets[r["uuid"]]) for r in rows)
        if not offered or (active_low and offered < window//2):
            # Do not balance low idle branches repeatedly on each audit.
            # Only rescue an exhausted or growing writer and split a single
            # gap. A second low writer must not lend its credit back.
            candidates = [i for i, r in enumerate(rows)
                          if targets[r["uuid"]] > r["hard_kib"]
                          and (slack[i] < step or
                               (last_used and r["used_kib"] > last_used[r["uuid"]]))
                          and r["free_kib"] - r["reserve_kib"] - slack[i] >= step]
            donors = [i for i, r in enumerate(rows) if i != protected
                      and (not last_used or r["used_kib"] <= last_used[r["uuid"]])]
            if candidates and donors:
                dest = min(candidates, key=slack.__getitem__)
                src = max(donors, key=slack.__getitem__)
                spare = (slack[src] - slack[dest]) // (2*step) * step
                # Wait for a useful batch, bounded by a quarter of the idle
                # donor's balance. Equalize at most half the gap as before;
                # don't concentrate credit and then immediately recall it.
                # The floor shrinks to one cluster near exhaustion, so the
                # last usable credit is still available to a depleted writer.
                batch = max(step, min(TIGHT_WINDOW, window, slack[src] // 4)
                            // step * step)
                if (spare > offered and spare >= batch
                        and slack[dest] * 8 <= slack[src] * 7):
                    targets = {r["uuid"]: r["hard_kib"] for r in rows}
                    targets[rows[src]["uuid"]] -= min(spare, window)
                    targets[rows[dest]["uuid"]] += min(spare, window)
    return level, delay, (targets, window, window)


def emit(**record):
    print(json.dumps(record), flush=True)


def notify_ready():
    address = os.environ.get("NOTIFY_SOCKET")
    if address:
        if address.startswith("@"):
            address = "\0" + address[1:]
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel:
            channel.sendto(b"READY=1", address)


def watch(live, journal, chunk, fd, stop):
    require_dynamic(live.config)
    level = 0
    history = TransferHistory(live.config)
    reason = "startup"
    counts = dict(checks=0, transfers=0, events=0, audits=0, overflows=0)
    while reason:
        live.require_enforcement()
        if journal.exists():
            emit(reason="recovery", **reconcile(live, journal, 0))
        snap = live.snapshot()
        last_used = history.observe(snap)
        level, delay, request = proposal(live.config, snap, chunk, level,
                                         last_used=last_used, credited=history.credited,
                                         lent=history.lent, redirects=history.redirects,
                                         create_history=history)
        counts["checks"] += 1
        counts["events"] += int(reason in ("event", "overflow"))
        counts["audits"] += int(reason == "audit")
        counts["overflows"] += int(reason == "overflow")
        if reason == "overflow":
            emit(warning="fanotify queue overflow, rechecked all branches")
        changed = False
        recovered = False
        started = time.monotonic()
        if request:
            result = reconcile(live, journal, 0, forecast=request,
                               prioritize=(request[0] is not None and delay <= URGENT
                                           and TIGHT_WINDOW < request[-1] <= EMERGENCY_WINDOW))
            recovered = result.get("recovered", False)
            if recovered:
                # A retry may merely restore a partially reduced donor.
                # Record the net grant relative to the pre-attempt snapshot.
                before = {r["uuid"]: r["hard_kib"] for r in snap["branches"]}
                result["recovery_changes"] = result["changes"]
                result["changes"] = [
                    dict(branch=history.names[r["uuid"]], delta_kib=r["hard_kib"]-before[r["uuid"]])
                    for r in live.snapshot()["branches"] if r["hard_kib"] != before[r["uuid"]]]
            changed = bool(result["changes"])
            if changed:
                history.applied(result["changes"], result.get("redirects", ()),
                                final_create=result.get("final_create"))
            if changed or result.get("recovered"):
                counts["transfers"] += int(changed)
                emit(reason=reason, watermark_kib=level, window_kib=request[-1], **result)
        if reason == "startup":
            notify_ready()
            emit(ready=True, watermark_kib=level, merge_ms=round(delay*1000))
        # A slow transaction already coalesced events during both fences.
        # Count that time once, and only accelerate a post-transfer check.
        if changed and delay <= URGENT:
            delay = max(0, delay - (time.monotonic() - started))
        reason = wait_for_check(fd, stop, delay, changed or recovered)
    emit(**counts)


def serve(config, chunk):
    require_dynamic(config)
    if config.get("layout") != "project":
        raise ValueError("events requires a project directory pool")
    with exclusive() as state, EventLive(config) as live:
        if not max(live.units.values()) <= chunk <= GIB:
            raise ValueError("events chunk must be between one cluster and 1GiB")
        live.require_enforcement()
        with shutdown() as stop, notifications(live.fds.values()) as fd:
            watch(live, state / "pending.json", chunk, fd, stop)
    return 0
