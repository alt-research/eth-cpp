// Offline reference importer for geth_import_bench.py.
package main

import (
	"context"
	"encoding/json"
	"os"
	"runtime"
	"strconv"
	"syscall"
	"time"

	"github.com/ethereum/go-ethereum/beacon/engine"
	"github.com/ethereum/go-ethereum/common"
	"github.com/ethereum/go-ethereum/common/hexutil"
	"github.com/ethereum/go-ethereum/consensus/beacon"
	"github.com/ethereum/go-ethereum/consensus/ethash"
	"github.com/ethereum/go-ethereum/core"
	"github.com/ethereum/go-ethereum/core/rawdb"
	"github.com/ethereum/go-ethereum/core/types"
	"github.com/ethereum/go-ethereum/ethdb/pebble"
)

func must(err error) {
	if err != nil {
		panic(err)
	}
}

func cpu() float64 {
	var u syscall.Rusage
	must(syscall.Getrusage(syscall.RUSAGE_SELF, &u))
	return float64(u.Utime.Nano()+u.Stime.Nano()) / 1e9
}

type timer struct {
	Wall float64 `json:"wall"`
	CPU  float64 `json:"cpu"`
}

func (t *timer) run(f func()) {
	begin, start := time.Now(), cpu()
	f()
	t.CPU += cpu() - start
	t.Wall += time.Since(begin).Seconds()
}

type payload struct {
	data     engine.ExecutableData
	hashes   []common.Hash
	parent   *common.Hash
	requests [][]byte
}

func load(path string, dest any) {
	raw, err := os.ReadFile(path)
	must(err)
	must(json.Unmarshal(raw, dest))
}

func main() {
	syncWrites := len(os.Args) == 6 && os.Args[5] == "--sync-writes"
	if len(os.Args) != 5 && !syncWrites {
		panic("expected genesis, payloads, fresh directory, workers and optional --sync-writes")
	}
	workers, err := strconv.Atoi(os.Args[4])
	must(err)
	if workers < 1 || workers > 64 {
		panic("expected 1..64 workers")
	}
	runtime.GOMAXPROCS(workers)
	var spec core.Genesis
	var calls []struct{ Params []json.RawMessage }
	load(os.Args[1], &spec)
	load(os.Args[2], &calls)
	inputs := make([]payload, len(calls)-1) // Skip genesis.
	for i, call := range calls[1:] {
		p := &inputs[i]
		must(json.Unmarshal(call.Params[0], &p.data))
		if len(call.Params) >= 3 {
			must(json.Unmarshal(call.Params[1], &p.hashes))
			must(json.Unmarshal(call.Params[2], &p.parent))
		}
		if len(call.Params) == 4 {
			var req []hexutil.Bytes
			must(json.Unmarshal(call.Params[3], &req))
			p.requests = make([][]byte, len(req))
			for j, b := range req {
				p.requests[j] = b
			}
		}
	}
	dir := os.Args[3]
	must(os.Mkdir(dir, 0700))
	cfg := core.DefaultConfig().WithArchive(true).WithStateScheme(rawdb.HashScheme)
	cfg.SnapshotLimit, cfg.TrieCleanLimit, cfg.TrieDirtyLimit, cfg.TxLookupLimit = 0, 64, 0, 0
	var chain *core.BlockChain
	var store *pebble.Database
	open := func() func() {
		kv, err := pebble.New(dir, 64, 64, "", false)
		must(err)
		store = kv
		db := rawdb.NewDatabase(kv)
		// Post-Merge test chain. Validate payloads using Geth's standard Beacon engine.
		chain, err = core.NewBlockChain(db, &spec, beacon.New(ethash.NewFaker()), cfg)
		must(err)
		return func() { chain.Stop(); must(db.Close()) }
	}
	finish := open()
	// A separate durability experiment. Leave Geth's normal write policy
	// untouched unless the caller explicitly requests both WAL barriers.
	barriers := 0
	barrier := func() {
		if syncWrites {
			must(store.SyncKeyValue())
			barriers++
		}
	}
	var total, submit, choose, close timer
	total.run(func() {
		for i, p := range inputs {
			var block *types.Block
			submit.run(func() {
				var err error
				block, err = engine.ExecutableDataToBlock(p.data, p.hashes, p.parent, p.requests)
				must(err)
				if chain.CurrentBlock().Hash() != block.ParentHash() || block.NumberU64() != uint64(i+1) {
					panic("disconnected payload")
				}
				_, err = chain.InsertBlockWithoutSetHead(context.Background(), block, false)
				must(err)
				barrier()
			})
			choose.run(func() {
				_, err := chain.SetCanonical(block)
				must(err)
				chain.SetSafe(block.Header())
				chain.SetFinalized(block.Header())
				barrier()
				if chain.CurrentBlock().Hash() != p.data.BlockHash {
					panic("forkchoice failed")
				}
			})
		}
		close.run(finish)
	})
	finish = open()
	defer finish()
	txs := 0
	for i, p := range inputs {
		h := chain.GetHeaderByNumber(uint64(i + 1))
		receipts := chain.GetReceiptsByHash(p.data.BlockHash)
		if h == nil || h.Hash() != p.data.BlockHash || h.Root != p.data.StateRoot ||
			h.ReceiptHash != p.data.ReceiptsRoot || len(receipts) != len(p.data.Transactions) {
			panic("stored block or receipts mismatch")
		}
		state, err := chain.StateAt(h.Root, h.Number, h.Time)
		must(err)
		state.GetBalance(common.Address{})
		must(state.Error())
		txs += len(receipts)
	}
	must(json.NewEncoder(os.Stdout).Encode(map[string]any{
		"blocks": len(inputs), "transactions": txs, "head": chain.CurrentBlock().Hash(),
		"walBarriers": barriers,
		"submit":      submit, "choose": choose, "close": close, "total": total,
	}))
}
