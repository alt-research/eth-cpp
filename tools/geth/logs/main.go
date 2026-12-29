// Generate an offline RPC workload for the disposable chain in tests/engine.py.
// Public numbered test accounts only. Never fund these accounts on a real chain.
package main

import (
	"encoding/json"
	"math/big"
	"os"

	"github.com/ethereum/go-ethereum/common"
	"github.com/ethereum/go-ethereum/common/hexutil"
	"github.com/ethereum/go-ethereum/core/types"
	"github.com/ethereum/go-ethereum/crypto"
)

type call struct {
	Sender common.Address `json:"sender"`
	Raw    hexutil.Bytes  `json:"raw"`
}

func main() {
	contract := common.HexToAddress("0x0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c")
	signer := types.LatestSignerForChainID(big.NewInt(31337))
	tx := types.NewTransaction(0, contract, new(big.Int), 60000, big.NewInt(2_000_000_000), nil)
	var calls []call
	for i := int64(1); i <= 128; i++ {
		key, err := crypto.ToECDSA(big.NewInt(i).FillBytes(make([]byte, 32)))
		if err != nil {
			panic(err)
		}
		signed, err := types.SignTx(tx, signer, key)
		if err != nil {
			panic(err)
		}
		raw, err := signed.MarshalBinary()
		if err != nil {
			panic(err)
		}
		calls = append(calls, call{crypto.PubkeyToAddress(key.PublicKey), raw})
	}
	if err := json.NewEncoder(os.Stdout).Encode(calls); err != nil {
		panic(err)
	}
}
