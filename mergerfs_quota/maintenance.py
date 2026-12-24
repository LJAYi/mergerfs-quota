"""Offline only. Stream through directories without building a whole-pool index."""
import os
from functools import lru_cache
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import time

from .live import project_of, mount_id, reject_submounts
from .planner import inspect, require_fixed_match


def detach_empty(live, branch, execute=False):
    """Explicit runtime-only detach. Never remove a directory or redistribute its quota."""
    if live.config.get("allocation") == "fixed":
        require_fixed_match(inspect(live.config, live.snapshot()))
    by_name = {b["name"]: b["uuid"] for b in live.config["branches"]}
    if branch not in by_name or len(by_name) < 2:
        raise ValueError("expected a known non-final branch")
    key = by_name[branch]
    project = live.config.get("layout") == "project"
    root = live.paths[key] if project else live.roots[key]
    if any(c in str(root) for c in "*?[]{}:\\="):
        raise ValueError("unsafe branch pattern")
    # Only allow the configured chain of empty directories and empty lost+found.
    current = root
    chain = () if project else Path(live.config["directory"]).parts
    for part in (*chain, None):
        for item in current.iterdir():
            if item.is_symlink() or not item.is_dir() or os.path.ismount(item):
                raise ValueError("branch still contains files, links or mounts")
            if item.name == part:
                continue
            if not project and current == root and item.name == "lost+found" and not any(item.iterdir()):
                continue
            raise ValueError("branch still contains other directories")
        if part is not None:
            current /= part
    live.verify(key)
    before = live.raw.split(b":")
    item = os.fsencode(root) + b"=RW"
    if before.count(item) != 1:
        raise ValueError("expected exact RW branch")
    expected = b":".join(b for b in before if b != item)
    remaining = [r for r in live.snapshot()["branches"] if r["uuid"] != key]
    if execute:
        live.verify(key)
        os.setxattr(live.control, "user.mergerfs.branches", b"-" + os.fsencode(root))
        if os.getxattr(live.control, "user.mergerfs.branches") != expected:
            raise ValueError("unexpected runtime branches after detach, inspect manually")
    return dict(dry_run=not execute, runtime_only=True, removed_branch=branch,
                remaining_hard_kib=sum(r["hard_kib"] for r in remaining),
                configuration_update_required=True)


def fingerprint(p):
    s = p.lstat()
    if not stat.S_ISREG(s.st_mode) or s.st_nlink != 1 or s.st_mode & 0o6000:
        raise ValueError(f"special file or hard link: {p}")
    return (s.st_dev, s.st_ino, s.st_ctime_ns, s.st_size, s.st_mtime_ns,
            s.st_mode, s.st_uid, s.st_gid)


def attrs(path):
    return {n: os.getxattr(path, n) for n in os.listxattr(path)}


