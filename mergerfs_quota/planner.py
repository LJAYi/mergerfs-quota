"""Capacity estimates in KiB. No file system access or quota mutations."""
import re
from pathlib import PurePosixPath
from uuid import UUID

STEP = 4  # KiB


def size(value):
    match = re.fullmatch(r"([0-9]+)(KiB|MiB|GiB|TiB)", str(value))
    if not match:
        raise ValueError(f"expected integer binary size, got {value!r}")
    return int(match[1]) * 1024 ** ("KiB", "MiB", "GiB", "TiB").index(match[2])


def validate_config(config):
    if (set(config) - {"layout", "allocation"} != {"pool", "directory", "project_id", "limit", "branches"}
            or config.get("layout", "whole") not in ("whole", "project")):
        raise ValueError("invalid config keys")
    allocation = config.get("allocation", "dynamic")
    if allocation not in ("dynamic", "fixed"):
        raise ValueError("allocation must be dynamic or fixed")
    if allocation == "fixed" and config.get("layout") != "project":
        raise ValueError("fixed allocation requires a project pool")
    for key in ("pool", "directory"):
        path = PurePosixPath(config[key])
        if (not path.parts or path.is_absolute() != (key == "pool")
                or ".." in path.parts or str(path) != config[key]):
            raise ValueError(f"invalid {key}")
    if type(config["project_id"]) != int or not 0 < config["project_id"] < 2**32 - 1:
        raise ValueError("invalid project ID")
    limit = size(config["limit"])
    if not limit or limit % STEP:
        raise ValueError("limit must be a positive multiple of 4 KiB")
    branches = config["branches"]
    if not isinstance(branches, list) or not branches:
        raise ValueError("expected a nonempty branch list")
    for b in branches:
        keys = {"name", "uuid", "reserve"} | ({"limit"} if allocation == "fixed" else set())
        if set(b) != keys or not re.fullmatch(r"[\w.-]+", b["name"]):
            raise ValueError("invalid branch")
        if not isinstance(b["uuid"], str) or str(UUID(b["uuid"])) != b["uuid"]:
            raise ValueError("expected a canonical lowercase filesystem UUID")
        size(b["reserve"])
        if allocation == "fixed":
            cap = size(b["limit"])
            if not 0 < cap < 2**63 or cap % STEP:
                raise ValueError("branch limit must be positive, aligned and below 2**63 KiB")
    for key in ("name", "uuid"):
        if len({b[key] for b in branches}) != len(branches):
            raise ValueError(f"duplicate {key}")
    if allocation == "fixed" and sum(size(b["limit"]) for b in branches) != limit:
        raise ValueError("fixed branch limits must sum to the pool limit")


def require_dynamic(config):
    """Reject automatic mutation before locks, recovery or host access."""
    if config.get("allocation", "dynamic") != "dynamic":
        raise ValueError("automatic quota adjustment is disabled for fixed allocation; "
                         "use status/check, or explicit offline init/resize")


def require_fixed_match(state):
    if state.get("allocation") == "fixed" and not state["fixed_limits_match"]:
        raise ValueError("fixed branch limits differ from live quotas; inspect and use offline resize")


