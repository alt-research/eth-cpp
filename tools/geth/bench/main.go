// Imports local blocks through pinned Geth's archive insertion path.
// See tools/bench_history.py for build setup.
package main

/*
#cgo CXXFLAGS: -std=c++20
#cgo LDFLAGS: ${SRCDIR}/libethash_verifier.a
#include <stdint.h>
int verify_seal(int64_t, uint64_t, const uint8_t*, const uint8_t*, uint64_t);
*/
import "C"

import (
	"bufio"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"math/big"
	"os"
	"runtime"
	"sync"
	"time"
	"unsafe"

	"github.com/ethereum/go-ethereum/consensus/ethash"
	"github.com/ethereum/go-ethereum/core"
	"github.com/ethereum/go-ethereum/core/rawdb"
	"github.com/ethereum/go-ethereum/core/types"
	"github.com/ethereum/go-ethereum/ethdb"
	"github.com/ethereum/go-ethereum/ethdb/leveldb"
	"github.com/ethereum/go-ethereum/params"
	"github.com/ethereum/go-ethereum/rlp"
)

const lastPoW = 15537393

func checkHeader(engine *ethash.Ethash, h *types.Header) error {
	if h.Number == nil || h.Number.Sign() <= 0 || !h.Number.IsInt64() || h.Number.Int64() > lastPoW ||
		h.Difficulty == nil || !h.Difficulty.IsUint64() || h.Difficulty.Sign() <= 0 ||
		h.WithdrawalsHash != nil || h.ExcessBlobGas != nil || h.BlobGasUsed != nil ||
		h.ParentBeaconRoot != nil || h.RequestsHash != nil || h.BlockAccessListHash != nil || h.SlotNumber != nil {
		return errors.New("expected mainnet PoW header")
	}
	preimage, mix := engine.SealHash(h), h.MixDigest
	result := C.verify_seal(C.int64_t(h.Number.Int64()), C.uint64_t(h.Difficulty.Uint64()),
		(*C.uint8_t)(unsafe.Pointer(&preimage[0])), (*C.uint8_t)(unsafe.Pointer(&mix[0])), C.uint64_t(h.Nonce.Uint64()))
	if result != 1 {
		return fmt.Errorf("Ethash verification of #%s failed (status %d)", h.Number, result)
	}
	return nil
}

// Geth no longer verifies real PoW seals. Verify both block and ommer
// headers before giving the same group to its normal consensus checks.
func checkSeals(engine *ethash.Ethash, blocks types.Blocks) error {
	workers := min(runtime.GOMAXPROCS(0), len(blocks))
	errs := make([]error, workers)
	var wg sync.WaitGroup
	for id := range workers {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for i := id; i < len(blocks); i += workers {
				b := blocks[i]
				if errs[id] = checkHeader(engine, b.Header()); errs[id] != nil {
					return
				}
				for _, h := range b.Uncles() {
					if errs[id] = checkHeader(engine, h); errs[id] != nil {
						return
					}
				}
			}
		}()
	}
	wg.Wait()
	return errors.Join(errs...)
}