class Throttle:
    """Pace aggregate data read/write bytes, not metadata or cached kernel I/O."""
    def __init__(self, rate):
        self.rate = rate
        self.chunk = min(1024**2, max(4096, rate // 16)) if rate else 1024**2
        self.ready = 0.0

    def charge(self, count):
        if self.rate and count:
            now = time.monotonic()
            self.ready = max(now, self.ready) + count / self.rate
            time.sleep(self.ready - now)


def matches(a, b, throttle=None):
    throttle = throttle or Throttle(0)
    x, y = fingerprint(a), fingerprint(b)
    if x[3:] != y[3:] or attrs(a) != attrs(b):
        return False
    with a.open("rb") as left, b.open("rb") as right:
        while True:
            block = left.read(throttle.chunk)
            other = right.read(throttle.chunk)
            throttle.charge(len(block) + len(other))
            if block != other:
                return False
            if not block:
                break
    return (x, y) == (fingerprint(a), fingerprint(b))


def sync_dir(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def check_path(path, root, project):
    if path.resolve(strict=True) != path or path.stat().st_dev != root.stat().st_dev:
        raise ValueError(f"unsafe path: {path}")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if sys.platform == "linux":
            root_fd = os.open(root, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
            try:
                if mount_id(root_fd) != mount_id(fd):
                    raise ValueError(f"unexpected mount: {path}")
            finally:
                os.close(root_fd)
        if project_of(fd, path.is_dir()) != project:
            raise ValueError(f"wrong project: {path}")
    finally:
        os.close(fd)


def copy_meta(a, b):
    s = a.stat()
    os.chown(b, s.st_uid, s.st_gid)
    shutil.copystat(a, b)
    if attrs(a) != attrs(b):
        raise ValueError(f"metadata mismatch: {a}")


def present(path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def permissions(path):
    s = path.lstat()
    if not stat.S_ISDIR(s.st_mode):
        raise ValueError(f"unsafe directory: {path}")
    return (s.st_uid, s.st_gid, stat.S_IMODE(s.st_mode), attrs(path))


def compatible(live, source, dest, parent):
    # Include the filesystem root and any ancestors above the project.
    left, right = live.roots[source], live.roots[dest]
    chain = Path(live.config["directory"]) / parent
    for part in (".", *chain.parts):
        left, right = left / part, right / part
        if present(right) is None:
            return True  # Remaining directories will be cloned and checked.
        if permissions(left) != permissions(right):
            return False
    return True


def transfer(src, dst, root, project, throttle, source_root):
    initial = fingerprint(src)
    parent = root
    for part in dst.parent.relative_to(root).parts:
        parent = parent / part
        original = src.parents[len(dst.parent.relative_to(parent).parts)]
        if present(parent) is None:
            parent.mkdir(mode=0o700)
            copy_meta(original, parent)
            sync_dir(parent)
            sync_dir(parent.parent)
        check_path(parent, root, project)
        if permissions(original) != permissions(parent):
            raise ValueError(f"directory permissions changed: {parent}")
    fd, name = tempfile.mkstemp(dir=dst.parent, prefix=".mq-stage-")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as output, src.open("rb") as source:
            while True:
                block = source.read(throttle.chunk)
                if not block:
                    break
                output.write(block)
                throttle.charge(2 * len(block))
            output.flush()
            copy_meta(src, tmp)
            os.fsync(output.fileno())
        check_path(tmp, root, project)
        if not matches(src, tmp, throttle) or initial != fingerprint(src):
            raise ValueError(f"source changed or verification failed: {src}")
        os.link(tmp, dst)  # Atomic publish, never overwrite another file.
    finally:
        tmp.unlink()
    sync_dir(dst.parent)
    if initial != fingerprint(src):
        raise ValueError("source changed, both copies retained")
    check_path(src, source_root, project)
    src.unlink()
    sync_dir(src.parent)


def entries(roots, relative, project, *, dedup=False, after=(), stats=None):
    at = {}
    active = {}
    for key, root in roots.items():
        path = root / relative
        s = present(path)
        if s is None:
            continue
        if not stat.S_ISDIR(s.st_mode):
            raise ValueError(f"not a directory: {path}")
        check_path(path, root, project)
        active[key] = root
    if dedup and len(active) < 2:
        return
    for key, root in active.items():
        if stats is not None:
            stats["directories"] += 1
        with os.scandir(root / relative) as scan:
            for item in scan:
                if item.name.startswith(".mq-stage-"):
                    raise ValueError(f"inspect unfinished copy: {item.path}")
                directory = item.is_dir(follow_symlinks=False)
                if not directory and not item.is_file(follow_symlinks=False):
                    raise ValueError(f"unsupported entry: {item.path}")
                kind, keys = at.setdefault(item.name, (directory, []))
                if kind != directory:
                    raise ValueError(f"file/directory conflict: {item.path}")
                keys.append(key)
    for name in sorted(at):
        directory, keys = at[name]
        rel = relative / name
        if dedup and len(keys) < 2:
            continue
        if directory:
            if rel.parts < after and after[:len(rel.parts)] != rel.parts:
                continue
            yield from entries({k: active[k] for k in keys}, rel, project,
                               dedup=dedup, after=after, stats=stats)
        elif rel.parts > after:
            yield rel, keys


def peers(roots, excluded, parent):
    # Only probe branches with a matching parent. Never follow a symlink.
    matches = []
    for key, root in roots.items():
        if key in excluded:
            continue
        p = root
        for part in parent.parts:
            p /= part
            s = present(p)
            if s is None:
                break
            if not stat.S_ISDIR(s.st_mode):
                return None
        else:
            matches.append(p)
    return matches


def sources(mode, names, disks, source, tolerance):
    if mode == "remove-path":
        return {names[source]}
    if mode == "dedup":
        return set(disks)
    ratios = {k: b["used_kib"]/b["hard_kib"] for k, b in disks.items()}
    low = min(ratios.values())
    return {k for k, value in ratios.items() if value - low > tolerance / 100}


def maintain(live, mode, source=None, scope=".", execute=False, max_moves=100,
             tolerance=2, byte_limit=1024**3, max_scan=None, after=None, rate=0):
    rel = Path(scope)
    cursor = Path(after) if after else None
    if (rel.is_absolute() or ".." in rel.parts or max_moves < 1 or not 0 <= tolerance <= 100
            or rate < 0 or byte_limit < 1 or (max_scan is not None and max_scan < 1)
            or (cursor and (cursor.is_absolute() or ".." in cursor.parts or rel not in cursor.parents))):
        raise ValueError("invalid maintenance scope or limits")
    throttle = Throttle(rate)
    config = live.config
    if sys.platform == "linux":
        reject_submounts(live.paths.values(), Path("/proc/self/mountinfo").read_text().splitlines())
    if execute:
        caps = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines()
                    if ":" in line)
        if int(caps["CapBnd"], 16) & (1 << 24):
            raise ValueError("run file maintenance with setpriv --bounding-set=-sys_resource")
    snap = live.snapshot()
    state = inspect(config, snap)
    require_fixed_match(state)
    rows = state["branches"]
    unit = max(r.get("unit_kib", 4) for r in snap["branches"])
    disks = {r["uuid"]: r for r in rows}
    names = {r["name"]: r["uuid"] for r in rows}
    if mode not in ("dedup", "balance", "remove-path") or (
            mode == "remove-path" and source not in names):
        raise ValueError("choose an existing branch by name for remove-path")
    if any(not r["hard_kib"] or r["used_kib"] > r["hard_kib"] for r in rows):
        raise ValueError("invalid hard quota")
    selected = sources(mode, names, disks, source, tolerance)
    roots = {k: p for k, p in live.paths.items() if k in selected}
    if not any(present(p / rel) is not None for p in live.paths.values()):
        raise ValueError("scope not found")
    report = dict(mode=mode, dry_run=not execute, actions=[], skipped=0, scanned=0,
                  bytes=0, stopped_at_limit=False, directories=0, resume_after=None,
                  over_budget=0, permission_conflicts=0, examples=[])

    def skip(reason, path):
        report["skipped"] += 1
        if reason in ("over_budget", "permission_conflicts"):
            report[reason] += 1
        if len(report["examples"]) < 10:
            report["examples"].append(dict(path=str(path), reason=reason))

    @lru_cache(maxsize=64)
    def preview_peers(parent):
        return peers(live.paths, roots, parent)

    @lru_cache(maxsize=64)
    def preview_acl(source, dest, parent):
        return compatible(live, source, dest, parent)

    def allowed(source, dest, parent):
        if execute:
            return compatible(live, source, dest, parent)
        return preview_acl(source, dest, parent)

    last = None
    listing = entries(roots, rel, live.project, dedup=mode == "dedup",
                      after=cursor.parts if cursor else (), stats=report)
    while True:
        if (len(report["actions"]) >= max_moves or
                (max_scan is not None and report["scanned"] >= max_scan)):
            report["stopped_at_limit"] = True
            report["resume_after"] = last
            break
        item = next(listing, None)
        if item is None:
            break
        path, keys = item
        last = str(path)
        report["scanned"] += 1
        if mode != "dedup" and len(keys) > 1:
            skip("name_conflict", path)
            continue
        src_key = keys[-1] if mode == "dedup" else keys[0]
        src = live.paths[src_key] / path
        original = fingerprint(src)
        n = original[3]
        if report["bytes"] + n > byte_limit:
            skip("over_budget", path)
            continue
        check_path(src, live.paths[src_key], live.project)
        a = disks[src_key]
        allocated = src.stat().st_blocks // 2
        cost = max((n + unit*1024 - 1) // (unit*1024) * unit, allocated)
        margin = max(64, unit * len(path.parts))
        if mode == "dedup":
            dest_key = keys[0]
            dst = live.paths[dest_key] / path
            fingerprint(dst)
            check_path(dst, live.paths[dest_key], live.project)
            keep = fingerprint(dst)
            if not allowed(src_key, dest_key, path.parent):
                skip("permission_conflicts", path)
                continue
            if not matches(src, dst, throttle):
                skip("different_files", path)
                continue
            if execute:
                live.verify(src_key)
                live.verify(dest_key)
                with dst.open("rb") as f:
                    os.fsync(f.fileno())
                sync_dir(dst.parent)
                if original != fingerprint(src) or keep != fingerprint(dst):
                    raise ValueError("duplicate changed")
                check_path(src, live.paths[src_key], live.project)
                check_path(dst, live.paths[dest_key], live.project)
                src.unlink()
                sync_dir(src.parent)
        else:
            candidates = []
            for k, b in disks.items():
                space = min(b["hard_kib"] - b["used_kib"], b["free_kib"] - b["reserve_kib"])
                if k == src_key or space < cost + margin:
                    continue
                before = a["used_kib"]/a["hard_kib"] - b["used_kib"]/b["hard_kib"]
                gap = before - cost/a["hard_kib"] - cost/b["hard_kib"]
                if mode == "balance" and (before <= tolerance/100 or abs(gap) >= before):
                    continue
                candidates.append((before, space, k))
            if not candidates:
                skip("no_destination", path)
                continue
            other = peers(live.paths, roots, path.parent) if execute else preview_peers(path.parent)
            if other is None or any(present(p / path.name) is not None for p in other):
                skip("name_conflict", path)
                continue
            dest_key = next((k for _, _, k in sorted(candidates, reverse=True)
                             if allowed(src_key, k, path.parent)), None)
            if dest_key is None:
                skip("permission_conflicts", path)
                continue
            b = disks[dest_key]
            dst = live.paths[dest_key] / path
            if execute:
                live.verify(src_key)
                now = live.row(dest_key)
                if min(now["hard_kib"]-now["used_kib"],
                       now["free_kib"]-b["reserve_kib"]) < cost + margin:
                    raise ValueError("destination space changed")
                transfer(src, dst, live.paths[dest_key], live.project, throttle, live.paths[src_key])
            b["used_kib"] += cost
            b["free_kib"] -= cost
            a["used_kib"] -= min(allocated, a["used_kib"])
        report["bytes"] += n
        report["actions"].append(dict(path=str(path), source=a["name"],
                                      destination=disks[dest_key]["name"], bytes=n))
    return report
