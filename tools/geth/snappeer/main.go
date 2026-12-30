// Loopback Geth counterpart for tools/geth_snap.py. Both modes run the
// production eth service, including its ETH and Snap/2 protocol handlers.
package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net/url"
	"os"
	"path/filepath"
	"slices"
	"sync"
	"time"

	"github.com/ethereum/go-ethereum/common"
	"github.com/ethereum/go-ethereum/common/hexutil"
	"github.com/ethereum/go-ethereum/core"
	"github.com/ethereum/go-ethereum/core/rawdb"
	"github.com/ethereum/go-ethereum/core/types"
	"github.com/ethereum/go-ethereum/eth"
	"github.com/ethereum/go-ethereum/eth/ethconfig"
	ethwire "github.com/ethereum/go-ethereum/eth/protocols/eth"
	"github.com/ethereum/go-ethereum/eth/protocols/snap"
	"github.com/ethereum/go-ethereum/node"
	"github.com/ethereum/go-ethereum/p2p"
	"github.com/ethereum/go-ethereum/p2p/enode"
	"github.com/ethereum/go-ethereum/p2p/netutil"
	"github.com/ethereum/go-ethereum/rlp"
	"github.com/ethereum/go-ethereum/trie"
)

const head, initial, tail = 600, 540, 64
const pivot, catchUp = head - tail, head - initial

func check(err error) {
	if err != nil {
		panic(err)
	}
}

func must[T any](v T, err error) T {
	check(err)
	return v
}

type result struct {
	Header, Block, BAL hexutil.Bytes
	Transactions       int
	Receipts           []hexutil.Bytes
}

// Read the canonical database in both modes. Re-derive all receipt roots,
// emitting raw receipts for the 64 blocks the C++ Snap replica executes.
func canonical(chain *core.BlockChain, after uint64) []result {
	last := chain.CurrentBlock().Number.Uint64()
	rows := make([]result, 0, last-after)
	for i := after + 1; i <= last; i++ {
		block := chain.GetBlockByNumber(i)
		receipts := chain.GetReceiptsByHash(block.Hash())
		if len(receipts) != len(block.Transactions()) || types.DeriveSha(receipts, trie.NewStackTrie(nil)) != block.ReceiptHash() {
			panic(fmt.Sprintf("receipt mismatch at %d", i))
		}
		row := result{
			Header:       must(rlp.EncodeToBytes(block.Header())),
			Block:        must(rlp.EncodeToBytes(block)),
			BAL:          hexutil.Bytes(chain.GetAccessListRLP(block.Hash())),
			Transactions: len(receipts),
		}
		if i > pivot {
			row.Receipts = make([]hexutil.Bytes, len(receipts))
			for j, receipt := range receipts {
				row.Receipts[j] = must(receipt.MarshalBinary())
			}
		}
		rows = append(rows, row)
	}
	return rows
}

// Insert the original blocks, without BALs or receipts. A second command
// advances the same live provider after the first downloader disconnects.
func serve(stack *node.Node, backend *eth.Ethereum, dir string) {
	chain := backend.BlockChain()
	file := must(os.Open(filepath.Join(dir, "chain.rlp")))
	defer file.Close()
	blocks := rlp.NewStream(file, 0)
	in, out := json.NewDecoder(os.Stdin), json.NewEncoder(os.Stdout)
	var gap common.Hash
	var code []byte
	for {
		var request struct {
			Height      uint64
			Missing     []uint64
			MissingCode *common.Hash
		}
		if err := in.Decode(&request); err == io.EOF {
			return
		} else {
			check(err)
		}
		height := request.Height
		start := chain.CurrentBlock().Number.Uint64()
		if height <= start || height > head {
			panic("invalid fixture height")
		}
		batch := make(types.Blocks, height-start)
		for i := range batch {
			check(blocks.Decode(&batch[i]))
			if batch[i].AccessList() != nil {
				panic("unexpected precomputed BAL")
			}
		}
		// Restore any omitted contract before executing more blocks.
		if len(code) != 0 {
			rawdb.WriteCode(backend.ChainDb(), gap, code)
			code = nil
		}
		_, err := chain.InsertChain(batch)
		check(err)
		if chain.CurrentBlock().Hash() != batch[len(batch)-1].Hash() {
			panic("unadopted fixture head")
		}
		// Model incomplete retention in the disposable in-memory provider.
		// Capture the full replay first. The ordinary Snap handler serves
		// all replies, including its own positional missing entries.
		rows := canonical(chain, start)
		// KeepCustom sets the advertised range. This ephemeral provider
		// imported full blocks to derive a comparison chain, so also drop
		// the older bodies and check the production ETH lookup misses.
		if floor, anchor := chain.HistoryPruningCutoff(); floor > 0 {
			if floor > height || chain.GetCanonicalHash(floor) != anchor {
				panic("history cut-off disagrees with the imported chain")
			}
			for n := uint64(1); n < floor; n++ {
				hash := chain.GetCanonicalHash(n)
				rawdb.DeleteBody(backend.ChainDb(), hash, n)
				if len(chain.GetBodyRLP(hash)) != 0 {
					panic("unexpected old block body")
				}
			}
		}
		if request.MissingCode != nil {
			gap = *request.MissingCode
			code = rawdb.ReadCodeWithPrefix(backend.ChainDb(), gap)
			rawdb.DeleteCode(backend.ChainDb(), gap)
			if len(code) == 0 || len(chain.ContractCodeWithPrefix(gap)) != 0 {
				panic("expected an uncached contract in the provider database")
			}
		}
		for _, n := range request.Missing {
			if n == 0 || n > height {
				panic("invalid retention gap")
			}
			hash := chain.GetCanonicalHash(n)
			if len(chain.GetAccessListRLP(hash)) == 0 {
				panic("expected retained access list")
			}
			rawdb.DeleteAccessList(backend.ChainDb(), hash, n)
			if len(chain.GetAccessListRLP(hash)) != 0 {
				panic("unexpected retained access list")
			}
		}
		check(out.Encode(map[string]any{
			"enode":  stack.Server().Self().URLv4(),
			"blocks": rows,
		}))
	}
}

