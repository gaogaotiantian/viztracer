# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

import contextlib
import io
import itertools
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
        # Read until EOF and reply to sync(). Returns the (events, trailer) of
        # the chunks
        received = []
        while data := conn.recv(1 << 20):
            received.append(data.replace(b"\x01", b""))
            if count := data.count(b"\x01"):
                conn.sendall(b"\n" * count)
        parts = b"".join(received).split(b"\0")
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
        counts = [0] * 4
        stop = threading.Event()
        with self.tracer(log_sparse=True) as (tracer, server):

            def work(idx):
                while not stop.is_set():
                    for _ in range(200):
                        tracer.add_instant(f"{idx}-{counts[idx]}")
                        counts[idx] += 1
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
            # The first flush() can be slow, it allocates a buffer
            for _ in range(20):
                tracer.flush()
            stop.set()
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
        self.assertEqual(len(recorded), sum(counts))
        self.assertEqual(len(set(recorded)), len(recorded))
        thread_names = {
            event["args"]["name"]
            for events, _ in chunks
            for event in events
            if event["name"] == "thread_name"
        }
        self.assertLessEqual({f"worker {i}" for i in range(4)}, thread_names)
        if sys.platform != "win32":
            # The threads that exited are not in every later chunk. On Windows
            # the tracer doesn't know that they exited
            self.assertNotIn(
                "worker 0",
                [
                    e["args"]["name"]
                    for e in chunks[-1][0]
                    if e["name"] == "thread_name"
                ],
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
            # flush() does nothing
            self.assertEqual(len(errors), 1)
            tracer.stop()
            tracer.save()
            chunks = server.read_chunks(server.conn)
        self.assertEqual(
            [names(events) for events, _ in chunks], [["event"], ["viztracer flush"]]
        )

    def test_deferred_sigterm(self):
        # A SIGTERM in the code flush() runs is handled when flush() has the
        # events. test_sigterm_while_dumping sends a real one
        with self.tracer(log_sparse=True) as (tracer, server):
            taken = []

            class Name(str):
                def __del__(self):
                    tracer._sigterm_handler(signal.SIGTERM, None)
                    taken.append(len(tracer._taken))

            tracer.add_instant(Name("event"))
            with (
                unittest.mock.patch.object(
                    tracer, "exit_routine", lambda: taken.append(len(tracer._taken))
                ),
                unittest.mock.patch("viztracer.viztracer.signal.signal"),
                unittest.mock.patch("viztracer.viztracer.os.kill") as kill,
            ):
                tracer.flush()
            kill.assert_called_once_with(os.getpid(), signal.SIGTERM)
            self.assertEqual(taken, [0, 1])
            tracer.stop()
            tracer.save()
            chunks = server.read_chunks(server.conn)
        self.assertEqual(names(chunks[0][0]), ["event"])

    @contextlib.contextmanager
    def interrupt(self, where, handler):
        # Run handler like a signal handler that interrupts flush(), once.
        # Handlers run after calls, so patch what flush() calls
        module = "viztracer.viztracer"
        handlers = [handler]

        def run_handler():
            if handlers:
                handlers.pop()()

        def fake_map(func, *args):
            if getattr(func, "__name__", "") == where:
                run_handler()
            return map(func, *args)

        dump_metadata = VizTracer._dump_metadata

        def fake_dump_metadata(tracer):
            if where == "make_chunk":
                run_handler()
            return dump_metadata(tracer)

        with (
            unittest.mock.patch(f"{module}.map", fake_map, create=True),
            unittest.mock.patch.object(VizTracer, "_dump_metadata", fake_dump_metadata),
        ):
            yield
        self.assertEqual(handlers, [])

    def test_interrupted_flush(self):
        def interrupt():
            raise KeyboardInterrupt

        # The large event takes several send()
        for where, size, action in itertools.product(
            ("acquire", "_dump_and_swap", "make_chunk", "send"),
            (1, 3 << 20),
            ("raise", "flush", "save"),
        ):
            with (
                self.subTest(where=where, size=size, action=action),
                self.tracer(log_sparse=True) as (tracer, server),
            ):
                chunks = []
                reader = threading.Thread(
                    target=lambda: chunks.extend(server.read_chunks(server.conn))
                )
                reader.start()

                def flush():
                    tracer.add_instant("in handler")
                    tracer.flush()
                    tracer.add_instant("after handler")

                def save():
                    # Like at exit, it doesn't start the tracer again
                    tracer.stop()
                    tracer.save()

                tracer.add_instant("event", "x" * size)
                expected = ["event"]
                if action == "raise":
                    with self.interrupt(where, interrupt):
                        with self.assertRaises(KeyboardInterrupt):
                            tracer.flush()
                elif action == "flush":
                    expected += ["in handler", "after handler"]
                    with self.interrupt(where, flush):
                        tracer.flush()
                else:
                    with self.interrupt(where, save):
                        tracer.flush()
                self.assertFalse(tracer._flush_lock._is_owned())
                if action != "save":
                    self.assertTrue(tracer._started)
                    tracer.stop()
                    tracer.save()
                reader.join()
                recorded = [n for events, _ in chunks for n in names(events)]
                self.assertEqual(
                    sorted(n for n in recorded if n != "viztracer flush"),
                    sorted(expected),
                )

    def test_restart_in_interrupted_flush(self):
        # The handler saves and starts again with a new connection
        for where in ("_dump_and_swap", "make_chunk", "send"):
            with (
                self.subTest(where=where),
                self.tracer(log_sparse=True) as (tracer, server),
            ):
                first = server.conn

                def restart():
                    tracer.stop()
                    tracer.save()
                    thread = threading.Thread(target=server.accept)
                    thread.start()
                    tracer.start()
                    thread.join()
                    tracer.add_instant("second")

                tracer.add_instant("first")
                with self.interrupt(where, restart):
                    tracer.flush()
                self.assertTrue(tracer._started)
                tracer.stop()
                tracer.save()
                for conn, name in ((first, "first"), (server.conn, "second")):
                    chunks = server.read_chunks(conn)
                    recorded = [n for events, _ in chunks for n in names(events)]
                    self.assertEqual(
                        [n for n in recorded if n != "viztracer flush"], [name]
                    )
                first.close()

    def test_sync(self):
        with self.tracer(log_sparse=True) as (tracer, server):
            tracer.add_instant("large", "x" * (3 << 20))
            received = []

            def read():
                # Reply when everything has arrived
                while not received or not received[-1].endswith(b"\x01"):
                    received.append(server.conn.recv(1 << 20))
                received.append(b"replied")
                server.conn.sendall(b"\n")

            reader = threading.Thread(target=read)
            reader.start()
            tracer.flush()
            self.assertTrue(tracer.sync())
            self.assertEqual(received.pop(), b"replied")
            reader.join()
            data = b"".join(received)
            self.assertTrue(data.endswith(b"\0\x01"))
            self.assertEqual(data.count(b"\0"), 2)

            # It doesn't send the new events
            tracer.stop()
            tracer.save()
            self.assertFalse(tracer.sync())
            chunks = server.read_chunks(server.conn)
        self.assertEqual([names(e) for e, _ in chunks], [["viztracer flush"]])

    def test_sync_errors(self):
        tracer = VizTracer(verbose=0)
        with self.assertRaises(RuntimeError):
            tracer.sync()
        with self.tracer(log_sparse=True) as (tracer, server):
            for timeout in (-1, float("nan")):
                with self.assertRaises(ValueError):
                    tracer.sync(timeout)
            # Another thread uses the connection
            locked = threading.Event()
            done = threading.Event()

            def hold_lock():
                with tracer._flush_lock:
                    locked.set()
                    done.wait(30)

            thread = threading.Thread(target=hold_lock)
            thread.start()
            self.assertTrue(locked.wait(30))
            self.assertFalse(tracer.sync(0.01))
            done.set()
            thread.join()
            self.assertFalse(tracer.sync(0.01))
            self.assertTrue(tracer._started)
            # The server dies
            server.conn.recv(100)
            server.conn.close()
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                self.assertFalse(tracer.sync())
            self.assertIn("Running without tracing", stderr.getvalue())
            self.assertFalse(tracer._started)

    def test_sync_timeout(self):
        with self.tracer(log_sparse=True) as (tracer, server):
            tracer.add_instant("first")
            tracer.flush()
            self.assertFalse(tracer.sync(0))
            self.assertFalse(tracer.sync(0.1))
            self.assertTrue(tracer._started)
            # The late replies are not the one for this sync()
            data = b""
            while data.count(b"\x01") < 2:
                data += server.conn.recv(1 << 20)
            server.conn.sendall(b"\n\n")
            self.assertFalse(tracer.sync(1))
            self.assertEqual(len(tracer._sync_replies), 2)
            tracer.stop()
            # save() waits for the reply, closing the connection without reading
            # it can lose data
            chunks = []
            reader = threading.Thread(
                target=lambda: chunks.extend(server.read_chunks(server.conn))
            )
            reader.start()
            replies = tracer._sync_replies
            tracer.save()
            reader.join()
            self.assertEqual(len(replies), 3)
        self.assertEqual(names(chunks[-1][0]), ["viztracer flush"])

    def test_sync_leftover(self):
        # sync() sends what an interrupted flush() left, until its timeout
        def interrupt():
            raise KeyboardInterrupt

        with self.tracer(log_sparse=True) as (tracer, server):
            tracer.add_instant("large", "x" * (30 << 20))
            with self.interrupt("send", interrupt):
                with self.assertRaises(KeyboardInterrupt):
                    tracer.flush()
            self.assertFalse(tracer.sync(0))

            # The server is slow, but never so slow that one send() times out
            stop = threading.Event()
            received = []

            def read_slowly():
                while not stop.wait(0.05):
                    received.append(server.conn.recv(1 << 16))

            reader = threading.Thread(target=read_slowly)
            reader.start()
            start = time.monotonic()
            self.assertFalse(tracer.sync(0.5))
            self.assertLess(time.monotonic() - start, 5)
            self.assertTrue(tracer._started)
            stop.set()
            reader.join()

            def read():
                while not received[-1].endswith(b"\x01"):
                    received.append(server.conn.recv(1 << 20))
                server.conn.sendall(b"\n")

            reader = threading.Thread(target=read)
            reader.start()
            self.assertTrue(tracer.sync(float("inf")))
            reader.join()
        events, _, end = b"".join(received).split(b"\0")
        self.assertEqual(end, b"\x01")
        self.assertEqual(names(json.loads(b"[" + events + b"]")), ["large"])

    def test_interrupted_sync(self):
        for where, action in itertools.product(
            ("acquire", "send", "recv"), ("raise", "flush", "sync", "save", "restart")
        ):
            with (
                self.subTest(where=where, action=action),
                self.tracer(log_sparse=True) as (tracer, server),
            ):
                chunks = []
                readers = []

                def read():
                    conn = server.conn
                    reader = threading.Thread(
                        target=lambda: chunks.extend(server.read_chunks(conn))
                    )
                    reader.start()
                    readers.append(reader)

                def handler():
                    if action == "raise":
                        raise KeyboardInterrupt
                    elif action == "flush":
                        tracer.add_instant("in handler")
                        tracer.flush()
                    elif action == "sync":
                        self.assertTrue(tracer.sync())
                    else:
                        tracer.stop()
                        tracer.save()
                        if action == "restart":
                            thread = threading.Thread(target=server.accept)
                            thread.start()
                            tracer.start()
                            thread.join()
                            read()

                read()
                first = server.conn
                tracer.add_instant("event")
                tracer.flush()
                start = time.monotonic()
                with self.interrupt(where, handler):
                    if action == "raise":
                        with self.assertRaises(KeyboardInterrupt):
                            tracer.sync()
                    else:
                        synced = tracer.sync()
                        if action in ("flush", "sync"):
                            self.assertTrue(synced)
                        elif action == "save":
                            self.assertFalse(synced)
                self.assertLess(time.monotonic() - start, 10)
                self.assertFalse(tracer._flush_lock._is_owned())
                self.assertFalse(tracer._flushing)
                if action != "save":
                    self.assertTrue(tracer._started)
                    self.assertTrue(tracer.sync())
                    tracer.stop()
                    tracer.save()
                for reader in readers:
                    reader.join()
                first.close()
                recorded = [n for events, _ in chunks for n in names(events)]
                expected = ["event"] + ["in handler"] * (action == "flush")
                self.assertEqual(
                    [n for n in recorded if n != "viztracer flush"], expected
                )

    def test_start_after_lost_stream(self):
        with (
            self.tracer(log_sparse=True) as (tracer, server),
            unittest.mock.patch("viztracer.viztracer.FLUSH_TIMEOUT", 0.2),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            tracer.add_instant("x" * (30 << 20))
            tracer.flush()
            tracer.save()
            server.conn.close()
            thread = threading.Thread(target=server.accept)
            thread.start()
            tracer.start()
            thread.join()
            tracer.add_instant("event")
            tracer.flush()
            tracer.stop()
            tracer.save()
            chunks = server.read_chunks(server.conn)
        self.assertEqual(names(chunks[0][0]), ["event"])

    def test_save_while_flushing(self):
        # save() in another thread waits for the chunk
        with self.tracer(log_sparse=True) as (tracer, server):
            tracer.add_instant("large", "x" * (30 << 20))
            flush = threading.Thread(target=tracer.flush)
            flush.start()
            while not tracer._flushing:
                time.sleep(0.01)

            def save():
                tracer.stop()
                tracer.save()

            thread = threading.Thread(target=save)
            thread.start()
            chunks = server.read_chunks(server.conn)
            flush.join()
            thread.join()
        self.assertEqual(names(chunks[0][0]), ["large"])
        self.assertIn("pid", chunks[0][1])
        self.assertNotIn("pid", chunks[-1][1])

    def test_small_buffer(self):
        # The buffer wraps while threads fill nodes of it
        def func(a, b):
            return a

        with self.tracer(tracer_entries=50, log_func_args=True) as (tracer, server):
            chunks = []
            reader = threading.Thread(
                target=lambda: chunks.extend(server.read_chunks(server.conn))
            )
            reader.start()

            stop = threading.Event()

            def work():
                while not stop.is_set():
                    for i in range(100):
                        func(i, i)
                        tracer.add_instant("event", {"i": i})

            def start_threads():
                while not stop.is_set():
                    thread = threading.Thread(target=func, args=(1, 2))
                    thread.start()
                    thread.join()

            threads = [
                threading.Thread(target=target)
                for target in (work, work, work, work, start_threads)
            ]
            for thread in threads:
                thread.start()
            try:
                end = time.monotonic() + 2
                while time.monotonic() < end:
                    tracer.flush()
                    time.sleep(0.001)
            finally:
                stop.set()
                for thread in threads:
                    thread.join()
            tracer.stop()
            tracer.save()
            reader.join()
        self.assertGreater(len(chunks), 1)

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

    def test_fork_while_flushing(self):
        # Another thread is in flush() when the main thread forks
        script = """
            import os, threading
            from viztracer import get_tracer
            tracer = get_tracer()
            stop = False

            def flush():
                while not stop:
                    tracer.add_instant("parent", "x" * 20000)
                    tracer.flush()

            thread = threading.Thread(target=flush)
            thread.start()
            for _ in range(20):
                pid = os.fork()
                if pid == 0:
                    tracer.add_instant("child")
                    tracer.flush()
                    os._exit(0)
                assert os.waitpid(pid, 0)[1] == 0
            stop = True
            thread.join()
        """

        def check(data):
            children = [e["pid"] for e in data["traceEvents"] if e["name"] == "child"]
            self.assertEqual(len(children), 20)
            self.assertEqual(len(set(children)), 20)

        self.template(
            ["viztracer", "--log_sparse", "--stream_interval", "60", "cmdline_test.py"],
            script=script,
            check_func=check,
        )

    def test_fork_without_hooks(self):
        # The child doesn't send to the connection of its parent, and doesn't
        # wait for a lock that another thread of the parent held
        with FakeServer() as server:
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-W",
                    "ignore",
                    "-c",
                    textwrap.dedent("""
                        import os, sys, threading, time
                        from viztracer import VizTracer
                        tracer = VizTracer(
                            report_endpoint=sys.argv[1], stream_interval=60,
                            log_sparse=True, verbose=0
                        )
                        tracer.start()
                        tracer.add_instant("large", "x" * (30 << 20))
                        thread = threading.Thread(target=tracer.flush)
                        thread.start()
                        time.sleep(0.5)
                        pid = os.fork()
                        if pid == 0:
                            tracer.add_instant("child")
                            tracer.flush()
                            os._exit(0)
                        os.waitpid(pid, 0)
                        print("child exited", flush=True)
                        thread.join()
                        tracer.stop()
                        tracer.save()
                    """),
                    server.endpoint,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            server.accept()
            start = time.monotonic()
            self.assertEqual(proc.stdout.readline(), "child exited\n")
            self.assertLess(time.monotonic() - start, 20)
            chunks, _, err = self.finish(proc, server)
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(
            [names(events) for events, _ in chunks], [["large"], ["viztracer flush"]]
        )

    def test_main_process_sigterm_while_dumping(self):
        # The main process raises SystemExit out of flush()
        script = """
            import os, signal
            from viztracer import get_tracer

            class Name(str):
                def __del__(self):
                    os.kill(os.getpid(), signal.SIGTERM)

            tracer = get_tracer()
            tracer.add_instant("before")
            tracer.add_instant(Name("event"))
            try:
                tracer.flush()
            finally:
                tracer.add_instant("cleanup")
            tracer.add_instant("not reached")
        """

        def check(data):
            self.assertEqual(
                [e["name"] for e in data["traceEvents"] if e["ph"] == "i"],
                ["before", "event", "cleanup"],
            )
            self.assertNotIn("viztracer_truncated_pids", data["metadata"])

        result = self.template(
            ["viztracer", "--log_sparse", "--stream_interval", "60", "cmdline_test.py"],
            script=script,
            success=False,
            check_func=check,
        )
        self.assertEqual(result.returncode, -signal.SIGTERM)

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
                # Windows drops what the server has not read when we die
                assert get_tracer().sync()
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
