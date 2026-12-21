"""Measures the peak resident memory of a bounded query (TI-05).

The script builds a synthetic table inside DuckDB, runs one read against it
and reports the peak resident set size of the process. It exists to produce
evidence that the retrieval limit bounds the memory a query needs, so it is
run once per size and per mode and the runs are compared.

Measurement platform
--------------------
resource.getrusage(RUSAGE_SELF).ru_maxrss reports the peak resident set size
of the whole process. Linux reports it in kibibytes, macOS in bytes; this
script converts it to MiB for both. The value is a high-water mark: it never
decreases, and it includes the interpreter, the database buffer pool and
every allocation the process made. The reported growth is the difference
between the peak taken after the table was built and the peak taken after the
read, so it isolates the cost of the read itself.

Modes
-----
bounded    the retrieval limit that PR #4 introduced: at most --limit rows are
           read, plus one row to detect the overflow.
unbounded  the pattern PR #4 replaced: the whole result is materialized before
           it is cut down. It is only run on a small table, because the point
           of the change is that this pattern does not scale.

Usage
-----
    python scripts/measure_bounded_rss.py --rows 2000000 --mode bounded
"""

import argparse
import json
import os
import resource
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("PYTHON_DOTENV_DISABLED", "1")

from core.db_engine import DatabaseEngine


def peak_rss_mib():
    """Returns the peak resident set size of this process in MiB."""
    raw = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform == "darwin":
        return raw / (1024 * 1024)
    return raw / 1024


def build_table(engine, rows):
    """Builds the synthetic table inside DuckDB, without a pandas frame."""
    # This fixed DDL seeds the local benchmark, outside the app tool routes.
    engine._conn.execute(
        f"CREATE OR REPLACE TABLE synthetic_large AS "
        f"SELECT i AS x, i * 2 AS y FROM range(0, {rows}) t(i)"
    )
    engine._approved_tables.add("synthetic_large")


def main():
    parser = argparse.ArgumentParser(description="Measure the peak RSS of a bounded query.")
    parser.add_argument("--rows", type=int, default=2_000_000)
    parser.add_argument("--limit", type=int, default=5_000)
    parser.add_argument("--mode", choices=("bounded", "unbounded"), default="bounded")
    arguments = parser.parse_args()

    engine = DatabaseEngine()
    build_table(engine, arguments.rows)
    baseline = peak_rss_mib()

    if arguments.mode == "bounded":
        result = engine.execute_sql_detailed(
            "SELECT * FROM synthetic_large", max_rows=arguments.limit)
        if result.error:
            parser.exit(1, f"{result.error}\n")
        materialized = result.returned_rows
        total_known = result.total_rows
        truncated = result.truncated
    else:
        # The retrieval pattern that PR #4 replaced. It reaches into the
        # connection on purpose: the point is to measure the old behaviour.
        rows = engine._conn.execute("SELECT * FROM synthetic_large").fetchall()
        materialized = len(rows)
        total_known = len(rows)
        truncated = False

    peak = peak_rss_mib()
    report = {
        "platform": sys.platform,
        "python": sys.version.split()[0],
        "mode": arguments.mode,
        "table_rows": arguments.rows,
        "limit": arguments.limit,
        "materialized_rows": materialized,
        "total_known": total_known,
        "truncated": truncated,
        "baseline_peak_rss_mib": round(baseline, 1),
        "peak_rss_mib": round(peak, 1),
        "peak_rss_growth_mib": round(peak - baseline, 1),
    }
    engine.close()
    print(json.dumps(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
