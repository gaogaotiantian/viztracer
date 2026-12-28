# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

"""Upload, download and manage traces on viztracer.dev.

Everything the ``vizcloud`` command does goes through this module, so the same
work can be done from Python::

    from viztracer.cloud import VizCloud

    trace = VizCloud(token="vt_pat_...").upload("result.json", strip_source=True)
    print(trace.view_url)

Nothing here prints, prompts or exits; functions return values and raise.
"""

import base64
import contextlib
import dataclasses
import gzip
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zlib
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import IO, Any, Literal, cast

from . import __version__

__all__ = [
    "DEFAULT_URL",
    "APIError",
    "Account",
    "AuthenticationError",
    "DownloadError",
    "LimitError",
    "TokenInfo",
    "Trace",
    "TransportError",
    "UnsupportedTraceError",
    "VizCloud",
    "VizCloudError",
    "default_url",
    "delete_token",
    "load_token",
    "save_token",
    "scrub_trace",
]

DEFAULT_URL = "https://viztracer.dev"
TOKEN_PREFIX = "vt_pat_"
MIN_VERSION = (2, 0, 0)
# The service never accepts a trace larger than this once decompressed.
MAX_DECOMPRESSED_BYTES = 512 * 1024 * 1024

MAX_TITLE = 120
MAX_DESCRIPTION = 500
MAX_TAGS = 10
MAX_TAG = 24
MAX_QUERY = 100
PAGE_SIZE = 50
SORTS = ("created_desc", "created_asc", "size_desc")
VISIBILITIES = ("private", "unlisted_link")

ProgressCallback = Callable[[str, int, "int | None"], None]

_TRACE_ID = re.compile(r"tr_[0-9A-Za-z_-]{10,32}")
_SHARE_TOKEN = re.compile(r"[A-Za-z0-9_-]{16,64}")
_SUMMARY_VERSION = re.compile(r"[0-9a-zA-Z._+-]{1,32}", re.ASCII)
_LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")
_CHUNK = 64 * 1024
_UNSET: Any = object()


# ----------------------------------------------------------------------------
# Errors
# ----------------------------------------------------------------------------


class VizCloudError(Exception):
    """Base class of every error this module raises on purpose."""


class APIError(VizCloudError):
    """viztracer.dev refused a request.

    ``code`` is the service's error code, such as ``QUOTA_EXCEEDED``.
    ``status`` and ``request_id`` are None when the problem was found locally.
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
    """There is no token, or the token is rejected or lacks a scope."""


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
    """The file server refused a download."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class UnsupportedTraceError(VizCloudError):
    """The file is not a report from VizTracer 2.0.0 or newer."""


# ----------------------------------------------------------------------------
# Text rules shared with the website
# ----------------------------------------------------------------------------

# String.prototype.trim() in JavaScript, which is what the service applies.
_JS_SPACE = (
    "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007"
    "\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
)


def _trim(text: str) -> str:
    return text.strip(_JS_SPACE)


def _utf16_len(text: str) -> int:
    """Length as JavaScript counts it, which is how the service limits text."""
    return len(text) + sum(1 for c in text if ord(c) > 0xFFFF)


def _utf16_cut(text: str, limit: int) -> str:
    """Cut to at most `limit` UTF-16 units without splitting a character."""
    used = 0
    for i, c in enumerate(text):
        used += 2 if ord(c) > 0xFFFF else 1
        if used > limit:
            return text[:i]
    return text


def _default_title(path: str) -> str:
    name = re.sub(r"\.json(\.gz)?$", "", os.path.basename(path), flags=re.I)
    return _utf16_cut(_trim(name) or "trace", MAX_TITLE)


def _check_title(title: str) -> str:
    if not isinstance(title, str):
        raise ValueError("The title must be a string.")
    title = _trim(title)
    if not title:
        raise ValueError("The title cannot be empty.")
    if _utf16_len(title) > MAX_TITLE:
        raise ValueError(
            f"The title can have at most {MAX_TITLE} characters. "
            f"This one has {_utf16_len(title)}."
        )
    return title


def _check_description(description: str) -> str:
    if not isinstance(description, str):
        raise ValueError("The description must be a string.")
    description = _trim(description)
    if _utf16_len(description) > MAX_DESCRIPTION:
        raise ValueError(
            f"The description can have at most {MAX_DESCRIPTION} characters. "
            f"This one has {_utf16_len(description)}."
        )
    return description


def _check_tags(tags: Iterable[str]) -> list[str]:
    if isinstance(tags, (str, bytes)):
        raise ValueError('Pass tags as a list of strings, such as ["ci"].')
    result: list[str] = []
    for item in tags:
        if not isinstance(item, str):
            raise ValueError("Every tag must be a string.")
        for tag in item.split(","):
            tag = _trim(tag)
            if tag and tag not in result:
                result.append(tag)
    for tag in result:
        if _utf16_len(tag) > MAX_TAG:
            raise ValueError(
                f"Tags can have at most {MAX_TAG} characters. Please shorten “{tag}”."
            )
    if len(result) > MAX_TAGS:
        raise ValueError(
            f"A trace can have at most {MAX_TAGS} tags. You entered {len(result)}."
        )
    return result


def _check_visibility(visibility: str) -> str:
    if visibility not in VISIBILITIES:
        raise ValueError(f"visibility must be one of {', '.join(VISIBILITIES)}.")
    return visibility


def _check_trace_id(trace_id: str) -> str:
    if not isinstance(trace_id, str) or not _TRACE_ID.fullmatch(trace_id):
        raise ValueError(f"{trace_id!r} is not a trace id (it looks like tr_...).")
    return trace_id


# ----------------------------------------------------------------------------
# Origins and stored credentials
# ----------------------------------------------------------------------------


