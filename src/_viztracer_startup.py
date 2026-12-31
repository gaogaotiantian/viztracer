# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

# viztracer.pth (viztracer.start for Python 3.15+) calls start() whenever Python
# starts, traced or not. Keep this module outside of the viztracer package and
# don't import anything here, importing viztracer is slow.

import builtins
import os
import sys

TYPE_CHECKING = False
if TYPE_CHECKING:
    from viztracer import VizTracer

# The init_kwargs of the running tracer in json, for its child processes.
# Set by install_all_hooks().
ENV_NAME = "VIZTRACER_CHILD_KWARGS"

_called = False


def start() -> None:
    # Python can process the same .pth file twice, for example when both lib and
    # its symlink lib64 are site directories, or in site.addsitedir(). Only the
    # first call is at startup, a later one could be while a tracer is running.
    global _called
    if _called:
        return
    _called = True

    # With -S this can be the first call, in a process that's already traced
    if "__viz_tracer__" in vars(builtins):
        return

    # -E and -I promise that the environment doesn't affect Python
    if ENV_NAME not in os.environ or sys.flags.ignore_environment:
        return

    # Subinterpreters run this too, their process has been handled
    if not _is_main_interpreter():
        return

    # If this process is traced, install_all_hooks() sets it again
    config = os.environ.pop(ENV_NAME)
    should_trace, process_name = _inspect_command()
    if should_trace:
        _trace(config, process_name)


def _is_main_interpreter() -> bool:
    try:
        import _interpreters as interpreters  # type: ignore
    except ImportError:
        try:
            import _xxsubinterpreters as interpreters  # type: ignore
        except ImportError:
            return True
    return bool(interpreters.get_current() == interpreters.get_main())


def _inspect_command() -> tuple[bool, str | None]:
    # Returns (should_trace, process_name).
    # sys.argv is ["-c", *args], ["-m", *args] or [script, *args] at this point
    name = sys.argv[0] if sys.argv else ""
    if name in ("-c", "-m"):
        # The code or the module is right before args. It can be in the same
        # argument as the option: -mmodule
        target = sys.orig_argv[-len(sys.argv)]
        if name == "-m":
            module = target
            if module.startswith("-"):
                module = module[module.index("m") + 1 :]
            return module.split(".")[0] != "viztracer", module
        if "--multiprocessing-fork" in sys.argv:
            # On Windows, patch_multiprocessing() traces it. The name is the one
            # of the multiprocessing.Process.
            return "import patch_spawned_process" not in target, None
        # The helpers of multiprocessing and loky don't quit before the main
        # process, which would wait for them. The patches handle forkserver.
        import re

        helper = r"from [\w.]*(resource_tracker|forkserver) import main; ?main\("
        return re.search(helper, target) is None, "python -c"
    if sys.flags.interactive or (name == "" and os.isatty(0)):
        return False, None
    # The viztracer command creates its own tracer
    is_viztracer = os.path.basename(name).removesuffix(".exe") == "viztracer"
    return not is_viztracer, name or "python"


def _trace(config: str, process_name: str | None) -> None:
    import contextlib
    import json

    from viztracer import VizTracer

    kwargs = json.loads(config)
    # Connect first, creating a tracer changes the process. The tracer that set
    # the variable may be long gone. The user didn't ask to trace this process,
    # so don't print anything.
    try:
        connection = VizTracer._open_report_connection(
            # Another program could listen on the port by now
            kwargs["report_endpoint"],
            timeout=10,
        )
    except (OSError, ValueError):
        return
    try:
        # Another program may parse the output of this one
        with contextlib.redirect_stdout(sys.stderr):
            tracer = VizTracer(**kwargs, process_name=process_name, _early=True)
    except SystemExit:
        # A plugin can't be imported, for example because the directory of the
        # script isn't in sys.path yet. Exiting now would be a fatal error.
        builtins.__dict__.pop("__viz_tracer__", None)
        connection[1].close()
        return
    tracer.report_socket, tracer.report_socket_file = connection
    tracer.register_exit()
    tracer.start()
    _clear_before_main(tracer)


def _clear_before_main(tracer: "VizTracer") -> None:
    # Python is still starting. Drop these events when it runs the program.
    # A program that embeds Python may not have such an event, it keeps them.
    done = False

    def audit_hook(event: str, args: tuple[object, ...]) -> None:
        # Audit hooks can't be removed
        nonlocal done
        if not done and event.startswith("cpython.run_"):
            done = True
            if tracer._started:
                tracer._stop()
                tracer.clear()
                tracer.reset_stack()
                if tracer.log_sparse:
                    tracer._start_sparse()
                else:
                    tracer._start()

    sys.addaudithook(audit_hook)
