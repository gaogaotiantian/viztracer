# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

from __future__ import annotations

import contextlib
import functools
import json
import multiprocessing.spawn
import multiprocessing.util
import os
import re
import shutil
import signal
import subprocess
import sys
import textwrap
import threading
import weakref
from multiprocessing import Process
from multiprocessing.process import BaseProcess
from typing import TYPE_CHECKING, Any, Callable, Sequence, no_type_check

from _viztracer_startup import ENV_NAME

if TYPE_CHECKING:
    from .viztracer import VizTracer


def patch_subprocess(viz_args: list[str]) -> None:
    import shlex
    import subprocess

    # Try to detect the end of the python argument list and parse out various invocation patterns:
    # `file.py args` | - args | `-- file.py args` | `-cprint(5) args` | `-Esm mod args`
    py_arg_pat = re.compile("([^-].+)|-$|(--)$|-([a-z]+)?(c|m)(.+)?", re.IGNORECASE)
    # Note: viztracer doesn't really work in interactive mode and arg handling is weird.
    # Unlikely to be used in practice anyway so we just skip wrapping interactive python processes.
    interactive_pat = re.compile("-[A-Za-z]*?i[A-Za-z]*$")

    def build_command(args: Sequence[str]) -> list[str] | None:
        py_args: list[str] = []
        mode: list[str] | None = []
        script = None
        args_iter = iter(args[1:])
        for arg in args_iter:
            if interactive_pat.match(arg):
                return None

            match = py_arg_pat.match(arg)
            if match:
                file, ddash, cm_py_args, cm, cm_arg = match.groups()
                if file:
                    # file.py [script args]
                    script = file
                elif ddash:
                    # -- file.py [script args]
                    script = next(args_iter, None)
                elif cm:
                    # -m mod [script args]
                    if cm_py_args:
                        # "-[pyopts]m"
                        py_args.append(f"-{cm_py_args}")
                    mode = [f"-{cm}"]
                    # -m mod | -mmod
                    cm_arg = cm_arg or next(args_iter, None)
                    if cm_arg is not None:
                        if cm_arg.split(".")[0] == "viztracer":
                            # Avoid tracing viztracer subprocess
                            # This is mainly used to avoid tracing --open
                            return None
                        mode.append(cm_arg)
                    else:
                        mode = None
                break

            # -pyopts
            py_args.append(arg)
            if arg in ("-X", "-W", "--check-hash-based-pycs"):
                arg_next = next(args_iter, None)
                if arg_next is not None:
                    py_args.append(arg_next)
                else:
                    return None

        if script:
            return [
                sys.executable,
                *py_args,
                "-m",
                "viztracer",
                "--quiet",
                *viz_args,
                "--",
                script,
                *args_iter,
            ]
        elif mode:
            return [
                sys.executable,
                *py_args,
                "-m",
                "viztracer",
                "--quiet",
                *viz_args,
                *mode,
                "--",
                *args_iter,
            ]
        return None

    def is_python_entry(path: str) -> bool:
        real_path = shutil.which(path)
        if real_path is None:
            return False
        try:
            with open(real_path, "rb") as f:
                if f.read(2) == b"#!":
                    executable = f.readline().decode("utf-8").strip()
                    if "python" in executable.split("/")[-1]:
                        return True
        except Exception:  # pragma: no cover
            pass
        return False

    @functools.wraps(subprocess.Popen.__init__)
    def subprocess_init(
        self: subprocess.Popen[Any], args: str | Sequence[Any] | Any, **kwargs: Any
    ) -> None:
        new_args = args
        if isinstance(new_args, str):
            new_args = shlex.split(new_args, posix=sys.platform != "win32")
        if isinstance(new_args, Sequence):
            # bytes and os.PathLike are valid argv entries, normalize them to str
            # to inspect the command. Leave anything we can't understand alone.
            try:
                cmd_args = [os.fsdecode(arg) for arg in new_args]
            except TypeError:
                cmd_args = []
            if cmd_args and "python" in os.path.basename(cmd_args[0]):
                new_args = build_command(cmd_args)
            elif cmd_args and os.path.basename(cmd_args[0]) == "viztracer":
                # Like `python -m viztracer`, the viztracer script traces itself
                new_args = None
            elif cmd_args and is_python_entry(cmd_args[0]):
                new_args = [
                    sys.executable,
                    "-m",
                    "viztracer",
                    "--quiet",
                    *viz_args,
                    "--",
                    *cmd_args,
                ]
            else:
                new_args = None
            if new_args is not None and kwargs.get("shell") and isinstance(args, str):
                # For shell=True, we should convert the commands back to string
                # if it was passed as string
                # This is mostly for Unix shell
                # Only quote the interpreter, the rest may have shell syntax
                new_args = " ".join([f'"{new_args[0]}"', *new_args[1:]])

        if new_args is None:
            new_args = args
        assert hasattr(subprocess_init, "__wrapped__")  # for mypy
        subprocess_init.__wrapped__(self, new_args, **kwargs)

    setattr(subprocess.Popen, "__originit__", subprocess.Popen.__init__)
    setattr(subprocess.Popen, "__init__", subprocess_init)


