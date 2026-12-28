# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

"""The ``vizcloud`` command: a terminal front end for `viztracer.cloud`.

Only argument parsing and terminal work live here. Everything that talks to
viztracer.dev, checks input or changes a trace is done by the library.
"""

import argparse
import contextlib
import difflib
import getpass
import json
import os
import sys
import unicodedata
import warnings
import webbrowser
from datetime import datetime, timezone
from typing import Any

from . import __version__
from .cloud import (
    SORTS,
    TOKEN_PREFIX,
    VISIBILITIES,
    APIError,
    AuthenticationError,
    LimitError,
    Trace,
    TransportError,
    UnsupportedTraceError,
    VizCloud,
    VizCloudError,
    _size,
    default_url,
    delete_token,
    save_token,
)

# Errors that will repeat for every remaining file of a batch.
_STOP_CODES = (
    "ACCOUNT_SUSPENDED",
    "ACCOUNT_DELETING",
    "GUARDRAIL_ACTIVE",
    "QUOTA_EXCEEDED",
    "RATE_LIMITED",
    "FORBIDDEN",
    "INVALID_ORIGIN",
)
_STOP_LIMITS = ("maxUploadsPerDay", "maxStoredTraces")
_UNSCRUBBED_NOTE = (
    "Note: function arguments, return values and print or logging events "
    "are part of the trace and are visible to anyone with the link."
)


# Control and format characters, and the Unicode line and paragraph separators.
_UNSAFE_CATEGORIES = ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp")


class _Usage(Exception):
    """A mistake in how the command was called."""


