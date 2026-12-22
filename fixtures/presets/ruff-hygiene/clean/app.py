"""The same behaviour, written without the needless work."""


def squares(xs: list[int]) -> list[int]:
    return [x * x for x in xs]


def sign(n: int) -> int:
    if n < 0:
        return -1
    return 1
