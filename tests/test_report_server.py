# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt


import json
import os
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

    @unittest.skipIf(
        sys.platform == "win32",
        "Windows terminate will kill the process without cleanup",
    )
    def test_server_shutdown_before_save(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            server_proc, endpoint = ReportServer.start_process(
                output_file=f"{tmpdir}/result.json",
            )

            tracer = VizTracer(report_endpoint=endpoint, verbose=0)
            tracer.start()
            server_proc.send_signal(signal.SIGINT)
            server_proc.__exit__(None, None, None)
            with self.assertWarns(RuntimeWarning):
                tracer.save()

    def test_report_server_down(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with self.assertRaises(RuntimeError):
                with VizTracer(ignore_multiprocess=False) as tracer:
                    tracer.report_server_process.terminate()

    def test_unreachable_report_server(self):
        # If the report server is unreachable, the program should run untraced
        # instead of raising, and stop()/save() should not warn or crash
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
                        tracer.stop()
                        tracer.save()
                    self.assertFalse(tracer.enable)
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
