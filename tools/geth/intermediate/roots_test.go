// Run as an overlay in the pinned go-ethereum eth/tracers package.
package tracers

import (
	"context"
	"encoding/json"
	"io"
	"os"
	"testing"

	"github.com/ethereum/go-ethereum/common"
	"github.com/ethereum/go-ethereum/consensus/beacon"
	"github.com/ethereum/go-ethereum/consensus/ethash"
	"github.com/ethereum/go-ethereum/core"
	"github.com/ethereum/go-ethereum/core/rawdb"
	"github.com/ethereum/go-ethereum/core/types"
	"github.com/ethereum/go-ethereum/rlp"
)

func TestDevp2pIntermediateRoots(t *testing.T) {
	const data = "../../cmd/devp2p/internal/ethtest/testdata/"
	fail := func(err error) {
		t.Helper()
		if err != nil {
			t.Fatal(err)
		}
	}
	genesis, err := os.ReadFile(data + "genesis.json")
	fail(err)
	var spec core.Genesis
	fail(json.Unmarshal(genesis, &spec))
	engine := beacon.New(ethash.NewFaker())
	db := rawdb.NewMemoryDatabase()
	defer db.Close()
	config := core.DefaultConfig().WithArchive(true).WithStateScheme(rawdb.HashScheme)
	chain, err := core.NewBlockChain(db, &spec, engine, config)
	fail(err)
	defer chain.Stop()
	backend := &testBackend{chainConfig: spec.Config, engine: engine, chaindb: db, chain: chain}
	api := NewAPI(backend)
	f, err := os.Open(data + "chain.rlp")
	fail(err)
	defer f.Close()
	stream := rlp.NewStream(f, 0)
	byHash := make(map[common.Hash][]common.Hash)
	total := 0
	for {
		var block types.Block
		if err := stream.Decode(&block); err == io.EOF {
			break
		} else {
			fail(err)
		}
		if block.NumberU64() != uint64(len(byHash)+1) || block.ParentHash() != chain.CurrentBlock().Hash() {
			t.Fatalf("disconnected block %d", block.NumberU64())
		}
		_, err = chain.InsertChain(types.Blocks{&block})
		fail(err)
		roots, err := api.IntermediateRoots(context.Background(), block.Hash(), nil)
		fail(err)
		if len(roots) != len(block.Transactions()) {
			t.Fatalf("incomplete trace at block %d", block.NumberU64())
		}
		byHash[block.Hash()] = roots
		total += len(roots)
	}
	if len(byHash) != 600 || total != 612 {
		t.Fatalf("unexpected corpus of %d blocks and %d roots", len(byHash), total)
	}
	out, err := os.OpenFile(os.Getenv("ETHCPP_ROOTS"), os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	fail(err)
	fail(json.NewEncoder(out).Encode(byHash))
	fail(out.Close())
}
