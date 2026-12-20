# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

import gc
import io
import json
import logging
import os
import sys
import time
from unittest import TestCase

from viztracer import VizTracer

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s: %(message)s",
)


class InMemoryTracer(VizTracer):
    # VizTracer.__exit__ stops the tracer and then calls save(). Parsing here
    # instead of writing the default output file keeps the trace in memory.
    # A helper that stops the tracer itself (e.g. a @contextmanager) would
    # add its own unfinished frames to the trace.
    def save(self, output_file=None, **kwargs):
        if output_file is None:
            self.parse()
        else:
            super().save(output_file, **kwargs)


class BaseTmpl(TestCase):
    trace_test_time = os.getenv("GITHUB_ACTION") and not os.getenv("COVERAGE_RUN")
    pkg_config = None

    @classmethod
    def setUpClass(cls):
        if cls.trace_test_time:
            cls._test_time_events = []

    @classmethod
    def tearDownClass(cls):
        if cls.trace_test_time:
            if os.path.exists("test_time_trace.json"):
                with open("test_time_trace.json", "r") as f:
                    trace = json.load(f)
            else:
                trace = {"traceEvents": []}
            trace["traceEvents"].extend(cls._test_time_events)

            with open("test_time_trace.json", "w") as f:
                json.dump(trace, f)

    def setUp(self):
        logging.info("=" * 60)
        logging.info(f"{self.id()} start")
        self.stdout = io.StringIO()
        self.stdout_orig, sys.stdout = sys.stdout, self.stdout
        if self.trace_test_time:
            self._test_start_time = time.time()

    def tearDown(self):
        if self.trace_test_time:
            test_duration = time.time() - self._test_start_time
            self._test_time_events.append(
                {
                    "name": self.id(),
                    "cat": "test",
                    "ph": "X",
                    "ts": self._test_start_time * 1e6,
                    "dur": test_duration * 1e6,
                }
            )
        sys.stdout = self.stdout_orig
        logging.info(f"{self.id()} finish")
        gc.collect()

    def trace(self, **kwargs):
        """Trace the body of the with block; tracer.data is ready after it exits."""
        return InMemoryTracer(verbose=0, **kwargs)

    def dbgPrint(self, *args, **kwargs):
        print(*args, file=self.stdout_orig, **kwargs)

    def getProcessNumber(self, data):
        pids = set()
        for event in data["traceEvents"]:
            if "pid" in event:
                pids.add(event["pid"])
        return len(pids)

    def assertEventNumber(self, data, expected_entries):
        entries = [entry for entry in data["traceEvents"] if entry["ph"] != "M"]
        entries_count = len(entries)
        self.assertEqual(
            entries_count,
            expected_entries,
            f"Event number incorrect, {entries_count}(expected {expected_entries}) - {entries}",
        )

    def functionInEvents(self, data, func_name):
        for event in data["traceEvents"]:
            if event["ph"] == "X" and func_name in event["name"]:
                return True
        return False

    def assertFunctionInEvents(self, data, func_name):
        if not self.functionInEvents(data, func_name):
            raise AssertionError(f"Function {func_name} not found in trace events")

    def assertFunctionNotInEvents(self, data, func_name):
        if self.functionInEvents(data, func_name):
            raise AssertionError(f"Function {func_name} found in trace events")

    def assertFileExists(self, path, timeout=None, msg=None):
        err_msg = f"file {path} does not exist!"
        if msg is not None:
            err_msg = f"file {path} does not exist! {msg}"
        if timeout is None:
            if not os.path.exists(path):
                raise AssertionError(err_msg)
        else:
            start = time.time()
            while True:
                if os.path.exists(path):
                    return
                elif time.time() - start > timeout:
                    raise AssertionError(err_msg)
                else:
                    time.sleep(0.5)

    def assertFileNotExist(self, path):
        if os.path.exists(path):
            raise AssertionError(f"file {path} does exist!")

    def assertTrueTimeout(self, func, timeout):
        start = time.time()
        while True:
            try:
                func()
                break
            except AssertionError as e:
                if time.time() - start > timeout:
                    raise e
