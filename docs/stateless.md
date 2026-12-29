# Stateless Engine execution

The authenticated Engine listener supports Geth's [`engine_executeStatelessPayloadV1` through `V5`](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/catalyst/witness.go#L177-L335). These methods compute the post-state and receipts roots from a payload and an execution witness. A node can perform this check without importing the payload or having its parent in the local chain.

## Calling the methods

Pass the arguments for the corresponding `engine_newPayload` version, followed by a final `0x`-prefixed RLP witness. The first argument is always the payload.

| Version | Fork | Arguments after the payload |
| --- | --- | --- |
| V1 | Paris | witness |
| V2 | Paris or Shanghai | witness |
| V3 | Cancun | expected blob hashes, parent beacon block root, witness |
| V4 | Prague or Osaka, including BPO upgrades | expected blob hashes, parent beacon block root, execution requests, witness |
| V5 | Amsterdam or Bogota | expected blob hashes, parent beacon block root, execution requests, witness |

The payload must still contain 32-byte `stateRoot`, `receiptsRoot` and `blockHash` fields. Set the first two to zero before replay, as in [Geth's fork tests](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/catalyst/witness_fork_test.go#L224-L253). The caller must compare the returned roots with trusted commitments. Stateless execution does not authenticate the supplied block hash or establish canonicality. Standard `engine_newPayload` calls still check all three commitments. On Bogota, submit through V6 to evaluate the inclusion list. The stateless V5 extension only checks execution.

A successful response contains `status: "VALID"`, `stateRoot`, `receiptsRoot` and `validationError: null`. A failed execution or unusable witness returns `INVALID` with zero roots and a diagnostic. Malformed arguments return JSON-RPC error `-32602` and an unsupported fork returns `-38005`.

## Witness format and isolation

Obtain the opaque bytes from the `witness` field of a valid `engine_newPayloadWithWitness` response. Geth's [ExtWitness](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/stateless/encoding.go#L72-L98) is an RLP list containing four lists in order.

* Headers are embedded RLP lists. They must form a contiguous chain ending at the payload's parent. The client orders them by height and checks the parent hashes.
* Contract code and trie nodes are separate lists of byte strings. The client indexes their contents by hash for this request.
* Keys are byte strings reserved for metadata. Supply an empty list when unused.

The client limits a witness to 16 MiB, 256 headers and 262,144 combined code, state and key entries. The Engine HTTP request limit of 32 MiB includes the payload, hex encoding and JSON. A witness above the byte limit returns `-38004` when the request reaches the method.

All state reads and writes use a temporary store. Missing nodes, code or required block hashes fail replay even when the local database contains them. The client checks the parent relationship, block header rules, signed transactions, withdrawals, gas, bloom, blob hashes, execution requests and block access list as applicable. Replay leaves the database, canonical head, invalid-block cache and transaction pool unchanged.

## Reproducing the cross-client check

From the repository root, use the Geth checkout pinned in [references.lock](../references.lock), with its Go dependencies available locally.

```sh
GOPROXY=off go -C .cache/refs/go-ethereum build -mod=readonly -buildvcs=false -p 2 \
  -o "$PWD/.cache/geth-witnesses" "$PWD/tools/geth/stateless/main.go"
GOMAXPROCS=2 python3 tools/geth_stateless.py build/eth-cpp .cache/geth-witnesses
ctest --test-dir build -R '^engine$' --output-on-failure
```

The [Go helper](../tools/geth/stateless/main.go) imports Geth's [devp2p chain](https://github.com/ethereum/go-ethereum/tree/3c308e7c515e72f6494fba4326a60fa1e440f7c5/cmd/devp2p/internal/ethtest/testdata) in memory and generates each witness. The [driver](../tools/geth_stateless.py) sends it to a fresh C++ process that remains at genesis. In the reverse direction another C++ process imports the same payloads and Geth [executes each C++ witness](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/stateless.go#L35-L100). Both directions blank the input roots and compare both computed roots with the original block.

On macOS arm64, native and LEVM-enabled builds each matched all 600 blocks in each direction. The same blocks are used for the existing Geth chain tests. The distribution was 5 V2, 6 V3, 24 V4 and 565 V5 payloads. These Geth fixtures stop at Amsterdam. The [local Engine tests](../tests/engine.py) also cover Paris V1, a Bogota frame, disconnected headers, missing witness data, malformed requests and fork errors.
