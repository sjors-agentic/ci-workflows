//! Fixture crate.

/// Parses a number, or returns zero.
#[must_use]
pub fn parse(text: &str) -> u32 {
    text.parse().unwrap_or(0)
}

#[cfg(test)]
mod tests {
    // clippy.toml's allow-unwrap-in-tests lets a test unwrap.
    #[test]
    fn parses() {
        let n: u32 = "7".parse().unwrap();
        assert_eq!(super::parse("7"), n);
    }
}
