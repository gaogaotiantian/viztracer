# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt


import contextlib
import datetime
import errno
import os
import re
import sys
from collections.abc import Iterator
from types import FrameType
from typing import IO, Any, Callable, Literal, Sequence

# Windows macros
STILL_ACTIVE = 0x103
ERROR_ACCESS_DENIED = 0x5
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


class _bcolors:
    HEADER = "\033[95m"
    OKBLUE = "\033[94m"
    OKGREEN = "\033[92m"
    WARNING = "\033[93m"
    FAIL = "\033[91m"
    ENDC = "\033[0m"
    BOLD = "\033[1m"
    UNDERLINE = "\033[4m"


bcolors = _bcolors()


color_support = True


if sys.platform == "win32":
    try:
        # https://stackoverflow.com/questions/36760127/...
        # how-to-use-the-new-support-for-ansi-escape-sequences-in-the-windows-10-console
        from ctypes import windll

        kernel32 = windll.kernel32
        kernel32.SetConsoleMode(kernel32.GetStdHandle(-11), 7)
    except Exception:  # pragma: no cover
        color_support = False


def safe_print(*args: Any, **kwargs: Any) -> None:
    # A status message should never stop us from saving the trace,
    # even if the traced program closed or broke stdout
    try:
        print(*args, **kwargs)
    except (OSError, ValueError):
        pass


def color_print(
    color: Literal["HEADER", "OKBLUE", "OKGREEN", "WARNING", "FAIL"],
    s: str,
    **kwargs: Any,
) -> None:
    if color_support:
        safe_print(bcolors.__getattribute__(color) + s + bcolors.ENDC, **kwargs)
    else:  # pragma: no cover
        safe_print(s, **kwargs)


_same_line_print_end = ""


def set_same_line_print_end(end: str) -> None:
    global _same_line_print_end
    _same_line_print_end = end


def same_line_print(s: str, width: int = 80, **kwargs: Any) -> None:
    safe_print(f"\r{'':<{width}}", end="")  # clear the line
    safe_print(f"\r{s}", end=_same_line_print_end, flush=True, **kwargs)


def print_report_messages(
    messages: list[tuple[str, dict[str, Any]]], verbose: int
) -> None:
    # messages are (type, args) with the types handled below
    if verbose > 0:
        same_line_print("")
    for msg_type, msg_args in messages:
        # Always warn about lost data, even with --quiet
        if msg_type == "overflow":
            color_print(
                "WARNING",
                "\nCircular buffer is full, you lost some early data, "
                "but you still have the most recent data.\n"
                '    If you need more buffer, use "viztracer --tracer_entries <entry_number>"\n'
                "    Or, you can try the filter options to filter out some data you don't need\n",
                file=sys.stderr,
            )
        elif msg_type == "truncated":
            pids = ", ".join(str(pid) for pid in msg_args["pids"])
            color_print(
                "WARNING",
                "\nSome processes were killed or still running before they sent their "
                f"whole trace, you lost their latest data.\n    Process ids: {pids}\n",
                file=sys.stderr,
            )
        elif msg_type == "invalid_json":
            paths = "".join(f"    {path}\n" for path in msg_args["paths"])
            color_print(
                "WARNING",
                "\nFound and ignored invalid json file, you may lost some process data.\n"
                f"Invalid json file:\n{paths}",
                file=sys.stderr,
            )
        elif verbose <= 0:
            continue
        elif msg_type == "total_entries":
            safe_print(f"Total Entries: {msg_args['total_entries']}")
        elif msg_type == "view_command":
            report_abspath = os.path.abspath(msg_args["output_file"])
            safe_print("Use the following command to open the report:")
            if " " in report_abspath:
                color_print("OKGREEN", f'vizviewer "{report_abspath}"')
            else:
                color_print("OKGREEN", f"vizviewer {report_abspath}")


def check_report_name(output_file: Any) -> None:
    if not isinstance(output_file, str):
        raise ValueError("output_file should be a string")
    if output_file.endswith(".html"):
        raise ValueError(
            "Only json and gz are supported. HTML output was removed in 2.0, "
            "save a .json or .json.gz file and open it with vizviewer"
        )
    if not output_file.endswith((".json", ".gz")):
        raise ValueError("Only json and gz are supported")


def unique_file_name(exec_name: str) -> str:
    # Get the base name of the executable
    filename = os.path.basename(exec_name)

    # Remove the extension
    filename = filename.split(".")[0]

    d = datetime.datetime.now()
    return "_".join(
        [
            f"{filename}",
            f"{d.year}{d.month:02d}{d.day:02d}",
            f"{d.hour:02d}{d.minute:02d}{d.second:02d}",
            f"{os.getpid()}.json",
        ]
    )


