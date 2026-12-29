// Isolated Hive container adapter. The client itself remains loopback-only.
// Never expose this test container or its standard Hive JWT to a public network.
package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/http/httputil"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"
)

func check(err error) {
	if err != nil {
		log.Fatal(err)
	}
}

func genesis() {
	raw, err := os.ReadFile("/genesis.json")
	check(err)
	var spec map[string]any
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	check(dec.Decode(&spec))
	cfg, ok := spec["config"].(map[string]any)
	if !ok {
		cfg = make(map[string]any)
		spec["config"] = cfg
	}
	for name, field := range map[string]string{
		"CHAIN_ID": "chainId", "FORK_HOMESTEAD": "homesteadBlock", "FORK_TANGERINE": "eip150Block",
		"FORK_SPURIOUS": "eip155Block", "FORK_BYZANTIUM": "byzantiumBlock",
		"FORK_CONSTANTINOPLE": "constantinopleBlock", "FORK_PETERSBURG": "petersburgBlock",
		"FORK_ISTANBUL": "istanbulBlock", "FORK_MUIR_GLACIER": "muirGlacierBlock",
		"FORK_BERLIN": "berlinBlock", "FORK_LONDON": "londonBlock", "FORK_ARROW_GLACIER": "arrowGlacierBlock",
		"FORK_GRAY_GLACIER": "grayGlacierBlock", "MERGE_BLOCK_ID": "mergeNetsplitBlock", "TERMINAL_TOTAL_DIFFICULTY": "terminalTotalDifficulty",
	} {
		if x := os.Getenv("HIVE_" + name); x != "" {
			cfg[field] = json.Number(x)
			if name == "FORK_SPURIOUS" {
				cfg["eip158Block"] = json.Number(x)
			}
		}
	}
	for name, field := range map[string]string{"SHANGHAI": "shanghai", "CANCUN": "cancun", "PRAGUE": "prague", "OSAKA": "osaka", "AMSTERDAM": "amsterdam", "BOGOTA": "bogota", "BPO1": "bpo1", "BPO2": "bpo2"} {
		if x := os.Getenv("HIVE_" + name + "_TIMESTAMP"); x != "" {
			cfg[field+"Time"] = json.Number(x)
		}
	}
	for k, v := range spec {
		if v == nil {
			delete(spec, k)
		}
	}
	raw, err = json.Marshal(spec)
	check(err)
	check(os.WriteFile("/mapped.json", raw, 0600))
}
func relay(port int) {
	dst := fmt.Sprintf("127.0.0.1:%d", 10000+port)
	for {
		c, err := net.DialTimeout("tcp", dst, time.Second)
		if err == nil {
			c.Close()
			break
		}
		time.Sleep(50 * time.Millisecond)
	}
	// Reuse a bounded set of upstream connections per listener. Leave room
	// on the application port for the client's own WebSocket users.
	transport := &http.Transport{MaxConnsPerHost: 6, MaxIdleConnsPerHost: 4,
		IdleConnTimeout: 800 * time.Millisecond}
	s := &http.Server{Addr: fmt.Sprintf(":%d", port), Handler: relayHandler(dst, transport), ReadHeaderTimeout: 10 * time.Second}
	check(s.ListenAndServe())
}

func relayHandler(dst string, transport http.RoundTripper) http.Handler {
	reverse := &httputil.ReverseProxy{Transport: transport, Rewrite: func(p *httputil.ProxyRequest) {
		p.Out.URL.Scheme = "http"
		p.Out.URL.Host = dst
		p.Out.Host = dst
	}}
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// A fast reply can reach the first response flush while Transport
		// still needs to read the POST body's EOF. HTTP/1's automatic drain
		// would close that body and abort the active upstream response.
		if r.ProtoMajor == 1 && r.ContentLength != 0 {
			if err := http.NewResponseController(w).EnableFullDuplex(); err != nil {
				http.Error(w, "HTTP relay requires full duplex", http.StatusInternalServerError)
				return
			}
		}
		reverse.ServeHTTP(w, r)
	})
}

