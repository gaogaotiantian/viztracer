# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

import gzip
import json
import re
import zlib
from typing import Any

from .errors import UnsupportedTraceError
from .paths import PathAnonymizer


class Report:
    """A VizTracer 2.0.0+ report on its way to viztracer.dev."""

    def __init__(self, data: Any) -> None:
        metadata = data.get("metadata") if isinstance(data, dict) else None
        events = data.get("traceEvents") if isinstance(data, dict) else None
        if (
            not isinstance(metadata, dict)
            or not isinstance(events, list)
            or not all(isinstance(event, dict) for event in events)
        ):
            raise UnsupportedTraceError(
                "This is not a report from VizTracer 2.0.0 or newer."
            )
        version = str(metadata.get("viztracer_version"))
        major = re.match(r"[0-9]+(?=\.)", version)
        # Before 2.0.0, the source code was stored in a top-level "file_info".
        if major is None or int(major[0]) < 2 or "file_info" in data:
            raise UnsupportedTraceError(
                "Only reports from VizTracer 2.0.0 or newer are supported "
                f"(this one is from {version}). Record the trace again."
            )
        self.data: dict[str, Any] = data
        self.events: list[dict[str, Any]] = events
        self.metadata: dict[str, Any] = metadata
        file_info = metadata.get("viztracer_file_info") or {}
        self.files: dict[str, Any] = file_info.get("files") or {}
        self.functions: dict[str, Any] = file_info.get("functions") or {}
        self._raw: bytes | None = None
        self._compressed: bytes | None = None

    @classmethod
    def read(cls, path: str) -> "Report":
        """Read a .json or gzipped report. It is uploaded as it is in the file."""
        with open(path, "rb") as f:
            content = f.read()
        is_gzip = content.startswith(b"\x1f\x8b")
        try:
            raw = gzip.decompress(content) if is_gzip else content
            data = json.loads(raw, object_pairs_hook=cls._unique_keys)
        except (gzip.BadGzipFile, EOFError, zlib.error, ValueError) as e:
            raise UnsupportedTraceError(f"This is not a JSON report: {e}") from None
        report = cls(data)
        report._raw = raw
        report._compressed = content if is_gzip else None
        return report

    @staticmethod
    def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        """Refuse a repeated key: only the last value is seen here, so source
        code in an earlier one would be uploaded without anyone noticing."""
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("an object has the same key twice")
        return result

    def raw(self) -> bytes:
        if self._raw is None:
            self._raw = json.dumps(self.data, separators=(",", ":")).encode()
        return self._raw

    def compressed(self) -> bytes:
        if self._compressed is None:
            self._compressed = gzip.compress(self.raw(), compresslevel=6)
        return self._compressed

    def summary(self) -> dict[str, Any]:
        """The numbers the website shows for a trace."""
        timed = [event for event in self.events if event.get("ts") is not None]
        start = min((event["ts"] for event in timed), default=0)
        end = max((event["ts"] + event.get("dur", 0) for event in timed), default=0)
        threads = {(event.get("pid"), event.get("tid")) for event in self.events}
        return {
            "eventCount": len(self.events),
            # The service refuses larger numbers.
            "durationMs": min(max(end - start, 0) / 1000, 86_400_000),
            "processCount": min(len({pid for pid, _ in threads}), 100_000),
            "threadCount": min(len(threads), 100_000),
            "viztracerVersion": self.metadata["viztracer_version"],
            "overflow": bool(self.metadata.get("viztracer_overflow")),
        }

    def scrub(self, strip_source: bool, anonymize_paths: bool) -> "Report":
        """Return a scrubbed copy; see `scrub_trace`."""
        events = self.events
        files = {} if strip_source else self.files
        functions = self.functions
        if anonymize_paths:
            paths = PathAnonymizer(
                names=(e.get("name", "") for e in events if e.get("ph") == "X"),
                paths=[*self.files, *(path for path, *_ in functions.values())],
            )
            events = [self._anonymize_event(event, paths) for event in events]
            files = {paths.rewrite(path): source for path, source in files.items()}
            functions = {
                paths.rewrite_name(name): [paths.rewrite(path), *line]
                for name, (path, *line) in functions.items()
            }
        metadata = dict(self.metadata)
        if "viztracer_file_info" in metadata:
            metadata["viztracer_file_info"] = {"files": files, "functions": functions}
        return Report({**self.data, "traceEvents": events, "metadata": metadata})

    @staticmethod
    def _anonymize_event(
        event: dict[str, Any], paths: PathAnonymizer
    ) -> dict[str, Any]:
        name = event.get("name", "")
        args = event.get("args")
        if name == "process_name" and args and "name" in args:
            # This can be the path of the script.
            return {**event, "args": {**args, "name": paths.rewrite(args["name"])}}
        return {**event, "name": paths.rewrite_name(name)}


def scrub_trace(
    trace: dict[str, Any], *, strip_source: bool = True, anonymize_paths: bool = True
) -> dict[str, Any]:
    """Return a copy of a loaded report with private details removed.

    `strip_source` removes the source code stored in the report.
    `anonymize_paths` replaces the project, library, standard library and
    home folders in recorded paths with short names such as ``<project>/``.

    The input is not changed; parts that need no change are shared with the
    result. Function arguments, return values and print, logging and audit
    events are never touched, so a scrubbed trace can still hold private data.
    """
    return Report(trace).scrub(strip_source, anonymize_paths).data
