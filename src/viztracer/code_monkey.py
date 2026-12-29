# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

import ast
import copy
import importlib.util
import re
from functools import reduce
from typing import Any, Callable, Literal

from .util import color_print

InstType = Literal[
    "log_var",
    "log_number",
    "log_attr",
    "log_func_exec",
    "log_func_entry",
    "log_exception",
]
# {"varnames": [regex, ...]} or {"funcnames": [regex, ...]}, depending on InstType
InstArgs = dict[str, list[str]]


class AstTransformer(ast.NodeTransformer):
    def __init__(self, inst_type: InstType, inst_args: InstArgs) -> None:
        super().__init__()
        self.inst_type: InstType = inst_type
        self.inst_args: InstArgs = inst_args
        self.curr_lineno: int = 0
        self.log_func_exec_enable: bool = False

    def visit_Assign(self, node: ast.Assign) -> ast.stmt | list[ast.stmt]:
        return self._visit_generic_assign(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> ast.stmt | list[ast.stmt]:
        return self._visit_generic_assign(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> ast.stmt | list[ast.stmt]:
        return self._visit_generic_assign(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.FunctionDef:
        if self.inst_type == "log_func_exec":
            for funcname in self.inst_args["funcnames"]:
                if re.fullmatch(funcname, node.name):
                    self.log_func_exec_enable = True
        elif self.inst_type == "log_func_entry":
            for funcname in self.inst_args["funcnames"]:
                if re.fullmatch(funcname, node.name):
                    self.insert_at_body_start(
                        node, [self.get_instrument_node("Function Entry", node.name)]
                    )
        elif self.inst_type in ("log_var", "log_number"):
            instrumented_nodes: list[ast.stmt] = []
            args = node.args
            func_args_name = [
                a.arg for a in args.posonlyargs + args.args + args.kwonlyargs
            ]
            if "vararg" in args._fields and args.vararg:
                func_args_name.append(args.vararg.arg)
            if "kwarg" in args._fields and args.kwarg:
                func_args_name.append(args.kwarg.arg)
            for name in func_args_name:
                for pattern in self.inst_args["varnames"]:
                    if re.fullmatch(pattern, name):
                        instrumented_nodes.append(
                            self.get_instrument_node("Variable Assign", name)
                        )
                        break

        self.generic_visit(node)

        if self.inst_type == "log_func_exec":
            self.log_func_exec_enable = False
        elif self.inst_type in ("log_var", "log_number") and instrumented_nodes:
            self.insert_at_body_start(node, instrumented_nodes)
        return node

    @staticmethod
    def insert_at_body_start(node: ast.FunctionDef, stmts: list[ast.stmt]) -> None:
        # The docstring has to stay the first statement
        start = 0 if ast.get_docstring(node, clean=False) is None else 1
        node.body[start:start] = stmts

    def visit_For(self, node: ast.For) -> ast.For:
        if self.inst_type in ("log_var", "log_number"):
            instrumented_nodes = self.get_assign_log_nodes(node.target)

        self.generic_visit(node)

        if self.inst_type in ("log_var", "log_number"):
            if instrumented_nodes:
                node.body = instrumented_nodes + node.body
        return node

    def visit_Raise(self, node: ast.Raise) -> ast.stmt | list[ast.stmt]:
        if self.inst_type != "log_exception":
            return node
        if node.exc is None:
            return [
                self.get_add_variable_node("Exception", ast.Constant(None), "instant"),
                node,
            ]
        # Wrap the exception so it's still evaluated only once
        name = f"Exception - {self.get_string_of_expr(node.exc)}"
        node.exc = self.get_tracer_call(
            "add_exception", [ast.Constant(value=name), node.exc]
        )
        return node

    def _visit_generic_assign(
        self, node: ast.Assign | ast.AugAssign | ast.AnnAssign
    ) -> ast.stmt | list[ast.stmt]:
        if isinstance(node, ast.AnnAssign) and node.value is None:
            # `x: int` assigns nothing
            return node
        self.generic_visit(node)
        ret: list[ast.stmt] = [node]
        self.curr_lineno = node.lineno
        if self.inst_type in ("log_var", "log_number", "log_attr", "log_func_exec"):
            if isinstance(node, (ast.AugAssign, ast.AnnAssign)):
                instrumented_nodes = self.get_assign_log_nodes(node.target)
                if instrumented_nodes:
                    ret.extend(instrumented_nodes)
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    instrumented_nodes = self.get_assign_log_nodes(target)
                    if instrumented_nodes:
                        ret.extend(instrumented_nodes)
        return ret

    def get_assign_targets(self, node: ast.expr) -> list[str]:
        """
        :param ast.Node node:
        """
        if isinstance(node, ast.Name):
            return [node.id]
        elif isinstance(node, (ast.Attribute, ast.Subscript, ast.Starred)):
            return self.get_assign_targets(node.value)
        elif isinstance(node, ast.Tuple) or isinstance(node, ast.List):
            return reduce(
                lambda a, b: a + b, [self.get_assign_targets(elt) for elt in node.elts]
            )
        color_print(
            "WARNING",
            "Unexpected node type {} for ast.Assign. \
            Please report to the author github.com/gaogaotiantian/viztracer".format(
                type(node)
            ),
        )
        return []

    def get_assign_targets_with_attr(self, node: ast.AST) -> list[ast.Attribute]:
        """
        :param ast.Node node:
        """
        if isinstance(node, ast.Attribute):
            return [node]
        elif isinstance(node, (ast.Name, ast.Subscript, ast.Starred)):
            return []
        elif isinstance(node, (ast.Tuple, ast.List)):
            return reduce(
                lambda a, b: a + b,
                [self.get_assign_targets_with_attr(elt) for elt in node.elts],
            )
        color_print(
            "WARNING",
            "Unexpected node type {} for ast.Assign. \
            Please report to the author github.com/gaogaotiantian/viztracer".format(
                type(node)
            ),
        )
        return []

    def get_assign_log_nodes(self, target: ast.expr) -> list[ast.stmt]:
        """
        given a target of any type of Assign, return the instrumented node
        that log this variable
        if this target is not supposed to be logged, return []
        """
        ret: list[ast.stmt] = []
        if self.inst_type in ("log_var", "log_number"):
            target_ids = self.get_assign_targets(target)
            for target_id in target_ids:
                for varname in self.inst_args["varnames"]:
                    if re.fullmatch(varname, target_id):
                        ret.append(
                            self.get_instrument_node("Variable Assign", target_id)
                        )
                        break
        elif self.inst_type == "log_attr":
            target_nodes = self.get_assign_targets_with_attr(target)
            for target_node in target_nodes:
                for varname in self.inst_args["varnames"]:
                    if re.fullmatch(varname, target_node.attr):
                        ret.append(
                            self.get_instrument_node_by_node(
                                "Attribute Assign", target_node
                            )
                        )
                        break
        elif self.inst_type == "log_func_exec":
            if self.log_func_exec_enable:
                target_ids = self.get_assign_targets(target)
                for target_id in target_ids:
                    ret.append(self.get_instrument_node("Variable Assign", target_id))

        return ret

    def get_instrument_node(self, trigger: str, name: str) -> ast.Expr:
        if self.inst_type in ("log_var", "log_number"):
            if self.inst_type == "log_var":
                event = "instant"
            elif self.inst_type == "log_number":
                event = "counter"
            return self.get_add_variable_node(
                name=f"{trigger} - {name}",
                var_node=ast.Name(id=name, ctx=ast.Load()),
                event=event,
            )
        elif self.inst_type == "log_func_exec":
            return self.get_add_func_exec_node(
                name=f"{name}",
                val=ast.Name(id=name, ctx=ast.Load()),
                lineno=self.curr_lineno,
            )
        elif self.inst_type == "log_func_entry":
            return self.get_add_variable_node(
                name=f"{trigger} - {name}",
                var_node=ast.Constant(value=f"{name} is called"),
                event="instant",
            )
        else:
            raise ValueError(f"{name} is not supported")

    def get_instrument_node_by_node(self, trigger: str, node: ast.expr) -> ast.Expr:
        return self.get_add_variable_node(
            name=f"{trigger} - {self.get_string_of_expr(node)}",
            var_node=self.copy_node_with_load(node),
            event="instant",
        )

    def get_tracer_call(self, attr: str, args: list[ast.expr]) -> ast.Call:
        return ast.Call(
            func=ast.Attribute(
                value=ast.Name(id="__viz_tracer__", ctx=ast.Load()),
                attr=attr,
                ctx=ast.Load(),
            ),
            args=args,
            keywords=[],
        )

    def get_add_variable_node(
        self, name: str, var_node: ast.expr, event: str
    ) -> ast.Expr:
        return ast.Expr(
            value=self.get_tracer_call(
                "add_variable",
                [ast.Constant(value=name), var_node, ast.Constant(value=event)],
            )
        )

    def get_add_func_exec_node(self, name: str, val: ast.AST, lineno: int) -> ast.Expr:
        return ast.Expr(
            value=self.get_tracer_call(
                "add_func_exec",
                [
                    ast.Constant(value=name),
                    ast.Name(id=name, ctx=ast.Load()),
                    ast.Constant(value=lineno),
                ],
            )
        )

    def copy_node_with_load(self, node: ast.expr) -> ast.expr:
        """
        copy the whole node tree but change all Store to Load
        """
        new_node = copy.deepcopy(node)
        for n in ast.walk(new_node):
            # Fix Store to Load
            if "ctx" in n._fields and isinstance(n.ctx, ast.Store):  # type: ignore
                n.ctx = ast.Load()  # type: ignore
        return new_node

    def get_string_of_expr(self, node: ast.expr | ast.slice) -> str:
        """
        Try to do "unparse" of the node
        """
        if isinstance(node, ast.Name):
            return node.id
        elif isinstance(node, ast.Constant):
            return repr(node.value)
        elif isinstance(node, ast.Attribute):
            return f"{self.get_string_of_expr(node.value)}.{node.attr}"
        elif isinstance(node, ast.Subscript):
            return f"{self.get_string_of_expr(node.value)}[{self.get_string_of_expr(node.slice)}]"
        elif isinstance(node, ast.Call):
            return f"{self.get_string_of_expr(node.func)}()"
        elif isinstance(node, ast.Starred):
            return f"*{self.get_string_of_expr(node.value)}"
        elif isinstance(node, ast.Tuple):
            return f"({','.join([self.get_string_of_expr(elt) for elt in node.elts])})"
        elif isinstance(node, ast.List):
            return f"[{','.join([self.get_string_of_expr(elt) for elt in node.elts])}]"
        elif isinstance(node, ast.Slice):
            lower = (
                self.get_string_of_expr(node.lower)
                if "lower" in node._fields and node.lower
                else ""
            )
            upper = (
                self.get_string_of_expr(node.upper)
                if "upper" in node._fields and node.upper
                else ""
            )
            step = (
                self.get_string_of_expr(node.step)
                if "step" in node._fields and node.step
                else ""
            )
            if step:
                return f"{lower}:{upper}:{step}"
            elif upper:
                return f"{lower}:{upper}"
            else:
                return f"{lower}:"
        color_print(
            "WARNING",
            "Unexpected node type {} for ast.Assign. \
            Please report to the author github.com/gaogaotiantian/viztracer".format(
                type(node)
            ),
        )
        return ""


class SourceProcessor:
    """
    Pre-process comments like #!viztracer: log_instant("event")
    """

    def process(self, source: Any) -> Any:
        # Only str and bytes are processed, e.g. an ast.AST is returned as is
        if isinstance(source, bytes):
            # Honor the coding cookie and BOM
            source = importlib.util.decode_source(source)
        elif not isinstance(source, str):
            return source

        new_lines = []

        for line in source.splitlines():
            for pattern, transform in self.re_patterns:
                m = pattern.match(line)
                if m:
                    new_lines.append(transform(self, m))
                    break
            else:
                new_lines.append(line)

        return "\n".join(new_lines)

    def line_transform(self, re_match: re.Match[str]) -> str:
        return f"{re_match.group(1)}__viz_tracer__.{re_match.group(2)}"

    def line_transform_condition(self, re_match: re.Match[str]) -> str:
        return f"{re_match.group(1)}if {re_match.group(3)}: __viz_tracer__.{re_match.group(2)};"

    def inline_transform(self, re_match: re.Match[str]) -> str:
        stmt = re_match.group(1)
        if "=" in stmt:
            val_assigned = stmt[: stmt.index("=")].strip()
            return f"{stmt}; __viz_tracer__.log_var('{val_assigned}', ({val_assigned}))"
        return f"{stmt}; __viz_tracer__.log_instant('{stmt.strip()}')"

    def inline_transform_condition(self, re_match: re.Match[str]) -> str:
        stmt = re_match.group(1)
        if "=" in stmt:
            val_assigned = stmt[: stmt.index("=")].strip()
            return f"{stmt}; __viz_tracer__.log_var('{val_assigned}', ({val_assigned}), cond={re_match.group(2)})"
        return f"{stmt}; __viz_tracer__.log_instant('{stmt.strip()}', cond={re_match.group(2)});"

    re_patterns = [
        # !viztracer: log_var("var", var)
        (re.compile(r"(\s*)#\s*!viztracer:\s*(log_.*?\(.*\))\s*$"), line_transform),
        # a = 3  # !viztracer: log
        (re.compile(r"(.*\S.*)#\s*!viztracer:\s*log\s*$"), inline_transform),
        # !viztracer: log_var("var", var) if var > 3
        (
            re.compile(r"(\s*)#\s*!viztracer:\s*(log_.*?\(.*\))\s*if\s+(.*?)\s*$"),
            line_transform_condition,
        ),
        # a = 3  # !viztracer: log if a != 3
        (
            re.compile(r"(.*\S.*)#\s*!viztracer:\s*log\s*if\s+(.*?)\s*$"),
            inline_transform_condition,
        ),
    ]


class CodeMonkey:
    def __init__(self, file_name: str) -> None:
        self.file_name: str = file_name
        self._compile: Callable[..., Any] = compile
        self.source_processor: SourceProcessor | None = None
        self.ast_transformers: list[AstTransformer] = []

    def add_instrument(self, inst_type: InstType, inst_args: InstArgs) -> None:
        self.ast_transformers.append(AstTransformer(inst_type, inst_args))

    def add_source_processor(self) -> None:
        self.source_processor = SourceProcessor()

    def compile(
        self,
        source: Any,
        filename: Any,
        mode: str,
        flags: int = 0,
        dont_inherit: bool = False,
        optimize: int = -1,
        **kwargs: Any,
    ) -> Any:
        # Replaces builtins.compile(), returns a code object or an ast.AST
        if self.source_processor is not None:
            source = self.source_processor.process(source)
        if self.ast_transformers:
            tree = self._compile(
                source,
                filename,
                mode,
                flags | ast.PyCF_ONLY_AST,
                dont_inherit,
                optimize,
                **kwargs,
            )
            for trans in self.ast_transformers:
                trans.visit(tree)
                ast.fix_missing_locations(tree)
            return self._compile(
                tree,
                filename,
                mode,
                flags,
                dont_inherit,
                optimize,
                **kwargs,
            )

        return self._compile(
            source,
            filename,
            mode,
            flags,
            dont_inherit,
            optimize,
            **kwargs,
        )
