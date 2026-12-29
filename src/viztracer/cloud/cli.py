# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

"""The ``vizcloud`` command: a terminal front end for `viztracer.cloud`."""

import argparse
import getpass
import io
import json
import os
import platform
import sys
import warnings
import webbrowser
from collections.abc import Callable
from typing import Any

from .. import __version__
from ..util import format_size
from .auth import CredentialsFile, delete_token, normalize_url, save_token
from .client import SORTS, VizCloud
from .errors import (
    APIError,
    AuthenticationError,
    LimitError,
    TransportError,
    UnsupportedTraceError,
    VizCloudError,
)
from .models import VISIBILITIES, Account, Trace


class Console:
    """Messages for the person at the terminal. Results go to stdout instead."""

    def __init__(self) -> None:
        self.quiet = False
        self._on_progress_line = False

    @staticmethod
    def printable(text: str) -> str:
        """`text` without the control characters that could drive the terminal."""
        return "".join(c if c.isprintable() or c == "\n" else " " for c in text)

    @classmethod
    def one_line(cls, text: str) -> str:
        """`text` as a single printable line, for one cell of a list."""
        return cls.printable(" ".join(text.split()))

    def show(self, text: str, end: str = "\n") -> None:
        """Print a message that is needed even with --quiet."""
        self.end_progress()
        print(self.printable(text), end=end, file=sys.stderr, flush=True)

    def info(self, text: str) -> None:
        if not self.quiet:
            self.show(text)

    def error(self, text: str) -> None:
        self.show(f"vizcloud: {text}")

    def confirm(self, question: str) -> bool:
        self.show(question, end=" [y/N] ")
        return sys.stdin.readline().strip().lower() in ("y", "yes")

    def progress(self, phase: str, done: int, total: int | None) -> None:
        if self.quiet or not sys.stderr.isatty():
            return
        text = f"{phase.capitalize()}..."
        if done:
            text += f" {format_size(done)}"
            if total:
                text += f" of {format_size(total)}"
        print(f"\r\033[K{text}", end="", file=sys.stderr, flush=True)
        self._on_progress_line = True

    def end_progress(self) -> None:
        if self._on_progress_line:
            print("\r\033[K", end="", file=sys.stderr, flush=True)
            self._on_progress_line = False


