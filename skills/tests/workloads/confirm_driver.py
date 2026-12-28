"""A scratch driver as in workflows/confirm.md: trace only one region.

Known answers: `before` runs before the tracer starts and `target` runs once
inside it. `background` runs on a thread started before the tracer.
"""

import sys
import threading

from viztracer import VizTracer

started = threading.Event()
stop = threading.Event()


def background():
    started.set()
    while not stop.is_set():
        tick()


def tick():
    sum(range(100))


def before():
    return sum(range(100))


def target():
    return sorted(range(1000), reverse=True)


worker = threading.Thread(target=background, name="background")
worker.start()
started.wait()
before()
with VizTracer(output_file=sys.argv[1], verbose=0):
    target()
    stop.wait(0.05)
stop.set()
worker.join()
