# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

import contextlib
import io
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
import unittest.mock

from viztracer import VizTracer
from viztracer.viztracer import FLUSH_TIMEOUT

from .cmdline_tmpl import CmdlineTmpl
from .util import cmd_with_coverage


class FakeServer:
    """A report server that only reads what the tracer sends when it's told to"""

    def __init__(self):
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.listener.settimeout(30)
        self.endpoint = "127.0.0.1:%d" % self.listener.getsockname()[1]
        self.conn = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.listener.close()
        if self.conn is not None:
            self.conn.close()

    def accept(self):
        self.conn, _ = self.listener.accept()
        self.conn.settimeout(30)
        self.conn.sendall(b"\n")
        return self.conn

    @staticmethod
    def read_chunks(conn):
        # Read until EOF. Returns the (events, trailer) of the chunks
        with conn.makefile("rb") as f:
            parts = f.read().split(b"\0")
        if parts[-1] == b"":
            parts.pop()
        assert len(parts) % 2 == 0, "incomplete chunk"
        return [
            (json.loads(b"[" + events + b"]"), json.loads(trailer))
            for events, trailer in zip(parts[::2], parts[1::2])
        ]


def names(events):
    return [event["name"].split(" (")[0] for event in events if event["ph"] != "M"]


class TestFlush(CmdlineTmpl):
    @contextlib.contextmanager
    def tracer(self, **kwargs):
        # A tracer that is started and connected to a FakeServer
        with FakeServer() as server:
            kwargs = {"stream_interval": 60, "verbose": 0, **kwargs}
            tracer = VizTracer(report_endpoint=server.endpoint, **kwargs)
            thread = threading.Thread(target=server.accept)
            thread.start()
            tracer.start()
            thread.join()
            try:
                yield tracer, server
            finally:
                tracer.stop()
                tracer.terminate()

    def test_chunks(self):
        def first():
            pass

        def second():
            pass

        with self.tracer(ignore_c_function=True) as (tracer, server):
            first()
            tracer.flush()
            first()
            second()
            tracer.flush()
            tracer.stop()
            # Nothing is sent after it stopped, save() sends the rest
            tracer.flush()
            tracer.save()
            chunks = server.read_chunks(server.conn)

        def user_events(events):
            return [
                name.rpartition(".")[2]
                for name in names(events)
                if name.endswith(("first", "second", "flush"))
            ]

        self.assertEqual(
            [user_events(events) for events, _ in chunks],
            [
                ["first"],
                ["viztracer flush", "first", "second"],
                ["viztracer flush"],
            ],
        )
        trailers = [trailer for _, trailer in chunks]
        for (events, _), trailer in zip(chunks, trailers):
            self.assertEqual(trailer["total_events"], len(events))
            self.assertFalse(trailer["metadata"]["viztracer_overflow"])
            self.assertIn("viztracer_base_time_ns", trailer["metadata"])
        # Only the last chunk has no pid
        self.assertEqual(
            [trailer.get("pid") for trailer in trailers], [os.getpid()] * 2 + [None]
        )
        # A function is only sent in the first chunk that has it
        self.assertTrue(any("first" in name for name in trailers[0]["functions"]))
        self.assertFalse(any("first" in name for name in trailers[1]["functions"]))
        self.assertTrue(any("second" in name for name in trailers[1]["functions"]))
        flush = next(e for e in chunks[1][0] if e["name"] == "viztracer flush")
        self.assertGreater(flush["args"]["events"], 0)
        self.assertGreaterEqual(
            flush["dur"], flush["args"]["dump_us"] + flush["args"]["send_us"] - 0.1
        )

    def test_open_calls(self):
        # The calls that are open during a flush() are recorded when they return
        def inner(tracer):
            tracer.flush()

        def outer(tracer):
            inner(tracer)

        with self.tracer() as (tracer, server):
            outer(tracer)
            tracer.stop()
            tracer.save()
            chunks = server.read_chunks(server.conn)
        recorded = [name.rpartition(".")[2] for name in names(chunks[-1][0])]
        self.assertEqual(
            [name for name in recorded if name in ("inner", "outer")],
            ["inner", "outer"],
        )

    def test_nothing_to_flush(self):
        with self.tracer(log_sparse=True) as (tracer, server):
            tracer.flush()
            tracer.add_instant("event")
            tracer.flush()
            tracer.stop()
            tracer.save()
            tracer.flush()  # Not connected anymore
            chunks = server.read_chunks(server.conn)
        self.assertEqual(
            [names(events) for events, _ in chunks], [["event"], ["viztracer flush"]]
        )

    def test_threads(self):
        # No event is lost or sent twice while other threads record
        loops, count = 40, 200
        with self.tracer(log_sparse=True) as (tracer, server):

            def work(idx):
                for i in range(loops):
                    for j in range(count):
                        tracer.add_instant(f"{idx}-{i}-{j}")
                    time.sleep(0.001)

            chunks = []
            reader = threading.Thread(
                target=lambda: chunks.extend(server.read_chunks(server.conn))
            )
            reader.start()
            threads = [
                threading.Thread(target=work, args=(i,), name=f"worker {i}")
                for i in range(4)
            ]
            for thread in threads:
                thread.start()
            while any(thread.is_alive() for thread in threads):
                tracer.flush()
            for thread in threads:
                thread.join()
            time.sleep(0.1)  # Before 3.13, join() returns before the thread exits
            tracer.flush()
            tracer.stop()
            tracer.save()
            reader.join()
        self.assertGreater(len(chunks), 5)
        recorded = [
            name
            for events, _ in chunks
            for name in names(events)
            if name != "viztracer flush"
        ]
        self.assertEqual(len(recorded), 4 * loops * count)
        self.assertEqual(len(set(recorded)), len(recorded))
        thread_names = {
            event["args"]["name"]
            for events, _ in chunks
            for event in events
            if event["name"] == "thread_name"
        }
        self.assertLessEqual({f"worker {i}" for i in range(4)}, thread_names)
        # The threads that exited are not in every later chunk
        self.assertNotIn(
            "worker 0",
            [e["args"]["name"] for e in chunks[-1][0] if e["name"] == "thread_name"],
        )

    def test_concurrent_flush(self):
        with self.tracer(log_sparse=True) as (tracer, server):

            def work(idx):
                for i in range(50):
                    tracer.add_instant(f"{idx}-{i}")
                    tracer.flush()

            chunks = []
            reader = threading.Thread(
                target=lambda: chunks.extend(server.read_chunks(server.conn))
            )
            reader.start()
            threads = [threading.Thread(target=work, args=(i,)) for i in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            tracer.stop()
            tracer.save()
            reader.join()
        recorded = [n for events, _ in chunks for n in names(events) if "-" in n]
        self.assertEqual(
            sorted(recorded), sorted(f"{i}-{j}" for i in range(4) for j in range(50))
        )

    def test_overflow(self):
        with self.tracer(log_sparse=True, tracer_entries=10) as (tracer, server):
            for i in range(25):
                tracer.add_instant(str(i))
            tracer.flush()
            tracer.flush()
            tracer.stop()
            tracer.save()
            chunks = server.read_chunks(server.conn)
        self.assertEqual(names(chunks[0][0]), [str(i) for i in range(15, 25)])
        self.assertEqual(
            [trailer["metadata"]["viztracer_overflow"] for _, trailer in chunks],
            [True, False, False],
        )

    def test_unserializable_event(self):
        with self.tracer(log_sparse=True) as (tracer, server):
            tracer.add_instant("bad", object())
            with self.assertRaises(TypeError):
                tracer.flush()
            tracer.add_instant("good")
            tracer.flush()
            tracer.stop()
            tracer.save()
            chunks = server.read_chunks(server.conn)
        self.assertEqual(names(chunks[0][0]), ["good"])

    def test_control_from_event(self):
        # The code flush() runs can't flush or stop the tracer
        errors = []

        with self.tracer(log_sparse=True) as (tracer, server):

            class Name(str):
                def __del__(self):
                    for method in (tracer.flush, tracer.stop):
                        try:
                            method()
                        except RuntimeError as exc:
                            errors.append(str(exc))
                    tracer.add_instant("ignored")

            tracer.add_instant(Name("event"))
            tracer.flush()
            self.assertEqual(len(errors), 2)
            tracer.stop()
            tracer.save()
            chunks = server.read_chunks(server.conn)
        self.assertEqual(
            [names(events) for events, _ in chunks], [["event"], ["viztracer flush"]]
        )

    def test_interrupted_flush(self):
        # A signal handler can raise, flush or save before the events that
        # flush() took are in a chunk
        dump_metadata = VizTracer._dump_metadata

        def flush_with_handler(tracer, handler):
            handlers = [handler]

            def interrupted(self):
                if handlers:
                    handlers.pop()()
                return dump_metadata(self)

            with unittest.mock.patch.object(VizTracer, "_dump_metadata", interrupted):
                tracer.flush()

        def interrupt():
            raise KeyboardInterrupt

        for name in ("raise", "flush", "save"):
            with (
                self.subTest(handler=name),
                self.tracer(log_sparse=True) as (tracer, server),
            ):
                tracer.add_instant("event")
                if name == "raise":
                    with self.assertRaises(KeyboardInterrupt):
                        flush_with_handler(tracer, interrupt)
                elif name == "flush":
                    flush_with_handler(tracer, tracer.flush)
                else:
                    # Like at exit, it doesn't start the tracer again
                    def save():
                        tracer.stop()
                        tracer.save()

                    flush_with_handler(tracer, save)
                if name != "save":
                    tracer.stop()
                    tracer.save()
                chunks = server.read_chunks(server.conn)
                recorded = [n for events, _ in chunks for n in names(events)]
                self.assertEqual(recorded.count("event"), 1)

    def test_stalled_server(self):
        self.assertGreater(FLUSH_TIMEOUT, 5)
        stderr = io.StringIO()
        with (
            self.tracer(log_sparse=True) as (tracer, server),
            unittest.mock.patch("viztracer.viztracer.FLUSH_TIMEOUT", 0.2),
            contextlib.redirect_stderr(stderr),
        ):
            tracer.add_instant("first")
            tracer.flush()
            tracer.add_instant("x" * (30 << 20))
            tracer.flush()
            self.assertFalse(tracer.enable)
            tracer.flush()
            tracer.save()  # Nothing to save, and it doesn't warn again
            with server.conn.makefile("rb") as f:
                data = f.read()
            # The first chunk is complete
            self.assertEqual(data.count(b"\0"), 2)
        self.assertEqual(stderr.getvalue().count("Running without tracing"), 1)

    def test_stream_interval(self):
        tracer = VizTracer(verbose=0)
        self.assertEqual(tracer.stream_interval, 0)
        self.assertNotIn("--stream_interval", tracer.get_args())
        with self.assertRaisesRegex(RuntimeError, "stream_interval"):
            tracer.flush()
        for value in (-1, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                tracer.stream_interval = value
        with self.assertRaises(TypeError):
            tracer.stream_interval = "1"

        tracer.stream_interval = 0.25
        self.assertEqual(tracer.init_kwargs["stream_interval"], 0.25)
        args = tracer.get_args()
        self.assertEqual(args[args.index("--stream_interval") + 1], "0.25")
        with self.assertRaisesRegex(ValueError, "report server"):
            tracer.start()
        self.assertFalse(tracer.enable)

        with self.tracer() as (tracer, _):
            with self.assertRaises(RuntimeError):
                tracer.stream_interval = 0


@unittest.skipIf(sys.platform == "win32", "Needs POSIX signals and fork")
class TestFlushSignals(CmdlineTmpl):
    def run_script(self, server, script):
        # The script runs in a process that is traced like a child process
        return subprocess.Popen(
            [
                sys.executable,
                "-m",
                "viztracer",
                "--quiet",
                "--log_sparse",
                "--stream_interval",
                "60",
                "--report_endpoint",
                server.endpoint,
                "-c",
                textwrap.dedent(script),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def finish(self, proc, server):
        chunks = server.read_chunks(server.conn)
        out, err = proc.communicate(timeout=30)
        self.addCleanup(proc.kill)
        return chunks, out, err

    def test_sigterm_while_sending(self):
        with FakeServer() as server:
            proc = self.run_script(
                server,
                """
                from viztracer import get_tracer
                tracer = get_tracer()
                tracer.add_instant("large", "x" * (30 << 20))
                print("ready", flush=True)
                tracer.flush()
                print("not reached", flush=True)
                """,
            )
            server.accept()
            self.assertEqual(proc.stdout.readline(), "ready\n")
            time.sleep(0.5)  # It waits for us to read
            proc.send_signal(signal.SIGTERM)
            time.sleep(0.2)
            chunks, out, err = self.finish(proc, server)
        self.assertEqual(proc.returncode, -signal.SIGTERM, err)
        self.assertEqual(out, "")
        self.assertEqual(names(chunks[0][0]), ["large"])
        self.assertEqual(len(chunks), 2)
        self.assertNotIn("pid", chunks[1][1])

    def test_exception_while_sending(self):
        with FakeServer() as server:
            proc = self.run_script(
                server,
                """
                import signal
                from viztracer import get_tracer

                def handler(signum, frame):
                    raise KeyboardInterrupt

                signal.signal(signal.SIGALRM, handler)
                tracer = get_tracer()
                tracer.add_instant("large", "x" * (30 << 20))
                signal.setitimer(signal.ITIMER_REAL, 0.3)
                try:
                    tracer.flush()
                except KeyboardInterrupt:
                    print("interrupted", flush=True)
                tracer.add_instant("after")
                tracer.flush()
                """,
            )
            server.accept()
            self.assertEqual(proc.stdout.readline(), "interrupted\n")
            chunks, _, err = self.finish(proc, server)
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(
            [names(events) for events, _ in chunks],
            [["large"], ["after"], ["viztracer flush"]],
        )

    def test_sigterm_while_dumping(self):
        # The events are not in the buffer anymore and not sent yet
        with FakeServer() as server:
            proc = self.run_script(
                server,
                """
                import os, signal
                from viztracer import get_tracer

                class Name(str):
                    def __del__(self):
                        os.kill(os.getpid(), signal.SIGTERM)

                tracer = get_tracer()
                tracer.add_instant("before")
                tracer.add_instant(Name("event"))
                tracer.flush()
                print("not reached", flush=True)
                """,
            )
            server.accept()
            chunks, out, err = self.finish(proc, server)
        self.assertEqual(proc.returncode, -signal.SIGTERM, err)
        self.assertEqual(out, "")
        self.assertEqual(names(chunks[0][0]), ["before", "event"])
        self.assertEqual(len(chunks), 2)

    def test_fork_while_dumping(self):
        script = """
            import os
            from viztracer import get_tracer

            class Name(str):
                def __del__(self):
                    global pid
                    pid = os.fork()

            tracer = get_tracer()
            tracer.add_instant("parent")
            tracer.add_instant(Name("parent"))
            tracer.flush()
            tracer.add_instant("after")
            tracer.flush()
            if pid:
                os.waitpid(pid, 0)
        """

        def check(data):
            events = {}
            for event in data["traceEvents"]:
                if event["ph"] == "i":
                    events.setdefault(event["pid"], []).append(event["name"])
            self.assertEqual(
                sorted(events.values()), [["after"], ["parent", "parent", "after"]]
            )
            self.assertNotIn("viztracer_truncated_pids", data["metadata"])

        self.template(
            ["viztracer", "--log_sparse", "--stream_interval", "60", "cmdline_test.py"],
            script=script,
            check_func=check,
        )


class TestStreamingProcesses(CmdlineTmpl):
    script = """
        import multiprocessing
        import os
        import signal
        import sys
        from viztracer import get_tracer

        def before():
            pass

        def after():
            pass

        def work(how):
            assert get_tracer().stream_interval == 0.25
            before()
            get_tracer().flush()
            after()
            if how == "_exit":
                os._exit(0)
            elif how == "kill":
                os.kill(os.getpid(), signal.SIGKILL)

        if __name__ == "__main__":
            context = multiprocessing.get_context(sys.argv[1])
            processes = [
                context.Process(target=work, args=(how,)) for how in sys.argv[2:]
            ]
            for p in processes:
                p.start()
            for p in processes:
                p.join()
    """

    def check_killed(self, method, *hows):
        def check(data):
            counts = [
                sum(
                    event["name"].startswith(f"{name} (")
                    for event in data["traceEvents"]
                )
                for name in ("before", "after")
            ]
            # Only the last process exits normally
            self.assertEqual(counts, [len(hows), 1])
            self.assertEqual(
                len(data["metadata"]["viztracer_truncated_pids"]), len(hows) - 1
            )

        self.template(
            [
                "viztracer",
                "--stream_interval",
                "0.25",
                "cmdline_test.py",
                method,
                *hows,
            ],
            script=self.script,
            check_func=check,
            expected_stderr="Process ids",
        )

    def test_spawn(self):
        self.check_killed("spawn", "_exit", "return")

    @unittest.skipIf(sys.platform == "win32", "Does not support Windows")
    def test_killed(self):
        for method in ("fork", "spawn", "forkserver"):
            with self.subTest(method=method):
                self.check_killed(method, "_exit", "kill", "return")

    @unittest.skipIf(sys.platform == "win32", "Does not support Windows")
    def test_killed_main_process(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            output_file = os.path.join(tmpdir, "result.json")
            script = """
                import os
                from viztracer import get_tracer
                def before():
                    pass
                before()
                get_tracer().flush()
                os._exit(0)
            """
            subprocess.run(
                cmd_with_coverage(
                    [
                        "viztracer",
                        "--stream_interval",
                        "1",
                        "-o",
                        output_file,
                        "-c",
                        textwrap.dedent(script),
                    ]
                ),
                check=True,
                timeout=60,
            )
            # The report server saves it on its own
            deadline = time.monotonic() + 30
            data = None
            while data is None and time.monotonic() < deadline:
                time.sleep(0.05)
                with contextlib.suppress(OSError, ValueError):
                    with open(output_file) as f:
                        data = json.load(f)
            self.assertIsNotNone(data)
            self.assertFunctionInEvents(data, "before (")

    def test_arguments(self):
        for args in (
            ["--stream_interval", "-1"],
            ["--stream_interval", "nan"],
            ["--stream_interval", "inf"],
            ["--stream_interval", "1", "--ignore_multiprocess"],
        ):
            with self.subTest(args=args):
                self.template(
                    ["viztracer", *args, "cmdline_test.py"],
                    success=False,
                    expected_output_file=None,
                )