class _Console:
    def __init__(self, quiet: bool) -> None:
        self.quiet = quiet
        self.err = sys.stderr
        self.live = not quiet and self.err.isatty()
        self._bar = False

    def info(self, text: str) -> None:
        if not self.quiet:
            self.clear()
            print(_safe(text), file=self.err)

    def error(self, text: str) -> None:
        self.clear()
        print(_safe(f"vizcloud: {text}"), file=self.err)

    def clear(self) -> None:
        if self._bar:
            self.err.write("\r\033[K")
            self.err.flush()
            self._bar = False

    def progress(self, phase: str, done: int, total: int | None) -> None:
        if not self.live:
            return
        label = phase.capitalize()
        if phase in ("uploading", "downloading") and total:
            percent = min(100, done * 100 // total)
            text = f"{label} {percent:3d}% ({_size(done)} of {_size(total)})"
        elif phase == "downloading":
            text = f"{label} {_size(done)}"
        else:
            text = f"{label}..."
        self.err.write(f"\r\033[K{text}")
        self.err.flush()
        self._bar = True


# ----------------------------------------------------------------------------
# Messages
# ----------------------------------------------------------------------------


def _explain(e: BaseException, url: str) -> str:
    """One or two lines for a person: what happened and what to do next."""
    if isinstance(e, APIError):
        text = e.message
        details = e.details
        if e.code == "UNAUTHORIZED" and e.status is not None:
            text = (
                "The access token is missing, expired or deleted.\n"
                "Sign in again with: vizcloud auth login"
            )
        elif e.code == "FORBIDDEN" and details.get("requiredScope"):
            text = (
                "This access token is read-only, and this needs read and write.\n"
                f"Create a new token at {url}/settings, then run: vizcloud auth login"
            )
        elif e.code == "RATE_LIMITED":
            if details.get("scope"):
                wait = f" in {e.retry_after} seconds" if e.retry_after else " shortly"
                text = f"Too many requests. Try again{wait}."
            else:
                text = "Today's upload limit is reached. Try again tomorrow."
        elif e.code == "QUOTA_EXCEEDED":
            used, most = details.get("used"), details.get("max")
            if used is not None and most is not None:
                text += f" ({used} of {most} used)"
            text += f"\nDelete traces you no longer need at {url}"
        elif e.code == "NOT_FOUND":
            text = "No such trace, or it belongs to another account."
        if e.request_id:
            text += f"\n(request id: {e.request_id})"
        return text
    if isinstance(e, TransportError) and e.outcome_unknown:
        return (
            f"{e}\nThe upload may still have been stored. "
            "Check with `vizcloud list` before uploading again."
        )
    if isinstance(e, FileNotFoundError) and e.filename:
        return f"No such file: {e.filename}"
    if isinstance(e, OSError) and e.strerror:
        return f"{e.strerror}: {e.filename}" if e.filename else e.strerror
    return str(e)


def _plain(text: str) -> str:
    """Text that is safe to print: no control characters or line breaks."""
    return "".join(
        " " if unicodedata.category(c) in _UNSAFE_CATEGORIES else c for c in text
    )


def _safe(text: str) -> str:
    """Like `_plain`, for a message of several lines.

    Messages carry text from the service and from files (error messages,
    ids, version strings), which must not be able to drive the terminal.
    """
    return "\n".join(_plain(line) for line in text.split("\n"))


def _ago(when: datetime | None) -> str:
    if when is None:
        return "-"
    seconds = (datetime.now(timezone.utc) - when).total_seconds()
    for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= size:
            n = int(seconds // size)
            if unit == "day" and n > 30:
                return when.strftime("%Y-%m-%d")
            return f"{n} {unit}{'' if n == 1 else 's'} ago"
    return "just now"


def _date(when: datetime | None) -> str:
    return when.strftime("%Y-%m-%d") if when else "-"


# ----------------------------------------------------------------------------
# Commands
# ----------------------------------------------------------------------------


def _auth_login(args: argparse.Namespace, console: _Console) -> int:
    url = default_url()
    if os.environ.get("VIZTRACER_TOKEN"):
        console.info(
            "Note: VIZTRACER_TOKEN is set and takes precedence over a saved token."
        )
    if args.with_token and not sys.stdin.isatty():
        token = sys.stdin.readline().strip()
    else:
        # Also with --with-token on a terminal: typing there would show it.
        if not sys.stdin.isatty():
            raise _Usage(
                "there is no terminal to type the token into.\n"
                "Pipe it in instead: vizcloud auth login --with-token < token.txt"
            )
        settings = f"{url}/settings"
        if not args.with_token:
            console.info(f"Create an access token at {settings} (under Access tokens).")
        if args.web:
            webbrowser.open(settings)
        try:
            with warnings.catch_warnings():
                # Never fall back to a prompt that shows the token.
                warnings.simplefilter("error", getpass.GetPassWarning)
                token = getpass.getpass("Paste the token: ").strip()
        except getpass.GetPassWarning:
            raise _Usage(
                "this terminal cannot hide what you type.\n"
                "Pipe the token in instead: vizcloud auth login --with-token"
            ) from None
    if not token.startswith(TOKEN_PREFIX):
        raise _Usage(
            f"that is not an access token; it should start with {TOKEN_PREFIX}"
        )
    account = VizCloud(token=token, url=url).me()
    if account.token is None:
        raise AuthenticationError(
            "UNAUTHORIZED", "The token was not accepted.", status=401
        )
    path = save_token(token, url)
    user = account.user or {}
    who = user.get("name") or user.get("email") or "your account"
    access = "read and write" if "traces:write" in account.token.scopes else "read only"
    console.info(f"Signed in to {url} as {_plain(str(who))}.")
    console.info(
        f'Token "{_plain(account.token.name)}" ({access}), '
        f"expires {_date(account.token.expires_at)}. Saved to {path}"
    )
    return 0


def _auth_logout(args: argparse.Namespace, console: _Console) -> int:
    url = default_url()
    if delete_token(url):
        console.info(f"Signed out of {url}. The saved token was removed.")
        console.info(
            f"The token itself still works until you delete it at {url}/settings"
        )
    else:
        console.info(f"There was no saved token for {url}.")
    if os.environ.get("VIZTRACER_TOKEN"):
        console.info("VIZTRACER_TOKEN is still set and will keep being used.")
    return 0


def _auth_status(args: argparse.Namespace, console: _Console) -> int:
    cloud = VizCloud()
    if cloud.token is None:
        console.error(
            f"not signed in to {cloud.url}.\nSign in with: vizcloud auth login"
        )
        return 1
    account = cloud.me()
    if account.token is None:
        raise AuthenticationError(
            "UNAUTHORIZED", "The token was not accepted.", status=401
        )
    source = {
        "environment": "the VIZTRACER_TOKEN variable",
        "file": "the saved sign-in",
    }.get(cloud.token_source or "", "an argument")
    if args.json:
        print(
            json.dumps(
                {"url": cloud.url, "tokenSource": cloud.token_source, **account.raw}
            )
        )
        return 0
    user, limits, usage = account.user or {}, account.limits, account.usage
    token = account.token
    access = "read and write" if "traces:write" in token.scopes else "read only"
    name = _plain(str(user.get("name") or ""))
    email = _plain(str(user.get("email") or ""))
    lines = [
        f"Signed in to {cloud.url}",
        f"  Account:  {name} <{email}> ({user.get('tier', '?')} plan)",
        f'  Token:    "{_plain(token.name)}" from {source}',
        f"  Access:   {access}",
        f"  Expires:  {_date(token.expires_at)}",
    ]
    if user.get("status") not in (None, "active"):
        lines.append(f"  Status:   {user.get('status')}")

    def usage_line(label: str, used: Any, most: Any, sizes: bool = False) -> None:
        if isinstance(used, int):
            show = _size if sizes else str
            limit = f" of {show(most)}" if isinstance(most, int) else ""
            lines.append(f"  {label} {show(used)}{limit}")

    usage_line("Traces:  ", usage.get("traceCount"), limits.get("maxStoredTraces"))
    usage_line("Storage: ", usage.get("usedBytes"), limits.get("maxTotalBytes"), True)
    usage_line(
        "Uploads: ", usage.get("dailyUploadsUsed"), limits.get("maxUploadsPerDay")
    )
    if lines[-1].startswith("  Uploads:"):
        lines[-1] += " today"
    print(_safe("\n".join(lines)))
    return 0


def _confirm_share(trace: Trace, args: argparse.Namespace, console: _Console) -> bool:
    if not trace.has_source_code or args.yes:
        return True
    question = (
        "This trace contains your source code, and a public link lets anyone "
        "who has it read that code.\n"
        "(Upload with --strip-source to leave the code out.)"
    )
    if not sys.stdin.isatty():
        console.error(
            f"{question}\nNot shared: pass --yes to confirm. "
            f"The trace was uploaded and is private: {trace.view_url}"
        )
        return False
    console.clear()
    print(question, file=sys.stderr)
    print("Create the public link? [y/N] ", end="", file=sys.stderr, flush=True)
    if sys.stdin.readline().strip().lower() in ("y", "yes"):
        return True
    console.info(f"Not shared. The trace stays private: {trace.view_url}")
    return False


def _upload(args: argparse.Namespace, console: _Console) -> int:
    if len(args.files) > 1:
        for flag, value in (("--title", args.title), ("--web", args.web)):
            if value:
                raise _Usage(f"{flag} can only be used with one file.")
    cloud = VizCloud()
    strip = args.strip_source or args.scrub
    anonymize = args.anonymize_paths or args.scrub
    results: list[dict[str, Any]] = []
    failed = False
    for path in args.files:
        entry: dict[str, Any] = {"file": path, "ok": False}
        results.append(entry)
        try:
            trace = cloud.upload(
                path,
                title=args.title,
                description=args.description,
                tags=args.tag,
                strip_source=strip,
                anonymize_paths=anonymize,
                progress=console.progress,
            )
        except ValueError as e:
            raise _Usage(str(e)) from None
        except (UnsupportedTraceError, LimitError, OSError, VizCloudError) as e:
            failed = True
            code = getattr(e, "code", type(e).__name__)
            entry["error"] = {"code": code, "message": str(e)}
            skipped = isinstance(e, UnsupportedTraceError)
            console.error(
                f"{'skipped ' if skipped else ''}{path}: {_explain(e, cloud.url)}"
            )
            stop = (
                isinstance(e, (AuthenticationError, TransportError))
                or (isinstance(e, APIError) and e.code in _STOP_CODES)
                or (isinstance(e, LimitError) and e.limit in _STOP_LIMITS)
            )
            if stop:
                for rest in args.files[len(results) :]:
                    error = {"code": "NotAttempted", "message": "Not attempted."}
                    results.append({"file": rest, "ok": False, "error": error})
                break
            continue
        console.info(f"Uploaded {path} as {trace.id} (private)")
        url = trace.view_url
        if args.share:
            if _confirm_share(trace, args, console):
                problem: VizCloudError | None = None
                state = "It is private"
                try:
                    trace = cloud.update(trace.id, visibility="unlisted_link")
                except VizCloudError as e:
                    problem = e
                    if isinstance(e, TransportError):
                        # The reply was lost, so the link may exist anyway.
                        try:
                            trace = cloud.get(trace.id)
                        except VizCloudError:
                            state = "It may or may not have a public link; check it"
                if trace.share_url:
                    url = trace.share_url
                    console.info(_UNSCRUBBED_NOTE)
                else:
                    if trace.visibility == "unlisted_link":
                        state = "It has a public link, which you can find"
                    if problem is None:
                        problem = TransportError("The service sent no share link.")
                    failed = True
                    entry["shareError"] = {
                        "code": getattr(problem, "code", type(problem).__name__),
                        "message": str(problem),
                    }
                    console.error(
                        f"{path} was uploaded, but sharing it failed: "
                        f"{_explain(problem, cloud.url)}\n"
                        f"{state} at {trace.view_url}. Do not upload it again."
                    )
            else:
                failed = failed or not sys.stdin.isatty()
        entry.update(ok=True, viewUrl=trace.view_url, shareUrl=trace.share_url)
        entry["trace"] = trace.raw
        if not args.json:
            console.clear()
            print(_plain(url), flush=True)
        if args.web:
            webbrowser.open(url)
    if args.json:
        console.clear()
        print(json.dumps(results))
    elif not failed and not args.share and len(results) == 1:
        last = results[-1]["trace"]["id"]
        console.info(f"Download it with: vizcloud download {last}")
        console.info("To get a public link next time, upload with --share.")
    return 1 if failed else 0


def _download(args: argparse.Namespace, console: _Console) -> int:
    cloud = VizCloud()
    output: Any = args.output
    try:
        if args.output == "-":
            if sys.stdout.isatty():
                raise _Usage(
                    "refusing to write a trace to the terminal.\n"
                    "Pipe it to another program, or redirect it to a file."
                )
            output = sys.stdout.buffer
        path = cloud.download(
            args.target,
            output,
            overwrite=args.force,
            decompress=True if args.decompress else None,
            progress=console.progress,
        )
    except ValueError as e:
        raise _Usage(str(e)) from None
    except FileExistsError as e:
        console.error(f"{e} Use --force to replace it, or -o to choose another name.")
        return 1
    console.clear()
    if path is not None:
        print(path)
        console.info("Open it with: vizviewer " + path)
    return 0


def _list(args: argparse.Namespace, console: _Console) -> int:
    cloud = VizCloud()
    if args.limit is not None and args.limit < 1:
        raise _Usage("--limit must be at least 1.")
    limit = None if args.all else (args.limit or 25)
    try:
        traces = list(
            cloud.list(
                query=args.search,
                tag=args.tag,
                visibility=args.visibility,
                sort=args.sort,
                # One extra, to know whether there are more to mention.
                limit=None if limit is None else limit + 1,
            )
        )
    except ValueError as e:
        raise _Usage(str(e)) from None
    more = limit is not None and len(traces) > limit
    traces = traces[:limit]
    if args.json:
        print(json.dumps([t.raw for t in traces]))
        return 0
    if not traces:
        console.info("No traces found.")
        return 0
    if not sys.stdout.isatty():
        for t in traces:
            created = t.created_at.isoformat() if t.created_at else ""
            fields = [t.id, _plain(t.title), str(t.compressed_bytes), created]
            fields += [t.visibility, ",".join(_plain(tag) for tag in t.tags)]
            print("\t".join(_plain(field) for field in fields))
        if more:
            console.info(
                f"Showing the first {limit}. Use --all or --limit to see more."
            )
        return 0
    rows = [("ID", "TITLE", "SIZE", "CREATED", "SHARED", "TAGS")]
    for t in traces:
        title = _plain(t.title)
        rows.append(
            (
                t.id,
                title if len(title) <= 40 else title[:39] + "…",
                _size(t.compressed_bytes),
                _ago(t.created_at),
                "link" if t.visibility == "unlisted_link" else "-",
                ", ".join(_plain(tag) for tag in t.tags),
            )
        )
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]) - 1)]
    for row in rows:
        cells = [cell.ljust(width) for cell, width in zip(row, widths)]
        print("  ".join([*cells, row[-1]]).rstrip())
    if more:
        console.info(f"Showing the first {limit}. Use --all or --limit to see more.")
    return 0


