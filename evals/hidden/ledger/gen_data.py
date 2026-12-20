"""Deterministic generator for evals/fixtures/ledger/data (logs and payments). Not used at eval time.

    python evals/hidden/ledger/gen_data.py evals/fixtures/ledger/data
"""

from __future__ import annotations

import json
import math
import random
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROUTES = [
    ("GET", "/v1/items", 30, 40), ("GET", "/v1/items/{id}", 22, 25), ("GET", "/v1/orders", 12, 90),
    ("POST", "/v1/orders", 8, 140), ("GET", "/v1/orders/{id}", 11, 60), ("POST", "/v1/orders/{id}/pay", 5, 260),
    ("GET", "/v1/users/{id}", 9, 30), ("GET", "/v1/search", 7, 180), ("GET", "/health", 4, 5),
]
STATUSES = [(200, 880), (201, 30), (304, 25), (400, 15), (401, 12), (404, 20), (429, 6), (500, 6), (502, 3), (503, 3)]
HOUR_WEIGHT = [1, 1, 1, 1, 1, 2, 3, 5, 8, 10, 12, 12, 11, 12, 13, 12, 10, 8, 6, 5, 4, 3, 2, 1]


def pick(rng, pairs):
    total = sum(w for _, w in pairs)
    r = rng.uniform(0, total)
    for value, w in pairs:
        r -= w
        if r <= 0:
            return value
    return pairs[-1][0]


def day_times(rng, day: datetime, n: int) -> list[datetime]:
    out = []
    for _ in range(n):
        hour = pick(rng, [(h, w) for h, w in enumerate(HOUR_WEIGHT)])
        out.append(day + timedelta(hours=hour, seconds=rng.randrange(3600), milliseconds=rng.randrange(1000)))
    return sorted(out)


def make_request(rng, users):
    method, template, _, base = pick(rng, [((m, t, w, b), w) for m, t, w, b in ROUTES])
    path = template.replace("{id}", str(rng.randrange(1, 4000)))
    if template == "/v1/search":
        path += f"?q={rng.choice(['pen', 'book', 'bag', 'lamp'])}&page={rng.randrange(1, 6)}"
    status = pick(rng, STATUSES)
    if template == "/v1/orders/{id}/pay" and rng.random() < 0.05:
        status = 502
    ms = max(1, int(rng.lognormvariate(math.log(base), 0.55)))
    size = rng.randrange(200, 9000) if method == "GET" else rng.randrange(80, 1500)
    return method, path, status, ms, size, rng.choice(users)


def gen_kv(rng, day, n, users, seed_prefix, burst):
    lines = []
    rid = rng.randrange(10_000, 50_000)
    times = day_times(rng, day, n)
    burst_left = 0
    for t in times:
        rid += rng.randrange(1, 4)
        method, path, status, ms, size, user = make_request(rng, users)
        if burst_left:
            status, burst_left = rng.choice([500, 502, 503]), burst_left - 1
        elif burst and rng.random() < 0.004:
            burst_left = rng.randrange(4, 9)
        level = "ERROR" if status >= 500 else ("WARN" if status >= 400 else "INFO")
        stamp = t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"
        line = f"{stamp} {level} req={seed_prefix}{rid:06d} user={user} method={method} path={path} status={status} ms={ms} bytes={size}"
        r = rng.random()
        if r < 0.008:
            lines.append(line[: line.index(" ms=") - rng.randrange(0, 12)])  # truncated: not a request record
            continue
        lines.append(line)
        if status >= 500 and rng.random() < 0.6:
            lines.append("    at app.handlers.dispatch (dispatch.py:%d)" % rng.randrange(20, 400))
            lines.append("    at app.db.query (db.py:%d)" % rng.randrange(20, 400))
        if rng.random() < 0.03:  # client retry: same request id, a little later
            t2 = t + timedelta(seconds=rng.randrange(1, 4), milliseconds=rng.randrange(1000))
            stamp2 = t2.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t2.microsecond // 1000:03d}Z"
            lines.append(f"{stamp2} INFO req={seed_prefix}{rid:06d} user={user} method={method} path={path} status=200 ms={ms + 3} bytes={size}")
        if rng.random() < 0.004:
            lines.append(f"{stamp} INFO deploy version=1.{rng.randrange(20, 40)}.{rng.randrange(10)} host=web-{rng.randrange(1, 5)}")
    return lines