def _normalize_origin(url: str) -> str:
    """Return `scheme://host[:port]`, or raise ValueError.

    A token is only ever sent to the origin this returns, so anything that
    could hide a different destination is refused.
    """
    try:
        parts = urllib.parse.urlsplit(url.strip())
        port = parts.port
    except ValueError:
        raise ValueError(f"{url!r} is not a valid URL.") from None
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or not host:
        raise ValueError(f"{url!r} is not a valid URL: use https://host.")
    if parts.username is not None or parts.password is not None:
        raise ValueError("The URL cannot contain a user name or password.")
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise ValueError(f"{url!r} must be only a site address, such as {DEFAULT_URL}.")
    if parts.scheme == "http" and host not in _LOOPBACK_HOSTS:
        raise ValueError("Plain http is only allowed for localhost; use https.")
    if port == {"http": 80, "https": 443}[parts.scheme]:
        port = None
    if ":" in host:
        host = f"[{host}]"
    return f"{parts.scheme}://{host}" + (f":{port}" if port is not None else "")


def default_url() -> str:
    """The service address: ``VIZTRACER_URL`` if set, else viztracer.dev."""
    return _normalize_origin(os.environ.get("VIZTRACER_URL") or DEFAULT_URL)


def _credentials_path() -> str:
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "viztracer", "credentials.json")


def _read_credentials(strict: bool = False) -> dict[str, Any]:
    """The saved tokens. With `strict`, a damaged file is an error, so that
    saving one token can never wipe out the others."""
    path = _credentials_path()
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        if strict:
            raise VizCloudError(
                f"Cannot read the saved tokens in {path} ({e}). "
                "Fix or delete that file and try again."
            ) from None
        return {}
    if not isinstance(data, dict):
        if strict:
            raise VizCloudError(
                f"The saved tokens in {path} are damaged. "
                "Fix or delete that file and try again."
            )
        return {}
    return data


def _write_credentials(data: dict[str, Any]) -> None:
    path = _credentials_path()
    folder = os.path.dirname(path)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    # Private from the first byte: never widen and then chmod.
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".credentials-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def load_token(url: str | None = None) -> str | None:
    """The token saved for `url` (default: `default_url()`), or None."""
    origin = default_url() if url is None else _normalize_origin(url)
    entry = _read_credentials().get(origin)
    token = entry.get("token") if isinstance(entry, dict) else None
    return token if isinstance(token, str) and token else None


def save_token(token: str, url: str | None = None) -> str:
    """Save `token` for `url` in the user's config folder; return the file path.

    The token is not checked against the service; use `VizCloud(token).me()`.
    """
    if not isinstance(token, str) or not token.startswith(TOKEN_PREFIX):
        raise ValueError(f"A viztracer.dev token starts with {TOKEN_PREFIX}.")
    origin = default_url() if url is None else _normalize_origin(url)
    data = _read_credentials(strict=True)
    data[origin] = {"token": token}
    _write_credentials(data)
    return _credentials_path()


def delete_token(url: str | None = None) -> bool:
    """Forget the token saved for `url`. Return False if there was none.

    The token itself stays valid until it is deleted in the website settings.
    """
    origin = default_url() if url is None else _normalize_origin(url)
    data = _read_credentials(strict=True)
    if origin not in data:
        return False
    del data[origin]
    _write_credentials(data)
    return True


# ----------------------------------------------------------------------------
# Results
# ----------------------------------------------------------------------------


def _is_web_url(url: Any) -> bool:
    """True for an https address, or an http address on this machine."""
    if not isinstance(url, str) or not url.isprintable():
        return False
    try:
        parts = urllib.parse.urlsplit(url)
        host = (parts.hostname or "").lower()
        parts.port  # Raises ValueError for a port that is not a number.
    except ValueError:
        return False
    if " " in url:
        return False
    if parts.scheme == "http":
        return host in _LOOPBACK_HOSTS
    return parts.scheme == "https" and bool(host)


