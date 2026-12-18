// setup-ci fixture: one module dependency, so the module cache has content.
package main

import (
	"fmt"

	"github.com/google/uuid"
)

func main() {
	fmt.Println(uuid.NewSHA1(uuid.NameSpaceURL, []byte("ciwf")).String())
}
