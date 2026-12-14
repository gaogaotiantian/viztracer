# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt


import asyncio
import gc
import multiprocessing
import os
import signal
import sys
import tempfile
import textwrap
import unittest
import weakref

import viztracer
from viztracer import VizTracer, ignore_function

from .base_tmpl import BaseTmpl
from .cmdline_tmpl import CmdlineTmpl


class TestIssue1(BaseTmpl):
    def test_datetime(self):
        tracer = viztracer.VizTracer(verbose=0)
        tracer.start()
        from datetime import timedelta

        timedelta(hours=5)
        tracer.stop()
        tracer.parse()
        tracer.save(output_file="tmp.json")

        tracer = viztracer.VizTracer(verbose=0)
        tracer.start()
        from datetime import timedelta

        timedelta(hours=5)
        tracer.stop()
        tracer.parse()
        tracer.save(output_file="tmp.json")
        os.remove("tmp.json")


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

        tracer = VizTracer(verbose=0)
        tracer.start()
        # This is a library function which will be ignored, but
        # this could trick the system into a ignoring status
        tracer.add_instant('name = {"a": 1}')
        s()
        s()
        s()
        tracer.stop()
        entries = tracer.parse()
        tracer.save()
        self.assertEqual(entries, 4)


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
            for load in (False, True):
                with self.subTest(stop_in_task=stop_in_task, load=load):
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
                    if load:
                        tracer.load()
                    else:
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

        tracer = VizTracer(verbose=0)
        tracer.start()
        f(5)
        tracer.stop()
        tracer.parse()
        inputs = set()
        for d in tracer.data["traceEvents"]:
            if d["ph"] == "X":
                inputs.add(d["args"]["input"])
        self.assertEqual(inputs, set([0, 1, 2, 3, 4, 5]))


issue21_code = """
import argparse
parser = argparse.ArgumentParser()
parser.add_argument("--script_option", action="store_true")
parser.add_argument("-o", action="store_true")
options = parser.parse_args()
print(options)
if not options.script_option:
    exit(1)
"""


class TestIssue21(CmdlineTmpl):
    # viztracer --run my_script --script_option
    # is not parsed correctly because the program gets confused
    # about --script_option
    def test_issue21(self):
        self.template(
            [
                "viztracer",
                "--include_files",
                "/",
                "--run",
                "cmdline_test.py",
                "--script_option",
            ],
            script=issue21_code,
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
            script=issue21_code,
        )
        self.template(
            ["viztracer", "cmdline_test.py", "--script_option"], script=issue21_code
        )
        self.template(
            ["viztracer", "--run", "cmdline_test.py", "-o", "--script_option"],
            script=issue21_code,
        )
        self.template(
            ["viztracer", "--", "cmdline_test.py", "-o", "--script_option"],
            script=issue21_code,
        )


term_code = """
import threading
import time


def loop():
    while True:
        time.sleep(0.1)


threading.Thread(target=loop).start()
print("ready", flush=True)
time.sleep(60)
"""


term_inline_code = (
    """
from viztracer import VizTracer
tracer = VizTracer(output_file="term.json", verbose=0)
tracer.register_exit()
tracer.start()
"""
    + term_code
)


