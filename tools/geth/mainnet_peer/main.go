// Loopback ETH peer for tests/mainnet_peer.py. Serve a bounded real mainnet
// prefix using Geth's packet types, EIP-2124 fork IDs and header hashes.
package main

import (
	"encoding/json"
	"errors"
	"flag"
	"io"
	"log"
	"os"

	"github.com/ethereum/go-ethereum/common"
	"github.com/ethereum/go-ethereum/core"
	"github.com/ethereum/go-ethereum/core/forkid"
	"github.com/ethereum/go-ethereum/core/types"
	"github.com/ethereum/go-ethereum/crypto"
	"github.com/ethereum/go-ethereum/eth/protocols/eth"
	"github.com/ethereum/go-ethereum/p2p"
	"github.com/ethereum/go-ethereum/p2p/netutil"
	"github.com/ethereum/go-ethereum/params"
	"github.com/ethereum/go-ethereum/rlp"
)

var (
	mode = flag.String("mode", "normal", "test scenario")
	head = flag.Uint64("head", 0, "expected local archive height")
)

func main() {
	flag.Parse()
	f, err := os.Open(flag.Arg(0))
	if err != nil {
		log.Fatal(err)
	}
	defer f.Close()
	genesis := core.DefaultGenesisBlock().ToBlock()
	blocks := []*types.Block{genesis}
	stream := rlp.NewStream(f, 2<<20)
	for {
		var block types.Block
		err := stream.Decode(&block)
		if err == io.EOF {
			break
		}
		n := len(blocks)
		if err != nil || n > 1024 || block.NumberU64() != uint64(n) || block.ParentHash() != blocks[n-1].Hash() {
			log.Fatalf("bad mainnet input at %d: %v", n, err)
		}
		blocks = append(blocks, &block)
	}
	last := uint64(len(blocks) - 1)
	if *head >= last {
		log.Fatal("missing mainnet test range")
	}
	h := blocks[last].Header()
	switch *mode {
	case "seal":
		h.Nonce[0] ^= 1
	case "parent":
		h.ParentHash = genesis.Hash()
	}
	blocks[last] = blocks[last].WithSeal(h)
	index := make(map[common.Hash]uint64)
	var hashes []common.Hash
	for i, block := range blocks {
		hashes = append(hashes, block.Hash())
		index[block.Hash()] = uint64(i)
	}
	status := func(height uint64, version uint) eth.StatusPacket {
		fork := forkid.NewID(params.MainnetChainConfig, genesis, height, blocks[height].Time())
		return eth.StatusPacket{NetworkID: 1, ProtocolVersion: uint32(version), Genesis: genesis.Hash(),
			ForkID: fork, LatestBlock: height, LatestBlockHash: hashes[height]}
	}
	version, length := uint(eth.ETH71), uint64(20)
	if *mode == "future" {
		version, length = eth.ETH69, 18
	}
	serve := func(_ *p2p.Peer, rw p2p.MsgReadWriter) error {
		var remote eth.StatusPacket
		msg, err := rw.ReadMsg()
		if err != nil || msg.Code != eth.StatusMsg || msg.Size > 1024 || msg.Decode(&remote) != nil || remote != status(*head, version) {
			return errors.New("unexpected downloader status")
		}
		reply := status(last, version)
		switch *mode {
		case "network":
			reply.NetworkID++
		case "genesis":
			reply.Genesis[0] ^= 1
		case "fork":
			reply.ForkID.Hash[0] ^= 1
		case "future":
			// A later compatible checksum and unrelated tip must neither
			// reject the peer nor replace the caller's exact anchor.
			reply.LatestBlock = 30_000_000
			reply.LatestBlockHash = common.HexToHash("0x1234")
			reply.ForkID = forkid.NewID(params.MainnetChainConfig, genesis, reply.LatestBlock, 1767747671)
		}
		if err := p2p.Send(rw, eth.StatusMsg, &reply); err != nil {
			return err
		}
		for {
			msg, err := rw.ReadMsg()
			if err != nil {
				return err
			}
			if msg.Size > 65536 {
				return errors.New("oversized request")
			}
			switch msg.Code {
			case eth.GetBlockHeadersMsg:
				var q eth.GetBlockHeadersPacket
				if msg.Decode(&q) != nil || q.GetBlockHeadersRequest == nil || q.Skip != 0 || !q.Reverse || q.Amount == 0 || q.Amount > 192 {
					return errors.New("expected reverse header walk")
				}
				at, ok := index[q.Origin.Hash]
				if !ok || at < q.Amount+*head {
					return errors.New("unexpected header range")
				}
				res := eth.BlockHeadersRLPPacket{RequestId: q.RequestId}
				for n := uint64(0); n < q.Amount; n++ {
					raw, err := rlp.EncodeToBytes(blocks[at-n].Header())
					if err != nil {
						return err
					}
					res.BlockHeadersRLPResponse = append(res.BlockHeadersRLPResponse, raw)
				}
				if err := p2p.Send(rw, eth.BlockHeadersMsg, &res); err != nil {
					return err
				}
			case eth.GetBlockBodiesMsg:
				var q eth.GetBlockBodiesPacket
				if msg.Decode(&q) != nil || len(q.GetBlockBodiesRequest) == 0 || len(q.GetBlockBodiesRequest) > 128 {
					return errors.New("bad body query")
				}
				res := eth.BlockBodiesRLPPacket{RequestId: q.RequestId}
				for _, id := range q.GetBlockBodiesRequest {
					at, ok := index[id]
					if !ok || at <= *head {
						return errors.New("unexpected body")
					}
					body := blocks[at].Body()
					if *mode == "body" {
						body.Uncles = []*types.Header{genesis.Header()}
					}
					raw, err := rlp.EncodeToBytes(body)
					if err != nil {
						return err
					}
					res.BlockBodiesRLPResponse = append(res.BlockBodiesRLPResponse, raw)
				}
				if err := p2p.Send(rw, eth.BlockBodiesMsg, &res); err != nil {
					return err
				}
			default:
				return errors.New("unexpected ETH request")
			}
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
	srv := &p2p.Server{Config: p2p.Config{PrivateKey: key, Name: "mainnet-test/1", ListenAddr: "127.0.0.1:0",
		NetRestrict: local, MaxPeers: 1, NoDial: true, NoDiscovery: true,
		Protocols: []p2p.Protocol{{Name: "eth", Version: version, Length: length, Run: serve}}}}
	if err := srv.Start(); err != nil {
		log.Fatal(err)
	}
	defer srv.Stop()
	if err := json.NewEncoder(os.Stdout).Encode(map[string]any{"enode": srv.Self().URLv4(), "hashes": hashes}); err != nil {
		log.Fatal(err)
	}
	var stop [1]byte
	os.Stdin.Read(stop[:])
}
