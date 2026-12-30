// RLPx transport for eth-cpp. The authenticated connection and devp2p base
// protocol live here. The C++ client owns ETH, SNAP and all block validation.
// Build from the pinned go-ethereum checkout, like the other tools/geth tools.
package main

import (
	"bufio"
	"bytes"
	"crypto/ecdsa"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"os"
	"sync"
	"time"

	"github.com/ethereum/go-ethereum/crypto"
	"github.com/ethereum/go-ethereum/p2p/discover"
	"github.com/ethereum/go-ethereum/p2p/enode"
	"github.com/ethereum/go-ethereum/p2p/rlpx"
	"github.com/ethereum/go-ethereum/rlp"
)

type capability struct {
	Name    string
	Version uint
}
type hello struct {
	Version uint
	Name    string
	Caps    []capability
	Port    uint64
	ID      []byte
	Tail    []rlp.RawValue `rlp:"tail"`
}

const limit = 10 << 20
const offset = 0x10
const snapBase = 0x20   // local IPC only, stable across ETH versions
const interrupted = 252 // local IPC only, never an ETH or Snap message
var mux, snapOne, localSession, eth71 bool

type session struct {
	*rlpx.Conn
	eth, snap byte
	remoteID  []byte
	name      string
}

func (s *session) ethLength() uint64 {
	if s.eth == 72 {
		return 22 // ETH/72 adds GetCells and Cells before the Snap range.
	}
	if s.eth == 71 {
		return 20
	}
	return 18
}

func (s *session) snapCode(code uint64) bool {
	switch s.snap {
	case 1:
		return code < 8
	case 2:
		return code < 6 || code == 8 || code == 9
	default:
		return false
	}
}

// devp2p lays out only mutually negotiated protocols, in name order.
func (s *session) localCode(code uint64) (byte, bool) {
	if code < offset {
		return 0, false
	}
	code -= offset
	if code < s.ethLength() {
		return byte(code), true
	}
	code -= s.ethLength()
	if s.snapCode(code) {
		return byte(code + snapBase), true
	}
	return 0, false
}

func (s *session) wireCode(code byte) (uint64, bool) {
	if uint64(code) < s.ethLength() {
		return offset + uint64(code), true
	}
	if code >= snapBase && s.snapCode(uint64(code-snapBase)) {
		return offset + s.ethLength() + uint64(code-snapBase), true
	}
	return 0, false
}

func dial(url string) (*session, error) {
	var node *enode.Node
	var key *ecdsa.PrivateKey
	var err error
	if localSession {
		key, err = readKey()
		if err == nil {
			node, err = localPeer(url)
		}
	} else {
		node, err = enode.Parse(enode.ValidSchemes, url)
	}
	if err != nil || node.TCP() == 0 || node.IP() == nil || node.Pubkey() == nil {
		return nil, errors.New("need a complete TCP enode or ENR")
	}
	if key == nil {
		key, err = crypto.GenerateKey()
		if err != nil {
			return nil, err
		}
	}
	addr := net.TCPAddr{IP: node.IP(), Port: node.TCP()}
	conn, err := net.DialTimeout("tcp", addr.String(), 5*time.Second)
	if err != nil {
		return nil, err
	}
	return handshake(conn, node.Pubkey(), key)
}

// Accepted TCP sockets come from the C++ listener. The ephemeral key is
// shared by its workers over a private socketpair, never via argv or a file.
func readKey() (*ecdsa.PrivateKey, error) {
	var packet [37]byte
	if _, err := io.ReadFull(os.Stdin, packet[:]); err != nil {
		return nil, err
	}
	if packet[0] != 255 || binary.BigEndian.Uint32(packet[1:5]) != 32 {
		return nil, errors.New("invalid key frame")
	}
	key, err := crypto.ToECDSA(packet[5:])
	clear(packet[:])
	return key, err
}
func inbound(identity bool) error {
	key, err := readKey()
	if err != nil {
		return err
	}
	if identity {
		_, err = os.Stdout.Write(append([]byte{255, 0, 0, 0, 64}, crypto.FromECDSAPub(&key.PublicKey)[1:]...))
		return err
	}
	file := os.NewFile(3, "peer")
	if file == nil {
		return errors.New("missing TCP socket")
	}
	conn, err := net.FileConn(file)
	file.Close()
	if err != nil {
		return err
	}
	c, err := handshake(conn, nil, key)
	if err != nil {
		return err
	}
	return relay(c, false)
}
func handshake(conn net.Conn, target *ecdsa.PublicKey, key *ecdsa.PrivateKey) (*session, error) {
	ok := false
	defer func() {
		if !ok {
			conn.Close()
		}
	}()
	c := rlpx.NewConn(conn, target)
	if err := c.SetDeadline(time.Now().Add(10 * time.Second)); err != nil {
		return nil, err
	}
	remote, err := c.Handshake(key)
	if err != nil {
		return nil, err
	}
	caps := []capability{{"eth", 69}}
	if mux {
		caps = append(caps, capability{"eth", 70}, capability{"eth", 71})
		if !snapOne && !eth71 {
			// Pre-Osaka peers need full blob wrappers, independently of Snap.
			caps = append(caps, capability{"eth", 72})
		}
		caps = append(caps, capability{"snap", 1})
		if !snapOne {
			caps = append(caps, capability{"snap", 2})
		}
	}
	h := hello{Version: 5, Name: "eth-cpp/0.1", Caps: caps, ID: crypto.FromECDSAPub(&key.PublicKey)[1:]}
	data, err := rlp.EncodeToBytes(h)
	if err != nil {
		return nil, err
	}
	if _, err = c.Write(0, data); err != nil {
		return nil, err
	}
	kind, raw, _, err := c.Read()
	if err != nil {
		return nil, err
	}
	var peer hello
	if kind != 0 || len(raw) > 2048 || rlp.DecodeBytes(raw, &peer) != nil || peer.Version < 5 || !bytes.Equal(peer.ID, crypto.FromECDSAPub(remote)[1:]) {
		return nil, fmt.Errorf("invalid devp2p hello (code %d)", kind)
	}
	s := &session{Conn: c}
	if target == nil || localSession {
		s.remoteID = peer.ID
		s.name = peer.Name
	}
	for _, offered := range peer.Caps {
		for _, own := range caps {
			if offered != own {
				continue
			}
			if own.Name == "eth" {
				s.eth = max(s.eth, byte(own.Version))
			} else {
				s.snap = max(s.snap, byte(own.Version))
			}
		}
	}
	if s.eth == 0 {
		return nil, errors.New("no common ETH version")
	}
	c.SetSnappy(true)
	ok = true
	return s, nil
}

