# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

import asyncio
import copy
import gzip
import io
import json
import os
import tempfile
import time
from unittest.mock import patch

from viztracer import VizTracer, __version__, ignore_function
from viztracer.report_builder import ReportBuilder

from .base_tmpl import BaseTmpl


def fib(n):
    if n <= 1:
        return 1
    return fib(n - 1) + fib(n - 2)


class TestTracer(BaseTmpl):
    def test_double_parse(self):
        tracer = VizTracer(verbose=0, ignore_multiprocess=False)
        tracer.start()
        fib(10)
        tracer.stop()
        tracer.parse()
        tracer.save()
        tracer.parse()
        with self.assertWarns(RuntimeWarning):
            tracer.save()

    def test_dump_raw(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            output_path = os.path.join(tmpdir, "result.json")

            def foo():
                pass

            # The C dump writes the type name of a C method's __self__
            odd_list = type('odd"é\n', (list,), {})

            with VizTracer(
                output_file=output_path,
                verbose=0,
                dump_raw=True,
            ):
                foo()
                odd_list().append(1)

            self.assertFileExists(output_path)
            with open(output_path, encoding="utf-8") as f:
                data = json.load(f)
                self.assertFunctionInEvents(data, "foo")
                self.assertFunctionInEvents(data, 'odd"é\n.append')

    def test_saved_report_matches_builder(self):
        missing_source = compile("def missing(): pass\nmissing()", "<missing>", "exec")
        with tempfile.TemporaryDirectory() as tmpdir:
            for parsed in (False, True):
                for file_info in (False, True):
                    for suffix in (".json", ".json.gz"):
                        with self.subTest(
                            parsed=parsed, file_info=file_info, suffix=suffix
                        ):
                            tracer = VizTracer(tracer_entries=20, verbose=0)
                            tracer.start()
                            fib(7)
                            exec(missing_source, {})
                            tracer.add_raw(
                                {"ph": "X", "name": "unknown", "ts": 1, "dur": 1}
                            )
                            tracer.add_instant("é\ud800")
                            tracer.set_sync_marker()
                            tracer.stop()
                            if parsed:
                                tracer.parse()
                                tracer.data["metadata"]["custom"] = {"label": "é\ud800"}
                                if suffix == ".json.gz":
                                    tracer.data["metadata"]["viztracer_file_info"] = {
                                        "files": {"old.py": ["old\n", 1]},
                                        "functions": {"old (old.py:1)": ["old.py", 1]},
                                    }
                                metadata = copy.deepcopy(tracer.data["metadata"])
                            else:
                                metadata = {
                                    "viztracer_version": __version__,
                                    "viztracer_overflow": True,
                                    "viztracer_sync_marker": tracer.get_sync_marker(),
                                }
                            path = os.path.join(tmpdir, "report" + suffix)
                            tracer.save(path, file_info=file_info)
                            opener = gzip.open if suffix.endswith(".gz") else open
                            with opener(path, "rt", encoding="utf-8") as f:
                                report = json.load(f)
                            if parsed:
                                self.assertEqual(tracer.data["metadata"], metadata)
                                self.assertEqual(
                                    report["metadata"]["custom"], metadata["custom"]
                                )
                                if file_info and suffix == ".json.gz":
                                    # Saving with file info replaces the old source map
                                    metadata["viztracer_file_info"] = {
                                        "files": {},
                                        "functions": {},
                                    }
                            expected = {
                                "traceEvents": copy.deepcopy(report["traceEvents"]),
                                "metadata": metadata,
                            }
                            builder = ReportBuilder(
                                expected,
                                verbose=0,
                                base_time=report["metadata"]["viztracer_base_time_ns"],
                            )
                            builder.prepare_json(file_info=file_info)
                            self.assertEqual(report, builder.combined_json)
                            self.assertEqual(list(report), list(builder.combined_json))
                            self.assertEqual(
                                list(report["metadata"]),
                                list(builder.combined_json["metadata"]),
                            )
                            self.assertTrue(report["metadata"]["viztracer_overflow"])
                            if file_info:
                                self.assertNotIn(
                                    "<missing>",
                                    report["metadata"]["viztracer_file_info"]["files"],
                                )

    def test_socket_save_leaves_file_info_to_server(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "socket.json")
            tracer = VizTracer(ignore_multiprocess=False, verbose=0, output_file=path)
            tracer.start()
            fib(5)
            tracer.stop()
            with patch.object(
                ReportBuilder,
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

        # dump() writes the same metadata events as load()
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


class TestTracerFeature(BaseTmpl):
    def test_log_func_retval(self):
        tracer = VizTracer()
        tracer.start()
        fib(5)
        tracer.stop()
        tracer.parse()
        events = [e for e in tracer.data["traceEvents"] if e["ph"] != "M"]
        self.assertFalse("args" in events[0])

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
        tracer.start()
        gc.collect()
        tracer.stop()
        tracer.parse()
        self.assertEventNumber(tracer.data, 3)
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
        self.assertEventNumber(tracer.data, 3)

    def test_min_duration(self):
        with self.trace(min_duration=100) as tracer:
            a = []
            for _ in range(3):
                a.append(1)
            time.sleep(0.002)
        self.assertEventNumber(tracer.data, 1)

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
            tracer = VizTracer(log_async=True, verbose=0, dump_raw=True)
            tracer.start()
            asyncio.run(main())
            tracer.stop()
            tracer.save(output_path)
            with open(output_path) as f:
                data = json.load(f)
            self.assertLessEqual({"Task", "42"}, task_names(data["traceEvents"]))
