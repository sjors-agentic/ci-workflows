package main

import "fmt"

func main() {
	fmt.Println(used())
}

func used() int { return 1 }

func unused() int { return 2 }