// Borrow ordinary messages until the synchronous RLPx write completes.
// Larger messages still use a one-off allocation, so a large receipts or
// Snap reply cannot inflate the persistent read buffer of an idle peer.
const relayBuffer = 128 << 10

func forwardPacket(input *bufio.Reader, code uint64, size uint32, send func(uint64, []byte) error) error {
	if size == 0 || size > limit {
		return errors.New("invalid local packet length")
	}
	n := int(size)
	if n > input.Size() {
		payload := make([]byte, n)
		if _, err := io.ReadFull(input, payload); err != nil {
			return err
		}
		return send(code, payload)
	}
	payload, err := input.Peek(n)
	if err != nil {
		return err
	}
	if err := send(code, payload); err != nil {
		return err
	}
	_, err = input.Discard(n)
	return err
}

// Common requests, including complete 128-hash ETH body requests, fit
// with their IPC header in one write. Keep larger packets copy-free.
type localFrame [5 + 8<<10]byte

func (frame *localFrame) write(out io.Writer, code byte, data []byte) error {
	frame[0] = code
	binary.BigEndian.PutUint32(frame[1:5], uint32(len(data)))
	if len(data) <= len(frame)-5 {
		_, err := out.Write(append(frame[:5], data...))
		return err
	}
	if _, err := out.Write(frame[:5]); err != nil {
		return err
	}
	_, err := out.Write(data)
	return err
}

// IPC framing is one relative message code and a four-byte big endian
// length, followed by a single RLP payload. The peer never controls a path.
func relay(c *session, reportLoss bool) error {
	if mux {
		// Version metadata is created here, never by a network message.
		packet := append([]byte{254, 0, 0, 0, 0, c.eth, c.snap}, c.remoteID...)
		if localSession {
			packet = append(packet, []byte(c.name)...)
		}
		binary.BigEndian.PutUint32(packet[1:], uint32(len(packet)-5))
		if _, err := os.Stdout.Write(packet); err != nil {
			return err
		}
	}
	var lock sync.Mutex
	send := func(code uint64, payload []byte) error {
		lock.Lock()
		defer lock.Unlock()
		if err := c.SetWriteDeadline(time.Now().Add(12 * time.Second)); err != nil {
			return err
		}
		_, err := c.Write(code, payload)
		return err
	}
	// Keep idle outbound gossip sessions alive even on quiet networks.
	done := make(chan struct{})
	defer close(done)
	go func() {
		ticker := time.NewTicker(12 * time.Second)
		defer ticker.Stop()
		for {
			select {
			case <-done:
				return
			case <-ticker.C:
				if send(2, []byte{0xc0}) != nil {
					c.Close()
					return
				}
			}
		}
	}()
	go func() {
		defer c.Close()
		input := bufio.NewReaderSize(os.Stdin, relayBuffer)
		var hdr [5]byte
		for {
			if _, err := io.ReadFull(input, hdr[:]); err != nil {
				return
			}
			size := binary.BigEndian.Uint32(hdr[1:])
			if mux && hdr[0] == 253 && size == 1 {
				var reason [1]byte
				if _, err := io.ReadFull(input, reason[:]); err == nil {
					send(1, []byte{0xc1, reason[0]})
				}
				return
			}
			code, ok := c.wireCode(hdr[0])
			if !ok || forwardPacket(input, code, size, send) != nil {
				return
			}
		}
	}()
	var frame localFrame
	for {
		if err := c.SetReadDeadline(time.Now().Add(20 * time.Second)); err != nil {
			return err
		}
		code, data, _, err := c.Read()
		if err != nil {
			// Distinguish a lost socket from a protocol error, an explicit
			// Disconnect, or an unexpected failure of the helper itself.
			var network *net.OpError
			if reportLoss && (errors.Is(err, io.EOF) || errors.Is(err, io.ErrUnexpectedEOF) ||
				(errors.As(err, &network) && network.Op == "read" && !network.Timeout())) {
				_, _ = os.Stdout.Write([]byte{interrupted, 0, 0, 0, 1, 0})
			}
			return err
		}
		switch code {
		case 1:
			return fmt.Errorf("peer disconnected (%x)", data[:min(len(data), 8)])
		case 2:
			if err := send(3, []byte{0xc0}); err != nil {
				return err
			}
			continue
		case 3:
			continue
		}
		local, ok := c.localCode(code)
		if !ok || len(data) == 0 || len(data) > limit {
			return errors.New("invalid eth packet")
		}
		if err = frame.write(os.Stdout, local, data); err != nil {
			return err
		}
	}
}

