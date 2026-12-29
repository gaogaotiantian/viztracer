# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

"""The service address, saved tokens, and signing in through the browser."""

import json
import os
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from typing import Any

from ..util import replace_file
from .errors import APIError, AuthenticationError, TransportError, VizCloudError
from .transport import Transport, expect_fields

DEFAULT_URL = "https://viztracer.dev"


def normalize_url(url: str | None) -> str:
    """Return `url` as ``scheme://host[:port]``, or raise ValueError.

    None stands for ``VIZTRACER_URL`` if it is set, else viztracer.dev. Tokens
    are saved for, and sent to, the address this returns.
    """
    if url is None:
        url = os.environ.get("VIZTRACER_URL") or DEFAULT_URL
    parts = urllib.parse.urlsplit(url.strip())
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"{url!r} is not a valid address: use https://host.")
    if "@" in parts.netloc or parts.path.strip("/") or parts.query or parts.fragment:
        raise ValueError(f"{url!r} must be only an address, such as {DEFAULT_URL}.")
    is_local = parts.hostname in ("localhost", "127.0.0.1", "::1")
    if parts.scheme == "http" and not is_local:
        raise ValueError("Plain http is only allowed for localhost; use https.")
    host = parts.netloc.lower()
    port = 443 if parts.scheme == "https" else 80
    if parts.port == port:
        host = host.removesuffix(f":{port}")
    return f"{parts.scheme}://{host}"


class CredentialsFile:
    """The file in the user's config folder that maps addresses to tokens."""

    def __init__(self) -> None:
        if sys.platform == "win32":
            base = os.environ.get("APPDATA") or os.path.expanduser("~")
        else:
            base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
        self.path = os.path.join(base, "viztracer", "credentials.json")

    def read(self) -> dict[str, dict[str, Any]]:
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict) or not all(
                isinstance(entry, dict) for entry in data.values()
            ):
                raise ValueError("it does not map addresses to tokens")
        except FileNotFoundError:
            return {}
        except ValueError as e:
            raise VizCloudError(
                f"The saved tokens in {self.path} are damaged ({e}). "
                "Fix or delete that file and try again."
            ) from None
        return data

    def check(self) -> None:
        """Raise an error if the file is damaged or cannot be written."""
        self.write(self.read())

    def write(self, data: dict[str, dict[str, Any]]) -> None:
        os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
        with replace_file(self.path, mode=0o600) as f:
            f.write(json.dumps(data, indent=2).encode())


def load_token(url: str | None = None) -> str | None:
    """The token saved for `url`, or None.

    Without `url`, this and the functions below use ``VIZTRACER_URL`` if it is
    set, else viztracer.dev.
    """
    url = normalize_url(url)
    return CredentialsFile().read().get(url, {}).get("token")


def save_token(token: str, url: str | None = None) -> str:
    """Save `token` for `url` in the user's config folder; return the file path.

    The token is not checked against the service; use `VizCloud(token).me()`.
    """
    url = normalize_url(url)
    file = CredentialsFile()
    file.write({**file.read(), url: {"token": token}})
    return file.path


def delete_token(url: str | None = None) -> bool:
    """Forget the token saved for `url`. Return False if there was none.

    The token itself stays valid until it is deleted in the website settings.
    """
    url = normalize_url(url)
    file = CredentialsFile()
    data = file.read()
    if url not in data:
        return False
    del data[url]
    file.write(data)
    return True


class DeviceLogin:
    """A sign-in that the user approves in a browser.

    Made by `VizCloud.device_login`. Show the user `verification_url` and
    `user_code`, then call `wait`.
    """

    @expect_fields()
    def __init__(self, transport: Transport, name: str) -> None:
        grant = transport.request("POST", "/device/code", json_body={}, auth=False)
        code = grant["userCode"]
        self.user_code: str = f"{code[:4]}-{code[4:]}"
        self.verification_url: str = grant["verificationUri"]
        self.expires_at = datetime.now(timezone.utc) + timedelta(
            seconds=grant["expiresIn"]
        )
        self._transport = transport
        self._interval: int = grant["interval"]
        self._poll_body = {"deviceCode": grant["deviceCode"], "name": name}

    def wait(self) -> str:
        """Block until the user decides, and return the new access token.

        Raises `AuthenticationError` if the user denies the request or the
        code expires. The token is not saved. Anyone who sees the code can
        approve it with their own account, so before `save_token`, let the
        user check whose account it is with ``VizCloud(token).me()``.
        """
        while datetime.now(timezone.utc) < self.expires_at:
            time.sleep(self._interval)
            try:
                reply = self._transport.request(
                    "POST", "/device/token", json_body=self._poll_body, auth=False
                )
            except TransportError:
                continue  # A dropped connection should not end the login.
            except APIError as e:
                if e.status not in (429, 500, 503):
                    raise
                time.sleep(e.retry_after or 0)
                continue
            status = reply["status"]
            if status == "complete":
                return reply["secret"]
            if status == "access_denied":
                raise AuthenticationError(
                    "ACCESS_DENIED", "The sign-in was denied in the browser."
                )
            if status == "slow_down":
                self._interval += 5
            elif status != "authorization_pending":
                break
        raise AuthenticationError(
            "EXPIRED_TOKEN", "The code expired or was already used. Start again."
        )
