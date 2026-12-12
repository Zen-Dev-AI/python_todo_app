"""Summarise a k6 CSV run into 10-second buckets: rate, p50, p95, errors.

k6 run --out csv=loadtest/results/run.csv -e MODE=breakpoint loadtest/crud.js
python loadtest/knee.py loadtest/results/run.csv
"""

import csv
import statistics
import sys
from collections import defaultdict

BUCKET_S = 10


def main(path: str) -> None:
    durations: dict[int, list[float]] = defaultdict(list)
    failed: dict[int, int] = defaultdict(int)
    with open(path, newline="", encoding="utf-8") as f:
        rows = csv.DictReader(f)
        start = None
        for row in rows:
            if row["metric_name"] not in {"http_req_duration", "http_req_failed"}:
                continue
            ts = int(row["timestamp"])
            start = ts if start is None else start
            bucket = (ts - start) // BUCKET_S * BUCKET_S
            if row["metric_name"] == "http_req_duration":
                durations[bucket].append(float(row["metric_value"]))
            elif float(row["metric_value"]) == 1:
                failed[bucket] += 1
    print(f"{'t(s)':>5} {'req/s':>7} {'p50 ms':>8} {'p95 ms':>8} {'errors':>6}")
    for bucket in sorted(durations):
        values = durations[bucket]
        p50 = statistics.median(values)
        p95 = statistics.quantiles(values, n=20)[-1] if len(values) > 1 else values[0]
        print(
            f"{bucket:>5} {len(values) / BUCKET_S:7.0f} {p50:8.1f} {p95:8.1f} "
            f"{failed[bucket]:6}"
        )


if __name__ == "__main__":
    main(sys.argv[1])
