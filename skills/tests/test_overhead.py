"""Overhead options change what is recorded, as references/overhead.md says.

The tests assert structure: slice counts, depths, names, and the SQL the
overhead reference gives. They never assert timings, which depend on the
machine.
"""

import csv
import io
import re
import subprocess
import sys

import pytest
from support import SCRIPTS, WORKLOADS, record


def result_sets(stdout):
    """Split CSV output into result sets; each is a list of rows, header first."""
    sets = []
    for chunk in re.split(r"\n\s*\n", stdout.strip()):
        if chunk.strip():
            sets.append(list(csv.reader(io.StringIO(chunk))))
    return sets


def as_dicts(table):
    header, *body = table
    return [dict(zip(header, row)) for row in body]


LIBRARY = WORKLOADS / "overhead_library.py"
LIBRARY_STEPS = 2000
TINY_CALLS = 20000
C_ITERATIONS = 20000
FIB_N = 15  # 2*fib(16) - 1 = 1973 calls


@pytest.fixture(scope="module")
def overhead_traces(tmp_path_factory, viztracer):
    out = tmp_path_factory.mktemp("overhead")
    library_default = record(
        viztracer, out / "library.json", LIBRARY, args=(str(LIBRARY_STEPS),)
    )
    library_include = record(
        viztracer,
        out / "library_include.json",
        LIBRARY,
        "--include_files",
        str(LIBRARY),
        args=(str(LIBRARY_STEPS),),
    )
    c_default = record(
        viztracer,
        out / "c_default.json",
        WORKLOADS / "overhead_c_calls.py",
        args=(str(C_ITERATIONS),),
    )
    c_no_builtins = record(
        viztracer,
        out / "c_ignore.json",
        WORKLOADS / "overhead_c_calls.py",
        "--ignore_c_function",
        args=(str(C_ITERATIONS),),
    )
    fib_shallow = record(
        viztracer,
        out / "fib_depth5.json",
        WORKLOADS / "overhead_recursion.py",
        "--max_stack_depth",
        "5",
        args=(str(FIB_N),),
    )
    tiny_long_only = record(
        viztracer,
        out / "tiny_min.json",
        WORKLOADS / "overhead_tiny.py",
        "--min_duration",
        "1ms",
        args=(str(TINY_CALLS),),
    )
    tiny_default = record(
        viztracer,
        out / "tiny_default.json",
        WORKLOADS / "overhead_tiny.py",
        args=(str(TINY_CALLS),),
    )
    return {
        "library_default": library_default,
        "library_include": library_include,
        "c_default": c_default,
        "c_no_builtins": c_no_builtins,
        "fib_shallow": fib_shallow,
        "tiny_long_only": tiny_long_only,
        "tiny_default": tiny_default,
    }


def count(query, trace, where):
    table = result_sets(
        query(
            trace=trace,
            sql=f"SELECT COUNT(*) AS n FROM slice WHERE {where};",
        )
    )[0]
    return int(as_dicts(table)[0]["n"])


def test_include_files_keeps_the_user_calls_and_drops_the_library(
    query, overhead_traces
):
    default = overhead_traces["library_default"]
    include = overhead_traces["library_include"]
    # The library's calls are in the default trace, and far outnumber the user's.
    assert count(query, default, "name GLOB '*fractions.py:*'") > 0
    # The user's step() runs once per iteration, and all of it is kept.
    assert count(query, include, "name GLOB 'step (*'") == LIBRARY_STEPS
    # Library frames are gone, and the trace is much smaller than the default.
    assert count(query, include, "name GLOB '*fractions.py:*'") == 0
    assert count(query, default, "1=1") >= 10 * count(query, include, "1=1")


def test_ignore_c_function_removes_every_builtin_slice(query, overhead_traces):
    default = overhead_traces["c_default"]
    no_c = overhead_traces["c_no_builtins"]
    # abs, len and min run once per iteration in the loop (the trace may hold a
    # few more calls made by the CLI before the script starts).
    for builtin in ("builtins.abs", "builtins.len", "builtins.min"):
        assert count(query, default, f"name = '{builtin}'") >= C_ITERATIONS
        assert count(query, no_c, f"name = '{builtin}'") == 0
    # C slices have no "(file:line)" suffix, and none are left in the trace.
    assert count(query, no_c, "name NOT GLOB '* (*:*)' AND category = 'FEE'") == 0
    # The Python function is still recorded.
    assert count(query, no_c, "name GLOB 'main (*'") == 1


def test_max_stack_depth_bounds_the_recorded_depth(query, overhead_traces):
    table = result_sets(
        query(
            trace=overhead_traces["fib_shallow"],
            sql="SELECT MAX(depth) AS deepest, COUNT(*) AS n FROM slice "
            "WHERE category = 'FEE';",
        )
    )[0]
    row = as_dicts(table)[0]
    assert int(row["deepest"]) <= 5
    # Without the limit, fib(15) records all 1973 calls; with it, far fewer.
    assert int(row["n"]) < 2 * FIB_N * 5


def test_min_duration_drops_calls_shorter_than_the_threshold(query, overhead_traces):
    trace = overhead_traces["tiny_long_only"]
    # None of the 20000 one-line add() calls lasts 1 ms.
    assert count(query, trace, "name GLOB 'add (*'") == 0
    shortest = result_sets(
        query(
            trace=trace,
            sql="SELECT MIN(dur) AS shortest_ns FROM slice WHERE dur >= 0;",
        )
    )[0]
    assert int(as_dicts(shortest)[0]["shortest_ns"]) >= 999_000
    assert (
        count(query, overhead_traces["tiny_default"], "name GLOB 'add (*'")
        == TINY_CALLS
    )


def test_overhead_estimate_counts_the_known_calls(overhead_traces):
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "overhead.py"),
            str(overhead_traces["tiny_default"]),
            "110",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    _, summary, functions = result_sets(result.stdout)
    row = as_dicts(summary)[0]
    assert int(row["recorded_calls"]) >= TINY_CALLS
    assert float(row["est_overhead_ms"]) > 0
    assert any(row["name"].startswith("add (") for row in as_dicts(functions))


def test_overhead_calibrates_recorded_call_cost(overhead_traces):
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "overhead.py"),
            str(overhead_traces["tiny_default"]),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    cost = as_dicts(result_sets(result.stdout)[0])[0]
    assert float(cost["ns_per_call"]) > 0