def patch_multiprocessing_pool() -> None:
    # Pool.terminate() sends SIGTERM to each worker once, then waits for it. The
    # worker can miss it: its SIGTERM handler is Python code, which CPython only
    # runs between bytecodes. If SIGTERM arrives right before the worker blocks on
    # the task queue lock, which the pool holds, the handler never runs. So keep
    # sending SIGURG to a terminated pool worker until it exits. With the Python
    # handler register_exit() sets, SIGURG interrupts the wait, then CPython runs
    # the pending SIGTERM handler. Sending SIGTERM again would re-enter a user's
    # SIGTERM handler.
    # tracer.stop() keeps this patch, a pool still open at exit is terminated by
    # multiprocessing's atexit finalizer before tracer.exit_routine() runs.
    # tracer.terminate() undoes it with unpatch_multiprocessing_pool().
    if hasattr(BaseProcess, "_viztracer_terminate_orig"):
        return
    terminate_orig = BaseProcess.terminate
    join_orig = BaseProcess.join

    # self is a BaseProcess
    def terminate(self: Any) -> None:
        # Pool names its workers *PoolWorker-N, start() already deleted _target
        if "PoolWorker" in self.name:
            self._viztracer_terminated = True
        terminate_orig(self)

    def join(self: Any, timeout: float | None = None) -> None:
        if timeout is None and getattr(self, "_viztracer_terminated", False):
            join_orig(self, 1)
            while self.exitcode is None:
                self._popen._send_signal(signal.SIGURG)
                join_orig(self, 1)
        else:
            join_orig(self, timeout)

    setattr(BaseProcess, "_viztracer_terminate_orig", terminate_orig)
    setattr(BaseProcess, "_viztracer_join_orig", join_orig)
    setattr(BaseProcess, "terminate", terminate)
    setattr(BaseProcess, "join", join)


def unpatch_multiprocessing_pool() -> None:
    if hasattr(BaseProcess, "_viztracer_terminate_orig"):
        setattr(BaseProcess, "terminate", BaseProcess._viztracer_terminate_orig)  # type: ignore[attr-defined]
        setattr(BaseProcess, "join", BaseProcess._viztracer_join_orig)  # type: ignore[attr-defined]
        delattr(BaseProcess, "_viztracer_terminate_orig")
        delattr(BaseProcess, "_viztracer_join_orig")


