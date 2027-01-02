# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

import asyncio
import contextlib
import gzip
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from viztracer import VizTracer, __version__, ignore_function
from viztracer.report_writer import ReportWriter

from .base_tmpl import BaseTmpl


def fib(n):
    if n <= 1:
        return 1
    return fib(n - 1) + fib(n - 2)


class TestTracer(BaseTmpl):
    def test_double_parse(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tracer = VizTracer(
                verbose=0,
                ignore_multiprocess=False,
                output_file=os.path.join(tmpdir, "result.json"),
            )
            tracer.start()
            fib(10)
            tracer.stop()
            tracer.parse()
            tracer.save()
            tracer.parse()
            with self.assertWarns(RuntimeWarning):
                tracer.save()

    def test_parse_is_read_only(self):
        def f():
            tracer.add_func_args("arg", 1)
            logged.append(tracer.get_func_args())

        raw = {"ph": "X", "name": "raw", "ts": 1, "dur": 1}
        logged = [raw]
        tracer = VizTracer(verbose=0, log_func_retval=True)
        tracer.set_sync_marker()
        for _ in range(2):
            tracer.start()
            tracer.add_raw(raw)
            f()
            tracer.stop()
            tracer.parse()
        # The logged dicts don't change, and the events of both runs are there
        self.assertEqual(
            logged,
            [{"ph": "X", "name": "raw", "ts": 1, "dur": 1}, {"arg": 1}, {"arg": 1}],
        )
        events = tracer.data["traceEvents"]
        self.assertEqual([e["name"] for e in events].count("raw"), 2)
        self.assertEqual(
            tracer.data["metadata"]["viztracer_sync_marker"], tracer.get_sync_marker()
        )
        args = [e.get("args") for e in events]
        self.assertEqual(args.count({"arg": 1, "return_value": "None"}), 2)

        # save() doesn't use tracer.data, and empties the buffer
        tracer.data = {}
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "result.json")
            tracer.save(path)
            with open(path) as f:
                self.assertEqual(json.load(f)["traceEvents"], events)
            path = os.path.join(tmpdir, "empty.json")
            tracer.save(path)
            self.assertFalse(os.path.exists(path))

    def test_dump_escaping(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            output_path = os.path.join(tmpdir, "result.json")

            def foo():
                pass

            # The C dump writes the type name of a C method's __self__
            odd_list = type('odd"é\n', (list,), {})

            with VizTracer(
                output_file=output_path,
                verbose=0,
            ):
                foo()
                odd_list().append(1)

            self.assertFileExists(output_path)
            with open(output_path, encoding="utf-8") as f:
                data = json.load(f)
                self.assertFunctionInEvents(data, "foo")
                self.assertFunctionInEvents(data, 'odd"é\n.append')

    def test_saved_report_metadata(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            for file_info in (False, True):
                with self.subTest(file_info=file_info):
                    tracer = VizTracer(tracer_entries=20, verbose=0)
                    tracer.start()
                    fib(7)
                    tracer.set_sync_marker()
                    tracer.stop()
                    path = os.path.join(tmpdir, "report.json")
                    tracer.save(path, file_info=file_info)
                    with open(path, encoding="utf-8") as f:
                        metadata = json.load(f)["metadata"]
                    self.assertEqual(metadata["viztracer_version"], __version__)
                    self.assertTrue(metadata["viztracer_overflow"])
                    self.assertEqual(
                        metadata["viztracer_sync_marker"], tracer.get_sync_marker()
                    )
                    self.assertIn("viztracer_base_time_ns", metadata)
                    if file_info:
                        files = metadata["viztracer_file_info"]["files"]
                        self.assertIn(fib.__code__.co_filename, files)
                    else:
                        self.assertNotIn("viztracer_file_info", metadata)

    def test_overflow_warning(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "result.json")
            for entries, verbose, warns in (
                (20, 1, True),
                (20, 0, True),
                (1000, 1, False),
            ):
                with self.subTest(entries=entries, verbose=verbose):
                    stderr = io.StringIO()
                    with contextlib.redirect_stderr(stderr):
                        with VizTracer(entries, verbose=verbose, output_file=path):
                            fib(7)
                    self.assertEqual("buffer is full" in stderr.getvalue(), warns)

    def test_missing_frozen_source(self):
        for name in ("<frozen invalid", "<frozen does_not_exist>", "<frozen sys>"):
            self.assertIsNone(ReportWriter.get_source_from_filename(name))

    def test_socket_save_leaves_file_info_to_server(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "socket.json")
            tracer = VizTracer(ignore_multiprocess=False, verbose=0, output_file=path)
            tracer.start()
            fib(5)
            tracer.stop()
            with patch.object(
                ReportWriter,
                "get_source_from_filename",
                side_effect=AssertionError("source read in child"),
            ):
                tracer.save(file_info=True)
            with open(path, encoding="utf-8") as f:
                report = json.load(f)
            self.assertIn(
                fib.__code__.co_filename,
                report["metadata"]["viztracer_file_info"]["files"],
            )

    def test_dump_fileobj(self):
        # dump() writes the buffer of a stopped tracer that has not been
        # parsed, so drive the tracer directly instead of using self.trace()
        def foo():
            pass

        code = foo.__code__
        name = f"{foo.__qualname__} ({code.co_filename}:{code.co_firstlineno})"
        functions = {name: [code.co_filename, code.co_firstlineno]}
        tracer = VizTracer(verbose=0)

        tracer.start()
        tracer.add_raw({"ph": "X", "name": name, "ts": 1, "dur": 1})
        tracer.add_raw({"ph": "X", "name": "synthetic", "ts": 1, "dur": 1})
        tracer.add_raw({"ph": "X", "name": "nul\0name", "ts": 1, "dur": 1})
        foo()
        tracer.add_raw({"ph": "X", "name": name, "ts": 1, "dur": 1})
        tracer.add_raw({"ph": "i", "name": "instant", "ts": 1})
        tracer.stop()
        buf = io.BytesIO()
        result = tracer.dump(buf, os.getpid(), "custom process")
        self.assertNotIn(b"\0", buf.getvalue())
        events = json.loads(b"[" + buf.getvalue() + b"]")
        self.assertEqual(result["event_count"], len(events))

        # dump() writes the process metadata first
        metadata = [e for e in events if e["name"] == "process_name"]
        self.assertEqual([e["args"]["name"] for e in metadata], ["custom process"])
        metadata_names = {e["name"] for e in events if e["ph"] == "M"}
        self.assertIn("process_sort_index", metadata_names)
        self.assertEqual(
            result["total_entries"], len([e for e in events if e["ph"] != "M"])
        )
        self.assertFalse(result["overflow"])
        foo_events = [e for e in events if e["name"] == name]
        self.assertEqual(len(foo_events), 3)
        self.assertTrue(all(event["ph"] == "X" for event in foo_events))
        self.assertEqual(
            result["functions"], {**functions, "synthetic": None, "nul\0name": None}
        )

        # dump() accepts any binary writable object, e.g. a gzip file
        tracer.start()
        foo()
        tracer.stop()
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "result.json.gz")
            with gzip.open(path, "wb") as f:
                result = tracer.dump(f, os.getpid(), "custom process")
            with gzip.open(path, "rb") as f:
                events = json.loads(b"[" + f.read() + b"]")
        self.assertEqual(
            result["total_entries"], len([e for e in events if e["ph"] != "M"])
        )
        self.assertEqual(result["functions"], functions)


class TestCTracer(BaseTmpl):
    def test_c_load(self):
        with self.trace():
            fib(5)

    def test_c_run_after_clear(self):
        tracer = VizTracer(verbose=0)
        tracer.start()
        fib(5)
        tracer.stop()
        entries1 = tracer.parse()

        tracer.clear()
        tracer.start()
        fib(5)
        tracer.stop()
        entries2 = tracer.parse()

        self.assertEqual(entries1, entries2)

    def test_c_cleanup(self):
        tracer = VizTracer()
        tracer.start()
        fib(5)
        tracer.stop()
        tracer.clear()
        tracer.clear()
        tracer.clear()


class TestCircularBuffer(BaseTmpl):
    def test_wrap(self):
        with self.trace(tracer_entries=10) as tracer:
            fib(10)
        self.assertEventNumber(tracer.data, 10)


class TestTracerFilter(BaseTmpl):
    def test_max_stack_depth(self):
        with self.trace(max_stack_depth=3) as tracer:
            fib(10)
        self.assertEventNumber(tracer.data, 7)

    def test_include_files(self):
        with self.trace(include_files=["./src/"]) as tracer:
            fib(10)
        self.assertEventNumber(tracer.data, 0)

        with self.trace(include_files=[os.path.abspath("./")]) as tracer:
            fib(10)
        self.assertEventNumber(tracer.data, 177)

        with self.trace(include_files=["./"]) as tracer:
            fib(10)
        self.assertEventNumber(tracer.data, 177)

    def test_exclude_files(self):
        with self.trace(exclude_files=["./src/"]) as tracer:
            fib(10)
        self.assertEventNumber(tracer.data, 177)

        with self.trace(exclude_files=[os.path.abspath("./")]) as tracer:
            fib(10)
        self.assertEventNumber(tracer.data, 0)

        with self.trace(exclude_files=["./"]) as tracer:
            fib(10)
        self.assertEventNumber(tracer.data, 0)

        with self.trace(exclude_files=[]) as tracer:
            fib(10)
        self.assertEventNumber(tracer.data, 177)

    def test_include_exclude_dir_prefix(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            ns = {}
            for name in ("pkg", "pkgextra"):
                os.mkdir(os.path.join(tmpdir, name))
                filename = os.path.join(tmpdir, name, "f.py")
                exec(compile(f"def {name}(): pass", filename, "exec"), ns)
            pkg = os.path.join(tmpdir, "pkg")
            for kwargs, expected in (
                ({"include_files": [pkg]}, {"pkg"}),
                ({"exclude_files": [pkg]}, {"pkgextra"}),
            ):
                with self.trace(**kwargs) as tracer:
                    ns["pkg"]()
                    ns["pkgextra"]()
                events = tracer.data["traceEvents"]
                names = {e["name"].split()[0] for e in events if e["ph"] == "X"}
                self.assertEqual(names, expected)

    def test_include_exclude_skip_code_only(self):
        # The filters skip the code in the filtered files, its C calls,
        # yields and unwinding included, but not the Python functions it
        # calls, even after a skipped call of the tracer's own method or a
        # change of the filter while tracing. A new filter, or a change in
        # place, applies to all the code after stop() and start()
        code = (
            "def gen(f):\n    yield f()\n"
            "def invoke(f, arg):\n    return f(arg)\n"
            "def caller(f, tracer):\n"
            "    invoke(len, [])\n    invoke(tracer.setignorestackcounter, 0)\n"
            "    (tracer.exclude_files or tracer.include_files).clear()\n"
            "    sorted(gen(f))\n    raise ValueError\n"
        )
        filtered = os.path.abspath("filtered.py")
        ns = {}
        exec(compile(code, filtered, "exec"), ns)

        def callee():
            pass

        def trace_names():
            tracer.start()
            try:
                ns["caller"](callee, tracer)
            except ValueError:
                pass
            tracer.stop()
            tracer.parse()
            events = tracer.data["traceEvents"]
            tracer.clear()
            return [
                e["name"].split()[0].split(".")[-1] for e in events if e["ph"] == "X"
            ]

        tracer = VizTracer(verbose=0)
        excluded = ["callee"]
        included = [
            "len",
            "invoke",
            "invoke",
            "clear",
            "gen",
            "gen",
            "sorted",
            "caller",
        ]
        for include_files, exclude_files, expected in (
            (None, [filtered], excluded),
            ([filtered], None, included),
            (None, [filtered], excluded),
        ):
            tracer.include_files = include_files
            tracer.exclude_files = exclude_files
            self.assertEqual(trace_names(), expected)

        tracer.exclude_files = ["/nowhere/"]
        tracer.exclude_files.append(filtered)
        self.assertEqual(trace_names(), excluded)

    def test_include_exclude_exception(self):
        tracer = VizTracer(exclude_files=["./src/"], include_files=["./"])
        with self.assertRaises(Exception):
            tracer.start()
        tracer = VizTracer(exclude_files=["./src/"])
        tracer.include_files = ["./"]
        with self.assertRaises(Exception):
            tracer.start()
        tracer.exclude_files = None
        tracer.start()
        tracer.stop()

    def test_ignore_c_function(self):
        tracer = VizTracer()
        tracer.start()
        lst = []
        lst.append(1)
        tracer.stop()
        tracer.parse()
        self.assertEventNumber(tracer.data, 1)

        tracer.clear()
        tracer.ignore_c_function = True
        tracer.start()
        lst = []
        lst.append(1)
        tracer.stop()
        tracer.parse()
        self.assertEventNumber(tracer.data, 0)

    def test_ignore_frozen(self):
        with self.trace(ignore_frozen=True) as tracer:
            import random  # noqa: F401

            lst = []
            lst.append(1)
        self.assertEventNumber(tracer.data, 1)


@unittest.skipIf(sys.version_info < (3, 12), "log_exception needs Python 3.12")
class TestLogException(BaseTmpl):
    def get_exceptions(self, tracer):
        tracer.parse()
        tracer.clear()
        return [e["name"] for e in tracer.data["traceEvents"] if e["ph"] == "i"]

    def test_raise(self):
        class BadRepr(Exception):
            def __repr__(self):
                raise RuntimeError("from repr")

        def fail(exc):
            raise exc

        def reraise(exc):
            try:
                fail(exc)
            except Exception:
                raise

        @ignore_function
        def ignored():
            with contextlib.suppress(KeyError):
                fail(KeyError("ignored"))

        tracer = VizTracer(verbose=0, log_exception=True)
        self.assertTrue(tracer.init_kwargs["log_exception"])
        tracer.start()
        # Logged once, not in every frame it passes through
        with self.assertRaises(ValueError) as cm:
            reraise(ValueError("x"))
        # The program gets its own exception, not the one of the repr
        with self.assertRaises(BadRepr):
            fail(BadRepr())
        # Not a raise statement
        with contextlib.suppress(ValueError):
            int("a")
        ignored()
        tracer.stop()
        self.assertEqual(cm.exception.args, ("x",))
        self.assertEqual(
            self.get_exceptions(tracer),
            ["Exception - ValueError('x')", "Exception - BadRepr"],
        )

        tracer.exclude_files = [__file__]
        tracer.start()
        with contextlib.suppress(ValueError):
            fail(ValueError("x"))
        tracer.stop()
        self.assertEqual(self.get_exceptions(tracer), [])

        tracer.exclude_files = None
        tracer.log_exception = False
        tracer.start()
        with contextlib.suppress(ValueError):
            fail(ValueError("x"))
        tracer.stop()
        self.assertEqual(self.get_exceptions(tracer), [])

    def test_threads(self):
        # Start, stop and save while other threads are raising
        done = threading.Event()
        errors = []

        class SlowRepr(Exception):
            def __repr__(self):
                time.sleep(0)
                return "SlowRepr()"

        def work():
            try:
                while not done.is_set():
                    try:
                        raise SlowRepr
                    except SlowRepr:
                        pass
            except BaseException as e:
                errors.append(e)

        tracer = VizTracer(tracer_entries=1000, verbose=0, log_exception=True)
        threads = [threading.Thread(target=work) for _ in range(4)]
        for thread in threads:
            thread.start()
        try:
            names = set()
            for _ in range(30):
                tracer.start()
                time.sleep(0.005)
                tracer.stop()
                names.update(self.get_exceptions(tracer))
        finally:
            done.set()
            for thread in threads:
                thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(names, {"Exception - SlowRepr()"})


class TestTracerFeature(BaseTmpl):
    def test_log_func_retval(self):
        tracer = VizTracer()
        tracer.start()
        fib(5)
        tracer.stop()
        tracer.parse()
        events = [e for e in tracer.data["traceEvents"] if e["ph"] != "M"]
        self.assertFalse("args" in events[0])

        tracer.clear()
        tracer.log_func_retval = True
        tracer.start()
        fib(5)
        tracer.stop()
        tracer.parse()
        events = [e for e in tracer.data["traceEvents"] if e["ph"] != "M"]
        self.assertTrue("args" in events[0] and "return_value" in events[0]["args"])

    def test_log_func_retval_exception(self):
        def func(fail):
            if fail:
                raise ValueError

        for log_func_repr, retval in (
            (None, "None"),
            (lambda obj: "deadbeef", "deadbeef"),
            (lambda obj: {"a": 1}, {"a": 1}),
            (lambda obj: (1, 2), [1, 2]),
        ):
            with self.subTest(log_func_repr=log_func_repr):
                with self.trace(
                    log_func_retval=True, log_func_repr=log_func_repr
                ) as tracer:
                    func(False)
                    with self.assertRaises(ValueError):
                        func(True)
                args = [
                    e.get("args")
                    for e in tracer.data["traceEvents"]
                    if "<locals>.func" in e["name"]
                ]
                self.assertEqual(args, [{"return_value": retval}, None])

    def test_log_func_args_and_retval(self):
        def func(a):
            return a

        for log_func_repr, value in (
            (None, "1"),
            (lambda obj: {"a": 1}, {"a": 1}),
            (lambda obj: (1, 2), [1, 2]),
        ):
            with self.subTest(log_func_repr=log_func_repr):
                with self.trace(
                    log_func_args=True,
                    log_func_retval=True,
                    log_func_repr=log_func_repr,
                ) as tracer:
                    func(1)
                args = [
                    e["args"]
                    for e in tracer.data["traceEvents"]
                    if "<locals>.func" in e["name"]
                ]
                self.assertEqual(
                    args, [{"func_args": {"a": value}, "return_value": value}]
                )

    def test_log_func_args(self):
        with self.trace(log_func_args=True) as tracer:
            fib(5)
        events = [e for e in tracer.data["traceEvents"] if e["ph"] != "M"]
        self.assertTrue("args" in events[0] and "func_args" in events[0]["args"])

    def test_log_func_repr(self):
        def myrepr(obj):
            return "deadbeef"

        with self.trace(log_func_args=True, log_func_repr=myrepr) as tracer:
            fib(5)
        events = [e for e in tracer.data["traceEvents"] if e["ph"] != "M"]
        self.assertTrue(
            "args" in events[0]
            and "func_args" in events[0]["args"]
            and events[0]["args"]["func_args"]["n"] == "deadbeef"
        )

    def test_log_func_repr_interrupt(self):
        # Like a Ctrl-C landing in a repr run by the tracer
        class Interrupt:
            def __repr__(self):
                raise KeyboardInterrupt

        def f(x):
            return x

        for kwargs in ({"log_func_args": True}, {"log_func_retval": True}):
            with self.subTest(**kwargs):
                with self.trace(**kwargs):
                    with self.assertRaises(KeyboardInterrupt):
                        f(Interrupt())
                        for _ in range(100):
                            pass

    def test_log_func_args_c_call(self):
        # C calls don't log arguments, so they shouldn't repr the caller's
        def f(x):
            len([])

        arg = object()
        reprs = []
        with self.trace(
            log_func_args=True, log_func_repr=lambda obj: reprs.append(obj) or ""
        ):
            f(arg)
        self.assertEqual(reprs.count(arg), 1)

    def test_log_func_args_deleted(self):
        def gen(x):
            del x
            yield

        for log_func_repr in (None, lambda obj: "deadbeef"):
            with self.subTest(log_func_repr=log_func_repr):
                with self.trace(
                    log_func_args=True, log_func_repr=log_func_repr
                ) as tracer:
                    list(gen(1))
                func_args = [
                    e["args"]["func_args"]["x"]
                    for e in tracer.data["traceEvents"]
                    if "<locals>.gen" in e["name"]
                ]
                self.assertEqual(func_args[1:], ["<NULL>"])

    def test_log_gc(self):
        import gc

        tracer = VizTracer(log_gc=True)
        # do collect first to get rid of the garbage tracer
        gc.collect()
        self.assertTrue(tracer.log_gc)
        cycle = []
        cycle.append(cycle)
        del cycle
        tracer.start()
        gc.collect()
        tracer.stop()
        tracer.parse()
        events = tracer.data["traceEvents"]
        self.assertEqual([e["ph"] for e in events if e["ph"] != "M"], ["X", "X"])
        span, collect = [e for e in events if e["ph"] == "X"]
        self.assertEqual(span["name"], "garbage collection")
        self.assertEqual(
            span["args"], {"generation": 2, "collected": 1, "uncollectable": 0}
        )
        # The span is inside the call that collected
        self.assertEqual(span["tid"], collect["tid"])
        self.assertLess(collect["ts"], span["ts"])
        self.assertLess(span["ts"] + span["dur"], collect["ts"] + collect["dur"])
        tracer.clear()
        tracer.log_gc = False
        tracer.start()
        gc.collect()
        tracer.stop()
        tracer.parse()
        self.assertEventNumber(tracer.data, 1)

    def test_log_gc_callback(self):
        import gc
        import weakref

        # tracers left over from other tests remove their callback when collected
        gc.collect()
        callback_num = len(gc.callbacks)
        tracer = VizTracer(log_gc=True, register_global=False)
        tracer.log_gc = True
        self.assertEqual(len(gc.callbacks), callback_num + 1)
        tracer.log_gc = False
        self.assertEqual(len(gc.callbacks), callback_num)
        tracer.log_gc = True
        self.assertEqual(len(gc.callbacks), callback_num + 1)
        ref = weakref.ref(tracer)
        del tracer
        gc.collect()
        self.assertIsNone(ref())
        self.assertEqual(len(gc.callbacks), callback_num)

    def test_pause_keeps_stack_depth(self):
        # pause() used to leave its own call in the stack depth
        def b():
            pass

        def a():
            b()

        def f():
            print("hi")
            a()

        @ignore_function
        def ignored():
            b()

        def g():
            ignored()
            a()

        for kwargs, func, names in (
            ({"log_print": True, "max_stack_depth": 3}, f, ["f", "a", "b"]),
            ({"ignore_c_function": True}, g, ["g", "a", "b"]),
        ):
            with self.subTest(**kwargs):
                with self.trace(**kwargs) as tracer:
                    func()
                self.assertEqual(
                    sorted(
                        e["name"].split(" ")[0].split(".")[-1]
                        for e in tracer.data["traceEvents"]
                        if e["ph"] == "X"
                    ),
                    sorted(names),
                )

    def test_log_gc_while_tracing(self):
        import gc

        with self.trace(register_global=False) as tracer:
            tracer.log_gc = True
            gc.collect()
        self.assertEventNumber(tracer.data, 2)

    def test_min_duration(self):
        with self.trace(min_duration=100) as tracer:
            a = []
            for _ in range(3):
                a.append(1)
            time.sleep(0.002)
        self.assertEventNumber(tracer.data, 1)
        # The attribute reads back in the unit it's set in
        self.assertEqual(tracer.min_duration, 100)
        self.assertEqual(tracer.init_kwargs["min_duration"], 100)

    def test_log_async_task_name(self):
        class NoNameTask(asyncio.Task):
            def get_name(self):
                raise RuntimeError("no name")

        class IntNameTask(asyncio.Task):
            def get_name(self):
                return 42

        async def main():
            await NoNameTask(asyncio.sleep(0))
            await IntNameTask(asyncio.sleep(0))

        def task_names(events):
            return {e["args"]["name"] for e in events if e["name"] == "thread_name"}

        with self.trace(log_async=True) as tracer:
            asyncio.run(main())
        self.assertLessEqual({"Task", "42"}, task_names(tracer.data["traceEvents"]))

        with tempfile.TemporaryDirectory() as tmpdir:
            output_path = os.path.join(tmpdir, "result.json")
            tracer = VizTracer(log_async=True, verbose=0)
            tracer.start()
            asyncio.run(main())
            tracer.stop()
            tracer.save(output_path)
            with open(output_path) as f:
                data = json.load(f)
            self.assertLessEqual({"Task", "42"}, task_names(data["traceEvents"]))
