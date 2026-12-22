# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

import configparser
import gzip
import importlib.util
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import textwrap
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from .cmdline_tmpl import CmdlineTmpl
from .package_env import package_matrix


class TestCommandLineBasic(CmdlineTmpl):
    script_c_function = textwrap.dedent("""
        lst = []
        lst.append(1)
    """)

    script_log_var = textwrap.dedent("""
        class Stub:
            def __init__(self):
                self.b = 0

        def f1(a, *a2, a3, **a4):
            return None

        for a_in_for in [1,2]:
            pass

        (a): int = 1
        a = [1, 2]
        abc = 1
        a[1] = 0
        a[1] += 1
        a = Stub()
        a.b = 1
        abc = 2
        abc += 1
        abc: int = 1
        a, abc = (1, 2)
        unrelated, *a = 1, 2, 3
        [abc, d] = 3, 4
        f1(2, 3, a3=4, test=5)
    """)

    script_log_func_exec = textwrap.dedent("""
        def a():
            n = 2
            n += 3

        def aba():
            __viz_tracer__.add_func_args("place", "holder")
            n2 = 3
            n2 += 5

        def b():
            t = 0

        a()
        aba()
        b()
    """)

    script_pid_suffix = textwrap.dedent("""
        import os
        print(os.getpid())
    """)

    def test_no_file(self):
        result = self.template(
            [sys.executable, "-m", "viztracer"], expected_output_file=None
        )
        result_stdout = result.stdout.decode("utf8")
        self.assertIn("help", result_stdout)
        #  Check for a few more arguments to ensure we hit the intended argumentParser
        self.assertIn("--output_file", result_stdout)
        self.assertIn("--log_async", result_stdout)
        self.assertIn("--attach", result_stdout)
        self.assertIn("--plugins", result_stdout)
        self.assertIn("--rcfile", result_stdout)

    def test_help(self):
        """Test that all three options print the same help page"""
        result = self.template(
            [sys.executable, "-m", "viztracer"], expected_output_file=None
        )
        result_h = self.template(
            [sys.executable, "-m", "viztracer", "-h"], expected_output_file=None
        )
        result_help = self.template(
            [sys.executable, "-m", "viztracer", "--help"], expected_output_file=None
        )

        self.assertEqual(
            result_h.stdout.decode("utf-8"), result_help.stdout.decode("utf-8")
        )
        self.assertEqual(result.stdout.decode("utf-8"), result_h.stdout.decode("utf-8"))

    def test_run(self):
        self.template([sys.executable, "-m", "viztracer", "cmdline_test.py"])
        self.template(["viztracer", "cmdline_test.py"])

    def test_cmd_string(self):
        self.template(["viztracer", "-c", "lst=[]; lst.append(1)"], expected_entries=3)

    def test_main_paths(self):
        # sys.path and __file__ of the traced code should match plain python
        with tempfile.TemporaryDirectory() as tmpdir:
            code = (
                "import json, sys; "
                "print(json.dumps([sys.path, globals().get('__file__')]))"
            )
            os.mkdir(os.path.join(tmpdir, "lib"))
            with open(os.path.join(tmpdir, "lib", "probe.py"), "w") as f:
                f.write(code)
            with open(os.path.join(tmpdir, "probe.py"), "w") as f:
                f.write(code)
            cases = [["-c", code], ["-m", "probe"], ["probe.py"]]
            try:
                os.symlink(
                    os.path.join("lib", "probe.py"), os.path.join(tmpdir, "linked.py")
                )
                cases.append(["linked.py"])
            except OSError:
                pass
            output = os.path.join(tmpdir, "result.json")
            for safe_path in ("", "1"):
                env = {
                    **os.environ,
                    "PYTHONPATH": os.path.join(tmpdir, "lib"),
                    "PYTHONSAFEPATH": safe_path,
                }
                for args in cases:
                    with self.subTest(args=args[0], safe_path=safe_path):
                        expected = subprocess.check_output(
                            [sys.executable, *args], cwd=tmpdir, env=env, text=True
                        )
                        actual = subprocess.check_output(
                            ["viztracer", "--quiet", "-o", output, *args],
                            cwd=tmpdir,
                            env=env,
                            text=True,
                        )
                        self.assertEqual(json.loads(actual), json.loads(expected))

    @package_matrix(
        ["~orjson", "orjson"] if "free-threading" not in sys.version else None
    )
    def test_outputfile(self):
        self.template(
            [sys.executable, "-m", "viztracer", "-o", "result.json", "cmdline_test.py"]
        )
        self.template(
            [
                sys.executable,
                "-m",
                "viztracer",
                "-o",
                "result.json.gz",
                "cmdline_test.py",
            ],
            expected_output_file="result.json.gz",
        )
        self.template(
            [
                sys.executable,
                "-m",
                "viztracer",
                "--output_file",
                "result.json",
                "cmdline_test.py",
            ],
            expected_output_file="result.json",
        )
        self.template(
            [
                sys.executable,
                "-m",
                "viztracer",
                "--output_file",
                "result with space.json",
                "cmdline_test.py",
            ],
            expected_output_file="result with space.json",
        )
        self.template(
            [
                sys.executable,
                "-m",
                "viztracer",
                "--output_file",
                "result.json.gz",
                "cmdline_test.py",
            ],
            expected_output_file="result.json.gz",
        )
        self.template(
            ["viztracer", "-o", "result.json", "cmdline_test.py"],
            expected_output_file="result.json",
        )
        self.template(
            ["viztracer", "-o", "result.json.gz", "cmdline_test.py"],
            expected_output_file="result.json.gz",
        )

        self.template(
            ["viztracer", "cmdline_test.py", "-o", "result.txt"],
            success=False,
            expected_output_file=None,
            expected_stdout="Only json and gz are supported",
        )

    @package_matrix(
        ["~orjson", "orjson"] if "free-threading" not in sys.version else None
    )
    def test_outputfile_non_utf8_locale(self):
        env = {"PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0", "LC_ALL": "C"}
        try:
            with mock.patch.dict(os.environ, env):
                self.template(
                    ["viztracer", "-o", "result.json.gz", "cmdline_test.py"],
                    script="def 函数(): pass\n函数()\n",
                    expected_output_file="result.json.gz",
                    cleanup=False,
                )
            with gzip.open("result.json.gz", "rt", encoding="utf-8") as f:
                self.assertFunctionInEvents(json.load(f), "函数 (")
        finally:
            self.cleanup(output_file="result.json.gz")

    def test_unique_outputfile(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            self.template(
                ["viztracer", "--output_dir", tmpdir, "-u", "cmdline_test.py"],
                expected_output_file=None,
            )
            self.assertEqual(len(os.listdir(tmpdir)), 1)
            self.assertRegex(
                os.listdir(tmpdir)[0], r"cmdline_test_\d{8}_\d{6}_\d+\.json"
            )

        with tempfile.TemporaryDirectory() as tmpdir:
            abspath = os.path.abspath("cmdline_test.py")
            self.template(
                ["viztracer", "--output_dir", tmpdir, "-u", abspath],
                expected_output_file=None,
            )
            self.assertEqual(len(os.listdir(tmpdir)), 1)
            self.assertRegex(
                os.listdir(tmpdir)[0], r"cmdline_test_\d{8}_\d{6}_\d+\.json"
            )

        with tempfile.TemporaryDirectory() as tmpdir:
            self.template(
                ["viztracer", "--output_dir", tmpdir, "-u", "-m", "numbers"],
                expected_output_file=None,
            )
            self.assertEqual(len(os.listdir(tmpdir)), 1)
            self.assertRegex(os.listdir(tmpdir)[0], r"numbers_\d{8}_\d{6}_\d+\.json")

    def test_verbose(self):
        result = self.template([sys.executable, "-m", "viztracer", "cmdline_test.py"])
        self.assertTrue("Use the following command" in result.stdout.decode("utf8"))
        result = self.template(
            [sys.executable, "-m", "viztracer", "--quiet", "cmdline_test.py"]
        )
        self.assertFalse("Use the following command" in result.stdout.decode("utf8"))

    def test_max_stack_depth(self):
        self.template(
            [
                sys.executable,
                "-m",
                "viztracer",
                "--max_stack_depth",
                "5",
                "cmdline_test.py",
            ]
        )
        self.template(["viztracer", "--max_stack_depth", "5", "cmdline_test.py"])

    def test_include_files(self):
        result = self.template(
            [
                sys.executable,
                "-m",
                "viztracer",
                "--include_files",
                "./abcd",
                "cmdline_test.py",
            ],
            expected_output_file=None,
        )
        self.assertIn("help", result.stdout.decode("utf8"))
        self.template(
            [
                sys.executable,
                "-m",
                "viztracer",
                "-o",
                "result.json",
                "--include_files",
                "./",
                "--run",
                "cmdline_test.py",
            ],
            expected_output_file="result.json",
            expected_entries=17,
        )
        self.template(
            [
                sys.executable,
                "-m",
                "viztracer",
                "-o",
                "result.json",
                "--include_files",
                "./",
                "--",
                "cmdline_test.py",
            ],
            expected_output_file="result.json",
            expected_entries=17,
        )
        self.template(
            [
                sys.executable,
                "-m",
                "viztracer",
                "--include_files",
                "./",
                "--max_stack_depth",
                "5",
                "cmdline_test.py",
            ]
        )
        self.template(
            [
                sys.executable,
                "-m",
                "viztracer",
                "--include_files",
                "./abcd",
                "--run",
                "cmdline_test.py",
            ]
        )

    def test_exclude_files(self):
        result = self.template(
            [
                sys.executable,
                "-m",
                "viztracer",
                "--exclude_files",
                "./abcd",
                "cmdline_test.py",
            ],
            expected_output_file=None,
        )
        self.assertIn("help", result.stdout.decode("utf8"))
        self.template(
            [
                sys.executable,
                "-m",
                "viztracer",
                "--exclude_files",
                "./",
                "-o",
                "result.json",
                "cmdline_test.py",
            ],
            expected_output_file="result.json",
            expected_entries=1,
        )
        self.template(
            [
                sys.executable,
                "-m",
                "viztracer",
                "--exclude_files",
                "./abcd",
                "--run",
                "cmdline_test.py",
            ]
        )
        self.template(
            [
                sys.executable,
                "-m",
                "viztracer",
                "--exclude_files",
                "./abcd",
                "--",
                "cmdline_test.py",
            ]
        )

    def test_ignore_c_function(self):
        self.template(
            [
                sys.executable,
                "-m",
                "viztracer",
                "--ignore_c_function",
                "cmdline_test.py",
            ],
            script=self.script_c_function,
        )

    def test_log_func_retval(self):
        self.template(
            [sys.executable, "-m", "viztracer", "--log_func_retval", "cmdline_test.py"],
            script=self.script_c_function,
        )

    def test_log_func_args(self):
        self.template(
            [sys.executable, "-m", "viztracer", "--log_func_args", "cmdline_test.py"]
        )

    def test_log_func_with_objprint(self):
        self.template(
            [
                sys.executable,
                "-m",
                "viztracer",
                "--log_func_args",
                "--log_func_with_objprint",
                "cmdline_test.py",
            ]
        )

    def test_minimize_memory(self):
        self.template(
            [sys.executable, "-m", "viztracer", "--minimize_memory", "cmdline_test.py"]
        )

    def test_frozen_source(self):
        script = "import calendar"

        def check_func(data):
            self.assertIn(
                "<frozen importlib._bootstrap>",
                data["metadata"]["viztracer_file_info"]["files"],
            )
            self.assertGreater(
                len(
                    data["metadata"]["viztracer_file_info"]["files"][
                        "<frozen importlib._bootstrap>"
                    ]
                ),
                0,
            )

        self.template(
            [sys.executable, "-m", "viztracer", "cmdline_test.py"],
            script=script,
            check_func=check_func,
        )

    @package_matrix(
        ["~orjson", "orjson"] if "free-threading" not in sys.version else None
    )
    def test_combine(self):
        example_json_dir = os.path.join(
            os.path.dirname(__file__), "../", "example/json"
        )
        self.template(
            [
                sys.executable,
                "-m",
                "viztracer",
                "--combine",
                os.path.join(example_json_dir, "multithread.json"),
                os.path.join(example_json_dir, "different_sorts.json"),
            ],
            expected_output_file="result.json",
        )
        self.template(
            [
                sys.executable,
                "-m",
                "viztracer",
                "-o",
                "my_result.json",
                "--combine",
                os.path.join(example_json_dir, "multithread.json"),
                os.path.join(example_json_dir, "different_sorts.json"),
            ],
            expected_output_file="my_result.json",
        )
        self.template(
            [
                sys.executable,
                "-m",
                "viztracer",
                "--align_combine",
                os.path.join(example_json_dir, "multithread.json"),
                os.path.join(example_json_dir, "different_sorts.json"),
            ],
            expected_output_file="result.json",
        )

    def test_combine_streaming_and_legacy_reports(self):
        from viztracer import __version__
        from viztracer.report_combine import combine_reports
        from viztracer.report_writer import ReportWriter

        with tempfile.TemporaryDirectory() as tmp:
            first = Path(tmp) / "first.json"
            old = Path(tmp) / "old.json"
            invalid = Path(tmp) / "invalid.json"
            output = Path(tmp) / "combined.json.gz"
            name = "missing (/not/on/disk.py:3)"
            info = {"files": {"/not/on/disk.py": ["source\n", 1]}, "functions": {}}
            info["functions"].update(
                {name: ["/not/on/disk.py", 3], "other": ["/unknown.py", 4]}
            )
            event = {"ph": "X", "name": name, "ts": 10}
            metadata = {"viztracer_sync_marker": 4, "viztracer_version": "old"}
            metadata["pad"] = "x" * 1100000
            with ReportWriter(str(first)) as writer:
                writer.add_events([event], metadata)
                writer.extra = {"tail": {"a": [], "metadata": {"x": 1}}}
            # A false footer in an extra key must not be mistaken for the real one.
            first.write_bytes(
                first.read_bytes()
                .replace(
                    b'"viztracer_file_info": {"files": {}, "functions": {}}',
                    b'"viztracer_file_info": ' + json.dumps(info).encode(),
                )
                .replace(
                    b'"tail": {"a": [], "metadata": {"x": 1}}',
                    b'"tail":{"a":[],"metadata":{"x":1}}',
                )
            )
            info["functions"].pop("other")
            old_event = {"ph": "X", "name": "legacy\udcff", "ts": 20}
            old_metadata = {"viztracer_overflow": True, "viztracer_base_time_ns": 42}
            old.write_text(
                json.dumps({"traceEvents": [old_event], "metadata": old_metadata})
            )
            invalid.write_text("invalid")
            command = [sys.executable, "-m", "viztracer", "-o"]
            for option in ("--combine", "--align_combine"):
                result = subprocess.run(
                    command + [str(output), option, str(invalid), str(first), str(old)],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("Invalid json file", result.stdout)
                self.assertIn("invalid.json", result.stdout)
                self.assertIn("Circular buffer is full", result.stdout)
                with gzip.open(output, "rt", encoding="utf-8") as f:
                    data = json.load(f)
                self.assertEqual(data["traceEvents"][1]["name"], "legacy\udcff")
                self.assertEqual(data["metadata"]["viztracer_file_info"], info)
                self.assertEqual(data["metadata"]["viztracer_version"], __version__)
                self.assertTrue(data["metadata"]["viztracer_overflow"])
                self.assertEqual(data["metadata"]["viztracer_base_time_ns"], 42)
                self.assertEqual(data["tail"], {"a": [], "metadata": {"x": 1}})
                self.assertEqual(
                    [e["ts"] for e in data["traceEvents"]],
                    [6, 0] if option == "--align_combine" else [10, 20],
                )
            before = first.read_bytes()
            with self.assertRaisesRegex(ValueError, "must not be an input"):
                combine_reports([str(first), str(old)], str(first))
            self.assertEqual(first.read_bytes(), before)
            first.write_bytes(
                first.read_bytes().replace(
                    b'"tail":{"a":[],"metadata":{"x":1}}',
                    b'"tail":{"a":[],"metadata":{},"b":[],"metadata":{},'
                    b'"c":[],"metadata":{},"d":[],"metadata":{}}',
                )
            )
            empty = Path(tmp) / "empty.json"
            empty.write_text('{"traceEvents":[]}')
            combine_reports([str(first), str(empty)], str(output))

            with self.assertRaisesRegex(ValueError, "Can't get report of nothing"):
                combine_reports([], str(output))
            bad_extension = Path(tmp) / "bad.txt"
            bad_extension.write_text("{}")
            with self.assertRaisesRegex(Exception, "Only json and gz"):
                combine_reports([str(old)], str(bad_extension))
            for bad in (Path(tmp) / "missing.json", bad_extension, invalid):
                with self.assertRaises(ValueError):
                    combine_reports([str(bad)], str(output))
            with self.assertRaises(EOFError), ReportWriter(str(output)) as writer:
                with invalid.open("rb") as source:
                    writer.add_trace(source, 100, {})
            frozen = ["<frozen invalid", "<frozen does_not_exist>", "<frozen sys>"]
            with ReportWriter(str(output)) as writer:
                writer.add_events(
                    [{"ph": "X", "name": f"f ({path}:1)"} for path in frozen], {}
                )

    def test_set_sync_marker(self):
        test_script = textwrap.dedent("""
            from viztracer import get_tracer

            get_tracer().set_sync_marker()
            get_tracer().set_sync_marker()

        """)

        def expect_sync_marker(data):
            self.assertGreater(data["metadata"].get("viztracer_sync_marker"), 0)

        self.template(
            [
                sys.executable,
                "-m",
                "viztracer",
                "--ignore_frozen",
                "-o",
                "result.json",
                "cmdline_test.py",
            ],
            expected_output_file="result.json",
            expected_stderr="Synchronization marker already set",
            script=test_script,
            check_func=expect_sync_marker,
        )

    def test_align_combine_sync_marker(self):
        test_script = textwrap.dedent("""
            import random
            import time
            from viztracer import get_tracer

            def test_func():
                return 2 * 4

            # should sleep from 50ms to 100ms
            time.sleep(random.uniform(0.05, 0.1))

            get_tracer().set_sync_marker()
            test_func()
        """)

        def expect_aligned_to_sync_marker(data):
            funcs = [
                event
                for event in data["traceEvents"]
                if "ts" in event and event["name"].startswith("test_func")
            ]
            self.assertEqual(len(funcs), 2)

            # we expect that aligned events shifted not more than 1ms
            aligned_diff = abs(funcs[1]["ts"] - funcs[0]["ts"])
            self.assertLessEqual(aligned_diff, 1000.0, str(data))

        for extra_args in [[], ["--dump_raw"]]:
            with tempfile.TemporaryDirectory() as tmpdir:
                res1_filename = os.path.join(tmpdir, "res1.json")
                res2_filename = os.path.join(tmpdir, "res2.json")

                common_cmd_line = [
                    sys.executable,
                    "-m",
                    "viztracer",
                    "--ignore_frozen",
                ] + extra_args
                self.template(
                    common_cmd_line + ["-o", res1_filename, "cmdline_test.py"],
                    expected_output_file=res1_filename,
                    script=test_script,
                    cleanup=False,
                )
                self.template(
                    common_cmd_line + ["-o", res2_filename, "cmdline_test.py"],
                    expected_output_file=res2_filename,
                    script=test_script,
                    cleanup=False,
                )

                self.template(
                    [
                        sys.executable,
                        "-m",
                        "viztracer",
                        "--align_combine",
                        res1_filename,
                        res2_filename,
                    ],
                    expected_output_file="result.json",
                    check_func=expect_aligned_to_sync_marker,
                )

    def test_tracer_entries(self):
        self.template(
            [
                sys.executable,
                "-m",
                "viztracer",
                "--tracer_entries",
                "1000",
                "cmdline_test.py",
            ]
        )
        self.template(
            [
                sys.executable,
                "-m",
                "viztracer",
                "--tracer_entries",
                "50",
                "cmdline_test.py",
            ]
        )

    def test_trace_self(self):
        def check_func(data):
            self.assertGreater(len(data["traceEvents"]), 1000)

        example_json_dir = os.path.join(
            os.path.dirname(__file__), "../", "example/json"
        )
        if sys.platform == "win32":
            self.template(
                [
                    "viztracer",
                    "--trace_self",
                    "vizviewer",
                    "--server_only",
                    os.path.join(example_json_dir, "multithread.json"),
                ],
                success=False,
            )
        else:
            self.template(
                [
                    "viztracer",
                    "--trace_self",
                    "vizviewer",
                    "--server_only",
                    os.path.join(example_json_dir, "multithread.json"),
                ],
                send_sig=(signal.SIGTERM, "Ctrl+C"),
                expected_output_file="result.json",
                success=False,
                check_func=check_func,
            )

    def test_min_duration(self):
        self.template(
            [
                sys.executable,
                "-m",
                "viztracer",
                "--min_duration",
                "1s",
                "cmdline_test.py",
            ],
            expected_entries=0,
        )
        self.template(
            [
                sys.executable,
                "-m",
                "viztracer",
                "--min_duration",
                "0.0.3s",
                "cmdline_test.py",
            ],
            success=False,
        )
        for args in (["-1us", "cmdline_test.py"], []):
            result = self.template(
                [sys.executable, "-m", "viztracer", "--min_duration", *args],
                success=False,
            )
            output = (result.stdout + result.stderr).decode()
            self.assertNotIn("Traceback", output)
            self.assertRegex(output, "argument --min_duration:|Can't convert -1us")

    def test_pid_suffix(self):
        result = self.template(
            [
                sys.executable,
                "-m",
                "viztracer",
                "--pid_suffix",
                "--output_dir",
                "./suffix_tmp",
                "cmdline_test.py",
            ],
            expected_output_file="./suffix_tmp",
            script=self.script_pid_suffix,
            cleanup=False,
        )
        pid = result.stdout.decode("utf-8").split()[0]
        self.assertFileExists(os.path.join("./suffix_tmp", f"result_{pid}.json"))
        self.cleanup(output_file="./suffix_tmp")

    def test_pid_suffix_and_output(self):
        result = self.template(
            [
                sys.executable,
                "-m",
                "viztracer",
                "--pid_suffix",
                "--output_dir",
                "./suffix_tmp",
                "-o",
                "test.json",
                "cmdline_test.py",
            ],
            expected_output_file="./suffix_tmp",
            script=self.script_pid_suffix,
            cleanup=False,
        )
        pid = result.stdout.decode("utf-8").split()[0]
        self.assertFileExists(os.path.join("./suffix_tmp", f"test_{pid}.json"))
        self.cleanup(output_file="./suffix_tmp")

    def test_module(self):
        self.template(["viztracer", "-m", "numbers"])

    def test_import_star(self):
        script = "from viztracer import *"
        self.template(
            [sys.executable, "cmdline_test.py"],
            script=script,
            expected_output_file=None,
        )

    def test_log_gc(self):
        script = textwrap.dedent("""
            import gc
            lst = []
            gc.collect()
        """)

        self.template(["viztracer", "--log_gc", "cmdline_test.py"], script=script)

    def test_log_var(self):
        self.template(
            ["viztracer", "--log_var", "lst", "-o", "result.json", "cmdline_test.py"],
            script=self.script_c_function,
            expected_output_file="result.json",
            expected_entries=4,
        )
        self.template(
            ["viztracer", "--log_var", "a.*", "-o", "result.json", "cmdline_test.py"],
            script=self.script_log_var,
            expected_output_file="result.json",
            expected_entries=26,
        )
        self.template(
            [
                "viztracer",
                "--log_number",
                "ab[cd]",
                "-o",
                "result.json",
                "cmdline_test.py",
            ],
            script=self.script_log_var,
            expected_output_file="result.json",
            expected_entries=12,
        )

        code_ast = textwrap.dedent("""
            import ast
            tree = ast.parse("a = 1")
        """)
        self.template(
            ["viztracer", "--log_var", "tree", "-o", "result.json", "cmdline_test.py"],
            script=code_ast,
            expected_output_file="result.json",
        )

    def test_log_attr(self):
        script = textwrap.dedent("""
            class Stub:
                def __init__(self):
                    self.a = 0
                    self.b = 0
                    self.c = 0
                    self.alst = [1,2,3]

            s = Stub()
            s.a = [1, 2]
            s.alst[1] = 0
            lst = [s, 2]
            lst[0].a = 1
            s.b += 1
            a, abc = (1, 2)
            unrelated, *s.a = 1, 2, 3
            [abc, d] = 3, 4
        """)

        self.template(
            ["viztracer", "--log_attr", "a.*", "-o", "result.json", "cmdline_test.py"],
            script=script,
            expected_output_file="result.json",
            expected_entries=9,
        )

    def test_log_func_exec(self):
        def check_func(data):
            for entry in data["traceEvents"]:
                if entry["name"].startswith("a"):
                    self.assertIn("exec_steps", entry["args"])
                    self.assertEqual(len(entry["args"]["exec_steps"]), 2)

        self.template(
            [
                "viztracer",
                "--log_func_exec",
                "a.*",
                "-o",
                "result.json",
                "cmdline_test.py",
            ],
            script=self.script_log_func_exec,
            expected_output_file="result.json",
            check_func=check_func,
        )

    def test_log_func_entry(self):
        self.template(
            [
                "viztracer",
                "--log_func_entry",
                "a.*",
                "-o",
                "result.json",
                "cmdline_test.py",
            ],
            script=self.script_log_func_exec,
            expected_output_file="result.json",
            expected_entries=7,
        )

    def test_log_audit(self):
        script = textwrap.dedent("""
            # something viztracer does not use
            import netrc
            a = 0
            b = id(a)
        """)

        def check_func(include_names, exclude_names=[]):
            def inner(data):
                name_set = set()
                for event in data["traceEvents"]:
                    if event["ph"] == "i":
                        name_set.add(event["name"])
                self.assertGreaterEqual(name_set, set(include_names))
                for name in exclude_names:
                    self.assertNotIn(name, name_set)

            return inner

        self.template(
            ["viztracer", "--log_audit", "-o", "result.json", "cmdline_test.py"],
            script=script,
            expected_output_file="result.json",
            check_func=check_func(["builtins.id", "import"]),
        )

        self.template(
            ["viztracer", "--log_audit", "i.*", "-o", "result.json", "cmdline_test.py"],
            script=script,
            expected_output_file="result.json",
            check_func=check_func(["import"], ["buildins.id"]),
        )

        self.template(
            [
                "viztracer",
                "--ignore_multiprocess",
                "--log_audit",
                "builtins.id",
                "-o",
                "result.json",
                "cmdline_test.py",
            ],
            script=script,
            expected_output_file="result.json",
            check_func=check_func(["builtins.id"], ["import"]),
        )

    def test_log_exception(self):
        script = textwrap.dedent("""
            try:
                raise Exception("lol")
            except Exception:
                pass
        """)

        self.template(
            ["viztracer", "--log_exception", "-o", "result.json", "cmdline_test.py"],
            script=script,
            expected_output_file="result.json",
            expected_entries=3,
        )
        # Coverage for visit_Raise without change
        self.template(
            ["viztracer", "--log_var", "a", "-o", "result.json", "cmdline_test.py"],
            script=script,
            expected_output_file="result.json",
            expected_entries=2,
        )

    @unittest.skipIf(
        hasattr(sys, "_is_gil_enabled") and not sys._is_gil_enabled(),
        "trio does not support free-threaded Python",
    )
    @package_matrix(["~trio", "trio"])
    def test_log_async(self):
        script = textwrap.dedent("""
            import asyncio

            async def compute(x, y):
                await asyncio.sleep(0.03)
                return x + y

            async def print_sum(x, y):
                t1 =  asyncio.create_task(compute(x, y))
                t2 = asyncio.create_task( compute(x+1, y) )

                await t1
                await t2

            loop = asyncio.new_event_loop()
            loop.run_until_complete(print_sum(1, 2))
            loop.close()
        """)

        def check_func(data):
            tids = set()
            for entry in data["traceEvents"]:
                tids.add(entry["tid"])
            self.assertGreaterEqual(len(tids), 4)

        self.template(
            ["viztracer", "--log_async", "-o", "result.json", "cmdline_test.py"],
            script=script,
            expected_output_file="result.json",
            check_func=check_func,
        )

    @unittest.skipIf(
        hasattr(sys, "_is_gil_enabled") and not sys._is_gil_enabled(),
        "trio does not support free-threaded Python",
    )
    @package_matrix(["~trio", "trio"])
    @unittest.skipIf(
        importlib.util.find_spec("trio") is None, reason="Trio-specific test"
    )
    def test_log_trio(self):
        trio_script = textwrap.dedent("""
            import trio

            async def compute(x, y):
                await trio.sleep(0.03)
                return x + y

            async def print_sum(x, y):
                async with trio.open_nursery() as nursery:
                    nursery.start_soon(compute, x, y)
                    nursery.start_soon(compute, x+1, y)

            trio.run(print_sum, 1, 2)
        """)

        asyncio_script = textwrap.dedent("""
            import asyncio
            import trio

            async def compute(x, y):
                await asyncio.sleep(0.03)
                return x + y

            async def print_sum(x, y):
                t1 =  asyncio.create_task(compute(x, y))
                t2 = asyncio.create_task( compute(x+1, y) )

                await t1
                await t2

            loop = asyncio.new_event_loop()
            loop.run_until_complete(print_sum(1, 2))
            loop.close()
        """)

        def check_func(data):
            tids = set()
            for entry in data["traceEvents"]:
                tids.add(entry["tid"])
            self.assertGreaterEqual(len(tids), 4)

        def check_trio_func(data):
            check_func(data)
            thread_names = {
                e["args"]["name"]
                for e in data["traceEvents"]
                if e["name"] == "thread_name"
            }
            self.assertIn("__main__.compute", thread_names)

        self.template(
            ["viztracer", "--log_async", "-o", "result.json", "cmdline_test.py"],
            script=trio_script,
            check_func=check_trio_func,
        )
        self.template(
            ["viztracer", "--log_async", "-o", "result.json", "cmdline_test.py"],
            script=asyncio_script,
            check_func=check_func,
        )

    def test_ignore_function(self):
        script = textwrap.dedent("""
            from viztracer import ignore_function

            @ignore_function
            def f():
                return 1

            def g():
                return f()

            g()
        """)

        def check_func(data):
            for entry in data["traceEvents"]:
                self.assertNotEqual(entry["name"], "f")

        self.template(
            ["viztracer", "-o", "result.json", "cmdline_test.py"],
            script=script,
            expected_output_file="result.json",
            check_func=check_func,
        )

    def test_compress(self):
        multithread_file = os.path.join(
            os.path.dirname(__file__), "../", "example/json", "multithread.json"
        )

        with open(multithread_file) as f:
            original_data = json.load(f)

        with tempfile.TemporaryDirectory() as tmpdir:
            self.template(
                [
                    "viztracer",
                    "--compress",
                    multithread_file,
                    "-o",
                    f"{tmpdir}/result.xz",
                ],
                expected_output_file=f"{tmpdir}/result.xz",
                cleanup=False,
            )

            self.template(
                [
                    "viztracer",
                    "--decompress",
                    f"{tmpdir}/result.xz",
                    "-o",
                    f"{tmpdir}/result.json",
                ],
                expected_output_file=f"{tmpdir}/result.json",
                check_func=lambda data: data == original_data,
                cleanup=False,
            )

            self.template(
                [
                    "viztracer",
                    "--decompress",
                    f"{tmpdir}/result.xz",
                ],
                expected_output_file="result.json",
                check_func=lambda data: data == original_data,
            )

            self.template(
                ["viztracer", "--compress", multithread_file],
                expected_output_file="result.xz",
            )

            self.template(
                ["viztracer", "--compress", "non_exist_file.json"],
                success=False,
            )

            self.template(
                ["viztracer", "--compress", f"{tmpdir}/result.xz"],
                success=False,
            )

            self.template(
                ["viztracer", "--decompress", "non_exist_file.json"],
                success=False,
            )

            # A failed decompress should leave the existing output file intact
            self.template(
                [
                    "viztracer",
                    "--decompress",
                    multithread_file,
                    "-o",
                    f"{tmpdir}/result.json",
                ],
                expected_output_file=f"{tmpdir}/result.json",
                success=False,
                expected_stdout="Unable to decompress",
                check_func=lambda data: self.assertEqual(data, original_data),
            )

    def test_show_version(self):
        result = self.template(
            ["viztracer", "--version"], script=None, expected_output_file=None
        )
        m = re.match(r".*\..*\..*", result.stdout.decode("utf-8").strip())
        self.assertNotEqual(m, None)

    def test_no_tmpdir_leak(self):
        # The default run also starts the report server process, which
        # must not leave anything behind in TMPDIR either
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            mock.patch.dict(os.environ, {"TMPDIR": tmpdir}),
        ):
            self.template(["viztracer", "cmdline_test.py"])
            self.assertEqual(os.listdir(tmpdir), [])

    def test_invalid_file(self):
        self.template(
            ["viztracer", "no_such_file.py"], success=False, expected_output_file=[]
        )
        self.template(
            ["viztracer", "result_wrong.json"],
            script_name="result_wrong.json",
            success=False,
            expected_output_file=[],
            expected_stdout="vizviewer result_wrong.json",
        )

    def test_rcfile(self):
        @contextmanager
        def option_to_file(options, filename=".viztracerrc", section="default"):
            parser = configparser.ConfigParser()
            parser[section] = {}
            for key, val in options.items():
                parser[section][key] = val
            with open(filename, "w") as f:
                parser.write(f)
            try:
                yield
            finally:
                os.remove(filename)

        with option_to_file({"max_stack_depth": "0"}):
            self.template(["viztracer", "cmdline_test.py"], expected_entries=0)

        with option_to_file({"max_stack_depth": "0"}):
            self.template(
                ["viztracer", "--rcfile", "anotherrc", "cmdline_test.py"],
                success=False,
            )

        with option_to_file({"max_stack_depth": "0"}, filename="anotherrc"):
            self.template(
                ["viztracer", "--rcfile", "anotherrc", "cmdline_test.py"],
                expected_entries=0,
            )

        with option_to_file({"max_stack_depth": "0"}, section="invalid"):
            self.template(["viztracer", "cmdline_test.py"], success=False)

        with option_to_file({"quiet": "True"}):
            result = self.template(["viztracer", "cmdline_test.py"])
            self.assertEqual(result.stdout.decode(), "")

        with option_to_file({"quiet": "False"}):
            self.template(["viztracer", "cmdline_test.py"], expected_stdout="vizviewer")

        with option_to_file({"quiet": "maybe"}):
            self.template(
                ["viztracer", "cmdline_test.py"],
                success=False,
                expected_stderr="quiet in .viztracerrc should be a boolean",
            )

        with option_to_file({"log_var": "a.* d"}):
            self.template(
                ["viztracer", "cmdline_test.py"],
                script=self.script_log_var,
                expected_output_file="result.json",
                expected_entries=27,
            )


class TestPossibleFailures(CmdlineTmpl):
    def test_main(self):
        script = textwrap.dedent("""
            if __name__ == '__main__':
                lst = []
                lst.append(1)
        """)

        self.template(
            [sys.executable, "-m", "viztracer", "-o", "main.json", "cmdline_test.py"],
            expected_output_file="main.json",
            script=script,
            expected_entries=3,
        )

    def test_argv(self):
        script = textwrap.dedent("""
            import sys
            assert(sys.argv)
        """)

        self.template(
            [sys.executable, "-m", "viztracer", "cmdline_test.py"], script=script
        )

    def test_exit(self):
        script = textwrap.dedent("""
            lst = []
            lst.append(1)
            exit(0)
        """)

        self.template(
            [sys.executable, "-m", "viztracer", "cmdline_test.py"], script=script
        )

    def test_closed_stdout(self):
        self.template(
            [sys.executable, "-m", "viztracer", "cmdline_test.py"],
            script="import sys\nsys.stdout.close()\n",
            expected_entries=3,
        )