// Run a bounded v4 lookup against the explicitly supplied network seeds.
// These are only dial candidates. The C++ handshake verifies network,
// fork ID and genesis before any header requests.
func discoverPeers(seeds []string) error {
	key, err := crypto.GenerateKey()
	if err != nil {
		return err
	}
	db, err := enode.OpenDB("")
	if err != nil {
		return err
	}
	defer db.Close()
	local := enode.NewLocalNode(db, key)
	config := discover.Config{PrivateKey: key}
	for _, seed := range seeds {
		n, err := enode.Parse(enode.ValidSchemes, seed)
		if err != nil || n.UDP() == 0 || n.IP() == nil {
			return errors.New("need a complete UDP bootnode")
		}
		config.Bootnodes = append(config.Bootnodes, n)
	}
	c, err := net.ListenUDP("udp4", nil)
	if err != nil {
		return err
	}
	defer c.Close()
	local.SetFallbackUDP(c.LocalAddr().(*net.UDPAddr).Port)
	d, err := discover.ListenV4(c, local, config)
	if err != nil {
		return err
	}
	defer d.Close()
	it := d.RandomNodes()
	defer it.Close()
	timer := time.AfterFunc(15*time.Second, it.Close)
	defer timer.Stop()
	seen := make(map[enode.ID]bool)
	for len(seen) < 32 && it.Next() {
		n := it.Node()
		if n.TCP() == 0 || n.IP().To4() == nil || !n.IP().IsGlobalUnicast() || n.IP().IsPrivate() || seen[n.ID()] {
			continue
		}
		seen[n.ID()] = true
		fmt.Println(n.URLv4())
	}
	return nil
}
func main() {
	if len(os.Args) >= 3 && os.Args[1] == "--discover" {
		if err := discoverPeers(os.Args[2:]); err != nil {
			log.Fatal(err)
		}
		return
	}
	// The standalone one-argument mode keeps the original ETH/69 framing.
	if len(os.Args) == 4 && os.Args[2] == "--mux-node" && os.Args[3] == "--snap1" {
		mux, localSession, snapOne = true, true, true
	} else if len(os.Args) == 4 && os.Args[3] == "--eth71" && (os.Args[2] == "--mux" || os.Args[2] == "--mux-node") {
		mux, localSession, eth71 = true, os.Args[2] == "--mux-node", true
	} else if len(os.Args) == 3 && (os.Args[2] == "--mux" || os.Args[2] == "--mux-one" || os.Args[2] == "--mux-node") {
		mux, snapOne, localSession = true, os.Args[2] == "--mux-one", os.Args[2] == "--mux-node"
	} else if len(os.Args) != 2 {
		log.Fatal("usage: eth-rlpx ENODE [--mux-one|--mux [--eth71]|--mux-node [--eth71|--snap1]] | --discover BOOTNODE...")
	}
	if os.Args[1] == "--discovery-tree" {
		if err := discoveryTree(); err != nil {
			log.Fatal(err)
		}
		return
	}
	if os.Args[1] == "--hive-discovery" {
		if err := hiveDiscovery(); err != nil {
			log.Fatal(err)
		}
		return
	}
	if os.Args[1] == "--local-discovery" {
		if err := localDiscovery(); err != nil {
			log.Fatal(err)
		}
		return
	}
	if os.Args[1] == "--identity" || os.Args[1] == "--accept" {
		if err := inbound(os.Args[1] == "--identity"); err != nil {
			log.Fatal(err)
		}
		return
	}
	c, err := dial(os.Args[1])
	if err != nil {
		log.Fatal(err)
	}
	if err = relay(c, mux && !localSession); err != nil {
		log.Fatal(err)
	}
}
