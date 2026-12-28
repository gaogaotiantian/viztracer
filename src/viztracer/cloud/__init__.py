# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

"""Upload, download and manage traces on viztracer.dev.

Everything the ``vizcloud`` command does goes through this package, so the same
work can be done from Python::

    from viztracer.cloud import VizCloud

    trace = VizCloud(token="vt_pat_...").upload("result.json", strip_source=True)
    print(trace.view_url)

Nothing here prints, prompts or exits, except for the command in ``cli.py``.
"""

from .auth import (
    DEFAULT_URL,
    DeviceLogin,
    default_url,
    delete_token,
    load_token,
    save_token,
)
from .client import VizCloud
from .errors import (
    APIError,
    AuthenticationError,
    DownloadError,
    LimitError,
    TransportError,
    UnsupportedTraceError,
    VizCloudError,
)
from .models import Account, TokenInfo, Trace
from .report import scrub_trace

__all__ = [
    "DEFAULT_URL",
    "APIError",
    "Account",
    "AuthenticationError",
    "DeviceLogin",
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
