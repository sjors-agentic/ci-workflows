"""Deterministic, CPU-bound benchmarks. They measure; none asserts a time."""

import os
import platform

import pytest

ARCH = os.environ.get("CODSPEED_BENCH_ARCH", platform.machine())


def fib(n: int) -> int:
    return n if n < 2 else fib(n - 1) + fib(n - 2)


@pytest.mark.parametrize("arch", [ARCH])
def test_fib(benchmark, arch):
    assert benchmark(fib, 18) == 2584


@pytest.mark.parametrize("arch", [ARCH])
def test_sort(benchmark, arch):
    data = [(i * 7919) % 10007 for i in range(2000)]
    assert benchmark(sorted, data)[0] == 0
