# Usage guide

[Home](../README.md) · [简体中文](USAGE.zh-CN.md)

This guide covers project-directory pools (`layout: "project"`) in 1.0 Beta. The tool manages correctly prepared project quotas; it does not prepare disks, migrate existing data, or publish shares automatically.

## 1. Environment and accounting scope

Live operations support 64-bit Linux x86_64 / aarch64, Python 3.9+, and ext4 with project quotas. Tools include `findmnt`, `lsattr`, `quotaon`, and `repquota` with numeric project IDs and CSV output. Dynamic `events` also requires Linux fanotify filesystem marks and FID support.

Each branch must be the same relative project directory on an independent, writable ext4 filesystem, for example:

```text
/srv/disk-a/data/ ─┐
/srv/disk-b/data/ ─┼─ mergerfs → /srv/mergerfs/data-pool/
/srv/disk-c/data/ ─┘
```

Enable project quotas and `nodelalloc`. Use block hard limits, without project block soft limits or inode quotas. Project IDs, inheritance flags, and existing-file ownership by the project must be correct. Nested mounts within the project subtree are unsupported.

`project_id` is separate from UID/GID. Every file with that project ID on a backing filesystem consumes its quota, including files outside the directory. The tool does not scan every existing file to prove correct assignment.

Capacity reporting requires each branch directory's `statfs` to reflect the project quota. Pooling whole-filesystem roots does not automatically expose a subdirectory's quota. See the ext4 [project statfs implementation](https://github.com/torvalds/linux/blob/master/fs/ext4/super.c).

### Project boundaries and privileges

With project inheritance enabled, ext4 may reject directly hard-linking or renaming a file from another project into the directory. Choose an explicit copy, project-assignment, or validated migration procedure when adopting data; do not assume same-filesystem `mv` behavior is unchanged. See the [ext4 link/rename implementation](https://github.com/torvalds/linux/blob/master/fs/ext4/namei.c).

Remove `CAP_SYS_RESOURCE` from the mergerfs process's bounding, effective, and permitted sets. Administrative tools writing directly to the backing filesystems must also respect quota enforcement. The implementation currently shares a global lock and state directory: run one quota manager at a time, with no other program concurrently editing the same project limits.

## 2. mergerfs configuration

Current admission checks require:

| Setting | Requirement |
| --- | --- |
| Branches | Ordinary RW branches without per-branch parameters; independent ext4 filesystems matched by UUID |
| create / mkdir | Matching policies, either `mspmfs` or `mfs` |
| Capacity | `statfs=full`, `statfs-ignore=none`, `cache.statfs=0` |
| File cache | `cache.files=off` |
| Export-related options | `inodecalc=path-hash`, `export-support=true` |
| Full-branch migration | `moveonenospc=mfs` or `false` |

The tool does not change these options. `minfreespace` is read from the actual mount; it is not a separate, unusable emergency reserve. Validate the selected policy when no branch is eligible; an upstream loop fix is documented in [#1687](https://github.com/trapexit/mergerfs/pull/1687).

For write passthrough, follow the [upstream compatibility documentation](https://trapexit.github.io/mergerfs/latest/config/passthrough/). This interaction is not introduced by the quota manager, and passing current checks is not certification of every newer mergerfs option.

## 3. Configuration and read-only checks

Start with the [fixed](../examples/fixed.json) or [dynamic](../examples/project.json) example. Replace project IDs, UUIDs, paths, and sizes; example allocations are not recommendations for real disks.

- `limit`: the target sum of project hard limits across the pool.
- `allocation`: `fixed` or `dynamic`; dynamic is the default.
- Fixed branch `limit`: required for every branch, adding up to the total and satisfying allocation-unit alignment and physical-space checks.
- `reserve`: physical headroom required during planning and checks, not an exclusive capacity guarantee for another share.
- `directory`: the same relative directory on each backing filesystem; `pool` is the mount combining those directories.

Sizes use integer `KiB`, `MiB`, `GiB`, or `TiB`. With the configuration prepared, run with appropriate privileges:

```sh
mergerfs-quota status /etc/mergerfs-quota/config.json --json
mergerfs-quota plan /etc/mergerfs-quota/config.json --json
mergerfs-quota check /etc/mergerfs-quota/config.json
```

`check` exits with 0 for a healthy result, 3 for alerts, or 2 for read/configuration errors. `--client /mnt/data` checks an already-mounted local NFS view; it does not mount or connect to a remote client. Optional `check --interval 60` is read-only monitoring, not quota repair.

## 4. Initialization, operation, and recovery

Use `init` for a new project whose branch hard limits have not been set, and `resize` for an existing pool. Both default to preview. Execution requires stopped writers and explicit `--execute --offline`; the flag asserts exclusive maintenance access and does not stop applications for you.

Fixed mode needs no adjustment daemon after initialization. It rejects `events`, `sync`, `predict`, and `broker`. Dynamic mode uses `events`: checks are coalesced after events, with an idle audit about every 60 seconds by default and more responsive checks under quota pressure. It does not periodically walk data files, though other activity on the same backing filesystem can wake it.

Deployment examples: [events service](../deploy/mergerfs-quota-events.service), [dynamic export check](../deploy/export-dynamic.conf.example), and [fixed export check](../deploy/export-fixed.conf.example). Adapt them to actual paths; they are not installed automatically.

- Dynamic exports wait for mounts and events recovery. Fixed exports do not depend on events, but still require completed offline recovery and successful export checks.
- Export drop-ins are for a dedicated export unit, not global NFS. Replace the old mode's drop-in when switching; preserve unrelated dependencies and do not stack conflicting templates.
- `export-check` takes an administrator-approved digest of the actual mergerfs binary. A digest match does not independently establish that an upstream fix is present.

Transfers reduce and flush first, then increase and flush, and finally verify state. They take time and may wait for dirty data from other workloads on the same filesystem. Fixed limits incur no automatic-transfer cost while unchanged; manual resizing still has transaction and flush costs.

Pending transactions are stored at `/var/lib/mergerfs-quota/pending.json`. Retain the journal after a failure and use the original version, configuration, and applicable recovery entry point. Fixed mode must resume the original `init` or `resize`. Do not delete the journal or hand-edit limits to bypass checks. Stopping the service or uninstalling the tool does not remove ext4 quotas.

Before switching modes, stop writers and the old adjustment service, finish pending transactions, then preview and perform the offline resize and checks. Editing a configuration file does not stop an already-running service.

## 5. Offline maintenance

These commands preview work. Execution requires exclusive directory access, stopped writers and applications holding files open, stopped adjustment services, and `--execute --offline`:

```sh
mergerfs-quota balance /etc/mergerfs-quota/config.json --scope batch --max-moves 10
mergerfs-quota dedup /etc/mergerfs-quota/config.json --scope batch --max-bytes 1GiB
mergerfs-quota remove-path /etc/mergerfs-quota/config.json --branch disk1 --max-scan 5000
```

Drop `CAP_SYS_RESOURCE` for maintenance too, for example with `setpriv --bounding-set=-sys_resource`, and keep other users from concurrently changing the directories.

| Command | Behavior and tool-specific limits |
| --- | --- |
| `balance` | Balances project usage relative to hard limits, not whole-disk utilization; skips space shortages and path conflicts |
| `dedup` | Checks content and metadata of regular files at the same relative path across branches; intentional replicas may also be removed |
| `remove-path` | Evacuates project files without guaranteeing completion; `--detach-empty` only removes a verified empty runtime branch, without updating persistent configuration or redistributing quota |

Defaults allow up to 100 files and 1 GiB of logical data per invocation. Use `--max-scan`, `--rate`, and `--scope` to bound work. Hard links, special files, and metadata conflicts may be rejected; sparse files may expand. Completed file operations are not rolled back as a batch.

## 6. Write errors and reports

Quota exhaustion may be reported by a write or a later `fsync`. Applications should check confirmed length and content rather than blindly retrying appends. Distinguish reaching the configured total, early per-branch exhaustion, and physical-space exhaustion when reporting failures.

Include version, mode, sanitized configuration, branch status, mount options, failure stage, and a minimal reproduction. General mergerfs file-layout and NFS maintenance behavior is covered by the [upstream documentation](https://trapexit.github.io/mergerfs/latest/).
