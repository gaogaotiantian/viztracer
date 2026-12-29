# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

import base64
import contextlib
import hashlib
import http.client
import io
import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from typing import Any

from .. import __version__
from .errors import (
    APIError,
    AuthenticationError,
    DownloadError,
    TransportError,
    VizCloudError,
)

ProgressCallback = Callable[[str, int, int | None], None]


class ProgressReader(io.RawIOBase):
    """A readable stream that reports how much of it has been read."""

    def __init__(
        self,
        stream: io.BytesIO | http.client.HTTPResponse,
        phase: str,
        total: int | None,
        progress: ProgressCallback | None,
    ) -> None:
        self.stream = stream
        self.phase = phase
        self.total = total
        self.done = 0
        self.progress = progress

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        size = self.stream.readinto(buffer)
        self.done += size
        if self.progress is not None:
            self.progress(self.phase, self.done, self.total)
        return size

    def close(self) -> None:
        self.stream.close()
        super().close()


class DownloadReader(ProgressReader):
    """The body of a download. Reading raises TransportError if it breaks off."""

    def __init__(
        self, response: http.client.HTTPResponse, progress: ProgressCallback | None
    ) -> None:
        super().__init__(response, "downloading", response.length, progress)

    def readinto(self, buffer: Any) -> int:
        try:
            size = super().readinto(buffer)
        except (OSError, http.client.HTTPException) as e:
            raise TransportError(f"The download failed: {e}") from None
        if not size and self.total is not None and self.done < self.total:
            raise TransportError("The download stopped before the end of the file.")
        return size


@contextlib.contextmanager
def expect_fields() -> Iterator[None]:
    """Raise TransportError if a reply lacks a field that is read in the block."""
    try:
        yield
    except (LookupError, TypeError) as e:
        raise TransportError(f"The service sent an unusable reply: {e!r}") from None


class Transport:
    """HTTP access to one viztracer.dev address.

    The token is only ever sent to `url`: redirects are not followed, and
    download addresses, which are on another host, are fetched without it.
    """

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args: Any, **kwargs: Any) -> None:
            return None

    def __init__(self, url: str, token: str | None, timeout: float) -> None:
        self.url = url
        self.token = token
        self.timeout = timeout
        self._opener = urllib.request.build_opener(self._NoRedirect)
        self._opener.addheaders = [("User-Agent", f"viztracer/{__version__}")]

    def request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        auth: bool = True,
    ) -> dict[str, Any]:
        """Call an API route and return its JSON reply ({} for 204)."""
        request = self._api_request(method, path, auth)
        if json_body is not None:
            request.data = json.dumps(json_body).encode()
            request.add_header("Content-Type", "application/json")
        return self._send(request)

    def upload(
        self, body: bytes, meta: dict[str, Any], progress: ProgressCallback | None
    ) -> dict[str, Any]:
        """Send a gzipped trace that `meta` describes."""
        request = self._api_request("PUT", "/uploads", auth=True)
        request.data = ProgressReader(
            io.BytesIO(body), "uploading", len(body), progress
        )
        encoded_meta = base64.urlsafe_b64encode(json.dumps(meta).encode())
        request.add_header("Content-Type", "application/gzip")
        request.add_header("Content-Length", str(len(body)))
        request.add_header("X-Trace-Sha256", hashlib.sha256(body).hexdigest())
        request.add_header("X-Trace-Meta", encoded_meta.rstrip(b"=").decode())
        return self._send(request, is_upload=True)

    def download(
        self, url: str, progress: ProgressCallback | None
    ) -> io.BufferedReader:
        """Open a download address."""
        # http only when the service itself runs on this machine.
        schemes = ("https", urllib.parse.urlsplit(self.url).scheme)
        if urllib.parse.urlsplit(url).scheme not in schemes:
            raise TransportError("The service sent an unusable download address.")
        try:
            response = self._opener.open(url, timeout=self.timeout)
        except urllib.error.HTTPError as e:
            e.close()
            raise DownloadError(
                "The trace file no longer exists."
                if e.code == 404
                else f"The file server refused the download (HTTP {e.code}).",
                status=e.code,
            ) from None
        except (OSError, http.client.HTTPException) as e:
            raise TransportError(f"The download failed: {e}") from None
        return io.BufferedReader(DownloadReader(response, progress), 64 * 1024)

    def _api_request(
        self, method: str, path: str, auth: bool
    ) -> urllib.request.Request:
        request = urllib.request.Request(f"{self.url}/api/v1{path}", method=method)
        if auth:
            if self.token is None:
                raise AuthenticationError(
                    "UNAUTHORIZED",
                    "No access token: set VIZTRACER_TOKEN "
                    "or sign in with `vizcloud auth login`.",
                )
            request.add_header("Authorization", f"Bearer {self.token}")
        return request

    def _send(
        self, request: urllib.request.Request, is_upload: bool = False
    ) -> dict[str, Any]:
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                reply = {} if response.status == 204 else json.load(response)
        except urllib.error.HTTPError as e:
            with e:
                raise self._error(e, is_upload) from None
        except (OSError, http.client.HTTPException) as e:
            raise TransportError(
                f"Could not reach {self.url}: {getattr(e, 'reason', e)}",
                outcome_unknown=is_upload,
            ) from None
        except ValueError:
            reply = None
        if not isinstance(reply, dict):
            raise TransportError(
                f"{self.url} sent a reply that is not the expected JSON.",
                outcome_unknown=is_upload,
            )
        return reply

    def _error(self, e: urllib.error.HTTPError, is_upload: bool) -> VizCloudError:
        try:
            error = json.loads(e.read())["error"]
            code, message = error["code"], error["message"]
        except (OSError, http.client.HTTPException, ValueError, LookupError, TypeError):
            # Not from the service itself. A gateway can time out after the
            # service has stored the upload.
            return TransportError(
                f"{self.url} answered with HTTP {e.code}.",
                outcome_unknown=is_upload and e.code >= 500,
            )
        if is_upload and e.code >= 500 and code != "GUARDRAIL_ACTIVE":
            # It can fail after storing the upload, too.
            return TransportError(f"{self.url}: {message}", outcome_unknown=True)
        details = error.get("details") or {}
        retry_after = e.headers.get("Retry-After", "")
        is_auth = e.code == 401 or "requiredScope" in details
        return (AuthenticationError if is_auth else APIError)(
            code,
            message,
            status=e.code,
            details=details,
            request_id=error.get("requestId"),
            retry_after=int(retry_after) if retry_after.isdecimal() else None,
        )
