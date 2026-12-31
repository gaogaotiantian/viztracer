# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

import json
import os
from typing import Any, BinaryIO

from .report_writer import ReportWriter
from .util import check_report_name, print_report_messages


def combine_reports(
    paths: list[str], output: str, align: bool = False, verbose: int = 1
) -> None:
    """Combine trace reports, copying event bytes when the footer is recognizable."""
    for path in paths:
        if not os.path.exists(path):
            raise ValueError(f"{path} does not exist")
        if not path.endswith(".json"):
            raise ValueError(f"{path} is not a json file")
    check_report_name(output)
    output = os.path.abspath(output)
    if os.path.exists(output) and any(os.path.samefile(path, output) for path in paths):
        raise ValueError("Output file must not be an input file")
    os.makedirs(os.path.dirname(output), exist_ok=True)

    def footer(source: BinaryIO) -> tuple[int, dict[str, Any]] | None:
        # The offset where the events end, and the rest of the report parsed
        header = b'{"traceEvents":['
        marker = b'],"metadata":{'
        if source.read(len(header)) != header:
            return None
        source.seek(0, os.SEEK_END)
        end = source.tell()
        pos = end
        overlap = b""
        attempts = 0
        while pos > len(header):
            start = max(len(header), pos - 1024 * 1024)
            source.seek(start)
            block = source.read(pos - start) + overlap
            index = block.rfind(marker)
            while index >= 0:
                attempts += 1
                source.seek(start + index + 2)
                try:
                    result = json.loads(b"{" + source.read())
                    if isinstance(result.get("metadata"), dict):
                        return start + index, result
                except (ValueError, UnicodeDecodeError):
                    pass
                if attempts == 4:
                    return None
                index = block.rfind(marker, 0, index)
            overlap = block[: len(marker) - 1]
            pos = start
        return None

    invalid = []
    valid = 0
    with ReportWriter(output) as writer:
        for path in paths:
            with open(path, "rb") as source:
                found = footer(source) if not align else None
                if found is not None:
                    boundary, data = found
                    events = None
                else:
                    source.seek(0)
                    try:
                        data = json.load(source)
                    except (ValueError, UnicodeDecodeError):
                        invalid.append(path)
                        continue
                    events = data.pop("traceEvents")
                metadata = data.pop("metadata", {})
                metadata.pop("viztracer_version", None)
                valid += 1
                if events is None:
                    source.seek(len(b'{"traceEvents":['))
                    writer.add_trace(source, boundary - source.tell(), metadata)
                else:
                    if align:
                        offset = metadata.get("viztracer_sync_marker")
                        if offset is None:
                            offset = min(
                                (event["ts"] for event in events if "ts" in event),
                                default=0,
                            )
                        for event in events:
                            if "ts" in event:
                                event["ts"] -= offset
                    writer.add_events(events, metadata)
        if not valid:
            raise ValueError(
                "No valid json files found"
                if invalid
                else "Can't get report of nothing"
            )
    messages: list[tuple[str, dict[str, Any]]] = []
    if invalid:
        messages.append(("invalid_json", {"paths": invalid}))
    metadata = writer.metadata or {}
    if metadata.get("viztracer_overflow"):
        messages.append(("overflow", {}))
    if pids := metadata.get("viztracer_truncated_pids"):
        messages.append(("truncated", {"pids": pids}))
    messages.append(("view_command", {"output_file": output}))
    print_report_messages(messages, verbose)
