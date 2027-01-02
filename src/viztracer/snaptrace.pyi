# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

from types import FrameType
from typing import Any, BinaryIO, Callable, Literal, TypedDict

class DumpResult(TypedDict):
    """What Tracer.dump() returns about the events it wrote."""

    # The circular buffer wrapped around, the earliest events are lost
    overflow: bool
    # Events from the buffer
    total_entries: int
    # total_entries plus the process/thread name metadata events
    event_count: int
    # "name (file:lineno)" of each python function -> [file, lineno]
    functions: dict[str, list[Any]]

class Tracer:
    # Settings. They can't be changed while tracing (RuntimeError).
    max_stack_depth: int
    include_files: list[str] | None
    exclude_files: list[str] | None
    ignore_c_function: bool
    ignore_frozen: bool
    verbose: int
    lib_file_path: str
    # Set in microseconds, but read back in nanoseconds
    min_duration: float
    log_func_retval: bool
    log_func_args: bool
    log_async: bool
    trace_self: bool
    log_only: bool
    # In seconds, above 0 turns on the streaming mode
    stream_interval: float
    # Called with each argument/return value to get its string
    log_func_repr: Callable[[Any], str] | None

    def __init__(self, tracer_entries: int, /) -> None: ...
    def threadtracefunc(self, frame: FrameType, event: str, arg: Any, /) -> None:
        """the profile function for sys.setprofile()"""
        ...

    def start(self) -> None: ...
    def _start_sparse(self) -> None: ...
    def _clear_after_fork(self) -> None: ...
    def _claim(self) -> None: ...
    def _control_enter(self) -> None: ...
    def _control_exit(self) -> None: ...
    def stop(self, stop_option: Literal["flush_as_finish"] | None, /) -> None: ...
    def resume(self) -> None: ...
    def pause(self) -> bool:
        """pause tracing in this thread, False if it was not tracing"""
        ...

    def _has_events(self) -> bool: ...
    def clear(self) -> None: ...
    def dump(
        self, f: BinaryIO, pid: int, process_name: str, consume: bool = True
    ) -> DumpResult:
        """write the buffer to f as comma-separated JSON events, no brackets.
        The buffer is emptied unless consume is False"""
        ...

    def _dump_and_swap(
        self, f: BinaryIO, pid: int, process_name: str, all_names: bool, /
    ) -> DumpResult | None:
        """dump() while tracing, in streaming mode. None if there are no events.
        Without all_names, only with the thread names that no previous call had"""
        ...

    def setignorestackcounter(self, value: int, /) -> int:
        """set the ignore stack depth of this thread, return the previous one"""
        ...

    def _log_only_enter(self, depth: int, /) -> tuple[int, int] | None: ...
    def _log_only_exit(self, saved: tuple[int, int] | None, /) -> None: ...
    def reset_stack(self) -> None: ...
    def getts(self) -> float:
        """current timestamp in microseconds"""
        ...

    def get_base_time(self) -> int:
        """epoch time of timestamp 0, in nanoseconds"""
        ...

    def add_func_args(self, key: str, value: Any) -> None: ...
    def get_func_args(self) -> dict[str, Any] | None: ...
    def add_raw(self, raw: dict[str, Any]) -> None:
        """add an event in Chrome Trace Event Format as is"""
        ...

    def add_object(
        self,
        ph: Literal["N", "O", "D"],
        obj_id: str,
        name: str,
        args: dict[str, Any] | None = None,
    ) -> None: ...
    # The values of args are numbers
    def add_counter(self, name: str, args: dict[str, Any]) -> None: ...
    def add_instant(
        self, name: str, args: Any = None, scope: Literal["g", "p", "t"] = "g"
    ) -> None: ...
    def set_sync_marker(self) -> None:
        """set current timestamp to synchronization marker"""
        ...

    def get_sync_marker(self) -> float | None:
        """get synchronization marker or None if not set"""
        ...
