"""Known-answer workload for the overhead tests: deep, call-heavy recursion.

`fib(n)` makes 2*fib(n+1) - 1 calls. For the default n = 27 (argv[1]
overrides) that is 635,621 calls, and the deepest `fib` frame is at depth 27.
"""

import sys


def fib(n):
    return n if n < 2 else fib(n - 1) + fib(n - 2)


if __name__ == "__main__":
    size = int(sys.argv[1]) if len(sys.argv) > 1 else 27
    print(fib(size))
