# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

import base64
import contextlib
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import tempfile
import urllib.parse
import zlib
from collections.abc import Iterable, Iterator
from typing import IO, Any, Literal, cast

from .auth import DEFAULT_URL, DeviceLogin, default_url, load_token, normalize_url
from .errors import (
    AuthenticationError,
    DownloadError,
    TransportError,
    UnsupportedTraceError,
)
from .models import Account, Trace, TraceFields
from .report import Report
from .transport import ProgressCallback, ProgressReader, Transport

SORTS = ("created_desc", "created_asc", "size_desc")
PAGE_SIZE = 50
_UNSET: Any = object()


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
        if url is not None:
            self.url = normalize_url(url)
        else:
            self.url = DEFAULT_URL if token else default_url()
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

        def enter(phase: str) -> None:
            if progress is not None:
                progress(phase, 0, None)

        account = self._writable_account()
        enter("reading")
        report = Report.read(path)
        scrub = strip_source or anonymize_paths
        try:
            if scrub:
                enter("scrubbing")
                report = report.scrub(strip_source, anonymize_paths)
            meta["summary"] = report.summary()
        except (AttributeError, LookupError, TypeError, ValueError) as e:
            raise UnsupportedTraceError(
                f"The report is not in the form VizTracer writes: {e!r}"
            ) from None
        meta["hasSourceCode"] = bool(report.files)
        meta["isScrubbed"] = scrub
        enter("compressing")
        body = report.compressed()
        account._check_upload(len(report.raw()), len(body))

        encoded_meta = base64.urlsafe_b64encode(json.dumps(meta).encode())
        reply = self._transport.upload(
            "/uploads",
            ProgressReader(io.BytesIO(body), "uploading", len(body), progress),
            {
                "Content-Type": "application/gzip",
                "Content-Length": str(len(body)),
                "X-Trace-Sha256": hashlib.sha256(body).hexdigest(),
                "X-Trace-Meta": encoded_meta.rstrip(b"=").decode(),
            },
        )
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
        """
        trace_id, url = self._find_download(target)
        if output is not None and hasattr(output, "write"):
            sink = cast(IO[bytes], output)
            self._fetch(url, sink, bool(decompress), progress)
            return None

        dest = os.fspath(cast("str | os.PathLike[str]", output or ""))
        if not dest or os.path.isdir(dest):
            # Never named after the title: for a shared trace, someone else
            # wrote it.
            suffix = ".json" if decompress else ".json.gz"
            dest = os.path.join(dest, trace_id + suffix)
        if decompress is None:
            decompress = dest.lower().endswith(".json")
        if not overwrite:
            # Claims the name, so that a file made meanwhile is not replaced.
            try:
                open(dest, "x").close()
            except FileExistsError:
                raise FileExistsError(f"{dest} already exists.") from None
        tmp = None
        try:
            fd, tmp = tempfile.mkstemp(
                dir=os.path.dirname(dest) or ".", prefix=".vizcloud-"
            )
            with os.fdopen(fd, "wb") as f:
                self._fetch(url, f, decompress, progress)
            os.replace(tmp, dest)
        except BaseException:
            # A failed or interrupted download leaves nothing behind.
            for path in (tmp, None if overwrite else dest):
                if path is not None:
                    with contextlib.suppress(OSError):
                        os.unlink(path)
            raise
        return dest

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
            if not decompress:
                shutil.copyfileobj(stream, sink)
                return
            try:
                with gzip.GzipFile(fileobj=cast(IO[bytes], stream)) as f:
                    shutil.copyfileobj(f, sink)
            except (gzip.BadGzipFile, EOFError, zlib.error):
                raise DownloadError("The downloaded file is not valid gzip.") from None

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
        params: dict[str, Any] = {"sort": sort}
        if query:
            params["q"] = query
        if tag:
            params["tag"] = tag
        if visibility is not None:
            params.update(TraceFields.check({"visibility": visibility}))
        return self._pages(params, limit)

    def _pages(self, params: dict[str, Any], limit: int | None) -> Iterator[Trace]:
        while limit is None or limit > 0:
            params["limit"] = PAGE_SIZE if limit is None else min(PAGE_SIZE, limit)
            page = self._transport.request(
                "GET", f"/traces?{urllib.parse.urlencode(params)}"
            )
            for record in page["items"]:
                yield Trace._from_reply(record, self.url)
            if limit is not None:
                limit -= len(page["items"])
            if page["nextCursor"] is None:
                return
            params["cursor"] = page["nextCursor"]

    def get(self, trace_id: str) -> Trace:
        """One of your traces, by id."""
        return self._trace(self._transport.request("GET", self._trace_path(trace_id)))

    def update(
        self,
        trace_id: str,
        *,
        title: str = _UNSET,
        description: str = _UNSET,
        tags: Iterable[str] = _UNSET,
        visibility: str = _UNSET,
        extend_expiry: bool = _UNSET,
    ) -> Trace:
        """Change a trace; arguments left out stay as they are.

        ``visibility="unlisted_link"`` makes `share_url` a public link: anyone
        who has it can view and download the trace. ``"private"`` removes it.
        ``extend_expiry=True`` restarts the retention period.
        """
        fields = {
            "title": title,
            "description": description,
            "tags": tags,
            "visibility": visibility,
            "extendExpiry": extend_expiry,
        }
        fields = {name: value for name, value in fields.items() if value is not _UNSET}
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
