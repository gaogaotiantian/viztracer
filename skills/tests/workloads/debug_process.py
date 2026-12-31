"""A parent sends an item to a child, which sends a reply back.

The four markers give a known happens-before order across processes.
"""

import multiprocessing

from viztracer import get_tracer


def child(inbox, outbox):
    inbox.get()
    get_tracer().log_instant("child received")
    get_tracer().log_instant("child sending")
    outbox.put("reply")


def main():
    ctx = multiprocessing.get_context("spawn")
    inbox, outbox = ctx.Queue(), ctx.Queue()
    worker = ctx.Process(target=child, args=(inbox, outbox))
    worker.start()
    get_tracer().log_instant("parent sending")
    inbox.put("work")
    outbox.get()
    get_tracer().log_instant("parent received")
    worker.join()


if __name__ == "__main__":
    main()
