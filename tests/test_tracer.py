# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

import asyncio
import gzip
import io
import json
import os
import tempfile
import time

from viztracer import VizTracer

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

    def test_dump_fileobj(self):
        def foo():
            pass

        name = f"{foo.__qualname__} ({foo.__code__.co_filename}:{foo.__code__.co_firstlineno})"

        tracer = VizTracer(verbose=0)
        tracer.start()
        foo()
        tracer.stop()

        buf = io.BytesIO()
        result = tracer.dump(buf, os.getpid(), "custom process")
        events = json.loads(b"[" + buf.getvalue() + b"]")

        # the dumped events match what load() returns, including the
        # process_sort_index metadata that only load() used to have
        metadata = [e for e in events if e["name"] == "process_name"]
        self.assertEqual([e["args"]["name"] for e in metadata], ["custom process"])
        metadata_names = {e["name"] for e in events if e["ph"] == "M"}
        self.assertIn("process_sort_index", metadata_names)
        self.assertIn("process_sort_index", metadata_names)
        self.assertEqual(
            result["total_entries"], len([e for e in events if e["ph"] != "M"])
        )
        self.assertFalse(result["overflow"])
        foo_events = [e for e in events if e["name"] == name]
        self.assertEqual(len(foo_events), 1)
        self.assertEqual(foo_events[0]["ph"], "X")
        self.assertEqual(
            result["functions"],
            {name: [foo.__code__.co_filename, foo.__code__.co_firstlineno]},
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
                gz_events = json.loads(b"[" + f.read() + b"]")
        self.assertEqual(
            result["total_entries"], len([e for e in gz_events if e["ph"] != "M"])
        )
        self.assertEqual(
            result["functions"],
            {name: [foo.__code__.co_filename, foo.__code__.co_firstlineno]},
        )


class TestCTracer(BaseTmpl):
    def test_c_load(self):
        tracer = VizTracer()
        tracer.start()
        fib(5)
        tracer.stop()
        tracer.parse()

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
        tracer = VizTracer(tracer_entries=10)
        tracer.start()
        fib(10)
        tracer.stop()
        entries = tracer.parse()
        self.assertEqual(entries, 10)


class TestTracerFilter(BaseTmpl):
    def test_max_stack_depth(self):
        tracer = VizTracer(max_stack_depth=3)
        tracer.start()
        fib(10)
        tracer.stop()
        entries = tracer.parse()
        self.assertEqual(entries, 7)

    def test_include_files(self):
        tracer = VizTracer(include_files=["./src/"])
        tracer.start()
        fib(10)
        tracer.stop()
        entries = tracer.parse()
        self.assertEqual(entries, 0)

        tracer = VizTracer(include_files=[os.path.abspath("./")])
        tracer.start()
        fib(10)
        tracer.stop()
        entries = tracer.parse()
        self.assertEqual(entries, 177)

        tracer = VizTracer(include_files=["./"])
        tracer.start()
        fib(10)
        tracer.stop()
        entries = tracer.parse()
        self.assertEqual(entries, 177)

    def test_exclude_files(self):
        tracer = VizTracer(exclude_files=["./src/"])
        tracer.start()
        fib(10)
        tracer.stop()
        entries = tracer.parse()
        self.assertEqual(entries, 177)

        tracer = VizTracer(exclude_files=[os.path.abspath("./")])
        tracer.start()
        fib(10)
        tracer.stop()
        entries = tracer.parse()
        self.assertEqual(entries, 0)

        tracer = VizTracer(exclude_files=["./"])
        tracer.start()
        fib(10)
        tracer.stop()
        entries = tracer.parse()
        self.assertEqual(entries, 0)

        tracer = VizTracer(exclude_files=[])
        tracer.start()
        fib(10)
        tracer.stop()
        entries = tracer.parse()
        self.assertEqual(entries, 177)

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
                tracer = VizTracer(verbose=0, **kwargs)
                tracer.start()
                ns["pkg"]()
                ns["pkgextra"]()
                tracer.stop()
                tracer.parse()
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
        entries = tracer.parse()
        self.assertEqual(entries, 1)

        tracer.ignore_c_function = True
        tracer.start()
        lst = []
        lst.append(1)
        tracer.stop()
        entries = tracer.parse()
        self.assertEqual(entries, 0)

    def test_ignore_frozen(self):
        tracer = VizTracer(ignore_frozen=True)
        tracer.start()
        import random  # noqa: F401

        lst = []
        lst.append(1)
        tracer.stop()
        entries = tracer.parse()
        self.assertEqual(entries, 1)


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
                tracer = VizTracer(log_func_retval=True, log_func_repr=log_func_repr)
                tracer.start()
                func(False)
                with self.assertRaises(ValueError):
                    func(True)
                tracer.stop()
                tracer.parse()
                args = [
                    e.get("args")
                    for e in tracer.data["traceEvents"]
                    if "<locals>.func" in e["name"]
                ]
                self.assertEqual(args, [{"return_value": retval}, None])

    def test_log_func_args(self):
        tracer = VizTracer(log_func_args=True)
        tracer.start()
        fib(5)
        tracer.stop()
        tracer.parse()
        events = [e for e in tracer.data["traceEvents"] if e["ph"] != "M"]
        self.assertTrue("args" in events[0] and "func_args" in events[0]["args"])

    def test_log_func_repr(self):
        def myrepr(obj):
            return "deadbeef"

        tracer = VizTracer(log_func_args=True, log_func_repr=myrepr)
        tracer.start()
        fib(5)
        tracer.stop()
        tracer.parse()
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
                tracer = VizTracer(**kwargs)
                tracer.start()
                try:
                    with self.assertRaises(KeyboardInterrupt):
                        f(Interrupt())
                        for _ in range(100):
                            pass
                finally:
                    tracer.stop()

    def test_log_func_args_c_call(self):
        # C calls don't log arguments, so they shouldn't repr the caller's
        def f(x):
            len([])

        arg = object()
        reprs = []
        tracer = VizTracer(
            log_func_args=True, log_func_repr=lambda obj: reprs.append(obj) or ""
        )
        tracer.start()
        f(arg)
        tracer.stop()
        self.assertEqual(reprs.count(arg), 1)

    def test_log_func_args_deleted(self):
        def gen(x):
            del x
            yield

        for log_func_repr in (None, lambda obj: "deadbeef"):
            with self.subTest(log_func_repr=log_func_repr):
                tracer = VizTracer(log_func_args=True, log_func_repr=log_func_repr)
                tracer.start()
                list(gen(1))
                tracer.stop()
                tracer.parse()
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

    def test_log_gc_while_tracing(self):
        import gc

        tracer = VizTracer(register_global=False)
        tracer.start()
        tracer.log_gc = True
        gc.collect()
        tracer.stop()
        tracer.parse()
        self.assertEventNumber(tracer.data, 3)

    def test_min_duration(self):
        tracer = VizTracer(min_duration=100)
        tracer.start()
        a = []
        for _ in range(3):
            a.append(1)
        time.sleep(0.002)
        tracer.stop()
        tracer.parse()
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

        tracer = VizTracer(log_async=True, verbose=0)
        tracer.start()
        asyncio.run(main())
        tracer.parse()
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
