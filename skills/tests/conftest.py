"""Fixtures for the VizTracer skill tests.

The tests drive public interfaces only: the `viztracer` CLI records and the
`vizquery` CLI queries. Both must be installed; a missing tool fails the test
run instead of skipping it, so CI cannot pass without running the tests.
"""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from support import WORKLOADS, record, run_vizquery


def _installed_tool(name):
    """A console script from this Python's environment, else from PATH."""
    local = Path(sys.executable).parent / name
    if local.exists():
        return str(local)
    return shutil.which(name)


@pytest.fixture(scope="session")
def viztracer():
    tool = _installed_tool("viztracer")
    if tool is None:
        pytest.fail("the viztracer CLI is not installed: pip install viztracer>=2.0.0")
    return tool


@pytest.fixture(scope="session")
def vizquery():
    tool = _installed_tool("vizquery")
    if tool is None:
        pytest.fail("the vizquery CLI is not installed: pip install 'viztracer>=2.0.0'")
    return tool


@pytest.fixture(scope="session")
def query(vizquery):
    """query(trace=path, sql=...) or query(trace=path, script=path) -> stdout."""

    def run(*, trace, sql=None, script=None):
        return run_vizquery(vizquery, trace=trace, sql=sql, script=script)

    return run


@pytest.fixture(scope="session")
def traces(tmp_path_factory, viztracer):
    """Traces of the known-answer workloads, recorded once per test session."""
    out = tmp_path_factory.mktemp("traces")
    open_frames = out / "open.json"
    # open_frames.py drives the VizTracer API itself, so it runs without the CLI.
    subprocess.run(
        [sys.executable, str(WORKLOADS / "open_frames.py"), str(open_frames)],
        check=True,
        capture_output=True,
        text=True,
    )
    multiprocess = WORKLOADS / "multiprocess.py"
    return {
        "hot": record(viztracer, out / "hot.json", WORKLOADS / "hotspot.py"),
        "hot_overflow": record(
            viztracer,
            out / "overflow.json",
            WORKLOADS / "hotspot.py",
            "--tracer_entries",
            "200",
        ),
        "recursion": record(
            viztracer,
            out / "recursion.json",
            WORKLOADS / "recursion.py",
            "--log_func_args",
            "--log_func_retval",
        ),
        "async": record(
            viztracer,
            out / "async.json",
            WORKLOADS / "async_blocking.py",
            "--log_async",
        ),
        "fork": record(viztracer, out / "fork.json", multiprocess, args=("fork",)),
        "spawn": record(viztracer, out / "spawn.json", multiprocess, args=("spawn",)),
        "forkserver": record(
            viztracer, out / "forkserver.json", multiprocess, args=("forkserver",)
        ),
        "overlap": record(viztracer, out / "overlap.json", WORKLOADS / "overlap.py"),
        "open": open_frames,
    }
