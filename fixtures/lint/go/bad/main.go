// Lint fixture: a Printf verb mismatch on purpose.
package main

import "fmt"

func main() {
	fmt.Printf("%d\n", "not a number")
}