class TestTermCaught(CmdlineTmpl):
    @unittest.skipIf(sys.platform == "win32", "windows does not have graceful term")
    def test_term(self):
        # The trace is saved, then the process dies by SIGTERM like plain
        # python, without waiting for the non-daemon thread
        for cmd, script in (
            (["viztracer", "-o", "term.json", "cmdline_test.py"], term_code),
            ([sys.executable, "cmdline_test.py"], term_inline_code),
        ):
            with self.subTest(cmd=cmd[0]):
                result = self.template(
                    cmd,
                    expected_output_file="term.json",
                    script=script,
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

        tracer = VizTracer(verbose=0)
        tracer.start()
        f()
        tracer.stop()
        tracer.parse()
        self.assertEventNumber(tracer.data, 0)


issue47_code = """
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
"""


class TestIssue47(CmdlineTmpl):
    def test_issue47(self):
        self.template(
            ["viztracer", "cmdline_test.py", "-o", "result.json"],
            script=issue47_code,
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


issue119_code = """
import os
import sys
import tempfile
os.chdir(sys.argv[1])
"""


class TestIssue119(CmdlineTmpl):
    def test_issue119(self):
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
                        script=issue119_code,
                        expected_output_file=filepath,
                    )
                finally:
                    os.chdir(cwd)


issue121_code = """
import atexit

def fib(n):
    if n <= 2:
        return 1
    return fib(n - 1) + fib(n - 2)

atexit.register(fib, 6)
"""


class TestIssue121(CmdlineTmpl):
    def test_issue121(self):
        def check_func(data):
            fib_count = sum(["fib" in event["name"] for event in data["traceEvents"]])
            self.assertEqual(fib_count, 15)

        self.template(
            ["viztracer", "cmdline_test.py", "--log_exit"],
            script=issue121_code,
            check_func=check_func,
        )


issue141_code = """
import multiprocessing as mp
from concurrent.futures import ProcessPoolExecutor
import time


def my_function(*args):
   time.sleep(0.5)


if __name__ == '__main__':
    e = ProcessPoolExecutor(max_workers=3)
    e.map(my_function, range(1))
"""


class TestIssue141(CmdlineTmpl):
    def test_issue141(self):
        self.template(
            ["viztracer", "cmdline_test.py"],
            script=issue141_code,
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


issue162_code = """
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
"""


issue162_code_os_popen = """
import os
print(os.popen("echo test_issue162").read())
"""


class TestIssue162(CmdlineTmpl):
    def test_issue162(self):
        self.template(
            ["viztracer", "cmdline_test.py"],
            expected_output_file="result.json",
            script=issue162_code,
            expected_stdout=r"90\s*Saving.*",
        )

    @unittest.skipIf(sys.platform == "win32", "Windows does not have echo")
    def test_issue162_os_popen(self):
        self.template(
            ["viztracer", "cmdline_test.py"],
            expected_output_file="result.json",
            script=issue162_code_os_popen,
            expected_stdout=r".*test_issue162.*",
        )


class TestIssue508(CmdlineTmpl):
    def test_issue508(self):
        script = """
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
        """

        self.template(
            [sys.executable, "cmdline_test.py"],
            script=script,
            expected_output_file="result.json",
            expected_entries=6,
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


file_timestamp_disorder = """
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
"""


class TestTimestampDisorder(CmdlineTmpl):
    def test_timestamp_overlap(self):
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
            script=file_timestamp_disorder,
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


issue285_code = """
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

"""


class TestEscapeString(CmdlineTmpl):
    def test_escape_string(self):
        self.template(
            ["viztracer", "-o", "result.json", "--dump_raw", "cmdline_test.py"],
            expected_output_file="result.json",
            script=issue285_code,
            expected_stdout=".*Total Entries:.*",
        )


wait_for_child = """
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
"""

wait_for_terminated_child = """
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
"""


class TestWaitForChild(CmdlineTmpl):
    def checkfunc(self, data):
        pids = set()
        for entry in data["traceEvents"]:
            pids.add(entry["pid"])
        self.assertEqual(len(pids), 2)

    def test_child_process_exits_normally(self):
        self.template(
            ["viztracer", "-o", "result.json", "cmdline_test.py"],
            expected_output_file="result.json",
            script=wait_for_child,
            check_func=self.checkfunc,
        )

    def test_child_process_exits_abnormally(self):
        if sys.platform == "win32":
            # For windows, we just want to make sure it doesn't hang
            # and generates the output file correctly
            self.template(
                ["viztracer", "-o", "result.json", "cmdline_test.py"],
                expected_output_file="result.json",
                script=wait_for_terminated_child,
            )
        else:
            self.template(
                ["viztracer", "-o", "result.json", "cmdline_test.py"],
                expected_output_file="result.json",
                script=wait_for_terminated_child,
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
        threading_exit_order = """
            import threading

            if __name__ == "__main__":
                threading._register_atexit(print, " world")
                threading._register_atexit(print, "hello", end="")
            """
        self.template(
            ["viztracer", "cmdline_test.py"],
            script=threading_exit_order,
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
        thread_destructor_code = """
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
            """
        # Whether a worker exits before or after Py_FinalizeEx() is a race, so
        # repeat to make a reintroduced crash reasonably likely to be caught.
        for _ in range(10):
            self.template(
                [sys.executable, "cmdline_test.py"],
                script=thread_destructor_code,
                expected_output_file="result.json",
                expected_stdout="saved",
            )


class TestStopWhileThreadsTracing(CmdlineTmpl):
    # stop() flushes the unfinished calls of every thread. Without the GIL, the
    # other threads can be in a tracing callback updating their own stacks at
    # the same time, which used to corrupt the stacks and segfault.
    def test_stop_while_threads_tracing(self):
        script = """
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
            """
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
        script = """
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
            """
        self.template(
            [sys.executable, "cmdline_test.py"],
            script=script,
            expected_output_file=None,
            expected_stdout="done",
        )


class TestStopDuringRetvalRepr(CmdlineTmpl):
    # The return callback reprs the return value while the frame is still on
    # the tracer's stack. The repr runs Python code, which can stop the tracer
    # and flush the unfinished calls. The callback used to clear
    # stack_top->func before the repr, so the flush crashed on the NULL func.
    # A return flushed this way is logged as unfinished, without a retval.
    def test_stop_during_retval_repr(self):
        script = """
            from viztracer import VizTracer

            class Restart:
                def __init__(self, stop):
                    self.stop = stop

                def __repr__(self):
                    if self.stop:
                        tracer.stop()
                        tracer.start()
                    return "Restart()"

            def f(stop):
                return Restart(stop)

            tracer = VizTracer(log_func_retval=True, verbose=0)
            tracer.start()
            f(True)
            f(True)
            f(False)
            tracer.stop()
            tracer.parse()
            retvals = [
                e["args"]["return_value"]
                for e in tracer.data["traceEvents"]
                if e.get("args") and "return_value" in e["args"]
            ]
            print(" ".join(retvals))
            """
        self.template(
            [sys.executable, "cmdline_test.py"],
            script=script,
            expected_output_file=None,
            expected_stdout=r"Restart\(\)",
        )


class TestMethodDescriptorWrongType(BaseTmpl):
    # Calling a method descriptor with self of the wrong type used to fail
    # binding it in the CALL callback, which turned the TypeError of the call
    # into a SystemError
    def test_method_descriptor_wrong_type(self):
        tracer = VizTracer(verbose=0)
        tracer.start()
        with self.assertRaises(TypeError):
            list.append(5, 1)
        len([])
        tracer.stop()
        tracer.parse()
        names = [e["name"] for e in tracer.data["traceEvents"]]
        self.assertIn("builtins.len", names)
        self.assertNotIn("list.append", names)
