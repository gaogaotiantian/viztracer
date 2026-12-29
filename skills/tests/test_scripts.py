"""The shipped SQL runs on real traces and gives the known answers."""

import csv
import io
import os
import re
import subprocess

import pytest
from support import REFERENCES, SCRIPTS, VIZQUERY_FLAGS, WORKLOADS

SCRIPT_FILES = sorted(SCRIPTS.glob("*.sql"))
TRACE_NAMES = [
    "hot",
    "hot_overflow",
    "recursion",
    "async",
    "fork",
    "spawn",
    "forkserver",
    "overlap",
    "open",
]
SQL_BLOCK = re.compile(r"```sql\n(.*?)```", re.S)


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


def find(table, column, value):
    """The first row (as a dict) whose `column` equals `value`."""
    for row in as_dicts(table):
        if row[column] == value:
            return row
    raise AssertionError(f"no row with {column}={value!r}")


def find_prefix(table, column, prefix):
    for row in as_dicts(table):
        if row[column].startswith(prefix):
            return row
    raise AssertionError(f"no row with {column} starting {prefix!r}")


def cookbook_blocks():
    cases = []
    for path in sorted(REFERENCES.glob("*.md")):
        for index, block in enumerate(
            SQL_BLOCK.findall(path.read_text(encoding="utf-8"))
        ):
            cases.append(pytest.param(block, id=f"{path.name}-{index}"))
    return cases


@pytest.mark.parametrize("script", SCRIPT_FILES, ids=lambda path: path.name)
@pytest.mark.parametrize("trace_name", TRACE_NAMES)
def test_every_script_runs_on_every_workload(query, traces, script, trace_name):
    query(trace=traces[trace_name], script=script)


def test_overview_reports_a_clean_trace(query, traces):
    out = query(trace=traces["hot"], script=SCRIPTS / "overview.sql")
    sets = result_sets(out)
    metadata = {row["name"]: row for row in as_dicts(sets[0])}
    assert metadata["json_metadata.viztracer_overflow"]["int_value"] == "0"
    assert "json_metadata.viztracer_version" in metadata
    assert (
        "json_metadata.viztracer_file_info" not in out
    )  # the source map is never printed
    assert len(sets) == 4  # metadata, stats (empty), open slices, shape
    assert as_dicts(sets[2]) == [{"open_slices": "0"}]
    shape = as_dicts(sets[3])[0]
    assert int(shape["slices"]) > 5000
    assert shape["processes"] == "1" and shape["threads"] == "1"


def test_overview_flags_a_buffer_overflow(query, traces):
    sets = result_sets(
        query(trace=traces["hot_overflow"], script=SCRIPTS / "overview.sql")
    )
    assert find(sets[0], "name", "json_metadata.viztracer_overflow")["int_value"] == "1"


def test_overview_counts_open_slices(query, traces):
    sets = result_sets(query(trace=traces["open"], script=SCRIPTS / "overview.sql"))
    assert as_dicts(sets[2]) == [{"open_slices": "2"}]


def test_overview_reports_partially_overlapping_calls(query, traces):
    sets = result_sets(query(trace=traces["overlap"], script=SCRIPTS / "overview.sql"))
    stat = find(sets[1], "name", "slice_spill_overlapping_complete_event")
    assert stat["severity"] == "error"


def test_self_time_ranks_the_known_hotspot_first(query, traces):
    table = result_sets(
        query(trace=traces["hot"], script=SCRIPTS / "top_self_time.sql")
    )[0]
    assert as_dicts(table)[0]["name"].startswith("crunch (")


@pytest.mark.parametrize(
    "script, column",
    [("top_self_time.sql", "calls"), ("top_total_time.sql", "outermost_calls")],
)
def test_open_calls_are_skipped_but_completed_ones_count(query, traces, script, column):
    table = result_sets(query(trace=traces["open"], script=SCRIPTS / script))[0]
    # Only the completed recursive outer() counts; the open outer() and inner() don't
    assert find_prefix(table, "name", "outer (")[column] == "1"
    assert not any(row["name"].startswith("inner (") for row in as_dicts(table))


