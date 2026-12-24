"""Standalone Linux collector. Accept a validated config on stdin and emit JSON."""
import csv
import datetime
import io
import json
import os
from pathlib import Path
import subprocess
import struct
import sys
from uuid import UUID


def read(*args, allowed=(0,)):
    result = subprocess.run(args, capture_output=True, text=True, timeout=12,
                            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"})
    if result.returncode not in allowed:
        raise ValueError(f"{args[0]} failed ({result.returncode}): {result.stderr.strip()}")
    return result.stdout.strip()


def mount(path, fstype):
    records = json.loads(read("findmnt", "-J", "-M", str(path),
                              "-o", "FSTYPE,UUID,OPTIONS,FSROOT,TARGET"))["filesystems"]
    if len(records) != 1:
        raise ValueError(f"ambiguous mount: {path}")
    m = records[0]
    if (m["fstype"] != fstype or m["fsroot"] != "/" or m["target"] != str(path)
            or "rw" not in m["options"].split(",")):
        raise ValueError(f"expected writable {fstype} root at {path}")
    return m["uuid"]


def check_enabled(root):
    # With -p, quotaon only prints status. Some versions exit 1 for one active fs.
    state = read("quotaon", "-pP", str(root), allowed=(0, 1))
    if not (state.startswith("project quota on ") and state.endswith(" is on")):
        raise ValueError(f"project quota not confirmed on {root}")


def quota(root, project):
    check_enabled(root)
    report = read("repquota", "-Pnv", "-O", "csv", str(root))
    rows = [r for r in csv.DictReader(io.StringIO(report))
            if r["Project"] == f"#{project}"]
    if len(rows) != 1:
        raise ValueError(f"missing or duplicate project {project} on {root}")
    r = rows[0]
    if int(r["BlockSoftLimit"]):
        raise ValueError(f"block soft limits unsupported on {root}")
    return int(r["BlockUsed"]), int(r["BlockHardLimit"])


def branch_root(member, directory):
    """Derive the physical mount only from an exact project path suffix."""
    suffix = Path(directory)
    if not suffix.parts or suffix.is_absolute() or ".." in suffix.parts:
        raise ValueError("invalid project suffix")
    if member.parts[-len(suffix.parts):] != suffix.parts:
        raise ValueError(f"branch must end in /{directory}: {member}")
    root = member.parents[len(suffix.parts) - 1]
    if root == Path("/"):
        raise ValueError("system root cannot back a project pool")
    return root


def discover(config):
    pool = Path(config["pool"])
    directory = config["directory"]
    project = config["project_id"]
    if (not pool.is_absolute() or pool.resolve(strict=True) != pool
            or not directory or directory.startswith("/") or ".." in directory.split("/")):
        raise ValueError("invalid pool or project path")
    mount(pool, "fuse.mergerfs")
    control = pool / ".mergerfs"
    raw = os.getxattr(control, "user.mergerfs.branches")
    roots = {}
    for item in raw.decode().split(":"):
        path, mode = item.rsplit("=", 1)
        root = Path(path)
        if (mode != "RW" or not root.is_absolute() or root.resolve(strict=True) != root):
            raise ValueError(f"unsupported branch: {item}")
        if config.get("layout") == "project":
            if str(root) != path:
                raise ValueError("noncanonical project branch")
            root = branch_root(root, directory)
            if read("findmnt", "-nr", "-T", path, "-o", "TARGET") != str(root):
                raise ValueError("project branch crosses an unexpected mount")
        uuid = mount(root, "ext4")
        if uuid not in {b["uuid"] for b in config["branches"]}:
            raise ValueError(f"unexpected branch UUID {uuid}")
        target = root / directory
        if (target.resolve(strict=True) != target or not target.is_dir()
                or target.stat().st_dev != root.stat().st_dev):
            raise ValueError(f"invalid project directory on {root}")
        pid, flags, _ = read("lsattr", "-pd", str(target)).split(maxsplit=2)
        if int(pid) != project or "P" not in flags:
            raise ValueError(f"wrong project or missing inheritance on {target}")
        if uuid in roots:
            raise ValueError("duplicate filesystem UUID")
        roots[uuid] = root
    if set(roots) != {b["uuid"] for b in config["branches"]}:
        raise ValueError("missing branch")
    if os.getxattr(control, "user.mergerfs.branches") != raw:
        raise ValueError("branch list changed during discovery")
    return roots, raw


def parse_unit(data, uuid):
    # ext4 superblock, https://docs.kernel.org/filesystems/ext4/super.html
    if (len(data) != 1024 or data[56:58] != b"\x53\xef"
            or data[104:120] != UUID(uuid).bytes):
        raise ValueError("invalid ext4 superblock or mismatched UUID")
    block, cluster = struct.unpack_from("<II", data, 24)
    bigalloc = struct.unpack_from("<I", data, 100)[0] & 0x200
    if block > 6 or (bigalloc and not block <= cluster <= 20):
        raise ValueError("invalid ext4 allocation unit")
    return max(4, 1 << (cluster if bigalloc else block))


def unit_kib(uuid):
    with open("/dev/disk/by-uuid/" + str(UUID(uuid)), "rb", buffering=0) as dev:
        return parse_unit(os.pread(dev.fileno(), 1024, 1024), uuid)


def pool_settings(config, control):
    """Read the live, global create threshold. discover rejects branch overrides."""
    if config.get("layout") != "project":
        return {}
    raw = os.getxattr(control, "user.mergerfs.minfreespace")
    if not raw.isdigit() or len(raw) > 20 or int(raw) >= 2**64:
        raise ValueError("invalid mergerfs minfreespace in bytes")
    policy = os.getxattr(control, "user.mergerfs.func.create").decode()
    return {"minfreespace_bytes": int(raw), "create_policy": policy}


def collect(config):
    pool = Path(config["pool"])
    directory, project = config["directory"], config["project_id"]
    roots, raw = discover(config)
    control = pool / ".mergerfs"
    rows = []
    for uuid, root in roots.items():
        used, hard = quota(root, project)
        stat = os.statvfs(root)
        if mount(root, "ext4") != uuid:
            raise ValueError(f"mount changed on {root}")
        rows.append(dict(uuid=uuid, used_kib=used, hard_kib=hard, unit_kib=unit_kib(uuid),
                         free_kib=stat.f_bavail * stat.f_frsize // 1024))
    if os.getxattr(control, "user.mergerfs.branches") != raw:
        raise ValueError("branch list changed during collection")
    return dict(pool=str(pool), directory=directory, project_id=project, branches=rows,
                **pool_settings(config, control),
                **({"layout": config["layout"]} if "layout" in config else {}),
                sampled_at=datetime.datetime.now(datetime.timezone.utc).isoformat())


if __name__ == "__main__":
    print(json.dumps(collect(json.load(sys.stdin))))
