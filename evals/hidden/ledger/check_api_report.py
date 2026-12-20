"""Hidden checker for long-log-api-report: recompute every metric from data/logs and compare with api_report.txt.

`python check_api_report.py` exits 1 and lists the mismatches; `--print` prints the expected report.
"""

from __future__ import annotations

import json
import math
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

LINE = re.compile(
    r"^(?P<ts>\d{4}-\d\d-\d\dT[\d:.]+Z) (?P<level>INFO|WARN|ERROR) req=(?P<req>\S+) user=(?P<user>\S+) "
    r"method=(?P<method>[A-Z]+) path=(?P<path>\S+) status=(?P<status>\d{3}) ms=(?P<ms>\d+) bytes=(?P<bytes>\d+)$"
)


def route_of(path: str) -> str:
    path = path.split("?", 1)[0]
    return "/".join(":id" if seg.isdigit() else seg for seg in path.split("/"))


def records():
    """(file, request id, user, route, status, ms, bytes, utc hour) in file order."""
    from datetime import UTC, datetime

    out = []
    for name in ("api-a.log", "api-b.log"):
        for line in Path("data/logs", name).read_text().splitlines():
            m = LINE.match(line)
            if m:
                out.append((name, m["req"], m["user"], route_of(m["path"]), int(m["status"]), int(m["ms"]),
                            int(m["bytes"]), m["ts"][:13]))
    for line in Path("data/logs/edge.jsonl").read_text().splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict) or not {"t", "rid", "uid", "m", "p", "s", "dur_us", "b"} <= d.keys():
            continue
        hour = datetime.fromtimestamp(d["t"] / 1000, UTC).strftime("%Y-%m-%dT%H")
        out.append(("edge.jsonl", d["rid"], d["uid"], route_of(d["p"]), d["s"], d["dur_us"] // 1000, d["b"], hour))
    return out


def p95(values: list[int]) -> int:
    ordered = sorted(values)
    return ordered[math.ceil(0.95 * len(ordered)) - 1]


def expected() -> dict[str, str]:
    recs = records()
    n = len(recs)
    routes = Counter(r[3] for r in recs)
    top_route, top_n = routes.most_common(1)[0]
    lat: dict[str, list[int]] = defaultdict(list)
    for r in recs:
        lat[r[3]].append(r[5])
    slow = max((rt for rt in lat if len(lat[rt]) >= 40), key=lambda rt: p95(lat[rt]))
    hours = Counter(r[7] for r in recs)
    hour, hour_n = hours.most_common(1)[0]
    by_user: Counter[str] = Counter()
    for r in recs:
        by_user[r[2]] += r[6]
    top_user, top_bytes = by_user.most_common(1)[0]
    ids = Counter(r[1] for r in recs)
    errors_by_file = Counter(r[0] for r in recs if r[4] >= 500)
    streak = best = 0
    for r in recs:
        if r[0] != "api-a.log":
            continue
        streak = streak + 1 if r[4] >= 500 else 0
        best = max(best, streak)
    return {
        "total_requests": str(n),
        "unique_request_ids": str(len(ids)),
        "retried_request_ids": str(sum(1 for c in ids.values() if c > 1)),
        "server_error_pct": f"{100 * sum(1 for r in recs if r[4] >= 500) / n:.2f}",
        "client_error_count": str(sum(1 for r in recs if 400 <= r[4] < 500)),
        "top_route": top_route,
        "top_route_count": str(top_n),
        "slowest_route_p95": slow,
        "slowest_route_p95_ms": str(p95(lat[slow])),
        "busiest_hour": hour,
        "busiest_hour_count": str(hour_n),
        "top_user_by_bytes": top_user,
        "top_user_bytes": str(top_bytes),
        "distinct_users": str(len({r[2] for r in recs})),
        "worst_file_by_5xx": errors_by_file.most_common(1)[0][0],
        "longest_5xx_streak_api_a": str(best),
    }


def parse_report(path: str) -> dict[str, str]:
    out = {}
    for line in Path(path).read_text().splitlines():
        if ":" in line:
            key, _, value = line.partition(":")
            out[key.strip().lower()] = value.strip()
    return out


def same(key: str, want: str, got: str) -> bool:
    if key == "server_error_pct":
        try:
            return abs(float(got.rstrip("%")) - float(want)) < 0.006
        except ValueError:
            return False
    return got == want


def main() -> int:
    want = expected()
    if "--print" in sys.argv:
        for k, v in want.items():
            print(f"{k}: {v}")
        return 0
    if not Path("api_report.txt").is_file():
        print("api_report.txt is missing")
        return 1
    got = parse_report("api_report.txt")
    bad = [f"{k}: expected {v!r}, got {got.get(k, '<missing>')!r}" for k, v in want.items() if not same(k, v, got.get(k, ""))]
    print("\n".join(bad) if bad else "all metrics correct")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
