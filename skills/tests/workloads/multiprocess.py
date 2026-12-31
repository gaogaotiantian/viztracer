"""Start one child process with the given start method and wait for it.

The parent also runs a named thread first, so a child that inherited the
parent's thread names would show them.

Usage: python multiprocess.py <fork|spawn|forkserver>
"""

import multiprocessing
import sys
import threading
import time


def worker():
    time.sleep(0.01)


def child():
    time.sleep(0.01)


def main():
    thread = threading.Thread(target=worker, name="parent-thread")
    thread.start()
    thread.join()
    ctx = multiprocessing.get_context(sys.argv[1])
    process = ctx.Process(target=child, name="probe-process")
    process.start()
    process.join()


if __name__ == "__main__":
    main()