def _when(ms: Any) -> datetime | None:
    if isinstance(ms, bool) or not isinstance(ms, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


@dataclass(frozen=True)
class Trace:
    """A trace stored on viztracer.dev. `raw` is the service's own record."""

    id: str
    title: str
    description: str
    tags: tuple[str, ...]
    visibility: str
    has_source_code: bool
    is_scrubbed: bool
    summary: dict[str, Any]
    view_url: str
    share_url: str | None
    compressed_bytes: int
    created_at: datetime | None
    updated_at: datetime | None
    expires_at: datetime | None
    raw: dict[str, Any] = field(repr=False)

    @classmethod
    def _from_item(cls, item: Any, origin: str) -> "Trace":
        trace_id = item.get("id") if isinstance(item, dict) else None
        if not isinstance(trace_id, str) or not _TRACE_ID.fullmatch(trace_id):
            raise TransportError("The service sent a trace record without a valid id.")
        share_url = item.get("shareUrl")
        summary = item.get("summary")
        tags = item.get("tags")
        return cls(
            id=item["id"],
            title=str(item.get("title", "")),
            description=str(item.get("description", "")),
            tags=tuple(str(t) for t in tags) if isinstance(tags, list) else (),
            visibility=str(item.get("visibility", "private")),
            has_source_code=item.get("hasSourceCode") is True,
            is_scrubbed=item.get("isScrubbed") is True,
            summary=dict(summary) if isinstance(summary, dict) else {},
            # Only the upload reply carries a view URL, so it is always built.
            view_url=f"{origin}/t/{urllib.parse.quote(item['id'], safe='')}",
            share_url=share_url if _is_web_url(share_url) else None,
            compressed_bytes=_int(item.get("compressedBytes")),
            created_at=_when(item.get("createdAt")),
            updated_at=_when(item.get("updatedAt")),
            expires_at=_when(item.get("expiresAt")),
            raw=item,
        )


@dataclass(frozen=True)
class TokenInfo:
    """The access token a request was made with."""

    id: str
    name: str
    scopes: tuple[str, ...]
    expires_at: datetime | None


@dataclass(frozen=True)
class Account:
    """Who a token belongs to, with the account's limits and usage.

    `user` and `token` are None when no valid token was sent.
    """

    user: dict[str, Any] | None
    limits: dict[str, Any]
    usage: dict[str, Any]
    token: TokenInfo | None
    raw: dict[str, Any] = field(repr=False)


# ----------------------------------------------------------------------------
# Reports: reading, checking, summarizing
# ----------------------------------------------------------------------------


def _is_supported_version(version: Any) -> bool:
    """True for 2.0.0 and later; pre-releases of 2.0.0 do not count."""
    if not isinstance(version, str):
        return False
    m = re.fullmatch(
        r"v?(\d+)(?:\.(\d+))?(?:\.(\d+))?"
        r"([-._]?(?:a|b|c|rc|alpha|beta|pre|preview|dev)[0-9a-zA-Z.-]*"
        r"|[-._]?post(\d*)(?:\.dev\d+)?)?"
        r"(\+[0-9A-Za-z.-]+)?",
        _trim(version),
        re.I | re.ASCII,
    )
    if m is None:
        return False
    numbers = tuple(int(m.group(i) or 0) for i in (1, 2, 3))
    if numbers != MIN_VERSION:
        return numbers > MIN_VERSION
    is_prerelease = m.group(5) is None and bool(m.group(4))
    return not is_prerelease


def _check_report(report: Any) -> dict[str, Any]:
    """Raise UnsupportedTraceError unless `report` is a 2.0.0+ report."""
    if not isinstance(report, dict) or not isinstance(report.get("traceEvents"), list):
        raise UnsupportedTraceError(
            'Not a VizTracer trace: the top-level "traceEvents" list is missing.'
        )
    if "file_info" in report or "viztracer_metadata" in report:
        raise UnsupportedTraceError(
            "This report has the layout used before VizTracer 2.0.0. "
            "Upgrade VizTracer and record a new trace."
        )
    metadata = report.get("metadata")
    version = metadata.get("viztracer_version") if isinstance(metadata, dict) else None
    if not _is_supported_version(version):
        found = f"version {version}" if isinstance(version, str) else "no version"
        raise UnsupportedTraceError(
            f"Only reports from VizTracer 2.0.0 or newer are supported "
            f"(this one has {found}). Upgrade VizTracer and record a new trace."
        )
    # Anything else here could carry source code past the checks below.
    info = cast(dict, metadata).get("viztracer_file_info")
    shapes_ok = info is None or (
        isinstance(info, dict)
        and isinstance(info.get("files", {}), dict)
        and isinstance(info.get("functions", {}), dict)
    )
    if not shapes_ok:
        raise UnsupportedTraceError(
            "The source code section of this report (viztracer_file_info) "
            "is not in the form VizTracer writes."
        )
    return report


def _file_info(report: dict[str, Any]) -> dict[str, Any]:
    metadata = report.get("metadata")
    info = metadata.get("viztracer_file_info") if isinstance(metadata, dict) else None
    return info if isinstance(info, dict) else {}


def _has_source_code(report: dict[str, Any]) -> bool:
    files = _file_info(report).get("files")
    return isinstance(files, dict) and len(files) > 0


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        value = float(value)
    except OverflowError:
        raise UnsupportedTraceError("A number in the trace is too large.") from None
    return value if value == value and abs(value) != float("inf") else None


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("an object has the same key twice")
    return result


def _finite_float(text: str) -> float:
    # 1e500 would become Infinity and no longer be JSON when written back.
    # The NaN and Infinity literals Python writes do not come through here.
    value = float(text)
    if value in (float("inf"), float("-inf")):
        raise ValueError(f"the number {text[:40]} is too large")
    return value


def _load_report(raw: bytes) -> dict[str, Any]:
    """Parse and check a report.

    A repeated key is refused: Python would keep the last value and the
    service the first, so what was checked here might not be what is sent.
    """
    try:
        report = json.loads(
            raw, object_pairs_hook=_unique_keys, parse_float=_finite_float
        )
    except (ValueError, RecursionError) as e:
        raise UnsupportedTraceError(f"The file is not valid JSON: {e}") from None
    return _check_report(report)


def _summary(report: dict[str, Any]) -> dict[str, Any]:
    """The numbers the website shows for a trace, computed the way it does."""
    count = 0
    first, last = float("inf"), float("-inf")
    processes: set[float] = set()
    threads: set[tuple[float, float]] = set()
    for event in report["traceEvents"]:
        if isinstance(event, list):
            count += 1
            continue
        if not isinstance(event, dict):
            continue
        count += 1
        ts = _number(event.get("ts"))
        if ts is not None:
            first = min(first, ts)
            last = max(last, ts + (_number(event.get("dur")) or 0))
        pid = _number(event.get("pid"))
        if pid is not None:
            processes.add(pid)
            tid = _number(event.get("tid"))
            if tid is not None:
                threads.add((pid, tid))
    metadata = report.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    version = metadata.get("viztracer_version")
    duration = (last - first) / 1000 if last >= first else 0
    return {
        "eventCount": min(count, 500_000_000),
        "durationMs": max(0, min(duration, 86_400_000)),
        "processCount": min(len(processes), 100_000),
        "threadCount": min(len(threads), 100_000),
        "viztracerVersion": version
        if isinstance(version, str) and _SUMMARY_VERSION.fullmatch(version)
        else None,
        "overflow": metadata.get("viztracer_overflow") is True,
    }


def _gunzip_bounded(data: bytes, limit: int) -> bytes:
    """Decompress gzip `data`, refusing to produce more than `limit` bytes."""
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as f:
            raw = f.read(limit + 1)
    except (OSError, EOFError, zlib.error) as e:
        raise UnsupportedTraceError(f"The file is not valid gzip: {e}") from None
    if len(raw) > limit:
        raise UnsupportedTraceError(
            f"The trace is larger than {_size(limit)} once decompressed, "
            "which is more than viztracer.dev accepts."
        )
    return raw


def _size(n: float) -> str:
    for unit in ("bytes", "KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return f"{n:.0f} {unit}" if unit == "bytes" else f"{n:.1f} {unit}"
        n /= 1024
    raise AssertionError  # pragma: no cover


def _serialize(report: dict[str, Any]) -> bytes:
    # The service looks for "traceEvents" at the start of the file.
    ordered = {"traceEvents": report["traceEvents"]}
    ordered.update((k, v) for k, v in report.items() if k != "traceEvents")
    return json.dumps(ordered, separators=(",", ":")).encode("utf-8")


# ----------------------------------------------------------------------------
# Scrubbing: the same rules as the website's uploader
# ----------------------------------------------------------------------------

_ABSOLUTE = re.compile(r"(?:/|\\\\|[A-Za-z]:[\\/])")
_PACKAGES = re.compile(r"[\\/](?:site|dist)-packages[\\/]")
_STDLIB = re.compile(r"[\\/](?:lib(?:64)?[\\/](?:python|pypy)\d[^\\/]*|Lib)[\\/]", re.A)
# /home/X/, /Users/X/, /root/, C:\Users\X\, the same drive seen from WSL, and
# homes on a network share.
_HOME = re.compile(
    r"(?:(?:/var)?/(?:home|Users)/+[^/]+/|/root/"
    r"|(?:[A-Z]:|/(?:mnt/|cygdrive/)?[A-Z]"
    r"|[\\/]{2}(?:\?[\\/]UNC[\\/])?[^\\/]+(?:[\\/][^\\/]+)?)"
    r"[\\/]+(?:home|Users)[\\/]+[^\\/]+[\\/])",
    re.I | re.A,
)
_SHARE = re.compile(r"[\\/]{2}(?:\?[\\/]UNC[\\/])?[^\\/]+[\\/][^\\/]+[\\/]", re.I)
_PLACEHOLDER = re.compile(
    r"(?:<(project|site-packages|python|share)(?:-\d+)?>|(~)(?:-\d+)?)/", re.A
)
# Where the path of a `func (path:line)` name may start; function names and
# folders can contain "(" too.
_PATH_START = re.compile(
    r"\((?=/|\\\\|[A-Za-z]:[\\/]"
    r"|<(?:project|site-packages|python|share)(?:-\d+)?>/|~(?:-\d+)?/)",
    re.A,
)


def _is_user_path(path: str) -> bool:
    return bool(
        _ABSOLUTE.match(path)
        and not _PACKAGES.search(path)
        and not _STDLIB.search(path)
    )


def _path_end(name: str) -> int:
    """Index of the ":" before the line number in `func (path:line)`, or -1."""
    last = len(name) - 1
    if last < 3 or name[last] != ")":
        return -1
    colon = name.rfind(":")
    if colon < 0 or colon + 1 == last:
        return -1
    digits = name[colon + 1 : last]
    return colon if digits.isascii() and digits.isdigit() else -1


def _is_free_form(name: str) -> bool:
    return name.startswith(("print - ", "logging - "))


class _ProjectFinder:
    """Find the folder that all of the user's own files share."""

    def __init__(self) -> None:
        self.common: str | None = None

    def consider(self, path: str) -> None:
        if not _is_user_path(path):
            return
        folder = path[: max(path.rfind("/"), path.rfind("\\")) + 1]
        if not folder:
            return
        if self.common is None:
            self.common = folder
            return
        if folder.startswith(self.common):
            return
        common = self.common
        k = 0
        while k < len(common) and k < len(folder) and common[k] == folder[k]:
            k += 1
        end = max(k, 1)
        cut = max(common.rfind("/", 0, end), common.rfind("\\", 0, end))
        self.common = common[: cut + 1]

    def result(self) -> str | None:
        if not self.common:
            return None
        parts = [p for p in re.split(r"[\\/]", self.common) if p]
        return self.common if len(parts) >= 2 else None


class _PathAnonymizer:
    """Replace the identifying root of a path with a name such as <project>/.

    The mapping stays one-to-one, because the viewer finds the source of a
    function through these paths: each distinct root gets its own name,
    numbered by first appearance (<python>/, <python-2>/, ...).
    """

    def __init__(self, project: str | None) -> None:
        self.project = project
        self.names: dict[str, str] = {}
        self.counts: dict[str, int] = {}
        if project is not None:
            self._name_of("project", project)

    def rewrite(self, path: str) -> str:
        placeholder = _PLACEHOLDER.match(path)
        if placeholder is not None:
            kind = placeholder.group(1) or "~"
            return self._replace(path, kind, placeholder.end())
        if not _ABSOLUTE.match(path):
            return path
        home_match = _HOME.match(path)
        share_match = _SHARE.match(path)
        home = home_match.end() if home_match else 0
        share = share_match.end() if share_match else 0
        # Any other root has to cover these: a project at /mnt/c/Users/ would
        # leave the user name behind.
        required = max(home, share)
        project = self.project
        if (
            project is not None
            and path.startswith(project)
            and len(project) >= required
        ):
            return self._replace(path, "project", len(project))
        packages = _PACKAGES.search(path)
        if packages is not None and packages.end() >= required:
            return self._replace(path, "site-packages", packages.end())
        stdlib = _STDLIB.search(path)
        if stdlib is not None and stdlib.end() >= required:
            return self._replace(path, "python", stdlib.end())
        if home > 0:
            return self._replace(path, "~", home)
        return self._replace(path, "share", share) if share > 0 else path

    def rewrite_name(self, name: str) -> str:
        """`func (path:line)` with its paths anonymized; other names as is."""
        if _is_free_form(name):
            return name
        end = _path_end(name)
        if end < 0:
            return name
        func, *paths = _PATH_START.split(name[:end])
        return func + "".join("(" + self.rewrite(p) for p in paths) + name[end:]

    def _replace(self, path: str, kind: str, root_length: int) -> str:
        return self._name_of(kind, path[:root_length]) + path[root_length:]

    def _name_of(self, kind: str, root: str) -> str:
        name = self.names.get(root)
        if name is None:
            n = self.counts.get(kind, 0) + 1
            self.counts[kind] = n
            label = kind if n == 1 else f"{kind}-{n}"
            name = f"{label}/" if kind == "~" else f"<{label}>/"
            self.names[root] = name
        return name


def _find_project(report: dict[str, Any]) -> str | None:
    finder = _ProjectFinder()
    seen: set[str] = set()
    for event in report["traceEvents"]:
        if not isinstance(event, dict) or event.get("ph") != "X":
            continue
        name = event.get("name")
        if not isinstance(name, str) or name in seen:
            continue
        seen.add(name)
        end = _path_end(name)
        parts = _PATH_START.split(name[:end]) if end >= 0 else []
        if len(parts) > 1:
            finder.consider(parts[-1])
    info = _file_info(report)
    files = info.get("files")
    if isinstance(files, dict):
        for path in files:
            finder.consider(path)
    functions = info.get("functions")
    if isinstance(functions, dict):
        for location in functions.values():
            if isinstance(location, list) and location:
                if isinstance(location[0], str):
                    finder.consider(location[0])
    return finder.result()


def _anonymize_event(event: Any, anonymizer: _PathAnonymizer) -> Any:
    if not isinstance(event, dict):
        return event
    result = event
    name: str | None = None
    # In file order, as the website does: a process name is the path of the
    # script, and it is recognized before or after the event's own name.
    for key, value in event.items():
        new: Any = value
        if key == "name" and isinstance(value, str):
            name = value
            new = anonymizer.rewrite_name(value)
        elif key == "args" and isinstance(value, dict):
            inner = value.get("name")
            if isinstance(inner, str) and name in (None, "process_name"):
                rewritten = anonymizer.rewrite(inner)
                if rewritten != inner:
                    new = {**value, "name": rewritten}
        if new is not value:
            if result is event:
                result = dict(event)
            result[key] = new
    return result


def scrub_trace(
    trace: dict[str, Any], *, strip_source: bool = True, anonymize_paths: bool = True
) -> dict[str, Any]:
    """Return a copy of a loaded report with private details removed.

    `strip_source` removes the source code stored in the report.
    `anonymize_paths` replaces the project, library, standard library and
    home folders in recorded paths with short names such as ``<project>/``.

    The input is not changed; parts that need no change are shared with the
    result. Function arguments, return values and print, logging and audit
    events are never touched, so a scrubbed trace can still hold private data.
    """
    _check_report(trace)
    result = dict(trace)
    if not strip_source and not anonymize_paths:
        return result
    anonymizer = _PathAnonymizer(_find_project(trace)) if anonymize_paths else None
    # In file order, as the website does: names such as <python-2>/ are
    # numbered by first appearance.
    for key, value in trace.items():
        if key == "traceEvents" and anonymizer is not None:
            result[key] = [_anonymize_event(event, anonymizer) for event in value]
        elif key == "metadata" and isinstance(value, dict):
            info = value.get("viztracer_file_info")
            if isinstance(info, dict):
                new_info = _scrub_file_info(info, strip_source, anonymizer)
                result[key] = {**value, "viztracer_file_info": new_info}
    return result


def _scrub_file_info(
    info: dict[str, Any], strip_source: bool, anonymizer: _PathAnonymizer | None
) -> dict[str, Any]:
    result = dict(info)
    for key, value in info.items():
        if key == "files" and isinstance(value, dict):
            if strip_source:
                result[key] = {}
            elif anonymizer is not None:
                result[key] = {anonymizer.rewrite(p): v for p, v in value.items()}
        elif key == "functions" and isinstance(value, dict) and anonymizer is not None:
            functions = {}
            for name, location in value.items():
                name = anonymizer.rewrite_name(name)
                if isinstance(location, list) and location:
                    if isinstance(location[0], str):
                        location = [anonymizer.rewrite(location[0]), *location[1:]]
                functions[name] = location
            result[key] = functions
    return result


# ----------------------------------------------------------------------------
# HTTP
# ----------------------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: it could carry the token to another site."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class _ProgressReader(io.BytesIO):
    def __init__(self, data: bytes, progress: ProgressCallback | None) -> None:
        super().__init__(data)
        self._total = len(data)
        self._progress = progress

    def read(self, size: int | None = -1) -> bytes:
        chunk = super().read(size)
        if self._progress is not None:
            self._progress("uploading", self.tell(), self._total)
        return chunk


class VizCloud:
    """A client for viztracer.dev.

    `token` is a personal access token created in the website settings.
    Left as None, it is taken from the ``VIZTRACER_TOKEN`` environment
    variable, then from the file written by `save_token` (``vizcloud auth
    login``). Pass False to never look for one.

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
        self.token: str | None = None
        self.token_source: str | None = None
        if isinstance(token, str):
            self.url = _normalize_origin(url or DEFAULT_URL)
            self.token, self.token_source = token, "argument"
        elif token is None or token is False:
            self.url = default_url() if url is None else _normalize_origin(url)
            if token is None:
                env_token = os.environ.get("VIZTRACER_TOKEN")
                if env_token:
                    self.token, self.token_source = env_token, "environment"
                else:
                    self.token = load_token(self.url)
                    self.token_source = "file" if self.token else None
        else:
            raise ValueError("token must be a string, None or False.")
        if self.token is not None and (
            not self.token.isascii() or not self.token.isprintable()
        ):
            raise ValueError("The token contains characters a token cannot have.")
        self.timeout = timeout
        self._opener = urllib.request.build_opener(_NoRedirect)

    # ---- account -------------------------------------------------------------

    def me(self) -> Account:
        """The account behind the token, with its limits and current usage.

        Without a token this still answers, with `user` and `token` None.
        """
        data = self._api("GET", "/me", auth=self.token is not None)
        token = data.get("token")
        info = None
        if isinstance(token, dict):
            scopes = token.get("scopes")
            info = TokenInfo(
                id=str(token.get("id", "")),
                name=str(token.get("name", "")),
                scopes=tuple(scopes) if isinstance(scopes, list) else (),
                expires_at=_when(token.get("expiresAt")),
            )
        user = data.get("user")
        limits = data.get("limits")
        usage = data.get("usage")
        return Account(
            user=user if isinstance(user, dict) else None,
            limits=limits if isinstance(limits, dict) else {},
            usage=usage if isinstance(usage, dict) else {},
            token=info,
            raw=data,
        )

    # ---- upload --------------------------------------------------------------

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
        title = _default_title(path) if title is None else _check_title(title)
        description = _check_description(description)
        tag_list = _check_tags(tags)
        self._require_token()

        def report_progress(phase: str, done: int, total: int | None) -> None:
            if progress is not None:
                progress(phase, done, total)

        report_progress("reading", 0, None)
        with open(path, "rb") as f:
            original = f.read()
        is_gzip = original[:2] == b"\x1f\x8b"
        raw = _gunzip_bounded(original, MAX_DECOMPRESSED_BYTES) if is_gzip else original
        if len(raw) > MAX_DECOMPRESSED_BYTES:
            raise UnsupportedTraceError(
                f"The trace is larger than {_size(MAX_DECOMPRESSED_BYTES)}, "
                "which is more than viztracer.dev accepts."
            )
        has_bom = raw[:3] == b"\xef\xbb\xbf"
        if has_bom:
            raw = raw[3:]
        report = _load_report(raw)
        original_size = len(raw)
        report_progress("reading", len(original), len(original))

        summary = _summary(report)
        scrubbed = strip_source or anonymize_paths
        if scrubbed:
            report_progress("scrubbing", 0, None)
            report = scrub_trace(
                report, strip_source=strip_source, anonymize_paths=anonymize_paths
            )
        has_source_code = _has_source_code(report)
        # Sent unchanged when possible; rewritten when scrubbed, or when the
        # service would not find "traceEvents" at the start of the file.
        rewrite = scrubbed or b'"traceEvents"' not in raw[:4096]
        if rewrite:
            raw = _serialize(report)
        del report

        account = self.me()
        if account.token is None:
            raise AuthenticationError("UNAUTHORIZED", "The token was not accepted.")
        if "traces:write" not in account.token.scopes:
            raise AuthenticationError(
                "FORBIDDEN",
                "This token is read-only; uploading needs a read and write token.",
                details={"requiredScope": "traces:write"},
            )
        limits, usage = account.limits, account.usage
        for size in (original_size, len(raw)):
            self._check_limit(
                "maxRawBytes", size, limits, "The trace is {value} uncompressed"
            )
        self._check_limit(
            "maxUploadsPerDay",
            _int(usage.get("dailyUploadsUsed")) + 1,
            limits,
            "Today's upload limit is reached",
            sizes=False,
        )
        self._check_limit(
            "maxStoredTraces",
            _int(usage.get("traceCount")) + 1,
            limits,
            "The account already holds as many traces as it can",
            sizes=False,
        )

        if rewrite or not is_gzip or has_bom:
            report_progress("compressing", 0, len(raw))
            body = gzip.compress(raw, mtime=0)
            report_progress("compressing", len(raw), len(raw))
        else:
            body = original
        del raw, original
        self._check_limit(
            "maxCompressedBytes", len(body), limits, "The trace is {value} compressed"
        )
        self._check_limit(
            "maxTotalBytes",
            _int(usage.get("usedBytes")) + len(body),
            limits,
            "The account's storage would hold {value}",
        )

        meta = {
            "title": title,
            "description": description,
            "tags": tag_list,
            "hasSourceCode": has_source_code,
            "isScrubbed": scrubbed,
            "summary": summary,
        }
        encoded_meta = base64.urlsafe_b64encode(
            json.dumps(meta, separators=(",", ":")).encode("utf-8")
        )
        data = self._api(
            "PUT",
            "/uploads",
            body=_ProgressReader(body, progress),
            headers={
                "Content-Type": "application/gzip",
                "Content-Length": str(len(body)),
                "X-Trace-Sha256": hashlib.sha256(body).hexdigest(),
                "X-Trace-Meta": encoded_meta.rstrip(b"=").decode("ascii"),
            },
            upload=True,
        )
        try:
            trace = Trace._from_item(data.get("trace"), self.url)
        except TransportError as e:
            # The request went through, so the trace may well be stored.
            raise TransportError(str(e), outcome_unknown=True) from None
        if has_source_code and not trace.has_source_code:
            # Never let the reply hide source code that was found here.
            trace = dataclasses.replace(trace, has_source_code=True)
        return trace

    def _check_limit(
        self,
        name: str,
        value: int,
        limits: dict[str, Any],
        message: str,
        *,
        sizes: bool = True,
    ) -> None:
        maximum = limits.get(name)
        if isinstance(maximum, bool) or not isinstance(maximum, int):
            return  # No such limit on this account.
        if value > maximum:
            shown = _size(maximum) if sizes else str(maximum)
            text = message.format(value=_size(value))
            raise LimitError(
                f"{text}; the limit is {shown}.",
                limit=name,
                value=value,
                maximum=maximum,
            )

    # ---- download ------------------------------------------------------------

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
        kind, value = self._parse_target(target)
        to_stream = output is not None and hasattr(output, "write")
        dest = ""
        if not to_stream:
            dest = os.fspath(cast("str | os.PathLike[str]", output or ""))

        def ticket() -> tuple[str, str]:
            if kind == "share":
                # A share link is public: never send the token with it.
                path = f"/share/{urllib.parse.quote(value, safe='')}"
                data = self._api("GET", path, auth=False)
                trace = data.get("trace")
                found = trace.get("id") if isinstance(trace, dict) else None
                trace_id = "trace"
                if isinstance(found, str) and _TRACE_ID.fullmatch(found):
                    trace_id = found
            else:
                data = self._api("POST", f"/traces/{value}/ticket")
                trace_id = value
            url = data.get("downloadUrl")
            if not isinstance(url, str):
                raise TransportError("The service sent no download address.")
            return self._check_download_url(url), trace_id

        url, trace_id = ticket()
        if to_stream:
            sink = cast(IO[bytes], output)
            self._fetch(url, sink, bool(decompress), progress, ticket)
            return None

        if not dest or os.path.isdir(dest):
            # Named after the id, never the title: the title of a shared
            # trace is written by someone else.
            suffix = ".json" if decompress else ".json.gz"
            dest = os.path.join(dest, trace_id + suffix)
        if decompress is None:
            decompress = dest.lower().endswith(".json")
        if not overwrite and os.path.lexists(dest):
            raise FileExistsError(f"{dest} already exists.")
        folder = os.path.dirname(os.path.abspath(dest))
        fd, tmp = tempfile.mkstemp(dir=folder, prefix=".vizcloud-")
        try:
            with os.fdopen(fd, "wb") as f:
                self._fetch(url, f, decompress, progress, ticket)
            if overwrite:
                os.replace(tmp, dest)
            else:
                _publish_new(tmp, dest)
        finally:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
        return dest

    def _parse_target(self, target: str) -> tuple[str, str]:
        if not isinstance(target, str):
            raise ValueError("The trace to download must be an id or a link.")
        target = target.strip()
        if "://" not in target:
            return "id", _check_trace_id(target)
        parts = urllib.parse.urlsplit(target)
        try:
            origin = _normalize_origin(f"{parts.scheme}://{parts.netloc}")
        except ValueError:
            origin = ""
        if origin != self.url:
            raise ValueError(f"That link is not a {self.url} link.")
        m = re.fullmatch(r"/(t|s)/([^/]+)/?", parts.path)
        if m is None:
            raise ValueError(
                f"Not a trace link. Expected {self.url}/t/<id> or {self.url}/s/<token>."
            )
        if m.group(1) == "t":
            return "id", _check_trace_id(m.group(2))
        if not _SHARE_TOKEN.fullmatch(m.group(2)):
            raise ValueError("That share link is not valid.")
        return "share", m.group(2)

    def _check_download_url(self, url: str) -> str:
        """Allow https only, whatever the service sends.

        Plain http is for a service running on this machine, never for one
        reached over https.
        """
        try:
            parts = urllib.parse.urlsplit(url)
            host = (parts.hostname or "").lower()
        except ValueError:
            host, parts = "", None
        ok = parts is not None and (
            parts.scheme == "https"
            or (
                parts.scheme == "http"
                and host in _LOOPBACK_HOSTS
                and self.url.startswith("http://")
            )
        )
        if not ok or not host:
            raise TransportError(
                "The service sent a download address that is not https."
            )
        return url

    def _fetch(
        self,
        url: str,
        sink: IO[bytes],
        decompress: bool,
        progress: ProgressCallback | None,
        ticket: Callable[[], tuple[str, str]],
    ) -> None:
        for attempt in (1, 2):
            # No Authorization here: download addresses are on another origin
            # and carry their own short-lived permission.
            request = urllib.request.Request(
                url, headers={"User-Agent": f"viztracer/{__version__}"}
            )
            try:
                response = self._opener.open(request, timeout=self.timeout)
            except urllib.error.HTTPError as e:
                e.close()
                if e.code == 403 and attempt == 1:
                    url, _ = ticket()  # The ticket expired; get a fresh one.
                    continue
                reasons = {
                    403: "The download permission was refused or has expired.",
                    404: "The trace file no longer exists.",
                }
                raise DownloadError(
                    reasons.get(e.code, f"The download failed (HTTP {e.code})."),
                    status=e.code,
                ) from None
            except (OSError, http.client.HTTPException) as e:
                raise TransportError(f"The download failed: {_reason(e)}") from None
            break
        with response:
            length = response.headers.get("Content-Length")
            total = int(length) if length and length.isdigit() else None
            inflater = zlib.decompressobj(wbits=31)
            # A gzip file may be several members one after another.
            members, fresh = 0, True
            done = written = 0

            def emit(piece: bytes) -> None:
                nonlocal written
                written += len(piece)
                if written > MAX_DECOMPRESSED_BYTES:
                    raise DownloadError("The trace is too large to decompress.")
                sink.write(piece)

            try:
                while chunk := response.read(_CHUNK):
                    done += len(chunk)
                    if not decompress:
                        sink.write(chunk)
                    while decompress and chunk:
                        fresh = False
                        emit(inflater.decompress(chunk, _CHUNK))
                        if inflater.eof:
                            chunk = inflater.unused_data
                            inflater = zlib.decompressobj(wbits=31)
                            members, fresh = members + 1, True
                        else:
                            chunk = inflater.unconsumed_tail
                    if progress is not None:
                        progress("downloading", done, total)
                if decompress and not fresh:
                    emit(inflater.flush())
            except zlib.error:
                raise DownloadError("The downloaded file is not valid gzip.") from None
            except http.client.HTTPException as e:
                raise TransportError(f"The download failed: {_reason(e)}") from None
            if total is not None and done != total:
                raise TransportError("The download stopped before the end of the file.")
            if decompress and not (fresh and members):
                raise DownloadError("The downloaded file is not valid gzip.")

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
        params: dict[str, str] = {}
        if query is not None and _trim(query):
            if _utf16_len(_trim(query)) > MAX_QUERY:
                raise ValueError(
                    f"The search text can have at most {MAX_QUERY} characters."
                )
            params["q"] = _trim(query)
        if tag is not None and _trim(tag):
            if _utf16_len(_trim(tag)) > MAX_TAG:
                raise ValueError(f"Tags can have at most {MAX_TAG} characters.")
            params["tag"] = _trim(tag)
        if visibility is not None:
            params["visibility"] = _check_visibility(visibility)
        if sort not in SORTS:
            raise ValueError(f"sort must be one of {', '.join(SORTS)}.")
        params["sort"] = sort
        if limit is not None and (isinstance(limit, bool) or limit < 0):
            raise ValueError("limit must be a positive number or None.")
        self._require_token()
        return self._list(params, limit)

    def _list(self, params: dict[str, str], limit: int | None) -> Iterator[Trace]:
        remaining = limit
        seen: set[str] = set()
        while remaining is None or remaining > 0:
            size = PAGE_SIZE if remaining is None else min(PAGE_SIZE, remaining)
            data = self._api("GET", "/traces", query={**params, "limit": str(size)})
            items = data.get("items")
            for item in items if isinstance(items, list) else []:
                yield Trace._from_item(item, self.url)
                if remaining is not None:
                    remaining -= 1
                    if remaining == 0:
                        return
            cursor = data.get("nextCursor")
            if not isinstance(cursor, str) or not cursor or cursor in seen:
                return
            seen.add(cursor)
            params = {**params, "cursor": cursor}

    def get(self, trace_id: str) -> Trace:
        """One of your traces, by id."""
        data = self._api("GET", f"/traces/{_check_trace_id(trace_id)}")
        return Trace._from_item(data.get("trace"), self.url)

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
        body: dict[str, Any] = {}
        if title is not _UNSET:
            body["title"] = _check_title(title)
        if description is not _UNSET:
            body["description"] = _check_description(description)
        if tags is not _UNSET:
            body["tags"] = _check_tags(tags)
        if visibility is not _UNSET:
            body["visibility"] = _check_visibility(visibility)
        if extend_expiry is not _UNSET:
            body["extendExpiry"] = bool(extend_expiry)
        if not body:
            raise ValueError("Nothing to update: pass at least one field.")
        data = self._api(
            "PATCH",
            f"/traces/{_check_trace_id(trace_id)}",
            body=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        return Trace._from_item(data.get("trace"), self.url)

    def delete(self, trace_id: str) -> None:
        """Delete a trace permanently."""
        self._api("DELETE", f"/traces/{_check_trace_id(trace_id)}")

    def rotate_share_link(self, trace_id: str) -> str:
        """Replace the public link of a shared trace; the old one stops working."""
        path = f"/traces/{_check_trace_id(trace_id)}/share/rotate"
        url = self._api("POST", path).get("shareUrl")
        if not _is_web_url(url):
            raise TransportError("The service sent no usable share link.")
        return cast(str, url)

    # ---- requests ------------------------------------------------------------

    def _require_token(self) -> str:
        if self.token is None:
            raise AuthenticationError(
                "UNAUTHORIZED",
                "No access token. Pass token=, set VIZTRACER_TOKEN, "
                "or run: vizcloud auth login",
            )
        return self.token

    def _api(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, str] | None = None,
        body: Any = None,
        headers: dict[str, str] | None = None,
        auth: bool = True,
        upload: bool = False,
    ) -> dict[str, Any]:
        url = f"{self.url}/api/v1{path}"
        if query:
            url += "?" + urllib.parse.urlencode(query)
        request = urllib.request.Request(url, data=body, method=method)
        request.add_header("User-Agent", f"viztracer/{__version__}")
        request.add_header("Accept", "application/json")
        for name, value in (headers or {}).items():
            request.add_header(name, value)
        if auth:
            # Unredirected, and redirects are off: only this origin sees it.
            request.add_unredirected_header(
                "Authorization", f"Bearer {self._require_token()}"
            )
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                text = response.read()
                status = response.status
        except urllib.error.HTTPError as e:
            with e:
                raise self._error_from(e, upload) from None
        except (OSError, http.client.HTTPException) as e:
            message = f"Could not reach {self.url}: {_reason(e)}"
            raise TransportError(message, outcome_unknown=upload) from None
        if not upload and (status == 204 or not text):
            return {}
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise TransportError(
                f"{self.url} sent a reply that is not the expected JSON.",
                outcome_unknown=upload,
            )
        return data

    def _error_from(self, e: urllib.error.HTTPError, upload: bool) -> VizCloudError:
        try:
            error = json.loads(e.read(1024 * 1024)).get("error")
        except (OSError, ValueError, AttributeError, http.client.HTTPException):
            error = None
        if not isinstance(error, dict) or not isinstance(error.get("code"), str):
            if 300 <= e.code < 400:
                return TransportError(
                    f"{self.url} answered with a redirect, which is not followed."
                )
            # A gateway can time out after the service stored the upload.
            return TransportError(
                f"{self.url} answered with HTTP {e.code}.",
                outcome_unknown=upload and e.code >= 500,
            )
        retry_after = e.headers.get("Retry-After") if e.headers else None
        details = error.get("details")
        request_id = error.get("requestId")
        cls = APIError
        if e.code == 401 or (isinstance(details, dict) and "requiredScope" in details):
            cls = AuthenticationError
        return cls(
            error["code"],
            str(error.get("message") or error["code"]),
            status=e.code,
            details=details if isinstance(details, dict) else None,
            request_id=request_id if isinstance(request_id, str) else None,
            retry_after=int(retry_after)
            if retry_after and retry_after.isdigit()
            else None,
        )


def _int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _reason(e: BaseException) -> str:
    reason = getattr(e, "reason", None)
    return str(reason if reason is not None else e) or type(e).__name__


def _publish_new(tmp: str, dest: str) -> None:
    """Move `tmp` to `dest`, failing if `dest` exists, with no gap between."""
    try:
        os.link(tmp, dest)
    except FileExistsError:
        raise FileExistsError(f"{dest} already exists.") from None
    except OSError:
        # No hard links here: create the file exclusively and copy. Private
        # like the temporary file, and removed again if the copy fails.
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        try:
            fd = os.open(dest, flags, 0o600)
        except FileExistsError:
            raise FileExistsError(f"{dest} already exists.") from None
        created = os.fstat(fd)
        try:
            with os.fdopen(fd, "wb") as out, open(tmp, "rb") as src:
                shutil.copyfileobj(src, out)
        except BaseException:
            with contextlib.suppress(OSError):
                # Only the file made here, not one put in its place since.
                if os.path.samestat(created, os.stat(dest)):
                    os.unlink(dest)
            raise
