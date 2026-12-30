// Time an actual client list-root implementation on already encoded transactions.
package main

import (
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"strconv"
	"time"
)

func number(s string) int {
	n, err := strconv.Atoi(s)
	if err != nil || n < 1 {
		panic("expected positive count")
	}
	return n
}

func decode(s string) []byte {
	if len(s) < 4 || s[:2] != "0x" {
		panic("missing hex data")
	}
	b, err := hex.DecodeString(s[2:])
	if err != nil {
		panic(err)
	}
	return b
}

type block struct {
	Root string
	Txs  []string
	want [32]byte
	raw  [][]byte
}

func main() {
	var blocks []block
	if err := json.NewDecoder(os.Stdin).Decode(&blocks); err != nil {
		panic(err)
	}
	if len(blocks) == 0 {
		panic("empty corpus")
	}
	for i := range blocks {
		b := &blocks[i]
		root := decode(b.Root)
		if len(root) != 32 {
			panic("bad root")
		}
		copy(b.want[:], root)
		for _, tx := range b.Txs {
			b.raw = append(b.raw, decode(tx))
		}
		b.Txs = nil
	}
	run := func(count int) {
		for range count {
			for i := range blocks {
				b := &blocks[i]
				if derive(b.raw) != b.want {
					panic(fmt.Sprintf("root mismatch at offset %d", i))
				}
			}
		}
	}
	run(number(os.Args[1]))
	count := number(os.Args[2])
	start := time.Now()
	run(count)
	fmt.Println(time.Since(start).Nanoseconds())
}
