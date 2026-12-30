package main

import "github.com/erigontech/erigon/execution/types"

func derive(raw [][]byte) [32]byte {
	return types.DeriveSha(types.BinaryTransactions(raw))
}
