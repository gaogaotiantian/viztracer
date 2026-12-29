"""Known-answer debugging workflows through the public record/query CLIs."""

import re

import pytest
from support import REFERENCES, SCRIPTS, WORKLOADS, record
from test_scripts import as_dicts, result_sets


@pytest.fixture(scope="module")
def debug_traces(tmp_path_factory, viztracer):
    out = tmp_path_factory.mktemp("debug")
    return {
        "paths": record(
            viztracer,
            out / "paths.json",
            WORKLOADS / "debug_paths.py",
            "--log_func_args",
            "--log_func_retval",
            "--log_exception",
            "--log_print",
        ),
        "fixed": record(
            viztracer,
            out / "fixed.json",
            WORKLOADS / "debug_paths.py",
            "--log_func_args",
            "--log_func_retval",
            "--log_exception",
            "--log_print",
            args=("fixed",),
        ),
        "filtered": record(
            viztracer,
            out / "filtered.json",
            WORKLOADS / "debug_paths.py",
            "--min_duration",
            "1s",
        ),
        "process": record(
            viztracer, out / "process.json", WORKLOADS / "debug_process.py"
        ),
        "async": record(
            viztracer, out / "async.json", WORKLOADS / "debug_async.py", "--log_async"
        ),
        "waits": record(viztracer, out / "waits.json", WORKLOADS / "debug_waits.py"),
        "events": record(
            viztracer,
            out / "events.json",
            WORKLOADS / "debug_events.py",
            "--log_func_args",
            "--log_func_retval",
            "--log_func_with_objprint",
            "--log_print",
            "--log_exit",
            "--log_gc",
            "--magic_comment",
            "--log_var",
            "label",
            "--log_number",
            "number",
            "--log_attr",
            "state",
            "--log_func_exec",
            "leaf",
            "--log_func_entry",
            "leaf",
            "--log_audit",
            "debug.probe",
        ),
        "sparse": record(
            viztracer,
            out / "sparse.json",
            WORKLOADS / "debug_events.py",
            "--log_sparse",
        ),
        "only": record(
            viztracer, out / "only.json", WORKLOADS / "debug_events.py", "--log_only"
        ),
    }


@pytest.fixture(scope="module")
def timeline_blocks():
    text = (REFERENCES / "timeline.md").read_text(encoding="utf-8")
    return re.findall(r"```sql\n(.*?)```", text, re.S)


def test_paths_and_scoped_instants(query, debug_traces, timeline_blocks):
    trace = debug_traces["paths"]
    rows = lambda sql: as_dicts(result_sets(query(trace=trace, sql=sql))[0])
    count = rows(timeline_blocks[0])[0]
    assert count["observed_calls"] == "2"
    assert int(count["first_ts"]) < int(count["last_ts"])
    filtered = as_dicts(
        result_sets(query(trace=debug_traces["filtered"], sql=timeline_blocks[0]))[0]
    )[0]
    assert filtered == {
        "observed_calls": "0",
        "first_ts": "[NULL]",
        "last_ts": "[NULL]",
    }
    fixed = as_dicts(
        result_sets(query(trace=debug_traces["fixed"], sql=timeline_blocks[1]))[0]
    )
    assert [r["value"] for r in fixed] == ["'good'", "'good'"]
    assert all(r["caller"].startswith("good_path (") for r in fixed)
    calls = rows(timeline_blocks[1])
    assert [(r["value"], r["result"]) for r in calls] == [
        ("'good'", "'GOOD'"),
        ("'bad'", "[NULL]"),
    ]
    assert calls[0]["caller"].startswith("good_path (")
    assert calls[1]["caller"].startswith("bad_path (")
    ancestors = rows(timeline_blocks[2])
    assert any(
        r["ancestor"].startswith("bad_path (") and r["call_id"] == calls[1]["id"]
        for r in ancestors
    )
    assert len(rows(timeline_blocks[3])) == 1
    assert any(
        r["enclosing"].startswith("bad_path (") for r in rows(timeline_blocks[4])
    )
    instants = as_dicts(
        result_sets(query(trace=trace, script=SCRIPTS / "timeline_instants.sql"))[0]
    )
    exception = next(
        r for r in instants if r["name"].startswith("Exception - ValueError")
    )
    printed = next(r for r in instants if r["name"].startswith("print - caught"))
    swallowed = next(r for r in instants if r["name"] == "swallowed")
    assert (
        exception["track_type"] == "chrome_process_instant"
        and exception["utid"] == "[NULL]"
    )
    assert (
        printed["track_type"] == "legacy_chrome_global_instants"
        and printed["utid"] == "[NULL]"
    )
    assert swallowed["thread_name"] == "MainThread" and swallowed[
        "enclosing_call"
    ].startswith("bad_path (")
    candidates = rows(timeline_blocks[5])
    assert any(
        r["event"].startswith("Exception - ValueError")
        and r["candidate"].startswith("target (")
        for r in candidates
    )
    assert any(
        r["event"].startswith("print - caught")
        and r["candidate"].startswith("bad_path (")
        for r in candidates
    )
    assert any(r["thread_name"] == "contender" for r in rows(timeline_blocks[6]))
    assert int(rows(timeline_blocks[7])[0]["overlap_ns"]) > 0
    waits = as_dicts(
        result_sets(query(trace=trace, script=SCRIPTS / "timeline_waits.sql"))[0]
    )
    assert any(
        r["thread_name"] == "contender" and r["name"] == "_thread.lock.acquire"
        for r in waits
    )
    assert any(
        r["thread_name"] == "consumer" and r["name"].startswith("Queue.get (")
        for r in waits
    )
    names = {r["name"]: int(r["ts"]) for r in instants}
    assert names["held"] < names["attempting"] < names["acquired"] < names["received"]
    other_waits = as_dicts(
        result_sets(
            query(trace=debug_traces["waits"], script=SCRIPTS / "timeline_waits.sql")
        )[0]
    )
    wait_names = [r["name"] for r in other_waits]
    assert {"select.select", "socket.recv", "time.sleep"} <= set(wait_names)
    assert any(name.startswith("Popen.wait (") for name in wait_names)
    assert any(name.startswith("Thread.join (") for name in wait_names)


