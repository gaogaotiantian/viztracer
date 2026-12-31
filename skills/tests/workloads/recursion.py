"""Known-answer workload for the skill tests.

fib(12) makes 2 * fib(13) - 1 = 465 calls and nests 12 frames deep.
"""


def fib(n):
    if n < 2:
        return n
    return fib(n - 1) + fib(n - 2)


def main():
    return fib(12)


if __name__ == "__main__":
    main()
