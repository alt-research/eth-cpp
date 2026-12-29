// Loopback-only discovery for local execution test networks. The node key
// and configuration arrive on the same private socketpair as RLPx metadata.
// No public bootnodes, hostnames or externally reachable UDP sockets.
package main

import (
	"bytes"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/netip"
	"os"
	"regexp"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/ethereum/go-ethereum/p2p/discover"
	"github.com/ethereum/go-ethereum/p2p/enode"
	"github.com/ethereum/go-ethereum/p2p/enr"
	"github.com/ethereum/go-ethereum/p2p/netutil"
	"github.com/ethereum/go-ethereum/rlp"
)

var localIP = netip.MustParseAddr("127.0.0.1")
var localURL = regexp.MustCompile(`^enode://[0-9a-fA-F]{128}@127\.0\.0\.1:[0-9]{1,5}$`)

// Apply the same boundary to outbound UDP datagrams, even if a peer
// advertises a signed record for an address outside this test network.
type localUDP struct{ *net.UDPConn }

func (c localUDP) WriteToUDPAddrPort(p []byte, a netip.AddrPort) (int, error) {
	if a.Addr().Unmap() != localIP {
		return 0, errors.New("non-loopback discovery address")
	}
	return c.UDPConn.WriteToUDPAddrPort(p, a)
}

func localPeer(url string) (*enode.Node, error) {
	if len(url) > 512 || (!strings.HasPrefix(url, "enr:") && !localURL.MatchString(url)) {
		return nil, errors.New("expected a local enode or ENR")
	}
	n, err := enode.Parse(enode.ValidSchemes, url)
	if err != nil || n.Pubkey() == nil || n.IPAddr() != localIP || n.TCP() == 0 || n.TCP() != n.UDP() {
		return nil, errors.New("invalid loopback peer")
	}
	return n, nil
}

func readCommand() (byte, []byte, error) {
	var head [5]byte
	if _, err := io.ReadFull(os.Stdin, head[:]); err != nil {
		return 0, nil, err
	}
	size := binary.BigEndian.Uint32(head[1:])
	if size == 0 || size > 8192 {
		return 0, nil, errors.New("invalid discovery command size")
	}
	body := make([]byte, size)
	_, err := io.ReadFull(os.Stdin, body)
	return head[0], body, err
}
func reply(code byte, value any) error {
	raw, err := json.Marshal(value)
	if err != nil {
		return err
	}
	head := []byte{code, 0, 0, 0, 0}
	binary.BigEndian.PutUint32(head[1:], uint32(len(raw)))
	_, err = os.Stdout.Write(append(head, raw...))
	return err
}

// URL and sequence come from the same verified discovery record.
type localEndpoint struct {
	URL string `json:"url"`
	Seq uint64 `json:"seq"`
}

type neighborhood struct {
	sync.Mutex
	peers map[enode.ID]localEndpoint
	fork  rlp.RawValue
}

// Keep the signed record and the filter in step across both fork activation
// and rewinds. Seeds stay in place, but queued neighbors need a fresh record.
func (ns *neighborhood) setFork(ln *enode.LocalNode, value string) error {
	var id struct {
		Hash [4]byte
		Next uint64
	}
	fork, err := hex.DecodeString(value)
	if err != nil || rlp.DecodeBytes(fork, &id) != nil {
		return errors.New("invalid fork identifier")
	}
	ns.Lock()
	defer ns.Unlock()
	if !bytes.Equal(fork, ns.fork) {
		ln.Set(enr.WithEntry("eth", []rlp.RawValue{fork}))
		ns.fork = fork
		ns.peers = make(map[enode.ID]localEndpoint)
	}
	return nil
}

func (ns *neighborhood) consider(self enode.ID, n *enode.Node) {
	var entries []rlp.RawValue
	if n.ID() == self || n.IPAddr() != localIP || n.TCP() == 0 || n.TCP() != n.UDP() ||
		n.Load(enr.WithEntry("eth", &entries)) != nil || len(entries) == 0 {
		return
	}
	// The fork can change during a FINDNODE request. Compare and insert
	// under the same lock to avoid admitting stale responses after a reset.
	ns.Lock()
	defer ns.Unlock()
	previous, known := ns.peers[n.ID()]
	if !bytes.Equal(entries[0], ns.fork) || (known && n.Seq() <= previous.Seq) || (!known && len(ns.peers) >= 8) {
		return
	}
	ns.peers[n.ID()] = localEndpoint{n.URLv4(), n.Seq()}
}

