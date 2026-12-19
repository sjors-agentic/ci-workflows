// Package fixture is a golangci-lint preset fixture.
package fixture

// Classify has a cyclomatic complexity of 13: gocyclo, which only the preset enables, allows 12.
func Classify(n int) string {
	switch {
	case n == 1:
		return "one"
	case n == 2:
		return "two"
	case n == 3:
		return "three"
	case n == 4:
		return "four"
	case n == 5:
		return "five"
	case n == 6:
		return "six"
	case n == 7:
		return "seven"
	case n == 8:
		return "eight"
	case n == 9:
		return "nine"
	case n == 10:
		return "ten"
	case n == 11:
		return "eleven"
	case n == 12:
		return "twelve"
	}
	return "many"
}
