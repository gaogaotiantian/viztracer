"""Known-answer workload for the skill tests.

`crunch` spends most of its time in a pure-Python loop, so it is the
self-time leader. `tiny` is called exactly 5000 times. `main` sleeps 50 ms.
"""

import time


def tiny(i):
    return i * 2


def crunch(n):
    total = 0
    for _ in range(n):
        total += 1
    return total


def batch(size):
    for i in range(200):
        tiny(i)
    return crunch(size)


def main():
    for _ in range(25):
        batch(200_000)
    time.sleep(0.05)


if __name__ == "__main__":
    main()
