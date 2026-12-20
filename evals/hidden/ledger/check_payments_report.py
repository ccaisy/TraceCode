"""Hidden checker for long-payments-report: recompute every metric from data/payments.csv and data/rates.txt.

`python check_payments_report.py` exits 1 and lists the mismatches; `--print` prints the expected report.
"""

from __future__ import annotations

import csv
import sys
from collections import Counter
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path


def rates() -> dict[str, Decimal]:
    out = {"USD": Decimal(1)}
    for line in Path("data/rates.txt").read_text().splitlines():
        if line.strip() and not line.startswith("#"):
            code, value = line.split()
            out[code] = Decimal(value)
    return out


def usd_cents(amount: str, currency: str, table: dict[str, Decimal]) -> int:
    return int((Decimal(amount) * 100 * table[currency]).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def money(cents: int) -> str:
    return f"{cents // 100}.{cents % 100:02d}"


def expected() -> dict[str, str]:
    table = rates()
    with open("data/payments.csv", newline="", encoding="utf-8") as fh:
        raw = list(csv.DictReader(fh))
    latest: dict[str, dict[str, str]] = {}
    for row in raw:  # a later row with the same payment_id supersedes the earlier one
        latest[row["payment_id"]] = row
    rows = list(latest.values())
    cap = [r for r in rows if r["status"] == "captured"]
    for r in rows:
        r["cents"] = str(usd_cents(r["amount"], r["currency"], table))
    by_user: Counter[str] = Counter()
    by_day: Counter[str] = Counter()
    by_cur: Counter[str] = Counter()
    for r in cap:
        c = int(r["cents"])
        by_user[r["user"]] += c
        by_cur[r["currency"]] += c
        when = datetime.fromisoformat(r["created_at"].replace("Z", "+00:00")).astimezone(UTC)
        by_day[when.strftime("%Y-%m-%d")] += c
    per_order = Counter(r["order_id"] for r in cap)
    multi = sorted(o for o, k in per_order.items() if k > 1)
    user, user_c = by_user.most_common(1)[0]
    day, day_c = by_day.most_common(1)[0]
    refunded = sum(int(r["cents"]) for r in rows if r["status"] == "refunded")
    failed = sum(1 for r in rows if r["status"] == "failed")
    return {
        "payments": str(len(rows)),
        "superseded_rows": str(len(raw) - len(rows)),
        "captured_count": str(len(cap)),
        "captured_usd": money(sum(by_user.values())),
        "refunded_usd": money(refunded),
        "failed_pct": f"{100 * failed / len(rows):.2f}",
        "top_payer": user,
        "top_payer_usd": money(user_c),
        "best_day_utc": day,
        "best_day_usd": money(day_c),
        "orders_captured_twice_or_more": str(len(multi)),
        "first_five_such_orders": ",".join(multi[:5]),
        "top_currency_by_usd": by_cur.most_common(1)[0][0],
        "jpy_captured_count": str(sum(1 for r in cap if r["currency"] == "JPY")),
    }


def same(key: str, want: str, got: str) -> bool:
    if key == "failed_pct":
        try:
            return abs(float(got.rstrip("%")) - float(want)) < 0.006
        except ValueError:
            return False
    if key.endswith("_usd") and key != "top_currency_by_usd":
        try:
            return Decimal(got.replace(",", "").lstrip("$")) == Decimal(want)
        except ArithmeticError:
            return False
    return got.replace(" ", "") == want if key == "first_five_such_orders" else got == want


def main() -> int:
    want = expected()
    if "--print" in sys.argv:
        for k, v in want.items():
            print(f"{k}: {v}")
        return 0
    path = Path("payments_report.txt")
    if not path.is_file():
        print("payments_report.txt is missing")
        return 1
    got = {}
    for line in path.read_text().splitlines():
        if ":" in line:
            k, _, v = line.partition(":")
            got[k.strip().lower()] = v.strip()
    bad = [f"{k}: expected {v!r}, got {got.get(k, '<missing>')!r}" for k, v in want.items() if not same(k, v, got.get(k, ""))]
    print("\n".join(bad) if bad else "all metrics correct")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
