"""Known-answer workload for the overhead tests: wall time spent waiting.

`wait` calls `time.sleep(0.001)` N times (default 200; argv[1] overrides).
Its run time is about N milliseconds of sleep, so the tracing cost of the
N calls is a tiny share of the wall time.
"""

import sys
import time


def wait():
    time.sleep(0.001)


def main(n):
    for _ in range(n):
        wait()


if __name__ == "__main__":
    size = int(sys.argv[1]) if len(sys.argv) > 1 else 200
    main(size)
