// RLPx transport for eth-cpp. The authenticated connection and devp2p base
// protocol live here. The C++ client owns eth/69 and all block validation.
// Build from the pinned go-ethereum checkout, like the other tools/geth tools.
package main

import (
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

func dial(url string) (*rlpx.Conn, error) {
	node, err := enode.Parse(enode.ValidSchemes, url)
	if err != nil || node.TCP() == 0 || node.IP() == nil || node.Pubkey() == nil {
		return nil, errors.New("need a complete TCP enode or ENR")
	}
	key, err := crypto.GenerateKey()
	if err != nil {
		return nil, err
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
func inbound(identity bool) error {
	var packet [37]byte
	if _, err := io.ReadFull(os.Stdin, packet[:]); err != nil {
		return err
	}
	if packet[0] != 255 || binary.BigEndian.Uint32(packet[1:5]) != 32 {
		return errors.New("invalid key frame")
	}
	key, err := crypto.ToECDSA(packet[5:])
	clear(packet[:])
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
	return relay(c)
}
func handshake(conn net.Conn, target *ecdsa.PublicKey, key *ecdsa.PrivateKey) (*rlpx.Conn, error) {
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
	cap := capability{"eth", 69}
	h := hello{Version: 5, Name: "eth-cpp/0.1", Caps: []capability{cap}, ID: crypto.FromECDSAPub(&key.PublicKey)[1:]}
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
	for _, offered := range peer.Caps {
		if offered == cap {
			c.SetSnappy(true)
			ok = true
			return c, nil
		}
	}
	return nil, errors.New("peer lacks eth/69")
}

// IPC framing is one relative eth message code and a four-byte big endian
// length, followed by a single RLP payload. The peer never controls a path.
func relay(c *rlpx.Conn) error {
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
		var hdr [5]byte
		for {
			if _, err := io.ReadFull(os.Stdin, hdr[:]); err != nil {
				return
			}
			size := binary.BigEndian.Uint32(hdr[1:])
			if size == 0 || size > limit || hdr[0] >= 18 {
				return
			}
			payload := make([]byte, size)
			if _, err := io.ReadFull(os.Stdin, payload); err != nil {
				return
			}
			if send(offset+uint64(hdr[0]), payload) != nil {
				return
			}
		}
	}()
	for {
		if err := c.SetReadDeadline(time.Now().Add(20 * time.Second)); err != nil {
			return err
		}
		code, data, _, err := c.Read()
		if err != nil {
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
		if code < offset || code >= offset+18 || len(data) == 0 || len(data) > limit {
			return errors.New("invalid eth packet")
		}
		var hdr [5]byte
		hdr[0] = byte(code - offset)
		binary.BigEndian.PutUint32(hdr[1:], uint32(len(data)))
		if _, err = os.Stdout.Write(hdr[:]); err != nil {
			return err
		}
		if _, err = os.Stdout.Write(data); err != nil {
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
	if len(os.Args) != 2 {
		log.Fatal("usage: eth-rlpx ENODE | --discover BOOTNODE...")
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
	if err = relay(c); err != nil {
		log.Fatal(err)
	}
}
