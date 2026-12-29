// Build under pinned Geth. Exchange witnesses with tools/geth_stateless.py.
package main

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"

	"github.com/ethereum/go-ethereum/common"
	"github.com/ethereum/go-ethereum/common/hexutil"
	"github.com/ethereum/go-ethereum/consensus/beacon"
	"github.com/ethereum/go-ethereum/consensus/ethash"
	"github.com/ethereum/go-ethereum/core"
	"github.com/ethereum/go-ethereum/core/rawdb"
	"github.com/ethereum/go-ethereum/core/stateless"
	"github.com/ethereum/go-ethereum/core/types"
	"github.com/ethereum/go-ethereum/core/vm"
	"github.com/ethereum/go-ethereum/rlp"
)

func run(genesis, chain string) error {
	data, err := os.ReadFile(genesis)
	if err != nil {
		return err
	}
	var spec core.Genesis
	if err := json.Unmarshal(data, &spec); err != nil {
		return err
	}
	cfg := core.DefaultConfig().WithStateScheme(rawdb.HashScheme)
	cfg.SnapshotLimit = 0
	db := rawdb.NewMemoryDatabase()
	defer db.Close()
	bc, err := core.NewBlockChain(db, &spec, beacon.New(ethash.NewFaker()), cfg)
	if err != nil {
		return err
	}
	defer bc.Stop()
	input, err := os.Open(chain)
	if err != nil {
		return err
	}
	defer input.Close()
	blocks := rlp.NewStream(bufio.NewReader(input), 0)
	incoming := json.NewDecoder(os.Stdin)
	output := json.NewEncoder(os.Stdout)
	for {
		b := new(types.Block)
		if err := blocks.Decode(b); err == io.EOF {
			return nil
		} else if err != nil {
			return err
		}
		if b.ParentHash() != bc.CurrentBlock().Hash() {
			return errors.New("disconnected chain")
		}
		w, err := bc.InsertBlockWithoutSetHead(context.Background(), b, true)
		if err != nil {
			return fmt.Errorf("block %d: %w", b.NumberU64(), err)
		}
		if w == nil {
			return errors.New("missing witness")
		}
		if _, err = bc.SetCanonical(b); err != nil {
			return err
		}
		encoded, err := rlp.EncodeToBytes(w)
		if err != nil {
			return err
		}
		if err = output.Encode(struct {
			Hash    common.Hash
			Witness hexutil.Bytes
		}{b.Hash(), encoded}); err != nil {
			return err
		}

		// Repeat the reverse direction with no access to the importer's state.
		var external hexutil.Bytes
		if err := incoming.Decode(&external); err != nil {
			return err
		}
		var other stateless.Witness
		if err := rlp.DecodeBytes(external, &other); err != nil {
			return err
		}
		if other.Headers[0].Hash() != b.ParentHash() {
			return errors.New("witness parent mismatch")
		}
		header := b.Header()
		header.Root, header.ReceiptHash = common.Hash{}, common.Hash{}
		state, receipts, err := core.ExecuteStateless(context.Background(), spec.Config, vm.Config{}, b.WithSeal(header), &other)
		if err != nil {
			return fmt.Errorf("replay block %d: %w", b.NumberU64(), err)
		}
		if state != b.Root() || receipts != b.ReceiptHash() {
			return fmt.Errorf("replay block %d root mismatch", b.NumberU64())
		}
		if err = output.Encode([]common.Hash{state, receipts}); err != nil {
			return err
		}
	}
}

func main() {
	if len(os.Args) != 3 {
		fmt.Fprintln(os.Stderr, "usage: geth-witnesses genesis.json chain.rlp")
		os.Exit(2)
	}
	if err := run(os.Args[1], os.Args[2]); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
