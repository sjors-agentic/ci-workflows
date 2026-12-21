//! Deterministic, CPU-bound benchmarks. They measure; none asserts a time.

fn fib(n: u32) -> u64 {
    if n < 2 {
        u64::from(n)
    } else {
        fib(n - 1) + fib(n - 2)
    }
}

#[divan::bench]
fn fib_18() -> u64 {
    fib(divan::black_box(18))
}

#[divan::bench]
fn sort_2000() -> Vec<u32> {
    let mut data: Vec<u32> = (0..2000).map(|i| (i * 7919) % 10007).collect();
    data.sort_unstable();
    divan::black_box(data)
}

fn main() {
    divan::main();
}
