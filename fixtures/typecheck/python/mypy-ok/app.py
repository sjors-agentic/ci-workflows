"""Type-checks under strict pyright and mypy."""


def double(n: int) -> int:
    return n * 2


print(double(2))
