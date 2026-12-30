"""Usage: python overhead.py TRACE [NS_PER_CALL]

Run it with the Python of the traced run: the cost per recorded call is
calibrated in that Python unless given.
"""

import csv
import shutil
import statistics
import subprocess
import sys
import time
from pathlib import Path


def calibrate():
    from viztracer import VizTracer

    def f():
        pass

    def run():
        start = time.perf_counter()
        for _ in range(1_000_000):
            f()
        return time.perf_counter() - start

    samples = []
    for _ in range(3):
        plain = run()
        tracer = VizTracer(verbose=0)
        tracer.start()
        traced = run()
        tracer.stop()
        samples.append((traced - plain) * 1000)  # ns per call
    return statistics.median(samples)


SUMMARY = """WITH calls AS (SELECT COUNT(*) AS n FROM slice WHERE category = 'FEE')
SELECT n AS recorded_calls, ROUND(n * {ns} / 1e6, 1) AS est_overhead_ms,
  ROUND((SELECT MAX(ts + MAX(dur, 0)) - MIN(ts) FROM slice) / 1e6, 1) AS trace_span_ms
FROM calls"""
SHARE = """WITH child AS (
  SELECT parent_id, SUM(dur) AS child_ns, SUM(dur < 0) AS open_children
  FROM slice WHERE parent_id IS NOT NULL GROUP BY parent_id)
SELECT hex(s.name), COUNT(*) AS calls,
  ROUND(SUM(s.dur - COALESCE(c.child_ns, 0)) / 1e6, 3) AS self_ms,
  ROUND(COUNT(*) * {ns} * 100.0
    / NULLIF(SUM(s.dur - COALESCE(c.child_ns, 0)), 0), 1) AS est_overhead_pct
FROM slice s LEFT JOIN child c ON c.parent_id = s.id
WHERE s.category = 'FEE' AND s.dur >= 0 AND COALESCE(c.open_children, 0) = 0
GROUP BY s.name ORDER BY self_ms DESC LIMIT 15"""


def query(trace, sql):
    tool = Path(sys.executable).with_name("vizquery")
    tool = tool if tool.exists() else shutil.which("vizquery") or "vizquery"
    cmd = [tool, "query", "--format", "csv", "--no-agent", "-f", "-", trace]
    out = subprocess.run(cmd, input=sql, capture_output=True, text=True)
    if out.returncode:
        sys.exit("vizquery failed: " + " ".join(out.stderr.split()))
    return list(csv.reader(out.stdout.splitlines()))


if __name__ == "__main__":
    if len(sys.argv) not in (2, 3):
        sys.exit(__doc__)
    trace = sys.argv[1]
    ns = float(sys.argv[2]) if len(sys.argv) == 3 else calibrate()
    out = csv.writer(sys.stdout, lineterminator="\n")
    out.writerows([["ns_per_call"], [f"{ns:.1f}"], []])
    out.writerows(query(trace, SUMMARY.format(ns=ns)) + [[]])
    share = query(trace, SHARE.format(ns=ns))
    out.writerow(["name", *share[0][1:]])
    out.writerows([bytes.fromhex(row[0]).decode(), *row[1:]] for row in share[1:])
