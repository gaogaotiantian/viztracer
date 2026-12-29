# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

import functools
from typing import (
    Any,
    Callable,
    Concatenate,
    Literal,
    ParamSpec,
    TypedDict,
    TypeVar,
    Unpack,
    overload,
)

from .viztracer import VizTracer

_P = ParamSpec("_P")
_R = TypeVar("_R")
_Self = TypeVar("_Self", bound="_EventBase")


class EventConfig(TypedDict, total=False):
    # Log when a public attribute is written
    trigger_on_change: bool
    # Only log these attributes, an empty list means all the public ones
    include_attributes: list[str]
    # Don't log these attributes, only used when include_attributes is empty
    exclude_attributes: list[str]


class _EventBase:
    def __init__(
        self, tracer: VizTracer | None, name: str = "", **kwargs: Unpack[EventConfig]
    ) -> None:
        # Nothing is logged without a tracer
        self._viztracer_tracer: VizTracer | None = tracer
        self._viztracer_name: str = name
        self._viztracer_enable: bool = False
        self._viztracer_config: dict[str, Any] = {
            "trigger_on_change": True,
            "include_attributes": [],
            "exclude_attributes": [],
        }

        for key, value in kwargs.items():
            if key in self._viztracer_config:
                self._viztracer_config[key] = value

        self._viztracer_enable = True

    def __setattr__(self, name: str, value: Any) -> None:
        self.__dict__[name] = value
        if not name.startswith("_"):
            if self._viztracer_enable and self._viztracer_config["trigger_on_change"]:
                if self._viztracer_config["include_attributes"]:
                    if name in self._viztracer_config["include_attributes"]:
                        self._viztracer_log()
                elif self._viztracer_config["exclude_attributes"]:
                    if name not in self._viztracer_config["exclude_attributes"]:
                        self._viztracer_log()
                else:
                    self._viztracer_log()

    def _viztracer_get_attr_list(self) -> list[str]:
        if self._viztracer_config["include_attributes"]:
            return self._viztracer_config["include_attributes"]
        else:
            return [
                attr
                for attr in self.__dir__()
                if not attr.startswith("_")
                and attr not in self._viztracer_config["exclude_attributes"]
            ]

    def _viztracer_set_config(self, key: str, value: Any) -> None:
        if key not in self._viztracer_config:
            raise ValueError(f"No config named {key}")
        self._viztracer_config[key] = value

    def config(self, key: str, value: Any) -> None:
        self._viztracer_set_config(key, value)

    def _viztracer_log(self) -> None:
        raise NotImplementedError("You should not use _EventBase class directly")

    def log(self) -> None:
        self._viztracer_log()

    @overload
    @staticmethod
    def triggerlog(
        method: Callable[Concatenate[_Self, _P], _R],
        when: Literal["after", "before", "both"] = "after",
    ) -> Callable[Concatenate[_Self, _P], _R]: ...

    @overload
    @staticmethod
    def triggerlog(
        method: None = None,
        when: Literal["after", "before", "both"] = "after",
    ) -> Callable[
        [Callable[Concatenate[_Self, _P], _R]], Callable[Concatenate[_Self, _P], _R]
    ]: ...

    @staticmethod
    def triggerlog(
        method: Callable[Concatenate[_Self, _P], _R] | None = None,
        when: Literal["after", "before", "both"] = "after",
    ) -> (
        Callable[Concatenate[_Self, _P], _R]
        | Callable[
            [Callable[Concatenate[_Self, _P], _R]],
            Callable[Concatenate[_Self, _P], _R],
        ]
    ):
        if when not in ["after", "before", "both"]:
            raise ValueError(
                f"when has to be one of 'after', 'before' or 'both', not {when}"
            )

        def inner(
            func: Callable[Concatenate[_Self, _P], _R],
        ) -> Callable[Concatenate[_Self, _P], _R]:
            @functools.wraps(func)
            def wrapper(self: _Self, *args: _P.args, **kwargs: _P.kwargs) -> _R:
                if when in ("before", "both"):
                    self._viztracer_log()
                ret = func(self, *args, **kwargs)
                if when in ("after", "both"):
                    self._viztracer_log()
                return ret

            return wrapper

        if method:
            return inner(method)
        return inner
