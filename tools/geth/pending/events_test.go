// Loaded into Geth's legacypool package with go test -overlay.
package legacypool

import (
	"encoding/json"
	"errors"
	"math/big"
	"os"
	"testing"

	"github.com/ethereum/go-ethereum/common"
	"github.com/ethereum/go-ethereum/common/hexutil"
	"github.com/ethereum/go-ethereum/core"
	"github.com/ethereum/go-ethereum/core/state"
	"github.com/ethereum/go-ethereum/core/txpool"
	"github.com/ethereum/go-ethereum/core/types"
	"github.com/ethereum/go-ethereum/crypto"
	"github.com/ethereum/go-ethereum/event"
	"github.com/ethereum/go-ethereum/internal/ethapi"
	"github.com/ethereum/go-ethereum/params"
)

// The upstream test chain normally returns genesis for every lookup.
// Expose one child so a real reset can walk back and reinject its transaction.
type pendingChain struct {
	*testBlockChain
	parent, child *types.Block
}

func (c *pendingChain) GetBlock(hash common.Hash, number uint64) *types.Block {
	if number == 0 && hash == c.parent.Hash() {
		return c.parent
	}
	if number == 1 && c.child != nil && hash == c.child.Hash() {
		return c.child
	}
	return nil
}

func TestEthCppPending(t *testing.T) {
	cfg := *params.TestChainConfig
	cfg.ChainID = big.NewInt(31337)
	statedb, err := state.New(types.EmptyRootHash, state.NewDatabaseForTesting())
	if err != nil {
		t.Fatal(err)
	}
	chain := &pendingChain{testBlockChain: newTestBlockChain(&cfg, 30000000, statedb, new(event.Feed))}
	genesis := chain.CurrentBlock()
	genesis.BaseFee = big.NewInt(1e9)
	parent := types.NewBlockWithHeader(genesis)
	chain.parent = parent
	pool := New(testTxPoolConfig, chain)
	if err := pool.Init(testTxPoolConfig.PriceLimit, parent.Header(), newReserver()); err != nil {
		t.Fatal(err)
	}
	defer pool.Close()
	<-pool.initDoneCh
	// Public development account 1 in tests/genesis.json.
	key, err := crypto.ToECDSA(common.BigToHash(common.Big1).Bytes())
	if err != nil {
		t.Fatal(err)
	}
	sender := crypto.PubkeyToAddress(key.PublicKey)
	testAddBalance(pool, sender, big.NewInt(1e18))
	events := make(chan core.NewTxsEvent, 16)
	sub := pool.SubscribeTransactions(events, true)
	defer sub.Unsubscribe()
	output, err := os.Create(os.Getenv("ETHCPP_PENDING_OUT"))
	if err != nil {
		t.Fatal(err)
	}
	defer output.Close()
	encoder := json.NewEncoder(output)
	dest := common.HexToAddress("0x42")
	signer := types.NewLondonSigner(cfg.ChainID)
	for _, step := range []struct {
		nonce   uint64
		gwei    int64
		dynamic bool
		action  string
	}{
		{2, 2, true, "send"}, {1, 2, false, "send"}, {2, 3, true, "send"},
		{0, 2, false, "mine"}, {0, 2, false, "rollback"},
		{0, 3, false, "send"}, {0, 2, false, "send"},
		{4, 2, false, "send"}, {3, 2, true, "send"}, {4, 3, false, "send"}, {3, 3, true, "send"},
		{0, 2, false, "mine"}, // the competing transaction consumes the replacement nonce
	} {
		price := big.NewInt(step.gwei * 1e9)
		var data types.TxData = &types.LegacyTx{Nonce: step.nonce, To: &dest, Gas: 21000, GasPrice: price}
		if step.dynamic {
			data = &types.DynamicFeeTx{ChainID: cfg.ChainID, Nonce: step.nonce, To: &dest,
				Gas: 21000, GasTipCap: new(big.Int).Rsh(price, 1), GasFeeCap: price}
		}
		tx, err := types.SignNewTx(key, signer, data)
		if err != nil {
			t.Fatal(err)
		}
		raw, err := tx.MarshalBinary()
		if err != nil {
			t.Fatal(err)
		}
		switch step.action {
		case "mine":
			h := parent.Header()
			h.Number = big.NewInt(1)
			h.ParentHash = parent.Hash()
			h.Time = 12
			h.BaseFee = big.NewInt(875000000)
			h.GasUsed = tx.Gas()
			chain.child = types.NewBlockWithHeader(h).WithBody(types.Body{Transactions: []*types.Transaction{tx}})
			testSetNonce(pool, sender, 1)
			<-pool.requestReset(parent.Header(), h)
		case "rollback":
			testSetNonce(pool, sender, 0)
			<-pool.requestReset(chain.child.Header(), parent.Header())
		case "send":
			err = pool.addRemoteSync(tx) // waits for all promotions to publish
		default:
			t.Fatal("unknown operation")
		}
		if err != nil && !errors.Is(err, txpool.ErrReplaceUnderpriced) {
			t.Fatal(err)
		}
		notifications := []*ethapi.RPCTransaction{}
		for len(events) > 0 {
			for _, item := range (<-events).Txs {
				notifications = append(notifications, ethapi.NewRPCPendingTransaction(item, pool.currentHead.Load(), &cfg))
			}
		}
		pending, queued := pool.Stats()
		if err := encoder.Encode(map[string]any{
			"action": step.action, "raw": hexutil.Bytes(raw), "hash": tx.Hash(), "rejected": err != nil,
			"notifications": notifications, "pending": pending, "queued": queued,
		}); err != nil {
			t.Fatal(err)
		}
	}
}