# ----------------------------------------------------------------------------
# Argument parsing
# ----------------------------------------------------------------------------

_DESCRIPTION = """\
usage: vizcloud <command> [options]

Store, share and fetch VizTracer traces on viztracer.dev.

Commands:
  auth login     Sign in with an access token
  auth logout    Forget the saved token
  auth status    Show who is signed in, and the account's usage
  upload         Upload trace files
  download       Download a trace by id or link
  list           List your traces

Run `vizcloud <command> --help` for the options of a command.

Examples:
  vizcloud auth login
  vizcloud upload result.json
  vizcloud upload result.json --scrub --share
  vizcloud download tr_0123456789abcdef
  vizcloud list --tag ci

Set VIZTRACER_TOKEN to sign in without a saved token, for example in CI."""


def _parser(prog: str, description: str, examples: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description=description,
        epilog="Examples:\n" + examples,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "-q", "--quiet", action="store_true", help="show only results and errors"
    )
    return parser


def _build(command: str) -> argparse.ArgumentParser:
    if command == "auth login":
        p = _parser(
            "vizcloud auth login",
            "Sign in to viztracer.dev with an access token.\n\n"
            "Create the token in the website settings, under Access tokens.\n"
            "It is saved in your user configuration folder.",
            "  vizcloud auth login\n"
            "  vizcloud auth login --web\n"
            "  vizcloud auth login --with-token < token.txt",
        )
        p.add_argument(
            "--with-token",
            action="store_true",
            help="read the token from standard input",
        )
        p.add_argument(
            "-w",
            "--web",
            action="store_true",
            help="open the settings page in a browser",
        )
    elif command == "auth logout":
        p = _parser(
            "vizcloud auth logout",
            "Forget the saved access token.\n\n"
            "The token is not revoked: delete it in the website settings for that.",
            "  vizcloud auth logout",
        )
    elif command == "auth status":
        p = _parser(
            "vizcloud auth status",
            "Show who is signed in, the token in use, and the account's usage.\n"
            "Exits with status 1 when not signed in.",
            "  vizcloud auth status\n  vizcloud auth status --json",
        )
        p.add_argument("--json", action="store_true", help="print JSON")
    elif command == "upload":
        p = _parser(
            "vizcloud upload",
            "Upload trace files written by VizTracer 2.0.0 or newer.\n\n"
            "Each trace is private until shared. The address of each uploaded\n"
            "trace is printed, one per line; older or invalid files are skipped.",
            "  vizcloud upload result.json\n"
            '  vizcloud upload result.json -t "Slow import" --tag ci,nightly\n'
            "  vizcloud upload result.json --scrub --share\n"
            "  vizcloud upload runs/*.json.gz --json",
        )
        p.add_argument(
            "files", nargs="+", metavar="FILE", help="a .json or .json.gz report"
        )
        p.add_argument("-t", "--title", help="title (default: the file name)")
        p.add_argument("-d", "--description", default="", help="description")
        p.add_argument(
            "--tag",
            action="append",
            default=[],
            metavar="TAG",
            help="a tag; repeat it or separate tags with commas",
        )
        p.add_argument(
            "--strip-source",
            action="store_true",
            help="leave the source code stored in the report out of the upload",
        )
        p.add_argument(
            "--anonymize-paths",
            action="store_true",
            help="replace home, project and library folders in paths with short names",
        )
        p.add_argument(
            "--scrub",
            action="store_true",
            help="both --strip-source and --anonymize-paths",
        )
        p.add_argument(
            "--share",
            action="store_true",
            help="create a public link and print it instead of the private address",
        )
        p.add_argument(
            "-y",
            "--yes",
            action="store_true",
            help="do not ask before sharing source code",
        )
        p.add_argument(
            "-w", "--web", action="store_true", help="open the trace in a browser"
        )
        p.add_argument("--json", action="store_true", help="print JSON")
    elif command == "download":
        p = _parser(
            "vizcloud download",
            "Download a trace.\n\n"
            "TARGET is the id of one of your traces, its page address, or a\n"
            "share link (which needs no sign-in). The file is saved as\n"
            "<id>.json.gz in the current folder unless -o says otherwise.",
            "  vizcloud download tr_0123456789abcdef\n"
            "  vizcloud download https://viztracer.dev/s/<token> -o shared.json\n"
            "  vizcloud download tr_0123456789abcdef -o - --decompress | jq .metadata",
        )
        p.add_argument("target", metavar="TARGET", help="a trace id or link")
        p.add_argument(
            "-o",
            "--output",
            metavar="PATH",
            help="file or folder to write to; - for standard output. "
            "A name ending in .json is written decompressed",
        )
        p.add_argument(
            "--decompress", action="store_true", help="write JSON instead of gzip"
        )
        p.add_argument(
            "-f", "--force", action="store_true", help="replace an existing file"
        )
    elif command == "list":
        p = _parser(
            "vizcloud list",
            "List your traces, newest first.\n\n"
            "Prints a table on a terminal and tab-separated values otherwise:\n"
            "id, title, size in bytes, creation time, visibility, tags.",
            "  vizcloud list\n"
            "  vizcloud list --search import --tag ci\n"
            "  vizcloud list --all --json",
        )
        p.add_argument(
            "-L", "--limit", type=int, metavar="N", help="how many to show (default 25)"
        )
        p.add_argument("--all", action="store_true", help="show every trace")
        p.add_argument(
            "-S", "--search", metavar="TEXT", help="only traces matching TEXT"
        )
        p.add_argument("--tag", metavar="TAG", help="only traces with this tag")
        p.add_argument(
            "--visibility",
            choices=VISIBILITIES,
            help="only private or only shared traces",
        )
        p.add_argument("--sort", choices=SORTS, default="created_desc", help="order")
        p.add_argument("--json", action="store_true", help="print JSON")
    else:  # pragma: no cover
        raise AssertionError(command)
    return p


