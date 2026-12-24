"""Linux ext4 quota access pinned to validated branch descriptors."""
import ctypes as c
from concurrent.futures import ThreadPoolExecutor, wait
import datetime
import fcntl
from functools import lru_cache
import os
from pathlib import Path
import platform
import re
import struct
import sys
from contextlib import ExitStack, contextmanager

from .probe import check_enabled, discover, pool_settings, unit_kib
from .planner import size, validate_config


class Record(c.Structure):
    # linux/quota.h: struct if_dqblk
    _fields_ = [(name, c.c_uint64) for name in
                "hard soft bytes ihard isoft inodes btime itime".split()] + [("valid", c.c_uint32)]


class QuotaRace(ValueError):
    """A new allocation overtook a quota reduction. Replan under the same lock."""


@lru_cache(maxsize=1)
def native_syscall():
    if (sys.platform != "linux" or platform.machine() not in ("x86_64", "aarch64")
            or c.sizeof(c.c_void_p) != 8 or c.sizeof(Record) != 72):
        raise ValueError("native quota backend requires 64-bit Linux x86_64 or aarch64")
    syscall = c.CDLL(None, use_errno=True).syscall
    syscall.restype = c.c_long
    return syscall


@lru_cache(maxsize=1)
def native_syncfs():
    return c.CDLL(None, use_errno=True).syncfs


def call(fd, project, rec, write=False, *, command=None):
    syscall = native_syscall()
    cmd = ((command or (0x800008 if write else 0x800007)) << 8) | 2
    if syscall(443, fd, c.c_uint(cmd), c.c_uint(project), c.byref(rec)) != 0:
        err = c.get_errno()
        raise OSError(err, os.strerror(err))


def enforced(fd):
    # linux/dqblk_xfs.h, Q_XGETQSTATV v1, qs_flags at byte 2.
    state = c.create_string_buffer(b"\x01", 256)
    call(fd, 0, state, command=0x5808)
    if struct.unpack_from("=H", state, 2)[0] & 0x30 != 0x30:
        raise ValueError("project quota accounting or enforcement disabled")


def project_of(fd, directory=False):
    # FS_IOC_FSGETXATTR. FS_XFLAG_PROJINHERIT is required on destination dirs.
    data = fcntl.ioctl(fd, 0x801c581f, bytes(28))
    flags, _, _, project = struct.unpack_from("=IIII", data)
    if directory and not flags & 0x200:
        raise ValueError("project inheritance missing")
    return project


def trusted_dir(path):
    path.mkdir(mode=0o700, exist_ok=True)
    st = path.lstat()
    if path.resolve() != path or st.st_uid != 0 or st.st_mode & 0o077 or not path.is_dir():
        raise ValueError("expected private root-owned state directory")


STATE = Path("/var/lib/mergerfs-quota")


def pending_transaction():
    # Never contend with an exclusive nonblocking writer just to report state.
    return (STATE / "pending.json").exists()


@contextmanager
def exclusive():
    state = STATE
    trusted_dir(state)
    with (state / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield state


def project_options(control):
    policy = os.getxattr(control, "user.mergerfs.func.create")
    if policy not in (b"mspmfs", b"mfs"):
        raise ValueError("project pool requires mspmfs or mfs")
    required = {"func.mkdir": policy.decode(), "statfs": "full",
                "statfs-ignore": "none", "cache.statfs": "0", "cache.files": "off",
                "inodecalc": "path-hash", "export-support": "true"}
    for name, value in required.items():
        if os.getxattr(control, "user.mergerfs." + name) != value.encode():
            raise ValueError(f"project pool requires {name}={value}")
    move = os.getxattr(control, "user.mergerfs.moveonenospc")
    if move not in (b"mfs", b"false"):
        raise ValueError("project pool requires moveonenospc=mfs or false")
    return move.decode()


def mount_id(fd):
    for line in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines():
        if line.startswith("mnt_id:"):
            return int(line.split()[1])
    raise ValueError("missing mount identity")


def reject_submounts(paths, lines):
    prefixes = tuple(str(p).rstrip("/") + "/" for p in paths)
    for line in lines:
        path = line.split(maxsplit=5)[4]
        if "\\" in path:
            path = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1],8)), path)
        if path.startswith(prefixes):
            raise ValueError(f"nested mount in project: {path}")


