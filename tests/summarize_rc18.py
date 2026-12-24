"""Replay the RC18 guest reports offline. Do not merge tuning runs with release data."""
from collections import Counter
import json
from pathlib import Path
import sys

LIMIT = 72*1024**2
MIB = 1024**2
SIZES = dict(burst=768,hot=768,single=384,paced=384,jobs=3072,stream=3072,
             create=8,fresh=768,full=4)


def validate(r):
    case = r["case"]
    assert r["version"] in ("0.3.0rc17","0.3.0rc18","0.3.0rc19","0.3.0rc20","0.3.0rc21","0.3.0rc22","0.3.0rc23","0.3.0rc23+fix1","0.3.0rc24","0.3.0rc24+fix1")
    assert r["delay_ms"] in (0,100,250,500)
    assert len(r["results"]) == (1 if case in ("single","stream","paced")
                                 else 4 if case=="full" else 8)
    assert len(r["times"]) == len(r["results"])
    assert all(r["begin_ns"] <= a <= b <= r["end_ns"] for a,b in r["times"])
    moves = [x for x in r["log"] if "changes" in x]
    fences = [x["fence"] for x in r["log"] if "fence" in x]
    assert len(moves)==r["counts"]["transfers"] and len(fences)==2*len(moves)
    assert all(b-a >= r["delay_ms"]*10**6 for a,b in fences)
    assert all(a[1] <= b[0] for a,b in zip(fences,fences[1:]))
    for x in moves:
        delta = [v["delta_kib"] for v in x["changes"]]
        assert sum(delta)==0 and x["total_kib"]==LIMIT and not x["recovered"]
        assert 0 < sum(max(0,d) for d in delta) <= x["window_kib"] <= MIB
        if case in ("burst","hot","single","paced"):
            assert x["window_kib"] <= (256 if r["version"] in ("0.3.0rc19","0.3.0rc20","0.3.0rc21","0.3.0rc22","0.3.0rc23","0.3.0rc23+fix1","0.3.0rc24","0.3.0rc24+fix1") else 128)*1024
    for key in ("pool","nfs"):
        lo,hi,low = r[key]
        assert LIMIT-MIB <= lo <= hi == LIMIT and 0 <= low <= r["samples"]
        if r["version"] in ("0.3.0rc20","0.3.0rc21","0.3.0rc22","0.3.0rc23","0.3.0rc23+fix1","0.3.0rc24","0.3.0rc24+fix1"):
            minimum, maximum, first, last = r[key+"_available_kib"]
            assert 0 <= minimum <= min(first,last) <= max(first,last) <= maximum <= LIMIT
    assert min(r["after"])>=0
    failed = {str(i) for i,(n,e) in enumerate(r["results"]) if e}
    assert failed == set(r["at_error"])
    if case == "create":
        assert r["results"] == [[0,28]]*8 and r["before"] == r["after"] == [256*1024]*4
    else:
        assert failed == set(r.get("tails",{}))
        for i in failed:
            info = r["tails"][i]
            count,err = r["results"][int(i)]
            assert err in (28,122)
            assert info["ack_bytes"] == (count+1)*MIB
            assert info["ack_bytes"] <= info["backing_bytes"] <= info["ack_bytes"]+MIB
            assert info["client_after_remount"] == info["backing_bytes"]
    if case=="full":
        assert len(failed)==4 and r["before"]==r["after"]==[0]*4 and not moves
    if case in ("burst","hot","single","paced","create"):
        assert r["before"] == [256*1024]*4
    if case in ("burst","hot"):
        assert sorted(r["locations"]) == [0,0,1,1,2,2,3,3]
        assert r["locations"][:4]==r["locations"][4:]
    if case in ("jobs","stream"):
        assert r["before"][r["locations"][0]] == 16*MIB + 16*1024
    if not failed:
        assert sum(n for n,e in r["results"])==SIZES[case]
    return bool(failed and case not in ("full","create"))


def summary(rows):
    stats = Counter()
    cases = {}
    display = {}
    for row in rows:
        failed = validate(row)
        key = row["case"]+"/"+str(row["delay_ms"])
        group = cases.setdefault(key,[0,0])
        group[0] += int(failed)
        group[1] += 1
        view = display.setdefault(key, dict(low=0, samples=0, max_shortfall_kib=0))
        view["low"] += row["nfs"][2]
        view["samples"] += row["samples"]
        view["max_shortfall_kib"] = max(view["max_shortfall_kib"], LIMIT-row["nfs"][0])
        if failed:
            for t in row["tails"].values():
                stats["early_files"] += 1
                stats["early_stale_length"] += int(t["client_before_remount"] != t["backing_bytes"])
                stats["max_unacknowledged_bytes"] = max(
                    stats["max_unacknowledged_bytes"], t["backing_bytes"]-t["ack_bytes"])
        stats.update(runs=1, early=int(failed), samples=row["samples"], nfs_low=row["nfs"][2],
                     moves=row["counts"]["transfers"], confirmed_mib=sum(n for n,e in row["results"]),
                     partial=sum(t["ack_bytes"]<t["backing_bytes"] for t in row.get("tails",{}).values()))
    return dict(stats=stats,early_and_total=cases,nfs_by_case=display)


if __name__=="__main__":
    if not __debug__:
        raise ValueError("requires assertions")
    rows = [json.loads(line) for path in sys.argv[1:] for line in Path(path).read_text().splitlines()]
    assert rows and len({row["version"] for row in rows})==1
    print(json.dumps(summary(rows)))
