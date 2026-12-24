"""Opt-in Linux retry broker. Never call back into FUSE while serving a writer."""
from contextlib import contextmanager
import os
from pathlib import Path
import select
import socket
import stat
import struct
import sys

from .live import Live, exclusive, project_of, trusted_dir
from .sync import reconcile
from .planner import require_dynamic

SOCKET = Path("/run/mergerfs-quota/retry.sock")


def mount_records(lines, pool, roots):
    """Require explicit synchronous allocation on each backing mount."""
    paths = {pool, *(str(p) for p in roots)}
    if any(c in path for path in paths for c in " \t\n\\"):
        raise ValueError("unsupported mount path")
    matched = {}
    for line in lines:
        path = line.split()[4]
        if path not in paths:
            continue
        if path in matched:
            raise ValueError("ambiguous mount")
        fstype, source, options = line.split(" - ", 1)[1].split()
        if path == pool:
            if fstype != "fuse.mergerfs":
                raise ValueError("expected mergerfs pool")
        elif fstype != "ext4" or "nodelalloc" not in options.split(","):
            raise ValueError(f"requires ext4 nodelalloc on {path}")
        matched[path] = line
    if matched.keys() != paths:
        raise ValueError("missing pool or backing mount")
    return matched


class BrokerLive(Live):
    def pin(self):
        self.pid = super().require_enforcement()
        pidfd = os.pidfd_open(self.pid)
        self.stack.callback(os.close, pidfd)
        self.death = select.poll()
        self.death.register(pidfd, select.POLLIN)
        self.mount = self.mount_record()
        super().verify_pool()
        if super().require_enforcement() != self.pid:
            raise ValueError("mergerfs instance changed")

    def mount_record(self):
        return mount_records(Path("/proc/self/mountinfo").read_text().splitlines(),
                             self.config["pool"], self.roots.values())

    def verify_pool(self):
        # The peer supplies its current branch list in each packet. Avoid
        # querying .mergerfs here: all FUSE workers may be waiting for us.
        if self.death.poll(0):
            raise ValueError("mergerfs instance exited")

    def require_enforcement(self):
        self.verify_pool()
        if self.mount_record() != self.mount:
            raise ValueError("pool remounted")
        self.verify_process(self.pid)

    def destination(self, fd):
        st = os.fstat(fd)
        keys = [k for k, root in self.fds.items() if os.fstat(root).st_dev == st.st_dev]
        if len(keys) != 1 or not stat.S_ISREG(st.st_mode) or project_of(fd) != self.project:
            raise ValueError("request outside configured filesystems or project")
        return keys[0]


def handle(peer, live, journal, chunk):
    pid, uid, _ = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    if uid != 0 or pid != live.pid:
        raise ValueError("wrong mergerfs peer")
    peer.settimeout(0.2)
    raw, fds, flags, _ = socket.recv_fds(peer, 4096, 1)
    try:
        if (len(fds) != 1 or raw != live.raw or
                flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC)):
            raise ValueError("invalid descriptor or changed branches")
        key = live.destination(fds[0])
        live.require_enforcement()
    finally:
        for fd in fds:
            os.close(fd)
    peer.setblocking(False)
    try:
        peer.recv(1, socket.MSG_PEEK)
    except BlockingIOError:
        pass
    else:
        return False  # disconnected or sent more than one packet
    result = reconcile(live, journal, 0, demand=(key, chunk))
    if result["changes"]:
        print("quota transfer", result, flush=True)
        # Another writer can use the grant before our reply. Let the original
        # pwrite try again even then, subject to the adapter's shared deadline.
        return True
    row = live.row(key)
    return row["hard_kib"] - row["used_kib"] >= row["unit_kib"]


@contextmanager
def listener():
    trusted_dir(SOCKET.parent)
    if SOCKET.exists():
        if not stat.S_ISSOCK(SOCKET.lstat().st_mode):
            raise ValueError("unexpected retry socket path")
        SOCKET.unlink()  # exclusive() also serializes broker lifetimes
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as server:
        server.bind(str(SOCKET))
        try:
            server.listen(64)
            server.settimeout(0.5)
            yield server
        finally:
            SOCKET.unlink(missing_ok=True)


def serve(config, chunk):
    require_dynamic(config)
    if not hasattr(os, "pidfd_open") or not hasattr(socket, "recv_fds"):
        raise ValueError("broker requires Linux pidfd and Unix descriptor passing")
    with exclusive() as state, BrokerLive(config) as live:
        live.pin()
        live.require_enforcement()
        if chunk < max(live.units.values()):
            raise ValueError("chunk below allocation unit")
        journal = state / "pending.json"
        if journal.exists():
            reconcile(live, journal, 0)
        with listener() as server:
            print("ready", live.pid, flush=True)
            while True:
                live.verify_pool()
                try:
                    peer, _ = server.accept()
                except socket.timeout:
                    continue
                with peer:
                    try:
                        ok = handle(peer, live, journal, chunk)
                        peer.sendall(b"Y" if ok else b"N")
                    except (OSError, ValueError) as exc:
                        print(f"request failed: {exc}", file=sys.stderr, flush=True)
