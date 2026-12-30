// Command wirex serves one Engine X ancestry over ETH on loopback. Geth
// reconstructs the headers and checks their hashes, including the sync tip.
// It does not execute the fixture or tell the downloader its expected verdict.
package main

import (
	"bytes"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"hash/crc32"
	"log"
	"math/big"
	"os"

	"github.com/ethereum/go-ethereum/beacon/engine"
	"github.com/ethereum/go-ethereum/common"
	"github.com/ethereum/go-ethereum/common/hexutil"
	"github.com/ethereum/go-ethereum/core/forkid"
	"github.com/ethereum/go-ethereum/core/types"
	"github.com/ethereum/go-ethereum/crypto"
	"github.com/ethereum/go-ethereum/eth/protocols/eth"
	"github.com/ethereum/go-ethereum/p2p"
	"github.com/ethereum/go-ethereum/p2p/netutil"
	"github.com/ethereum/go-ethereum/rlp"
	"github.com/ethereum/go-ethereum/trie"
)

type plan struct {
	Genesis    common.Hash
	Network    uint64
	Transition uint64
	Path       [][]json.RawMessage
}

type chain struct {
	plan
	blocks []*block
	index  map[common.Hash]int
}

// WireX derives the trie over the original transaction bytes, including
// new envelope types that the pinned Geth execution layer cannot decode.
type transactions [][]byte

func (txs transactions) Len() int                             { return len(txs) }
func (txs transactions) EncodeIndex(i int, out *bytes.Buffer) { out.Write(txs[i]) }

type block struct {
	*types.Header
	body   rlp.RawValue
	raw    hexutil.Bytes
	frames bool
}

func rebuild(params []json.RawMessage) (*block, error) {
	var data engine.ExecutableData
	var versions []common.Hash
	var beacon *common.Hash
	var encoded []hexutil.Bytes
	var requests [][]byte
	// The optional Engine V6 inclusion list is consensus input, outside
	// the ETH header and body. The C++ Engine receives the unmodified list.
	if len(params) != 1 && len(params) != 3 && len(params) != 4 && len(params) != 5 {
		return nil, errors.New("unexpected newPayload arity")
	}
	for i, dest := range []any{&data, &versions, &beacon, &encoded} {
		if i < len(params) {
			if err := json.Unmarshal(params[i], dest); err != nil {
				return nil, err
			}
		}
	}
	if encoded != nil {
		requests = make([][]byte, len(encoded))
		for i := range encoded {
			requests[i] = encoded[i]
		}
	}
	if len(data.LogsBloom) != types.BloomByteLength {
		return nil, errors.New("bad bloom length")
	}
	h := &types.Header{
		ParentHash: data.ParentHash, UncleHash: types.EmptyUncleHash, Coinbase: data.FeeRecipient,
		Root: data.StateRoot, TxHash: types.DeriveSha(transactions(data.Transactions), trie.NewStackTrie(nil)),
		ReceiptHash: data.ReceiptsRoot, Bloom: types.BytesToBloom(data.LogsBloom), Difficulty: new(big.Int),
		Number: new(big.Int).SetUint64(data.Number), GasLimit: data.GasLimit, GasUsed: data.GasUsed,
		Time: data.Timestamp, Extra: data.ExtraData, MixDigest: data.Random, BaseFee: data.BaseFeePerGas,
		BlobGasUsed: data.BlobGasUsed, ExcessBlobGas: data.ExcessBlobGas, ParentBeaconRoot: beacon, SlotNumber: data.SlotNumber,
	}
	b := &block{Header: h}
	var txs []any
	for _, tx := range data.Transactions {
		if len(tx) == 0 {
			return nil, errors.New("empty transaction")
		}
		// Legacy items are RLP lists; typed envelopes go in RLP strings.
		if tx[0] >= 0xc0 {
			txs = append(txs, rlp.RawValue(tx))
		} else {
			txs = append(txs, tx)
		}
		if tx[0] == 6 {
			b.frames = true
		}
	}
	fields := []any{txs, []*types.Header(nil)}
	if data.Withdrawals != nil {
		root := types.DeriveSha(types.Withdrawals(data.Withdrawals), trie.NewStackTrie(nil))
		h.WithdrawalsHash = &root
		fields = append(fields, data.Withdrawals)
	}
	if requests != nil {
		hash := types.CalcRequestsHash(requests)
		h.RequestsHash = &hash
	}
	if data.BlockAccessList != nil {
		hash := crypto.Keccak256Hash(data.BlockAccessList)
		h.BlockAccessListHash = &hash
	}
	if h.Hash() != data.BlockHash {
		return nil, fmt.Errorf("reconstructed hash %s, expected %s", h.Hash(), data.BlockHash)
	}
	var err error
	if b.body, err = rlp.EncodeToBytes(fields); err != nil {
		return nil, err
	}
	if b.raw, err = rlp.EncodeToBytes(append([]any{h}, fields...)); err != nil {
		return nil, err
	}
	// Cross-check every block containing only envelope types known to Geth.
	if !b.frames {
		reference, err := engine.ExecutableDataToBlock(data, versions, beacon, requests)
		if err != nil {
			return nil, err
		}
		expected, err := rlp.EncodeToBytes(reference)
		if err != nil {
			return nil, err
		}
		if !bytes.Equal(b.raw, expected) {
			return nil, errors.New("Geth block RLP differs")
		}
	}
	return b, nil
}

