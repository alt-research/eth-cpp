// Loopback ETH peer for tests/mainnet_peer.py. Serve a bounded real mainnet
// range using Geth's packet types, EIP-2124 fork IDs and header hashes.
package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"flag"
	"io"
	"log"
	"os"
	"strconv"
	"sync/atomic"

	"github.com/ethereum/go-ethereum/common"
	"github.com/ethereum/go-ethereum/consensus/ethash"
	"github.com/ethereum/go-ethereum/core"
	"github.com/ethereum/go-ethereum/core/forkid"
	"github.com/ethereum/go-ethereum/core/rawdb"
	"github.com/ethereum/go-ethereum/core/types"
	"github.com/ethereum/go-ethereum/crypto"
	"github.com/ethereum/go-ethereum/eth/protocols/eth"
	"github.com/ethereum/go-ethereum/ethdb"
	"github.com/ethereum/go-ethereum/p2p"
	"github.com/ethereum/go-ethereum/p2p/netutil"
	"github.com/ethereum/go-ethereum/params"
	"github.com/ethereum/go-ethereum/rlp"
)

var (
	mode     = flag.String("mode", "normal", "test scenario")
	head     = flag.Uint64("head", 0, "expected local archive height")
	probeTip = flag.Bool("probe-tip", false, "request the advertised archive body and empty receipts")
	fromHead = flag.Bool("from-head", false, "input begins with the existing non-genesis head block")
	earliest = flag.Uint64("earliest", 0, "first body height served")
	latest   = flag.Uint64("latest", 0, "last height served (defaults to the end of input)")
	announce = flag.Uint64("advertise-head", 0, "report an older tip in Status without limiting the store")
	limit    = flag.Uint("limit", 128, "maximum bodies per reply")
	extend   = flag.Uint64("extend", 0, "extend the available range to this height after the first body request")
	rewind   = flag.Uint64("rewind", 0, "announce a lower latest block after the first body request")
	missing  = flag.Uint64("missing", 0, "serve through Geth with this interior body omitted")
	headers  = flag.Uint64("headers", 0, "use Geth queries with non-genesis headers starting at this height")
	dropAt   = flag.Uint64("drop-at", 0, "close the connection before replying to this request")
	eth72    = flag.Bool("eth72", false, "offer only ETH/72 and probe the downloader for cells")
	requests = flag.String("requests", "", "write requested and returned body heights to a new JSONL file")
)

func probeCells(rw p2p.MsgReadWriter, sessions *os.File, visit uint64, malformed bool) error {
	// Exercise both sessions while a download request is in flight.
	// An archive has no pending transactions or cells to return.
	probe := eth.GetCellsRequestPacket{RequestId: 72, Hashes: []common.Hash{{0x72}},
		Mask: types.CustodyBitmap{1, 15: 128}}
	if malformed {
		return p2p.Send(rw, eth.GetCellsMsg, []any{probe.RequestId, probe.Hashes, probe.Mask[:15]})
	}
	if err := p2p.Send(rw, eth.GetCellsMsg, &probe); err != nil {
		return err
	}
	var reply eth.CellsPacket
	answer, err := rw.ReadMsg()
	if err != nil || answer.Code != eth.CellsMsg || answer.Size > 1024 || answer.Decode(&reply) != nil ||
		reply.RequestId != probe.RequestId || reply.Mask != probe.Mask || len(reply.Hashes) != 0 || reply.Cells.Len() != 0 {
		return errors.New("invalid archive Cells reply")
	}
	if sessions != nil {
		return json.NewEncoder(sessions).Encode([3]uint64{visit, eth.CellsMsg, reply.RequestId})
	}
	return nil
}

