# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt


import gzip
import io
import json
import os
import shutil
import sys
import tempfile
import textwrap
from contextlib import chdir
from unittest.mock import patch

import viztracer
from viztracer.report_builder import ReportBuilder

from .base_tmpl import BaseTmpl
from .cmdline_tmpl import CmdlineTmpl
from .package_env import package_matrix


class TestReportBuilder(BaseTmpl):
    def test_file(self):
        json_path = os.path.join(os.path.dirname(__file__), "data", "multithread.json")
        with open(json_path) as f:
            rb = ReportBuilder(json.loads(f.read()), verbose=0)
        with io.StringIO() as s:
            rb.save(s)
            result1 = s.getvalue()
        with io.StringIO() as s:
            rb.save(s)
            result2 = s.getvalue()
        self.assertEqual(result1, result2)
        with io.StringIO() as output:
            ReportBuilder([{"traceEvents": []}], verbose=0).save(
                output, file_info=False
            )
            self.assertEqual(json.loads(output.getvalue())["traceEvents"], [])
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "overflow.json.gz")
            ReportBuilder(
                {"traceEvents": [], "metadata": {"viztracer_overflow": True}}, verbose=1
            ).save(path)
            with gzip.open(path, "rt", encoding="utf-8") as f:
                self.assertTrue(json.load(f)["metadata"]["viztracer_overflow"])

    def test_torch_trace_conversion(self):
        trace = {
            "schemaVersion": 1,
            "deviceProperties": [],
            "trace_id": "sample",
            "baseTimeNanoseconds": 1_000_000,
            "traceEvents": [
                {"ph": "M", "name": "process_name", "ts": 10},
                {"ph": "X", "name": "work", "ts": 100, "dur": 1},
            ],
            "traceName": "sample",
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "torch.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(trace, f)
            source = (path, {"type": "torch", "base_offset": [(2_000_000, 500_000)]})
            with io.StringIO() as output:
                ReportBuilder([source], verbose=0).save(output, file_info=False)
                result = json.loads(output.getvalue())
        self.assertEqual(list(result), ["trace_id", "traceEvents", "metadata"])
        self.assertEqual(result["traceEvents"][0], {"ph": "M", "name": "process_name"})
        self.assertEqual(result["traceEvents"][1]["ts"], 600)

    def test_nonexist_directory(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            nonexist_dir = os.path.join(tmpdir, "nonexist_dir")
            data = {"traceEvents": []}
            rb = ReportBuilder(data, verbose=0)
            rb.save(os.path.join(nonexist_dir, "result.json"))
            self.assertFileExists(os.path.join(nonexist_dir, "result.json"))
            with chdir(tmpdir):
                rb.save()
                self.assertFileExists("result.json")

    def test_minimize_memory(self):
        json_path = os.path.join(os.path.dirname(__file__), "data", "multithread.json")
        with open(json_path) as f:
            rb = ReportBuilder(json.loads(f.read()), verbose=0, minimize_memory=True)
        with io.StringIO() as s:
            rb.save(s)
            result1 = s.getvalue()
        with open(json_path) as f:
            rb = ReportBuilder(json.loads(f.read()), verbose=0, minimize_memory=False)
        with io.StringIO() as s:
            rb.save(s)
            result2 = s.getvalue()
        self.assertEqual(result1, result2)

    def test_get_source_from_filename(self):
        self.assertIsNotNone(
            ReportBuilder.get_source_from_filename("<frozen importlib._bootstrap>")
        )
        self.assertIsNotNone(ReportBuilder.get_source_from_filename(__file__))
        self.assertIsNone(
            ReportBuilder.get_source_from_filename("<frozen nonexistmodule>")
        )
        # A module without __file__
        self.assertIsNone(ReportBuilder.get_source_from_filename("<frozen sys>"))
        self.assertIsNone(ReportBuilder.get_source_from_filename("<frozen incomplete"))

    def test_invalid(self):
        with self.assertRaises(TypeError):
            _ = ReportBuilder(123123)

        with self.assertRaises(TypeError):
            _ = ReportBuilder([123])
            _ = ReportBuilder([123, 223])

        with self.assertRaises(ValueError):
            _ = ReportBuilder(["/nosuchfile"])
            _ = ReportBuilder(["/nosuchfile1", "nosuchfile2"])

        with self.assertRaisesRegex(Exception, "Only json and gz"):
            ReportBuilder({"traceEvents": []}).save("result.invalid")
        with self.assertRaisesRegex(Exception, "Only json and gz"):
            ReportBuilder({"traceEvents": []}).generate_report(io.StringIO(), "invalid")

        with tempfile.TemporaryDirectory() as tmpdir, chdir(tmpdir):
            with self.assertRaises(ValueError):
                rb = ReportBuilder([])
                rb.save()
            with open("input.json", "w", encoding="utf-8") as f:
                f.write("{}")
            with self.assertRaisesRegex(ValueError, "Unknown report type"):
                ReportBuilder([("input.json", {"type": "unknown"})], verbose=0).save(
                    io.StringIO()
                )

    def test_too_many_entry(self):
        json_path = os.path.join(os.path.dirname(__file__), "data", "multithread.json")
        with open(json_path) as f:
            rb = ReportBuilder(json.loads(f.read()), verbose=1)
        rb.entry_number_threshold = 20
        # Coverage only
        with io.StringIO() as s:
            rb.save(s)

    def test_invalid_json(self):
        invalid_json_path = os.path.join(os.path.dirname(__file__), "data", "fib.py")
        with self.assertRaises(Exception):
            ReportBuilder([invalid_json_path], verbose=1)

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_invalid_json_file(self, mock_stdout):
        with tempfile.TemporaryDirectory() as tmpdir:
            invalid_json_path = os.path.join(
                os.path.dirname(__file__), "data", "fib.py"
            )
            valid_json_path = os.path.join(
                os.path.dirname(__file__), "data", "multithread.json"
            )
            invalid_json_file = shutil.copy(
                invalid_json_path, os.path.join(tmpdir, "invalid.json")
            )
            valid_json_file = shutil.copy(
                valid_json_path, os.path.join(tmpdir, "valid.json")
            )
            rb = ReportBuilder([invalid_json_file, valid_json_file], verbose=1)
            with io.StringIO() as s:
                rb.save(s)
            self.assertIn("Invalid json file", mock_stdout.getvalue())

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_all_invalid_json(self, mock_stdout):
        with tempfile.TemporaryDirectory() as tmpdir:
            invalid_json_path = os.path.join(
                os.path.dirname(__file__), "data", "fib.py"
            )
            invalid_json_file = shutil.copy(
                invalid_json_path, os.path.join(tmpdir, "invalid.json")
            )
            rb = ReportBuilder([invalid_json_file], verbose=1)
            with self.assertRaises(Exception) as context:
                with io.StringIO() as s:
                    rb.save(s)
            self.assertEqual(str(context.exception), "No valid json files found")

    def test_combine(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            file_path1 = os.path.join(tmpdir, "result1.json")
            file_path2 = os.path.join(tmpdir, "result2.json")
            with viztracer.VizTracer(output_file=file_path1, verbose=0):
                a = []
                for _ in range(10):
                    a.append(1)

            with viztracer.VizTracer(
                tracer_entries=5, output_file=file_path2, verbose=0
            ):
                a = []
                for _ in range(10):
                    a.append(1)

            rb = ReportBuilder([file_path1, file_path2], verbose=0)
            with io.StringIO() as s:
                rb.save(output_file=s)
                data = json.loads(s.getvalue())
                self.assertTrue(data["metadata"]["viztracer_overflow"])

            # Try to combine with an empty file
            empty_file = os.path.join(tmpdir, "empty.json")
            with open(empty_file, "w") as f:
                f.write(json.dumps({"traceEvents": []}))

            rb = ReportBuilder([empty_file, file_path1], verbose=0)
            with io.StringIO() as s:
                rb.save(output_file=s)
                data = json.loads(s.getvalue())
                self.assertEqual(
                    len([e for e in data["traceEvents"] if e["name"] == "list.append"]),
                    10,
                )

            rb = ReportBuilder([empty_file, file_path1], verbose=0, align=True)
            with io.StringIO() as s:
                rb.save(output_file=s)
                data = json.loads(s.getvalue())
                self.assertEqual(
                    len([e for e in data["traceEvents"] if e["name"] == "list.append"]),
                    10,
                )


class TestReportBuilderCmdline(CmdlineTmpl):
    @package_matrix(
        ["~orjson", "orjson"] if "free-threading" not in sys.version else None
    )
    def test_package_matrix(self):
        """
        The module will be imported only once so flipping the package matrix will only
        work when we start a new script
        """

        with tempfile.TemporaryDirectory() as tmpdir:
            invalid_json_path = os.path.join(
                os.path.dirname(__file__), "data", "fib.py"
            )
            invalid_json_file = shutil.copy(
                invalid_json_path, os.path.join(tmpdir, "invalid.json")
            )
            surrogate_json_file = os.path.join(tmpdir, "surrogate.json")

            script = textwrap.dedent(f"""
                import io
                from viztracer.report_builder import ReportBuilder
                rb = ReportBuilder([{repr(invalid_json_file)}], verbose=1)
                try:
                    with io.StringIO() as s:
                        rb.save(s)
                except Exception as e:
                    assert str(e) == "No valid json files found"
                else:
                    assert False

                # orjson rejects lone surrogates, they need the json fallback
                with open({repr(surrogate_json_file)}, "w") as f:
                    f.write('{{"traceEvents": [{{"ph": "i", "ts": 0, "name": "\\\\udcff"}}]}}')
                rb = ReportBuilder([{repr(surrogate_json_file)}], verbose=0)
                with io.StringIO() as s:
                    rb.save(s, file_info=False)
                    assert "\\\\udcff" in s.getvalue()
            """)

            self.template(
                [sys.executable, "cmdline_test.py"],
                script=script,
                expected_output_file=None,
            )
