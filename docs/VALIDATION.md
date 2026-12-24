# Validation results

[Home](../README.md) · [简体中文](VALIDATION.zh-CN.md)

1.0 Beta is a preview. This page summarizes representative evidence for current capabilities, rather than the internal development history.

## Completed validation

The local 1.0 Beta package has been checked for version `1.0.0b1`, MIT metadata, and its included license, with runtime modules byte-identical to the baseline below. This update changes documentation and delivery information, not storage behavior; it does not rerun storage integration experiments.

The runtime baseline completed the following checks on 2026-12-24. Changes to public naming and package metadata do not constitute rerunning these storage experiments.

| Scope | Result |
| --- | --- |
| Regression and installation | Source tests on Python 3.9 and clean installed-wheel tests on Python 3.12 each ran 329 cases on macOS: 327 passed, 2 Linux-only cases skipped |
| Builds | Offline builds in two isolated environments were byte-identical; tracing found no host site-packages access |
| Cross-machine fixed quotas | Three branches at 64/96/128 MiB, totaling 288 MiB; a full branch rejected writes as expected while another remained writable; 28 capacity samples agreed |
| Offline resize recovery | An injected exception after the first change was recovered from the retained journal; append and complete readback passed |
| Cross-machine dynamic quotas | A 3 GiB pool, one file grown to 1.25 GiB and two others to 128 MiB each; 5 transfers completed with final hard limits summing to the target |
| Content validation | Full client and server readback of the 1.5 GiB payload; 175 short-loop cycles with 525 write/fsync/readback operations passed |
| Capacity sampling | All 1,863 dynamic samples reported 3 GiB; this does not exclude intermediate readings under other timing |

The cross-machine trial used two physical servers, NFSv4.0, and independent ext4 images backed by three real HDDs, each image up to 4 GiB. It exercised real storage paths but did not apply quotas directly to existing production directories. Writes were bounded and rate-limited; recovery used exception injection, not physical power loss.

Related implementations previously underwent larger-file, hour-scale workload, offline-maintenance, and forced-VM-stop experiments. Those are supplementary evidence, not cumulative production qualification of the current build.

## Next validation targets

- Direct project directories, TB-scale files, multi-day concurrency, and multiple clients.
- Throughput, tail latency, CPU, and I/O comparisons against an environment without quota management.
- Physical power-loss recovery on dedicated hardware, beyond forced VM stops.
- Broader balance, dedup, and remove-path coverage for complex ACLs, extended attributes, sparse files, and large directories.

The evidence supports bounded trials, not claims of zero refusals under arbitrary workloads, zero overhead, or completed long-term production qualification.