func main() {
	omitted := make(map[uint64]bool)
	flag.Func("omit", "skip an unavailable height and continue the reply (repeatable)", func(value string) error {
		n, err := strconv.ParseUint(value, 10, 64)
		if err == nil {
			omitted[n] = true
		}
		return err
	})
	flag.Parse()
	f, err := os.Open(flag.Arg(0))
	if err != nil {
		log.Fatal(err)
	}
	defer f.Close()
	genesis := core.DefaultGenesisBlock().ToBlock()
	blocks := []*types.Block{genesis}
	stream := rlp.NewStream(f, 16<<20)
	// Keep all packet indexing relative to the input. Only the ETH status
	// handshake and fork ID use absolute heights for a resumed archive.
	if *fromHead {
		var anchor types.Block
		if err := stream.Decode(&anchor); err != nil || *head == 0 || !anchor.Number().IsUint64() || anchor.NumberU64() != *head {
			log.Fatal("invalid mainnet range anchor")
		}
		blocks[0] = &anchor
	}
	localIndex := *head - blocks[0].NumberU64()
	for {
		var block types.Block
		err := stream.Decode(&block)
		if err == io.EOF {
			break
		}
		n := len(blocks)
		if err != nil || n > 3072 || !block.Number().IsUint64() || block.NumberU64() <= blocks[n-1].NumberU64() ||
			block.NumberU64() != blocks[n-1].NumberU64()+1 || block.ParentHash() != blocks[n-1].Hash() {
			log.Fatalf("bad mainnet input at %d: %v", n, err)
		}
		blocks = append(blocks, &block)
	}
	last := uint64(len(blocks) - 1)
	if localIndex >= last {
		log.Fatal("missing mainnet test range")
	}
	base := blocks[0].NumberU64()
	lastAvailable := last
	if *latest != 0 {
		if *latest < base || *latest > blocks[last].NumberU64() {
			log.Fatal("invalid last available block")
		}
		lastAvailable = *latest - base
	}
	first := max(base, *earliest)
	for n := range omitted {
		if n < first || n > base+lastAvailable || *missing != 0 {
			log.Fatal("invalid compacted body scenario")
		}
	}
	if first > base+lastAvailable || *limit == 0 || *limit > 128 ||
		(*rewind != 0 && (*rewind < first || *rewind >= base+lastAvailable)) {
		log.Fatal("invalid mainnet body range")
	}
	if *announce != 0 && (*announce < first || *announce >= base+lastAvailable ||
		*extend != 0 || *rewind != 0 || (*mode != "normal" && *mode != "body")) {
		log.Fatal("invalid advertised tip")
	}
	var trace, sessions *os.File
	if *requests != "" {
		trace, err = os.OpenFile(*requests, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
		if err != nil {
			log.Fatal(err)
		}
		defer trace.Close()
		if *dropAt != 0 || *headers != 0 || *announce != 0 || *rewind != 0 {
			sessions, err = os.OpenFile(*requests+".sessions", os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
			if err != nil {
				log.Fatal(err)
			}
			defer sessions.Close()
		}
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
	// Exercise Geth's query handlers against sparse stores. A missing
	// body alone leaves its header available to the reverse walk.
	if *extend != 0 && (*headers == 0 || *mode != "normal" || *extend < max(base, *headers) ||
		*extend > base+last || (*extend >= first && *extend <= base+lastAvailable)) {
		log.Fatal("invalid history extension")
	}
	var db ethdb.Database
	var sparse *core.BlockChain
	if *missing != 0 || *headers != 0 {
		if *missing != 0 && (*missing <= first || *missing >= base+lastAvailable || *rewind != 0 || *mode != "normal") {
			log.Fatal("invalid missing body scenario")
		}
		if *headers != 0 && (*headers > base+lastAvailable || *rewind != 0 || *missing != 0 || len(omitted) != 0) {
			log.Fatal("invalid sparse header scenario")
		}
		db = rawdb.NewMemoryDatabase()
		defer db.Close()
		sparse, err = core.NewBlockChain(db, core.DefaultGenesisBlock(), ethash.NewFaker(), nil)
		if err != nil {
			log.Fatal(err)
		}
		defer sparse.Stop()
		for _, b := range blocks {
			n := b.NumberU64()
			if *headers == 0 || (n >= *headers && n <= base+lastAvailable) {
				rawdb.WriteHeader(db, b.Header())
			}
			if n >= first && n <= base+lastAvailable && n != *missing {
				rawdb.WriteBody(db, b.Hash(), n, b.Body())
			}
		}
	}
	status := func(i uint64, version uint) eth.StatusPacket {
		height := blocks[i].NumberU64()
		fork := forkid.NewID(params.MainnetChainConfig, genesis, height, blocks[i].Time())
		return eth.StatusPacket{NetworkID: 1, ProtocolVersion: uint32(version), Genesis: genesis.Hash(),
			ForkID: fork, LatestBlock: height, LatestBlockHash: hashes[i]}
	}
	version, length := uint(eth.ETH71), uint64(20)
	if *eth72 {
		version, length = eth.ETH72, 22
	} else if *mode == "future" {
		version, length = eth.ETH69, 18
	}
	var visits atomic.Uint64
	serve := func(peer *p2p.Peer, rw p2p.MsgReadWriter) error {
		var remote eth.StatusPacket
		msg, err := rw.ReadMsg()
		expected := status(localIndex, version)
		expected.EarliestBlock = expected.LatestBlock
		if err != nil || msg.Code != eth.StatusMsg || msg.Size > 1024 || msg.Decode(&remote) != nil || remote != expected {
			return errors.New("unexpected downloader status")
		}
		visit := visits.Add(1)
		var count uint64
		record := func(code, height uint64) error {
			if sessions != nil {
				if err := json.NewEncoder(sessions).Encode([3]uint64{visit, code, height}); err != nil {
					return err
				}
			}
			if code != eth.StatusMsg {
				count++
				if *probeTip && count == 1 {
					block := blocks[localIndex]
					if block.ReceiptHash() != types.EmptyReceiptsHash {
						return errors.New("expected empty test receipts")
					}
					hashes := []common.Hash{block.Hash()}
					type request struct {
						code       uint64
						args, want []any
					}
					probes := []request{
						{eth.GetBlockBodiesMsg, []any{uint64(71), hashes}, []any{uint64(71), []*types.Body{block.Body()}}},
						{eth.GetReceiptsMsg, []any{uint64(72), uint64(0), hashes}, []any{uint64(72), uint64(0), []any{[]any{}}}},
					}
					if base == 0 && localIndex >= 4 {
						headers := func(origin any, skip uint64, reverse bool, indices ...uint64) {
							id := uint64(71 + len(probes))
							var want []*types.Header
							for _, i := range indices {
								want = append(want, blocks[i].Header())
							}
							args := []any{origin, uint64(3), skip, reverse}
							probes = append(probes, request{eth.GetBlockHeadersMsg, []any{id, args}, []any{id, want}})
						}
						n := localIndex
						headers(block.Hash(), 1, true, n, n-2, n-4)
						headers(n-2, 0, false, n-2, n-1, n)
						headers(blocks[0].Hash(), 0, false, 0, 1, 2)
						headers(n, ^uint64(0), true, n)
						headers(common.Hash{}, 0, false)
					}
					for _, probe := range probes {
						if err := p2p.Send(rw, probe.code, probe.args); err != nil {
							return err
						}
						want, err := rlp.EncodeToBytes(probe.want)
						if err != nil {
							return err
						}
						msg, err := rw.ReadMsg()
						if err != nil || msg.Code != probe.code+1 || msg.Size != uint32(len(want)) {
							return errors.New("wrong tip response")
						}
						got, err := io.ReadAll(msg.Payload)
						if err != nil || !bytes.Equal(got, want) {
							return errors.New("wrong tip response bytes")
						}
					}
				}
				if version == eth.ETH72 && count == 1 {
					if err := probeCells(rw, sessions, visit, *mode == "bad-cells"); err != nil {
						return err
					}
				}
				if count == *dropAt && *mode != "drop-after" && (visit == 1 || *mode == "repeat-drop") {
					reason := p2p.DiscNetworkError
					if *mode == "refuse" {
						reason = p2p.DiscUselessPeer
					}
					peer.Disconnect(reason)
					return errors.New("interrupted test session")
				}
			}
			return nil
		}
		end := lastAvailable
		expanded := false
		if visit > 1 && *mode == "redial-rewind" && *rewind != 0 {
			end = *rewind - base
		}
		reply := status(end, version)
		if *announce != 0 {
			reply = status(*announce-base, version)
		}
		reply.EarliestBlock = first
		switch *mode {
		case "network":
			reply.NetworkID++
		case "genesis":
			reply.Genesis[0] ^= 1
		case "fork":
			reply.ForkID.Hash[0] ^= 1
		case "redial-fork":
			if visit > 1 {
				reply.ForkID.Hash[0] ^= 1
			}
		case "future":
			// A later compatible checksum and unrelated tip must neither
			// reject the peer nor replace the caller's exact anchor.
			reply.LatestBlock = 30_000_000
			reply.LatestBlockHash = common.HexToHash("0x1234")
			reply.ForkID = forkid.NewID(params.MainnetChainConfig, genesis, reply.LatestBlock, 1767747671)
		}
		if err := record(eth.StatusMsg, reply.LatestBlock); err != nil {
			return err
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
				if !ok || at < q.Amount+localIndex {
					return errors.New("unexpected header range")
				}
				if err := record(msg.Code, base+at); err != nil {
					return err
				}
				res := eth.BlockHeadersRLPPacket{RequestId: q.RequestId}
				if *headers != 0 {
					res.BlockHeadersRLPResponse = eth.ServiceGetBlockHeadersQuery(sparse, q.GetBlockHeadersRequest, nil)
				} else {
					// Headers are available below the body floor, but not above the tip.
					for n := uint64(0); at <= end && n < q.Amount; n++ {
						raw, err := rlp.EncodeToBytes(blocks[at-n].Header())
						if err != nil {
							return err
						}
						res.BlockHeadersRLPResponse = append(res.BlockHeadersRLPResponse, raw)
					}
				}
				if err := p2p.Send(rw, eth.BlockHeadersMsg, &res); err != nil {
					return err
				}
			case eth.GetBlockBodiesMsg:
				var q eth.GetBlockBodiesPacket
				if msg.Decode(&q) != nil || len(q.GetBlockBodiesRequest) == 0 || len(q.GetBlockBodiesRequest) > 128 {
					return errors.New("bad body query")
				}
				if err := record(msg.Code, base+index[q.GetBlockBodiesRequest[0]]); err != nil {
					return err
				}
				res := eth.BlockBodiesRLPPacket{RequestId: q.RequestId}
				var requested, delivered []uint64
				gap := -1
				for _, id := range q.GetBlockBodiesRequest {
					at, ok := index[id]
					if !ok || at <= localIndex {
						return errors.New("unexpected body")
					}
					requested = append(requested, base+at)
					// The synthetic range peer can omit unavailable bodies.
					if sparse != nil || base+at < first || at > end || len(delivered) >= int(*limit) {
						continue
					}
					// Ethrex, Besu and Nethermind continue after a missing hash.
					if omitted[base+at] {
						gap = len(delivered)
						continue
					}
					delivered = append(delivered, base+at)
					body := blocks[at].Body()
					if *mode == "body" && (*announce == 0 || base+at > *announce) {
						body.Uncles = []*types.Header{genesis.Header()}
					}
					raw, err := rlp.EncodeToBytes(body)
					if err != nil {
						return err
					}
					res.BlockBodiesRLPResponse = append(res.BlockBodiesRLPResponse, raw)
				}
				if sparse != nil {
					ids := q.GetBlockBodiesRequest
					res.BlockBodiesRLPResponse = eth.ServiceGetBlockBodiesQuery(sparse, ids[:min(len(ids), int(*limit))])
					delivered = requested[:len(res.BlockBodiesRLPResponse)]
				}
				if gap >= 0 && gap+1 < len(delivered) {
					tail := res.BlockBodiesRLPResponse[gap:]
					switch *mode {
					case "reordered":
						tail[0], tail[1] = tail[1], tail[0]
						delivered[gap], delivered[gap+1] = delivered[gap+1], delivered[gap]
					case "duplicate":
						tail[1] = tail[0]
						delivered[gap+1] = delivered[gap]
					case "malformed":
						tail[1] = rlp.RawValue{0xc0}
					case "wrong-txs":
						tail[1] = rlp.RawValue{0xc3, 0xc1, 0xc0, 0xc0} // [[[]], []]
					case "early-withdrawals":
						tail[1] = rlp.RawValue{0xc3, 0xc0, 0xc0, 0xc0} // [[], [], []]
					}
				}
				if trace != nil {
					if err := json.NewEncoder(trace).Encode([2][]uint64{requested, delivered}); err != nil {
						return err
					}
				}
				if *extend != 0 && !expanded {
					// Build the first response from the old store. Make
					// the new range available before announcing it.
					lo, hi := min(first, *extend), max(base+end, *extend)
					for _, b := range blocks {
						n := b.NumberU64()
						if n >= lo && n <= hi && (n < first || n > base+end) {
							rawdb.WriteHeader(db, b.Header())
							rawdb.WriteBody(db, b.Hash(), n, b.Body())
						}
					}
					expanded = true
					update := eth.BlockRangeUpdatePacket{EarliestBlock: lo, LatestBlock: hi, LatestBlockHash: hashes[hi-base]}
					if err := p2p.Send(rw, eth.BlockRangeUpdateMsg, &update); err != nil {
						return err
					}
				}
				if *rewind != 0 && end == lastAvailable && *mode != "redial-rewind" {
					end = *rewind - base
					update := eth.BlockRangeUpdatePacket{EarliestBlock: first, LatestBlock: *rewind, LatestBlockHash: hashes[end]}
					if err := p2p.Send(rw, eth.BlockRangeUpdateMsg, &update); err != nil {
						return err
					}
				}
				if err := p2p.Send(rw, eth.BlockBodiesMsg, &res); err != nil {
					return err
				}
				if visit == 1 && *mode == "drop-after" && count == *dropAt {
					peer.Disconnect(p2p.DiscNetworkError)
					return errors.New("interrupted after body reply")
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