def gen_json(rng, day, n, users):
    lines = []
    rid = rng.randrange(10_000, 50_000)
    for t in day_times(rng, day, n):
        rid += rng.randrange(1, 4)
        method, path, status, ms, size, user = make_request(rng, users)
        epoch_ms = int(t.timestamp() * 1000)
        rec = {"t": epoch_ms, "rid": f"e{rid:06d}", "uid": user, "m": method, "p": path, "s": status, "dur_us": ms * 1000, "b": size}
        text = json.dumps(rec, separators=(",", ":"))
        r = rng.random()
        if r < 0.006:
            lines.append(text[: len(text) // 2])  # invalid JSON
            continue
        lines.append(text)
        if rng.random() < 0.03:
            rec2 = dict(rec, t=epoch_ms + rng.randrange(1000, 4000), s=200, dur_us=(ms + 3) * 1000)
            lines.append(json.dumps(rec2, separators=(",", ":")))
        if rng.random() < 0.004:
            lines.append(json.dumps({"event": "heartbeat", "t": epoch_ms, "host": f"edge-{rng.randrange(1, 4)}"}, separators=(",", ":")))
    return lines


def gen_payments(rng, users):
    rows = []
    cur_w = [("USD", 55), ("EUR", 25), ("GBP", 12), ("JPY", 8)]
    start = datetime(2026, 3, 1, tzinfo=UTC)
    orders = 0
    for i in range(2700):
        orders += rng.randrange(1, 3)
        currency = pick(rng, cur_w)
        if currency == "JPY":
            amount = f"{rng.randrange(8, 400) * 100}"
        else:
            amount = f"{rng.randrange(5, 900)}.{rng.randrange(100):02d}"
        status = pick(rng, [("captured", 78), ("failed", 9), ("refunded", 6), ("pending", 7)])
        offset_h = rng.choice([0, 0, 0, 1, -5, -8, 9, 2])
        t = start + timedelta(seconds=rng.randrange(0, 7 * 86400)) 
        tz = timezone_text(offset_h)
        local = t + timedelta(hours=offset_h)
        stamp = local.strftime("%Y-%m-%dT%H:%M:%S") + tz
        note = rng.choice(["", "", "", "", "gift, wrapped", 'promo "SPRING"', "retry after timeout", "vip, express"])
        if note:
            note = '"' + note.replace('"', '""') + '"'
        rows.append([f"p{i + 1:05d}", f"o{orders:05d}", rng.choice(users), amount, currency, status, stamp, note])
    # some orders are charged twice
    for _ in range(40):
        base = rng.choice(rows)
        if base[5] != "captured":
            continue
        dup = list(base)
        orders += 0
        dup[0] = f"p{len(rows) + 1:05d}"
        dup[6] = base[6]
        rows.append(dup)
    # status updates: a later row repeats an earlier payment_id and supersedes it
    for _ in range(60):
        base = rng.choice(rows[:2700])
        upd = list(base)
        upd[5] = rng.choice(["captured", "refunded", "failed"])
        rows.append(upd)
    return rows


def timezone_text(h: int) -> str:
    sign = "+" if h >= 0 else "-"
    return f"{sign}{abs(h):02d}:00" if h else "Z"


def main(out: Path) -> None:
    rng = random.Random(20260301)
    users = [f"u{n:03d}" for n in range(1, 61)]
    (out / "logs").mkdir(parents=True, exist_ok=True)
    (out / "logs" / "api-a.log").write_text("\n".join(gen_kv(rng, datetime(2026, 3, 1, tzinfo=UTC), 2300, users, "a", True)) + "\n")
    (out / "logs" / "api-b.log").write_text("\n".join(gen_kv(rng, datetime(2026, 3, 2, tzinfo=UTC), 2300, users, "b", False)) + "\n")
    (out / "logs" / "edge.jsonl").write_text("\n".join(gen_json(rng, datetime(2026, 3, 3, tzinfo=UTC), 1800, users)) + "\n")
    rows = gen_payments(rng, users)
    header = "payment_id,order_id,user,amount,currency,status,created_at,note"
    (out / "payments.csv").write_text("\n".join([header, *(",".join(r) for r in rows)]) + "\n")
    (out / "rates.txt").write_text("# USD per unit of currency, as of 2026-03-01\nEUR 1.0850\nGBP 1.2700\nJPY 0.0067\n")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
