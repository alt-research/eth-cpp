// Read raw key/value histories and emit Geth roots without touching a disk chain.
package main

import (
	"bufio"
	"bytes"
	"encoding/json"
	"log"
	"os"
	"sort"

	"github.com/ethereum/go-ethereum/common/hexutil"
	"github.com/ethereum/go-ethereum/core/rawdb"
	"github.com/ethereum/go-ethereum/trie"
	"github.com/ethereum/go-ethereum/triedb"
)

type history struct {
	ID      string             `json:"id"`
	Entries [][2]hexutil.Bytes `json:"trie"`
}

func check(err error) {
	if err != nil {
		log.Fatal(err)
	}
}

func root(db *triedb.Database, test history) string {
	t := trie.NewEmpty(db)
	last := make(map[string][]byte)
	for i, pair := range test.Entries {
		k, v := pair[0], pair[1]
		if len(v) == 0 {
			check(t.Delete(k))
		} else {
			check(t.Update(k, v))
		}
		got, err := t.Get(k)
		check(err)
		if !bytes.Equal(got, v) {
			log.Fatalf("%s: get after edit %d disagrees", test.ID, i)
		}
		last[string(k)] = v
	}
	// Rebuild from only the surviving pairs in lexical order. This also
	// checks that later edits preserved earlier keys and removed deleted keys.
	result := t.Hash()
	keys := make([]string, 0, len(last))
	for k := range last {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	fresh := trie.NewEmpty(db)
	for _, k := range keys {
		got, err := t.Get([]byte(k))
		check(err)
		if !bytes.Equal(got, last[k]) {
			log.Fatalf("%s: final read disagrees at %x", test.ID, k)
		}
		if len(got) > 0 {
			check(fresh.Update([]byte(k), got))
		}
	}
	if fresh.Hash() != result {
		log.Fatalf("%s: rebuilt root differs", test.ID)
	}
	return result.Hex()
}

func main() {
	db := triedb.NewDatabase(rawdb.NewMemoryDatabase(), nil)
	defer db.Close()
	in := bufio.NewScanner(os.Stdin)
	in.Buffer(make([]byte, 4096), 1<<20)
	out := json.NewEncoder(os.Stdout)
	for in.Scan() {
		var test history
		check(json.Unmarshal(in.Bytes(), &test))
		check(out.Encode([2]string{test.ID, root(db, test)}))
	}
	check(in.Err())
}