class CloudUI:
    """Each command is a method that returns the exit status."""

    def __init__(self) -> None:
        self.console = Console()
        self.args = argparse.Namespace()

    def create_parser(self) -> argparse.ArgumentParser:
        parser = argparse.ArgumentParser(
            prog="vizcloud",
            description="Store, share and fetch VizTracer traces on viztracer.dev.",
            epilog="Set VIZTRACER_TOKEN to use a token without signing in, "
            "for example in CI.",
        )
        parser.add_argument(
            "-V", "--version", action="version", version=f"vizcloud {__version__}"
        )
        parser.set_defaults(run=parser.print_help, quiet=False)
        commands = parser.add_subparsers(title="commands", metavar="<command>")
        auth = commands.add_parser("auth", help="sign in and out")
        auth.set_defaults(run=auth.print_help)
        auth_commands = auth.add_subparsers(title="commands", metavar="<command>")

        def add_flag(group: Any, *names: str, help: str) -> None:
            group.add_argument(*names, action="store_true", help=help)

        def add_command(
            group: Any, name: str, run: Callable[[], int], text: str, **kwargs: Any
        ) -> argparse.ArgumentParser:
            command = group.add_parser(name, help=text, description=text, **kwargs)
            command.set_defaults(run=run)
            add_flag(command, "-q", "--quiet", help="show only results")
            return command

        p = add_command(auth_commands, "login", self.login, "sign in to viztracer.dev")
        group = p.add_mutually_exclusive_group()
        add_flag(group, "-w", "--web", help="open the page where you enter the code")
        add_flag(
            group,
            "--with-token",
            help="use an access token from the website settings instead; "
            "it is asked for, or read from standard input",
        )

        text = "forget the saved token, without revoking it"
        add_command(auth_commands, "logout", self.logout, text)

        text = "show who is signed in, and the account's usage"
        p = add_command(auth_commands, "status", self.status, text)
        add_flag(p, "--json", help="print JSON")

        text = "upload reports from VizTracer 2.0.0 or newer"
        p = add_command(commands, "upload", self.upload, text)
        p.add_argument("files", nargs="+", metavar="FILE", help=".json or .json.gz")
        p.add_argument("-t", "--title", help="title (default: the file name)")
        p.add_argument("-d", "--description", default="", help="description")
        p.add_argument(
            "--tag",
            action="append",
            default=[],
            help="a tag; repeat it or separate tags with commas",
        )
        add_flag(p, "--strip-source", help="leave out the source code in the report")
        add_flag(
            p,
            "--anonymize-paths",
            help="replace home, project and library folders in paths with short names",
        )
        add_flag(p, "--scrub", help="both --strip-source and --anonymize-paths")
        add_flag(
            p,
            "--share",
            help="create a public link and print it instead of the private address",
        )
        add_flag(p, "-y", "--yes", help="do not ask before sharing source code")
        add_flag(p, "-w", "--web", help="open the trace in a browser")
        add_flag(p, "--json", help="print JSON")

        text = "download a trace by id or link"
        p = add_command(commands, "download", self.download, text)
        p.add_argument("target", metavar="TARGET", help="a trace id or link")
        p.add_argument(
            "-o",
            "--output",
            metavar="PATH",
            help="file or folder to write to, or - for standard output "
            "(default: <id>.json.gz); a name ending in .json is decompressed",
        )
        add_flag(p, "--decompress", help="write JSON instead of gzip")
        add_flag(p, "-f", "--force", help="replace an existing file")

        text = "list your traces"
        p = add_command(commands, "list", self.list_traces, text, aliases=["ls"])
        group = p.add_mutually_exclusive_group()
        group.add_argument(
            "-L", "--limit", type=int, help="how many to show (default 25)"
        )
        add_flag(group, "--all", help="show every trace")
        p.add_argument("-S", "--search", help="only traces matching this text")
        p.add_argument("--tag", help="only traces with this tag")
        p.add_argument("--visibility", choices=VISIBILITIES)
        p.add_argument("--sort", choices=SORTS, default="created_desc")
        add_flag(p, "--json", help="print JSON")
        return parser

    def run(self) -> int:
        self.args = self.create_parser().parse_args()
        self.console.quiet = self.args.quiet
        try:
            status = self.args.run() or 0  # print_help returns None.
            sys.stdout.flush()
            return status
        except BrokenPipeError:  # vizcloud list | head
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
            return 1
        except ValueError as e:  # The library's word for a bad argument.
            self.console.error(str(e))
            return 2
        except (VizCloudError, OSError) as e:
            self.console.error(self.explain(e))
            return 1
        except KeyboardInterrupt:
            hint = ""
            if self.args.run == self.upload:
                hint = "; check `vizcloud list` before uploading again"
            self.console.error(f"interrupted{hint}")
            return 130
        finally:
            self.console.end_progress()

    @staticmethod
    def explain(e: Exception) -> str:
        """What happened, and what to do next."""
        text = str(e)
        if isinstance(e, OSError) and e.strerror:
            text = e.strerror + (f": {e.filename}" if e.filename else "")
        if isinstance(e, TransportError) and e.outcome_unknown:
            text += (
                "\nThe upload may still have been stored. "
                "Check with `vizcloud list` before uploading again."
            )
        if isinstance(e, APIError):
            if isinstance(e, AuthenticationError) and e.status is not None:
                if os.environ.get("VIZTRACER_TOKEN"):
                    text += "\nCheck the VIZTRACER_TOKEN variable."
                else:
                    text += "\nSign in again with: vizcloud auth login"
            if e.retry_after:
                text += f"\nTry again in {e.retry_after} seconds."
            if e.request_id:
                text += f"\n(request id: {e.request_id})"
        return text

    # ---- auth ----------------------------------------------------------------

    def login(self) -> int:
        url = normalize_url(None)
        if self.args.with_token:
            token = self._read_token(url)
        else:
            # Fails now if a token cannot be saved, not once there is one.
            CredentialsFile().check()
            token = self._device_login(url)
        account = VizCloud(token, url).me()
        # Someone else could have approved the code with their own account.
        if not self.args.with_token and sys.stdin.isatty():
            assert account.user is not None
            if not self.console.confirm(
                f"Sign in as {account.user['email']}? "
                f"(If not, delete the new token at {url}/settings)"
            ):
                self.console.error("not signed in.")
                return 1
        # Shown even with --quiet, for the same reason.
        self.console.show(self._describe(account))
        self.console.info(f"The token is saved in {save_token(token, url)}")
        if os.environ.get("VIZTRACER_TOKEN"):
            self.console.info("VIZTRACER_TOKEN is set and is used instead of it.")
        return 0

    @staticmethod
    def _read_token(url: str) -> str:
        if sys.stdin.isatty():
            with warnings.catch_warnings():
                # Fail instead of showing the token on the screen.
                warnings.simplefilter("error", getpass.GetPassWarning)
                try:
                    token = getpass.getpass(f"Paste the token from {url}/settings: ")
                except getpass.GetPassWarning:
                    raise ValueError(
                        "this terminal cannot hide the token; pipe it in instead."
                    ) from None
        else:
            token = sys.stdin.readline()
        token = token.strip()
        if not token:
            raise ValueError("no access token was given.")
        return token

    def _device_login(self, url: str) -> str:
        # The name tells the user's tokens apart in the website settings.
        login = VizCloud(False, url).device_login(platform.node()[:64] or "VizTracer")
        self.console.show(
            f"Open {login.verification_url} and enter the code {login.user_code}"
        )
        if self.args.web:
            webbrowser.open(login.verification_url)
        self.console.info("Waiting for you to approve it there...")
        return login.wait()

    def logout(self) -> int:
        url = normalize_url(None)
        if delete_token(url):
            self.console.info(
                f"Signed out of {url}. The token still works until you delete it "
                f"at {url}/settings"
            )
        else:
            self.console.info(f"There was no saved token for {url}.")
        if os.environ.get("VIZTRACER_TOKEN"):
            self.console.info("VIZTRACER_TOKEN is still set and is still used.")
        return 0

    def status(self) -> int:
        cloud = VizCloud()
        if cloud.token is None:
            self.console.error(
                f"not signed in to {cloud.url}.\nSign in with: vizcloud auth login"
            )
            return 1
        account = cloud.me()
        if self.args.json:
            source = {"url": cloud.url, "tokenSource": cloud.token_source}
            print(json.dumps({**source, **account.raw}))
            return 0
        limits, usage = account.limits, account.usage

        def quota(used: str, limit: str, show: Callable[[Any], str] = str) -> str:
            most = limits[limit]
            return show(usage[used]) + (f" of {show(most)}" if most is not None else "")

        print(
            self.console.printable(
                f"{self._describe(account)}\n"
                f"Address: {cloud.url} (token from the {cloud.token_source})\n"
                f"Traces:  {quota('traceCount', 'maxStoredTraces')}\n"
                f"Storage: {quota('usedBytes', 'maxTotalBytes', format_size)}\n"
                f"Uploads: {quota('dailyUploadsUsed', 'maxUploadsPerDay')} today"
            )
        )
        return 0

    @staticmethod
    def _describe(account: Account) -> str:
        assert account.user is not None and account.token is not None
        token = account.token
        access = "read and write" if "traces:write" in token.scopes else "read only"
        return (
            f"Signed in as {account.user['email']}\n"
            f'Token:   "{token.name}", {access}, expires {token.expires_at:%Y-%m-%d}'
        )

    # ---- traces --------------------------------------------------------------

    def upload(self) -> int:
        args = self.args
        if len(args.files) > 1 and (args.title or args.web):
            raise ValueError("--title and --web can only be used with one file.")
        cloud = VizCloud()
        not_attempted = {"code": "NotAttempted", "message": "Not attempted."}
        results: list[dict[str, Any]] = [
            {"file": path, "ok": False, "error": not_attempted} for path in args.files
        ]
        try:
            for result in results:
                if not self._upload_file(cloud, result):
                    break
        finally:  # Also when interrupted: some files may be stored already.
            if args.json:
                print(json.dumps(results))
        return int(any(not r["ok"] or "shareError" in r for r in results))

    def _upload_file(self, cloud: VizCloud, result: dict[str, Any]) -> bool:
        """Upload one file and fill in its `result`. False ends the batch."""
        args, path = self.args, result["file"]
        try:
            trace = cloud.upload(
                path,
                title=args.title,
                description=args.description,
                tags=args.tag,
                strip_source=args.strip_source or args.scrub,
                anonymize_paths=args.anonymize_paths or args.scrub,
                progress=self.console.progress,
            )
        except (VizCloudError, OSError) as e:
            result["error"] = self._error_record(e)
            reason = e.strerror if isinstance(e, OSError) else None
            self.console.error(f"{path}: {reason or self.explain(e)}")
            # Go on if only this file is the problem.
            return isinstance(e, (UnsupportedTraceError, LimitError, OSError))
        except KeyboardInterrupt:
            message = "Interrupted; the trace may have been stored."
            result["error"] = {"code": "Interrupted", "message": message}
            raise
        del result["error"]
        result.update(ok=True, viewUrl=trace.view_url, shareUrl=None, trace=trace.raw)
        self.console.info(f"Uploaded {path} as {trace.id} (private)")
        if args.share:
            trace = self._share(cloud, trace, result)
            result.update(shareUrl=trace.share_url, trace=trace.raw)
        url = trace.share_url or trace.view_url
        if not args.json:
            print(url, flush=True)
        if args.web:
            webbrowser.open(url)
        return True

    @staticmethod
    def _error_record(e: Exception) -> dict[str, str]:
        return {"code": getattr(e, "code", type(e).__name__), "message": str(e)}

    def _share(self, cloud: VizCloud, trace: Trace, result: dict[str, Any]) -> Trace:
        """Create the public link and return the changed trace.

        If that fails or the user says no, `trace` is returned as it is.
        """
        note = (
            "Anyone with the link can see everything recorded in the trace, such as "
            "arguments, variables, printed text and exception messages."
        )
        if not trace.has_source_code or self.args.yes:
            self.console.info(note)
        else:
            warning = (
                "This trace contains your source code, which anyone with the link "
                "could read. (Upload with --strip-source to leave it out.)"
            )
            if not sys.stdin.isatty():
                message = "Not shared: pass --yes to confirm."
                result["shareError"] = {"code": "NotConfirmed", "message": message}
                self.console.error(f"{message}\n{warning}")
                return trace
            self.console.info(note)
            if not self.console.confirm(f"{warning}\nCreate the public link?"):
                return trace
        try:
            return cloud.update(trace.id, visibility="unlisted_link")
        except VizCloudError as e:
            result["shareError"] = self._error_record(e)
            self.console.error(
                f"{result['file']} was uploaded, but sharing it failed: {e}\n"
                f"Check whether it has a public link at {trace.view_url}; "
                "do not upload it again."
            )
            return trace

    def download(self) -> int:
        args = self.args
        to_stdout = args.output == "-"
        if to_stdout and sys.stdout.isatty():
            raise ValueError("refusing to write a trace to the terminal.")
        # A share link needs no token, so a broken one must not get in the way.
        cloud = VizCloud(False) if "/s/" in args.target else VizCloud()
        try:
            path = cloud.download(
                args.target,
                sys.stdout.buffer if to_stdout else args.output,
                overwrite=args.force,
                decompress=args.decompress or None,
                progress=self.console.progress,
            )
        except FileExistsError as e:
            self.console.error(f"{e} Use --force to replace it.")
            return 1
        self.console.end_progress()
        if path is not None:
            print(path)
            self.console.info(f"Open it with: vizviewer {path}")
        return 0

    def list_traces(self) -> int:
        args = self.args
        if args.limit is None:
            args.limit = 25
        if args.limit < 1:
            raise ValueError("--limit must be at least 1.")
        traces = list(
            VizCloud().list(
                query=args.search,
                tag=args.tag,
                visibility=args.visibility,
                sort=args.sort,
                # One more, to know whether there are more to mention.
                limit=None if args.all else args.limit + 1,
            )
        )
        has_more = not args.all and len(traces) > args.limit
        if has_more:
            traces.pop()
        if args.json:
            print(json.dumps([trace.raw for trace in traces]))
        elif sys.stdout.isatty():
            self._print_table(traces)
        else:
            for t in traces:
                fields = [t.id, t.title, str(t.compressed_bytes)]
                fields += [t.created_at.isoformat(), t.visibility, ",".join(t.tags)]
                print("\t".join(map(self.console.one_line, fields)))
        if not traces:
            self.console.info("No traces found.")
        if has_more:
            self.console.info(f"Showing the first {args.limit}; see --limit and --all.")
        return 0

    def _print_table(self, traces: list[Trace]) -> None:
        rows = [("ID", "TITLE", "SIZE", "CREATED", "SHARED", "TAGS")]
        for t in traces:
            title = self.console.one_line(t.title)
            rows.append(
                (
                    t.id,
                    title if len(title) <= 40 else title[:39] + "…",
                    format_size(t.compressed_bytes),
                    f"{t.created_at.astimezone():%Y-%m-%d %H:%M}",
                    "link" if t.share_url else "-",
                    ", ".join(map(self.console.one_line, t.tags)),
                )
            )
        widths = [max(map(len, column)) for column in zip(*rows)]
        for row in rows:
            line = "  ".join(cell.ljust(width) for cell, width in zip(row, widths))
            print(self.console.printable(line).rstrip())


def cloud_main() -> int:
    if isinstance(sys.stdout, io.TextIOWrapper):
        # A title that the console's code page cannot show is not an error.
        sys.stdout.reconfigure(errors="backslashreplace")
    return CloudUI().run()


if __name__ == "__main__":
    sys.exit(cloud_main())