def compare_version(ver1: str, ver2: str) -> int:
    # assuming ver1, ver2 are both str and in a pattern of
    # major.minor.micro with only numbers
    # return 1 if ver1 > ver2
    # return 0 if ver1 == ver2
    # return -1 if ver1 < ver2
    tuple1 = tuple((int(v) for v in ver1.split(".")))
    tuple2 = tuple((int(v) for v in ver2.split(".")))

    if tuple1 > tuple2:
        return 1
    elif tuple1 == tuple2:
        return 0
    else:
        return -1


def time_str_to_us(t_s: str) -> float:
    # t_s is a string representing a time
    # Should be [0-9\.]+([mun]?s)?
    #   ex. 300ns 23.5 .2ms
    # We need to convert it to us
    m = re.fullmatch(r"([0-9\.]+)([mun]?s)?", t_s)
    if m:
        try:
            val = float(m.group(1))
        except ValueError:
            raise ValueError(f"Can't convert {t_s} to time")
        unit = m.group(2)
        if unit == "s":
            val *= 1e6
        elif unit == "ms":
            val *= 1e3
        elif unit == "ns":
            val *= 1e-3
        return val
    else:
        raise ValueError(f"Can't convert {t_s} to time")


# https://github.com/giampaolo/psutil
def pid_exists(pid: int) -> bool:
    """Check whether pid exists in the current process table."""
    if pid < 0:
        return False
    if pid == 0:
        # According to "man 2 kill" PID 0 refers to every process
        # in the process group of the calling process.
        # On certain systems 0 is a valid PID but we have no way
        # to know that in a portable fashion.
        # On Windows, 0 is an idle process buw we don't need to
        # check it here
        raise ValueError("invalid PID 0")
    if sys.platform == "win32":
        # Windows
        import ctypes

        kernel32 = ctypes.windll.kernel32

        process = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
        if not process:
            if kernel32.GetLastError() == ERROR_ACCESS_DENIED:
                # Access is denied, which means there's a process.
                # Usually it's impossible to run here in viztracer.
                return True  # pragma: no cover
            else:
                return False

        exit_code = ctypes.c_ulong()
        out = kernel32.GetExitCodeProcess(process, ctypes.byref(exit_code))
        kernel32.CloseHandle(process)
        # nonzero return value means the function succeeds
        if out:
            if exit_code.value == STILL_ACTIVE:
                # According to documents of GetExitCodeProcess.
                # If a thread returns STILL_ACTIVE (259) as an error code,
                # then applications that test for that value could interpret
                # it to mean that the thread is still running, and continue
                # to test for the completion of the thread after the thread
                # has terminated, which could put the application into an
                # infinite loop.
                return True
            else:
                return False
        else:  # pragma: no cover
            if kernel32.GetLastError() == ERROR_ACCESS_DENIED:
                # Access is denied, which means there's a process.
                # Usually it's impossible to run here in viztracer.
                return True
        return False  # pragma: no cover
    else:
        # UNIX
        try:
            os.kill(pid, 0)
        except OSError as err:
            if err.errno == errno.ESRCH:
                # ESRCH == No such process
                return False
            elif err.errno == errno.EPERM:
                # EPERM clearly means there's a process to deny access to
                return True
            else:  # pragma: no cover
                # According to "man 2 kill" possible error values are
                # (EINVAL, EPERM, ESRCH)
                raise
        else:
            return True


def frame_stack_has_func(
    frame: FrameType | None, funcs: Sequence[Callable[..., Any]]
) -> bool:
    # Whether any of the python functions is running in the stack of frame
    while frame:
        if any(frame.f_code == func.__code__ for func in funcs):
            return True
        frame = frame.f_back
    return False


@contextlib.contextmanager
def replace_file(path: str, mode: int = 0o666) -> Iterator[IO[bytes]]:
    """Open a new file that takes the place of `path` when the block ends.

    If the block fails, `path` stays as it was. As with `open`, the umask
    applies to `mode`, and a symlink is followed.
    """
    path = os.path.realpath(path)
    tmp = f"{path}.{os.getpid()}.tmp"
    f = open(tmp, "xb", opener=lambda name, flags: os.open(name, flags, mode))
    try:
        with f:
            yield f
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def format_size(n: float) -> str:
    if n < 1024:
        return f"{n} bytes"
    for unit in ("KiB", "MiB", "GiB"):
        n /= 1024
        if n < 1024:
            break
    return f"{n:.1f} {unit}"
