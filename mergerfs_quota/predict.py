"""Proactive quota transfers for an unmodified mergerfs, without file scans."""
from collections import deque
import json
import os
from pathlib import Path
import signal
import time

from .demand import mount_records
from .live import Live, exclusive
from .planner import bounds, plan, size, require_dynamic
from .sync import create_pressure, reconcile


class PredictLive(Live):
    flush_seconds = 0.0

    def flush_many(self, keys):
        if not keys:
            return
        start = time.perf_counter_ns()
        super().flush_many(keys)
        # Measure wall time for a successful barrier, not summed worker time.
        # React to spikes immediately and decay over subsequent barriers.
        elapsed = (time.perf_counter_ns() - start) / 1e9
        self.flush_seconds = max(elapsed, self.flush_seconds * .75)

    def require_enforcement(self):
        if self.config.get("layout") == "project":
            # Includes the mount checks and active project policy guards.
            return super().require_enforcement()
        mount_records(Path("/proc/self/mountinfo").read_text().splitlines(),
                      self.config["pool"], self.roots.values())
        for name, value in (("moveonenospc", "false"), ("cache.files", "off"),
                            ("statfs", "full")):
            if os.getxattr(self.control, "user.mergerfs." + name) != value.encode():
                raise ValueError(f"predict requires {name}={value}")
        return super().require_enforcement()


