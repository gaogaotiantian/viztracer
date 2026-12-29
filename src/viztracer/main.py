# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

import argparse
import atexit
import base64
import io
import json
import os
import re
import signal
import sys
import threading
import time
import types
from types import CodeType
from typing import Any

from . import __version__
from .report_combine import combine_reports
from .util import (
    check_report_name,
    color_print,
    pid_exists,
    time_str_to_us,
    unique_file_name,
)
from .viztracer import VizTracer

# For all the procedures in VizUI, return a tuple as the result
# The first element bool indicates whether the procedure succeeds
# The second element is the error message if it fails.
VizProcedureResult = tuple[bool, str | None]


class VizUI:
    # What these options did is always on since 2.0
    REMOVED_OPTIONS = (
        "minimize_memory",
        "sanitize_function_name",
        "log_multiprocess",
        "log_subprocess",
        "dump_raw",
        "file_info",
    )

    def __init__(self) -> None:
        self.tracer: VizTracer | None = None
        self.parser: argparse.ArgumentParser = self.create_parser()
        self.verbose: int = 1
        self.ofile: str = "result.json"
        self.options: argparse.Namespace = argparse.Namespace()
        self.args: list[str] = []
        self.removed_rc_options: list[str] = []
        self.cwd: str = os.getcwd()

    def create_parser(self) -> argparse.ArgumentParser:
        parser = argparse.ArgumentParser(prog="python -m viztracer")
        parser.add_argument(
            "--version",
            action="version",
            version=__version__,
            help="show version of viztracer",
        )
        parser.add_argument(
            "-c",
            "--cmd_string",
            nargs="?",
            default=None,
            help="program passed in as string",
        )
        parser.add_argument(
            "--rcfile", nargs="?", default=None, help="specify rcfile for viztracer"
        )
        parser.add_argument(
            "--tracer_entries",
            nargs="?",
            type=int,
            default=1000000,
            help="size of circular buffer. How many entries can it store",
        )
        filename_group = parser.add_mutually_exclusive_group()
        filename_group.add_argument(
            "--output_file",
            "-o",
            nargs="?",
            default=None,
            help="output file path. End with .json or .gz",
        )
        filename_group.add_argument(
            "--unique_output_file",
            "-u",
            action="store_true",
            default=False,
            help="Use a unique file name for each run",
        )
        parser.add_argument(
            "--output_dir",
            nargs="?",
            default=None,
            help="directory to save the output file in, ignored if -o is an absolute path",
        )
        parser.add_argument(
            "--quiet",
            action="store_true",
            default=False,
            help="make VizTracer print less",
        )
        parser.add_argument(
            "--trace_self", action="store_true", default=False, help=argparse.SUPPRESS
        )
        parser.add_argument(
            "--plugins", nargs="*", default=[], help="specify plugins for VizTracer"
        )
        parser.add_argument(
            "--max_stack_depth",
            nargs="?",
            type=int,
            default=-1,
            help="maximum stack depth you want to trace.",
        )
        parser.add_argument(
            "--min_duration",
            default="0",
            help="minimum duration of function to log",
        )
        parser.add_argument(
            "--exclude_files",
            nargs="*",
            default=None,
            help=(
                "specify the files(directories) whose functions you don't want to trace. "
                "The functions they call are still traced. "
                "Can't be used with --include_files"
            ),
        )
        parser.add_argument(
            "--include_files",
            nargs="*",
            default=None,
            help=(
                "specify the only files(directories) whose functions you want to trace, "
                "even when other files call them. "
                "Can't be used with --exclude_files"
            ),
        )
        parser.add_argument(
            "--ignore_c_function",
            action="store_true",
            default=False,
            help="ignore all c functions including most builtin functions and libraries",
        )
        parser.add_argument(
            "--ignore_frozen",
            action="store_true",
            default=False,
            help="ignore all functions that are frozen(like import)",
        )
        parser.add_argument(
            "--log_exit",
            action="store_true",
            default=False,
            help="log functions in exit functions like atexit",
        )
        parser.add_argument(
            "--log_func_retval",
            action="store_true",
            default=False,
            help="log return value of the function in the report",
        )
        parser.add_argument(
            "--log_func_with_objprint",
            action="store_true",
            default=False,
            help="use objprint for function argument and return value",
        )
        parser.add_argument(
            "--log_print",
            action="store_true",
            default=False,
            help="replace all print() function to adding an event to the result",
        )
        parser.add_argument(
            "--log_sparse",
            action="store_true",
            default=False,
            help="log only selected functions with @log_sparse",
        )
        parser.add_argument(
            "--log_only",
            action="store_true",
            default=False,
            help="trace only the calls in selected functions with @log_only",
        )
        parser.add_argument(
            "--log_func_args",
            action="store_true",
            default=False,
            help="log all function arguments, this will introduce large overhead",
        )
        parser.add_argument(
            "--log_gc",
            action="store_true",
            default=False,
            help="log each ref cycle garbage collection as a span",
        )
        parser.add_argument(
            "--log_torch",
            action="store_true",
            default=False,
            help="log all the supported torch events together with the trace",
        )
        parser.add_argument(
            "--log_var",
            nargs="*",
            default=None,
            help="log variable with specified names",
        )
        parser.add_argument(
            "--log_number",
            nargs="*",
            default=None,
            help="log variable with specified names as a number(using VizCounter)",
        )
        parser.add_argument(
            "--log_attr",
            nargs="*",
            default=None,
            help="log attribute with specified names",
        )
        parser.add_argument(
            "--log_audit",
            nargs="*",
            default=None,
            help="log audit when audit event is raised, takes regex",
        )
        parser.add_argument(
            "--log_func_exec",
            nargs="*",
            default=None,
            help="log execution of function with specified names",
        )
        parser.add_argument(
            "--log_func_entry",
            nargs="*",
            default=None,
            help="log entry of the function with specified names",
        )
        parser.add_argument(
            "--log_exception",
            action="store_true",
            default=False,
            help="log exceptions raised by raise statements in the traced source",
        )
        parser.add_argument(
            "--report_endpoint",
            default=None,
            help="The endpoint to report the trace data to, in the format of host:port",
        )
        parser.add_argument(
            "--log_async",
            action="store_true",
            default=False,
            help="log as async format",
        )
        parser.add_argument(
            "--ignore_multiprocess",
            action="store_true",
            default=False,
            help="Do not log any process other than the main process",
        )
        parser.add_argument(
            "--magic_comment",
            action="store_true",
            default=False,
            help="Process VizTracer specific comments",
        )
        parser.add_argument(
            "--pid_suffix",
            action="store_true",
            default=False,
            help=(
                "append pid to file name. "
                "This should be used when you try to trace multi process programs. "
                "Will by default generate json files"
            ),
        )
        parser.add_argument(
            "--module", "-m", nargs="?", default=None, help="run module with VizTracer"
        )
        parser.add_argument(
            "--patch_only", action="store_true", default=False, help=argparse.SUPPRESS
        )
        parser.add_argument(
            "--compress",
            nargs="?",
            default=None,
            help="Compress a json report to a much smaller xz file",
        )
        parser.add_argument(
            "--decompress",
            nargs="?",
            default=None,
            help="Decompress an xz file made by --compress to a json report",
        )
        parser.add_argument(
            "--combine",
            nargs="*",
            default=[],
            help=(
                "combine all json reports to a single report. "
                "Specify all the json reports you want to combine. "
                "Events may be copied without validation."
            ),
        )
        parser.add_argument(
            "--align_combine",
            nargs="*",
            default=[],
            help=(
                "combine all json reports to a single report and align them from the start "
                "Specify all the json reports you want to combine"
            ),
        )
        parser.add_argument(
            "--open",
            action="store_true",
            default=False,
            help="open the report in browser after saving",
        )
        parser.add_argument(
            "--report_server",
            nargs="?",
            default=None,
            const="",
            help="start a report server to collect reports from multiple VizTracer instances",
        )
        parser.add_argument(
            "--attach",
            type=int,
            nargs="?",
            default=-1,
            help="pid of Python process to trace",
        )
        parser.add_argument(
            "--attach_installed",
            type=int,
            nargs="?",
            default=-1,
            help="pid of Python process with VizTracer installed",
        )
        parser.add_argument(
            "--uninstall",
            type=int,
            nargs="?",
            default=-1,
            help="pid of Python process with VizTracer to be uninstalled",
        )
        parser.add_argument(
            "-t",
            type=float,
            nargs="?",
            default=-1,
            help="time you want to trace the process",
        )
        return parser

    def load_config_file(self, filename: str = ".viztracerrc") -> argparse.Namespace:
        ret = argparse.Namespace()
        if os.path.exists(filename):
            import configparser

            cfg_parser = configparser.ConfigParser()
            cfg_parser.read(filename)
            if "default" not in cfg_parser:
                raise ValueError("Config file does not contain [default] section")
            self.removed_rc_options = [
                name for name in self.REMOVED_OPTIONS if name in cfg_parser["default"]
            ]
            for action in self.parser._actions:
                if hasattr(action, "dest") and action.dest in cfg_parser["default"]:
                    convert = action.type if action.type is not None else str
                    if not callable(convert):
                        # This only happens when action.type is not None but not a callable
                        # This should not happen in normal case
                        raise ValueError(
                            f"Invalid action type {action.type}"
                        )  # pragma: no cover
                    if action.nargs == 0:
                        try:
                            enabled = cfg_parser["default"].getboolean(action.dest)
                        except ValueError:
                            raise ValueError(
                                f"{action.dest} in {filename} should be a boolean, "
                                f"got {cfg_parser['default'][action.dest]!r}"
                            ) from None
                        if enabled:
                            setattr(ret, action.dest, action.const)
                    elif action.nargs is None or action.nargs == "?":
                        if action.type is bool:  # pragma: no cover
                            # VizTracer does not have any option that belongs to this case
                            # store_true/store_false has nargs == 0, this only happens
                            # when it's a store, but with type == bool
                            setattr(
                                ret,
                                action.dest,
                                cfg_parser["default"].getboolean(action.dest),
                            )
                        else:
                            setattr(
                                ret,
                                action.dest,
                                convert(cfg_parser["default"][action.dest]),
                            )
                    else:
                        setattr(
                            ret,
                            action.dest,
                            [
                                convert(val)
                                for val in cfg_parser["default"][action.dest]
                                .strip()
                                .split()
                            ],
                        )
        else:
            if filename != ".viztracerrc":
                # User specified name, raise error
                raise FileNotFoundError(f"{filename} does not exist")
        return ret

    def parse(self, argv: list[str]) -> VizProcedureResult:
        # If -- or --run exists, all the commands after --/--run are the commands we need to run
        # We need to filter those out, they might conflict with our arguments
        idx: int | None = None
        if "--" in argv[1:]:
            idx = argv.index("--")
        elif "--run" in argv[1:]:
            idx = argv.index("--run")

        for name in self.REMOVED_OPTIONS:
            if f"--{name}" in argv[1:idx]:
                return False, (
                    f"--{name} was removed in 2.0. What it did is always on now, "
                    "so you can just drop it. If it's an option of your program, "
                    "put -- before the program"
                )

        rcfile_parser = argparse.ArgumentParser(add_help=False)
        rcfile_parser.add_argument("--rcfile", nargs="?", default=".viztracerrc")
        rc_options, _ = rcfile_parser.parse_known_args(argv[1:])
        default_namespace = self.load_config_file(rc_options.rcfile)

        if idx is not None:
            options, command = (
                self.parser.parse_args(argv[1:idx], namespace=default_namespace),
                argv[idx + 1 :],
            )
            self.args = argv[1:idx]
        else:
            options, command = self.parser.parse_known_args(
                argv[1:], namespace=default_namespace
            )
            self.args = [elem for elem in argv[1:] if elem not in command]

        if options.quiet:
            self.verbose = 0

        # The process that starts a report server reads the server's output
        if self.verbose > 0 and options.report_server is None:
            for name in self.removed_rc_options:
                color_print(
                    "WARNING",
                    f"{name} in {rc_options.rcfile} was removed in 2.0. "
                    "What it did is always on now, so you can just drop it.",
                )

        if options.unique_output_file:
            exec_name = "python"
            if options.module:
                exec_name = options.module
            elif command:
                exec_name = command[0]
            self.ofile = unique_file_name(exec_name)
        if options.output_file:
            if not options.compress:
                try:
                    check_report_name(options.output_file)
                except ValueError as e:
                    return False, str(e)
            self.ofile = options.output_file
        elif options.pid_suffix:
            self.ofile = "result.json"

        if options.output_dir:
            if not os.path.exists(options.output_dir):
                os.mkdir(options.output_dir)
            self.ofile = os.path.join(options.output_dir, self.ofile)

        try:
            min_duration = time_str_to_us(options.min_duration)
        except ValueError:
            return (
                False,
                f"Can't convert {options.min_duration} to time. Format should be 0.3ms or 13us",
            )

        if options.log_torch:
            try:
                import torch  # type: ignore  # noqa: F401
            except ImportError:
                return False, "torch is not installed"

        if options.report_server is not None:
            configs = []
            if "|" in options.report_server:
                endpoint, config_str = options.report_server.split("|")
                if config_str:
                    configs = config_str.split(",")
            else:
                endpoint = options.report_server

            if endpoint and ":" not in endpoint:
                return False, "report_server endpoint should be in host:port format"

            for config in configs:
                if config != "append_newline" and not re.fullmatch(
                    r"parent_pid=\d+", config
                ):
                    return False, f"Unknown report_server config: {config}"

        self.options, self.command = options, command
        self.init_kwargs = {
            "tracer_entries": options.tracer_entries,
            "verbose": self.verbose,
            "output_file": self.ofile,
            "max_stack_depth": options.max_stack_depth,
            "exclude_files": options.exclude_files,
            "include_files": options.include_files,
            "ignore_c_function": options.ignore_c_function,
            "ignore_frozen": options.ignore_frozen,
            "ignore_multiprocess": options.ignore_multiprocess,
            "log_func_retval": options.log_func_retval,
            "log_func_args": options.log_func_args,
            "log_func_with_objprint": options.log_func_with_objprint,
            "log_print": options.log_print,
            "log_gc": options.log_gc,
            "log_sparse": options.log_sparse,
            "log_only": options.log_only,
            "log_async": options.log_async,
            "log_audit": options.log_audit,
            "log_torch": options.log_torch,
            "pid_suffix": options.pid_suffix,
            "register_global": True,
            "report_endpoint": options.report_endpoint,
            "plugins": options.plugins,
            "trace_self": options.trace_self,
            "min_duration": min_duration,
            "process_name": None,
        }
        # VizTracer only takes these before the program starts
        self.early_kwargs = {
            "log_var": options.log_var,
            "log_number": options.log_number,
            "log_attr": options.log_attr,
            "log_func_exec": options.log_func_exec,
            "log_func_entry": options.log_func_entry,
            "log_exception": options.log_exception,
            "magic_comment": options.magic_comment,
            "log_exit": options.log_exit,
        }

        return True, None

    def search_file(self, file_name: str) -> str | None:
        if os.path.isfile(file_name):
            return file_name

        # search file in $PATH
        if "PATH" in os.environ:
            if sys.platform in ["linux", "linux2", "darwin"]:
                path_sep = ":"
            elif sys.platform in ["win32"]:
                path_sep = ";"
            else:  # pragma: no cover
                return None

            for dir_name in os.environ["PATH"].split(path_sep):
                candidate = os.path.join(dir_name, file_name)
                if os.path.isfile(candidate):
                    return candidate

        return None

    def run(self) -> VizProcedureResult:
        if self.options.attach > 0:
            return self.attach()
        elif self.options.attach_installed > 0:
            return self.attach_installed()
        elif self.options.uninstall > 0:
            return self.uninstall()
        elif self.options.report_server is not None:
            return self.run_report_server()
        elif self.options.cmd_string is not None:
            return self.run_string()
        elif self.options.module is not None:
            return self.run_module()
        elif self.command:
            return self.run_command()
        elif self.options.compress:
            return self.run_compress()
        elif self.options.decompress:
            return self.run_decompress()
        elif self.options.combine:
            return self.run_combine(files=self.options.combine)
        elif self.options.align_combine:
            return self.run_combine(files=self.options.align_combine, align=True)
        else:
            self.parser.print_help()
            return True, None

    def run_report_server(self) -> VizProcedureResult:
        from .report_server import ReportServer

        server = ReportServer(
            output_file=self.ofile,
            verbose=self.verbose,
            endpoint=self.options.report_server,
        )
        try:
            server.run()
        except OSError as exc:
            return False, f"Report server failed: {exc}"
        return True, None

    def run_code(
        self, source: str | bytes, filename: str, global_dict: dict[str, Any]
    ) -> VizProcedureResult:
        options = self.options
        self.parent_pid = os.getpid()

        if options.report_endpoint is not None:
            if options.cmd_string is not None:
                self.init_kwargs["process_name"] = "python -c"
            else:
                self.init_kwargs["process_name"] = sys.argv[0]

        # Don't run the program if we can't save its trace. With a report
        # endpoint, the report server writes the report.
        if (
            options.report_endpoint is None
            and os.getenv("VIZTRACER_REPORT_SERVER_ENDPOINT") is None
            and not options.patch_only
            and (err_msg := self.check_output_file(self.ofile)) is not None
        ):
            return False, err_msg

        tracer = VizTracer(**self.init_kwargs, **self.early_kwargs, _early=True)
        # The tracer instruments the code compiled after it's created
        code = compile(source, filename, "exec")

        if options.patch_only:
            from .patch import install_all_hooks

            install_all_hooks(tracer)
            exec(code, global_dict)
            return True, None

        self.tracer = tracer
        tracer.register_exit()
        tracer.start()

        exec(code, global_dict)

        if not options.log_exit:
            tracer.stop(stop_option="flush_as_finish")

        return True, None

    @staticmethod
    def check_output_file(output_file: str) -> str | None:
        output_file = os.path.abspath(output_file)
        if os.path.isdir(output_file):
            return f"Can't write the report to {output_file}, it's a directory"
        # The directories that don't exist yet are created when saving
        directory = os.path.dirname(output_file)
        while not os.path.isdir(directory):
            # A missing Windows drive is its own parent
            if os.path.exists(directory) or directory == os.path.dirname(directory):
                return f"Can't write the report to {output_file}, {directory} is not a directory"
            directory = os.path.dirname(directory)
        # The report server also writes temporary files in the directory
        if not os.access(directory, os.W_OK | os.X_OK) or (
            os.path.exists(output_file) and not os.access(output_file, os.W_OK)
        ):
            return f"Can't write the report to {output_file}, permission denied"
        return None

    def _set_sys_path(self, path: str) -> None:
        # Replace the entry python added for viztracer itself, so call this before
        # __main__ is replaced. With safe_path, python only adds an entry when
        # viztracer runs from an archive, like pip's Windows launcher.
        if not sys.flags.safe_path:
            sys.path[0] = path
        elif getattr(sys.modules["__main__"], "__file__", None) == os.path.join(
            sys.path[0], "__main__.py"
        ):
            del sys.path[0]

    def run_module(self) -> VizProcedureResult:
        import runpy

        code = "run_module(modname, run_name='__main__', alter_sys=True)"
        global_dict = {
            "run_module": runpy.run_module,
            "modname": self.options.module,
        }
        self._set_sys_path(os.getcwd())
        sys.argv = [self.options.module] + self.command[:]
        return self.run_code(code, "<string>", global_dict)

    def run_string(self) -> VizProcedureResult:
        cmd_string = self.options.cmd_string
        self._set_sys_path("")
        main_mod = types.ModuleType("__main__")
        setattr(main_mod, "__builtins__", globals()["__builtins__"])

        # __mp_main__ should be a duplicate of __main__ for pickle
        sys.modules["__main__"] = sys.modules["__mp_main__"] = main_mod
        sys.argv = ["-c"] + self.command[:]
        return self.run_code(cmd_string, "<string>", main_mod.__dict__)

    def run_command(self) -> VizProcedureResult:
        command = self.command
        options = self.options
        file_name = command[0]
        search_result = self.search_file(file_name)
        if not search_result:
            return False, f"No such file as {file_name}"
        if file_name.endswith(".json"):
            return (
                False,
                f'viztracer can\'t run json file, did you mean "vizviewer {file_name}"?',
            )
        file_name = search_result

        with io.open_code(file_name) as f:
            code_string = f.read()

        # CPython resolves script symlinks on Unix, but not on Windows.
        script_path = (
            os.path.abspath(file_name)
            if sys.platform == "win32"
            else os.path.realpath(file_name)
        )
        self._set_sys_path(os.path.dirname(script_path))

        main_mod = types.ModuleType("__main__")
        setattr(main_mod, "__file__", os.path.abspath(file_name))
        setattr(main_mod, "__builtins__", globals()["__builtins__"])

        # __mp_main__ should be a duplicate of __main__ for pickle
        sys.modules["__main__"] = sys.modules["__mp_main__"] = main_mod
        sys.argv = command[:]
        return self.run_code(code_string, os.path.abspath(file_name), main_mod.__dict__)

    def run_compress(self) -> VizProcedureResult:
        file_to_compress = self.options.compress
        if not file_to_compress or not os.path.exists(file_to_compress):
            return False, f"Unable to find file {file_to_compress}"

        if not file_to_compress.endswith(".json"):
            return False, "Only support compressing json report"

        if not self.options.output_file:
            output_file = "result.xz"
        else:
            output_file = self.options.output_file

        with open(file_to_compress, encoding="utf-8") as f:
            import lzma

            data = json.load(f)
            with lzma.open(output_file, "wt", encoding="utf-8") as cf:
                json.dump(data, cf)

        return True, None

    def run_decompress(self) -> VizProcedureResult:
        file_to_decompress = self.options.decompress
        if not file_to_decompress or not os.path.exists(file_to_decompress):
            return False, f"Unable to find file {file_to_decompress}"

        if not self.options.output_file:
            output_file = "result.json"
        else:
            output_file = self.options.output_file

        import lzma

        try:
            with lzma.open(file_to_decompress, "rt", encoding="utf-8") as cf:
                data = json.load(cf)
        except (lzma.LZMAError, EOFError, ValueError) as e:
            if file_to_decompress.endswith(".cvf"):
                return False, (
                    f"Unable to decompress {file_to_decompress}: 2.0 can't read the "
                    ".cvf files made by viztracer 1.x. Convert it to json with "
                    '`viztracer --decompress` from 1.x (pip install "viztracer<2")'
                )
            return False, f"Unable to decompress {file_to_decompress}: {e}"

        with open(output_file, "w", encoding="utf-8") as f:
            json.dump(data, f)

        return True, None

    def run_combine(self, files: list[str], align: bool = False) -> VizProcedureResult:
        combine_reports(
            files, self.options.output_file or "result.json", align, self.verbose
        )

        return True, None

    def _check_attach_availability(self) -> tuple[bool, str | None]:
        if sys.platform == "win32":
            return False, "VizTracer does not support this feature on Windows"

        if sys.platform == "darwin":
            return False, "VizTracer does not support this feature on macOS"

        return True, None

    def attach(self) -> VizProcedureResult:
        from .attach_process.add_code_to_python_process import (  # type: ignore
            run_python_code,
        )

        if names := [name for name, value in self.early_kwargs.items() if value]:
            return (
                False,
                f"Can't attach with {', '.join(names)}, the program already started",
            )

        pid = self.options.attach
        interval = self.options.t

        success, err_msg = self._check_attach_availability()

        if not success:
            return False, err_msg

        if not pid_exists(pid):
            return False, f"pid {pid} does not exist!"

        # If we are doing attach, we need to clean init_kwargs first
        self.init_kwargs.update(
            {
                "output_file": os.path.abspath(self.ofile),
                "pid_suffix": False,
                "file_info": True,
                "register_global": True,
                "verbose": 1 if self.verbose != 0 else 0,
            }
        )
        b64s = base64.urlsafe_b64encode(
            json.dumps(self.init_kwargs).encode("ascii")
        ).decode("ascii")
        start_code = (
            f'import viztracer.attach; viztracer.attach.start_attach(\\"{b64s}\\")'
        )
        stop_code = "viztracer.attach.stop_attach()"
        (
            retcode,
            _,
            _,
        ) = run_python_code(pid, start_code)
        if retcode != 0:  # pragma: no cover
            return False, f"Failed to inject code [err {retcode}]"

        self._wait_attach(interval)

        retcode, _, _ = run_python_code(pid, stop_code)
        if retcode != 0:  # pragma: no cover
            return False, f"Failed to inject code [err {retcode}]"

        print("Use the following command to open the report:")
        color_print("OKGREEN", f"vizviewer {self.init_kwargs['output_file']}")

        return True, None

    def uninstall(self) -> VizProcedureResult:
        from .attach_process.add_code_to_python_process import (  # type: ignore
            run_python_code,
        )

        pid = self.options.uninstall

        success, err_msg = self._check_attach_availability()

        if not success:
            return False, err_msg

        if not pid_exists(pid):
            return False, f"pid {pid} does not exist!"

        stop_code = "import viztracer.attach; viztracer.attach.uninstall_attach()"

        retcode, _, _ = run_python_code(pid, stop_code)
        if retcode != 0:  # pragma: no cover
            return False, f"Failed to inject code [err {retcode}]"

        return True, None

    def attach_installed(self) -> VizProcedureResult:
        success, err_msg = self._check_attach_availability()

        if not success:
            return False, err_msg

        pid = self.options.attach_installed
        interval = self.options.t
        try:
            os.kill(pid, signal.SIGUSR1)
        except OSError:
            return False, f"pid {pid} does not exist"

        self._wait_attach(interval)

        try:
            os.kill(pid, signal.SIGUSR2)
        except OSError:  # pragma: no cover
            return False, f"pid {pid} already finished"

        return True, None

    def _wait_attach(self, interval: float) -> None:
        # interval == 0 means waiting for CTRL+C
        try:
            if interval > 0:
                print(f"Attach success, collect trace after {interval}s", flush=True)
                time.sleep(interval)
            else:
                print(
                    "Attach success, press CTRL+C to stop and save report", flush=True
                )
                while True:
                    time.sleep(0.1)
        except KeyboardInterrupt:
            pass


