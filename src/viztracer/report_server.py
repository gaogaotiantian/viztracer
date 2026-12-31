# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt


import contextlib
import json
import os
import selectors
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any, BinaryIO, NamedTuple, TextIO, cast

from .report_writer import ReportWriter, Trailer
from .util import print_report_messages, safe_print, same_line_print

REPORT_KEY_SIZE = 32

# The first byte of a report from a process that the startup hook traces. The
# hook can't know whether the process waits for the main process to exit, for
# example a resource tracker, so the main process must not wait for it forever.
STARTUP_HOOK_MARK = b"\x01"
# How long the main process waits if only such processes are left
DETACH_TIMEOUT = 5
# Tells the main process to stop waiting
DETACH_LINE = b"Report server detached"


class Chunk(NamedTuple):
    """A chunk in a spool, see ReportServer._read_chunks()"""

    # Of the events in the spool
    offset: int
    size: int
    trailer: Trailer


class ReportServer:
    def __init__(
        self,
        output_file: str,
        verbose: int = 1,
        endpoint: str | None = None,
    ) -> None:
        self._host = None
        self._port = None
        # Finished reports are (spool path, chunks). The spools live in
        # _spool_dir and are closed, so the server only holds file
        # descriptors for the processes that are still sending.
        self.reports: list[tuple[str, list[Chunk]]] = []
        self._spool_dir: str | None = None
        self.output_file = output_file
        self.verbose = verbose
        self._socket: socket.socket | None = socket.socket(
            socket.AF_INET, socket.SOCK_STREAM
        )
        self._finish = False
        self._parent_pid: int | None = None
        # The tracer that started us saves because its process exits
        self._parent_exiting = False
        # Only for the server of a tracer, see _create_key()
        self._key = b""
        self._key_file: str | None = None
        configs = []
        if endpoint is not None:
            if "|" in endpoint:
                endpoint, config_str = endpoint.split("|")
                if config_str:
                    configs = config_str.split(",")

        if endpoint or (
            (endpoint := os.getenv("VIZTRACER_REPORT_SERVER_ENDPOINT")) is not None
        ):
            self._host, port_str = endpoint.split(":")[:2]
            self._port = int(port_str)
        else:
            self._host, self._port = "127.0.0.1", 0

        for config in configs:
            if config == "append_newline":
                # If ReportServer is started in a subprocess, make sure the parent process
                # can read each same_line_print in real time.
                from .util import set_same_line_print_end

                set_same_line_print_end("\n")
            elif config.startswith("parent_pid="):
                # The pid of the tracer process that started this server, passed
                # by start_process callers so that collect() can detect that the
                # server was orphaned before the tracer connected.
                self._parent_pid = int(config.split("=", 1)[1])

    @classmethod
    def start_process(
        cls,
        output_file: str,
        verbose: int = 1,
        report_endpoint: str | None = None,
    ) -> tuple[subprocess.Popen[bytes], str]:
        # Returns the server process and its endpoint
        args = [sys.executable, "-u", "-m", "viztracer", "-o", output_file]

        if report_endpoint is not None:
            args.extend(["--report_server", report_endpoint])
        else:
            args.append("--report_server")

        if verbose == 0:
            args.append("--quiet")

        # Read after the server exits. Unlike a pipe, a file can't fill up and block it
        stderr = tempfile.TemporaryFile(buffering=0)
        proc = subprocess.Popen(
            args,
            bufsize=0,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=stderr,
            start_new_session=sys.platform != "win32",
        )
        proc.stderr = stderr
        assert proc.stdout is not None
        try:
            line = proc.stdout.readline().strip()
            # If the server failed, this is its error and connecting to it fails
            endpoint = line.decode().removeprefix("Report server started at ")
        except BaseException:  # pragma: no cover
            # A signal like SIGTERM can arrive while we wait for the endpoint.
            # Kill the server instead of leaving it orphaned.
            proc.kill()
            proc.wait()
            raise
        return proc, endpoint

    def __del__(self) -> None:
        self.clear()

    def run(self) -> None:
        if self._socket is None:
            raise RuntimeError("ReportServer has been cleared")
        self._raise_fd_limit()
        self._socket.bind((self._host, self._port))
        self._host, self._port = self._socket.getsockname()
        try:
            if self._parent_pid is not None:
                self._create_key()
            self.collect()
            self.save()
        finally:
            if self._key_file is not None:
                with contextlib.suppress(OSError):
                    os.remove(self._key_file)
                self._key_file = None
            if self._spool_dir is not None:
                shutil.rmtree(self._spool_dir, ignore_errors=True)
                self._spool_dir = None

    def _create_key(self) -> None:
        # Every local user can connect to us, but only our user can read the file.
        # The key itself would be visible in the command lines of the children.
        # Remove the file when the tracer terminates us
        signal.signal(signal.SIGTERM, lambda signum, frame: sys.exit(1))
        self._key = os.urandom(REPORT_KEY_SIZE)
        fd, self._key_file = tempfile.mkstemp(prefix="viztracer_")
        with os.fdopen(fd, "wb") as f:
            f.write(self._key)

    @staticmethod
    def _raise_fd_limit() -> None:
        # The server holds a connection for each traced process that is alive
        try:
            import resource
        except ImportError:  # pragma: no cover
            return  # Windows
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        # macOS refuses an unlimited soft limit, 10240 is its OPEN_MAX
        for limit in (hard, 10240):
            if soft < limit <= hard:
                try:
                    resource.setrlimit(resource.RLIMIT_NOFILE, (limit, hard))
                    return
                except (OSError, ValueError):  # pragma: no cover
                    pass

    def clear(self) -> None:
        if self._socket is not None:
            self._socket.close()
            self._socket = None

    @property
    def endpoint(self) -> str:
        # host:port[:key_file], the path is in hex to be safe in a shell command
        endpoint = f"{self._host}:{self._port}"
        if self._key_file is not None:
            endpoint += f":{os.fsencode(self._key_file).hex()}"
        return endpoint

    def collect(self) -> None:
        import hmac  # Avoid changing the traced program's import state.

        assert self._socket is not None
        self._socket.listen()
        print(f"Report server started at {self.endpoint}", flush=True)
        sel = selectors.DefaultSelector()
        sel.register(self._socket, selectors.EVENT_READ)
        if sys.platform != "win32":
            try:
                sel.register(sys.stdin, selectors.EVENT_READ)
            except Exception:
                # sys.stdin may be some piped fd that we don't have permission to read
                pass
        const_count = len(sel.get_map())

        # The first connection is the main process. Don't print progress until
        # it has reported: start_process() callers only read our stdout pipe
        # after that, and a full pipe would block us from accepting children.
        main_conn = None
        main_reported = False
        unfinished_children = 0
        detached = False
        detach_time: float | None = None

        def hold_sigint(hold: bool) -> None:
            # The tracer that started us sends SIGINT to stop waiting for its
            # children. Only take it while we wait for them, so it can't drop
            # the tracer's own report or cut the saved file short.
            if self._parent_pid is not None and sys.platform != "win32":
                how = signal.SIG_BLOCK if hold else signal.SIG_UNBLOCK
                signal.pthread_sigmask(how, {signal.SIGINT})

        hold_sigint(True)
        try:
            while True:
                if main_reported:
                    if len(sel.get_map()) == const_count:
                        # No active connections
                        break
                    else:
                        # Print even with --quiet so that waiting for a
                        # child that never exits doesn't look like a hang
                        if len(sel.get_map()) - const_count != unfinished_children:
                            unfinished_children = len(sel.get_map()) - const_count
                            same_line_print(
                                f"Waiting for {unfinished_children} connections to send reports. "
                                "Ctrl+C to ignore and dump now."
                            )
                    timeout = None
                    if (
                        self._parent_pid is not None
                        and not detached
                        and all(
                            key.data["startup_hook"]
                            for key in sel.get_map().values()
                            if key.data is not None
                        )
                    ):
                        if detach_time is None:
                            detach_time = time.monotonic() + DETACH_TIMEOUT
                        timeout = max(0, detach_time - time.monotonic())
                    else:
                        detach_time = None
                    hold_sigint(False)
                    events = sel.select(timeout)
                    hold_sigint(True)
                    if timeout == 0 and not events:
                        if not self._detach():
                            safe_print(
                                f"Stopped waiting for {unfinished_children} child "
                                "processes, they are not in the report.",
                                file=sys.stderr,
                            )
                            break
                        detached = True
                elif main_conn is None and self._parent_pid is not None:
                    if os.getppid() != self._parent_pid:
                        # The tracer that started this server died before it
                        # connected. Don't wait forever as an orphan.
                        break
                    events = sel.select(timeout=1)
                else:
                    events = sel.select()
                for key, _ in events:
                    if key.fileobj is self._socket:
                        conn, _ = self._socket.accept()
                        if self._key:
                            conn.settimeout(5)
                            try:
                                data = conn.recv(len(self._key))
                                verified = hmac.compare_digest(data, self._key)
                            except OSError:  # pragma: no cover
                                verified = False
                            if not verified:
                                conn.close()
                                continue
                        conn.setblocking(False)
                        sel.register(
                            conn,
                            selectors.EVENT_READ,
                            {
                                "file": None,
                                "path": None,
                                "nul_offsets": [],
                                "startup_hook": False,
                            },
                        )
                        # One-line ack so the tracer knows the server accepted
                        conn.sendall(b"\n")
                        if main_conn is None:
                            main_conn = conn
                    elif key.fileobj is sys.stdin:
                        # On Unix, we can use stdin to break the loop
                        line = cast(TextIO, key.fileobj).readline()
                        if line == "\n":
                            raise KeyboardInterrupt()
                        elif not line:
                            # EOF, stop watching stdin or select() never blocks
                            sel.unregister(sys.stdin)
                            const_count -= 1
                    else:
                        conn = cast(socket.socket, key.fileobj)
                        state = key.data
                        try:
                            data = conn.recv(1 << 20)
                        except OSError:  # pragma: no cover
                            # A dropped connection has no complete report.
                            data = b""
                        if data:
                            if state["file"] is None:
                                if data.startswith(STARTUP_HOOK_MARK):
                                    state["startup_hook"] = True
                                    data = data[len(STARTUP_HOOK_MARK) :]
                                    if not data:
                                        continue
                                if self._spool_dir is None:
                                    directory = os.path.dirname(
                                        os.path.abspath(self.output_file)
                                    )
                                    os.makedirs(directory, exist_ok=True)
                                    self._spool_dir = tempfile.mkdtemp(
                                        prefix=".viztracer_", dir=directory
                                    )
                                fd, state["path"] = tempfile.mkstemp(
                                    dir=self._spool_dir
                                )
                                state["file"] = os.fdopen(fd, "w+b")
                            spool = state["file"]
                            position = spool.tell()
                            offset = data.find(b"\0")
                            while offset >= 0:
                                state["nul_offsets"].append(position + offset)
                                offset = data.find(b"\0", offset + 1)
                            spool.write(data)
                            continue
                        self._finish_connection(state)
                        sel.unregister(conn)
                        conn.close()
                        if conn is main_conn:
                            main_reported = True
        except KeyboardInterrupt:
            pass
        finally:
            hold_sigint(True)
            for key in list(sel.get_map().values()):
                if key.fileobj is not self._socket and key.fileobj is not sys.stdin:
                    cast(socket.socket, key.fileobj).close()
                    self._finish_connection(key.data)
            if self.verbose > 0 or unfinished_children:
                same_line_print("")
            sel.close()

    def _detach(self) -> bool:
        # Let the main process exit, we save the report when the others have
        # reported. Returns False if it needs the report now, for example in
        # an explicit VizTracer.save().
        if not self._parent_exiting:
            return False
        try:
            print(DETACH_LINE.decode(), flush=True)
        except OSError:
            # The traced program closed the pipe, the tracer waits for our exit
            return False
        finally:
            # Nobody reads our output after this
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
            os.close(devnull)
        return True

    @staticmethod
    def _read_trailer(spool: BinaryIO, start: int, end: int | None) -> Trailer | None:
        # The trailer at [start, end) of the spool, end is None if no NUL ends
        # it. Returns None if it's incomplete or not from a tracer.
        spool.seek(start)
        data = spool.read() if end is None else spool.read(end - start)
        try:
            trailer = json.loads(data)
        except ValueError:
            return None
        required = {"metadata", "functions", "total_events"}
        if end is not None:
            required.add("pid")
        if not isinstance(trailer, dict) or not required <= trailer.keys():
            return None
        return cast(Trailer, trailer)

    @classmethod
    def _read_chunks(cls, spool: BinaryIO, nul_offsets: list[int]) -> list[Chunk]:
        # The complete chunks a process sent. nul_offsets are the offsets of the
        # NULs in the spool. JSON escapes NUL, so they only separate the parts:
        #
        #   events \0 trailer \0 events \0 trailer \0 ... events \0 trailer
        #
        # Only the last chunk, see VizTracer.save(), has no NUL after its trailer
        # and no pid in it.
        chunks: list[Chunk] = []
        offset = 0
        for i in range(0, len(nul_offsets), 2):
            events_end = nul_offsets[i]
            trailer_end = nul_offsets[i + 1] if i + 1 < len(nul_offsets) else None
            trailer = cls._read_trailer(spool, events_end + 1, trailer_end)
            if trailer is None:
                break
            chunks.append(Chunk(offset, events_end - offset, trailer))
            if trailer_end is not None:
                offset = trailer_end + 1
        return chunks

    def _finish_connection(self, state: dict[str, Any]) -> None:
        # state is the data of a connection, see collect()
        spool = state["file"]
        if spool is None:
            return
        # Ctrl+C can interrupt this, collect() then calls it again. So only
        # change the state after reading the chunks.
        chunks = self._read_chunks(spool, state["nul_offsets"])
        state["file"] = None
        spool.close()
        if not chunks:
            return
        for chunk in chunks:
            # Without a key, anyone could choose the file we overwrite
            if self._key and "output_file" in chunk.trailer:
                self.output_file = chunk.trailer.pop("output_file")
                self._parent_exiting = chunk.trailer.pop("exiting", False)
        trailer = chunks[-1].trailer
        if "pid" in trailer:
            # The process was killed, or we stopped waiting for it
            trailer["metadata"]["viztracer_truncated_pids"] = [trailer["pid"]]
        self.reports.append((state["path"], chunks))

    def save(self) -> None:
        if not self.reports:
            safe_print("No reports collected, nothing to save.", file=sys.stderr)
            return
        try:
            output_file = os.path.abspath(self.output_file)
            os.makedirs(os.path.dirname(output_file), exist_ok=True)
            if self.verbose > 0:
                same_line_print("Combining trace data")
            with ReportWriter(output_file) as writer:
                for path, chunks in self.reports:
                    with open(path, "rb") as spool:
                        for chunk in chunks:
                            spool.seek(chunk.offset)
                            writer.add_chunk(spool, chunk.size, chunk.trailer)
                    os.remove(path)
            if self.verbose > 0:
                same_line_print(
                    f"Dumping trace data, total entries: {writer.total_events}"
                )
            messages: list[tuple[str, dict[str, Any]]] = [
                ("total_entries", {"total_entries": writer.total_events})
            ]
            metadata = {**(writer.metadata or {}), **writer.plugin_metadata}
            if metadata.get("viztracer_overflow"):
                messages.append(("overflow", {}))
            if pids := metadata.get("viztracer_truncated_pids"):
                messages.append(("truncated", {"pids": pids}))
            messages.append(("view_command", {"output_file": output_file}))
            print_report_messages(messages, self.verbose)
        finally:
            self.reports.clear()
