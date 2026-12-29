// Decode an ETH/72 transcript from tests/cells.py using the pinned Geth
// packet and transaction types, then verify all received cell proofs.
package main

import (
	"encoding/json"
	"fmt"
	"log"
	"os"

	"github.com/ethereum/go-ethereum/crypto/kzg4844"
	"github.com/ethereum/go-ethereum/eth/protocols/eth"
	"github.com/ethereum/go-ethereum/rlp"
)

func check(err error) {
	if err != nil {
		log.Fatal(err)
	}
}

func main() {
	var packets [4][]byte
	check(json.NewDecoder(os.Stdin).Decode(&packets))
	var ann eth.NewPooledTransactionHashesPacket72
	var txs eth.PooledTransactionsPacket
	var req eth.GetCellsRequestPacket
	var res eth.CellsPacket
	check(rlp.DecodeBytes(packets[0], &ann))
	check(rlp.DecodeBytes(packets[1], &txs))
	check(rlp.DecodeBytes(packets[2], &req))
	check(rlp.DecodeBytes(packets[3], &res))
	list, err := txs.List.Items()
	check(err)
	if len(list) != 1 || len(ann.Hashes) != 1 || len(ann.Sizes) != 1 || len(ann.Types) != 1 ||
		ann.Types[0] != 3 || ann.Hashes[0] != list[0].Hash() || uint64(ann.Sizes[0]) != list[0].Size() {
		log.Fatal("announcement and pooled transaction disagree")
	}
	sidecar := list[0].BlobTxSidecar()
	if sidecar == nil || sidecar.Version != 1 || len(sidecar.Blobs) != 0 {
		log.Fatal("expected elided cell-proof sidecar")
	}
	check(sidecar.ValidateBlobCommitmentHashes(list[0].BlobHashes()))
	if req.RequestId != res.RequestId || len(req.Hashes) != 1 || len(res.Hashes) != 1 ||
		req.Hashes[0] != ann.Hashes[0] || res.Hashes[0] != ann.Hashes[0] ||
		ann.Mask != req.Mask || req.Mask != res.Mask || res.Mask.OneCount() != 128 {
		log.Fatal("wrong transaction or mask in cell exchange")
	}
	rows, err := res.Cells.Items()
	check(err)
	if len(rows) != 1 {
		log.Fatal("expected one transaction group")
	}
	cells, err := rows[0].Items()
	check(err)
	indices := make([]uint64, 128)
	for i := range indices {
		indices[i] = uint64(i)
	}
	check(kzg4844.VerifyCells(cells, sidecar.Commitments, sidecar.Proofs, indices))
	fmt.Printf("Geth decoded ETH/72 and verified %d cells\n", len(cells))
}
