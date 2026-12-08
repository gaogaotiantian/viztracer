# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt


import io
import json
import os
import select
import signal
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import warnings
import zlib

from viztracer import VizTracer
from viztracer.report_server import ReportServer
from viztracer.vizplugin import VizPluginBase

from .cmdline_tmpl import CmdlineTmpl
from .util import cmd_with_coverage, get_free_port


class _TerminateProbePlugin(VizPluginBase):
    def __init__(self):
        self.terminated = False

    def support_version(self):
        return "0.10.5"

    def message(self, m_type, payload):
        if m_type == "command" and payload["cmd_type"] == "terminate":
            self.terminated = True
            return {"success": True}
        return {}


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

        out, _ = p.communicate("\n")
        self.assertIn("No reports collected, nothing to save.", out)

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

        script = """
import time

def work():
    print('ready', flush=True)
    time.sleep(60)

work()
"""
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

    @unittest.skipIf(sys.platform == "win32", "Requires POSIX signal handling")
    def test_sigint_keeps_arriving_report(self):
        # On Ctrl+C, save() forwards SIGINT to the server. A report that is
        # already arriving must still be saved.
        tracer = VizTracer(verbose=0)
        tracer.start()
        tracer.stop()
        payload = io.StringIO()
        tracer.save_report(output_file=payload)
        data = zlib.compress(json.dumps({"payload": payload.getvalue()}).encode())

        with tempfile.TemporaryDirectory() as tmpdir:
            output_file = os.path.join(tmpdir, "result.json")
            server_proc, endpoint = ReportServer.start_process(
                output_file,
                verbose=0,
                report_endpoint=f"127.0.0.1:{get_free_port()}|parent_pid={os.getpid()}",
            )
            try:
                host, port = endpoint.split(":")
                with socket.create_connection((host, int(port)), timeout=10) as sock:
                    sock.recv(1024)
                    sock.sendall(data[: len(data) // 2])
                    server_proc.send_signal(signal.SIGINT)
                    sock.sendall(data[len(data) // 2 :])
                server_proc.wait(timeout=30)
            finally:
                if server_proc.poll() is None:
                    server_proc.kill()
                    server_proc.wait()
                server_proc.stdout.close()
            self.assertTrue(os.path.isfile(output_file))

    def test_exit_routine_terminates_on_save_error(self):
        # terminate() must run even when save() raises at exit, so that plugins
        # get their terminate event.
        pl = _TerminateProbePlugin()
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
            with self.assertRaises(RuntimeError):
                tracer.exit_routine()
            self.assertTrue(pl.terminated)

    def test_report_server_down(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with self.assertRaises(RuntimeError):
                with VizTracer(ignore_multiprocess=False) as tracer:
                    tracer.report_server_process.terminate()

    def test_exit_while_connecting(self):
        # SIGTERM's SystemExit can interrupt connect_report_server(). The tracer
        # is then not connected and nothing was traced, so exiting must not try
        # to save and warn. A refused connection interrupts it the same way.
        tracer = VizTracer(report_endpoint=f"127.0.0.1:{get_free_port()}", verbose=0)
        with self.assertRaises(ConnectionRefusedError):
            tracer.start()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            tracer.exit_routine()
        self.assertEqual(
            [], [w for w in caught if issubclass(w.category, RuntimeWarning)]
        )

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