// Query only explicitly supplied local seeds. The discovery library validates
// the ENR signature and distance of each FINDNODE response before returning it.
func (ns *neighborhood) watch(d *discover.UDPv5, target *atomic.Pointer[enode.Node], done <-chan struct{}) {
	// These distances cover the 17 routing buckets in Geth's discovery table.
	distances := make([]uint, 17)
	for i := range distances {
		distances[i] = 256 - uint(i)
	}
	tick := time.NewTicker(2 * time.Second)
	defer tick.Stop()
	for {
		seed := target.Load()
		if node, err := d.RequestENR(seed); err == nil && node.ID() == seed.ID() && node.URLv4() == seed.URLv4() && seed == target.Load() {
			d.AddKnownNode(node)
			neighbors, _ := d.Findnode(node, distances)
			self := d.Self().ID()
			if seed == target.Load() {
				for _, n := range neighbors {
					ns.consider(self, n)
				}
			}
		}
		select {
		case <-done:
			return
		case <-tick.C:
		}
	}
}

func localDiscovery() error {
	key, err := readKey()
	if err != nil {
		return err
	}
	var cfg struct {
		Port      uint16
		Advertise string
		Fork      string
	}
	code, data, err := readCommand()
	if err != nil || code != 1 || json.Unmarshal(data, &cfg) != nil || cfg.Port == 0 {
		return errors.New("invalid local discovery configuration")
	}
	addr := netip.AddrPortFrom(localIP, cfg.Port)
	if cfg.Advertise != "" {
		if ip, e := netip.ParseAddr(cfg.Advertise); e == nil {
			addr = netip.AddrPortFrom(ip, cfg.Port)
		} else {
			addr, err = netip.ParseAddrPort(cfg.Advertise)
		}
		if err != nil || !addr.Addr().Is4() || addr.Addr().IsUnspecified() || addr.Addr().IsMulticast() || addr.Port() == 0 {
			return errors.New("expected an advertised IPv4 address and optional port")
		}
	}
	db, err := enode.OpenDB("")
	if err != nil {
		return err
	}
	defer db.Close()
	ln := enode.NewLocalNode(db, key)
	ln.SetStaticIP(net.IP(addr.Addr().AsSlice()))
	ln.SetFallbackUDP(int(addr.Port()))
	ln.Set(enr.TCP(addr.Port()))
	var ns neighborhood
	if err := ns.setFork(ln, cfg.Fork); err != nil {
		return err
	}
	udp, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IP(localIP.AsSlice()), Port: int(cfg.Port)})
	if err != nil {
		return err
	}
	defer udp.Close()
	allowed, err := netutil.ParseNetlist("127.0.0.1/32")
	if err != nil {
		return err
	}
	d, err := discover.ListenV5(localUDP{udp}, ln, discover.Config{PrivateKey: key, NetRestrict: allowed})
	if err != nil {
		return err
	}
	defer d.Close()
	if err := reply(1, map[string]string{"enr": ln.Node().String(), "enode": ln.Node().URLv4()}); err != nil {
		return err
	}
	seeds := make(map[enode.ID]*atomic.Pointer[enode.Node])
	done := make(chan struct{})
	var workers sync.WaitGroup
	defer func() {
		close(done)
		workers.Wait()
	}()
	for {
		code, data, err := readCommand()
		if err == io.EOF {
			return nil
		}
		if err != nil {
			return err
		}
		switch code {
		case 2:
			// Validation has no dialing side effects. The node checks
			// capacity and freshness before committing a local seed.
			n, err := localPeer(string(data))
			if err != nil || n.ID() == ln.ID() {
				err = reply(2, nil)
			} else {
				err = reply(2, localEndpoint{n.URLv4(), n.Seq()})
			}
			if err != nil {
				return err
			}
		case 5:
			n, err := localPeer(string(data))
			if err != nil || n.ID() == ln.ID() || (seeds[n.ID()] == nil && len(seeds) >= 8) {
				if err := reply(5, false); err != nil {
					return err
				}
				continue
			}
			if target := seeds[n.ID()]; target != nil {
				target.Store(n)
			} else {
				target := new(atomic.Pointer[enode.Node])
				target.Store(n)
				seeds[n.ID()] = target
				workers.Add(1)
				go func() {
					defer workers.Done()
					ns.watch(d, target, done)
				}()
			}
			if err := reply(5, true); err != nil {
				return err
			}
		case 3:
			ns.Lock()
			urls := make([]localEndpoint, 0, len(ns.peers))
			for _, url := range ns.peers {
				urls = append(urls, url)
			}
			ns.Unlock()
			if err := reply(3, urls); err != nil {
				return err
			}
		case 4:
			if err := ns.setFork(ln, string(data)); err != nil {
				return err
			}
			if err := reply(4, ln.Node().String()); err != nil {
				return err
			}
		default:
			return errors.New("unknown discovery command")
		}
	}
}
