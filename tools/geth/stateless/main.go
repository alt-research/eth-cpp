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

	"github.com/ethereum/go-ethereum/beacon/engine"
	"github.com/ethereum/go-ethereum/common"
	"github.com/ethereum/go-ethereum/common/hexutil"
	"github.com/ethereum/go-ethereum/consensus/beacon"
	"github.com/ethereum/go-ethereum/consensus/ethash"
	"github.com/ethereum/go-ethereum/core"
	"github.com/ethereum/go-ethereum/core/rawdb"
	"github.com/ethereum/go-ethereum/core/stateless"
	"github.com/ethereum/go-ethereum/core/types"
	"github.com/ethereum/go-ethereum/core/vm"
	"github.com/ethereum/go-ethereum/crypto/kzg4844"
	"github.com/ethereum/go-ethereum/params"
	"github.com/ethereum/go-ethereum/rlp"
)

// Hive's pinned generator uses one fixed blob (hivechain/mod_txinvoke.go).
// The wire sidecar is absent from chain.rlp. Check every supplied commitment
// against the signed transaction before sending the wrapper to the pool.
func pooledBlob(b *types.Block, cfg *params.ChainConfig, side *types.BlobTxSidecar) (hexutil.Bytes, error) {
	for _, tx := range b.Transactions() {
		if tx.Type() != types.BlobTxType {
			continue
		}
		if len(side.Blobs) == 0 {
			blob := kzg4844.Blob{0x01}
			commitment, err := kzg4844.BlobToCommitment(&blob)
			if err != nil {
				return nil, err
			}
			proof, err := kzg4844.ComputeBlobProof(&blob, commitment)
			if err != nil {
				return nil, err
			}
			side.Blobs = []kzg4844.Blob{blob}
			side.Commitments = []kzg4844.Commitment{commitment}
			side.Proofs = []kzg4844.Proof{proof}
		}
		if err := side.ValidateBlobCommitmentHashes(tx.BlobHashes()); err != nil {
			return nil, err
		}
		if cfg.IsOsaka(b.Number(), b.Time()) {
			if err := side.ToV1(); err != nil {
				return nil, err
			}
		}
		return tx.WithBlobTxSidecar(side).MarshalBinary()
	}
	return nil, nil
}

func verifyWitness(cfg *params.ChainConfig, b *types.Block, encoded hexutil.Bytes) ([]common.Hash, error) {
	var w stateless.Witness
	if err := rlp.DecodeBytes(encoded, &w); err != nil {
		return nil, err
	}
	if w.Headers[0].Hash() != b.ParentHash() {
		return nil, errors.New("witness parent mismatch")
	}
	header := b.Header()
	header.Root, header.ReceiptHash = common.Hash{}, common.Hash{}
	state, receipts, err := core.ExecuteStateless(context.Background(), cfg, vm.Config{}, b.WithSeal(header), &w)
	if err != nil {
		return nil, err
	}
	if state != b.Root() || receipts != b.ReceiptHash() {
		return nil, errors.New("replayed roots differ")
	}
	return []common.Hash{state, receipts}, nil
}

func run(genesis, chain string, proposals bool) error {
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
	var side types.BlobTxSidecar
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
		row := struct {
			Hash    common.Hash
			Witness hexutil.Bytes
			Pooled  hexutil.Bytes `json:",omitempty"`
		}{Hash: b.Hash(), Witness: encoded}
		if proposals {
			row.Pooled, err = pooledBlob(b, spec.Config, &side)
			if err != nil {
				return err
			}
		}
		if err = output.Encode(row); err != nil {
			return err
		}

		// Repeat the reverse direction with no access to the importer's state.
		var external hexutil.Bytes
		if err := incoming.Decode(&external); err != nil {
			return err
		}
		roots, err := verifyWitness(spec.Config, b, external)
		if err != nil {
			return fmt.Errorf("replay block %d: %w", b.NumberU64(), err)
		}
		if proposals {
			var proposed engine.ExecutionPayloadEnvelope
			if err := incoming.Decode(&proposed); err != nil {
				return err
			}
			if proposed.Witness == nil {
				return errors.New("builder omitted witness")
			}
			var hashes []common.Hash
			for _, tx := range b.Transactions() {
				hashes = append(hashes, tx.BlobHashes()...)
			}
			built, err := engine.ExecutableDataToBlock(*proposed.ExecutionPayload, hashes, b.BeaconRoot(), proposed.Requests)
			if err != nil {
				return fmt.Errorf("proposal %d: %w", b.NumberU64(), err)
			}
			if built.ParentHash() != b.ParentHash() || built.NumberU64() != b.NumberU64() {
				return errors.New("wrong proposal parent or height")
			}
			if _, err = verifyWitness(spec.Config, built, *proposed.Witness); err != nil {
				return fmt.Errorf("proposal witness %d: %w", b.NumberU64(), err)
			}
		}
		if err = output.Encode(roots); err != nil {
			return err
		}
	}
}

func main() {
	proposals := len(os.Args) == 4 && os.Args[3] == "--proposals"
	if !proposals && len(os.Args) != 3 {
		fmt.Fprintln(os.Stderr, "usage: geth-witnesses genesis.json chain.rlp [--proposals]")
		os.Exit(2)
	}
	if err := run(os.Args[1], os.Args[2], proposals); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
