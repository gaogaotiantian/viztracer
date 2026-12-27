"""Known-answer workload for the overhead tests: C calls in a Python loop.

Each of the N iterations (default 1_000_000; argv[1] overrides) calls the
builtins `abs`, `len` and `min` once, so there are exactly 3*N C calls and
no other calls except `main`. `ignore_c_function` removes them from the trace.
"""

import sys


def main(n):
    text = "x" * 8
    total = 0
    for i in range(n):
        total += abs(i - 5) + len(text) + min(i, 3)
    return total


if __name__ == "__main__":
    size = int(sys.argv[1]) if len(sys.argv) > 1 else 1_000_000
    print(main(size))
