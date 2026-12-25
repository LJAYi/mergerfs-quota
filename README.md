# mergerfs-quota

**Capacity budgets for mergerfs. Fixed or dynamic.**

Linux · Python 3.9+ · [MIT](LICENSE)

English · [简体中文](README.zh-CN.md) · [Usage guide](docs/USAGE.md) · [Validation](docs/VALIDATION.md)

Give a mergerfs share a capacity budget while keeping your independent ext4 filesystems. Choose fixed limits for each disk, or let unused quota move between disks as demand changes.

mergerfs-quota uses ext4 project quotas for enforcement and stock mergerfs for file placement. No custom mergerfs build is required.

## Why this project exists

Stock mergerfs provides the merged view and branch-selection policy, but it does not provide a project-level capacity budget for a directory such as `project-root`, nor does it guarantee that every local, NFS, and SMB client will see that directory's budget through `statfs`.

`mergerfs-quota` is an external quota manager that fills that gap without replacing mergerfs. It maintains fixed or dynamic project budgets, coordinates per-branch ext4 project quotas, and exposes a quota-aware capacity view in configurations that have been validated. The two layers must describe the same tree: if mergerfs uses whole-disk roots while the quota manager accounts only for a deeper path such as `project-root`, the accounting and the branch selected for a write can diverge. In that layout, a client may receive `EDQUOT` before the physical pool is full.

## Highlights

- **One project budget.** Set an aggregate limit for a project-directory pool, with quota-aware capacity reporting in the validated configuration.
- **Two allocation modes.** Keep branch limits fixed, or transfer quota automatically using filesystem events.
- **No recurring file scan for quota control.** Dynamic allocation reads kernel counters; fixed allocation needs no adjustment daemon.
- **Recoverable quota changes.** Journaled initialization, resizing, and transfers, with checks before continuing interrupted operations.
- **Offline maintenance.** Preview and run file balancing, same-path deduplication, or branch evacuation within the project's quotas.

## Choose a mode

| | Fixed | Dynamic |
| --- | --- | --- |
| Configure | Pool budget and each branch's limit | Pool budget; the service manages branch limits |
| Unused quota elsewhere | Stays on that branch | Can be transferred to a branch that needs it |
| Adjustment daemon | Not required | Event-driven, with periodic idle checks |
| Best fit | Predictable allocation, fewer moving parts | Uneven growth across branches |

See the [fixed](examples/fixed.json) and [dynamic](examples/project.json) configuration examples. Omitting `allocation` selects dynamic mode.

## Try it without touching a disk

From a source checkout:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install .

# Preview a plan from bundled sample data. No live disk queries or changes.
.venv/bin/mergerfs-quota plan examples/config.json \
  --snapshot examples/snapshot.json --json
```

For live use, start with the [setup and operations guide](docs/USAGE.md). It covers ext4 project accounting, required mount options, permissions, and recovery. Installation does not configure disks or export shares.

## What changes when you add quotas

- **Fixed limits can strand free quota.** A branch may reach its limit while other branches still have quota available; using it requires an explicit resize or suitable file migration.
- **Dynamic transfers are not instantaneous.** They incur transaction and flush costs. A burst can consume a branch's quota before replenishment, causing an early write failure.
- **Capacity reporting can fluctuate during transfers.** Per-filesystem changes and capacity reads are not one atomic operation. Fixed mode avoids automatic-transfer fluctuations.
- **The quota view is not universally identical across protocols.** FUSE, NFS, and SMB may cache or forward `statfs` differently. A project budget that is correct locally is not automatically guaranteed to appear as the same total and free space in every client.
- **The directory layout is part of the configuration.** The mergerfs branch root, the quota-managed project root, and the exported entry point must be explicitly aligned. Mixing a whole-disk root, an intermediate account directory, and a deeper project directory is not inferred or repaired automatically.
- **This preview has a bounded configuration scope.** It targets ext4 project-directory pools with specific mount and permission settings; one quota manager is supported at a time. Offline maintenance requires exclusive access.
- **Recovery is not fully qualified.** Persistent quota state, active NFS/SMB handles, in-flight writes, restart timing, and physical power-loss recovery still require deployment-specific acceptance tests. Passing an isolated test does not cover every production failure mode.

The [usage guide](docs/USAGE.md) explains these requirements and the lifecycle of installed quotas. Existing mergerfs behavior is documented upstream rather than repeated here as a new project limitation.

## Validation and status

**The project is in preview.** Start with a small workload and recoverable data.

The runtime baseline has passed fixed- and dynamic-allocation trials over cross-machine NFS, interrupted-resize recovery, and full readback checks. Regression tests and reproducible-build checks are also recorded. These results support bounded trials; they do not establish TB-scale, multi-day, or physical power-loss qualification.

See [validation scope and results](docs/VALIDATION.md) for what was tested and what remains open.

## Next steps

- Longer real workloads, larger files, and reproducible performance comparisons.
- Lower adjustment overhead and clearer capacity-pressure diagnostics.
- Better monitoring, deployment guidance, and broader maintenance coverage.

Development remains focused on this standalone quota manager. Upstream filesystem or NFS changes are outside the current scope.

## Contributing

Reproducible reports, workload feedback, and documentation improvements are welcome. Include your version, allocation mode, sanitized configuration, and expected versus observed behavior. Please remove credentials and private infrastructure details from logs.

See [Development](docs/DEVELOPMENT.md) for regression tests and reproducible builds.

## Acknowledgements

Thanks to **Antonio SJ Musumeci ([trapexit](https://github.com/trapexit)) and the [mergerfs](https://github.com/trapexit/mergerfs) contributors** for the filesystem and interfaces this project builds on; to [mergerfs-tools](https://github.com/trapexit/mergerfs-tools) for its ecosystem of maintenance tools; and to the Linux ext4, quota, FUSE, and filesystem-tool maintainers.

Thanks also to the OpenMediaVault and OMV-Extras communities for the integration environment. This is an independent project, not an official mergerfs component or OMV plugin.

## License

[MIT](LICENSE). Third-party projects retain their own licenses.
