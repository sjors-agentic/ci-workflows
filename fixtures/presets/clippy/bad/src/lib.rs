//! Fixture crate.

/// Parses a number. The baseline's `unwrap_used` rejects the unwrap in library code.
#[must_use]
pub fn parse(text: &str) -> u32 {
    text.parse().unwrap()
}
