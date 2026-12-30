# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

import gzip
import io
import itertools
import os
import re
import urllib.parse
import zlib
from collections.abc import Iterable, Iterator
from typing import IO, Any, Literal

from ..util import format_size, replace_file
from .auth import DEFAULT_URL, DeviceLogin, load_token, normalize_url
from .errors import (
    AuthenticationError,
    DownloadError,
    TransportError,
    UnsupportedTraceError,
)
from .models import Account, Trace, TraceFields
from .report import Report
from .transport import ProgressCallback, Transport, expect_fields

SORTS = ("created_desc", "created_asc", "size_desc")
# The most a download writes, compressed or not. No trace is larger: this is
# the ceiling of viztracer.dev for a decompressed trace. The service does not
# decompress an upload to check, so a crafted file can expand without end.
MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024


class VizCloud:
    """A client for viztracer.dev.

    `token` is an access token. Left as None, it is taken from the
    ``VIZTRACER_TOKEN`` environment variable, then from the file written by
    `save_token` (``vizcloud auth login``). Pass False to never look for one.

    `url` is the service address. A token passed here is only ever sent to
    viztracer.dev unless `url` is passed too; the ``VIZTRACER_URL`` variable
    applies only to tokens found through the lookup above.
    """

    def __init__(
        self,
        token: str | Literal[False] | None = None,
        url: str | None = None,
        timeout: float = 60,
    ) -> None:
        if url is None and token:
            url = DEFAULT_URL
        self.url = normalize_url(url)
        if token == "":
            raise ValueError("The token is empty; pass False to use none.")
        self.token: str | None = token or None
        self.token_source: str | None = "argument" if token else None
        if token is None:
            if env_token := os.environ.get("VIZTRACER_TOKEN"):
                self.token, self.token_source = env_token, "environment"
            elif saved_token := load_token(self.url):
                self.token, self.token_source = saved_token, "file"
        if self.token is not None and not re.fullmatch(r"[!-~]+", self.token):
            # Found here, because http.client would put the token in its error.
            raise ValueError("The token contains characters a token cannot have.")
        self._transport = Transport(self.url, self.token, timeout)

    # ---- account -------------------------------------------------------------

    def device_login(self, name: str = "VizTracer CLI") -> DeviceLogin:
        """Start a sign-in that the user approves in a browser.

        No token is needed. `name` is what the new token is called in the
        website settings, up to 64 characters.
        """
        return DeviceLogin(self._transport, name)

    def me(self) -> Account:
        """The account behind the token, with its limits and current usage.

        Without a token this still answers, with `user` and `token` None.
        """
        reply = self._transport.request("GET", "/me", auth=self.token is not None)
        return Account._from_reply(reply)

    # ---- upload and download -------------------------------------------------

    def upload(
        self,
        path: str | os.PathLike[str],
        *,
        title: str | None = None,
        description: str = "",
        tags: Iterable[str] = (),
        strip_source: bool = False,
        anonymize_paths: bool = False,
        progress: ProgressCallback | None = None,
    ) -> Trace:
        """Upload a report written by VizTracer 2.0.0 or newer.

        The file may be JSON or gzipped JSON. The new trace is private; make
        it public with ``update(trace.id, visibility="unlisted_link")``.

        `strip_source` and `anonymize_paths` scrub the report first, as
        `scrub_trace` does. `progress` is called as ``progress(phase, done,
        total)`` with the phases ``reading``, ``scrubbing``, ``compressing``
        and ``uploading``; `total` may be None.

        An upload is never retried. If it fails with a `TransportError` whose
        `outcome_unknown` is True, check `list()` before uploading again.
        """
        path = os.fspath(path)
        if title is None:
            name = re.sub(r"\.json(\.gz)?$", "", os.path.basename(path), flags=re.I)
            title = TraceFields.shorten_title(name) or "trace"
        meta = TraceFields.check(
            {"title": title, "description": description, "tags": tags}
        )
        progress = progress or (lambda phase, done, total: None)

        account = self._writable_account()
        progress("reading", 0, None)
        scrub = strip_source or anonymize_paths
        try:
            report = Report.read(path)
            if scrub:
                progress("scrubbing", 0, None)
                report = report.scrub(strip_source, anonymize_paths)
            meta["summary"] = report.summary()
        except (AttributeError, LookupError, TypeError, ValueError) as e:
            raise UnsupportedTraceError(
                f"The report is not in the form VizTracer writes: {e!r}"
            ) from None
        meta["hasSourceCode"] = bool(report.files)
        meta["isScrubbed"] = scrub
        progress("compressing", 0, None)
        account._check_upload(len(report.raw), len(report.compressed))
        reply = self._transport.upload(report.compressed, meta, progress)
        try:
            return self._trace(reply)
        except TransportError as e:
            e.outcome_unknown = True
            raise

    def _writable_account(self) -> Account:
        """The account, checked first because the service refuses an upload
        without reading it, which would look like a broken connection."""
        account = Account._from_reply(self._transport.request("GET", "/me"))
        if account.token and "traces:write" not in account.token.scopes:
            raise AuthenticationError(
                "FORBIDDEN",
                "This access token is read-only; uploading needs read and write.",
                details={"requiredScope": "traces:write"},
            )
        return account

    def download(
        self,
        target: str,
        output: str | os.PathLike[str] | IO[bytes] | None = None,
        *,
        overwrite: bool = False,
        decompress: bool | None = None,
        progress: ProgressCallback | None = None,
    ) -> str | None:
        """Download a trace; return the path written.

        `target` is the id of one of your traces, its page address
        (``.../t/<id>``), or a share link (``.../s/<token>``), which needs no
        token.

        `output` is a file path, a folder, or a binary file object (then None
        is returned). Left out, the file is ``<trace id>.json.gz`` in the
        current folder. An existing file is kept unless `overwrite` is True.

        The file is gzip as stored. `decompress` writes JSON instead; by
        default that happens when the output path ends in ``.json``.

        A share link can come from anyone, so at most 512 MiB is written,
        which is more than any trace takes. Past that, `DownloadError` is
        raised and no file is left; a file object has by then received the
        first 512 MiB.
        """
        trace_id, url = self._find_download(target)
        if output is not None and not isinstance(output, (str, os.PathLike)):
            self._fetch(url, output, bool(decompress), progress)
            return None

        dest = os.fspath(output or "")
        if not dest or os.path.isdir(dest):
            # Never named after the title: for a shared trace, someone else
            # wrote it.
            suffix = ".json" if decompress else ".json.gz"
            dest = os.path.join(dest, trace_id + suffix)
        if decompress is None:
            decompress = dest.lower().endswith(".json")
        if os.path.lexists(dest):
            if not overwrite:
                raise FileExistsError(f"{dest} already exists.")
            if not os.path.isfile(dest):
                raise ValueError(f"{dest} is not a regular file.")
        folder = os.path.dirname(dest) or "."
        if not os.path.isdir(folder):
            raise FileNotFoundError(f"The folder {folder} does not exist.")
        with replace_file(dest) as f:
            self._fetch(url, f, decompress, progress)
            if not overwrite:
                # Claims the name, in case a file was made there meanwhile.
                open(dest, "x").close()
        return dest

    @expect_fields()
    def _find_download(self, target: str) -> tuple[str, str]:
        """The trace id and download address of a trace id or link."""
        link = re.fullmatch(
            rf"{re.escape(self.url)}/(t|s)/([\w-]+)/?(?:[?#].*)?", target.strip(), re.A
        )
        if link is not None and link[1] == "s":
            # A share link is public: never send the token with it.
            reply = self._transport.request("GET", f"/share/{link[2]}", auth=False)
            trace_id = reply["trace"]["id"]
            self._trace_path(trace_id)  # It becomes a file name.
        elif link is None and "/" in target:
            raise ValueError(
                f"{target!r} is not a trace link: expected {self.url}/t/<id> "
                f"or {self.url}/s/<token>."
            )
        else:
            trace_id = link[2] if link else target.strip()
            path = self._trace_path(trace_id)
            reply = self._transport.request("POST", f"{path}/ticket")
        return trace_id, reply["downloadUrl"]

    def _fetch(
        self,
        url: str,
        sink: IO[bytes],
        decompress: bool,
        progress: ProgressCallback | None,
    ) -> None:
        with self._transport.download(url, progress) as stream:
            if stream.peek(2)[:2] != b"\x1f\x8b":
                raise DownloadError("The downloaded file is not a trace.")
            source: io.BufferedIOBase = stream
            if decompress:
                # Every member of the file is read, so each one counts.
                source = gzip.GzipFile(fileobj=stream)
            written = 0
            try:
                while chunk := source.read(64 * 1024):
                    written += len(chunk)
                    if written > MAX_DOWNLOAD_BYTES:
                        raise DownloadError(
                            "The download was stopped: the trace is larger than "
                            f"{format_size(MAX_DOWNLOAD_BYTES)}, which is more "
                            "than viztracer.dev accepts."
                        )
                    sink.write(chunk)
            except (gzip.BadGzipFile, EOFError, zlib.error):
                raise DownloadError("The downloaded file is damaged.") from None

    # ---- list and manage -----------------------------------------------------

    def list(
        self,
        *,
        query: str | None = None,
        tag: str | None = None,
        visibility: str | None = None,
        sort: str = "created_desc",
        limit: int | None = None,
    ) -> Iterator[Trace]:
        """Iterate over your traces, fetching more as needed.

        `limit` is the most traces to return in total; None means all.
        `sort` is ``created_desc``, ``created_asc`` or ``size_desc``.
        """
        if sort not in SORTS:
            raise ValueError(f"sort must be one of {', '.join(SORTS)}.")
        if limit is not None and limit < 0:
            raise ValueError("limit cannot be negative.")
        # 50 is the most the service returns at once.
        params: dict[str, Any] = {"sort": sort, "limit": min(limit or 50, 50)}
        if query:
            params["q"] = query
        if tag:
            params["tag"] = tag
        if visibility is not None:
            params.update(TraceFields.check({"visibility": visibility}))
        return itertools.islice(self._pages(params), limit)

    def _pages(self, params: dict[str, Any]) -> Iterator[Trace]:
        while True:
            page = self._transport.request(
                "GET", f"/traces?{urllib.parse.urlencode(params)}"
            )
            with expect_fields():
                records, params["cursor"] = page["items"], page["nextCursor"]
            for record in records:
                yield Trace._from_reply(record, self.url)
            if params["cursor"] is None:
                return

    def get(self, trace_id: str) -> Trace:
        """One of your traces, by id."""
        return self._trace(self._transport.request("GET", self._trace_path(trace_id)))

    def update(
        self,
        trace_id: str,
        *,
        title: str | None = None,
        description: str | None = None,
        tags: Iterable[str] | None = None,
        visibility: str | None = None,
        extend_expiry: bool = False,
    ) -> Trace:
        """Change a trace; None leaves a field as it is.

        ``visibility="unlisted_link"`` makes `share_url` a public link: anyone
        who has it can view and download the trace. ``"private"`` removes it.
        ``extend_expiry=True`` restarts the retention period.
        """
        fields = {
            "title": title,
            "description": description,
            "tags": tags,
            "visibility": visibility,
            "extendExpiry": extend_expiry or None,
        }
        fields = {name: value for name, value in fields.items() if value is not None}
        if not fields:
            raise ValueError("Nothing to update: pass at least one field.")
        return self._trace(
            self._transport.request(
                "PATCH",
                self._trace_path(trace_id),
                json_body=TraceFields.check(fields),
            )
        )

    def delete(self, trace_id: str) -> None:
        """Delete a trace permanently."""
        self._transport.request("DELETE", self._trace_path(trace_id))

    def rotate_share_link(self, trace_id: str) -> str:
        """Replace the public link of a shared trace; the old one stops working."""
        path = f"{self._trace_path(trace_id)}/share/rotate"
        return self._transport.request("POST", path)["shareUrl"]

    def _trace(self, reply: dict[str, Any]) -> Trace:
        return Trace._from_reply(reply.get("trace"), self.url)

    @staticmethod
    def _trace_path(trace_id: str) -> str:
        if not re.fullmatch(r"tr_[\w-]+", trace_id, re.A):
            raise ValueError(f"{trace_id!r} is not a trace id (it looks like tr_...).")
        return f"/traces/{trace_id}"