def inspect(config, snapshot):
    validate_config(config)
    if (snapshot.get("layout", "whole") != config.get("layout", "whole")
            or any(snapshot[k] != config[k] for k in ("pool", "directory", "project_id"))):
        raise ValueError("snapshot does not match pool, directory or project")
    observed = snapshot["branches"]
    index = {row["uuid"]: row for row in observed}
    if len(index) != len(observed) or set(index) != {b["uuid"] for b in config["branches"]}:
        raise ValueError("missing, unexpected or duplicate filesystem UUID")
    rows = []
    for b in config["branches"]:
        entry = index[b["uuid"]]
        numbers = {k: entry[k] for k in ("used_kib", "hard_kib", "free_kib")}
        if any(type(v) != int or v < 0 for v in numbers.values()):
            raise ValueError("expected nonnegative integer KiB readings")
        rows.append(dict(name=b["name"], uuid=b["uuid"], reserve_kib=size(b["reserve"]),
                         **numbers))
    hard = sum(r["hard_kib"] for r in rows) if all(r["hard_kib"] for r in rows) else None
    result = dict(pool=config["pool"], directory=config["directory"], project_id=config["project_id"],
                  **({"layout": config["layout"]} if "layout" in config else {}),
                  sampled_at=snapshot["sampled_at"], used_kib=sum(r["used_kib"] for r in rows),
                  hard_kib=hard, limit_kib=size(config["limit"]), branches=rows)
    if config.get("allocation") == "fixed":
        for row, branch in zip(rows, config["branches"]):
            row["configured_hard_kib"] = size(branch["limit"])
        result.update(allocation="fixed", fixed_limits_match=all(
            r["hard_kib"] == r["configured_hard_kib"] for r in rows))
    if config.get("layout") == "project" and "minfreespace_bytes" in snapshot:
        value = snapshot["minfreespace_bytes"]
        if type(value) != int or not 0 <= value < 2**64:
            raise ValueError("invalid minfreespace in snapshot")
        result.update(minfreespace_bytes=value, minfreespace_kib=(value + 1023) // 1024)
        result["create_policy"] = snapshot.get("create_policy")
        result["create"] = create_state(result, "hard_kib")
    return result


def append_thresholds(state):
    """Create gate, append entry and candidate-rebuild entry, in KiB."""
    gate = state["minfreespace_kib"]
    band = min(gate // 8, (len(state["branches"])-1)*128*1024)
    return gate, gate + band, gate + 2*band


def create_headroom(state, window):
    """Batch small candidate refills without reserving another full gate."""
    gate, step = state.get("minfreespace_kib", 0), state["unit_kib"]
    surplus = max(0, state["limit_kib"] - state["used_kib"] - gate)
    return min(window // 8, gate // 8, surplus // 2) // step * step


def append_priority(state, *, rebuilding=False):
    """Don't concentrate the last create window at the expense of appends."""
    gate, entry, release = append_thresholds(state)
    remaining = state["limit_kib"] - state["used_kib"]
    # Once appends have consumed the create candidate, don't rebuild it on
    # a tiny deletion. Existing eligibility is the latch: shared by health
    # and scheduling, derived from quotas, and unchanged by service restarts.
    # A candidate already present in the upper band remains protected.
    # A rebuild already started at release may finish in the hysteresis band.
    return (gate <= remaining < entry or
            entry <= remaining < release
            and not rebuilding and not state["create"]["eligible"])


def create_state(result, field):
    """Eligibility by space only. A zero hard limit means unlimited on ext4."""
    threshold = result["minfreespace_kib"]
    eligible, below = [], []
    for r in result["branches"]:
        available = r["free_kib"]
        if r[field]:
            available = min(available, r[field] - r["used_kib"])
        (eligible if available >= threshold else below).append(r["name"])
    reason = None
    if not eligible:
        if result["limit_kib"] - result["used_kib"] < threshold:
            reason = "pool_below_minfreespace"
        elif all(r["free_kib"] - r["reserve_kib"] < threshold for r in result["branches"]):
            reason = "no_branch_room_after_reserves"
        else:
            reason = "quota_split_or_alignment"
    return dict(eligible=eligible, below=below, blocked_reason=reason)


def bounds(config, snapshot):
    """Validate feasibility without distributing quota or choosing a policy."""
    result = inspect(config, snapshot)
    units = [r.get("unit_kib", STEP) for r in snapshot["branches"]]
    if any(type(n) != int or n < STEP or n & (n-1) for n in units):
        raise ValueError("invalid allocation unit")
    step = max(units)
    if result["limit_kib"] % step:
        raise ValueError("target must align to the largest allocation unit")
    result["unit_kib"] = step
    rows = result["branches"]
    minimum = maximum = 0
    for r in rows:
        used = r["used_kib"]
        if not r["hard_kib"] or used > r["hard_kib"]:
            raise ValueError(f"{r['name']}: unlimited or exceeded current hard quota")
        # A zero kernel hard limit would disable enforcement on an empty branch.
        floor = max(1, (used + step - 1) // step)
        ceiling = (used + r["free_kib"] - r["reserve_kib"]) // step
        if ceiling < floor:
            raise ValueError(f"{r['name']}: reserve cannot be maintained")
        r.update(floor_units=floor, spare_units=ceiling - floor)
        minimum += floor
        maximum += ceiling
    if result["limit_kib"] < minimum * step:
        raise ValueError("target below current usage or minimum nonzero limits")
    if result["limit_kib"] > maximum * step:
        raise ValueError("insufficient physical space after reserves")
    return result


def fund_creates(rows, floors, weights, budget, step, threshold, offline):
    # Fund as many complete thresholds as possible. Count any slack already
    # included in the nonzero, aligned floors. With equal cost keep an existing
    # candidate first, then prefer the largest room after physical reserves.
    candidates = []
    for i, r in enumerate(rows):
        need = (r["used_kib"] + threshold + step - 1) // step - floors[i]
        if 0 < need <= weights[i]:
            # Partial offline resizes must not influence the restart plan.
            short = offline or r["hard_kib"] - r["used_kib"] < threshold
            candidates.append((need, short, -weights[i], r["uuid"], i))
    for need, _, _, _, i in sorted(candidates):
        if need > budget:
            break
        floors[i] += need
        weights[i] -= need
        budget -= need
    return budget


def plan(config, snapshot, *, offline=False):
    result = bounds(config, snapshot)
    rows, step = result["branches"], result["unit_kib"]
    if config.get("allocation") == "fixed":
        for r in rows:
            new = r["configured_hard_kib"]
            floor, spare = r.pop("floor_units"), r.pop("spare_units")
            if new % step or not floor * step <= new <= (floor + spare) * step:
                raise ValueError(f"{r['name']}: fixed limit is unaligned, below usage or exceeds physical reserve")
            r.update(proposed_kib=new, delta_kib=new - r["hard_kib"],
                     free_after_growth_kib=r["free_kib"] - (new - r["used_kib"]))
        result.update(proposed_kib=sum(r["proposed_kib"] for r in rows), dry_run=True)
        if "create" in result:
            result["proposed_create"] = create_state(result, "proposed_kib")
        return result
    floors = [r.pop("floor_units") for r in rows]
    weights = [r.pop("spare_units") for r in rows]
    budget = result["limit_kib"] // step - sum(floors)
    threshold = result.get("minfreespace_kib", 0)
    if threshold:
        budget = fund_creates(rows, floors, weights, budget, step, threshold, offline)
    available = sum(weights)
    # Largest remainders preserve the exact sum without floating point rounding.
    shares = [divmod(budget * weight, available or 1) for weight in weights]
    extra = budget - sum(q for q, _ in shares)
    order = sorted(range(len(rows)), key=lambda i: (-shares[i][1], rows[i]["uuid"]))
    winners = set(order[:extra])
    for i, r in enumerate(rows):
        new = (floors[i] + shares[i][0] + int(i in winners)) * step
        r.update(proposed_kib=new, delta_kib=new - r["hard_kib"],
                 free_after_growth_kib=r["free_kib"] - (new - r["used_kib"]))
    result.update(proposed_kib=sum(r["proposed_kib"] for r in rows), dry_run=True)
    if "create" in result:
        result["proposed_create"] = create_state(result, "proposed_kib")
        # If no split can restore creates, leave working append allowances alone.
        # Still repair depleted branches, misalignment and physical shortfalls.
        if (not offline and not result["proposed_create"]["eligible"]
                and result["hard_kib"] == result["limit_kib"]
                and all(r["hard_kib"] % step == 0 and
                        step <= r["hard_kib"] - r["used_kib"] <= r["free_kib"] - r["reserve_kib"]
                        for r in rows)):
            for r in rows:
                r.update(proposed_kib=r["hard_kib"], delta_kib=0,
                         free_after_growth_kib=r["free_kib"] - (r["hard_kib"] - r["used_kib"]))
            result["proposed_create"] = result["create"]
    return result


def demand_plan(config, snapshot, destination, chunk_kib):
    """Lend slack from the least constrained donor to the blocked filesystem."""
    require_dynamic(config)
    result = plan(config, snapshot)
    step = result["unit_kib"]
    rows = {r["uuid"]: r for r in result["branches"]}
    if destination not in rows or type(chunk_kib) != int or chunk_kib < step:
        raise ValueError("invalid demand target or chunk")
    if result["hard_kib"] != result["limit_kib"]:
        raise ValueError("demand requires a complete initial total")
    for r in rows.values():
        if r["hard_kib"] % step:
            raise ValueError("unaligned hard quota")
        r.update(proposed_kib=r["hard_kib"], delta_kib=0,
                 free_after_growth_kib=r["free_kib"] - (r["hard_kib"] - r["used_kib"]))
        if r["free_after_growth_kib"] < r["reserve_kib"]:
            raise ValueError("current quota would breach reserve")
    target = rows.pop(destination)
    room = (target["free_after_growth_kib"] - target["reserve_kib"]) // step

    def spare(r):
        return r["hard_kib"] // step - max(1, (r["used_kib"] + step - 1) // step)

    if rows and room and target["hard_kib"] - target["used_kib"] < chunk_kib:
        donor = max(rows.values(), key=spare)
        # Leave headroom for concurrent writers, but permit the final cluster.
        amount = min(room, chunk_kib // step, (spare(donor) + 1) // 2) * step
        for r, delta in ((donor, -amount), (target, amount)):
            r["delta_kib"] = delta
            r["proposed_kib"] += delta
            r["free_after_growth_kib"] -= delta
    return result


def repair_reserves(result, window):
    """Move just the unsupported part of each limit. Never grant on credit."""
    rows, step = result["branches"], result["unit_kib"]
    ceilings = [(r["used_kib"] + r["free_kib"] - r["reserve_kib"]) // step * step
                for r in rows]
    changes = [min(0, cap - r["hard_kib"]) for r, cap in zip(rows, ceilings)]
    needed = -sum(changes)
    if needed > window:
        raise ValueError("physical reserve deficit exceeds transfer window, inspect offline")
    for i in sorted(range(len(rows)), key=lambda i: ceilings[i]-rows[i]["hard_kib"], reverse=True):
        amount = min(needed, max(0, ceilings[i] - rows[i]["hard_kib"]))
        changes[i] += amount
        needed -= amount
    if needed:
        raise ValueError("cannot restore physical reserves")
    for r, delta in zip(rows, changes):
        new = r["hard_kib"] + delta
        r.update(proposed_kib=new, delta_kib=delta,
                 free_after_growth_kib=r["free_kib"] - new + r["used_kib"])
    result.pop("proposed_create", None)
    result.update(proposed_kib=sum(r["proposed_kib"] for r in rows), dry_run=True)
    return result


def forecast_plan(config, snapshot, targets, chunk, window=None):
    """Match predicted needs to slack using fresh physical and project counters."""
    require_dynamic(config)
    # A resting project pool follows the regular minfreespace-aware plan,
    # but only commits a bounded part of it per journal generation.
    resting = targets is None and config.get("layout") == "project"
    result = plan(config, snapshot) if resting else bounds(config, snapshot)
    rows = result["branches"]
    step = result["unit_kib"]
    if resting:
        targets = {r["uuid"]: r["proposed_kib"] for r in rows}
        result.pop("proposed_create", None)
    if (result["hard_kib"] != result["limit_kib"] or type(chunk) != int or chunk < step
            or not isinstance(targets, dict) or targets.keys() != {r["uuid"] for r in rows}
            or any(type(v) != int or v < 0 for v in targets.values())):
        raise ValueError("invalid forecast or incomplete total")
    if window is None:
        window = chunk
    if type(window) != int or window < step:
        raise ValueError("invalid transfer window")
    if resting and all(r["hard_kib"] % step == 0 for r in rows) and any(
            r["free_kib"] - r["reserve_kib"] < r["hard_kib"] - r["used_kib"] for r in rows):
        return repair_reserves(result, min(chunk, window))
    if resting and result.get("create", {}).get("blocked_reason") == "quota_split_or_alignment":
        # Restore one usable candidate first. Prefer the smallest *current*
        # gap, not the largest physical disk. Keep every donor's aligned floor.
        gate = result["minfreespace_kib"]
        gaps = [(r["used_kib"] + gate + step - 1) // step * step - r["hard_kib"]
                for r in rows]
        choices = [(gap, i) for i,(gap,r) in enumerate(zip(gaps,rows))
                   if 0 < gap <= r["free_kib"] - r["reserve_kib"] - r["hard_kib"] + r["used_kib"]]
        if choices:
            gap, i = min(choices)
            targets = {r["uuid"]: max(step, (r["used_kib"] + step - 1)//step*step)
                       for r in rows}
            dest = rows[i]
            # A candidate funded exactly to the gate can be consumed during
            # the recipient fence. Batch a bounded cushion into this grant;
            # actual transfer limits and physical reserves still apply below.
            room = dest["free_kib"] - dest["reserve_kib"] - dest["hard_kib"] + dest["used_kib"]
            extra = min(create_headroom(result, min(chunk, window)), (room-gap)//step*step)
            targets[dest["uuid"]] = dest["hard_kib"] + gap + extra
    supply, needs, fallback = [], [], []
    for r in rows:
        hard = r["hard_kib"]
        slack = hard - r["used_kib"]
        room = r["free_kib"] - slack - r["reserve_kib"]
        if hard % step or room < 0:
            raise ValueError("unaligned limit or physical reserve at risk")
        r.update(proposed_kib=hard, delta_kib=0, free_after_growth_kib=room+r["reserve_kib"])
        gap = targets[r["uuid"]] - hard
        if gap > 0:
            units = min(gap, room, chunk) // step
            if units:
                needs.append((units, r))
        elif gap < 0:
            # At rest the planner already enforces aligned nonzero floors.
            # During writes prefer slack above minfreespace. Only dip below
            # that soft target if the other donors cannot cover this window.
            minimum = result.get("minfreespace_kib", 0)
            units = min(-gap, slack if resting else slack * 7 // 8, chunk) // step
            if not resting and minimum and slack >= minimum:
                first = min(units, (slack - minimum) // step)
                if first < units:
                    fallback.append((units - first, r))
                units = first
            if units > 0:
                supply.append((units, r))
    total_need = sum(u for u, _ in needs)
    wanted = min(total_need, window // step)
    offered = sum(u for u, _ in supply)
    if offered < wanted and fallback:
        # Use as few extra branches as possible. Never count the first
        # tranche twice or let a second entry overwrite a donor's delta.
        credits = {r["uuid"]: u for u, r in supply}
        for u, r in sorted(fallback, key=lambda pair: -pair[0]):
            take = min(u, wanted - offered)
            credits[r["uuid"]] = credits.get(r["uuid"], 0) + take
            offered += take
            if offered == wanted:
                break
        supply = [(credits[r["uuid"]], r) for r in rows if r["uuid"] in credits]
    budget = min(offered, wanted)
    if budget < total_need:
        # Share a constrained transfer among waiting writers. Round in units
        # and give the largest fractional remainders the remaining units.
        parts = [divmod(budget * u, total_need) for u, _ in needs]
        extra = budget - sum(q for q, _ in parts)
        winners = set(sorted(range(len(parts)), key=lambda i: -parts[i][1])[:extra])
        needs = [(parts[i][0] + int(i in winners), row)
                 for i, (_, row) in enumerate(needs)]
    for sign, group in ((-1, supply), (1, needs)):
        left = budget
        for units, row in sorted(group, key=lambda item: -item[0]):
            take = min(units, left)
            left -= take
            delta = sign * take * step
            row.update(proposed_kib=row["hard_kib"]+delta, delta_kib=delta,
                       free_after_growth_kib=row["free_after_growth_kib"]-delta)
    result.update(proposed_kib=sum(r["proposed_kib"] for r in rows), dry_run=True)
    return result
