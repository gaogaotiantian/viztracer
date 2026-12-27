"""Known answers: outer calls inner, which calls helper once and returns 3."""

from options_helper import helper


def inner(value):
    count = helper() + value
    return count


def outer():
    return inner(0)


outer()
