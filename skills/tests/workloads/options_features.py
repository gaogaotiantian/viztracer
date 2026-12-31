"""Known answers: selected and child run once; a named instant and counter are emitted."""

import atexit
import gc
import sys

from viztracer import get_tracer, ignore_function, log_only, log_sparse


@log_only
def selected():
    return child()


@log_sparse
def sparse():
    return child()


@ignore_function
def ignored():
    return child()


def child():
    count = 7
    box = type("Box", (), {})()
    box.state = count
    # !viztracer: log_instant("magic-marker")
    print("option-marker")
    sys.audit("option.audit", count)
    try:
        raise ValueError("option-error")
    except ValueError:
        pass
    return count


def on_exit():
    print("option-exit")


atexit.register(on_exit)
selected()
sparse()
ignored()
gc.collect()
tracer = get_tracer()
if tracer:
    with tracer.log_event("option-event"):
        tracer.log_instant("option-instant", {"value": 7})
        tracer.log_var("option-counter", 7)
