//! Self-test fixture for actions/test and test.yml.

/// Adds two numbers.
///
/// ```
/// assert_eq!(ciwf_test_fixture::add(2, 3), 5);
/// ```
pub fn add(a: u32, b: u32) -> u32 {
    a + b
}

#[cfg(test)]
mod tests {
    #[test]
    fn case_01() {
        assert_eq!(super::add(1, 1), 2);
    }

    #[test]
    fn case_02() {
        assert_eq!(super::add(2, 1), 3);
    }

    #[test]
    fn case_03() {
        assert_eq!(super::add(3, 1), 4);
    }

    #[test]
    fn case_04() {
        assert_eq!(super::add(4, 1), 5);
    }

    #[test]
    fn case_05() {
        assert_eq!(super::add(5, 1), 6);
    }

    #[test]
    fn case_06() {
        assert_eq!(super::add(6, 1), 7);
    }

    #[test]
    fn case_07() {
        assert_eq!(super::add(7, 1), 8);
    }

    #[test]
    fn case_08() {
        assert_eq!(super::add(8, 1), 9);
    }

    #[test]
    fn case_09() {
        assert_eq!(super::add(9, 1), 10);
    }

    #[test]
    fn case_10() {
        assert_eq!(super::add(10, 1), 11);
    }

    #[test]
    fn case_11() {
        assert_eq!(super::add(11, 1), 12);
    }

    #[test]
    fn case_12() {
        assert_eq!(super::add(12, 1), 13);
    }

    #[cfg(feature = "extra")]
    #[test]
    fn extra_feature() {
        assert_eq!(super::add(20, 22), 42);
    }

    #[cfg(feature = "fail")]
    #[test]
    fn fails_on_purpose() {
        assert_eq!(super::add(1, 1), 3, "the fail feature makes this test fail");
    }
}