def patch_multiprocessing(tracer: VizTracer, viz_args: list[str]) -> None:
    tracer_ref = weakref.ref(tracer)

    if sys.platform == "win32":
        # For spawn process on Windows
        @functools.wraps(multiprocessing.spawn.get_command_line)
        def get_command_line(**kwds: Any) -> list[str]:
            """
            Returns prefix of command line used for spawning a child process
            """
            if getattr(sys, "frozen", False):  # pragma: no cover
                return [sys.executable, "--multiprocessing-fork"] + [
                    "%s=%r" % item for item in kwds.items()
                ]
            else:
                # The prog strings are f-strings so that viz_args, which may
                # contain "%", is not run through %-formatting
                kwargs = ", ".join(f"{key}={value!r}" for key, value in kwds.items())
                if (tracer := tracer_ref()) is None:
                    prog = f"from multiprocessing.spawn import spawn_main; spawn_main({kwargs})"
                else:
                    prog = textwrap.dedent(f"""
                        from multiprocessing.spawn import spawn_main;
                        from viztracer.patch import patch_spawned_process;
                        patch_spawned_process({tracer.init_kwargs}, {viz_args});
                        spawn_main({kwargs})
                    """)
                opts = multiprocessing.util._args_from_interpreter_flags()  # type: ignore
                return (
                    [multiprocessing.spawn._python_exe]
                    + opts
                    + ["-c", prog, "--multiprocessing-fork"]
                )  # type: ignore

        multiprocessing.spawn.get_command_line_orig = (
            multiprocessing.spawn.get_command_line
        )
        multiprocessing.spawn.get_command_line = get_command_line
    else:
        # POSIX
        # For forkserver process and spawned process
        # We patch spawnv_passfds to trace forkserver parent process so the forked
        # children can be traced
        _spawnv_passfds = multiprocessing.util.spawnv_passfds

        @functools.wraps(_spawnv_passfds)
        def spawnv_passfds(path: Any, args: Any, passfds: Sequence[int]) -> int:
            # args is the argv list of the new process
            if "-c" in args:
                idx = args.index("-c")
                cmd = args[idx + 1]
                if "forkserver" in cmd:
                    # forkserver will not end before main process, avoid deadlock by --patch_only
                    args = (
                        args[:idx]
                        + ["-m", "viztracer", "--patch_only", *viz_args]
                        + args[idx:]
                    )
                elif "resource_tracker" not in cmd:
                    # We don't trace resource_tracker as it does not quit before the main process
                    # This is a normal spawned process. Only one of spawnv_passfds and spawn._main
                    # can be patched. forkserver process will use spawn._main after forking a child,
                    # so on POSIX we patch spawnv_passfds which has a similar effect on spawned processes.
                    args = args[:idx] + ["-m", "viztracer", *viz_args] + args[idx:]
            ret = _spawnv_passfds(path, args, passfds)
            return ret

        multiprocessing.util.spawnv_passfds_orig = multiprocessing.util.spawnv_passfds  # type: ignore
        multiprocessing.util.spawnv_passfds = spawnv_passfds  # type: ignore

        patch_multiprocessing_pool()


class SpawnProcess:
    def __init__(
        self,
        tracer: VizTracer,
        run: Callable[[], Any],
        target: Callable[..., Any] | None,
        args: Sequence[Any],
        kwargs: dict[str, Any],
        cmdline_args: list[str],
    ) -> None:
        # run, target, args and kwargs are from the multiprocessing.Process
        # that is spawned
        self._tracer = tracer
        self._run = run
        self._target = target
        self._args = args
        self._kwargs = kwargs
        self._cmdline_args = cmdline_args
        self._exiting = False

    def run(self) -> None:
        self._tracer.register_exit()
        self._tracer.start()
        self._run()


def patch_spawned_process(
    viztracer_kwargs: dict[str, Any], cmdline_args: list[str]
) -> None:
    # viztracer_kwargs is VizTracer.init_kwargs and cmdline_args is
    # VizTracer.get_args() of the parent process
    from multiprocessing import process, reduction  # type: ignore
    from multiprocessing.spawn import prepare

    @no_type_check
    @functools.wraps(multiprocessing.spawn._main)
    def _main(fd, parent_sentinel) -> Any:
        from .viztracer import VizTracer

        # Create the tracer before prepare() imports the main module, so the
        # source instrumentation options apply to it
        tracer = VizTracer(**viztracer_kwargs, _early=True)
        with os.fdopen(fd, "rb", closefd=True) as from_parent:
            process.current_process()._inheriting = True
            try:
                preparation_data = reduction.pickle.load(from_parent)
                prepare(preparation_data)
                self: Process = reduction.pickle.load(from_parent)
                sp = SpawnProcess(
                    tracer,
                    self.run,
                    self._target,
                    self._args,
                    self._kwargs,
                    cmdline_args,
                )
                self.run = sp.run
            finally:
                del process.current_process()._inheriting
        return self._bootstrap(parent_sentinel)

    multiprocessing.spawn._main_orig = multiprocessing.spawn._main  # type: ignore
    multiprocessing.spawn._main = _main  # type: ignore


