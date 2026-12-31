"""Known-answer workload for the overhead tests: few heavy calls.

`crunch` runs a pure-Python loop with no calls inside it. `main` calls it
CALLS times (default 10; argv[1]) with LOOP iterations each (default
2_000_000; argv[2]). The trace has CALLS calls to `crunch`, so tracing adds
almost nothing to the run time.
"""

import sys


def crunch(n):
    total = 0
    for i in range(n):
        total += i * i
    return total


def main(calls, loop):
    total = 0
    for _ in range(calls):
        total += crunch(loop)
    return total


if __name__ == "__main__":
    calls = int(sys.argv[1]) if len(sys.argv) > 1 else 10
    loop = int(sys.argv[2]) if len(sys.argv) > 2 else 2_000_000
    print(main(calls, loop))
