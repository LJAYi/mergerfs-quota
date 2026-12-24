"""Bootstrap or resize the complete set of limits on an offline project pool."""
import json

from .planner import plan, size, create_state
from .sync import durable, verify_target


def initialize(live, journal=None, *, resize=False):
    config = live.config
    operation = "resize" if resize else "init"
    if config.get("layout") != "project":
        raise ValueError(f"{operation} requires a project pool")
    live.require_enforcement()
    snapshot = live.snapshot()
    rows = snapshot["branches"]
    step = max(r["unit_kib"] for r in rows)
    # Use nonzero placeholders for the existing planner. Only floor and
    # physical capacity influence the computed split, never the placeholder.
    initial = snapshot if resize else dict(
        snapshot, branches=[dict(r, hard_kib=max(step, r["used_kib"])) for r in rows])
    proposal = plan(config, initial, offline=True)
    target = {r["uuid"]: r["proposed_kib"] for r in proposal["branches"]}
    current = {r["uuid"]: r["hard_kib"] for r in rows}
    intent = dict(initialize=config, operation=operation, target=target, before=current.copy(),
                  used={r["uuid"]: r["used_kib"] for r in rows})
    resuming = journal is not None and journal.exists()
    if resuming:
        saved = json.loads(journal.read_text())
        if (not isinstance(saved, dict) or not isinstance(saved.get("before"), dict)
                or saved.get("initialize") != config or saved.get("operation") != operation):
            raise ValueError("conflicting pending transaction")
        intent["before"] = saved["before"]
        # Outside files can change the proportional split without changing
        # project usage. Never replace an interrupted target with a new split.
        recorded = saved.get("target")
        if (not isinstance(recorded, dict) or recorded.keys() != current.keys()
                or any(type(v) != int or v < step or v % step for v in recorded.values())
                or sum(recorded.values()) != size(config["limit"])):
            raise ValueError("invalid offline target")
        if config.get("allocation") == "fixed" and recorded != target:
            raise ValueError("pending target differs from configured fixed limits")
        for row in proposal["branches"]:
            new = recorded[row["uuid"]]
            if not 0 <= new - row["used_kib"] <= row["free_kib"] - row["reserve_kib"]:
                raise ValueError("offline target no longer fits")
            row["proposed_kib"] = new
        target = intent["target"] = recorded
        if "proposed_create" in proposal:
            proposal["proposed_create"] = create_state(proposal, "proposed_kib")
        if saved != intent:
            raise ValueError("offline plan or usage changed, inspect before resuming")
    before = intent["before"]
    if before.keys() != current.keys() or any(type(h) != int or h < 0 for h in before.values()):
        raise ValueError("invalid offline quota journal")
    if not resize and any(before.values()):
        raise ValueError("init requires all hard limits unset, use offline resize for an existing pool")
    if resize and any(h < step or h % step or h < intent["used"][k] for k, h in before.items()):
        raise ValueError("resize requires aligned positive limits covering existing usage")
    if any(h not in (before[k], target[k]) for k, h in current.items()):
        raise ValueError("unexpected quota during offline change")
    donors = [k for k in current if before[k] > target[k]]
    if any(current[k] > before[k] for k in current) and any(current[k] != target[k] for k in donors):
        raise ValueError("out-of-order offline transaction")
    result = dict(dry_run=journal is None, resumed=resuming, total_kib=size(config["limit"]),
                  limits_kib={r["name"]: r["proposed_kib"] for r in proposal["branches"]})
    if "proposed_create" in proposal:
        result.update(minfreespace_bytes=proposal["minfreespace_bytes"],
                      proposed_create=proposal["proposed_create"])
    if journal is None:
        return result
    if not resuming:
        durable(journal, intent)

    def apply(keys):
        for key in keys:
            if current[key] == target[key]:
                continue
            now = live.snapshot()["branches"]
            if ({v["uuid"]: v["hard_kib"] for v in now} != current
                    or {v["uuid"]: v["used_kib"] for v in now} != intent["used"]):
                raise ValueError("offline quotas or usage changed")
            live.change(key, current[key], target[key], reserves[key])
            current[key] = target[key]

    reserves = {r["uuid"]: r["reserve_kib"] for r in proposal["branches"]}
    apply(donors)
    live.flush_many(donors)
    recipients = [k for k in current if before[k] < target[k]]
    apply(recipients)
    live.flush_many(recipients)
    final = live.snapshot()
    verify_target(config, final, target)
    if {r["uuid"]: r["used_kib"] for r in final["branches"]} != intent["used"]:
        raise ValueError("offline usage changed")
    durable(journal, None)
    return result