class HookManager:
    # A singleton
    _instance: HookManager | None = None
    _tracer: weakref.ref[VizTracer] | None
    _installed: bool
    _fork_state: threading.local

    def __new__(cls) -> HookManager:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._tracer = None
            cls._installed = False
            # Signal masks are per thread, and threads can fork concurrently
            cls._fork_state = threading.local()
        return cls._instance

    @property
    def tracer(self) -> VizTracer | None:
        return self._tracer() if self._tracer is not None else None

    @property
    def multiprocess_tracer(self) -> VizTracer | None:
        # The fork and exec hooks only act when tracing child processes
        tracer = self.tracer
        if tracer is not None and not tracer.ignore_multiprocess:
            return tracer
        return None

    def set_tracer(self, tracer: VizTracer | None) -> None:
        self._tracer = weakref.ref(tracer) if tracer is not None else None
        self.install_hooks()

    def install_hooks(self) -> None:
        if not self._installed:
            if hasattr(os, "register_at_fork"):
                os.register_at_fork(
                    before=self._before_fork,
                    after_in_parent=self._after_fork_in_parent,
                    after_in_child=self._after_fork,
                )
            multiprocessing.util.register_after_fork(
                self, HookManager._after_multiprocessing_fork
            )
            sys.addaudithook(self._audit_callback)
            self._installed = True

    def _before_fork(self) -> None:
        # The child inherits our Python-level SIGTERM handler, but it can't
        # act on SIGTERM until it's set up. CPython drops signals that arrive
        # before PyOS_AfterFork_Child() and ignores the SystemExit raised in
        # an at-fork hook. multiprocessing.Pool.terminate() sends SIGTERM to
        # its workers only once and waits for them, so a lost SIGTERM means a
        # deadlock. Fork with SIGTERM blocked so it stays pending in the child.
        self._fork_state.sigmask = None
        if self.multiprocess_tracer is not None:
            self._fork_state.sigmask = signal.pthread_sigmask(
                signal.SIG_BLOCK, {signal.SIGTERM}
            )

    def _after_fork_in_parent(self) -> None:
        if self._fork_state.sigmask is not None:
            signal.pthread_sigmask(signal.SIG_SETMASK, self._fork_state.sigmask)

    def _after_multiprocessing_fork(self) -> None:
        # Registered once, so it runs once per child. Like _after_fork, it does
        # nothing unless the hooks are installed for a multiprocess tracer
        if (tracer := self.multiprocess_tracer) is None:
            return
        # This is the callback specifically for multiprocessing
        # We have to re-register exit handler here because multiprocessing clears it
        # We also want to reset the stack so it believes the current frame is the root
        tracer.register_exit()
        # The buffer can only be cleared, and the callback can only change the
        # settings, while the tracer is stopped
        tracer._stop()
        try:
            tracer.clear()
            tracer.reset_stack()

            # _after_fork already connected, but the socket may be closed by now:
            # a forkserver child closes the forkserver's selector, and on macOS before
            # Python 3.12.1 closing a kqueue in a forked child closes whatever
            # now uses its fd number, i.e. our socket (gh-110395)
            if not tracer.connect_report_server():  # pragma: no cover
                # The report server went away after _after_fork connected
                tracer.stop()
                return

            if tracer._afterfork_cb:
                tracer._afterfork_cb(
                    tracer, *tracer._afterfork_args, **tracer._afterfork_kwargs
                )
        finally:
            if tracer._started:
                if tracer.log_sparse:
                    tracer._start_sparse()
                else:
                    tracer._start()

    def _after_fork(self) -> None:
        if self._fork_state.sigmask is None:
            return
        try:
            if (tracer := self.multiprocess_tracer) is not None:
                if (proc := tracer.report_server_process) is not None:
                    # It's the parent's child, not ours. Without this, dropping it
                    # issues ResourceWarnings, which can deadlock in a forked child
                    # on Python 3.14.0-3.14.8 and 3.15.0 (gh-158973)
                    proc.returncode = 0
                    for pipe in (proc.stdout, proc.stderr):
                        if pipe is not None:
                            with contextlib.suppress(OSError):
                                pipe.close()
                    tracer.report_server_process = None
                # SIGTERM is still blocked. Its handler saves the buffer, which
                # must not have the parent's events by then
                tracer._clear_after_fork()
                if tracer.report_socket_file is not None:
                    # Reconnect to report server in the forked child process
                    # otherwise it conflicts with the parent's connection
                    if not tracer.connect_report_server():
                        # The report server is unreachable. Run this process untraced
                        tracer.stop()
                        return
                tracer.register_exit()
                tracer.start()
        finally:
            self._unblock_sigterm_in_child()

    def _unblock_sigterm_in_child(self) -> None:
        # Use the default action for a SIGTERM received while blocked, the
        # SystemExit from a Python-level handler would be ignored here.
        handler = signal.getsignal(signal.SIGTERM)
        if callable(handler):
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.pthread_sigmask(signal.SIG_SETMASK, self._fork_state.sigmask)
        if callable(handler):
            signal.signal(signal.SIGTERM, handler)

    def _audit_callback(self, event: str, args: Any) -> None:  # pragma: no cover
        if event == "os.exec" and (tracer := self.multiprocess_tracer) is not None:
            env = os.environ.get(ENV_NAME)
            # exit_routine() changes the directory, the new program inherits it
            try:
                cwd = os.getcwd()
            except OSError:
                cwd = None
            tracer.exit_routine()
            if cwd is not None:
                with contextlib.suppress(OSError):
                    os.chdir(cwd)
            if env is not None and tracer.report_endpoint is not None:
                # The report server is still running if it's not ours, so the
                # new program can be traced
                os.environ[ENV_NAME] = env

        if (tracer := self.tracer) is not None and tracer.log_audit is not None:
            audit_regex_list = [re.compile(regex) for regex in tracer.log_audit]
            if len(audit_regex_list) == 0 or any(
                (regex.fullmatch(event) for regex in audit_regex_list)
            ):
                tracer.log_instant(event, args={"args": [str(arg) for arg in args]})