class Live:
    def __init__(self, config):
        validate_config(config)
        self.config = config
        self.project = config["project_id"]
        self.reserves = {b["uuid"]: size(b["reserve"]) for b in config["branches"]}
        self.control = Path(config["pool"]) / ".mergerfs"
        self.roots, self.raw = discover(config)
        self.paths = {u: root / config["directory"] for u, root in self.roots.items()}
        self.stack = ExitStack()
        self._workers = None
        self.fds = {}
        self.units = {}
        self.project_dirs = {}

    def __enter__(self):
        reject_submounts(self.paths.values(), Path("/proc/self/mountinfo").read_text().splitlines())
        with ExitStack() as stack:
            for key, root in self.roots.items():
                check_enabled(root)
                fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
                stack.callback(os.close, fd)
                if os.stat("/dev/disk/by-uuid/" + key).st_rdev != os.fstat(fd).st_dev:
                    raise ValueError("unexpected device identity")
                self.fds[key] = fd
                self.units[key] = unit_kib(key)
                if self.config.get("layout") == "project":
                    target = os.open(self.paths[key], os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
                    stack.callback(os.close, target)
                    if mount_id(fd) != mount_id(target) or project_of(target, True) != self.project:
                        raise ValueError("project directory does not match backing mount")
                    self.project_dirs[key] = target
            self.stack = stack.pop_all()
        return self

    def __exit__(self, *args):
        self.stack.close()

    def verify_pool(self):
        if os.getxattr(self.control, "user.mergerfs.branches") != self.raw:
            raise ValueError("branch changed")

    def verify(self, key, *, check_pool=True):
        if check_pool:
            self.verify_pool()
        base = os.fstat(self.fds[key])
        path = self.paths[key]
        if (not os.path.samestat(base, self.roots[key].stat())
                or os.stat("/dev/disk/by-uuid/" + key).st_rdev != base.st_dev
                or path.resolve(strict=True) != path):
            raise ValueError("branch changed")
        fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
        try:
            if os.fstat(fd).st_dev != base.st_dev or project_of(fd, True) != self.project:
                raise ValueError("project identity changed")
            if self.config.get("layout") == "project":
                pinned = self.project_dirs[key]
                if (not os.path.samestat(os.fstat(fd), os.fstat(pinned))
                        or mount_id(fd) != mount_id(pinned)):
                    raise ValueError("project branch replaced or remounted")
        finally:
            os.close(fd)

    def require_enforcement(self):
        pid = int(os.getxattr(self.control, "user.mergerfs.pid"))
        self.verify_process(pid)
        if self.config.get("layout") == "project":
            from .demand import mount_records
            lines = Path("/proc/self/mountinfo").read_text().splitlines()
            mount_records(lines, self.config["pool"], self.roots.values())
            reject_submounts(self.paths.values(), lines)
            self.move_policy = project_options(self.control)
        return pid

    @staticmethod
    def verify_process(pid):
        fields = dict(line.split(":", 1) for line in
                      Path(f"/proc/{pid}/status").read_text().splitlines() if ":" in line)
        if fields["Name"].strip() != "mergerfs" or any(
                int(fields.get(k,"-1"),16) & (1 << 24) for k in ("CapBnd","CapEff","CapPrm")):
            raise ValueError("mergerfs must drop CAP_SYS_RESOURCE")

    def record(self, key):
        return self.read_record(self.fds[key], self.project)

    @staticmethod
    def read_record(fd, project):
        rec = Record()
        call(fd, project, rec)
        if rec.valid & 3 != 3 or rec.soft:
            raise ValueError("missing quota data or soft limit")
        return rec

    def pin_counters(self, keys, stack):
        """A slow optional reader must never borrow the main thread's fd lifetime."""
        fds = {}
        project = self.project
        for key in keys:
            fds[key] = os.dup(self.fds[key])
            stack.callback(os.close, fds[key])

        def read(key):
            rec = Live.read_record(fds[key], project)
            return (rec.bytes + 1023) // 1024, rec.hard
        return read

    def counter(self, key, *, inodes=False):
        """Lightweight sampling only. Mutations always revalidate full rows."""
        rec = self.record(key)
        if inodes and (rec.valid & 12 != 12 or rec.ihard or rec.isoft):
            raise ValueError("predict requires inode accounting without inode limits")
        pair = (rec.bytes + 1023) // 1024, rec.hard
        return (*pair, rec.inodes) if inodes else pair

    def row(self, key, *, check_pool=True):
        self.verify(key, check_pool=check_pool)
        fd = self.fds[key]
        enforced(fd)
        # Quota and statvfs are separate reads. An intervening allocation can
        # be counted twice. Only resample a suspected shortfall, never add
        # the discrepancy back to the reported physical space.
        for _ in range(3):
            rec = self.record(key)
            used, hard = (rec.bytes + 1023) // 1024, rec.hard
            st = os.fstatvfs(fd)
            if st.f_flag & os.ST_RDONLY:
                raise ValueError("read-only branch")
            free = st.f_bavail * st.f_frsize // 1024
            if free - self.reserves[key] >= hard - used:
                break
        if self.config.get("layout") == "project":
            view = os.fstatvfs(self.project_dirs[key])
            if hard and view.f_blocks * view.f_frsize != hard * 1024:
                raise ValueError("branch view does not reflect project hard limit")
            if rec.ihard or rec.isoft or not st.f_favail:
                raise ValueError("project pool requires available inodes without inode limits")
        return dict(uuid=key, used_kib=used, hard_kib=hard,
                    unit_kib=self.units[key], free_kib=free,
                    inode_limit=bool(rec.ihard or rec.isoft), no_inodes=st.f_favail == 0)

    def snapshot(self):
        # The FUSE branch list is global. Bracket all per-device checks.
        self.verify_pool()
        rows = [self.row(k, check_pool=False) for k in self.roots]
        self.verify_pool()
        return dict(pool=self.config["pool"], directory=self.config["directory"],
                    **pool_settings(self.config, self.control),
                    **({"layout": self.config["layout"]} if "layout" in self.config else {}),
                    project_id=self.project, branches=rows,
                    sampled_at=datetime.datetime.now(datetime.timezone.utc).isoformat())

    def flush(self, key):
        # Persist the ext4 journal on this branch only, including quota metadata.
        if native_syncfs()(self.fds[key]) != 0:
            err = c.get_errno()
            raise OSError(err, os.strerror(err))

    def flush_many(self, keys):
        """Wait for the whole phase, even if one syncfs or a submit fails."""
        if len(keys) == 1:
            return self.flush(keys[0])
        if not keys:
            return
        if self._workers is None:
            self._workers = self.stack.enter_context(ThreadPoolExecutor(max_workers=4))
        pending = []
        try:
            for key in keys:
                pending.append(self._workers.submit(self.flush, key))
        finally:
            wait(pending)
        for job in pending:
            job.result()

    def change(self, key, before, after, reserve):
        self.require_enforcement()
        current = self.row(key)
        if current["hard_kib"] == before and after < current["used_kib"] <= before:
            raise QuotaRace("new allocation before quota reduction")
        if (current["hard_kib"] != before or after < max(4, current["used_kib"])
                or after % self.units[key] or after >= 2**63
                or after - current["used_kib"] > current["free_kib"] - reserve):
            raise ValueError("stale quota proposal")
        # QIF_BLIMITS only. Never reset inode limits, usage or grace state.
        call(self.fds[key], self.project, Record(hard=after, valid=1), write=True)
        check = self.row(key)
        if check["hard_kib"] == after and after < check["used_kib"] <= before:
            raise QuotaRace("new allocation during quota reduction")
        if check["hard_kib"] != after or check["used_kib"] > after:
            raise ValueError("post-write quota verification failed")
