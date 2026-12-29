package main

import (
	"encoding/json"
	"errors"
	"net/netip"
	"strings"

	"github.com/ethereum/go-ethereum/p2p/dnsdisc"
	"github.com/ethereum/go-ethereum/p2p/enode"
	"github.com/ethereum/go-ethereum/p2p/netutil"
)

// Geth validates tree signatures, links, branches and signed ENRs. ParseURL
// also validates the operator-supplied public key. Reject non-DNS URL forms
// before opening an iterator, so invalid CLI options fail at startup.
func treeNodes(trees []string, cfg dnsdisc.Config) (enode.Iterator, error) {
	if len(trees) == 0 || len(trees) > 4 {
		return nil, errors.New("expected one to four discovery tree URLs")
	}
	for _, tree := range trees {
		domain, _, err := dnsdisc.ParseURL(tree)
		if err != nil || !validTreeDomain(domain) {
			return nil, errors.New("invalid enrtree URL or public key")
		}
	}
	return dnsdisc.NewClient(cfg).NewIterator(trees...)
}

func validTreeDomain(domain string) bool {
	// Reserve space for the subtree record's base32 hash label.
	domain = strings.TrimSuffix(domain, ".")
	if len(domain) > 226 || !strings.Contains(domain, ".") {
		return false
	}
	if _, err := netip.ParseAddr(domain); err == nil {
		return false
	}
	for _, label := range strings.Split(domain, ".") {
		if len(label) == 0 || len(label) > 63 || label[0] == '-' || label[len(label)-1] == '-' {
			return false
		}
		for _, c := range label {
			if !(c >= 'a' && c <= 'z' || c >= 'A' && c <= 'Z' || c >= '0' && c <= '9' || c == '-') {
				return false
			}
		}
	}
	return true
}

var sharedSpace = netip.MustParsePrefix("100.64.0.0/10")

func publicCandidate(n *enode.Node) bool {
	ip := n.IPAddr().Unmap()
	return n.TCP() != 0 && n.Pubkey() != nil && ip.IsGlobalUnicast() &&
		!netutil.AddrIsLAN(ip) && !netutil.AddrIsSpecialNetwork(ip) && !sharedSpace.Contains(ip)
}

// Use the discovery helper's existing local framing. Look up one dial
// candidate only on demand. No peer sockets are opened by this helper.
func serveDiscoveryTree(cfg dnsdisc.Config) error {
	var trees []string
	code, raw, err := readCommand()
	if err != nil || code != 1 || json.Unmarshal(raw, &trees) != nil {
		return errors.New("invalid DNS discovery settings")
	}
	nodes, err := treeNodes(trees, cfg)
	if err != nil {
		_ = reply(1, false)
		return err
	}
	defer nodes.Close()
	if err := reply(1, true); err != nil {
		return err
	}
	for {
		code, _, err = readCommand()
		if err != nil {
			return err
		}
		if code != 2 {
			return errors.New("expected discovery request")
		}
		for {
			if !nodes.Next() {
				return errors.New("DNS discovery stopped")
			}
			n := nodes.Node()
			if publicCandidate(n) {
				if err := reply(2, map[string]string{"id": n.ID().String(), "enr": n.String()}); err != nil {
					return err
				}
				break
			}
		}
	}
}

func discoveryTree() error { return serveDiscoveryTree(dnsdisc.Config{}) }
