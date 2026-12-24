"""Verify the release stress records against the independent build inputs."""
import json
from pathlib import Path
import sys
from rc21_identity import expected, WHEEL
from summarize_rc18 import summary, LIMIT

CASES = [(c,d) for d in (0,100,250,500) for c in ("hot","burst")]*3
CASES += [("single",d) for d in (0,100,250,500,500,500)]
CASES += [("paced",500),("create",0),("fresh",250),("full",0),("jobs",500),("stream",500)]


def verify(row, identity, version="0.3.0rc21"):
    if row.get("identity") != identity or row.get("version") != version:
        raise ValueError("mixed or unidentified experiment")
    for view in ("pool","nfs"):
        tolerance = 1024 if view == "nfs" else 1
        first,last = row[view+"_available_kib"][2:]
        for value,key in ((first,"before"),(last,"after")):
            actual = sum(row[key])
            if not 0 <= actual <= LIMIT or abs(actual-value) >= tolerance or (not actual and value):
                raise ValueError(f"{view} {key} does not match branch balances")


def main(folder):
    if not __debug__:
        raise SystemExit("requires assertions")
    identity = expected(folder/WHEEL,folder/"config.json",Path(__file__).resolve().parent)
    rows = [json.loads(s) for s in (folder/"stress.jsonl").read_text().splitlines()]
    assert [(r["case"],r["delay_ms"]) for r in rows] == CASES
    for row in rows:
        verify(row,identity)
    result = summary(rows)
    print(json.dumps(dict(identity=identity,**result),indent=2))
    if result["stats"]["early"] or result["stats"]["partial"]:
        raise SystemExit("unexpected refusal or unconfirmed tail")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
