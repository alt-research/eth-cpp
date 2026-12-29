// Differential reference driver. Build inside the pinned Go Ethereum module.
package main

import (
	"context"
	"encoding/json"
	"fmt"
	"github.com/ethereum/go-ethereum/common"
	"github.com/ethereum/go-ethereum/common/hexutil"
	"github.com/ethereum/go-ethereum/core"
	"github.com/ethereum/go-ethereum/core/stateless"
	"github.com/ethereum/go-ethereum/core/types"
	"github.com/ethereum/go-ethereum/core/vm"
	"github.com/ethereum/go-ethereum/params"
	"github.com/ethereum/go-ethereum/rlp"
	"os"
)

func check(name string) error {
	var input struct {
		Block   hexutil.Bytes
		Witness stateless.ExtWitness
	}
	data, err := os.ReadFile(name)
	if err != nil {
		return err
	}
	if err = json.Unmarshal(data, &input); err != nil {
		return err
	}
	var b types.Block
	if err = rlp.DecodeBytes(input.Block, &b); err != nil {
		return err
	}
	var witness stateless.Witness
	if err = witness.FromExtWitness(&input.Witness); err != nil {
		return err
	}
	hash := b.ParentHash()
	for _, parent := range witness.Headers {
		if parent.Hash() != hash {
			return fmt.Errorf("witness header mismatch")
		}
		hash = parent.ParentHash
	}
	header := b.Header()
	header.Root, header.ReceiptHash = common.Hash{}, common.Hash{}
	root, receipts, err := core.ExecuteStateless(context.Background(), params.MainnetChainConfig, vm.Config{}, b.WithSeal(header), &witness)
	if err != nil {
		return err
	}
	if root != b.Root() || receipts != b.ReceiptHash() {
		return fmt.Errorf("root mismatch")
	}
	fmt.Printf("%d %s is valid, with %d gas\n", b.NumberU64(), b.Hash(), b.GasUsed())
	return nil
}
func main() {
	for _, file := range os.Args[1:] {
		if err := check(file); err != nil {
			fmt.Fprintln(os.Stderr, file, err)
			os.Exit(1)
		}
	}
}
