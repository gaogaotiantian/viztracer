# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

import gzip
import importlib
import json
import re
import tokenize
from types import TracebackType
from typing import TYPE_CHECKING, Any, BinaryIO, Mapping, NotRequired, TypedDict, cast

from viztracer.snaptrace import Tracer

from . import __version__

if TYPE_CHECKING:
    # Only in the stub of the C module
    from viztracer.snaptrace import DumpResult  # pragma: no cover

# An event in Chrome Trace Event Format
Event = dict[str, Any]
# "name (file:lineno)" of a function -> [file, lineno], or None if the
# location is only known from the name
Functions = dict[str, list[Any] | None]


class Trailer(TypedDict):
    """
    What follows the events in a chunk that a traced process sends to the
    report server, see VizTracer.save() and ReportServer._read_chunks()
    """

    metadata: dict[str, Any]
    functions: Functions
    total_events: int
    plugin_metadata: NotRequired[dict[str, Any]]
    # Only from the process that started the report server
    output_file: NotRequired[str]
    exiting: NotRequired[bool]
    # The process that sent it, only in a chunk that isn't the last one
    pid: NotRequired[int]


class EventWriter:
    """Write comma-separated events and collect their metadata."""

    def __init__(self, file: BinaryIO) -> None:
        self.file = file
        self.first = True
        self.metadata: dict[str, Any] | None = None
        self.plugin_metadata: dict[str, Any] = {}
        self.functions: Functions = {}
        # file path -> [source, line count]
        self.files: dict[str, list[Any]] = {}
        self.total_events = 0

    @staticmethod
    def load_torch(path: str, base_times: list[tuple[int, int]]) -> list[Event]:
        with open(path, encoding="utf-8") as f:
            trace = json.load(f)
        epoch_0, base_0 = base_times[0]  # Epoch and tracer base time, in ns.
        epoch_1, base_1 = base_times[-1]  # Interpolate their clock drift.
        drift = (base_1 - base_0) / (epoch_1 - epoch_0) if epoch_1 > epoch_0 else 0
        torch_offset = trace.get("baseTimeNanoseconds", 0)  # Zero before torch 2.4.
        offset_diff = (torch_offset - base_0) / 1000
        epoch_diff = (torch_offset - epoch_0) / 1000
        for event in trace["traceEvents"]:
            if "ts" in event:
                event["ts"] += offset_diff - (epoch_diff + event["ts"]) * drift
            if event["ph"] == "M":
                event.pop("ts", None)  # Avoid overwriting process and thread names.
        return trace["traceEvents"]

    def _separator(self) -> None:
        if self.first:
            self.first = False
        else:
            self.file.write(b",")

    def _add_metadata(
        self, metadata: dict[str, Any], functions: Mapping[str, list[Any] | None]
    ) -> None:
        info = metadata.get("viztracer_file_info", {})
        self.files.update(info.get("files", {}))
        self.functions.update(info.get("functions", {}))
        if self.metadata is None:
            self.metadata = dict(metadata)
        else:  # Other metadata, including the sync marker, stays from the first.
            if metadata.get("viztracer_overflow", False):
                self.metadata["viztracer_overflow"] = True
            if truncated := metadata.get("viztracer_truncated_pids"):
                self.metadata["viztracer_truncated_pids"] = [
                    *self.metadata.get("viztracer_truncated_pids", []),
                    *truncated,
                ]
            if metadata.get("viztracer_base_time_ns") is not None:
                self.metadata["viztracer_base_time_ns"] = metadata[
                    "viztracer_base_time_ns"
                ]
        for name, location in functions.items():
            if location is not None or name not in self.functions:
                self.functions[name] = location

    def add_dump(
        self, tracer: Tracer, pid: int, process_name: str, metadata: dict[str, Any]
    ) -> "DumpResult":
        self._separator()
        result = tracer.dump(self.file, pid, process_name)
        metadata = {"viztracer_overflow": result["overflow"], **metadata}
        self._add_metadata(metadata, result["functions"])
        self.total_events += result["event_count"]
        return result

    def add_events(self, events: list[Event], metadata: dict[str, Any]) -> None:
        functions: dict[str, None] = {}
        for start in range(0, len(events), 10000):
            self._separator()
            self.file.write(
                json.dumps(events[start : start + 10000])[1:-1].encode("utf-8")
            )
        for event in events:
            if event["ph"] == "X":
                functions[event["name"]] = None
        self.total_events += len(events)
        self._add_metadata(metadata, functions)

    def add_trace(
        self,
        source: BinaryIO,
        size: int,
        metadata: dict[str, Any],
        functions: Mapping[str, list[Any] | None] = {},
    ) -> None:
        if size:
            self._separator()
            while size:
                block = source.read(min(size, 1024 * 1024))
                if not block:  # pragma: no cover
                    raise EOFError("Trace file was truncated while combining")
                self.file.write(block)
                size -= len(block)
        self._add_metadata(metadata, functions)

    def add_chunk(self, source: BinaryIO, size: int, trailer: Trailer) -> None:
        # source is at the events of the chunk, size is their size
        self.add_trace(source, size, trailer["metadata"], trailer["functions"])
        self.total_events += trailer["total_events"]
        self.plugin_metadata.update(trailer.get("plugin_metadata", {}))


class ReportWriter(EventWriter):
    """Stream events into a JSON or gzip report."""

    def __init__(self, path: str, file_info: bool = True) -> None:
        file = gzip.open(path, "wb") if path.endswith(".gz") else open(path, "wb")
        super().__init__(cast(BinaryIO, file))
        self.file_info = file_info
        self.file.write(b'{"traceEvents":[')

    @staticmethod
    def get_source_from_filename(filename: str) -> str | None:
        if filename.startswith("<frozen "):
            match = re.match(r"<frozen (.*)>", filename)
            if not match:
                return None
            try:
                module = importlib.import_module(match.group(1))
            except ImportError:
                return None
            if not getattr(module, "__file__", None):
                return None
            filename = cast(str, module.__file__)
        try:
            with tokenize.open(filename) as f:
                return f.read()
        except Exception:
            return None

    def __enter__(self) -> "ReportWriter":
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        try:
            if exc_type is None:
                metadata = {
                    "viztracer_version": __version__,
                    **(self.metadata or {}),
                    **self.plugin_metadata,
                }
                if self.file_info:
                    files = self.files
                    functions = {}
                    for name, location in self.functions.items():
                        if location is None:
                            match = re.match(r".*\((.*):([0-9]*)\)", name)
                            if match is None:
                                continue
                            path, lineno = match.group(1), int(match.group(2))
                        else:
                            path, lineno = location
                        if path not in files:
                            content = self.get_source_from_filename(path)
                            if content is None:
                                continue
                            files[path] = [content, content.count("\n")]
                        functions[name] = [path, lineno]
                    metadata["viztracer_file_info"] = {
                        "files": files,
                        "functions": functions,
                    }
                self.file.write(b'],"metadata":')
                self.file.write(json.dumps(metadata).encode("utf-8"))
                self.file.write(b"}")
        finally:
            self.file.close()
