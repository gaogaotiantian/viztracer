"""Known answers: after fork the child ignores C functions; the parent does not."""

import multiprocessing
import sys

from viztracer import VizTracer


def afterfork(tracer):
    tracer.ignore_c_function = True


def child():
    len([1, 2, 3])


def run(path):
    with VizTracer(output_file=path, verbose=0, ignore_multiprocess=False) as tracer:
        tracer.set_afterfork(afterfork)
        len([1, 2, 3])
        process = multiprocessing.get_context("fork").Process(target=child)
        process.start()
        process.join()


if __name__ == "__main__":
    run(sys.argv[1])
