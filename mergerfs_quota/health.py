"""Read-only comparison of quotas and capacity reported by mounted views."""
import os
import hashlib
import time
from pathlib import Path

from .planner import append_priority, inspect
from .live import pending_transaction


def export_blockers(result, verified):
    """Allow known capacity pressure only on a verified stock build."""
    allowed = {"pool_below_minfreespace", "no_branch_room_after_reserves", "append_priority",
               "mspmfs_no_candidate_hang_risk", "fixed_quota_split"}
    if not verified or result["create"]["blocked_reason"] == "quota_split_or_alignment":
        return result["alerts"]
    return [a for a in result["alerts"] if a not in allowed and not a.endswith(":branch_full")]


def export_check(live, expected, timeout=30):
    if live.config.get("layout") != "project":
        raise ValueError("export-check requires a project pool")
    pid = live.require_enforcement()
    with open(f"/proc/{pid}/exe","rb") as binary:
        digest = hashlib.sha256()
        for block in iter(lambda: binary.read(1024**2), b""):
            digest.update(block)
    if digest.hexdigest() != expected:
        raise ValueError("unexpected mergerfs binary")
    deadline = time.monotonic() + timeout
    transient = {"quota_split_or_alignment","mspmfs_no_candidate_hang_risk",
                 "pool:total_mismatch","pool:available_mismatch",
                 "quota_total_mismatch","pending_quota_transaction"}
    while True:
        result = check(live)
        if live.require_enforcement() != pid:
            raise ValueError("mergerfs changed during export check")
        blockers = export_blockers(result, True)
        if (not blockers or time.monotonic() >= deadline or
                any(a not in transient and not a.endswith(":branch_full") for a in blockers)):
            return dict(result, blockers=blockers, mergerfs_sha256=expected)
        time.sleep(.25)


def check(live, client=None):
    config = live.config
    project = config.get("layout") == "project"
    views = {"pool": Path(config["pool"]) if project else Path(config["pool"]) / config["directory"]}
    if client is not None:
        if not client.is_absolute() or not client.is_mount():
            raise ValueError("client must be an absolute mount point")
        views["client"] = client
    warnings = []

    def sample():
        snapshot = live.snapshot()
        for row in snapshot["branches"]:
            for flag in ("inode_limit", "no_inodes"):
                if row.get(flag):
                    warnings.append(row["uuid"] + ":" + flag)
        return inspect(config, snapshot)

    before = sample()
    stats = {key: os.statvfs(path) for key, path in views.items()}
    after = sample()
    try:
        live.require_enforcement()
    except ValueError:
        warnings.append("mergerfs_enforcement_unverified")
    target = before["limit_kib"]
    for state in (before, after):
        if state["hard_kib"] != target:
            warnings.append("quota_total_mismatch")
        for r in state["branches"]:
            if "configured_hard_kib" in r and r["hard_kib"] != r["configured_hard_kib"]:
                warnings.append(r["name"] + ":fixed_limit_mismatch")
            if r["used_kib"] == r["hard_kib"] and state["used_kib"] < target:
                warnings.append(r["name"] + ":branch_full")
            if r["used_kib"] > r["hard_kib"]:
                warnings.append(r["name"] + ":over_quota")
            if r["free_kib"] - r["reserve_kib"] < r["hard_kib"] - r["used_kib"]:
                warnings.append(r["name"] + ":reserve_at_risk")
    low, high = sorted(target - r["used_kib"] for r in (before, after))
    measured = {}
    for key, s in stats.items():
        total = s.f_blocks * s.f_frsize // 1024
        available = s.f_bavail * s.f_frsize // 1024
        measured[key] = dict(total_kib=total, available_kib=available)
        if total != target:
            warnings.append(key + ":total_mismatch")
        # Allow one reporting block for rounding (NFS can round up).
        slack = max(1, (s.f_frsize + 1023) // 1024)
        if not low - slack < available < high + slack or (low == high == 0 and available):
            warnings.append(key + ":available_mismatch")
    if pending_transaction():
        warnings.append("pending_quota_transaction")
    details = {}
    if config.get("allocation") == "fixed":
        details.update(allocation="fixed", fixed_limits_match=after["fixed_limits_match"])
    if "create" in after:
        if (after["create"]["blocked_reason"] == "quota_split_or_alignment"
                and config.get("allocation") == "fixed"):
            after["create"]["blocked_reason"] = "fixed_quota_split"
        elif (after["create"]["blocked_reason"] == "quota_split_or_alignment"
                and append_priority(after)):
            after["create"]["blocked_reason"] = "append_priority"
        details.update(minfreespace_bytes=after["minfreespace_bytes"], create=after["create"],
                       create_policy=after["create_policy"])
        if after["create_policy"] == "mspmfs" and after["create"]["blocked_reason"]:
            warnings.append("mspmfs_no_candidate_hang_risk")
        if before.get("minfreespace_bytes") != after["minfreespace_bytes"]:
            warnings.append("minfreespace_changed_during_check")
        if after["create"]["blocked_reason"] and after["used_kib"] < target:
            warnings.append(after["create"]["blocked_reason"])
    return dict(sampled_at=after["sampled_at"], limit_kib=target, views=measured,
                **details,
                **({"moveonenospc": getattr(live, "move_policy", None)} if project else {}),
                expected_free_kib=[low, high], alerts=sorted(set(warnings)))
