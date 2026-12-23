"""A caller whose hygiene root is the workspace root (self-test-hygiene.yml hygiene-root)."""


def add(a: int, b: int) -> int:
    return a + b


print(add(1, 2))