// The sampled schedules have either no future fork or one timestamp
// transition. Genesis-active forks are excluded from the fork ID.
func (c *chain) fork(timestamp uint64) forkid.ID {
	id := forkid.ID{Next: c.Transition}
	checksum := crc32.ChecksumIEEE(c.Genesis[:])
	if id.Next != 0 && timestamp >= id.Next {
		checksum = crc32.Update(checksum, crc32.IEEETable, binary.BigEndian.AppendUint64(nil, id.Next))
		id.Next = 0
	}
	binary.BigEndian.PutUint32(id.Hash[:], checksum)
	return id
}

func emit(event any) {
	if err := json.NewEncoder(os.Stdout).Encode(event); err != nil {
		log.Fatal(err)
	}
}

func (c *chain) serve(version uint, rw p2p.MsgReadWriter) error {
	msg, err := rw.ReadMsg()
	if err != nil {
		return err
	}
	var remote eth.StatusPacket
	if msg.Code != eth.StatusMsg || msg.Size > 1024 || msg.Decode(&remote) != nil ||
		remote.ProtocolVersion != uint32(version) || remote.NetworkID != c.Network || remote.Genesis != c.Genesis ||
		remote.ForkID != c.fork(0) || remote.EarliestBlock != 0 || remote.LatestBlock != 0 || remote.LatestBlockHash != c.Genesis {
		return errors.New("unexpected downloader status")
	}
	tip := c.blocks[len(c.blocks)-1]
	status := eth.StatusPacket{ProtocolVersion: uint32(version), NetworkID: c.Network, Genesis: c.Genesis,
		ForkID: c.fork(tip.Time), LatestBlock: tip.Number.Uint64(), LatestBlockHash: tip.Hash()}
	if err := p2p.Send(rw, eth.StatusMsg, &status); err != nil {
		return err
	}
	emit(map[string]any{"version": version})
	for {
		msg, err := rw.ReadMsg()
		if err != nil {
			return err
		}
		if msg.Size > 64<<10 {
			return errors.New("oversize request")
		}
		var sent []common.Hash
		switch msg.Code {
		case eth.GetBlockHeadersMsg:
			var q eth.GetBlockHeadersPacket
			if err := msg.Decode(&q); err != nil {
				return err
			}
			if q.GetBlockHeadersRequest == nil || !q.Reverse || q.Skip != 0 || q.Amount == 0 || q.Amount > 192 {
				return errors.New("expected reverse header walk")
			}
			at, ok := c.index[q.Origin.Hash]
			if !ok {
				return fmt.Errorf("unexpected header %v", q.Origin.Hash)
			}
			reply := eth.BlockHeadersRLPPacket{RequestId: q.RequestId}
			for ; at >= 0 && uint64(len(sent)) < q.Amount; at-- {
				block := c.blocks[at]
				value, err := rlp.EncodeToBytes(block.Header)
				if err != nil {
					return err
				}
				reply.BlockHeadersRLPResponse = append(reply.BlockHeadersRLPResponse, value)
				sent = append(sent, block.Hash())
			}
			if err := p2p.Send(rw, eth.BlockHeadersMsg, &reply); err != nil {
				return err
			}
			emit(map[string]any{"headers": sent})
		case eth.GetBlockBodiesMsg:
			var q eth.GetBlockBodiesPacket
			if err := msg.Decode(&q); err != nil {
				return err
			}
			if len(q.GetBlockBodiesRequest) == 0 || len(q.GetBlockBodiesRequest) > 128 {
				return errors.New("invalid body request")
			}
			reply := eth.BlockBodiesRLPPacket{RequestId: q.RequestId}
			for _, hash := range q.GetBlockBodiesRequest {
				at, ok := c.index[hash]
				if !ok {
					return fmt.Errorf("unexpected body %v", hash)
				}
				reply.BlockBodiesRLPResponse = append(reply.BlockBodiesRLPResponse, c.blocks[at].body)
				sent = append(sent, hash)
			}
			if err := p2p.Send(rw, eth.BlockBodiesMsg, &reply); err != nil {
				return err
			}
			emit(map[string]any{"bodies": sent})
		default:
			return fmt.Errorf("unexpected ETH message %d", msg.Code)
		}
	}
}

