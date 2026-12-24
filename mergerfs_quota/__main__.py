import argparse
import json
from pathlib import Path
import subprocess
import sys
import time

from .planner import inspect, plan, size, validate_config, require_dynamic
from .live import Live, QuotaRace, exclusive
from .maintenance import maintain, detach_empty
from .sync import reconcile
from .probe import collect
from .health import check, export_check


def render(result):
    def tib(n):
        return "unlimited" if n is None else f"{n / 1024**3:.6f}"

    view = result["pool"] if result.get("layout") == "project" else f"{result['pool']}/{result['directory']}"
    print(f"{view}  project {result['project_id']}"
          f"  sampled {result['sampled_at']}")
    dry = result.get("dry_run")
    print("DRY RUN" if dry else "READ ONLY", " |  TiB except delta")
    if result.get("allocation") == "fixed":
        print("FIXED allocation | live limits match config:", result["fixed_limits_match"])
        for row in result["branches"]:
            print(f"  {row['name']}: configured {tib(row['configured_hard_kib'])} TiB")
    print(f"{'branch':12} {'used':>11} {'hard':>11} {'disk free':>11} {'reserve':>11}"
          + (f" {'proposed':>11} {'delta GiB':>11} {'free @cap':>11}" if dry else ""))
    for r in result["branches"]:
        print(f"{r['name']:12} {tib(r['used_kib']):>11} {tib(r['hard_kib'] or None):>11}"
              f" {tib(r['free_kib']):>11} {tib(r['reserve_kib']):>11}"
              + (f" {tib(r['proposed_kib']):>11} {r['delta_kib']/1024**2:+11.3f}"
                 f" {tib(r['free_after_growth_kib']):>11}" if dry else ""))
    print(f"Used {tib(result['used_kib'])}  current cap {tib(result['hard_kib'])}"
          f"  target {tib(result['limit_kib'])}  target minus used "
          f"{tib(result['limit_kib'] - result['used_kib'])} TiB")
    if dry:
        print(f"Proposed total {tib(result['proposed_kib'])} TiB. No changes applied.")
    if "create" in result:
        print(f"mergerfs {result['create_policy'] or 'unknown policy'} minfreespace {result['minfreespace_bytes']} bytes")
        for key in ("create", "proposed_create"):
            if key in result:
                state = result[key]
                print(key, "eligible", state["eligible"], "below", state["below"],
                      "blocked", state["blocked_reason"])


