# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt


import json
import os
import selectors
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import zlib

from .report_builder import ReportBuilder
from .util import safe_print, same_line_print


class ReportServer:
    def __init__(
        self,
        output_file: str,
        minimize_memory: bool = False,
        verbose: int = 1,
        endpoint: str | None = None,
    ) -> None:
        self._host = None
        self._port = None
        self.payloads: list[dict] = []
        self.output_file = output_file
        self.minimize_memory = minimize_memory
        self.verbose = verbose
        self.report_directory: str | None = tempfile.mkdtemp(prefix="viztracer_report_")
        self._socket: socket.socket | None = socket.socket(
            socket.AF_INET, socket.SOCK_STREAM
        )
        self._finish = False
        self._parent_pid: int | None = None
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
                # server was orphaned before any report arrived.
                self._parent_pid = int(config.split("=", 1)[1])

    @classmethod
    def start_process(
        cls,
        output_file: str,
        minimize_memory: bool = False,
        verbose: int = 1,
        report_endpoint: str | None = None,
    ) -> tuple["subprocess.Popen", str]:
        args = [sys.executable, "-u", "-m", "viztracer", "-o", output_file]

        if report_endpoint is not None:
            args.extend(["--report_server", report_endpoint])
        else:
            args.append("--report_server")

        if minimize_memory:
            args.append("--minimize_memory")
        if verbose == 0:
            args.append("--quiet")

        proc = subprocess.Popen(
            args,
            bufsize=0,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=sys.platform != "win32",
        )
        assert proc.stdout is not None
        try:
            line = proc.stdout.readline().strip()
            endpoint = line.decode().split()[-1]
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
        self._socket.bind((self._host, self._port))
        self._host, self._port = self._socket.getsockname()
        self.collect()
        self.save()

    def clear(self) -> None:
        if self._socket is not None:
            self._socket.close()
            self._socket = None
        if self.report_directory and os.path.exists(self.report_directory):
            try:
                shutil.rmtree(self.report_directory)
            except Exception:  # pragma: no cover
                pass
        self.report_directory = None

    @property
    def endpoint(self) -> str:
        return f"{self._host}:{self._port}"

    def collect(self):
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

        try:
            while True:
                if main_reported:
                    if len(sel.get_map()) == const_count:
                        # No active connections
                        break
                    else:
                        if (
                            len(sel.get_map()) - const_count != unfinished_children
                            and self.verbose > 0
                        ):
                            unfinished_children = len(sel.get_map()) - const_count
                            same_line_print(
                                f"Waiting for {unfinished_children} connections to send reports. "
                                "Ctrl+C to ignore and dump now."
                            )
                    events = sel.select()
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
                        sel.register(conn, selectors.EVENT_READ)
                        conn.sendall((self.report_directory + "\n").encode())
                        if main_conn is None:
                            main_conn = conn
                    elif key.fileobj is sys.stdin:
                        # On Unix, we can use stdin to break the loop
                        data = key.fileobj.readline()
                        if data == "\n":
                            raise KeyboardInterrupt()
                    else:
                        # The tracer that started us forwards Ctrl+C as SIGINT,
                        # and kills us on a second one. That SIGINT must not
                        # abort a payload that is already arriving, so block it
                        # while we receive, it gets raised when we're done.
                        defer_sigint = (
                            self._parent_pid is not None and sys.platform != "win32"
                        )
                        if defer_sigint:
                            sigmask = signal.pthread_sigmask(
                                signal.SIG_BLOCK, {signal.SIGINT}
                            )
                        try:
                            self._recv_info(key.fileobj)
                        except Exception:
                            pass
                        finally:
                            sel.unregister(key.fileobj)
                            key.fileobj.close()
                            if key.fileobj is main_conn:
                                main_reported = True
                            if defer_sigint:
                                signal.pthread_sigmask(signal.SIG_SETMASK, sigmask)
        except KeyboardInterrupt:
            # Before giving up, pick up the reports that are already readable,
            # e.g. one that finished sending while we were interrupted.
            for key, _ in sel.select(timeout=0):
                if key.fileobj is self._socket or key.fileobj is sys.stdin:
                    continue
                try:
                    self._recv_info(key.fileobj)
                except Exception:
                    pass
                finally:
                    sel.unregister(key.fileobj)
                    key.fileobj.close()
        finally:
            if self.verbose > 0:
                same_line_print("")
            sel.close()

    def _recv_info(self, conn: socket.socket) -> None:
        buffer = bytearray()
        conn.settimeout(10)
        while d := conn.recv(1 << 20):
            buffer += d
        if not buffer:
            # The client closed without a report, e.g. a forked child that
            # reconnected
            return
        try:
            data = json.loads(zlib.decompress(buffer).decode().strip())
            if "output_file" in data:
                self.output_file = data["output_file"]
            if "payload" in data:
                self.payloads.append(json.loads(data["payload"]))
        except Exception as exc:  # pragma: no cover
            if self.verbose > 0:
                safe_print(f"Failed to receive report data: {exc}")

    def save(self) -> None:
        if not self.payloads:
            if self.verbose > 0:
                safe_print("No reports collected, nothing to save.")
            return
        builder = ReportBuilder(
            self.payloads, minimize_memory=self.minimize_memory, verbose=self.verbose
        )

        builder.save(output_file=self.output_file)
