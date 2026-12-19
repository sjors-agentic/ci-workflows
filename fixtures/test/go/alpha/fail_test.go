//go:build fail

package alpha

import "testing"

// TestFails fails on purpose; the self-test's red case builds with -tags=fail.
func TestFails(t *testing.T) {
	t.Fatal("the fail build tag makes this test fail")
}
