# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

import functools
import json
import multiprocessing
import os
import sys
import textwrap
import threading

from viztracer import VizTracer, log_only, log_sparse

from .base_tmpl import BaseTmpl
from .cmdline_tmpl import CmdlineTmpl


class TestLogSparse(CmdlineTmpl):
    script_basic = textwrap.dedent("""
        from viztracer import log_sparse

        @log_sparse
        def f():
            return 1

        def g():
            return f()

        assert g() == 1
    """)

    script_log_only = textwrap.dedent("""
        from viztracer import log_only

        def h():
            return 1

        def f():
            return h()

        @log_only(depth=2)
        def g():
            return f()

        assert f() == 1
        assert g() == 1
        assert g() == 1
        assert f() == 1
    """)

    def check_func(self, data, target):
        names = [entry["name"] for entry in data["traceEvents"]]
        function_names = [
            name.split(" ")[0]
            for name in names
            if name not in ["process_name", "thread_name", "process_sort_index"]
        ]

        self.assertEqual(function_names, target)

    def test_basic(self):
        def check_report(data):
            self.check_func(data, target=["f"])
            info = data["metadata"]["viztracer_file_info"]
            name = next(e["name"] for e in data["traceEvents"] if e["ph"] == "X")
            path, lineno = info["functions"][name]
            self.assertIn("def f():", info["files"][path][0])
            self.assertGreater(lineno, 0)
            with open("result.json", encoding="utf-8") as f:
                pairs = json.load(f, object_pairs_hook=list)
            metadata = [value for key, value in pairs if key == "metadata"]
            self.assertEqual(len(metadata), 1)
            self.assertEqual(
                sum(key == "viztracer_file_info" for key, _ in metadata[0]), 1
            )

        for extra in ([], ["--ignore_multiprocess"]):
            self.template(
                [
                    "viztracer",
                    "-o",
                    "result.json",
                    "--log_sparse",
                    *extra,
                    "cmdline_test.py",
                ],
                script=self.script_basic,
                expected_output_file="result.json",
                expected_entries=1,
                check_func=check_report,
            )
        self.template(
            ["viztracer", "-o", "result.json", "cmdline_test.py"],
            script=self.script_basic,
            expected_output_file="result.json",
        )

    def test_log_only(self):
        # Only the calls in g() are traced, up to its depth. The depth of a
        # nested @log_only counts from the outer call
        nested_script = textwrap.dedent("""
            from viztracer import log_only

            @log_only(depth=2)
            def h():
                return 1

            def f():
                return h()

            @log_only(depth=2)
            def g():
                return f()

            assert g() == 1
            assert g() == 1
        """)

        for script in (self.script_log_only, nested_script):
            self.template(
                ["viztracer", "-o", "result.json", "--log_only", "cmdline_test.py"],
                script=script,
                expected_output_file="result.json",
                expected_entries=4,
                check_func=functools.partial(
                    self.check_func, target=["f", "g", "f", "g"]
                ),
            )

    def test_pause_resume(self):
        # pause() and resume() don't start tracing all the calls
        script = textwrap.dedent("""
            from viztracer import ignore_function, log_sparse

            @log_sparse
            def f():
                return 1

            @ignore_function
            def g():
                return 2

            def h():
                return 3

            assert f() + g() + h() == 6
        """)
        self.template(
            ["viztracer", "-o", "result.json", "--log_sparse", "cmdline_test.py"],
            script=script,
            expected_output_file="result.json",
            expected_entries=1,
            check_func=functools.partial(self.check_func, target=["f"]),
        )

    def test_without_tracer(self):
        self.template(
            [sys.executable, "cmdline_test.py"],
            script=self.script_basic,
            expected_output_file=None,
        )
        self.template(
            [sys.executable, "cmdline_test.py"],
            script=self.script_log_only,
            expected_output_file=None,
        )

    def test_with_disabled_tracer(self):
        script = textwrap.dedent("""
            from viztracer import VizTracer, log_sparse
            tracer = VizTracer()
            @log_sparse(dynamic_tracer_check=True)
            def f():
                return 1
            assert f() == 1
        """)
        self.template(
            [sys.executable, "cmdline_test.py"],
            script=script,
            expected_output_file=None,
        )

    def test_session(self):
        script = textwrap.dedent("""
            import builtins
            from viztracer import VizTracer, log_sparse
            system_print = builtins.print
            tracer = VizTracer(log_sparse=True, log_print=True, output_file="result.json")
            @log_sparse
            def f():
                print("in f")
            f()
            tracer.start()
            f()
            tracer.stop()
            assert builtins.print is system_print
            f()
            tracer.save()
        """)
        self.template(
            [sys.executable, "cmdline_test.py"],
            script=script,
            expected_output_file="result.json",
            check_func=functools.partial(self.check_func, target=["print", "f"]),
        )

    def test_multiprocess(self):
        script = textwrap.dedent("""
            from multiprocessing import Process
            from viztracer import log_sparse
            import time

            @log_sparse
            def f(x):
                return x*x

            if __name__ == "__main__":
                for i in range(3):
                    p = Process(target=f, args=(i,))
                    p.start()
                    p.join()
                    time.sleep(0.1)
        """)

        if multiprocessing.get_start_method() == "fork":
            try:
                self.template(
                    [
                        "viztracer",
                        "-o",
                        "result.json",
                        "--log_sparse",
                        "cmdline_test.py",
                    ],
                    script=script,
                    expected_output_file="result.json",
                    expected_entries=3,
                    check_func=functools.partial(
                        self.check_func, target=["f", "f", "f"]
                    ),
                    concurrency="multiprocessing",
                )
            except Exception as e:
                # coveragepy has some issue with multiprocess pool
                if not os.getenv("COVERAGE_RUN"):
                    raise e

    def test_multiprocess_spawn(self):
        script = textwrap.dedent("""
            import multiprocessing
            from viztracer import get_tracer

            def bar():
                pass

            def child(it):
                for idx in it:
                    with get_tracer().log_event(f"custom_event"):
                        bar()

            def main():
                p = multiprocessing.get_context("spawn").Process(target=child, args=(range(3), ))
                p.start()
                p.join()

            if __name__ == "__main__":
                main()
        """)

        self.template(
            ["viztracer", "-o", "result.json", "--log_sparse", "cmdline_test.py"],
            script=script,
            expected_output_file="result.json",
            expected_entries=3,
            check_func=functools.partial(self.check_func, target=["custom_event"] * 3),
            concurrency="multiprocessing",
        )

    def test_context_manager(self):
        script = textwrap.dedent("""
            from viztracer import VizTracer, log_only, log_sparse

            @log_sparse(dynamic_tracer_check=True)
            def f():
                return 1

            def g():
                return f()

            @log_sparse
            def h():
                return 2

            @log_only(dynamic_tracer_check=True, depth=1)
            def q():
                return 3

            if __name__ == "__main__":
                with VizTracer(output_file="result.json"):
                    assert g() == 1
                    assert h() == 2
                    assert q() == 3
        """)

        self.template(
            [sys.executable, "cmdline_test.py"],
            script=script,
            expected_output_file="result.json",
            expected_entries=4,
            check_func=functools.partial(self.check_func, target=["f", "g", "h", "q"]),
        )

        sparse_script = textwrap.dedent("""
            from viztracer import VizTracer, log_only, log_sparse

            @log_sparse(dynamic_tracer_check=True)
            def f():
                return 1

            def g():
                return f()

            @log_sparse
            def h():
                return 2

            @log_only(dynamic_tracer_check=True, depth=1)
            def q():
                return 3

            if __name__ == "__main__":
                with VizTracer(output_file="result.json", log_sparse=True):
                    assert g() == 1
                    assert h() == 2
                    assert q() == 3
        """)

        self.template(
            [sys.executable, "cmdline_test.py"],
            script=sparse_script,
            expected_output_file="result.json",
            expected_entries=2,
            check_func=functools.partial(self.check_func, target=["f", "q"]),
        )

        # The @log_sparse functions log their calls in log_only mode too
        log_only_script = textwrap.dedent("""
            from viztracer import VizTracer, log_only, log_sparse

            @log_sparse(dynamic_tracer_check=True)
            def f():
                return 1

            @log_only(dynamic_tracer_check=True, depth=1)
            def g():
                return f()

            @log_sparse(dynamic_tracer_check=True)
            def h():
                return 2

            if __name__ == "__main__":
                assert g() == 1
                assert h() == 2

                with VizTracer(output_file="result.json", log_only=True):
                    assert g() == 1
                    assert h() == 2
        """)

        self.template(
            [sys.executable, "cmdline_test.py"],
            script=log_only_script,
            expected_output_file="result.json",
            expected_entries=3,
            check_func=functools.partial(self.check_func, target=["f", "g", "h"]),
        )

    def test_exception_in_excluded_caller(self):
        # After catching the exception of a log_sparse function, the excluded
        # caller's later calls must be traced as before
        script = textwrap.dedent("""
            import os
            from viztracer import VizTracer, log_sparse

            @log_sparse(dynamic_tracer_check=True)
            def f():
                raise ValueError

            def g():
                pass

            code = "def caller():\\n    try: f()\\n    except ValueError: pass\\n    g()\\n"
            excluded = os.path.abspath("excluded.py")
            namespace = {"f": f, "g": g}
            exec(compile(code, excluded, "exec"), namespace)

            with VizTracer(output_file="result.json", exclude_files=[excluded]):
                namespace["caller"]()
                g()
        """)
        self.template(
            [sys.executable, "cmdline_test.py"],
            script=script,
            expected_output_file="result.json",
            check_func=functools.partial(self.check_func, target=["f", "g", "g"]),
        )


