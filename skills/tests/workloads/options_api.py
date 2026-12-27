"""Known answers: inline-region, inline-instant, inline-counter and custom arg occur once."""

import multiprocessing
import sys
from pathlib import Path

from viztracer import VizTracer, get_tracer, trace_and_save


def annotated():
    tracer = get_tracer()
    tracer.add_func_args("request", "abc")
    with tracer.log_event("inline-region"):
        tracer.log_instant("inline-instant", {"value": 7})
        tracer.log_var("inline-counter", 7)
        tracer.log_var("inline-text", "hello")


def run(output):
    with VizTracer(output_file=str(output), verbose=0):
        annotated()

    @trace_and_save(output_dir=str(output.parent), verbose=0)
    def saved_call():
        return 42

    saved_call()


if __name__ == "__main__":
    multiprocessing.set_start_method("spawn")
    run(Path(sys.argv[1]))
