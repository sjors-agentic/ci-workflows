"""Typecheck fixture: a str passed where an int is expected, on purpose."""


def double(n: int) -> int:
    return n * 2


print(double("two"))
