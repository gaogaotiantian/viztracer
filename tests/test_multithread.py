# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

import sys
import threading
import time
import unittest

from viztracer import VizTracer, get_tracer, ignore_function

from .base_tmpl import BaseTmpl
from .cmdline_tmpl import CmdlineTmpl


def fib(n):
    if n < 2:
        return 1
    time.sleep(0.000001)
    return fib(n - 1) + fib(n - 2)


class MyThread(threading.Thread):
    def run(self):
        fib(10)


class MyThreadTraceAware(threading.Thread):
    def run(self):
        get_tracer().enable_thread_tracing()
        fib(10)


class TestMultithread(BaseTmpl):
    def test_basic(self):
        tracer = VizTracer(max_stack_depth=4, verbose=0)
        tracer.start()

        thread1 = MyThread()
        thread2 = MyThread()
        thread3 = MyThread()
        thread4 = MyThread(name="named-thread")

        thread1.start()
        thread2.start()
        thread3.start()
        thread4.start()

        threads = [thread1, thread2, thread3, thread4]

        for thread in threads:
            thread.join()

        tracer.stop()
        entries = tracer.parse()
        self.assertGreater(entries, 170)

        metadata = [e for e in tracer.data["traceEvents"] if e["ph"] == "M"]
        self.assertEqual(len([e for e in metadata if e["name"] == "process_name"]), 1)
        self.assertEqual(len([e for e in metadata if e["name"] == "thread_name"]), 5)
        thread_names = [
            e["args"]["name"] for e in metadata if e["name"] == "thread_name"
        ]
        self.assertIn("named-thread", thread_names)

    def test_pause_per_thread(self):
        for options in ({}, {"ignore_c_function": True}):
            with self.subTest(options=options):
                tracer = VizTracer(verbose=0, **options)
                paused = threading.Event()

                def worker_call():
                    pass

                def worker():
                    paused.wait()
                    worker_call()

                def call_while_paused():
                    pass

                def call_after_resume():
                    pass

                def main():
                    thread = threading.Thread(target=worker)
                    thread.start()
                    tracer.pause()
                    paused.set()
                    call_while_paused()
                    thread.join()
                    tracer.resume()
                    call_after_resume()

                tracer.start()
                main()
                tracer.stop()
                tracer.parse()
                self.assertFunctionInEvents(tracer.data, "worker_call")
                self.assertFunctionInEvents(tracer.data, "call_after_resume")
                self.assertFunctionNotInEvents(tracer.data, "call_while_paused")

    def test_pause_preserves_stack_depth(self):
        tracer = VizTracer(max_stack_depth=2, verbose=0)

        def visible():
            pass

        @ignore_function(tracer=tracer)
        def ignored():
            pass

        def outer():
            visible()
            ignored()
            visible()

        tracer.start()
        outer()
        tracer.stop()
        tracer.parse()
        self.assertEventNumber(tracer.data, 3)

    def test_with_small_buffer(self):
        tracer = VizTracer(tracer_entries=300, verbose=0)
        tracer.start()

        thread1 = MyThread()
        thread2 = MyThread()
        thread3 = MyThread()
        thread4 = MyThread()

        thread1.start()
        thread2.start()
        thread3.start()
        thread4.start()

        threads = [thread1, thread2, thread3, thread4]

        for thread in threads:
            thread.join()

        tracer.stop()
        entries = tracer.parse()
        self.assertEqual(entries, 300)

    @unittest.skipIf(
        sys.version_info >= (3, 12), "We always enable threading trace in Python 3.12+"
    )
    def test_manual_tracefunc(self):
        tracer = VizTracer(max_stack_depth=4, verbose=0)
        tracer.start()
        # Force disable threading trace
        threading.setprofile(None)

        threads = [MyThread() for _ in range(4)]

        for thread in threads:
            thread.start()

        for thread in threads:
            thread.join()

        tracer.stop()
        entries = tracer.parse()
        self.assertLess(entries, 180)

        metadata = [e for e in tracer.data["traceEvents"] if e["ph"] == "M"]
        self.assertEqual(len([e for e in metadata if e["name"] == "process_name"]), 1)
        self.assertEqual(len([e for e in metadata if e["name"] == "thread_name"]), 1)

        tracer.clear()

        tracer.start()

        threads = [MyThreadTraceAware() for _ in range(4)]

        for thread in threads:
            thread.start()

        for thread in threads:
            thread.join()

        tracer.stop()
        entries = tracer.parse()
        self.assertGreater(entries, 180)

        metadata = [e for e in tracer.data["traceEvents"] if e["ph"] == "M"]
        self.assertEqual(len([e for e in metadata if e["name"] == "process_name"]), 1)
        self.assertEqual(len([e for e in metadata if e["name"] == "thread_name"]), 5)


file_log_sparse = """
import threading
from viztracer import log_sparse

class MyThreadSparse(threading.Thread):
    def run(self):
        self.sparse_func()

    @log_sparse
    def sparse_func(self):
        return 0

thread1 = MyThreadSparse()
thread2 = MyThreadSparse()

thread1.start()
thread2.start()

threads = [thread1, thread2]

for thread in threads:
    thread.join()
"""


class TestMultithreadCmdline(CmdlineTmpl):
    def test_with_log_sparse(self):
        self.template(
            ["viztracer", "-o", "result.json", "--log_sparse", "cmdline_test.py"],
            expected_output_file="result.json",
            script=file_log_sparse,
            expected_entries=2,
        )

    def test_trace_after_thread_start(self):
        script = """
            import queue
            import sys
            import threading
            from viztracer import VizTracer, get_tracer
            def fib(n):
                if n <= 1:
                    return n
                return fib(n - 1) + fib(n - 2)

            def target(q):
                def inner():
                    q.get()
                    q.get()
                inner()
                if sys.version_info < (3, 12):
                    get_tracer().enable_thread_tracing()
                fib(10)

            q1 = queue.Queue()
            q2 = queue.Queue()
            thread1 = threading.Thread(target=target, args=(q1,))
            thread2 = threading.Thread(target=target, args=(q2,))

            thread1.start()
            thread2.start()
            q1.put('check')
            q2.put('check')

            while not q1.empty() or not q2.empty():
                pass

            with VizTracer():
                q1.put('start')
                q2.put('start')
                thread1.join()
                thread2.join()
            """

        def check_func(data):
            # Main thread on MacOS does not have the same id as pid
            self.assertGreaterEqual(len(set(e["tid"] for e in data["traceEvents"])), 3)
            self.assertTrue(
                any(
                    e["name"]
                    for e in data["traceEvents"]
                    if e["name"].startswith("fib")
                )
            )

        self.template(
            [sys.executable, "cmdline_test.py"],
            expected_output_file="result.json",
            script=script,
            check_func=check_func,
        )
