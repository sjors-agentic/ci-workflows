"""PERF401 (a loop that only appends) and RET505 (else after return): hygiene rules."""


def squares(xs: list[int]) -> list[int]:
    out = []
    for x in xs:
        out.append(x * x)
    return out


def sign(n: int) -> int:
    if n < 0:
        return -1
    else:
        return 1