class TestLogOnly(BaseTmpl):
    def names(self, tracer):
        return [
            e["name"].split(" ")[0].split(".")[-1]
            for e in tracer.data["traceEvents"]
            if e["ph"] == "X"
        ]

    def test_log_only(self):
        def leaf():
            pass

        def child():
            leaf()

        @log_only(depth=2, dynamic_tracer_check=True)
        def marked():
            child()

        @log_only(dynamic_tracer_check=True)
        def outer():
            marked()

        with self.trace(log_only=True) as tracer:
            child()
            marked()
            # Other threads trace nothing outside of their own @log_only calls
            thread = threading.Thread(target=child)
            thread.start()
            thread.join()
            child()
        self.assertEqual(self.names(tracer), ["child", "marked"])

        # The depth counts from the outermost @log_only call
        with self.trace(log_only=True) as tracer:
            outer()
        self.assertEqual(self.names(tracer), ["leaf", "child", "marked", "outer"])

        # include_files skips the wrapper with trace_self, not its depth
        with self.trace(
            log_only=True, trace_self=True, include_files=[__file__]
        ) as tracer:
            marked()
            marked()
        self.assertEqual(self.names(tracer), ["child", "marked"] * 2)

        with self.assertRaises(ValueError):
            VizTracer(log_only=True, log_sparse=True)
        with self.assertRaises(ValueError):
            log_only(depth=0)

    def test_pause_and_recursion(self):
        # print() pauses the tracer with log_print, which used to shift the
        # depth. A recursive @log_only counts from the outermost call
        def leaf():
            pass

        def child():
            leaf()

        @log_only(depth=2, dynamic_tracer_check=True)
        def marked():
            print("in marked")
            child()

        @log_only(depth=2, dynamic_tracer_check=True)
        def tree(n):
            return 1 if n < 2 else tree(n - 1) + tree(n - 2)

        with self.trace(log_only=True, log_print=True) as tracer:
            marked()
            tree(3)
        self.assertEqual(
            self.names(tracer), ["child", "marked", "tree", "tree", "tree"]
        )

        def generator():
            yield

        async def coroutine():
            pass

        for func in (generator, coroutine):
            with self.assertRaises(TypeError):
                log_only(func)

    def test_log_sparse(self):
        # In log_sparse mode, the decorated calls are logged as one event
        def child():
            pass

        with self.assertWarns(FutureWarning):
            stack = log_sparse(stack_depth=2, dynamic_tracer_check=True)

        @log_only(depth=2, dynamic_tracer_check=True)
        def marked():
            child()

        @stack
        def deep():
            child()

        with self.trace(log_sparse=True) as tracer:
            marked()
            deep()
        self.assertEqual(self.names(tracer), ["marked", "deep"])
