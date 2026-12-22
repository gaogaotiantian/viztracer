# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt


import json
import os
import select
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import textwrap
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

    def test_streamed_fragments_and_incomplete_connections(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            default = os.path.join(tmpdir, "default.json")
            output = os.path.join(tmpdir, "other", "override.json")
            server, endpoint = ReportServer.start_process(default, verbose=1)
            host, port = endpoint.split(":")
            connections = []
            try:
                for _ in range(5):
                    conn = socket.create_connection((host, int(port)))
                    self.assertEqual(conn.recv(1), b"\n")
                    connections.append(conn)
                main, child, partial, invalid, empty = connections
                if sys.platform != "win32":
                    reset = socket.create_connection((host, int(port)))
                    self.assertEqual(reset.recv(1), b"\n")
                    reset.setsockopt(
                        socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
                    )
                    reset.close()
                name1 = f"child ({__file__}:1)"
                name2 = f"main ({__file__}:2)"

                def send(conn, name, metadata):
                    event = {"ph": "X", "name": name, "ts": 1, "dur": 1}
                    conn.sendall(
                        json.dumps(event).encode()
                        + b"\0"
                        + json.dumps(metadata).encode()
                    )
                    conn.close()

                send(
                    child,
                    name1,
                    {
                        "metadata": {
                            "viztracer_overflow": False,
                            "viztracer_base_time_ns": 11,
                        },
                        "plugin_metadata": {"child": "child", "shared": "first"},
                        "functions": {name1: [__file__, 1]},
                        "total_events": 1,
                        "extra": {"trace_id": "sample", "torch_extra": "kept"},
                    },
                )
                partial.settimeout(15)
                partial.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
                partial.sendall(b'{"ph":"X"' + b" " * (1 << 20))
                partial.close()
                invalid.sendall(b"{}\0not json")
                invalid.close()
                empty.sendall(b"\0{}")
                empty.close()
                send(
                    main,
                    name2,
                    {
                        "metadata": {
                            "viztracer_overflow": True,
                            "viztracer_sync_marker": 99,
                            "viztracer_base_time_ns": 22,
                        },
                        "plugin_metadata": {
                            "parent": "parent",
                            "shared": "last",
                            "functions": "plugin-value",
                            "output_file": "metadata-only",
                        },
                        "functions": {name2: [__file__, 2]},
                        "total_events": 1,
                        "output_file": output,
                    },
                )
                self.assertEqual(server.wait(timeout=15), 0)
                server_output = server.stdout.read()
                self.assertIn(b"Total Entries: 2", server_output)
                with open(output, encoding="utf-8") as f:
                    report = json.load(f)
                self.assertEqual(
                    set(report), {"trace_id", "traceEvents", "torch_extra", "metadata"}
                )
                self.assertEqual(report["trace_id"], "sample")
                self.assertEqual(report["torch_extra"], "kept")
                self.assertEqual(
                    [event["name"] for event in report["traceEvents"]], [name1, name2]
                )
                metadata = report["metadata"]
                self.assertTrue(metadata["viztracer_overflow"])
                self.assertEqual(metadata["viztracer_base_time_ns"], 22)
                self.assertEqual(metadata["child"], "child")
                self.assertEqual(metadata["parent"], "parent")
                self.assertEqual(metadata["shared"], "last")
                self.assertEqual(metadata["functions"], "plugin-value")
                self.assertEqual(metadata["output_file"], "metadata-only")
                # ReportBuilder keeps only the first fragment's sync marker.
                self.assertNotIn("viztracer_sync_marker", metadata)
                self.assertEqual(
                    metadata["viztracer_file_info"]["functions"],
                    {name1: [__file__, 1], name2: [__file__, 2]},
                )
                self.assertIn(__file__, metadata["viztracer_file_info"]["files"])
                self.assertFalse(os.path.exists(default))
            finally:
                for conn in connections:
                    conn.close()
                if server.poll() is None:
                    server.kill()
                    server.wait()
                server.stdout.close()

            blocked = os.path.join(tmpdir, "not-a-directory")
            with open(blocked, "w", encoding="utf-8"):
                pass
            failed, endpoint = ReportServer.start_process(
                os.path.join(blocked, "result.json"), verbose=0
            )
            try:
                host, port = endpoint.split(":")
                with socket.create_connection((host, int(port)), timeout=15) as conn:
                    self.assertEqual(conn.recv(1), b"\n")
                    conn.sendall(b"{")
                    self.assertNotEqual(failed.wait(timeout=15), 0)
            finally:
                if failed.poll() is None:
                    failed.kill()
                    failed.wait()
                failed.stdout.close()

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
            for _ in range(40000):
                tracer.add_instant("event")
            tracer.report_server_process.kill()
            tracer.report_server_process.wait()
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                with self.assertRaises(RuntimeError):
                    tracer.exit_routine()
            self.assertTrue(
                any("Failed to send report" in str(w.message) for w in caught)
            )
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

            line = report_server_proc.stdout.readline()
            host, port = line.strip().split()[-1].split(":")
            with socket.create_connection((host, int(port)), timeout=15) as conn:
                self.assertEqual(conn.recv(1), b"\n")
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
                conn.sendall(b"x" * (1 << 20))
                report_server_proc.send_signal(signal.SIGINT)
                report_server_proc.wait(timeout=15)
            report_server_proc.stdout.close()

            self.assertEqual(0, report_server_proc.returncode)
            self.assertFalse(os.path.exists(f"{tmpdir}/result.json"))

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
