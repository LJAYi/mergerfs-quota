"""Offline validation of RC16 rolling writer logs and monotonic statvfs samples."""
import csv
import gzip
import json
from pathlib import Path
import sys


LIMIT = 72 * 1024**2  # KiB


def stats(samples, column):
    totals = [row[column] for row in samples]
    delta = [LIMIT - n for n in totals]
    # Observed run span only, not inferred duration between two samples.
    first = None
    span = runs = 0
    for row, diff in zip(samples, delta):
        if diff <= 0:
            first = None
            continue
        if first is None:
            runs += 1
            first = row[column+2]
        span = max(span, row[column+2] - first)
    return dict(samples=len(totals), low=sum(n>0 for n in delta), high=sum(n<0 for n in delta),
                min_kib=min(totals), max_kib=max(totals), low_runs=runs,
                longest_low_span_ms=round(span / 1e6, 3),
                average_shortfall_kib=round(sum(max(0,n) for n in delta)/len(delta), 2),
                min_available_kib=min(row[column+1] for row in samples),
                zero_available=sum(row[column+1] == 0 for row in samples))


def recovery(path):
    rows = [json.loads(line) for line in Path(path).read_text().splitlines()]
    failures = []
    for row in rows:
        assert row["verified_files"] == (8 if row["case"] == "burst" else 4)
        assert {i for i, (_,e) in enumerate(row["results"]) if e} == {
            f["index"] for f in row["failures"]}
        if row.get("mode") in ("offset","repeat"):
            assert 512 <= 1024**2-sum(row["before"]) <= 576
        else:
            assert sum(row.get("before", [])) == (0 if row["case"] == "full" else 1024**2)
        for f in row["failures"]:
            n, error = row["results"][f["index"]]
            assert error in (28,122) and f["ack_bytes"] == (n+1)*1024**2
            assert f["client_after_remount"] == f["backing_bytes"]
            assert 0 <= f["unconfirmed_bytes"] == f["backing_bytes"]-f["ack_bytes"] <= 1024**2
            if row.get("mode") == "repeat":
                assert f["duplicate_bytes"] == f["unconfirmed_bytes"] >= 0
                assert f["observed_bytes"] == f["target_blocks"]*1024**2 + f["duplicate_bytes"]
            else:
                assert f["backing_bytes"] + f["resumed_bytes"] == f["target_blocks"]*1024**2
            failures.append(f)
    return dict(label=Path(path).name, trials=len(rows), refused=len(failures),
                partial=sum(0<f["unconfirmed_bytes"]<1024**2 for f in failures),
                duplicated=sum(f.get("duplicate_bytes",0)>0 for f in failures),
                stale_sizes=sum(f["client_before_remount"] != f["backing_bytes"] for f in failures),
                tail_kib=[f["unconfirmed_bytes"]//1024 for f in failures],
                verified_files=sum(row["verified_files"] for row in rows))


def summarize(prefix):
    rows = [json.loads(line) for line in Path(prefix+".jsonl").read_text().splitlines()]
    summary = rows.pop()
    begin, end = summary["start_ns"], summary["stop_ns"]
    assert end - begin >= summary["seconds"] * 10**9
    # The fixture checks final project usage against st_blocks. A 1 MiB
    # retained seed can still own an extra extent-tree cluster after truncate.
    released = sum(summary["after"]) - sum(summary["before"])
    if summary["existing"]:
        assert summary["before"] == [256*1024]*4
        assert all(n >= 0 and n%64 == 0 for n in summary["after"])
        assert -8*64 <= released <= 0
    else:
        assert released == 0
    assert all(0 < m <= summary["window_kib"] for m in summary["moves_kib"])
    previous = begin
    for i, row in enumerate(rows, 1):
        assert row["batch"] == i and len(row["counts"]) == 8 and sum(row["counts"]) == 768
        assert len(row["results"]) == 8
        failures = {f["index"]:f for f in row.get("failures", [])}
        assert set(failures) == {j for j, (_,e) in enumerate(row["results"]) if e}
        for j, (n, error) in enumerate(row["results"]):
            if error:
                f = failures[j]
                assert summary["existing"] and error in (28,122) and 0 <= n <= row["counts"][j]
                assert f["ack_bytes"] == (n+1)*1024**2
                assert 0 <= f["backing_bytes"] - f["ack_bytes"] <= 1024**2
            else:
                assert n == row["counts"][j]
        assert len(row["locations"]) == 8 and set(row["locations"]) <= set(range(4))
        assert previous <= row["begin_ns"] < row["end_ns"] <= row["verified_ns"] <= end
        previous = row["verified_ns"]
    with gzip.open(prefix+".csv.gz", "rt") as f:
        samples = [list(map(int, r)) for r in csv.reader(f)]
    assert samples[0][0] <= begin and samples[-1][-1] >= end - 100_000_000
    assert all(len(r)==7 and r[0] <= r[3] <= r[6] and
               0 <= r[2] <= r[1] and 0 <= r[5] <= r[4] for r in samples)
    assert all(a[-1] <= b[0] for a,b in zip(samples,samples[1:]))
    samples = [r for r in samples if begin <= r[0] and r[-1] <= end]
    gaps = [b[0]-a[0] for a,b in zip(samples,samples[1:])]
    return dict(label=Path(prefix).name, seconds=round((end-begin)/1e9, 3),
                writer_seconds=round(sum(r["end_ns"]-r["begin_ns"] for r in rows)/1e9, 3),
                batches=len(rows), unpaced=sum(r["pace"] == 0 for r in rows),
                failed_batches=sum(bool(row.get("failures")) for row in rows),
                failed_files=sum(len(row.get("failures",[])) for row in rows),
                confirmed_mib=sum(n for row in rows for n,_ in row["results"]),
                retained_extra_kib=-released, transfers=len(summary["moves_kib"]),
                max_transfer_kib=max(summary["moves_kib"], default=0),
                mean_gap_ms=round(sum(gaps)/len(gaps)/1e6, 3), max_gap_ms=round(max(gaps)/1e6, 3),
                client=stats(samples, 1), pool=stats(samples, 4))


if __name__ == "__main__":
    if not __debug__ or not sys.argv[1:]:
        raise SystemExit("run with assertions enabled and at least one result prefix")
    for prefix in sys.argv[1:]:
        print(json.dumps(recovery(prefix) if prefix.endswith(".jsonl") else summarize(prefix)))
