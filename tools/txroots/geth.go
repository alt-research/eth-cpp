package main

import (
	"bytes"
	"github.com/ethereum/go-ethereum/core/types"
	"github.com/ethereum/go-ethereum/trie"
)

type binaryTxs [][]byte

func (t binaryTxs) Len() int                             { return len(t) }
func (t binaryTxs) EncodeIndex(i int, dst *bytes.Buffer) { dst.Write(t[i]) }

// DeriveSha resets the hasher on every call.
var hasher = trie.NewStackTrie(nil)

func derive(raw [][]byte) [32]byte {
	return types.DeriveSha(binaryTxs(raw), hasher)
}
