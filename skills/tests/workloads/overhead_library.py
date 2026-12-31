"""Known-answer workload for the overhead tests: a small user layer over a
pure-Python library.

`step` is the only function in this file and is called N times (default
20_000; argv[1] overrides). Each call does two `Fraction` operations, and
`fractions` is pure Python, so the run makes many more library calls than
`step` calls. With `--include_files` set to this file, the trace keeps only
`main` and `step` (N + 1 calls); the library calls are still hooked.
The result is the sum of 1/k + 1/(k+1) for k in 1..N.
"""

import sys
from fractions import Fraction


def step(k):
    return Fraction(1, k) + Fraction(1, k + 1)


def main(n):
    total = Fraction(0)
    for k in range(1, n + 1):
        total += step(k)
    return total


if __name__ == "__main__":
    size = int(sys.argv[1]) if len(sys.argv) > 1 else 20_000
    print(float(main(size)))
