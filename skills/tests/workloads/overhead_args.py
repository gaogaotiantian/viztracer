"""Known-answer workload for the overhead tests: large arguments.

`total` is called N times (default 100_000; argv[1] overrides) with the same
200-item list. With `--log_func_args`, every call takes a repr of that list,
so the logging cost grows with the size of the arguments, not the call count.
The result is N * sum(range(200)) = N * 19900.
"""

import sys

ITEMS = list(range(200))


def total(items):
    return sum(items)


def main(n):
    result = 0
    for _ in range(n):
        result += total(ITEMS)
    return result


if __name__ == "__main__":
    size = int(sys.argv[1]) if len(sys.argv) > 1 else 100_000
    print(main(size))