def test_call_counts_match_the_workload(query, traces):
    table = result_sets(query(trace=traces["hot"], script=SCRIPTS / "call_counts.sql"))[
        0
    ]
    assert find_prefix(table, "name", "tiny (")["calls"] == "5000"
    assert find_prefix(table, "name", "crunch (")["calls"] == "25"


def test_total_time_counts_recursion_once(query, traces):
    table = result_sets(
        query(trace=traces["recursion"], script=SCRIPTS / "top_total_time.sql")
    )[0]
    assert find_prefix(table, "name", "fib (")["outermost_calls"] == "1"


def test_threads_list_the_main_thread(query, traces):
    table = result_sets(query(trace=traces["hot"], script=SCRIPTS / "threads.sql"))[0]
    assert int(find(table, "thread_name", "MainThread")["slices"]) > 0


@pytest.mark.parametrize("method", ["fork", "spawn", "forkserver"])
def test_child_process_records_on_its_own_thread(query, traces, method):
    table = result_sets(query(trace=traces[method], script=SCRIPTS / "threads.sql"))[0]
    rows = as_dicts(table)
    parent = find(table, "thread_name", "parent-thread")
    children = [row for row in rows if row["pid"] != parent["pid"]]
    assert len(children) == 1, children  # no stale parent threads in the child
    child = children[0]
    parent_tids = {row["tid"] for row in rows if row["pid"] == parent["pid"]}
    assert child["tid"] not in parent_tids  # its own thread, not the parent's
    assert child["thread_name"] == "MainThread"
    assert int(child["slices"]) > 0


def test_async_tasks_get_their_own_threads(query, traces):
    table = result_sets(query(trace=traces["async"], script=SCRIPTS / "threads.sql"))[0]
    blocker = find(table, "thread_name", "blocker")
    assert float(blocker["top_level_ms"]) >= 50


@pytest.mark.parametrize("sql", cookbook_blocks())
@pytest.mark.parametrize("trace_name", ["hot", "recursion", "async"])
def test_reference_sql_blocks_run(query, traces, sql, trace_name):
    query(trace=traces[trace_name], sql=sql)


def test_source_recipe_writes_the_traced_file_back_exactly(vizquery, traces, tmp_path):
    """The trace-model.md shell recipe restores a source file that has quotes."""
    source = WORKLOADS / "hotspot.py"
    assert '"' in source.read_text(encoding="utf-8")
    text = (REFERENCES / "trace-model.md").read_text(encoding="utf-8")
    recipe = re.search(
        r"### Source of the traced files.*?```sh\n(.*?)```", text, re.S
    ).group(1)
    recipe = recipe.replace("/path/to/app.py", str(source))
    recipe = recipe.replace("trace.json", str(traces["hot"]))
    env = dict(
        os.environ,
        WORK=str(tmp_path),
        PATH=os.path.dirname(vizquery) + os.pathsep + os.environ["PATH"],
    )
    subprocess.run(["sh", "-c", recipe], env=env, check=True, capture_output=True)
    assert (tmp_path / "app.py").read_text(encoding="utf-8") == source.read_text(
        encoding="utf-8"
    )


def test_documented_vizquery_flags_are_real(vizquery):
    """The flags the references document are listed by the real vizquery help."""
    help_text = ""
    for args in (["query", "--help"], ["server", "unix", "--help"]):
        result = subprocess.run(
            [vizquery, *args], capture_output=True, text=True, check=False
        )
        help_text += result.stdout + result.stderr
    listed = set(re.findall(r"--[a-zA-Z][\w-]*", help_text))
    assert VIZQUERY_FLAGS - {"--version"} <= listed, sorted(VIZQUERY_FLAGS - listed)
