// Compiled as an extra test in the pinned Geth eth/tracers package.
package tracers

import (
	"context"
	"encoding/json"
	"math/big"
	"os"
	"reflect"
	"testing"
	"time"

	"github.com/ethereum/go-ethereum/common"
	"github.com/ethereum/go-ethereum/common/hexutil"
	"github.com/ethereum/go-ethereum/core"
	"github.com/ethereum/go-ethereum/core/types"
	"github.com/ethereum/go-ethereum/crypto"
	"github.com/ethereum/go-ethereum/params"
	"github.com/ethereum/go-ethereum/rlp"
	"github.com/ethereum/go-ethereum/rpc"
)

func TestEthCppTraceChain(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 45*time.Second)
	defer cancel()
	client, err := rpc.DialContext(ctx, "ws://127.0.0.1:"+os.Getenv("ETHCPP_TRACE_PORT")+"/")
	if err != nil {
		t.Fatal(err)
	}
	defer client.Close()

	// Match the development allocation in tests/genesis.json with public key 1.
	key, err := crypto.ToECDSA(common.LeftPadBytes([]byte{1}, 32))
	if err != nil {
		t.Fatal(err)
	}
	cfg := *params.TestChainConfig
	cfg.ChainID = big.NewInt(31337)
	genesis := &core.Genesis{Config: &cfg, Alloc: types.GenesisAlloc{
		crypto.PubkeyToAddress(key.PublicKey): {Balance: big.NewInt(params.Ether)},
	}}
	to := common.Address{19: 0x42}
	signer := types.NewEIP155Signer(cfg.ChainID)
	var nonce uint64
	const height = 53
	// The first 50 blocks follow Geth's TestTraceChain. Append empty, one
	// transfer, empty to exercise skipped blocks and the end notification.
	chain := newTestBackend(t, height, genesis, func(i int, b *core.BlockGen) {
		count := i + 1
		if i >= 50 {
			count = i % 2
		}
		for range count {
			unsigned := types.NewTransaction(nonce, to, big.NewInt(1000), params.TxGas, big.NewInt(2_000_000_000), nil)
			tx, err := types.SignTx(unsigned, signer, key)
			if err != nil {
				t.Fatal(err)
			}
			b.AddTx(tx)
			nonce++
		}
	})
	defer chain.teardown()
	api := NewAPI(chain)
	var ids [height + 1]common.Hash
	for n := 1; n <= height; n++ {
		block := chain.chain.GetBlockByNumber(uint64(n))
		wire := make([]hexutil.Bytes, len(block.Transactions()))
		for i, tx := range block.Transactions() {
			wire[i], err = tx.MarshalBinary()
			if err != nil {
				t.Fatal(err)
			}
		}
		attrs := map[string]any{
			"timestamp": hexutil.Uint64(12 * n), "suggestedFeeRecipient": to,
			"prevRandao": common.Hash{}, "parentBeaconBlockRoot": common.Hash{}, "withdrawals": []any{},
		}
		if err := client.CallContext(ctx, &ids[n], "testing_commitBlockV1", attrs, wire); err != nil {
			t.Fatalf("block %d: %v", n, err)
		}
	}
	for _, interval := range [][4]int{{0, 50, 50, 1275}, {10, 20, 10, 155}, {50, 53, 2, 1}} {
		start, end := interval[0], interval[1]
		from := chain.chain.GetBlockByNumber(uint64(start))
		to := chain.chain.GetBlockByNumber(uint64(end))
		events := make(chan json.RawMessage)
		sub, err := client.Subscribe(ctx, "debug", events, "traceChain", hexutil.Uint64(start), hexutil.Uint64(end))
		if err != nil {
			t.Fatal(err)
		}
		blocks, txs := 0, 0
		for expected := range api.traceChain(from, to, nil, nil) {
			// TestChainConfig uses a different header schedule. Check the C++
			// hash from the commit, then compare every trace field to Geth.
			expected.Hash = ids[expected.Block]
			var event json.RawMessage
			select {
			case event = <-events:
			case err := <-sub.Err():
				t.Fatalf("stream ended early: %v", err)
			case <-ctx.Done():
				t.Fatal(ctx.Err())
			}
			if !sameTraceJSON(t, event, expected) {
				t.Fatalf("trace mismatch at height %d: %s", expected.Block, event)
			}
			if expected.Block == 1 {
				bad := *expected
				bad.Traces = []*txTraceResult{{TxHash: expected.Traces[0].TxHash, Result: map[string]any{
					"gas": params.TxGas + 1, "failed": false, "returnValue": "0x", "structLogs": []any{},
				}}}
				if sameTraceJSON(t, event, &bad) {
					t.Fatal("accepted a mismatched transaction result")
				}
			}
			blocks++
			txs += len(expected.Traces)
		}
		sub.Unsubscribe()
		if err, open := <-sub.Err(); open || err != nil {
			t.Fatalf("unsubscribe: %v", err)
		}
		if blocks != interval[2] || txs != interval[3] {
			t.Fatalf("unexpected reference interval %v", interval)
		}
		t.Logf("(%d,%d] matched %d blocks and %d transactions", start, end, blocks, txs)
	}
	if os.Getenv("ETHCPP_TRACE_RAW_BLOCKS") == "1" {
		// Each chain has its own parent hashes. Feed each raw RLP decoder
		// its local block with the same ordered, signed transaction bytes.
		total := 0
		for n := 1; n <= height; n++ {
			local, err := rlp.EncodeToBytes(chain.chain.GetBlockByNumber(uint64(n)))
			if err != nil {
				t.Fatal(err)
			}
			expected, err := api.TraceBlock(ctx, local, nil)
			if err != nil {
				t.Fatalf("Geth raw block %d: %v", n, err)
			}
			var encoded hexutil.Bytes
			if err := client.CallContext(ctx, &encoded, "debug_getRawBlock", ids[n]); err != nil {
				t.Fatal(err)
			}
			var actual json.RawMessage
			if err := client.CallContext(ctx, &actual, "debug_traceBlock", encoded); err != nil {
				t.Fatalf("C++ raw block %d: %v", n, err)
			}
			if !sameTraceJSON(t, actual, expected) {
				t.Fatalf("raw trace mismatch at height %d: %s", n, actual)
			}
			total += len(expected)
		}
		if total != int(nonce) {
			t.Fatalf("raw trace count %d, want %d", total, nonce)
		}
		t.Logf("debug_traceBlock matched %d RLP blocks and %d transactions", height, total)
	}
}

func sameTraceJSON(t *testing.T, actual json.RawMessage, expected any) bool {
	t.Helper()
	data, err := json.Marshal(expected)
	if err != nil {
		t.Fatal(err)
	}
	var got, want any
	if err = json.Unmarshal(actual, &got); err != nil {
		t.Fatal(err)
	}
	if err = json.Unmarshal(data, &want); err != nil {
		t.Fatal(err)
	}
	return reflect.DeepEqual(got, want)
}