def main() -> None:
    ui = VizUI()
    success, err_msg = ui.parse(sys.argv)
    if not success:
        print(err_msg)
        sys.exit(1)
    try:
        success, err_msg = ui.run()
        if not success:
            print(err_msg)
            sys.exit(1)
    finally:
        # Like Python's shutdown, run threading atexits before regular atexits.
        # Otherwise multiprocessing can join ProcessPoolExecutor workers
        # before concurrent.futures tells them to stop (issue #141).
        for atexit_call in reversed(threading._threading_atexits):  # type: ignore
            atexit_call()
        threading._threading_atexits = []  # type: ignore
        # The tracer saves the trace in an atexit callback, see register_exit().
        # Run them here because the tracer ignores calls under viztracer's own
        # functions, and --log_exit should trace the atexit callbacks.
        atexit._run_exitfuncs()
        # An os.fork() child of the script returns here too
        # Coverage saves its data in atexit._run_exitfuncs() too
        if (
            ui.tracer is not None
            and ui.tracer.exit_save_failed
            and os.getpid() == ui.parent_pid
        ):  # pragma: no cover
            # Fail if the trace is lost, unless the program already failed
            exc = sys.exception()
            if exc is None or (
                isinstance(exc, SystemExit)
                and (exc.code is None or (isinstance(exc.code, int) and exc.code == 0))
            ):
                sys.exit(1)
        if (
            ui.tracer is not None and ui.options.open and os.getpid() == ui.parent_pid
        ):  # pragma: no cover
            import subprocess

            subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "viztracer.viewer",
                    "--once",
                    os.path.abspath(ui.ofile),
                ]
            )
