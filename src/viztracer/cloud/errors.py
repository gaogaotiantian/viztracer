# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

from typing import Any


class VizCloudError(Exception):
    """Base class of every error `viztracer.cloud` raises on purpose."""


class APIError(VizCloudError):
    """viztracer.dev refused a request.

    ``code`` is the service's error code, such as ``QUOTA_EXCEEDED``.
    ``status`` and ``request_id`` are None when no HTTP error was involved.
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status: int | None = None,
        details: dict[str, Any] | None = None,
        request_id: str | None = None,
        retry_after: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.details = details or {}
        self.request_id = request_id
        self.retry_after = retry_after


class AuthenticationError(APIError):
    """There is no usable token: none was given, it was rejected, it lacks a
    scope, or a device login was not approved."""


class LimitError(VizCloudError):
    """The upload would exceed an account limit; found before sending it."""

    def __init__(self, message: str, *, limit: str, value: int, maximum: int) -> None:
        super().__init__(message)
        self.limit = limit
        self.value = value
        self.maximum = maximum


class TransportError(VizCloudError):
    """The service could not be reached or gave an unusable reply.

    ``outcome_unknown`` is True when an upload may have been stored anyway;
    list the traces before uploading again.
    """

    def __init__(self, message: str, *, outcome_unknown: bool = False) -> None:
        super().__init__(message)
        self.outcome_unknown = outcome_unknown


class DownloadError(VizCloudError):
    """The file server refused a download, or the file is damaged or too large."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class UnsupportedTraceError(VizCloudError):
    """The file is not a report from VizTracer 2.0.0 or newer."""