func main() {
	if len(os.Args) != 2 {
		log.Fatal("usage: wirex GRAPH.json")
	}
	raw, err := os.ReadFile(os.Args[1])
	if err != nil {
		log.Fatal(err)
	}
	c := chain{index: make(map[common.Hash]int)}
	if err := json.Unmarshal(raw, &c.plan); err != nil {
		log.Fatal(err)
	}
	if len(c.Path) < 2 {
		log.Fatal("missing authored ancestors")
	}
	parent := c.Genesis
	var encoded []hexutil.Bytes
	frames := 0
	for i, params := range c.Path {
		b, err := rebuild(params)
		if err != nil {
			log.Fatalf("block %d: %v", i+1, err)
		}
		if b.ParentHash != parent || !b.Number.IsUint64() || b.Number.Uint64() != uint64(i+1) {
			log.Fatalf("disconnected block %d", i+1)
		}
		parent = b.Hash()
		c.blocks = append(c.blocks, b)
		c.index[parent] = i
		encoded = append(encoded, b.raw)
		if b.frames {
			frames++
		}
	}
	key, err := crypto.GenerateKey()
	if err != nil {
		log.Fatal(err)
	}
	local, err := netutil.ParseNetlist("127.0.0.1/32")
	if err != nil {
		log.Fatal(err)
	}
	srv := &p2p.Server{Config: p2p.Config{PrivateKey: key, Name: "wirex/1", ListenAddr: "127.0.0.1:0",
		NetRestrict: local, MaxPeers: 1, NoDial: true, NoDiscovery: true}}
	for _, v := range []uint{eth.ETH71, eth.ETH72} {
		srv.Protocols = append(srv.Protocols, p2p.Protocol{Name: "eth", Version: v, Length: map[uint]uint64{eth.ETH71: 20, eth.ETH72: 22}[v],
			Run: func(_ *p2p.Peer, rw p2p.MsgReadWriter) error { return c.serve(v, rw) }})
	}
	if err := srv.Start(); err != nil {
		log.Fatal(err)
	}
	defer srv.Stop()
	emit(map[string]any{"enode": srv.Self().URLv4(), "blocks": encoded, "frames": frames})
	var stop [1]byte
	os.Stdin.Read(stop[:])
}
