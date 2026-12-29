# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

import builtins
import gc
import io
import os
import subprocess
import sys
import tempfile
import threading
from unittest.mock import patch

from viztracer import VizTracer, __version__
from viztracer.event_base import _EventBase
from viztracer.vizplugin import VizPluginBase

from .base_tmpl import BaseTmpl


class TestInvalidArgs(BaseTmpl):
    def test_invalid_args(self):
        invalid_args = {
            "verbose": ["hello", 0.1],
            "pid_suffix": ["hello", 1, "True"],
            "max_stack_depth": ["0.3", "hello", 1.5],
            "include_files": ["./src"],
            "exclude_files": ["./src"],
            "ignore_c_function": ["hello", 1, "True"],
            "log_func_retval": ["hello", 1, "True"],
            "log_gc": ["hello", 1, "True"],
            "log_func_args": ["hello", 1, "True"],
            "min_duration": ["0.1.0", "12", "3us"],
            "ignore_frozen": ["hello", 1, "True"],
            "log_async": ["hello", 1, "True"],
            "log_func_repr": ["hello", 1, True],
            "output_file": ["result.html", "result.txt", None],
        }
        tracer = VizTracer(verbose=0)
        for args, vals in invalid_args.items():
            for val in vals:
                with self.assertRaises((ValueError, TypeError)):
                    setattr(tracer, args, val)

    def test_early_options(self):
        # The program is already compiled when the inline API creates the tracer
        with self.assertRaisesRegex(ValueError, "log_var can only be set"):
            VizTracer(log_var=["a"], verbose=0)


class TestInvalidOperation(BaseTmpl):
    def test_generate_without_data(self):
        tracer = VizTracer(verbose=0)
        with self.assertRaises(Exception):
            tracer.generate_json()

    def test_save_invalid_format(self):
        tracer = VizTracer(verbose=0)
        tracer.start()
        _ = len([1, 2])
        tracer.stop()
        with tempfile.TemporaryDirectory() as tmpdir:
            for filename in ("test.invalid", "test.html"):
                path = os.path.join(tmpdir, filename)
                with self.assertRaisesRegex(
                    ValueError, "Only json and gz are supported"
                ):
                    tracer.save(path)
                result = subprocess.run(
                    [sys.executable, "-m", "viztracer", "-o", path, "-c", "pass"],
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Only json and gz are supported", result.stdout)
                self.assertFalse(os.path.exists(path))

    def test_html_fails_before_running(self):
        tracer = VizTracer(verbose=0, log_audit=["test.after"])
        tracer.start()
        with self.assertRaisesRegex(ValueError, "HTML output was removed in 2.0"):
            VizTracer(output_file="result.html", ignore_multiprocess=False, verbose=0)
        gc.collect()
        sys.audit("test.after")
        tracer.stop()
        tracer.parse()
        # The failed tracer didn't uninstall the hooks of the running one
        self.assertIn("test.after", [e["name"] for e in tracer.data["traceEvents"]])

        with self.assertRaisesRegex(ValueError, "HTML output was removed in 2.0"):
            tracer.run("raise AssertionError('ran')", output_file="result.html")

    def test_log_func_conflict(self):
        with self.assertRaises(ValueError):
            _ = VizTracer(log_func_repr=repr, log_func_with_objprint=True, verbose=0)

    def test_failed_init(self):
        unraisable = []
        with patch("sys.unraisablehook", unraisable.append):
            for kwargs in ({"tracer_entries": "yes"}, {"pid_suffix": "yes"}):
                with self.assertRaises((TypeError, ValueError)):
                    VizTracer(verbose=0, **kwargs)
            gc.collect()
        self.assertEqual(unraisable, [])

    def test_add_invalid_variable(self):
        with self.trace() as tracer:
            with self.assertRaises(Exception):
                tracer.add_variable("a", 1, event="invalid")

    def test_invalid_save_file(self):
        tracer = VizTracer(verbose=0)
        tracer.start()
        _ = len([1, 2])
        tracer.stop()
        with self.assertRaises(ValueError):
            tracer.save(io.StringIO())
        with self.assertRaisesRegex(ValueError, "output_file should be a string"):
            tracer.save_report(123)
        with self.assertRaisesRegex(ValueError, "Only json and gz are supported"):
            tracer.save_report("invalid.txt")


class TestInvalidWhileTracing(BaseTmpl):
    def test_access_buffer(self):
        with self.trace() as tracer:
            with self.assertRaises(RuntimeError):
                tracer.dump(io.BytesIO(), os.getpid(), "test")
            with self.assertRaises(RuntimeError):
                tracer.clear()
        tracer.clear()

    def test_change_settings(self):
        with self.trace() as tracer:
            with self.assertRaises(RuntimeError):
                tracer.max_stack_depth = 10
        tracer.max_stack_depth = 10

    def test_start_two_tracers(self):
        def f():
            pass

        other = VizTracer(verbose=0, register_global=False, log_print=True)
        with self.trace() as tracer:
            system_print = builtins.print
            with self.assertRaises(RuntimeError):
                other.start()
            # The failed start() didn't set anything up, and the first tracer
            # keeps tracing
            self.assertIs(builtins.print, system_print)
            f()
        self.assertFunctionInEvents(tracer.data, f.__qualname__)
        other.start()
        other.stop()

    def test_overlapping_control(self):
        in_start = threading.Event()
        release = threading.Event()

        class BlockStart(VizPluginBase):
            def support_version(self):
                return __version__

            def message(self, m_type, payload):
                if payload.get("when") == "pre-start":
                    in_start.set()
                    release.wait(5)
                return {}

        tracer = VizTracer(verbose=0, plugins=[BlockStart()])
        thread = threading.Thread(target=tracer.start)
        thread.start()
        in_start.wait(5)
        with self.assertRaises(RuntimeError):
            tracer.stop()
        release.set()
        thread.join()
        tracer.stop()


class TestUseEventBase(BaseTmpl):
    def test_use_event_base(self):
        event = _EventBase(None)
        with self.assertRaises(NotImplementedError):
            event.log()
