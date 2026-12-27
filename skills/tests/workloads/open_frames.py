"""Stop the tracer while two frames are still running, leaving open slices.

The open outer() call contains a completed recursive outer() call.

Usage: python open_frames.py <output.json>
"""

import sys

from viztracer import VizTracer

tracer = VizTracer(output_file=sys.argv[1])


def inner():
    tracer.stop()
    tracer.save()


def outer(n):
    if n == 0:
        return
    outer(n - 1)
    inner()


tracer.start()
outer(1)