def get_startup_config(tracer: VizTracer) -> str | None:
    # The arguments of the tracers that _viztracer_startup creates, in json
    if tracer.report_endpoint is None:
        return None
    kwargs = {
        # The early options change the source code, which doesn't work for the
        # main script of these processes. Leave them out to keep it simple.
        **{
            name: value
            for name, value in tracer.init_kwargs.items()
            if name not in tracer._early_options
        },
        "verbose": 0,
        "log_func_with_objprint": tracer.log_func_with_objprint,
        "trace_self": tracer.trace_self,
    }
    # Like get_args(), plugin objects can't be passed
    if tracer.plugins and all(isinstance(plugin, str) for plugin in tracer.plugins):
        kwargs["plugins"] = list(tracer.plugins)
    try:
        # list is for the other sequences
        config = json.dumps(kwargs, default=list)
    except (TypeError, ValueError):
        return None
    # No program can start if an environment variable is too long. The limit is
    # 32767 characters on Windows and 128 KiB on Linux.
    return config if len(config) < 30000 else None


def install_all_hooks(tracer: VizTracer) -> None:
    uninstall_all_hooks()

    args = tracer.get_args()

    # multiprocess hook
    if not tracer.ignore_multiprocess:
        patch_multiprocessing(tracer, args)
        patch_subprocess(args)
        if (config := get_startup_config(tracer)) is not None:
            # For the child processes that the patches can't recognize
            os.environ[ENV_NAME] = config

    HookManager().set_tracer(tracer)


def uninstall_all_hooks() -> None:
    HookManager().set_tracer(None)
    os.environ.pop(ENV_NAME, None)

    if hasattr(subprocess.Popen, "__originit__"):
        setattr(subprocess.Popen, "__init__", subprocess.Popen.__originit__)  # type: ignore
        delattr(subprocess.Popen, "__originit__")

    if hasattr(multiprocessing.spawn, "_main_orig"):
        setattr(multiprocessing.spawn, "_main", multiprocessing.spawn._main_orig)
        delattr(multiprocessing.spawn, "_main_orig")

    if hasattr(multiprocessing.spawn, "get_command_line_orig"):
        setattr(
            multiprocessing.spawn,
            "get_command_line",
            multiprocessing.spawn.get_command_line_orig,
        )
        delattr(multiprocessing.spawn, "get_command_line_orig")

    if hasattr(multiprocessing.util, "spawnv_passfds_orig"):
        setattr(
            multiprocessing.util,
            "spawnv_passfds",
            multiprocessing.util.spawnv_passfds_orig,
        )
        delattr(multiprocessing.util, "spawnv_passfds_orig")
