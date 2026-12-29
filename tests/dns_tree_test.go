// Compile together with tools/geth/rlpx/*.go in tests/dns_tree.py.
// The resolver and endpoint mapping exist solely in this test executable.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"github.com/ethereum/go-ethereum/crypto"
	"github.com/ethereum/go-ethereum/p2p/dnsdisc"
	"github.com/ethereum/go-ethereum/p2p/enode"
	"github.com/ethereum/go-ethereum/p2p/enr"
	"log"
	"net"
	"os"
	"strings"
	"testing"
	"time"
)

type zone map[string]string

func (z zone) LookupTXT(ctx context.Context, name string) ([]string, error) {
	if v, ok := z[name]; ok {
		return []string{v}, nil
	}
	return nil, errors.New("outside test tree")
}

type fixture struct {
	URL     string
	ENR     string
	Records zone
}

func signedNode(t *testing.T, ip string, tcp uint16) *enode.Node {
	t.Helper()
	key, err := crypto.GenerateKey()
	if err != nil {
		t.Fatal(err)
	}
	var record enr.Record
	record.Set(enr.IP(net.ParseIP(ip)))
	record.Set(enr.TCP(tcp))
	if err := enode.SignV4(&record, key); err != nil {
		t.Fatal(err)
	}
	n, err := enode.New(enode.ValidSchemes, &record)
	if err != nil {
		t.Fatal(err)
	}
	return n
}

func TestSignedTree(t *testing.T) {
	good := signedNode(t, "1.2.3.4", 30303)
	local := signedNode(t, "127.0.0.1", 30303)
	if !publicCandidate(good) || publicCandidate(local) || publicCandidate(signedNode(t, "1.2.3.4", 0)) {
		t.Fatal("wrong TCP endpoint filter")
	}
	for _, ip := range []string{"10.1.2.3", "::1", "::ffff:127.0.0.1", "0.0.0.0", "100.64.5.1", "192.0.2.1", "169.254.0.4", "fe80::3", "fc00::4"} {
		if publicCandidate(signedNode(t, ip, 30303)) {
			t.Fatal("accepted local or special IP", ip)
		}
	}
	const domain = "nodes.example.invalid"
	tree, err := dnsdisc.MakeTree(7, []*enode.Node{good, local}, nil)
	if err != nil {
		t.Fatal(err)
	}
	key, err := crypto.GenerateKey()
	if err != nil {
		t.Fatal(err)
	}
	url, err := tree.Sign(key, domain)
	if err != nil {
		t.Fatal(err)
	}
	records := zone(tree.ToTXT(domain))
	cfg := dnsdisc.Config{Resolver: records}
	it, err := treeNodes([]string{url}, cfg)
	if err != nil {
		t.Fatal(err)
	}
	timeout := time.AfterFunc(5*time.Second, it.Close)
	defer timeout.Stop()
	var found bool
	for it.Next() {
		if publicCandidate(it.Node()) {
			found = it.Node().String() == good.String()
			break
		}
	}
	it.Close()
	if !found {
		t.Fatal("missing public peer")
	}
	for _, bad := range []string{"https://nodes.example.invalid", "enrtree://bad@nodes.example.invalid",
		strings.Split(url, "@")[0] + "@.bad", url + "/path", url + "?q=1", url + "#x", url + ":53"} {
		if it, err := treeNodes([]string{bad}, cfg); err == nil {
			it.Close()
			t.Fatal("accepted invalid URL", bad)
		}
	}
	other, err := crypto.GenerateKey()
	if err != nil {
		t.Fatal(err)
	}
	wrong, err := tree.Sign(other, domain)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := dnsdisc.NewClient(cfg).SyncTree(wrong); err == nil {
		t.Fatal("untrusted tree accepted")
	}
	if dest := os.Getenv("ETHCPP_TEST_ZONE"); dest != "" {
		data, err := json.Marshal(fixture{url, good.String(), records})
		if err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(dest, data, 0600); err != nil {
			t.Fatal(err)
		}
	}
}

func TestMain(m *testing.M) {
	if len(os.Args) < 2 || strings.HasPrefix(os.Args[1], "-test.") {
		os.Exit(m.Run())
	}
	data, err := os.ReadFile(os.Getenv("ETHCPP_TEST_ZONE"))
	if err != nil {
		log.Fatal(err)
	}
	var f fixture
	if err := json.Unmarshal(data, &f); err != nil {
		log.Fatal(err)
	}
	if os.Args[1] == "--discovery-tree" {
		if err := serveDiscoveryTree(dnsdisc.Config{Resolver: f.Records}); err != nil {
			log.Fatal(err)
		}
		return
	}
	// Never dial the synthetic ENR. The test route accepts only its exact
	// signed bytes and redirects to the local fixture node for real RLPx.
	if os.Args[1] != f.ENR {
		log.Fatal("unknown test endpoint")
	}
	local, err := localPeer(os.Getenv("ETHCPP_TEST_PEER"))
	if err != nil {
		log.Fatal(err)
	}
	os.Args[1] = local.URLv4()
	main()
}
