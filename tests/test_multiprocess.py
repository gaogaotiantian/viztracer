# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

import json
import multiprocessing
import os
import shutil
import signal
import sys
import tempfile
import textwrap
import unittest

from viztracer.report_server import ReportServer

from .cmdline_tmpl import CmdlineTmpl

file_multiprocessing = """
import multiprocessing
from multiprocessing import Process
import time


def fib(n):
    if n < 2:
        return 1
    return fib(n-1) + fib(n-2)

def f():
    fib(5)

if __name__ == "__main__":
    fib(2)
    p = Process(target=f)
    p.start()
    p.join()
    time.sleep(0.1)
"""


class TestSubprocess(CmdlineTmpl):
    script_grandparent = textwrap.dedent("""
        import subprocess
        import sys
        subprocess.run([sys.executable, "parent.py"])
    """)

    script_parent = textwrap.dedent("""
        import subprocess
        import sys
        subprocess.run([sys.executable, "child.py"])
        subprocess.run((sys.executable, "child.py"))
        subprocess.run(f"{sys.executable} child.py")
    """)

    def setUp(self):
        super().setUp()
        script = textwrap.dedent("""
            def fib(n):
                if n < 2:
                    return 1
                return fib(n-1) + fib(n-2)
            fib(5)
        """)
        with open("child.py", "w") as f:
            f.write(script)

    def tearDown(self):
        super().tearDown()
        os.remove("child.py")

    def assertSubprocessName(self, name, data):
        for entry in data["traceEvents"]:
            if entry["name"] == "process_name" and entry["args"]["name"] == name:
                break
        else:
            self.fail("no matching subprocess name")

    def test_basic(self):
        def check_func(data):
            pids = set()
            for entry in data["traceEvents"]:
                pids.add(entry["pid"])
            self.assertEqual(len(pids), 4)
            info = data["metadata"]["viztracer_file_info"]
            self.assertTrue(any("cmdline_test.py" in path for path in info["files"]))
            child_files = [path for path in info["files"] if path.endswith("child.py")]
            self.assertEqual(len(child_files), 1)
            self.assertIn("def fib(n):", info["files"][child_files[0]][0])
            self.assertTrue(
                any(loc[0] == child_files[0] for loc in info["functions"].values())
            )
            with open("result.json", encoding="utf-8") as f:
                pairs = json.load(f, object_pairs_hook=list)
            metadata = [value for key, value in pairs if key == "metadata"]
            self.assertEqual(len(metadata), 1)
            self.assertEqual(
                sum(key == "viztracer_file_info" for key, _ in metadata[0]), 1
            )

        self.template(
            ["viztracer", "-o", "result.json", "cmdline_test.py"],
            expected_output_file="result.json",
            script=self.script_parent,
            check_func=check_func,
        )

    def test_child_process(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            output_path = os.path.join(tmpdir, "result.json")
            server_proc, endpoint = ReportServer.start_process(
                output_file=output_path,
            )
            self.template(
                [
                    "viztracer",
                    "-o",
                    output_path,
                    "--report_endpoint",
                    endpoint,
                    "child.py",
                ],
                expected_output_file=None,
            )
            server_proc.__exit__(None, None, None)
            with open(output_path) as f:
                self.assertSubprocessName("child.py", json.load(f))

    def test_module(self):
        script = textwrap.dedent("""
            import subprocess
            import sys
            print(subprocess.call([sys.executable, "-m", "timeit", "-n", "100", "'1+1'"]))
        """)

        with tempfile.TemporaryDirectory() as tmpdir:
            output_file = os.path.join(tmpdir, "result.json")
            self.template(
                ["viztracer", "-o", output_file, "cmdline_test.py"],
                expected_output_file=output_file,
                expected_stdout=".*100 loops.*",
                script=script,
                check_func=lambda data: self.assertSubprocessName("timeit", data),
            )

    def test_code_string(self):
        script = textwrap.dedent("""
            import subprocess
            import sys
            p = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(0.5)'])
            p.wait()
        """)

        with tempfile.TemporaryDirectory() as tmpdir:
            output_path = os.path.join(tmpdir, "result.json")
            self.template(
                ["viztracer", "-o", output_path, "cmdline_test.py"],
                expected_output_file=output_path,
                script=script,
                check_func=lambda data: self.assertSubprocessName("python -c", data),
            )

    def test_bytes_args(self):
        script = textwrap.dedent("""
            import os
            import pathlib
            import subprocess
            import sys
            subprocess.run([pathlib.Path(sys.executable), "-c", "pass"], check=True)
            subprocess.run([os.fsencode(sys.executable), b"-c", b"pass"], check=True)
            subprocess.run([sys.executable, b"-c", "pass"], check=True)
            try:
                subprocess.run([object()])
            except TypeError:
                pass
        """)

        def check_func(data):
            pids = {entry["pid"] for entry in data["traceEvents"]}
            self.assertEqual(len(pids), 4)

        with tempfile.TemporaryDirectory() as tmpdir:
            output_path = os.path.join(tmpdir, "result.json")
            self.template(
                ["viztracer", "-o", output_path, "cmdline_test.py"],
                expected_output_file=output_path,
                script=script,
                check_func=check_func,
            )

    def test_python_entries(self):
        script = textwrap.dedent("""
            import subprocess
            import sys
            subprocess.check_output(["vizviewer", "-h"])
            if sys.platform != "win32":
                subprocess.check_output(["ls", "./"])
            try:
                subprocess.check_output(["nonexist"])
            except Exception:
                pass
        """)

        def check_func(data):
            pids = set()
            for entry in data["traceEvents"]:
                pids.add(entry["pid"])
            if sys.platform == "win32":
                # Windows uses exe for python entries and we can't hook that
                self.assertEqual(len(pids), 1)
            else:
                self.assertEqual(len(pids), 2)

        with tempfile.TemporaryDirectory() as tmpdir:
            output_path = os.path.join(tmpdir, "result.json")
            self.template(
                ["viztracer", "-o", output_path, "cmdline_test.py"],
                expected_output_file=output_path,
                script=script,
                check_func=check_func,
            )

    @unittest.skipIf(sys.platform == "win32", "Python entries are exe on Windows")
    def test_python_entry_clean_path(self):
        # python in the child's PATH may not have viztracer installed
        script = textwrap.dedent("""
            import os
            import shutil
            import subprocess
            env = {**os.environ, "PATH": os.defpath}
            subprocess.check_output([shutil.which("vizviewer"), "-h"], env=env)
        """)

        with tempfile.TemporaryDirectory() as tmpdir:
            output_path = os.path.join(tmpdir, "result.json")
            self.template(
                ["viztracer", "-o", output_path, "cmdline_test.py"],
                expected_output_file=output_path,
                script=script,
                check_func=lambda data: self.assertSubprocessName(
                    shutil.which("vizviewer"), data
                ),
            )

    def test_viztracer_entry(self):
        script = textwrap.dedent("""
            import subprocess
            import sys
            subprocess.run(["viztracer", "-o", sys.argv[1], "child.py"], check=True)
        """)

        def check_func(data):
            pids = {entry["pid"] for entry in data["traceEvents"]}
            self.assertEqual(len(pids), 1)

        with tempfile.TemporaryDirectory() as tmpdir:
            output_path = os.path.join(tmpdir, "result.json")
            child_output_path = os.path.join(tmpdir, "child.json")
            self.template(
                ["viztracer", "-o", output_path, "cmdline_test.py", child_output_path],
                expected_output_file=[output_path, child_output_path],
                script=script,
                check_func=check_func,
            )

    def test_init_kwargs(self):
        script = textwrap.dedent("""
            import json
            import subprocess
            import sys
            from viztracer import VizTracer, get_tracer

            def child_work():
                child_var = 1

            if len(sys.argv) == 1:
                init_kwargs = json.dumps(get_tracer().init_kwargs)
                subprocess.run([sys.executable, __file__, init_kwargs], check=True)
            else:
                tracer = VizTracer(**json.loads(sys.argv[1]))
                tracer.register_exit()
                tracer.start()
                child_work()
                subprocess.run([sys.executable, "-c", "child_var = 2"], check=True)
        """)

        def check_func(data):
            names = [entry["name"] for entry in data["traceEvents"]]
            self.assertTrue(any(name.startswith("child_work") for name in names))
            self.assertEqual(names.count("Variable Assign - child_var = 1"), 1)
            self.assertEqual(names.count("Variable Assign - child_var = 2"), 1)

        self.template(
            ["viztracer", "--log_var", "child_var", "--", "cmdline_test.py"],
            expected_output_file="result.json",
            script=script,
            check_func=check_func,
        )

    def test_subprocess_shell_true(self):
        script = textwrap.dedent("""
            import subprocess
            import sys
            print(subprocess.call(f"{sys.executable} sub.py", shell=True, cwd=sys.argv[1]))
        """)

        def check_func(data):
            pids = set()
            for entry in data["traceEvents"]:
                pids.add(entry["pid"])
            self.assertEqual(len(pids), 2)

        with tempfile.TemporaryDirectory() as tmpdir:
            output_path = os.path.join(tmpdir, "result.json")
            self.build_script("print('hello')", os.path.join(tmpdir, "sub.py"))
            self.template(
                ["viztracer", "-o", output_path, "cmdline_test.py", tmpdir],
                expected_output_file=output_path,
                script=script,
                expected_stdout=".*hello.*",
                check_func=check_func,
            )

    @unittest.skipIf(sys.platform == "win32", "Orphans are not reparented on Windows")
    def test_fire_and_forget_child(self):
        # A subprocess the parent doesn't wait for should still run, even if the
        # parent and its report server are gone before the child starts tracing
        with tempfile.TemporaryDirectory() as tmpdir:
            # Block the child at startup until its parent exits
            with open(os.path.join(tmpdir, "sitecustomize.py"), "w") as f:
                f.write(
                    textwrap.dedent("""
                    import os
                    import time

                    while os.getppid() == int(os.environ["PARENT_PID"]):
                        time.sleep(0.05)
                """)
                )
            marker = os.path.join(tmpdir, "marker")
            script = textwrap.dedent(f"""
                import os
                import subprocess
                import sys

                env = {{**os.environ, "PYTHONPATH": {tmpdir!r}, "PARENT_PID": str(os.getpid())}}
                subprocess.Popen([sys.executable, "-c", "open({marker!r}, 'w')"], env=env)
            """)
            output_file = os.path.join(tmpdir, "result.json")
            self.template(
                ["viztracer", "-o", output_file, "cmdline_test.py"],
                expected_output_file=output_file,
                script=script,
                expected_stderr="failed to connect to the report server",
            )
            # The child holds the stderr pipe, so it has finished by now
            self.assertFileExists(marker)

    def test_nested(self):
        def check_func(data):
            pids = set()
            for entry in data["traceEvents"]:
                pids.add(entry["pid"])
            self.assertEqual(len(pids), 5)

        with open("parent.py", "w") as f:
            f.write(self.script_parent)
        self.template(
            ["viztracer", "-o", "result.json", "cmdline_test.py"],
            expected_output_file="result.json",
            script=self.script_grandparent,
            check_func=check_func,
        )
        os.remove("parent.py")

    def test_nested_multiprocessing(self):
        def check_func(data):
            pids = set()
            for entry in data["traceEvents"]:
                pids.add(entry["pid"])
            self.assertEqual(len(pids), 3)

        with open("parent.py", "w") as f:
            f.write(file_multiprocessing)
        self.template(
            ["viztracer", "-o", "result.json", "cmdline_test.py"],
            expected_output_file="result.json",
            script=self.script_grandparent,
            check_func=check_func,
        )
        os.remove("parent.py")


class TestMultiprocessing(CmdlineTmpl):
    @unittest.skipIf(
        "fork" not in multiprocessing.get_all_start_methods(), "Requires fork"
    )
    def test_fork_after_stop(self):
        script = textwrap.dedent("""
            import multiprocessing
            from viztracer import get_tracer

            def parent_marker():
                pass

            def child_marker():
                pass

            if __name__ == "__main__":
                parent_marker()
                get_tracer().stop()
                p = multiprocessing.get_context("fork").Process(target=child_marker)
                p.start()
                p.join(5)
                if p.is_alive():
                    p.kill()
                    p.join()
                assert p.exitcode == 0, p.exitcode
        """)

        def check_func(data):
            names = [event["name"] for event in data["traceEvents"]]
            self.assertEqual(
                sum(name.startswith("parent_marker (") for name in names), 1
            )
            self.assertFalse(any(name.startswith("child_marker (") for name in names))

        self.template(
            ["viztracer", "-o", "result.json", "cmdline_test.py"],
            script=script,
            check_func=check_func,
        )

    @unittest.skipIf(sys.platform == "win32", "Requires fork")
    def test_save_with_live_fork_after_stop(self):
        # The child inherits the connection to the report server and outlives save()
        script = textwrap.dedent("""
            import os
            import signal
            from viztracer import VizTracer

            tracer = VizTracer(ignore_multiprocess=False)
            tracer.start()
            tracer.stop()
            if (pid := os.fork()) == 0:
                signal.alarm(20)
                signal.pause()
            tracer.save()
            assert os.waitpid(pid, os.WNOHANG) == (0, 0), "save() waited for the child"
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        """)

        self.template([sys.executable, "cmdline_test.py"], script=script)

    @unittest.skipIf(
        "fork" not in multiprocessing.get_all_start_methods(), "Requires fork"
    )
    def test_afterfork_callback_after_restart(self):
        script = textwrap.dedent("""
            import multiprocessing
            from viztracer import get_tracer

            def afterfork(tracer):
                print("afterfork_callback", flush=True)

            if __name__ == "__main__":
                tracer = get_tracer()
                tracer.set_afterfork(afterfork)
                tracer.stop()
                tracer.start()
                p = multiprocessing.get_context("fork").Process(target=print, args=("child",))
                p.start()
                p.join()
                assert p.exitcode == 0, p.exitcode
        """)

        result = self.template(
            ["viztracer", "-o", "result.json", "cmdline_test.py"],
            script=script,
        )
        self.assertEqual(result.stdout.decode().count("afterfork_callback"), 1)

    def test_os_fork(self):
        script = textwrap.dedent("""
            import os
            import time

            pid = os.fork()

            if pid > 0:
                time.sleep(0.1)
                print("parent")
            else:
                print("child")
        """)

        def check_func(data):
            pids = set()
            for entry in data["traceEvents"]:
                pids.add(entry["pid"])
            self.assertGreater(len(pids), 1)

        if sys.platform in ["linux", "linux2"]:
            self.template(
                ["viztracer", "-o", "result.json", "cmdline_test.py"],
                expected_output_file="result.json",
                script=script,
                check_func=check_func,
            )

    @unittest.skipIf(sys.platform not in ["linux", "linux2"], "Only works on Linux")
    def test_many_sequential_children(self):
        # The report server used to fill its stdout pipe with progress messages
        # before the main process read it, then stop accepting connections
        script = textwrap.dedent("""
            import multiprocessing

            def work():
                pass

            if __name__ == "__main__":
                ctx = multiprocessing.get_context("fork")
                for _ in range(300):
                    p = ctx.Process(target=work)
                    p.start()
                    p.join()
        """)

        def check_func(data):
            pids = {entry["pid"] for entry in data["traceEvents"]}
            self.assertEqual(len(pids), 301)

        self.template(
            ["viztracer", "-o", "result.json", "cmdline_test.py"],
            expected_output_file="result.json",
            script=script,
            check_func=check_func,
        )

    @unittest.skipIf(sys.platform not in ["linux", "linux2"], "Only works on Linux")
    def test_os_fork_term(self):
        script = textwrap.dedent("""
            import os
            import time

            pid = os.fork()

            if pid > 0:
                time.sleep(0.1)
                print("parent")
            else:
                time.sleep(4.5)
                print("child")
        """)

        def check_func_wrapper(process_num):
            def check_func(data):
                pids = set()
                for entry in data["traceEvents"]:
                    pids.add(entry["pid"])
                self.assertEqual(len(pids), process_num)

            return check_func

        result = self.template(
            ["viztracer", "-o", "result.json", "cmdline_test.py"],
            expected_output_file="result.json",
            script=script,
            check_func=check_func_wrapper(2),
        )
        self.assertIn("Waiting for", result.stdout.decode())

        result = self.template(
            ["viztracer", "-o", "result.json", "cmdline_test.py"],
            send_sig=(signal.SIGINT, 3.5),
            expected_output_file="result.json",
            script=script,
            check_func=check_func_wrapper(1),
        )

    @unittest.skipIf(sys.platform == "win32", "Does not support Windows")
    def test_wait_for_detached_child(self):
        # The main process can't tell a child that never exits from a slow
        # one, so it waits for the child's report even with --quiet, but
        # says so. Ctrl+C or SIGTERM stops the wait and saves the trace
        script = textwrap.dedent("""
            import os
            import subprocess
            import sys
            # The child runs until we exit
            code = f"print(flush=True)\\nwhile os.getppid() == {os.getpid()}: time.sleep(0.1)"
            child = subprocess.Popen(
                [sys.executable, "-c", "import os, time\\n" + code],
                start_new_session=True,
                stdout=subprocess.PIPE,
            )
            # It connected to the report server before it started
            child.stdout.readline()
        """)

        for sig in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(sig=sig):
                result = self.template(
                    ["viztracer", "--quiet", "-o", "result.json", "cmdline_test.py"],
                    script=script,
                    send_sig=(sig, "Ctrl+C to ignore and dump now."),
                    success=sig == signal.SIGINT,
                    cleanup=False,
                )
                self.assertEqual(result.returncode, 0 if sig == signal.SIGINT else -sig)
                with open("result.json") as f:
                    self.assertIn("cmdline_test.py", f.read())
                self.cleanup(output_file="result.json")

    @unittest.skipIf(sys.platform not in ["linux", "linux2"], "Only works on Linux")
    def test_os_fork_exit(self):
        script = textwrap.dedent("""
            import os
            import socket
            import sys

            # The child must still reach the report server
            socket.setdefaulttimeout(0)
            pid = os.fork()
            if pid == 0:
                sys.exit(0)
            else:
                os.waitpid(pid, 0)
        """)

        def check_func(data):
            pids = set()
            for entry in data["traceEvents"]:
                pids.add(entry["pid"])
            self.assertEqual(len(pids), 2)

        self.template(
            ["viztracer", "-o", "result.json", "cmdline_test.py"],
            expected_output_file="result.json",
            script=script,
            check_func=check_func,
        )

    def test_multiprosessing(self):
        def check_func(data):
            pids = set()
            for entry in data["traceEvents"]:
                pids.add(entry["pid"])
            self.assertGreater(len(pids), 1)

        self.template(
            ["viztracer", "-o", "result.json", "cmdline_test.py"],
            expected_output_file="result.json",
            script=file_multiprocessing,
            check_func=check_func,
            concurrency="multiprocessing",
        )

    def test_child_options(self):
        # Spawned children filter at the parent's --min_duration, log all
        # audit events with a bare --log_audit and instrument the main module
        script = textwrap.dedent("""
            import multiprocessing
            import sys
            import time

            def fast_marker():
                pass

            def slow_marker():
                time.sleep(0.2)

            def child():
                fast_marker()
                slow_marker()
                sys.audit("viztracer.test")
                child_var = 1

            if __name__ == "__main__":
                p = multiprocessing.get_context("spawn").Process(target=child)
                p.start()
                p.join()
        """)

        def check_func(data):
            names = [e["name"] for e in data["traceEvents"]]
            self.assertIn("viztracer.test", names)
            self.assertTrue(any(n.startswith("slow_marker") for n in names))
            self.assertFalse(any(n.startswith("fast_marker") for n in names))
            self.assertIn("Variable Assign - child_var = 1", names)

        self.template(
            [
                "viztracer",
                "--min_duration",
                "50000",
                "--log_audit",
                "--log_var",
                "child_var",
                "--",
                "cmdline_test.py",
            ],
            expected_output_file="result.json",
            script=script,
            check_func=check_func,
            concurrency="multiprocessing",
        )

    @unittest.skipIf(
        "forkserver" not in multiprocessing.get_all_start_methods(),
        "Only works on supported platform",
    )
    def test_multiprocessing_forkserver(self):
        script = textwrap.dedent("""
            import multiprocessing
            from multiprocessing import get_context
            def foo():
                pass
            if __name__ == "__main__":
                p = get_context('forkserver').Process(target=foo)
                p.start()
                p.join()
        """)
        script_pool = textwrap.dedent("""
            from multiprocessing import get_context
            def foo(arg):
                pass
            if __name__ == '__main__':
                with get_context('forkserver').Pool(1) as pool:
                    _ = list(pool.imap_unordered(foo, [1]))
        """)

        def check_func(data):
            pids = set()
            has_foo = False
            for entry in data["traceEvents"]:
                pids.add(entry["pid"])
                if "foo" in entry["name"]:
                    has_foo = True
            self.assertGreater(len(pids), 1)
            self.assertTrue(has_foo)

        self.template(
            ["viztracer", "-o", "result.json", "cmdline_test.py"],
            expected_output_file="result.json",
            script=script,
            check_func=check_func,
        )

        self.template(
            ["viztracer", "-o", "result.json", "cmdline_test.py"],
            expected_output_file="result.json",
            script=script_pool,
            check_func=check_func,
        )

    def test_nested_multiprosessing(self):
        script = textwrap.dedent("""
            import multiprocessing
            from multiprocessing import Process
            import time


            def fib(n):
                if n < 2:
                    return 1
                return fib(n-1) + fib(n-2)

            def f():
                fib(5)

            def spawn():
                p = Process(target=f)
                p.start()
                p.join()

            if __name__ == "__main__":
                fib(2)
                p = Process(target=spawn)
                p.start()
                p.join()
                time.sleep(0.1)
        """)

        def check_func(data):
            pids = set()
            for entry in data["traceEvents"]:
                pids.add(entry["pid"])
            self.assertEqual(len(pids), 3)

        self.template(
            ["viztracer", "-o", "result.json", "cmdline_test.py"],
            expected_output_file="result.json",
            script=script,
            check_func=check_func,
            concurrency="multiprocessing",
        )

    def test_multiprocessing_unique_name(self):
        def check_func(data):
            pids = set()
            for entry in data["traceEvents"]:
                pids.add(entry["pid"])
            self.assertEqual(len(pids), 2)

        with tempfile.TemporaryDirectory() as tmpdir:
            self.template(
                [
                    "viztracer",
                    "--output_dir",
                    tmpdir,
                    "--unique_output_file",
                    "cmdline_test.py",
                ],
                expected_output_file=None,
                script=file_multiprocessing,
                concurrency="multiprocessing",
            )
            self.assertEqual(len(os.listdir(tmpdir)), 1)
            with open(os.path.join(tmpdir, os.listdir(tmpdir)[0])) as f:
                data = json.load(f)
                check_func(data)

    def test_multiprocessing_entry_limit(self):
        def check_report(data):
            metadata = data["metadata"]
            self.assertTrue(metadata["viztracer_overflow"])
            self.assertIsInstance(metadata["viztracer_base_time_ns"], int)
            self.assertTrue(metadata["viztracer_file_info"]["functions"])

        result = self.template(
            [
                "viztracer",
                "-o",
                "result.json",
                "--tracer_entries",
                "10",
                "cmdline_test.py",
            ],
            expected_output_file="result.json",
            script=file_multiprocessing,
            expected_entries=20,
            check_func=check_report,
            concurrency="multiprocessing",
        )
        self.assertIn("buffer is full", result.stderr.decode())

    def test_ignore_multiprocessing(self):
        def check_func(data):
            pids = set()
            for entry in data["traceEvents"]:
                pids.add(entry["pid"])
            self.assertEqual(len(pids), 1)

        self.template(
            [
                "viztracer",
                "-o",
                "result.json",
                "--ignore_multiprocess",
                "cmdline_test.py",
            ],
            expected_output_file="result.json",
            script=file_multiprocessing,
            check_func=check_func,
            concurrency="multiprocessing",
        )

    def test_multiprocessing_overload(self):
        script = textwrap.dedent("""
            import multiprocessing
            from multiprocessing import Process
            import time


            class MyProcess(Process):
                def run(self):
                    self.fib(5)

                def fib(self, n):
                    if n < 2:
                        return 1
                    return self.fib(n-1) + self.fib(n-2)

            if __name__ == "__main__":
                p = MyProcess()
                p.start()
                p.join()
                time.sleep(0.1)
        """)

        def check_func(data):
            fib_count = 0
            pids = set()
            for entry in data["traceEvents"]:
                pids.add(entry["pid"])
                fib_count += 1 if "fib" in entry["name"] else 0
            self.assertGreater(len(pids), 1)
            self.assertEqual(fib_count, 15)

        self.template(
            ["viztracer", "-o", "result.json", "cmdline_test.py"],
            expected_output_file="result.json",
            script=script,
            check_func=check_func,
            concurrency="multiprocessing",
        )

    @unittest.skipIf("win32" in sys.platform, "Does not support Windows")
    def test_multiprocessing_pool(self):
        # I could not reproduce the stuck failure locally. This is only for
        # coverage anyway, just skip it on 3.8+
        script = textwrap.dedent("""
            import gc
            from multiprocessing import Process, Pool
            import os
            import time

            def f(x):
                return x*x

            if __name__ == "__main__":
                process_num = 2
                # gc seems to cause SegFault with multithreading
                # Pool creates a couple of thread and it's failing the test
                # https://github.com/python/cpython/issues/101975

                gc.disable()
                with Pool(processes=process_num) as pool:
                    print(pool.map(f, range(10)))

                    for i in pool.imap_unordered(f, range(10)):
                        print(i)

                    res = pool.apply_async(f, (20,))      # runs in *only* one process
                    print(res.get(timeout=1))             # prints "400"

                    res = pool.apply_async(os.getpid, ()) # runs in *only* one process
                    print(res.get(timeout=1))             # prints the PID of that process

                    multiple_results = [pool.apply_async(os.getpid, ()) for i in range(process_num)]
                    print([res.get(timeout=1) for res in multiple_results])
                gc.enable()
        """)

        def check_func(data):
            pids = set()
            for entry in data["traceEvents"]:
                pids.add(entry["pid"])
            self.assertGreater(len(pids), 1)

        try:
            self.template(
                ["viztracer", "-o", "result.json", "cmdline_test.py"],
                expected_output_file="result.json",
                script=script,
                check_func=check_func,
                concurrency="multiprocessing",
            )
        except Exception as e:
            # coveragepy has some issue with multiprocess pool
            if not os.getenv("COVERAGE_RUN"):
                raise e

    @unittest.skipIf("win32" in sys.platform, "Does not support Windows")
    def test_multiprocessing_pool_with_pickle(self):
        script = textwrap.dedent("""
            from multiprocessing import get_context

            class Bar:
                pass

            def foo(args):
                return Bar()

            if __name__ == '__main__':
                with get_context('spawn').Pool(1) as pool:
                    _ = list(pool.imap_unordered(foo, [1]))
        """)

        def check_func(data):
            pids = set()
            for entry in data["traceEvents"]:
                pids.add(entry["pid"])
            self.assertGreater(len(pids), 1)

        self.template(
            ["viztracer", "-o", "result.json", "cmdline_test.py"],
            expected_output_file="result.json",
            script=script,
            check_func=check_func,
            concurrency="multiprocessing",
        )

    def test_process_pool_abnormal_exit(self):
        # A ProcessPoolExecutor that is never shut down must not hang the exit
        # when the script ends with an exception
        script = textwrap.dedent("""
            from concurrent.futures import ProcessPoolExecutor
            import sys

            def work():
                return 42

            if __name__ == "__main__":
                pool = ProcessPoolExecutor(1)
                pool.submit(work).result()
                sys.exit(23)
        """)
        result = self.template(
            ["viztracer", "-o", "result.json", "cmdline_test.py"],
            script=script,
            success=False,
            check_func=lambda data: self.assertFunctionInEvents(data, "work ("),
        )
        self.assertEqual(result.returncode, 23)

    @unittest.skipIf("win32" in sys.platform, "Does not support Windows")
    def test_process_pool_broken(self):
        # A broken ProcessPoolExecutor terminates its other workers by SIGTERM
        # and joins them. They must save the trace and die, the worker loop
        # catches a SystemExit raised in the task
        script = textwrap.dedent("""
            import multiprocessing
            import os
            import signal
            import time
            from concurrent.futures import ProcessPoolExecutor


            def init(event):
                global started
                started = event


            def work(i):
                if i == 0:
                    started.wait()
                    os.kill(os.getpid(), signal.SIGKILL)
                # Like a long call into C, handle the pool's SIGTERMs late
                signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
                started.set()
                time.sleep(1)
                signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})


            if __name__ == "__main__":
                started = multiprocessing.Event()
                with ProcessPoolExecutor(2, initializer=init, initargs=(started,)) as pool:
                    pool.submit(work, 0)
                    pool.submit(work, 1)
                print("shutdown", flush=True)
        """)
        self.template(
            ["viztracer", "-o", "result.json", "cmdline_test.py"],
            script=script,
            expected_stdout="shutdown",
            check_func=lambda data: self.assertFunctionInEvents(data, "work ("),
        )

    @unittest.skipIf("win32" in sys.platform, "Does not support Windows")
    def test_os_fork_sigmask(self):
        # viztracer blocks SIGTERM during fork and must restore the mask after
        script = textwrap.dedent("""
            import os
            import signal
            import sys


            def fork_and_check(sigterm_blocked):
                # SIGTERM should be blocked in both processes after fork only if it was before
                pid = os.fork()
                blocked = signal.SIGTERM in signal.pthread_sigmask(signal.SIG_BLOCK, [])
                if pid == 0:
                    sys.exit(0 if blocked == sigterm_blocked else 1)
                _, status = os.waitpid(pid, 0)
                return blocked == sigterm_blocked and os.waitstatus_to_exitcode(status) == 0


            ok = fork_and_check(False)
            signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
            ok = fork_and_check(True) and ok
            sys.exit(0 if ok else 1)
        """)

        self.template(
            ["viztracer", "-o", "result.json", "cmdline_test.py"],
            expected_output_file="result.json",
            script=script,
        )

    @unittest.skipIf("win32" in sys.platform, "Does not support Windows")
    def test_os_fork_sigmask_threads(self):
        # Threads forking at the same time must each keep their own mask
        script = textwrap.dedent("""
            import os
            import signal
            import threading

            blocked = {}


            def fork(block):
                if block:
                    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
                for _ in range(100):
                    if (pid := os.fork()) == 0:
                        os._exit(0)
                    os.waitpid(pid, 0)
                blocked[block] = signal.SIGTERM in signal.pthread_sigmask(signal.SIG_BLOCK, [])


            t = threading.Thread(target=fork, args=(True,))
            t.start()
            fork(False)
            t.join()
            assert blocked == {True: True, False: False}, blocked
        """)

        self.template(
            ["viztracer", "-o", "result.json", "cmdline_test.py"],
            expected_output_file="result.json",
            script=script,
        )

    @unittest.skipIf("win32" in sys.platform, "Does not support Windows")
    def test_os_fork_no_resource_warning(self):
        # A warning in the child can deadlock if another thread was issuing one
        script = textwrap.dedent("""
            import os
            import warnings

            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                pid = os.fork()
            if pid == 0:
                os._exit(len(caught))
            _, status = os.waitpid(pid, 0)
            assert status == 0
        """)

        self.template(
            ["viztracer", "-o", "result.json", "cmdline_test.py"],
            expected_output_file="result.json",
            script=script,
        )

    @unittest.skipIf("win32" in sys.platform, "Does not support Windows")
    def test_multiprocessing_terminate_after_start(self):
        script = textwrap.dedent("""
            import multiprocessing
            import sys
            import time

            # Pool.terminate() sends SIGTERM to a worker right after forking it, before the
            # child is set up. The SIGTERM must not be lost, or the child never exits.
            if __name__ == "__main__":
                # daemon=True so the parent can still exit if the child survives
                p = multiprocessing.get_context("fork").Process(
                    target=time.sleep, args=(60,), daemon=True
                )
                p.start()
                p.terminate()
                p.join(10)
                sys.exit(1 if p.is_alive() else 0)
        """)

        self.template(
            ["viztracer", "-o", "result.json", "cmdline_test.py"],
            expected_output_file="result.json",
            script=script,
        )

    @unittest.skipIf("win32" in sys.platform, "Does not support Windows")
    def test_multiprocessing_terminate_while_starting(self):
        script = textwrap.dedent("""
            import multiprocessing
            import os
            import signal

            def before_fork():
                pass

            if __name__ == "__main__":
                before_fork()
                # Runs right after viztracer's own hook
                os.register_at_fork(after_in_child=lambda: os.kill(os.getpid(), signal.SIGTERM))
                p = multiprocessing.get_context("fork").Process(target=print)
                p.start()
                p.join()
                assert p.exitcode == -signal.SIGTERM
        """)

        def check_func(data):
            names = [entry["name"].split(" ")[0] for entry in data["traceEvents"]]
            self.assertEqual(names.count("before_fork"), 1)

        self.template(
            ["viztracer", "-o", "result.json", "cmdline_test.py"],
            expected_output_file="result.json",
            script=script,
            check_func=check_func,
        )

    @unittest.skipIf("win32" in sys.platform, "Does not support Windows")
    def test_multiprocessing_pool_sigterm_lost(self):
        # Pool.terminate() must not wait forever for a worker that missed its
        # SIGTERM, and must not run the worker's SIGTERM handler twice
        for slow_handler in (False, True):
            with self.subTest(slow_handler=slow_handler):
                script = textwrap.dedent(f"""
                    import multiprocessing
                    import signal
                    import sys
                    import threading
                    import time


                    def handler(signum, frame):
                        print("handler", flush=True)
                        time.sleep(1.5)
                        sys.exit(0)


                    def wait_with_sigterm_pending(lock, started):
                        if {slow_handler}:
                            signal.signal(signal.SIGTERM, handler)
                        # If SIGTERM arrives right before the worker blocks in sem_wait(),
                        # its handler can't run until the wait returns. Let a thread
                        # receive SIGTERM, so the wait isn't interrupted either
                        threading.Thread(target=time.sleep, args=(60,), daemon=True).start()
                        signal.pthread_sigmask(signal.SIG_BLOCK, {{signal.SIGTERM}})
                        started.set()
                        lock.acquire()


                    def start_pool():
                        lock = multiprocessing.Lock()
                        lock.acquire()
                        started = multiprocessing.Event()
                        pool = multiprocessing.Pool(1, initializer=wait_with_sigterm_pending, initargs=(lock, started))
                        started.wait()
                        return pool


                    if __name__ == "__main__":
                        start_pool().terminate()
                        # multiprocessing terminates a pool still open at exit, after viztracer stops
                        pool = start_pool()
                """)

                def check_func(data):
                    pids = set()
                    for entry in data["traceEvents"]:
                        if "wait_with_sigterm_pending" in entry["name"]:
                            pids.add(entry["pid"])
                    self.assertEqual(len(pids), 2)

                result = self.template(
                    ["viztracer", "-o", "result.json", "cmdline_test.py"],
                    expected_output_file="result.json",
                    script=script,
                    check_func=check_func,
                )
                self.assertEqual(
                    result.stdout.decode().count("handler"), 2 if slow_handler else 0
                )

    @unittest.skipIf("win32" in sys.platform, "Does not support Windows")
    def test_sigterm_after_exit_routine(self):
        script = textwrap.dedent("""
            import os
            import signal

            from viztracer import VizTracer

            tracer = VizTracer(verbose=0)
            tracer.register_exit()
            tracer.start()
            tracer.exit_routine()
            # Pool can send SIGTERM again after the worker saved its trace
            os.kill(os.getpid(), signal.SIGTERM)
        """)

        # After the trace is saved, SIGTERM terminates the process by default
        result = self.template(
            [sys.executable, "cmdline_test.py"],
            expected_output_file="result.json",
            script=script,
            success=False,
            check_func=lambda data: self.assertIn("traceEvents", data),
        )
        self.assertEqual(result.returncode, -signal.SIGTERM)

    @unittest.skipIf("win32" in sys.platform, "Does not support Windows")
    def test_sigterm_in_exit_function(self):
        # A SIGTERM during multiprocessing's exit hook should let it finish
        # and save the trace, not exit before viztracer's finalizer runs.
        # Then the process dies by SIGTERM
        script = textwrap.dedent("""
            import os
            import signal
            from multiprocessing.util import Finalize

            # exitpriority=0 runs in multiprocessing's atexit hook before viztracer saves
            Finalize(None, os.kill, args=(os.getpid(), signal.SIGTERM), exitpriority=0)
        """)

        result = self.template(
            ["viztracer", "-o", "result.json", "cmdline_test.py"],
            expected_output_file="result.json",
            script=script,
            success=False,
            check_func=lambda data: self.assertIn("traceEvents", data),
        )
        self.assertEqual(result.returncode, -signal.SIGTERM)

    @unittest.skipIf("win32" in sys.platform, "Does not support Windows")
    def test_sigterm_handler_kept(self):
        for handler, expected in (
            ("signal.SIG_IGN", "alive"),
            ("lambda signum, frame: sys.exit(3)", "exitcode 3"),
        ):
            with self.subTest(handler=handler):
                script = textwrap.dedent(f"""
                    import multiprocessing
                    import signal
                    import sys
                    import time


                    def child(ready):
                        ready.set()
                        time.sleep(60)


                    if __name__ == "__main__":
                        # A worker keeps the SIGTERM handler set before it started, like untraced
                        signal.signal(signal.SIGTERM, {handler})
                        ready = multiprocessing.Event()
                        p = multiprocessing.get_context("fork").Process(target=child, args=(ready,))
                        p.start()
                        ready.wait()
                        p.terminate()
                        p.join(1)
                        print("alive" if p.is_alive() else f"exitcode {{p.exitcode}}", flush=True)
                        p.kill()
                """)

                self.template(
                    ["viztracer", "-o", "result.json", "cmdline_test.py"],
                    expected_output_file="result.json",
                    script=script,
                    expected_stdout=expected,
                )

    def test_multiprosessing_stack_depth(self):
        script = textwrap.dedent("""
            import multiprocessing
            from multiprocessing import Process
            import time
            from viztracer import get_tracer


            def fib(n):
                if n < 2:
                    return 1
                return fib(n-1) + fib(n-2)

            def f():
                fib(5)

            def cb(tracer):
                print(tracer)
                tracer.max_stack_depth = 2

            if __name__ == "__main__":
                get_tracer().set_afterfork(cb)
                p = Process(target=f)
                p.start()
                p.join()
                time.sleep(0.1)
        """)

        def check_func(data):
            for entry in data["traceEvents"]:
                self.assertNotIn("fib", entry["name"].split())

        if multiprocessing.get_start_method() == "fork":
            self.template(
                ["viztracer", "-o", "result.json", "cmdline_test.py"],
                expected_output_file="result.json",
                script=script,
                check_func=check_func,
                concurrency="multiprocessing",
            )

    @unittest.skipIf(
        multiprocessing.get_start_method() != "fork", "Only need to test fork"
    )
    def test_multiprocessing_daemon(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            script = textwrap.dedent(f"""
                import multiprocessing
                from viztracer import trace_and_save
                @trace_and_save(output_dir={repr(tmpdir)})
                def foo():
                    pass
                p = multiprocessing.Process(target=foo, daemon=True)
                p.start()
                p.join()
            """)

            self.template(
                [sys.executable, "cmdline_test.py"],
                expected_output_file=None,
                script=script,
                concurrency="multiprocessing",
            )

            self.assertEqual(len(os.listdir(tmpdir)), 1)
            with open(os.path.join(tmpdir, os.listdir(tmpdir)[0])) as f:
                data = json.load(f)
                events = [event for event in data["traceEvents"] if event["ph"] == "X"]
                self.assertEqual(len(events), 1)
                self.assertIn("foo", events[0]["name"])

    @unittest.skipIf(
        "fork" not in multiprocessing.get_all_start_methods(), "Only need to test fork"
    )
    def test_multiprocessing_stack_depth(self):
        script = textwrap.dedent("""
            import multiprocessing
            def factorial(n):
                if n == 0:
                    return 1
                else:
                    return n * factorial(n - 1)
            if __name__ == "__main__":
                p = multiprocessing.get_context("fork").Process(target=factorial, args=(15,))
                p.start()
                p.join()
        """)

        def check_func(data):
            count = 0
            for entry in data["traceEvents"]:
                if "factorial" in entry["name"]:
                    count += 1
            self.assertEqual(count, 9)

        self.template(
            ["viztracer", "--max_stack_depth", "10", "cmdline_test.py"],
            expected_output_file="result.json",
            script=script,
            check_func=check_func,
            concurrency="multiprocessing",
        )

    @unittest.skipIf(
        "fork" not in multiprocessing.get_all_start_methods(), "Only need to test fork"
    )
    def test_fork_thread_id(self):
        script = textwrap.dedent("""
            import multiprocessing
            import threading
            def f():
                pass
            if __name__ == "__main__":
                t = threading.Thread(target=f)
                t.start()
                t.join()
                p = multiprocessing.get_context("fork").Process(target=f)
                p.start()
                p.join()
        """)

        def check_func(data):
            threads = {}
            for event in data["traceEvents"]:
                if event["name"] not in ("process_name", "process_sort_index"):
                    threads.setdefault(event["pid"], set()).add(event["tid"])
            # Only the forking thread exists in the child, with a new tid
            child, parent = sorted(threads.values(), key=len)
            self.assertEqual((len(child), len(parent)), (1, 2))
            self.assertTrue(child.isdisjoint(parent))

        self.template(
            ["viztracer", "-o", "result.json", "cmdline_test.py"],
            expected_output_file="result.json",
            script=script,
            check_func=check_func,
            concurrency="multiprocessing",
        )


class TestInlineSupport(CmdlineTmpl):
    def test_inline_basic(self):
        script = textwrap.dedent("""
            import multiprocessing

            from viztracer import VizTracer

            def target():
                return 1

            if __name__ == "__main__":
                with VizTracer(ignore_multiprocess=False):
                    p = multiprocessing.Process(target=target)
                    p.start()
                    p.join()
        """)

        def check_func(data):
            pids = set()
            for entry in data["traceEvents"]:
                pids.add(entry["pid"])
            self.assertEqual(len(pids), 2)

        self.template(
            [sys.executable, "cmdline_test.py"],
            expected_output_file="result.json",
            script=script,
            check_func=check_func,
        )

    @unittest.skipIf("win32" in sys.platform, "Does not support Windows")
    def test_inline_fork(self):
        script = textwrap.dedent("""
            import os
            from viztracer import VizTracer

            with VizTracer(ignore_multiprocess=False):
                if (pid := os.fork()) == 0:
                    pass
                else:
                    os.waitpid(pid, 0)
        """)

        def check_func(data):
            pids = set()
            for entry in data["traceEvents"]:
                pids.add(entry["pid"])
            self.assertEqual(len(pids), 2)

        result = self.template(
            [sys.executable, "cmdline_test.py"],
            expected_output_file="result.json",
            script=script,
            check_func=check_func,
        )
        # The child saves its trace when the with block ends, not again at exit
        self.assertNotIn(b"Warning", result.stderr)

    @unittest.skipIf("win32" in sys.platform, "Does not support Windows")
    def test_fork_without_multiprocess(self):
        # Only multiprocess tracing blocks SIGTERM across fork
        script = textwrap.dedent("""
            import os
            import signal
            import sys
            from viztracer import VizTracer

            signal.signal(signal.SIGTERM, lambda *args: None)
            os.register_at_fork(after_in_child=lambda: os.kill(os.getpid(), signal.SIGTERM))
            with VizTracer(log_audit=[]):
                pass
            if (pid := os.fork()) == 0:
                sys.exit(0)
            assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0
        """)

        self.template(
            [sys.executable, "cmdline_test.py"],
            expected_output_file="result.json",
            script=script,
        )

    @unittest.skipIf(sys.platform == "win32", "Can't send SIGTERM on Windows")
    def test_inline_sigterm(self):
        # The trace is saved, then the process dies by SIGTERM without leaving
        # the with block. The tracer that owns the report server exits through
        # SystemExit instead, so the program's cleanup can stop the children
        for ignore_multiprocess, returncode in ((True, -signal.SIGTERM), (False, 0)):
            with self.subTest(ignore_multiprocess=ignore_multiprocess):
                script = textwrap.dedent(f"""
                    import time
                    from viztracer import VizTracer

                    with VizTracer(ignore_multiprocess={ignore_multiprocess}) as tracer:
                        tracer.register_exit()
                        print("ready", flush=True)
                        while True:
                            time.sleep(0.5)
                """)

                result = self.template(
                    [sys.executable, "cmdline_test.py"],
                    expected_output_file="result.json",
                    script=script,
                    send_sig=(signal.SIGTERM, "ready"),
                    success=returncode == 0,
                    check_func=lambda data: self.assertIn("traceEvents", data),
                )
                self.assertEqual(result.returncode, returncode)

    def test_inline_hook_uninstall(self):
        script = textwrap.dedent("""
            import subprocess

            from viztracer import VizTracer
            from viztracer.patch import install_all_hooks

            if __name__ == "__main__":
                original_init = subprocess.Popen.__init__
                tracer = VizTracer(ignore_multiprocess=False, register_global=False)
                # mimic tracer.start() because tracing will overwrite coverage
                install_all_hooks(tracer)
                assert subprocess.Popen.__init__ != original_init
                del tracer
                assert subprocess.Popen.__init__ == original_init
        """)

        self.template(
            [sys.executable, "cmdline_test.py"],
            script=script,
            expected_output_file=None,
        )

    @unittest.skipIf(sys.platform != "win32", "Only test on Windows")
    def test_inline_hook_uninstall_windows(self):
        script = textwrap.dedent("""
            import multiprocessing

            from viztracer import VizTracer
            from viztracer.patch import install_all_hooks

            if __name__ == "__main__":
                tracer = VizTracer(ignore_multiprocess=False, register_global=False)
                # mimic tracer.start() because tracing will overwrite coverage
                install_all_hooks(tracer)
                prog = multiprocessing.spawn.get_command_line()[2]
                assert "viztracer.patch" in prog
                get_command_line = multiprocessing.spawn.get_command_line
                del tracer
                prog = multiprocessing.spawn.get_command_line()[2]
                assert "viztracer.patch" not in prog
                prog = get_command_line()[2]
                assert "viztracer.patch" not in prog
        """)

        self.template(
            [sys.executable, "cmdline_test.py"],
            script=script,
            expected_output_file=None,
        )

    def test_multiple_instances(self):
        script = textwrap.dedent("""
            import multiprocessing

            from viztracer import VizTracer

            def foo():
                return 1

            if __name__ == "__main__":
                with VizTracer(output_file="result1.json", ignore_multiprocess=False):
                    ctx = multiprocessing.get_context("spawn")
                    p = ctx.Process(target=foo)
                    p.start()
                    p.join()

                with VizTracer(output_file="result2.json", ignore_multiprocess=False):
                    ctx = multiprocessing.get_context("spawn")
                    p = ctx.Process(target=foo)
                    p.start()
                    p.join()
        """)

        def check_func(data):
            pids = set()
            for entry in data["traceEvents"]:
                pids.add(entry["pid"])
            self.assertEqual(len(pids), 2)

        self.template(
            [sys.executable, "cmdline_test.py"],
            expected_output_file=["result1.json", "result2.json"],
            script=script,
            check_func=check_func,
        )

    def test_delete_stopped_tracer(self):
        script = textwrap.dedent("""
            import subprocess
            import sys
            from viztracer import VizTracer

            with VizTracer(ignore_multiprocess=False) as tracer:
                pass
            with VizTracer(ignore_multiprocess=False):
                del tracer
                subprocess.run([sys.executable, "-c", "pass"])
        """)

        def check_func(data):
            pids = {entry["pid"] for entry in data["traceEvents"]}
            self.assertEqual(len(pids), 2)

        self.template(
            [sys.executable, "cmdline_test.py"],
            expected_output_file="result.json",
            script=script,
            check_func=check_func,
        )

    def test_uninstall(self):
        script = textwrap.dedent("""
            import multiprocessing
            import signal
            import subprocess
            import sys
            from viztracer import VizTracer
            original_init = subprocess.Popen.__init__
            original_terminate = multiprocessing.Process.terminate
            with VizTracer(ignore_multiprocess=False) as tracer:
                assert subprocess.Popen.__init__ != original_init
                # Only register_exit() replaces the SIGTERM handler
                assert signal.getsignal(signal.SIGTERM) == signal.SIG_DFL
                tracer.register_exit()
                tracer.register_exit()
                assert signal.getsignal(signal.SIGTERM) != signal.SIG_DFL
                assert sys.platform == "win32" or signal.getsignal(signal.SIGURG) != signal.SIG_DFL
            assert subprocess.Popen.__init__ == original_init
            assert multiprocessing.Process.terminate == original_terminate
            assert signal.getsignal(signal.SIGTERM) == signal.SIG_DFL
            assert sys.platform == "win32" or signal.getsignal(signal.SIGURG) == signal.SIG_DFL
        """)

        result = self.template(
            [sys.executable, "cmdline_test.py"],
            expected_output_file="result.json",
            script=script,
        )
        # The with block saves the trace, not again at exit
        self.assertNotIn(b"Saving trace data", result.stdout)


@unittest.skipIf(
    "free-threading" in sys.version, "loky does not support free-threading now"
)
class TestLoky(CmdlineTmpl):
    def test_loky_basic(self):
        script = textwrap.dedent("""
            from loky import get_reusable_executor
            import time
            import random


            def my_function(*args):
               duration = random.uniform(0.1, 0.3)
               time.sleep(duration)


            e = get_reusable_executor(max_workers=4)
            e.map(my_function, range(5))
        """)

        def check_func(data):
            pids = set()
            for event in data["traceEvents"]:
                pids.add(event["pid"])
            # main, 4 workers, and a forked main on Linux
            self.assertGreaterEqual(len(pids), 5)

        self.template(
            ["viztracer", "cmdline_test.py"],
            script=script,
            check_func=check_func,
            concurrency="multiprocessing",
        )
