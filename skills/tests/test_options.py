"""Check recording options through the CLI and the imported trace."""

import csv
import io
import subprocess
import sys

import pytest
from support import SCRIPTS, WORKLOADS, record


@pytest.mark.parametrize(
    "options,present,absent",
    [
        ([], {"outer", "inner", "helper", "builtins.len"}, set()),
        (
            ["--include_files", str(WORKLOADS / "options_workload.py")],
            {"outer", "inner"},
            {"helper"},
        ),
        (
            ["--exclude_files", str(WORKLOADS / "options_helper.py")],
            {"outer", "inner"},
            {"helper"},
        ),
        (["--max_stack_depth", "2"], set(), {"outer", "inner", "helper"}),
        (["--ignore_c_function"], {"outer", "inner", "helper"}, {"builtins.len"}),
    ],
)
def test_filters_change_recorded_slices(
    viztracer, query, tmp_path, options, present, absent
):
    trace = record(
        viztracer, tmp_path / "trace.json", WORKLOADS / "options_workload.py", *options
    )
    rows = csv.DictReader(
        io.StringIO(query(trace=trace, sql="SELECT name FROM slice;"))
    )
    names = {row["name"].split(" (")[0] for row in rows}
    assert present <= names
    assert not (absent & names)


def test_file_filter_keeps_included_calls_from_other_stacks(viztracer, query, tmp_path):
    # A worker thread's stack starts in threading.py, and --include_files on
    # the script still records the worker's call to a function in the script.
    workload = WORKLOADS / "options_threads.py"
    trace = record(
        viztracer, tmp_path / "trace.json", workload, "--include_files", str(workload)
    )
    sql = (
        "SELECT t.name AS thread, COUNT(*) AS calls FROM slice s "
        "JOIN thread_track tt ON s.track_id = tt.id JOIN thread t USING (utid) "
        "WHERE s.name GLOB 'work (*' GROUP BY t.name;"
    )
    rows = csv.DictReader(io.StringIO(query(trace=trace, sql=sql)))
    assert {row["thread"]: row["calls"] for row in rows} == {
        "MainThread": "1",
        "worker": "1",
    }


def test_list_option_and_separator(viztracer, tmp_path):
    record(
        viztracer,
        tmp_path / "trace.json",
        WORKLOADS / "options_argv.py",
        "--include_files",
        str(WORKLOADS / "options_argv.py"),
        str(WORKLOADS / "options_helper.py"),
        args=("-o", "program.json"),
    )


def test_rcfile_and_function_values(viztracer, query, tmp_path):
    rc = tmp_path / "viz.ini"
    rc.write_text(
        "[default]\nlog_func_args = yes\nlog_func_retval = true\n"
        f"exclude_files = {WORKLOADS / 'options_helper.py'}\n"
    )
    trace = record(
        viztracer,
        tmp_path / "trace.json",
        WORKLOADS / "options_workload.py",
        "--rcfile",
        str(rc),
    )
    rows = list(
        csv.DictReader(
            io.StringIO(
                query(
                    trace=trace,
                    sql="""SELECT name, EXTRACT_ARG(arg_set_id, 'args.func_args.value') AS value,
                      EXTRACT_ARG(arg_set_id, 'args.return_value') AS result
               FROM slice WHERE name GLOB 'inner (*' OR name GLOB 'helper (*';""",
                )
            )
        )
    )
    assert len(rows) == 1
    assert rows[0]["name"].startswith("inner (")
    assert rows[0]["value"] == "0"
    assert rows[0]["result"] == "3"


@pytest.mark.parametrize(
    "options,table,expected",
    [
        (["--log_var", "count"], "slice", "Variable Assign - count = 7"),
        (
            ["--log_number", "count"],
            "counter_track",
            "Variable Assign - count Variable Assign - count",
        ),
        (["--log_attr", "state"], "slice", "Attribute Assign - box.state = 7"),
        (
            ["--log_func_entry", "child"],
            "slice",
            "Function Entry - child = 'child is called'",
        ),
        (
            ["--log_exception"],
            "slice",
            "Exception - ValueError() = ValueError('option-error')",
        ),
        (["--log_audit", "option.*"], "slice", "option.audit"),
        (["--magic_comment"], "slice", "magic-marker"),
        (["--log_gc"], "slice", "garbage collection"),
        (["--log_exit"], "slice", "on_exit"),
    ],
)
def test_extra_events(viztracer, query, tmp_path, options, table, expected):
    trace = record(
        viztracer, tmp_path / "trace.json", WORKLOADS / "options_features.py", *options
    )
    rows = csv.DictReader(
        io.StringIO(query(trace=trace, sql=f"SELECT name FROM {table};"))
    )
    assert any(row["name"].startswith(expected) for row in rows)


def test_gc_time_is_ranked_as_its_own_self_time(viztracer, query, tmp_path):
    trace = record(
        viztracer,
        tmp_path / "trace.json",
        WORKLOADS / "options_features.py",
        "--log_gc",
    )
    out = query(trace=trace, script=SCRIPTS / "top_self_time.sql")
    assert "garbage collection" in {
        row["name"] for row in csv.DictReader(io.StringIO(out))
    }


def test_inline_events_and_trace_and_save(query, tmp_path):
    trace = tmp_path / "inline.json"
    subprocess.run(
        [sys.executable, str(WORKLOADS / "options_api.py"), str(trace)],
        check=True,
        capture_output=True,
        text=True,
    )
    rows = list(
        csv.DictReader(
            io.StringIO(
                query(
                    trace=trace,
                    sql="""SELECT name, EXTRACT_ARG(arg_set_id, 'args.request') AS request
               FROM slice WHERE name GLOB 'annotated (*' OR name GLOB 'inline*';""",
                )
            )
        )
    )
    assert any(row["request"] == "abc" for row in rows)
    names = {row["name"].split(" (")[0] for row in rows}
    assert {"inline-region", "inline-instant", "inline-text"} <= names
    counters = query(trace=trace, sql="SELECT name FROM counter_track;")
    assert "inline-counter value" in counters
    saved = list(tmp_path.glob("result_saved_call_*.json"))
    assert len(saved) == 1
    assert "saved_call" in query(trace=saved[0], sql="SELECT name FROM slice;")


def test_region_trace_records_only_the_region(query, tmp_path):
    trace = tmp_path / "region.json"
    subprocess.run(
        [sys.executable, str(WORKLOADS / "confirm_driver.py"), str(trace)],
        check=True,
        capture_output=True,
        text=True,
    )
    sql = (
        "SELECT t.name AS thread, s.name FROM slice s "
        "JOIN thread_track tt ON s.track_id = tt.id JOIN thread t USING (utid) "
        "WHERE s.category = 'FEE';"
    )
    rows = csv.DictReader(io.StringIO(query(trace=trace, sql=sql)))
    names = {(row["thread"], row["name"].split(" (")[0]) for row in rows}
    assert ("MainThread", "target") in names
    assert not any(name == "before" for _, name in names)
    # A thread that was already running is recorded on 3.12+ only.
    traced_background = ("background", "tick") in names
    assert traced_background == (sys.version_info >= (3, 12))
