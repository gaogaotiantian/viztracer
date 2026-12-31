"""Known-answer workload for the overhead tests: many tiny Python calls.

`add` is called exactly N times (default 1_000_000; argv[1] overrides). Its
body is one addition, so tracing costs a large share of its run time. The
result is N*(N-1)/2.
"""

import sys


def add(a, b):
    return a + b


def main(n):
    total = 0
    for i in range(n):
        total = add(total, i)
    return total


if __name__ == "__main__":
    size = int(sys.argv[1]) if len(sys.argv) > 1 else 1_000_000
    print(main(size))
