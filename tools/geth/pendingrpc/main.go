// Compare Geth's in-process pending block, raw bytes and ordinary RPC replies.
// No listeners, discovery, local accounts or outbound peers are enabled.
package main

import (
	"encoding/json"
	"os"

	"github.com/ethereum/go-ethereum/common"
	"github.com/ethereum/go-ethereum/common/hexutil"
	"github.com/ethereum/go-ethereum/core"
	"github.com/ethereum/go-ethereum/core/types"
	"github.com/ethereum/go-ethereum/crypto"
	"github.com/ethereum/go-ethereum/eth"
	"github.com/ethereum/go-ethereum/eth/ethconfig"
	"github.com/ethereum/go-ethereum/ethdb/memorydb"
	"github.com/ethereum/go-ethereum/node"
	"github.com/ethereum/go-ethereum/p2p"
	"github.com/ethereum/go-ethereum/rlp"
	"github.com/ethereum/go-ethereum/rpc"
	"github.com/ethereum/go-ethereum/trie"
)

func check(err error) {
	if err != nil {
		panic(err)
	}
}

func must[T any](v T, err error) T {
	check(err)
	return v
}

// Verify the candidate's proofs against the independently computed pending root.
func prove(root common.Hash, key []byte, nodes []hexutil.Bytes) []byte {
	db := memorydb.New()
	defer db.Close()
	for _, node := range nodes {
		check(db.Put(crypto.Keccak256(node), node))
	}
	return must(trie.VerifyProof(root, crypto.Keccak256(key), db))
}

func main() {
	var cfg struct {
		Genesis core.Genesis
		Raw     hexutil.Bytes
		Proof   struct {
			Address      common.Address
			AccountProof []hexutil.Bytes
			StorageProof []struct {
				Key   string
				Value hexutil.Uint64
				Proof []hexutil.Bytes
			}
		}
		Requests []struct {
			ID     int
			Method string
			Params []any
		}
	}
	check(json.NewDecoder(os.Stdin).Decode(&cfg))
	stack := must(node.New(&node.Config{Name: "pending-reference", P2P: p2p.Config{NoDiscovery: true, NoDial: true}}))
	defer stack.Close()
	options := ethconfig.Defaults
	options.Genesis = &cfg.Genesis
	options.Miner.GasCeil = cfg.Genesis.GasLimit
	options.SyncMode = ethconfig.FullSync
	options.TxPool.NoLocals = true
	options.LogNoHistory = true
	backend := must(eth.New(stack, &options))
	check(backend.Miner().SetExtra(nil))
	check(stack.Start())
	tx := new(types.Transaction)
	check(tx.UnmarshalBinary(cfg.Raw))
	check(backend.TxPool().Add([]*types.Transaction{tx}, true)[0])
	block, receipts, _ := backend.APIBackend.Pending()
	if block == nil || len(receipts) != 1 || len(block.Transactions()) != 1 {
		panic("fixture transaction absent from Geth sample")
	}
	var account types.StateAccount
	check(rlp.DecodeBytes(prove(block.Root(), cfg.Proof.Address.Bytes(), cfg.Proof.AccountProof), &account))
	for _, slot := range cfg.Proof.StorageProof {
		raw := prove(account.Root, common.HexToHash(slot.Key).Bytes(), slot.Proof)
		var n uint64
		if raw != nil {
			check(rlp.DecodeBytes(raw, &n))
		}
		if n != uint64(slot.Value) {
			panic("pending storage proof mismatch")
		}
	}

	out := json.NewEncoder(os.Stdout)
	check(out.Encode(map[string]any{
		"hash":                 block.Hash(),
		"debug_getRawHeader":   hexutil.Bytes(must(rlp.EncodeToBytes(block.Header()))),
		"debug_getRawBlock":    hexutil.Bytes(must(rlp.EncodeToBytes(block))),
		"debug_getRawReceipts": []hexutil.Bytes{must(receipts[0].MarshalBinary())},
	}))
	client := stack.Attach()
	defer client.Close()
	for _, q := range cfg.Requests {
		var result json.RawMessage
		reply := map[string]any{"jsonrpc": "2.0", "id": q.ID}
		if err := client.Call(&result, q.Method, q.Params...); err != nil {
			reply["error"] = map[string]any{"code": err.(rpc.Error).ErrorCode(), "message": err.Error()}
		} else {
			reply["result"] = result
		}
		check(out.Encode(reply))
	}
}