func insert(db ethdb.Database, input, parentTD string, groupLimit int) (map[string]any, error) {
	file, err := os.Open(input)
	if err != nil {
		return nil, err
	}
	defer file.Close()
	engine := ethash.NewFaker() // checks header rules and ommers, seals supplied above
	cfg := core.DefaultConfig().WithArchive(true).WithStateScheme(rawdb.HashScheme)
	cfg.SnapshotLimit = 0
	cfg.TrieCleanLimit = 64
	cfg.TrieDirtyLimit = 0
	cfg.TxLookupLimit = 0
	bc, err := core.NewBlockChain(db, core.DefaultGenesisBlock(), engine, cfg)
	if err != nil {
		return nil, err
	}
	defer bc.Stop()
	head := bc.CurrentBlock()
	td := new(big.Int).Set(head.Difficulty)
	if head.Number.Sign() == 0 {
		if head.Hash() != params.MainnetGenesisHash || parentTD != "" {
			return nil, errors.New("unexpected mainnet genesis or parent TD")
		}
	} else if _, ok := td.SetString(parentTD, 0); !ok || td.Sign() <= 0 {
		return nil, errors.New("missing prior run total difficulty")
	}
	var count, ommers, txs int
	var sealTime, insertTime time.Duration
	stream := rlp.NewStream(bufio.NewReader(file), 0)
	for {
		blocks := make(types.Blocks, 0, groupLimit)
		for size := uint64(0); len(blocks) < cap(blocks) && size < 32<<20; {
			kind, length, err := stream.Kind()
			if err == io.EOF {
				break
			}
			if err != nil || kind != rlp.List || length < 56 || length > 32<<20 {
				return nil, fmt.Errorf("invalid RLP block after #%s", head.Number)
			}
			b := new(types.Block)
			if err := stream.Decode(b); err != nil {
				return nil, err
			}
			if len(blocks) == 0 && (b.NumberU64() != head.Number.Uint64()+1 || b.ParentHash() != head.Hash()) {
				return nil, fmt.Errorf("block #%d does not extend current head", b.NumberU64())
			}
			blocks = append(blocks, b)
			size += rlp.ListSize(length)
		}
		if len(blocks) == 0 {
			break
		}
		start := time.Now()
		if err := checkSeals(engine, blocks); err != nil {
			return nil, err
		}
		sealTime += time.Since(start)
		start = time.Now()
		if n, err := bc.InsertChain(blocks); err != nil {
			return nil, fmt.Errorf("insert at offset %d: %w", count+n, err)
		}
		insertTime += time.Since(start)
		head = bc.CurrentBlock()
		if head.Hash() != blocks[len(blocks)-1].Hash() {
			return nil, errors.New("canonical head failed to advance")
		}
		for _, b := range blocks {
			td.Add(td, b.Difficulty())
			count++
			ommers += len(b.Uncles())
			txs += len(b.Transactions())
		}
	}
	if count == 0 {
		return nil, errors.New("empty history")
	}
	return map[string]any{
		"number": head.Number.Uint64(), "hash": head.Hash(), "stateRoot": head.Root,
		"totalDifficulty": "0x" + td.Text(16), "imported": count, "alreadyPresent": 0,
		"ommers": ommers, "transactions": txs,
		"sealSeconds": sealTime.Seconds(), "insertSeconds": insertTime.Seconds(),
	}, nil
}

// Reopen the closed database outside the timed interval. Geth's compact
// storage receipts need their consensus fields restored before encoding.
func check(db ethdb.Database, first uint64) (map[string]any, error) {
	head := rawdb.ReadHeadBlockHash(db)
	last, ok := rawdb.ReadHeaderNumber(db, head)
	if !ok || last < first || last > lastPoW || rawdb.ReadCanonicalHash(db, last) != head {
		return nil, errors.New("invalid persisted head")
	}
	digest := sha256.New()
	var txs int
	for i := first; i <= last; i++ {
		hash := rawdb.ReadCanonicalHash(db, i)
		h := rawdb.ReadHeader(db, hash, i)
		if h == nil || h.Hash() != hash || h.Number.Uint64() != i {
			return nil, fmt.Errorf("missing canonical header #%d", i)
		}
		receipts := rawdb.ReadReceipts(db, hash, i, h.Time, params.MainnetChainConfig)
		if receipts == nil {
			return nil, fmt.Errorf("missing receipts #%d", i)
		}
		if err := rlp.Encode(digest, h); err != nil {
			return nil, err
		}
		if err := rlp.Encode(digest, receipts); err != nil {
			return nil, err
		}
		txs += len(receipts)
	}
	return map[string]any{"hash": head, "number": last, "transactions": txs,
		"sha256": fmt.Sprintf("%x", digest.Sum(nil))}, nil
}

func run() (report map[string]any, err error) {
	dir := flag.String("data", "", "temporary Geth database")
	input := flag.String("chain", "", "mainnet PoW RLP stream")
	parentTD := flag.String("parent-td", "", "total difficulty from the seed import")
	first := flag.Uint64("check", 0, "read-only verification starting at this block")
	groupLimit := flag.Int("commit-interval", 128, "maximum blocks per InsertChain call")
	flag.Parse()
	if *groupLimit < 1 || *groupLimit > 512 {
		return nil, errors.New("commit interval must be 1..512")
	}
	if *dir == "" || (*input == "") != (*first > 0) || flag.NArg() != 0 {
		return nil, errors.New("expected -data DIR and either -chain FILE or -check FIRST")
	}
	kv, err := leveldb.New(*dir, 64, 64, "", *first > 0)
	if err != nil {
		return nil, err
	}
	db := rawdb.NewDatabase(kv)
	defer func() { err = errors.Join(err, db.Close()) }()
	if *first > 0 {
		return check(db, *first)
	}
	return insert(db, *input, *parentTD, *groupLimit)
}

func main() {
	report, err := run()
	if err == nil {
		err = json.NewEncoder(os.Stdout).Encode(report)
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
