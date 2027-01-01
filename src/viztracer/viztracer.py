# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

import atexit
import builtins
import contextlib
import functools
import gc
import inspect
import io
import json
import multiprocessing.util
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import warnings
import weakref
from types import FrameType, TracebackType
from typing import (
    TYPE_CHECKING,
    Any,
    BinaryIO,
    Callable,
    Concatenate,
    Literal,
    ParamSpec,
    Self,
    Sequence,
    TypeVar,
    cast,
)

from viztracer.snaptrace import Tracer

from . import __version__
from .code_monkey import CodeMonkey, InstType
from .patch import (
    HookManager,
    install_all_hooks,
    uninstall_all_hooks,
    unpatch_multiprocessing_pool,
)
from .report_server import SYNC_MARKER, ReportServer
from .report_writer import EventWriter, Functions, ReportWriter, Trailer
from .util import (
    check_report_name,
    frame_stack_has_func,
    print_report_messages,
    safe_print,
    same_line_print,
)
from .vizevent import VizEvent
from .vizplugin import VizPluginBase, VizPluginManager

if TYPE_CHECKING:
    # Only in the stub of the C module
    from viztracer.snaptrace import DumpResult  # pragma: no cover

# How many seconds flush() waits for the report server to accept data. The server
# can be busy with the other processes, or with a connection it verifies
FLUSH_TIMEOUT = 30

_P = ParamSpec("_P")
_R = TypeVar("_R")


