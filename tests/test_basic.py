# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

import builtins
import contextlib
import gzip
import io
import json
import multiprocessing
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from viztracer import (
    VizTracer,
    get_tracer,
    ignore_function,
    log_only,
    log_sparse,
    trace_and_save,
)

from .base_tmpl import BaseTmpl


def fib(n):
    if n == 1 or n == 0:
        return 1
    return fib(n - 1) + fib(n - 2)


class TestTracerBasic(BaseTmpl):
    def test_construct(self):
        with self.trace() as t:
            fib(5)
        self.assertEventNumber(t.data, 15)

    def test_builtin_func(self):
        import random

        def fun(n):
            for _ in range(n):
                random.randrange(n)

        with self.trace(ignore_c_function=True) as t:
            fun(10)
        self.assertEventNumber(t.data, 21)

    def test_clear(self):
        t = VizTracer()
        t.verbose = 0
        t.start()
        fib(5)
        t.stop()
        t.clear()
        t.parse()
        self.assertEventNumber(t.data, 0)


class TestVizTracerBasic(BaseTmpl):
    def test_run(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "test_run.json")
            snap = VizTracer(verbose=0)
            snap.run("viztracer_test_run = 1", output_file=path)
            self.assertEqual(
                sys.modules["__main__"].__dict__.pop("viztracer_test_run"), 1
            )
            self.assertFileExists(path)
            os.remove(path)

            with self.assertRaises(ZeroDivisionError):
                snap.run("1 / 0", output_file=path)
            self.assertFalse(snap.enable)
            self.assertFileExists(path)

    def test_with(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "test_with.json")
            with VizTracer(output_file=path, verbose=0) as _:
                fib(10)
            self.assertFileExists(path)
            os.remove(path)

            had_exception = False
            try:
                with VizTracer(output_file=path, verbose=0):
                    _ = 1 / 0
            except ZeroDivisionError:
                had_exception = True
            self.assertFileExists(path)
            self.assertTrue(had_exception)

    def test_name_with_class(self):
        class A:
            def f(self):
                pass

        with self.trace() as tracer:
            A().f()
        self.assertIn(
            "TestVizTracerBasic.test_name_with_class.<locals>.A.f",
            [e["name"].split()[0] for e in tracer.data["traceEvents"]],
        )

    def test_bad_names(self):
        # Lone surrogates come from a non-UTF-8 file path on Linux. They should
        # be escaped like json.dumps() does and round-trip through the JSON.
        # A Thread whose name is not a str should not crash either.
        def f():
            pass

        def frozen():
            pass

        f.__code__ = f.__code__.replace(co_qualname="f\udcff", co_filename="f\udcff.py")
        frozen.__code__ = frozen.__code__.replace(co_filename="<frozen \udcff>")

        class BadNameThread(threading.Thread):
            @property
            def name(self):
                return 42

        with tempfile.TemporaryDirectory() as tmpdir:
            output_file = os.path.join(tmpdir, "result.json")
            tracer = VizTracer(verbose=0, ignore_frozen=True)
            tracer.start()
            f()
            frozen()
            thread = BadNameThread(target=lambda: None)
            thread.start()
            thread.join()
            tracer.stop()
            tracer.save(output_file)
            with open(output_file) as rf:
                events = json.load(rf)["traceEvents"]
            names = [e["name"] for e in events]
            self.assertIn(f"f\udcff (f\udcff.py:{f.__code__.co_firstlineno})", names)
            self.assertFalse(any(name.startswith("frozen") for name in names))
            thread_names = [
                e["args"]["name"] for e in events if e["name"] == "thread_name"
            ]
            self.assertIn("Unknown", thread_names)

    def test_tracer_entries(self):
        with self.trace(tracer_entries=10) as tracer:
            fib(10)
        self.assertEventNumber(tracer.data, 10)

        for tracer_entries in (0, -1):
            with self.assertRaises(ValueError):
                VizTracer(tracer_entries=tracer_entries)

    def test_keyword_only_args(self):
        tracer = VizTracer(1000, verbose=0)
        self.assertEqual(tracer.verbose, 0)
        with self.assertRaises(TypeError):
            VizTracer(1000, 0)

    def test_unfinished_function(self):
        def f():
            tracer.stop()
            tracer.parse()

        tracer = VizTracer(tracer_entries=10)
        tracer.start()
        f()
        self.assertEventNumber(tracer.data, 1)
        self.assertEqual(tracer.data["traceEvents"][-1]["ph"], "B")

    def test_save(self):
        tracer = VizTracer(tracer_entries=10)
        tracer.start()
        fib(5)
        tracer.stop()
        tracer.parse()
        with tempfile.TemporaryDirectory() as tmpdir:
            for file_path in [
                ["result2.json"],
                ["new_dir", "result2.json"],
                ["result3.gz"],
            ]:
                path = os.path.join(tmpdir, *file_path)
                tracer.start()
                fib(5)
                tracer.stop()
                tracer.save(path)
                self.assertFileExists(path)
                if path.endswith(".gz"):
                    with gzip.open(path, "rt", encoding="utf-8") as f:
                        self.assertIn("traceEvents", json.load(f))

    def test_save_pid_suffix(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            for name in ("a.json", "b.json.gz"):
                with VizTracer(
                    output_file=os.path.join(tmpdir, name),
                    pid_suffix=True,
                    ignore_multiprocess=True,
                    register_global=False,
                    verbose=0,
                ):
                    fib(5)
            pid = os.getpid()
            self.assertEqual(
                sorted(os.listdir(tmpdir)), [f"a_{pid}.json", f"b_{pid}.json.gz"]
            )

    def test_save_report(self):
        tracer = VizTracer(tracer_entries=10)
        tracer.start()
        fib(5)
        tracer.stop()
        tracer.parse()
        with tempfile.TemporaryDirectory() as tmpdir:
            pass
        try:
            path = os.path.join(tmpdir, "result.json")
            tracer.save_report(path)
            self.assertFileExists(path)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_save_twice(self):
        # Saving again without new events keeps the good report
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "result.json")
            with VizTracer(output_file=path, verbose=0) as tracer:
                fib(5)
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                tracer.save()
                tracer.start()
                tracer.stop()
                tracer.save(os.path.join(tmpdir, "other.json"))
            self.assertEqual(stderr.getvalue().count("nothing was recorded"), 2)
            self.assertEqual(os.listdir(tmpdir), ["result.json"])
            with open(path) as f:
                self.assertEventNumber(json.load(f), 15)

            # Tracing again makes it save again
            tracer.start()
            fib(6)
            tracer.save()
            with open(path) as f:
                self.assertEventNumber(json.load(f), 25)

    def test_save_while_enabled(self):
        # save() stops the tracer
        tracer = VizTracer(tracer_entries=10)
        with tempfile.TemporaryDirectory() as tmpdir:
            tracer.start()
            fib(5)
            tracer.save(os.path.join(tmpdir, "result.json"))
            self.assertFalse(tracer.enable)
            with open(os.path.join(tmpdir, "result.json")) as f:
                self.assertEventNumber(json.load(f), 10)
            tracer.clear()
            tracer.start()
            fib(5)
            tracer.stop()
            tracer.parse()
            self.assertEventNumber(tracer.data, 10)

        # Unless it sends the report to the report server
        tracer = VizTracer(tracer_entries=10, ignore_multiprocess=False)
        with tempfile.TemporaryDirectory() as tmpdir:
            tracer.start()
            fib(5)
            tracer.save(os.path.join(tmpdir, "result.json"))
            self.assertTrue(tracer.enable)
            tracer.stop()
            tracer.clear()
            tracer.start()
            fib(5)
            tracer.stop()
            tracer.parse()
            self.assertEventNumber(tracer.data, 10)

    def test_time_sanity(self):
        with self.trace(tracer_entries=10) as tracer:
            start_real = time.perf_counter_ns() / 1000
            start = tracer.getts()
            time.sleep(0.3)
            end = tracer.getts()
            end_real = time.perf_counter_ns() / 1000
        time_events = [
            e for e in tracer.data["traceEvents"] if e["name"] == "time.sleep"
        ]
        self.assertEqual(len(time_events), 1)
        self.assertAlmostEqual(time_events[0]["dur"], end - start, delta=0.003e6)
        self.assertAlmostEqual(end - start, end_real - start_real, delta=0.003e6)

    def test_sync_marker(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            output_file = os.path.join(tmpdir, "result.json")
            with VizTracer(output_file=output_file, verbose=0) as tracer:
                tracer.set_sync_marker()
                fib(5)
            with open(output_file) as f:
                metadata = json.load(f)["metadata"]
            self.assertIn("viztracer_sync_marker", metadata)


class TestInstant(BaseTmpl):
    def test_addinstant(self):
        with self.trace() as tracer:
            tracer.add_instant('instant - "karma": True')
            tracer.add_instant("instant", args={"karma": True})
        self.assertEventNumber(tracer.data, 2)

    def test_invalid_scope(self):
        with self.trace() as tracer:
            with self.assertRaises(ValueError):
                tracer.add_instant('instant - "karma": True', scope="invalid")


class TestFunctionArg(BaseTmpl):
    def test_addfunctionarg(self):
        def f(tracer):
            tracer.add_func_args("hello", "world")

        with self.trace() as tracer:
            f(tracer)
        events = [e for e in tracer.data["traceEvents"] if e["ph"] != "M"]
        self.assertTrue("args" in events[0] and "hello" in events[0]["args"])


class TestDecorator(BaseTmpl):
    def test_pause_resume(self):
        tracer = self.trace()

        def f():
            pass

        @ignore_function(tracer=tracer)
        def ignore(n):
            if n == 0:
                return 1
            return ignore(n - 1) + 1

        with tracer:
            ignore(10)
            f()
        self.assertEventNumber(tracer.data, 1)

    def test_nested_ignore_function(self):
        tracer = self.trace(log_print=True)

        @ignore_function(tracer=tracer)
        def inner():
            pass

        @ignore_function(tracer=tracer)
        def outer():
            inner()
            fib(1)
            print("ignored")
            fib(1)

        with tracer:
            outer()
            fib(1)
        # Only the print instant and the fib(1) after outer()
        events = [e["ph"] for e in tracer.data["traceEvents"] if e["ph"] != "M"]
        self.assertEqual(sorted(events), ["X", "i"])

    def test_ignore_function_without_global_tracer(self):
        @ignore_function
        def f():
            return 1

        with self.trace():
            self.assertEqual(f(), 1)
        self.assertIs(get_tracer(), None)
        self.assertEqual(f(), 1)

    def test_trace_and_save(self):
        if os.getenv("GITHUB_ACTIONS"):
            timeout = 60
        else:
            timeout = 20
        with tempfile.TemporaryDirectory() as tmp_dir:

            @trace_and_save(output_dir=tmp_dir, verbose=0)
            def my_function(n):
                fib(n)

            for _ in range(3):
                time.sleep(0.0001)
                my_function(10)

            def t():
                self.assertEqual(
                    len([f for f in os.listdir(tmp_dir) if f.endswith(".json")]), 3
                )

            self.assertTrueTimeout(
                lambda: self.assertFalse(multiprocessing.active_children()), timeout
            )
            self.assertTrueTimeout(t, timeout)

        with tempfile.TemporaryDirectory() as tmp_dir:

            @trace_and_save(output_dir=os.path.join(tmp_dir, "new_dir"), verbose=0)
            def cover_mkdir():
                return

            cover_mkdir()

            def t():
                self.assertEqual(len(os.listdir(os.path.join(tmp_dir, "new_dir"))), 1)

            self.assertTrueTimeout(
                lambda: self.assertFalse(multiprocessing.active_children()), timeout
            )
            self.assertTrueTimeout(t, timeout)

        if sys.platform in ["linux", "linux2", "darwin"]:
            # ls does not work on windows. Don't bother fixing it because it's just coverage test
            @trace_and_save
            def my_function2(n):
                fib(n)

            my_function2(10)

            def t1():
                a = subprocess.run(
                    ["ls result_my_function2*.json"],
                    shell=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                self.assertEqual(a.returncode, 0)

            self.assertTrueTimeout(t1, timeout)

            def t2():
                a = subprocess.run(
                    ["rm result_my_function2*.json"],
                    shell=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                self.assertEqual(a.returncode, 0)

            self.assertTrueTimeout(t2, timeout)

    def test_decorated_function_raises(self):
        # Every decorator must clean up even when the decorated function raises
        tracer = self.trace()

        @ignore_function(tracer=tracer)
        def ignored():
            raise ValueError

        with tracer:
            try:
                ignored()
            except ValueError:
                pass
            fib(1)
        self.assertEventNumber(tracer.data, 1)

        for decorator, options in (
            (log_sparse, {"log_sparse": True}),
            (log_only, {"log_sparse": True}),
            (log_only, {"log_only": True}),
        ):
            with self.subTest(decorator=decorator.__name__, options=options):

                @decorator(dynamic_tracer_check=True)
                def sparse(fail):
                    if fail:
                        raise ValueError

                with tempfile.TemporaryDirectory() as tmpdir:
                    path = os.path.join(tmpdir, "sparse.json")
                    with VizTracer(verbose=0, output_file=path, **options):
                        with self.assertRaises(ValueError):
                            sparse(True)
                        sparse(False)
                        fib(1)
                    with open(path, encoding="utf-8") as f:
                        report = json.load(f)
                # Both sparse calls are logged and fib() is not
                names = [e["name"] for e in report["traceEvents"] if e["ph"] == "X"]
                self.assertEqual(["sparse" in name for name in names], [True, True])
                code = sparse.__wrapped__.__code__
                info = report["metadata"]["viztracer_file_info"]
                for name in names:
                    self.assertEqual(
                        info["functions"][name], [code.co_filename, code.co_firstlineno]
                    )
                self.assertIn(code.co_filename, info["files"])

        with tempfile.TemporaryDirectory() as tmp_dir:

            @trace_and_save(output_dir=tmp_dir, verbose=0)
            def saved():
                raise ValueError

            with self.assertRaises(ValueError):
                saved()
            self.assertFalse(get_tracer().enable)
            self.assertTrueTimeout(
                lambda: self.assertFalse(multiprocessing.active_children()), 20
            )
            self.assertEqual(len(os.listdir(tmp_dir)), 1)


class TestLogPrint(BaseTmpl):
    def test_log_print(self):
        with self.trace(log_print=True) as tracer:
            print("hello")
            print("hello")
            print("hello")
            print("hello")
            try:
                print("hello", sep=5)
            except TypeError:
                abs(1)
        self.assertEventNumber(tracer.data, 5)
        self.assertFunctionInEvents(tracer.data, "builtins.abs")


class TestForkSave(BaseTmpl):
    @unittest.skipUnless(
        multiprocessing.get_start_method() == "fork", "Fork save only works with fork"
    )
    def test_basic(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            t = VizTracer(verbose=0)
            processes = {}
            for i in range(5, 10):
                t.start()
                fib(i)
                t.stop()
                t.parse()
                processes[i] = t.fork_save(
                    output_file=os.path.join(tmpdir, str(i) + ".json")
                )
                t.clear()

            expected = {
                5: 15,
                6: 25,
                7: 41,
                8: 67,
                9: 109,
            }
            pid = None
            for i in range(5, 10):
                path = os.path.join(tmpdir, str(i) + ".json")
                processes[i].join()
                self.assertFileExists(path, timeout=10)
                with open(path) as f:
                    data = json.load(f)
                self.assertEventNumber(data, expected[i])
                self.assertEqual(
                    data["traceEvents"][0]["args"]["name"],
                    multiprocessing.current_process().name,
                )
                if pid is None:
                    pid = data["traceEvents"][0]["pid"]
                else:
                    self.assertEqual(data["traceEvents"][0]["pid"], pid)

    @unittest.skipUnless(
        multiprocessing.get_start_method() == "fork", "Fork save only works with fork"
    )
    def test_default_output_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "result.json")
            t = VizTracer(output_file=path, verbose=0)
            t.start()
            fib(5)
            t.stop()
            t.fork_save().join()
            with open(path) as f:
                self.assertFunctionInEvents(json.load(f), "fib")

    @unittest.skipUnless(
        multiprocessing.get_start_method() != "fork", "Fork save only works with fork"
    )
    def test_non_fork_platform(self):
        tracer = VizTracer(verbose=0)
        with self.assertRaises(RuntimeError):
            tracer.fork_save("result.json")


class TestGlobalTracer(BaseTmpl):
    def test_get_tracer(self):
        if "__viz_tracer__" in builtins.__dict__:
            builtins.__dict__.pop("__viz_tracer__")
        with self.assertRaises(NameError):
            _ = __viz_tracer__  # noqa: F821
        self.assertIs(get_tracer(), None)
        tracer = VizTracer(verbose=0)
        builtins.__dict__["__viz_tracer__"] = tracer
        self.assertIs(get_tracer(), tracer)
        builtins.__dict__.pop("__viz_tracer__")

    def test_with_keeps_other_global_tracer(self):
        tracer = self.trace()
        with self.trace(register_global=False):
            pass
        self.assertIs(get_tracer(), tracer)
        with tracer:
            pass
        self.assertIs(get_tracer(), None)