// Observe the two BAL packet exchanges at the downloading node, before
// canonical storage. Keep the original bytes for Geth's own handlers.
type frame struct {
	Protocol string
	Code     uint64
	Data     hexutil.Bytes
}

type capture struct {
	sync.Mutex
	frames []frame
	delay  *common.Hash
}

type observed struct {
	p2p.MsgReadWriter
	*capture
	protocol string
	request  uint64
}

func (c *capture) attach(protocols []p2p.Protocol) {
	for i := range protocols {
		p := &protocols[i]
		var request uint64
		switch p.Name {
		case "eth":
			request = ethwire.GetBlockAccessListsMsg
		case "snap":
			request = snap.GetAccessListsMsg
		default:
			continue
		}
		run := p.Run
		p.Run = func(peer *p2p.Peer, rw p2p.MsgReadWriter) error {
			return run(peer, &observed{rw, c, p.Name, request})
		}
	}
}

func (c *capture) snapshot() []frame {
	c.Lock()
	defer c.Unlock()
	return slices.Clone(c.frames)
}

func (w *observed) record(m *p2p.Msg) []byte {
	data := make([]byte, m.Size)
	_, err := io.ReadFull(m.Payload, data)
	check(err)
	m.Payload = bytes.NewReader(data)
	w.Lock()
	w.frames = append(w.frames, frame{w.protocol, m.Code, data})
	w.Unlock()
	return data
}

func (w *observed) ReadMsg() (p2p.Msg, error) {
	m, err := w.MsgReadWriter.ReadMsg()
	if err == nil && m.Code == w.request+1 {
		w.record(&m)
	}
	return m, err
}

func (w *observed) WriteMsg(m p2p.Msg) error {
	if m.Code == w.request {
		data := w.record(&m)
		// Optional fault injection only. Queue this request independently so
		// the downloader can still receive ordinary bodies and receipts.
		if w.protocol == "eth" && w.delay != nil {
			var req ethwire.GetBlockAccessListsPacket
			check(rlp.DecodeBytes(data, &req))
			if slices.Contains(req.GetBlockAccessListsRequest, *w.delay) {
				time.AfterFunc(50*time.Millisecond, func() { check(w.MsgReadWriter.WriteMsg(m)) })
				return nil
			}
		}
	}
	return w.MsgReadWriter.WriteMsg(m)
}

