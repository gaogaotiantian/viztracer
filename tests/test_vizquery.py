# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

import json
import os
import platform
import re
import sys
import tempfile
import unittest

import viztracer

from .cmdline_tmpl import CmdlineTmpl

skip_no_perfetto_prebuilt = unittest.skipIf(
    sys.platform == "win32" and platform.machine().lower() != "amd64",
    "Perfetto has no prebuilt trace processor for this Windows platform",
)


class TestVizQuery(CmdlineTmpl):
    def test_help(self):
        for args in ([], ["-h"], ["--help"]):
            with self.subTest(args=args):
                self.template(
                    ["vizquery", *args],
                    script=None,
                    expected_output_file=None,
                    expected_stdout="usage: vizquery",
                )
        result = self.template(
            ["vizquery", "unknown"],
            script=None,
            expected_output_file=None,
            success=False,
            expected_stderr=r"unknown command 'unknown'\s+usage: vizquery",
        )
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, b"")

    def test_version(self):
        self.template(
            ["vizquery", "--version"],
            script=None,
            expected_output_file=None,
            expected_stdout=rf"vizquery {re.escape(viztracer.__version__)} "
            r"\(Perfetto trace processor v\d+\.\d+\)",
        )

    @skip_no_perfetto_prebuilt
    def test_perfetto(self):
        result = self.template(
            ["vizquery", "--version"],
            script=None,
            expected_output_file=None,
        )
        version = re.search(rb"processor v(\d+\.\d+)", result.stdout).group(1)
        self.template(
            ["vizquery", "perfetto", "--version"],
            script=None,
            expected_output_file=None,
            expected_stdout=rf"Perfetto v{re.escape(version.decode())}",
        )

    @skip_no_perfetto_prebuilt
    def test_query(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            trace = os.path.join(tmpdir, "result.json")
            script = os.path.join(tmpdir, "fib.py")
            self.template(
                ["viztracer", "-o", trace, script],
                script_name=script,
                expected_output_file=trace,
                cleanup=False,
            )
            with open(trace) as f:
                count = sum(event["ph"] == "X" for event in json.load(f)["traceEvents"])
            self.assertGreater(count, 0)
            result = self.template(
                [
                    "vizquery",
                    "query",
                    trace,
                    "SELECT count(*) FROM slice",
                    "--format",
                    "csv",
                ],
                script=None,
                expected_output_file=None,
            )
            self.assertEqual(
                result.stdout.decode().splitlines(), ['"count(*)"', str(count)]
            )
            self.template(
                ["vizquery", "query", trace, "SELECT * FROM missing_table"],
                script=None,
                expected_output_file=None,
                success=False,
                expected_stderr="no such table: missing_table",
            )
