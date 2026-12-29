// Decode an ETH/72 transcript from tests/cells.py using the pinned Geth
// packet and transaction types, then verify all received cell proofs.
package main

import (
	"encoding/json"
	"fmt"
	"log"
	"os"

	"github.com/ethereum/go-ethereum/common"
	"github.com/ethereum/go-ethereum/core/types"
	"github.com/ethereum/go-ethereum/crypto/kzg4844"
	"github.com/ethereum/go-ethereum/eth/protocols/eth"
	"github.com/ethereum/go-ethereum/rlp"
)

func check(err error) {
	if err != nil {
		log.Fatal(err)
	}
}

func envelope(packets [][]byte) (eth.NewPooledTransactionHashesPacket72, *types.BlobTxSidecar) {
	var ann eth.NewPooledTransactionHashesPacket72
	var txs eth.PooledTransactionsPacket
	check(rlp.DecodeBytes(packets[0], &ann))
	check(rlp.DecodeBytes(packets[1], &txs))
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
	if len(sidecar.Commitments) != 1 || len(sidecar.Proofs) != 128 {
		log.Fatal("expected one blob and 128 cell proofs")
	}
	return ann, sidecar
}

func main() {
	var packets [][]byte
	check(json.NewDecoder(os.Stdin).Decode(&packets))
	if len(packets) == 0 || len(packets)%4 != 0 {
		log.Fatal("expected an announcement, transaction and cell exchange per source")
	}
	var delivered [128]*kzg4844.Cell
	var sidecar *types.BlobTxSidecar
	var hash common.Hash
	for i := 0; i < len(packets); i += 4 {
		ann, sc := envelope(packets[i:])
		if sidecar != nil && (hash != ann.Hashes[0] || sidecar.Commitments[0] != sc.Commitments[0]) {
			log.Fatal("different transactions or commitments across sources")
		}
		sidecar = sc
		hash = ann.Hashes[0]
		var req eth.GetCellsRequestPacket
		var res eth.CellsPacket
		check(rlp.DecodeBytes(packets[i+2], &req))
		check(rlp.DecodeBytes(packets[i+3], &res))
		if req.RequestId != res.RequestId || len(req.Hashes) != 1 || len(res.Hashes) != 1 ||
			req.Hashes[0] != ann.Hashes[0] || res.Hashes[0] != ann.Hashes[0] {
			log.Fatal("wrong transaction in cell exchange")
		}
		rows, err := res.Cells.Items()
		check(err)
		if len(rows) != 1 {
			log.Fatal("expected one transaction group")
		}
		cells, err := rows[0].Items()
		check(err)
		var indices []uint64
		var proofs []kzg4844.Proof
		for j := uint64(0); j < 128; j++ {
			if !res.Mask.IsSet(j) {
				continue
			}
			if !req.Mask.IsSet(j) || !ann.Mask.IsSet(j) || delivered[j] != nil || len(indices) >= len(cells) {
				log.Fatal("unrequested, missing or duplicate column")
			}
			delivered[j] = &cells[len(indices)]
			indices = append(indices, j)
			proofs = append(proofs, sidecar.Proofs[j])
		}
		check(kzg4844.VerifyCells(cells, sidecar.Commitments, proofs, indices))
	}
	var cells []kzg4844.Cell
	var indices []uint64
	for j, cell := range delivered {
		if cell != nil {
			cells = append(cells, *cell)
			indices = append(indices, uint64(j))
		}
	}
	blobs, err := kzg4844.RecoverBlobs(cells, indices)
	check(err)
	check(kzg4844.VerifyCellProofs(blobs, sidecar.Commitments, sidecar.Proofs))
	fmt.Printf("Geth recovered the blob from %d verified cells (%d responses)\n", len(cells), len(packets)/4)
}