// The fresh downloader receives genesis and two trusted headers. No blocks
// or state are loaded from the prior Geth service or from a fixture file.
func download(stack *node.Node, backend *eth.Ethereum, wire *capture) {
	var cfg struct {
		Peer           string
		Initial, Final hexutil.Bytes
	}
	check(json.NewDecoder(os.Stdin).Decode(&cfg))
	if must(url.Parse(cfg.Peer)).Hostname() != "127.0.0.1" {
		panic("expected loopback provider")
	}
	remote := must(enode.ParseV4(cfg.Peer))
	var first, last types.Header
	check(rlp.DecodeBytes(cfg.Initial, &first))
	check(rlp.DecodeBytes(cfg.Final, &last))
	dl := backend.Downloader()
	if first.Number.Uint64() != initial || last.Number.Uint64() != head || dl.SnapSyncVersion() != snap.SNAP2 {
		panic("wrong test heights or sync mode")
	}
	events := make(chan *p2p.PeerEvent, 1024)
	sub := stack.Server().SubscribeEvents(events)
	defer sub.Unsubscribe()
	stack.Server().AddPeer(remote)
	check(dl.BeaconSync(&first, nil))
	timeout := time.NewTimer(45 * time.Second)
	defer timeout.Stop()
	poll := time.NewTicker(20 * time.Millisecond)
	defer poll.Stop()
	counts := map[string]int{}
	for {
		select {
		case e := <-events:
			if e.Type == p2p.PeerEventTypeDrop {
				panic(e.Error)
			}
			if e.Type != p2p.PeerEventTypeMsgRecv {
				continue
			}
			code := fmt.Sprintf("%s/0x%02x", e.Protocol, *e.MsgCode)
			counts[code]++
			// Advance on observed traffic. This moves the pivot from 476 to 536.
			if e.Protocol == "snap" && *e.MsgCode == snap.AccountRangeMsg && counts[code] == 3 {
				previous := rawdb.ReadLastPivotNumber(backend.ChainDb())
				if previous == nil || *previous != initial-tail {
					panic("missing first pivot")
				}
				check(dl.BeaconSync(&last, nil))
			}
		case <-timeout.C:
			panic(fmt.Sprintf("Geth sync stalled, packets %v, progress %+v", counts, dl.Progress()))
		case <-poll.C:
			if !backend.Synced() || backend.BlockChain().CurrentBlock().Hash() != last.Hash() {
				continue
			}
			peers := stack.Server().Peers()
			if len(peers) != 1 || !peers[0].RunningCap("snap", []uint{snap.SNAP2}) {
				panic("missing Snap/2 session")
			}
			p := dl.Progress()
			checkpoint := rawdb.ReadLastPivotNumber(backend.ChainDb())
			if checkpoint == nil || *checkpoint != pivot || p.SyncedAccessLists != catchUp || p.TotalAccessLists != catchUp ||
				p.TrieGenProgress != 100 || !backend.BlockChain().HasState(last.Root) {
				panic(fmt.Sprintf("unexpected pivot or progress %+v", p))
			}
			var version uint
			for _, v := range ethwire.ProtocolVersions {
				if peers[0].RunningCap("eth", []uint{v}) {
					version = v
					break
				}
			}
			check(json.NewEncoder(os.Stdout).Encode(map[string]any{
				"balFrames": wire.snapshot(),
				"eth":       version, "snap": dl.SnapSyncVersion(),
				"blocks":  canonical(backend.BlockChain(), 0),
				"packets": counts, "pivot": *checkpoint, "catchUp": p.SyncedAccessLists,
				"accounts": p.SyncedAccounts, "slots": p.SyncedStorage, "codes": p.SyncedBytecodes,
			}))
			return
		}
	}
}

func main() {
	var genesis core.Genesis
	check(json.Unmarshal(must(os.ReadFile(filepath.Join(os.Args[2], "genesis.json"))), &genesis))
	conf := p2p.Config{NoDiscovery: true, MaxPeers: 8, NetRestrict: must(netutil.ParseNetlist("127.0.0.1/32"))}
	options := ethconfig.Defaults
	options.Genesis = &genesis
	options.EthDiscoveryURLs, options.SnapDiscoveryURLs = nil, nil
	options.LogNoHistory = true
	options.DatabaseCache, options.TrieCleanCache, options.TrieDirtyCache, options.SnapshotCache = 64, 32, 32, 32
	switch os.Args[1] {
	case "serve":
		if len(os.Args) == 4 {
			check(options.HistoryMode.UnmarshalText([]byte(os.Args[3])))
		}
		conf.NoDial, conf.ListenAddr = true, "127.0.0.1:0"
		options.SyncMode = ethconfig.FullSync
	case "download":
		conf.EnableMsgEvents = true
		enable := true
		options.SyncMode, options.SnapV2 = ethconfig.SnapSync, &enable
	default:
		panic("expected serve or download")
	}
	stack := must(node.New(&node.Config{Name: "snap-reference", P2P: conf}))
	defer stack.Close()
	backend := must(eth.New(stack, &options))
	wire := new(capture)
	if os.Args[1] == "download" {
		if len(os.Args) == 4 {
			wire.delay = new(common.Hash)
			check(wire.delay.UnmarshalText([]byte(os.Args[3])))
		}
		wire.attach(stack.Server().Protocols)
	}
	check(stack.Start())
	if os.Args[1] == "serve" {
		serve(stack, backend, os.Args[2])
	} else {
		download(stack, backend, wire)
	}
}
