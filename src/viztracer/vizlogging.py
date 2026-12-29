# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

from logging import Handler, LogRecord
from typing import Any

from .viztracer import VizTracer


class VizLoggingHandler(Handler):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._tracer: VizTracer | None = None

    def emit(self, record: LogRecord) -> None:
        if not self._tracer:
            return
        self._tracer.add_instant(f"logging - {self.format(record)}", scope="p")

    def setTracer(self, tracer: VizTracer) -> None:
        self._tracer = tracer
