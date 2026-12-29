# Bootstrap from signed Ethereum DNS trees

The server accepts one to four explicit [EIP-1459](https://eips.ethereum.org/EIPS/eip-1459) tree URLs as an outbound peer source. Each URL carries the tree publisher's public key and DNS domain. Obtain a trusted URL for the same Ethereum network as the genesis file. This mode is off by default.

## Start the node

Rebuild the transport using the [pinned Geth checkout](peers.md#full-execution). Set `TREE` to a complete `enrtree://PUBLIC_KEY@DOMAIN` URL, `GENESIS` to the network configuration and `DATA` to the node directory.

```sh
build/eth-cpp serve --genesis "$GENESIS" --data "$DATA" \
    --transport build/eth-rlpx --discovery-tree "$TREE" --connections 3
```

Repeat `--discovery-tree` for additional trusted publishers. This starts persistent outbound ETH sessions automatically. The option is mutually exclusive with `--peers`, `--p2p-port` and loopback discovery, including `--local-seed` and `--advertise`. The existing static peer list and local discovery modes keep their existing behavior. No public listener is created.

An authenticated consensus client must still provide fork choice. The server can use the established sessions to retrieve missing ancestors. For a fresh database, `--sync snap` lets the [Snap bootstrap](peers.md#initial-state-download) consume up to 32 recent discovery candidates before regular sessions start. The default uses full execution.

## Trust and operation

The [Go helper](../tools/geth/rlpx/dns.go) uses the [pinned Geth DNS client](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/p2p/dnsdisc/client.go) with its system resolver, cache, rate limits and root recheck policy. It verifies signed roots, follows authenticated links to additional trees and validates signed Ethereum node records. Trust in a publisher extends to the lists it links. DNS requests can disclose interest in the chosen lists to a resolver.

Tree URL and public key syntax are checked at startup. DNS lookup and signature verification happen when a candidate is needed. A syntactically valid but unavailable tree can leave the node with zero peers. Use `net_peerCount` or the peer gauge on the optional metrics endpoint to monitor connections. Discovery accepts TCP endpoints with a public unicast address. Loopback, private, link-local, shared IPv4 space and special-use addresses recognized by Geth are filtered.

The [C++ coordinator](../src/dns_peers.cpp) bounds simultaneous outbound sessions by `--connections`, suppresses duplicate node IDs and waits at least 30 seconds between dial starts for the same ID. Every connection still passes the regular RLPx and ETH status checks for network ID, genesis and fork compatibility. No execution data is trusted on the basis of a DNS record.

## Reproduce offline

```sh
python3 tests/dns_tree.py build/eth-cpp build/eth-rlpx
python3 tests/discovery.py build/eth-cpp build/eth-rlpx
```

With Go dependencies and the pinned Geth checkout already cached, the [test helper](../tests/dns_tree_test.go) signs a temporary tree and resolves its TXT records entirely in memory. It maps only the exact signed test candidate to a loopback fixture node. The [integration test](../tests/dns_tree.py) exercises startup validation, full peer import of 68 blocks, a Snap/1 pivot at block four and execution of the remaining 64 blocks. Both paths check the final state root and account balance. Public DNS availability, live heterogeneous peer behavior and long-running tree updates remain unverified.