_COMMANDS = {
    "auth login": _auth_login,
    "auth logout": _auth_logout,
    "auth status": _auth_status,
    "upload": _upload,
    "download": _download,
    "list": _list,
}
_ALIASES = {"ls": "list"}
_AUTH_USAGE = """\
usage: vizcloud auth <login|logout|status>

  login     Sign in with an access token
  logout    Forget the saved token
  status    Show who is signed in, and the account's usage"""


def _unknown(what: str, word: str, choices: list[str]) -> str:
    close = difflib.get_close_matches(word, choices, n=1)
    hint = f" Did you mean `{close[0]}`?" if close else ""
    return f"unknown {what} `{word}`.{hint}\nRun `vizcloud --help` for the list of commands."


def _run(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(_DESCRIPTION)
        return 0
    if argv[0] in ("--version", "-V"):
        print(f"vizcloud {__version__}")
        return 0
    command = _ALIASES.get(argv[0], argv[0])
    rest = argv[1:]
    if command == "auth":
        if not rest or rest[0] in ("-h", "--help"):
            print(_AUTH_USAGE)
            return 0
        if f"auth {rest[0]}" not in _COMMANDS:
            raise _Usage(_unknown("command", f"auth {rest[0]}", list(_COMMANDS)))
        command, rest = f"auth {rest[0]}", rest[1:]
    elif command not in _COMMANDS:
        choices = ["auth", "upload", "download", "list"]
        raise _Usage(_unknown("command", argv[0], choices))
    args = _build(command).parse_args(rest)
    console = _Console(args.quiet)
    try:
        return _COMMANDS[command](args, console)
    except _Usage:
        raise
    except (VizCloudError, OSError) as e:
        if isinstance(e, BrokenPipeError):
            raise
        console.error(_explain(e, default_url()))
        return 1
    finally:
        console.clear()


def cloud_main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        # A title the console's code page cannot show must not be an error.
        with contextlib.suppress(AttributeError, ValueError, OSError):
            if stream.encoding.lower().replace("-", "") != "utf8":
                stream.reconfigure(errors="backslashreplace")  # type: ignore[union-attr]
    try:
        return _run(sys.argv[1:] if argv is None else argv)
    except (_Usage, ValueError) as e:  # ValueError: a malformed VIZTRACER_URL.
        print(_safe(f"vizcloud: {e}"), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nvizcloud: interrupted", file=sys.stderr)
        return 130
    except BrokenPipeError:
        # The reader went away (`vizcloud list | head`); that is not an error.
        # Point stdout elsewhere so that the exit does not fail on it again.
        with contextlib.suppress(AttributeError, ValueError, OSError):
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 0


if __name__ == "__main__":
    sys.exit(cloud_main())
