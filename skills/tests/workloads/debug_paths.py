"""Two paths to target; bad raises, is swallowed, and is logged once.

A consumer waits on an empty queue and a contender attempts an owned lock.
Named instants establish handoff order independent of scheduler timings.
"""

import queue
import sys
import threading
import time

from viztracer import get_tracer


def target(value):
    if value == "bad":
        raise ValueError("bad input")
    return value.upper()


def good_path():
    return target("good")


def bad_path():
    try:
        return target("bad")
    except ValueError:
        get_tracer().log_instant("swallowed", args={"kind": "bad"})
        print("caught bad")
        return None


def main():
    good_path()
    if "fixed" in sys.argv:
        good_path()
    else:
        bad_path()
    lock = threading.Lock()
    held = threading.Event()
    attempting = threading.Event()
    consuming = threading.Event()
    items = queue.Queue()

    def holder():
        with lock:
            get_tracer().log_instant("held")
            held.set()
            attempting.wait()
            consuming.wait()
            time.sleep(0.03)

    def contender():
        held.wait()
        get_tracer().log_instant("attempting")
        attempting.set()
        lock.acquire()
        get_tracer().log_instant("acquired")
        lock.release()
        items.put("done")

    def consumer():
        get_tracer().log_instant("waiting")
        consuming.set()
        items.get()
        get_tracer().log_instant("received")

    threads = [
        threading.Thread(target=f, name=f.__name__)
        for f in (holder, contender, consumer)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


if __name__ == "__main__":
    main()
