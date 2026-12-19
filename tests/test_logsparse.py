# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

import functools
import multiprocessing
import os
import sys
import textwrap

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

    script_stack = textwrap.dedent("""
        from viztracer import log_sparse

        def h():
            return 1

        def f():
            return h()

        @log_sparse(stack_depth=2)
        def g():
            return f()

        assert g() == 1
        assert g() == 1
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
        self.template(
            ["viztracer", "-o", "result.json", "--log_sparse", "cmdline_test.py"],
            script=self.script_basic,
            expected_output_file="result.json",
            expected_entries=1,
            check_func=functools.partial(self.check_func, target=["f"]),
        )
        self.template(
            ["viztracer", "-o", "result.json", "cmdline_test.py"],
            script=self.script_basic,
            expected_output_file="result.json",
        )

    def test_stack(self):
        self.template(
            ["viztracer", "-o", "result.json", "--log_sparse", "cmdline_test.py"],
            script=self.script_stack,
            expected_output_file="result.json",
            expected_entries=4,
            check_func=functools.partial(self.check_func, target=["f", "g", "f", "g"]),
        )

        script = textwrap.dedent("""
            from viztracer import log_sparse

            @log_sparse(stack_depth=2)
            def h():
                return 1

            def f():
                return h()

            @log_sparse(stack_depth=2)
            def g():
                return f()

            assert g() == 1
            assert g() == 1
        """)

        self.template(
            ["viztracer", "-o", "result.json", "--log_sparse", "cmdline_test.py"],
            script=script,
            expected_output_file="result.json",
            expected_entries=4,
            check_func=functools.partial(self.check_func, target=["f", "g", "f", "g"]),
        )

    def test_without_tracer(self):
        self.template(
            [sys.executable, "cmdline_test.py"],
            script=self.script_basic,
            expected_output_file=None,
        )
        self.template(
            [sys.executable, "cmdline_test.py"],
            script=self.script_stack,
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
            @log_sparse(stack_depth=1)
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
            from viztracer import VizTracer, log_sparse

            @log_sparse(dynamic_tracer_check=True)
            def f():
                return 1

            def g():
                return f()

            @log_sparse
            def h():
                return 2

            @log_sparse(dynamic_tracer_check=True, stack_depth=1)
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
            from viztracer import VizTracer, log_sparse

            @log_sparse(dynamic_tracer_check=True)
            def f():
                return 1

            def g():
                return f()

            @log_sparse
            def h():
                return 2

            @log_sparse(dynamic_tracer_check=True, stack_depth=1)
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

        sparse_stack_script = textwrap.dedent("""
            from viztracer import VizTracer, log_sparse

            @log_sparse(dynamic_tracer_check=True)
            def f():
                return 1

            @log_sparse(dynamic_tracer_check=True, stack_depth=1)
            def g():
                return f()

            @log_sparse(dynamic_tracer_check=True)
            def h():
                return 2

            if __name__ == "__main__":
                assert g() == 1
                assert h() == 2

                with VizTracer(output_file="result.json", log_sparse=True):
                    assert g() == 1
                    assert h() == 2
        """)

        self.template(
            [sys.executable, "cmdline_test.py"],
            script=sparse_stack_script,
            expected_output_file="result.json",
            expected_entries=2,
            check_func=functools.partial(self.check_func, target=["g", "h"]),
        )

    def test_exception_in_excluded_caller(self):
        # After catching the exception of a log_sparse function, the excluded
        # caller's later calls must still be excluded, and tracing must resume
        # once the caller returns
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
            check_func=functools.partial(self.check_func, target=["f", "g"]),
        )
