# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt


import json
import os
import select
import signal
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import warnings

from viztracer import VizTracer
from viztracer.report_server import ReportServer
from viztracer.vizplugin import VizPluginBase

from .cmdline_tmpl import CmdlineTmpl
from .util import cmd_with_coverage, get_free_port


class TestReportServer(CmdlineTmpl):
    def test_report_server_with_endpoint(self):
        script = textwrap.dedent("""
            def foo():
                pass
            foo()
        """)

        with tempfile.TemporaryDirectory() as tmpdir:
            endpoint = f"127.0.0.1:{get_free_port()}"
            server_proc, actual_endpoint = ReportServer.start_process(
                output_file=f"{tmpdir}/result.json",
                report_endpoint=endpoint,
            )
            self.assertEqual(endpoint, actual_endpoint)

            self.template(
                ["viztracer", "--report_endpoint", endpoint, "cmdline_test.py"],
                script=script,
                expected_output_file=None,
            )
            server_proc.__exit__(None, None, None)

            with open(f"{tmpdir}/result.json") as f:
                data = json.load(f)
                self.assertTrue(
                    any("foo" in event["name"] for event in data["traceEvents"])
                )

    def test_cleared(self):
        server = ReportServer(
            output_file="result.json",
        )

        server.clear()

        with self.assertRaises(RuntimeError):
            server.run()

    @unittest.skipIf(
        sys.platform == "win32",
        "Skip Windows due to subprocess signal handling differences",
    )
    def test_no_data(self):
        cmd = cmd_with_coverage(
            [
                "viztracer",
                "--report_server",
                "--quiet",
                "-o",
                "result.json",
            ]
        )
        p = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        _, err = p.communicate("\n")
        self.assertIn("No reports collected, nothing to save.", err)

    @unittest.skipIf(sys.platform == "win32", "Requires POSIX process groups")
    def test_process_group_signals(self):
        def read_until(stream, marker: bytes, timeout: float) -> bytes | None:
            """Read a process's stdout until the marker appears. Returns the data read
            so far, or None if the marker didn't show up in time."""
            end_time = time.monotonic() + timeout
            buf = b""
            fd = stream.fileno()
            while time.monotonic() < end_time:
                if select.select([fd], [], [], 0.1)[0]:
                    chunk = os.read(fd, 4096)
                    if not chunk:
                        return None
                    buf += chunk
                    if marker in buf:
                        return buf
            return None

        script = textwrap.dedent("""
            import time

            def work():
                print('ready', flush=True)
                time.sleep(60)

            work()
        """)
        with tempfile.TemporaryDirectory() as tmpdir:
            for sig in (signal.SIGINT, signal.SIGTERM):
                with self.subTest(signal=sig):
                    output_file = os.path.join(tmpdir, f"{sig.name}.json")
                    proc = subprocess.Popen(
                        [
                            sys.executable,
                            "-m",
                            "viztracer",
                            "-o",
                            output_file,
                            "-c",
                            script,
                        ],
                        start_new_session=True,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                    )
                    try:
                        self.assertIsNotNone(read_until(proc.stdout, b"ready\n", 30))
                        os.killpg(proc.pid, sig)
                        output, _ = proc.communicate(timeout=30)
                    finally:
                        if proc.poll() is None:
                            proc.kill()
                            proc.wait()
                    self.assertTrue(os.path.isfile(output_file), output)
                    with open(output_file) as f:
                        data = json.load(f)
                    self.assertTrue(
                        any("work" in event["name"] for event in data["traceEvents"]),
                        output,
                    )

    def test_report_server_orphan_guard(self):
        # A server whose parent pid doesn't match its real parent, e.g. because
        # the tracer that started it died, gives up instead of waiting forever.
        with tempfile.TemporaryDirectory() as tmpdir:
            server_proc, _ = ReportServer.start_process(
                output_file=f"{tmpdir}/result.json",
                report_endpoint=f"127.0.0.1:{get_free_port()}|parent_pid=99999999",
            )
            try:
                self.assertEqual(0, server_proc.wait(timeout=15))
            finally:
                if server_proc.poll() is None:
                    server_proc.kill()
                    server_proc.wait()

    def test_exit_routine_terminates_on_save_error(self):
        # terminate() must run even when save() raises at exit, so that plugins
        # get their terminate event.
        class TerminateProbePlugin(VizPluginBase):
            def __init__(self):
                self.terminated = False

            def support_version(self):
                return "0.10.5"

            def message(self, m_type, payload):
                if m_type == "command" and payload["cmd_type"] == "terminate":
                    self.terminated = True
                    return {"success": True}
                return {}

        pl = TerminateProbePlugin()
        with tempfile.TemporaryDirectory() as tmpdir:
            tracer = VizTracer(
                output_file=f"{tmpdir}/result.json",
                ignore_multiprocess=False,
                verbose=0,
                plugins=[pl],
            )
            tracer.start()
            tracer.report_server_process.kill()
            tracer.report_server_process.wait()
            tracer.exit_routine()
            self.assertTrue(pl.terminated)

    def test_trace_not_saved(self):
        # The CLI fails with a clear error, not a traceback, if it loses the trace
        with tempfile.TemporaryDirectory() as tmpdir:
            output_dir = os.path.join(tmpdir, "output")
            cases = {
                "server killed": (
                    [],
                    textwrap.dedent("""
                    from viztracer import get_tracer
                    get_tracer().report_server_process.kill()
                """),
                ),
                # The report server can't create the directory
                "write failed": (
                    ["-o", os.path.join(output_dir, "result.json")],
                    f"open({output_dir!r}, 'w').close()\n",
                ),
            }
            if sys.platform != "win32":
                # Like daemons and sandboxes, this closes the report socket too
                cases["fds closed"] = ([], "import os\nos.closerange(3, 1024)\n")
            for name, (args, script) in cases.items():
                with self.subTest(name):
                    result = self.template(
                        ["viztracer", *args, "cmdline_test.py"],
                        script=script,
                        success=False,
                        expected_output_file=None,
                        expected_stderr="Failed to save the trace",
                    )
                    self.assertNotIn("Traceback", result.stderr.decode())

    @unittest.skipIf(sys.platform == "win32", "No RLIMIT_NOFILE on Windows")
    def test_many_processes(self):
        # The report server holds a connection for each traced process that is
        # alive, more than the soft limit of file descriptors here
        import resource

        script = textwrap.dedent("""
            import multiprocessing as mp

            def leaf(barrier):
                barrier.wait(60)

            def mid(barrier):
                leaves = [mp.Process(target=leaf, args=(barrier,)) for _ in range(10)]
                for p in leaves:
                    p.start()
                for p in leaves:
                    p.join()

            if __name__ == "__main__":
                barrier = mp.Barrier(61)
                mids = [mp.Process(target=mid, args=(barrier,)) for _ in range(6)]
                for p in mids:
                    p.start()
                barrier.wait(60)
                for p in mids:
                    p.join()
        """)

        def limit_fds():
            _, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
            resource.setrlimit(resource.RLIMIT_NOFILE, (64, hard))

        with tempfile.TemporaryDirectory() as tmpdir:
            script_file = os.path.join(tmpdir, "script.py")
            output_file = os.path.join(tmpdir, "result.json")
            with open(script_file, "w") as f:
                f.write(script)
            result = subprocess.run(
                cmd_with_coverage(
                    [sys.executable, "-m", "viztracer", "-o", output_file, script_file]
                ),
                preexec_fn=limit_fds,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=120,
            )
            self.assertEqual(0, result.returncode, result.stdout)
            with open(output_file) as f:
                pids = {event["pid"] for event in json.load(f)["traceEvents"]}
            self.assertEqual(67, len(pids))

    def test_report_server_down(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with self.assertRaises(RuntimeError):
                with VizTracer(ignore_multiprocess=False) as tracer:
                    tracer.report_server_process.terminate()

    def test_unreachable_report_server(self):
        # If the report server is unreachable, the program should run untraced
        # instead of raising, and exiting should not try to save and warn
        with socket.create_server(("127.0.0.1", 0)) as closing_server:
            # Accepts the connection but closes it before the greeting
            threading.Thread(target=lambda: closing_server.accept()[0].close()).start()
            for port in (get_free_port(), closing_server.getsockname()[1]):
                with self.subTest(port=port):
                    tracer = VizTracer(
                        report_endpoint=f"127.0.0.1:{port}",
                        ignore_multiprocess=False,
                        verbose=0,
                    )
                    with warnings.catch_warnings(record=True) as caught:
                        warnings.simplefilter("always")
                        tracer.start()
                        self.assertFalse(tracer.enable)
                        tracer.exit_routine()
                    self.assertEqual(caught, [])

    @unittest.skipIf(sys.platform == "win32", "fork is not available on Windows")
    def test_report_server_down_before_fork(self):
        # A forked child should still run if it can't reconnect to the report server
        script = textwrap.dedent(f"""
            import multiprocessing
            import os
            import sys
            from viztracer import get_tracer

            def child():
                print("child ran", flush=True)

            # Forked children reconnect to this endpoint, but nothing listens on it
            get_tracer().report_endpoint = "127.0.0.1:{get_free_port()}"

            if (pid := os.fork()) == 0:
                child()
                sys.exit(3)
            print("os child exit", os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]))

            p = multiprocessing.get_context("fork").Process(target=child)
            p.start()
            p.join()
            print("mp child exit", p.exitcode)
        """)
        result = self.template(
            ["viztracer", "cmdline_test.py"],
            script=script,
            expected_stderr="failed to connect to the report server",
            concurrency="multiprocessing",
        )
        stdout = result.stdout.decode()
        self.assertEqual(stdout.count("child ran"), 2)
        self.assertIn("os child exit 3", stdout)
        self.assertIn("mp child exit 0", stdout)

    def test_report_server_env_variable(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            report_server_cmd = cmd_with_coverage(
                [
                    "viztracer",
                    "--report_server",
                    "-o",
                    f"{tmpdir}/result.json",
                ]
            )

            port = get_free_port()

            report_server_proc = subprocess.Popen(
                report_server_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                env={
                    "VIZTRACER_REPORT_SERVER_ENDPOINT": f"127.0.0.1:{port}",
                    **os.environ,
                },
                text=True,
            )

            script_cmd = cmd_with_coverage(["viztracer", "-c", "print('hello')"])

            line = report_server_proc.stdout.readline()
            self.assertIn(f"127.0.0.1:{port}", line)

            script_proc = subprocess.Popen(
                script_cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env={
                    "VIZTRACER_REPORT_SERVER_ENDPOINT": f"127.0.0.1:{port}",
                    **os.environ,
                },
                text=True,
            )

            script_proc.wait()

            report_server_proc.wait()
            report_server_proc.stdout.close()

            self.assertFileExists(f"{tmpdir}/result.json")

            with open(f"{tmpdir}/result.json") as f:
                data = json.load(f)
                self.assertTrue(
                    any("print" in event["name"] for event in data["traceEvents"])
                )

    @unittest.skipIf(
        sys.platform == "win32",
        "Skip Windows because we can't send SIGINT to subprocess properly",
    )
    def test_report_server_devnull_stdin(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cmd = cmd_with_coverage(
                [
                    "viztracer",
                    "--report_server",
                    "-o",
                    f"{tmpdir}/result.json",
                ]
            )

            report_server_proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )

            report_server_proc.stdout.readline()  # Read the starting line
            time.sleep(0.1)
            report_server_proc.send_signal(signal.SIGINT)

            report_server_proc.wait()
            report_server_proc.stdout.close()

            self.assertEqual(0, report_server_proc.returncode)

    def test_untrusted_connection(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            script = textwrap.dedent(f"""
                import json
                import socket
                from viztracer import get_tracer

                trailer = {{
                    "metadata": {{}},
                    "functions": {{}},
                    "total_events": 1,
                    "output_file": {os.path.join(tmpdir, "forged.json")!r},
                }}
                event = {{"name": "forged", "ph": "i", "ts": 1}}
                report = json.dumps(event) + chr(0) + json.dumps(trailer)
                host, port = get_tracer().report_endpoint.split(":")[:2]
                with socket.create_connection((host, int(port))) as sock:
                    sock.sendall(report.encode())
            """)
            self.template(
                ["viztracer", "cmdline_test.py"],
                script=script,
                check_func=lambda data: self.assertNotIn(
                    "forged", [event["name"] for event in data["traceEvents"]]
                ),
            )

    def test_script_stdin(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            # A blank line used to make the report server quit
            result = subprocess.run(
                cmd_with_coverage(
                    [
                        "viztracer",
                        "-o",
                        f"{tmpdir}/result.json",
                        "-c",
                        "import sys; print(repr(sys.stdin.read()))",
                    ]
                ),
                input="\nhello\n",
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(repr("\nhello\n"), result.stdout)
            self.assertTrue(os.path.exists(f"{tmpdir}/result.json"))

    def test_report_server_stdin_eof(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            endpoint = f"127.0.0.1:{get_free_port()}"
            server_proc = subprocess.Popen(
                cmd_with_coverage(
                    [
                        "viztracer",
                        "--report_server",
                        endpoint,
                        "-o",
                        f"{tmpdir}/result.json",
                    ]
                ),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            server_proc.stdout.readline()  # Read the starting line
            # The server should ignore stdin at EOF and keep collecting
            server_proc.stdin.close()

            subprocess.run(
                cmd_with_coverage(
                    ["viztracer", "--report_endpoint", endpoint, "-c", "pass"]
                ),
                capture_output=True,
                timeout=60,
            )
            server_proc.wait(timeout=60)
            server_proc.stdout.close()

            self.assertEqual(server_proc.returncode, 0)
            self.assertFileExists(f"{tmpdir}/result.json")

    def test_invalid_report_server_argument(self):
        for arg in ["invalid_endpoint", "|invalid_config", "127.0.0.1"]:
            cmd = cmd_with_coverage(
                [
                    "viztracer",
                    "--report_server",
                    arg,
                    "-o",
                    "result.json",
                ]
            )
            p = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )

            p.communicate("\n")
            self.assertNotEqual(0, p.returncode)
