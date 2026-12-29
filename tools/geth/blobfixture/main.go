// Generate offline interoperability vectors for tests/genesis.json. The
// ephemeral sender is funded only in the temporary test allocation.
package main

import (
	"crypto/sha256"
	"encoding/json"
	"github.com/ethereum/go-ethereum/common"
	"github.com/ethereum/go-ethereum/common/hexutil"
	"github.com/ethereum/go-ethereum/core/types"
	"github.com/ethereum/go-ethereum/crypto"
	kzg "github.com/ethereum/go-ethereum/crypto/kzg4844"
	"github.com/holiman/uint256"
	"math/big"
	"os"
)

func must[T any](v T, err error) T {
	if err != nil {
		panic(err)
	}
	return v
}
func main() {
	key := must(crypto.GenerateKey())
	var blob kzg.Blob
	for i := 31; i < len(blob); i += 32 {
		blob[i] = byte(19 * i)
	}
	commitment := must(kzg.BlobToCommitment(&blob))
	proof := must(kzg.ComputeBlobProof(&blob, commitment))
	cellProofs := must(kzg.ComputeCellProofs(&blob))
	blobs := []kzg.Blob{blob}
	cells := must(kzg.ComputeCells(blobs))
	hash := common.Hash(kzg.CalcBlobHashV1(sha256.New(), &commitment))
	tx := &types.BlobTx{ChainID: uint256.NewInt(31337), GasTipCap: uint256.NewInt(1), GasFeeCap: uint256.NewInt(2000000000), Gas: 100000, To: common.Address{19: 0x42}, Value: new(uint256.Int), BlobFeeCap: uint256.NewInt(1000), BlobHashes: []common.Hash{hash}}
	signed := must(types.SignTx(types.NewTx(tx), types.LatestSignerForChainID(big.NewInt(31337)), key))
	wrapper := func(ver byte, proofs []kzg.Proof) string {
		side := types.NewBlobTxSidecar(ver, blobs, []kzg.Commitment{commitment}, proofs)
		return hexutil.Encode(must(signed.WithBlobTxSidecar(side).MarshalBinary()))
	}
	output := map[string]any{"sender": crypto.PubkeyToAddress(key.PublicKey), "txHash": signed.Hash(), "payload": hexutil.Encode(must(signed.MarshalBinary())), "blobHash": hash, "blob": hexutil.Encode(blob[:]), "commitment": hexutil.Encode(commitment[:]), "proof": hexutil.Encode(proof[:]), "v0": wrapper(0, []kzg.Proof{proof}), "v1": wrapper(1, cellProofs)}
	cs, ps := []string{}, []string{}
	for i := range cells {
		cs = append(cs, hexutil.Encode(cells[i][:]))
		ps = append(ps, hexutil.Encode(cellProofs[i][:]))
	}
	output["cells"], output["proofs"] = cs, ps
	if err := json.NewEncoder(os.Stdout).Encode(output); err != nil {
		panic(err)
	}
}
