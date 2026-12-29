# Chain sync, Snap and retention

## Full execution

Use [the Orbit procedure](orbit.md) to verify every block from genesis. A consensus client supplies fork choice to the running node. The one-shot import command takes explicit checkpoints. The client checks its network and genesis, checks fork compatibility, follows the target hash backwards, validates the header chain, downloads bodies and executes them in order. Downloaded bodies are bound to their headers by transaction and withdrawal commitments. The head advances after verification.

[The transport](../tools/geth/rlpx) uses Geth's RLPx and discovery implementations. Rebuild it whenever updating the C++ client. From the repository root, with Go installed and the [pinned references](../references.lock) available, run

```sh
python3 tools/references.py --only ethereum/go-ethereum
root="$PWD"
(cd .cache/refs/go-ethereum && go build -mod=readonly \
    -o "$root/build/eth-rlpx" "$root"/tools/geth/rlpx/*.go)
```

Use `--gossip --peers FILE --transport build/eth-rlpx` for persistent outbound sessions. Supply one enode or ENR per line. An optional `--p2p-port 0` binds an ephemeral TCP port on loopback. Read `admin_nodeInfo.enode` for its address. The identity persists in `nodekey.hex`. The listener can serve requests and fetch missing ancestors through established sessions. [Discovery options](rpc.md#loopback-discovery-and-reproduction) are for local networks. The Orbit wrapper can separately obtain peers from the devnet directory and published bootnodes.

The [ETH handler](../src/peers.cpp) negotiates versions 69 through 71. It supports header and body retrieval, transaction announcements, pooled transactions and blob wrappers, range updates, receipt requests including split responses on ETH/70+, and access lists on ETH/71. The [Snap handler](../src/snap_serve.cpp) serves account and storage ranges with proofs, bytecodes, Snap/1 trie nodes and Snap/2 access lists. The node limits state serving to recent canonical roots.

## Initial state download

For a new database, add `--sync snap` to the server flags above. The consensus client must provide a trusted fork-choice target. Snap is a different validation mode from the full [Orbit replay](orbit.md). The node verifies state against a header in that branch and executes the tail. It cannot attest to execution before the pivot. Use a separate data directory for each mode when comparing them.

* The [downloader](../src/sync.cpp) selects a pivot 64 blocks behind the requested peer anchor. If the node already has the last payload buffered from the Engine API, that anchor is its parent. Short chains execute from genesis.
* [Range validation](../src/snap_sync.cpp) uses Snap/1. It checks strict key order, proves boundary paths and reconstructs each interior subtree from the provided leaves. Storage roots come from verified accounts. Bytecode must match the committed hash. Multiple small storage tries can share a request. A partial final trie continues at the successor key.
* Verified responses are staged by root and request. On interruption the client reads them back through the verifier. An incomplete download does not activate a state root. When a peer cannot serve an older root, a newer authenticated target can supersede it.
* Tries, code and headers are stored in SQLite. The snapshot metadata and historical body index are installed together. The node executes subsequent blocks and validates any waiting payloads before completing fork choice. A restart in full mode with a peer file can execute the contiguous cached prefix of an interrupted, untrimmed bootstrap.
* Optional `--history N` keeps bodies back to pivot minus N, with N at least 256. Genesis remains available. State starts at the pivot and receipts start at the following block. Use `eth_capabilities` to read these bounds. Older headers can be available independently of bodies. Historical receipts are not backfilled.

This is an initial Snap/1 implementation. It still walks headers back to a known anchor. Full mainnet bootstrap, cross-client Snap/2 healing and long-running state rotation have not been established.

## State retention

The default keeps all locally executed states. For automatic pruning use [state retention](retention.md). For peer bootstrap from signed DNS trees see [discovery](dns.md). To opt into manual pruning, start the server with `--retain-states N` and invoke `admin_prune` with empty parameters on the JWT-authenticated Engine listener. Back up a valuable database first. The operation permanently removes state objects and code outside the retained roots. It preserves block and receipt history.

The [pruner](../src/prune.cpp) keeps the most recent N block heights and never advances the retention floor above the finalized checkpoint. It also retains side-branch roots in that interval. Marking, deletion and the new floor share a SQLite transaction. A missing or corrupt reachable object aborts the operation. The call holds the node lock while running. SQLite may reuse freed pages without reducing the file size. Evaluate disk space and pauses before considering a large deployment.

## Reproduce on loopback

```sh
python3 tests/inbound.py build/eth-cpp build/eth-rlpx
python3 tests/snap.py build/eth-cpp build/eth-rlpx
python3 tests/prune.py build/eth-cpp
python3 tests/discovery.py build/eth-cpp build/eth-rlpx
```

The [Snap integration test](../tests/snap.py) builds a 384-block chain, checks failover and compares historical state and proofs after restart. A [separate Geth checker](../tools/geth/snap/main.go) verifies the range transcript. The test interrupts the download between body batches and checks both Snap resume and full execution of cached blocks. These tests use disposable local chains. Protocol references are the [ETH specification](https://github.com/ethereum/network-specs/blob/42ceb27d730e562009d3a18dd0737e334623f356/execution/eth.md) and [Snap specification](https://github.com/ethereum/network-specs/blob/42ceb27d730e562009d3a18dd0737e334623f356/execution/snap.md).
