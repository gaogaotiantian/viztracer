"""Exercise explicit, rewritten, exception, audit and exit events."""

import atexit
import gc
import sys

from viztracer import get_tracer, log_only, log_sparse


class Box:
    pass


def leaf(value):
    marker = value + 1  # !viztracer: log
    return marker


@log_only
def selected():
    return leaf(3)


@log_sparse
def sparse():
    return leaf(5)


def on_exit():
    print("exit marker")


def main():
    atexit.register(on_exit)
    box = Box()
    box.state = "ready"
    number = 42
    label = "ready"
    tracer = get_tracer()
    tracer.log_instant("explicit", args={"code": 7})
    tracer.log_var("explicit number", number)
    tracer.log_var("explicit text", label)
    with tracer.log_event("custom duration"):
        selected()
        sparse()
    sys.audit("debug.probe", "payload")
    gc.collect()


if __name__ == "__main__":
    main()
