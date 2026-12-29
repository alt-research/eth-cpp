// Check both sides of each request using the pinned execution-apis schemas.
package main

import (
	"encoding/json"
	"fmt"
	"io"
	"os"

	"github.com/ethereum/execution-apis/tools/spec"
)

func main() {
	schema, err := spec.Load(os.Args[1])
	if err != nil {
		panic(err)
	}
	input := json.NewDecoder(os.Stdin)
	output := json.NewEncoder(os.Stdout)
	for {
		var pair [2]json.RawMessage
		if err := input.Decode(&pair); err == io.EOF {
			return
		} else if err != nil {
			panic(err)
		}
		c := spec.NewChecker(schema)
		c.SetCheckArgs(true)
		msg := ""
		if err := c.Request(pair[0]); err != nil {
			msg = fmt.Sprintf("request: %v", err)
		} else if err := c.Response(pair[1]); err != nil {
			msg = fmt.Sprintf("response: %v", err)
		}
		if err := output.Encode(msg); err != nil {
			panic(err)
		}
	}
}
