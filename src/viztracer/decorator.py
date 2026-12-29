# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

import functools
import inspect
import multiprocessing
import os
import time
import warnings
from typing import Any, Callable, ParamSpec, TypeVar, overload

from .viztracer import VizTracer, get_tracer

P = ParamSpec("P")
R = TypeVar("R")


@overload
def ignore_function(
    method: None = None, tracer: VizTracer | None = None
) -> Callable[[Callable[P, R]], Callable[P, R]]:
    pass  # pragma: no cover


@overload
def ignore_function(
    method: Callable[P, R], tracer: VizTracer | None = None
) -> Callable[P, R]:
    pass  # pragma: no cover


def ignore_function(
    method: Callable[P, R] | None = None, tracer: VizTracer | None = None
) -> Callable[P, R] | Callable[[Callable[P, R]], Callable[P, R]]:
    def inner(func: Callable[P, R]) -> Callable[P, R]:
        @functools.wraps(func)
        def ignore_wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            # We need this to keep trace a local variable
            t = tracer
            if not t:
                t = get_tracer()
                if not t:
                    raise NameError("ignore_function only works with global tracer")
            paused = t.pause()
            try:
                return func(*args, **kwargs)
            finally:
                if paused:
                    t.resume()

        return ignore_wrapper

    if method:
        return inner(method)
    return inner


@overload
def trace_and_save(
    method: None = None, output_dir: str = "./", **viztracer_kwargs: Any
) -> Callable[[Callable[P, R]], Callable[P, R]]:
    pass  # pragma: no cover


@overload
def trace_and_save(
    method: Callable[P, R], output_dir: str = "./", **viztracer_kwargs: Any
) -> Callable[P, R]:
    pass  # pragma: no cover


def trace_and_save(
    method: Callable[P, R] | None = None,
    output_dir: str = "./",
    **viztracer_kwargs: Any,
) -> Callable[P, R] | Callable[[Callable[P, R]], Callable[P, R]]:
    def inner(func: Callable[P, R]) -> Callable[P, R]:
        @functools.wraps(func)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            tracer = VizTracer(**viztracer_kwargs)
            tracer.start()
            try:
                return func(*args, **kwargs)
            finally:
                tracer.stop()
                if not os.path.exists(output_dir):
                    os.mkdir(output_dir)
                file_name = os.path.join(
                    output_dir,
                    f"result_{func.__name__}_{int(100000 * time.time())}.json",
                )
                if (
                    multiprocessing.get_start_method() == "fork"
                    and not multiprocessing.current_process().daemon
                ):
                    tracer.fork_save(file_name)
                else:
                    tracer.save(file_name)
                tracer.clear()

        return wrapper

    if method:
        return inner(method)
    return inner


def _sparse_wrapper(
    func: Callable[P, R],
    dynamic_tracer_check: bool,
    log_only: bool,
    depth: int | None = None,
) -> Callable[P, R]:
    # The wrapper of @log_sparse, and of @log_only if log_only is True
    if not dynamic_tracer_check:
        tracer = get_tracer()
        if tracer is None or not (tracer.log_sparse or tracer.log_only):
            return func

    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        local_tracer = get_tracer() if dynamic_tracer_check else tracer

        if local_tracer is None:
            return func(*args, **kwargs)
        assert isinstance(local_tracer, VizTracer)

        if local_tracer._started and log_only and local_tracer.log_only:
            # A nested @log_only counts this frame out of the depth, so it
            # has to be the only one between the two functions
            saved = None
            try:
                saved = local_tracer._log_only_enter(depth or 0)
                return func(*args, **kwargs)
            finally:
                local_tracer._log_only_exit(saved)
        elif local_tracer._started and (
            local_tracer.log_sparse or local_tracer.log_only
        ):
            # Log the call as a single event
            start = local_tracer.getts()
            try:
                return func(*args, **kwargs)
            finally:
                dur = local_tracer.getts() - start
                code = func.__code__
                raw_data = {
                    "ph": "X",
                    "name": f"{code.co_name} ({code.co_filename}:{code.co_firstlineno})",
                    "ts": start,
                    "dur": dur,
                    "cat": "FEE",
                }
                local_tracer.add_raw(raw_data)
        elif local_tracer.enable:
            # The call is made from the module inside, so if `trace_self=False` it will be ignored.
            # To avoid this behavior, we need to reset the counter `ignore_stack_depth`` and then
            # recover it
            return local_tracer.shield_ignore(func, *args, **kwargs)
        else:
            return func(*args, **kwargs)

    return wrapper


@overload
def log_sparse(
    func: None = None, stack_depth: int = 0, dynamic_tracer_check: bool = False
) -> Callable[[Callable[P, R]], Callable[P, R]]:
    pass  # pragma: no cover


@overload
def log_sparse(
    func: Callable[P, R], stack_depth: int = 0, dynamic_tracer_check: bool = False
) -> Callable[P, R]:
    pass  # pragma: no cover


def log_sparse(
    func: Callable[P, R] | None = None,
    stack_depth: int = 0,
    dynamic_tracer_check: bool = False,
) -> Callable[P, R] | Callable[[Callable[P, R]], Callable[P, R]]:
    if stack_depth > 0:
        # FutureWarning, as it changes what is logged
        warnings.warn(
            "log_sparse(stack_depth=...) is deprecated and logs one event per "
            "call, use @log_only(depth=...) with VizTracer(log_only=True) or "
            "--log_only",
            FutureWarning,
            stacklevel=2,
        )
    if func is None:
        return functools.partial(
            _sparse_wrapper, dynamic_tracer_check=dynamic_tracer_check, log_only=False
        )
    return _sparse_wrapper(func, dynamic_tracer_check, log_only=False)


@overload
def log_only(
    func: None = None, depth: int | None = None, dynamic_tracer_check: bool = False
) -> Callable[[Callable[P, R]], Callable[P, R]]:
    pass  # pragma: no cover


@overload
def log_only(
    func: Callable[P, R], depth: int | None = None, dynamic_tracer_check: bool = False
) -> Callable[P, R]:
    pass  # pragma: no cover


def log_only(
    func: Callable[P, R] | None = None,
    depth: int | None = None,
    dynamic_tracer_check: bool = False,
) -> Callable[P, R] | Callable[[Callable[P, R]], Callable[P, R]]:
    if depth is not None and depth <= 0:
        raise ValueError(f"depth needs to be a positive integer, not {depth}")

    def decorate(func: Callable[P, R]) -> Callable[P, R]:
        if (
            inspect.isgeneratorfunction(func)
            or inspect.iscoroutinefunction(func)
            or inspect.isasyncgenfunction(func)
        ):
            # Their bodies run after the call returns
            raise TypeError(f"log_only needs a regular function, not {func!r}")
        return _sparse_wrapper(func, dynamic_tracer_check, log_only=True, depth=depth)

    if func is None:
        return decorate
    return decorate(func)
