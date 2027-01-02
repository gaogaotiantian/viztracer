# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

import ast
import json
import textwrap

from viztracer.code_monkey import AstTransformer, CodeMonkey

from .base_tmpl import BaseTmpl
from .cmdline_tmpl import CmdlineTmpl


class TestCodeMonkey(BaseTmpl):
    def test_pure_compile(self):
        code_string = "a = 1"
        monkey = CodeMonkey("test.py")
        _compile = monkey.compile
        _compile(code_string, "test.py", "exec")

    def test_compile_empty_exception(self):
        code_string = textwrap.dedent(
            """
            try:
                a = 3 / 0
            except Exception as e:
                raise
            """
        )
        monkey = CodeMonkey("test.py")
        monkey.add_instrument("log_exception", {})
        _compile = monkey.compile
        _compile(code_string, "test.py", "exec")


class TestAstTransformer(BaseTmpl):
    def test_invalid(self):
        tf = AstTransformer("invalid", "invalid")
        self.assertEqual(tf.get_assign_targets("invalid"), [])
        with self.assertRaises(ValueError):
            tf.get_instrument_node("Exception", "invalid")

        self.assertEqual(tf.get_assign_targets_with_attr("invalid"), [])

    def test_get_string_of_expr(self):
        test_cases = [
            "a",
            "a[0]",
            "a[1:]",
            "a[0:3]",
            "a[0:3:1]",
            "d['a']",
            "d['a'][0].b",
            "[a,b]",
            "(a,b)",
            "*a",
        ]
        # just for coverage
        invalid_test_cases = ["a[1,2:3]", "a>b"]
        tf = AstTransformer("", "")
        for test_case in test_cases:
            tree = compile(test_case, "test.py", "exec", ast.PyCF_ONLY_AST)
            self.assertEqual(tf.get_string_of_expr(tree.body[0].value), test_case)
        for test_case in invalid_test_cases:
            tree = compile(test_case, "test.py", "exec", ast.PyCF_ONLY_AST)
            tf.get_string_of_expr(tree.body[0].value)

    def test_get_assign_log_nodes(self):
        tf = AstTransformer("log_var", {"varnames": "fi"})
        test_cases = [("fib = 1", 0)]
        for test_case, node_number in test_cases:
            tree = compile(test_case, "test.py", "exec", ast.PyCF_ONLY_AST)
            self.assertEqual(
                len(tf.get_assign_log_nodes(tree.body[0].targets[0])), node_number
            )


class TestInstrumentation(CmdlineTmpl):
    # Each script asserts its own behavior, so it fails if instrumentation changes it
    def check_instrument(self, args, script, logged=()):
        def check_func(data):
            for s in logged:
                self.assertIn(s, json.dumps(data))

        self.template(
            ["viztracer", *args, "-o", "result.json", "cmdline_test.py"],
            script=textwrap.dedent(script),
            check_func=check_func,
        )

    def test_annotation_without_value(self):
        script = """
            from dataclasses import dataclass

            @dataclass
            class P:
                x: int

            assert P(1).x == 1
        """
        self.check_instrument(["--log_var", "x"], script)

    def test_assign_targets(self):
        script = """
            class A:
                pass

            d = {}

            def get():
                return d

            def f():
                a = [A()]
                get()["k"], a[-1].x, [*b], () = 1, 2, "b", []
                assert (d, a[0].x, b) == ({"k": 1}, 2, ["b"])

            f()
        """
        for args, logged in (
            (["--log_var", ".*"], "b = ['b']"),
            (["--log_number", ".*"], "b = ['b']"),
            (["--log_attr", ".*"], "a[...].x = 2"),
            (["--log_func_exec", ".*"], "b = ['b']"),
        ):
            with self.subTest(args=args):
                self.check_instrument(args, script, [logged])

    def test_docstring(self):
        script = """
            def f(x):
                "doc"
                return x

            assert f.__doc__ == "doc"
            f(0)
        """
        for args, logged in (
            (["--log_func_entry", "f"], "f is called"),
            (["--log_var", "x"], "x = 0"),
        ):
            with self.subTest(args=args):
                self.check_instrument(args, script, [logged])

    def test_unloggable_value(self):
        script = """
            class Bad:
                def __init__(self):
                    self.x = self

                def __repr__(self):
                    raise ValueError("bad repr")

                __str__ = __repr__

            def f():
                x = Bad()
                x = "abc"

            f()
        """
        for args, logged in (
            (["--log_var", "x"], "x = <repr failed: Bad>"),
            (["--log_attr", "x"], "self.x = <repr failed: Bad>"),
            (["--log_func_exec", "f"], "x = <format failed: Bad>"),
            (["--log_number", "x"], "x = 'abc'"),
        ):
            with self.subTest(args=args):
                self.check_instrument(args, script, [logged])

    def test_instrumented_repr(self):
        script = """
            from viztracer import get_tracer

            class P:
                def __repr__(self):
                    a = self
                    get_tracer().log_var("a", a)
                    return "42"

            def f():
                p = P()
                get_tracer().log_var("p", p)

            f()
        """
        for args, logged in (
            (["--log_var", ".*"], "p = 42"),
            (["--log_func_exec", ".*"], "p = 42"),
        ):
            with self.subTest(args=args):
                self.check_instrument(args, script, [logged, '{"object": "42"}'])

    def test_raise_evaluated_once(self):
        script = """
            calls = []

            def make():
                calls.append(1)
                return ValueError()

            try:
                try:
                    raise make()
                except ValueError:
                    raise
            except ValueError:
                pass
            assert calls == [1]
        """
        self.check_instrument(
            ["--log_exception"],
            script,
            ["Exception - make() = ValueError()", "Exception = None"],
        )
