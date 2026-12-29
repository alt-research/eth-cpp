# How much of an execution client is implemented?

**Feature parity is incomplete.** The strongest result is a [full Orbit peer replay](orbit.md) with a second execution path, per-height public RPC comparisons and a canonical database audit. A successful execution replay covers the selected blocks. It cannot establish independent consensus finality, data availability or readiness for validator use.

## Feature comparison

These are specific comparisons with [pinned sources](../references.lock). The reference column names implementations or tests worth comparing. Each reference has its own scope.

| Area | Implemented and exercised here | Remaining work | Reference |
| --- | --- | --- | --- |
| Fork rules | Post-Merge execution, historical fixtures, pinned Hegotá devnet 1 and Orbit rules | Independent C++ frame and verifier execution, proof-of-work seal verification and mainnet bootstrap from original genesis | [Ethrex LEVM used by the Bogota build](https://github.com/lambdaclass/ethrex/tree/4ee3793b10c305a519d10958c0822286b0fba4cd), [execution-spec tests](conformance.md) |
| Engine | Authenticated payload validation, building, competing branches, blob methods, inclusion lists, witness export and reorgs | Live testing across consensus clients and broader interoperability, including future devnet revisions | [Bogota Engine API](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/engine/bogota.md), [Geth fixture import](upstream-vectors.md) |
| Peer networking | ETH/69–71, inbound and outbound sessions, peer downloads, transaction exchange and loopback discv5. Geth libraries provide the Go RLPx helper | Autonomous public discovery, long-running heterogeneous network operation and a broader peer matrix | [Geth discv5](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/p2p/discover/v5_udp.go), [Ethrex P2P](https://github.com/lambdaclass/ethrex/tree/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/p2p) |
| Sync | Re-execution from genesis on Orbit, local Snap/1 bootstrap with range proofs, interrupted download recovery, Snap/1 and Snap/2 serving | Public mainnet sync, cross-client Snap/2 healing, sustained operation under changing pivots | [Geth Snap sync](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/protocols/snap/sync.go), [Erigon sync stages](https://github.com/erigontech/erigon/tree/017fe428379f516820e72f8b92bd13dee4929737/execution/stagedsync) |
| Retention | SQLite, historical lookups, a configurable history window for Snap and manual finality-bounded state pruning | Automatic online rotation, long-duration mainnet storage and recovery measurements | [Reth pruning](https://github.com/paradigmxyz/reth/blob/61f7b26731cd32b1722ae73df94015195921e0b3/crates/prune/prune/src/lib.rs), [local pruning](peers.md#state-retention) |
| RPC | 61 of 64 pinned public method names, filters, WebSockets, proof and transaction pool queries, submission of externally signed transactions | No local wallet for `eth_sign`, `eth_signTransaction` or `eth_sendTransaction`. No GraphQL. Method counts do not establish parameter or error compatibility | [Local RPC](rpc.md), [Geth GraphQL](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/graphql/graphql.go) |
| Tracing and simulation | Transaction, call, block, opcode, prestate and selector traces. Bogota LEVM simulation reproduces the signed eth-rattle frame block | Bogota trace budgets and unsupported overrides, raw JSON differences, JavaScript tracers | [Tracing limits and tests](tracing.md), [eth-rattle Engine tests](https://github.com/jiayaoqijia/eth-rattle/blob/ee5e89af87af2d35f2e61c16bd077180de972c59/bin/client/tests/engine.rs) |

## How to read the evidence

* The [test matrix](conformance.md) identifies fixture versions, duplicate coverage, strict comparison failures, separate compatibility settings and missing test inputs. Some upstream tests assume their own client name or database files.
* [Replay benchmarks](performance.md#cross-client-replay) cover a fixed mainnet witness corpus and three references on one host. Public network speed, proposal latency under load, resource use over long syncs and other implementations need separate measurements.
* The [Geth chain](upstream-vectors.md) runs through raw RLP and Engine imports offline. [Orbit](orbit.md) exercises live peer downloads. The two answer different interoperability questions.
