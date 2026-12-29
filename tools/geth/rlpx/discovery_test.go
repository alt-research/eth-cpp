package main

import (
	"encoding/hex"
	"net"
	"sync"
	"testing"

	"github.com/ethereum/go-ethereum/crypto"
	"github.com/ethereum/go-ethereum/p2p/enode"
	"github.com/ethereum/go-ethereum/p2p/enr"
	"github.com/ethereum/go-ethereum/rlp"
)

func localRecord(t *testing.T, fork string) (*enode.LocalNode, *neighborhood) {
	t.Helper()
	db, err := enode.OpenDB("")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(db.Close)
	key, err := crypto.GenerateKey()
	if err != nil {
		t.Fatal(err)
	}
	ln := enode.NewLocalNode(db, key)
	ln.SetStaticIP(net.IP(localIP.AsSlice()))
	ln.SetFallbackUDP(30303)
	ln.Set(enr.TCP(30303))
	ns := new(neighborhood)
	if err := ns.setFork(ln, fork); err != nil {
		t.Fatal(err)
	}
	return ln, ns
}

func TestLocalForkRefresh(t *testing.T) {
	const before, after = "c684010203040c", "c6840506070880"
	ln, ns := localRecord(t, before)
	older, _ := localRecord(t, before)
	newer, _ := localRecord(t, after)
	oldRecord, newRecord := older.Node(), newer.Node()
	url := ln.Node().URLv4()

	check := func(fork string, expected *enode.Node) uint64 {
		t.Helper()
		// Parsing the text form also checks the ENR signature.
		n, err := localPeer(ln.Node().String())
		if err != nil || n.ID() != ln.ID() || n.URLv4() != url {
			t.Fatalf("invalid or changed identity: %v", err)
		}
		var entry []rlp.RawValue
		if n.Load(enr.WithEntry("eth", &entry)) != nil || len(entry) != 1 || hex.EncodeToString(entry[0]) != fork {
			t.Fatalf("unexpected fork entry %x, want %s", entry, fork)
		}
		ns.consider(ln.ID(), oldRecord)
		ns.consider(ln.ID(), newRecord)
		ns.consider(ln.ID(), n)
		if len(ns.peers) != 1 || ns.peers[expected.ID()] != (localEndpoint{expected.URLv4(), expected.Seq()}) {
			t.Fatal("unexpected candidates", ns.peers)
		}
		return n.Seq()
	}

	seq := check(before, oldRecord)
	for _, invalid := range []string{"", "zz", "c0", "c5830102030c", "c6840102030400", before + "01"} {
		if ns.setFork(ln, invalid) == nil {
			t.Fatalf("accepted invalid fork %q", invalid)
		}
	}
	if err := ns.setFork(ln, before); err != nil || ln.Node().Seq() != seq || len(ns.peers) != 1 {
		t.Fatal("unchanged fork should preserve record and candidates", err)
	}
	for _, change := range []struct {
		fork string
		peer *enode.Node
	}{{after, newRecord}, {before, oldRecord}} {
		if err := ns.setFork(ln, change.fork); err != nil || len(ns.peers) != 0 {
			t.Fatal("failed to reset neighborhood", err)
		}
		if next := check(change.fork, change.peer); next > seq {
			seq = next
		} else {
			t.Fatal("ENR sequence failed to increase")
		}
	}
}

func TestConcurrentNeighborhoodChange(t *testing.T) {
	const before, after = "c684010203040c", "c6840506070880"
	ln, ns := localRecord(t, before)
	peer, _ := localRecord(t, before)
	stale := peer.Node()
	var workers sync.WaitGroup
	for range 4 {
		workers.Add(1)
		go func() {
			defer workers.Done()
			for range 100 {
				ns.consider(ln.ID(), stale)
			}
		}()
	}
	if err := ns.setFork(ln, after); err != nil {
		t.Fatal(err)
	}
	workers.Wait()
	if len(ns.peers) != 0 {
		t.Fatal("stale record admitted after fork")
	}
}

// A port move must update an existing identity even in a full table.
// A late response from the old port must not replace the newer ENR.
func TestLocalPeerRelocation(t *testing.T) {
	const fork = "c684010203040c"
	ln, ns := localRecord(t, fork)
	remote, _ := localRecord(t, fork)
	first := remote.Node()
	ns.consider(ln.ID(), first)
	for range 7 {
		other, _ := localRecord(t, fork)
		ns.consider(ln.ID(), other.Node())
	}
	remote.SetFallbackUDP(30304)
	remote.Set(enr.TCP(30304))
	moved, err := localPeer(remote.Node().String())
	if err != nil || moved.Seq() <= first.Seq() || moved.ID() != first.ID() {
		t.Fatal("expected same-identity signed relocation", err)
	}
	ns.consider(ln.ID(), moved)
	ns.consider(ln.ID(), first)
	excess, _ := localRecord(t, fork)
	ns.consider(ln.ID(), excess.Node())
	if len(ns.peers) != 8 || ns.peers[first.ID()] != (localEndpoint{moved.URLv4(), moved.Seq()}) {
		t.Fatal("lost endpoint at capacity", ns.peers)
	}
}
