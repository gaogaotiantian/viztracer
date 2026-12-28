# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from ..util import format_size
from .errors import LimitError, TransportError

VISIBILITIES = ("private", "unlisted_link")


class TraceFields:
    """The fields of a trace that its owner writes, checked by the website's rules."""

    MAX_LENGTHS = {"title": 120, "description": 500}
    MAX_TAGS = 10
    MAX_TAG_LENGTH = 24

    @classmethod
    def check(cls, fields: dict[str, Any]) -> dict[str, Any]:
        """Return `fields` as the service expects them, or raise ValueError."""
        fields = dict(fields)
        for name, limit in cls.MAX_LENGTHS.items():
            if name in fields:
                fields[name] = cls._text(f"The {name}", fields[name], limit)
        if fields.get("title") == "":
            raise ValueError("The title cannot be empty.")
        if "tags" in fields:
            fields["tags"] = cls._tags(fields["tags"])
        if fields.get("visibility", "private") not in VISIBILITIES:
            raise ValueError(f"visibility must be one of {', '.join(VISIBILITIES)}.")
        return fields

    @classmethod
    def shorten_title(cls, title: str) -> str:
        units = title.strip().encode("utf-16-le", "surrogatepass")
        # "ignore" drops half a character at the cut.
        limit = cls.MAX_LENGTHS["title"] * 2
        return units[:limit].decode("utf-16-le", "ignore").strip()

    @staticmethod
    def _text(label: str, text: str, limit: int) -> str:
        text = text.strip()
        # The website counts UTF-16 units: an emoji counts as two.
        length = len(text.encode("utf-16-le", "surrogatepass")) // 2
        if length > limit:
            raise ValueError(
                f"{label} can have at most {limit} characters, not {length}."
            )
        return text

    @classmethod
    def _tags(cls, tags: Iterable[str]) -> list[str]:
        if isinstance(tags, str):
            raise ValueError('Pass tags as a list of strings, such as ["ci"].')
        names = [name.strip() for tag in tags for name in tag.split(",")]
        names = [name for name in dict.fromkeys(names) if name]
        if len(names) > cls.MAX_TAGS:
            raise ValueError(f"A trace can have at most {cls.MAX_TAGS} tags.")
        return [cls._text(f"The tag {n!r}", n, cls.MAX_TAG_LENGTH) for n in names]


def _time(ms: float | None) -> datetime | None:
    return None if ms is None else datetime.fromtimestamp(ms / 1000, timezone.utc)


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
    def _from_reply(cls, record: Any, url: str) -> "Trace":
        try:
            return cls(
                id=record["id"],
                title=record["title"],
                description=record["description"],
                tags=tuple(record["tags"]),
                visibility=record["visibility"],
                has_source_code=record["hasSourceCode"],
                is_scrubbed=record["isScrubbed"],
                summary=record["summary"] or {},
                view_url=f"{url}/t/{record['id']}",
                share_url=record["shareUrl"],
                compressed_bytes=record["compressedBytes"],
                created_at=_time(record["createdAt"]),
                updated_at=_time(record["updatedAt"]),
                expires_at=_time(record["expiresAt"]),
                raw=record,
            )
        except (LookupError, TypeError) as e:
            raise TransportError(f"The service sent an unusable trace: {e!r}") from None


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

    `user` and `token` are None when no token was sent.
    """

    user: dict[str, Any] | None
    limits: dict[str, Any]
    usage: dict[str, Any]
    token: TokenInfo | None
    raw: dict[str, Any] = field(repr=False)

    @classmethod
    def _from_reply(cls, reply: dict[str, Any]) -> "Account":
        token = reply["token"]
        return cls(
            user=reply["user"],
            limits=reply["limits"],
            usage=reply["usage"],
            token=token
            and TokenInfo(
                id=token["id"],
                name=token["name"],
                scopes=tuple(token["scopes"]),
                expires_at=_time(token["expiresAt"]),
            ),
            raw=reply,
        )

    def _check_upload(self, raw_bytes: int, compressed_bytes: int) -> None:
        """Raise LimitError if an upload of this size would be refused."""
        usage = self.usage
        for limit, value, what in (
            ("maxRawBytes", raw_bytes, "The uncompressed trace"),
            ("maxCompressedBytes", compressed_bytes, "The compressed trace"),
            (
                "maxTotalBytes",
                usage["usedBytes"] + compressed_bytes,
                "The storage of the account",
            ),
            ("maxStoredTraces", usage["traceCount"] + 1, "The number of stored traces"),
            ("maxUploadsPerDay", usage["dailyUploadsUsed"] + 1, "Today's upload count"),
        ):
            maximum = self.limits.get(limit)
            if maximum is not None and value > maximum:
                show = format_size if limit.endswith("Bytes") else str
                raise LimitError(
                    f"{what} would be {show(value)}; the limit is {show(maximum)}.",
                    limit=limit,
                    value=value,
                    maximum=maximum,
                )
