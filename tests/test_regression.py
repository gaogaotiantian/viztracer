# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt


import asyncio
import gc
import io
import json
import multiprocessing
import os
import signal
import sys
import sysconfig
import tempfile
import textwrap
import threading
import time
import unittest
import weakref

import viztracer
from viztracer import VizTracer, ignore_function
from viztracer.snaptrace import Tracer

from .base_tmpl import BaseTmpl
from .cmdline_tmpl import CmdlineTmpl


class TestIssue1(BaseTmpl):
    def test_datetime(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            output_file = os.path.join(tmpdir, "tmp.json")
            tracer = viztracer.VizTracer(verbose=0)
            tracer.start()
            from datetime import timedelta

            timedelta(hours=5)
            tracer.stop()
            tracer.parse()
            tracer.save(output_file=output_file)

            tracer = viztracer.VizTracer(verbose=0)
            tracer.start()
            from datetime import timedelta

            timedelta(hours=5)
            tracer.stop()
            tracer.parse()
            tracer.save(output_file=output_file)


class TestStackOptimization(BaseTmpl):
    # There's an order issue in tracefunc to skip the FEE log
    # If the stack is empty(stack_top is NULL), and we entered
    # into an ignored function, ignore_stack_depth will increment.
    # However, when its corresponding exit comes, ignore_stack_depth
    # won't be decrement because the function is skipped when
    # stack is empty and it's a return function
    def test_instant(self):
        def s():
            return 0

        with tempfile.TemporaryDirectory() as tmpdir:
            with self.trace() as tracer:
                # This is a library function which will be ignored, but
                # this could trick the system into a ignoring status
                tracer.add_instant('name = {"a": 1}')
                s()
                s()
                s()
            tracer.save(os.path.join(tmpdir, "result.json"))
        self.assertEventNumber(tracer.data, 4)


class TestSegFaultRegression(BaseTmpl):
    # Without parsing, cleanup of C function had caused segfault
    def test_cleanup(self):
        tracer = VizTracer()
        tracer.start()
        _ = len([1, 2, 3])
        _ = sum([2, 3, 4])
        try:
            raise Exception("lol")
        except Exception:
            pass
        tracer.stop()
        tracer.clear()


class TestAsyncTaskLifetime(BaseTmpl):
    def test_finished_task_is_collectable(self):
        class TaskName(str):
            pass

        class Task(asyncio.Task):
            def get_name(self):
                # A task name can hold a reference back to its task.
                name = TaskName("task")
                name.task = self
                return name

        for stop_in_task in (False, True):
            for parse in (False, True):
                with self.subTest(stop_in_task=stop_in_task, parse=parse):
                    tracer = VizTracer(log_async=True, verbose=0)

                    async def task():
                        await asyncio.sleep(0)
                        if stop_in_task:
                            tracer.stop()

                    async def main():
                        t = Task(task())
                        ref = weakref.ref(t)
                        await t
                        return ref

                    tracer.start()
                    ref = asyncio.run(main())
                    tracer.stop()
                    if parse:
                        tracer.parse()
                    tracer.clear()
                    gc.collect()
                    self.assertIsNone(ref())


class TestFunctionArg(BaseTmpl):
    def test_functionarg(self):
        def f(n):
            tracer.add_func_args("input", n)
            if n < 2:
                return 1
            return f(n - 1) + f(n - 2)

        with self.trace() as tracer:
            f(5)
        inputs = set()
        for d in tracer.data["traceEvents"]:
            if d["ph"] == "X":
                inputs.add(d["args"]["input"])
        self.assertEqual(inputs, set([0, 1, 2, 3, 4, 5]))


class TestIssue21(CmdlineTmpl):
    # viztracer --run my_script --script_option
    # is not parsed correctly because the program gets confused
    # about --script_option
    def test_issue21(self):
        script = textwrap.dedent("""
            import argparse
            parser = argparse.ArgumentParser()
            parser.add_argument("--script_option", action="store_true")
            parser.add_argument("-o", action="store_true")
            options = parser.parse_args()
            print(options)
            if not options.script_option:
                exit(1)
        """)

        self.template(
            [
                "viztracer",
                "--include_files",
                "/",
                "--run",
                "cmdline_test.py",
                "--script_option",
            ],
            script=script,
        )
        self.template(
            [
                "viztracer",
                "--include_files",
                "/",
                "--",
                "cmdline_test.py",
                "--script_option",
            ],
            script=script,
        )
        self.template(
            ["viztracer", "cmdline_test.py", "--script_option"], script=script
        )
        self.template(
            ["viztracer", "--run", "cmdline_test.py", "-o", "--script_option"],
            script=script,
        )
        self.template(
            ["viztracer", "--", "cmdline_test.py", "-o", "--script_option"],
            script=script,
        )


class TestTermCaught(CmdlineTmpl):
    @unittest.skipIf(sys.platform == "win32", "windows does not have graceful term")
    def test_term(self):
        # The trace is saved, then the process dies by SIGTERM like plain
        # python, without waiting for the non-daemon thread. SIGTERM arrives
        # in the main thread's sleep, or after it returned
        script = textwrap.dedent("""
            import threading
            import time


            def loop():
                while True:
                    time.sleep(0.1)


            threading.Thread(target=loop).start()
            print("ready", flush=True)
        """)
        inline_script = (
            textwrap.dedent("""
                from viztracer import VizTracer
                tracer = VizTracer(output_file="term.json", verbose=0)
                tracer.register_exit()
                tracer.start()
            """)
            + script
        )
        cmdline = ["viztracer", "-o", "term.json", "cmdline_test.py"]
        inline = [sys.executable, "cmdline_test.py"]
        for cmd, code, main_returned in (
            (cmdline, script, False),
            (inline, inline_script, False),
            (cmdline, script, True),
            (inline, inline_script, True),
        ):
            with self.subTest(cmd=cmd[0], main_returned=main_returned):
                result = self.template(
                    cmd,
                    expected_output_file="term.json",
                    script=code if main_returned else code + "time.sleep(60)\n",
                    send_sig=(signal.SIGTERM, "ready"),
                    success=False,
                    check_func=lambda data: self.assertIn("traceEvents", data),
                )
                self.assertEqual(result.returncode, -signal.SIGTERM)


class TestIssue42(BaseTmpl):
    def test_issue42(self):
        @ignore_function
        def f():
            lst = []
            lst.append(1)

        with self.trace() as tracer:
            f()
        self.assertEventNumber(tracer.data, 0)


class TestIssue47(CmdlineTmpl):
    def test_issue47(self):
        script = textwrap.dedent("""
            import sys
            import gc
            class C:
                def __init__(self):
                    self.data = bytearray()

                def change(self):
                    b = memoryview(self.data).tobytes()
                    self.data += b"123123"
                    del self.data[:1]

            c = C()
            c.change()
        """)

        self.template(
            ["viztracer", "cmdline_test.py", "-o", "result.json"],
            script=script,
            expected_output_file="result.json",
            expected_entries=7,
        )


class TestIssue58(CmdlineTmpl):
    def test_issue58(self):
        if multiprocessing.get_start_method() == "fork":
            self.template(
                ["viztracer", "-m", "tests.modules.issue58"],
                expected_output_file="result.json",
            )


class TestIssue83(CmdlineTmpl):
    def test_issue83(self):
        self.template(
            ["viztracer", "--quiet", "-m", "tests.modules.issue83"],
            expected_stdout="__main__",
        )


class TestIssue119(CmdlineTmpl):
    def test_issue119(self):
        script = textwrap.dedent("""
            import os
            import sys
            import tempfile
            os.chdir(sys.argv[1])
        """)

        with tempfile.TemporaryDirectory() as name:
            filepath = os.path.join(name, "result.json")
            cwd = os.getcwd()
            os.chdir(name)
            with tempfile.TemporaryDirectory() as script_dir:
                try:
                    self.template(
                        [
                            "viztracer",
                            "-o",
                            "result.json",
                            "cmdline_test.py",
                            script_dir,
                        ],
                        script=script,
                        expected_output_file=filepath,
                    )
                finally:
                    os.chdir(cwd)


class TestIssue121(CmdlineTmpl):
    def test_issue121(self):
        script = textwrap.dedent("""
            import atexit

            def fib(n):
                if n <= 2:
                    return 1
                return fib(n - 1) + fib(n - 2)

            atexit.register(fib, 6)
        """)

        def check_func(data):
            fib_count = sum(["fib" in event["name"] for event in data["traceEvents"]])
            self.assertEqual(fib_count, 15)

        self.template(
            ["viztracer", "cmdline_test.py", "--log_exit"],
            script=script,
            check_func=check_func,
        )


class TestIssue141(CmdlineTmpl):
    def test_issue141(self):
        script = textwrap.dedent("""
            import multiprocessing as mp
            from concurrent.futures import ProcessPoolExecutor
            import time


            def my_function(*args):
               time.sleep(0.5)


            if __name__ == '__main__':
                e = ProcessPoolExecutor(max_workers=3)
                e.map(my_function, range(1))
        """)

        self.template(
            ["viztracer", "cmdline_test.py"],
            script=script,
        )


class TestIssue160(CmdlineTmpl):
    def test_issue160(self):
        def check_func(data):
            pids = set()
            for entry in data["traceEvents"]:
                pids.add(entry["pid"])
            self.assertEqual(len(pids), 2)

        self.template(
            ["viztracer", "-m", "tests.modules.issue160"],
            expected_output_file="result.json",
            check_func=check_func,
        )


class TestIssue162(CmdlineTmpl):
    def test_issue162(self):
        script = textwrap.dedent("""
            from concurrent.futures import ProcessPoolExecutor
            def work(d):
                return d * 2

            if __name__ == "__main__":
                output = 0
                data = range(10)
                with ProcessPoolExecutor(2) as executor:
                    for _, data_collected in zip(data, executor.map(work, data)):
                        output += data_collected
                print(output)
        """)

        self.template(
            ["viztracer", "cmdline_test.py"],
            expected_output_file="result.json",
            script=script,
            expected_stdout=r"90\s*Saving.*",
        )

    @unittest.skipIf(sys.platform == "win32", "Windows does not have echo")
    def test_issue162_os_popen(self):
        script = textwrap.dedent("""
            import os
            print(os.popen("echo test_issue162").read())
        """)

        self.template(
            ["viztracer", "cmdline_test.py"],
            expected_output_file="result.json",
            script=script,
            expected_stdout=r".*test_issue162.*",
        )


class TestIssue508(CmdlineTmpl):
    def test_issue508(self):
        script = textwrap.dedent("""
            import inspect
            import os
            import viztracer

            exclude = os.path.dirname(inspect.__file__)

            def call_self(n):
                if n == 0:
                    return
                call_self(n - 1)

            with viztracer.VizTracer(exclude_files=[exclude], max_stack_depth=6):
                inspect.getsource(call_self)
                call_self(10)
        """)

        def check_func(data):
            # inspect calls other modules, which are traced
            names = [
                e["name"].split()[0] for e in data["traceEvents"] if e["ph"] == "X"
            ]
            self.assertEqual(names.count("call_self"), 6)

        self.template(
            [sys.executable, "cmdline_test.py"],
            script=script,
            expected_output_file="result.json",
            check_func=check_func,
        )


@unittest.skipIf(sys.version_info < (3, 12), "We only care about monitoring backend")
class TestIssue552(CmdlineTmpl):
    def test_issue552(self):
        script = textwrap.dedent("""
            from viztracer import VizTracer
            class A:
                f = classmethod(repr)
            with VizTracer():
                A().f()
        """)

        self.template(
            [sys.executable, "cmdline_test.py"],
            script=script,
            expected_output_file="result.json",
            expected_entries=1,
        )


class TestTimestampDisorder(CmdlineTmpl):
    def test_timestamp_overlap(self):
        script = textwrap.dedent("""
            def g():
                pass

            g()
            g()
            g()
            g()
            g()
            g()
            g()
            g()
            g()
            g()
            g()
        """)

        def check_func(data):
            counter = 0
            curr_time_ns = 0
            for event in data["traceEvents"]:
                if event["ph"] == "X" and event["name"].startswith("g"):
                    counter += 1
                    # Adding microsecond floats can introduce sub-nanosecond
                    # rounding errors, so compare integer nanoseconds instead.
                    ts_ns = round(event["ts"] * 1000)
                    dur_ns = round(event["dur"] * 1000)
                    self.assertGreaterEqual(ts_ns, curr_time_ns)
                    self.assertGreaterEqual(dur_ns, 0)
                    curr_time_ns = ts_ns + dur_ns

        self.template(
            ["viztracer", "cmdline_test.py"],
            script=script,
            expected_output_file="result.json",
            check_func=check_func,
        )


class TestTimestampSkew(CmdlineTmpl):
    """
    Ensure that we are not accumulating timestamp too much with artificial
    increments.
    """

    def test_timestamp_skew(self):
        script = textwrap.dedent(r"""
            import time
            from viztracer import get_tracer
            for _ in range(1000000):
                len([])
            start = time.perf_counter_ns()
            time.sleep(0.002)
            end = time.perf_counter_ns()
            get_tracer().log_instant("duration", args={"duration": (end - start) / 1000})
        """)

        def check_func(data):
            for event in reversed(data["traceEvents"]):
                if event["ph"] == "i":
                    duration = event["args"]["duration"]
                elif event["ph"] == "X" and "time.sleep" in event["name"]:
                    error = abs(event["dur"] - duration) / duration
                    self.assertLess(error, 0.1)

        self.template(
            ["viztracer", "--tracer_entries", "100", "cmdline_test.py"],
            script=script,
            check_func=check_func,
        )


class TestEscapeString(CmdlineTmpl):
    def test_escape_string(self):
        script = textwrap.dedent("""
            import threading
            from viztracer import get_tracer
            from viztracer.vizcounter import VizCounter
            from viztracer.vizobject import VizObject


            def fib(n):
                if n < 2:
                    return 1
                return fib(n - 1) + fib(n - 2)


            class MyThread(threading.Thread):
                def run(self):
                    fib(7)


            tracer = get_tracer()

            # test object event name escape with and without args
            obj = VizObject(tracer, "test \\\\ \\\" \\b \\f \\n \\r \\t")
            obj.test = "test \\\\ \\\" \\b \\f \\n \\r \\t"

            # test counter event name escape with and without args
            counter = VizCounter(tracer, "test \\\\ \\\" \\b \\f \\n \\r \\t")
            counter.test = 10

            # test instant event name escape with and without args
            tracer.log_instant("test \\\\ \\\" \\b \\f \\n \\r \\t")
            tracer.log_instant("test \\\\ \\\" \\b \\f \\n \\r \\t", "test \\\\ \\\" \\b \\f \\n \\r \\t")

            # test thread name escape
            test_thread = MyThread(name = "test \\\\ \\\" \\b \\f \\n \\r \\t")
            test_thread.start()
            test_thread.join()

        """)

        self.template(
            ["viztracer", "-o", "result.json", "cmdline_test.py"],
            expected_output_file="result.json",
            script=script,
            expected_stdout=".*Total Entries:.*",
        )


class TestWaitForChild(CmdlineTmpl):
    def checkfunc(self, data):
        pids = set()
        for entry in data["traceEvents"]:
            pids.add(entry["pid"])
        self.assertEqual(len(pids), 2)

    def test_child_process_exits_normally(self):
        script = textwrap.dedent("""
            import os
            import time
            import multiprocessing

            def target(conn):
                conn.recv()
                conn.send("ready")
                conn.recv()
                if os.getenv("GITHUB_ACTIONS"):
                    time.sleep(3)
                else:
                    time.sleep(1)

            if __name__ == '__main__':
                parent, child = multiprocessing.Pipe()
                p = multiprocessing.Process(target=target, args=(child,))
                p.start()
                # The main process will join the child in multiprocessing.process._children.
                # This is a hack to make sure the main process won't join the child process,
                # so we can test the VizUI.wait_children_finish function
                multiprocessing.process._children = set()
                parent.send("check")
                parent.recv()
                parent.send("exit")
        """)

        self.template(
            ["viztracer", "-o", "result.json", "cmdline_test.py"],
            expected_output_file="result.json",
            script=script,
            check_func=self.checkfunc,
        )

    def test_child_process_exits_abnormally(self):
        script = textwrap.dedent("""
            import time
            import os
            import signal
            import multiprocessing

            def target(conn):
                conn.recv()
                conn.send("ready")
                conn.recv()
                if os.getenv("GITHUB_ACTIONS"):
                    time.sleep(3)
                else:
                    time.sleep(1)
                os.kill(os.getpid(), signal.SIGTERM)

            if __name__ == '__main__':
                parent, child = multiprocessing.Pipe()
                p = multiprocessing.Process(target=target, args=(child,))
                p.start()
                # The main process will join the child in multiprocessing.process._children.
                # This is a hack to make sure the main process won't join the child process,
                # so we can test the VizUI.wait_children_finish function
                multiprocessing.process._children = set()
                parent.send("check")
                parent.recv()
                parent.send("exit")
        """)

        if sys.platform == "win32":
            # For windows, we just want to make sure it doesn't hang
            # and generates the output file correctly
            self.template(
                ["viztracer", "-o", "result.json", "cmdline_test.py"],
                expected_output_file="result.json",
                script=script,
            )
        else:
            self.template(
                ["viztracer", "-o", "result.json", "cmdline_test.py"],
                expected_output_file="result.json",
                script=script,
                check_func=self.checkfunc,
            )


class TestFinalizerReference(CmdlineTmpl):
    def test_finalizer(self):
        script = textwrap.dedent("""
            import atexit
            import sys

            def task():
                sys.getsizeof([1, 2, 3])
                print("success")

            if __name__ == "__main__":
                atexit.register(task)
        """)

        self.template(
            ["viztracer", "-o", "result.json", "cmdline_test.py"],
            expected_output_file="result.json",
            script=script,
            expected_stdout="success",
        )


class TestThreadingExitOrder(CmdlineTmpl):
    def test_threading_exit_order(self):
        script = textwrap.dedent("""
            import threading

            if __name__ == "__main__":
                threading._register_atexit(print, " world")
                threading._register_atexit(print, "hello", end="")
            """)
        self.template(
            ["viztracer", "cmdline_test.py"],
            script=script,
            expected_stdout="hello world",
        )


class TestThreadDestructorAfterFinalize(CmdlineTmpl):
    # snaptrace_threaddestructor runs from the TLS destructor when a traced
    # thread exits, which can be after the interpreter is finalized. It used to
    # call PyGILState_Ensure() unconditionally and segfault. Daemon threads
    # still running when the main thread exits reproduce the race.
    @unittest.skipIf(
        sys.platform == "win32", "TLS destructor is only registered on POSIX"
    )
    def test_thread_exiting_after_finalize(self):
        script = textwrap.dedent("""
            import threading
            import time

            from viztracer import VizTracer

            def busy():
                deadline = time.time() + 2.0
                while time.time() < deadline:
                    sorted({str(i): [i] for i in range(200)})

            tracer = VizTracer(verbose=0, ignore_c_function=False, ignore_frozen=False)
            tracer.start()
            for _ in range(4):
                threading.Thread(target=busy, daemon=True).start()
            time.sleep(0.3)
            tracer.stop()
            tracer.save()
            print("saved")
            """)
        # Whether a worker exits before or after Py_FinalizeEx() is a race, so
        # repeat to make a reintroduced crash reasonably likely to be caught.
        for _ in range(10):
            self.template(
                [sys.executable, "cmdline_test.py"],
                script=script,
                expected_output_file="result.json",
                expected_stdout="saved",
            )


class TestJoinExitingThread(CmdlineTmpl):
    # snaptrace_threaddestructor used to wait for the GIL when a traced thread
    # exited. A thread that joined it while holding the GIL, like an extension
    # can do, waited forever.
    @unittest.skipIf(
        sys.platform == "win32", "TLS destructor is only registered on POSIX"
    )
    def test_join_with_gil_held(self):
        script = textwrap.dedent("""
            import ctypes
            import os

            from viztracer import VizTracer

            libc = ctypes.CDLL(None)
            # PyDLL doesn't release the GIL during the calls
            libc_with_gil = ctypes.PyDLL(None)
            libc.pthread_setspecific.argtypes = [ctypes.c_ulong, ctypes.c_void_p]
            libc.pthread_create.argtypes = [ctypes.c_void_p] * 4
            libc_with_gil.pthread_join.argtypes = [ctypes.c_void_p] * 2

            def create_key(destructor):
                # Large enough for the pthread_key_t of every platform
                key = ctypes.c_ulong()
                assert libc.pthread_key_create(ctypes.byref(key), destructor) == 0
                return key.value

            # In practice, the destructors run in the order of the keys. These
            # run before the tracer's: close() tells the main thread that the thread left
            # Python, then usleep() gives it the time to join the thread
            close_key = create_key(libc.close)
            sleep_key = create_key(libc.usleep)

            @ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p)
            def run(_):
                # Python 3.11 doesn't trace the calls of a native thread
                tracer.add_instant("native thread")
                libc.pthread_setspecific(close_key, write_fd)
                libc.pthread_setspecific(sleep_key, 300000)
                return None

            tracer = VizTracer(verbose=0)
            tracer.start()
            # The later threads also free what the earlier ones left
            for _ in range(3):
                read_fd, write_fd = os.pipe()
                thread = ctypes.c_void_p()
                assert libc.pthread_create(ctypes.byref(thread), None, run, None) == 0
                os.read(read_fd, 1)
                os.close(read_fd)
                assert libc_with_gil.pthread_join(thread, None) == 0
            tracer.stop()
            tracer.save("result.json")
            print("joined")
            """)

        self.addCleanup(self.cleanup)
        self.build_script(script)
        # A hung process doesn't handle SIGTERM, run_cmd() kills it
        result = self.run_cmd([sys.executable, "cmdline_test.py"], timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b"joined", result.stdout)
        with open("result.json", encoding="utf-8") as f:
            events = json.load(f)["traceEvents"]
        instants = [e for e in events if e["name"] == "native thread"]
        self.assertEqual(len(instants), 3)


class TestExitedThreadReferences(BaseTmpl):
    # An exited thread can't free what its info holds, so the next new thread,
    # stop() or clear() does
    def check_freed(self, free, stop_first=False):
        freed = []
        added = threading.Event()
        leave = threading.Event()

        class Arg:
            def __del__(self):
                # Runs inside the tracer, and can add events
                tracer.add_instant("freed")
                freed.append(True)

        def worker():
            # Not in a traced call, so the thread still has it when it exits
            tracer.add_func_args("arg", Arg())
            added.set()
            leave.wait()

        tracer = VizTracer(
            verbose=0,
            log_sparse=True,
            register_global=False,
            ignore_multiprocess=True,
        )
        tracer.start()
        try:
            thread = threading.Thread(target=worker)
            thread.start()
            self.assertTrue(added.wait(10))
            if stop_first:
                tracer.stop()
            leave.set()
            thread.join()
            # join() can return a bit before the native thread exits
            deadline = time.monotonic() + 10
            while not freed and time.monotonic() < deadline:
                if free(tracer, freed):
                    break
                time.sleep(0.01)
            else:
                self.assertEqual(len(freed), 1)
        finally:
            leave.set()
            tracer.stop()
            tracer.clear()

    @unittest.skipIf(
        sys.platform == "win32", "TLS destructor is only registered on POSIX"
    )
    def test_references_freed(self):
        def new_thread(tracer, freed):
            thread = threading.Thread(target=tracer.add_instant, args=("new",))
            thread.start()
            thread.join()

        def stop(tracer, freed):
            tracer.stop()
            tracer.start()

        def clear(tracer, freed):
            tracer.clear()

        def clear_in_child(tracer, freed):
            pid = os.fork()
            if pid == 0:
                try:
                    tracer._clear_after_fork()
                finally:
                    os._exit(len(freed))
            return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 1

        with self.subTest("new thread"):
            self.check_freed(new_thread)
        with self.subTest("stop"):
            self.check_freed(stop)
        with self.subTest("clear"):
            self.check_freed(clear, stop_first=True)
        with self.subTest("fork"):
            self.check_freed(clear_in_child)


class TestStopWhileThreadsTracing(CmdlineTmpl):
    # stop() flushes the unfinished calls of every thread, and parse() and
    # clear() read the buffer. Other threads can be in a tracing callback or an
    # add_*() call writing them at the same time, which used to corrupt the
    # stacks and the buffer and segfault. With the GIL, a callback can run a
    # repr, which can release the GIL.
    def test_stop_while_threads_tracing(self):
        script = textwrap.dedent("""
            import threading
            import time

            from viztracer import VizTracer

            done = False

            def busy():
                while not done:
                    sorted({str(i): [i] for i in range(50)})

            tracer = VizTracer(verbose=0)
            threads = [threading.Thread(target=busy) for _ in range(4)]
            tracer.start()
            for t in threads:
                t.start()
            # stop() can take a while on free-threaded builds, so cap the time as
            # well. The race used to crash within the first few cycles.
            deadline = time.monotonic() + 3
            for _ in range(100):
                time.sleep(0.001)
                tracer.stop()
                tracer.start()
                if time.monotonic() > deadline:
                    break
            tracer.stop()
            done = True
            for t in threads:
                t.join()
            print("done")
            """)
        self.template(
            [sys.executable, "cmdline_test.py"],
            script=script,
            expected_output_file=None,
            expected_stdout="done",
        )

    def test_stop_during_repr(self):
        script = textwrap.dedent("""
            import threading
            import time

            from viztracer import VizTracer

            in_repr = threading.Event()
            release = threading.Event()

            class Slow:
                def __repr__(self):
                    in_repr.set()
                    release.wait(5)
                    return "Slow()"

            def f(x):
                return x

            def worker():
                f(Slow())

            def release_repr():
                in_repr.wait(5)
                # Give stop() some time to run into the repr
                time.sleep(0.1)
                release.set()

            for log in ("log_func_args", "log_func_retval"):
                in_repr.clear()
                release.clear()
                tracer = VizTracer(verbose=0, **{log: True})
                tracer.start()
                threads = [
                    threading.Thread(target=worker),
                    threading.Thread(target=release_repr),
                ]
                for t in threads:
                    t.start()
                in_repr.wait(5)
                tracer.stop()
                for t in threads:
                    t.join()
                tracer.parse()
            print("done")
            """)
        self.template(
            [sys.executable, "cmdline_test.py"],
            script=script,
            expected_output_file=None,
            expected_stdout="done",
        )

    @unittest.skipIf(
        not sysconfig.get_config_var("Py_GIL_DISABLED"), "Only races without the GIL"
    )
    def test_stop_while_threads_add_events(self):
        script = textwrap.dedent("""
            import sys
            import threading
            import time

            from viztracer import VizTracer

            tracer = VizTracer(tracer_entries=50000, verbose=0, ignore_c_function=True)
            done = threading.Event()

            def add_instant():
                while not done.is_set():
                    tracer.add_instant("instant", {"n": 1}, "t")

            def log_event():
                while not done.is_set():
                    with tracer.log_event("event"):
                        pass

            # Each kind of writer alone races more than both together
            for add in (add_instant, log_event):
                done.clear()
                threads = [threading.Thread(target=add) for _ in range(6)]
                for t in threads:
                    t.start()
                deadline = time.monotonic() + 3
                for _ in range(300):
                    tracer.start()
                    time.sleep(0.0005)
                    tracer.stop()
                    tracer.parse()
                    tracer.clear()
                    if time.monotonic() > deadline:
                        break
                done.set()
                for t in threads:
                    t.join()
            print("done")
            """)
        self.template(
            [sys.executable, "cmdline_test.py"],
            script=script,
            expected_output_file=None,
            expected_stdout="done",
        )

    def test_threads_overflow_buffer(self):
        # A writer that finds the buffer full drops the oldest node, which is the
        # next one to be taken. Releasing its references can run a __del__, or
        # block and suspend the critical section without the GIL. Another writer
        # took the node then, and the rest of the clear wiped its new event,
        # which crashed parse(). log_sparse keeps the __del__ untraced.
        script = textwrap.dedent("""
            import sys
            import threading
            import time

            from viztracer import VizTracer

            # Switch threads in the middle of a __del__ on GIL builds
            sys.setswitchinterval(1e-6)
            tracer = VizTracer(tracer_entries=100000, verbose=0, log_sparse=True)
            done = threading.Event()

            class Finalized(str):
                def __del__(self):
                    sum(range(20))

            def worker():
                while not done.is_set():
                    tracer.log_instant("instant", {"n": 1})
                    tracer.log_instant("instant", {"obj": Finalized()})

            threads = [threading.Thread(target=worker) for _ in range(3)]
            tracer.start()
            for t in threads:
                t.start()
            for _ in range(20):
                time.sleep(0.1)
                tracer.stop()
                tracer.parse()
                tracer.start()
            tracer.stop()
            done.set()
            for t in threads:
                t.join()
            print("done")
            """)
        self.template(
            [sys.executable, "cmdline_test.py"],
            script=script,
            expected_output_file=None,
            expected_stdout="done",
        )

    def test_stop_while_finalizer_in_add_event(self):
        # A traced call in a __del__ run by log_instant() used to make stop() in
        # another thread stop waiting for log_instant(), so parse() read its
        # half-filled event and crashed
        script = textwrap.dedent("""
            import threading
            import time

            from viztracer import VizTracer

            tracer = VizTracer(tracer_entries=100, verbose=0)
            in_del = threading.Event()

            class Finalized:
                def __del__(self):
                    # set() is a traced call
                    in_del.set()
                    time.sleep(0.5)

            def worker():
                tracer.log_instant("obj", {"obj": Finalized()})
                # Wrap the buffer, so log_instant() drops the event above
                for _ in range(100):
                    tracer.log_instant("filler")

            tracer.start()
            t = threading.Thread(target=worker)
            t.start()
            in_del.wait()
            tracer.stop()
            tracer.parse()
            t.join()
            print("done")
            """)
        self.template(
            [sys.executable, "cmdline_test.py"],
            script=script,
            expected_output_file=None,
            expected_stdout="done",
        )

    @unittest.skipIf(sys.platform == "win32", "os.fork() is not available on Windows")
    def test_fork_while_threads_tracing(self):
        # Other threads can be in a tracing callback when the process forks.
        # They don't exist in the child, so stop() there must not wait for them.
        script = textwrap.dedent("""
            import os
            import signal
            import threading
            import time
            import warnings

            from viztracer import VizTracer

            warnings.simplefilter("ignore", DeprecationWarning)

            done = False

            def busy():
                while not done:
                    sorted({str(i): [i] for i in range(50)})

            tracer = VizTracer(verbose=0, ignore_multiprocess=True)
            threads = [threading.Thread(target=busy) for _ in range(8)]
            tracer.start()
            for t in threads:
                t.start()
            hung = False
            for _ in range(50):
                time.sleep(0.001)
                pid = os.fork()
                if pid == 0:
                    tracer.stop()
                    os._exit(0)
                deadline = time.monotonic() + 10
                while os.waitpid(pid, os.WNOHANG) == (0, 0):
                    if time.monotonic() > deadline:
                        os.kill(pid, signal.SIGKILL)
                        os.waitpid(pid, 0)
                        hung = True
                        break
                    time.sleep(0.01)
                if hung:
                    break
            tracer.stop()
            done = True
            for t in threads:
                t.join()
            print("hung" if hung else "done")
            """)
        self.template(
            [sys.executable, "cmdline_test.py"],
            script=script,
            expected_output_file=None,
            expected_stdout="done",
        )


class TestControlFromRepr(CmdlineTmpl):
    # The tracer runs the reprs of the arguments and the return values in the
    # middle of a callback. A repr that stopped the tracer or reset its stack
    # used to change the stack under the callback and crash. The repr can't
    # control the tracer, pause() and resume() do nothing, and its add_*()
    # calls are ignored.
    def test_control_from_repr(self):
        script = textwrap.dedent("""
            from viztracer import VizTracer

            class Control:
                def __repr__(self):
                    controls = (
                        tracer.stop, tracer.start, tracer.parse, tracer.clear, tracer.reset_stack
                    )
                    for control in controls:
                        try:
                            control()
                        except RuntimeError:
                            errors.append(control.__name__)
                    if not tracer.pause():
                        tracer.resume()
                        errors.append("pause")
                    tracer.add_instant("ignored")
                    return "Control()"

            def f(x):
                return x

            errors = []
            tracer = VizTracer(log_func_args=True, log_func_retval=True, verbose=0)
            tracer.start()
            f(Control())
            f(1)
            tracer.stop()
            tracer.parse()
            events = [e for e in tracer.data["traceEvents"] if e["ph"] != "M"]
            print(" ".join(errors))
            print(" ".join(e["name"].split()[0] for e in events))
            print(" ".join(e["args"]["return_value"] for e in events))
            """)
        self.template(
            [sys.executable, "cmdline_test.py"],
            script=script,
            expected_output_file=None,
            expected_stdout=(
                r"^stop start parse clear reset_stack pause "
                r"stop start parse clear reset_stack pause\r?\n"
                r"f f\r?\n"
                r"Control\(\) 1\r?\n$"
            ),
        )


class TestControlFromFinalizer(CmdlineTmpl):
    # The tracer releases objects while it walks its buffer and stacks. Their
    # finalizers used to be able to stop or clear it there, or to let a thread
    # exit whose stack stop() was reading, and crash it. Like a repr, a
    # finalizer can't control the tracer there.
    def test_control_from_finalizer(self):
        script = textwrap.dedent("""
            import sys
            import threading
            import time

            from viztracer import VizTracer

            action = sys.argv[1]
            ready = threading.Event()
            leave = threading.Event()
            armed = False
            allowed = []
            refused = []

            # save() has to write it as JSON
            class Arg(str):
                def __del__(self):
                    global armed
                    if not armed:
                        return
                    armed = False
                    for name in ("stop", "start", "parse", "clear", "reset_stack"):
                        try:
                            getattr(tracer, name)()
                            allowed.append(name)
                        except RuntimeError as e:
                            assert "code run by the tracer" in str(e), e
                            refused.append(name)
                    tracer.add_instant("ignored")
                    leave.set()
                    thread.join()
                    # join() can return a bit before the native thread exits
                    time.sleep(0.2)
                    # New threads usually free what the exited one left
                    for target in (reset_stack, set_counter):
                        other = threading.Thread(target=target)
                        other.start()
                        other.join()

            def reset_stack():
                try:
                    tracer.reset_stack()
                except RuntimeError:
                    pass

            def set_counter():
                tracer.setignorestackcounter(0)

            def deep(n):
                if n:
                    return deep(n - 1)
                if action not in ("save", "clear"):
                    # Record nothing more: without the GIL, an Arg that this
                    # thread drops is freed later by the main thread, outside of
                    # the tracer. The others join this thread first
                    tracer.pause()
                ready.set()
                leave.wait()

            tracer = VizTracer(tracer_entries=8, verbose=0)
            tracer.start()
            thread = threading.Thread(target=deep, args=(20,))
            thread.start()
            ready.wait()
            if action == "stack":
                # This thread's stop() drops its own calls
                def unfinished():
                    global armed
                    tracer.add_func_args("arg", Arg())
                    armed = True
                    tracer.stop()
                unfinished()
            else:
                if action in ("save", "clear"):
                    leave.set()
                    thread.join()
                # Fill the buffer
                for _ in range(30):
                    tracer.add_instant("event", args={"arg": Arg()})
                if action == "add":
                    # Drops the oldest events for the new ones
                    armed = True
                    for _ in range(30):
                        tracer.add_instant("event")
                    tracer.stop()
                elif action == "stop":
                    # Drops the oldest events for the unfinished calls
                    armed = True
                    tracer.stop()
                else:
                    tracer.stop()
                    armed = True
                    if action == "save":
                        tracer.save("result.json")
                    else:
                        tracer.clear()
            assert not armed
            assert not allowed, allowed
            assert len(refused) == 5, refused

            tracer.parse()
            names = [e["name"] for e in tracer.data["traceEvents"]]
            assert "ignored" not in names, names

            # The tracer still works
            tracer.clear()
            tracer.start()
            len("")
            tracer.stop()
            tracer.parse()
            names = [e["name"] for e in tracer.data["traceEvents"]]
            assert "builtins.len" in names, names
            print("done")
            """)
        self.addCleanup(self.cleanup)
        self.build_script(script)
        for action in ("add", "stop", "stack", "save", "clear"):
            with self.subTest(action=action):
                # The dev mode overwrites freed memory. template() can't pass it
                # to "coverage run"
                result = self.run_cmd(
                    [sys.executable, "-X", "dev", "cmdline_test.py", action]
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(b"done", result.stdout)

    def test_reset_stack_during_clear_in_another_thread(self):
        # reset_stack() releases objects too, so it can't run during clear()
        errors = []

        class Arg:
            def __del__(self):
                thread = threading.Thread(target=control, args=(tracer.reset_stack,))
                thread.start()
                thread.join()
                control(tracer.clear)
                control(lambda: Tracer.start(tracer))

        def control(method):
            try:
                method()
            except RuntimeError as e:
                errors.append(str(e))

        tracer = VizTracer(verbose=0, exclude_files=["./excluded"])
        tracer.start()
        tracer.add_instant("event", args={"arg": Arg()})
        tracer.stop()
        tracer.clear()
        self.assertEqual(len(errors), 3)
        self.assertIn("another thread", errors[0])
        self.assertIn("code run by the tracer", errors[1])
        self.assertIn("code run by the tracer", errors[2])
        self.assertFalse(tracer.enable)

    @unittest.skipUnless(hasattr(os, "fork"), "requires os.fork")
    def test_fork_during_clear_in_another_thread(self):
        # The child doesn't have the thread that could finish the clear()
        script = textwrap.dedent("""
            import os
            import threading
            import time

            from viztracer import VizTracer

            clearing = threading.Event()

            class Arg:
                def __del__(self):
                    clearing.set()
                    time.sleep(0.5)

            def worker():
                tracer.start()
                tracer.add_instant("event", args={"arg": Arg()})
                tracer.stop()
                tracer.clear()

            tracer = VizTracer(verbose=0)
            thread = threading.Thread(target=worker)
            thread.start()
            clearing.wait()
            pid = os.fork()
            if pid == 0:
                try:
                    tracer.start()
                    tracer.stop()
                    tracer.clear()
                except BaseException:
                    os._exit(1)
                os._exit(0)
            deadline = time.monotonic() + 10
            while (result := os.waitpid(pid, os.WNOHANG))[0] == 0:
                if time.monotonic() > deadline:
                    os.kill(pid, 9)
                time.sleep(0.01)
            thread.join()
            assert result[1] == 0, result
            print("done")
            """)
        self.template(
            [sys.executable, "cmdline_test.py"],
            script=script,
            expected_output_file=None,
            expected_stdout="done",
        )

    def test_dump_error_in_new_thread(self):
        # Releasing the event must keep the error of writing it
        errors = []

        def dump():
            try:
                tracer.dump(io.BytesIO(), 1, "test")
            except Exception as e:
                errors.append(type(e))

        tracer = VizTracer(verbose=0)
        tracer.start()
        tracer.add_instant("event", args={"arg": object()})
        tracer.stop()
        thread = threading.Thread(target=dump)
        thread.start()
        thread.join()
        self.assertEqual(errors, [TypeError])
        tracer.clear()


class TestStopLeavesOtherStacks(BaseTmpl):
    # stop() used to clear the stacks of all threads. Now it only reads them, and
    # each thread drops its old calls itself when it uses the tracer again
    def test_stop_leaves_other_stacks(self):
        freed_by = []
        ready = threading.Event()
        restarted = threading.Event()

        class Arg:
            def __del__(self):
                freed_by.append(threading.current_thread())

        def unfinished():
            tracer.add_func_args("arg", Arg())
            tracer.pause()
            ready.set()
            restarted.wait()

        def worker():
            unfinished()
            abs(1)

        tracer = VizTracer(verbose=0)
        thread = threading.Thread(target=worker)
        self.addCleanup(restarted.set)
        tracer.start()
        thread.start()
        self.assertTrue(ready.wait(10))
        tracer.stop()
        self.assertEqual(freed_by, [])
        # The thread did nothing since, so its calls aren't recorded again
        # It's also not paused anymore
        tracer.start()
        tracer.stop()
        tracer.start()
        restarted.set()
        thread.join()
        tracer.stop()
        self.assertEqual(freed_by, [thread])

        tracer.parse()
        events = [e for e in tracer.data["traceEvents"] if e["ph"] != "M"]
        unfinished_events = [e for e in events if "unfinished" in e["name"]]
        self.assertEqual([e["ph"] for e in unfinished_events], ["B"])
        tid = unfinished_events[0]["tid"]
        self.assertIn("builtins.abs", [e["name"] for e in events if e["tid"] == tid])


class TestManyTracers(CmdlineTmpl):
    # Every tracer owns a thread-local storage key, and a process only has about
    # 1024 of them. Deallocated tracers used to leak their key, so creating more
    # tracers than that killed the process. A thread that outlives the tracers
    # it was traced by used to write into their freed memory when it exited.
    def test_many_tracers(self):
        script = """
            from concurrent.futures import ThreadPoolExecutor

            from viztracer import VizTracer

            def work():
                tracer.add_instant("work")

            with ThreadPoolExecutor(max_workers=1) as executor:
                for _ in range(1100):
                    tracer = VizTracer(verbose=0, register_global=False)
                    tracer.start()
                    executor.submit(work).result()
                    tracer.stop()
                del tracer
            print("done")
            """
        self.template(
            [sys.executable, "cmdline_test.py"],
            script=script,
            expected_output_file=None,
            expected_stdout="done",
        )


class TestMethodDescriptorWrongType(BaseTmpl):
    # Calling a method descriptor with self of the wrong type used to fail
    # binding it in the CALL callback, which turned the TypeError of the call
    # into a SystemError
    def test_method_descriptor_wrong_type(self):
        with self.trace() as tracer:
            with self.assertRaises(TypeError):
                list.append(5, 1)
            len([])
        names = [e["name"] for e in tracer.data["traceEvents"]]
        self.assertIn("builtins.len", names)
        self.assertNotIn("list.append", names)


class TestFreedTypeName(BaseTmpl):
    # The event of a C method used to point to the name of its type without
    # keeping the type, so the name was wrong if the type was freed
    def test_freed_type_name(self):
        length = 50
        with self.trace() as tracer:
            # Only the type has a reference to its name
            cls = type("T" * length, (list,), {})
            cls().append(1)
            del cls
            gc.collect()
            # These reuse the memory of the name if it's freed
            _ = [str(i).zfill(length) for i in range(2000)]
        self.assertFunctionInEvents(tracer.data, "T" * length + ".append")