# This is the interface of the package. Almost all user should use this
# class for the functions
class VizTracer(Tracer):
    @staticmethod
    def _control(
        method: Callable[Concatenate["VizTracer", _P], _R],
    ) -> Callable[Concatenate["VizTracer", _P], _R]:
        # A method that controls the tracer, see Tracer._control_enter()
        @functools.wraps(method)
        def wrapper(self: "VizTracer", *args: _P.args, **kwargs: _P.kwargs) -> _R:
            self._control_enter()
            try:
                return method(self, *args, **kwargs)
            finally:
                self._control_exit()

        return wrapper

    _log_state = threading.local()

    @staticmethod
    def _no_reentry(
        method: Callable[Concatenate["VizTracer", _P], None],
    ) -> Callable[Concatenate["VizTracer", _P], None]:
        # Logging a value can run an instrumented __repr__, which must not log
        @functools.wraps(method)
        def wrapper(self: "VizTracer", *args: _P.args, **kwargs: _P.kwargs) -> None:
            if getattr(self._log_state, "active", False):
                return
            self._log_state.active = True
            try:
                method(self, *args, **kwargs)
            finally:
                self._log_state.active = False

        return wrapper

    def __init__(
        self,
        tracer_entries: int = 1000000,
        *,
        verbose: int = 1,
        max_stack_depth: int = -1,
        include_files: list[str] | None = None,
        exclude_files: list[str] | None = None,
        ignore_c_function: bool = False,
        ignore_frozen: bool = False,
        log_func_retval: bool = False,
        log_func_args: bool = False,
        log_func_repr: Callable[[Any], str] | None = None,
        log_func_with_objprint: bool = False,
        log_print: bool = False,
        log_gc: bool = False,
        log_sparse: bool = False,
        log_only: bool = False,
        log_async: bool = False,
        log_torch: bool = False,
        log_audit: Sequence[str] | None = None,
        log_var: list[str] | None = None,
        log_number: list[str] | None = None,
        log_attr: list[str] | None = None,
        log_func_exec: list[str] | None = None,
        log_func_entry: list[str] | None = None,
        log_exception: bool = False,
        magic_comment: bool = False,
        log_exit: bool = False,
        ignore_multiprocess: bool = True,
        pid_suffix: bool = False,
        file_info: bool = True,
        register_global: bool = True,
        report_endpoint: str | None = None,
        trace_self: bool = False,
        min_duration: float = 0,
        stream_interval: float = 0,
        process_name: str | None = None,
        output_file: str = "result.json",
        plugins: Sequence[VizPluginBase | str] | None = None,
        _early: bool = False,
    ) -> None:
        super().__init__(tracer_entries)

        # Options that only work if they're set before the traced program
        # starts. The viztracer command and traced child processes create the
        # tracer with _early=True. There are no attributes for them, log_var()
        # is a method.
        self._early_options: dict[str, Any] = {
            "log_var": log_var,
            "log_number": log_number,
            "log_attr": log_attr,
            "log_func_exec": log_func_exec,
            "log_func_entry": log_func_entry,
            "log_exception": log_exception,
            "magic_comment": magic_comment,
            # Only the viztracer command runs the exit functions under the tracer
            "log_exit": log_exit,
        }
        if not _early and (
            names := [name for name, value in self._early_options.items() if value]
        ):
            raise ValueError(
                f"{', '.join(names)} can only be set with the viztracer command"
            )

        # Members of C Tracer object
        self.verbose = verbose
        self.max_stack_depth = max_stack_depth
        self.ignore_c_function = ignore_c_function
        self.ignore_frozen = ignore_frozen
        self.log_func_args = log_func_args
        self.log_func_retval = log_func_retval
        self.log_async = log_async
        if log_only and log_sparse:
            raise ValueError("log_only and log_sparse can't be both set")
        self.log_only = log_only
        self._gc_finalizer: weakref.finalize[[], "VizTracer"] | None = None
        self.log_gc = log_gc
        self.log_print = log_print
        self.trace_self = trace_self
        self.lib_file_path = os.path.dirname(sys._getframe().f_code.co_filename)
        self.min_duration = min_duration
        self.stream_interval = stream_interval

        self.include_files = self._normalize_paths(include_files)
        self.exclude_files = self._normalize_paths(exclude_files)

        # Members of VizTracer object
        # Check before the hooks are installed
        self.output_file = output_file
        self.process_name = process_name
        # The pid and process name the child process keeps across fork_save()
        self._fixed_pid = 0
        self._fixed_process_name: str | None = None
        self.pid_suffix = pid_suffix
        self.file_info = file_info
        self.log_sparse = log_sparse
        self.log_audit = log_audit
        self.log_torch = log_torch
        self.ignore_multiprocess = ignore_multiprocess
        # torch.profiler.profile, while log_torch is tracing
        self.torch_profile: Any = None
        # (epoch_ns, base_time_ns) samples taken when torch profiler starts and stops
        self.torch_base_times: list[tuple[int, int]] = []
        self.system_print = builtins.print

        # Members for the collected data
        self.enable = False
        # start() was called without a matching stop(), the tracer itself is
        # only enabled outside of log_sparse
        self._started = False
        # save() wrote a report already
        self._saved = False
        self.tracer_entries = tracer_entries
        self.data: dict[str, Any] = {}
        self.total_entries = 0
        # The start of the garbage collection that's running
        self._gc_start: float | None = None

        self.report_socket: socket.socket | None = None
        self.report_socket_file: io.BufferedRWPair | None = None
        self.report_server_process: subprocess.Popen[bytes] | None = None
        self.report_endpoint = report_endpoint
        if self.report_endpoint is None:
            if (endpoint := os.getenv("VIZTRACER_REPORT_SERVER_ENDPOINT")) is not None:
                self.report_endpoint = endpoint

        # Held while sending to the report server, see _get_flush_lock()
        self._flush_lock = threading.RLock()
        self._flush_lock_pid = os.getpid()
        # The thread with the lock is in flush() or save(). If they are set when
        # it takes the lock again, a signal handler interrupted it
        self._flushing = False
        self._saving = False
        # The events that flush() took from the buffer and has not put in a
        # chunk yet
        self._taken: list[tuple[io.BytesIO, DumpResult]] = []
        # The thread that takes events from the buffer in flush()
        self._flush_taking_thread: int | None = None
        # The connection broke during a flush(), so there is nothing to save
        self._stream_lost = False
        self._sigterm_deferred = False
        self._reset_stream()

        self._exiting = False
        self._sigterm_received = False
        # exit_routine() can't raise. It tells the CLI that the report this
        # process writes is lost, a traced child keeps its exit code.
        self.exit_save_failed = False
        self._exit_finalizer: multiprocessing.util.Finalize | None = None
        if register_global:
            self.register_global()

        self.cwd = os.getcwd()

        self.log_func_with_objprint = log_func_with_objprint
        if log_func_with_objprint:
            import objprint  # type: ignore

            if log_func_repr:
                raise ValueError(
                    "log_func_repr and log_func_with_objprint can't be both set"
                )
            log_func_repr = objprint.objstr
        self.log_func_repr = log_func_repr

        # See set_afterfork(), called as callback(tracer, *args, **kwargs)
        self._afterfork_cb: Callable[..., Any] | None = None
        self._afterfork_args: tuple[Any, ...] = tuple()
        self._afterfork_kwargs: dict[str, Any] = {}

        # load in plugins
        self.plugins = plugins
        self._plugin_manager = VizPluginManager(plugins)

        if log_torch:
            # To generate an import error if torch is not installed
            import torch  # type: ignore  # noqa: F401

        self._pycache_dir: str | None = None
        if _early:
            self._instrument_compile()

    def _instrument_compile(self) -> None:
        options = self._early_options
        monkey = CodeMonkey("")
        if options["magic_comment"]:
            monkey.add_source_processor()
        inst_types: tuple[tuple[InstType, str], ...] = (
            ("log_var", "varnames"),
            ("log_number", "varnames"),
            ("log_attr", "varnames"),
            ("log_func_exec", "funcnames"),
            ("log_func_entry", "funcnames"),
        )
        for inst_type, names_key in inst_types:
            if names := options[inst_type]:
                monkey.add_instrument(inst_type, {names_key: names})
        if options["log_exception"]:
            monkey.add_instrument("log_exception", {})
        if monkey.source_processor is None and not monkey.ast_transformers:
            return

        # Instrument every module compiled from now on, the program and the
        # modules it imports
        builtins.compile = monkey.compile  # type: ignore
        # Bypass the bytecode cache. A later run without viztracer would fail
        # on cached instrumented bytecode, and cached modules wouldn't be
        # instrumented. py_compile and compileall ignore dont_write_bytecode,
        # but they write to the empty pycache_prefix, which nothing reads.
        sys.dont_write_bytecode = True
        self._pycache_dir = tempfile.mkdtemp(prefix="viztracer_pycache_")
        self._pycache_pid = os.getpid()
        sys.pycache_prefix = self._pycache_dir
        atexit.register(self._remove_pycache_dir)

    def _remove_pycache_dir(self) -> None:
        # Forked children inherit the dir, only the process that made it removes it
        if self._pycache_dir is not None and os.getpid() == self._pycache_pid:
            shutil.rmtree(self._pycache_dir, ignore_errors=True)

    def __del__(self) -> None:
        # __init__ may have raised before setting these attributes
        if (
            report_socket_file := getattr(self, "report_socket_file", None)
        ) is not None:
            report_socket_file.close()

        if hasattr(self, "report_server_process"):
            self.clean_report_server_process()

        # Keep the hooks of another tracer. The weakref to self may be dead here
        if not getattr(self, "ignore_multiprocess", True) and (
            HookManager().tracer in (None, self)
        ):
            uninstall_all_hooks()

    def get_args(self) -> list[str]:
        args = []
        signature = inspect.signature(VizTracer)
        for name, param in signature.parameters.items():
            if name in ("process_name", "_early"):
                continue
            if name in self._early_options:
                attr = self._early_options[name]
            else:
                attr = getattr(self, name)
            if attr != param.default:
                if name == "verbose" and attr == 0:
                    args.append("--quiet")
                    continue

                if name == "log_audit" and attr == []:
                    # An empty list means "log all audit events"
                    args.append("--log_audit")
                    continue

                if name == "min_duration":
                    # The CLI takes microseconds in fixed-point, it doesn't
                    # parse scientific notation
                    args.append(f"--{name}")
                    args.append(format(attr, "f"))
                    continue

                if isinstance(attr, bool):
                    if attr:
                        args.append(f"--{name}")
                elif isinstance(attr, (int, float, str)):
                    args.append(f"--{name}")
                    args.append(str(attr))
                elif (
                    isinstance(attr, list)
                    and attr
                    and all(isinstance(i, (int, str)) for i in attr)
                ):
                    args.append(f"--{name}")
                    for item in attr:
                        args.append(str(item))
        return args

    @property
    def pid_suffix(self) -> bool:
        return self.__pid_suffix

    @pid_suffix.setter
    def pid_suffix(self, pid_suffix: bool) -> None:
        if type(pid_suffix) is bool:
            self.__pid_suffix = pid_suffix
        else:
            raise ValueError(f"pid_suffix needs to be a boolean, not {pid_suffix}")

    @property
    def output_file(self) -> str:
        return self.__output_file

    @output_file.setter
    def output_file(self, output_file: str) -> None:
        check_report_name(output_file)
        self.__output_file = output_file

    @staticmethod
    def _normalize_paths(paths: list[str] | None) -> list[str] | None:
        """
        Convert include_files/exclude_files entries to absolute paths that the
        tracer can match against code filenames by string prefix. Directories
        get a trailing separator so "pkg" does not match "pkgextra/mod.py".

        With cwd /proj, where /proj/src is a directory:
            "./src"        -> "/proj/src/"     (existing directory)
            "build/"       -> "/proj/build/"   (trailing separator, may not exist)
            "main.py"      -> "/proj/main.py"  (file)
            "/abs/pkg.py"  -> "/abs/pkg.py"    (already absolute)
        """
        if paths is None:
            return None
        ret = []
        for path in paths:
            abspath = os.path.abspath(path)
            if path.endswith(("/", os.sep)) or os.path.isdir(abspath):
                abspath = os.path.join(abspath, "")
            ret.append(abspath)
        return ret

    @property
    def init_kwargs(self) -> dict[str, Any]:
        return {
            "tracer_entries": self.tracer_entries,
            "verbose": self.verbose,
            "output_file": self.output_file,
            "max_stack_depth": self.max_stack_depth,
            "exclude_files": self.exclude_files,
            "include_files": self.include_files,
            "ignore_c_function": self.ignore_c_function,
            "ignore_frozen": self.ignore_frozen,
            "log_func_retval": self.log_func_retval,
            "log_func_args": self.log_func_args,
            "log_print": self.log_print,
            "log_gc": self.log_gc,
            "log_sparse": self.log_sparse,
            "log_only": self.log_only,
            "log_async": self.log_async,
            "log_audit": self.log_audit,
            "log_torch": self.log_torch,
            "pid_suffix": self.pid_suffix,
            "ignore_multiprocess": self.ignore_multiprocess,
            "min_duration": self.min_duration,
            "stream_interval": self.stream_interval,
            "report_endpoint": self.report_endpoint,
            **self._early_options,
        }

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(
        self,
        type: type[BaseException] | None,
        value: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        try:
            self.stop()
            self.save()
        finally:
            self.terminate()
            if get_tracer() is self:
                builtins.__dict__.pop("__viz_tracer__", None)

    def connect_report_server(self) -> bool:
        assert self.report_endpoint is not None
        if (old_socket_file := self.report_socket_file) is not None:
            self.report_socket_file = None
            try:
                old_socket_file.close()
            except Exception:  # pragma: no cover
                pass
        try:
            # See ReportServer.endpoint
            addr, port, *key_file = self.report_endpoint.split(":")
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                # Don't inherit socket.setdefaulttimeout() from the traced program
                sock.settimeout(None)
                sock.connect((addr, int(port)))
                if key_file:
                    with open(bytes.fromhex(key_file[0]), "rb") as f:
                        sock.sendall(f.read())
                self.report_socket = sock
                self.report_socket_file = sock.makefile("rwb")
            # The server's ack confirms the server accepted us
            if not self.report_socket_file.readline():
                raise ConnectionResetError("the report server closed the connection")
            if self._connection_pid != os.getpid():
                # A forked child, they are the parent's
                self._taken = []
                self._flush_taking_thread = None
                self._flushing = self._saving = False
            self._reset_stream()
            self._stream_lost = False
        except (OSError, ValueError) as e:
            # Tracing should never prevent the program from running. The report
            # server could be gone, e.g. the parent process already finished.
            if self.report_socket_file is not None:
                self.report_socket_file.close()
                self.report_socket_file = None
            # Not print(), which could be overloaded by log_print in a forked child.
            # A broken stderr should not stop the program either.
            with contextlib.suppress(OSError):
                sys.stderr.write(
                    f"viztracer: failed to connect to the report server at "
                    f"{self.report_endpoint} ({e}). Running without tracing.\n"
                )
            return False
        return True

    def _reset_stream(self) -> None:
        # The state of flush() for a new connection. A process forked without
        # our hooks inherits the connection, but it must not send to it
        self._connection_pid = os.getpid()
        # The chunk that is being sent, and the sizes of what was sent of it
        self._chunk: tuple[memoryview, list[int]] | None = None
        # The functions in the previous chunks
        self._sent_functions: Functions = {}
        # The sizes of the SYNC_MARKERs we sent, and the server's replies to them
        self._sent_syncs: list[int] = []
        self._sync_replies: list[bytes] = []

    def clean_report_server_process(self) -> None:
        if self.report_server_process is None:
            return
        self.report_server_process.terminate()
        self.report_server_process.wait()
        for file in (
            self.report_server_process.stdout,
            self.report_server_process.stderr,
        ):
            if file is not None:
                # The traced program may have closed it
                with contextlib.suppress(OSError):
                    file.close()
        self.report_server_process = None
        self.report_endpoint = None

    def register_global(self) -> None:
        builtins.__dict__["__viz_tracer__"] = self

    def install(self) -> None:
        if sys.platform in ("win32", "darwin"):
            print("remote install is not supported on this platform!")
            sys.exit(1)

        def signal_start(signum: int, frame: FrameType | None) -> None:
            self.start()

        def signal_stop(signum: int, frame: FrameType | None) -> None:
            self.stop()
            self.save()

        signal.signal(signal.SIGUSR1, signal_start)
        signal.signal(signal.SIGUSR2, signal_stop)

    def log_instant(
        self,
        name: str,
        args: Any = None,
        scope: Literal["g", "p", "t"] = "t",
        cond: bool = True,
    ) -> None:
        if cond:
            self.add_instant(name, args=args, scope=scope)

    @_no_reentry
    def log_var(self, name: str, var: Any, cond: bool = True) -> None:
        if cond:
            if isinstance(var, (float, int)):
                self.add_counter(name, {"value": var})
            else:
                import objprint  # type: ignore

                self.add_instant(
                    name, args={"object": objprint.objstr(var, color=False)}, scope="t"
                )

    def log_event(self, event_name: str) -> VizEvent:
        call_frame = sys._getframe(1)
        return VizEvent(
            self, event_name, call_frame.f_code.co_filename, call_frame.f_lineno
        )

    def shield_ignore(
        self, func: Callable[_P, _R], *args: _P.args, **kwargs: _P.kwargs
    ) -> _R:
        prev_ignore_stack = None
        try:
            prev_ignore_stack = self.setignorestackcounter(0)
            return func(*args, **kwargs)
        finally:
            if prev_ignore_stack is not None:
                self.setignorestackcounter(prev_ignore_stack)

    def set_afterfork(
        self,
        callback: Callable[Concatenate["VizTracer", _P], Any],
        *args: _P.args,
        **kwargs: _P.kwargs,
    ) -> None:
        # The forked child calls callback(tracer, *args, **kwargs)
        self._afterfork_cb = callback
        self._afterfork_args = args
        self._afterfork_kwargs = kwargs

    def _take_over(self) -> None:
        # Replace the tracer of a traced child process if both report to the
        # same server
        active = HookManager().tracer
        if (
            active is None
            or not active._started
            or active._exit_finalizer is None  # Not a traced child process
            or active.report_server_process is not None
            or active.report_endpoint is None
            or active.report_endpoint != self.report_endpoint
        ):
            return
        # Connect first, the server may exit when it has no connections
        self.connect_report_server()
        active.stop(stop_option="flush_as_finish")
        # If the server died, start() runs the program without tracing
        with contextlib.suppress(RuntimeError):
            active.save()
        active.terminate()
        if self._exit_finalizer is not None:
            # Set the signal handlers that terminate() removed
            self.register_exit()

    @_control
    def start(self) -> None:
        if not self._started:
            if self.include_files is not None and self.exclude_files is not None:
                raise Exception(
                    "include_files and exclude_files can't be both specified!"
                )
            if (
                self.stream_interval > 0
                and self.ignore_multiprocess
                and self.report_endpoint is None
            ):
                raise ValueError(
                    "stream_interval needs a report server, set "
                    "ignore_multiprocess=False or report_endpoint"
                )
            self._take_over()
            # Fail before setting up anything if another tracer is tracing
            self._claim()
            self._started = True
            try:
                if self.log_torch:
                    from torch.profiler import profile, supported_activities  # type: ignore

                    self.torch_profile = profile(
                        activities=supported_activities()
                    ).__enter__()
                    self.torch_base_times = [(time.time_ns(), self.get_base_time())]
                if self.log_print:
                    self.overload_print()

                if not self.ignore_multiprocess or self.report_endpoint is not None:
                    # Multiprocess mode, we need report endpoint and report server
                    if self.report_endpoint is None:
                        self.report_server_process, self.report_endpoint = (
                            ReportServer.start_process(
                                output_file=self.output_file,
                                verbose=self.verbose,
                                # The server runs in its own session, pass our
                                # pid so it can tell that it's orphaned if we
                                # die before we connect.
                                report_endpoint=(
                                    f"|append_newline,parent_pid={os.getpid()}"
                                ),
                            )
                        )

                    if self.report_socket_file is None:
                        if not self.connect_report_server():
                            # The program should still run, just untraced
                            self.stop()
                            return

                if not self.ignore_multiprocess or self.log_audit is not None:
                    install_all_hooks(self)

                self._plugin_manager.event("pre-start")
                if self.log_sparse:
                    self._start_sparse()
                else:
                    self._start()
            except BaseException:
                # Undo the partial setup, so start() can be retried
                self.stop()
                raise

    @_control
    def stop(self, stop_option: Literal["flush_as_finish"] | None = None) -> None:
        if self._started:
            # Also stops collecting the events of log_sparse
            self._stop(stop_option)
            self._started = False
            if self.log_print:
                self.restore_print()
            if self.torch_profile is not None:
                self.torch_profile.__exit__(None, None, None)
                self.torch_base_times.append((time.time_ns(), self.get_base_time()))
            self._plugin_manager.event("post-stop")
            if not self.ignore_multiprocess or self.log_audit is not None:
                uninstall_all_hooks()

    def _start(self) -> None:
        # Only start the tracer, start() also sets up the tracing session
        super().start()
        self.enable = True

    def _stop(self, stop_option: Literal["flush_as_finish"] | None = None) -> None:
        super().stop(stop_option)
        self.enable = False

    def _get_pid(self) -> int:
        return self._fixed_pid or os.getpid()

    def _get_process_name(self) -> str:
        return (
            self.process_name
            or self._fixed_process_name
            or multiprocessing.current_process().name
        )

    @_control
    def clear(self) -> None:
        super().clear()

    @_control
    def dump(
        self, f: BinaryIO, pid: int, process_name: str, consume: bool = True
    ) -> "DumpResult":
        return super().dump(f, pid, process_name, consume)

    @_control
    def parse(self) -> int:
        # Soft deprecated, use save() and read the report instead. This only
        # sets self.data to a copy of the buffer in Chrome Trace Event Format.
        # Nothing else uses self.data, and the events stay in the buffer.
        self.stop()
        buf = io.BytesIO()
        result = self.dump(
            buf, self._get_pid(), self._get_process_name(), consume=False
        )
        self.data = {
            "traceEvents": json.loads(b"[" + buf.getvalue() + b"]"),
            "metadata": {
                "viztracer_version": __version__,
                "viztracer_overflow": result["overflow"],
            },
        }
        sync_marker = self.get_sync_marker()
        if sync_marker is not None:
            self.data["metadata"]["viztracer_sync_marker"] = sync_marker
        self.total_entries = result["total_entries"]
        return self.total_entries

    def run(self, command: str, output_file: str | None = None) -> None:
        import __main__

        if output_file is not None:
            check_report_name(output_file)
        self.start()
        try:
            exec(command, __main__.__dict__)
        finally:
            self.stop()
            self.save(output_file)

    def save_report(
        self,
        output_file: str,
        file_info: bool | None = None,
        verbose: int | None = None,
    ) -> None:
        # The buffer can only be read after the tracer stops
        self.stop()
        check_report_name(output_file)
        if self._saved and not self._has_events():
            # Don't replace a good report with an empty one
            safe_print(
                "viztracer: nothing was recorded since the last save, "
                f"{output_file} is not written",
                file=sys.stderr,
            )
            return
        if file_info is None:
            file_info = self.file_info
        if verbose is None:
            verbose = self.verbose
        output_file = os.path.abspath(output_file)
        os.makedirs(os.path.dirname(output_file), exist_ok=True)
        with ReportWriter(output_file, file_info=file_info) as writer:
            self._write_events(writer)
        if (writer.metadata or {}).get("viztracer_overflow"):
            print_report_messages([("overflow", {})], verbose)

    def _read_torch_trace(self) -> list[dict[str, Any]]:
        import tempfile

        assert self.torch_profile is not None

        # torch writes the file itself, which Windows doesn't allow while a
        # NamedTemporaryFile still holds it open
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "torch.json")
            self.torch_profile.export_chrome_trace(path)
            return EventWriter.load_torch(path, self.torch_base_times)

    def _dump_metadata(self) -> dict[str, Any]:
        metadata: dict[str, Any] = {}
        sync_marker = self.get_sync_marker()
        if sync_marker is not None:
            metadata["viztracer_sync_marker"] = sync_marker
        metadata["viztracer_base_time_ns"] = self.get_base_time()
        return metadata

    def _write_events(self, writer: EventWriter) -> None:
        self._saved = True
        if self.log_torch and self.torch_profile is not None:
            writer.add_events(self._read_torch_trace(), {})

        result = writer.add_dump(
            self, self._get_pid(), self._get_process_name(), self._dump_metadata()
        )
        self.total_entries = result["total_entries"]
        if self._plugin_manager.has_plugin:
            plugin_data: dict[str, Any] = {"traceEvents": [], "metadata": {}}
            self._plugin_manager.event("pre-save", plugin_data)
            writer.add_events(plugin_data["traceEvents"], {})
            writer.plugin_metadata.update(plugin_data["metadata"])

    def flush(self) -> None:
        """
        Send the events recorded so far to the report server as a chunk, see
        ReportServer._read_chunks(). The other threads keep tracing.

        A signal handler can run in the middle of this and
          * raise. The next flush() or save() sends what is left.
          * flush(), sync() or save(), then exit or return here. It sends what is
            left on a new socket object and closes ours, so our next send() fails
            instead of repeating data. See _send_chunks().
        Handlers only run after calls, at the start of functions and in loops, so
        the assignments that belong together have no call in between.
        """
        if self.stream_interval <= 0:
            raise RuntimeError("flush() only works with stream_interval above 0")
        self._use_connection(self._flush, FLUSH_TIMEOUT)

    def sync(self, timeout: float = FLUSH_TIMEOUT) -> bool:
        """
        Wait until the report server has read everything that flush() sent.
        Returns False if it didn't in timeout seconds or we are not connected.

        A process can lose what it sent when it dies before the server reads it,
        which happens on Windows.
        """
        if self.stream_interval <= 0:
            raise RuntimeError("sync() only works with stream_interval above 0")
        if not timeout >= 0:
            raise ValueError("timeout has to be a number of seconds")
        # A socket can't wait longer than 2**31 ms, this is 11 days
        timeout = min(timeout, 1_000_000)
        deadline = time.monotonic() + timeout
        return self._use_connection(lambda: self._sync(deadline), timeout)

    def _use_connection(self, func: Callable[[], bool], timeout: float) -> bool:
        # Call func, which uses the connection to the report server. Returns
        # False if it can't. timeout is for the other threads that use it
        lock = self._get_flush_lock()
        acquired: list[bool] = []
        try:
            # If another thread is flushing, wait until its chunk is sent: the
            # caller may be about to kill the process. If a handler raises, we
            # still know whether we have the lock
            acquired.extend(map(lock.acquire, (True,), (timeout,)))
            if (
                True not in acquired
                or self._saving
                or self.report_socket is None
                or self._connection_pid != os.getpid()
            ):
                # Another thread has it, a handler called us in save(), not
                # tracing or not our connection
                return False
            interrupted = self._flushing
            self._flushing = True
            try:
                if interrupted:
                    self._replace_socket()
                return func()
            except OSError as exc:
                self._lose_stream(exc)
                return False
            finally:
                self._flushing = interrupted
        finally:
            if True in acquired:
                lock.release()

    def _flush(self) -> bool:
        start = self.getts()
        self._take_events()
        taken = self.getts()
        total_events = self._send_chunks(FLUSH_TIMEOUT)
        end = self.getts()
        if total_events:
            self.add_raw(
                {
                    "ph": "X",
                    "cat": "VizTracer",
                    "name": "viztracer flush",
                    "ts": start,
                    "dur": end - start,
                    "args": {
                        "events": total_events,
                        "dump_us": taken - start,
                        "send_us": end - taken,
                    },
                }
            )
        return True

    def _sync(self, deadline: float) -> bool:
        try:
            # What an interrupted flush() left
            self._send_chunks(FLUSH_TIMEOUT, deadline)
            return self._wait_for_server(deadline)
        except (TimeoutError, BlockingIOError):
            # The server is busy. The reply can still come, see _send_report()
            return False

    def _wait_for_server(self, deadline: float, send: bool = True) -> bool:
        # Send a SYNC_MARKER and wait for the replies to all we sent. They come in
        # order, so then the server has read what is before the last marker.
        # Without send, only wait for the replies
        sent, replies = self._sent_syncs, self._sync_replies
        while (sock := self.report_socket) is not None and self._sent_syncs is sent:
            try:
                sock.settimeout(max(deadline - time.monotonic(), 0))
                if send:
                    # In one call, like in _send_chunks()
                    sent.extend(map(sock.send, (SYNC_MARKER,)))
                    send = False
                elif len(replies) >= len(sent):
                    return True
                else:
                    replies.extend(map(sock.recv, (1,)))
                    if b"" in replies:
                        raise ConnectionResetError("the report server closed it")
            except OSError:
                if self.report_socket is sock:
                    raise
                # A handler closed it, continue with the current state
        # A handler saved the trace
        return False

    def _get_flush_lock(self) -> threading.RLock:
        if self._flush_lock_pid != os.getpid():
            # Another thread can hold the lock when a process forks
            self._flush_lock = threading.RLock()
            self._flush_lock_pid = os.getpid()
        return self._flush_lock

    def _replace_socket(self) -> None:
        # Close the socket object of the flush() that we interrupted, but keep
        # the connection
        sock = self.report_socket
        assert sock is not None
        new_sock = sock.dup()
        new_file = new_sock.makefile("rwb")
        new_sock.close()  # new_file keeps it open, like in connect_report_server()
        old_file = self.report_socket_file
        if self.report_socket is sock:
            self.report_socket = new_sock
            self.report_socket_file = new_file
        else:  # pragma: no cover
            # Another handler did it
            old_file = new_file
        if old_file is not None:
            old_file.close()

    def _take_events(self) -> None:
        # Move the events from the buffer to _taken. This is one call of C code,
        # so no handler runs between taking the events and keeping them, except
        # in Python code that the dump runs. It can't stop the tracer then
        previous = self._flush_taking_thread
        self._flush_taking_thread = threading.get_ident()
        try:
            self._taken.extend(
                filter(
                    None,
                    map(
                        self._dump_and_swap,
                        (io.BytesIO(),),
                        (self._get_pid(),),
                        (self._get_process_name(),),
                    ),
                )
            )
        finally:
            self._flush_taking_thread = previous
            if self._sigterm_deferred:
                self._sigterm_deferred = False
                self._sigterm_handler(signal.SIGTERM, sys._getframe())

    def _send_chunks(self, timeout: float | None, deadline: float | None = None) -> int:
        # Send _chunk and what is in _taken. Returns the number of events in the
        # chunks this made. timeout is for the server to accept any data,
        # deadline is for everything
        total_events = 0
        while (sock := self.report_socket) is not None:
            chunk = self._chunk
            if chunk is None:
                if not self._taken:
                    break
                total_events += self._make_chunk(self._taken[0])
                continue
            data, sent_sizes = chunk
            try:
                sock.settimeout(timeout)
                while (offset := sum(sent_sizes)) < len(data):
                    if deadline is not None:
                        if (timeout := deadline - time.monotonic()) <= 0:
                            raise TimeoutError
                        sock.settimeout(timeout)
                    # In one call, so no sent data is missing in sent_sizes
                    sent_sizes.extend(
                        map(sock.send, (data[offset : offset + (1 << 20)],))
                    )
                sock.settimeout(None)
            except OSError:
                if self.report_socket is sock:
                    raise
                # A handler closed it, continue with the current state
                continue
            if self._chunk is chunk:
                self._chunk = None
        return total_events

    def _make_chunk(self, taken: "tuple[io.BytesIO, DumpResult]") -> int:
        # Make _chunk of the first events in _taken. Returns how many, or 0 if a
        # handler did it
        file, result = taken
        # The server needs every function once
        sent = self._sent_functions
        functions: Functions = {
            name: location
            for name, location in result["functions"].items()
            if name not in sent or (location is not None and sent[name] is None)
        }
        trailer: Trailer = {
            "metadata": {
                "viztracer_overflow": result["overflow"],
                **self._dump_metadata(),
            },
            "functions": functions,
            "total_events": result["event_count"],
            "pid": self._get_pid(),
        }
        if self.report_server_process is not None:
            trailer["output_file"] = self._default_output_file()
        data = b"\0".join((file.getbuffer(), json.dumps(trailer).encode("utf-8"), b""))
        chunk: tuple[memoryview, list[int]] = (memoryview(data), [])
        if (
            self._chunk is not None
            or not self._taken
            or self._taken[0] is not taken
            or self._sent_functions is not sent
        ):
            return 0
        self._chunk = chunk
        del self._taken[0]
        sent.update(functions)
        return result["total_entries"]

    def _lose_stream(self, exc: OSError) -> None:
        # The server is gone or stuck. It keeps the chunks it has. Run the
        # program without tracing instead of blocking it again
        self._stream_lost = True
        self._close_report_socket()
        self._taken = []
        self._reset_stream()
        with contextlib.suppress(OSError, ValueError):
            sys.stderr.write(
                f"viztracer: failed to send the trace to the report server at "
                f"{self.report_endpoint} ({exc}). Running without tracing.\n"
            )
        # Fails if another thread controls the tracer, which stops it as well
        with contextlib.suppress(RuntimeError):
            self.stop()

    def _close_report_socket(self) -> None:
        if self.report_socket is not None:
            # The server waits for EOF. close() is not enough, a process
            # forked while the tracer was stopped still holds the socket
            with contextlib.suppress(OSError):
                self.report_socket.shutdown(socket.SHUT_WR)
        if self.report_socket_file is not None:
            try:
                self.report_socket_file.close()
            except OSError:  # pragma: no cover
                pass
        self.report_socket = None
        self.report_socket_file = None

    def _default_output_file(self) -> str:
        output_file = self.output_file
        if self.pid_suffix:
            root, ext = os.path.splitext(output_file)
            if ext == ".gz" and root.endswith(".json"):
                # result.json.gz -> result_<pid>.json.gz
                root, ext = root[: -len(".json")], ".json.gz"
            output_file = f"{root}_{os.getpid()}{ext}"
        return output_file

    @_control
    def save(
        self,
        output_file: str | None = None,
        file_info: bool | None = None,
        verbose: int | None = None,
    ) -> None:
        if output_file is not None:
            check_report_name(output_file)

        if self.ignore_multiprocess and self.report_endpoint is None:
            # Single process mode, just save the report normally
            self.save_report(
                output_file=output_file or self._default_output_file(),
                file_info=file_info,
                verbose=verbose,
            )
            return

        if self.report_endpoint is None or (
            self.report_socket_file is None and not self._stream_lost
        ):
            warnings.warn(
                "Tried to save report without starting VizTracer. No data will be saved.",
                RuntimeWarning,
                2,
            )
            return

        enabled = False

        if self._started:
            enabled = True
            self.stop()

        if output_file is None:
            output_file = self._default_output_file()

        error = None
        lock = self._get_flush_lock()
        acquired: list[bool] = []
        try:
            # Another thread may be in flush(), see there
            acquired.extend(map(lock.acquire, (True,)))
            self._saving = True
            if self.report_socket_file is not None:
                self._send_report(self.report_socket_file, output_file)
        except OSError as exc:
            # The server died, or the traced program closed our socket
            error = f"Unable to send the trace to the report server: {exc}"
        finally:
            self._saving = False
            if True in acquired:
                try:
                    self._close_report_socket()
                    # It can have events if sending failed. An interrupted
                    # flush() adds to this list, so keep it
                    self._taken.clear()
                    self._stream_lost = False
                finally:
                    lock.release()

        if self.report_server_process is not None:
            try:
                try:
                    if self.report_server_process.stdout is not None:
                        while line := self.report_server_process.stdout.readline():
                            if line.startswith(b"\r"):
                                line = line.strip(b"\n")
                            safe_print(line.decode(), end="", flush=True)
                except OSError:
                    pass  # The traced program closed the pipe, wait for the server
                if (returncode := self.report_server_process.wait()) != 0:
                    error = f"The report server exited with code {returncode}"
            except KeyboardInterrupt:
                self.report_server_process.send_signal(signal.SIGINT)
                try:
                    self.report_server_process.wait()
                except KeyboardInterrupt:  # pragma: no cover
                    self.report_server_process.kill()
                    self.report_server_process.wait()
            # The server warns about lost data on stderr
            if self.report_server_process.stderr is not None:
                with contextlib.suppress(OSError):
                    self.report_server_process.stderr.seek(0)
                    warning = self.report_server_process.stderr.read()
                    safe_print(
                        warning.decode(errors="replace"), end="", file=sys.stderr
                    )
            self.clean_report_server_process()

        if error is not None:
            raise RuntimeError(error)

        if enabled:
            self.start()

    def _send_report(self, file: io.BufferedRWPair, output_file: str) -> None:
        # Send the last chunk, which has no pid and no NUL at the end
        if self.stream_interval > 0 and self._connection_pid == os.getpid():
            self._send_chunks(None)
            if len(self._sync_replies) < len(self._sent_syncs):
                # A sync() timed out. If we close the connection with an unread
                # reply, the server can lose the data it has not read
                with contextlib.suppress(OSError):
                    self._wait_for_server(time.monotonic() + FLUSH_TIMEOUT, send=False)
            if self.report_socket is not None:
                # An interrupted flush() may have left its timeout
                self.report_socket.settimeout(None)
        writer = EventWriter(cast(BinaryIO, file))
        self._write_events(writer)
        trailer: Trailer = {
            "metadata": writer.metadata or {},
            "functions": writer.functions,
            "total_events": writer.total_events,
        }
        if writer.plugin_metadata:
            trailer["plugin_metadata"] = writer.plugin_metadata
        if self.report_server_process is not None:
            trailer["output_file"] = output_file
        file.write(b"\0")  # JSON escapes NUL.
        file.write(json.dumps(trailer).encode("utf-8"))
        file.flush()

    @_control
    def fork_save(self, output_file: str | None = None) -> multiprocessing.Process:
        if multiprocessing.get_start_method() != "fork":
            raise RuntimeError("fork_save is only supported in fork start method")

        # Fork a stopped tracer. The threads writing to it don't exist in the
        # child to finish
        self.stop()

        # The child saves the trace of this process, not its own
        self._fixed_pid = os.getpid()
        self._fixed_process_name = multiprocessing.current_process().name

        try:
            p = multiprocessing.Process(
                target=self.save_report,
                daemon=False,
                kwargs={"output_file": output_file or self.output_file},
            )
            p.start()
        finally:
            # Revert to the normal pid mode
            self._fixed_pid = 0
            self._fixed_process_name = None

        return p

    def terminate(self) -> None:
        # Undo what start() and register_exit() set up in the process
        self._plugin_manager.terminate()
        unpatch_multiprocessing_pool()
        if self._exit_finalizer is not None:
            # The trace is saved, don't save it again at exit
            self._exit_finalizer.cancel()
        # register_exit() only replaces the default action. A SIGTERM after the
        # trace is saved then terminates the process like it does untraced
        if threading.current_thread() is threading.main_thread():
            if signal.getsignal(signal.SIGTERM) == self._sigterm_handler:
                signal.signal(signal.SIGTERM, signal.SIG_DFL)
            if (
                hasattr(signal, "SIGURG")
                and signal.getsignal(signal.SIGURG) == self._sigurg_handler
            ):
                signal.signal(signal.SIGURG, signal.SIG_DFL)

    def _sigterm_handler(self, signum: int, frame: FrameType | None) -> None:
        # Save the trace now, exit_routine() then terminates the process by
        # SIGTERM like an untraced one. Don't raise SystemExit, code that
        # catches it would keep running, e.g. concurrent.futures' workers.
        # If the process is already exiting, e.g. a pool worker receives
        # SIGTERM in util._exit_function() or while saving, let the exit
        # finish, exit_routine() terminates the process by SIGTERM after it
        self._sigterm_received = True
        if self._flush_taking_thread == threading.get_ident():
            # The code that flush() runs then can't stop the tracer. flush() calls
            # this again after that
            self._sigterm_deferred = True
            return
        exit_funcs = (self.exit_routine, multiprocessing.util._exit_function)  # type: ignore[attr-defined]
        if not self._exiting and not frame_stack_has_func(frame, exit_funcs):
            # Coverage can't record a process that dies by SIGTERM
            if self.report_server_process is None:  # pragma: no cover
                try:
                    self.exit_routine()
                except BaseException:
                    traceback.print_exc()
                finally:
                    # exit_routine() terminates the process after saving.
                    # If saving failed, terminate it anyway
                    signal.signal(signal.SIGTERM, signal.SIG_DFL)
                    os.kill(os.getpid(), signal.SIGTERM)
                return
            # Saving waits for the children to report to our report server.
            # Exit through SystemExit, so the program's cleanup can stop them.
            # Save the trace before the interpreter waits for the non-daemon
            # threads, not every exit path runs the exit finalizer before that
            try:
                threading._register_atexit(self._exit_finalizer)  # type: ignore[attr-defined]
            except RuntimeError:  # pragma: no cover
                # The interpreter is shutting down, the finalizer runs at exit
                pass
            sys.exit(0)
        # Coverage can't record a process that dies by SIGTERM
        elif (  # pragma: no cover
            self.report_server_process is not None and self.report_socket_file is None
        ):
            # save() sent our report and waits for the children's. Stop
            # waiting like Ctrl+C does, exit_routine() then dies by SIGTERM
            self.report_server_process.send_signal(signal.SIGINT)

    def _sigurg_handler(self, signum: int, frame: FrameType | None) -> None:
        # Does nothing, but a Python handler makes SIGURG interrupt a blocking
        # wait, see patch_multiprocessing_pool()
        pass

    def register_exit(self) -> None:
        # Save the trace when the process exits, including on SIGTERM.
        # The CLI and the child processes we trace call this.
        self.cwd = os.getcwd()
        # signal.signal() only works on the main thread. Keep SIG_IGN or a
        # handler that is already set, so SIGTERM works like it does untraced
        if threading.current_thread() is threading.main_thread():
            if signal.getsignal(signal.SIGTERM) == signal.SIG_DFL:
                signal.signal(signal.SIGTERM, self._sigterm_handler)
            if (
                hasattr(signal, "SIGURG")
                and signal.getsignal(signal.SIGURG) == signal.SIG_DFL
            ):
                signal.signal(signal.SIGURG, self._sigurg_handler)
        prev_finalizer = self._exit_finalizer
        self._exit_finalizer = multiprocessing.util.Finalize(
            self, self.exit_routine, exitpriority=-1
        )
        if prev_finalizer is not None:
            # Keep a single finalizer so terminate() can cancel it
            prev_finalizer.cancel()

    def exit_routine(self) -> None:
        self.stop(stop_option="flush_as_finish")
        if not self._exiting:
            self._exiting = True
            # Only the process that writes the report, not the traced children
            writes_report = (
                self.report_server_process is not None or self.report_endpoint is None
            )
            if writes_report and self.verbose > 0:
                same_line_print("Saving trace data, this could take a while")
            try:
                os.chdir(self.cwd)
                # If the process exits before the tracer finished connecting to
                # the report server, nothing was traced, so save() would only warn
                if (
                    self.report_endpoint is None
                    or self.report_socket_file is not None
                    or self._stream_lost
                ):
                    self.save()
            except Exception as exc:
                # The process is exiting, report the error instead of a traceback
                self.exit_save_failed = writes_report
                if writes_report and self.verbose > 0:
                    same_line_print("")
                safe_print(f"Failed to save the trace: {exc}", file=sys.stderr)
            finally:
                self.terminate()
            # Coverage can't record a process that dies by SIGTERM
            if (  # pragma: no cover
                self._sigterm_received
                and threading.current_thread() is threading.main_thread()
            ):
                # The trace of a SIGTERM is saved. Die by SIGTERM like the
                # untraced program would, with the same exit status, instead of
                # waiting for the non-daemon threads on shutdown. The atexit
                # callbacks don't run then.
                self._remove_pycache_dir()
                signal.signal(signal.SIGTERM, signal.SIG_DFL)
                os.kill(os.getpid(), signal.SIGTERM)

    def enable_thread_tracing(self) -> None:
        if sys.version_info < (3, 12):
            sys.setprofile(self.threadtracefunc)

    @staticmethod
    def _format_value(fmt: Callable[[Any], str], val: Any) -> str:
        # Instrumented code calls this on user objects, it must never raise
        try:
            return fmt(val)
        except Exception:
            return f"<{fmt.__name__} failed: {type(val).__name__}>"

    @_no_reentry
    def add_variable(
        self, name: str, var: Any, event: Literal["instant", "counter"] = "instant"
    ) -> None:
        if self.enable:
            if event == "counter" and isinstance(var, (int, float)):
                self.add_counter(name, {name: var})
            elif event in ("instant", "counter"):
                self.add_instant(f"{name} = {self._format_value(repr, var)}", scope="p")
            else:
                raise ValueError(f"{event} is not supported")

    def add_exception(self, name: str, exc: _R) -> _R:
        # log_exception rewrites `raise X` to `raise add_exception(name, X)`
        self.add_variable(name, exc)
        return exc

    def overload_print(self) -> None:
        self.system_print = builtins.print

        def new_print(*args: Any, **kwargs: Any) -> None:
            paused = self.pause()
            try:
                file = io.StringIO()
                kwargs["file"] = file
                self.system_print(*args, **kwargs)
                self.add_instant(f"print - {file.getvalue()}")
            finally:
                if paused:
                    self.resume()

        builtins.print = new_print

    def restore_print(self) -> None:
        builtins.print = self.system_print

    @_no_reentry
    def add_func_exec(self, name: str, val: Any, lineno: int) -> None:
        exec_line = f"({lineno}) {name} = {self._format_value(format, val)}"
        curr_args = self.get_func_args()
        if not curr_args:
            self.add_func_args("exec_steps", [exec_line])
        else:
            if "exec_steps" in curr_args:
                curr_args["exec_steps"].append(exec_line)
            else:
                curr_args["exec_steps"] = [exec_line]

    @property
    def log_gc(self) -> bool:
        return self.__log_gc

    @log_gc.setter
    def log_gc(self, log_gc: bool) -> None:
        if isinstance(log_gc, bool):
            self.__log_gc = log_gc
            if log_gc:
                if self._gc_finalizer is None or not self._gc_finalizer.alive:
                    self.__register_gc_callback()
            elif self._gc_finalizer is not None:
                self._gc_finalizer()
        else:
            raise TypeError(f"log_gc needs to be True or False, not {log_gc}")

    def __register_gc_callback(self) -> None:
        # gc.callbacks lives as long as the interpreter, so it must not keep
        # the tracer alive. The callback only has a weak reference to the tracer
        # and is removed from gc.callbacks when log_gc is turned off or the
        # tracer is freed.
        method_ref = weakref.WeakMethod(self.add_garbage_collection)

        def callback(phase: str, info: dict[str, Any]) -> None:
            if method := method_ref():
                method(phase, info)

        def discard() -> None:
            if callback in gc.callbacks:
                gc.callbacks.remove(callback)

        gc.callbacks.append(callback)
        self._gc_finalizer = weakref.finalize(self, discard)

    def add_garbage_collection(self, phase: str, info: dict[str, Any]) -> None:
        # Each collection is a span in the call that triggered it, logged if
        # the tracer is collecting when it starts and when it ends
        if phase == "start":
            self._gc_start = self.getts() if self.enable else None
        elif self._gc_start is not None:
            self.add_raw(
                {
                    "ph": "X",
                    "name": "garbage collection",
                    "cat": "GC",
                    "ts": self._gc_start,
                    "dur": self.getts() - self._gc_start,
                    "args": {
                        "generation": info["generation"],
                        "collected": info["collected"],
                        "uncollectable": info["uncollectable"],
                    },
                }
            )
            self._gc_start = None


def get_tracer() -> VizTracer | None:
    return builtins.__dict__.get("__viz_tracer__", None)