// Hive calls this executable via /hive-bin/enode.sh, then replaces the
// loopback IP with the address on the requested Docker network.
func enode() {
	client := http.Client{Timeout: 5 * time.Second}
	resp, err := client.Post("http://127.0.0.1:18545/", "application/json", strings.NewReader(
		`{"jsonrpc":"2.0","method":"admin_nodeInfo","params":[],"id":1}`))
	check(err)
	defer resp.Body.Close()
	var reply struct{ Result struct{ Enode string } }
	check(json.NewDecoder(resp.Body).Decode(&reply))
	if !strings.HasSuffix(reply.Result.Enode, "@127.0.0.1:30304") {
		log.Fatal("no RLPx listener")
	}
	fmt.Println(strings.TrimSuffix(reply.Result.Enode, ":30304") + ":30303")
}

// Only relay Hive's fixed ETH port to this container's own node. RLPx and
// ETH handshakes, status exchange and block serving all run in the client.
func ethPort() {
	listener, err := net.Listen("tcp4", ":30303")
	check(err)
	defer listener.Close()
	slots := make(chan struct{}, 16)
	for {
		in, err := listener.Accept()
		check(err)
		select {
		case slots <- struct{}{}:
		default:
			in.Close()
			continue
		}
		go func() {
			defer func() { <-slots }()
			defer in.Close()
			out, err := net.DialTimeout("tcp4", "127.0.0.1:30304", time.Second)
			if err != nil {
				return
			}
			defer out.Close()
			done := make(chan struct{}, 2)
			copyOne := func(dst, src net.Conn) { _, _ = io.Copy(dst, src); done <- struct{}{} }
			go copyOne(out, in)
			go copyOne(in, out)
			<-done
		}()
	}
}

func main() {
	if filepath.Base(os.Args[0]) == "enode.sh" {
		enode()
		return
	}
	genesis()
	// Public fixture from Hive clients/go-ethereum/geth.sh
	check(os.WriteFile("/jwt", []byte("7365637265747365637265747365637265747365637265747365637265747365"), 0600))
	args := []string{"serve", "--data", "/data", "--genesis", "/mapped.json", "--port", "18551", "--rpc-port", "18545", "--jwt", "/jwt", "--testing", "--legacy-engine", "--rpc-trace",
		"--transport", "/eth-rlpx", "--p2p-port", "30304"}
	if supplied := os.Getenv("HIVE_BOOTNODE"); supplied != "" {
		peers := strings.Split(supplied, ",")
		for _, addr := range peers {
			node, err := url.Parse(addr)
			check(err)
			if node.Scheme != "enode" || !net.ParseIP(node.Hostname()).IsPrivate() ||
				node.Port() != "30303" || strings.ContainsAny(addr, "\r\n") {
				log.Fatal("expected a Hive bridge ETH peer")
			}
		}
		check(os.WriteFile("/peers", []byte(strings.Join(peers, "\n")+"\n"), 0600))
		args = append(args, "--peers", "/peers", "--gossip")
	}
	if os.Getenv("HIVE_GRAPHQL_ENABLED") == "1" {
		args = append(args, "--graphql")
	}
	// A sync simulator sink receives only genesis and its source's enode.
	// Start it on disk and fetch the chain over ETH or Snap. Engine fixtures
	// can supply a historical prefix even when a bootnode is configured.
	mode := os.Getenv("HIVE_NODETYPE")
	_, chainErr := os.Stat("/chain.rlp")
	if os.IsNotExist(chainErr) && (mode == "snap" || mode == "full") && os.Getenv("HIVE_BOOTNODE") != "" {
		args = append(args, "--sync", mode)
	} else {
		if os.IsNotExist(chainErr) {
			check(os.WriteFile("/chain.rlp", nil, 0600))
		} else {
			check(chainErr)
		}
		if chainErr == nil && (mode == "snap" || mode == "full") && os.Getenv("HIVE_BOOTNODE") == "" {
			args = append(args, "--hive-discovery")
		}
		args = append(args, "--fixture-chain", "/chain.rlp")
	}
	cmd := exec.Command("/eth-cpp", args...)
	cmd.Stdout, cmd.Stderr = os.Stdout, os.Stderr
	check(cmd.Start())
	go ethPort()
	go relay(8551)
	go relay(8545)
	check(cmd.Wait())
}