def test_process_and_async_timeline(query, debug_traces, timeline_blocks):
    process = as_dicts(
        result_sets(query(trace=debug_traces["process"], sql=timeline_blocks[8]))[0]
    )
    assert [r["name"] for r in process] == [
        "parent sending",
        "child received",
        "child sending",
        "parent received",
    ]
    assert (
        process[0]["upid"]
        == process[3]["upid"]
        != process[1]["upid"]
        == process[2]["upid"]
    )
    sql = """
    SELECT s.name, s.ts, s.dur, th.name AS thread_name
    FROM slice s JOIN thread_track tt ON tt.id=s.track_id JOIN thread th ON th.utid=tt.utid
    WHERE s.name IN ('observer start','observer resumed','block start','block end','time.sleep')
    ORDER BY s.ts
    """
    rows = as_dicts(result_sets(query(trace=debug_traces["async"], sql=sql))[0])
    names = [r["name"] for r in rows]
    assert names == [
        "observer start",
        "block start",
        "time.sleep",
        "block end",
        "observer resumed",
    ]
    sleep = next(r for r in rows if r["name"] == "time.sleep")
    assert sleep["thread_name"] == "blocker" and int(sleep["dur"]) > 1_000_000
    assert all(
        r["thread_name"] == "MainThread" for r in rows if r["name"] != "time.sleep"
    )
    gaps = as_dicts(
        result_sets(
            query(trace=debug_traces["async"], script=SCRIPTS / "timeline_gaps.sql")
        )[0]
    )
    assert any(
        r["thread_name"] == "observer"
        and int(r["gap_start"]) <= int(sleep["ts"])
        and int(r["gap_end"]) >= int(sleep["ts"]) + int(sleep["dur"])
        for r in gaps
    )


def test_extra_events_and_sparse_modes(query, debug_traces):
    trace = debug_traces["events"]
    sql = """
    SELECT s.name, s.category, EXTRACT_ARG(s.arg_set_id, 'args.code') code,
           EXTRACT_ARG(s.arg_set_id, 'args.object') object,
           EXTRACT_ARG(s.arg_set_id, 'args.exec_steps[0]') step
    FROM slice s WHERE s.category='INSTANT' OR s.name GLOB 'leaf (*' OR s.name GLOB 'custom duration*'
    ORDER BY s.ts
    """
    events = as_dicts(result_sets(query(trace=trace, sql=sql))[0])
    assert next(r for r in events if r["name"] == "explicit")["code"] == "7"
    assert (
        next(r for r in events if r["name"] == "explicit text")["object"] == "'ready'"
    )
    assert any(r["name"].startswith("Attribute Assign - box.state") for r in events)
    assert any(r["name"].startswith("Variable Assign - label") for r in events)
    assert sum(r["name"].startswith("Function Entry - leaf") for r in events) == 2
    assert any(r["name"] == "debug.probe" for r in events)
    assert any(r["name"].startswith("print - exit marker") for r in events)
    assert any(
        r["name"].startswith("custom duration (") and r["category"] == "FEE"
        for r in events
    )
    assert [
        r["step"].split(" marker = ")[-1]
        for r in events
        if r["name"].startswith("leaf (")
    ] == ["4", "6"]
    counters = as_dicts(
        result_sets(
            query(
                trace=trace,
                sql="SELECT t.name, MAX(c.value) value FROM counter c JOIN counter_track t ON t.id=c.track_id GROUP BY t.name",
            )
        )[0]
    )
    assert any(
        r["name"] == "explicit number value" and float(r["value"]) == 42
        for r in counters
    )
    assert any(r["name"] == "marker value" and float(r["value"]) == 6 for r in counters)
    gc_spans = as_dicts(
        result_sets(
            query(
                trace=trace,
                sql="SELECT COUNT(*) n FROM slice WHERE category = 'GC' AND name = 'garbage collection'",
            )
        )[0]
    )
    assert int(gc_spans[0]["n"]) > 0
    sql = "SELECT name, COUNT(*) n FROM slice WHERE name GLOB 'leaf (*' GROUP BY name"
    assert not as_dicts(result_sets(query(trace=debug_traces["sparse"], sql=sql))[0])
    assert (
        as_dicts(result_sets(query(trace=debug_traces["only"], sql=sql))[0])[0]["n"]
        == "1"
    )
