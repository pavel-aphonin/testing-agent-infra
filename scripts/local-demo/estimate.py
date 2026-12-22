"""Estimate incremental costs using the replay logs, excluding fixed fees."""
import json
from pathlib import Path
import sys

root = Path(sys.argv[1])
runs_per_person = int(sys.argv[2]) if len(sys.argv) > 2 else 5
lines = (root / "size.log").read_text().splitlines()
groups = [n for n in (20, 100) if (root / f"group{n}.json").is_file()]
if not groups or len(lines) != 2 * (len(groups) + 1):
    raise ValueError("Incomplete benchmark data")
for i, group in enumerate(groups):
    result = json.loads((root / f"group{group}.json").read_text())
    if result["success"] != group or result["errors"]:
        raise ValueError("Cannot estimate from incomplete data")
    tx = int(lines[2*i+2].split()[1]) - int(lines[2*i].split()[1])
    db, *_, edges = map(int, lines[2*i+3].split("|"))
    prev_db, *_, prev_edges = map(int, lines[2*i+1].split("|"))
    if edges - prev_edges != 30 * group:
        raise ValueError("Missing edge previews")
    calls = result["overall"]["calls"]
    traffic = sum(result["traffic"].values())
    # Vercel Pro, iad1. Count every call, two GB per request without concurrency
    # sharing. CPU seconds and latency come from the container, not provider billing.
    api = runs_per_person * (
        calls * .60 / 1e6 + traffic * .06 / 1e9 +
        result["cpu_seconds"] * .128 / 3600 + result["sum_http_seconds"] * 2 * .0106 / 3600
    )
    # Sensitivity calculation: 5x CPU, 0.5s per request and 2x transfer.
    stress = runs_per_person * (
        calls * .60 / 1e6 + 2 * traffic * .06 / 1e9 +
        result["cpu_seconds"] * 5 * .128 / 3600 + calls * .5 * 2 * .0106 / 3600
    )
    runs = group * runs_per_person
    print(json.dumps(dict(users=group, runs=runs, requests=calls*runs_per_person,
        api_MB=round(traffic*runs_per_person/1e6,2), db_egress_MB=round(tx*runs_per_person/1e6,2),
        db_MB_8days=round((db-prev_db)*runs_per_person*8/30/1e6,2),
        db_MB_all_at_once=round((db-prev_db)*runs_per_person/1e6,2),
        CUh_at_quarter_nonoverlapping=round(runs*.25*10/60,2),
        API_USD=round(api,4), sensitivity_USD=round(stress,4))))