class Forecast:
    """Transfer only below a low watermark. Aim for the full high watermark."""
    def __init__(self, counters, step, chunk, minimum=0):
        if chunk < step:
            raise ValueError("chunk below allocation unit")
        self.step, self.chunk = step, chunk
        self.minimum = minimum
        self.start = self.previous = counters
        self.samples = deque(maxlen=4)
        self.refilling = False
        self.transfer_seconds = 0.0

    def observe_transfer(self, seconds):
        # Include journal persistence, validation and scheduler stalls. Bound
        # the impact of a single outlier by decaying on each completed move.
        self.transfer_seconds = max(seconds, self.transfer_seconds * .75)

    def _headroom(self, counters, recent, budget):
        """Equal time to exhaustion, smoothing batches of similar-size files."""
        created = {k: v[2] - self.start[k][2] for k, v in counters.items()}
        written = {k: v[0] - self.start[k][0] for k, v in counters.items()}
        files, total = sum(created.values()), sum(written.values())
        volume = sum(recent.values())

        def uniform(amounts, amount):
            return all(4 * abs(amounts[k] * files - amount * n) <= amount * n
                       for k, n in created.items())

        # The per-transaction cap is independent of the desired runway.
        # A 1 GiB window must not delay refills until below a 16 GiB gate.
        ceiling = max(self.chunk, self.minimum + max(self.minimum // 4, self.step))
        # Late starters can have similar rates but different totals. Either
        # signal can identify a uniform batch until a writer reaches its share.
        if (files and total and (uniform(written, total) or uniform(recent, volume))
                and all((written[k] + self.step) * files < (budget + total) * created[k]
                        for k in recent if recent[k])):
            return {k: min(ceiling, max(0, (budget + total) * n // files - written[k]))
                    for k, n in created.items()}
        return {k: min(ceiling, budget * g // volume) for k, g in recent.items()}

    def window(self, maximum, flush_seconds):
        """Keep a smaller display dip unless recent writes need a full batch."""
        if not self.samples or self.refilling:
            return maximum
        growing = {k for _, g in self.samples for k, n in g.items() if n}
        if len(growing) != 1:
            return maximum
        elapsed = sum(dt for dt, _ in self.samples)
        volume = sum(sum(g.values()) for _, g in self.samples)
        # Cover a two-phase transfer plus scheduling time. Freeze this
        # bound across handoffs so both generations fit the journal window.
        key, = growing
        used, hard, _ = self.previous[key]
        wait = max(.002 + 2 * flush_seconds, 2 * self.transfer_seconds)
        need = max(0, int(volume * wait / elapsed) - (hard - used))
        units = max(1, maximum * 3 // (4 * self.step), (need + self.step - 1) // self.step)
        return min(maximum, units * self.step)

    def update(self, counters, elapsed, flush_seconds=0.0):
        growth = {k: max(0, v[0] - self.previous[k][0]) for k, v in counters.items()}
        if any(v[0] < self.previous[k][0] or v[2] < self.previous[k][2]
               for k, v in counters.items()):
            self.samples.clear()
            self.start = counters
        creating = any(v[2] > self.previous[k][2] for k, v in counters.items())
        self.previous = counters
        self.samples.append((max(elapsed, .000001), growth))
        # Long barriers can make four samples span most of a write burst.
        # Discard stale rates but keep at least two observations for jitter.
        # One long transaction already provides a full rate sample. Mixing
        # in the previous burst can keep sending credits to a finished file.
        keep = 1 if self.transfer_seconds and elapsed >= .025 and any(growth.values()) else 2
        while (flush_seconds and len(self.samples) > keep
               and sum(dt for dt, _ in self.samples) > .025):
            self.samples.popleft()
        recent = {k: sum(g[k] for _, g in self.samples) for k in counters}
        active = any(recent.values())
        slack = {k: h-u for k, (u, h, _) in counters.items()}
        budget = sum(slack.values())
        step, chunk = self.step, self.chunk
        if active:
            self.refilling = False
            high = self._headroom(counters, recent, budget)
            seconds = sum(dt for dt, _ in self.samples)
            # Budget for the trailing fence, the next shrink and one extra
            # phase of jitter. Advance even when the old 75% cap was binding.
            runway = max(.075, 2 * seconds / len(self.samples))
            low = {}
            for k, g in recent.items():
                extra = int(g * 3 * max(0, flush_seconds - .002) / seconds)
                base = min(high[k] * 3 // 4, max(step, int(g * runway / seconds)))
                low[k] = min(high[k] * 7 // 8, base + extra)
                if self.transfer_seconds and g:
                    cover = int(g * 2 * self.transfer_seconds / seconds)
                    low[k] = max(low[k], min(high[k] * 7 // 8, cover))
                if self.minimum and high[k] >= self.minimum:
                    buffer = max(step, self.minimum // 8)
                    low[k] = max(low[k], self.minimum - 1,
                                 min(self.minimum + buffer, high[k] - buffer))
            if not any(recent[k] and slack[k] <= low[k] and high[k] - slack[k] >= step
                       for k in slack):
                return True, None
            if flush_seconds > .002 or self.transfer_seconds:
                # If another barrier could consume a substantial part of
                # the runway, avoid splitting this transfer with branches
                # that can wait at least twice as long as the hottest one.
                waiting = [k for k in recent if recent[k] and high[k] - slack[k] >= step]
                first = min(slack[k] / recent[k] for k in waiting)
                if first * seconds <= max(6 * flush_seconds, 2 * self.transfer_seconds):
                    for k in waiting:
                        if slack[k] > 2 * first * recent[k]:
                            high[k] = slack[k]
        else:
            if creating:
                return True, None
            self.start = counters
            share = min(chunk, budget // len(slack)) // step * step
            if not share and max(slack.values()) >= 2 * step:
                share = step
            if min(slack.values()) >= share:
                self.refilling = False
            if not self.refilling and min(slack.values()) * 2 >= share:
                return False, None
            self.refilling = True
            high = dict.fromkeys(slack, share)
        targets = {k: u + high[k] for k, (u, _, _) in counters.items()}
        return active, (targets, chunk)


def read_counters(live, limit):
    counters = {k: live.counter(k, inodes=True) for k in live.fds}
    if (sum(hard for used, hard, _ in counters.values()) != limit
            or any(not hard or used > hard for used, hard, _ in counters.values())):
        raise ValueError("invalid quota total or usage")
    return counters


def transfer_window(limit, step, chunk):
    """Bound outstanding reductions across all donors, aligned to a cluster."""
    return min(chunk // step, max(1, limit // (16 * step))) * step


def sample_delay(counters, period, active):
    # For small allowances use a 1 GiB/s sizing assumption: aim to wake
    # once within that runway when idle and eight times when active.
    available = [h-u for u, h, _ in counters.values() if h > u]
    if not available:
        return period * 4
    interval = min(period, max(.002, min(available) / (8 * 1024**2)))
    return interval if active else min(period * 4, interval * 8)


def watch(live, journal, chunk, period, stop, *, pipeline=False):
    require_dynamic(live.config)
    limit = size(live.config["limit"])
    project = live.config.get("layout") == "project"
    live.require_enforcement()
    if journal.exists():
        reconcile(live, journal, 0)
    step = max(live.units.values())
    baseline = read_counters(live, limit)
    forecast = Forecast(baseline, step, chunk)
    window = transfer_window(limit, step, chunk)
    checks = transfers = 0
    previous_time = None
    blocked = None
    settled = None
    quiet_until = 0
    restoring = False
    audit = 0

    def follow():
        nonlocal previous_time, checks
        now = time.monotonic()
        if stop() or now >= audit:
            return None
        latest = read_counters(live, limit)
        busy, proposal = forecast.update(latest, now - previous_time, live.flush_seconds)
        previous_time = now
        checks += 1
        return proposal if busy else None

    while not stop():
        now = time.monotonic()
        auditing = now >= audit
        if auditing:
            live.require_enforcement()
            snapshot = bounds(live.config, live.snapshot())
            if project:
                forecast.minimum = snapshot["minfreespace_kib"]
            if snapshot["hard_kib"] != limit:
                raise ValueError("quota total changed")
            if any(r["free_kib"] - r["reserve_kib"] < r["hard_kib"] - r["used_kib"]
                   for r in snapshot["branches"]):
                raise ValueError("current limits would breach reserve")
            audit = now + 5
        counters = read_counters(live, limit)
        elapsed = now - previous_time if previous_time is not None else period
        previous_time = now
        latency = getattr(live, "flush_seconds", 0.0)
        active, prediction = forecast.update(counters, elapsed, latency)
        result = None
        if project and not active:
            # Don't undo a hot writer's allowance during a short pause.
            # At rest use the project plan, never the legacy equal split.
            prediction = None
            blocked = None
            if now >= quiet_until and (auditing or counters != settled or restoring):
                proposal = plan(live.config, live.snapshot())
                restoring = needs_restore(proposal, restoring)
                if restoring:
                    prediction = (None, chunk)
                settled = counters
        elif project:
            settled = None
            restoring = False
            quiet_until = now + .25
        # If there is no physical room, do not repeat a full snapshot each
        # tick. Changes to other projects become visible on the next audit.
        if auditing or (blocked is not None and counters != blocked):
            blocked = None
        if prediction and blocked is None:
            cap = forecast.window(window, latency) if active else window
            started = time.perf_counter_ns()
            result = reconcile(live, journal, 0, forecast=(*prediction, cap),
                               follow=follow if pipeline and active and checks else None)
            if project and active and result["changes"] and not result["recovered"]:
                count = 1 + len(result.get("pipelined", ()))
                forecast.observe_transfer((time.perf_counter_ns() - started) / (1e9 * count))
            for entry in result.pop("pipelined", []):
                transfers += 1
                print(json.dumps(dict(entry, pipelined=True)), flush=True)
            if result["changes"]:
                transfers += 1
            elif result.get("skipped"):
                blocked = counters if active or not project else None
                restoring = False
        if not checks:
            print("ready", flush=True)
        if result and (result["changes"] or result.get("recovered")):
            print(json.dumps(result), flush=True)
        checks += 1
        # The transaction already waited for durable I/O. Never add another
        # sleep based on the pre-transfer counters. A no-op still backs off.
        immediate = result and (result.get("recovered") or result["changes"])
        if not stop() and not immediate:
            time.sleep(sample_delay(counters, period, active))
    print(json.dumps(dict(checks=checks, transfers=transfers)), flush=True)


def needs_restore(proposal, restoring):
    """Finish a bounded idle rebalance, without chasing every small drift."""
    rows = proposal["branches"]
    if restoring:
        return any(r["delta_kib"] for r in rows)
    threshold = size("1GiB")
    return (create_pressure(proposal) or
            any(abs(r["delta_kib"]) >= threshold or
                (r["delta_kib"] > 0 and r["hard_kib"] - r["used_kib"] <= min(threshold, r["hard_kib"] // 10))
                for r in rows))


def serve(config, chunk, sample_ms, *, pipeline=False):
    require_dynamic(config)
    if not 2 <= sample_ms <= 1000:
        raise ValueError("sample-ms must be between 2 and 1000")
    stopping = False

    def finish(*_):
        # No lock-taking in a signal handler. Finish any in-flight transaction.
        nonlocal stopping
        stopping = True

    with exclusive() as state, PredictLive(config) as live:
        previous = {s: signal.signal(s, finish) for s in (signal.SIGINT, signal.SIGTERM)}
        try:
            watch(live, state / "pending.json", chunk, sample_ms / 1000, lambda: stopping,
                  pipeline=pipeline)
        finally:
            for s, handler in previous.items():
                signal.signal(s, handler)
    return 0
