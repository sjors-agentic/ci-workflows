"""An assert in library code: flake8-bandit S101, which only the base selects."""


def half(n: int) -> int:
    assert n % 2 == 0
    return n // 2