def main(argv=None):
    maintenance = ("balance", "dedup", "remove-path")
    provisioning = ("init", "resize")
    parser = argparse.ArgumentParser(description="Ext4 project quotas for mergerfs")
    parser.add_argument("command", choices=["snapshot", "status", "plan", "check", "export-check", "sync", "broker", "predict", "events", *provisioning, *maintenance])
    parser.add_argument("--mergerfs-sha256", help="approved stock binary digest, required for export-check")
    parser.add_argument("--chunk", help="transfer ceiling (broker 64MiB, predict/events 1GiB across all donors)")
    parser.add_argument("--sample-ms", type=int, help="maximum active poll interval for predict (default 100 ms)")
    parser.add_argument("--pipeline", action="store_true",
                        help="experimental shared flush barrier for successive predict transfers")
    parser.add_argument("--client", type=Path, help="also check a locally mounted NFS view")
    parser.add_argument("config", type=Path)
    parser.add_argument("--snapshot", type=Path, help="use a saved JSON snapshot, no host queries")
    parser.add_argument("--json", action="store_true", help="emit KiB values as JSON")
    parser.add_argument("--execute", action="store_true", help="allow live changes")
    parser.add_argument("--offline", action="store_true", help="operator confirms exclusive offline maintenance")
    parser.add_argument("--branch", help="branch name to evacuate")
    parser.add_argument("--detach-empty", action="store_true", help="only detach a verified empty branch at runtime")
    parser.add_argument("--scope", default=".", help="subdirectory within project directory")
    parser.add_argument("--max-moves", type=int, default=100)
    parser.add_argument("--max-scan", type=int, help="stop after this many file candidates")
    parser.add_argument("--after", help="resume after a reported relative path")
    parser.add_argument("--rate", help="data read and write budget per second, e.g. 32MiB")
    parser.add_argument("--max-bytes", default="1GiB", help="logical file size budget")
    parser.add_argument("--tolerance", type=int, default=2, help="balance tolerance in percentage points")
    parser.add_argument("--threshold", default="1GiB", help="skip small quota shifts unless under pressure")
    parser.add_argument("--interval", type=int, help="normal interval in seconds, minimum 5; urgent sync rechecks in 5")
    args = parser.parse_args(argv)
    if (args.command == "export-check") != bool(args.mergerfs_sha256):
        parser.error("export-check requires --mergerfs-sha256 exclusively")
    if args.interval is not None and (args.command not in ("sync", "check") or args.interval < 5):
        parser.error("--interval requires sync or check and a minimum of five seconds")
    if args.client and args.command != "check":
        parser.error("--client requires check")
    if args.snapshot and args.command not in ("status", "plan"):
        parser.error("only status and plan accept offline snapshots")
    if args.command in ("broker", "predict", "events") and not args.execute:
        parser.error(f"{args.command} requires --execute")
    if args.chunk is not None and args.command not in ("broker", "predict", "events"):
        parser.error("--chunk requires broker, predict or events")
    if args.sample_ms is not None and args.command != "predict":
        parser.error("--sample-ms requires predict")
    if args.pipeline and args.command != "predict":
        parser.error("--pipeline requires predict")
    if args.execute and args.command not in (*maintenance, *provisioning, "sync", "broker", "predict", "events"):
        parser.error("this command is read-only")
    if args.command in (*maintenance, *provisioning) and args.execute and not args.offline:
        parser.error("stop all writers and confirm --offline before maintenance or provisioning")
    if args.branch and args.command != "remove-path":
        parser.error("--branch is only used by remove-path")
    if args.command == "remove-path" and not args.branch:
        parser.error("remove-path requires --branch NAME")
    if args.detach_empty and (args.command != "remove-path" or args.scope != "."):
        parser.error("--detach-empty requires remove-path without a subdirectory scope")
    if args.scope != "." and args.command not in maintenance:
        parser.error("--scope is only for file maintenance")
    if (args.max_scan is not None or args.after is not None or args.rate is not None) and (
            args.command not in maintenance or args.detach_empty):
        parser.error("scan controls require file maintenance without --detach-empty")
    try:
        config = json.loads(args.config.read_text(encoding="utf-8"))
        validate_config(config)
        if args.command in ("sync", "events", "predict", "broker"):
            require_dynamic(config)
        if config.get("layout") == "project" and args.command == "broker":
            raise ValueError("project pools do not support the broker")
        if args.command == "events":
            from .events import serve
            return serve(config, size(args.chunk or "1GiB"))
        if args.command == "predict":
            from .predict import serve
            return serve(config, size(args.chunk or "1GiB"),
                         100 if args.sample_ms is None else args.sample_ms, pipeline=args.pipeline)
        if args.command == "broker":
            from .demand import serve
            return serve(config, size(args.chunk or "64MiB"))
        if args.command == "export-check":
            from .events import EventLive
            with EventLive(config) as live:
                result = export_check(live, args.mergerfs_sha256)
                print(json.dumps(result))
                return 3 if result["blockers"] else 0
        if args.command == "check":
            with Live(config) as live:
                previous = None
                while True:
                    result = check(live, args.client)
                    if result["alerts"] != previous:
                        print(json.dumps(result), flush=True,
                              file=sys.stderr if result["alerts"] else sys.stdout)
                    if not args.interval:
                        return 3 if result["alerts"] else 0
                    previous = result["alerts"]
                    time.sleep(args.interval)
        if args.interval:
            with Live(config) as live:
                while True:
                    if args.execute:
                        try:
                            with exclusive() as state:
                                live.require_enforcement()
                                result = reconcile(live, state / "pending.json", size(args.threshold))
                        except QuotaRace as exc:
                            print(f"quota adjustment deferred: {exc}", file=sys.stderr, flush=True)
                            time.sleep(5)
                            continue
                    else:
                        result = plan(config, live.snapshot())
                    if not result.get("skipped"):
                        print(json.dumps(result), flush=True)
                    time.sleep(5 if result.get("create_pressure") else args.interval)
        if args.command in maintenance or args.command in (*provisioning, "sync"):
            from contextlib import nullcontext
            with exclusive() if args.execute else nullcontext() as state, Live(config) as live:
                journal = state / "pending.json" if state else None
                if args.command in provisioning:
                    from .initialize import initialize
                    result = initialize(live, journal, resize=args.command == "resize")
                elif args.command == "sync":
                    if args.execute:
                        live.require_enforcement()
                    result = (reconcile(live, journal, size(args.threshold)) if args.execute
                              else plan(config, live.snapshot()))
                else:
                    if journal and journal.exists():
                        raise ValueError("finish interrupted quota transaction first")
                    if args.detach_empty:
                        result = detach_empty(live, args.branch, args.execute)
                    else:
                        result = maintain(live, args.command, args.branch, args.scope,
                                          args.execute, args.max_moves, args.tolerance,
                                          size(args.max_bytes) * 1024, args.max_scan, args.after,
                                          size(args.rate) * 1024 if args.rate else 0)
                print(json.dumps(result, indent=2))
                return 0
        snap = (json.loads(args.snapshot.read_text(encoding="utf-8"))
                if args.snapshot else collect(config))
        result = (plan if args.command == "plan" else inspect)(config, snap)
        if args.command == "snapshot":
            print(json.dumps(snap, indent=2))
        elif args.json:
            print(json.dumps(result, indent=2))
        else:
            render(result)
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        print(f"mergerfs-quota: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
