package main

import "testing"

func TestUnused(t *testing.T) {
	if unused() != 2 {
		t.Fatal("unused")
	}
}
