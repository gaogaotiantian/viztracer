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
from datetime import datetime
from typing import Any

from .. import __version__
from ..util import format_size
from .auth import default_url, delete_token, save_token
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

    def show(self, text: str) -> None:
        """Print a message that is needed even with --quiet."""
        self.end_progress()
        print(self.printable(text), file=sys.stderr, flush=True)

    def info(self, text: str) -> None:
        if not self.quiet:
            self.show(text)

    def error(self, text: str) -> None:
        self.show(f"vizcloud: {text}")

    def confirm(self, question: str) -> bool:
        self.end_progress()
        print(self.printable(question), end=" [y/N] ", file=sys.stderr, flush=True)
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
        parser.set_defaults(run=None, parser=parser, quiet=False)
        commands = parser.add_subparsers(title="commands", metavar="<command>")
        auth = commands.add_parser("auth", help="sign in and out")
        auth.set_defaults(parser=auth)
        auth_commands = auth.add_subparsers(title="commands", metavar="<command>")

        flag: dict[str, Any] = {"action": "store_true"}

        def add_command(
            group: Any, name: str, run: Callable[[], int], text: str, **kwargs: Any
        ) -> argparse.ArgumentParser:
            command = group.add_parser(name, help=text, description=text, **kwargs)
            command.set_defaults(run=run)
            command.add_argument("-q", "--quiet", **flag, help="show only results")
            return command

        p = add_command(auth_commands, "login", self.login, "sign in to viztracer.dev")
        group = p.add_mutually_exclusive_group()
        group.add_argument(
            "-w", "--web", **flag, help="open the page where you enter the code"
        )
        group.add_argument(
            "--with-token",
            **flag,
            help="use an access token from the website settings instead; "
            "it is asked for, or read from standard input",
        )

        text = "forget the saved token, without revoking it"
        add_command(auth_commands, "logout", self.logout, text)

        text = "show who is signed in, and the account's usage"
        p = add_command(auth_commands, "status", self.status, text)
        p.add_argument("--json", **flag, help="print JSON")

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
        p.add_argument(
            "--strip-source", **flag, help="leave out the source code in the report"
        )
        p.add_argument(
            "--anonymize-paths",
            **flag,
            help="replace home, project and library folders in paths with short names",
        )
        p.add_argument(
            "--scrub", **flag, help="both --strip-source and --anonymize-paths"
        )
        p.add_argument(
            "--share",
            **flag,
            help="create a public link and print it instead of the private address",
        )
        p.add_argument(
            "-y", "--yes", **flag, help="do not ask before sharing source code"
        )
        p.add_argument("-w", "--web", **flag, help="open the trace in a browser")
        p.add_argument("--json", **flag, help="print JSON")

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
        p.add_argument("--decompress", **flag, help="write JSON instead of gzip")
        p.add_argument("-f", "--force", **flag, help="replace an existing file")

        text = "list your traces"
        p = add_command(commands, "list", self.list_traces, text, aliases=["ls"])
        p.add_argument(
            "-L", "--limit", type=int, default=25, help="how many to show (default 25)"
        )
        p.add_argument("--all", **flag, help="show every trace")
        p.add_argument("-S", "--search", help="only traces matching this text")
        p.add_argument("--tag", help="only traces with this tag")
        p.add_argument("--visibility", choices=VISIBILITIES)
        p.add_argument("--sort", choices=SORTS, default="created_desc")
        p.add_argument("--json", **flag, help="print JSON")
        return parser

    def run(self, argv: list[str] | None = None) -> int:
        self.args = self.create_parser().parse_args(argv)
        self.console.quiet = self.args.quiet
        if self.args.run is None:
            self.args.parser.print_help()
            return 0
        try:
            return self.args.run()
        except ValueError as e:  # The library's word for a bad argument.
            self.console.error(str(e))
            return 2
        except (VizCloudError, OSError) as e:
            self.console.error(self.explain(e))
            return 1
        except KeyboardInterrupt:
            self.console.error("interrupted")
            return 130
        finally:
            self.console.end_progress()

    @staticmethod
    def explain(e: Exception) -> str:
        """What happened, and what to do next."""
        text = str(e)
        if isinstance(e, TransportError) and e.outcome_unknown:
            text += (
                "\nThe upload may still have been stored. "
                "Check with `vizcloud list` before uploading again."
            )
        if isinstance(e, APIError):
            if isinstance(e, AuthenticationError) and e.status is not None:
                text += "\nSign in again with: vizcloud auth login"
            if e.retry_after:
                text += f"\nTry again in {e.retry_after} seconds."
            if e.request_id:
                text += f"\n(request id: {e.request_id})"
        return text

    # ---- auth ----------------------------------------------------------------

    def login(self) -> int:
        url = default_url()
        if not self.args.with_token:
            token = self._device_login(url)
        elif sys.stdin.isatty():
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
        account = VizCloud(token, url).me()
        # Someone else could have approved the code with their own account.
        if not self.args.with_token and sys.stdin.isatty():
            assert account.user is not None
            if not self.console.confirm(f"Sign in as {account.user['email']}?"):
                self.console.error(
                    f"not signed in. You can delete the new token at {url}/settings"
                )
                return 1
        # Shown even with --quiet, for the same reason.
        self.console.show(self._describe(account))
        self.console.info(f"The token is saved in {save_token(token, url)}")
        if os.environ.get("VIZTRACER_TOKEN"):
            self.console.info("VIZTRACER_TOKEN is set and is used instead of it.")
        return 0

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
        url = default_url()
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
        expires = f"{token.expires_at:%Y-%m-%d}" if token.expires_at else "never"
        return (
            f"Signed in as {account.user['email']}\n"
            f'Token:   "{token.name}", {access}, expires {expires}'
        )

    # ---- traces --------------------------------------------------------------

    def upload(self) -> int:
        args = self.args
        if len(args.files) > 1 and (args.title or args.web):
            raise ValueError("--title and --web can only be used with one file.")
        cloud = VizCloud()
        results: list[dict[str, Any]] = [
            {
                "file": path,
                "ok": False,
                "error": {"code": "NotAttempted", "message": "Not attempted."},
            }
            for path in args.files
        ]
        for result in results:
            path = result["file"]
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
                self.console.error(f"{path}: {self.explain(e)}")
                if isinstance(e, (UnsupportedTraceError, LimitError, OSError)):
                    continue  # Only this file is the problem.
                break
            del result["error"]
            self.console.info(f"Uploaded {path} as {trace.id} (private)")
            if args.share and self._confirm_share(trace, result):
                try:
                    trace = cloud.update(trace.id, visibility="unlisted_link")
                except VizCloudError as e:
                    result["shareError"] = self._error_record(e)
                    self.console.error(
                        f"{path} was uploaded, but sharing it failed: {e}\n"
                        f"Check whether it has a public link at {trace.view_url}; "
                        "do not upload it again."
                    )
            result.update(ok=True, viewUrl=trace.view_url, shareUrl=trace.share_url)
            result["trace"] = trace.raw
            url = trace.share_url or trace.view_url
            self.console.end_progress()
            if not args.json:
                print(url, flush=True)
            if args.web:
                webbrowser.open(url)
        if args.json:
            print(json.dumps(results))
        return int(any(not r["ok"] or "shareError" in r for r in results))

    @staticmethod
    def _error_record(e: Exception) -> dict[str, str]:
        return {"code": getattr(e, "code", type(e).__name__), "message": str(e)}

    def _confirm_share(self, trace: Trace, result: dict[str, Any]) -> bool:
        self.console.info(
            "Anyone with the link can see the function arguments, return values "
            "and print or logging events in the trace."
        )
        if not trace.has_source_code or self.args.yes:
            return True
        warning = (
            "This trace contains your source code, which anyone with the link could "
            "read. (Upload with --strip-source to leave it out.)"
        )
        if not sys.stdin.isatty():
            message = "Not shared: pass --yes to confirm."
            result["shareError"] = {"code": "NotConfirmed", "message": message}
            self.console.error(f"{message}\n{warning}")
            return False
        return self.console.confirm(f"{warning}\nCreate the public link?")

    def download(self) -> int:
        args = self.args
        to_stdout = args.output == "-"
        if to_stdout and sys.stdout.isatty():
            raise ValueError("refusing to write a trace to the terminal.")
        try:
            path = VizCloud().download(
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
                created = t.created_at.isoformat() if t.created_at else ""
                fields = [t.id, t.title, str(t.compressed_bytes), created]
                fields += [t.visibility, ",".join(t.tags)]
                print("\t".join(" ".join(field.split()) for field in fields))
        if has_more:
            self.console.info(f"Showing the first {args.limit}; see --limit and --all.")
        return 0

    def _print_table(self, traces: list[Trace]) -> None:
        def local(time: datetime | None) -> str:
            return f"{time.astimezone():%Y-%m-%d %H:%M}" if time else ""

        rows = [("ID", "TITLE", "SIZE", "CREATED", "SHARED", "TAGS")]
        rows += [
            (
                t.id,
                t.title if len(t.title) <= 40 else t.title[:39] + "…",
                format_size(t.compressed_bytes),
                local(t.created_at),
                "link" if t.share_url else "-",
                ", ".join(t.tags),
            )
            for t in traces
        ]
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
