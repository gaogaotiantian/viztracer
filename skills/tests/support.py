"""Paths and helpers shared by the skill tests (imported by conftest and tests)."""

import subprocess
from pathlib import Path

TESTS = Path(__file__).resolve().parent
SKILLS = TESTS.parent
REPO = SKILLS.parent
SKILL_DIR = SKILLS / "viztracer"
WORKLOADS = TESTS / "workloads"
SCRIPTS = SKILL_DIR / "scripts"
REFERENCES = SKILL_DIR / "references"


def run_vizquery(vizquery, *, trace, sql=None, script=None):
    """Run a query in the script-safe output mode and return its stdout.

    SQL goes through stdin (`-f -`), the way the references tell agents to run
    it. Fails with the statement's stderr when the query errors.
    """
    cmd = [vizquery, "query", "--format", "csv", "--no-agent"]
    if script is not None:
        cmd += ["-f", str(script)]
    else:
        cmd += ["-f", "-"]
    cmd.append(str(trace))
    result = subprocess.run(
        cmd,
        input=None if script is not None else sql,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"query failed:\n{result.stdout}\n{result.stderr}"
    return result.stdout


# Trace processor flags the skill documents for vizquery. test_scripts checks
# that the real `vizquery` help lists them.
VIZQUERY_FLAGS = {
    "--format",
    "--no-agent",
    "--agent",
    "--max-rows",
    "--max-bytes",
    "--max-cell-width",
    "--remote",
    "--name",
    "--daemonize",
    "--idle-timeout",
    "--add-sql-package",
    "--full-sort",
    "--version",
    "--help",
}


def record(viztracer, output, script, *options, args=()):
    """Record `script` with the viztracer CLI into the JSON file `output`."""
    cmd = [viztracer, "--quiet", "-o", str(output), *options, "--", str(script), *args]
    subprocess.run(cmd, check=True, capture_output=True, text=True)
    assert Path(output).exists(), f"viztracer wrote no trace for {script}"
    return Path(output)
